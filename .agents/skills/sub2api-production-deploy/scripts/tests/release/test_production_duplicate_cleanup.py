from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace
import sys
import unittest
from unittest.mock import MagicMock, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from release import production_duplicate_backups as guest
from release import production_duplicate_cleanup as host
from release import production_recovery_points as points
import test_production_recovery_retention as native


class DuplicateBackupsTest(unittest.TestCase):
    def setUp(self):
        self.fixture = native.SyntheticInventoryTest()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.automated = self.fixture.root / "backups" / "automated"
        self.automated.mkdir()
        self.old = self.fixture.add(1, 235, legacy=True)
        self.recovered = self.fixture.add(2, 215, recovered=True)
        self.previous = self.fixture.add(3, 235, legacy=True)
        self.current = self.fixture.add(4, 235, legacy=True)
        self.idle = Mock()
        self.use = Mock()
        self.assets = Mock(return_value=["a" * 64] * 5)
        self.copies = {rid: self.copy_from(rid) for rid in (self.old, self.recovered, self.previous, self.current)}

    def copy_from(self, rid):
        recovery = self.fixture.inventory()
        name = recovery.proofs[rid]["backup"]["artifact"]
        source = self.fixture.states / rid / points.AGE
        result = self.automated / name
        result.write_bytes(source.read_bytes())
        result.chmod(source.stat().st_mode & 0o777)
        os.utime(result, (1700000200, 1700000200))
        return result

    def inventory(self):
        return guest.DuplicateInventory(self.fixture.inventory(), idle=self.idle,
                                        verify_use=self.use, asset_digests=self.assets)

    def candidate_ids(self, plan):
        return {row["release_id"] for row in plan["candidates"]}

    def test_retirement_scope_is_legacy_extra_copies(self):
        day = self.automated / "sub2api-20231114T122657Z.tar.age"
        day.write_bytes(self.copies[self.old].read_bytes())
        legacy_note = self.fixture.states / "rollback-243-to-242"
        legacy_note.mkdir()
        (legacy_note / "readme.txt").write_text("untouched", encoding="utf-8")
        inv = self.inventory()
        plan = inv.plan()
        self.assertEqual(self.candidate_ids(plan), {self.old, self.recovered})
        self.assertTrue(self.use.called)
        if os.name == "nt":
            # Windows does not provide POSIX directory descriptors. The same
            # fixture uses the real unlink implementation on Linux.
            unlink = lambda folder, root, name, ident: (folder / name).unlink()
        else:
            unlink = guest._remove_copy
        with patch.object(guest, "_remove_copy", side_effect=unlink):
            inv.apply(plan, guest.plan_sha256(plan))
        self.assertFalse(self.copies[self.old].exists())
        self.assertFalse(self.copies[self.recovered].exists())
        self.assertTrue(self.copies[self.current].exists())
        self.assertTrue(self.copies[self.previous].exists())
        self.assertTrue(day.exists())
        self.assertTrue((legacy_note / "readme.txt").exists())
        for rid in (self.old, self.recovered):
            self.assertTrue((self.fixture.states / rid / points.AGE).exists())
            self.assertTrue((self.fixture.releases / rid / guest.INTENT).with_suffix(".done").exists())
        self.assertEqual(self.candidate_ids(self.inventory().plan()), set())

    def test_bad_content_old_digest_or_renamed_copy_are_preserved(self):
        src = self.copies[self.old]
        src.write_bytes(b"x" * src.stat().st_size)
        os.utime(src, (1700000200, 1700000200))
        renamed = self.copies[self.recovered].with_name(
            self.copies[self.recovered].name.replace("Z.tar.age", "1Z.tar.age"))
        self.copies[self.recovered].rename(renamed)
        self.assertEqual(self.candidate_ids(self.inventory().plan()), set())
        self.assertTrue(src.exists())
        self.assertTrue(renamed.exists())

    def test_invalid_original_signature_never_qualifies(self):
        signature = self.fixture.releases / self.old / ".consumed" / "gate.sig"
        signature.write_bytes(b"invalid")
        self.assertEqual(self.candidate_ids(self.inventory().plan()), {self.recovered})

    def test_billing_source_and_open_copies_are_protected(self):
        inv = self.inventory()
        inv.recovery.proofs[self.current]["billing"] = {"profile": "235"}
        self.assertEqual(self.candidate_ids(inv.plan()), {self.recovered})
        self.use.side_effect = ValueError("fixture open inode")
        with self.assertRaisesRegex(ValueError, "open inode"):
            inv.plan()
        self.assertTrue(self.copies[self.recovered].exists())

    def test_apply_rejects_plan_drift_and_original_metadata_change(self):
        inv = self.inventory()
        plan = inv.plan()
        with self.assertRaisesRegex(ValueError, "plan changed"):
            inv.apply(plan, "b" * 64)
        original = self.fixture.states / self.old / points.AGE
        original.write_bytes(b"x")
        with self.assertRaises(ValueError):
            inv.apply(plan, guest.plan_sha256(plan))
        self.assertTrue(all(path.exists() for path in self.copies.values()))

    def test_failed_unlink_keeps_pending_intent_and_rejects_replan(self):
        inv = self.inventory()
        plan = inv.plan()
        with patch.object(guest, "_remove_copy", side_effect=OSError("fixture unlink failed")):
            with self.assertRaisesRegex(OSError, "unlink failed"):
                inv.apply(plan, guest.plan_sha256(plan))
        self.assertTrue(all(path.exists() for path in self.copies.values()))
        with self.assertRaisesRegex(ValueError, "unfinished legacy duplicate retirement"):
            self.inventory().plan()
        with self.assertRaisesRegex(ValueError, "unfinished legacy duplicate retirement"):
            self.fixture.inventory().plan()

    def test_completed_duplicate_retirement_is_bound_to_later_canonical_plan(self):
        inv = self.inventory()
        plan = inv.plan()
        if os.name == "nt":
            unlink = lambda folder, root, name, ident: (folder / name).unlink()
        else:
            unlink = guest._remove_copy
        with patch.object(guest, "_remove_copy", side_effect=unlink):
            inv.apply(plan, guest.plan_sha256(plan))
        recovery = self.fixture.inventory()
        canonical = recovery.plan()
        self.assertEqual(set(canonical["candidates"]), {self.old, self.recovered})
        self.assertEqual(set(canonical["duplicate_prior"]), {self.old, self.recovered})
        copy = self.copies[self.old]
        copy.write_bytes(b"fixture reappearance")
        with self.assertRaisesRegex(ValueError, "retired legacy copy reappeared"):
            recovery.plan()
        self.assertTrue((self.fixture.states / self.old / points.AGE).exists())

    def finished_holder(self, when):
        rid = self.fixture.add(9, 215, recovered=True, stamp=when)
        claim = self.fixture.releases / rid / ".recovered"
        gate = points.document(points.read(claim / "gate.json"))
        bundle = "c" * 64
        gate["manifest"]["recovery_helper_bundle_sha256"] = bundle
        self.fixture.sign(rid, gate, claim)
        inv = self.inventory()
        proof = inv.recovery.proofs[rid]
        proof["reason"] = "blocked_reconciliation"
        proof["terminal"] = None
        proof["duplicate_finish"] = {
            "schema": 1, "release_id": rid, "status": "recovered",
            "original_sha256": {"gate/gate.json": proof["gate"], "gate/production-result.json": proof["result"],
                                "gate/gate.sig": points.digest(points.read(claim / "gate.sig"))},
            "evidence": {"release_claim_reconciled": "true", "plaintext_state_removed": "true",
                         "backup_units_restored": "true", "application_health": "pass",
                         "restored_image_id": proof["pre"], "coordinated_restore": "already_restored",
                         "recovery_helper_bundle_sha256": "d" * 64},
        }
        state = self.fixture.states / rid
        self.assertEqual(state.resolve().parent, self.fixture.states)
        state.rename(self.fixture.root / "closed-state")
        checkpoint = claim.parent / "recovery-checkpoints"
        checkpoint.mkdir(mode=0o700)
        body = (f"schema=1\nrelease_id={rid}\nrecovery_point_sha256={'e' * 64}\npre_image_id={proof['pre']}\n"
                f"recovery_helper_bundle_sha256={bundle}\n")
        self.fixture.write(checkpoint / "identity", body)
        for phase in guest.CHECKPOINT_PHASES:
            for status in ("started", "done"):
                self.fixture.write(checkpoint / f"{phase}.{status}", body + f"phase={phase}\n")
        fingerprint = "f" * 64
        for aux, pattern in guest.CHECKPOINT_AUX.items():
            if aux == "backup-units.fingerprint":
                value = (f"sub2api-backup.service|{fingerprint}|static|inactive\n"
                         f"sub2api-backup.timer|{fingerprint}|enabled|active\n")
            elif pattern == guest.CHECKPOINT_NUMBER:
                value = "7\n"
            else:
                value = fingerprint + "\n"
            self.fixture.write(checkpoint / aux, value)
        if os.name != "nt":
            for file in checkpoint.iterdir():
                file.chmod(0o400)
        return inv, checkpoint

    def test_completed_checkpoint_holder_is_retained_with_later_candidates(self):
        inv, checkpoint = self.finished_holder(1699999800)
        self.assertEqual(self.candidate_ids(inv.plan()), {self.old, self.recovered})
        canonical = inv.recovery.plan()
        self.assertEqual(set(canonical["candidates"]), {self.old, self.recovered})
        self.assertEqual(points.plan_output(canonical, "dry-run")["closed_checkpoint_ids"], checkpoint.parent.name)
        self.assertEqual(len(list(checkpoint.iterdir())), 24)
        bad = checkpoint / "claim_reconciled.done"
        bad.chmod(0o600)
        bad.unlink()
        with self.assertRaisesRegex(ValueError, "checkpoint holder recovery unproven"):
            inv.plan()
        self.assertEqual(inv.recovery.plan()["limit"], "reference_unproven")
        self.assertTrue(all(path.exists() for path in self.copies.values()))

    def test_earlier_duplicate_is_protected_until_checkpoint_scope_is_proven(self):
        inv, checkpoint = self.finished_holder(1700000120)
        self.assertEqual(self.candidate_ids(inv.plan()), {self.recovered})
        proof = inv.recovery.proofs[checkpoint.parent.name]
        proof["duplicate_finish"]["original_sha256"]["gate/gate.sig"] = "0" * 64
        with self.assertRaisesRegex(ValueError, "checkpoint holder recovery unproven"):
            inv.plan()
        self.assertTrue(all(path.exists() for path in self.copies.values()))

    def test_release_lock_or_unresolved_rollback_stops_before_plan(self):
        lock = self.fixture.releases / ".active-release"
        lock.mkdir()
        with self.assertRaisesRegex(ValueError, "active release claim"):
            self.inventory().plan()
        lock.rmdir()
        (self.fixture.releases / self.old / ".rollback-pending").mkdir()
        with self.assertRaisesRegex(ValueError, "unresolved rollback"):
            self.inventory().plan()


