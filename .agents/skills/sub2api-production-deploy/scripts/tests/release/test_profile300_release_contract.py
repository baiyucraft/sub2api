"""The 8K column follows the frozen profile 299 catalog without reusing 253."""
import hashlib
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from release.migration_planner import catalog_sha256, discover_migration_catalog, plan_migrations
from release.paths import WORKSPACE
from release.profiles import CURRENT_RELEASE_PROFILE, get_profile, get_release_profile

NAME = "328_group_image_price_8k.sql"
CHECK = "329_usage_logs_image_billing_size_8k.sql"
CHECK_SHA = "701c0095d007b7a187ad6928c3d87b3b55af0a5204d276e62698576141aea222"
RAW_SHA = "50556891b462e123d40c02d5f1cacc41de52ad07e17b1732cd8834e2b2ea5cec"
CATALOG_299 = "f95a4e7ec084449e60d1307b0c22d27483d1dce83ef7e22e504c08f72705b70c"
CATALOG_300 = "927fdf230c9b62719488167a92e3a88959903aa4c49085055767c467749d0525"


def test_profile_300_registry_and_byte_identity():
    registry = json.loads((WORKSPACE / ".agents/skills/sub2api-fork-extension-audit/references/extensions.yaml").read_bytes())
    expected = {
        "version": "0.2.31-baiyu", "parent": "299", "gate_schema": 2, "new_migrations": [NAME, CHECK],
        "release_policy": {"compatibility_image": "production_current", "migration_source": "database_state"},
    }
    assert registry["migration_renames"]["official_253_group_image_price_8k"] == NAME
    profile = get_profile("300")
    assert {k: profile[k] for k in expected} == registry["historical_profiles"]["300"] == expected
    if CURRENT_RELEASE_PROFILE == "300":
        assert get_release_profile("300") == profile
        assert registry["current_profile"] == dict(expected, id="300", status="pending")
    with pytest.raises(ValueError, match="historical"):
        get_release_profile("299")
    with pytest.raises(ValueError, match="unknown release profile"):
        get_release_profile(str(int(CURRENT_RELEASE_PROFILE) + 1))
    for name, checksum in [(NAME, RAW_SHA), (CHECK, CHECK_SHA)]:
        path = f"backend/migrations/{name}"
        raw = (WORKSPACE / path).read_bytes()
        assert hashlib.sha256(raw).hexdigest() == registry["migration_contracts"][name] == checksum
        assert all(marker in raw.decode() for marker in registry["migration_assertions"][path])
    assert not (WORKSPACE / "backend/migrations/253_group_image_price_8k.sql").exists()


def test_profile_300_upgrade_and_checksum_conflict():
    catalog = [row for row in discover_migration_catalog(WORKSPACE) if row["filename"] <= CHECK]
    assert catalog_sha256(catalog[:-2]) == CATALOG_299
    assert catalog_sha256(catalog) == CATALOG_300
    assert [row["filename"] for row in catalog[-2:]] == [NAME, CHECK]
    assert not any(row["non_transactional"] for row in catalog[-2:])
    applied = {row["filename"]: row["checksum"] for row in catalog[:-11]}
    assert "253_group_preferred_account_pool.sql" in applied
    for remaining in range(11, -1, -1):
        plan = plan_migrations(catalog, applied)
        assert plan["existing_checksums_verified"]
        assert [row["filename"] for row in plan["pending"]] == [row["filename"] for row in catalog[len(applied):]]
        if remaining:
            row = catalog[-remaining]
            applied[row["filename"]] = row["checksum"]
    wrong = {**applied, "253_group_image_price_8k.sql": applied[NAME]}
    assert not plan_migrations(catalog, wrong)["existing_checksums_verified"]
    for name in (NAME, CHECK):
        assert not plan_migrations(catalog, {**applied, name: "0" * 64})["existing_checksums_verified"]
