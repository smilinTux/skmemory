"""Whose words a memory holds, as opposed to who wrote it down.

One narrator (the agent) saves nearly everything, so "who saved it" says nothing
about "whose words or decision is this". Every new memory records both in
``metadata``: ``written_by`` (the agent) and ``voice``:

``owner``     the operator's own words, or a decision they made
``ours``      worked out together, and the operator agreed
``narrator``  the agent's own thought, summary, dream or guess
``other``     someone else, named in ``voice_name``
``unknown``   nobody can tell

``owner`` and ``ours`` are never taken on the caller's word: :func:`check_claim`
looks the quote up in the operator's own message and records the memory as
``narrator`` when it is not there. The keys live in ``metadata`` so a node on an
older version carries them through a re-save.

RECORD ONLY: nothing here changes what search returns or in which order.

Older memories are not rewritten. :func:`voice_of` reads the recorded voice, else
derives it from the ``sender:`` tag every single-message Telegram memory carries,
else from a source that only an agent writes under, else says ``unknown``.

Who the operator is comes from the private audience config::

    "voices": {"owner": {"name": "chef", "senders": ["Their Telegram Name"]},
               "narrators": {"lumina": ["lumina"]}}

What the check cannot see: a transcript records what was typed into the session,
not who typed it. Known automation is skipped (:data:`_AUTOMATION`), but a prompt
another agent types into a session looks like the operator's.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Iterator
from functools import lru_cache
from pathlib import Path
from typing import Any

from .tiers import _GENERATED_SOURCES, tier_for_source

VOICES = ("owner", "ours", "narrator", "other", "unknown")
KEYS = ("written_by", "voice", "voice_name", "voice_evidence", "voice_claim")
SENDER_TAG = "sender:"
MIN_OWNER_QUOTE = 12  # characters; "yes" proves agreement (ours), not authorship

_UUID = re.compile(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}")
_PASTED = re.compile(r"<pasted_content\b.*?</pasted_content[^>]*>", re.S)
_AUTOMATION = (
    "<",  # command output, task notifications, reminders
    "[SYSTEM NOTIFICATION",
    "[automatic message",
    "Update on pull request",
    "Continue where you left off.",
    "This session is being continued",
)


@lru_cache(maxsize=4)
def _voices_config(path: str, _mtime: int) -> dict:
    try:
        cfg = json.loads(Path(path).read_text(encoding="utf-8")).get("voices")
    except (OSError, ValueError, AttributeError):
        return {}
    return cfg if isinstance(cfg, dict) else {}


def voices_config() -> dict:
    """The ``voices`` block of the audience config; empty when there is none."""
    from .audience import default_config_path

    path = default_config_path()
    try:
        return _voices_config(str(path), path.stat().st_mtime_ns)
    except OSError:
        return {}


def _fold(text: str) -> str:
    return " ".join(str(text).split()).casefold()


def _said_in(quote: str, text: str) -> bool:
    """Whether the folded ``quote`` is in ``text`` as whole words ("yes" is not "yesterday")."""
    return re.search(rf"(?<!\w){re.escape(quote)}(?!\w)", _fold(text)) is not None


def _agent() -> str | None:
    from .agents import get_active_agent

    return get_active_agent()


def _named(voice: str, name: str | None) -> dict[str, str]:
    return {"voice": voice, "voice_name": name} if name else {"voice": voice}


def classify_sender(sender: str, *, agent: str | None = None) -> dict[str, str]:
    """Voice of a message from ``sender``, by the name the platform recorded."""
    cfg, who = voices_config(), _fold(sender)
    agent = agent or _agent()
    owner = cfg.get("owner") or {}
    owner_names = {_fold(s) for s in owner.get("senders") or []}
    if who in owner_names:
        return _named("owner", owner.get("name"))
    mine = {_fold(agent)} if agent else set()
    mine |= {_fold(s) for s in (cfg.get("narrators") or {}).get(agent) or []}
    if who in mine:
        return _named("narrator", agent)
    # Without a configured operator a stranger cannot be told from them.
    return _named("other" if owner_names else "unknown", sender)


def _sender(source: str | None, tags: Any) -> str | None:
    """The one Telegram sender a memory names, or None."""
    if not (source or "").startswith("telegram"):
        return None
    found = {t[len(SENDER_TAG) :] for t in tags or [] if str(t).startswith(SENDER_TAG)}
    return found.pop() if len(found) == 1 else None


def default_voice(source: str | None, tags: Any, *, tier: str | None = None) -> dict[str, str]:
    """Voice when nobody claimed one: the sender, an agent-only source, or unknown."""
    sender = _sender(source, tags)
    if sender:
        return classify_sender(sender)
    if (tier or tier_for_source(source)) == "self-generated":
        return _named("narrator", _agent())
    return {"voice": "unknown"}


def voice_of(memory: Any) -> dict[str, str]:
    """``{"voice", "voice_name"?}`` of any memory, recorded or derived. Never writes."""
    meta = getattr(memory, "metadata", None) or {}
    if meta.get("voice") in VOICES:
        return _named(meta["voice"], meta.get("voice_name"))
    source = (getattr(memory, "source", None) or "").strip().lower()
    sender = _sender(source, getattr(memory, "tags", None))
    if sender:
        return classify_sender(sender)
    if source in _GENERATED_SOURCES or source.startswith("hook:"):
        return _named("narrator", _agent())
    return {"voice": "unknown"}


def stamp(
    metadata: dict[str, Any], source: str | None, tags: Any, tier: str | None
) -> dict[str, Any]:
    """Add ``written_by`` and ``voice`` to a new memory's metadata, keeping given ones."""
    if "voice" not in metadata:
        metadata.update(default_voice(source, tags, tier=tier))
    if "written_by" not in metadata and (agent := _agent()):
        metadata["written_by"] = agent
    return metadata


