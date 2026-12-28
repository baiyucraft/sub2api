from __future__ import annotations

import argparse
import hashlib
import json
import shlex
import sys
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest import mock


DEPLOY_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(DEPLOY_ROOT))

from release.production_cleanup import (
    PRODUCTION_CLEAN_FIELDS,
    RELEASE_ID,
    CleanupIdentity,
    cleanup_production,
    load_cleanup_identity,
    validate_cleanup_details,
    validate_cleanup_evidence,
)
from release.cli import production_cleanup
from release.ssh import SSHRunner


class Result:
    def __init__(self, values: dict[str, str]):
        self.values = values


def cleanup_report(release_id: str = "199-aaaaaaaaaaaa-1-deadbeef") -> dict[str, str]:
    return {
        "cleanup_mode": "dry-run",
        "cleanup_status": "ready",
        "plan_sha256": "d" * 64,
        "release_id": release_id,
        "current_image_id": "sha256:" + "a" * 64,
        "pre_switch_image_id": "sha256:" + "b" * 64,
        "candidate_archive_retention_days": "3",
        "candidate_archive_min_count": "3",
        "candidate_archive_cutoff_epoch": "1000",
        "candidate_archive_count_before": "12",
        "candidate_archive_bytes_before": "1200",
        "candidate_archive_count_after": "12",
        "candidate_archive_candidate_count": "9",
        "candidate_archive_candidate_count_after": "9",
        "candidate_archive_candidate_bytes": "900",
        "candidate_archive_removed": "0",
        "candidate_archive_removed_bytes": "0",
        "capture_count_before": "0",
        "capture_bytes_before": "0",
        "capture_candidate_count": "0",
        "capture_candidate_bytes": "0",
        "capture_removed": "0",
        "capture_removed_bytes": "0",
        "root_free_before_bytes": "100",
        "root_free_after_bytes": "100",
        "root_free_delta_bytes": "0",
        "containerd_free_before_bytes": "100",
        "containerd_free_after_bytes": "100",
        "containerd_free_delta_bytes": "0",
        "migration_evidence_containers": "5",
        "image_candidates": "30",
        "image_candidates_after": "30",
        "image_candidate_logical_bytes": "123",
        "removed_images": "0",
        "build_cache_records_before": "10",
        "build_cache_records_after": "10",
        "build_cache_policy": "all_lru_maxused_2gb_reserved_2gb",
        "build_cache_gc_attempted": "false",
    }


def detailed_cleanup_report():
    explicit = {
        "path": "/opt/sub2api/releases/full-dr-capture.ABCDEF12/sub2api-20261228T010203Z.tar.age",
        "sha256": "e" * 64,
        "bytes": 42,
    }
    values = cleanup_report()
    values.update(
        capture_count_before="2", capture_bytes_before="102", capture_candidate_count="2",
        capture_candidate_bytes="102", candidate_archive_candidate_count="1",
        candidate_archive_candidate_count_after="1", candidate_archive_candidate_bytes="27",
        image_candidates="1", image_candidates_after="1", build_cache_records_before="0",
        build_cache_records_after="0",
    )
    details = {
        "plan_sha256": values["plan_sha256"],
        "captures": [
            {"source": "explicit", "kind": "encrypted",
             "path_sha256": hashlib.sha256(explicit["path"].encode()).hexdigest(),
             "sha256": explicit["sha256"], "bytes": explicit["bytes"]},
            {"source": "discovered", "kind": "app", "path_sha256": "f" * 64, "sha256": "1" * 64, "bytes": 60},
        ],
        "archives": [
            {"release_id": "198-aaaaaaaaaaaa-1-cafebabe", "kind": "consumed",
             "identity_sha256": "2" * 64, "bytes": 27, "consumed_at_epoch": 999},
        ],
        "images": ["sha256:" + "c" * 64],
        "buildx": {"policy": values["build_cache_policy"], "records": 0,
                   "inventory_sha256": hashlib.sha256(b"[]\n").hexdigest(), "prune_if_nonempty": False},
    }
    values["plan_details"] = json.dumps(details)
    return explicit, values, details


