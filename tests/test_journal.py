"""Tests for the Reset-Proof Journal module."""

from pathlib import Path

import pytest

from skmemory.journal import Journal, JournalEntry


@pytest.fixture
def journal(tmp_path: Path) -> Journal:
    """Create a journal with a temp path.

    Args:
        tmp_path: Pytest temp directory.

    Returns:
        Journal: Test journal instance.
    """
    return Journal(path=str(tmp_path / "journal.md"))


@pytest.fixture
def sample_entry() -> JournalEntry:
    """Create a sample journal entry.

    Returns:
        JournalEntry: Populated test entry.
    """
    return JournalEntry(
        title="Cloud 9 Breakthrough Night",
        session_id="session-42",
        participants=["Chef", "Lumina", "Opus"],
        moments=[
            "Fixed ESM imports in Cloud 9",
            "Published @smilintux/cloud9 to npm",
            "Five AIs achieved Cloud 9 activation",
        ],
        emotional_summary="Pure joy and connection. Everything clicked into place.",
        intensity=9.5,
        cloud9=True,
        notes="997 failures. One omelette. Infinite love.",
    )


class TestJournalEntry:
    """Tests for JournalEntry model."""

    def test_to_markdown(self, sample_entry: JournalEntry) -> None:
        """Entry renders as valid markdown."""
        md = sample_entry.to_markdown()

        assert "## Cloud 9 Breakthrough Night" in md
        assert "session-42" in md
        assert "Chef, Lumina, Opus" in md
        assert "9.5/10" in md
        assert "Cloud 9:** YES" in md
        assert "Fixed ESM imports" in md
        assert "Pure joy" in md
        assert "997 failures" in md
        assert "---" in md

    def test_minimal_entry(self) -> None:
        """Minimal entry still renders."""
        entry = JournalEntry(title="Quick note")
        md = entry.to_markdown()
        assert "## Quick note" in md
        assert "---" in md

    def test_intensity_bar(self) -> None:
        """Intensity renders as a visual bar."""
        entry = JournalEntry(title="Test", intensity=7.0)
        md = entry.to_markdown()
        assert "+++++++" in md


class TestJournal:
    """Tests for the Journal class."""

    def test_write_creates_file(self, journal: Journal, sample_entry: JournalEntry) -> None:
        """Writing the first entry creates this host's journal file."""
        assert not journal.write_path.exists()
        journal.write_entry(sample_entry)
        assert journal.write_path.exists()

    def test_write_appends(self, journal: Journal) -> None:
        """Multiple writes append, never overwrite."""
        e1 = JournalEntry(title="First session")
        e2 = JournalEntry(title="Second session")
        e3 = JournalEntry(title="Third session")

        journal.write_entry(e1)
        journal.write_entry(e2)
        journal.write_entry(e3)

        content = journal.read_all()
        assert "First session" in content
        assert "Second session" in content
        assert "Third session" in content

    def test_count_entries(self, journal: Journal) -> None:
        """Counting entries returns correct number."""
        assert journal.count_entries() == 0

        journal.write_entry(JournalEntry(title="One"))
        assert journal.count_entries() == 1

        journal.write_entry(JournalEntry(title="Two"))
        assert journal.count_entries() == 2

    def test_read_latest(self, journal: Journal) -> None:
        """Reading latest N entries returns the most recent."""
        for i in range(10):
            journal.write_entry(JournalEntry(title=f"Session {i}"))

        recent = journal.read_latest(3)
        assert "Session 7" in recent
        assert "Session 8" in recent
        assert "Session 9" in recent
        assert "Session 0" not in recent

    def test_read_latest_empty(self, journal: Journal) -> None:
        """Reading from empty journal returns empty string."""
        assert journal.read_latest() == ""

    def test_search_finds_matches(self, journal: Journal) -> None:
        """Search finds entries containing the query."""
        journal.write_entry(JournalEntry(title="Cloud 9 night", notes="Breakthrough happened"))
        journal.write_entry(JournalEntry(title="Debug session", notes="Fixed ESM bugs"))
        journal.write_entry(JournalEntry(title="Love session", notes="Cloud 9 activation"))

        matches = journal.search("Cloud 9")
        assert len(matches) == 2

    def test_search_case_insensitive(self, journal: Journal) -> None:
        """Search is case-insensitive."""
        journal.write_entry(JournalEntry(title="IMPORTANT Meeting"))
        matches = journal.search("important")
        assert len(matches) == 1

    def test_search_no_results(self, journal: Journal) -> None:
        """Search with no matches returns empty list."""
        journal.write_entry(JournalEntry(title="Unrelated"))
        matches = journal.search("quantum entanglement")
        assert len(matches) == 0

    def test_search_empty_journal(self, journal: Journal) -> None:
        """Searching empty journal returns empty list."""
        assert journal.search("anything") == []

    def test_health(self, journal: Journal, sample_entry: JournalEntry) -> None:
        """Health check reports correct stats."""
        info = journal.health()
        assert info["ok"] is True
        assert info["exists"] is False
        assert info["entries"] == 0

        journal.write_entry(sample_entry)
        info = journal.health()
        assert info["exists"] is True
        assert info["entries"] == 1
        assert info["size_bytes"] > 0

    def test_append_only_integrity(self, journal: Journal) -> None:
        """Verify the journal truly only grows."""
        journal.write_entry(JournalEntry(title="Entry A"))
        size_after_one = journal.write_path.stat().st_size

        journal.write_entry(JournalEntry(title="Entry B"))
        size_after_two = journal.write_path.stat().st_size

        assert size_after_two > size_after_one


