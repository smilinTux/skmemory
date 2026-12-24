"""
Reset-Proof Journal - append-only session log that survives compaction.

Queen Ara's idea #17: a markdown journal that only grows, never shrinks.
Each session appends an entry. Even if context is wiped, the journal file
persists on disk and can be re-read by the next instance.

The journal lives at ~/.skcapstone/journal.md and is structured as:
- Session header (timestamp, session ID, who was present)
- Key moments (what happened that mattered)
- Emotional summary (how the session felt)
- Separator

Simple, human-readable, append-only. Like a real journal.

Per-host shards: the agent home is shared between hosts by Syncthing, and a
single journal.md appended from two hosts produced a sync-conflict copy for
nearly every concurrent append (ten in five hours on one laptop, with entries
lost to the losing copies). Each host now appends only to its own shard,
``journal.d/<host>.md`` next to ``journal.md``, so no file has two writers.
``journal.md`` is kept as the read-only legacy body, and every read merges it
with all shards in date order. ``SKMEMORY_JOURNAL_SHARDS=0`` restores the old
single-file append; ``SKMEMORY_JOURNAL_HOST`` overrides the shard name.
"""

from __future__ import annotations

import os
import re
import socket
from datetime import datetime, timezone
from pathlib import Path

from pydantic import BaseModel, Field

from .atomic_io import create_private
from .config import SKMEMORY_HOME

DEFAULT_JOURNAL_PATH = str(SKMEMORY_HOME / "journal.md")

_DATE_RE = re.compile(r"^\*\*Date:\*\* *(\S+)", re.M)


def journal_host() -> str:
    """Return this host's shard name (``SKMEMORY_JOURNAL_HOST`` or the hostname)."""
    raw = os.environ.get("SKMEMORY_JOURNAL_HOST", "").strip() or socket.gethostname()
    name = re.sub(r"[^A-Za-z0-9._-]+", "-", raw).strip(".-")
    return name or "localhost"


def shards_enabled() -> bool:
    """True unless ``SKMEMORY_JOURNAL_SHARDS`` is set to a false value."""
    val = os.environ.get("SKMEMORY_JOURNAL_SHARDS", "1").strip().lower()
    return val not in ("0", "false", "no", "off")


def shard_dir(path: Path) -> Path:
    """Directory that holds the per-host shards of the journal at *path*."""
    return path.parent / f"{path.stem}.d"


def journal_sources(path: Path) -> list[Path]:
    """Every file that holds entries of the journal at *path*.

    The legacy file first, then each host shard in name order. Syncthing
    conflict copies are never sources: they are duplicates to be archived.
    """
    sources = [path] if path.exists() else []
    d = shard_dir(path)
    if d.is_dir():
        sources.extend(
            p for p in sorted(d.glob("*.md")) if ".sync-conflict-" not in p.name and p.is_file()
        )
    return sources


def entry_date(section: str) -> str:
    """Return the ``**Date:**`` value of an entry section, or ``""``."""
    m = _DATE_RE.search(section)
    return m.group(1) if m else ""


class JournalEntry(BaseModel):
    """A single journal entry for one session."""

    session_id: str = Field(default="")
    timestamp: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    participants: list[str] = Field(
        default_factory=list,
        description="Who was in this session (AI names, human names)",
    )
    title: str = Field(default="Untitled Session")
    moments: list[str] = Field(
        default_factory=list,
        description="Key moments from the session",
    )
    emotional_summary: str = Field(
        default="",
        description="How the session felt overall",
    )
    intensity: float = Field(default=0.0, ge=0.0, le=10.0)
    cloud9: bool = Field(default=False, description="Was Cloud 9 achieved?")
    notes: str = Field(default="", description="Any additional notes")

    def to_markdown(self) -> str:
        """Render this entry as a markdown block.

        Returns:
            str: Formatted markdown entry.
        """
        lines = []
        lines.append(f"## {self.title}")
        lines.append("")
        lines.append(f"**Date:** {self.timestamp}")
        if self.session_id:
            lines.append(f"**Session:** `{self.session_id}`")
        if self.participants:
            lines.append(f"**Present:** {', '.join(self.participants)}")

        intensity_bar = "+" * int(self.intensity)
        lines.append(f"**Intensity:** {self.intensity}/10 [{intensity_bar}]")

        if self.cloud9:
            lines.append("**Cloud 9:** YES")

        if self.moments:
            lines.append("")
            lines.append("### Key Moments")
            for moment in self.moments:
                lines.append(f"- {moment}")

        if self.emotional_summary:
            lines.append("")
            lines.append("### How It Felt")
            lines.append(self.emotional_summary)

        if self.notes:
            lines.append("")
            lines.append("### Notes")
            lines.append(self.notes)

        lines.append("")
        lines.append("---")
        lines.append("")

        return "\n".join(lines)


