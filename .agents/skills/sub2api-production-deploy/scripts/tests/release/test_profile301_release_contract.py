"""Profile 301 upgrades the binary and preserves the 300 migration catalog."""
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from release.migration_planner import catalog_sha256, discover_migration_catalog, plan_migrations
from release.paths import WORKSPACE
from release.profiles import CURRENT_RELEASE_PROFILE, get_profile, get_release_profile


def test_profile_301_is_a_version_only_successor():
    registry = json.loads((WORKSPACE / ".agents/skills/sub2api-fork-extension-audit/references/extensions.yaml").read_bytes())
    expected = {
        "version": "0.2.32-baiyu", "parent": "300", "gate_schema": 2, "new_migrations": [],
        "release_policy": {"compatibility_image": "production_current", "migration_source": "database_state"},
    }
    profile = get_profile("301")
    assert {k: profile[k] for k in expected} == registry["historical_profiles"]["301"] == expected
    assert get_profile("300")["version"] == "0.2.31-baiyu"
    with pytest.raises(ValueError, match="historical"):
        get_release_profile("300")
    if CURRENT_RELEASE_PROFILE == "301":
        assert get_release_profile("301") == profile
        assert registry["current_profile"] == dict(expected, id="301", status="pending")
        assert (WORKSPACE / "backend/cmd/server/VERSION").read_text().strip() == profile["version"]
    else:
        with pytest.raises(ValueError, match="historical"):
            get_release_profile("301")
    with pytest.raises(ValueError, match="unknown release profile"):
        get_release_profile(str(int(CURRENT_RELEASE_PROFILE) + 1))


def test_profile_301_upgrading_from_298_still_requires_all_pending_migrations():
    catalog = discover_migration_catalog(WORKSPACE)
    if CURRENT_RELEASE_PROFILE != "301":
        catalog = [entry for entry in catalog if entry["filename"] <= "329_usage_logs_image_billing_size_8k.sql"]
    assert catalog_sha256(catalog) == "927fdf230c9b62719488167a92e3a88959903aa4c49085055767c467749d0525"
    pending = get_profile("299")["new_migrations"] + get_profile("300")["new_migrations"]
    assert len(catalog) == 380 and len(pending) == 11
    for completed in range(12):
        applied = {row["filename"]: row["checksum"] for row in catalog[:369 + completed]}
        plan = plan_migrations(catalog, applied)
        assert plan["existing_checksums_verified"]
        assert [row["filename"] for row in plan["pending"]] == pending[completed:]
    applied[pending[-1]] = "0" * 64
    assert not plan_migrations(catalog, applied)["existing_checksums_verified"]
