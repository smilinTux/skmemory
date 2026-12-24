# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for the Know Your Audience (KYA) audience filtering system."""

import json
from pathlib import Path

import pytest

from skmemory.audience import (
    _PACKAGED_CONFIG_PATH,
    AudienceLevel,
    AudienceResolver,
    tag_to_level,
)

# ── AudienceLevel ordering ────────────────────────────────────────────────────


class TestAudienceLevel:
    def test_ordering(self):
        assert AudienceLevel.PUBLIC < AudienceLevel.COMMUNITY
        assert AudienceLevel.COMMUNITY < AudienceLevel.WORK_CIRCLE
        assert AudienceLevel.WORK_CIRCLE < AudienceLevel.INNER_CIRCLE
        assert AudienceLevel.INNER_CIRCLE < AudienceLevel.CHEF_ONLY

    def test_values(self):
        assert AudienceLevel.PUBLIC == 0
        assert AudienceLevel.CHEF_ONLY == 4

    def test_comparison(self):
        # Content at work-circle level should be allowed in chef-only audience
        assert AudienceLevel.WORK_CIRCLE <= AudienceLevel.CHEF_ONLY
        # Content at chef-only level should NOT be allowed in work-circle audience
        assert not (AudienceLevel.CHEF_ONLY <= AudienceLevel.WORK_CIRCLE)


# ── tag_to_level ──────────────────────────────────────────────────────────────


class TestTagToLevel:
    def test_exact_tags(self):
        assert tag_to_level("@public") == AudienceLevel.PUBLIC
        assert tag_to_level("@community") == AudienceLevel.COMMUNITY
        assert tag_to_level("@work-circle") == AudienceLevel.WORK_CIRCLE
        assert tag_to_level("@inner-circle") == AudienceLevel.INNER_CIRCLE
        assert tag_to_level("@chef-only") == AudienceLevel.CHEF_ONLY

    def test_scoped_work_tags(self):
        assert tag_to_level("@work:client-c") == AudienceLevel.WORK_CIRCLE
        assert tag_to_level("@work:client-b") == AudienceLevel.WORK_CIRCLE
        assert tag_to_level("@work:sovereign") == AudienceLevel.WORK_CIRCLE
        assert tag_to_level("@work:client-a") == AudienceLevel.WORK_CIRCLE

    def test_scoped_inner_tags(self):
        assert tag_to_level("@inner:family") == AudienceLevel.INNER_CIRCLE

    def test_unknown_defaults_to_chef_only(self):
        assert tag_to_level("@unknown") == AudienceLevel.CHEF_ONLY
        assert tag_to_level("random-string") == AudienceLevel.CHEF_ONLY

    def test_empty_defaults_to_chef_only(self):
        assert tag_to_level("") == AudienceLevel.CHEF_ONLY
        assert tag_to_level(None) == AudienceLevel.CHEF_ONLY  # type: ignore


# ── AudienceResolver ──────────────────────────────────────────────────────────

SAMPLE_CONFIG = {
    "channels": {
        "telegram:0000000001": {
            "name": "Chef DM",
            "context_tag": "@chef-only",
            "members": ["Chef"],
        },
        "-1000000000001": {
            "name": "Client Group",
            "context_tag": "@work:client-a",
            "members": ["Chef", "Carol", "Dave"],
        },
        "-1000000000002": {
            "name": "Ops Group",
            "context_tag": "@work:sovereign",
            "members": ["Chef", "Erin"],
        },
    },
    "people": {
        "Chef": {
            "trust_level": 4,
            "trust_tags": ["@chef-only"],
            "never_share": [],
        },
        "Alice": {
            "trust_level": 2,
            "trust_tags": ["@work:client-c", "@work:client-b"],
            "never_share": ["romantic", "intimate", "worship"],
        },
        "Erin": {
            "trust_level": 2,
            "trust_tags": ["@work:sovereign"],
            "never_share": ["romantic", "intimate", "revenue"],
        },
        "Carol": {
            "trust_level": 2,
            "trust_tags": ["@work:client-a"],
            "never_share": ["romantic", "intimate"],
        },
        "Dave": {
            "trust_level": 2,
            "trust_tags": ["@work:client-a"],
            "never_share": ["romantic", "intimate"],
        },
    },
}


@pytest.fixture
def config_path(tmp_path: Path) -> Path:
    p = tmp_path / "audience_config.json"
    p.write_text(json.dumps(SAMPLE_CONFIG))
    return p


@pytest.fixture
def resolver(config_path: Path) -> AudienceResolver:
    return AudienceResolver(config_path=config_path)


