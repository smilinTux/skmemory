"""Shadow-read parity: ``SKMEMORY_SHADOW=rust`` (SKMEM-R-11).

With ``SKMEMORY_ENGINE=python`` (the default) and ``SKMEMORY_SHADOW=rust``, every
``MemoryStore.search`` ALSO runs the Rust engine (``skmem_core``) on a background
thread, always serves the Python result, and appends ONE row per query to
``<agent>/logs/shadow.jsonl``: top-5 id overlap, both latencies, per-arm status
for both engines. The row holds no query text and no memory content, only a
12 character query hash, a word count and memory ids (the same privacy rule as
``retrieval.jsonl``).

The shadow can never change or fail the served result:

* the Rust call runs on a daemon thread; the caller only pays for starting it;
* a skmem_core without ``RELEASES_GIL = True`` (a build that holds the GIL for the
  whole search, which would stall the served Python search and the watchdog below)
  is refused: one row with ``error: skmem_core_holds_gil``, then the shadow is off
  for the process;
* a watchdog timer (``SKMEMORY_SHADOW_TIMEOUT_S``, default 5) writes the row and
  gives up on a Rust call that has not returned;
* every Rust error, a missing ``skmem_core`` included, is a row with an ``error``
  field, never an exception;
* at most ``MAX_INFLIGHT`` shadow searches run at once, the rest are logged as
  ``error: busy`` and skipped;
* the Rust engine is opened READ-ONLY and asked for ``record_access=False``: no
  reinforcement, ledger or index write comes from the Rust side;
* ``reader`` goes to both engines unchanged (the process ceiling is read from
  ``SKMEMORY_READER`` by both).

Reverse mode, for a node that serves from Rust: ``SKMEMORY_ENGINE=rust`` with
``SKMEMORY_SHADOW=python`` serves the Rust result and runs the Python search on the
background thread instead, under ``retrieval_log.measurement()`` (so the served
Rust search is the only retrieval record) and with ``record_access=False``. The
row is the same shape, with ``served`` naming the engine that answered. The same
guards apply: daemon thread, watchdog, ``MAX_INFLIGHT``, errors as rows.

Every row also carries ``host``, and each node writes its own
``shadow.<host>.jsonl``: the agent's ``logs/`` is replicated by Syncthing, so two
nodes appending to one file would conflict and mix two corpora in one window.

``python -m skmemory.shadow`` (or ``skmemory-shadow-report``) summarises every
node's file (``--host`` for one node).
"""

from __future__ import annotations

import json
import logging
import os
import socket
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from . import engine as _engine
from . import retrieval_log
from .promoted_pairs import finish_page

logger = logging.getLogger(__name__)

ENV = "SKMEMORY_SHADOW"
TIMEOUT_ENV = "SKMEMORY_SHADOW_TIMEOUT_S"
LOG_NAME = "shadow.jsonl"  # the pre-host file; still read by the report
DEFAULT_TIMEOUT_S = 5.0
MAX_INFLIGHT = 4
TOP_K = 5

_inflight = threading.BoundedSemaphore(MAX_INFLIGHT)
_disabled = False  # set once skmem_core is found to hold the GIL


class _HoldsGil(Exception):
    """skmem_core predates GIL release: a shadow thread would stall the served search."""


def host() -> str:
    """This node's short host name, as written in each row and the log file name."""
    return (socket.gethostname() or "unknown").split(".")[0] or "unknown"


def log_name() -> str:
    """``shadow.<host>.jsonl``: one file per node, never two writers on one file."""
    return f"shadow.{host()}.jsonl"


def python_enabled() -> bool:
    """Reverse shadow: ``SKMEMORY_SHADOW=python`` while the served engine is rust."""
    if os.environ.get(ENV, "").strip().lower() != "python":
        return False
    try:
        return _engine.selected() == _engine.RUST
    except _engine.EngineConfigError:
        return False


def enabled() -> bool:
    """Shadow runs only for ``SKMEMORY_SHADOW=rust`` while the served engine is python."""
    if _disabled or os.environ.get(ENV, "").strip().lower() != "rust":
        return False
    try:
        return _engine.selected() == _engine.PYTHON
    except _engine.EngineConfigError:
        return False


