"""Real channel ids and people live in the operator's private config, not the repo.

The packaged ``audience_config.json`` used to BE the operator's config, so a public
repo and every wheel carried real chat ids and names. It is now a placeholder,
and both engines read the operator's private file first.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path

import pytest

from skmemory import audience, engine
from skmemory.audience import AudienceLevel, AudienceResolver, default_config_path

REPO = Path(__file__).resolve().parents[1]


def _cfg(path: Path, channel: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "channels": {channel: {"context_tag": "@work:x", "members": ["Pat"]}},
                "people": {"Pat": {"trust_level": 2, "never_share": []}},
            }
        )
    )
    return path


@pytest.fixture
def home(tmp_path: Path, monkeypatch) -> Path:
    monkeypatch.delenv("SKMEMORY_HOME", raising=False)
    # setenv first, so teardown also removes the value the shim exports in-process
    monkeypatch.setenv(audience.AUDIENCE_CONFIG_ENV, "")
    monkeypatch.delenv(audience.AUDIENCE_CONFIG_ENV)
    monkeypatch.setenv("SKCAPSTONE_HOME", str(tmp_path))
    monkeypatch.setattr("skmemory.agents.get_active_agent", lambda *a, **k: "pat")
    monkeypatch.setattr(audience, "_DEFAULT_CONFIG_PATH", audience._PACKAGED_CONFIG_PATH)
    monkeypatch.setattr(engine, "_set_by_shim", None)
    return tmp_path


def test_lookup_order(home: Path, monkeypatch) -> None:
    assert default_config_path() == audience._PACKAGED_CONFIG_PATH
    shared = _cfg(home / "config" / "audience_config.json", "shared")
    assert default_config_path() == shared
    own = _cfg(home / "agents" / "pat" / "config" / "audience_config.json", "own")
    assert default_config_path() == own
    monkeypatch.setenv(audience.AUDIENCE_CONFIG_ENV, "/operator/choice.json")
    assert default_config_path() == Path("/operator/choice.json")


def test_python_and_rust_read_the_same_private_file(home: Path) -> None:
    shared = _cfg(home / "config" / "audience_config.json", "room")
    engine.ensure_audience_config()
    assert Path(os.environ[engine.AUDIENCE_ENV]) == shared
    assert AudienceResolver().resolve_audience("room").min_trust == AudienceLevel.WORK_CIRCLE


def test_missing_operator_file_fails_closed(home: Path, monkeypatch) -> None:
    _cfg(home / "config" / "audience_config.json", "room")
    monkeypatch.setenv(audience.AUDIENCE_CONFIG_ENV, str(home / "gone.json"))
    assert AudienceResolver().resolve_audience("room").min_trust == AudienceLevel.PUBLIC


def test_packaged_config_is_a_placeholder() -> None:
    cfg = json.loads(audience._PACKAGED_CONFIG_PATH.read_text(encoding="utf-8"))
    for cid in cfg["channels"]:
        assert re.fullmatch(r"(telegram:0{6}\d{4}|-10{9}\d{3})", cid), cid


def test_no_real_telegram_group_ids_in_tracked_files() -> None:
    """A Telegram supergroup id is ``-100`` plus ten digits; placeholders are zero padded."""
    try:
        out = subprocess.run(
            ["git", "grep", "-nIE", r"(^|[^0-9])-?100[1-9][0-9]{9}([^0-9]|$)"],
            cwd=REPO,
            capture_output=True,
            text=True,
        )
    except FileNotFoundError:
        pytest.skip("git not available")
    if out.returncode == 128:
        pytest.skip("not a git checkout")
    assert out.stdout == ""
