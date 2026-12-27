"""Profile 302 advances the version without replaying the 8K constraint."""
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from release.migration_planner import catalog_sha256, discover_migration_catalog, plan_migrations
from release.paths import WORKSPACE
from release.profiles import CURRENT_RELEASE_PROFILE, get_profile, get_release_profile


IMAGE_SIZE_MIGRATION = "329_usage_logs_image_billing_size_8k.sql"
OFFICIAL_IMAGE_SIZE_MIGRATION = "254_allow_8k_image_usage.sql"


def test_profile_302_is_a_version_only_successor():
    registry = json.loads((WORKSPACE / ".agents/skills/sub2api-fork-extension-audit/references/extensions.yaml").read_bytes())
    expected = {
        "version": "0.2.33-baiyu", "parent": "301", "gate_schema": 2, "new_migrations": [],
        "release_policy": {"compatibility_image": "production_current", "migration_source": "database_state"},
    }
    profile = get_profile("302")
    assert {key: profile[key] for key in expected} == registry["historical_profiles"]["302"] == expected
    assert get_profile("301")["parent"] == "300"
    assert get_profile("301")["new_migrations"] == []
    with pytest.raises(ValueError, match="historical"):
        get_release_profile("301")
    if CURRENT_RELEASE_PROFILE == "302":
        assert get_release_profile("302") == profile
        assert registry["current_profile"] == dict(expected, id="302", status="pending")
        assert (WORKSPACE / "backend/cmd/server/VERSION").read_text().strip() == expected["version"]
    else:
        with pytest.raises(ValueError, match="historical"):
            get_release_profile("302")
    with pytest.raises(ValueError, match="unknown release profile"):
        get_release_profile(str(int(CURRENT_RELEASE_PROFILE) + 1))


def test_profile_302_keeps_the_8k_constraint_at_329_exactly_once():
    catalog = discover_migration_catalog(WORKSPACE)
    names = {row["filename"] for row in catalog}
    assert OFFICIAL_IMAGE_SIZE_MIGRATION not in names
    if CURRENT_RELEASE_PROFILE != "302":
        catalog = [row for row in catalog if row["filename"] <= IMAGE_SIZE_MIGRATION]
    assert len(catalog) == 380
    assert catalog_sha256(catalog) == "927fdf230c9b62719488167a92e3a88959903aa4c49085055767c467749d0525"
    assert [entry["filename"] for entry in catalog[-2:]] == ["328_group_image_price_8k.sql", IMAGE_SIZE_MIGRATION]
    applied = {row["filename"]: row["checksum"] for row in catalog[:-1]}
    assert [row["filename"] for row in plan_migrations(catalog, applied)["pending"]] == [IMAGE_SIZE_MIGRATION]
    applied[IMAGE_SIZE_MIGRATION] = catalog[-1]["checksum"]
    result = plan_migrations(catalog, applied)
    assert result["existing_checksums_verified"]
    assert result["pending"] == []
