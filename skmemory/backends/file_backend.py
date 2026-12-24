"""
File-based storage backend (local tier, no index).

Zero infrastructure. Memories are stored as individual JSON files
in a directory tree organized by layer. Works everywhere, today,
with nothing to install.

Directory layout:
    base_path/
    ├── short-term/
    │   ├── {id}.json
    │   └── ...
    ├── mid-term/
    │   └── ...
    └── long-term/
        └── ...
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .. import sealing as _sealing
from ..atomic_io import atomic_write_text
from ..config import SKMEMORY_HOME
from ..invalid_records import is_safe_memory_id, require_memory_id
from ..models import Memory, MemoryLayer
from ..pytest_guard import assert_write_allowed
from ..sealing import SealVerdict
from .base import BaseBackend, reseal_api_edit

DEFAULT_BASE_PATH = str(SKMEMORY_HOME / "memory")


CONFLICT_MARK = ".sync-conflict-"


def conflict_copy_id(path: Path) -> str | None:
    """The memory id a Syncthing conflict copy belongs to, or None for a normal file."""
    return path.name.split(CONFLICT_MARK)[0] if CONFLICT_MARK in path.name else None


def is_hidden_conflict_copy(path: Path, base_path: Path) -> bool:
    """True for a conflict copy that is NOT the record's only live copy.

    Hidden: a canonical ``<id>.json`` exists in any layer, or a later-sorted
    sibling conflict copy exists. A conflict copy that is the record's only
    copy stays visible (the newest one when there are several), so a memory
    that exists only as a conflict copy is never silently dropped.
    """
    cid = conflict_copy_id(path)
    if cid is None:
        return False
    for layer in MemoryLayer:
        d = base_path / layer.value
        if (d / f"{cid}.json").exists():
            return True
        if d.exists() and any(
            q.name > path.name for q in d.glob(f"{cid}{CONFLICT_MARK}*.json") if q != path
        ):
            return True
    return False


def scan_conflict_copies(base_path: Path) -> dict[str, int]:
    """Count conflict copies: ``hidden`` (a canonical or newer copy exists) and
    ``only_copy`` (visible because nothing else holds the record)."""
    out = {"hidden": 0, "only_copy": 0}
    for layer in MemoryLayer:
        d = Path(base_path) / layer.value
        if not d.exists():
            continue
        for p in d.glob(f"*{CONFLICT_MARK}*.json"):
            out["hidden" if is_hidden_conflict_copy(p, Path(base_path)) else "only_copy"] += 1
    return out


class FileBackend(BaseBackend):
    """Stores memories as JSON files on the local filesystem.

    Args:
        base_path: Root directory for memory storage.
        seal_config: Optional at-rest *sealing* config (Stage-2 of the PQC
            migration). When ``None`` (the default) the backend resolves to the
            classical sealer, which produces no signature -- so ``save`` writes
            **no sidecar** and the on-disk JSON is byte-for-byte identical to
            prior behaviour, and ``load`` round-trips exactly as before. Only
            when a real ``sk_pgp`` backend is *explicitly* selected **and** a
            key is present does ``save`` additionally write a ``<id>.json.sig``
            composite (ML-DSA-87 + Ed448) detached signature, which ``load``
            verifies on read. If sk_pgp is requested but unavailable, sealing
            honestly falls back to classical -- persistence never breaks.
        strict_verify: When ``True``, ``load`` treats a *failed* signature
            (``signature_ok is False``) as a hard tamper event and returns
            ``None``. An *unverifiable* signature (``signature_ok is None`` --
            e.g. a sidecar present but no cert/key to check it) is **not** a
            rejection, even in strict mode. Default ``False``.
    """

    def __init__(
        self,
        base_path: str = DEFAULT_BASE_PATH,
        *,
        seal_config: dict[str, Any] | None = None,
        strict_verify: bool = False,
    ) -> None:
        if base_path == DEFAULT_BASE_PATH:
            from .. import config as _config

            _config.check_default_home_resolved()
        self.base_path = Path(base_path)
        self._seal_config = seal_config
        self._strict_verify = strict_verify
        # Verdict from the most recent verify-on-read (None if no sidecar).
        self.last_verdict: SealVerdict | None = None
        self._ensure_dirs()

    def _ensure_dirs(self) -> None:
        """Create layer directories if they don't exist."""
        for layer in MemoryLayer:
            (self.base_path / layer.value).mkdir(parents=True, exist_ok=True)

    def _file_path(self, memory: Memory) -> Path:
        """Get the file path for a memory.

        Args:
            memory: The memory to get the path for.

        Returns:
            Path: Full path to the JSON file.
        """
        memory_id = require_memory_id(memory.id)
        return self.base_path / memory.layer.value / f"{memory_id}.json"

    def _find_file(self, memory_id: str) -> Path | None:
        """Locate a memory file across all layers.

        Args:
            memory_id: The memory ID to find.

        Returns:
            Optional[Path]: Path to the file if found.
        """
        if not is_safe_memory_id(memory_id):
            return None  # an ID that names a path outside the store reads as not found
        memory_id = memory_id.strip()
        for layer in MemoryLayer:
            path = self.base_path / layer.value / f"{memory_id}.json"
            if path.exists():
                return path
        # Only copy left is a Syncthing conflict copy: it is still the record.
        for layer in MemoryLayer:
            d = self.base_path / layer.value
            if d.exists():
                copies = sorted(d.glob(f"{memory_id}{CONFLICT_MARK}*.json"))
                if copies:
                    return copies[-1]
        return None

    def save(self, memory: Memory) -> str:
        """Persist a memory as a JSON file.

        Uses a durable atomic write (temp file + fsync + rename, see
        :mod:`skmemory.atomic_io`) so a crash or power loss can never leave a
        partial file, and so this is safe to call as the first half of the
        flat-first invariant any index-backed caller relies on.

        Args:
            memory: The Memory to store.

        Returns:
            str: The memory ID.

        Raises:
            OSError: If the write could not be durably completed.
            PytestRealMemoryWriteRefused: If called during an active pytest
                test and the target path is the REAL, unmodified agent
                home with no isolation/override (card: skmemory
                pytest-writes-to-real-fleet).
        """
        reseal_api_edit(self, memory)
        path = self._file_path(memory)
        assert_write_allowed(path)
        atomic_write_text(path, json.dumps(memory.model_dump(), indent=2, default=str))
        # Stage-2 (opt-in, gated): write a detached PQC signature sidecar when a
        # real sk_pgp backend is configured + ready. Classical default => no-op,
        # so the on-disk result above is byte-for-byte today's behaviour.
        _sealing.write_seal(memory, path, config=self._seal_config)
        return memory.id

    def load(self, memory_id: str) -> Memory | None:
        """Load a memory by ID from disk.

        Args:
            memory_id: The memory identifier.

        Returns:
            Optional[Memory]: The memory if found, None otherwise.
        """
        path = self._find_file(memory_id)
        if path is None:
            self.last_verdict = None
            return None
        try:
            raw = path.read_bytes()
            data = json.loads(raw.decode("utf-8"))
            memory = Memory.from_stored(data)
        except (json.JSONDecodeError, Exception):
            self.last_verdict = None
            return None
        # Stage-2 verify-on-read (gated): if a detached-signature sidecar exists,
        # verify it over the exact on-disk bytes and record an honest verdict. No
        # sidecar => verdict is None and behaviour is unchanged. In strict mode a
        # *failed* signature (tamper) rejects the load; an *unverifiable* one does
        # not.
        verdict = _sealing.verify_seal(raw, path, config=self._seal_config)
        self.last_verdict = verdict
        if self._strict_verify and verdict is not None and verdict.signature_ok is False:
            return None
        return memory

    def verify_at_rest(self, memory_id: str) -> SealVerdict | None:
        """Verify-on-read helper: return the seal verdict for a stored memory.

        Returns ``None`` when the memory is missing or has no signature sidecar
        (today's classical memories). When a ``<id>.json.sig`` sidecar exists,
        returns a :class:`~skmemory.sealing.SealVerdict`. Purely additive and
        side-effect free apart from updating :attr:`last_verdict`; never raises
        on a missing/unverifiable signature.
        """
        path = self._find_file(memory_id)
        if path is None:
            return None
        try:
            raw = path.read_bytes()
        except Exception:  # pragma: no cover - filesystem dependent
            return None
        verdict = _sealing.verify_seal(raw, path, config=self._seal_config)
        self.last_verdict = verdict
        return verdict

    def delete(self, memory_id: str) -> bool:
        """Delete a memory file.

        Args:
            memory_id: The memory identifier.

        Returns:
            bool: True if deleted, False if not found.
        """
        path = self._find_file(memory_id)
        if path is None:
            return False
        path.unlink()
        # Remove any detached-signature sidecar alongside it (no-op if absent).
        sidecar = Path(_sealing.sidecar_path_for(path))
        if sidecar.exists():
            sidecar.unlink()
        return True

    def list_memories(
        self,
        layer: MemoryLayer | None = None,
        tags: list[str] | None = None,
        limit: int = 50,
        created_after: str | None = None,
        created_before: str | None = None,
        source: str | None = None,
    ) -> list[Memory]:
        """List memories from disk with optional filtering.

        Args:
            layer: Filter by memory layer (None = all layers).
            tags: Filter by tags (AND logic).
            limit: Maximum results.
            source: Filter by the memory's ``source`` field, applied
                before ``limit`` truncates the result.
            created_after: ISO 8601 timestamp lower bound (inclusive),
                applied BEFORE ``limit`` truncates the result. Pass this
                (with ``created_before``) instead of fetching the N most
                recent and filtering by date client-side -- that pattern
                silently returns nothing for a historical date range once
                the store holds more than ``limit`` memories (card:
                skmemory synthesis-silent-empty-on-historical-dates,
                2026-10-17).
            created_before: ISO 8601 timestamp upper bound (exclusive).

        Returns:
            list[Memory]: Matching memories sorted newest first.
        """
        layers = [layer] if layer else list(MemoryLayer)
        results: list[Memory] = []

        for lyr in layers:
            layer_dir = self.base_path / lyr.value
            if not layer_dir.exists():
                continue
            for json_file in layer_dir.glob("*.json"):
                if is_hidden_conflict_copy(json_file, self.base_path):
                    continue  # a divergent copy of a record that has a canonical file
                try:
                    data = json.loads(json_file.read_text(encoding="utf-8"))
                    mem = Memory.from_stored(data)
                    if tags and not all(t in mem.tags for t in tags):
                        continue
                    if source and mem.source != source:
                        continue
                    if created_after and mem.created_at < created_after:
                        continue
                    if created_before and mem.created_at >= created_before:
                        continue
                    results.append(mem)
                except (json.JSONDecodeError, Exception):
                    continue

        results.sort(key=lambda m: m.created_at, reverse=True)
        return results[:limit]

    def search_text(self, query: str, limit: int = 10) -> list[Memory]:
        """Search memories by text substring (case-insensitive).

        Args:
            query: Search string.
            limit: Maximum results.

        Returns:
            list[Memory]: Matching memories.
        """
        words = [w.lower() for w in query.split()]
        if not words:
            return []
        results: list[Memory] = []
        scored: list[tuple[int, Memory]] = []

        for layer in MemoryLayer:
            layer_dir = self.base_path / layer.value
            if not layer_dir.exists():
                continue
            for json_file in layer_dir.glob("*.json"):
                try:
                    data = json.loads(json_file.read_text(encoding="utf-8"))
                    mem = Memory.from_stored(data)
                    searchable = mem.to_embedding_text().lower()
                    hits = sum(1 for w in words if w in searchable)
                    if hits == 0:
                        continue
                    scored.append((hits, mem))
                except (json.JSONDecodeError, Exception):
                    continue

        # Sort by match count desc, then recency
        scored.sort(key=lambda t: (t[0], t[1].created_at), reverse=True)
        results = [m for _, m in scored]
        return results[:limit]

    def flat_id_set(self) -> set[str]:
        """IDs (filename stems) of every flat JSON file across active tiers.

        Mirrors :meth:`SQLiteBackend.flat_id_set`, for use as the ground
        truth set when a FileBackend (no SQLite index) is primary.

        Returns:
            set[str]: Flat-file id stems.
        """
        ids: set[str] = set()
        for layer in MemoryLayer:
            layer_dir = self.base_path / layer.value
            if not layer_dir.exists():
                continue
            for f in layer_dir.glob("*.json"):
                ids.add(f.stem)
        return ids

    def health_check(self) -> dict:
        """Check filesystem backend health.

        Returns:
            dict: Status with path and layer counts.
        """
        counts = {}
        for layer in MemoryLayer:
            layer_dir = self.base_path / layer.value
            if layer_dir.exists():
                counts[layer.value] = len(list(layer_dir.glob("*.json")))
            else:
                counts[layer.value] = 0
        return {
            "ok": True,
            "backend": "FileBackend",
            "base_path": str(self.base_path),
            "memory_counts": counts,
            "total": sum(counts.values()),
        }
