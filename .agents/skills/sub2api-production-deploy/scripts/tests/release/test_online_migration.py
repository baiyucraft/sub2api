from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from release import online_migration as online
from release.migration_planner import catalog_sha256, checksum_policy_sha256, migration_checksum


class OnlineMigrationTest(unittest.TestCase):
    def setUp(self):
        self.commit = "a" * 40
        self.policy = {"schema": 1, "steps": []}
        self.files = {}
        self.catalog = []
        self.present = True
        self.commands = patch.object(online.subprocess, "check_output", side_effect=self.git)
        self.commands.start()
        self.addCleanup(self.commands.stop)

    def git(self, command, cwd):
        self.assertEqual(cwd, online.WORKSPACE)
        if command[1] == "ls-tree":
            self.assertEqual(command, ["git", "ls-tree", self.commit, "--", online.POLICY_PATH])
            return b"100644 blob fixture" if self.present else b""
        self.assertEqual(command[:2], ["git", "show"])
        self.assertTrue(command[2].startswith(self.commit + ":"))
        path = command[2].split(":")[1]
        return json.dumps(self.policy).encode() if path == online.POLICY_PATH else self.files[path]

    def register(self, kind, sql):
        name = f"{len(self.files) + 1:03}_example" + ("_notx.sql" if kind == "online_index" else ".sql")
        raw = sql.encode() + b"\n"
        self.files["backend/migrations/" + name] = raw
        item = {"filename": name, "checksum": migration_checksum(raw)}
        self.catalog.append({**item, "non_transactional": kind == "online_index"})
        self.policy["steps"].append({**item, "kind": kind, "raw_sha256": hashlib.sha256(raw).hexdigest()})

    def build(self):
        return online.build_online_migration(online.WORKSPACE, self.commit, self.catalog)

    def signed_fields(self):
        baseline = {
            "production_current_image_id": "sha256:" + "1" * 64, "production_snapshot_sha256": "2" * 64,
            "catalog_sha256": catalog_sha256(self.catalog), "checksum_policy_sha256": checksum_policy_sha256(),
        }
        manifest = {
            **baseline, "profile": "297", "deployment_mode": "blue-green", "commit_sha": self.commit,
            "migration_catalog": self.catalog, "online_migration": self.build(),
        }
        evidence = {
            **baseline, "candidate_image_id": "sha256:" + "3" * 64,
            "migration_evidence": {
                "pending": [{key: step[key] for key in ("filename", "checksum")} for step in self.policy["steps"]],
                "existing_checksums_verified": True,
            },
            "online_migration": {
                "old_image_id": baseline["production_current_image_id"], "candidate_image_id": "sha256:" + "3" * 64,
                "old_read_write_verified": True, "candidate_read_write_verified": True,
                "rollback_read_write_verified": True, "concurrent_writes_verified": True,
            },
        }
        return manifest, evidence

    def test_no_migration_still_requires_signed_dual_image_baseline(self):
        self.present = False
        manifest, evidence = self.signed_fields()
        self.assertEqual(manifest["online_migration"], {"schema": 1, "steps": [], "limits": {
            "lock_timeout_ms": 2000, "statement_timeout_ms": 30000, "index_timeout_ms": 900000,
            "batch_size": 1000, "batch_interval_ms": 100,
        }})
        online.validate_online_migration(manifest, evidence)
        for field in evidence:
            broken = copy.deepcopy(evidence)
            del broken[field]
            with self.subTest(field=field), self.assertRaises(RuntimeError):
                online.validate_online_migration(manifest, broken)
        for field in evidence["online_migration"]:
            broken = copy.deepcopy(evidence)
            broken["online_migration"][field] = 1
            with self.subTest(field=field), self.assertRaises(RuntimeError):
                online.validate_online_migration(manifest, broken)
        for field, value in (("profile", "296"), ("deployment_mode", "downtime"), ("online_migration", {})):
            with self.subTest(field=field), self.assertRaises(RuntimeError):
                online.validate_online_migration({**manifest, field: value}, evidence)

    def test_exact_contract_and_all_qualified_shapes(self):
        self.register("expand", "ALTER TABLE online_rows ADD COLUMN next_value text;")
        self.register("compat_trigger", """CREATE FUNCTION sync_values() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN IF TG_OP = 'UPDATE' AND NEW.next_value IS DISTINCT FROM OLD.next_value AND NEW.old_value IS NOT DISTINCT FROM OLD.old_value THEN
            NEW.old_value := NEW.next_value; ELSIF TG_OP = 'INSERT' AND NEW.old_value IS NULL THEN NEW.old_value := NEW.next_value;
            ELSE NEW.next_value := NEW.old_value; END IF; RETURN NEW; END; $$;
            CREATE TRIGGER sync_values_trigger BEFORE INSERT OR UPDATE ON online_rows FOR EACH ROW EXECUTE FUNCTION sync_values();""")
        self.register("backfill", "UPDATE online_rows SET next_value = old_value WHERE next_value IS NULL AND old_value IS NOT NULL;")
        self.register("online_index", "CREATE INDEX CONCURRENTLY IF NOT EXISTS online_lookup ON online_rows (next_value);")
        self.policy["limits"] = {"batch_size": 25, "lock_timeout_ms": 400}
        manifest, evidence = self.signed_fields()
        self.assertEqual(manifest["online_migration"]["limits"]["batch_size"], 25)
        online.validate_online_migration(manifest, evidence)
        for key, value in (("batch_size", True), ("lock_timeout_ms", 0), ("index_timeout_ms", -1), ("other", 10)):
            with self.subTest(key=key), patch.dict(self.policy, {"limits": {key: value}}), self.assertRaises(RuntimeError):
                self.build()
        evidence["migration_evidence"]["pending"].reverse()
        with self.assertRaises(RuntimeError):
            online.validate_online_migration(manifest, evidence)
        self.files["backend/migrations/001_example.sql"] += b"\n"
        with self.assertRaisesRegex(RuntimeError, "digest"):
            self.build()

    def test_resigned_suffix_must_complete_the_exact_signed_history(self):
        self.register("expand", "ALTER TABLE online_rows ADD COLUMN next_value text;")
        self.register("backfill", "UPDATE online_rows SET next_value = old_value WHERE next_value IS NULL AND old_value IS NOT NULL;")
        manifest, evidence = self.signed_fields()
        first, second = evidence["migration_evidence"]["pending"]
        online.validate_online_migration(manifest, evidence)
        for prefix, pending in (([first], [second]), ([first, second], [])):
            evidence["online_migration"]["completed_prefix"] = prefix
            evidence["migration_evidence"]["pending"] = pending
            online.validate_online_migration(manifest, evidence)
        for prefix, pending in (
            ([], [first, second]), (False, [first, second]), ([], [second]), ([first], []), ([first], [first, second]), ([second], [first]),
            ([first, second], [second]), (None, [first, second]), ([first], None),
            ([{**first, "checksum": second["checksum"]}], [second]),
            ([{**first, "raw_sha256": "f" * 64}], [second]), ([first], [{**second, "checksum": first["checksum"]}]),
        ):
            evidence["online_migration"]["completed_prefix"] = prefix
            evidence["migration_evidence"]["pending"] = pending
            with self.subTest(prefix=prefix, pending=pending), self.assertRaisesRegex(RuntimeError, "prefix"):
                online.validate_online_migration(manifest, evidence)
        evidence["online_migration"]["completed_prefix"] = [first]
        evidence["migration_evidence"]["pending"] = [second]
        self.files["backend/migrations/" + first["filename"]] += b"\n"
        with self.assertRaisesRegex(RuntimeError, "digest"):
            online.validate_online_migration(manifest, evidence)

    def test_unsafe_or_unknown_sql_pauses_even_with_correct_hash(self):
        for kind, sql in (
            ("expand", "ALTER TABLE online_rows DROP COLUMN old_value;"),
            ("expand", "ALTER TABLE online_rows ADD COLUMN next_value text; DELETE FROM online_rows;"),
            ("online_index", "DROP INDEX CONCURRENTLY IF EXISTS online_lookup;"),
            ("backfill", "UPDATE online_rows SET old_value = next_value;"),
            ("compat_trigger", "CREATE TRIGGER arbitrary BEFORE INSERT ON online_rows EXECUTE FUNCTION unknown();"),
            ("unknown", "SELECT 1;"),
        ):
            self.policy["steps"].clear()
            self.register(kind, sql)
            with self.subTest(kind=kind), self.assertRaises(RuntimeError):
                self.build()