def strip(metadata: dict[str, Any] | None) -> dict[str, Any]:
    """Drop caller-supplied voice keys: only :func:`check_claim` may set them."""
    return {k: v for k, v in (metadata or {}).items() if k not in KEYS}


def _transcript_messages(session_id: str) -> Iterator[str]:
    """What was typed into a Claude Code session, without tool output or automation."""
    root = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude") / "projects"
    for path in root.glob(f"*/{session_id}.jsonl"):
        with path.open(encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if '"user"' not in line and '"queued_command"' not in line:
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if any(
                    row.get(k) for k in ("isMeta", "isCompactSummary", "isSidechain", "origin")
                ):
                    continue
                att = row.get("attachment") or {}
                if row.get("type") == "user":
                    body = (row.get("message") or {}).get("content")
                elif att.get("type") == "queued_command" and att.get("commandMode") == "prompt":
                    body = att.get("prompt")
                else:
                    continue
                blocks = [{"type": "text", "text": body}] if isinstance(body, str) else body or []
                for block in blocks:
                    if not isinstance(block, dict) or block.get("type") != "text":
                        continue
                    text = _PASTED.sub(" ", str(block.get("text") or "")).strip()
                    if text and not text.startswith(_AUTOMATION):
                        yield text


def _owner_messages(ref: str, store: Any) -> Iterator[str]:
    """The operator's messages ``ref`` points at: a session or one of their memories."""
    kind, _, session = ref.partition(":")
    if kind == "claude":
        if _UUID.fullmatch(session):
            yield from _transcript_messages(session)
        return
    memory = store.recall(ref)
    if memory is not None and voice_of(memory)["voice"] == "owner":
        yield memory.content


def check_claim(
    store: Any,
    content: str,
    *,
    voice: str | None = None,
    quote: str | None = None,
    ref: str | None = None,
    name: str | None = None,
    tier: str | None = None,
) -> dict[str, Any]:
    """Voice metadata for an explicit store.

    ``owner`` needs ``quote`` to be in ``content`` and in the operator's message;
    ``ours`` needs the quote of their agreement in their message. ``ref`` is
    ``claude:<session id>`` (default: the running session) or a memory id. A claim
    that fails is stored as ``narrator`` with the reason in ``voice_claim``.
    """
    mine = _named("narrator", _agent())
    if voice is None and tier in ("tool-output", "web"):
        return {"voice": "unknown"}  # a page's or a tool's words, not the agent's
    if voice in (None, "narrator"):
        return mine
    if voice == "other":
        if name and _fold(name):
            return _named("other", " ".join(name.split()))
        return {**mine, "voice_claim": {"voice": voice, "why": "no name given"}}
    if voice not in VOICES:
        return {**mine, "voice_claim": {"voice": str(voice)[:40], "why": "not a voice"}}

    session = os.environ.get("CLAUDE_CODE_SESSION_ID")
    ref = ref or (f"claude:{session}" if session else None)
    said = _fold(quote or "")
    why = None
    if not said:
        why = "no quote given"
    elif voice == "owner" and len(said) < MIN_OWNER_QUOTE:
        why = "quote too short"
    elif voice == "owner" and not _said_in(said, content):
        why = "quote is not in the memory"
    elif not ref:
        why = "no message to check the quote against"
    elif not any(_said_in(said, text) for text in _owner_messages(ref, store)):
        why = "quote not found in the owner's message"
    if why:
        return {**mine, "voice_claim": {"voice": voice, "why": why}}
    evidence = {"ref": ref}
    if voice == "owner":  # already in the content, so storing it discloses nothing new
        evidence["quote"] = " ".join(quote.split())
    owner = (voices_config().get("owner") or {}).get("name")
    return {**_named(voice, owner if voice == "owner" else None), "voice_evidence": evidence}
