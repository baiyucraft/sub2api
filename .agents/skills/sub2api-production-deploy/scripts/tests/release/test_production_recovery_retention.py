from __future__ import annotations

import base64
import datetime as dt
import io
import os
import re
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey


DEPLOY_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(DEPLOY_ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from release import production_recovery_points as points
from release import production_recovery_retention as runner
from release import full_recovery_source, recovery_evidence
from release.production_recovery_retention import _proofs, _validate


def report(mode: str = "dry-run") -> dict[str, str]:
    values = {
        "cleanup_mode": mode,
        "cleanup_status": "ready" if mode == "dry-run" else "completed",
        "plan_sha256": "a" * 64,
        "retention_days": "0",
        "minimum_keep": "1",
        "cutoff_epoch": "1000",
        "valid_count": "2",
        "unknown_count": "1",
        "latest_id": "235-bbbbbbbbbbbb-123456-deadbeef",
        "retention_limit": "none",
        "restore_status": "integrity_only",
        "restore_ids": "",
        "inventory_sha256": "c" * 64,
        "plan_restore_ids": "",
        "exception_ids": "197-cccccccccccc-1-deadbeef",
        "unknown_ids": "197-cccccccccccc-1-deadbeef",
        "unlisted_unknown_count": "0",
        "isolated_archive": "",
        "closed_checkpoint_ids": "",
        "protected_count": "2",
        "candidate_count": "1",
        "candidate_bytes": "900",
        "candidate_ids": "199-aaaaaaaaaaaa-1-deadbeef",
        "deleted_count": "0" if mode == "dry-run" else "1",
        "deleted_bytes": "0" if mode == "dry-run" else "900",
        "candidate_count_after": "1" if mode == "dry-run" else "0",
        "root_free_before_bytes": "100",
        "root_free_after_bytes": "100",
        "root_free_delta_bytes": "0",
    }
    values["plan_sha256"] = points.plan_binding(values)
    return values


class ProductionRecoveryRetentionTest(unittest.TestCase):
    def test_historical_ids_and_configured_profile_authorization(self) -> None:
        script = (DEPLOY_ROOT / "release" / "production-recovery-retention-clean.sh").read_text(encoding="utf-8")
        pattern = re.search(r"^release_id_pattern='([^']+)'$", script, re.MULTILINE)[1]
        profiles = (182, 187, 191, 192, 194, 195, 197, 198, 199, 202, 206, 207,
                    208, 209, 210, 212, 213, 215, *range(232, 287))
        for profile in profiles:
            with self.subTest(profile=profile):
                values = report()
                values["candidate_ids"] = f"{profile}-aaaaaaaaaaaa-1-deadbeef"
                values["plan_sha256"] = points.plan_binding(values)
                self.assertIsNotNone(re.fullmatch(pattern, values["candidate_ids"]))
                _validate(values, "dry-run", None)
        unregistered = "999999999-aaaaaaaaaaaa-1-deadbeef"
        self.assertIsNotNone(re.fullmatch(pattern, unregistered))
        helper = (DEPLOY_ROOT / "release" / "production_recovery_points.py").read_text(encoding="utf-8")
        self.assertIn('verify_signature(claim)', helper)
        self.assertIn('"openssl", "pkeyutl", "-verify"', helper)
        values = report()
        values["candidate_ids"] = unregistered
        with self.assertRaisesRegex(RuntimeError, "invalid candidate ID"):
            _validate(values, "dry-run", None)
        for candidate in ("0259-aaaaaaaaaaaa-1-deadbeef",
                          "259-aaaaaaaaaaaa-1-deadbeef/../outside"):
            with self.subTest(candidate=candidate):
                values = report()
                values["candidate_ids"] = candidate
                self.assertIsNone(re.fullmatch(pattern, candidate))
                with self.assertRaisesRegex(RuntimeError, "invalid candidate ID"):
                    _validate(values, "dry-run", None)

    def test_dry_run_policy_and_measurements_are_validated(self) -> None:
        _validate(report(), "dry-run", None)

    def test_apply_must_converge_all_candidates(self) -> None:
        values = report("apply")
        values["deleted_bytes"] = "899"
        with self.assertRaisesRegex(RuntimeError, "did not converge"):
            _validate(values, "apply", values["plan_sha256"])

    def test_plan_checksum_is_bound_for_apply(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "different plan checksum"):
            _validate(report(), "dry-run", "b" * 64)

    def test_apply_requires_the_dry_run_cutoff_epoch(self) -> None:
        from release.production_recovery_retention import cleanup_production_recovery_points

        with self.assertRaisesRegex(ValueError, "cutoff epoch"):
            cleanup_production_recovery_points("apply", "a" * 64)

    def test_shell_has_recovery_point_only_scope(self) -> None:
        script = (DEPLOY_ROOT / "release" / "production-recovery-retention-clean.sh").read_text(encoding="utf-8")
        self.assertIn("/opt/sub2api/backups/release-state", script)
        self.assertIn("/run/lock/sub2api-production-release.lock", script)
        self.assertIn("/run/lock/sub2api-backup-global.lock", script)
        self.assertIn("retention_days=0", script)
        self.assertIn("minimum_keep=1", script)
        helper = (DEPLOY_ROOT / "release" / "production_recovery_points.py").read_text(encoding="utf-8")
        self.assertIn(".reconciliation", helper)
        self.assertIn("expected_plan_sha256", script)
        self.assertIn("requested_cutoff_epoch", script)
        self.assertIn("cutoff_epoch=$requested_cutoff_epoch", script)
        self.assertIn("read(path / AGE, stream=True)", helper)
        self.assertIn("path.rmdir()", helper)
        self.assertNotIn("docker system prune", script)
        self.assertNotIn("docker volume", script)
        self.assertNotIn("rm -rf -- /opt/sub2api/backups", script)


    def test_invalid_evidence_cannot_claim_a_replacement(self):
        for edit in ({"retention_days": "3"}, {"minimum_keep": "3"}, {"valid_count": "1"},
                     {"latest_id": ""}, {"latest_id": report()["candidate_ids"]},
                     {"candidate_count": "0"}, {"protected_count": "0"}, {"unknown_count": "99"},
                     {"candidate_ids": report()["candidate_ids"] + "," + report()["candidate_ids"]}):
            with self.subTest(edit=edit), self.assertRaises(RuntimeError):
                _validate({**report(), **edit}, "dry-run", None)


class SyntheticInventoryTest(unittest.TestCase):
    """Exercise the exact planner and file operations on disposable, synthetic points."""

    def setUp(self):
        probe = points.active_runtime
        self.probe = lambda slot: probe(slot, ("fixture.invalid", "127.0.0.1"))
        # Pinned historic writers are represented by inert fixture bytes only.
        real_digest = points.digest
        def fixture_digest(data):
            if data.startswith(b"fixture-asset:"):
                return data.split(b":")[1].decode()
            return real_digest(data)
        fixture = patch.object(points, "digest", fixture_digest)
        fixture.start()
        self.addCleanup(fixture.stop)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.local = self.root / "runs"
        self.states = self.root / "backups" / "release-state"
        self.releases = self.root / "releases"
        for directory in (self.local, self.states, self.releases):
            directory.mkdir(parents=True)
        # Use only an ephemeral synthetic trust root, never the installed signer.
        self.reviewer = Ed25519PrivateKey.generate()
        trust = self.root / "fixture.pub"
        trust.write_bytes(self.reviewer.public_key().public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo))
        self.scope = {k: "a" * 64 for k in recovery_evidence.SCOPE_FIELDS}
        self.scope.update(base_commit="a" * 40, target_commit="b" * 40, inventory=[],
                          inventory_sha256=points.digest(b"[]"), trusted_public_key_sha256=points.digest(trust.read_bytes()))
        for mock in (patch.object(points, "TRUST", trust),
                     patch.object(runner, "WORKSPACE", self.root),
                     patch.object(points, "active_runtime", return_value="stable-synthetic-runtime"),
                     patch.object(points, "guard_context", return_value=[[1, 8], [1, 9]]),
                     patch.object(recovery_evidence, "derive_expected_scope", return_value=self.scope)):
            mock.start()
            self.addCleanup(mock.stop)
        if os.name != "nt" and os.geteuid() != 0:
            owner = patch.object(points, "private", side_effect=lambda st: st.st_uid == os.getuid())
            owner.start()
            self.addCleanup(owner.stop)

    @staticmethod
    def write(path, data):
        if isinstance(data, dict):
            data = points.canonical(data)
        path.write_bytes(data if isinstance(data, bytes) else data.encode())

    def add(self, number, profile=235, legacy=False, recovered=False, previous_removed=True, stamp=None):
        at = stamp or 1700000000 + 100 * number
        rid = f"{profile}-{number:012x}-{at - 15}-deadbeef"
        when = dt.datetime.fromtimestamp(at, dt.timezone.utc)
        created = when.strftime("%Y%m%dT%H%M%SZ")
        closed = (when + dt.timedelta(seconds=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
        candidate = "sha256:" + f"{number:064x}"
        slot = self.root / "active-app"
        pre = points.fields(slot.read_bytes())["image_id"] if slot.exists() else "sha256:" + "0" * 64
        state = self.states / rid
        claim = self.releases / rid / (".recovered" if recovered else ".consumed")
        bundle = self.local / rid / "gate"
        for directory in (state, claim, bundle):
            directory.mkdir(parents=True)
        data = f"synthetic-{number}".encode()
        sha = points.digest(data)
        backup = dict(artifact=f"sub2api-{rid}-{created}.tar.age", transport_artifact=f"sub2api-{created}.tar.age",
                      artifact_sha256=sha, artifact_size=str(len(data)), local_restore_point_ready="true",
                      no_restart_path_proven="true", redis_backup_mode="rdb", writes_frozen="true")
        if legacy == "traffic":
            del backup["writes_frozen"]
            backup["traffic_preserved"] = "true"
        elif legacy:
            del backup["redis_backup_mode"]
            if legacy != "ready":
                del backup["local_restore_point_ready"]
        self.write(state / points.AGE, data)
        self.write(state / (points.AGE + ".sha256"), f"{sha}  recovery-point.age\n")
        self.write(state / "pre-image-id", pre + "\n")
        if not legacy:
            raw = "".join(f"{k}={v}\n" for k, v in backup.items()).encode()
            self.write(state / "backup-result", raw)
            self.write(state / "backup-result.sha256", f"{points.digest(raw)}  backup-result\n")
        cleaner = sorted(points.TRAFFIC_CLEANERS)[0] if legacy == "traffic" else points.FROZEN_V2
        writer = next(iter(points.TRAFFIC_PAIRS[cleaner])) if legacy == "traffic" else (
            sorted(points.READY_WRITERS)[1] if legacy == "ready" else sorted(points.FROZEN_PAIRS[cleaner])[0])
        assets = {"deploy/maintenance/release/cleanup-state.sh": cleaner if legacy else "d" * 64,
                  "deploy/maintenance/release/backup.sh": writer if legacy else "e" * 64}
        gate = {"manifest": {"schema": 1, "deployment_mode": "downtime", "release_id": rid, "profile": str(profile), "created_at": at - 10,
                             "commit_sha": f"{number:012x}" + "a" * 28, "release_asset_sha256": assets},
                "evidence": {"candidate_image_id": candidate, "integration_verified": True, "vm_restore_verified": True}}
        self.sign(rid, gate, claim)
        self.write(claim / "release_id", f"release_id={rid}\n")
        owner = f"release_id={rid}\ncandidate_image_id={candidate}\n"
        self.write(claim.parent / ".prepared", owner)
        self.write(claim / "plaintext-cleaned", f"cleaned_at={closed}\n")
        if recovered:
            self.write(claim / "marker", f"release_id={rid}\nrecovered_at={closed}\n")
        else:
            self.write(claim / "marker", owner + f"consumed_at={closed}\n")
            self.write(self.root / "active-app", f"release_id={rid}\nimage_id={candidate}\n"
                       f"container=sub2api\nport=18080\ninstance_id={rid}-active\n")
        status, stage = ("recovered", "recovered") if recovered else ("verified", "production_verified")
        final = {"release_claim_reconciled" if recovered else "gate_consumed": "true",
                 "previous_removed": str(previous_removed).lower(), "plaintext_state_removed": "true"}
        self.write(bundle / "production-result.json", {
            "release_id": rid, "status": status, "stage": stage,
            "history": [{"stage": "freeze", "evidence": {"pre_switch_image_id": pre}},
                        {"stage": "backup_verified", "at": at + 15,
                         "evidence": {**backup, "backup_promotion": "verified", "release_artifact": rid,
                                      "release_sha256": sha}},
                        {"stage": stage, "at": at + 31, "evidence": final}]})
        self.review(rid)
        return rid

    def review(self, rid, *, altered=None):
        # Reuse the repository's complete measurements without invoking its Git setup.
        from test_recovery_evidence import RecoveryEvidenceTests
        fixture = RecoveryEvidenceTests()
        fixture.base = self.scope["base_commit"]
        fixture.key = self.reviewer
        fixture.scope = self.scope
        fixture.key_path = points.TRUST
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        payload = fixture.payload
        payload.update(created_at=1700001000, completed_at=1700001120)
        payload["review"]["approved_at"] = payload["completed_at"]
        measures = payload["measurements"]
        measures["rto"].update(started_at=payload["created_at"], completed_at=payload["completed_at"])
        state = self.states / rid
        raw = points.read(state / points.AGE)
        pre = points.read(state / "pre-image-id").decode().strip()
        source = payload["source"]
        source.update(release_id=rid, pre_image_id=pre, artifact_sha256=points.digest(raw),
                      observed_artifact_sha256=points.digest(raw), artifact_bytes=len(raw))
        if altered:
            source.update(altered)
        source["archive_inventory"]["artifact_sha256"] = source["artifact_sha256"]
        source["archive_inventory_sha256"] = recovery_evidence.checksum(source["archive_inventory"])
        measures["compose"].update(old_image_id=source["pre_image_id"], restored_image_id=source["pre_image_id"])
        measures["isolation"]["release_id"] = source["release_id"]
        for phase, record in measures["checkpoints"].items():
            record["binding_sha256"] = points.digest(recovery_evidence.checkpoint_identity_bytes(payload))
            marker = recovery_evidence.checkpoint_marker_bytes(payload, phase)
            for step in ("started", "done"):
                record[step + "_base64"] = base64.b64encode(marker).decode()
                record[step + "_sha256"] = points.digest(marker)
        session = self.root / ("full-dr-" + rid)
        session.mkdir(exist_ok=True)
        self.write(session / "classification.json", {"target_commit": self.scope["target_commit"]})
        self.write(session / "full-recovery-evidence.json", fixture.signed())
        return session

    def sign(self, rid, gate, claim):
        assets = gate["manifest"]["release_asset_sha256"]
        prefix = "deploy/"
        if gate["manifest"].get("release_asset_layout") == "skill-v1":
            prefix = ".agents/skills/sub2api-production-deploy/scripts/"
        for name in ("prepare.sh", "consume.sh", "reconcile.sh"):
            assets.setdefault(prefix + "maintenance/release/" + name, "b" * 64)
        directory = claim / "assets"
        directory.mkdir(exist_ok=True)
        for name, checksum in assets.items():
            if name.startswith(prefix + "maintenance/") or name.endswith("/backfill-activity-reward-costs.sh"):
                self.write(directory / Path(name).name, "fixture-asset:" + checksum)
        self.write(claim / "candidate.tar.gz", "fixture-archive")
        gate["evidence"]["candidate_archive_sha256"] = points.digest(b"fixture-archive")
        self.write(self.local / rid / "gate/gate.json", gate)
        self.write(claim / "gate.json", gate)
        self.write(claim / "gate.sig", self.reviewer.sign(points.canonical(gate)))
        names = ["gate.json", "gate.sig", "candidate.tar.gz"] + ["assets/" + p.name for p in directory.iterdir()]
        if (claim / "profile-contract.json").exists():
            names.append("profile-contract.json")
        self.write(claim / "CLAIM_SHA256SUMS", "".join(
            f"{points.digest(points.read(claim / name))}  {name}\n" for name in sorted(names)))

    def inventory(self):
        return points.Inventory(self.root, points.document(_proofs(self.local)), 1700100000)

    def apply(self, plan):
        self.inventory().apply(plan, points.plan_output(plan, "dry-run")["plan_sha256"])

    def test_same_day_cross_profile_one_global_keeper_and_durable_intent(self):
        old = self.add(1, 235, legacy=True)
        mid = self.add(2, 215, recovered=True)
        previous = self.add(8, 199, stamp=1700000250)
        new = self.add(3, 199)
        os.utime(self.states / old / points.AGE, (1800000000, 1800000000))
        sentinel = self.root / "backups/other"
        self.write(sentinel, "untouched")
        plan = self.inventory().plan()
        self.assertEqual(plan["keeper"], new)
        self.assertCountEqual(plan["candidates"], [old, mid])
        self.assertFalse((self.releases / old / points.RECEIPT).exists())
        points.write_plan(self.root, plan)
        self.assertEqual(points.document(points.read(self.root / "inventory.json")), plan)
        self.apply(plan)
        self.assertCountEqual([p.name for p in self.states.iterdir()], [new, previous])
        for rid in (old, mid):
            intent = self.releases / rid / points.RECEIPT
            self.assertEqual(points.document(points.read(intent))["keeper"], new)
            self.assertTrue(intent.with_suffix(".done").is_file())
            done = points.document(points.read(intent.with_suffix(".done")))
            self.assertEqual(done["intent_sha256"], points.digest(points.read(intent)))
            self.assertTrue((intent.parent / ".prepared").exists())
        self.assertEqual(points.read(sentinel), b"untouched")
        with self.assertRaises(ValueError):
            self.apply(plan)
        self.assertTrue((self.states / new / points.AGE).exists())

    def test_release_layout_accepted_by_native_archive_inventory(self):
        rid = self.add(1)
        pre = (self.states / rid / "pre-image-id").read_text().strip()
        entries = {
            "database/sub2api.dump": b"synthetic postgres",
            "database/globals.sql": b"synthetic globals",
            "redis/dump.rdb": b"synthetic redis",
            "config/app/compose.yaml": b"synthetic compose",
            "config/nginx/site": b"synthetic nginx",
            "metadata/manifest.txt": (
                f"release_id={rid}\ncandidate_image_id=sha256:{'f' * 64}\npre_switch_image_id={pre}\n"
                "traffic_preserved=true\nredis_backup_mode=rdb\nbackup_capture=online\n"
            ).encode(),
        }
        entries["SHA256SUMS"] = "".join(
            f"{points.digest(data)}  ./{name}\n" for name, data in sorted(entries.items())).encode()
        tar = self.root / "synthetic.tar"
        with tarfile.open(tar, "w") as archive:
            for name, data in entries.items():
                item = tarfile.TarInfo("./" + name)
                item.mode = 0o600
                item.size = len(data)
                archive.addfile(item, io.BytesIO(data))
        tar.chmod(0o600)
        evidence = full_recovery_source.inspect_archive(tar, release_id=rid, pre_image_id=pre)
        self.assertEqual(evidence["recovery_point_sha256"], points.digest(tar.read_bytes()))
        with self.assertRaises(RuntimeError):
            full_recovery_source.inspect_archive(tar, release_id=rid, pre_image_id="sha256:" + "b" * 64)

    def test_exact_ciphertext_signed_restore_distinguished_from_integrity(self):
        old = self.add(1, legacy=True)
        self.add(8, stamp=1700000150)
        new = self.add(2)
        (self.root / ("full-dr-" + old) / "full-recovery-evidence.json").unlink()
        self.assertEqual(self.inventory().plan()["candidates"], [old])
        evidence = self.root / ("full-dr-" + new) / "full-recovery-evidence.json"
        valid = points.document(points.read(evidence))
        for altered in ({"release_id": old}, {"pre_image_id": "sha256:" + "b" * 64},
                        {"artifact_sha256": "c" * 64, "observed_artifact_sha256": "c" * 64},
                        {"artifact_bytes": 9999}, {"decryption_verified": False}):
            with self.subTest(altered=altered):
                self.review(new, altered=altered)
                plan = self.inventory().plan()
                if altered.get("artifact_sha256") == "c" * 64:
                    self.assertEqual(plan["limit"], "none")
                    self.assertNotIn(new, plan["reviewed"])
                    continue
                self.assertEqual(plan["limit"], "restore_conflict")
                self.assertFalse(plan["candidates"])
        valid["signature"]["value"] = "invalid"
        self.write(evidence, valid)
        self.assertFalse(self.inventory().plan()["candidates"])
        evidence.unlink()
        self.assertEqual(self.inventory().plan()["candidates"], [old])
        self.assertTrue((self.states / old / points.AGE).exists())

    def configure_online(self, rid):
        state = self.states / rid
        claim = self.releases / rid / ".consumed"
        gate = points.document(points.read(claim / "gate.json"))
        contract = b"synthetic-v2-profile"
        gate.update(gate_version=2, profile_id=298)
        pre = points.read(state / "pre-image-id").decode().strip()
        gate["manifest"].update(schema=2, profile_contract_sha256=points.digest(contract),
                                production_current_image_id=pre, production_snapshot_sha256="f" * 64,
                                deployment_mode="blue-green", online_migration={"steps": [{"id": 1}]})
        prefix = ".agents/skills/sub2api-production-deploy/scripts/"
        assets = {name.replace("deploy/", prefix): value
                  for name, value in gate["manifest"]["release_asset_sha256"].items()}
        for name in ("maintenance/181/mask-backup-units.sh", "maintenance/181/restore-backup-units.sh",
                     "release/backfill-activity-reward-costs.sh", "release/terminal_receipt.py"):
            assets[prefix + name] = "b" * 64
        gate["manifest"].update(release_asset_layout="skill-v1", release_asset_sha256=assets)
        gate["evidence"].update(release_policy={"restore_points_verified": True},
                                production_current_image_id=pre, production_snapshot_sha256="f" * 64)
        self.write(claim / "profile-contract.json", contract)
        self.sign(rid, gate, claim)
        path = self.local / rid / "gate/production-result.json"
        result = points.document(points.read(path))
        event = result["history"][1]
        values = points.fields(points.read(state / "backup-result"))
        del values["writes_frozen"]
        del event["evidence"]["writes_frozen"]
        stamp = values["transport_artifact"][8:24]
        values.update(
            traffic_preserved="true", backup_capture="online", cross_store_writes_frozen="false",
            postgres_consistency="single_export_snapshot", postgres_globals_consistency="independent_catalog_read",
            redis_consistency="single_rdb_snapshot", files_consistency="online_copy",
            backup_attempt_id=rid + "-1", redis_started_at=stamp, postgres_snapshot_at=stamp,
            files_copied_at=stamp, backup_completed_at=stamp,
        )
        event["evidence"].update(values)
        raw = "".join(f"{k}={v}\n" for k, v in values.items()).encode()
        confirmation = {"online_backup": "pass", "promoted_receipt_sha256": points.digest(raw)}
        result["history"].insert(-1, {"stage": "blue_green_backup_verified", "evidence": confirmation})
        self.write(path, result)
        self.write(state / "backup-result", raw)
        self.write(state / "backup-result.sha256", f"{points.digest(raw)}  backup-result\n")
        return claim, gate, contract, path, result, confirmation, raw

    def closed_downtime_point(self, rid):
        claim, gate, contract, path, result, _, _ = self.configure_online(rid)
        manifest = gate["manifest"]
        del manifest["online_migration"]
        manifest.update(deployment_mode="downtime", launch_mode="worker")
        self.sign(rid, gate, claim)
        result["history"][-1]["evidence"]["state_cleanup"] = "recovery_point_preserved"
        self.write(path, result)
        local = self.local / rid
        status = {"release_id": rid, "status": "verified", "exit_code": 0, "terminal_receipt_schema": 1}
        raw = points.canonical(status) + b"\n"
        self.write(local / "release-state.json", status)
        self.write(local / "runner.json", raw)
        self.write(local / runner.RECEIPT_NAME, {
            "schema": 1, "release_id": rid, "terminal_status": "verified", "exit_code": 0,
            "runner_sha256": points.digest(raw),
        })
        mock = patch.object(runner, "profile_contract_digest",
                            side_effect=lambda _, profile: points.digest(contract) if profile["name"] == "298" else None)
        mock.start()
        self.addCleanup(mock.stop)

    def test_missing_checksum_sidecar_isolates_only_a_fully_bound_older_point(self):
        earlier = self.add(1)
        broken = self.add(2, 298)
        overlap = self.add(3, recovered=True, stamp=1700000238)
        first_later = self.add(4)
        second_later = self.add(5)
        previous = self.add(6)
        latest = self.add(7)
        self.closed_downtime_point(broken)
        path = self.states / broken
        for sidecar in sorted(points.CHECKSUM_SIDECARS):
            with self.subTest(sidecar=sidecar):
                saved = (path / sidecar).read_bytes()
                (path / sidecar).unlink()
                plan = self.inventory().plan()
                self.assertEqual(plan["limit"], "none")
                self.assertEqual(plan["keeper"], latest)
                self.assertEqual(plan["candidates"], [second_later])
                self.assertCountEqual(plan["protected"], [earlier, broken, overlap, first_later, previous, latest])
                self.assertEqual(plan["points"][broken]["missing_sidecar"], sidecar)
                self.assertFalse(plan["points"][broken]["valid"])
                output = points.plan_output(plan, "dry-run")
                self.assertEqual(output["unknown_ids"], broken)
                self.assertIn(broken, output["exception_ids"])
                self.assertNotIn("checksum", self.inventory().point(broken))
                _validate({**report(), **output}, "dry-run", output["plan_sha256"])
                (path / sidecar).write_bytes(saved)

        (path / (points.RESULT + ".sha256")).unlink()
        plan = self.inventory().plan()
        self.apply(plan)
        self.assertFalse((self.states / second_later).exists())
        self.assertEqual(set(points.file_set(path)), points.CURRENT - {points.RESULT + ".sha256"})
        self.assertFalse(self.inventory().plan()["candidates"])

    def test_fixed_manual_rollback_requires_original_trio_and_opaque_bytes(self):
        target = self.add(1)
        current = self.add(2)
        archived_slot = (self.root / "active-app").read_bytes()
        target_image = "sha256:" + f"{1:064x}"
        current_image = points.fields(archived_slot)["image_id"]
        self.write(self.root / "active-app", archived_slot.replace(current_image.encode(), target_image.encode()))
        successor = self.add(3)
        self.add(4)
        old = self.add(5, recovered=True)
        self.add(6)
        keeper = self.add(7)
        archive = self.states / points.MANUAL_ROLLBACK_NAME
        archive.mkdir(mode=0o700)
        bodies = {**dict.fromkeys(points.MANUAL_ROLLBACK_FILES, b"fixture archive\n"),
                  "active-app.current": archived_slot, "current-image-id": (current_image + "\n").encode(),
                  "target-image-id": (target_image + "\n").encode()}
        for name, raw in bodies.items():
            path = archive / name
            self.write(path, raw)
            os.utime(path, (1700000240, 1700000240))
        file_pins = {name: (points.digest(raw), len(raw)) for name, raw in bodies.items()}
        owners = {rid: tuple(points.digest(points.read(self.releases / rid / ".consumed" / name))
                             for name in ("gate.json", "gate.sig", "marker"))
                  for rid in (target, current, successor)}
        inv = self.inventory()
        with patch.object(points, "MANUAL_ROLLBACK_FILES", file_pins), patch.object(points, "MANUAL_ROLLBACK_OWNERS", owners):
            inv.manual_rollback(inv.references())
            plan = inv.plan()
            self.assertEqual(plan["keeper"], keeper, plan["limit"])
            self.assertEqual(plan["candidates"], [old])
            self.assertEqual(points.plan_output(plan, "dry-run")["isolated_archive"], archive.name)
            self.assertTrue({target, current, successor}.issubset(plan["protected"]))
            original = points.publish

            def changed(path, value):
                result = original(path, value)
                if path.name == points.RECEIPT:
                    self.write(archive / "rollback-apply.log", "changed")
                return result

            with patch.object(points, "publish", side_effect=changed), self.assertRaises(ValueError):
                inv.apply(plan, points.plan_output(plan, "dry-run")["plan_sha256"])
            self.assertTrue((self.states / old / points.AGE).exists())
            (self.releases / old / points.RECEIPT).unlink()
            self.assertEqual(inv.plan()["limit"], "scope_unproven")

    def test_historical_restore_asset_mismatch_keeps_incident_with_signed_witness(self):
        self.add(1, 195, legacy=True)
        incident = self.add(2, 197, legacy=True, recovered=True)
        witness = self.add(3, 197, legacy=True)
        self.add(4, 198)
        later = self.add(5, 199, recovered=True)
        self.add(6, 202)
        keeper = self.add(7, 206)
        claims = self.releases / incident / ".recovered", self.releases / witness / ".consumed"
        for claim, rid, value in zip(claims, (incident, witness), ("a" * 64, "b" * 64), strict=True):
            gate = points.document(points.read(claim / "gate.json"))
            gate["manifest"]["release_asset_sha256"].update({
                "deploy/maintenance/release/restore.sh": value,
                "deploy/maintenance/release/context.sh": "c" * 64,
            })
            self.sign(rid, gate, claim)
        claim, witness_claim = claims
        self.write(claim / "assets/restore.sh", "fixture-asset:" + "b" * 64)
        sums = points.read(claim / "CLAIM_SHA256SUMS")
        sums = sums.replace(b"a" * 64 + b"  assets/restore.sh", b"b" * 64 + b"  assets/restore.sh")
        self.write(claim / "CLAIM_SHA256SUMS", sums)
        retirement = {
            "schema": 1, "release_id": incident, "candidate_archive_sha256": points.digest(b"fixture-archive"),
            "gate_sha256": points.digest(points.read(claim / "gate.json")),
            "gate_signature_sha256": points.digest(points.read(claim / "gate.sig")),
            "claim_sha256": points.digest(sums), "recovery_marker_sha256": points.digest(points.read(claim / "marker")),
            "plaintext_cleaned_sha256": points.digest(points.read(claim / "plaintext-cleaned")),
        }
        (claim / "candidate.tar.gz").unlink()
        self.write(claim / "candidate-archive-retired.json", points.canonical(retirement) + b"\n")
        (claim / "candidate-archive-retired.json").chmod(0o400)
        names = {path.name for path in claim.iterdir()} - {"assets"}
        authority = {name: points.digest(points.read(claim / name)) for name in names}
        authority[".prepared"] = points.digest(points.read(claim.parent / ".prepared"))
        backup = points.read(self.states / incident / points.AGE)
        inv = self.inventory()
        inv.proofs[incident].update(reason="blocked_reconciliation", stage="blocked_reconciliation", terminal=None)
        with patch.multiple(points, HISTORICAL_RESTORE_ID=incident, HISTORICAL_RESTORE_WITNESS=witness,
                            HISTORICAL_RESTORE_HASHES=("a" * 64, "b" * 64), HISTORICAL_RESTORE_CONTEXT="c" * 64,
                            HISTORICAL_RESTORE_AUTHORITY=authority,
                            HISTORICAL_RESTORE_WITNESS_GATE=points.digest(points.read(witness_claim / "gate.json")),
                            HISTORICAL_RESTORE_BACKUP=(points.digest(backup), len(backup))):
            self.assertFalse(inv.point(incident)["valid"])
            plan = inv.plan()
            self.assertEqual(plan["keeper"], keeper)
            self.assertEqual(plan["candidates"], [later])
            self.assertFalse(plan["points"][incident]["valid"])
            self.assertIn(witness, plan["protected"])
            self.write(witness_claim / "assets/restore.sh", "fixture-asset:" + "e" * 64)
            self.assertFalse(inv.plan()["candidates"])

    def test_isolation_refuses_opaque_evidence_and_absent_replacement(self):
        self.add(1)
        broken = self.add(2, 298)
        self.add(3, stamp=1700000238)
        self.closed_downtime_point(broken)
        path = self.states / broken
        sidecar = path / (points.RESULT + ".sha256")
        sidecar.unlink()
        plan = self.inventory().plan()
        self.assertEqual(plan["limit"], "order_unproven")
        self.assertEqual(plan["points"][broken]["reason"], "missing_checksum_sidecar")
        self.assertFalse(plan["candidates"])
        self.add(4)
        self.add(5)
        self.assertEqual(self.inventory().plan()["limit"], "none")

        checks = (
            (self.states, "foreign-layout", None, "scope_unproven"),
            (self.releases / broken, "rollback-input", None, "scope_unproven"),
            (self.releases / broken, "undocumented-reference", b"unbound", "scope_unproven"),
            (self.releases / broken, ".hold", b"unresolved", "reference_unproven"),
            (path, sidecar.name, b"incorrect checksum", "scope_unproven"),
        )
        for directory, name, data, limit in checks:
            with self.subTest(name=name):
                artifact = directory / name
                if data is None:
                    artifact.mkdir()
                else:
                    artifact.write_bytes(data)
                plan = self.inventory().plan()
                self.assertEqual(plan["limit"], limit)
                self.assertFalse(plan["candidates"])
                artifact.rmdir() if data is None else artifact.unlink()

        receipt = self.local / broken / runner.RECEIPT_NAME
        raw = receipt.read_bytes()
        receipt.unlink()
        self.assertEqual(self.inventory().plan()["limit"], "scope_unproven")
        receipt.write_bytes(raw)

        claim = self.releases / broken / ".consumed"
        self.write(claim / "assets/reconcile.sh", "unexpected executable")
        self.assertEqual(self.inventory().plan()["limit"], "scope_unproven")

    def test_isolated_point_change_after_intent_refuses_deletion(self):
        self.add(1)
        broken = self.add(2, 298)
        self.add(3)
        candidate = self.add(4)
        self.add(5)
        self.add(6)
        self.closed_downtime_point(broken)
        path = self.states / broken
        (path / (points.RESULT + ".sha256")).unlink()
        plan = self.inventory().plan()
        self.assertIn(candidate, plan["candidates"])
        publish = points.publish

        def replace_anomalous_receipt(receipt, value):
            published = publish(receipt, value)
            self.write(path / points.RESULT, "changed after intent")
            return published

        with patch.object(points, "publish", side_effect=replace_anomalous_receipt), \
                self.assertRaisesRegex(ValueError, "point metadata drift"):
            self.apply(plan)
        self.assertTrue((self.states / candidate / points.AGE).exists())

    def test_configured_online_gate_and_result_pair_are_bound(self):
        old = self.add(1, legacy=True)
        previous = self.add(8, stamp=1700000150)
        rid = self.add(2, 298)
        self.write(self.root / "active-app", f"release_id={rid}\nimage_id=sha256:{2:064x}\n"
                   f"container=sub2api-candidate-{rid}\nport=18081\ninstance_id={rid}-candidate\n")
        claim, gate, contract, path, result, confirmation, raw = self.configure_online(rid)
        with patch.object(runner, "profile_contract_digest",
                          side_effect=lambda _, profile: points.digest(contract) if profile["name"] == "298" else None):
            self.assertFalse(self.inventory().plan()["candidates"])
            local = self.local / rid
            self.write(local / "release-state.json", {"release_id": rid, "status": "verified"})
            runner_raw = points.canonical({"release_id": rid, "status": "verified",
                                           "exit_code": 0, "terminal_receipt_schema": 1}) + b"\n"
            self.write(local / "runner.json", runner_raw)
            self.write(local / runner.RECEIPT_NAME, {"schema": 1, "release_id": rid, "terminal_status": "verified",
                                                      "exit_code": 0, "runner_sha256": points.digest(runner_raw)})
            self.assertEqual(self.inventory().plan()["candidates"], [old])
            confirmation["promoted_receipt_sha256"] = "f" * 64
            self.write(path, result)
            self.assertFalse(self.inventory().plan()["candidates"])
            confirmation["promoted_receipt_sha256"] = points.digest(raw)
            self.write(path, result)
            self.review(rid, altered={"artifact_sha256": "e" * 64, "observed_artifact_sha256": "e" * 64})
            different = self.inventory().plan()
            self.assertEqual(different["reviewed"].keys(), {previous, old})
            self.assertEqual(different["candidates"], [old])
            self.assertCountEqual(different["protected"], [previous, rid])
            self.review(rid)
            self.write(path, {**result, "status": "blocked_reconciliation"})
            self.assertFalse(self.inventory().plan()["candidates"])
            self.assertTrue((self.states / old / points.AGE).exists())
            self.write(path, result)
            rollback = claim.parent / "rollback-input"
            rollback.mkdir()
            for name in ("gate.json", "gate.sig"):
                self.write(rollback / name, points.read(claim / name))
            self.assertFalse(self.inventory().plan()["candidates"])
            self.write(rollback / "gate.pub", points.read(points.TRUST))
            plan = self.inventory().plan()
            self.assertEqual(plan["keeper"], rid)
            self.assertEqual(plan["protected"], sorted([previous, rid]))
            self.assertEqual(plan["candidates"], [old])
            self.write(rollback / "gate.pub", b"mismatch")
            self.assertIsNone(self.inventory().plan()["keeper"])
            self.write(rollback / "gate.pub", points.read(points.TRUST))
            self.write(claim / "profile-contract.json", b"incorrect")
            self.assertIsNone(self.inventory().plan()["keeper"])
            self.write(claim / "profile-contract.json", contract)
            self.write(claim / "CLAIM_SHA256SUMS", b"invalid")
            self.assertIsNone(self.inventory().plan()["keeper"])

    def test_legacy_receipt_formats_cannot_substitute_for_each_other(self):
        old = self.add(1, legacy="traffic")
        frozen = self.add(2, legacy=True)
        self.add(8, stamp=1700000250)
        self.add(3)
        self.assertCountEqual(self.inventory().plan()["candidates"], [old, frozen])
        gate = points.document(points.read(self.local / old / "gate/gate.json"))
        gate["manifest"]["release_asset_sha256"]["deploy/maintenance/release/cleanup-state.sh"] = sorted(
            points.FROZEN_CLEANERS)[0]
        self.sign(old, gate, self.releases / old / ".consumed")
        plan = self.inventory().plan()
        self.assertEqual(plan["limit"], "scope_unproven")
        self.assertFalse(plan["candidates"])

    def test_untimed_legacy_history_requires_disjoint_terminal_bound(self):
        old = self.add(1, legacy=True)
        self.add(8, stamp=1700000150)
        modern = self.add(2)
        for rid in (old, modern):
            path = self.local / rid / "gate/production-result.json"
            result = points.document(points.read(path))
            for event in result["history"]:
                event.pop("at", None)
            self.write(path, result)
            plan = self.inventory().plan()
            if rid == old:
                self.assertEqual(plan["candidates"], [old])
                self.assertIsNone(plan["points"][old]["verified_at"])
                marker = self.releases / old / ".consumed/marker"
                raw = marker.read_bytes()
                overlap = dt.datetime.fromtimestamp(1700000201, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                self.write(marker, raw.split(b"consumed_at=")[0] + f"consumed_at={overlap}\n".encode())
                self.assertFalse(self.inventory().plan()["candidates"])
                self.write(marker, raw)
            else:
                self.assertFalse(plan["candidates"])

    def test_present_runner_must_match_original_terminal_receipt(self):
        old = self.add(1)
        self.add(8, stamp=1700000150)
        rid = self.add(2)
        path = self.local / rid
        status = {"release_id": rid, "status": "verified", "exit_code": 0, "terminal_receipt_schema": 1}
        raw = points.canonical(status) + b"\n"
        self.write(path / "runner.json", raw)
        self.assertFalse(self.inventory().plan()["candidates"])
        receipt = {"schema": 1, "release_id": rid, "terminal_status": "verified", "exit_code": 0,
                   "runner_sha256": points.digest(raw)}
        self.write(path / runner.RECEIPT_NAME, receipt)
        self.assertEqual(self.inventory().plan()["candidates"], [old])
        self.write(path / runner.RECEIPT_NAME, {**receipt, "runner_sha256": "a" * 64})
        self.assertFalse(self.inventory().plan()["candidates"])
        self.write(path / "runner.json", {**status, "status": "blocked_reconciliation"})
        self.assertFalse(self.inventory().plan()["candidates"])

    def no_review(self, rid):
        (self.root / ("full-dr-" + rid) / "full-recovery-evidence.json").unlink()

    def test_frozen_ready_matches_both_observed_signed_writers(self):
        rid = self.add(1, 195, legacy="ready")
        info = runner._proof(self.local / rid)
        manifest = points.document(points.read(self.local / rid / "gate/gate.json"))["manifest"]
        for writer in ("4fd6f0e7294bcbad93daa1ab0f493adee06f2c0f5249ef50b00cc06b0eeca12a",
                       "5e81fa6b1bceaf5802c1a3c8d42f2aa5cd66a47a1c74a045955a5bb9086569bf"):
            assets = manifest["release_asset_sha256"]
            assets["deploy/maintenance/release/backup.sh"] = writer
            self.assertEqual(points.validate_legacy_fields(manifest, info), "frozen_ready")
            for field, value in (("local_restore_point_ready", None), ("local_restore_point_ready", "false"),
                                 ("traffic_preserved", "true"), ("redis_backup_mode", "rdb"),
                                 ("writes_frozen", "false")):
                backup = dict(info["backup"])
                if value is None:
                    del backup[field]
                else:
                    backup[field] = value
                with self.assertRaises((ValueError, KeyError)):
                    points.validate_legacy_fields(manifest, {**info, "backup": backup})
        assets["deploy/maintenance/release/backup.sh"] = "c" * 64
        with self.assertRaises(ValueError):
            points.validate_legacy_fields(manifest, info)

    def test_live_blocked_298_is_not_a_keeper_and_billing_survives_new_active(self):
        old = self.add(1, legacy="ready")
        source = self.add(2)
        rid = self.add(3, 298)
        for name in (old, source, rid):
            self.no_review(name)
        claim, gate, contract, path, result, confirmation, _ = self.configure_online(rid)
        manifest = gate["manifest"]
        del manifest["online_migration"]
        base = points.document(points.read(self.local / source / "gate/gate.json"))["manifest"]["commit_sha"]
        data = points.read(self.states / source / points.AGE)
        report = points.canonical({"sources": [{"source_kind": "release", "ciphertext_sha256": points.digest(data),
                                               "ciphertext_bytes": len(data)}]})
        manifest.update(deployment_mode="downtime", launch_mode="worker", new_migrations=[],
                        billing_database_baseline_sha256=points.digest(report), recovery_gate={"base_commit": base})
        self.sign(rid, gate, claim)
        result["history"][-2] = {"stage": "downtime_stopped", "evidence": {
            "billing_source_commit": base, "billing_source_profile": source.split("-")[0],
            "billing_release_id": rid, "billing_previous_image_id": manifest["production_current_image_id"],
            "billing_candidate_image_id": gate["evidence"]["candidate_image_id"],
            "billing_database_baseline_sha256": points.digest(report),
            "promoted_receipt_sha256": confirmation["promoted_receipt_sha256"]}}
        result.update(status="blocked_reconciliation", stage="downtime_exposure_requires_reconciliation")
        result["history"][-1] = {"at": result["history"][-1]["at"], "stage": result["stage"]}
        self.write(path, result)
        local = self.local / rid
        for name in ("runner.json", "release-state.json"):
            self.write(local / name, {"status": result["status"], "release_id": rid, "exit_code": 1,
                                      "terminal_receipt_schema": 1})
        with patch.object(runner, "profile_contract_digest",
                          side_effect=lambda _, profile: points.digest(contract) if profile["name"] == "298" else None), \
                patch.object(runner.billing_baseline, "pinned_report", return_value=report):
            plan = self.inventory().plan()
            self.assertEqual(plan["keeper"], source)
            self.assertEqual(plan["candidates"], [old])
            self.assertEqual(plan["reviewed"], {})
            self.assertFalse(plan["points"][rid]["valid"])
            self.review(rid)
            self.assertEqual(self.inventory().plan()["keeper"], source)
            # A later successful unrelated release does not release the billing source.
            later = self.add(4)
            plan = self.inventory().plan()
            self.assertEqual(plan["keeper"], later)
            self.assertCountEqual(plan["protected"], [source, rid, later])
            self.assertEqual(plan["candidates"], [old])
            result["history"][-2]["evidence"]["billing_source_commit"] = "f" * 40
            self.write(path, result)
            self.assertFalse(self.inventory().plan()["candidates"])

    def test_runtime_probe_requires_native_slot_and_managed_ingress(self):
        self.add(1)
        slot = points.fields(points.read(self.root / "active-app"))
        route = self.root / "route"
        self.write(route, "upstream sub2api_release_backend {\n    server 127.0.0.1:18080;\n    keepalive 128;\n}\n")
        output = points.read(self.root / "active-app") + b"runtime=" + b"d" * 64 + b":2026-01-01T01:01:01Z:running\n"
        response = SimpleNamespace(stdout=output, returncode=0)
        with patch.object(points, "ROUTE", route), patch.object(points, "check_health") as health, \
                patch.object(points.subprocess, "run", return_value=response) as probe:
            self.assertIn("running", self.probe(slot)[0])
            self.assertIn("bg_slot_identity", probe.call_args.args[0][4])
            self.assertEqual(health.call_count, 2)
            self.write(route, "    server 127.0.0.1:18081;\n")
            with self.assertRaises(ValueError):
                self.probe(slot)
            response.returncode = 2
            with self.assertRaises(ValueError):
                self.probe(slot)

    def test_an_open_point_or_changed_non_target_claim_stops_retirement(self):
        old = self.add(1)
        other = self.add(2)
        self.add(3)
        self.add(4)
        with patch.object(points, "guard_context", side_effect=ValueError("recovery point in use")):
            with self.assertRaisesRegex(ValueError, "in use"):
                self.inventory().plan()
        plan = self.inventory().plan()
        publish = points.publish

        def changed(path, value):
            result = publish(path, value)
            if path.name == points.RECEIPT:
                self.write(self.releases / other / ".consumed/gate.sig", b"changed")
            return result

        with patch.object(points, "publish", side_effect=changed), self.assertRaises(ValueError):
            self.apply(plan)
        with self.assertRaisesRegex(ValueError, "unfinished retirement intent"):
            self.inventory().plan()
        self.assertTrue((self.states / old / points.AGE).exists())

    def test_unknown_runtime_and_lock_drift_refuse_first_unlink(self):
        old = self.add(1)
        self.add(2)
        rid = self.add(3)
        slot = self.root / "active-app"
        raw = points.read(slot)
        for altered in (b"\n".join(raw.splitlines()[:2]), raw.replace(b"18080", b"0"),
                        raw.replace(b"-active", b"-candidate"), raw.replace(b"sub2api", b"wrong")):
            self.write(slot, altered)
            with self.assertRaises(ValueError):
                self.inventory().plan()
        self.write(slot, raw)
        with patch.object(points, "active_runtime", side_effect=ValueError("runtime unproven")):
            with self.assertRaisesRegex(ValueError, "runtime unproven"):
                self.inventory().plan()
        plan = self.inventory().plan()
        self.assertEqual(plan["candidates"], [old])
        with patch.object(points, "guard_context", side_effect=[plan["references"]["locks"]] * 2 + [[[1, 12]]]):
            with self.assertRaises(ValueError):
                self.apply(plan)
        self.assertTrue((self.states / old / points.AGE).exists())
        self.assertTrue((self.releases / old / points.RECEIPT).exists())
        self.assertTrue((self.states / rid / points.AGE).exists())

    def test_consumption_predecessor_and_nonadjacent_preimage_are_protected(self):
        first = self.add(1)
        middle = self.add(2)
        previous = self.add(3)
        rid = self.add(4)
        image = "sha256:" + f"{1:064x}"
        self.write(self.states / rid / "pre-image-id", image)
        path = self.local / rid / "gate/production-result.json"
        result = points.document(points.read(path))
        result["history"][0]["evidence"]["pre_switch_image_id"] = image
        self.write(path, result)
        self.review(rid)
        plan = self.inventory().plan()
        self.assertCountEqual(plan["protected"], [first, previous, rid])
        self.assertEqual(plan["candidates"], [middle])
        result["history"][0]["evidence"]["pre_switch_image_id"] = "sha256:" + "a" * 64
        self.write(self.states / rid / "pre-image-id", "sha256:" + "a" * 64)
        self.write(path, result)
        self.review(rid)
        self.assertEqual(self.inventory().plan()["limit"], "reference_unproven")

    def test_recovered_marker_drift_after_intent_stops_before_any_unlink(self):
        a = self.add(1)
        b = self.add(2, recovered=True)
        self.add(3)
        self.add(4)
        plan = self.inventory().plan()
        self.assertEqual(plan["candidates"], [a, b])
        publish = points.publish

        def changed(path, value):
            result = publish(path, value)
            self.write(self.releases / b / ".recovered/marker",
                       f"release_id={b}\nrecovered_at=2023-11-14T23:00:00Z\n")
            return result

        with patch.object(points, "publish", side_effect=changed), self.assertRaises(ValueError):
            self.apply(plan)
        self.assertTrue(all((self.states / rid / points.AGE).exists() for rid in (a, b)))

    def test_late_backup_event_cannot_hide_behind_early_marker(self):
        old = self.add(1)
        self.add(2)
        self.add(3)
        path = self.local / old / "gate/production-result.json"
        result = points.document(points.read(path))
        result["history"][1]["at"] = 1700000400
        result["history"][-1]["at"] = 1700000410
        self.write(path, result)
        self.assertFalse(self.inventory().plan()["candidates"])

    def test_unique_restored_point_and_review_conflicts_in_either_order(self):
        old = self.add(1)
        restored = self.add(2)
        previous = self.add(3)
        rid = self.add(4)
        for name in (old, previous, rid):
            self.no_review(name)
        plan = self.inventory().plan()
        self.assertEqual(plan["keeper"], rid)
        self.assertEqual(plan["candidates"], [old])
        self.assertEqual(set(plan["reviewed"]), {restored})
        root = self.root / ("full-dr-" + restored)
        signed = points.read(root / "full-recovery-evidence.json")
        self.review(restored, altered={"observed_artifact_sha256": "f" * 64})
        bad = points.read(root / "full-recovery-evidence.json")
        second = self.root / "full-dr-z"
        second.mkdir()
        self.write(second / "classification.json", points.read(root / "classification.json"))
        for first, last in ((signed, bad), (bad, signed)):
            self.write(root / "full-recovery-evidence.json", first)
            self.write(second / "full-recovery-evidence.json", last)
            plan = self.inventory().plan()
            self.assertEqual(plan["limit"], "restore_conflict")
            self.assertFalse(plan["candidates"])

    def test_latest_verified_restore_survives_integrity_only_replacement(self):
        first = self.add(1)
        restored = self.add(2)
        previous = self.add(3)
        newest = self.add(4)
        for rid in (previous, newest):
            self.no_review(rid)
        plan = self.inventory().plan()
        self.assertCountEqual(plan["protected"], [restored, previous, newest])
        self.assertEqual(plan["candidates"], [first])
        self.apply(plan)
        self.assertTrue((self.states / restored / points.AGE).is_file())
        self.assertEqual(self.inventory().plan()["candidates"], [])

    def test_audit_inventory_hash_disagrees_with_both_other_hashes(self):
        old = self.add(1)
        self.add(2)
        self.add(3)
        session = self.root / ("full-dr-" + old)
        path = session / "full-recovery-evidence.json"
        envelope = points.document(points.read(path))
        source = envelope["payload"]["source"]
        source["artifact_sha256"] = source["observed_artifact_sha256"] = "a" * 64
        self.write(path, envelope)
        self.assertEqual(self.inventory().plan()["limit"], "restore_conflict")

    def test_custom_run_root_preserves_only_verified_restore_under_workspace(self):
        old = self.add(1)
        previous = self.add(2)
        latest = self.add(3)
        self.no_review(previous)
        self.no_review(latest)
        native = self.root / ".tmp"
        native.mkdir()
        source = self.root / ("full-dr-" + old)
        source.rename(native / source.name)
        plan = self.inventory().plan()
        self.assertEqual(plan["keeper"], latest)
        self.assertEqual(set(plan["reviewed"]), {old})
        self.assertIn(old, plan["protected"])
        self.assertFalse(plan["candidates"])

    def test_custom_run_root_detects_conflicting_workspace_copy(self):
        old = self.add(1)
        self.add(2)
        self.add(3)
        source = self.root / ("full-dr-" + old)
        native = self.root / ".tmp" / source.name
        native.mkdir(parents=True)
        for name in ("classification.json", "full-recovery-evidence.json"):
            self.write(native / name, (source / name).read_bytes())
        with patch.object(runner, "verify_full_recovery_evidence",
                          wraps=runner.verify_full_recovery_evidence) as check:
            self.assertEqual(len(self.inventory().plan()["reviewed"]), 3)
            self.assertEqual(check.call_count, 3)
        path = native / "full-recovery-evidence.json"
        envelope = points.document(path.read_bytes())
        envelope["payload"]["source"]["artifact_sha256"] = "c" * 64
        self.write(path, envelope)
        plan = self.inventory().plan()
        self.assertFalse(plan["candidates"])
        self.assertEqual(plan["limit"], "restore_conflict")

    def test_audit_orphan_native_copy_needs_scope(self):
        old = self.add(1)
        other = self.add(2)
        self.add(3)
        session = self.root / ("full-dr-" + old)
        copy = self.local / other / "full-recovery-evidence.json"
        self.write(copy, points.read(session / copy.name))
        self.no_review(old)
        plan = self.inventory().plan()
        self.assertFalse(plan["candidates"])
        self.assertEqual(plan["limit"], "restore_conflict")

    def test_audit_prior_receipt_reencoded_after_intent(self):
        old = self.add(1)
        second = self.add(2)
        self.add(3)
        self.apply(self.inventory().plan())
        self.add(4)
        plan = self.inventory().plan()
        prior = (self.releases / old / points.RECEIPT).with_suffix(".done")
        publish = points.publish

        def change(path, value):
            result = publish(path, value)
            if path.name == points.RECEIPT:
                self.write(prior, b"{}")
            return result

        with patch.object(points, "publish", side_effect=change), self.assertRaises(ValueError):
            self.apply(plan)
        self.assertTrue((self.states / second / points.AGE).is_file())

    def test_audit_active_ingress_ignores_unrelated_upstream(self):
        self.add(1)
        slot = points.fields(points.read(self.root / "active-app"))
        route = self.root / "route"
        output = points.read(self.root / "active-app") + b"runtime=" + b"d" * 64 + b":2026-01-01T01:01:01Z:running\n"
        response = SimpleNamespace(stdout=output, returncode=0)
        self.write(route, "upstream sub2api_release_backend { server 127.0.0.1:18081; }\n"
                          "upstream unrelated {\n    server 127.0.0.1:18080;\n}\n")
        with patch.object(points, "ROUTE", route), patch.object(points.subprocess, "run", return_value=response):
            with self.assertRaises(ValueError):
                self.probe(slot)

    def test_audit_schema_one_missing_claim(self):
        old = self.add(1, legacy="ready")
        self.add(2)
        self.add(3)
        claim = self.releases / old / ".consumed/CLAIM_SHA256SUMS"
        if claim.exists():
            claim.unlink()
        self.assertFalse(self.inventory().plan()["candidates"])

    def test_audit_recovered_cleanup_after_terminal(self):
        old = self.add(1, recovered=True)
        self.add(2)
        self.add(3)
        self.write(self.releases / old / ".recovered/plaintext-cleaned", "cleaned_at=2023-11-14T23:00:00Z\n")
        self.assertFalse(self.inventory().plan()["candidates"])

    def test_audit_consumption_cleanup_depends_on_signed_writer(self):
        old = self.add(1, legacy="ready")
        self.add(2)
        self.add(3)
        claim = self.releases / old / ".consumed"
        gate = points.document(points.read(claim / "gate.json"))
        assets = gate["manifest"]["release_asset_sha256"]
        key = "deploy/maintenance/release/consume.sh"
        assets[key] = points.CLEAN_BEFORE_CONSUME
        self.sign(old, gate, claim)
        self.assertEqual(self.inventory().plan()["candidates"], [old])
        self.write(claim / "plaintext-cleaned", "cleaned_at=2023-11-14T23:00:00Z\n")
        self.assertFalse(self.inventory().plan()["candidates"])
        assets[key] = "8d96026e3a0f4ff536fb78d799c784931738bb5d18735ea7d4adf86acbb2982e"
        self.sign(old, gate, claim)
        (claim / "candidate.tar.gz").unlink()  # the consumed archive path has no retirement sidecar
        self.assertEqual(self.inventory().plan()["candidates"], [old])
        self.write(claim / "assets/consume.sh", "unbound")
        self.assertFalse(self.inventory().plan()["candidates"])

    def test_audit_legacy_receipt_and_bad_final_digest(self):
        old = self.add(1)
        self.add(2)
        self.add(3)
        self.apply(self.inventory().plan())
        intent_path = self.releases / old / points.RECEIPT
        done_path = intent_path.with_suffix(".done")
        intent = points.document(points.read(intent_path))
        done = points.document(points.read(done_path))
        intent["policy"] = "production-recovery-points/v3"
        self.write(intent_path, points.canonical(intent) + b"\n")
        with self.assertRaises(ValueError):
            self.inventory().plan()
        done["intent_sha256"] = points.digest(points.canonical(intent))
        self.write(done_path, points.canonical(done) + b"\n")
        prior = self.inventory().plan()["prior"]
        self.assertEqual(prior[old][0][0], points.digest(points.read(intent_path)))
        self.assertEqual(prior[old][1][0], points.digest(points.read(done_path)))

    def test_audit_unrelated_restore_return(self):
        values = report("apply")
        values["restore_ids"] = "215-aaaaaaaaaaaa-123456-aaaaaaaa"
        with self.assertRaises(RuntimeError):
            _validate(values, "apply", values["plan_sha256"])

    def test_audit_native_copy_with_and_without_matching_scope(self):
        old = self.add(1)
        carrier = self.add(2)
        latest = self.add(3)
        self.no_review(carrier)
        self.no_review(latest)
        session = self.root / ("full-dr-" + old)
        path = self.local / carrier / "full-recovery-evidence.json"
        self.write(path, points.read(session / path.name))
        with patch.object(runner, "verify_full_recovery_evidence",
                          wraps=runner.verify_full_recovery_evidence) as check:
            plan = self.inventory().plan()
            self.assertEqual(check.call_count, 1)
            self.assertEqual(set(plan["reviewed"]), {old})
            self.assertFalse(plan["candidates"])
        self.no_review(old)
        self.assertEqual(self.inventory().plan()["limit"], "restore_conflict")
        envelope = points.document(points.read(path))
        del envelope["payload"]["source"]["release_id"]
        self.write(path, envelope)
        self.assertEqual(self.inventory().plan()["limit"], "restore_conflict")

    def test_audit_complete_claim_and_retired_recovered_candidate(self):
        rid = self.add(1, recovered=True)
        self.add(2)
        newest = self.add(3)
        claim = self.releases / rid / ".recovered"
        sums = claim / "CLAIM_SHA256SUMS"
        original = points.read(sums)
        for raw in (original + b"broken\n", original + original, original.replace(b"assets/", b"../"),
                    b"\n".join(original.splitlines()[1:]) + b"\n"):
            self.write(sums, raw)
            self.assertFalse(self.inventory().plan()["candidates"])
        self.write(sums, original)
        archive = claim / "candidate.tar.gz"
        sha = points.digest(points.read(archive))
        archive.unlink()
        self.assertFalse(self.inventory().plan()["candidates"])
        receipt = {"schema": 1, "release_id": rid, "candidate_archive_sha256": sha,
                   "claim_sha256": points.digest(original)}
        for field, name in (("gate", "gate.json"), ("gate_signature", "gate.sig"),
                            ("recovery_marker", "marker"), ("plaintext_cleaned", "plaintext-cleaned")):
            receipt[field + "_sha256"] = points.digest(points.read(claim / name))
        retired = claim / "candidate-archive-retired.json"
        self.write(retired, points.canonical(receipt) + b"\n")
        if os.name != "nt":
            retired.chmod(0o400)
        # The consumed writer may finish removing plaintext after consumption.
        self.write(self.releases / newest / ".consumed/plaintext-cleaned", "cleaned_at=2023-11-14T23:00:00Z\n")
        self.assertEqual(self.inventory().plan()["candidates"], [rid])

    def test_audit_prior_pair_changes_plan_even_when_both_bytes_match_each_other(self):
        first = self.add(1)
        self.add(2)
        self.add(3)
        self.apply(self.inventory().plan())
        self.add(4)
        before = self.inventory().plan()
        path = self.releases / first / points.RECEIPT
        done = path.with_suffix(".done")
        intent = points.document(points.read(path))
        intent["cutoff_epoch"] -= 1
        updated = points.document(points.read(done))
        updated["intent_sha256"] = points.digest(points.canonical(intent) + b"\n")
        self.write(path, points.canonical(intent) + b"\n")
        self.write(done, points.canonical(updated) + b"\n")
        after = self.inventory().plan()
        self.assertNotEqual(before["prior"], after["prior"])
        with self.assertRaisesRegex(ValueError, "plan changed"):
            self.apply(before)
        raw = points.read(done)
        done.unlink()
        self.write(done, raw)
        with self.assertRaisesRegex(ValueError, "plan changed"):
            self.apply(after)

    def test_audit_new_intent_requires_original_bytes_before_first_unlink(self):
        old = self.add(1)
        self.add(2)
        self.add(3)
        plan = self.inventory().plan()
        publish = points.publish

        def reencode(path, value):
            original = publish(path, value)
            self.write(path, points.read(path) + b"\n")
            return original

        with patch.object(points, "publish", side_effect=reencode), self.assertRaises(ValueError):
            self.apply(plan)
        self.assertTrue((self.states / old / points.AGE).exists())

    def test_audit_last_done_must_be_rechecked(self):
        old = self.add(1)
        self.add(2)
        newest = self.add(3)
        plan = self.inventory().plan()
        publish = points.publish

        def corrupt(path, value):
            original = publish(path, value)
            if path.suffix == ".done":
                self.write(path, b"{}\n")
            return original

        with patch.object(points, "publish", side_effect=corrupt), self.assertRaises(ValueError):
            self.apply(plan)
        self.assertTrue((self.releases / old / points.RECEIPT).is_file())
        self.assertTrue((self.states / newest / points.AGE).is_file())

    def test_audit_health_binding_and_direct_ingress(self):
        good = b"HTTP/2 200\r\nX-Sub2API-Instance: current\r\nX-Sub2API-Background-Ready: true\r\n\r\n"
        response = SimpleNamespace(returncode=0, stdout=good)
        with patch.object(points.subprocess, "run", return_value=response) as fetch:
            points.check_health("https://fixture.invalid", "current", "--resolve", "fixture.invalid:443:127.0.0.1")
            self.assertIn("--resolve", fetch.call_args.args[0])
            for bad in (good.replace(b"current", b"other"), good.replace(b"true", b"false"),
                        good + b"X-Sub2API-Instance: current\r\n", good.replace(b"200", b"302")):
                response.stdout = bad
                with self.assertRaises(ValueError):
                    points.check_health("http://127.0.0.1:18080", "current")

    def test_audit_plan_output_binds_sets_unknowns_and_after_state(self):
        old = self.add(1)
        previous = self.add(2)
        latest = self.add(3)
        plan = self.inventory().plan()
        for phase in ("dry-run", "apply"):
            result = points.plan_output(plan, phase)
            values = {**report(phase), **result}
            if phase == "apply":
                values["deleted_bytes"] = values["candidate_bytes"]
            _validate(values, phase, result["plan_sha256"])
            self.assertIn(old, result["plan_restore_ids"])
            self.assertEqual(old in result["restore_ids"], phase == "dry-run")
            self.assertEqual(set(result["restore_ids"].split(",")) - {old}, {previous, latest})
            for edit in ({"restore_ids": latest}, {"exception_ids": ""}, {"unknown_count": "2"},
                         {"inventory_sha256": "b" * 64}, {"unlisted_unknown_count": "1"},
                         {"exception_ids": "215-aaaaaaaaaaaa-1-deadbeef"},
                         {"plan_restore_ids": previous}, {"candidate_bytes": "901"}):
                with self.subTest(edit=edit), self.assertRaises(RuntimeError):
                    _validate({**values, **edit}, phase, result["plan_sha256"])
        hidden = {**plan, "points": {**plan["points"], ".unknown": {"valid": False}},
                  "keeper": None, "candidates": [], "limit": "scope_unproven",
                  "protected": sorted([old, previous, latest, ".unknown"])}
        result = points.plan_output(hidden, "dry-run")
        self.assertEqual(result["unlisted_unknown_count"], "1")
        _validate({**report(), **result, "candidate_count_after": "0"}, "dry-run", None)
        for change in ({"unknown_ids": old}, {"exception_ids": old}, {"unlisted_unknown_count": "0"},
                       {"plan_restore_ids": "215-aaaaaaaaaaaa-1-deadbeef", "restore_ids": "215-aaaaaaaaaaaa-1-deadbeef"}):
            values = {**report(), **result, "candidate_count_after": "0", **change}
            values["plan_sha256"] = points.plan_binding(values)
            with self.assertRaises(RuntimeError):
                _validate(values, "dry-run", None)

    def test_wrapper_binds_selected_mode_plan_cutoff_and_uploaded_inputs(self):
        expected_inputs = points.canonical({"endpoint": ["fixture.invalid", "127.0.0.1"], "proofs": {}})
        class LocalOnly:
            deployment_environment = SimpleNamespace(public_domain="fixture.invalid", direct_route={"address": "127.0.0.1"},
                                                    assert_current=lambda: None)
            def create_temp_dir(inner, *args):
                return "/tmp/production-recovery-retention.12345678"

            def upload_file(inner, node, src, dest, mode):
                self.assertTrue(src.is_file())
                self.assertTrue(dest.endswith(src.name))

            def upload(inner, node, data, dest):
                self.assertEqual(data, expected_inputs)
                self.assertTrue(dest.endswith("/receipts.json"))

            def run(inner, node, command, fields, **kwargs):
                if fields == {"cleanup"}:
                    return SimpleNamespace(values={"cleanup": "true"})
                self.assertIn("apply " + report()["plan_sha256"] + " 1000 " + points.digest(expected_inputs), command)
                self.assertIn(points.digest(runner.HELPER.read_bytes()), command)
                self.assertIn(points.digest(runner.PRODUCTION_RECOVERY_RETENTION_CLEANER.read_bytes()), command)
                self.assertEqual(fields, set(report()))
                return SimpleNamespace(values=report("apply"))

        with patch.object(runner, "RUN_ROOT", self.local), patch.object(runner, "RunLock"):
            self.assertEqual(runner.cleanup_production_recovery_points("apply", report()["plan_sha256"], 1000, LocalOnly()),
                             report("apply"))

    def test_unknown_successor_and_missing_order_protect_last_known_copy(self):
        old = self.add(1)
        self.add(2)
        new = self.add(3, recovered=True)
        (self.local / new / "gate/production-result.json").unlink()
        self.assertFalse(self.inventory().plan()["candidates"])
        self.write(self.releases / new / ".recovered/marker", f"release_id={new}\n")
        with self.assertRaisesRegex(ValueError, "unknown terminal order"):
            self.inventory().plan()
        self.assertTrue((self.states / old / points.AGE).exists())

    def test_changed_marker_after_intent_is_rejected(self):
        old = self.add(1)
        self.add(8, stamp=1700000150)
        self.add(2)
        plan = self.inventory().plan()
        publish = points.publish

        def move_marker(path, value):
            result = publish(path, value)
            self.write(self.releases / old / ".consumed/marker", f"release_id={old}\n")
            return result

        with patch.object(points, "publish", side_effect=move_marker), self.assertRaises(ValueError):
            self.apply(plan)
        self.assertTrue((self.states / old / points.AGE).exists())

    def test_symlink_alias_cannot_be_accepted_as_an_older_point(self):
        old = self.add(1)
        self.add(2)
        path = self.states / old / points.AGE
        outside = self.root / "outside"
        outside.write_bytes(path.read_bytes())
        path.unlink()
        try:
            path.symlink_to(outside)
        except OSError:
            self.skipTest("symlink unavailable")
        self.assertFalse(self.inventory().plan()["candidates"])
        self.assertTrue(outside.is_file())

    def test_only_one_and_latest_recovery_keep_active(self):
        active = self.add(1)
        self.assertEqual(self.inventory().plan()["candidates"], [])
        recovered = self.add(2, recovered=True)
        plan = self.inventory().plan()
        self.assertEqual(plan["keeper"], recovered)
        self.assertCountEqual(plan["protected"], [active, recovered])

    def test_previous_protected_when_rollback_unclear_and_explicit_holds_win(self):
        held = self.add(1, legacy=True)
        other = self.add(2)
        previous = self.add(3)
        newest = self.add(4, previous_removed=False)
        (self.releases / held / ".hold").mkdir()
        plan = self.inventory().plan()
        self.assertEqual(plan["candidates"], [other])
        self.assertCountEqual(plan["protected"], [held, previous, newest])
        (self.releases / other / ".reconciliation").mkdir()
        self.assertFalse(self.inventory().plan()["candidates"])
        (self.releases / ".active-release").mkdir()
        with self.assertRaises(ValueError):
            self.inventory().plan()

    def test_bad_new_point_never_displaces_previous(self):
        self.add(1)
        self.add(2)
        new = self.add(3)
        for file in (self.states / new / points.AGE, self.states / new / "backup-result",
                     self.states / new / "backup-result.sha256", self.states / new / "pre-image-id",
                     self.releases / new / ".consumed/gate.sig", self.releases / new / ".prepared"):
            with self.subTest(file=file.name):
                raw = file.read_bytes()
                file.write_bytes(b"bad")
                self.assertFalse(self.inventory().plan()["candidates"])
                file.write_bytes(raw)
        (self.states / new / "backup-result").unlink()
        (self.states / new / "backup-result.sha256").unlink()
        self.assertFalse(self.inventory().plan()["candidates"])

    def test_replacement_review_cannot_survive_changed_signature_or_lost_proof(self):
        old = self.add(1)
        self.add(8, stamp=1700000150)
        newest = self.add(2)
        plan = self.inventory().plan()
        self.assertEqual(plan["candidates"], [old])
        with patch.object(points, "verify_review_signature", side_effect=ValueError("different signature")):
            self.assertFalse(self.inventory().plan()["candidates"])
            with self.assertRaises(ValueError):
                self.apply(plan)
        (self.root / ("full-dr-" + newest) / "full-recovery-evidence.json").unlink()
        with self.assertRaises(ValueError):
            self.apply(plan)
        self.assertTrue((self.states / old / points.AGE).exists())

    def test_recovery_claim_drift_protects_live_and_missing_receipts(self):
        first = self.add(1)
        last = self.add(2)
        plan = self.inventory().plan()
        self.write(self.releases / last / ".hold", "evidence")
        with self.assertRaises(ValueError):
            self.apply(plan)
        self.assertTrue((self.states / first / points.AGE).exists())
        self.assertFalse((self.releases / first / points.RECEIPT).exists())

    def test_blocked_missing_and_conflicting_history_are_never_candidates(self):
        a = self.add(1, legacy=True)
        b = self.add(2, legacy=True, recovered=True)
        c = self.add(3, legacy=True, recovered=True)
        good = self.add(4)
        self.add(5)
        self.add(6)
        for rid in (a, b, c):
            path = self.local / rid / "gate/production-result.json"
            value = points.document(points.read(path))
            if rid == a:
                value["status"] = value["stage"] = value["history"][-1]["stage"] = "blocked_reconciliation"
            elif rid == b:
                value["history"].pop(1)
            else:
                value["history"].pop(1)
                self.write(path.parent.parent / "release-state.json",
                           {"release_id": rid, "status": "blocked_reconciliation"})
            self.write(path, value)
        plan = self.inventory().plan()
        self.assertEqual(plan["candidates"], [good])
        self.apply(plan)
        for rid in (a, b, c):
            self.assertTrue((self.states / rid / points.AGE).exists())

    def test_ambiguous_order_does_not_use_mtime_or_name(self):
        self.add(1)
        self.add(2, stamp=1700000500)
        self.add(3, stamp=1700000500)
        plan = self.inventory().plan()
        self.assertIsNone(plan["keeper"])
        self.assertFalse(plan["candidates"])

    def test_strict_sidecars_hardlinks_and_failure_evidence(self):
        old = self.add(1)
        other = self.add(2)
        failed = self.add(3)
        self.add(4)
        os.link(self.states / old / points.AGE, self.root / "alias")
        sidecar = self.states / other / "recovery-point.age.sha256"
        self.write(sidecar, sidecar.read_bytes() + b"bad\n")
        self.write(self.states / failed / "backup-failure", "failed")
        self.assertEqual(self.inventory().plan()["candidates"], [])

    def test_drift_and_failed_receipt_leave_old_point_intact(self):
        old = self.add(1)
        self.add(8, stamp=1700000150)
        newest = self.add(2)
        plan = self.inventory().plan()
        with patch.object(points, "publish", side_effect=OSError("no space")), self.assertRaises(OSError):
            self.apply(plan)
        with self.assertRaises(ValueError):
            self.inventory().apply(plan, "a" * 64)
        inv = self.inventory()
        inv.cutoff -= 1
        with self.assertRaises(ValueError):
            inv.apply(plan, points.plan_output(plan, "dry-run")["plan_sha256"])
        age = self.states / newest / points.AGE
        age.write_bytes(b"x" * age.stat().st_size)
        with self.assertRaises(ValueError):
            self.apply(plan)
        self.assertTrue((self.states / old / points.AGE).exists())

    def test_failure_after_intent_preserves_old_and_prevents_replay(self):
        old = self.add(1)
        self.add(8, stamp=1700000150)
        newest = self.add(2)
        plan = self.inventory().plan()
        publish = points.publish

        def fail_new(path, value):
            result = publish(path, value)
            self.write(self.states / newest / points.AGE, "drift")
            return result

        with patch.object(points, "publish", side_effect=fail_new), self.assertRaises(ValueError):
            self.apply(plan)
        self.assertTrue((self.states / old / points.AGE).exists())
        self.assertTrue((self.releases / old / points.RECEIPT).exists())
        with self.assertRaises(ValueError):
            self.apply(plan)


if __name__ == "__main__":
    unittest.main()
