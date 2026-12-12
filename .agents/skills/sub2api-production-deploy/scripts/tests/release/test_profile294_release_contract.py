"""Validate the version-only release contract for Sub2API 0.2.29."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(SCRIPTS))

from release.paths import WORKSPACE
from release.profiles import CURRENT_RELEASE_PROFILE, get_profile, get_release_profile
from release.vm_build import BUILD_DEPENDENCY_REFS


def test_profile_294_extends_profile_293_without_migrations():
    profile = get_profile("294")
    assert (profile["version"], profile["parent"], profile["new_migrations"]) == (
        "0.2.29-baiyu", "293", [],
    )
    identity_keys = {"name", "parent", "version", "new_migrations"}
    parent = get_profile("293")
    assert {key: value for key, value in profile.items() if key not in identity_keys} == {
        key: value for key, value in parent.items() if key not in identity_keys
    }
    registry_path = WORKSPACE / ".agents/skills/sub2api-fork-extension-audit/references/extensions.yaml"
    registry = json.loads(registry_path.read_text(encoding="utf-8"))
    registered = registry["historical_profiles"]["294"]
    assert (registered["version"], registered["parent"], registered["new_migrations"]) == (
        profile["version"], profile["parent"], profile["new_migrations"],
    )
    if CURRENT_RELEASE_PROFILE == "294":
        assert registry["current_profile"]["id"] == "294"
        assert (WORKSPACE / "backend/cmd/server/VERSION").read_text(encoding="utf-8").strip() == profile["version"]
        assert get_release_profile("294") == profile
    else:
        with pytest.raises(ValueError, match="profile 294 is historical"):
            get_release_profile("294")
    with pytest.raises(ValueError, match="profile 293 is historical"):
        get_release_profile("293")
    unknown = str(int(CURRENT_RELEASE_PROFILE) + 1)
    with pytest.raises(ValueError, match=f"unknown release profile: {unknown}"):
        get_release_profile(unknown)


def test_release_build_uses_the_go_version_declared_by_the_app():
    go_mod = (WORKSPACE / "backend/go.mod").read_text(encoding="utf-8")
    version = next(line.split()[1] for line in go_mod.splitlines() if line.startswith("go "))
    image = f"golang:{version}-alpine"
    for path in ("Dockerfile", "deploy/Dockerfile", "backend/Dockerfile"):
        assert image in (WORKSPACE / path).read_text(encoding="utf-8")
    assert BUILD_DEPENDENCY_REFS["golang"] == f"docker.io/library/{image}"
    helper = (SCRIPTS / "release/vm-build-common.sh").read_text(encoding="utf-8")
    assert BUILD_DEPENDENCY_REFS["golang"] in helper