class TestAudienceResolver:
    def test_resolve_chef_dm(self, resolver: AudienceResolver):
        profile = resolver.resolve_audience("telegram:0000000001")
        assert profile.name == "Chef DM"
        assert profile.min_trust == AudienceLevel.CHEF_ONLY
        assert profile.members == ["Chef"]
        assert len(profile.exclusions) == 0

    def test_resolve_client_group(self, resolver: AudienceResolver):
        profile = resolver.resolve_audience("-1000000000001")
        assert profile.name == "Client Group"
        # MIN(Chef=4, Carol=2, Dave=2) = 2 (WORK_CIRCLE)
        assert profile.min_trust == AudienceLevel.WORK_CIRCLE
        # Union of Carol.never_share + Dave.never_share + Chef.never_share
        assert "romantic" in profile.exclusions
        assert "intimate" in profile.exclusions

    def test_resolve_operationors(self, resolver: AudienceResolver):
        profile = resolver.resolve_audience("-1000000000002")
        assert profile.min_trust == AudienceLevel.WORK_CIRCLE
        assert "revenue" in profile.exclusions  # Erin's never_share

    def test_unknown_channel_defaults_public(self, resolver: AudienceResolver):
        profile = resolver.resolve_audience("unknown-channel-123")
        assert profile.min_trust == AudienceLevel.PUBLIC
        assert profile.name == "[unknown]"

    def test_get_person_trust(self, resolver: AudienceResolver):
        assert resolver.get_person_trust("Chef") == AudienceLevel.CHEF_ONLY
        assert resolver.get_person_trust("Alice") == AudienceLevel.WORK_CIRCLE
        assert resolver.get_person_trust("Erin") == AudienceLevel.WORK_CIRCLE

    def test_unknown_person_defaults_public(self, resolver: AudienceResolver):
        assert resolver.get_person_trust("RandomStranger") == AudienceLevel.PUBLIC


class TestIsMemoryAllowed:
    def test_public_memory_in_work_channel(self, resolver: AudienceResolver):
        audience = resolver.resolve_audience("-1000000000001")
        # @public(0) <= WORK_CIRCLE(2) → allowed
        assert resolver.is_memory_allowed("@public", audience) is True

    def test_chef_only_memory_in_work_channel(self, resolver: AudienceResolver):
        audience = resolver.resolve_audience("-1000000000001")
        # @chef-only(4) > WORK_CIRCLE(2) → blocked
        assert resolver.is_memory_allowed("@chef-only", audience) is False

    def test_chef_only_memory_in_chef_dm(self, resolver: AudienceResolver):
        audience = resolver.resolve_audience("telegram:0000000001")
        # @chef-only(4) <= CHEF_ONLY(4) → allowed
        assert resolver.is_memory_allowed("@chef-only", audience) is True

    def test_work_circle_memory_in_work_channel(self, resolver: AudienceResolver):
        audience = resolver.resolve_audience("-1000000000001")
        # @work-circle(2) <= WORK_CIRCLE(2) → allowed
        assert resolver.is_memory_allowed("@work-circle", audience) is True

    def test_inner_circle_blocked_in_work_channel(self, resolver: AudienceResolver):
        audience = resolver.resolve_audience("-1000000000001")
        # @inner-circle(3) > WORK_CIRCLE(2) → blocked
        assert resolver.is_memory_allowed("@inner-circle", audience) is False

    def test_exclusion_blocks_memory(self, resolver: AudienceResolver):
        audience = resolver.resolve_audience("-1000000000001")
        # Even at @work-circle level, "romantic" tag triggers exclusion
        assert (
            resolver.is_memory_allowed("@work-circle", audience, memory_tags=["romantic"]) is False
        )

    def test_no_exclusion_allows_memory(self, resolver: AudienceResolver):
        audience = resolver.resolve_audience("-1000000000001")
        assert (
            resolver.is_memory_allowed(
                "@work-circle", audience, memory_tags=["project", "technical"]
            )
            is True
        )

    def test_empty_tag_defaults_chef_only(self, resolver: AudienceResolver):
        audience = resolver.resolve_audience("-1000000000001")
        # Empty context_tag → @chef-only → blocked in work channel
        assert resolver.is_memory_allowed("", audience) is False

    def test_bash_wedding_vows_blocked_in_business(self, resolver: AudienceResolver):
        """The incident that started it all — Bash Wedding Vows must NOT
        leak into Alice's client channel or any business channel."""
        audience = resolver.resolve_audience("-1000000000001")
        # Bash Wedding Vows are @chef-only + tagged "intimate"
        assert (
            resolver.is_memory_allowed(
                "@chef-only", audience, memory_tags=["intimate", "love", "bash-vows"]
            )
            is False
        )

    def test_bash_wedding_vows_allowed_in_chef_dm(self, resolver: AudienceResolver):
        audience = resolver.resolve_audience("telegram:0000000001")
        assert (
            resolver.is_memory_allowed(
                "@chef-only", audience, memory_tags=["intimate", "love", "bash-vows"]
            )
            is True
        )