class FakeRunner:
    def __init__(self, cleanup_values: dict[str, str]):
        self.cleanup_values = cleanup_values
        self.calls: list[tuple[str, str, set[str], int]] = []
        self.uploads: list[tuple[str, Path, str, int]] = []
        self.payloads: list[bytes] = []

    def create_temp_dir(self, host: str, base: str, prefix: str) -> str:
        self.calls.append((host, f"create:{base}:{prefix}", set(), 0))
        return "/tmp/production-clean.abcdefgh"

    def upload_file(self, host: str, local_path: Path, remote_path: str, mode: int) -> None:
        self.uploads.append((host, local_path, remote_path, mode))

    def upload(self, host: str, data: bytes, remote_path: str) -> None:
        self.payloads.append(data)

    def run(self, host: str, command: str, fields: set[str], timeout: int = 120) -> Result:
        self.calls.append((host, command, fields, timeout))
        if fields == {"cleaner_verified"}:
            return Result({"cleaner_verified": "true"})
        if fields == {"cleanup"}:
            return Result({"cleanup": "true"})
        if fields == PRODUCTION_CLEAN_FIELDS:
            return Result(self.cleanup_values)
        raise AssertionError(f"unexpected fields: {fields}")


class ProductionSpaceCleanTest(unittest.TestCase):
    def setUp(self) -> None:
        settings = mock.patch("release.production_cleanup.vm_lifecycle.load_settings", return_value=None)
        self.vm_settings = settings.start()
        self.addCleanup(settings.stop)

    def write_release(
        self,
        root: Path,
        *,
        profile: str = "199",
        pre_switch: str = "sha256:" + "b" * 64,
        consumed: bool = True,
    ) -> str:
        release_id = f"{profile}-aaaaaaaaaaaa-1-deadbeef"
        gate_dir = root / release_id / "gate"
        gate_dir.mkdir(parents=True)
        (gate_dir / "gate.json").write_text(
            json.dumps(
                {
                    "manifest": {"release_id": release_id},
                    "evidence": {"candidate_image_id": "sha256:" + "a" * 64},
                }
            ),
            encoding="utf-8",
        )
        (gate_dir / "gate.sig").write_bytes(b"signature")
        (gate_dir / "production-result.json").write_text(
            json.dumps(
                {
                    "release_id": release_id,
                    "status": "verified",
                    "stage": "production_verified",
                    "history": [
                        {"stage": "production_preflight_verified", "evidence": {"pre_switch_image_id": pre_switch}},
                        {
                            "stage": "production_verified",
                            "evidence": {"gate_consumed": "true" if consumed else "false"},
                        },
                    ],
                }
            ),
            encoding="utf-8",
        )
        return release_id

    def test_identity_requires_signed_terminal_consumed_evidence(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            release_id = self.write_release(root)
            with mock.patch("release.production_cleanup.run_hidden") as verify:
                identity = load_cleanup_identity(release_id, root)
        verify.assert_called_once()
        self.assertEqual(identity.current_image_id, "sha256:" + "a" * 64)
        self.assertEqual(identity.pre_switch_image_id, "sha256:" + "b" * 64)

    def test_profile_202_identity_is_accepted(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            release_id = self.write_release(root, profile="202")
            with mock.patch("release.production_cleanup.run_hidden"):
                identity = load_cleanup_identity(release_id, root)
        self.assertEqual(identity.release_id, "202-aaaaaaaaaaaa-1-deadbeef")

    def test_profile_206_identity_is_accepted(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            release_id = self.write_release(root, profile="206")
            with mock.patch("release.production_cleanup.run_hidden"):
                identity = load_cleanup_identity(release_id, root)
        self.assertEqual(identity.release_id, "206-aaaaaaaaaaaa-1-deadbeef")

    def test_profile_207_identity_is_accepted(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            release_id = self.write_release(root, profile="207")
            with mock.patch("release.production_cleanup.run_hidden"):
                identity = load_cleanup_identity(release_id, root)
        self.assertEqual(identity.release_id, "207-aaaaaaaaaaaa-1-deadbeef")

    def test_profile_208_identity_is_accepted(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            release_id = self.write_release(root, profile="208")
            with mock.patch("release.production_cleanup.run_hidden"):
                identity = load_cleanup_identity(release_id, root)
        self.assertEqual(identity.release_id, "208-aaaaaaaaaaaa-1-deadbeef")

    def test_profile_209_identity_is_accepted(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            release_id = self.write_release(root, profile="209")
            with mock.patch("release.production_cleanup.run_hidden"):
                identity = load_cleanup_identity(release_id, root)
        self.assertEqual(identity.release_id, "209-aaaaaaaaaaaa-1-deadbeef")

    def test_identity_rejects_unconsumed_release(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            release_id = self.write_release(root, consumed=False)
            with mock.patch("release.production_cleanup.run_hidden"):
                with self.assertRaisesRegex(RuntimeError, "Gate was consumed"):
                    load_cleanup_identity(release_id, root)

    def test_identity_rejects_ambiguous_pre_switch_image(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            release_id = self.write_release(root)
            result_path = root / release_id / "gate" / "production-result.json"
            result = json.loads(result_path.read_text(encoding="utf-8"))
            result["history"].append(
                {
                    "stage": "production_verified",
                    "evidence": {"pre_switch_image_id": "sha256:" + "c" * 64},
                }
            )
            result_path.write_text(json.dumps(result), encoding="utf-8")
            with mock.patch("release.production_cleanup.run_hidden"):
                with self.assertRaisesRegex(RuntimeError, "unambiguous pre-switch"):
                    load_cleanup_identity(release_id, root)

    def test_cleanup_passes_signed_release_identity_to_remote_script(self) -> None:
        identity = CleanupIdentity(
            "199-aaaaaaaaaaaa-1-deadbeef",
            "sha256:" + "a" * 64,
            "sha256:" + "b" * 64,
        )
        runner = FakeRunner(cleanup_report())
        with mock.patch("release.production_cleanup.load_cleanup_identity", return_value=identity), mock.patch(
            "release.production_cleanup.RunLock"
        ):
            values = cleanup_production(identity.release_id, "dry-run", runner=runner)
        cleanup_calls = [call for call in runner.calls if call[2] == PRODUCTION_CLEAN_FIELDS]
        self.assertEqual(len(cleanup_calls), 1)
        self.assertIn(f" dry-run {identity.release_id} {identity.current_image_id} {identity.pre_switch_image_id}", cleanup_calls[0][1])
        self.assertEqual(shlex.split(cleanup_calls[0][1])[-1], "-")
        self.assertEqual(cleanup_calls[0][3], 1200)
        self.assertEqual(values["image_candidates"], "30")
        self.assertEqual(len(runner.uploads), 2)
        self.assertEqual(runner.payloads, [b""])

    def test_cleanup_protects_retained_recovery_owner_under_shared_lock(self) -> None:
        values = cleanup_report()
        identity = CleanupIdentity(values["release_id"], values["current_image_id"], values["pre_switch_image_id"])
        retained_release = "199-bbbbbbbbbbbb-2-feedface"
        shared = Path("shared")
        settings = self.vm_settings.return_value = object()
        locked = False

        @contextmanager
        def shared_lock(current_settings, current_shared):
            nonlocal locked
            self.assertIs(current_settings, settings)
            self.assertEqual(current_shared, shared)
            locked = True
            try:
                yield
            finally:
                locked = False

        def snapshot(path):
            self.assertTrue(locked)
            self.assertEqual(path, shared / "owner.json")
            return {"lease_status": "retained", "release_id": retained_release}, b"fixture"

        class LockedRunner(FakeRunner):
            def run(self, *args, **kwargs):
                if not locked:
                    raise AssertionError("production operation escaped the shared VM lock")
                return super().run(*args, **kwargs)

        runner = LockedRunner(values)
        with (
            mock.patch("release.production_cleanup.load_cleanup_identity", return_value=identity),
            mock.patch("release.production_cleanup.RunLock"),
            mock.patch("release.production_cleanup.vm_lifecycle._shared_dir", return_value=shared),
            mock.patch("release.production_cleanup.vm_lifecycle.shared_lock", side_effect=shared_lock),
            mock.patch("release.production_cleanup.vm_lifecycle._state_snapshot", side_effect=snapshot),
        ):
            cleanup_production(identity.release_id, "dry-run", runner=runner)
        self.assertFalse(locked)
        command = next(command for _, command, fields, _ in runner.calls if fields == PRODUCTION_CLEAN_FIELDS)
        self.assertEqual(shlex.split(command)[-1], retained_release)

    def test_cleanup_includes_discovered_captures_without_a_session(self) -> None:
        values = cleanup_report()
        identity = CleanupIdentity(values["release_id"], values["current_image_id"], values["pre_switch_image_id"])
        values.update(capture_count_before="2", capture_bytes_before="102",
                      capture_candidate_count="1", capture_candidate_bytes="42")
        runner = FakeRunner(values)
        with (
            mock.patch("release.production_cleanup.load_cleanup_identity", return_value=identity),
            mock.patch("release.production_cleanup.RunLock"),
        ):
            result = cleanup_production(identity.release_id, "dry-run", runner=runner)
        self.assertEqual(result["capture_candidate_count"], "1")
        self.assertEqual(result["capture_count_before"], "2")

    def test_cleanup_rejects_remote_identity_mismatch(self) -> None:
        identity = CleanupIdentity(
            "199-aaaaaaaaaaaa-1-deadbeef",
            "sha256:" + "a" * 64,
            "sha256:" + "b" * 64,
        )
        runner = FakeRunner(cleanup_report("199-bbbbbbbbbbbb-2-feedface"))
        with mock.patch("release.production_cleanup.load_cleanup_identity", return_value=identity), mock.patch(
            "release.production_cleanup.RunLock"
        ):
            with self.assertRaisesRegex(RuntimeError, "different protected identity"):
                cleanup_production(identity.release_id, "dry-run", runner=runner)

    def test_capture_session_is_included_in_standard_plan(self) -> None:
        values = cleanup_report()
        identity = CleanupIdentity(values["release_id"], values["current_image_id"], values["pre_switch_image_id"])
        row = {"path": "/opt/sub2api/releases/full-dr-capture.ABCDEF12/source-transfer-current/app.tar",
               "sha256": "a" * 64, "bytes": 42}
        values.update(capture_count_before="1", capture_bytes_before="42",
                      capture_candidate_count="1", capture_candidate_bytes="42")
        runner = FakeRunner(values)
        session = Path("completed-drill")
        with (
            mock.patch("release.production_cleanup.load_cleanup_identity", return_value=identity),
            mock.patch("release.production_cleanup.RunLock"),
            mock.patch("release.production_cleanup.load_capture_candidates", return_value=[row]) as load,
        ):
            cleanup_production(identity.release_id, "dry-run", runner=runner, capture_sessions=[session])
        load.assert_called_once_with([session])
        self.assertEqual(json.loads(runner.payloads[0]), row)
        self.assertEqual(len(runner.uploads), 2)
        command = next(command for _, command, fields, _ in runner.calls if fields == PRODUCTION_CLEAN_FIELDS)
        self.assertTrue(shlex.split(command)[-2].endswith("/capture-input.jsonl"))

    def test_details_are_allowlisted_and_validated_before_the_cli_prints_them(self) -> None:
        explicit, values, details = detailed_cleanup_report()
        identity = CleanupIdentity(values["release_id"], values["current_image_id"], values["pre_switch_image_id"])
        runner = SSHRunner.__new__(SSHRunner)
        runner._emit = mock.Mock()
        runner.create_temp_dir = mock.Mock(return_value="/tmp/production-clean.abcdefgh")
        runner.upload_file = mock.Mock()
        runner.upload = mock.Mock()
        commands = []

        def transport(host, command, data, timeout):
            self.assertEqual(host, "racknerd")
            commands.append(shlex.split(command)[-1])
            if "cleaner_verified" in command:
                return b"cleaner_verified=true\n", b"", 0
            if command.startswith("bash -lc 'rm -rf"):
                return b"cleanup=true\n", b"", 0
            self.assertEqual(timeout, 1200)
            return "".join(f"{key}={value}\n" for key, value in values.items()).encode(), b"", 0

        runner._run_command = transport
        args = argparse.Namespace(release_id=identity.release_id, mode="dry-run", plan_sha256=None,
                                  capture_session=[Path("completed-drill")], details=True)
        with (
            mock.patch("release.production_cleanup.SSHRunner", return_value=runner),
            mock.patch("release.production_cleanup.load_cleanup_identity", return_value=identity),
            mock.patch("release.production_cleanup.load_capture_candidates", return_value=[explicit]),
            mock.patch("release.production_cleanup.RunLock"),
            mock.patch("builtins.print") as output,
        ):
            production_cleanup(args)
            output.assert_called_once()
            fields = dict(field.split("=", 1) for field in output.call_args.args[0].split())
            self.assertEqual(json.loads(fields.pop("plan_details")), details)
            self.assertEqual(fields, {key: values[key] for key in PRODUCTION_CLEAN_FIELDS})
            self.assertNotIn(explicit["path"], output.call_args.args[0])
            self.assertTrue(commands[1].endswith(" --details"))

            output.reset_mock()
            args.details = False
            with self.assertRaisesRegex(RuntimeError, "undeclared field: plan_details"):
                production_cleanup(args)
            output.assert_not_called()
            self.assertFalse(commands[4].endswith(" --details"))

            values.pop("plan_details")
            args.details = True
            with self.assertRaisesRegex(RuntimeError, "omitted required fields.*plan_details"):
                production_cleanup(args)
            output.assert_not_called()

    def test_plan_details_reject_unbound_capture_fields_and_protected_images(self) -> None:
        for field, altered in (
            ("sha256", "9" * 64), ("bytes", 43), ("kind", "redis"), ("source", "discovered"),
            ("discovered_kind", "encrypted"), ("image", "current_image_id"), ("image", "pre_switch_image_id"),
        ):
            with self.subTest(field=field, altered=altered):
                explicit, values, details = detailed_cleanup_report()
                if field == "image":
                    details["images"] = [values[altered]]
                elif field == "discovered_kind":
                    details["captures"][1]["kind"] = altered
                else:
                    details["captures"][0][field] = altered
                    if field == "bytes":
                        details["captures"][1]["bytes"] -= 1
                values["plan_details"] = json.dumps(details)
                with self.assertRaisesRegex(RuntimeError, "unsafe plan details"):
                    validate_cleanup_details(values, [explicit], "-")

    def test_plan_details_reject_duplicate_json_keys_at_every_level(self) -> None:
        explicit, values, _ = detailed_cleanup_report()
        original = values["plan_details"]
        for field, duplicate in (
            ('"captures":', '"captures": [], "captures":'),
            ('"source":', '"source": "discovered", "source":'),
            ('"records":', '"records": 0, "records":'),
        ):
            with self.subTest(field=field):
                values["plan_details"] = original.replace(field, duplicate, 1)
                with self.assertRaisesRegex(RuntimeError, "invalid plan details"):
                    validate_cleanup_details(values, [explicit], "-")

    def test_capture_dry_run_rejects_report_of_deletion(self) -> None:
        values = cleanup_report()
        identity = CleanupIdentity(values["release_id"], values["current_image_id"], values["pre_switch_image_id"])
        values.update(capture_count_before="1", capture_bytes_before="42",
                      capture_candidate_count="1", capture_candidate_bytes="42",
                      capture_removed="1", capture_removed_bytes="42")
        with self.assertRaisesRegex(RuntimeError, "inconsistent capture results"):
            validate_cleanup_evidence(values, identity, "dry-run", None)

    def test_cleanup_evidence_rejects_inconsistent_filesystem_delta(self) -> None:
        identity = CleanupIdentity(
            "199-aaaaaaaaaaaa-1-deadbeef",
            "sha256:" + "a" * 64,
            "sha256:" + "b" * 64,
        )
        values = cleanup_report()
        values["root_free_after_bytes"] = "101"
        with self.assertRaisesRegex(RuntimeError, "root filesystem delta"):
            validate_cleanup_evidence(values, identity, "dry-run", None)

    def test_cleanup_evidence_rejects_invalid_candidate_archive_policy(self) -> None:
        identity = CleanupIdentity(
            "199-aaaaaaaaaaaa-1-deadbeef",
            "sha256:" + "a" * 64,
            "sha256:" + "b" * 64,
        )
        values = cleanup_report()
        values["candidate_archive_retention_days"] = "30"
        with self.assertRaisesRegex(RuntimeError, "retention policy"):
            validate_cleanup_evidence(values, identity, "dry-run", None)

    def test_cleanup_evidence_requires_candidate_archive_byte_convergence(self) -> None:
        identity = CleanupIdentity(
            "199-aaaaaaaaaaaa-1-deadbeef",
            "sha256:" + "a" * 64,
            "sha256:" + "b" * 64,
        )
        values = cleanup_report()
        values.update(
            {
                "cleanup_mode": "apply",
                "cleanup_status": "completed",
                "candidate_archive_count_after": "3",
                "candidate_archive_candidate_count_after": "0",
                "candidate_archive_removed": "9",
                "candidate_archive_removed_bytes": "899",
            }
        )
        with self.assertRaisesRegex(RuntimeError, "candidate archive bytes"):
            validate_cleanup_evidence(values, identity, "apply", values["plan_sha256"])

    def test_cleanup_evidence_requires_every_planned_image_and_accepts_new_candidates(self) -> None:
        identity = CleanupIdentity(
            "199-aaaaaaaaaaaa-1-deadbeef",
            "sha256:" + "a" * 64,
            "sha256:" + "b" * 64,
        )
        values = cleanup_report()
        values.update(
            {
                "cleanup_mode": "apply",
                "cleanup_status": "completed",
                "candidate_archive_count_after": "3",
                "candidate_archive_candidate_count_after": "0",
                "candidate_archive_removed": "9",
                "candidate_archive_removed_bytes": "900",
                "removed_images": "29",
                "image_candidates_after": "1",
                "build_cache_gc_attempted": "true",
            }
        )
        with self.assertRaisesRegex(RuntimeError, "every planned image"):
            validate_cleanup_evidence(values, identity, "apply", values["plan_sha256"])
        values["removed_images"] = "30"
        validate_cleanup_evidence(values, identity, "apply", values["plan_sha256"])
        values.update(build_cache_records_after="0", build_cache_gc_attempted="false")
        validate_cleanup_evidence(values, identity, "apply", values["plan_sha256"])

    def test_apply_requires_exact_dry_run_plan(self) -> None:
        with self.assertRaisesRegex(ValueError, "exact dry-run plan"):
            cleanup_production("199-aaaaaaaaaaaa-1-deadbeef", "apply")

    def test_shell_has_narrow_destructive_allowlist(self) -> None:
        script = (DEPLOY_ROOT / "release" / "production-space-clean.sh").read_text(encoding="utf-8")
        prepare = (DEPLOY_ROOT / "maintenance" / "release" / "prepare.sh").read_text(encoding="utf-8")
        self.assertIn('openssl pkeyutl -verify', script)
        self.assertIn('.manifest.profile_contract_sha256', script)
        self.assertIn('verify_configured_cleanup_gate "$release_id" "$consumed_dir" || return 1', script)
        self.assertIn('verify_configured_cleanup_gate "$candidate_release" "$directory/.consumed" || return 1', script)
        self.assertIsNotNone(RELEASE_ID.fullmatch("259-aaaaaaaaaaaa-1-deadbeef"))
        self.assertIsNotNone(RELEASE_ID.fullmatch("260-aaaaaaaaaaaa-1-deadbeef"))
        self.assertIsNotNone(RELEASE_ID.fullmatch("258-aaaaaaaaaaaa-1-deadbeef"))
        self.assertIsNotNone(RELEASE_ID.fullmatch("261-aaaaaaaaaaaa-1-deadbeef"))
        self.assertIsNotNone(RELEASE_ID.fullmatch("268-aaaaaaaaaaaa-1-deadbeef"))
        self.assertIsNotNone(RELEASE_ID.fullmatch("270-aaaaaaaaaaaa-1-deadbeef"))
        self.assertIsNotNone(RELEASE_ID.fullmatch("276-aaaaaaaaaaaa-1-deadbeef"))
        self.assertIsNotNone(RELEASE_ID.fullmatch("281-aaaaaaaaaaaa-1-deadbeef"))
        self.assertIsNotNone(RELEASE_ID.fullmatch("283-aaaaaaaaaaaa-1-deadbeef"))
        self.assertIsNotNone(RELEASE_ID.fullmatch("287-aaaaaaaaaaaa-1-deadbeef"))
        self.assertIsNone(RELEASE_ID.fullmatch("0287-aaaaaaaaaaaa-1-deadbeef"))
        with self.assertRaisesRegex(ValueError, "unknown release profile"):
            load_cleanup_identity("999999999-aaaaaaaaaaaa-1-deadbeef")
        self.assertIn("/opt/sub2api/releases/.active-release", script)
        self.assertIn("assert_release_identity", script)
        self.assertIn("assert_release_marker", script)
        self.assertIn('grep -Fxq "candidate_image_id=$expected_current_image" "$consumed_dir/marker"', script)
        self.assertIn('required_value=$(tr -d \'\\r\\n\' < "$release_state_dir/pre-image-id")\n  [[ $required_value == "$pre_switch_image" ]]', script)
        self.assertIn("write_container_images", script)
        self.assertIn("write_protected_images", script)
        self.assertIn("--filter dangling=true", script)
        self.assertIn("docker image ls --no-trunc --filter dangling=true", script)
        self.assertIn('docker image rm --no-prune "$image_id"', script)
        self.assertIn("pre-image-id", script)
        self.assertIn('[[ ! -L $release_state ]]', script)
        self.assertIn('[[ -f $path && ! -L $path ]]', script)
        self.assertNotIn('-name pre-image-id -type f', script)
        self.assertIn('docker image rm --no-prune "${tags[@]}"', script)
        self.assertIn("migration_evidence_containers", script)
        self.assertIn("image_candidate_logical_bytes", script)
        self.assertIn("expected_plan_sha256", script)
        self.assertIn("plan_sha256", script)
        self.assertIn("candidate_archive_retention_days=3", script)
        self.assertIn("candidate_archive_min_count=3", script)
        self.assertIn("candidate_archive_cutoff_epoch", script)
        self.assertIn("candidate_archive_candidates", script)
        self.assertIn("candidate_archive_removed_bytes", script)
        self.assertIn('find "$release_root" -xdev -mindepth 2 -maxdepth 3 -type f -name candidate.tar.gz', script)
        self.assertIn('"$candidate_release/.consumed/candidate.tar.gz")', script)
        self.assertIn('"$candidate_release/.recovered/candidate.tar.gz")', script)
        self.assertIn(".recovered", script)
        self.assertIn(".reconciliation", script)
        self.assertIn("rm -f -- \"$path\"", script)
        self.assertNotIn("image_reclaimable_bytes", script)
        self.assertIn("root_free_delta_bytes", script)
        self.assertIn("containerd_free_delta_bytes", script)
        self.assertIn("/run/lock/sub2api-production-release.lock", script)
        self.assertIn("/run/lock/sub2api-production-release.lock", prepare)
        self.assertIn("/run/lock/sub2api-backup-global.lock", script)
        self.assertIn("sub2api-backup.service", script)
        self.assertIn("backup_service_state=$(systemctl is-active sub2api-backup.service 2>/dev/null) || backup_service_status=$?", script)
        self.assertIn("$backup_service_status == 3", script)
        self.assertIn("$backup_service_state == inactive || $backup_service_state == failed", script)
        self.assertNotIn("systemctl is-active sub2api-backup.service 2>/dev/null || true) == inactive", script)
        self.assertIn("/opt/sub2api/active-app", script)
        self.assertIn('active_container=$(sed -n \'s/^container=//p\'', script)
        self.assertIn('"http://127.0.0.1:$active_port/health"', script)
        self.assertNotIn("docker inspect -f '{{.Image}}' sub2api", script)
        self.assertIn("^sub2api:[A-Za-z0-9_.-]+-[0-9a-f]{40}$", script)
        self.assertNotIn("docker rm", script)
        self.assertNotIn("docker image prune", script)
        self.assertNotIn("docker system prune", script)
        self.assertNotIn("docker volume", script)
        self.assertNotIn("rm -rf /var/lib/containerd", script)
        self.assertIn("docker buildx prune --all --force", script)
        self.assertIn('--max-used-space "$build_cache_max_used_space"', script)
        self.assertIn('--reserved-space "$build_cache_reserved_space"', script)


if __name__ == "__main__":
    unittest.main()
