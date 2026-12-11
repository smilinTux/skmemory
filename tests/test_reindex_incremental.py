"""Incremental reindex: sync must not rewrite every index row each run.

GTD 314ce5a8f6e0: lumina's index.db-wal reached 13.2 GB on noroc2027
(2026-12-06). `skmemory sync` ran a full reindex every hour, deleting every
row (and, via trigger, its FTS entry) and inserting all ~51k back, about
10 GB of WAL per run. The incremental path writes only what differs.
"""

import json
import sqlite3

import pytest

from skmemory import wal_guard
from skmemory.backends.sqlite_backend import SQLiteBackend
from skmemory.models import Memory


@pytest.fixture
def backend(tmp_path):
    b = SQLiteBackend(base_path=str(tmp_path / "m"))
    yield b
    b.close()


def _changes(backend):
    return backend._get_conn().total_changes


def _seed(backend, n=5):
    mems = [Memory(title=f"t{i}", content=f"content number {i} " * 20) for i in range(n)]
    for m in mems:
        backend.save(m)
    return mems


def test_unchanged_flat_files_write_nothing(backend):
    _seed(backend)
    assert backend.reindex(force=True) == 5  # normalise, like a first sync
    before = _changes(backend)
    assert backend.reindex(incremental=True) == 5
    assert _changes(backend) == before


def test_edited_flat_file_is_rewritten_and_searchable(backend):
    mems = _seed(backend)
    path = backend._find_file(mems[0].id)
    data = json.loads(path.read_text())
    data["content"] = "a brand new okapineedle sentence"
    data["title"] = "edited"
    path.write_text(json.dumps(data))
    before = _changes(backend)
    assert backend.reindex(incremental=True) == 5
    assert _changes(backend) > before
    row = (
        backend._get_conn()
        .execute("SELECT title FROM memories WHERE id = ?", (mems[0].id,))
        .fetchone()
    )
    assert row[0] == "edited"
    assert [r.id for r in backend.search_lexical_local("okapineedle")] == [mems[0].id]


def test_new_flat_file_is_indexed_and_deleted_one_pruned(backend, tmp_path):
    mems = _seed(backend, 3)
    other = SQLiteBackend(base_path=str(tmp_path / "other"))
    extra = Memory(title="arrived via syncthing", content="peer wrote this")
    other.save(extra)
    src = other._find_file(extra.id)
    dst = backend.base_path / src.parent.name / src.name
    dst.write_text(src.read_text())
    other.close()
    backend._find_file(mems[1].id).unlink()

    # force: no orphan rescue, so the row whose flat file is gone is pruned
    # (without it the row is kept as a preview-only orphan, see below)
    assert backend.reindex(force=True, incremental=True) == 3
    ids = {r[0] for r in backend._get_conn().execute("SELECT id FROM memories")}
    assert ids == {mems[0].id, mems[2].id, extra.id}
    # the AFTER DELETE trigger took the pruned row's FTS entry with it
    fts_ids = {r[0] for r in backend._get_conn().execute("SELECT id FROM fts_meta")}
    assert mems[1].id not in fts_ids


def test_usage_state_survives_without_snapshot(backend):
    mems = _seed(backend, 2)
    backend.bump_access([mems[0].id])
    backend.reindex(incremental=True)
    row = (
        backend._get_conn()
        .execute("SELECT access_count FROM memories WHERE id = ?", (mems[0].id,))
        .fetchone()
    )
    assert row[0] == 1


def test_missing_fts_entry_is_restored(backend):
    mems = _seed(backend, 2)
    conn = backend._get_conn()
    conn.execute("DELETE FROM memory_fts")
    conn.execute("DELETE FROM fts_meta")
    conn.commit()
    backend.reindex(incremental=True)
    assert {r[0] for r in conn.execute("SELECT id FROM fts_meta")} == {m.id for m in mems}


def test_preview_only_orphan_row_is_kept(backend):
    mems = _seed(backend, 2)
    backend._find_file(mems[0].id).unlink()
    # with full_content_lookup None the orphan is preview-only and must survive
    backend.reindex(incremental=True)
    ids = {r[0] for r in backend._get_conn().execute("SELECT id FROM memories")}
    assert mems[0].id in ids


def test_matches_full_rebuild(backend):
    _seed(backend, 4)
    backend.reindex(incremental=True)
    cols = "id, title, layer, tags, content_hash, file_path, updated_at"
    inc = sorted(tuple(r) for r in backend._get_conn().execute(f"SELECT {cols} FROM memories"))
    backend.reindex(force=True)
    full = sorted(tuple(r) for r in backend._get_conn().execute(f"SELECT {cols} FROM memories"))
    assert inc == full


def test_truncate_if_large_shrinks_and_reports_pinned_reader(tmp_path):
    db = tmp_path / "w.db"
    c = sqlite3.connect(db)
    c.execute("PRAGMA journal_mode=WAL")
    c.execute("PRAGMA wal_autocheckpoint=0")
    c.execute("CREATE TABLE t (v BLOB)")
    c.commit()

    reader = sqlite3.connect(db)
    cur = reader.execute("SELECT v FROM t UNION ALL SELECT 1 UNION ALL SELECT 2")
    cur.fetchone()  # half-read cursor: a snapshot, though in_transaction is False
    assert not reader.in_transaction

    for _ in range(10):
        c.execute("INSERT INTO t VALUES (zeroblob(200000))")
    c.commit()
    res = wal_guard.truncate_if_large(c, threshold_bytes=1024, busy_ms=50)
    assert res["checked"] and res["busy"] and not res["truncated"]

    cur.fetchall()
    reader.close()
    res = wal_guard.truncate_if_large(c, threshold_bytes=1024, busy_ms=50)
    assert res["truncated"] and res["wal_size_bytes"] == 0
    assert wal_guard.truncate_if_large(c, threshold_bytes=1024)["truncated"] is False
    c.close()