class DuplicateHostTest(unittest.TestCase):
    def test_host_uploads_checked_assets_and_uses_shared_locks(self):
        fake = Mock(assert_configuration_current=Mock())
        fake.deployment_environment = SimpleNamespace(
            public_domain="fixture.invalid", direct_route={"address": "192.0.2.1"}, assert_current=Mock())
        fake.create_temp_dir.return_value = "/tmp/production-duplicate-backups.a1b2c3D4"
        response = dict(cleanup_mode="dry-run", cleanup_status="ready", cutoff_epoch="1000",
                        plan_sha256="a" * 64, candidate_count="0", candidate_bytes="0",
                        candidate_ids="", deleted_count="0", deleted_bytes="0",
                        root_free_before_bytes="10", root_free_after_bytes="10", root_free_delta_bytes="0")
        fake.run.side_effect = [SimpleNamespace(values=response), SimpleNamespace(values={"cleanup": "true"})]
        with patch.object(host, "RunLock", return_value=MagicMock()) as lock, patch.object(
                host, "_proofs", return_value=b"{}"):
            self.assertEqual(host.cleanup_production_duplicates("dry-run", runner=fake), response)
        lock.assert_called_once_with(host.RUN_ROOT / ".release.lock")
        self.assertEqual(fake.upload_file.call_count, 4)
        self.assertEqual(fake.upload.call_args.args[:2], (
            "racknerd", b'{"endpoint":["fixture.invalid","192.0.2.1"],"proofs":{}}'))
        node, command, keys = fake.run.call_args_list[0].args
        self.assertEqual(node, "racknerd")
        self.assertEqual(keys, host.FIELDS)
        self.assertLess(command.index("sha256sum -c --status -"),
                        command.index("exec 9</run/lock/sub2api-production-release.lock"))
        self.assertLess(command.index("exec 9</run/lock/sub2api-production-release.lock"),
                        command.index("exec 8</run/lock/sub2api-backup-global.lock"))
        self.assertIn("production_duplicate_backups.py dry-run - - ", command)
        self.assertEqual(fake.run.call_args_list[1].args[2], {"cleanup"})

    def test_mode_plan_binding_validation(self):
        rid = "235-000000000001-1700000085-deadbeef"
        response = dict(cleanup_mode="apply", cleanup_status="completed", cutoff_epoch="1000",
                        plan_sha256="a" * 64, candidate_count="1", candidate_bytes="4096",
                        candidate_ids=rid, deleted_count="1", deleted_bytes="4096",
                        root_free_before_bytes="10", root_free_after_bytes="20", root_free_delta_bytes="10")
        host._validate(response, "apply", "a" * 64, 1000)
        with self.assertRaisesRegex(RuntimeError, "invalid"):
            host._validate(response, "apply", "b" * 64, 1000)
        with self.assertRaisesRegex(RuntimeError, "inconsistent"):
            host._validate({**response, "deleted_count": "0"}, "apply", "a" * 64, 1000)
        with self.assertRaisesRegex(RuntimeError, "inconsistent"):
            host._validate(response, "apply", "a" * 64, 1001)
        with self.assertRaisesRegex(ValueError, "requires"):
            host.cleanup_production_duplicates("apply", "a" * 64)