def _timeout() -> float:
    try:
        v = float(os.environ.get(TIMEOUT_ENV, ""))
        return v if v > 0 else DEFAULT_TIMEOUT_S
    except ValueError:
        return DEFAULT_TIMEOUT_S


def overlap(py_ids: list[str], rs_ids: list[str], k: int = TOP_K) -> float:
    """|top-k(py) & top-k(rs)| / max(len): 1.0 when both are empty."""
    a, b = list(py_ids[:k]), list(rs_ids[:k])
    if not a and not b:
        return 1.0
    return len(set(a) & set(b)) / max(len(a), len(b))


class _Engines:
    """Read-only ``skmem_core.Engine`` per (memory dir, ceiling, pg, index identity)."""

    _cache: dict[tuple, Any] = {}
    _lock = threading.Lock()

    @classmethod
    def get(cls, memory_dir: str | Path, pg: bool) -> Any:
        mod = _engine.rust_module()
        if getattr(mod, "RELEASES_GIL", False) is not True:
            raise _HoldsGil
        os.environ.setdefault(_engine.AUDIENCE_ENV, str(_engine.packaged_audience_config()))
        cfg = str(_engine.packaged_audience_config())
        key = (str(memory_dir), _engine.ceiling(), pg, _engine._index_identity(memory_dir))
        with cls._lock:
            eng = cls._cache.get(key)
            if eng is None:
                eng = mod.Engine(str(memory_dir), cfg, read_only=True, pg=pg)
                cls._cache[key] = eng
                # keep Python's SQLite from being the last connection out (see engine.py)
                _engine.RustEngines._keep_python_sqlite_open(memory_dir)
        return eng


class _Run:
    """One shadowed search. The row is written exactly once, by whoever finishes last."""

    def __init__(self, log_dir: Path | None, query: str, served: str = "python"):
        self.log_dir = log_dir
        self.served = served
        self.qhash = retrieval_log.query_hash(query)
        self.qlen = len((query or "").split())
        self.lock = threading.Lock()
        self.emitted = False
        self.py: dict | None = None
        self.rs: dict | None = None
        self.timer: threading.Timer | None = None

    def set_py(self, ids: list[str], ms: float, arms: dict | None) -> None:
        with self.lock:
            self.py = {"ids": ids, "ms": ms, "arms": arms}
        self._maybe_emit()

    def set_rs(self, rs: dict) -> None:
        with self.lock:
            self.rs = rs
        self._maybe_emit()

    def _maybe_emit(self, force: bool = False) -> None:
        with self.lock:
            if self.emitted or (not force and (self.py is None or self.rs is None)):
                return
            self.emitted = True
            py, rs = self.py, self.rs
        if self.timer is not None:
            self.timer.cancel()
        try:
            self._write(py, rs)
        except Exception as exc:  # noqa: BLE001 - the shadow never raises
            logger.debug("shadow row dropped: %s", exc)

    def _write(self, py: dict | None, rs: dict | None) -> None:
        if self.log_dir is None:
            return
        error = None
        if rs is None:
            error = "timeout"
        elif rs.get("error"):
            error = rs["error"]
        if py is None:
            error = error or ("timeout" if self.served == "rust" else "python_no_result")
        elif py.get("error"):
            error = error or py["error"]
        row: dict[str, Any] = {
            "ts": round(time.time(), 3),
            "host": host(),
            "served": self.served,
            "q": self.qhash,
            "qlen": self.qlen,
            "k": TOP_K,
            "py_ids": (py or {}).get("ids", [])[:TOP_K],
            "rs_ids": (rs or {}).get("ids", [])[:TOP_K],
            "py_ms": round((py or {}).get("ms", 0.0), 1) if py else None,
            "rs_ms": round(rs["ms"], 1) if rs and rs.get("ms") is not None else None,
            "rs_open_ms": round(rs["open_ms"], 1) if rs and rs.get("open_ms") else None,
            "py_arms": (py or {}).get("arms"),
            "rs_arms": (rs or {}).get("arms"),
        }
        if error:
            row["error"] = error
            row["overlap"] = None
        else:
            row["overlap"] = round(overlap(row["py_ids"], row["rs_ids"]), 4)
        retrieval_log._write(
            Path(self.log_dir) / log_name(), [json.dumps(row, separators=(",", ":"))]
        )

    def timed_out(self) -> None:
        self._maybe_emit(force=True)