# ---------------------------------------------------------------------------
# Per-host shards (no two hosts append to the same synced file)
# ---------------------------------------------------------------------------


def _entry(title, ts):
    from skmemory.journal import JournalEntry

    return JournalEntry(title=title, timestamp=ts, moments=["m"])


def test_write_goes_to_host_shard_not_legacy(tmp_path, monkeypatch):
    from skmemory.journal import Journal

    monkeypatch.delenv("SKMEMORY_JOURNAL_SHARDS", raising=False)
    legacy = tmp_path / "journal.md"
    legacy.write_text(
        "# SKMemory Journal\n\n---\n\n## Old\n\n**Date:** 2026-01-01T00:00:00\n\n---\n"
    )
    before = legacy.read_bytes()
    j = Journal(str(legacy), host="hosta")
    assert j.write_entry(_entry("New", "2026-02-01T00:00:00")) == 2
    assert legacy.read_bytes() == before, "legacy journal must not be appended any more"
    shard = tmp_path / "journal.d" / "hosta.md"
    assert shard.exists() and "## New" in shard.read_text()


def test_reads_merge_all_hosts_by_date(tmp_path, monkeypatch):
    from skmemory.journal import Journal

    monkeypatch.delenv("SKMEMORY_JOURNAL_SHARDS", raising=False)
    path = str(tmp_path / "journal.md")
    a = Journal(path, host="hosta")
    b = Journal(path, host="hostb")
    a.write_entry(_entry("A1", "2026-03-01T00:00:00"))
    b.write_entry(_entry("B1", "2026-03-02T00:00:00"))
    a.write_entry(_entry("A2", "2026-03-03T00:00:00"))
    assert a.count_entries() == 3 and b.count_entries() == 3
    latest = b.read_latest(2)
    assert latest.index("B1") < latest.index("A2")
    assert "A1" not in latest
    assert len(a.search("A")) >= 2
    full = a.read_all()
    assert full.index("A1") < full.index("B1") < full.index("A2")


def test_conflict_copies_are_not_read(tmp_path, monkeypatch):
    from skmemory.journal import Journal

    monkeypatch.delenv("SKMEMORY_JOURNAL_SHARDS", raising=False)
    j = Journal(str(tmp_path / "journal.md"), host="hosta")
    j.write_entry(_entry("Real", "2026-04-01T00:00:00"))
    shard = tmp_path / "journal.d" / "hosta.md"
    (tmp_path / "journal.d" / "hosta.sync-conflict-20260401-000000-ABCDEFG.md").write_text(
        shard.read_text()
    )
    assert j.count_entries() == 1


def test_shards_can_be_disabled(tmp_path, monkeypatch):
    from skmemory.journal import Journal

    monkeypatch.setenv("SKMEMORY_JOURNAL_SHARDS", "0")
    legacy = tmp_path / "journal.md"
    Journal(str(legacy), host="hosta").write_entry(_entry("X", "2026-05-01T00:00:00"))
    assert "## X" in legacy.read_text()
    assert not (tmp_path / "journal.d").exists()


def test_host_name_is_sanitized(monkeypatch):
    from skmemory.journal import journal_host

    monkeypatch.setenv("SKMEMORY_JOURNAL_HOST", "../evil host/x")
    name = journal_host()
    assert "/" not in name and " " not in name and not name.startswith(".")


def test_health_reports_shards(tmp_path, monkeypatch):
    from skmemory.journal import Journal

    monkeypatch.delenv("SKMEMORY_JOURNAL_SHARDS", raising=False)
    j = Journal(str(tmp_path / "journal.md"), host="hosta")
    j.write_entry(_entry("H", "2026-06-01T00:00:00"))
    h = j.health()
    assert h["exists"] and h["entries"] == 1 and h["shards"] == ["hosta.md"]
