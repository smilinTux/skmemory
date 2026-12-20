"""SKMEMORY_SHADOW=rust shadow-read parity (SKMEM-R-11). Hermetic: a fake skmem_core."""

from __future__ import annotations

import json
import sys
import threading
import time
import types

import pytest

from skmemory import engine, shadow
from skmemory.backends.sqlite_backend import SQLiteBackend
from skmemory.store import MemoryStore

SECRET = "zebracorn unmistakable secret phrase"


class FakeEngine:
    calls: list[dict] = []
    opened: list[dict] = []
    mode = "same"  # same | other | raise | hang
    release = threading.Event()

    def __init__(self, memory_dir, audience_config=None, fts=True, **kw):
        FakeEngine.opened.append({"dir": str(memory_dir), **kw})

    def search_report(self, query, limit=10, **kw):
        FakeEngine.calls.append({"query": query, "limit": limit, **kw})
        if FakeEngine.mode == "raise":
            raise RuntimeError(f"boom while searching {query}")
        if FakeEngine.mode == "hang":
            FakeEngine.release.wait(10)
        ids = FakeEngine.ids
        return {
            "results": [{"id": i} for i in ids],
            "report": {"arms": [{"name": "lexical_local", "status": "ok", "ids": ids}]},
        }


FakeEngine.ids = []


@pytest.fixture
def env(monkeypatch, tmp_path):
    FakeEngine.calls, FakeEngine.opened, FakeEngine.mode = [], [], "same"
    FakeEngine.release = threading.Event()
    mod = types.ModuleType("skmem_core")
    mod.Engine = FakeEngine
    mod.RELEASES_GIL = True
    monkeypatch.setattr(shadow, "_disabled", False)
    monkeypatch.setitem(sys.modules, "skmem_core", mod)
    monkeypatch.delenv(engine.ENV, raising=False)
    monkeypatch.setenv(shadow.ENV, "rust")
    monkeypatch.setattr(shadow._Engines, "_cache", {})
    mem = tmp_path / "agent" / "memory"
    store = MemoryStore(primary=SQLiteBackend(str(mem)), use_sqlite=True)
    m = store.snapshot("t", f"{SECRET} content")
    return store, m, tmp_path / "agent" / "logs" / shadow.log_name()


def rows(path, n=1, timeout=5.0):
    end = time.time() + timeout
    while time.time() < end:
        if path.exists():
            got = [json.loads(x) for x in path.read_text().splitlines() if x]
            if len(got) >= n:
                return got
        time.sleep(0.02)
    return []


def test_off_by_default(env, monkeypatch):
    store, m, log = env
    monkeypatch.delenv(shadow.ENV)
    assert [x.id for x in store.search(SECRET)] == [m.id]
    time.sleep(0.2)
    assert not log.exists() and FakeEngine.calls == []


def test_matching_engines_log_overlap_without_content(env):
    store, m, log = env
    FakeEngine.ids = [m.id]
    served = store.search(SECRET)
    (row,) = rows(log)
    assert row["overlap"] == 1.0 and row["py_ids"] == row["rs_ids"] == [m.id]
    assert row["py_ms"] is not None and row["rs_ms"] is not None
    assert "error" not in row and row["rs_arms"] == {"lexical_local": "ok"}
    text = log.read_text()
    assert SECRET not in text and "zebracorn" not in text
    assert set(row) >= {"q", "qlen", "py_ids", "rs_ids", "overlap", "py_ms", "rs_ms"}
    assert [x.id for x in served] == row["py_ids"]


def test_rust_side_is_read_only_and_reader_identical(env):
    store, m, log = env
    FakeEngine.ids = [m.id]
    store.search(SECRET, reader="@work:acme", record_access=True)
    rows(log)
    call = FakeEngine.calls[0]
    assert call["record_access"] is False
    assert call["reader"] == "@work:acme"
    assert FakeEngine.opened[0]["read_only"] is True


@pytest.mark.parametrize(
    ("finishes", "context_tag", "want"),
    [(False, None, 15), (True, None, 5), (True, ["@public", "@community"], 15)],
)
def test_engine_is_asked_for_the_page_when_it_finishes_it(
    env, monkeypatch, finishes, context_tag, want
):
    # A FINISHES_PAGE engine pools, reranks, collapses and caps like Python, so it
    # gets the page size; asking it for 3x tripled its pool again (45 vs 25 rows).
    store, m, log = env
    if finishes:
        monkeypatch.setattr(sys.modules["skmem_core"], "FINISHES_PAGE", True, raising=False)
    FakeEngine.ids = [m.id]
    store.search(SECRET, limit=5, context_tag=context_tag)
    rows(log)
    assert FakeEngine.calls[0]["limit"] == want