def _rust_worker(run: _Run, store: Any, query: str, limit: int, kw: dict) -> None:
    started = time.perf_counter()
    result: dict[str, Any] = {"ids": [], "ms": None, "arms": None, "open_ms": None}
    try:
        base = getattr(store.primary, "base_path", None)
        eng = _Engines.get(base, pg=store.vector is not None)
        # engine open (first query only) is reported apart so it never pads rs_ms
        result["open_ms"] = (time.perf_counter() - started) * 1000
        started = time.perf_counter()
        ctx = kw.get("context_tag")
        ctxs = set(ctx) if isinstance(ctx, (list, tuple, set)) else None
        layer = kw.get("layer")
        out = eng.search_report(
            query,
            # the page size when the engine finishes the page itself (the same
            # pool and order as Python's search), else the over-fetched pool
            _engine.rust_request_limit(limit, post_filter=ctxs is not None),
            tags=kw.get("tags"),
            layer=getattr(layer, "value", layer),
            source=kw.get("source"),
            context_tag=None if ctxs is not None else ctx,
            record_access=False,  # read-only: no reinforcement from the Rust side
            reader=_engine.rust_reader(kw.get("reader")),
            as_of=kw.get("as_of"),
        )
        rows = out["results"]
        if ctxs is not None:
            rows = [r for r in rows if r.get("context_tag") in ctxs]
        # The same final step the served page takes (promotion-pair collapse and
        # tier cap), or every collapsed pair would read as a divergence.
        hits = [SimpleNamespace(**r) for r in rows]  # attribute reads only, no validation
        result["ids"] = [m.id for m in finish_page(hits, limit)]
        result["arms"] = {a["name"]: a["status"] for a in out["report"].get("arms", [])}
    except _HoldsGil:
        global _disabled
        _disabled = True  # one error row (this one), then the shadow is off for the process
        result["error"] = "skmem_core_holds_gil"
    except BaseException as exc:  # noqa: BLE001 - swallowed and logged, whatever it is
        # type name only: an exception message can quote query text
        result["error"] = (
            "skmem_core_missing"
            if isinstance(exc, (ImportError, _engine.EngineConfigError))
            else type(exc).__name__
        )
    finally:
        result["ms"] = (time.perf_counter() - started) * 1000
        _inflight.release()
        run.set_rs(result)


def begin(store: Any, query: str, limit: int, **kw: Any) -> _Run | None:
    """Start the Rust shadow for one search. Returns a handle or None. Never raises."""
    try:
        if not enabled() or retrieval_log._measuring.get():
            return None
        from .backends.sqlite_backend import SQLiteBackend

        if type(store.primary) is not SQLiteBackend:
            return None
        if getattr(store.primary, "base_path", None) is None:
            return None
        run = _Run(store._retrieval_log_dir(), query)
        if not _inflight.acquire(blocking=False):
            run.set_rs({"ids": [], "ms": None, "arms": None, "error": "busy"})
            return run
        store._search_tls.arms = None
        run.timer = threading.Timer(_timeout(), run.timed_out)
        run.timer.daemon = True
        run.timer.start()
        threading.Thread(
            target=_rust_worker,
            args=(run, store, query, limit, kw),
            name="skmem-shadow",
            daemon=True,
        ).start()
        return run
    except Exception as exc:  # noqa: BLE001
        logger.debug("shadow not started: %s", exc)
        return None


def python_done(run: _Run | None, store: Any, kept: list, started: float) -> None:
    """Hand the served Python result to the shadow. Never raises, never blocks."""
    if run is None:
        return
    try:
        arms = getattr(store._search_tls, "arms", None)
        run.set_py([m.id for m in kept], (time.perf_counter() - started) * 1000, arms)
    except Exception as exc:  # noqa: BLE001
        logger.debug("shadow python side dropped: %s", exc)