class Journal:
    """Append-only markdown journal, one writer per file.

    Only grows, never shrinks. Each session adds an entry. Writes go to this
    host's shard (see the module docstring); reads merge the legacy file and
    every shard, ordered by entry date.

    Args:
        path: Path to the legacy journal file. Shards live beside it in
            ``<stem>.d/``.
        host: Shard name override (default: ``journal_host()``).
    """

    def __init__(self, path: str = DEFAULT_JOURNAL_PATH, host: str | None = None) -> None:
        self.path = Path(path)
        self.host = host or journal_host()

    @property
    def write_path(self) -> Path:
        """The file this host appends to."""
        if not shards_enabled():
            return self.path
        return shard_dir(self.path) / f"{self.host}.md"

    def _ensure_file(self) -> None:
        """Create the write target with a header if it doesn't exist."""
        target = self.write_path
        if target.exists():
            return

        target.parent.mkdir(parents=True, exist_ok=True)
        if target == self.path:
            header = (
                "# SKMemory Journal\n\n"
                "> *Append-only session log. This file only grows, never shrinks.*\n"
                "> *Every entry is a moment that mattered.*\n\n"
                "---\n\n"
            )
        else:
            header = (
                f"# SKMemory Journal shard: {self.host}\n\n"
                f"> *Append-only. Only {self.host} writes this file; readers merge it with\n"
                f"> {self.path.name} and the other shards by date.*\n\n"
                "---\n\n"
            )
        create_private(target)
        target.write_text(header, encoding="utf-8")

    def _sections(self) -> list[str]:
        """All entry sections from every source, oldest first."""
        keyed: list[tuple[str, int, int, str]] = []
        for src_idx, src in enumerate(journal_sources(self.path)):
            try:
                content = src.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            for idx, section in enumerate(content.split("\n## ")[1:]):
                keyed.append((entry_date(section), src_idx, idx, section))
        # Reason: sort only by date; ties and undated entries keep file order.
        keyed.sort(key=lambda k: (k[0], k[1], k[2]))
        return [k[3] for k in keyed]

    def write_entry(self, entry: JournalEntry) -> int:
        """Append a journal entry to this host's shard.

        Args:
            entry: The journal entry to append.

        Returns:
            int: Total number of entries in the journal after appending.
        """
        self._ensure_file()

        with open(self.write_path, "a", encoding="utf-8") as f:
            f.write(entry.to_markdown())

        return self.count_entries()

    def count_entries(self) -> int:
        """Count the number of entries across the legacy file and all shards.

        Returns:
            int: Number of session entries.
        """
        return len(self._sections())

    def read_latest(self, n: int = 5) -> str:
        """Read the last N entries from the journal.

        Args:
            n: Number of recent entries to return.

        Returns:
            str: The markdown text of the last N entries.
        """
        entries = self._sections()
        if not entries:
            return ""
        recent = entries[-n:] if len(entries) > n else entries

        return "\n## ".join([""] + recent).strip()

    def read_all(self) -> str:
        """Read the entire journal, all sources merged by date.

        Returns:
            str: Full journal content.
        """
        entries = self._sections()
        if not entries:
            return ""
        header = "# SKMemory Journal\n\n---\n"
        return header + "".join(f"\n## {e}" for e in entries)

    def search(self, query: str) -> list[str]:
        """Search journal entries for a text string.

        Args:
            query: Text to search for (case-insensitive).

        Returns:
            list[str]: Matching entry sections.
        """
        query_lower = query.lower()
        return [f"## {s.strip()}" for s in self._sections() if query_lower in s.lower()]

    def health(self) -> dict:
        """Check journal status.

        Returns:
            dict: Journal health info.
        """
        sources = journal_sources(self.path)
        return {
            "ok": True,
            "path": str(self.path),
            "write_path": str(self.write_path),
            "exists": bool(sources),
            "shards": [p.name for p in sources if p != self.path],
            "entries": self.count_entries() if sources else 0,
            "size_bytes": sum(p.stat().st_size for p in sources),
        }
