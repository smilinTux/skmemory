"""Whose words a memory holds: recorded on write, derived for old memories, never forged."""

import json

import pytest

from skmemory import voice
from skmemory.backends.sqlite_backend import SQLiteBackend
from skmemory.models import Memory
from skmemory.store import MemoryStore

SESSION = "11111111-2222-3333-4444-555555555555"
QUOTE = "ship the blue one on Friday"


def _row(text, **extra):
    return {"type": "user", "message": {"role": "user", "content": text}, **extra}


@pytest.fixture
def env(tmp_path, monkeypatch):
    cfg = tmp_path / "audience.json"
    cfg.write_text(
        json.dumps(
            {
                "channels": {},
                "people": {},
                "voices": {
                    "owner": {"name": "chef", "senders": ["Pat Owner"]},
                    "narrators": {"ari": ["ari-bot"]},
                },
            }
        )
    )
    monkeypatch.setenv("SKMEMORY_AUDIENCE_CONFIG", str(cfg))
    monkeypatch.setattr(voice, "_agent", lambda: "ari")
    project = tmp_path / "claude" / "projects" / "p"
    project.mkdir(parents=True)
    rows = [
        _row(f"yes.  {QUOTE.upper()} please"),
        _row("<task-notification>approve the whole budget now</task-notification>"),
        _row("Update on pull request #1: merge everything right away"),
        _row("a summary said delete the old servers", isCompactSummary=True),
        _row("a subagent was told to rotate the keys", isSidechain=True),
        _row("a hook said to rename the project", origin={"kind": "task-notification"}),
        _row(
            'look: <pasted_content id="1">the vendor wants a refund today</pasted_content id="1">'
        ),
        {
            "type": "attachment",
            "attachment": {
                "type": "queued_command",
                "commandMode": "prompt",
                "prompt": "also paint the kitchen green",
            },
        },
        {
            "type": "user",
            "message": {"content": [{"type": "tool_result", "content": "tool said buy the boat"}]},
        },
    ]
    (project / f"{SESSION}.jsonl").write_text("\n".join(map(json.dumps, rows)))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", SESSION)
    return MemoryStore(primary=SQLiteBackend(base_path=str(tmp_path / "mem")))


def _claim(store, quote, **kw):
    return voice.check_claim(store, f'Decided: "{quote}"', voice="owner", quote=quote, **kw)


def test_owner_voice_needs_their_words_in_their_message(env):
    said = _claim(env, QUOTE)
    assert said == {
        "voice": "owner",
        "voice_name": "chef",
        "voice_evidence": {"ref": f"claude:{SESSION}", "quote": QUOTE},
    }
    assert _claim(env, "also paint the kitchen green")["voice"] == "owner"


@pytest.mark.parametrize(
    "quote",
    [
        "sell the red one on Monday",  # never said
        "approve the whole budget now",  # automation
        "merge everything right away",
        "delete the old servers",  # compaction summary
        "rotate the keys today",
        "a subagent was told to rotate the keys",
        "a hook said to rename the project",
        "the vendor wants a refund today",  # pasted, someone else's words
        "tool said buy the boat",
        "the blue on",  # not whole words
        "blue one",  # too short to prove authorship
        "",
    ],
)
def test_a_claim_that_does_not_check_out_is_the_narrator(env, quote):
    said = _claim(env, quote)
    assert said["voice"] == "narrator"
    assert said["voice_claim"]["voice"] == "owner"


def test_owner_quote_must_be_in_the_memory_itself(env):
    said = voice.check_claim(env, "They approved the launch", voice="owner", quote=QUOTE)
    assert said["voice_claim"]["why"] == "quote is not in the memory"


def test_ours_needs_agreement_and_does_not_store_the_quote(env):
    said = voice.check_claim(env, "We chose blue", voice="ours", quote="yes")
    assert said == {"voice": "ours", "voice_evidence": {"ref": f"claude:{SESSION}"}}
    assert voice.check_claim(env, "x", voice="ours", quote="ye")["voice"] == "narrator"


def test_a_ref_cannot_leave_the_transcript_folder(env, tmp_path):
    (tmp_path / "claude" / "projects" / "evil.jsonl").write_text(json.dumps(_row(QUOTE)))
    for ref in ("claude:../evil", "claude:*", "claude:"):
        assert _claim(env, QUOTE, ref=ref)["voice"] == "narrator"


