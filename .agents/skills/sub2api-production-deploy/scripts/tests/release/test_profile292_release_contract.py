"""Validate profile 292 and its upstream-key platform catalog migration."""
from __future__ import annotations

import hashlib
import json
import sys
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(SCRIPTS))

from release.migration_planner import discover_migration_catalog, plan_migrations
from release.paths import WORKSPACE
from release.profiles import CURRENT_RELEASE_PROFILE, get_profile, get_release_profile

MIGRATION = "315_upstream_key_platform_catalog.sql"
MIGRATION_SHA256 = "43c587a3fb203ca45244722502bdcb3726000ad8c45f40a449e22675d07e71b9"


class Profile292ReleaseContractTest(unittest.TestCase):
    def test_current_profile_and_catalog_checksum(self):
        profile = get_profile("292")
        self.assertEqual(CURRENT_RELEASE_PROFILE, "292")
        self.assertEqual(
            (profile["version"], profile["parent"], profile["new_migrations"]),
            ("0.2.27-baiyu", "291", [MIGRATION]),
        )

        raw = (WORKSPACE / "backend/migrations" / MIGRATION).read_bytes()
        self.assertEqual(hashlib.sha256(raw).hexdigest(), MIGRATION_SHA256)
        self.assertEqual((WORKSPACE / "backend/cmd/server/VERSION").read_text(encoding="utf-8").strip(), profile["version"])
        release_contract = json.loads((WORKSPACE / ".release/contract.json").read_text(encoding="utf-8"))
        self.assertEqual(release_contract["profiles"][-1], {
            "profile": "292",
            "parent": "291",
            "version": "0.2.27-baiyu",
            "new_migrations": [MIGRATION],
        })
        registry = json.loads(
            (WORKSPACE / ".agents/skills/sub2api-fork-extension-audit/references/extensions.yaml").read_text(encoding="utf-8")
        )
        self.assertEqual(registry["current_profile"]["id"], "292")
        self.assertEqual(registry["migration_contracts"][MIGRATION], MIGRATION_SHA256)
        platform_extension = next(entry for entry in registry["extensions"] if entry["id"] == "registered-platform-catalog")
        self.assertIn(MIGRATION, platform_extension["migration_files"])

    def test_only_profile_292_migration_is_pending_and_next_profile_is_rejected(self):
        catalog = discover_migration_catalog(WORKSPACE)
        snapshot = {entry["filename"]: entry["checksum"] for entry in catalog if entry["filename"] != MIGRATION}
        self.assertEqual([entry["filename"] for entry in plan_migrations(catalog, snapshot)["pending"]], [MIGRATION])
        with self.assertRaisesRegex(ValueError, "unknown release profile: 293"):
            get_release_profile("293")


if __name__ == "__main__":
    unittest.main()