def _python_worker(run: _Run, store: Any, query: str, limit: int, kw: dict) -> None:
    started = time.perf_counter()
    result: dict[str, Any] = {"ids": [], "ms": None, "arms": None}
    try:
        store._search_tls.arms = None
        # measurement(): the served Rust search is the only retrieval record
        with retrieval_log.measurement():
            kept = store._python_search(query, limit, record_access=False, **kw)
        result["ids"] = [m.id for m in kept]
        result["arms"] = getattr(store._search_tls, "arms", None)
    except BaseException as exc:  # noqa: BLE001 - swallowed and logged, whatever it is
        result["error"] = type(exc).__name__  # type only: a message can quote the query
    finally:
        result["ms"] = (time.perf_counter() - started) * 1000
        _inflight.release()
        with run.lock:
            run.py = result
        run._maybe_emit()


def begin_python(store: Any, query: str, limit: int, **kw: Any) -> _Run | None:
    """Start the Python shadow for one Rust-served search. Returns a handle or None."""
    try:
        if not python_enabled() or retrieval_log._measuring.get():
            return None
        run = _Run(store._retrieval_log_dir(), query, served="rust")
        if not _inflight.acquire(blocking=False):
            run.py = {"ids": [], "ms": None, "arms": None, "error": "busy"}
            return run
        run.timer = threading.Timer(_timeout(), run.timed_out)
        run.timer.daemon = True
        run.timer.start()
        threading.Thread(
            target=_python_worker,
            args=(run, store, query, limit, kw),
            name="skmem-shadow-py",
            daemon=True,
        ).start()
        return run
    except Exception as exc:  # noqa: BLE001
        logger.debug("python shadow not started: %s", exc)
        return None


def rust_done(run: _Run | None, kept: list, started: float, arms: dict | None) -> None:
    """Hand the served Rust result to the Python shadow. Never raises, never blocks."""
    if run is None:
        return
    try:
        run.set_rs(
            {
                "ids": [m.id for m in kept],
                "ms": (time.perf_counter() - started) * 1000,
                "arms": arms,
            }
        )
    except Exception as exc:  # noqa: BLE001
        logger.debug("shadow rust side dropped: %s", exc)


# -- report ----------------------------------------------------------------------------


def _pct(vals: list[float], p: float) -> float | None:
    if not vals:
        return None
    s = sorted(vals)
    return s[min(len(s) - 1, int(round(p * (len(s) - 1))))]


def summarize(rows: list[dict]) -> dict:
    """Mean top-5 overlap, p50/p95 latency per engine, and every divergence."""
    ok = [r for r in rows if not r.get("error") and r.get("overlap") is not None]
    errors: dict[str, int] = {}
    for r in rows:
        if r.get("error"):
            errors[r["error"]] = errors.get(r["error"], 0) + 1
    div = [
        {
            "q": r["q"],
            "ts": r.get("ts"),
            "overlap": r["overlap"],
            "py_ids": r.get("py_ids"),
            "rs_ids": r.get("rs_ids"),
        }
        for r in ok
        if r["overlap"] < 1.0 or r.get("py_ids") != r.get("rs_ids")
    ]
    py_ms = [r["py_ms"] for r in ok if r.get("py_ms") is not None]
    rs_ms = [r["rs_ms"] for r in ok if r.get("rs_ms") is not None]
    # A row where one engine's arm timed out (or cooled down) while the other's
    # ran compares a degraded page with a full one: that is latency, not ranking.
    # Parity is judged on the rows where both engines ran the same arms; the rest
    # are counted by which arm differed and how.
    same = [r for r in ok if (r.get("py_arms") or {}) == (r.get("rs_arms") or {})]
    arm_mismatch: dict[str, int] = {}
    for r in ok:
        pa, ra = r.get("py_arms") or {}, r.get("rs_arms") or {}
        for arm in sorted(set(pa) | set(ra)):
            if pa.get(arm) != ra.get(arm):
                key = f"{arm} py={pa.get(arm)} rs={ra.get(arm)}"
                arm_mismatch[key] = arm_mismatch.get(key, 0) + 1
    served: dict[str, int] = {}
    for r in rows:
        k = r.get("served", "python")
        served[k] = served.get(k, 0) + 1
    return {
        "rows": len(rows),
        "served": served,
        "compared": len(ok),
        "errors": errors,
        "mean_top5_overlap": (sum(r["overlap"] for r in ok) / len(ok)) if ok else None,
        "same_arms": len(same),
        "mean_top5_overlap_same_arms": (
            (sum(r["overlap"] for r in same) / len(same)) if same else None
        ),
        "arm_mismatch": arm_mismatch,
        "python_ms": {"p50": _pct(py_ms, 0.5), "p95": _pct(py_ms, 0.95)},
        "rust_ms": {"p50": _pct(rs_ms, 0.5), "p95": _pct(rs_ms, 0.95)},
        "divergences": len(div),
        "divergent": div,
    }


