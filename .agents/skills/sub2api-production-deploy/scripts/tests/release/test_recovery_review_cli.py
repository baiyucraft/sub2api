"""Exercise CLI/worker/Gate wiring with real Git and RFC 8032 signatures."""
from __future__ import annotations

import argparse
from copy import deepcopy
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

SCRIPTS = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(SCRIPTS))

from release import backup_keys, cli, gate, paths, supervisor
from release import recovery_evidence as evidence
from release.atomic import canonical_json
from release.recovery_gate import classify, require_full, require_specialized
from release.profiles import CURRENT_RELEASE_PROFILE, LEGACY_CURRENT_PROFILE
import test_recovery_evidence as evidence_fixture
import test_gate_v2 as gate_fixture


class RecoveryReviewCLITests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        evidence_fixture.RecoveryEvidenceTests.setUpClass()

    @classmethod
    def tearDownClass(cls):
        evidence_fixture.RecoveryEvidenceTests.tearDownClass()

    def setUp(self):
        self.fixture = evidence_fixture.RecoveryEvidenceTests("test_actual_git_inventory_and_bundle_are_rederived")
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name).resolve()
        self.run_root = self.root / "releases"
        self.run_root.mkdir(mode=0o700)
        for target, name, value in (
            (cli, "WORKSPACE", self.fixture.workspace),
            (paths, "WORKSPACE", self.fixture.workspace),
            (cli, "RUN_ROOT", self.run_root),
            (supervisor, "RUN_ROOT", self.run_root),
            (evidence.time, "time", lambda: self.fixture.now),
        ):
            patch = mock.patch.object(target, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        self.snapshot = {"production_current_commit_sha": self.fixture.base, "schema_migrations": [],
                         "current_image_id": self.fixture.payload["source"]["pre_image_id"]}
        self.fixture.payload["source"]["recipient_type"] = "age1"
        self.identity = mock.patch.object(backup_keys, "reviewed_recipient", return_value="age1" + "a" * 58)
        self.lookup = self.identity.start()
        self.addCleanup(self.identity.stop)
        self.discovery = self.fixture.workspace / ".tmp"
        self.discovery.mkdir(exist_ok=True)
        self.prefix = f"full-dr-{CURRENT_RELEASE_PROFILE}-{self.fixture.target[:12]}"

    def proof(self, report=None, *, filename="proof.json", payload=None):
        if payload is None:
            payload = deepcopy(self.fixture.payload)
            payload.update(evidence.derive_expected_scope(self.fixture.workspace, report or self.fixture.report))
        path = self.root / filename
        path.write_bytes(canonical_json(self.fixture.signed(payload)))
        return path

    def accept(self, path=None, catalog=None, requested="auto"):
        return cli._recovery_gate_report(self.fixture.target, self.snapshot, catalog or [], requested, str(path) if path else None,
                                         profile=CURRENT_RELEASE_PROFILE)

    def session(self, suffix="", *, payload=None, prefix=None):
        directory = self.discovery / ((prefix or self.prefix) + suffix)
        directory.mkdir()
        path = directory / "full-recovery-evidence.json"
        self.addCleanup(directory.rmdir)
        self.addCleanup(path.unlink, missing_ok=True)
        path.write_bytes(canonical_json(self.fixture.signed(payload)))
        return path

    def test_auto_discovery_rejects_unrelated_directories_and_missing_review(self):
        self.session("-postrelease")
        self.session("-r0")
        self.session(prefix="full-dr-000-" + self.fixture.target[:12])
        self.session(prefix=f"full-dr-{CURRENT_RELEASE_PROFILE}-000000000000")
        with self.assertRaisesRegex(RuntimeError, "independent full DR drill"):
            self.accept()
        self.lookup.assert_not_called()
        self.assertFalse((self.run_root / ".full-recovery-evidence").exists())

    def test_auto_discovery_verifies_each_round_and_rejects_ambiguity(self):
        first = self.session()
        same = self.session("-r3")
        self.assertEqual(self.accept()["schema"], 2)
        altered = deepcopy(self.fixture.payload)
        altered["review"]["findings_sha256"] = "b" * 64
        same.write_bytes(canonical_json(self.fixture.signed(altered)))
        with self.assertRaisesRegex(RuntimeError, "multiple valid"):
            self.accept()
        self.assertEqual(self.accept(first)["schema"], 2)
        first.write_bytes(b"{}")
        with self.assertRaisesRegex(RuntimeError, "signed envelope"):
            self.accept(first)

    def test_auto_rejects_tampering_expiry_image_and_classification_drift(self):
        proof = self.session("-r3")
        original = proof.read_bytes()
        invalid = json.loads(original)
        invalid["payload"]["review"]["findings_sha256"] = "b" * 64
        proof.write_bytes(canonical_json(invalid))
        with self.assertRaisesRegex(RuntimeError, "independent full DR drill"):
            self.accept()
        proof.write_bytes(original)
        with self.assertRaisesRegex(RuntimeError, "independent full DR drill"):
            self.accept(requested="full")
        with mock.patch.dict(self.snapshot, current_image_id="sha256:" + "0" * 64):
            with self.assertRaisesRegex(RuntimeError, "independent full DR drill"):
                self.accept()
            with self.assertRaisesRegex(RuntimeError, "image differs"):
                self.accept(proof)
        self.fixture.now += 86401
        with self.assertRaisesRegex(RuntimeError, "independent full DR drill"):
            self.accept()
        self.lookup.assert_not_called()
        self.assertFalse((self.run_root / ".full-recovery-evidence").exists())

    def test_auto_discovery_preserves_git_export_failure(self):
        from release.worker_errors import ReleaseChildFailure

        self.session()
        with mock.patch.object(evidence, "check_output_hidden", side_effect=OSError("export failed")):
            with self.assertRaises(ReleaseChildFailure):
                evidence.select_release_review(self.fixture.report, workspace=self.fixture.workspace,
                                               profile=CURRENT_RELEASE_PROFILE, image_id=self.snapshot["current_image_id"],
                                               explicit_path=None)

    def test_identity_failure_precedes_registration(self):
        self.session()
        self.lookup.side_effect = backup_keys.KeyPreparationError("identity unavailable")
        with self.assertRaisesRegex(RuntimeError, "identity unavailable"):
            self.accept()
        self.assertFalse((self.run_root / ".full-recovery-evidence").exists())

    def test_preflight_pins_auto_copy_without_registration_and_refuses_replacement(self):
        proof = self.session("-r3")
        args = argparse.Namespace(profile=CURRENT_RELEASE_PROFILE, commit=self.fixture.target)
        doctor = mock.Mock()
        doctor._run_racknerd_readonly.return_value = {"snapshot_b64": "snapshot"}
        with mock.patch.object(cli, "decode_snapshot", return_value=self.snapshot):
            cli.preflight_recovery(args, doctor, {"migration_catalog": []}, self.run_root)
        path = Path(args.full_recovery_evidence)
        self.assertEqual(path.read_bytes(), proof.read_bytes())
        self.assertEqual(args.recovery_evidence_sha256, evidence.checksum(self.fixture.signed()))
        self.assertFalse((self.run_root / ".full-recovery-evidence").exists())
        altered = deepcopy(self.fixture.payload)
        altered["review"]["findings_sha256"] = "b" * 64
        path.chmod(0o600)
        path.write_bytes(canonical_json(self.fixture.signed(altered)))
        with self.assertRaisesRegex(RuntimeError, "changed after preflight"):
            cli._recovery_gate_report(args.commit, self.snapshot, [], full_recovery_evidence=str(path),
                                      expected_digest=args.recovery_evidence_sha256)
        self.assertFalse((self.run_root / ".full-recovery-evidence").exists())

    def test_cli_freezes_pending_and_manual_reasons_before_verifying(self):
        catalog = [{"filename": "001_example.sql", "checksum": "a" * 64, "non_transactional": False}]
        original = classify(self.fixture.workspace, self.fixture.base, self.fixture.target)
        self.assertEqual(original, self.fixture.report)
        path = self.proof(original)
        for pending, requested in ((catalog, "auto"), ([], "full")):
            with self.subTest(requested=requested, pending=bool(pending)):
                with self.assertRaisesRegex(RuntimeError, "classification differs"):
                    self.accept(path, pending, requested)
        self.assertFalse((self.run_root / ".full-recovery-evidence").exists())
        expected = require_full(require_specialized(original, "pending_migrations"))
        reviewed = self.accept(self.proof(expected, filename="frozen.json"), catalog, "full")
        self.assertEqual(reviewed["reason_codes"], expected["reason_codes"])
        self.assertIn("recovery_change_requires_review", reviewed["reason_codes"])
        self.assertNotIn("verified", reviewed)

    def test_cli_rejects_tampering_without_registering_and_exact_replay_is_read_only(self):
        path = self.proof()
        document = evidence.load_signed_evidence(path)
        document["payload"]["review"]["findings_sha256"] = "b" * 64
        path.write_bytes(canonical_json(document))
        with self.assertRaisesRegex(RuntimeError, "signature"):
            self.accept(path)
        self.assertFalse((self.run_root / ".full-recovery-evidence").exists())
        path = self.proof()
        first = self.accept(path)
        receipt = self.run_root / ".full-recovery-evidence" / (self.fixture.drill + ".json")
        original_bytes, original_mtime = receipt.read_bytes(), receipt.stat().st_mtime_ns
        self.assertEqual(self.accept(path), first)
        self.assertEqual(receipt.read_bytes(), original_bytes)
        self.assertEqual(receipt.stat().st_mtime_ns, original_mtime)
        payload = deepcopy(self.fixture.payload)
        payload["review"]["findings_sha256"] = "b" * 64
        with self.assertRaisesRegex(RuntimeError, "registered receipt differs"):
            self.accept(self.proof(payload=payload, filename="reuse.json"))
        self.assertEqual(receipt.read_bytes(), original_bytes)

    def test_cli_missing_evidence_remains_blocked(self):
        with self.assertRaisesRegex(RuntimeError, "independent full DR drill"):
            self.accept()

    def test_worker_receives_an_immutable_copy_of_the_complete_signed_envelope(self):
        source = self.proof()
        original = evidence.load_signed_evidence(source)
        captured = {}

        def launch(command, **kwargs):
            captured["command"] = command
            run_dir = next(path for path in self.run_root.iterdir() if path.is_dir())
            runner_path = run_dir / "runner.json"
            runner = json.loads(runner_path.read_bytes())
            runner["status"] = "running"
            runner_path.write_bytes(canonical_json(runner))
            return mock.Mock(pid=456)

        def manifest(commit, profile, identifier, mode):
            return {"release_id": identifier, "profile": profile["name"], "commit_sha": commit, "deployment_mode": mode}

        # Mock only spawning and unrelated manifest setup; the copied proof is
        # reverified against actual immutable Git objects and the fixed key.
        with mock.patch.object(supervisor, "create_manifest", side_effect=manifest), mock.patch.object(supervisor, "runner_checksum", return_value="c" * 64), mock.patch.object(supervisor, "popen_detached_worker", side_effect=launch), mock.patch.object(supervisor, "_process_token", return_value="token"):
            identifier = supervisor.start(argparse.Namespace(profile=CURRENT_RELEASE_PROFILE, commit=self.fixture.target, deployment_mode="downtime", recovery_gate_mode="full", full_recovery_evidence=str(source)), announce=False)
        command = captured["command"]
        copied = Path(command[command.index("--full-recovery-evidence") + 1])
        self.assertEqual(copied, self.run_root / identifier / "full-recovery-evidence.json")
        self.assertEqual(copied.read_bytes(), canonical_json(original))
        self.assertEqual(command[command.index("--recovery-gate-mode") + 1], "full")
        source.write_bytes(b"changed after worker dispatch")
        verified = evidence.verify_full_recovery_evidence(evidence.load_signed_evidence(copied), workspace=self.fixture.workspace, report=self.fixture.report)
        self.assertEqual(verified.drill_id, self.fixture.drill)
        self.assertEqual(copied.stat().st_nlink, 1)
        # atomic_write uses the parent directory access boundary on Windows;
        # POSIX mode bits are enforced only on hosts that implement them.
        if os.name != "nt":
            self.assertEqual(copied.stat().st_mode & 0o222, 0)

    def gate_document(self):
        template = gate_fixture.GateV2Test("test_valid_empty_pending_round_trip")
        template.root = self.root
        document = template._document()
        reviewed = evidence.apply_review(self.fixture.report, self.fixture.signed(), workspace=self.fixture.workspace)
        old_image = reviewed["full_recovery_evidence"]["payload"]["source"]["pre_image_id"]
        document["manifest"].update(commit_sha=self.fixture.target, release_id=f"{LEGACY_CURRENT_PROFILE}-{self.fixture.target[:12]}-1-aaaaaaaa", recovery_gate=reviewed, production_current_image_id=old_image)
        document["evidence"]["production_current_image_id"] = old_image
        return document

    def verify_gate(self, document, *, allow_expired=False):
        raw = canonical_json(document) + b"\n"
        (self.root / "gate.json").write_bytes(raw)
        (self.root / "gate.sig").write_bytes(self.fixture.key.sign(raw))
        # Assets/catalog are another contract. Do not mock either signature,
        # classification validation or full evidence Git scope derivation.
        with (
            mock.patch.object(gate, "CURRENT_RELEASE_PROFILE", LEGACY_CURRENT_PROFILE),
            mock.patch("release.manifest.discover_migration_catalog", return_value=gate_fixture.GateV2Test._catalog()),
            mock.patch.object(gate, "runner_checksum", return_value="d" * 64),
            mock.patch.object(gate, "release_asset_checksums", return_value=gate_fixture.GateV2Test._assets()),
            mock.patch.object(gate, "sha256_file", side_effect=gate_fixture.GateV2Test._asset_checksum),
        ):
            return gate.verify_gate(self.root, self.fixture.key_path, LEGACY_CURRENT_PROFILE, allow_expired=allow_expired, accepted_schemas=frozenset({2}))

    def test_gate_reverifies_nested_signature_even_when_outer_gate_is_resigned(self):
        document = self.gate_document()
        self.assertEqual(self.verify_gate(document), document)
        nested = document["manifest"]["recovery_gate"]["full_recovery_evidence"]
        nested["payload"]["review"]["findings_sha256"] = "b" * 64
        # The outer Gate and envelope digest are valid for the tampered bytes.
        document["manifest"]["recovery_gate"]["evidence_sha256"] = evidence.checksum(nested)
        with self.assertRaisesRegex(RuntimeError, "signature"):
            self.verify_gate(document)

    def test_historical_gate_relaxes_only_age_and_still_verifies_signature(self):
        document = self.gate_document()
        self.fixture.now += 86401
        with self.assertRaisesRegex(RuntimeError, "expired"):
            self.verify_gate(document)
        self.assertEqual(self.verify_gate(document, allow_expired=True), document)
        nested = document["manifest"]["recovery_gate"]["full_recovery_evidence"]
        nested["payload"]["source"]["observed_artifact_sha256"] = "f" * 64
        document["manifest"]["recovery_gate"]["evidence_sha256"] = evidence.checksum(nested)
        with self.assertRaisesRegex(RuntimeError, "signature"):
            self.verify_gate(document, allow_expired=True)

    def test_gate_rejects_recovery_proof_for_another_production_image(self):
        document = self.gate_document()
        document["manifest"]["production_current_image_id"] = "sha256:" + "f" * 64
        document["evidence"]["production_current_image_id"] = "sha256:" + "f" * 64
        with self.assertRaisesRegex(RuntimeError, "old image differs"):
            self.verify_gate(document)

    def test_legacy_gate_rejects_new_reviewed_report(self):
        reviewed = evidence.apply_review(self.fixture.report, self.fixture.signed(), workspace=self.fixture.workspace)
        document = {"manifest": {"schema": 1, "recovery_gate": reviewed}, "evidence": {}}
        raw = canonical_json(document)
        (self.root / "gate.json").write_bytes(raw)
        (self.root / "gate.sig").write_bytes(self.fixture.key.sign(raw))
        with self.assertRaisesRegex(RuntimeError, "requires Gate v2"):
            gate.verify_gate(self.root, self.fixture.key_path, "195", accepted_schemas=frozenset({1}))


if __name__ == "__main__":
    unittest.main()
