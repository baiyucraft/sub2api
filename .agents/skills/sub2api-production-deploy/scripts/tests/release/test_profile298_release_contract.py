"""保留蓝绿合同和迁移历史，校验官方 0.2.30 版本升级。"""
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from release.paths import WORKSPACE
from release.profiles import CURRENT_RELEASE_PROFILE, get_profile, get_release_profile


def test_profile_298_preserves_blue_green_parent_and_migration_history():
    catalog = json.loads((WORKSPACE / ".agents/skills/sub2api-fork-extension-audit/references/extensions.yaml").read_bytes())
    assert get_profile("296")["new_migrations"] == ["318_activity_spend_floors.sql"]
    for name, parent, version in (("297", "296", "0.2.29-baiyu"), ("298", "297", "0.2.30-baiyu")):
        profile = get_profile(name)
        expected = {
            "version": version, "parent": parent, "gate_schema": 2, "new_migrations": [],
            "release_policy": {"compatibility_image": "production_current", "migration_source": "database_state"},
        }
        assert {k: profile[k] for k in expected} == catalog["historical_profiles"][name] == expected
        if name == CURRENT_RELEASE_PROFILE:
            assert catalog["current_profile"] == dict(expected, id=name, status="pending")
            assert get_release_profile(name) == profile
            assert (WORKSPACE / "backend/cmd/server/VERSION").read_text(encoding="utf-8").strip() == version
        else:
            with pytest.raises(ValueError, match=f"profile {name} is historical"):
                get_release_profile(name)
    with pytest.raises(ValueError, match="unknown release profile"):
        get_release_profile(str(int(CURRENT_RELEASE_PROFILE) + 1))