def log_files(logs: Path) -> list[Path]:
    """Every node's shadow file in ``logs``, the pre-host ``shadow.jsonl`` included."""
    return sorted(p for p in logs.glob("shadow*.jsonl") if p.is_file())


def read_rows(
    path: Path | list[Path], since: float | None = None, host_name: str | None = None
) -> list[dict]:
    """Rows of the shadow file(s) and their rotated siblings, oldest first."""
    paths = path if isinstance(path, list) else [path]
    files = [p.with_name(f"{p.name}.{n}") for p in paths for n in (3, 2, 1)] + paths
    out: list[dict] = []
    for f in files:
        if not f.exists():
            continue
        for line in f.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if not isinstance(r, dict) or (since is not None and r.get("ts", 0) < since):
                continue
            if host_name is not None and r.get("host") != host_name:
                continue
            out.append(r)
    out.sort(key=lambda r: r.get("ts", 0))
    return out


def format_report(s: dict, days: float | None = None) -> str:
    def f(v, nd=4):
        return "n/a" if v is None else f"{v:.{nd}f}"

    span = f" (last {days:g} days)" if days else ""
    lines = [
        f"shadow-read parity{span}",
        f"rows {s['rows']} (served by {s.get('served') or {}}), compared {s['compared']}, "
        f"errors {sum(s['errors'].values())}" + (f" {s['errors']}" if s["errors"] else ""),
        f"mean top-5 overlap {f(s['mean_top5_overlap'])}  (target >= 0.99)",
        f"  on the {s['same_arms']} rows where both engines ran the same arms: "
        f"{f(s['mean_top5_overlap_same_arms'])}",
    ]
    for key, n in sorted(s["arm_mismatch"].items(), key=lambda kv: -kv[1]):
        lines.append(f"  arm differed: {key} x{n}")
    lines += [
        f"python ms p50 {f(s['python_ms']['p50'], 1)}  p95 {f(s['python_ms']['p95'], 1)}",
        f"rust   ms p50 {f(s['rust_ms']['p50'], 1)}  p95 {f(s['rust_ms']['p95'], 1)}"
        "  (target rust p95 <= python p95)",
        f"divergences {s['divergences']}",
    ]
    for d in s["divergent"]:
        lines.append(f"  q={d['q']} overlap={d['overlap']} py={d['py_ids']} rs={d['rs_ids']}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    import argparse

    ap = argparse.ArgumentParser(prog="skmemory-shadow-report", description=__doc__.split("\n")[0])
    ap.add_argument("--file", help="one shadow file (default: every node's in the agent's logs)")
    ap.add_argument("--host", help="only rows written by this node")
    ap.add_argument("--days", type=float, help="only the last N days")
    ap.add_argument("--json", action="store_true", help="machine-readable output")
    a = ap.parse_args(argv)
    if a.file:
        paths = [Path(a.file)]
    else:
        from .agents import get_agent_paths

        paths = log_files(Path(get_agent_paths()["logs"]))
    since = time.time() - a.days * 86400 if a.days else None
    s = summarize(read_rows(paths, since, a.host))
    print(json.dumps(s, indent=2) if a.json else format_report(s, a.days))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
