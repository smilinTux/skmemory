"""
PGVector: semantic + hybrid memory search backend (Postgres + pgvector).

Shared-tier vector backend (the only one: ChromaDB and Qdrant skvector are retired). The embedding
store is a DERIVED, per-node rebuildable cache (same class as the SQLite
index.db), NOT a replicated system of record:
  - Source of truth = the Syncthing-synced flat JSON memory files. `memories`
    rows (content + embedding) are rebuilt from them by skmem_reconcile.py
    (idempotent, agent-scoped). Embeddings are a deterministic function of the
    flat content + the mxbai model, so any node can regenerate them locally.
  - Topology: each node runs its OWN writable skmem-pg on localhost. Agents point
    only at localhost (SKMEMORY_PG_DSN). No streaming/logical replication, no
    remote primary, no failover. A node stays self-sufficient, and DR is covered
    by rebuild-from-flat plus the Syncthing-synced pg dumps.
  - Embedding: HTTP endpoint (default the local Ollama mxbai-embed-large server) so
    the model is served once per host, not loaded in every skmemory process. Inject
    your own via `embed_fn`, or override SKMEMORY_EMBED_URL / SKMEMORY_EMBED_MODEL.
    The embed server runs on a GPU box whose VRAM can flap, so a comma-separated
    SKMEMORY_EMBED_URLS lets a node fail over to a secondary endpoint. Each endpoint
    call is bounded by a short, configurable timeout (SKMEMORY_EMBED_TIMEOUT, with a
    tighter SKMEMORY_EMBED_CONNECT_TIMEOUT) so a wedged backend is abandoned in
    seconds and failover proceeds, instead of hanging a save for timeout * N-endpoints
    during a GPU/driver outage. Whatever the endpoint, the write path NEVER stores a
    NULL/empty/zero vector: if every endpoint is down it raises EmbeddingUnavailable
    rather than silently poisoning recall with an unsearchable row.

1024-dim vector space (mxbai-embed-large) -> drop-in with the existing schema.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import threading
import time
import urllib.parse
from collections.abc import Callable
from dataclasses import dataclass

from ..embed_text import embed_text
from ..invalid_records import payload_memory_id, require_memory_id
from ..models import Memory, MemoryLayer
from ..pytest_guard import assert_pg_write_allowed
from ..query_sanitizer import sanitize_query
from ..stub_markers import is_stub_payload
from ..validity import valid_at
from .base import BaseBackend
from .sqlite_backend import CONTENT_PREVIEW_LENGTH

logger = logging.getLogger(__name__)

# Hosts that satisfy the per-node architecture: this node's own loopback.
# An empty hostname (e.g. a malformed/unparsable DSN) is left alone here;
# it will fail loudly on connect instead, which is a separate, existing
# failure mode this guard does not need to duplicate.
_LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1", ""}


class RemotePgDsnRefused(RuntimeError):
    """Raised when ``SKMEMORY_PG_REMOTE_STRICT`` is set and the configured
    DSN targets a non-loopback host, violating the per-node pg
    architecture (card: prb-6f069c5e / skmemory sqlite-only-orphans)."""


def _dsn_host(dsn: str) -> str:
    """Best-effort hostname extraction from a postgres DSN/URI.

    Args:
        dsn: A ``postgresql://user:pass@host:port/db`` style DSN.

    Returns:
        str: The lowercased hostname, or ``""`` if it could not be parsed.
    """
    try:
        parsed = urllib.parse.urlsplit(dsn)
        return (parsed.hostname or "").lower()
    except ValueError:
        return ""


def _check_dsn_is_local(dsn: str) -> None:
    """Warn loudly (or raise) when ``dsn`` targets a non-loopback host.

    skmem-pg is per-node by design: each node runs its OWN writable
    Postgres and every agent on it is meant to point at ``localhost``
    (see this module's docstring). prb-6f069c5e's own remediation plan
    found exactly the violation this guards against: every agent's
    SYNCED ``skmemory.yaml`` had hardcoded
    ``pgvector_dsn=<one node's address>:5432``, making that node a single point of
    failure the per-node architecture was supposed to retire, and the
    laptop had no local pg at all for most of the 2026-10-16 incident's
    window (card: skmemory sqlite-only-orphans). This does not re-verify
    that incident; it is a standing guard against a synced config or env
    file silently re-pointing a node at another node's pg again, with
    nobody noticing until something breaks.

    Args:
        dsn: The DSN this backend is about to connect with.

    Raises:
        RemotePgDsnRefused: If ``SKMEMORY_PG_REMOTE_STRICT`` is truthy, the
            host is non-loopback, and ``SKMEMORY_PG_ALLOW_REMOTE`` was not
            also set (that explicit allow always wins over strict mode).
    """
    host = _dsn_host(dsn)
    if host in _LOOPBACK_HOSTS:
        return

    allowed = os.environ.get("SKMEMORY_PG_ALLOW_REMOTE", "").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )
    if allowed:
        return

    message = (
        f"skmem-pg is per-node by design (card: prb-6f069c5e); this DSN targets "
        f"a NON-LOOPBACK host ({host!r}), meaning it points at another node's "
        f"pg instead of this node's own. Point SKMEMORY_PG_DSN at localhost, or "
        f"set SKMEMORY_PG_ALLOW_REMOTE=1 if this is a deliberate, audited "
        f"exception."
    )
    strict = os.environ.get("SKMEMORY_PG_REMOTE_STRICT", "").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )
    if strict:
        raise RemotePgDsnRefused(message)
    logger.warning("pgvector_backend: %s", message)


class StubOverwriteRefused(RuntimeError):
    """Raised when a save() would plant stub-recovered content into skmem-pg,
    or would replace a longer existing row with a shorter one, without an
    explicit ``force=True`` override.

    Root cause (card: skmemory sqlite-only-orphans, 2026-10-16): a flat->pg
    reconcile run laundered 373 rescued SQLite-preview stubs directly into
    skmem-pg because nothing checked for this before. See
    ``docs/postmortems/2026-10-16-sqlite-only-orphans.md``.
    """


# skmem-pg is a LOCAL, per-node writable Postgres. The embedding store is a
# derived, rebuildable cache (same class as index.db): `memories` are rebuilt
# from the Syncthing-synced flat JSON via skmem_reconcile.py, `docs` from the
# wiki via skingest. It is NOT streaming-replicated and is NOT a remote primary.
# Default to the node-local writable port; `SKMEMORY_PG_DSN` overrides per node.
# (Was :5433, the retired standby port, which made an unconfigured node target
# a read-only replica where every save()/delete() raised.)
# No password here: without SKMEMORY_PG_DSN, libpq uses PGPASSWORD or ~/.pgpass, and an
# unconfigured node fails to authenticate instead of trying a published default.
DEFAULT_DSN = os.environ.get("SKMEMORY_PG_DSN", "postgresql://postgres@localhost:5432/skmemory")
DEFAULT_EMBED_URL = os.environ.get("SKMEMORY_EMBED_URL", "http://localhost:11434/api/embed")
DEFAULT_EMBED_MODEL = os.environ.get("SKMEMORY_EMBED_MODEL", "mxbai-embed-large")
VECTOR_DIM = 1024
#: pgvector's ef_search default is 40; see PGVectorBackend._tune_search_session.
DEFAULT_HNSW_EF_SEARCH = 200
DEFAULT_HNSW_ITERATIVE_SCAN = "relaxed_order"
#: hnsw.max_scan_tuples bound on an iterative scan (pgvector's own default is 20000).
DEFAULT_HNSW_MAX_SCAN_TUPLES = 10000


def hnsw_max_scan_tuples() -> int | None:
    """``hnsw.max_scan_tuples`` from ``SKMEMORY_HNSW_MAX_SCAN_TUPLES`` (0 skips).

    Garbage falls back to the default; ``None`` means "leave it alone".
    """
    raw = os.environ.get("SKMEMORY_HNSW_MAX_SCAN_TUPLES", str(DEFAULT_HNSW_MAX_SCAN_TUPLES))
    try:
        n = int(raw.strip())
    except ValueError:
        logger.warning("ignoring non-integer SKMEMORY_HNSW_MAX_SCAN_TUPLES=%r", raw)
        n = DEFAULT_HNSW_MAX_SCAN_TUPLES
    return n if n >= 1 else None


def knn_sql(cols: str, where: str, table: str = "memories") -> str:
    """Nearest-neighbour SELECT whose output is exactly ordered by distance.

    ``hnsw.iterative_scan = relaxed_order`` may hand rows back slightly out of
    order, so the index scan runs inside a materialised CTE (kept from being
    inlined, which would let the planner drop the re-sort) and the outer query
    sorts by the real distance. Parameters, in order: query vector, the
    ``where`` parameters, query vector, limit. The distance is exposed as ``_d``.
    """
    return (
        f"WITH knn AS MATERIALIZED (SELECT {cols}, embedding <=> %s::vector AS _d "
        f"FROM {table} WHERE {where} ORDER BY embedding <=> %s::vector LIMIT %s) "
        f"SELECT {cols}, _d FROM knn ORDER BY _d"
    )


def hnsw_query_settings(limit: int) -> tuple[int | None, str | None]:
    """Per-query ``(ef_search, iterative_scan)`` for a filtered kNN of ``limit`` rows.

    ``ef_search`` is never below ``limit`` (HNSW hands back at most ``ef_search``
    candidates before the WHERE clause runs, so a LIMIT above it can never be
    filled) and is capped at pgvector's 1000. ``None`` means "leave it alone".
    ``SKMEMORY_HNSW_EF_SEARCH`` (0 skips) and ``SKMEMORY_HNSW_ITERATIVE_SCAN``
    (``off``, ``strict_order``, ``relaxed_order``) override the defaults.
    """
    raw = os.environ.get("SKMEMORY_HNSW_EF_SEARCH", str(DEFAULT_HNSW_EF_SEARCH)).strip()
    try:
        ef: int | None = int(raw)
    except ValueError:
        logger.warning("ignoring non-integer SKMEMORY_HNSW_EF_SEARCH=%r", raw)
        ef = DEFAULT_HNSW_EF_SEARCH
    ef = None if ef is None or ef < 1 else min(1000, max(ef, int(limit)))
    mode = (
        os.environ.get("SKMEMORY_HNSW_ITERATIVE_SCAN", DEFAULT_HNSW_ITERATIVE_SCAN)
        .strip()
        .casefold()
    )
    return ef, (mode if mode in ("off", "strict_order", "relaxed_order") else None)


def knn_fetch(conn, sql: str, params: list, limit: int) -> list:
    """Run a kNN ``sql`` with HNSW settings applied ``SET LOCAL`` to this query only.

    The settings live and die inside one transaction, so a pooled or injected
    connection is never left tuned. ``plan_cache_mode`` is forced to custom plans for the
    same reason: a cached generic plan for this statement is an exact scan. A connection without ``transaction()`` (a
    test fake) just runs the query. ``hnsw.iterative_scan`` needs pgvector 0.8+;
    it runs in its own savepoint so an older server cannot abort the query.
    """
    tx = getattr(conn, "transaction", None)
    if tx is None:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            return cur.fetchall()
    ef, mode = hnsw_query_settings(limit)
    with tx(), conn.cursor() as cur:
        # psycopg prepares a statement after its 5th run on a connection, and a
        # few runs later Postgres swaps the prepared kNN to a GENERIC plan, which
        # cannot order by distance to an unknown vector, so it drops the HNSW
        # index for an exact scan: about 100x slower (5 ms to 500 ms on lumina)
        # and a different top 25, so the same query changed its answer once a
        # connection got old. A custom plan per run keeps the index every time.
        cur.execute("SELECT set_config('plan_cache_mode', 'force_custom_plan', true)")
        if ef is not None:
            cur.execute("SELECT set_config('hnsw.ef_search', %s, true)", (str(ef),))
        if mode is not None:
            try:
                with tx():
                    cur.execute("SELECT set_config('hnsw.iterative_scan', %s, true)", (mode,))
            except Exception as exc:  # noqa: BLE001 - pgvector < 0.8
                logger.warning("could not set hnsw.iterative_scan for this query: %s", exc)
        max_scan = hnsw_max_scan_tuples()
        if max_scan is not None and mode not in (None, "off"):
            try:
                with tx():
                    cur.execute(
                        "SELECT set_config('hnsw.max_scan_tuples', %s, true)", (str(max_scan),)
                    )
            except Exception as exc:  # noqa: BLE001 - pgvector < 0.8
                logger.warning("could not set hnsw.max_scan_tuples for this query: %s", exc)
        cur.execute(sql, params)
        return cur.fetchall()


def _parse_float_env(name: str, default: float) -> float:
    """Read a positive float env var, falling back to ``default`` on missing/garbage.

    A bad value (empty, non-numeric, <= 0) must never silently become 0 (which
    httpx treats as "fail immediately") nor crash import; we log and use the
    default so a typo in one node's env can't wedge memory writes fleet-wide.
    """
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        val = float(raw)
    except ValueError:
        logger.warning("%s=%r is not a number; using default %s", name, raw, default)
        return default
    if val <= 0:
        logger.warning("%s=%r must be > 0; using default %s", name, raw, default)
        return default
    return val


# Per-endpoint embed timeout. The embed server sits on a GPU box whose driver/VRAM
# can flap (NVML "Driver/library version mismatch" wedges the process), so a
# hardcoded long timeout meant a save could hang timeout * N-endpoints -> minutes
# during a GPU outage. A short, configurable timeout caps that: a wedged endpoint
# is abandoned fast and failover moves to the next URL. The connect phase gets an
# even shorter cap so an unroutable/half-open host fails almost immediately.
# Overridable via SKMEMORY_EMBED_TIMEOUT / SKMEMORY_EMBED_CONNECT_TIMEOUT (seconds).
DEFAULT_EMBED_TIMEOUT = _parse_float_env("SKMEMORY_EMBED_TIMEOUT", 15.0)
DEFAULT_EMBED_CONNECT_TIMEOUT = _parse_float_env(
    "SKMEMORY_EMBED_CONNECT_TIMEOUT", min(5.0, DEFAULT_EMBED_TIMEOUT)
)


#: How long a failed embed endpoint is tried last (seconds, in-process state only).
_EMBED_DEMOTE_S = 60.0
#: Share of the REMAINING search deadline a non-final endpoint may spend on the
#: read path (the last endpoint gets all that remains). 0.6 of 4 s is 2.4 s for the
#: primary, above the measured healthy p99 (2.15 s) so a slow but healthy primary
#: is not cut off and demoted.
_EMBED_SLICE_FRACTION = 0.6


def _parse_embed_urls(raw: str | None, primary: str) -> list[str]:
    """Build the ordered embed-endpoint list from a comma-separated string.

    The embed server sits on a GPU box with documented VRAM flapping, so a node
    can list a secondary (or more) to fail over to. Blanks are dropped and order
    is preserved; if nothing usable is given we fall back to the single
    ``primary`` URL so unconfigured nodes keep today's behavior. Duplicates are
    collapsed (first-wins) so a repeated URL is not retried twice.
    """
    urls = [u.strip() for u in (raw or "").split(",") if u.strip()]
    if not urls:
        urls = [primary]
    return list(dict.fromkeys(u for u in urls if u))


# Endpoint failover: SKMEMORY_EMBED_URLS = "primary,secondary,..." (comma-separated).
# Defaults to the single SKMEMORY_EMBED_URL so an unconfigured node is unchanged.
DEFAULT_EMBED_URLS = _parse_embed_urls(os.environ.get("SKMEMORY_EMBED_URLS"), DEFAULT_EMBED_URL)

# Fleet standard is mxbai-embed-large everywhere. If an endpoint silently serves a
# DIFFERENT model (or a redeploy swaps it), stored vectors become incompatible with
# query vectors and recall is corrupted with no error. We pin the expected model +
# dimension and verify each embedding at runtime so a mismatch fails LOUDLY instead
# of silently poisoning the store. Ops escape hatch: SKMEMORY_EMBED_VERIFY=0.
DEFAULT_EMBED_VERIFY = os.environ.get("SKMEMORY_EMBED_VERIFY", "1").lower() not in {
    "0",
    "false",
    "no",
    "off",
}


class EmbeddingModelMismatch(RuntimeError):
    """Raised when the embedding endpoint's output does not match the pinned model.

    Signals that the served model identity (vector dimension and/or model name)
    diverged from what was configured, so writing the returned vector would poison
    the store. Failing here is deliberate: a loud error beats silent corruption.
    """


class EmbeddingUnavailable(RuntimeError):
    """Raised on the WRITE path when no embed endpoint yields a usable vector.

    Every configured endpoint was down / timed out / returned a non-200 or an
    empty/all-zero embedding. Storing that as a NULL/zero vector would silently
    poison recall (the row can never match a semantic query), so save() fails
    loudly instead. Query paths still degrade gracefully to BM25/text search.
    """


def _normalize_model_name(name: str) -> str:
    """Reduce a model id to a comparable base name.

    Strips an Ollama tag (``mxbai-embed-large:latest`` -> ``mxbai-embed-large``)
    and any org/path prefix (``mixedbread-ai/mxbai-embed-large-v1`` ->
    ``mxbai-embed-large-v1``), lowercased. Used for tolerant identity matching.
    """
    base = (name or "").strip().lower()
    base = base.split(":", 1)[0]  # drop Ollama tag
    base = base.rsplit("/", 1)[-1]  # drop org/path prefix
    return base


def _model_names_match(expected: str, actual: str) -> bool:
    """True when two model ids plausibly name the same model.

    Tolerant of tags, org prefixes, and version suffixes (``mxbai-embed-large``
    vs ``mxbai-embed-large-v1``) by treating the shorter normalized name being a
    substring of the longer as a match. A genuinely different model
    (``nomic-embed-text``) is not contained and so is rejected.
    """
    exp = _normalize_model_name(expected)
    act = _normalize_model_name(actual)
    if not exp or not act:
        return True  # nothing to compare against -> do not block
    short, long = (exp, act) if len(exp) <= len(act) else (act, exp)
    return short in long


@dataclass
class PgForgetPlan:
    """The SQL a skmem-pg forget comprises, as ``(sql, params)`` statements.

    Expressing the delete as a plan lets the forget cascade verify the skmem-pg
    leg WITHOUT a live Postgres (a test asserts on ``statements``/``sql``), while
    the live backend executes exactly these statements so there is a single SQL
    source of truth. Every statement is agent-scoped.
    """

    statements: list[tuple[str, tuple]]

    @property
    def sql(self) -> list[str]:
        """Just the SQL strings, in order."""
        return [s for s, _ in self.statements]


#: Text sent by the health probe. Short on purpose: the probe must measure
#: whether the embedder answers, not how it handles a big input.
_EMBED_PROBE_TEXT = "skmemory health probe"


def _probe_embed_enabled() -> bool:
    """Whether ``health_check`` should actually call the embedder.

    On by default. ``SKMEMORY_HEALTH_PROBE_EMBED=0`` turns it off for callers
    that poll health in a tight loop and cannot afford one embed round trip.
    """
    raw = os.environ.get("SKMEMORY_HEALTH_PROBE_EMBED", "1").strip().lower()
    return raw not in {"0", "false", "no", "off"}


#: Typed columns added by skmemory/pg/06-memory-schema-v2.sql.
_V2_PG_COLUMNS = (
    "kind",
    "outcome",
    "event_at",
    "valid_from",
    "valid_to",
    "supersedes_id",
    "source_tier",
    "schema_version",
)


class PGVectorBackend(BaseBackend):
    """Postgres + pgvector storage with hybrid (vector + BM25) search."""

    @staticmethod
    def build_forget_plan(memory_id: str, agent: str) -> PgForgetPlan:
        """Build the agent-scoped delete plan for a forget.

        Two statements, mirroring :meth:`remove`: the memory's own row, then any
        child/chunk rows whose ``memory_json.parent_id`` points at it (chunk
        rows are keyed by parent_id).

        Args:
            memory_id: The memory to forget.
            agent: The agent partition to scope the deletes to.

        Returns:
            PgForgetPlan: Ordered ``(sql, params)`` statements.
        """
        return PgForgetPlan(
            statements=[
                ("DELETE FROM memories WHERE id=%s AND agent=%s", (memory_id, agent)),
                (
                    "DELETE FROM memories WHERE memory_json->>'parent_id'=%s AND agent=%s",
                    (memory_id, agent),
                ),
            ]
        )

    def forget_plan(self, memory_id: str) -> PgForgetPlan:
        """This backend's delete plan for ``memory_id``, scoped to ``self.agent``."""
        return self.build_forget_plan(memory_id, self.agent)

    def __init__(
        self,
        dsn: str = DEFAULT_DSN,
        embed_fn: Callable[[str], list[float]] | None = None,
        embed_url: str = DEFAULT_EMBED_URL,
        embed_urls: list[str] | None = None,
        embed_model: str = DEFAULT_EMBED_MODEL,
        vector_dim: int = VECTOR_DIM,
        agent: str | None = None,
        verify_embedding: bool = DEFAULT_EMBED_VERIFY,
        embed_timeout: float = DEFAULT_EMBED_TIMEOUT,
        embed_connect_timeout: float = DEFAULT_EMBED_CONNECT_TIMEOUT,
    ):
        self.dsn = dsn
        _check_dsn_is_local(self.dsn)
        # Ordered embed endpoints for failover. Precedence:
        #   explicit embed_urls -> explicit single embed_url -> SKMEMORY_EMBED_URLS
        #   env (which itself defaults to the single SKMEMORY_EMBED_URL).
        # self.embed_url stays the PRIMARY so existing callers/error text/to_dict
        # keep working; failover walks self.embed_urls in order.
        if embed_urls is not None:
            self.embed_urls = list(dict.fromkeys(u for u in embed_urls if u))
        elif embed_url != DEFAULT_EMBED_URL:
            self.embed_urls = [embed_url]
        else:
            self.embed_urls = list(DEFAULT_EMBED_URLS)
        if not self.embed_urls:
            self.embed_urls = [embed_url]
        self.embed_url = self.embed_urls[0]
        self.embed_model = embed_model
        self.vector_dim = vector_dim
        # Short, per-endpoint timeouts so a wedged embed backend (GPU outage) is
        # abandoned quickly and failover proceeds, instead of hanging the whole
        # memory op for timeout * N-endpoints. Connect is capped separately so an
        # unroutable host fails even faster. Both stay > 0 (0 == httpx "fail now").
        self.embed_timeout = embed_timeout if embed_timeout and embed_timeout > 0 else 15.0
        self.embed_connect_timeout = (
            embed_connect_timeout
            if embed_connect_timeout and embed_connect_timeout > 0
            else min(5.0, self.embed_timeout)
        )
        # Pin + verify the embedding model identity (dimension, and model name when
        # the endpoint reports it) on every embed. Off via SKMEMORY_EMBED_VERIFY=0.
        self.verify_embedding = verify_embedding
        # Agent isolation: one pg shared across registered memory owners.
        from ..agents import require_memory_profile

        self.agent = require_memory_profile(agent).profile_id
        # Ids of rows this process could not parse, for the health report.
        self._unparseable_seen: set[str] = set()
        self._embed_fn = embed_fn
        self._conn = None
        self._v2_columns: bool | None = None
        # The search arms run on worker threads. A psycopg connection runs one
        # statement at a time, so sharing the owner's connection would serialise
        # the arms (and a rollback in one arm would hit another's statement).
        # Every thread other than the one that built this backend therefore
        # gets its OWN connection (see _connection). An injected connection
        # (tests set ``_conn``) is shared as before.
        self._owner_thread = threading.get_ident()
        self._owns_conn = False
        self._tls = threading.local()
        # In-process embed endpoint health: index -> monotonic time until which
        # the endpoint is tried last. No probe, no extra request: it only
        # remembers what real calls already learned (card cd4ac109).
        self._embed_bad_until: dict[int, float] = {}
        #: thread ident -> embed endpoint index currently being tried (in-process only)
        self._embed_inflight: dict[int, int] = {}

    # --- infra ---------------------------------------------------------------
    def _connect(self):
        import psycopg
        from pgvector.psycopg import register_vector

        conn = psycopg.connect(self.dsn, autocommit=True)
        register_vector(conn)
        self._tune_search_session(conn)
        return conn

    def _tune_search_session(self, conn) -> None:
        """Raise ``hnsw.ef_search`` and turn on iterative scans for this session.

        One global HNSW index serves every agent and the ``agent=`` filter is
        applied AFTER the index scan, so with the default ``ef_search`` of 40 a
        filtered query could get back a handful of rows (measured as few as 4 of
        a requested 75). ``hnsw.iterative_scan = relaxed_order`` makes pgvector
        keep scanning until the filter is satisfied. Needs pgvector 0.8.0+;
        an older server rejects the GUC, which is logged and not fatal.
        Override with ``SKMEMORY_HNSW_EF_SEARCH`` (0 skips) and
        ``SKMEMORY_HNSW_ITERATIVE_SCAN`` (``off``, ``strict_order``,
        ``relaxed_order``), ``SKMEMORY_HNSW_MAX_SCAN_TUPLES`` (0 skips).
        """
        settings: list[tuple[str, str]] = []
        raw_ef = os.environ.get("SKMEMORY_HNSW_EF_SEARCH", str(DEFAULT_HNSW_EF_SEARCH)).strip()
        try:
            ef = int(raw_ef)
        except ValueError:
            logger.warning("ignoring non-integer SKMEMORY_HNSW_EF_SEARCH=%r", raw_ef)
            ef = DEFAULT_HNSW_EF_SEARCH
        if 1 <= ef <= 1000:
            settings.append(("hnsw.ef_search", str(ef)))
        mode = (
            os.environ.get("SKMEMORY_HNSW_ITERATIVE_SCAN", DEFAULT_HNSW_ITERATIVE_SCAN)
            .strip()
            .casefold()
        )
        if mode in ("off", "strict_order", "relaxed_order"):
            settings.append(("hnsw.iterative_scan", mode))
        elif mode:
            logger.warning("ignoring unknown SKMEMORY_HNSW_ITERATIVE_SCAN=%r", mode)
        max_scan = hnsw_max_scan_tuples()
        if max_scan is not None and mode not in ("off", ""):
            settings.append(("hnsw.max_scan_tuples", str(max_scan)))
        for name, value in settings:
            try:
                with conn.cursor() as cur:
                    cur.execute("SELECT set_config(%s, %s, false)", (name, value))
            except Exception as exc:  # noqa: BLE001 - older pgvector: not fatal
                logger.warning("could not set %s=%s on the search session: %s", name, value, exc)

    def _connection(self):
        if self._conn is not None and not self._owns_conn:
            return self._conn  # injected connection: shared, as before
        if threading.get_ident() == self._owner_thread:
            if self._conn is None or self._conn.closed:
                self._conn = self._connect()
                self._owns_conn = True
            return self._conn
        conn = getattr(self._tls, "conn", None)
        if conn is None or conn.closed:
            conn = self._connect()
            self._tls.conn = conn
        return conn

    def _has_v2_columns(self, conn) -> bool:
        """True when the schema-v2 typed columns exist.

        Probed once per backend instance and cached (true or false), so a
        save costs no extra query. A node migrated while a daemon is running
        starts writing the typed columns on that daemon's next restart.
        """
        if self._v2_columns is not None:
            return self._v2_columns
        with conn.cursor() as cur:
            cur.execute(
                "SELECT count(*) FROM information_schema.columns "
                "WHERE table_schema = current_schema() AND table_name = 'memories' "
                "AND column_name = ANY(%s)",
                (list(_V2_PG_COLUMNS),),
            )
            row = cur.fetchone()
        self._v2_columns = bool(row) and row[0] == len(_V2_PG_COLUMNS)
        return self._v2_columns

    def _as_of_clause(self, conn, as_of: str) -> tuple[str, list]:
        """SQL predicate + binds for ``as_of`` (see ``skmemory.validity``).

        ``coalesce(valid_from, created_at) <= T AND (valid_to IS NULL OR
        valid_to > T)``. Uses the typed columns once 06-memory-schema-v2.sql is
        applied; before that it reads the same fields out of ``memory_json``
        (cast only when the value looks like a timestamp). A v1 row has no
        ``valid_from`` (created_at stands in) and no ``valid_to`` (open).
        """
        if self._has_v2_columns(conn):
            lo, hi = "valid_from", "valid_to"
        else:
            iso = "'^[0-9]{4}-[0-9]{2}-[0-9]{2}'"
            lo = (
                f"(CASE WHEN memory_json->>'valid_from' ~ {iso} "
                "THEN (memory_json->>'valid_from')::timestamptz END)"
            )
            hi = (
                f"(CASE WHEN memory_json->>'valid_to' ~ {iso} "
                "THEN (memory_json->>'valid_to')::timestamptz END)"
            )
        return (
            f"(COALESCE({lo}, created_at) <= %s::timestamptz "
            f"AND ({hi} IS NULL OR {hi} > %s::timestamptz))",
            [as_of, as_of],
        )

    def _verify_embedding(self, vec: list[float], served_model: str | None = None) -> list[float]:
        """Verify a vector matches the pinned model identity, else raise.

        An empty vector means the embed call failed upstream; that is handled
        gracefully elsewhere (returns []), so we pass it through unchecked. A
        non-empty vector whose dimension differs from the pinned ``vector_dim``,
        or a ``served_model`` name that names a different model, raises
        ``EmbeddingModelMismatch`` naming expected-vs-actual.
        """
        if not self.verify_embedding or not vec:
            return vec
        if len(vec) != self.vector_dim:
            raise EmbeddingModelMismatch(
                "embedding dimension mismatch: expected "
                f"{self.vector_dim} (model {self.embed_model!r}) but endpoint "
                f"{self.embed_url!r} returned {len(vec)}. The served embedding model "
                "does not match the pinned one; refusing to store an incompatible "
                "vector. Set SKMEMORY_EMBED_VERIFY=0 to override."
            )
        if served_model and not _model_names_match(self.embed_model, served_model):
            raise EmbeddingModelMismatch(
                f"embedding model mismatch: expected {self.embed_model!r} but endpoint "
                f"{self.embed_url!r} reported serving {served_model!r}. Refusing to store "
                "a vector from an unexpected model. Set SKMEMORY_EMBED_VERIFY=0 to override."
            )
        return vec

    def _finalize_embedding(self, vec: list[float], required: bool) -> list[float]:
        """Gate the final vector for the caller's tolerance.

        Query paths pass ``required=False`` and tolerate an empty ``[]`` (they
        degrade to BM25/text). The WRITE path passes ``required=True``: an
        empty, or all-zero, vector would be stored as a NULL/unsearchable row
        that silently poisons recall, so we raise ``EmbeddingUnavailable``
        instead. (A wrong-dimension vector already raised in ``_verify_embedding``.)
        """
        if not required:
            return vec
        if not vec or not any(vec):
            raise EmbeddingUnavailable(
                "embedding unavailable: every configured embed endpoint "
                f"({', '.join(self.embed_urls)}) was down, timed out, or returned an "
                "empty/all-zero vector. Refusing to store a NULL embedding that would "
                "silently break recall for this memory. Bring an embed server back up, "
                "or configure a fallback via SKMEMORY_EMBED_URLS."
            )
        return vec

    def _embed(self, text: str, *, required: bool = False) -> list[float]:
        """Embed text, with endpoint failover.

        Uses the injected ``embed_fn`` when present, else walks ``embed_urls`` in
        order, returning the first usable vector. On the WRITE path pass
        ``required=True`` so a total failure raises ``EmbeddingUnavailable``
        rather than yielding an empty vector that would be stored as NULL. A
        pinned-model mismatch (``EmbeddingModelMismatch``) always propagates.
        """
        if self._embed_fn is not None:
            vec = self._verify_embedding(self._embed_fn(text))
            return self._finalize_embedding(vec, required)

        # mxbai-embed-large caps at 512 tokens and this Ollama build 400s on overflow
        # (its `truncate` flag is a no-op). ~1400 chars clears 512 tokens for typical
        # text; for denser text we halve and retry until it fits. The full memory is
        # still stored in content/memory_json and BM25-searchable, so recall is intact.
        text = (text or "")[:1400]
        vec: list[float] = []
        self._tls.embed_ep = None
        order = self._embed_order()
        # A search has ONE total deadline for every arm. A primary that accepts
        # the connection and never answers would otherwise burn the whole
        # deadline on its read timeout (15 s) before failover is reached, so on
        # the read path every endpoint but the last gets a slice of the deadline.
        # The last endpoint, and every write (required=True), keeps the full one.
        started = time.monotonic()
        tid = threading.get_ident()
        try:
            for pos, idx in enumerate(order):
                last = pos == len(order) - 1
                timeout_s = None if required else self._embed_slice_s(started, last)
                # Publish the endpoint about to be tried so a search that times out
                # on this (pooled) thread can say which one was in flight. A plain
                # dict store: no I/O, atomic under the GIL, keyed per thread.
                self._embed_inflight[tid] = idx
                vec = self._embed_one(self.embed_urls[idx], text, timeout_s=timeout_s)
                if vec:
                    self._embed_bad_until.pop(idx, None)
                    self._tls.embed_ep = idx
                    break  # first endpoint that yields a vector wins
                self._mark_embed_bad(idx)
        finally:
            self._embed_inflight.pop(tid, None)
        return self._finalize_embedding(vec, required)

    def embed_inflight_index(self, thread_ident: int) -> int | None:
        """Index in ``embed_urls`` of the endpoint thread ``thread_ident`` is trying
        right now (never the URL), or None when that thread is not in ``_embed``.
        Readable from any thread, so a timed-out search can attribute the wedge."""
        return self._embed_inflight.get(thread_ident)

    def last_embed_index(self) -> int | None:
        """Index in ``embed_urls`` of the endpoint that answered this thread's last
        ``_embed`` (never the URL), or None when none did or an ``embed_fn`` was used."""
        return getattr(self._tls, "embed_ep", None)

    def _mark_embed_bad(self, idx: int) -> None:
        self._embed_bad_until[idx] = time.monotonic() + _EMBED_DEMOTE_S

    def _embed_order(self) -> list[int]:
        """Endpoint indexes in configured order, recently failed ones moved last.

        Demotes only, never removes, so a lone endpoint is still tried."""
        now = time.monotonic()
        idxs = list(range(len(self.embed_urls)))
        bad = {i for i in idxs if self._embed_bad_until.get(i, 0.0) > now}
        return [i for i in idxs if i not in bad] + [i for i in idxs if i in bad]

    def _embed_slice_s(self, started: float, last: bool) -> float:
        """Read budget for the endpoint about to be tried, from what REMAINS of the
        search deadline (deadline minus elapsed): a non-last endpoint gets 60 percent
        of it, the last one all of it. Floor 0.25 s so a late call still gets a real try."""
        from ..fusion import search_deadline_s

        remaining = search_deadline_s() - (time.monotonic() - started)
        share = remaining if last else remaining * _EMBED_SLICE_FRACTION
        return max(0.25, min(self.embed_timeout, share))

    def _embed_one(self, url: str, text: str, timeout_s: float | None = None) -> list[float]:
        """Embed via a SINGLE endpoint. Returns ``[]`` on transient failure
        (connection/timeout/non-200) so the caller can fail over to the next URL;
        raises ``EmbeddingModelMismatch`` on a pinned-model mismatch (a config
        error, identical on every endpoint, so failover cannot help). A 400
        (over-context) shrinks the text and retries the same endpoint."""
        import httpx

        # Bound each phase: read/write/pool at embed_timeout, connect even shorter,
        # so a wedged or unroutable endpoint is dropped fast and failover proceeds.
        read_s = self.embed_timeout if timeout_s is None else min(self.embed_timeout, timeout_s)
        # A sliced call is bounded as a whole: over-context retries share the slice
        # instead of each getting a fresh read timeout.
        end = None if timeout_s is None else time.monotonic() + read_s
        while text:
            if end is not None:
                read_s = min(read_s, end - time.monotonic())
                if read_s <= 0:
                    return []
            timeout = httpx.Timeout(read_s, connect=min(self.embed_connect_timeout, read_s))
            try:
                r = httpx.post(
                    url,
                    json={"model": self.embed_model, "input": text, "truncate": True},
                    timeout=timeout,
                )
                r.raise_for_status()
                data = r.json()
                # Ollama and OpenAI-compatible endpoints echo the served model name;
                # verify it (and the dimension) so a swapped model fails loudly.
                served_model = data.get("model") if isinstance(data, dict) else None
                # Ollama: {"embeddings": [[...]]} | OpenAI: {"data":[{"embedding":[...]}]}
                if "embeddings" in data:
                    return self._verify_embedding(data["embeddings"][0], served_model)
                if "data" in data:
                    return self._verify_embedding(data["data"][0]["embedding"], served_model)
                if "embedding" in data:
                    return self._verify_embedding(data["embedding"], served_model)
                return []
            except httpx.HTTPStatusError as e:
                # 400 == over context window: shrink and retry, else give up on this url.
                if e.response.status_code == 400 and len(text) > 200:
                    text = text[: len(text) // 2]
                    continue
                logger.warning("embed failed (%s): %s", url, e)
                return []
            except EmbeddingModelMismatch:
                # A pinned-model mismatch is not a transient embed failure: it must
                # surface loudly, not be swallowed into an empty vector or a retry.
                raise
            except Exception as e:  # noqa: BLE001
                logger.warning("embed failed (%s): %s", url, e)
                return []
        return []

    @staticmethod
    def _searchable(memory: Memory) -> str:
        return embed_text(memory.title, memory.content, memory.summary)

    # --- BaseBackend ---------------------------------------------------------
    def save(self, memory: Memory, *, force: bool = False) -> str:
        """Persist a memory to skmem-pg.

        Args:
            memory: The Memory to store.
            force: Bypass the stub/shrink guard below. Only ever pass this
                when a human (or an explicitly audited recovery script) has
                verified the incoming content is genuinely better than what
                is already stored.

        Returns:
            str: The memory ID.

        Raises:
            StubOverwriteRefused: If ``force`` is False and the incoming
                content either carries the recovered-SQLite-preview stub
                marker, or is shorter than the content already stored for
                this id -- either way, writing it would make skmem-pg worse,
                not better.
        """
        require_memory_id(memory.id)
        # required=True: never store a NULL/empty/zero embedding (would poison
        # recall). If every endpoint is down this raises EmbeddingUnavailable.
        # This must run BEFORE the guard/connection below (card 41ec2201): a
        # model mismatch must raise without ever touching the connection.
        emb = self._embed(self._searchable(memory), required=True)

        # Guard the WRITE, and only when this call would actually DIAL OUT.
        #
        # Isolating SKCAPSTONE_HOME does not isolate the DATABASE: a suite can
        # have every flat write safely in a temp dir while SKMEMORY_PG_DSN still
        # points at the real skmem-pg. That hole put 157 fixture rows into the
        # production store under agent 'test-agent' (measured 2026-10-17), the
        # same class as postmortem §3.9 one layer down.
        #
        # Conditioned on `_conn` being unset because that is precisely the case
        # that opens a real socket, which is what the observed leak required.
        # It keeps the guard off two things it has no business touching: unit
        # tests that inject a fake connection (they never dial out, so they
        # cannot leak), and reads (this is a write guard, not an access policy).
        #
        # Known narrow gap, stated rather than hidden: a process that already
        # holds an open real connection from an earlier read would skip this
        # check on a later write. Closing that needs a connection-level policy,
        # which is a bigger change than the leak justifies.
        if self._conn is None or getattr(self._conn, "closed", False):
            assert_pg_write_allowed(self.dsn, agent=self.agent)
        conn = self._connection()

        # Stub/shrink guard (card: skmemory sqlite-only-orphans, 2026-10-16).
        # Never silently let a lossy rescue stub, or any write shorter than
        # what's already here, replace content that may still be real.
        if not force:
            incoming_is_stub = is_stub_payload(memory.content, memory.metadata)
            incoming_len = len(memory.content or "")
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT length(content) FROM memories WHERE id=%s AND agent=%s",
                    (memory.id, self.agent),
                )
                row = cur.fetchone()
            existing_len = row[0] if row else None

            if incoming_is_stub:
                logger.warning(
                    "pgvector_backend: REFUSING write for id=%s agent=%s -- content "
                    "carries the recovered_from_sqlite_preview stub marker (existing "
                    "pg row: %s). Pass force=True only after verifying this is "
                    "genuinely the content to keep.",
                    memory.id,
                    self.agent,
                    "no row" if existing_len is None else f"{existing_len} chars",
                )
                raise StubOverwriteRefused(
                    f"refusing stub-content write for id={memory.id} agent={self.agent}"
                )
            if existing_len is not None and incoming_len < existing_len:
                logger.warning(
                    "pgvector_backend: REFUSING shrinking write for id=%s agent=%s -- "
                    "existing %d chars, incoming %d chars. Pass force=True only after "
                    "verifying the shorter content is correct.",
                    memory.id,
                    self.agent,
                    existing_len,
                    incoming_len,
                )
                raise StubOverwriteRefused(
                    f"refusing shrinking write for id={memory.id} agent={self.agent} "
                    f"({existing_len} -> {incoming_len} chars)"
                )

        params = [
            memory.id,
            self.agent,
            str(getattr(memory.layer, "value", memory.layer)),
            str(getattr(memory.role, "value", memory.role)),
            memory.title,
            memory.content,
            memory.summary or "",
            list(memory.tags or []),
            memory.source,
            memory.created_at,
            memory.updated_at,
            memory.model_dump_json(),
            emb,
        ]
        cols = (
            "id, agent, layer, role, title, content, summary, tags, source, "
            "created_at, updated_at, memory_json, embedding"
        )
        sets = (
            "agent=EXCLUDED.agent, layer=EXCLUDED.layer, role=EXCLUDED.role, "
            "title=EXCLUDED.title, content=EXCLUDED.content, summary=EXCLUDED.summary, "
            "tags=EXCLUDED.tags, source=EXCLUDED.source, updated_at=EXCLUDED.updated_at, "
            "memory_json=EXCLUDED.memory_json, embedding=EXCLUDED.embedding"
        )
        # Schema v2 typed columns exist only after 06-memory-schema-v2.sql has
        # been applied. memory_json always carries every field, so an
        # unmigrated node keeps working and simply skips the typed columns.
        if self._has_v2_columns(conn):
            for name in _V2_PG_COLUMNS:
                cols += f", {name}"
                sets += f", {name}=EXCLUDED.{name}"
                params.append(getattr(memory, name))
        placeholders = ",".join(["%s"] * len(params))
        with conn.cursor() as cur:
            cur.execute(
                f"INSERT INTO memories ({cols}) VALUES ({placeholders}) "
                f"ON CONFLICT (id) DO UPDATE SET {sets}",
                params,
            )
        return memory.id

    def load(self, memory_id: str) -> Memory | None:
        conn = self._connection()
        with conn.cursor() as cur:
            cur.execute(
                "SELECT memory_json FROM memories WHERE id=%s AND agent=%s",
                (memory_id, self.agent),
            )
            row = cur.fetchone()
        return Memory.from_stored_json(_as_json_str(row[0])) if row else None

    def delete(self, memory_id: str) -> bool:
        conn = self._connection()
        with conn.cursor() as cur:
            cur.execute("DELETE FROM memories WHERE id=%s AND agent=%s", (memory_id, self.agent))
            return cur.rowcount > 0

    def remove(self, memory_id: str) -> bool:
        """Remove a memory AND its child/chunk rows (cascade).

        Deletes the memory's own row and any child rows that reference it via
        ``parent_id``: a child ``Memory`` row whose ``memory_json.parent_id``
        points at this id.

        ``MemoryStore.forget()`` calls ``self.vector.remove(memory_id)``.
        Before this method existed, ``PGVectorBackend`` exposed only
        ``delete()``, so on the default (pgvector) deployment forget() raised
        ``AttributeError`` (swallowed at ``store.py``) and the pg row was
        NOT deleted at forget time; it lingered until the daily reconcile
        prune (Gap A, card 23a722ca). Now a forget actually forgets
        immediately.

        Scoped to ``self.agent``. Returns True if the main row or any child
        row was deleted. Executes exactly :meth:`forget_plan`, so the live
        delete and the plan the forget cascade reports never drift.
        """
        conn = self._connection()
        removed = 0
        with conn.cursor() as cur:
            for sql, params in self.forget_plan(memory_id).statements:
                cur.execute(sql, params)
                removed += cur.rowcount
        return removed > 0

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
        """List memories, optionally bounded to a date range.

        Args:
            layer: Filter by memory layer.
            tags: Filter by tags (all must be present).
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
            as_of: Normalized UTC ISO instant; keep only memories valid then.

        Returns:
            list[Memory]: Matching memories, newest first.
        """
        clauses, params = ["agent=%s"], [self.agent]
        if layer is not None:
            clauses.append("layer=%s")
            params.append(str(getattr(layer, "value", layer)))
        if tags:
            clauses.append("tags @> %s")
            params.append(list(tags))
        if source:
            clauses.append("source=%s")
            params.append(source)
        if created_after:
            clauses.append("created_at >= %s")
            params.append(created_after)
        if created_before:
            clauses.append("created_at < %s")
            params.append(created_before)
        conn = self._connection()
        if as_of:
            sql_as_of, binds = self._as_of_clause(conn, as_of)
            clauses.append(sql_as_of)
            params.extend(binds)
        where = " WHERE " + " AND ".join(clauses)
        params.append(limit)
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT memory_json FROM memories{where} ORDER BY created_at DESC LIMIT %s",
                params,
            )
            return self._rows_to_memories(cur.fetchall())

    def search_text(
        self, query: str, limit: int = 10, layer=None, tags=None, source=None
    ) -> list[Memory]:
        """Primary search: mxbai semantic vector (cosine) with optional
        layer/tags/source filters, falling back to BM25 full-text then ILIKE when
        the query can't be embedded or vector returns nothing.

        Named search_text for the MemoryStore contract: store.search() calls this
        with the filter kwargs. (Previously this was BM25-only and rejected the
        kwargs, so every store search silently fell back to text. Now it uses the
        mxbai vectors as intended.)"""
        clauses, params = ["agent=%s"], [self.agent]
        if layer is not None:
            clauses.append("layer=%s")
            params.append(str(getattr(layer, "value", layer)))
        if tags:
            clauses.append("tags @> %s")
            params.append(list(tags))
        if source:
            clauses.append("source=%s")
            params.append(source)
        where = " AND ".join(clauses)
        conn = self._connection()

        # 1) semantic vector (cosine), the mxbai path
        qvec = self._embed(query)
        if qvec:
            with conn.cursor() as cur:
                cur.execute(
                    knn_sql("memory_json", f"{where} AND embedding IS NOT NULL"),
                    [qvec, *params, qvec, limit],
                )
                rows = cur.fetchall()
            if rows:
                return self._rows_to_memories(rows)

        # 2) BM25 full-text fallback (same filters)
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT memory_json FROM memories WHERE {where} "
                f"AND tsv @@ plainto_tsquery('english', %s) "
                f"ORDER BY ts_rank(tsv, plainto_tsquery('english', %s)) DESC, id LIMIT %s",
                params + [query, query, limit],
            )
            rows = cur.fetchall()
        if rows:
            return self._rows_to_memories(rows)

        # 3) case-insensitive substring fallback
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT memory_json FROM memories WHERE {where} AND content ILIKE %s LIMIT %s",
                params + [f"%{query}%", limit],
            )
            return self._rows_to_memories(cur.fetchall())

    def search_lexical(
        self, query: str, limit: int = 10, layer=None, tags=None, source=None, as_of=None
    ) -> list[Memory]:
        """PURE lexical search, no vector stage: ParadeDB BM25 if available.

        ``search_text`` cannot serve as a lexical arm for fusion, because it is
        vector-first and only reaches its text stages when the vector stage
        returns zero rows. A fused search needs each arm's independent opinion,
        so this exposes the lexical opinion on its own.

        It uses the ``memories_bm25`` ParadeDB index, which this schema has
        built and maintained all along while no query path used it: every text
        stage in ``search_text`` is Postgres native full-text (``tsv`` +
        ``ts_rank``), not BM25, despite that method's docstring calling it
        BM25. Real BM25 with proper IDF is exactly what a rare-identifier query
        needs: measured against a 128-document corpus, the query
        "per node postgres rebuild remediation plan prb-6f069c5e" puts the
        terse ``prb-6f069c5e`` record at BM25 rank 7, while the mxbai dense arm
        does not surface it in the top 25 at all.

        Falls back to ``ts_rank`` when ``pg_search`` is not installed. That is
        a CAPABILITY choice made once per call from what the server offers, not
        a result-dependent fallback: it never reruns because it disliked the
        rows it got back.
        """
        clauses, params = ["agent=%s"], [self.agent]
        if layer is not None:
            clauses.append("layer=%s")
            params.append(str(getattr(layer, "value", layer)))
        if tags:
            clauses.append("tags @> %s")
            params.append(list(tags))
        if source:
            clauses.append("source=%s")
            params.append(source)
        conn = self._connection()
        where = " AND ".join(clauses)
        base_params = list(params)

        # Both paths break score ties on id. Near-duplicate memories (session
        # stubs, digests) tie on BM25 exactly, and without a second key ParadeDB's
        # parallel scan returned them in a different order on every run, so the
        # LIMIT kept an arbitrary subset: the same query gave a different top 5
        # twice in a row, and the Rust engine (which already orders `DESC, id`)
        # could never match it.
        # ParadeDB rejects the validity predicate next to `@@@` ("Unsupported
        # query shape") and the whole arm fell back to ts_rank. So on the BM25
        # path as_of is NOT in the SQL: overfetch, then keep rows valid at as_of.
        fetch = limit * 4 if as_of else limit

        if self._has_bm25_index():
            try:
                with conn.cursor() as cur:
                    cur.execute(
                        f"SELECT memory_json FROM memories WHERE {where} "
                        f"AND id @@@ paradedb.boolean(should => ARRAY["
                        f"  paradedb.match('content', %s), paradedb.match('title', %s)"
                        f"]) ORDER BY paradedb.score(id) DESC, id LIMIT %s",
                        params + [query, query, fetch],
                    )
                    rows = self._rows_to_memories(cur.fetchall())
                    if as_of:
                        rows = [m for m in rows if valid_at(m, as_of)]
                    return rows[:limit]
            except Exception as exc:
                # Surface it: a BM25 arm that silently degrades to ts_rank is
                # indistinguishable from one that worked, which is the defect
                # class this whole change exists to remove.
                logger.warning("ParadeDB BM25 lexical search failed, using ts_rank: %s", exc)
                conn.rollback()

        # ts_rank path: the validity predicate is plain SQL here, keep it in the WHERE.
        params = base_params
        if as_of:
            sql_as_of, binds = self._as_of_clause(conn, as_of)
            where += " AND " + sql_as_of
            params = params + binds
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT memory_json FROM memories WHERE {where} "
                f"AND tsv @@ plainto_tsquery('english', %s) "
                f"ORDER BY ts_rank(tsv, plainto_tsquery('english', %s)) DESC, id LIMIT %s",
                params + [query, query, limit],
            )
            return self._rows_to_memories(cur.fetchall())

    def _has_bm25_index(self) -> bool:
        """Whether the ParadeDB BM25 index exists. Cached per instance."""
        if getattr(self, "_bm25_available", None) is None:
            try:
                conn = self._connection()
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT EXISTS (SELECT 1 FROM pg_extension WHERE extname='pg_search') "
                        "AND EXISTS (SELECT 1 FROM pg_indexes "
                        "WHERE tablename='memories' AND indexname='memories_bm25')"
                    )
                    self._bm25_available = bool(cur.fetchone()[0])
            except Exception as exc:
                logger.warning("could not probe for the BM25 index: %s", exc)
                self._bm25_available = False
        return self._bm25_available

    def _rows_to_memories(self, rows) -> list[Memory]:
        """Parse ``memory_json`` rows into Memory objects, skipping the broken.

        Every read path used to do ``[Memory.model_validate_json(...) for r in
        rows]`` directly, which means ONE malformed row anywhere in a result set
        raises ``ValidationError`` and the entire search fails. That is not
        hypothetical: the live store holds rows whose ``memory_json`` has no
        ``title`` (17 for lumina, 13 for jarvis, measured 2026-10-17), so any
        query whose top-k happened to include one returned nothing at all and
        took the caller down with it.

        A single bad row must not deny service to the other twenty thousand. It
        is skipped, counted, and logged with its id, and ``health_check()``
        reports the authoritative count straight from SQL so the rows get
        repaired instead of silently tolerated forever. Skipping quietly would
        just trade a loud failure for a silent one, which is the defect class
        ranked three times in docs/postmortems/2026-10-16-sqlite-only-orphans.md.
        """
        out: list[Memory] = []
        for row in rows:
            payload = _as_json_str(row[0])
            try:
                out.append(Memory.from_stored_json(payload))
            except Exception as exc:
                mem_id = "<unknown>"
                with contextlib.suppress(Exception):
                    mem_id = payload_memory_id(json.loads(payload), fallback="<unknown>")
                self._unparseable_seen.add(mem_id)
                logger.warning(
                    "skipping unparseable memory row id=%s for agent=%s: %s",
                    mem_id,
                    self.agent,
                    str(exc).splitlines()[0],
                )
        return out

    def count_unparseable(self) -> int:
        """How many stored rows would fail to parse, straight from SQL.

        Authoritative, unlike a counter of what this process happened to read:
        ``Memory`` requires ``title`` and ``content``, so a row missing either
        can never be loaded. Computed by asking the database rather than by
        trusting a tally, for the same reason health status is computed from
        drift counts and not from whether a query raised.
        """
        try:
            conn = self._connection()
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT count(*) FROM memories WHERE agent=%s AND NOT "
                    "(memory_json ? 'title' AND memory_json ? 'content')",
                    (self.agent,),
                )
                return int(cur.fetchone()[0])
        except Exception as exc:
            logger.warning("could not count unparseable rows: %s", exc)
            return -1

    def search(self, query: str, limit: int = 10) -> list[Memory]:
        """Semantic vector search (cosine). Falls back to text search if no embedding."""
        qvec = self._embed(query)
        if not qvec:
            return self.search_text(query, limit)
        conn = self._connection()
        with conn.cursor() as cur:
            cur.execute(
                knn_sql("memory_json", "agent=%s AND embedding IS NOT NULL"),
                (qvec, self.agent, qvec, limit),
            )
            return self._rows_to_memories(cur.fetchall())

    def search_semantic(
        self,
        query: str,
        limit: int = 10,
        *,
        layer=None,
        tags: list[str] | None = None,
        context_tag: str | list[str] | None = None,
        source: str | None = None,
        as_of: str | None = None,
    ) -> list[Memory]:
        """Dense cosine search with every filter applied in the SQL WHERE.

        The filters sit before ``ORDER BY ... LIMIT`` so the limit truncates
        only rows that already match: a predicate applied after the limit
        silently returns fewer rows than asked for. All values are bound
        parameters.

        ``tags`` is AND logic. ``context_tag`` is an exact tag, or a list
        meaning any-of (the shape a caller builds from an audience's allowed
        levels); it reads ``memory_json`` because skmem-pg has no such column.
        ``as_of`` (normalized UTC ISO) keeps rows valid at that instant, in the WHERE.

        When the query cannot be embedded this arm abstains with ``[]`` rather
        than falling back to text search, which would be an unfiltered (for
        ``context_tag``) answer; the fused lexical arm covers that case.
        """
        qvec = self._embed(query)
        if not qvec:
            return []
        clauses, params = ["agent=%s", "embedding IS NOT NULL"], [self.agent]
        if layer is not None:
            clauses.append("layer=%s")
            params.append(str(getattr(layer, "value", layer)))
        if tags:
            clauses.append("tags @> %s")
            params.append(list(tags))
        if context_tag is not None:
            if isinstance(context_tag, str):
                clauses.append("memory_json->>'context_tag' = %s")
                params.append(context_tag)
            else:
                clauses.append("memory_json->>'context_tag' = ANY(%s)")
                params.append(list(context_tag))
        if source:
            clauses.append("source=%s")
            params.append(source)
        conn = self._connection()
        if as_of:
            sql_as_of, binds = self._as_of_clause(conn, as_of)
            clauses.append(sql_as_of)
            params.extend(binds)
        where = " AND ".join(clauses)
        rows = knn_fetch(conn, knn_sql("memory_json", where), [qvec, *params, qvec, limit], limit)
        return self._rows_to_memories(rows)

    def find_similar(self, content: str, k: int = 5) -> list[dict]:
        """Find memories with content similar to *content* (advisory dedup check).

        Implements the advisory-dedup contract (same signature and return
        shape) so ``MemoryStore.check_duplicate()`` works identically
        regardless of which vector backend is wired in. Runs the same pgvector
        cosine-distance nearest-neighbor query as ``search()``/``search_text()``,
        scoped to ``self.agent``, but keeps the raw distance (converted to a
        similarity) instead of discarding it, so the caller can decide for
        itself whether a candidate is "close enough" to be a near-duplicate.
        Read-only: never writes, merges, or mutates anything.

        Args:
            content: Text to check for near-duplicates (not yet stored).
            k: Max number of candidates to return.

        Returns:
            list[dict]: Each item is ``{"id", "content_preview", "similarity"}``,
                sorted by similarity descending. Empty list if the query can't
                be embedded, the connection/query fails, or there are no
                candidates. This method never raises.
        """
        try:
            qvec = self._embed(sanitize_query(content))
            if not qvec:
                return []

            conn = self._connection()
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT id, content, embedding <=> %s::vector AS distance "
                    "FROM memories WHERE agent=%s AND embedding IS NOT NULL "
                    "ORDER BY embedding <=> %s::vector LIMIT %s",
                    (qvec, self.agent, qvec, k),
                )
                rows = cur.fetchall()

            matches = []
            for row_id, row_content, distance in rows:
                # pgvector cosine (<=>) distance is 1 - cosine_similarity.
                # Clamp to [0, 1] since floating-point drift can push it
                # slightly outside that range.
                similarity = max(0.0, min(1.0, 1.0 - float(distance)))
                preview = (row_content or "")[:CONTENT_PREVIEW_LENGTH]
                matches.append(
                    {
                        "id": row_id,
                        "content_preview": preview,
                        "similarity": round(similarity, 4),
                    }
                )

            matches.sort(key=lambda m: m["similarity"], reverse=True)
            return matches
        except Exception as e:  # noqa: BLE001
            logger.warning("PGVectorBackend find_similar failed: %s", e)
            return []

    def probe_embed(self) -> dict:
        """Prove the embedder answers, rather than trusting that a URL is set.

        ``health_check`` used to list ``embed_url``/``embed_urls`` and report
        ``ok: True`` without ever calling them. On 2026-10-20 BOTH configured
        endpoints were unusable (one host entirely down, the other taking 53s
        against a 15s timeout) while health stayed green, and ``search()``
        quietly fell back to lexical matching and returned confident, wrong
        answers. A health check that cannot fail the way the system actually
        fails is not a health check.

        Walks ``embed_urls`` in the same order as the read path, so the result
        reflects what a real query would get, and reports which endpoint
        answered and how long it took. Latency is part of the signal: an
        endpoint slower than ``embed_timeout`` fails every real call while
        looking reachable to anything that only pings it.
        """
        probe: dict = {"ok": False, "endpoint": "", "latency_ms": None, "tried": [], "error": ""}

        if self._embed_fn is not None:
            started = time.monotonic()
            try:
                vec = self._embed_fn(_EMBED_PROBE_TEXT)
            except Exception as exc:  # noqa: BLE001
                probe["error"] = f"embed_fn raised: {exc}"
                return probe
            probe["endpoint"] = "embed_fn"
            probe["latency_ms"] = round((time.monotonic() - started) * 1000, 1)
            probe["ok"] = bool(vec) and any(vec)
            if not probe["ok"]:
                probe["error"] = "embed_fn returned an empty or all-zero vector"
            return probe

        if not self.embed_urls:
            probe["error"] = "no embed endpoint configured"
            return probe

        for url in self.embed_urls:
            started = time.monotonic()
            try:
                vec = self._embed_one(url, _EMBED_PROBE_TEXT)
            except Exception as exc:  # noqa: BLE001
                probe["tried"].append({"endpoint": url, "error": str(exc)})
                continue
            elapsed = round((time.monotonic() - started) * 1000, 1)
            if vec and any(vec):
                probe["ok"] = True
                probe["endpoint"] = url
                probe["latency_ms"] = elapsed
                return probe
            probe["tried"].append(
                {"endpoint": url, "error": "empty or all-zero vector", "latency_ms": elapsed}
            )

        probe["error"] = "every configured embed endpoint failed"
        return probe

    def health_check(self) -> dict:
        try:
            conn = self._connection()
            with conn.cursor() as cur:
                # Guard: skmem-pg must be a LOCAL writable primary, never a
                # read-only standby. A replica silently breaks every save()/
                # delete() (and ParadeDB Community cannot serve pg_search reads
                # in recovery), so fail loud rather than look healthy.
                cur.execute("SELECT pg_is_in_recovery()")
                in_recovery = cur.fetchone()[0]
                if in_recovery:
                    return {
                        "ok": False,
                        "backend": "PGVectorBackend",
                        "agent": self.agent,
                        "dsn": self.dsn.split("@")[-1],
                        "error": "pg is in recovery (read-only standby): skmem-pg "
                        "must be a local writable primary; promote it or fix "
                        "SKMEMORY_PG_DSN to the local node.",
                    }
                cur.execute("SELECT count(*) FROM memories WHERE agent=%s", (self.agent,))
                n = cur.fetchone()[0]
            # Computed from the defect count, not from "the query did not raise".
            unparseable = self.count_unparseable()
            # And from whether the embedder ANSWERS, not whether one is named.
            # Semantic search is the reason this backend exists; with the
            # embedder down, every query silently degrades to lexical and the
            # caller cannot tell. None means "not probed", never "fine".
            embed_probe = self.probe_embed() if _probe_embed_enabled() else None
            embed_ok = None if embed_probe is None else bool(embed_probe["ok"])
            healthy = unparseable == 0 and embed_ok is not False
            return {
                "ok": healthy,
                "status": "ok" if healthy else "degraded",
                "embed_ok": embed_ok,
                "embed_probe": embed_probe,
                "unparseable_rows": unparseable,
                "unparseable_seen_this_process": sorted(self._unparseable_seen),
                "backend": "PGVectorBackend",
                "agent": self.agent,
                "dsn": self.dsn.split("@")[-1],
                "memories": n,
                "embed_url": self.embed_url,
                "embed_urls": list(self.embed_urls),
                "embed_timeout": self.embed_timeout,
                "embed_connect_timeout": self.embed_connect_timeout,
                "vector_dim": self.vector_dim,
            }
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "backend": "PGVectorBackend", "error": str(e)}

    def drift_check(self, flat_ids: set[str], archived_ids: set[str] | None = None) -> dict:
        """Compare this agent's pg row ids against the flat-file ground truth.

        skmem-pg's ``memories`` table is a DERIVED, rebuildable cache (same
        role as index.db): a row with no backing flat file (``pg_only``) is
        the same failure shape as a sqlite-only orphan, just in the other
        derived store. Best-effort: callers (``MemoryStore.health()``)
        should catch and treat a raised exception as "undetectable", not as
        zero.

        A row whose flat file moved to ``memory/archive/`` is ARCHIVED, not
        drift, exactly as in :meth:`SQLiteBackend.drift_check`. That mattered:
        :meth:`SQLiteBackend.flat_id_set` deliberately omits the archive tree
        ("intentional cold storage, not an active-tier id"), so without
        ``archived_ids`` every archived memory still carrying a pg row counted
        as a ``pg_only`` orphan -- and ``MemoryStore.health()`` turns
        ``pg_only > 0`` into a RED status. Observed 2026-10-20 on a node whose
        promoter had archived most of its corpus: 5,243 pg rows, every single
        one of them archived, reported as 5,243 orphans and a red estate. The
        sqlite side had always separated the two; this side had not.

        Args:
            flat_ids: The full set of ACTIVE-tier flat-file id stems (ground
                truth), e.g. from :meth:`SQLiteBackend.flat_id_set`.
            archived_ids: Stems under ``memory/archive/``, e.g. from
                ``SQLiteBackend._archived_stems()``. Rows matching these are
                counted as ``pg_archived`` instead of ``pg_only``. When None,
                the old behaviour is preserved and nothing is tolerated.

        Returns:
            dict: ``{"pg_total": N, "pg_only": M, "pg_archived": A}``.

        Raises:
            Exception: If the database is unreachable or the query fails.
        """
        conn = self._connection()
        with conn.cursor() as cur:
            cur.execute("SELECT id FROM memories WHERE agent=%s", (self.agent,))
            pg_ids = {row[0] for row in cur.fetchall()}
        archived = archived_ids or set()
        pg_only = 0
        pg_archived = 0
        for pid in pg_ids:
            if pid in flat_ids:
                continue
            # Same shortform tolerance the sqlite drift check applies.
            short = str(pid)[:12].replace("-", "")
            if pid in archived or short in archived:
                pg_archived += 1
            else:
                pg_only += 1
        return {"pg_total": len(pg_ids), "pg_only": pg_only, "pg_archived": pg_archived}


def _as_json_str(value) -> str:
    """psycopg returns JSONB as dict; Memory.model_validate_json needs a str."""
    return value if isinstance(value, str) else json.dumps(value)