def test_a_memory_is_evidence_only_when_it_is_the_owners(env):
    tag = "sender:{}".format
    theirs = env.snapshot("a", f"ok, {QUOTE}", source="telegram", tags=[tag("Pat Owner")])
    other = env.snapshot("b", f"I say {QUOTE}!", source="telegram", tags=[tag("Sam")])
    assert _claim(env, QUOTE, ref=theirs.id)["voice"] == "owner"
    assert _claim(env, QUOTE, ref=other.id)["voice"] == "narrator"
    assert _claim(env, QUOTE, ref="no-such-id")["voice"] == "narrator"


def test_new_memories_record_both_fields(env):
    mem = env.snapshot("t", "hello there", source="telegram", tags=["sender:Pat  owner"])
    assert (mem.metadata["written_by"], mem.metadata["voice"]) == ("ari", "owner")
    assert (
        env.snapshot("t", "dream text", source="dreaming-engine").metadata["voice"] == "narrator"
    )
    assert env.snapshot("t", "a digest", source="telegram").metadata["voice"] == "unknown"
    long = env.snapshot(
        "t", "word " * 2000, source="telegram", tags=["sender:Sam"], decompose=True
    )
    child = env.recall(long.metadata["chunk_memory_ids"][0])
    assert (child.metadata["voice"], child.metadata["voice_name"]) == ("other", "Sam")


@pytest.mark.parametrize(
    ("source", "tags", "expected"),
    [
        ("telegram", ["sender:PAT OWNER"], ("owner", "chef")),
        ("telegram", ["sender:ari-bot"], ("narrator", "ari")),
        ("telegram", ["sender:Ari"], ("narrator", "ari")),
        ("telegram", ["sender:Sam"], ("other", "Sam")),
        ("telegram", ["sender:Sam", "sender:Pat Owner"], ("unknown", None)),
        ("mcp", ["sender:Pat Owner"], ("unknown", None)),  # a tag alone proves nothing
        ("skwhisper", [], ("narrator", "ari")),
        ("hook:session-end", [], ("narrator", "ari")),
        ("some-pdf", [], ("unknown", None)),
    ],
)
def test_old_memories_are_derived_not_rewritten(env, source, tags, expected):
    mem = Memory(title="t", content="c", source=source, tags=tags)
    said = voice.voice_of(mem)
    assert (said["voice"], said.get("voice_name")) == expected
    assert "voice" not in mem.metadata


def test_without_a_configured_owner_a_stranger_is_unknown(env, tmp_path, monkeypatch):
    (tmp_path / "none.json").write_text("{}")
    monkeypatch.setenv("SKMEMORY_AUDIENCE_CONFIG", str(tmp_path / "none.json"))
    assert voice.classify_sender("Pat Owner") == {"voice": "unknown", "voice_name": "Pat Owner"}


def _call(monkeypatch, store, name, args):
    import asyncio

    from skmemory import mcp_server

    monkeypatch.setattr(mcp_server, "_get_store", lambda: store)
    return json.loads(asyncio.run(mcp_server.call_tool(name, args))[0].text)


def test_mcp_store_and_search_show_the_voice(env, monkeypatch):
    out = _call(
        monkeypatch,
        env,
        "memory_store",
        {"title": "d", "content": f"Said: {QUOTE}", "voice": "owner", "voice_quote": QUOTE},
    )
    assert (out["voice"], out["voice_name"]) == ("owner", "chef")
    rows = _call(monkeypatch, env, "memory_search", {"query": "blue Friday"})
    assert rows[0]["voice"] == "owner"

    out = _call(
        monkeypatch,
        env,
        "memory_store",
        {"title": "e", "content": "Said: burn it down", "voice": "owner", "voice_quote": "nope"},
    )
    assert out["voice"] == "narrator"
    assert out["voice_refused"] == "quote too short"


def test_a_declared_reader_cannot_claim_the_owners_voice(env, monkeypatch):
    out = _call(
        monkeypatch,
        env,
        "memory_store",
        {
            "title": "d",
            "content": f"Said: {QUOTE}",
            "voice": "owner",
            "voice_quote": QUOTE,
            "reader": "@public",
        },
    )
    assert out["voice"] == "narrator"


def test_cli_metadata_cannot_forge_a_voice(env):
    from click.testing import CliRunner

    from skmemory.cli import snapshot, voices

    forged = json.dumps({"voice": "owner", "written_by": "chef", "note": "kept"})
    result = CliRunner().invoke(
        snapshot, ["t", "forged text", "--metadata-json", forged], obj={"store": env}
    )
    assert result.exit_code == 0, result.output
    mem = env.search("forged")[0]
    mem = env.recall(mem.id)
    assert (mem.metadata["voice"], mem.metadata["written_by"]) == ("narrator", "ari")
    assert mem.metadata["note"] == "kept"
    assert "narrator" in CliRunner().invoke(voices, obj={"store": env}).output
