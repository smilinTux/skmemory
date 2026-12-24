"""
SQLite-indexed storage backend (local tier: the default primary, with the FTS5 lexical arm).

Solves the file-scanning problem: instead of reading every JSON file
on every list/search/filter, we maintain a SQLite index alongside
the JSON files. Queries hit the index. Full content loads on demand.

Zero infrastructure. Ships with Python. Instant boot.

Performance:
    File scan (1000 memories): ~2-5 seconds
    SQLite query (1000 memories): ~2-5 milliseconds

Directory layout (same as FileBackend):
    base_path/
    ├── index.db           <-- NEW: SQLite index
    ├── short-term/
    │   └── {id}.json
    ├── mid-term/
    │   └── ...
    └── long-term/
        └── ...
"""

from __future__ import annotations

import contextlib
import functools
import json
import logging
import os
import sqlite3
import threading
from collections.abc import Callable, Sequence
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .. import fts_local, wal_guard
from ..atomic_io import atomic_write_text, create_private
from ..config import SKMEMORY_HOME
from ..decay import REINFORCE_IMPORTANCE_STEP, initial_importance
from ..invalid_records import is_safe_memory_id, require_memory_id
from ..models import Memory, MemoryLayer
from ..pytest_guard import assert_write_allowed
from ..stub_markers import STUB_METADATA_KEY, TRUNCATED_PREVIEW_SUFFIX
from ..tombstones import load_tombstones
from ..validity import normalize_as_of
from .base import BaseBackend, reseal_api_edit
from .file_backend import is_hidden_conflict_copy, scan_conflict_copies

logger = logging.getLogger("skmemory.sqlite_backend")

# How long a busy/locked connection waits before raising (seconds).
_BUSY_TIMEOUT_S = 5.0


def _is_corruption(err: Exception) -> bool:
    """Return True if a SQLite error indicates a corrupt/unreadable index.

    We distinguish corruption (recoverable by rebuilding the index from the
    flat JSON source of truth) from transient conditions like a locked DB,
    which should NOT trigger a rebuild.
    """
    msg = str(err).lower()
    return (
        "malformed" in msg
        or "not a database" in msg
        or "disk image" in msg
        or "file is encrypted" in msg
        or "database corruption" in msg
    )


def _resilient_read(default_factory):
    """Decorate a read method to degrade gracefully on SQLite errors.

    Read paths must never crash a caller: the flat JSON files remain the
    source of truth, so an unavailable/locked/corrupt index just yields a
    safe empty default. Corruption additionally triggers a one-shot recovery
    attempt (quarantine + rebuild) before returning the default.

    Args:
        default_factory: Zero-arg callable producing the fallback value
            (e.g. ``list`` or ``dict``).
    """

    def decorator(fn):
        @functools.wraps(fn)
        def wrapper(self, *args, **kwargs):
            try:
                return fn(self, *args, **kwargs)
            except sqlite3.Error as e:
                logger.warning(
                    "sqlite_backend: %s degraded, index unavailable (%s)",
                    fn.__name__,
                    e,
                )
                if _is_corruption(e):
                    try:
                        self._recover_from_corruption(e)
                    except Exception as rec_err:  # pragma: no cover - defensive
                        logger.error("sqlite_backend: corruption recovery failed: %s", rec_err)
                return default_factory()

        return wrapper

    return decorator


DEFAULT_BASE_PATH = str(SKMEMORY_HOME / "memory")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS memories (
id TEXT PRIMARY KEY,
title TEXT NOT NULL,
layer TEXT NOT NULL,
role TEXT NOT NULL DEFAULT 'general',
tags TEXT NOT NULL DEFAULT '',
source TEXT NOT NULL DEFAULT 'manual',
source_ref TEXT NOT NULL DEFAULT '',
summary TEXT NOT NULL DEFAULT '',
content_preview TEXT NOT NULL DEFAULT '',
emotional_intensity REAL NOT NULL DEFAULT 0.0,
emotional_valence REAL NOT NULL DEFAULT 0.0,
emotional_labels TEXT NOT NULL DEFAULT '',
cloud9_achieved INTEGER NOT NULL DEFAULT 0,
importance REAL NOT NULL DEFAULT 0.5,  -- NEW: For prioritization (0.0-1.0)
access_count INTEGER NOT NULL DEFAULT 0,  -- NEW: LRU tracking
last_accessed TEXT,  -- NEW: For expiration/promotion decisions
parent_id TEXT,
related_ids TEXT NOT NULL DEFAULT '',
created_at TEXT NOT NULL,
updated_at TEXT NOT NULL,
file_path TEXT NOT NULL,
content_hash TEXT NOT NULL DEFAULT '',
kind TEXT NOT NULL DEFAULT 'episode',
outcome TEXT,
event_at TEXT,
valid_from TEXT,
valid_to TEXT,
supersedes_id TEXT,
source_tier TEXT NOT NULL DEFAULT 'self-generated',
schema_version INTEGER NOT NULL DEFAULT 1
);