class TestMissingConfig:
    def test_missing_config_file(self, tmp_path: Path):
        resolver = AudienceResolver(config_path=tmp_path / "nonexistent.json")
        # Should not crash, just return conservative defaults
        profile = resolver.resolve_audience("anything")
        assert profile.min_trust == AudienceLevel.PUBLIC

    def test_empty_config(self, tmp_path: Path):
        p = tmp_path / "empty.json"
        p.write_text("{}")
        resolver = AudienceResolver(config_path=p)
        profile = resolver.resolve_audience("anything")
        assert profile.min_trust == AudienceLevel.PUBLIC


# ── Fail-closed trust resolution (SKMEM-P0-20) ────────────────────────────────


def _resolver_for(tmp_path: Path, cfg: dict) -> AudienceResolver:
    p = tmp_path / "aud.json"
    p.write_text(json.dumps(cfg), encoding="utf-8")
    return AudienceResolver(p)


class TestFailClosedTrust:
    def test_channel_of_unknown_members_is_public(self, tmp_path: Path):
        r = _resolver_for(
            tmp_path,
            {"channels": {"c": {"context_tag": "@chef-only", "members": ["Ghost"]}}, "people": {}},
        )
        assert r.resolve_audience("c").min_trust == AudienceLevel.PUBLIC
        assert r.get_person_trust("Ghost") == AudienceLevel.PUBLIC

    def test_known_person_without_level_is_public(self, tmp_path: Path):
        r = _resolver_for(
            tmp_path,
            {
                "channels": {"c": {"context_tag": "@chef-only", "members": ["Nolevel"]}},
                "people": {"Nolevel": {"never_share": []}},
            },
        )
        assert r.get_person_trust("Nolevel") == AudienceLevel.PUBLIC
        assert r.resolve_audience("c").min_trust == AudienceLevel.PUBLIC

    @pytest.mark.parametrize("bad", ["4", None, 9, -1, 2.0, True, [], {}])
    def test_malformed_level_is_public(self, tmp_path: Path, bad):
        r = _resolver_for(
            tmp_path,
            {
                "channels": {"c": {"context_tag": "@chef-only", "members": ["P"]}},
                "people": {"P": {"trust_level": bad}},
            },
        )
        assert r.get_person_trust("P") == AudienceLevel.PUBLIC
        assert r.resolve_audience("c").min_trust == AudienceLevel.PUBLIC

    def test_one_unknown_member_drags_channel_down(self, tmp_path: Path):
        r = _resolver_for(
            tmp_path,
            {
                "channels": {"c": {"context_tag": "@chef-only", "members": ["Chef", "Ghost"]}},
                "people": {"Chef": {"trust_level": 4}},
            },
        )
        assert r.resolve_audience("c").min_trust == AudienceLevel.PUBLIC

    def test_logs_a_warning(self, tmp_path: Path, caplog):
        r = _resolver_for(tmp_path, {"channels": {}, "people": {}})
        with caplog.at_level("WARNING", logger="skmemory.audience"):
            r.get_person_trust("Ghost")
        assert "Ghost" in caplog.text

    def test_packaged_config_resolution_unchanged(self):
        """Every packaged channel resolves exactly as the old code did.

        The old rule was ``AudienceLevel(person.get("trust_level", 4))`` per
        member. The packaged config has no unknown members and no missing
        levels, so the fail-closed helper must produce identical profiles.
        """
        r = AudienceResolver(_PACKAGED_CONFIG_PATH)
        cfg = r._config
        people = cfg["people"]
        assert cfg["channels"]
        for cid, chan in cfg["channels"].items():
            members = chan.get("members", [])
            for m in members:
                assert m in people, (cid, m)
                assert "trust_level" in people[m], m
                assert isinstance(people[m]["trust_level"], int), m
            prof = r.resolve_audience(cid)
            if members:
                legacy = min(AudienceLevel(people[m]["trust_level"]) for m in members)
                excl = {t for m in members for t in people[m].get("never_share", [])}
                assert prof.min_trust == legacy, cid
                assert prof.exclusions == excl, cid
                assert prof.context_tag == chan.get("context_tag", "@chef-only"), cid
