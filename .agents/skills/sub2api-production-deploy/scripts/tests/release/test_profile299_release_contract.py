"""Profile 299 extends the exact 298 catalog with nine ordered downtime migrations."""
import hashlib
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from release.migration_planner import catalog_sha256, discover_migration_catalog, plan_migrations
from release.paths import WORKSPACE
from release.profiles import CURRENT_RELEASE_PROFILE, get_profile, get_release_profile, parse_profile_contract

MIGRATIONS = [
    "319_activity_draw_reservations.sql",
    "320_wallet_ledger_foundation.sql",
    "321_financial_ledgers.sql",
    "322_admin_balance_adjustments.sql",
    "323_usage_export_tasks.sql",
    "324_usage_billing_settlements.sql",
    "325_usage_cost_ledger.sql",
    "326_refund_receivables.sql",
    "327_adaptive_scheduling.sql",
]
OLD_NAME = "290_admin_balance_adjustments.sql"
CATALOG_298 = "3915ce641946271f272487e8d4f80eafc19b6d6a7c3d2ffbccb9dc5ae412b827"
CATALOG_299 = "f95a4e7ec084449e60d1307b0c22d27483d1dce83ef7e22e504c08f72705b70c"


def test_profile_299_contract_and_fork_migration_registry():
    registry = json.loads((WORKSPACE / ".agents/skills/sub2api-fork-extension-audit/references/extensions.yaml").read_bytes())
    expected = {
        "version": "0.2.30-baiyu", "parent": "298", "gate_schema": 2, "new_migrations": MIGRATIONS,
        "release_policy": {"compatibility_image": "production_current", "migration_source": "database_state"},
    }
    profile = get_profile("299")
    assert {k: profile[k] for k in expected} == registry["historical_profiles"]["299"] == expected
    if CURRENT_RELEASE_PROFILE == "299":
        assert get_release_profile("299") == profile
        assert registry["current_profile"] == dict(expected, id="299", status="pending")
    else:
        with pytest.raises(ValueError, match="historical"):
            get_release_profile("299")
    assert get_profile("298")["new_migrations"] == []
    with pytest.raises(ValueError, match="profile 298 is historical"):
        get_release_profile("298")
    with pytest.raises(ValueError, match="unknown release profile"):
        get_release_profile(str(int(CURRENT_RELEASE_PROFILE) + 1))

    extension = next(e for e in registry["extensions"] if e["id"] == "migration-profile-contract")
    for name in MIGRATIONS:
        path = f"backend/migrations/{name}"
        raw = (WORKSPACE / path).read_bytes()
        assert name in extension["migration_files"] and path in extension["paths"]
        assert hashlib.sha256(raw).hexdigest() == registry["migration_contracts"][name]
        markers = registry["migration_assertions"][path]
        assert markers and all(marker in raw.decode("utf-8") for marker in markers)
    assert registry["migration_contracts"][MIGRATIONS[3]] == "71abb9c49f99685ae34695af9257392670627518108daf9a628c93b39a80d485"
    assert OLD_NAME not in registry["migration_contracts"]


def test_profile_299_preserves_298_and_resumes_exact_suffix():
    catalog = [row for row in discover_migration_catalog(WORKSPACE) if row["filename"] <= MIGRATIONS[-1]]
    baseline, additions = catalog[:369], catalog[369:]
    assert catalog_sha256(baseline) == CATALOG_298
    assert catalog_sha256(catalog) == CATALOG_299
    assert [row["filename"] for row in additions] == MIGRATIONS
    assert not any(row["non_transactional"] for row in additions)
    applied = {row["filename"]: row["checksum"] for row in baseline}
    # A database that already persisted the abandoned filename must fail closed,
    # even when its content checksum matches the new file exactly.
    invalid = plan_migrations(catalog, {**applied, OLD_NAME: additions[3]["checksum"]})
    assert not invalid["existing_checksums_verified"]
    assert [row["filename"] for row in invalid["unknown"]] == [OLD_NAME]
    for completed in range(len(additions) + 1):
        plan = plan_migrations(catalog, applied)
        assert plan["existing_checksums_verified"] and plan["database_high_watermark"] == max(applied)
        assert [row["filename"] for row in plan["pending"]] == MIGRATIONS[completed:]
        if completed < len(additions):
            row = additions[completed]
            applied[row["filename"]] = row["checksum"]
    for name in ("290_drop_platform_check_constraints.sql", *MIGRATIONS):
        invalid = plan_migrations(catalog, {**applied, name: "0" * 64})
        assert not invalid["existing_checksums_verified"]
        assert [row["filename"] for row in invalid["conflicts"]] == [name]


@pytest.mark.parametrize("replacement", [OLD_NAME, MIGRATIONS[2], MIGRATIONS[4]])
def test_profile_299_rejects_reusing_or_reordering_migration_numbers(replacement):
    contract = json.loads((WORKSPACE / ".release/contract.json").read_bytes())
    profile = next(p for p in contract["profiles"] if p["profile"] == "299")
    profile["new_migrations"][3] = replacement
    with pytest.raises(ValueError, match="migration numbers must increase"):
        parse_profile_contract(json.dumps(contract).encode())
