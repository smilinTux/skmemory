"""Hardening from the 2026-12-24 external audit: file modes, DSN default, reader policy."""

from __future__ import annotations

import asyncio
import os
import stat
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlparse

import pytest

from skmemory import mcp_server
from skmemory.atomic_io import create_private
from skmemory.backends.sqlite_backend import SQLiteBackend
from skmemory.journal import Journal
from skmemory.ledger import Ledger
from skmemory.store import MemoryStore


@pytest.fixture
def loose_umask():
    old = os.umask(0)
    yield
    os.umask(old)


def _mode(p: Path) -> int:
    return stat.S_IMODE(p.stat().st_mode)


def test_store_files_are_owner_only(tmp_path: Path, loose_umask) -> None:
    store = MemoryStore(primary=SQLiteBackend(base_path=str(tmp_path / "memory")))
    keep = store.snapshot(title="keep", content="private")
    gone = store.snapshot(title="gone", content="private")
    store.forget(gone.id)
    Ledger(tmp_path / "memory", host="h").record("skill", "1", "served")
    Journal(path=str(tmp_path / "memory" / "journal.md"))._ensure_file()
    files = [p for p in (tmp_path / "memory").rglob("*") if p.is_file()]
    assert any(p.stem == keep.id for p in files) and any(p.name == "index.db" for p in files)
    assert {p.name: oct(_mode(p)) for p in files if _mode(p) & 0o077} == {}


def test_create_private_leaves_an_existing_file_alone(tmp_path: Path) -> None:
    p = tmp_path / "x"
    p.write_text("data")
    p.chmod(0o640)
    create_private(p)
    assert p.read_text() == "data" and _mode(p) == 0o640
    create_private(tmp_path / "no" / "such" / "dir")  # best effort, never raises


@pytest.mark.parametrize("name", ["pgvector_backend", "age_backend"])
def test_default_dsn_carries_no_password(name: str) -> None:
    # A fresh interpreter: the default is read at import, and reloading the module
    # here would break isinstance checks in every later test.
    env = {k: v for k, v in os.environ.items() if k != "SKMEMORY_PG_DSN"}
    code = f"from skmemory.backends import {name} as m; print(m.DEFAULT_DSN)"
    out = subprocess.run(
        [sys.executable, "-c", code], env=env, capture_output=True, text=True, check=True
    )
    url = urlparse(out.stdout.strip().splitlines()[-1])
    assert (url.username, url.password, url.hostname) == ("postgres", None, "localhost")


def _call(name: str, args: dict) -> str:
    return asyncio.run(mcp_server.call_tool(name, args))[0].text


@pytest.mark.parametrize(
    "tool", sorted(t for t, (c, _) in mcp_server.TOOL_READER_POLICY.items() if c == "owner-only")
)
def test_owner_only_is_refused_from_the_table_before_a_store_opens(tool, monkeypatch) -> None:
    def boom(*a, **k):
        raise AssertionError("store opened for a refused call")

    monkeypatch.setattr(mcp_server, "_get_store", boom)
    assert "owner-only" in _call(tool, {"reader": "@public"})
    monkeypatch.setenv("SKMEMORY_READER", "@public")
    assert "owner-only" in _call(tool, {})


def test_a_tool_without_a_policy_is_refused(monkeypatch) -> None:
    monkeypatch.delitem(mcp_server.TOOL_READER_POLICY, "memory_search")
    monkeypatch.setattr(mcp_server, "_get_store", lambda *a, **k: pytest.fail("store opened"))
    assert "Unknown tool" in _call("memory_search", {"query": "x"})