-- Core indexes
CREATE INDEX IF NOT EXISTS idx_layer ON memories(layer);
CREATE INDEX IF NOT EXISTS idx_created ON memories(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_intensity ON memories(emotional_intensity DESC);
CREATE INDEX IF NOT EXISTS idx_source ON memories(source);
CREATE INDEX IF NOT EXISTS idx_parent ON memories(parent_id);

-- NEW: Date-based indexes for lazy loading
CREATE INDEX IF NOT EXISTS idx_date_layer ON memories(DATE(created_at), layer);
CREATE INDEX IF NOT EXISTS idx_importance ON memories(importance DESC);
CREATE INDEX IF NOT EXISTS idx_accessed ON memories(last_accessed DESC);
CREATE INDEX IF NOT EXISTS idx_access_count ON memories(access_count DESC);
CREATE INDEX IF NOT EXISTS idx_content_hash ON memories(content_hash);

-- Sync failure tracking table
CREATE TABLE IF NOT EXISTS sync_failures (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    memory_id TEXT NOT NULL,
    backend TEXT NOT NULL,
    error TEXT,
    failed_at TEXT NOT NULL,
    retry_count INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_sync_failures_memory ON sync_failures(memory_id);

-- NEW: View for active context (today + recent summaries)
CREATE VIEW IF NOT EXISTS active_memories AS
SELECT
    id, title, summary, content_preview, tags, layer, created_at,
    importance, access_count,
    CASE
        WHEN DATE(created_at) = CURRENT_DATE THEN 'today'
        WHEN DATE(created_at) = DATE('now', '-1 day') THEN 'yesterday'
        WHEN DATE(created_at) >= DATE('now', '-7 days') THEN 'week'
        ELSE 'historical'
    END as context_tier
FROM memories
WHERE created_at >= DATE('now', '-30 days')
ORDER BY
    context_tier,
    importance DESC,
    access_count DESC;
"""

# Reason: 150 chars is enough for an agent to decide if it needs the full memory.
CONTENT_PREVIEW_LENGTH = 150


def _is_legacy_importance(importance, access_count) -> bool:
    """A stored 0.5 with no reinforcement is the pre-P0-03 column default.

    Recomputing it from layer and intensity is safe: a value that was truly
    computed as 0.5 recomputes to 0.5.
    """
    return importance is not None and abs(float(importance) - 0.5) < 1e-9 and not access_count


def _norm_bound(value: str) -> str:
    """A created_at bound in the stored UTC '+00:00' form (unparseable: unchanged)."""
    try:
        return normalize_as_of(value) or value
    except ValueError:
        return value


#: ``memories`` columns written by ``_index_memory``, in ``_index_values`` order
#: (``importance`` follows them there and is insert-only).
_INDEX_COLUMNS = (
    "id",
    "title",
    "layer",
    "role",
    "tags",
    "source",
    "source_ref",
    "summary",
    "content_preview",
    "emotional_intensity",
    "emotional_valence",
    "emotional_labels",
    "cloud9_achieved",
    "parent_id",
    "related_ids",
    "created_at",
    "updated_at",
    "file_path",
    "content_hash",
    "kind",
    "outcome",
    "event_at",
    "valid_from",
    "valid_to",
    "supersedes_id",
    "source_tier",
    "schema_version",
)
_HASH_POS = _INDEX_COLUMNS.index("content_hash")


class SQLiteBackend(BaseBackend):
    """SQLite-indexed file storage for fast queries with full JSON on demand.

    Args:
        base_path: Root directory for memory storage and index.
    """

    #: Whether the full-text FTS5 arm may hold this store's text. Backends that
    #: encrypt flat files at rest set this False so no plaintext reaches index.db.
    fts_enabled: bool = True
    _fts_ok: bool = False

    def __init__(self, base_path: str = DEFAULT_BASE_PATH) -> None:
        if base_path == DEFAULT_BASE_PATH:
            from .. import config as _config

            _config.check_default_home_resolved()
        self.base_path = Path(base_path)
        self._ensure_dirs()
        self._db_path = self.base_path / "index.db"
        self._conn: sqlite3.Connection | None = None
        # Search arms run on worker threads, and one sqlite3 connection used
        # from two threads at once fails with "bad parameter or other API
        # misuse" (observed in class_bench with the arms concurrent). The
        # thread that built this backend keeps `_conn`; every other thread
        # gets its own connection (WAL + busy_timeout make that safe, and a
        # lazy FTS backfill commits on the connection that ran it). `_conn_gen`
        # invalidates them when `_reset_conn` / `close` drops the database.
        self._owner_thread = threading.get_ident()
        self._conn_gen = 0
        self._tls = threading.local()
        #: Flat files this process could not parse. Seen-once so a repeated
        #: read does not spam the log, and countable so health can report it.
        self._unloadable_seen: set[str] = set()
        #: Set by the most recent import_backup(): attempted/restored/skipped.
        self.last_import_report: dict | None = None
        self._ensure_db()

    def _ensure_dirs(self) -> None:
        """Create layer directories if they don't exist."""
        for layer in MemoryLayer:
            (self.base_path / layer.value).mkdir(parents=True, exist_ok=True)

    def _get_conn(self) -> sqlite3.Connection:
        """Get or create the SQLite connection.

        A ``busy_timeout`` is set so concurrent writers (Syncthing peers,
        another agent process) wait briefly instead of immediately raising
        "database is locked".

        Returns:
            sqlite3.Connection: Active database connection.
        """
        if threading.get_ident() != self._owner_thread:
            conn = getattr(self._tls, "conn", None)
            if conn is None or getattr(self._tls, "gen", -1) != self._conn_gen:
                conn = self._open_conn()
                self._tls.conn = conn
                self._tls.gen = self._conn_gen
            return conn
        if self._conn is None:
            self._conn = self._open_conn()
        return self._conn

    def _open_conn(self) -> sqlite3.Connection:
        create_private(self._db_path)
        conn = sqlite3.connect(
            str(self._db_path),
            check_same_thread=False,
            timeout=_BUSY_TIMEOUT_S,
        )
        conn.row_factory = sqlite3.Row
        conn.execute(f"PRAGMA busy_timeout={int(_BUSY_TIMEOUT_S * 1000)}")
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        wal_guard.apply(conn)
        return conn

    def _reset_conn(self) -> None:
        """Drop the cached connection so the next call reopens cleanly."""
        self._conn_gen += 1
        if self._conn is not None:
            with contextlib.suppress(Exception):
                self._conn.close()
            self._conn = None

    def _quarantine_corrupt_db(self) -> None:
        """Move an unreadable index.db (and WAL/SHM) aside so it can be rebuilt.

        The flat JSON files are the source of truth, so discarding the index
        is always safe. The corrupt file is renamed rather than deleted so an
        operator can inspect it.
        """
        self._reset_conn()
        stamp = datetime.utcnow().strftime("%Y%m%dT%H%M%S")
        for suffix in ("", "-wal", "-shm"):
            src = Path(str(self._db_path) + suffix)
            if src.exists():
                dest = Path(f"{self._db_path}.corrupt-{stamp}{suffix}")
                try:
                    src.rename(dest)
                    logger.error("sqlite_backend: quarantined corrupt index %s -> %s", src, dest)
                except OSError as e:
                    logger.error("sqlite_backend: could not quarantine %s: %s", src, e)
                    # Last resort: remove so a fresh DB can be created.
                    with contextlib.suppress(OSError):
                        src.unlink()

    def _recover_from_corruption(self, err: Exception) -> None:
        """Quarantine a corrupt index and rebuild it from the flat JSON files."""
        logger.error(
            "sqlite_backend: index.db corrupt (%s); quarantining and rebuilding "
            "from flat files (source of truth)",
            err,
        )
        self._quarantine_corrupt_db()
        self._init_schema()
        try:
            self.reindex(force=True)
        except Exception as e:  # pragma: no cover - rebuild is best-effort
            logger.warning("sqlite_backend: rebuild after corruption failed: %s", e)

    def _ensure_db(self) -> None:
        """Initialize the schema, recovering if the index is corrupt.

        A corrupt/unreadable index.db must not make the whole backend
        unusable — the flat JSON files still hold every memory. On corruption
        we quarantine the bad file and rebuild. A transient lock is re-raised
        (it is not a reason to discard the index).
        """
        try:
            self._init_schema()
        except sqlite3.DatabaseError as e:
            if not _is_corruption(e):
                raise
            self._recover_from_corruption(e)

    def _init_schema(self) -> None:
        """Create/migrate the schema on the current connection."""
        conn = self._get_conn()

        # Migrate: add columns that may be missing from older schemas.
        # We check pragma_table_info first so this is safe on fresh DBs too.
        row = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='memories'"
        ).fetchone()
        if row is not None:
            existing = {r[1] for r in conn.execute("PRAGMA table_info(memories)").fetchall()}
            migrations = [
                (
                    "importance",
                    "ALTER TABLE memories ADD COLUMN importance REAL NOT NULL DEFAULT 0.5",
                ),
                (
                    "access_count",
                    "ALTER TABLE memories ADD COLUMN access_count INTEGER NOT NULL DEFAULT 0",
                ),
                ("last_accessed", "ALTER TABLE memories ADD COLUMN last_accessed TEXT"),
                (
                    "content_hash",
                    "ALTER TABLE memories ADD COLUMN content_hash TEXT NOT NULL DEFAULT ''",
                ),
                # Schema v2 (SKMEM-P3-01). Pre-existing rows are v1 rows, so
                # schema_version defaults to 1 here; _index_memory always
                # writes the real value for rows it touches.
                (
                    "kind",
                    "ALTER TABLE memories ADD COLUMN kind TEXT NOT NULL DEFAULT 'episode'",
                ),
                ("outcome", "ALTER TABLE memories ADD COLUMN outcome TEXT"),
                ("event_at", "ALTER TABLE memories ADD COLUMN event_at TEXT"),
                ("valid_from", "ALTER TABLE memories ADD COLUMN valid_from TEXT"),
                ("valid_to", "ALTER TABLE memories ADD COLUMN valid_to TEXT"),
                ("supersedes_id", "ALTER TABLE memories ADD COLUMN supersedes_id TEXT"),
                (
                    "source_tier",
                    "ALTER TABLE memories ADD COLUMN source_tier TEXT NOT NULL "
                    "DEFAULT 'self-generated'",
                ),
                (
                    "schema_version",
                    "ALTER TABLE memories ADD COLUMN schema_version INTEGER NOT NULL DEFAULT 1",
                ),
            ]
            for col, ddl in migrations:
                if col not in existing:
                    try:
                        conn.execute(ddl)
                    except sqlite3.OperationalError as e:
                        # A concurrent opener may have added the column between
                        # our PRAGMA and this ALTER. That is the desired end
                        # state, not an error.
                        if "duplicate column" not in str(e).lower():
                            raise
            conn.commit()

            # Drop stale view so CREATE VIEW IF NOT EXISTS picks up new columns.
            conn.execute("DROP VIEW IF EXISTS active_memories")
            conn.commit()

        conn.executescript(_SCHEMA)
        conn.commit()

        if self.fts_enabled:
            self._fts_ok = fts_local.ensure_schema(conn)
        else:
            self._fts_ok = False
            fts_local.drop(conn)

    def _file_path(self, memory: Memory) -> Path:
        """Get the file path for a memory.

        Args:
            memory: The memory to locate.

        Returns:
            Path: Full path to the JSON file.
        """
        memory_id = require_memory_id(memory.id)
        return self.base_path / memory.layer.value / f"{memory_id}.json"

    def _find_file(self, memory_id: str) -> Path | None:
        """Locate a memory file using the index first, then fallback.

        Args:
            memory_id: The memory ID to find.

        Returns:
            Optional[Path]: Path to the file if found.
        """
        if not is_safe_memory_id(memory_id):
            return None  # an ID that names a path outside the store reads as not found
        memory_id = memory_id.strip()
        try:
            conn = self._get_conn()
            row = conn.execute(
                "SELECT file_path FROM memories WHERE id = ?", (memory_id,)
            ).fetchone()
            if row:
                path = Path(row["file_path"])
                if path.exists():
                    return path
        except sqlite3.Error as e:
            # Index unavailable — fall back to scanning the flat files, which
            # are the source of truth.
            logger.warning("sqlite_backend: _find_file index lookup failed (%s)", e)

        for layer in MemoryLayer:
            path = self.base_path / layer.value / f"{memory_id}.json"
            if path.exists():
                return path
        return None

    def _index_values(self, memory: Memory, file_path: Path) -> tuple:
        """The ``memories`` row for ``memory``, in ``_INDEX_COLUMNS`` order plus importance.

        ``importance`` (the last value) is only written on first insert, so it
        is not part of the comparison an incremental reindex makes.
        """
        return (
            memory.id,
            memory.title,
            memory.layer.value,
            memory.role.value,
            ",".join(memory.tags),
            memory.source,
            memory.source_ref,
            memory.summary,
            memory.content[:CONTENT_PREVIEW_LENGTH],
            memory.emotional.intensity,
            memory.emotional.valence,
            ",".join(memory.emotional.labels),
            1 if memory.emotional.cloud9_achieved else 0,
            memory.parent_id,
            ",".join(memory.related_ids),
            memory.created_at,
            memory.updated_at,
            str(file_path),
            memory.content_hash(),
            memory.kind,
            memory.outcome,
            memory.event_at,
            memory.valid_from,
            memory.valid_to,
            memory.supersedes_id,
            memory.source_tier,
            memory.schema_version,
            initial_importance(memory.layer.value, memory.emotional.intensity),
        )

    def _index_memory(self, memory: Memory, file_path: Path) -> bool:
        """Insert or update the index entry for a memory.

        Uses an UPSERT (SQLite >= 3.24) that rewrites only content columns.
        ``access_count``, ``last_accessed`` and ``importance`` are usage state
        that is not in the flat file, so a re-save must leave them untouched.
        ``importance`` is only SET on first insert (layer + intensity); the
        conflict branch never touches it.

        The flat JSON file is the source of truth and is written before this
        is called, so an index write failure is logged and swallowed rather
        than propagated — the memory is still persisted and recoverable via
        ``reindex()``.

        Args:
            memory: The memory to index.
            file_path: Where the JSON file lives.

        Returns:
            bool: True if the index was updated, False if it degraded.
        """
        values = self._index_values(memory, file_path)
        content_hash = values[_HASH_POS]
        try:
            conn = self._get_conn()
            conn.execute(
                """
                INSERT INTO memories (
                    id, title, layer, role, tags, source, source_ref,
                    summary, content_preview, emotional_intensity,
                    emotional_valence, emotional_labels, cloud9_achieved,
                    parent_id, related_ids, created_at, updated_at,
                    file_path, content_hash,
                    kind, outcome, event_at, valid_from, valid_to,
                    supersedes_id, source_tier, schema_version, importance
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                          ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    title = excluded.title,
                    layer = excluded.layer,
                    role = excluded.role,
                    tags = excluded.tags,
                    source = excluded.source,
                    source_ref = excluded.source_ref,
                    summary = excluded.summary,
                    content_preview = excluded.content_preview,
                    emotional_intensity = excluded.emotional_intensity,
                    emotional_valence = excluded.emotional_valence,
                    emotional_labels = excluded.emotional_labels,
                    cloud9_achieved = excluded.cloud9_achieved,
                    parent_id = excluded.parent_id,
                    related_ids = excluded.related_ids,
                    created_at = excluded.created_at,
                    updated_at = excluded.updated_at,
                    file_path = excluded.file_path,
                    content_hash = excluded.content_hash,
                    kind = excluded.kind,
                    outcome = excluded.outcome,
                    event_at = excluded.event_at,
                    valid_from = excluded.valid_from,
                    valid_to = excluded.valid_to,
                    supersedes_id = excluded.supersedes_id,
                    source_tier = excluded.source_tier,
                    schema_version = excluded.schema_version
                """,
                values,
            )
            if self._fts_ok:
                try:
                    fts_local.index_memory(conn, memory, content_hash)
                except sqlite3.Error as fts_err:
                    # The FTS arm is derived; never fail the index write for it.
                    logger.warning(
                        "sqlite_backend: fts index failed for %s: %s", memory.id, fts_err
                    )
            conn.commit()
            wal_guard.maybe_checkpoint(conn, str(self._db_path))
            return True
        except sqlite3.Error as e:
            logger.warning(
                "sqlite_backend: index write failed for %s (flat file intact): %s",
                memory.id,
                e,
            )
            if _is_corruption(e):
                try:
                    self._recover_from_corruption(e)
                except Exception as rec_err:  # pragma: no cover - defensive
                    logger.error("sqlite_backend: recovery failed: %s", rec_err)
            return False

    # ------------------------------------------------------------------
    # Usage counters (access_count / last_accessed / importance)
    # ------------------------------------------------------------------

    _BUMP_BUSY_MS = 200
    _BUMP_CHUNK = 500

    def bump_access(
        self,
        memory_ids: Sequence[str],
        now: str | None = None,
        debounce_s: float | None = None,
    ) -> int:
        """Reinforce memories that were read by a caller.

        One batched ``UPDATE ... WHERE id IN (...)`` per call (chunked only to
        stay under SQLite's variable limit), setting ``access_count + 1`` and
        ``last_accessed`` together. With ``debounce_s``, a row is only bumped
        when ``last_accessed`` is NULL or older than that many seconds, in the
        WHERE clause, so repeat hits inside a session count once.

        Hot-path write on its OWN short-lived connection with a 200ms busy
        timeout. ``PRAGMA busy_timeout`` is per connection, and the cached
        connection is shared by every thread, so changing it there would
        change other threads' behaviour mid-flight. Under lock contention or a
        broken index the bump is skipped; this method NEVER raises.

        Returns:
            int: Rows updated (0 on failure or no match).
        """
        ids = list(dict.fromkeys(str(i) for i in memory_ids if i))
        if not ids:
            return 0
        clock = datetime.now(timezone.utc)
        stamp = now or clock.isoformat()
        guard = ""
        extra: list = []
        if debounce_s is not None:
            guard = " AND (last_accessed IS NULL OR last_accessed < ?)"
            extra = [(clock - timedelta(seconds=debounce_s)).isoformat()]
        updated = 0
        conn = None
        try:
            conn = sqlite3.connect(str(self._db_path), timeout=self._BUMP_BUSY_MS / 1000)
            wal_guard.apply(conn)
            for i in range(0, len(ids), self._BUMP_CHUNK):
                chunk = ids[i : i + self._BUMP_CHUNK]
                marks = ",".join("?" * len(chunk))
                cur = conn.execute(
                    "UPDATE memories SET access_count = access_count + 1, "
                    f"importance = importance + {REINFORCE_IMPORTANCE_STEP} * (1.0 - importance), "
                    f"last_accessed = ? WHERE id IN ({marks}){guard}",
                    [stamp, *chunk, *extra],
                )
                updated += max(cur.rowcount, 0)
            conn.commit()
        except sqlite3.Error as e:
            logger.debug("sqlite_backend: access bump skipped: %s", e)
            return 0
        finally:
            if conn is not None:
                with contextlib.suppress(Exception):
                    conn.close()
        return updated

    def backfill_importance(self, batch_size: int = 500) -> dict:
        """Recompute legacy importance (exactly 0.5, access_count 0) in the index.

        SQLite only; flat files are never read or written. Works in small
        batches (own commit each) so a long run never holds the write lock.

        Returns:
            dict: ``scanned`` legacy-shaped rows, ``updated`` rows whose value
            changed, ``unchanged`` rows that recompute to 0.5, ``total`` rows.
        """
        conn = self._get_conn()
        total = conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0]
        scanned = updated = 0
        last = ""
        while True:
            rows = conn.execute(
                "SELECT id, layer, emotional_intensity FROM memories "
                "WHERE id > ? AND importance = 0.5 AND access_count = 0 ORDER BY id LIMIT ?",
                (last, max(int(batch_size), 1)),
            ).fetchall()
            if not rows:
                break
            changes = []
            for r in rows:
                new = initial_importance(r["layer"], r["emotional_intensity"])
                if abs(new - 0.5) > 1e-9:
                    changes.append((new, r["id"]))
            scanned += len(rows)
            if changes:
                conn.executemany(
                    "UPDATE memories SET importance = ? WHERE id = ? "
                    "AND importance = 0.5 AND access_count = 0",
                    changes,
                )
                conn.commit()
                updated += len(changes)
            last = rows[-1]["id"]
        return {
            "total": total,
            "scanned": scanned,
            "updated": updated,
            "unchanged": scanned - updated,
        }

    def get_usage(self, memory_ids: Sequence[str]) -> dict[str, dict]:
        """Read ``access_count`` / ``last_accessed`` for ids, in one query per chunk.

        Ids with no index row are absent from the result, so a caller can tell
        "zero accesses" from "not indexed".
        """
        ids = list(dict.fromkeys(str(i) for i in memory_ids if i))
        out: dict[str, dict] = {}
        try:
            conn = self._get_conn()
            for i in range(0, len(ids), self._BUMP_CHUNK):
                chunk = ids[i : i + self._BUMP_CHUNK]
                marks = ",".join("?" * len(chunk))
                for row in conn.execute(
                    f"SELECT id, access_count, last_accessed FROM memories WHERE id IN ({marks})",
                    chunk,
                ):
                    out[row["id"]] = {
                        "access_count": row["access_count"] or 0,
                        "last_accessed": row["last_accessed"],
                    }
        except sqlite3.Error as e:
            logger.warning("sqlite_backend: usage read failed: %s", e)
        return out

    def _snapshot_and_clear(self, keep: Sequence[str] = ()) -> list[tuple]:
        """Snapshot usage state and delete the index rows in ONE transaction.

        ``BEGIN IMMEDIATE`` takes the write lock first, so no bump can land
        between the snapshot and the delete. Rows named in ``keep`` are not
        deleted (preview-only orphans).
        """
        conn = self._get_conn()
        conn.commit()
        conn.execute("BEGIN IMMEDIATE")
        try:
            rows = conn.execute(
                "SELECT id, access_count, last_accessed, importance FROM memories"
            ).fetchall()
            if keep:
                conn.execute("CREATE TEMP TABLE IF NOT EXISTS _reindex_keep (id TEXT PRIMARY KEY)")
                conn.execute("DELETE FROM _reindex_keep")
                conn.executemany(
                    "INSERT OR IGNORE INTO _reindex_keep (id) VALUES (?)", [(i,) for i in keep]
                )
                conn.execute("DELETE FROM memories WHERE id NOT IN (SELECT id FROM _reindex_keep)")
                conn.execute("DROP TABLE _reindex_keep")
            else:
                conn.execute("DELETE FROM memories")
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        kept = set(keep)
        return [
            (r["id"], r["access_count"], r["last_accessed"], r["importance"])
            for r in rows
            if r["id"] not in kept  # kept rows were never deleted, nothing to restore
        ]

    def _restore_usage(self, snapshot: list[tuple]) -> None:
        """Put snapshotted usage state back on rows that survived the rebuild.

        Additive for the count and max for the timestamp, so a bump that hit a
        re-indexed row while the rebuild ran is kept, not overwritten.
        """
        if not snapshot:
            return
        try:
            conn = self._get_conn()
            conn.executemany(
                "UPDATE memories SET access_count = access_count + ?, "
                "last_accessed = CASE WHEN last_accessed IS NULL OR last_accessed < ? "
                "THEN ? ELSE last_accessed END, importance = COALESCE(?, importance) "
                "WHERE id = ?",
                [
                    (c, la or "", la, None if _is_legacy_importance(imp, c) else imp, i)
                    for (i, c, la, imp) in snapshot
                ],
            )
            conn.commit()
        except sqlite3.Error as e:
            logger.warning("sqlite_backend: usage restore failed: %s", e)

    def _row_to_memory_summary(self, row: sqlite3.Row) -> dict:
        """Convert a database row to a lightweight memory summary dict.

        This is the token-efficient representation: no full content,
        just enough for an agent to decide if it needs more.

        Args:
            row: SQLite row.

        Returns:
            dict: Lightweight memory summary.
        """

        def _keys(row: sqlite3.Row) -> set[str]:
            try:
                return set(row.keys())
            except Exception:
                return set()

        def _get(key: str, default=None):
            # Tolerate schema drift: a row from an older/newer index may be
            # missing columns this code expects.
            if key in cols:
                return row[key]
            return default

        def _csv(key: str) -> list[str]:
            # Tolerate NULL and non-string values from malformed rows.
            val = _get(key, "")
            if not isinstance(val, str):
                return []
            return [item for item in val.split(",") if item]

        cols = _keys(row)
        return {
            "id": _get("id"),
            "title": _get("title"),
            "layer": _get("layer"),
            "role": _get("role"),
            "tags": _csv("tags"),
            "source": _get("source"),
            "summary": _get("summary"),
            "content_preview": _get("content_preview"),
            "emotional_intensity": _get("emotional_intensity"),
            "emotional_valence": _get("emotional_valence"),
            "emotional_labels": _csv("emotional_labels"),
            "cloud9_achieved": bool(_get("cloud9_achieved")),
            "created_at": _get("created_at"),
            "parent_id": _get("parent_id"),
            "related_ids": _csv("related_ids"),
        }

    def count_unloadable(self) -> int:
        """How many LIVE flat files cannot be parsed into a Memory.

        Scans, rather than reporting what this process happened to touch:
        `_unloadable_seen` only knows about files something already tried to
        read, and the whole failure mode is that nobody notices. Mirrors
        `PGVectorBackend.count_unparseable()`, which does the same for the
        derived store, so both halves of the system can be asked the same
        question.
        """
        bad = 0
        for layer in MemoryLayer:
            tier = self.base_path / layer.value
            if not tier.exists():
                continue
            for path in tier.glob("*.json"):
                try:
                    data = json.loads(path.read_text(encoding="utf-8"))
                    Memory.from_stored(data)
                except Exception:  # noqa: BLE001
                    bad += 1
        return bad

    def _load_json_memory(self, path: Path, *, context: str) -> Memory | None:
        """Parse one flat file into a Memory, COUNTING the ones that fail.

        The previous inline version was::

            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                return Memory.from_stored(data)
            except (json.JSONDecodeError, Exception):
                return None

        which made a CORRUPT file indistinguishable from an absent one. A
        memory that exists on disk and cannot be parsed simply vanished from
        `recall()`, `list_memories()` and `search_text()` with no exception, no
        log line and no counter anywhere, and `recall()` reported it to the MCP
        caller as "Memory not found", which is a factually wrong diagnosis
        that sends an operator looking for a deletion that never happened.

        The pg side already counts this exact failure (`count_unparseable`,
        surfaced as `unparseable_rows` in health). The flat and SQLite side
        never got the equivalent, which is the half that holds the SOURCE OF
        TRUTH. Returning None is still correct; doing it silently was not.
        """
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return Memory.from_stored(data)
        except Exception as exc:  # noqa: BLE001
            key = str(path)
            if key not in self._unloadable_seen:
                self._unloadable_seen.add(key)
                logger.warning(
                    "sqlite_backend.py: unloadable flat file (%s): %s: %s",
                    context,
                    path.name,
                    exc,
                )
            return None

    def _row_to_memory(self, row: sqlite3.Row) -> Memory | None:
        """Load the full Memory object from disk using the index path.

        Args:
            row: SQLite row with file_path.

        Returns:
            Optional[Memory]: Full memory object, or None if file missing.
        """
        path = Path(row["file_path"])
        if not path.exists():
            return None
        return self._load_json_memory(path, context="index row")

    def save(self, memory: Memory) -> str:
        """Persist a memory as JSON and update the index.

        The flat JSON file is written DURABLY first (atomic write + fsync via
        :func:`skmemory.atomic_io.atomic_write_text`) -- it is the source of
        truth. If that write fails or isn't durable, it raises and this
        method never reaches the index call below, so a memory can never end
        up indexed with no backing flat file (card: sqlite-only orphans,
        2026-10-16 -- a plain ``write_text`` only lands in the OS page cache,
        and an unclean shutdown can lose it while the SQLite commit for the
        same memory survives).

        If the flat write succeeds but the *index* update fails, the save
        still succeeds -- the memory is durably on disk and will be picked
        up by the next ``reindex()``.

        Args:
            memory: The Memory to store.

        Returns:
            str: The memory ID.

        Raises:
            OSError: If the flat file could not be durably written. The
                memory is NOT indexed in this case.
        """
        reseal_api_edit(self, memory)
        path = self._file_path(memory)
        assert_write_allowed(path)
        atomic_write_text(
            path,
            json.dumps(memory.model_dump(), indent=2, default=str),
        )
        self._index_memory(memory, path)  # non-fatal: degrades gracefully
        return memory.id

    def load(self, memory_id: str) -> Memory | None:
        """Load a memory by ID, using the index for fast lookup.

        Args:
            memory_id: The memory identifier.

        Returns:
            Optional[Memory]: The memory if found, None otherwise.
        """
        path = self._find_file(memory_id)
        if path is None:
            return None
        return self._load_json_memory(path, context=f"load({memory_id})")

    def delete(self, memory_id: str) -> bool:
        """Delete a memory file and its index entry.

        Args:
            memory_id: The memory identifier.

        Returns:
            bool: True if deleted, False if not found.
        """
        path = self._find_file(memory_id)

        try:
            conn = self._get_conn()
            conn.execute("DELETE FROM memories WHERE id = ?", (memory_id,))
            conn.commit()
        except sqlite3.Error as e:
            # Index removal failed, but the flat file (source of truth) is
            # deleted below. A later reindex will drop the stale row.
            logger.warning("sqlite_backend: index delete failed for %s: %s", memory_id, e)

        if path is None:
            return False
        if path.exists():
            path.unlink()
        return True

    @_resilient_read(list)
    def list_memories(
        self,
        layer: MemoryLayer | None = None,
        tags: list[str] | None = None,
        limit: int = 50,
        created_after: str | None = None,
        created_before: str | None = None,
        source: str | None = None,
        as_of: str | None = None,
    ) -> list[Memory]:
        """List memories using the index for filtering, loading full objects.

        Args:
            layer: Filter by memory layer (None = all layers).
            tags: Filter by tags (AND logic).
            limit: Maximum results.
            source: Filter by the memory's ``source`` field, applied in
                SQL before ``limit`` truncates the result.
            created_after: ISO 8601 timestamp lower bound (inclusive),
                applied in SQL before ``limit`` truncates the result. Pass
                this (with ``created_before``) instead of fetching the N
                most recent and filtering by date client-side -- that
                pattern silently returns nothing for a historical date
                range once the store holds more than ``limit`` memories
                (card: skmemory synthesis-silent-empty-on-historical-dates,
                2026-10-17).
            created_before: ISO 8601 timestamp upper bound (exclusive).
            as_of: Normalized UTC ISO instant; keep only memories valid then
                (``skmemory.validity``). None means no temporal filter.

        Returns:
            list[Memory]: Matching memories sorted newest first.
        """
        conn = self._get_conn()
        conditions = []
        params: list = []

        if layer:
            conditions.append("layer = ?")
            params.append(layer.value)

        if tags:
            for tag in tags:
                conditions.append("tags LIKE ?")
                params.append(f"%{tag}%")

        if source:
            conditions.append("source = ?")
            params.append(source)

        if created_after:
            # Bounds arrive as 'Z' (parse_time_window) while rows are stored
            # '+00:00', and '+' sorts before 'Z', so a row created exactly on the
            # bound was dropped. Normalize the bind to the stored form and read
            # a stored 'Z' as '+00:00'. Still an exact (microsecond) string
            # compare, so created_before paging cursors do not skip rows.
            conditions.append("replace(created_at, 'Z', '+00:00') >= ?")
            params.append(_norm_bound(created_after))

        if created_before:
            conditions.append("replace(created_at, 'Z', '+00:00') < ?")
            params.append(_norm_bound(created_before))

        if as_of:
            conditions.append(fts_local.as_of_sql(""))
            params.extend([as_of, as_of])

        where = " AND ".join(conditions) if conditions else "1=1"
        params.append(limit)

        rows = conn.execute(
            f"SELECT * FROM memories WHERE {where} ORDER BY created_at DESC LIMIT ?",
            params,
        ).fetchall()

        results = []
        for row in rows:
            mem = self._row_to_memory(row)
            if mem is not None:
                results.append(mem)
        return results

    @_resilient_read(list)
    def list_summaries(
        self,
        layer: MemoryLayer | None = None,
        tags: list[str] | None = None,
        limit: int = 50,
        min_intensity: float = 0.0,
        order_by: str = "created_at",
    ) -> list[dict]:
        """List memory summaries from the index only (no file I/O).

        This is the token-efficient path: returns lightweight dicts
        with title, summary, preview, and emotional data — no full content.
        Use this for agent context loading.

        Args:
            layer: Filter by memory layer.
            tags: Filter by tags (AND logic).
            limit: Maximum results.
            min_intensity: Minimum emotional intensity filter.
            order_by: Sort field ('created_at' or 'emotional_intensity').

        Returns:
            list[dict]: Lightweight memory summaries.
        """
        conn = self._get_conn()
        conditions = []
        params: list = []

        if layer:
            conditions.append("layer = ?")
            params.append(layer.value)

        if tags:
            for tag in tags:
                conditions.append("tags LIKE ?")
                params.append(f"%{tag}%")

        if min_intensity > 0:
            conditions.append("emotional_intensity >= ?")
            params.append(min_intensity)

        where = " AND ".join(conditions) if conditions else "1=1"

        if order_by == "recency_weighted_intensity":
            # Combine intensity with recency: recent high-intensity memories
            # score higher than old high-intensity ones.
            # julianday('now') - julianday(created_at) gives days ago.
            # Decay: halve the recency bonus every 7 days.
            order = (
                "(emotional_intensity + "
                "CASE WHEN julianday('now') - julianday(created_at) < 1 THEN 5.0 "
                "WHEN julianday('now') - julianday(created_at) < 3 THEN 3.0 "
                "WHEN julianday('now') - julianday(created_at) < 7 THEN 1.5 "
                "ELSE 0.0 END) DESC"
            )
        elif order_by == "recency_weighted":
            # Time-decay ranking: importance decays by layer-specific half-life
            order = (
                "(importance * POWER(0.5, CAST(julianday('now') - julianday(created_at) AS REAL) / "
                "CASE layer WHEN 'short-term' THEN 7 WHEN 'mid-term' THEN 30 ELSE 365 END)) DESC"
            )
        elif order_by == "emotional_intensity":
            order = "emotional_intensity DESC"
        else:
            order = "created_at DESC"

        params.append(limit)

        rows = conn.execute(
            f"SELECT * FROM memories WHERE {where} ORDER BY {order} LIMIT ?",
            params,
        ).fetchall()

        return [self._row_to_memory_summary(row) for row in rows]

    @_resilient_read(list)
    def search_text(self, query: str, limit: int = 10) -> list[Memory]:
        """Search memories using the SQLite index (title, summary, preview).

        For multi-word queries, tries AND first (all words must match).
        If AND returns nothing, falls back to OR (any word matches),
        ranked by how many query words each memory contains.

        Args:
            query: Search string.
            limit: Maximum results.

        Returns:
            list[Memory]: Matching memories.
        """
        conn = self._get_conn()
        words = query.split()

        if not words:
            return []

        cols = ["title", "summary", "content_preview", "tags"]

        def _word_clause(word: str) -> str:
            return "(" + " OR ".join(f"{c} LIKE ?" for c in cols) + ")"

        def _word_params(word: str) -> list[str]:
            pattern = f"%{word}%"
            return [pattern] * len(cols)

        # Try AND first: all words must match
        and_clauses = [_word_clause(w) for w in words]
        and_params: list[str] = []
        for w in words:
            and_params.extend(_word_params(w))
        and_params.append(str(limit))

        rows = conn.execute(
            f"""
            SELECT * FROM memories
            WHERE {" AND ".join(and_clauses)}
            ORDER BY created_at DESC
            LIMIT ?
            """,
            and_params,
        ).fetchall()

        if not rows and len(words) > 1:
            # Fall back to OR: any word matches, ranked by match count
            or_clauses = [_word_clause(w) for w in words]
            # Use SUM of CASE expressions to count matching words
            score_expr = " + ".join(
                f"CASE WHEN {_word_clause(w)} THEN 1 ELSE 0 END" for w in words
            )
            or_params: list[str] = []
            # params for WHERE (OR)
            for w in words:
                or_params.extend(_word_params(w))
            # params for ORDER BY score (same patterns again)
            for w in words:
                or_params.extend(_word_params(w))
            or_params.append(str(limit))

            rows = conn.execute(
                f"""
                SELECT * FROM memories
                WHERE {" OR ".join(or_clauses)}
                ORDER BY ({score_expr}) DESC, created_at DESC
                LIMIT ?
                """,
                or_params,
            ).fetchall()

        results = []
        for row in rows:
            mem = self._row_to_memory(row)
            if mem is not None:
                results.append(mem)
        return results

    @_resilient_read(list)
    def search_lexical_local(
        self,
        query: str,
        limit: int = 10,
        *,
        layer: str | None = None,
        tags: list[str] | None = None,
        source: str | None = None,
        context_tag: str | list[str] | None = None,
        as_of: str | None = None,
    ) -> list[Memory]:
        """bm25-ranked full-text search over title, content, summary and tags.

        Same filters as the pg arms (``tags`` AND, ``context_tag`` exact or
        any-of with ``[]`` failing closed). Returns [] when FTS is disabled
        (encrypted backend, or SQLite without FTS5). Rows not yet backfilled
        are not searchable; each call indexes a small time-bounded slice of
        them so an existing index.db converges without blocking open.
        """
        if not self._fts_ok:
            return []
        conn = self._get_conn()
        self._lazy_fts_backfill(conn)
        rows = fts_local.search_rows(
            conn,
            query,
            limit,
            layer=layer,
            tags=tags,
            source=source,
            context_tag=context_tag,
            as_of=as_of,
        )
        results = []
        for row in rows:
            mem = self._row_to_memory(row)
            if mem is not None:
                results.append(mem)
        return results

    def term_doc_freq(self, token: str) -> int:
        """Document frequency of ``token`` in the local FTS index (0 when FTS is off)."""
        if not self._fts_ok:
            return 0
        return fts_local.term_df(self._get_conn(), token)

    #: Seconds between anti-join rechecks once the index is fully backfilled.
    _FTS_RECHECK_S = 60.0
    #: Lock wait for the lazy backfill; it skips rather than stalling a search.
    _FTS_LAZY_LOCK_MS = 100

    def _lazy_fts_backfill(self, conn: sqlite3.Connection) -> None:
        import time

        now = time.monotonic()
        done_at = getattr(self, "_fts_complete_at", None)
        if done_at is not None and now - done_at < self._FTS_RECHECK_S:
            return
        try:
            budget = float(os.environ.get("SKMEMORY_FTS_LAZY_BACKFILL_S", "0.15"))
        except ValueError:
            budget = 0.15
        if budget <= 0:
            return
        try:
            conn.execute(f"PRAGMA busy_timeout={self._FTS_LAZY_LOCK_MS}")
            out = fts_local.backfill(conn, self._row_to_memory, budget_s=budget)
            self._fts_complete_at = now if out["complete"] else None
        except sqlite3.Error as e:
            # Another writer holds the lock (or the write failed): skip, the
            # search proceeds on whatever is already indexed.
            with contextlib.suppress(sqlite3.Error):
                conn.rollback()
            logger.debug("sqlite_backend: lazy fts backfill skipped: %s", e)
        finally:
            with contextlib.suppress(sqlite3.Error):
                conn.execute(f"PRAGMA busy_timeout={int(_BUSY_TIMEOUT_S * 1000)}")

    def fts_backfill(self, max_rows: int | None = None, budget_s: float | None = None) -> dict:
        """Explicitly index memories that have no FTS entry yet."""
        if not self._fts_ok:
            return {"enabled": False, "indexed": 0, "unloadable": 0, "complete": False}
        out = fts_local.backfill(
            self._get_conn(), self._row_to_memory, max_rows=max_rows, budget_s=budget_s
        )
        self._fts_complete_at = None
        return {"enabled": True, **out}

    def fts_status(self) -> dict:
        """FTS arm state: enabled flag plus indexed/total coverage."""
        if not self._fts_ok:
            return {"enabled": False}
        return {"enabled": True, **fts_local.coverage(self._get_conn())}

    @_resilient_read(list)
    def get_related(self, memory_id: str, depth: int = 1) -> list[dict]:
        """Get related memories by traversing related_ids (shallow graph).

        Args:
            memory_id: Starting memory ID.
            depth: How many hops to follow (1 = direct relations).

        Returns:
            list[dict]: Related memory summaries.
        """
        conn = self._get_conn()
        visited: set[str] = {memory_id}
        frontier: list[str] = []
        results: list[dict] = []

        # Reason: seed the frontier from the starting node's relationships
        row = conn.execute("SELECT * FROM memories WHERE id = ?", (memory_id,)).fetchone()
        if row is None:
            return results

        related = [r for r in row["related_ids"].split(",") if r]
        frontier.extend(r for r in related if r not in visited)
        if row["parent_id"] and row["parent_id"] not in visited:
            frontier.append(row["parent_id"])

        for _ in range(depth):
            next_frontier: list[str] = []
            for mid in frontier:
                if mid in visited:
                    continue
                visited.add(mid)

                neighbor = conn.execute("SELECT * FROM memories WHERE id = ?", (mid,)).fetchone()
                if neighbor is None:
                    continue

                results.append(self._row_to_memory_summary(neighbor))

                child_related = [r for r in neighbor["related_ids"].split(",") if r]
                next_frontier.extend(r for r in child_related if r not in visited)
                if neighbor["parent_id"] and neighbor["parent_id"] not in visited:
                    next_frontier.append(neighbor["parent_id"])

            frontier = next_frontier

        return results

    def list_backups(self, backup_dir: str | None = None) -> list[dict]:
        """List all skmemory backup files, sorted newest first.

        Args:
            backup_dir: Directory to scan. Defaults to
                ``<base_path>/../backups/``.

        Returns:
            list[dict]: Backup entries, newest first. Each entry has:
                ``path``, ``name``, ``size_bytes``, ``date``.
        """
        bdir = self.base_path.parent / "backups" if backup_dir is None else Path(backup_dir)

        if not bdir.exists():
            return []

        entries = []
        for f in sorted(bdir.glob("skmemory-backup-*.json"), reverse=True):
            entries.append(
                {
                    "path": str(f),
                    "name": f.name,
                    "size_bytes": f.stat().st_size,
                    "date": f.stem.replace("skmemory-backup-", ""),
                }
            )
        return entries

    def prune_backups(self, keep: int = 7, backup_dir: str | None = None) -> list[str]:
        """Delete oldest backups, retaining only the N most recent.

        Args:
            keep: Number of most-recent backups to keep (default: 7).
            backup_dir: Directory to prune. Defaults to
                ``<base_path>/../backups/``.

        Returns:
            list[str]: Paths of the deleted backup files.
        """
        backups = self.list_backups(backup_dir)
        to_delete = backups[keep:]  # list is already newest-first
        deleted: list[str] = []
        for entry in to_delete:
            try:
                Path(entry["path"]).unlink()
                deleted.append(entry["path"])
            except OSError:
                pass
        return deleted

    def export_all(self, output_path: str | None = None) -> str:
        """Export all memories as a single JSON file for backup.

        Reads every JSON file on disk and bundles them into one
        git-friendly backup. One file per day by default (overwrites
        same-day exports). When using the default backup directory,
        automatically prunes to keep the last 7 daily backups.

        Args:
            output_path: Where to write the backup. If None, uses
                ``~/.skcapstone/backups/skmemory-backup-YYYY-MM-DD.json``
                and triggers automatic rotation (keep last 7).

        Returns:
            str: Path to the written backup file.
        """
        from datetime import date as _date

        _auto_rotate = output_path is None

        if output_path is None:
            backup_dir = self.base_path.parent / "backups"
            backup_dir.mkdir(parents=True, exist_ok=True)
            output_path = str(backup_dir / f"skmemory-backup-{_date.today().isoformat()}.json")

        memories: list[dict] = []
        for layer in MemoryLayer:
            layer_dir = self.base_path / layer.value
            if not layer_dir.exists():
                continue
            for json_file in sorted(layer_dir.glob("*.json")):
                try:
                    data = json.loads(json_file.read_text(encoding="utf-8"))
                    memories.append(data)
                except (json.JSONDecodeError, Exception):
                    continue

        from datetime import datetime as _dt
        from datetime import timezone as _tz

        from .. import __version__

        payload = {
            "skmemory_version": __version__,
            "exported_at": _dt.now(_tz.utc).isoformat(),
            "memory_count": len(memories),
            "base_path": str(self.base_path),
            "memories": memories,
        }

        Path(output_path).write_text(json.dumps(payload, indent=2, default=str), encoding="utf-8")

        if _auto_rotate:
            self.prune_backups(keep=7)

        return output_path

    def import_backup(self, backup_path: str) -> int:
        """Restore memories from a JSON backup file.

        Each memory is written as a JSON file in its layer directory
        and re-indexed. Existing memories with the same ID are overwritten.

        Args:
            backup_path: Path to the backup JSON file.

        Returns:
            int: Number of memories restored.

        Raises:
            FileNotFoundError: If backup_path does not exist.
            ValueError: If the file is not a valid skmemory backup.
        """
        path = Path(backup_path)
        if not path.exists():
            raise FileNotFoundError(f"Backup not found: {backup_path}")

        data = json.loads(path.read_text(encoding="utf-8"))

        if "memories" not in data or not isinstance(data["memories"], list):
            raise ValueError("Invalid backup file: missing 'memories' array")

        #: Attempted and failed are tracked, not just succeeded. Returning
        #: only the success count let the CLI print "Restored 850 memories"
        #: for a backup of 1000 with no hint that 150 were dropped, which is
        #: the difference between a restore and a partial restore the operator
        #: never heard about. Exposed via `last_import_report`.
        attempted = len(data["memories"])
        skipped: list[str] = []
        count = 0
        for mem_data in data["memories"]:
            try:
                memory = Memory.from_stored(mem_data)
                file_path = self._file_path(memory)
                assert_write_allowed(file_path)
                # Durable flat write BEFORE indexing (card: sqlite-only
                # orphans, 2026-10-16). A raise here is caught below and the
                # memory is skipped entirely -- never indexed without its
                # flat file.
                atomic_write_text(
                    file_path,
                    json.dumps(memory.model_dump(), indent=2, default=str),
                )
                self._index_memory(memory, file_path)
                count += 1
            except Exception as e:
                logger.warning("sqlite_backend.py: %s", e)
                ref = str(mem_data.get("id") or mem_data.get("memory_id") or "<no id>")
                skipped.append(f"{ref}: {e}")
                continue

        self.last_import_report = {
            "attempted": attempted,
            "restored": count,
            "skipped": len(skipped),
            "skipped_detail": skipped[:20],
        }
        if skipped:
            logger.warning(
                "sqlite_backend.py: import_backup restored %d of %d, SKIPPED %d",
                count,
                attempted,
                len(skipped),
            )
        return count

    def export_orphans_to_flat(
        self,
        full_content_lookup: Callable[[str], str | None] | None = None,
        allow_preview_stubs: bool = False,
        full_record_lookup: Callable[[str], Memory | None] | None = None,
    ) -> dict:
        """Write any SQLite-only memories out as flat JSON files.

        SQLite-only = present in the index but with no flat .json file at
        ``base_path/<layer>/<id>.json`` (or 12-char shortform). Reconstructs
        each orphan from its SQLite row and writes a Memory JSON. SQLite
        only stores ``content_preview`` (~150 chars), not full content, so
        by default a recovered memory is lossy and carries
        ``metadata.recovered_from_sqlite_preview = True``.

        Args:
            full_content_lookup: Optional ``(memory_id) -> content | None``
                tried FIRST for each orphan, before falling back to the
                lossy preview (card: skmemory sqlite-only-orphans recovery
                follow-up, 2026-10-16 -- 23,525 rows on a laptop were
                materialized as truncated stubs even though the shared skmem-pg
                still held the full content for some of them, because this
                method had no way to ask it). Typically bound to the
                configured vector/pg backend's ``load()``. Its result is
                trusted as real full content only when it is non-empty, at
                least as long as the SQLite preview, and does NOT itself end
                in :data:`TRUNCATED_PREVIEW_SUFFIX` -- that last check
                matters because a reconcile run that already executed before
                a safety pause can have copied this SAME lossy stub into the
                fallback source, and a prefix/length check alone would
                wrongly call that "recovered". Any exception from the
                lookup, a ``None`` result, or a rejected candidate all fall
                back to the old lossy-preview behavior, and that fallback
                path logs a WARNING per id naming the orphan and its source
                -- a silent full-fleet loss must never be invisible again.

            full_record_lookup: Optional ``(memory_id) -> Memory | None``,
                preferred over ``full_content_lookup`` because it recovers the
                whole record rather than just its text. ``PGVectorBackend``
                stores each memory as JSON in its ``memory_json`` column and
                its ``load()`` already returns a parsed ``Memory``, so the
                metadata is there for the asking. Before this existed the
                store's lookup wrapper returned ``mem.content`` and threw the
                rest away, and this method then ASSIGNED metadata to two keys,
                so a successful rescue still silently dropped
                ``access_count``, ``soul_context`` and every caller-set key
                and reset ``importance`` to 0.5. Observed on a fleet node,
                2026-11-06: recovered records lost ``body``, ``type`` and
                ``urgency`` while keeping id, title and content, so nothing
                looked wrong. The same anti-laundering check as
                ``full_content_lookup`` applies to the record's content.

            allow_preview_stubs: When False (the default), an orphan with no
                full content is NOT written: it is counted in
                ``preview_only`` and its id listed in ``preview_only_ids``
                instead. Writing a truncated preview destroys the real
                content, so it has to be asked for and must never be what a
                caller gets by not thinking about it. ``sync`` and
                ``reindex`` always passed False; the default was True, which
                left ``export-flat`` (the one deliberately lossy rescue
                command) silently setting policy for anything new.

        An orphan whose flat file exists in ANY active tier (full or 12-char
        shortform name) is skipped, not just one in the tier its index row
        records. A memory promoted to another tier on another node used to
        read as an orphan here, and got a preview stub written into its old
        tier next to the real file: a full memory downgraded to a duplicate
        stub (2026-10-27).

        Safe: never overwrites a flat file; idempotent.

        Returns:
            dict: ``{"exported": N, "skipped": M, "errors": K,
            "recovered_full": F, "orphan_ids": [...], "preview_only": P,
            "preview_only_ids": [...], "tombstoned": T}``, where ``F`` is how
            many of the exported orphans got real full content from the
            record/content lookup rather than the lossy preview, and ``T`` is
            how many resurrections of deliberately forgotten memories were
            refused. ``T`` is counted apart from ``skipped`` so "nothing to
            do" stays distinguishable from "a forget was enforced".
        """
        from .file_backend import FileBackend

        conn = self._get_conn()
        rows = conn.execute(
            "SELECT id, title, layer, role, tags, source, source_ref, summary, "
            "content_preview, emotional_intensity, emotional_valence, "
            "emotional_labels, importance, parent_id, related_ids, "
            "created_at, updated_at FROM memories"
        ).fetchall()

        fb = FileBackend(base_path=str(self.base_path))
        stats = {
            "exported": 0,
            "skipped": 0,
            "errors": 0,
            "recovered_full": 0,
            "orphan_ids": [],
            "preview_only": 0,
            "preview_only_ids": [],
            "tombstoned": 0,
        }
        tier_dirs = [self.base_path / ml.value for ml in MemoryLayer]
        # Memories moved to the archive tree are intentional cold storage —
        # never resurrect them into an active tier as a truncated preview stub.
        archived_stems = self._archived_stems()
        # Deliberately forgotten ids. forget_cascade() writes these exactly so
        # a later rescue refuses to resurrect the memory, but nothing here ever
        # read one, so a delete could not hold in a replicated store: the flat
        # delete propagates, the peer index row becomes an orphan THERE, and
        # that peer next sync writes the file back and syncs it home. 2,387 of
        # 7,675 deletes returned that way (fleet node, 2026-11-06). Tombstones
        # live under the memory dir, so honouring them here makes a forget
        # stick on every node that syncs.
        tombstoned = load_tombstones(self.base_path)

        for row in rows:
            (
                memory_id,
                title,
                layer,
                role,
                tags,
                source,
                source_ref,
                summary,
                content_preview,
                e_intensity,
                e_valence,
                e_labels,
                importance,
                parent_id,
                related_ids,
                created_at,
                updated_at,
            ) = row

            short = memory_id[:12].replace("-", "")
            if any(
                (tier / f"{memory_id}.json").exists() or (tier / f"{short}.json").exists()
                for tier in tier_dirs
            ):
                stats["skipped"] += 1
                continue
            if memory_id in archived_stems or short in archived_stems:
                # Archived (cold storage); the full-content flat file already
                # lives under memory/archive/ — leave it there.
                stats["skipped"] += 1
                continue
            if memory_id in tombstoned or short in tombstoned:
                # Deliberately forgotten. Counted apart from "skipped" so an
                # operator can tell "nothing to do" from "a resurrection was
                # refused".
                stats["tombstoned"] += 1
                continue

            full_content = None
            recovered_metadata: dict | None = None
            if full_record_lookup is not None:
                try:
                    record = full_record_lookup(memory_id)
                except Exception as e:
                    logger.warning(
                        "sqlite_backend.py: full-record lookup raised for orphan "
                        "%s (source=%s): %s -- falling back to truncated preview",
                        memory_id,
                        source or "unknown",
                        e,
                    )
                    record = None
                if record is not None:
                    candidate = record.content or ""
                    if (
                        candidate
                        and not candidate.endswith(TRUNCATED_PREVIEW_SUFFIX)
                        and len(candidate) >= len(content_preview or "")
                    ):
                        full_content = candidate
                        recovered_metadata = dict(record.metadata or {})
            if full_content is None and full_content_lookup is not None:
                try:
                    candidate = full_content_lookup(memory_id)
                except Exception as e:
                    logger.warning(
                        "sqlite_backend.py: full-content lookup raised for orphan "
                        "%s (source=%s): %s -- falling back to truncated preview",
                        memory_id,
                        source or "unknown",
                        e,
                    )
                    candidate = None
                if (
                    candidate
                    and not candidate.endswith(TRUNCATED_PREVIEW_SUFFIX)
                    and len(candidate) >= len(content_preview or "")
                ):
                    full_content = candidate

            if full_content is None and not allow_preview_stubs:
                stats["preview_only"] += 1
                stats["preview_only_ids"].append(memory_id)
                continue

            if full_content is not None:
                content = full_content
                # Merge, never assign: whatever the recovery source held is
                # the only copy of it left, and the index row has no metadata
                # column to rebuild it from. The row's importance is a
                # fallback for when the record carries none, not an override.
                metadata = dict(recovered_metadata or {})
                metadata["recovered_from_pg_fallback"] = True
                metadata.setdefault("importance", importance or 0.5)
            else:
                content = (content_preview or "") + TRUNCATED_PREVIEW_SUFFIX
                metadata = {
                    STUB_METADATA_KEY: True,
                    "importance": importance or 0.5,
                }
                logger.warning(
                    "sqlite_backend.py: no full-content fallback for orphan %s "
                    "(source=%s) -- writing a TRUNCATED %d-char SQLite preview, "
                    "original content is LOST",
                    memory_id,
                    source or "unknown",
                    len(content_preview or ""),
                )

            try:
                mem = Memory(
                    id=memory_id,
                    title=title or "Recovered memory",
                    content=content,
                    summary=summary or "",
                    layer=layer,
                    role=role or "general",
                    tags=[t for t in (tags or "").split(",") if t.strip()],
                    source=source or "manual",
                    source_ref=source_ref or "",
                    emotional={
                        "intensity": e_intensity or 0.0,
                        "valence": e_valence or 0.0,
                        "labels": [lbl for lbl in (e_labels or "").split(",") if lbl.strip()],
                    },
                    related_ids=[r for r in (related_ids or "").split(",") if r.strip()],
                    parent_id=parent_id or None,
                    created_at=created_at,
                    updated_at=updated_at,
                    metadata=metadata,
                )
                fb.save(mem)
                stats["exported"] += 1
                stats["orphan_ids"].append(memory_id)
                if full_content is not None:
                    stats["recovered_full"] += 1
            except Exception as e:
                logger.warning("sqlite_backend.py: %s", e)
                stats["errors"] += 1

        return stats

    def reindex(
        self,
        force: bool = False,
        allow_preview_stubs: bool = False,
        full_content_lookup: Callable[[str], str | None] | None = None,
        full_record_lookup: Callable[[str], Memory | None] | None = None,
        incremental: bool = False,
    ) -> int:
        """Rebuild the entire index from JSON files on disk.

        Deletes the index rows, then re-reads flat files.

        Safety: by default, ``export_orphans_to_flat()`` runs first so
        SQLite-only entries survive the rebuild: those with full content
        (via ``full_content_lookup``) are written to disk, and those with
        only the lossy preview KEEP their index row rather than being
        written out as a truncated stub (unless ``allow_preview_stubs``).
        A reindex never writes lossy content into the flat tier by default.
        Pass ``force=True`` to skip all of that (the old destructive
        behavior: every SQLite-only row is dropped).

        Use this after manual file edits or migration from FileBackend.

        Args:
            force: If True, skip orphan export before rebuilding.
            allow_preview_stubs: Materialize preview-only orphans as stubs.
            full_content_lookup: Passed to :meth:`export_orphans_to_flat`.
            incremental: Keep the index rows and rewrite only the ones whose
                flat file differs from them, then drop rows with no flat file.
                Same end state as a full rebuild, without deleting and
                re-inserting every row and its FTS entry. ``skmemory sync``
                uses this: a full rebuild per hourly run wrote about 10 GB
                into ``index.db-wal`` for a 51k-memory agent, and with a
                reader pinned the WAL grew to 13.2 GB (noroc2027, 2026-12-06).

        Returns:
            int: Number of memories indexed.
        """
        keep: list[str] = []
        if not force:
            orphan_stats = self.export_orphans_to_flat(
                full_content_lookup=full_content_lookup,
                allow_preview_stubs=allow_preview_stubs,
                full_record_lookup=full_record_lookup,
            )
            keep = list(orphan_stats.get("preview_only_ids") or [])

        if incremental:
            return self._reindex_incremental(keep)

        usage = self._snapshot_and_clear(keep)

        count = 0
        for layer in MemoryLayer:
            layer_dir = self.base_path / layer.value
            if not layer_dir.exists():
                continue
            for json_file in layer_dir.glob("*.json"):
                if is_hidden_conflict_copy(json_file, self.base_path):
                    continue  # never let a stale conflict copy overwrite the canonical row
                try:
                    data = json.loads(json_file.read_text(encoding="utf-8"))
                    memory = Memory.from_stored(data)
                    self._index_memory(memory, json_file)
                    count += 1
                except (json.JSONDecodeError, Exception):
                    continue

        self._restore_usage(usage)
        return count

    def _iter_flat_memories(self):
        """Yield ``(memory, path)`` for every readable flat file in the active tiers."""
        for layer in MemoryLayer:
            layer_dir = self.base_path / layer.value
            if not layer_dir.exists():
                continue
            for json_file in layer_dir.glob("*.json"):
                if is_hidden_conflict_copy(json_file, self.base_path):
                    continue  # never let a stale conflict copy overwrite the canonical row
                try:
                    data = json.loads(json_file.read_text(encoding="utf-8"))
                    yield Memory.from_stored(data), json_file
                except Exception:
                    continue

    def _reindex_incremental(self, keep: Sequence[str] = ()) -> int:
        """Bring the index in line with the flat files, writing only what differs.

        A row is rewritten when any column ``_index_memory`` writes differs
        from the flat file, or (with FTS on) when its FTS entry is missing or
        was built from other content. Rows with no flat file are deleted,
        except ``keep`` (preview-only orphans). Usage columns are never
        touched, so there is nothing to snapshot or restore.
        """
        conn = self._get_conn()
        cols = ", ".join(_INDEX_COLUMNS[1:])
        existing = {
            r[0]: tuple(r[1:]) for r in conn.execute(f"SELECT id, {cols} FROM memories").fetchall()
        }
        fts: dict[str, tuple[str, str]] = {}
        if self._fts_ok:
            fts = {
                r[0]: (r[1], r[2])
                for r in conn.execute(
                    "SELECT id, content_hash, context_tag FROM fts_meta"
                ).fetchall()
            }
        wal_guard.finish_read(conn)

        seen: set[str] = set()
        count = rewritten = 0
        for memory, json_file in self._iter_flat_memories():
            seen.add(memory.id)
            count += 1
            values = self._index_values(memory, json_file)
            row_same = existing.get(memory.id) == values[1:-1]
            fts_same = not self._fts_ok or fts.get(memory.id) == (
                values[_HASH_POS],
                getattr(memory, "context_tag", "") or "",
            )
            if row_same and fts_same:
                continue
            self._index_memory(memory, json_file)
            rewritten += 1

        kept = set(keep)
        stale = [i for i in existing if i not in seen and i not in kept]
        if stale:
            try:
                for i in range(0, len(stale), self._BUMP_CHUNK):
                    chunk = stale[i : i + self._BUMP_CHUNK]
                    marks = ",".join("?" * len(chunk))
                    conn.execute(f"DELETE FROM memories WHERE id IN ({marks})", chunk)
                conn.commit()
            except sqlite3.Error as e:
                conn.rollback()
                logger.warning("sqlite_backend: incremental reindex prune failed: %s", e)
        logger.info(
            "sqlite_backend: incremental reindex: %d flat, %d rewritten, %d pruned",
            count,
            rewritten,
            len(stale),
        )
        return count

    def stats(self) -> dict:
        """Get index statistics.

        Returns:
            dict: Counts by layer, total, and index size.
        """
        conn = self._get_conn()

        total = conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0]

        layer_counts = {}
        for layer in MemoryLayer:
            count = conn.execute(
                "SELECT COUNT(*) FROM memories WHERE layer = ?",
                (layer.value,),
            ).fetchone()[0]
            layer_counts[layer.value] = count

        db_size = self._db_path.stat().st_size if self._db_path.exists() else 0

        return {
            "total": total,
            "by_layer": layer_counts,
            "index_size_bytes": db_size,
            "index_path": str(self._db_path),
        }

    def _archived_stems(self) -> set[str]:
        """Stems (filename without .json) of all memories in the archive tree.

        The memory promoter (skcapstone.memory_promoter) moves aged/duplicate
        memories out of the active tiers into ``memory/archive/`` and
        ``memory/archive/deduped/``. Those are intentional cold storage, NOT
        orphans — so drift/orphan accounting must recognize them. Returns both
        the full-uuid stem and the 12-char shortform for each archived file.
        """
        stems: set[str] = set()
        archive_root = self.base_path / "archive"
        if not archive_root.exists():
            return stems
        for f in archive_root.rglob("*.json"):
            stems.add(f.stem)
        return stems

    def flat_id_set(self) -> set[str]:
        """IDs (filename stems) of every flat JSON file across active tiers.

        Used as the ground truth set when checking a DERIVED store (e.g.
        skmem-pg) for pg-only rows: anything in that store's id set but not
        in this one is a row with no backing flat file, same shape as a
        sqlite_only orphan. Does not include the archive tree (intentional
        cold storage, not an active-tier id).

        Returns:
            set[str]: Flat-file id stems.
        """
        flat_ids: set[str] = set()
        for layer in MemoryLayer:
            tier = self.base_path / layer.value
            if not tier.exists():
                continue
            for f in tier.glob("*.json"):
                flat_ids.add(f.stem)
        return flat_ids

    def drift_check(self) -> dict:
        """Compare SQLite row count vs. flat-file count per layer.

        Returns counts and the drift directions:
            sqlite_only — rows whose flat file is truly gone (not in a tier and
                not in the archive tree); recoverable via export_orphans_to_flat.
            flat_only   — flat files whose id is not indexed in SQLite
                (recoverable via reindex).
            archived    — rows whose flat file has been moved to memory/archive/
                (intentional cold storage; NOT drift).

        Returns:
            dict: ``{"in_sync": bool, "sqlite_total", "flat_total",
                    "sqlite_only", "flat_only", "archived", "by_layer": {...}}``.
        """
        conn = self._get_conn()
        sqlite_ids: set[str] = set()
        sqlite_orphans = 0
        archived = 0
        archived_stems = self._archived_stems()
        by_layer = {ml.value: {"sqlite": 0, "flat": 0} for ml in MemoryLayer}

        for memory_id, layer, file_path in conn.execute(
            "SELECT id, layer, file_path FROM memories"
        ):
            sqlite_ids.add(memory_id)
            if layer in by_layer:
                by_layer[layer]["sqlite"] += 1
            if not Path(file_path).exists():
                # Also tolerate the 12-char shortform path
                short = memory_id[:12].replace("-", "")
                if (self.base_path / layer / f"{short}.json").exists():
                    continue
                # Moved to the archive tree ⇒ cold storage, not an orphan.
                if memory_id in archived_stems or short in archived_stems:
                    archived += 1
                else:
                    sqlite_orphans += 1

        flat_ids: set[str] = set()
        # A tier directory that is MISSING is reported, not skipped. Skipping it
        # meant a whole layer could vanish (never synced onto a fresh node, a
        # stalled Syncthing folder, a bad mount, an exclusion rule) and drift
        # stayed `in_sync: True` with every count at zero, because a tier with
        # no index rows and no files looks exactly like a tier that is simply
        # empty. Confirmed 2026-10-20: deleting `long-term/` outright produced
        # `in_sync: True`. An empty tier is normal; an ABSENT one is not.
        missing_tiers: list[str] = []
        for layer in MemoryLayer:
            tier = self.base_path / layer.value
            if not tier.exists():
                missing_tiers.append(layer.value)
                by_layer[layer.value]["present"] = False
                continue
            by_layer[layer.value]["present"] = True
            for f in tier.glob("*.json"):
                flat_ids.add(f.stem)
                by_layer[layer.value]["flat"] += 1

        # flat_only = files whose stem isn't in SQLite (allow shortform → fullform match)
        sqlite_short = {sid[:12].replace("-", "") for sid in sqlite_ids}
        # Both directions: a row may store the shortform while the file carries
        # the full uuid (or the reverse). Either is the same memory, not drift.
        flat_only = sum(
            1
            for stem in flat_ids
            if stem not in sqlite_ids
            and stem not in sqlite_short
            and stem[:12].replace("-", "") not in sqlite_ids
        )

        return {
            "in_sync": sqlite_orphans == 0 and flat_only == 0 and not missing_tiers,
            "sqlite_total": len(sqlite_ids),
            "flat_total": len(flat_ids),
            "sqlite_only": sqlite_orphans,
            "flat_only": flat_only,
            "archived": archived,
            "missing_tiers": missing_tiers,
            "by_layer": by_layer,
            "conflict_copies": scan_conflict_copies(self.base_path),
        }

    def prune_archived(self) -> int:
        """Delete index rows for memories that have been moved to archive/.

        The memory promoter moves aged/duplicate memories into the archive tree
        and removes them from the active store. Their SQLite index rows point at
        a now-nonexistent tier path — cold storage should not appear in the
        active index. This deletes exactly those rows (a row is only pruned when
        its flat file is absent from its tier *and* its id is present in the
        archive tree), leaving genuinely-missing orphans untouched.

        Returns:
            int: Number of stale archived rows removed from the index.
        """
        conn = self._get_conn()
        archived_stems = self._archived_stems()
        if not archived_stems:
            return 0

        to_delete: list[str] = []
        for memory_id, layer, file_path in conn.execute(
            "SELECT id, layer, file_path FROM memories"
        ):
            if Path(file_path).exists():
                continue
            short = memory_id[:12].replace("-", "")
            if (self.base_path / layer / f"{short}.json").exists():
                continue
            if memory_id in archived_stems or short in archived_stems:
                to_delete.append(memory_id)

        for mid in to_delete:
            conn.execute("DELETE FROM memories WHERE id = ?", (mid,))
        if to_delete:
            conn.commit()
        return len(to_delete)

    def health_check(self) -> dict:
        """Check SQLite backend health.

        Returns:
            dict: Status with path, counts, index info, and drift summary.
        """
        try:
            s = self.stats()
            drift = self.drift_check()
            unloadable = self.count_unloadable()
            wal = wal_guard.wal_status(self._db_path)
            wal_guard.maybe_checkpoint(self._get_conn(), str(self._db_path))
            return {
                "ok": unloadable == 0 and wal["wal_ok"],
                "wal": wal,
                "backend": "SQLiteBackend",
                "base_path": str(self.base_path),
                "total_memories": s["total"],
                "by_layer": s["by_layer"],
                "index_size_bytes": s["index_size_bytes"],
                "fts": self.fts_status(),
                "sync": {
                    "in_sync": drift["in_sync"],
                    "sqlite_only": drift["sqlite_only"],
                    "flat_only": drift["flat_only"],
                    # Forwarded, not recomputed. drift_check() already found
                    # these; omitting them here is what let the signal die on
                    # the way up to MemoryStore.health().
                    "missing_tiers": drift.get("missing_tiers", []),
                    # A flat file that exists and cannot be parsed is neither
                    # in_sync nor absent. The pg side has counted this since
                    # the malformed-row fix; the source of truth had no
                    # equivalent until now.
                    "unloadable": unloadable,
                    "hint": (
                        None
                        if drift["in_sync"]
                        else (
                            f"Missing tier directories: {', '.join(drift['missing_tiers'])}. "
                            "A tier that never synced is not an empty tier."
                            if drift.get("missing_tiers")
                            else "Run `skmemory sync` to reconcile."
                        )
                    ),
                },
            }
        except Exception as e:
            logger.warning("sqlite_backend.py: %s", e)
            return {
                "ok": False,
                "backend": "SQLiteBackend",
                "error": str(e),
            }

    def ids_superseding(self, memory_id: str) -> list[str]:
        """Ids of records whose ``supersedes_id`` is ``memory_id``, oldest first."""
        try:
            rows = (
                self._get_conn()
                .execute(
                    "SELECT id FROM memories WHERE supersedes_id = ? ORDER BY created_at, id",
                    (memory_id,),
                )
                .fetchall()
            )
            return [r[0] for r in rows]
        except sqlite3.Error as exc:
            logger.warning("ids_superseding failed: %s", type(exc).__name__)
            return []

    def find_by_content_hash(self, content_hash: str) -> Memory | None:
        """Find an existing memory by content hash. Returns None if not found."""
        try:
            conn = self._get_conn()
            cursor = conn.execute(
                "SELECT file_path FROM memories WHERE content_hash = ? LIMIT 1", (content_hash,)
            )
            row = cursor.fetchone()
            if not row:
                return None
            # Load the full memory from its flat file
            file_path = Path(row[0])
            if file_path.exists():
                return Memory.from_stored_json(file_path.read_text())
        except Exception as e:
            logger.warning("find_by_content_hash failed: %s", e)
        return None

    def record_sync_failure(self, memory_id: str, backend: str, error: str):
        """Record a sync failure for a memory to a backend."""
        conn = self._get_conn()
        conn.execute(
            "INSERT INTO sync_failures (memory_id, backend, error, failed_at, retry_count) VALUES (?, ?, ?, ?, 0)",
            (memory_id, backend, error, datetime.utcnow().isoformat()),
        )
        conn.commit()

    def get_sync_failures(self, backend: str | None = None, limit: int = 100) -> list[dict]:
        """Get sync failures, optionally filtered by backend."""
        conn = self._get_conn()
        if backend:
            cursor = conn.execute(
                "SELECT memory_id, backend, error, failed_at, retry_count FROM sync_failures WHERE backend = ? ORDER BY failed_at DESC LIMIT ?",
                (backend, limit),
            )
        else:
            cursor = conn.execute(
                "SELECT memory_id, backend, error, failed_at, retry_count FROM sync_failures ORDER BY failed_at DESC LIMIT ?",
                (limit,),
            )
        return [
            {
                "memory_id": r[0],
                "backend": r[1],
                "error": r[2],
                "failed_at": r[3],
                "retry_count": r[4],
            }
            for r in cursor.fetchall()
        ]

    def clear_sync_failure(self, memory_id: str, backend: str):
        """Clear a sync failure record after successful sync."""
        conn = self._get_conn()
        conn.execute(
            "DELETE FROM sync_failures WHERE memory_id = ? AND backend = ?", (memory_id, backend)
        )
        conn.commit()

    def close(self) -> None:
        """Close the database connection."""
        self._conn_gen += 1
        if self._conn:
            self._conn.close()
            self._conn = None
