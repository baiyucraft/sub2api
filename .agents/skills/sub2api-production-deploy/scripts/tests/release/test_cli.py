from __future__ import annotations

import argparse
import json
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import timedelta
from pathlib import Path
from unittest import mock


DEPLOY_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(DEPLOY_ROOT))

from release import cli


class DeployCommandTest(unittest.TestCase):
    def setUp(self) -> None:
        run_directory = tempfile.TemporaryDirectory(prefix="sub2api-cli-test-")
        self.addCleanup(run_directory.cleanup)
        run_root = mock.patch.object(cli, "RUN_ROOT", Path(run_directory.name))
        run_root.start()
        self.addCleanup(run_root.stop)
        maintenance = mock.patch.object(cli, "ensure_backup_capacity")
        self.maintenance = maintenance.start()
        self.addCleanup(maintenance.stop)
        patch = mock.patch("release.vm_lifecycle.load_settings", return_value=None)
        patch.start()
        self.addCleanup(patch.stop)
        dependencies = mock.patch.object(cli, "_check_build_dependencies", side_effect=lambda runner, manifest, *args: manifest)
        dependencies.start()
        self.addCleanup(dependencies.stop)
        binding = mock.patch.object(cli, "_bind_preflight_snapshot", side_effect=lambda manifest, snapshot, *args: (manifest, snapshot))
        binding.start()
        self.addCleanup(binding.stop)

    def test_backup_capacity_failure_stops_before_remote_doctor_and_gate(self) -> None:
        args = argparse.Namespace(profile="182", commit="a" * 40, deployment_mode="blue-green")
        self.maintenance.side_effect = RuntimeError("backup capacity fixture")
        with mock.patch.object(cli, "ReleaseDoctor") as doctor, mock.patch.object(cli, "install_vm_validator"), \
                mock.patch.object(cli, "bootstrap_production") as bootstrap, mock.patch.object(cli, "create_vm_gate") as gate:
            with self.assertRaisesRegex(RuntimeError, "backup capacity fixture"):
                cli.deploy(args)
        self.assertEqual(doctor.return_value.run.call_args_list, [mock.call(("local",))])
        self.maintenance.assert_called_once()
        bootstrap.assert_not_called()
        gate.assert_not_called()

    def test_direct_gate_consumption_rejects_blocked_signed_classification_before_state_write(self) -> None:
        for reason in ("production_commit_unproven", "recovery_change_requires_review"):
            document = {"manifest": {"recovery_gate": {"reason_codes": [reason]}}}
            with self.subTest(reason=reason), mock.patch.object(cli, "verify_gate", return_value=document), mock.patch.object(
                cli.RunState, "create"
            ) as create:
                with self.assertRaises(RuntimeError):
                    cli.release(argparse.Namespace(profile="259", gate="gate"))
                create.assert_not_called()

    def test_missing_production_identity_cannot_bypass_full_classification(self) -> None:
        report = {
            "schema": 1, "mode": "specialized", "base_commit": None, "target_commit": "a" * 40,
            "reason_codes": ["production_commit_unproven"],
            "changed_paths_sha256": "c" * 64, "estimated_extra_seconds": 600,
        }
        for mode in ("auto", "full"):
            with self.subTest(mode=mode), mock.patch.object(cli, "classify_recovery_gate", return_value=report):
                with self.assertRaisesRegex(RuntimeError, "production commit is unproven"):
                    cli._recovery_gate_report("a" * 40, {"schema_migrations": []}, [], mode)

    def test_automatic_full_requires_independent_review_even_when_explicit_full_requested(self) -> None:
        report = {
            "schema": 1, "mode": "full", "base_commit": "b" * 40, "target_commit": "a" * 40,
            "reason_codes": ["recovery_change_requires_review"],
            "changed_paths_sha256": "c" * 64, "estimated_extra_seconds": 2400,
        }
        for mode in ("auto", "full"):
            with self.subTest(mode=mode), mock.patch.object(cli, "classify_recovery_gate", return_value=report):
                with self.assertRaisesRegex(RuntimeError, "independent full DR drill"):
                    cli._recovery_gate_report("a" * 40, {"schema_migrations": []}, [], mode)

    def test_manual_full_vm_gate_preserves_ordinary_change_identity(self) -> None:
        report = {
            "schema": 1, "mode": "fast", "base_commit": "b" * 40, "target_commit": "a" * 40,
            "reason_codes": ["ordinary_change"],
            "changed_paths_sha256": "c" * 64, "estimated_extra_seconds": 0,
        }
        with mock.patch.object(cli, "classify_recovery_gate", return_value=report):
            result = cli._recovery_gate_report("a" * 40, {"schema_migrations": []}, [], "full")
        self.assertEqual(result["mode"], "full")
        self.assertIn("manual_full_drill", result["reason_codes"])

    def test_recovery_gate_report_keeps_ordinary_change_fast(self) -> None:
        fast = {
            "schema": 1,
            "mode": "fast",
            "base_commit": "b" * 40,
            "target_commit": "a" * 40,
            "reason_codes": ["ordinary_change"],
            "changed_paths_sha256": "c" * 64,
            "estimated_extra_seconds": 0,
        }
        with mock.patch.object(cli, "classify_recovery_gate", return_value=fast):
            report = cli._recovery_gate_report(
                "a" * 40,
                {"production_current_commit_sha": "b" * 40, "schema_migrations": []},
                [],
            )
        self.assertEqual(report, fast)

    def test_recovery_gate_report_escalates_pending_migrations(self) -> None:
        fast = {
            "schema": 1,
            "mode": "fast",
            "base_commit": "b" * 40,
            "target_commit": "a" * 40,
            "reason_codes": ["ordinary_change"],
            "changed_paths_sha256": "c" * 64,
            "estimated_extra_seconds": 0,
        }
        catalog = [{"filename": "001.sql", "checksum": "d" * 64, "non_transactional": False}]
        with mock.patch.object(cli, "classify_recovery_gate", return_value=fast):
            report = cli._recovery_gate_report(
                "a" * 40,
                {"production_current_commit_sha": "b" * 40, "schema_migrations": []},
                catalog,
            )
        self.assertEqual(report["mode"], "specialized")
        self.assertIn("pending_migrations", report["reason_codes"])

    def test_verify_recovery_result_command_exposes_help(self) -> None:
        result = subprocess.run(
            [sys.executable, str(DEPLOY_ROOT / "release.py"), "verify-recovery-result", "--help"],
            cwd=DEPLOY_ROOT,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("release_id", result.stdout)

    @mock.patch.dict("os.environ")
    def test_verify_recovery_result_command_dispatches_to_supervisor(self) -> None:
        from release import supervisor

        with mock.patch.object(sys, "argv", ["release.py", "verify-recovery-result", "release-123"]), mock.patch.object(
            supervisor, "verify_recovery_result"
        ) as verify, mock.patch.object(cli, 'pin_deployment_environment') as pin:
            cli.main()

        pin.assert_called_once_with(cli.SSH_CONFIG)
        verify.assert_called_once()
        self.assertEqual(verify.call_args.args[0].release_id, "release-123")

    @mock.patch.dict("os.environ")
    def test_consumed_finalization_preserve_is_explicit_and_default_stays_shutdown(self) -> None:
        from release import finalization

        for flags, preserve in (([], False), (["--preserve-running-vm"], True)):
            with self.subTest(flags=flags), mock.patch.object(sys, "argv", ["release.py", "finalize-consumed", "release-123", *flags]), mock.patch.object(finalization, "finalize_consumed") as finalize, mock.patch.object(cli, 'pin_deployment_environment') as pin:
                cli.main()
            pin.assert_called_once_with(cli.SSH_CONFIG)
            finalize.assert_called_once()
            self.assertEqual(finalize.call_args.args[0].release_id, "release-123")
            self.assertIs(finalize.call_args.args[0].preserve_running_vm, preserve)

    def test_large_pre_gate_asset_uses_local_staging_and_checksum(self) -> None:
        payload = b"recovery-payload"
        expected = __import__("hashlib").sha256(payload).hexdigest()
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "releases"
            root.mkdir()
            calls = []

            class Runner:
                def download_file(self, source_name, source_path, local_path):
                    calls.append(("download", source_name, source_path))
                    Path(local_path).write_bytes(payload)

                def upload_file(self, target_name, local_path, target_path, mode):
                    calls.append(("upload", target_name, target_path, mode, Path(local_path).read_bytes()))

            with mock.patch.object(cli, "sha256_file", side_effect=lambda path: __import__("hashlib").sha256(Path(path).read_bytes()).hexdigest()):
                cli._copy_remote_file_via_local(
                    Runner(),
                    source_name="racknerd",
                    source_path="/tmp/pre-gate/production-recovery.tar",
                    target_name="local_vm",
                    target_path="/tmp/pre-gate/production-recovery.tar",
                    expected_sha256=expected,
                    staging_root=root,
                    label="production-recovery",
                )

            self.assertEqual(calls[0][0], "download")
            self.assertEqual(calls[1][0], "upload")
            self.assertEqual(calls[1][3], 0o400)
            self.assertEqual(calls[1][4], payload)
            self.assertFalse(root.exists())

    def test_progress_output_failure_is_non_fatal(self) -> None:
        with mock.patch("builtins.print", side_effect=BrokenPipeError):
            cli.emit_progress("stage=doctor")

    def test_since_parser_accepts_release_log_durations(self) -> None:
        self.assertEqual(cli._parse_since("30m"), timedelta(minutes=30))
        self.assertEqual(cli._parse_since("7d"), timedelta(days=7))
        with self.assertRaises(argparse.ArgumentTypeError):
            cli._parse_since("yesterday")

    def test_retention_unreadable_metadata_is_fail_closed(self) -> None:
        unreadable = mock.Mock()
        unreadable.is_symlink.side_effect = PermissionError("denied")
        self.assertEqual(cli._retention_read_json(unreadable), {})

    def test_retention_dry_run_persists_plan_and_apply_requires_checksum(self) -> None:
        identifier = "235-aaaaaaaaaaaa-1-deadbeef"
        current_identifier = "235-bbbbbbbbbbbb-2-cafebabe"
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "releases"
            logs = root / identifier / "logs"
            logs.mkdir(parents=True)
            (root / identifier / "manifest.json").write_text(
                json.dumps({"release_id": identifier, "created_at": int(time.time()) - 120 * 86400}),
                encoding="utf-8",
            )
            (root / identifier / "runner.json").write_text(json.dumps({"status": "verified"}), encoding="utf-8")
            (logs / "events.jsonl").write_text("{}\n", encoding="utf-8")
            current_dir = root / current_identifier
            current_dir.mkdir(parents=True)
            (current_dir / "manifest.json").write_text(
                json.dumps({"release_id": current_identifier, "created_at": int(time.time()) - 86400}),
                encoding="utf-8",
            )
            (current_dir / "runner.json").write_text(json.dumps({"status": "verified"}), encoding="utf-8")
            args = argparse.Namespace(mode="dry-run", plan_sha256=None, success_retention_days=90, keep_recent=0)
            with mock.patch.object(cli, "RUN_ROOT", root), mock.patch("builtins.print") as output:
                cli.retention(args)
            document = json.loads(output.call_args.args[0])
            self.assertEqual(document["delete"][0]["release_id"], identifier)
            self.assertRegex(document["plan_sha256"], r"^[0-9a-f]{64}$")
            with mock.patch.object(cli, "RUN_ROOT", root), self.assertRaisesRegex(RuntimeError, "requires --plan-sha256"):
                cli.retention(argparse.Namespace(mode="apply", plan_sha256=None, success_retention_days=90, keep_recent=0))
            with mock.patch.object(cli, "RUN_ROOT", root), mock.patch("builtins.print") as applied:
                cli.retention(argparse.Namespace(mode="apply", plan_sha256=document["plan_sha256"], success_retention_days=90, keep_recent=0))
            self.assertFalse(logs.exists())
            result = json.loads(applied.call_args.args[0])
            self.assertEqual(result["retention_status"], "completed")

    def test_retention_apply_rejects_plan_drift(self) -> None:
        identifier = "235-aaaaaaaaaaaa-1-deadbeef"
        current_identifier = "235-bbbbbbbbbbbb-2-cafebabe"
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "releases"
            logs = root / identifier / "logs"
            logs.mkdir(parents=True)
            (root / identifier / "manifest.json").write_text(
                json.dumps({"release_id": identifier, "created_at": int(time.time()) - 120 * 86400}),
                encoding="utf-8",
            )
            runner = root / identifier / "runner.json"
            runner.write_text(json.dumps({"status": "verified"}), encoding="utf-8")
            (logs / "events.jsonl").write_text("{}\n", encoding="utf-8")
            current_dir = root / current_identifier
            current_dir.mkdir(parents=True)
            (current_dir / "manifest.json").write_text(
                json.dumps({"release_id": current_identifier, "created_at": int(time.time()) - 86400}),
                encoding="utf-8",
            )
            (current_dir / "runner.json").write_text(json.dumps({"status": "verified"}), encoding="utf-8")
            with mock.patch.object(cli, "RUN_ROOT", root), mock.patch("builtins.print") as output:
                cli.retention(argparse.Namespace(mode="dry-run", plan_sha256=None, success_retention_days=90, keep_recent=0))
            checksum = json.loads(output.call_args.args[0])["plan_sha256"]
            runner.write_text(json.dumps({"status": "running"}), encoding="utf-8")
            with mock.patch.object(cli, "RUN_ROOT", root), self.assertRaisesRegex(RuntimeError, "drift"):
                cli.retention(argparse.Namespace(mode="apply", plan_sha256=checksum, success_retention_days=90, keep_recent=0))
            self.assertTrue(logs.exists())

    def test_vm_failure_never_calls_production_release(self) -> None:
        args = argparse.Namespace(profile="182", commit="a" * 40, deployment_mode="blue-green")
        with mock.patch.object(cli, "ReleaseDoctor") as doctor, mock.patch.object(cli, "install_vm_validator") as install_unit, mock.patch.object(cli, "bootstrap_production"), mock.patch.object(cli, "create_vm_gate", side_effect=RuntimeError("vm failed")), mock.patch.object(cli, "release") as production:
            with self.assertRaisesRegex(RuntimeError, "vm failed"):
                cli.deploy(args)
        production.assert_not_called()
        self.assertEqual(doctor.return_value.run.call_args_list[0].args[0], ("local",))
        self.assertEqual(doctor.return_value.run.call_args_list[1].args[0], ("vm", "dmit", "backup"))
        self.assertEqual(doctor.return_value.run.call_args_list[2].args[0], ("racknerd",))
        self.assertFalse(doctor.return_value.run.call_args_list[2].kwargs["require_ingress_policy"])
        install_unit.assert_called_once_with(doctor.return_value._ssh.return_value)

    def test_failed_identity_preflight_prevents_stopped_recovery_vm_start(self) -> None:
        args = argparse.Namespace(profile="242", commit="a" * 40, deployment_mode="downtime",
                                  recovery_release_id="293-0123456789ab-1700000000-01234567",
                                  boot_stopped_recovery_vm=True)
        with (
            mock.patch.object(cli, "get_profile", return_value={"gate_schema": 2}),
            mock.patch.object(cli, "create_manifest", return_value={"release_id": "fixture", "schema": 2}),
            mock.patch.object(cli, "ReleaseDoctor") as doctor,
            mock.patch.object(cli, "preflight_recovery", side_effect=RuntimeError("identity unavailable")),
            mock.patch.object(cli, "recovery_vm_guard") as admission,
            self.assertRaisesRegex(RuntimeError, "identity unavailable"),
        ):
            cli.vm_validate(args)
        doctor.return_value.run.assert_called_once_with(("local",))
        admission.assert_not_called()
        self.maintenance.assert_not_called()

    def test_recovery_preparation_routes_only_production_doctor_through_claim_check(self) -> None:
        identifier = "293-0123456789ab-1700000000-01234567"
        args = argparse.Namespace(
            profile="242", commit="a" * 40, deployment_mode="downtime",
            recovery_gate_mode="auto", recovery_release_id=identifier,
        )
        with (
            mock.patch.object(cli, "get_profile", return_value={"gate_schema": 2, "minimum_backup_free_bytes": 1}),
            mock.patch.object(cli, "create_manifest", return_value={"release_id": "fixture"}),
            mock.patch.object(cli, "ReleaseDoctor") as doctor,
            mock.patch.object(cli, "recovery_vm_guard") as recovery_vm_guard,
            mock.patch.object(cli, "install_vm_validator"),
            mock.patch.object(cli, "bootstrap_production") as bootstrap,
            mock.patch.object(cli, "create_vm_gate") as create_gate,
            mock.patch("builtins.print"),
        ):
            doctor.return_value.run.side_effect = [{}, {}, RuntimeError("claim fixture rejected")]
            with self.assertRaisesRegex(RuntimeError, "claim fixture rejected"):
                cli.vm_validate(args)
            recovery_vm_guard.assert_called_once_with(identifier)
            bootstrap.assert_not_called()
            create_gate.assert_not_called()
            self.assertEqual(doctor.return_value.run.call_args_list, [
                mock.call(("local",)), mock.call(("vm", "dmit", "backup")),
                mock.call(("racknerd",), require_ingress_policy=False, recovery_release_id=identifier),
            ])
            doctor.return_value.run.reset_mock(side_effect=True)
            doctor.return_value.run.side_effect = RuntimeError("claim fixture rejected")
            with self.assertRaisesRegex(RuntimeError, "claim fixture rejected"):
                cli.recovery_review_scope(args)
            doctor.return_value.run.assert_called_once_with(
                ("racknerd",), require_ingress_policy=False, recovery_release_id=identifier,
            )

    def test_gate_v2_vm_validate_collects_production_context_without_releasing(self) -> None:
        args = argparse.Namespace(profile="242", commit="a" * 40, deployment_mode="downtime")
        production_image = "sha256:" + "b" * 64
        production_snapshot = {"schema": 1, "schema_migrations": []}
        descriptor = mock.Mock(spec=Path)
        descriptor.is_file.return_value = True
        descriptor.is_symlink.return_value = False
        gate = Path("gate")
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "releases"
            runner = mock.Mock()
            doctor_instance = mock.Mock()
            doctor_instance._ssh.return_value = runner
            doctor_instance.run.side_effect = [
                {},
                {},
                {"production_current_image_id": production_image, "production_snapshot_b64": "encoded"},
            ]
            with (
                mock.patch.object(cli, "RUN_ROOT", root),
                mock.patch.object(cli, "get_profile", return_value={"name": "242", "gate_schema": 2, "minimum_backup_free_bytes": 5368709120}),
                mock.patch.object(cli, "create_manifest", return_value={"release_id": "placeholder"}),
                mock.patch.object(cli, "release_id", return_value="242-aaaaaaaaaaaa-1-deadbeef"),
                mock.patch.object(cli, "ReleaseDoctor", return_value=doctor_instance),
                mock.patch.object(cli, "install_vm_validator") as install_unit,
                mock.patch.object(cli, "bootstrap_production") as bootstrap,
                mock.patch.object(cli, "decode_snapshot", return_value=production_snapshot),
                mock.patch.object(cli, "classify_recovery_gate", return_value={
                    "schema": 1, "mode": "specialized", "base_commit": "b" * 40, "target_commit": "a" * 40,
                    "reason_codes": ["redis_changed"], "changed_paths_sha256": "c" * 64, "estimated_extra_seconds": 600,
                }),
                mock.patch.object(cli, "prepare_pre_gate_inputs", return_value=(descriptor, "/rack/pre-gate", "/vm/pre-gate")) as prepare,
                mock.patch.object(cli, "create_vm_gate", return_value=gate) as create_gate,
                mock.patch.object(cli, "release") as production,
                mock.patch("builtins.print"),
            ):
                cli.vm_validate(args)

        self.assertEqual(doctor_instance.run.call_args_list[0].args[0], ("local",))
        self.assertEqual(doctor_instance.run.call_args_list[1].args[0], ("vm", "dmit", "backup"))
        self.assertEqual(doctor_instance.run.call_args_list[2].args[0], ("racknerd",))
        self.assertFalse(doctor_instance.run.call_args_list[2].kwargs["require_ingress_policy"])
        install_unit.assert_called_once_with(runner)
        bootstrap.assert_called_once_with("242", runner)
        prepare.assert_called_once_with(runner, "242-aaaaaaaaaaaa-1-deadbeef", production_image)
        create_gate.assert_called_once_with(
            "242",
            "a" * 40,
            "downtime",
            identifier="242-aaaaaaaaaaaa-1-deadbeef",
            acquire_lock=False,
            production_current_image_id=production_image,
            production_snapshot=production_snapshot,
            pre_gate_input=descriptor,
            recovery_gate={
                "schema": 1,
                "mode": "specialized",
                "base_commit": "b" * 40,
                "target_commit": "a" * 40,
                "reason_codes": ["redis_changed"],
                "changed_paths_sha256": "c" * 64,
                "estimated_extra_seconds": 600,
            },
        )
        runner.run.assert_any_call(
            "racknerd",
            "rm -rf /rack/pre-gate && printf 'pre_gate_input_removed=true\\n'",
            {"pre_gate_input_removed"},
        )
        runner.run.assert_any_call(
            "local_vm",
            "rm -rf /vm/pre-gate && printf 'pre_gate_input_removed=true\\n'",
            {"pre_gate_input_removed"},
        )
        descriptor.unlink.assert_called_once_with(missing_ok=True)
        production.assert_not_called()

    def test_gate_v2_fast_vm_validate_skips_production_restore_inputs(self) -> None:
        args = argparse.Namespace(
            profile="242",
            commit="a" * 40,
            deployment_mode="blue-green",
            recovery_gate_mode="auto",
        )
        production_image = "sha256:" + "b" * 64
        production_snapshot = {
            "schema": 1,
            "production_current_commit_sha": "c" * 40,
            "schema_migrations": [],
        }
        recovery_gate = {
            "schema": 1,
            "mode": "fast",
            "base_commit": "c" * 40,
            "target_commit": "a" * 40,
            "reason_codes": ["ordinary_change"],
            "changed_paths_sha256": "d" * 64,
            "estimated_extra_seconds": 0,
        }
        gate = Path("gate")
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "releases"
            runner = mock.Mock()
            doctor_instance = mock.Mock()
            doctor_instance._ssh.return_value = runner
            doctor_instance.run.side_effect = [
                {},
                {},
                {"production_current_image_id": production_image, "production_snapshot_b64": "encoded"},
            ]
            with (
                mock.patch.object(cli, "RUN_ROOT", root),
                mock.patch.object(cli, "get_profile", return_value={"name": "242", "gate_schema": 2, "minimum_backup_free_bytes": 5368709120}),
                mock.patch.object(cli, "create_manifest", return_value={"release_id": "placeholder"}),
                mock.patch.object(cli, "release_id", return_value="242-aaaaaaaaaaaa-1-deadbeef"),
                mock.patch.object(cli, "ReleaseDoctor", return_value=doctor_instance),
                mock.patch.object(cli, "install_vm_validator"),
                mock.patch.object(cli, "bootstrap_production"),
                mock.patch.object(cli, "decode_snapshot", return_value=production_snapshot),
                mock.patch.object(cli, "_recovery_gate_report", return_value=recovery_gate),
                mock.patch.object(cli, "prepare_pre_gate_inputs") as prepare,
                mock.patch.object(cli, "create_vm_gate", return_value=gate) as create_gate,
                mock.patch("builtins.print"),
            ):
                cli.vm_validate(args)

        prepare.assert_not_called()
        create_gate.assert_called_once_with(
            "242",
            "a" * 40,
            "blue-green",
            identifier="242-aaaaaaaaaaaa-1-deadbeef",
            acquire_lock=False,
            production_current_image_id=production_image,
            production_snapshot=production_snapshot,
            pre_gate_input=None,
            recovery_gate=recovery_gate,
        )
        runner.run.assert_not_called()

    def test_gate_v2_vm_validate_preserves_terminal_gate_failure_state(self) -> None:
        args = argparse.Namespace(profile="242", commit="a" * 40, deployment_mode="downtime")
        production_image = "sha256:" + "b" * 64
        descriptor = mock.Mock(spec=Path)
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "releases"
            identifier = "242-aaaaaaaaaaaa-1-deadbeef"
            runner = mock.Mock()
            doctor_instance = mock.Mock()
            doctor_instance._ssh.return_value = runner
            doctor_instance.run.side_effect = [
                {},
                {},
                {"production_current_image_id": production_image, "production_snapshot_b64": "encoded"},
            ]

            def fail_gate(*args, **kwargs):
                failed_state = cli.RunState.load(root / identifier / "state.json")
                failed_state.transition("vm_validate", "running")
                failed_state.transition("vm_validate", "failed")
                raise RuntimeError("validator failed")

            with (
                mock.patch.object(cli, "RUN_ROOT", root),
                mock.patch.object(cli, "get_profile", return_value={"name": "242", "gate_schema": 2, "minimum_backup_free_bytes": 5368709120}),
                mock.patch.object(cli, "create_manifest", return_value={"release_id": identifier}),
                mock.patch.object(cli, "release_id", return_value=identifier),
                mock.patch.object(cli, "ReleaseDoctor", return_value=doctor_instance),
                mock.patch.object(cli, "install_vm_validator"),
                mock.patch.object(cli, "bootstrap_production"),
                mock.patch.object(cli, "decode_snapshot", return_value={"schema": 1, "schema_migrations": []}),
                mock.patch.object(cli, "classify_recovery_gate", return_value={
                    "schema": 1, "mode": "specialized", "base_commit": "b" * 40, "target_commit": "a" * 40,
                    "reason_codes": ["redis_changed"], "changed_paths_sha256": "c" * 64, "estimated_extra_seconds": 600,
                }),
                mock.patch.object(cli, "prepare_pre_gate_inputs", return_value=(descriptor, "/rack/pre-gate", "/vm/pre-gate")),
                mock.patch.object(cli, "create_vm_gate", side_effect=fail_gate),
                self.assertRaisesRegex(RuntimeError, "validator failed"),
            ):
                cli.vm_validate(args)

            final_state = json.loads((root / identifier / "state.json").read_text(encoding="utf-8"))
        self.assertEqual(final_state["stage"], "vm_validate")
        self.assertEqual(final_state["status"], "failed")
        self.assertEqual(
            [(event["stage"], event["status"]) for event in final_state["history"][-2:]],
            [("vm_validate", "running"), ("vm_validate", "failed")],
        )

    def test_vm_validate_rejects_historical_gate_generation(self) -> None:
        args = argparse.Namespace(profile="241", commit="a" * 40, deployment_mode="downtime")
        with (
            mock.patch.object(cli, "get_profile", return_value={"name": "241", "gate_schema": 1}),
            mock.patch.object(cli, "create_vm_gate") as create_gate,
            self.assertRaisesRegex(RuntimeError, "only accepts Gate v2"),
        ):
            cli.vm_validate(args)
        create_gate.assert_not_called()

    def test_verified_vm_gate_is_passed_to_release(self) -> None:
        args = argparse.Namespace(profile="182", commit="a" * 40, deployment_mode="blue-green")
        gate = Path("gate")
        with mock.patch.object(cli, "ReleaseDoctor") as doctor, mock.patch.object(cli, "install_vm_validator") as install_unit, mock.patch.object(cli, "bootstrap_production") as bootstrap, mock.patch.object(cli, "create_vm_gate", return_value=gate), mock.patch.object(cli, "release") as production, mock.patch("builtins.print"):
            cli.deploy(args)
        self.assertEqual(production.call_args.args[0].gate, str(gate))
        install_unit.assert_called_once_with(doctor.return_value._ssh.return_value)
        bootstrap.assert_called_once_with("182", doctor.return_value._ssh.return_value)
        self.assertEqual(doctor.return_value.run.call_count, 3)

    def _run_gate_v2_deploy(self, mode: str, gate_error: Exception | None = None) -> dict:
        identifier = "273-aaaaaaaaaaaa-1-deadbeef"
        args = argparse.Namespace(profile="273", commit="a" * 40, deployment_mode="downtime", release_id=identifier)
        production_image = "sha256:" + "b" * 64
        snapshot = {"schema": 1, "production_current_commit_sha": "c" * 40, "schema_migrations": []}
        report = {"mode": mode}
        gate = Path("gate")
        descriptor = mock.Mock(spec=Path)
        runner = mock.Mock()
        doctor_instance = mock.Mock()
        doctor_instance._ssh.return_value = runner
        doctor_instance._run_racknerd_readonly.return_value = {"snapshot_b64": "encoded"}
        doctor_instance.run.side_effect = [
            {}, {}, {"production_current_image_id": production_image, "production_snapshot_b64": "encoded"},
        ]
        caught = None
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            run_dir = root / identifier
            run_dir.mkdir()
            (run_dir / "manifest.json").write_text(json.dumps({"migration_catalog": []}), encoding="utf-8")
            with (
                mock.patch.object(cli, "RUN_ROOT", root),
                mock.patch.object(cli, "get_profile", return_value={"name": "273", "gate_schema": 2, "minimum_backup_free_bytes": 5368709120}),
                mock.patch.object(cli, "ReleaseDoctor", return_value=doctor_instance),
                mock.patch.object(cli, "install_vm_validator"),
                mock.patch.object(cli, "bootstrap_production"),
                mock.patch.object(cli, "decode_snapshot", return_value=snapshot),
                mock.patch.object(cli, "_recovery_gate_report", return_value=report),
                mock.patch.object(cli, "prepare_pre_gate_inputs", return_value=(descriptor, "/rack/pre-gate", "/vm/pre-gate")) as prepare,
                mock.patch.object(cli, "create_vm_gate", return_value=gate, side_effect=gate_error) as create_gate,
                mock.patch.object(cli, "release") as production,
                mock.patch("builtins.print"),
            ):
                try:
                    cli.deploy(args, acquire_lock=False)
                except Exception as error:
                    caught = error
        create_gate.assert_called_once_with(
            "273", "a" * 40, "downtime", identifier=identifier, acquire_lock=False,
            production_current_image_id=production_image, production_snapshot=snapshot,
            pre_gate_input=descriptor if mode != "fast" else None, recovery_gate=report,
        )
        return {"prepare": prepare, "production": production, "runner": runner, "descriptor": descriptor, "caught": caught}

    def test_gate_v2_fast_deploy_skips_restore_inputs_and_releases_verified_gate(self) -> None:
        observed = self._run_gate_v2_deploy("fast")
        self.assertIsNone(observed["caught"])
        observed["prepare"].assert_not_called()
        observed["runner"].run.assert_not_called()
        observed["descriptor"].unlink.assert_not_called()
        observed["production"].assert_called_once()
        self.assertEqual(observed["production"].call_args.args[0].gate, "gate")
        self.assertFalse(observed["production"].call_args.kwargs["acquire_lock"])

    def test_gate_v2_fast_deploy_preserves_gate_failure_without_cleanup(self) -> None:
        failure = RuntimeError("validator failed")
        observed = self._run_gate_v2_deploy("fast", failure)
        self.assertIs(observed["caught"], failure)
        observed["prepare"].assert_not_called()
        observed["runner"].run.assert_not_called()
        observed["descriptor"].unlink.assert_not_called()
        observed["production"].assert_not_called()

    def test_gate_v2_specialized_deploy_cleans_inputs_after_gate_success_or_failure(self) -> None:
        for failure in (None, RuntimeError("validator failed")):
            with self.subTest(gate_failed=failure is not None):
                observed = self._run_gate_v2_deploy("specialized", failure)
                self.assertIs(observed["caught"], failure)
                observed["prepare"].assert_called_once_with(
                    observed["runner"], "273-aaaaaaaaaaaa-1-deadbeef", "sha256:" + "b" * 64,
                )
                self.assertEqual(observed["runner"].run.call_args_list, [
                    mock.call("racknerd", "rm -rf /rack/pre-gate && printf 'pre_gate_input_removed=true\\n'", {"pre_gate_input_removed"}),
                    mock.call("local_vm", "rm -rf /vm/pre-gate && printf 'pre_gate_input_removed=true\\n'", {"pre_gate_input_removed"}),
                ])
                observed["descriptor"].unlink.assert_called_once_with(missing_ok=True)
                if failure is None:
                    observed["production"].assert_called_once()
                else:
                    observed["production"].assert_not_called()

    def test_doctor_failure_stops_before_vm(self) -> None:
        args = argparse.Namespace(profile="182", commit="a" * 40, deployment_mode="blue-green")
        with mock.patch.object(cli, "ReleaseDoctor") as doctor, mock.patch.object(cli, "install_vm_validator") as install_unit, mock.patch.object(cli, "bootstrap_production") as bootstrap, mock.patch.object(cli, "create_vm_gate") as vm:
            doctor.return_value.run.side_effect = RuntimeError("not ready")
            with self.assertRaisesRegex(RuntimeError, "not ready"):
                cli.deploy(args)
        vm.assert_not_called()
        bootstrap.assert_not_called()
        install_unit.assert_not_called()

    def test_vm_release_unit_failure_stops_before_remote_doctor_and_gate(self) -> None:
        args = argparse.Namespace(profile="182", commit="a" * 40, deployment_mode="blue-green")
        with mock.patch.object(cli, "ReleaseDoctor") as doctor, mock.patch.object(cli, "install_vm_validator", side_effect=RuntimeError("unit update failed")) as install_unit, mock.patch.object(cli, "bootstrap_production") as bootstrap, mock.patch.object(cli, "create_vm_gate") as vm:
            with self.assertRaisesRegex(RuntimeError, "unit update failed"):
                cli.deploy(args)
        self.assertEqual(doctor.return_value.run.call_args_list[0].args[0], ("local",))
        self.assertEqual(doctor.return_value.run.call_count, 1)
        install_unit.assert_called_once_with(doctor.return_value._ssh.return_value)
        bootstrap.assert_not_called()
        vm.assert_not_called()

    def test_bootstrap_failure_stops_before_vm(self) -> None:
        args = argparse.Namespace(profile="182", commit="a" * 40, deployment_mode="blue-green")
        with mock.patch.object(cli, "ReleaseDoctor"), mock.patch.object(cli, "install_vm_validator"), mock.patch.object(cli, "bootstrap_production", side_effect=RuntimeError("bootstrap failed")), mock.patch.object(cli, "create_vm_gate") as vm:
            with self.assertRaisesRegex(RuntimeError, "bootstrap failed"):
                cli.deploy(args)
        vm.assert_not_called()

    def test_bootstrap_production_uses_profile(self) -> None:
        args = argparse.Namespace(profile="182")
        with mock.patch.object(cli, "bootstrap_production", return_value={"production_bootstrap": "true"}) as bootstrap, mock.patch("builtins.print"):
            cli.production_bootstrap(args)
        bootstrap.assert_called_once_with("182")

    def test_production_cleanup_forwards_plan_checksum(self) -> None:
        release_id = "202-aaaaaaaaaaaa-1-deadbeef"
        plan = "d" * 64
        argv = ["release.py", "cleanup-production", release_id, "--mode", "apply", "--plan-sha256", plan]
        with (
            mock.patch.object(sys, "argv", argv),
            mock.patch.object(cli, "pin_deployment_environment"),
            mock.patch("release.production_cleanup.cleanup_production",
                       return_value={"cleanup_status": "completed"}) as cleanup,
            mock.patch("builtins.print"),
        ):
            cli.main()
        cleanup.assert_called_once_with(release_id, "apply", plan, capture_sessions=[])

    def test_production_cleanup_forwards_requested_details(self) -> None:
        release_id = "202-aaaaaaaaaaaa-1-deadbeef"
        argv = ["release.py", "cleanup-production", release_id, "--details"]
        with (
            mock.patch.object(sys, "argv", argv),
            mock.patch.object(cli, "pin_deployment_environment"),
            mock.patch("release.production_cleanup.cleanup_production",
                       return_value={"plan_details": "{}"}) as cleanup,
            mock.patch("builtins.print") as output,
        ):
            cli.main()
        cleanup.assert_called_once_with(release_id, "dry-run", None, capture_sessions=[], details=True)
        output.assert_called_once_with("plan_details={}")

    def test_vm_gate_accepts_matching_supervisor_preallocation(self) -> None:
        identifier = "199-aaaaaaaaaaaa-1-deadbeef"
        commit = "a" * 40
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "releases"
            run_dir = root / identifier
            run_dir.mkdir(parents=True)
            cli.write_manifest_once(
                run_dir / "manifest.json",
                {"release_id": identifier, "profile": "199", "commit_sha": commit, "deployment_mode": "blue-green"},
            )
            cli.RunState.create(run_dir / "state.json", identifier)
            with mock.patch.object(cli, "RUN_ROOT", root), mock.patch.object(cli, "get_profile", return_value={"name": "199"}), mock.patch.object(cli, "run_hidden") as child, mock.patch.object(cli, "verify_gate"):
                gate = cli.create_vm_gate("199", commit, "blue-green", identifier=identifier, acquire_lock=False)
        self.assertEqual(gate, run_dir / "gate")
        child.assert_called_once()
        child_env = child.call_args.kwargs["env"]
        self.assertEqual(child_env["SUB2API_RELEASE_ID"], identifier)
        self.assertEqual(child_env["SUB2API_DEPLOYMENT_MODE"], "blue-green")
        self.assertEqual(child_env["SUB2API_EVENT_LOG"], str(run_dir / "logs" / "events.jsonl"))

    def test_vm_gate_rejects_incomplete_preallocation(self) -> None:
        identifier = "199-aaaaaaaaaaaa-1-deadbeef"
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "releases"
            (root / identifier).mkdir(parents=True)
            with mock.patch.object(cli, "RUN_ROOT", root), mock.patch.object(cli, "get_profile", return_value={"name": "199"}):
                with self.assertRaisesRegex(RuntimeError, "preallocated release state"):
                    cli.create_vm_gate("199", "a" * 40, "blue-green", identifier=identifier, acquire_lock=False)

    def test_vm_gate_rejects_mismatched_preallocated_state(self) -> None:
        identifier = "199-aaaaaaaaaaaa-1-deadbeef"
        commit = "a" * 40
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "releases"
            run_dir = root / identifier
            run_dir.mkdir(parents=True)
            cli.write_manifest_once(
                run_dir / "manifest.json",
                {"release_id": identifier, "profile": "199", "commit_sha": commit, "deployment_mode": "blue-green"},
            )
            cli.RunState.create(run_dir / "state.json", "199-bbbbbbbbbbbb-2-feedface")
            with mock.patch.object(cli, "RUN_ROOT", root), mock.patch.object(cli, "get_profile", return_value={"name": "199"}):
                with self.assertRaisesRegex(RuntimeError, "release state identity"):
                    cli.create_vm_gate("199", commit, "blue-green", identifier=identifier, acquire_lock=False)

    def test_vm_gate_rejects_existing_output_path(self) -> None:
        identifier = "199-aaaaaaaaaaaa-1-deadbeef"
        commit = "a" * 40
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "releases"
            run_dir = root / identifier
            run_dir.mkdir(parents=True)
            cli.write_manifest_once(
                run_dir / "manifest.json",
                {"release_id": identifier, "profile": "199", "commit_sha": commit, "deployment_mode": "blue-green"},
            )
            cli.RunState.create(run_dir / "state.json", identifier)
            (run_dir / "gate").write_text("unsafe", encoding="utf-8")
            with mock.patch.object(cli, "RUN_ROOT", root), mock.patch.object(cli, "get_profile", return_value={"name": "199"}):
                with self.assertRaisesRegex(RuntimeError, "Gate output path"):
                    cli.create_vm_gate("199", commit, "blue-green", identifier=identifier, acquire_lock=False)

    def test_noninteractive_deploy_requires_explicit_mode_before_creating_release(self) -> None:
        args = argparse.Namespace(profile="182", commit="a" * 40)
        with mock.patch.object(cli.sys.stdin, "isatty", return_value=False), mock.patch.object(cli, "ReleaseDoctor") as doctor:
            with self.assertRaisesRegex(RuntimeError, "requires --mode"):
                cli.deploy(args)
        doctor.assert_not_called()


if __name__ == "__main__":
    unittest.main()
