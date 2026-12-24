"""A promoted memory and its source are one search hit, not two. Tmp store only."""

from __future__ import annotations

import pytest

from skmemory.audience import READER_ENV
from skmemory.backends.file_backend import FileBackend
from skmemory.models import Memory, MemoryLayer
from skmemory.promoted_pairs import collapse_promoted_pairs, finish_page
from skmemory.store import MemoryStore


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    monkeypatch.delenv(READER_ENV, raising=False)


def _mem(mid, layer=MemoryLayer.SHORT, parent=None):
    meta = {"parent_relation": "promoted_from"} if parent else {}
    return Memory(id=mid, title=mid, content="c", layer=layer, parent_id=parent, metadata=meta)


def test_pair_collapses_to_the_copy_at_the_better_rank():
    src, other, copy = _mem("s"), _mem("o"), _mem("m", MemoryLayer.MID, parent="s")
    assert [m.id for m in collapse_promoted_pairs([src, other, copy])] == ["m", "o"]
    assert [m.id for m in collapse_promoted_pairs([other, copy, src])] == ["o", "m"]


def test_chain_shows_its_highest_copy_once():
    s = _mem("s")
    m = _mem("m", MemoryLayer.MID, parent="s")
    lo = _mem("l", MemoryLayer.LONG, parent="m")
    assert [x.id for x in collapse_promoted_pairs([m, s, lo])] == ["l"]


def test_source_without_its_copy_on_the_page_is_kept():
    s, o = _mem("s"), _mem("o")
    assert collapse_promoted_pairs([s, o]) == [s, o]
    orphan_copy = _mem("m", MemoryLayer.MID, parent="gone")
    assert [x.id for x in collapse_promoted_pairs([orphan_copy, o])] == ["m", "o"]


def test_a_chunk_is_not_a_promotion():
    """Chunks carry parent_id too; the project's resolver tells them apart."""
    parent = _mem("p")
    chunk = Memory(
        id="c1",
        title="c1",
        content="c",
        parent_id="p",
        metadata={"decomposition": {"parent_id": "p"}},
    )
    assert collapse_promoted_pairs([parent, chunk]) == [parent, chunk]


def test_legacy_copy_with_a_bare_parent_id_still_collapses():
    """Files from before parent_relation existed carry only parent_id."""
    src = _mem("s")
    legacy = Memory(id="m", title="m", content="c", layer=MemoryLayer.MID, parent_id="s")
    assert [x.id for x in collapse_promoted_pairs([src, legacy])] == ["m"]


def test_a_source_promoted_twice_shows_its_highest_copy():
    s = _mem("s")
    mid = _mem("m", MemoryLayer.MID, parent="s")
    lng = _mem("l", MemoryLayer.LONG, parent="s")
    assert [x.id for x in collapse_promoted_pairs([s, lng, mid])] == ["l"]
    assert [x.id for x in collapse_promoted_pairs([s, mid, lng])] == ["l"]


def test_a_closed_copy_never_stands_in_for_an_open_source():
    s = _mem("s")
    closed = _mem("m", MemoryLayer.MID, parent="s")
    closed.valid_to = "2026-11-01T00:00:00+00:00"
    assert collapse_promoted_pairs([s, closed]) == [s, closed]


def test_dict_shaped_rust_rows_collapse_too():
    """The shadow compares raw Rust rows: layer is a string, metadata a dict."""
    from types import SimpleNamespace

    rows = [
        SimpleNamespace(id="s", layer="short-term", parent_id=None, metadata={}),
        SimpleNamespace(
            id="m",
            layer="mid-term",
            parent_id="s",
            metadata={"parent_relation": "promoted_from"},
        ),
    ]
    assert [x.id for x in finish_page(rows, 5)] == ["m"]


def _core(monkeypatch, finishes):
    import sys
    import types

    mod = types.ModuleType("skmem_core")
    if finishes:
        mod.FINISHES_PAGE = True
    monkeypatch.setitem(sys.modules, "skmem_core", mod)


