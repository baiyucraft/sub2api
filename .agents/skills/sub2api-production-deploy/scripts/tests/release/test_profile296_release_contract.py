"""Keep the recovered 295 contract intact and plan both migrations from 294."""
import hashlib
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from release.migration_planner import catalog_sha256, discover_migration_catalog, pending_hooks, plan_migrations
from release.paths import WORKSPACE
from release.profiles import CURRENT_RELEASE_PROFILE, get_profile, get_release_profile


DISCOUNT = "317_user_rate_discount_activity.sql"
SPEND = "318_activity_spend_floors.sql"
REGISTRY = WORKSPACE / ".agents/skills/sub2api-fork-extension-audit/references/extensions.yaml"


def test_profile_296_extends_295_without_reassigning_the_discount_migration():
    registry = json.loads(REGISTRY.read_bytes())
    for name, parent, migrations in (("294", "293", []), ("295", "294", [DISCOUNT]), ("296", "295", [SPEND])):
        profile = get_profile(name)
        expected = {
            "version": "0.2.29-baiyu", "parent": parent, "gate_schema": 2, "new_migrations": migrations,
            "release_policy": {"compatibility_image": "production_current", "migration_source": "database_state"},
        }
        assert {key: profile[key] for key in expected} == registry["historical_profiles"][name] == expected
        if CURRENT_RELEASE_PROFILE == name:
            assert get_release_profile(name) == profile
            assert registry["current_profile"] == dict(expected, id=name, status="pending")
        else:
            with pytest.raises(ValueError, match=f"profile {name} is historical"):
                get_release_profile(name)


def test_profile_296_pins_spend_floor_bytes_and_schema_assertions():
    registry = json.loads(REGISTRY.read_bytes())
    path = f"backend/migrations/{SPEND}"
    sql = (WORKSPACE / path).read_bytes()
    raw = "557b090a5cb5d8a8b95b998292445f31a67a625b55818bab46449577d741b6d3"
    assert hashlib.sha256(sql).hexdigest() == registry["migration_contracts"][SPEND] == raw
    markers = registry["migration_assertions"][path]
    assert markers and all(marker in sql.decode("utf-8") for marker in markers)
    activity = next(item for item in registry["extensions"] if item["id"] == "daily-activity-rewards")
    assert SPEND in activity["migration_files"] and path in activity["paths"]


def test_profile_296_plans_from_the_database_even_when_295_was_recovered():
    # Preserve the 294 catalog independently of future profiles and their SQL.
    catalog = [row for row in discover_migration_catalog(WORKSPACE) if row["filename"] <= SPEND]
    baseline = catalog[:-2]
    assert catalog_sha256(baseline) == "c2389efca21483a9f2b12d07e9b35f4944616907c673e472707e92a1170d1cb9"
    expected = [
        (DISCOUNT, "0122a1b27ff0d7deb2ae4bedebf81f13ed5a906c0f552633eec4af38814bbdca"),
        (SPEND, "0d35b795601f4734926b236dd6691b541cd8257613fa83215abe72bf23cd07b3"),
    ]
    applied = {row["filename"]: row["checksum"] for row in baseline}
    for completed in range(3):
        plan = plan_migrations(catalog, applied)
        assert plan["existing_checksums_verified"] is True
        assert plan["database_high_watermark"] == max(applied)
        assert [(row["filename"], row["checksum"]) for row in plan["pending"]] == expected[completed:]
        assert not pending_hooks(plan["pending"])
        assert not any(row["non_transactional"] for row in plan["pending"])
        if completed < len(expected):
            name, checksum = expected[completed]
            applied[name] = checksum

    for name, field in ((DISCOUNT, "conflicts"), (SPEND, "conflicts"), ("318_unknown.sql", "unknown")):
        invalid = plan_migrations(catalog, {**applied, name: "0" * 64})
        assert invalid["existing_checksums_verified"] is False
        assert [row["filename"] for row in invalid[field]] == [name]
