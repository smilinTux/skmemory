"""A memory ID is a filename inside the store, never a path out of it.

``require_memory_id`` used to reject only empty strings, and the backends joined
the ID straight into ``<base>/<layer>/<id>.json``. So ``recall``, ``history``
and ``forget`` (all reachable over MCP) accepted ``../../outside/secret``: recall
read a JSON file outside the store, and forget deleted it and wrote a tombstone
at a path the caller chose. These tests plant a valid memory OUTSIDE the store
and aim every entry point at it.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from skmemory.backends.file_backend import FileBackend
from skmemory.backends.sqlite_backend import SQLiteBackend
from skmemory.invalid_records import is_safe_memory_id, require_memory_id
from skmemory.models import MemoryLayer
from skmemory.store import MemoryStore
from skmemory.tombstones import is_tombstoned, write_tombstone

BAD_IDS = [
    "../../outside/secret",
    "../short-term/x",
    "/etc/passwd",
    "a/b",
    "a\\b",
    "nul\0byte",
    ".hidden",
    "..",
    "*",
    "abc?",
    "[ab]",
]
GOOD_IDS = [
    "3f2b9c1e-0d4a-4c7e-9b1a-2f6e8d0c4a11",
    "a1b2c3d4e5f6",
    "session-1a00abe7-summary",
    "dream-2026-04-21-the-empty-sessions",
]


@pytest.mark.parametrize("bad", BAD_IDS)
def test_require_memory_id_refuses_paths(bad: str) -> None:
    assert not is_safe_memory_id(bad)
    with pytest.raises(ValueError):
        require_memory_id(bad)


@pytest.mark.parametrize("good", GOOD_IDS)
def test_real_id_shapes_still_pass(good: str) -> None:
    assert is_safe_memory_id(good)
    assert require_memory_id(f"  {good} ") == good


@pytest.fixture(params=["file", "sqlite"])
def planted(request, tmp_path: Path):
    """A store plus a valid memory JSON planted OUTSIDE it, reachable by ``../``."""
    base = tmp_path / "agent" / "memory"
    backend = (
        FileBackend(base_path=str(base))
        if request.param == "file"
        else SQLiteBackend(base_path=str(base))
    )
    store = MemoryStore(primary=backend)
    inside = store.snapshot(title="inside", content="a real memory", layer=MemoryLayer.SHORT)

    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()
    victim = outside_dir / "secret.json"
    payload = json.loads(Path(backend._find_file(inside.id)).read_text())
    payload["id"] = "secret"
    payload["title"] = "outside the store"
    victim.write_text(json.dumps(payload))
    # <base>/short-term/../../../outside/secret.json == victim
    rel = "../../../outside/secret"
    assert (base / "short-term" / f"{rel}.json").resolve() == victim.resolve()
    return store, base, victim, rel, inside


def test_recall_cannot_read_outside_the_store(planted) -> None:
    store, _base, _victim, rel, inside = planted
    assert store.recall(rel) is None
    assert store.recall(inside.id) is not None  # the real memory still reads


def test_history_cannot_read_outside_the_store(planted) -> None:
    store, _base, _victim, rel, _inside = planted
    assert store.history(rel) == []


def test_forget_cannot_delete_or_overwrite_outside_the_store(planted, tmp_path: Path) -> None:
    store, base, victim, rel, _inside = planted
    before = victim.read_bytes()
    assert store.forget(rel) is False
    assert victim.read_bytes() == before  # neither deleted nor overwritten by a tombstone
    assert not (base / "tombstones").exists() or not any(
        p.resolve().parent != (base / "tombstones").resolve()
        for p in (base / "tombstones").rglob("*.json")
    )


def test_tombstones_refuse_unsafe_ids(tmp_path: Path) -> None:
    mem = tmp_path / "memory"
    target = tmp_path / "victim.json"
    target.write_text("{}")
    assert write_tombstone(mem, "../victim", reason="t") is None
    assert target.read_text() == "{}"
    assert is_tombstoned(mem, "../victim") is False
    assert write_tombstone(mem, "a1b2c3d4e5f6", reason="t") is not None
    assert is_tombstoned(mem, "a1b2c3d4e5f6") is True