def test_rust_path_overfetches_so_a_collapsed_pair_keeps_the_page_full(tmp_path, monkeypatch):
    from skmemory.backends.sqlite_backend import SQLiteBackend

    _core(monkeypatch, finishes=False)  # an engine without FINISHES_PAGE (skmem-core 0.1.0)

    monkeypatch.setenv("SKCAPSTONE_HOME", str(tmp_path))
    store = MemoryStore(primary=SQLiteBackend(str(tmp_path / "mem")), use_sqlite=True)
    ranked = [_mem("s"), _mem("m", MemoryLayer.MID, parent="s"), _mem("o"), _mem("p")]
    calls = []

    class _Eng:
        def search_report(self, query, limit, **kw):
            calls.append(limit)
            return {
                "results": [m.model_dump(mode="json") for m in ranked[:limit]],
                "report": {"path": "fused", "arms": []},
            }

    hits = store._rust_search(
        _Eng(),
        "q",
        2,
        tags=None,
        layer=None,
        source=None,
        context_tag=None,
        record_access=False,
        reader=None,
        as_of=None,
    )
    assert calls == [6]
    assert [h.id for h in hits] == ["m", "o"]


def test_rust_path_asks_a_page_finishing_engine_for_the_page(tmp_path, monkeypatch):
    from skmemory.backends.sqlite_backend import SQLiteBackend

    _core(monkeypatch, finishes=True)
    monkeypatch.setenv("SKCAPSTONE_HOME", str(tmp_path))
    store = MemoryStore(primary=SQLiteBackend(str(tmp_path / "mem")), use_sqlite=True)
    finished = [_mem("m", MemoryLayer.MID, parent="s"), _mem("o")]  # already collapsed
    calls = []

    class _Eng:
        def search_report(self, query, limit, **kw):
            calls.append(limit)
            return {
                "results": [m.model_dump(mode="json") for m in finished[:limit]],
                "report": {"path": "fused", "arms": []},
            }

    kw = dict(tags=None, layer=None, source=None, record_access=False, reader=None, as_of=None)
    hits = store._rust_search(_Eng(), "q", 2, context_tag=None, **kw)
    assert calls == [2]
    assert [h.id for h in hits] == ["m", "o"]
    # a list context_tag is filtered out of the page afterwards: still over-fetched
    store._rust_search(_Eng(), "q", 2, context_tag=["@public", "@community"], **kw)
    assert calls == [2, 6]


def test_store_search_returns_one_hit_for_a_promoted_memory(tmp_path, monkeypatch):
    monkeypatch.setenv("SKCAPSTONE_HOME", str(tmp_path))
    store = MemoryStore(primary=FileBackend(base_path=str(tmp_path / "mem")))
    original = store.snapshot("Microtubule digest", "microtubules tubulin quantum claims check")
    copy = store.promote(original.id, MemoryLayer.MID, summary="microtubules digest")
    assert copy is not None and store.primary.load(original.id) is not None

    hits = store.search("microtubules tubulin", limit=5)

    assert [h.id for h in hits] == [copy.id]


def test_an_unlabeled_chunk_in_its_parents_layer_is_not_a_promotion():
    """A restore dropped the chunk marker from ~11,000 memories, leaving a bare parent_id.

    Promotion always lands in a higher layer, so a child in its parent's own layer
    was never promoted. Collapsing it showed the parent, often a 200 character
    preview stub, and hid the chunk that held the text.
    """
    stub = Memory(id="p", title="t", content="preview")
    chunk = Memory(id="c", title="t [chunk 1/2]", content="the real text", parent_id="p")
    assert [m.id for m in collapse_promoted_pairs([stub, chunk])] == ["p", "c"]
    assert [m.id for m in collapse_promoted_pairs([chunk, stub])] == ["c", "p"]


def test_a_chunk_of_a_promoted_parent_keeps_its_slot_while_the_pair_collapses():
    src, chunk = _mem("s"), Memory(id="c", title="c", content="x", parent_id="s")
    copy = _mem("m", MemoryLayer.MID, parent="s")
    assert [m.id for m in collapse_promoted_pairs([src, chunk, copy])] == ["m", "c"]