def test_divergence_is_recorded_with_ids(env):
    store, m, log = env
    FakeEngine.ids = ["other-1", m.id]
    store.search(SECRET)
    (row,) = rows(log)
    assert row["rs_ids"] == ["other-1", m.id]
    s = shadow.summarize([row])
    assert s["divergences"] == 1 and s["divergent"][0]["rs_ids"] == ["other-1", m.id]
    assert s["mean_top5_overlap"] == row["overlap"] < 1.0


def test_missing_skmem_core_is_swallowed(env, monkeypatch):
    store, m, log = env
    monkeypatch.setitem(sys.modules, "skmem_core", None)
    assert [x.id for x in store.search(SECRET)] == [m.id]
    (row,) = rows(log)
    assert row["error"] == "skmem_core_missing" and row["overlap"] is None


def test_rust_error_is_swallowed_and_never_logs_query_text(env):
    store, m, log = env
    FakeEngine.mode = "raise"
    assert [x.id for x in store.search(SECRET)] == [m.id]
    (row,) = rows(log)
    assert row["error"] == "RuntimeError"
    assert SECRET not in log.read_text()


def test_hung_rust_is_bounded(env, monkeypatch):
    store, m, log = env
    monkeypatch.setenv(shadow.TIMEOUT_ENV, "0.3")
    FakeEngine.mode = "hang"
    t0 = time.perf_counter()
    assert [x.id for x in store.search(SECRET)] == [m.id]
    assert time.perf_counter() - t0 < 2.0
    (row,) = rows(log)
    assert row["error"] == "timeout"
    FakeEngine.release.set()
    time.sleep(0.2)
    assert len(rows(log)) == 1  # the late Rust result does not write a second row


def test_rust_engine_selected_means_no_shadow(env, monkeypatch):
    store, m, log = env
    monkeypatch.setenv(engine.ENV, "python")
    assert shadow.enabled()
    monkeypatch.setenv(engine.ENV, "rust")
    assert not shadow.enabled()


def test_summarize_percentiles_and_report():
    base = {"q": "a", "py_ids": ["1"], "rs_ids": ["1"], "overlap": 1.0, "k": 5}
    rs = [dict(base, py_ms=10.0 + i, rs_ms=5.0 + i) for i in range(20)]
    rs.append({"q": "e", "error": "timeout", "overlap": None})
    s = shadow.summarize(rs)
    assert s["rows"] == 21 and s["compared"] == 20 and s["errors"] == {"timeout": 1}
    assert s["mean_top5_overlap"] == 1.0 and s["divergences"] == 0
    assert s["rust_ms"]["p95"] < s["python_ms"]["p95"]
    assert "mean top-5 overlap 1.0000" in shadow.format_report(s)


def test_summarize_judges_parity_on_rows_with_the_same_arms():
    arms = {"semantic": "ok", "lexical": "ok"}
    base = {"q": "a", "k": 5, "py_ms": 1.0, "rs_ms": 1.0, "py_arms": arms, "rs_arms": arms}
    rs = [dict(base, py_ids=["1"], rs_ids=["1"], overlap=1.0) for _ in range(3)]
    # Python's semantic arm timed out: a degraded page, not a ranking divergence
    rs.append(
        dict(
            base,
            py_ids=["2"],
            rs_ids=["1"],
            overlap=0.0,
            py_arms={"semantic": "timeout", "lexical": "ok"},
        )
    )
    s = shadow.summarize(rs)
    assert s["mean_top5_overlap"] == 0.75
    assert s["same_arms"] == 3 and s["mean_top5_overlap_same_arms"] == 1.0
    assert s["arm_mismatch"] == {"semantic py=timeout rs=ok": 1}
    report = shadow.format_report(s)
    assert "on the 3 rows where both engines ran the same arms: 1.0000" in report
    assert "arm differed: semantic py=timeout rs=ok x1" in report


def test_overlap_edges():
    assert shadow.overlap([], []) == 1.0
    assert shadow.overlap(["a"], []) == 0.0
    assert shadow.overlap(list("abcdef"), list("abcdeg")) == 1.0


def test_module_that_holds_the_gil_is_refused_once(env, monkeypatch):
    store, m, log = env
    sys.modules["skmem_core"].RELEASES_GIL = False
    assert [x.id for x in store.search(SECRET)] == [m.id]
    (row,) = rows(log)
    assert row["error"] == "skmem_core_holds_gil" and FakeEngine.calls == []
    assert not shadow.enabled()
    store.search(SECRET)
    time.sleep(0.3)
    assert len(rows(log)) == 1


def test_open_time_is_not_in_rs_ms(env, monkeypatch):
    store, m, log = env
    FakeEngine.ids = [m.id]
    orig = FakeEngine.__init__

    def slow(self, *a, **k):
        time.sleep(0.4)
        orig(self, *a, **k)

    monkeypatch.setattr(FakeEngine, "__init__", slow)
    store.search(SECRET)
    (row,) = rows(log)
    assert row["rs_open_ms"] >= 400 and row["rs_ms"] < 200


# -- reverse mode: Rust serves, SKMEMORY_SHADOW=python runs Python beside it -----------


