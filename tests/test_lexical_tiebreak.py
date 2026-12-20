"""Lexical arms break score ties on id, as skmem_core does.

Near-duplicate memories tie on BM25 exactly. Without a second sort key ParadeDB
returned them in a different order run to run, so the LIMIT kept an arbitrary
subset and the same query could give a different top 5 twice in a row. These pin
the tie-break at the SQL level (no live database).
"""

from __future__ import annotations

import importlib.util

import pytest

needs_psycopg = pytest.mark.skipif(
    importlib.util.find_spec("psycopg") is None, reason="psycopg (pg extra) not installed"
)


class _Cur:
    def __init__(self):
        self.executed = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        self.executed.append((sql, params))

    def fetchall(self):
        return []


class _Conn:
    closed = False

    def __init__(self, cur):
        self._cur = cur

    def cursor(self):
        return self._cur

    def rollback(self):
        pass


def _pg(monkeypatch, bm25: bool):
    monkeypatch.delenv("SKMEMORY_PG_DSN", raising=False)
    from skmemory.backends.pgvector_backend import PGVectorBackend

    be = PGVectorBackend(agent="lumina")
    cur = _Cur()
    be._conn = _Conn(cur)
    be._bm25_available = bm25
    return be, cur


@needs_psycopg
def test_bm25_path_orders_ties_by_id(monkeypatch):
    be, cur = _pg(monkeypatch, bm25=True)
    be.search_lexical("session ended", limit=5)
    sql = cur.executed[-1][0]
    assert "@@@" in sql
    assert "ORDER BY paradedb.score(id) DESC, id LIMIT" in sql


@needs_psycopg
def test_ts_rank_path_orders_ties_by_id(monkeypatch):
    be, cur = _pg(monkeypatch, bm25=False)
    be.search_lexical("session ended", limit=5)
    sql = cur.executed[-1][0]
    assert "ts_rank" in sql
    assert "DESC, id LIMIT" in sql
