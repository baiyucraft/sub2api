"""Validate the Ollama Cloud channel monitor migration for profile 293."""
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

PROFILE = "293"
VERSION = "0.2.28-baiyu"
PARENT = "292"
MIGRATION = "316_ollama_cloud_channel_monitor_provider.sql"
MIGRATION_SHA256 = "71bbc7247112b678a35bfd10b21cbbe8f1e28bfd5053ebe9d723f268fc312a9e"


class Profile293ReleaseContractTest(unittest.TestCase):
    def test_profile_and_audit_registration(self):
        profile = get_profile(PROFILE)
        self.assertEqual(
            (profile["version"], profile["parent"], profile["new_migrations"]),
            (VERSION, PARENT, [MIGRATION]),
        )
        release_contract = json.loads((WORKSPACE / ".release/contract.json").read_text(encoding="utf-8"))
        contract_entry = next(entry for entry in release_contract["profiles"] if entry["profile"] == PROFILE)
        self.assertEqual(contract_entry, {
            "profile": PROFILE,
            "parent": PARENT,
            "version": VERSION,
            "new_migrations": [MIGRATION],
        })
        registry = json.loads(
            (WORKSPACE / ".agents/skills/sub2api-fork-extension-audit/references/extensions.yaml").read_text(
                encoding="utf-8"
            )
        )
        registered = registry["historical_profiles"][PROFILE]
        self.assertEqual(
            (registered["version"], registered["parent"], registered["new_migrations"]),
            (VERSION, PARENT, [MIGRATION]),
        )
        if CURRENT_RELEASE_PROFILE == PROFILE:
            self.assertEqual(registry["current_profile"]["id"], PROFILE)
            self.assertEqual((WORKSPACE / "backend/cmd/server/VERSION").read_text(encoding="utf-8").strip(), VERSION)
            self.assertEqual(get_release_profile(PROFILE), profile)
        else:
            with self.assertRaisesRegex(ValueError, f"profile {PROFILE} is historical"):
                get_release_profile(PROFILE)
        self.assertEqual(registry["migration_renames"]["official_243_ollama_cloud_channel_monitor_provider"], MIGRATION)
        self.assertEqual(registry["migration_contracts"][MIGRATION], MIGRATION_SHA256)
        raw = (WORKSPACE / "backend/migrations" / MIGRATION).read_bytes()
        self.assertEqual(hashlib.sha256(raw).hexdigest(), MIGRATION_SHA256)

    def test_only_new_migration_is_pending_and_unknown_profile_is_rejected(self):
        catalog = discover_migration_catalog(WORKSPACE)
        snapshot = {entry["filename"]: entry["checksum"] for entry in catalog if entry["filename"] != MIGRATION}
        self.assertEqual([entry["filename"] for entry in plan_migrations(catalog, snapshot)["pending"]], [MIGRATION])
        unknown = str(int(CURRENT_RELEASE_PROFILE) + 1)
        with self.assertRaisesRegex(ValueError, f"unknown release profile: {unknown}"):
            get_release_profile(unknown)
