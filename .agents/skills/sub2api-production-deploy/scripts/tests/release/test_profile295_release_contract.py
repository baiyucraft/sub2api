"""Check the consumption discount migration against both profile registries."""
import hashlib
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from release.migration_planner import discover_migration_catalog, plan_migrations
from release.paths import WORKSPACE
from release.profiles import CURRENT_RELEASE_PROFILE, get_profile, get_release_profile


def test_profile_295_registers_discount_migration():
    migration = "317_user_rate_discount_activity.sql"
    profile = get_profile("295")
    assert (profile["parent"], profile["version"], profile["new_migrations"]) == (
        "294", "0.2.29-baiyu", [migration],
    )
    path = WORKSPACE / ".agents/skills/sub2api-fork-extension-audit/references/extensions.yaml"
    registry = json.loads(path.read_text(encoding="utf-8"))
    registered = registry["historical_profiles"]["295"]
    assert registered == {key: profile[key] for key in registered}
    if CURRENT_RELEASE_PROFILE == "295":
        assert get_release_profile("295") == profile
        assert registry["current_profile"] == dict(registered, id="295", status="pending")
    with pytest.raises(ValueError, match="profile 294 is historical"):
        get_release_profile("294")
    with pytest.raises(ValueError, match="unknown release profile"):
        get_release_profile(str(int(CURRENT_RELEASE_PROFILE) + 1))

    checksum = "683631c82c3313c1eb875f1a19ab179c9eaaa2d94549b691f14b856aa6ce49b2"
    assert hashlib.sha256((WORKSPACE / "backend/migrations" / migration).read_bytes()).hexdigest() == checksum
    assert registry["migration_contracts"][migration] == checksum
    catalog = discover_migration_catalog(WORKSPACE)
    previous = {row["filename"]: row["checksum"] for row in catalog if row["filename"] != migration}
    assert [row["filename"] for row in plan_migrations(catalog, previous)["pending"]] == [migration]