class ServingEngine:
    """A Rust engine that serves ``rows`` (full memory dicts) for every query."""

    def __init__(self, rows):
        self.rows = rows
        self.calls = 0

    def search_report(self, query, limit=10, **kw):
        self.calls += 1
        return {
            "results": self.rows,
            "report": {"arms": [{"name": "lexical_local", "status": "ok", "ids": []}]},
        }


@pytest.fixture
def rust_serving(env, monkeypatch):
    store, m, log = env
    other = store.snapshot("other", "an unrelated memory about gardening")  # written by Python
    monkeypatch.setenv(engine.ENV, "rust")
    monkeypatch.setenv(shadow.ENV, "python")
    eng = ServingEngine([other.model_dump(mode="json")])
    monkeypatch.setattr(store, "_rust_engine", lambda: eng)
    return store, m, other, eng, log


def test_python_shadow_serves_rust_and_logs_python(rust_serving):
    store, m, other, eng, log = rust_serving
    served = store.search(SECRET)
    assert [x.id for x in served] == [other.id] and eng.calls == 1
    (row,) = rows(log)
    assert row["served"] == "rust" and row["host"] == shadow.host()
    assert row["rs_ids"] == [other.id] and row["py_ids"] == [m.id]
    assert row["overlap"] == 0.0 and "error" not in row
    assert row["rs_arms"] == {"lexical_local": "ok"}
    assert SECRET not in log.read_text()


def test_python_shadow_writes_no_retrieval_record(rust_serving, monkeypatch):
    store, m, other, eng, log = rust_serving
    seen = []
    monkeypatch.setattr(store, "_log_rust_retrieval", lambda *a: seen.append("rust"))
    real = store._log_retrieval
    monkeypatch.setattr(
        store,
        "_log_retrieval",
        lambda q, rep: seen.append(("py", shadow.retrieval_log._measuring.get())) or real(q, rep),
    )
    store.search(SECRET)
    rows(log)
    assert "rust" in seen
    assert all(m is True for kind, m in [s for s in seen if s != "rust"])


def test_python_shadow_error_is_a_row_and_never_reaches_the_caller(rust_serving, monkeypatch):
    store, m, other, eng, log = rust_serving

    def boom(*a, **kw):
        raise RuntimeError(f"failed on {SECRET}")

    monkeypatch.setattr(store, "_python_search", boom)
    assert [x.id for x in store.search(SECRET)] == [other.id]
    (row,) = rows(log)
    assert row["error"] == "RuntimeError" and row["overlap"] is None
    assert SECRET not in log.read_text()


def test_hung_python_shadow_is_bounded(rust_serving, monkeypatch):
    store, m, other, eng, log = rust_serving
    release = threading.Event()
    monkeypatch.setenv(shadow.TIMEOUT_ENV, "0.2")
    monkeypatch.setattr(store, "_python_search", lambda *a, **kw: release.wait(10) and [])
    t0 = time.perf_counter()
    assert [x.id for x in store.search(SECRET)] == [other.id]
    assert time.perf_counter() - t0 < 1.0  # the served search never waits for the shadow
    (row,) = rows(log)
    assert row["error"] == "timeout" and row["served"] == "rust"
    release.set()
    time.sleep(0.2)
    assert len(rows(log)) == 1


def test_shadow_direction_follows_the_served_engine(monkeypatch):
    for eng_v, sh, fwd, rev in [
        ("python", "rust", True, False),
        ("rust", "python", False, True),
        ("rust", "rust", False, False),
        ("python", "python", False, False),
    ]:
        monkeypatch.setenv(engine.ENV, eng_v)
        monkeypatch.setenv(shadow.ENV, sh)
        monkeypatch.setattr(shadow, "_disabled", False)
        assert (shadow.enabled(), shadow.python_enabled()) == (fwd, rev), (eng_v, sh)


def test_report_reads_every_node_and_filters_by_host(tmp_path):
    logs = tmp_path / "logs"
    logs.mkdir()
    old = {"ts": 1, "q": "a", "overlap": 1.0, "py_ids": ["x"], "rs_ids": ["x"]}
    n1 = {**old, "ts": 3, "host": "noroc2027", "served": "rust"}
    n2 = {**old, "ts": 2, "host": "laptop", "served": "python", "overlap": 0.5}
    (logs / "shadow.jsonl").write_text(json.dumps(old) + "\n")
    (logs / "shadow.noroc2027.jsonl").write_text(json.dumps(n1) + "\n")
    (logs / "shadow.laptop.jsonl").write_text(json.dumps(n2) + "\n")
    got = shadow.read_rows(shadow.log_files(logs))
    assert [r["ts"] for r in got] == [1, 2, 3]
    s = shadow.summarize(got)
    assert s["served"] == {"python": 2, "rust": 1}
    assert [r["ts"] for r in shadow.read_rows(shadow.log_files(logs), host_name="laptop")] == [2]
