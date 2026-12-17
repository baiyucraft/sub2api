from __future__ import annotations

import argparse
import base64
import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock


DEPLOY_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(DEPLOY_ROOT))

from release import finalization, supervisor
from release.atomic import canonical_json
from release.doctor import ReleaseDoctor

REMOTE_CONSUMED = finalization._remote_consumed
DOCTOR_CHECKS = finalization._doctor_checks
EVIDENCE_VIEW = supervisor._verified_evidence_view


class FinalizationTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "releases"
        self.root.mkdir()
        self.identifier = "265-aaaaaaaaaaaa-1-deadbeef"
        self.run = self.root / self.identifier
        self.run.mkdir()
        self.candidate = "sha256:" + "b" * 64
        self.helper = {"commit_sha": "c" * 40, "runner_sha256": "d" * 64, "assets": {"helper.py": {"mode": "100644", "blob": "e" * 40, "sha256": "f" * 64}}}
        self.manifest = {"schema": 1, "release_id": self.identifier, "profile": "265", "commit_sha": "a" * 40, "runner_sha256": "f" * 64}
        self.runner = {"schema": 1, "release_id": self.identifier, "profile": "265", "commit": "a" * 40, "runner_sha256": "f" * 64, "pid": 123, "process_token": "old", "status": "failed", "exit_code": 1}
        for name in finalization.ORIGINAL_FILES:
            path = self.run / name
            path.parent.mkdir(parents=True, exist_ok=True)
            self.write(name, {"schema": 1})
        self.write("manifest.json", self.manifest)
        self.write("runner.json", self.runner)
        self.write("gate/gate.json", {"manifest": self.manifest, "evidence": {"candidate_image_id": self.candidate}})
        self.original = {"release_id": self.identifier, "status": "verified", "candidate_image_id": self.candidate, "running_image_id": self.candidate, "claim_final_state": "consumed"}
        self.production = {**finalization.REMOTE_REQUIRED, "running_image_id": self.candidate}
        # Keep this producer contract independent of the consumer's constants.
        self.doctor = {
            "local_ready": "true", "host_keys_ready": "true", "vm_ready": "true", "vm_release_unit_status": "verified",
            "racknerd_ready": "true", "backup_protocol_ready": "true", "nginx_ingress_policy": "ready",
            "production_migration_status": "verified", "dmit_ready": "true", "proxy_v2_ready": "true",
            "release_proxy_ready": "true", "legacy_proxy_disabled": "true", "backup_ready": "true",
            "relay_external_health": "pass", "production_current_image_id": self.candidate,
            "production_current_commit_sha": "a" * 40,
        }
        self.lease = mock.MagicMock()
        self.lease.record = {"vm_boot_id": "00000000-0000-0000-0000-000000000001"}
        self.lease.__enter__.return_value = self.lease

        def complete(*, evidence_sha256, before_owner_commit=None):
            if before_owner_commit is not None:
                before_owner_commit()
            preserve = finalization.RetainedVMFinalization.call_args.kwargs.get("preserve_running_vm") is True
            record = {
                "schema": 2 if preserve else 1, "status": "verified", "evidence_sha256": evidence_sha256,
                "vm_boot_id": "00000000-0000-0000-0000-000000000001",
                "vm_power_status": "running" if preserve else "stopped", "vm_cleanup_status": "preserved" if preserve else "verified",
            }
            if preserve:
                record["mode"] = "preserve-running"
            self.write("vm-finalization.json", record)
            self.lease.record = record

        self.lease.complete.side_effect = complete
        self.patches = [
            mock.patch.object(supervisor, "RUN_ROOT", self.root),
            mock.patch.object(finalization, "_process_identity", return_value=None),
            mock.patch.object(finalization, "_helper_identity", return_value=self.helper),
            mock.patch.object(supervisor, "_verified_evidence_view", return_value=self.original),
            mock.patch.object(finalization, "_remote_consumed", return_value=self.production),
            mock.patch.object(finalization, "_doctor_checks", return_value=self.doctor),
            mock.patch.object(finalization, "_cleanup_vm_tasks", return_value={"vm_tasks_cleanup": "verified"}),
            mock.patch.object(finalization, "ReleaseDoctor"),
            mock.patch.object(finalization, "SSHRunner"),
            mock.patch.object(finalization, "RetainedVMFinalization", return_value=self.lease),
            mock.patch.object(finalization, "verify_retained_finalization", side_effect=lambda *a, **k: json.loads((self.run / "vm-finalization.json").read_text())),
            mock.patch("builtins.print"),
        ]
        for patch in self.patches:
            patch.start()
            self.addCleanup(patch.stop)

    def write(self, name, value):
        (self.run / name).write_bytes(canonical_json(value) + b"\n")

    def finalize(self, *, preserve=False):
        finalization.finalize_consumed(argparse.Namespace(release_id=self.identifier, preserve_running_vm=preserve))

    def run_cli(self, command, *flags):
        from release import cli

        with mock.patch.object(sys, 'argv', ['release.py', command, self.identifier, *flags]), mock.patch.object(cli, 'pin_deployment_environment'):
            cli.main()

    def bootstrap_unmanaged(self, launch='worker', status='failed', exit_code=1):
        self.identifier = '297-aaaaaaaaaaaa-1-deadbeef'
        self.run = self.run.rename(self.root / self.identifier)
        self.manifest.update(profile='297', schema=2, release_id=self.identifier, vm_lifecycle_mode='unmanaged',
                             launch_mode=launch, deployment_mode='downtime')
        self.runner.update(profile='297', release_id=self.identifier, status=status, exit_code=exit_code,
                           terminal_receipt_schema=1, deployment_mode='downtime')
        self.doctor['migration_catalog_verified'] = 'true'
        self.write('runner.json', self.runner)
        self.write('manifest.json', self.manifest)
        self.write('gate/gate.json', {'manifest': self.manifest, 'evidence': {'candidate_image_id': self.candidate}})
        (self.run / 'vm-lifecycle.json').unlink()
        settings = mock.patch('release.vm_lifecycle.load_settings', return_value=None)
        settings.start()
        self.addCleanup(settings.stop)

    def test_unmanaged_timer_postdoctor_retry_and_receipt(self):
        self.bootstrap_unmanaged()
        originals = finalization._unmanaged_originals(self.run)
        with mock.patch('release.doctor.ensure_version_watchdog', side_effect=[RuntimeError('timer'), None, None]) as timer:
            finalization._doctor_checks.side_effect = [RuntimeError('postdoctor'), self.doctor, self.doctor]
            for reason in ('timer', 'postdoctor'):
                with self.assertRaisesRegex(RuntimeError, reason):
                    self.finalize()
                self.assertFalse((self.run / 'finalization-result.json').exists())
            self.finalize()
            self.finalize()
            self.assertEqual(timer.call_count, 3)
        self.assertEqual(finalization._unmanaged_originals(self.run), originals)
        self.assertEqual(finalization.finalized_result_view(self.identifier, check_live=False)['vm_power_status'], 'unmanaged')
        finalization.RetainedVMFinalization.assert_not_called()
        finalization._cleanup_vm_tasks.assert_not_called()

    def test_unmanaged_dead_foreground_interruption(self):
        self.bootstrap_unmanaged('foreground', 'running', None)
        with mock.patch('release.doctor.ensure_version_watchdog'), mock.patch('release.cli.run_release_child') as child:
            self.finalize()
            child.assert_not_called()
        self.assertEqual(json.loads((self.run / 'runner.json').read_bytes()), self.runner)

    def test_cli_interrupted_cleanup_requires_signed_history_and_remote_proof(self):
        self.interrupted_cleanup('consumed_cleanup_requires_reconciliation')

    def test_cli_blocked_worker_cleanup_shutdown(self):
        self.interrupted_cleanup('consumed_cleanup_requires_reconciliation', preserve=False)

    def test_cli_blocked_worker_cleanup_preserve(self):
        self.interrupted_cleanup('consumed_cleanup_requires_reconciliation', preserve=True)

    def test_cli_blocked_worker_unknown_shutdown(self):
        self.interrupted_cleanup('gate_consumption_status_unknown', preserve=False)

    def test_cli_blocked_worker_unknown_preserve(self):
        self.interrupted_cleanup('gate_consumption_status_unknown', preserve=True)

    def interrupted_cleanup(self, tail, preserve=None):
        from release import production

        flags = ('--preserve-running-vm',) if preserve else ()
        if preserve is None:
            self.bootstrap_unmanaged('foreground', 'running', None)
            snapshot = finalization._unmanaged_originals
        else:
            self.bootstrap_unmanaged(status='blocked_reconciliation', exit_code=1)
            self.manifest['vm_lifecycle_mode'] = 'managed'
            self.write('vm-lifecycle.json', dict(lease_status='retained', initially_running=preserve))
            snapshot = finalization._original_hashes
        base = '.agents/skills/sub2api-production-deploy/scripts/maintenance/release/'
        assets = {base + name: 'f' * 64 for name in ('context.sh', 'downtime.sh', 'stop-downtime.sh', 'cleanup-state.sh', 'cleanup-slots.sh')}
        old = 'sha256:' + 'd' * 64
        self.manifest.update(release_asset_sha256=assets, production_current_image_id=old)
        self.write('manifest.json', self.manifest)
        document = dict(manifest=self.manifest, evidence=dict(candidate_image_id=self.candidate, production_current_image_id=old))
        self.write('gate/gate.json', document)
        self.write('state.json', dict(schema=1, release_id=self.identifier, stage='vm_validate', status='verified'))
        stages = [dict(at=1, stage='production_release', status=status) for status in ('running', 'blocked_reconciliation')]
        self.write('release-state.json', dict(schema=1, release_id=self.identifier, history=stages, stage='production_release', status='blocked_reconciliation'))
        stamp = '20261217T000000Z'
        backup = dict(production.ONLINE_METADATA, **dict.fromkeys(production.ONLINE_TIMES, stamp),
                      backup_attempt_id=self.identifier+'-1', traffic_preserved='true', artifact='one.tar.age', transport_artifact='two.tar.age',
                      artifact_size='12', artifact_sha256='d'*64, redis_backup_mode='rdb', no_restart_path_proven='true',
                      local_restore_point_ready='true', backup_promotion='verified', release_artifact=self.identifier, release_sha256='d'*64)
        captured = dict(pre_switch_image_id=old, backup_units_masked='true', release_state_captured='true', traffic_preserved='true')
        stopped = dict(writes_frozen='true', outbox_checkpoint='true', drain_started_at=stamp, stopped_at=stamp,
                       promoted_receipt_sha256=production.promoted_receipt_sha(self.identifier, backup))
        ready = dict(direct_health='pass', direct_route_health='pass', direct_streaming='not_checked', dmit_route_health='pass',
                     dmit_streaming='not_checked', canary_usage_recorded='not_checked', real_client_ip='not_checked', final_health='pass',
                     dmit_final_health='pass', backup_units_restored='true', nginx_ingress_policy='pass', running_image_id=self.candidate)
        history = [dict(at=1, stage=stage, evidence=evidence) for stage, evidence in (
            ('freeze', {}), ('release_state_captured', captured), ('backup', {}), ('backup_verified', backup), ('downtime_draining', {}),
            ('downtime_stopped', stopped), ('migration_and_switch', {}), ('public_route_verification', {}), ('post_switch_services_restored', {}),
            ('downtime_consume_ready', ready), (tail, {'gate_consumed': 'true'} if tail.startswith('consumed_')
                                                else {'route_rollback': 'deferred_reconciliation'}))]
        result = dict(release_id=self.identifier, deployment_mode='downtime', history=history,
                      status='blocked_reconciliation', stage=tail)
        self.write('gate/production-result.json', result)
        originals = snapshot(self.run)
        ssh = finalization.SSHRunner.return_value
        ssh.deployment_environment = SimpleNamespace(public_domain='service.example.test', assert_current=mock.Mock(),
            direct_route=dict(address='198.51.100.10', observer='direct', target_node='app'),
            relay_route=dict(address='198.51.100.20', observer='relay', target_node='app'))
        supervisor._verified_evidence_view.side_effect = EVIDENCE_VIEW
        finalization._remote_consumed.side_effect = REMOTE_CONSUMED
        proof = SimpleNamespace(values=self.production)
        ssh.run.side_effect = [proof, proof, RuntimeError('connection lost')]
        with mock.patch.object(supervisor, 'verify_gate', return_value=document), mock.patch('release.doctor.ensure_version_watchdog') as timer:
            with self.assertRaisesRegex(RuntimeError, 'production orchestration state is not verified'):
                EVIDENCE_VIEW(self.identifier)
            if preserve is not None:
                self.write('runner.json', dict(self.runner, exit_code=2))
                with self.assertRaisesRegex(RuntimeError, 'identified failed terminal worker'):
                    self.run_cli('finalize-consumed', *flags)
                self.write('runner.json', self.runner)
                self.write('gate/production-result.json', dict(result, stage='migration_started'))
                with self.assertRaisesRegex(RuntimeError, 'consumption is unproven'):
                    self.run_cli('finalize-consumed', *flags)
                self.write('gate/production-result.json', result)
                ssh.run.assert_not_called()
            with self.assertRaisesRegex(RuntimeError, 'connection lost'):
                self.run_cli('finalize-consumed', *flags)
            self.lease.complete.assert_not_called()
            timer.assert_not_called()
            self.assertFalse((self.run / 'finalization-result.json').exists())
            script = ssh.run.call_args_list[2].args[1]
            self.assertLess(script.index('openssl pkeyutl'), script.index('"$claim/assets/cleanup-state.sh"'))
            self.assertLess(script.index('test "$required_capture_37" = healthy'), script.index('"$claim/assets/cleanup-state.sh"'))
            self.assertNotIn('/consume.sh', script)
            ssh.run.side_effect = [proof, proof, SimpleNamespace(values=dict(self.production, active_claim='matching'))]
            with self.assertRaisesRegex(RuntimeError, 'remote evidence is incomplete'):
                self.run_cli('finalize-consumed', *flags)
            self.lease.complete.assert_not_called()
            timer.assert_not_called()
            self.assertFalse((self.run / 'finalization-result.json').exists())
            ssh.run.side_effect = None
            ssh.run.return_value = proof
            self.run_cli('finalize-consumed', *flags)
            self.run_cli('finalize-consumed', *flags)
            timer.assert_called_once()
            if preserve is not None:
                self.lease.complete.assert_called_once()
                self.assertTrue(finalization.RetainedVMFinalization.call_args.kwargs['consumed_reconciliation'])
            self.assertEqual(snapshot(self.run), originals)
            self.assertEqual(finalization.finalized_result_view(self.identifier, check_live=False)['status'], 'verified')
            self.assertNotIn('"$claim/assets/cleanup-state.sh"', ssh.run.call_args_list[-3].args[1])
            history.insert(-1, history[-2])
            self.write('gate/production-result.json', result)
            with self.assertRaisesRegex(RuntimeError, 'ambiguous'):
                EVIDENCE_VIEW(self.identifier, consumed_reconciliation=True)

    def test_managed_missing_lease_cannot_fall_back(self):
        self.bootstrap_unmanaged()
        self.manifest['vm_lifecycle_mode'] = 'managed'
        self.write('manifest.json', self.manifest)
        with self.assertRaises((RuntimeError, FileNotFoundError)):
            self.finalize()
        finalization.SSHRunner.assert_not_called()

    def test_cli_dead_managed_worker_keeps_original_status(self):
        self.bootstrap_unmanaged(status='running', exit_code=None)
        self.manifest['vm_lifecycle_mode'] = 'managed'
        self.write('manifest.json', self.manifest)
        self.write('vm-lifecycle.json', dict(schema=1, lease_status='active', vm_cleanup_status='pending'))
        self.write('gate/gate.json', dict(manifest=self.manifest, evidence=dict(candidate_image_id=self.candidate)))
        with mock.patch('release.doctor.ensure_version_watchdog'):
            self.run_cli('finalize-consumed')
            self.run_cli('finalize-consumed')
        self.assertEqual(json.loads((self.run / 'runner.json').read_bytes()), self.runner)
        self.assertEqual(finalization.RetainedVMFinalization.call_args.kwargs['expected_runner_status'], 'running')
        self.assertEqual(finalization.verify_retained_finalization.call_args.kwargs['expected_runner_status'], 'running')
        self.lease.complete.assert_called_once()

    def test_cli_released_blue_green_cannot_resume_production_or_change_owner(self):
        from contextlib import nullcontext
        from release import vm_lifecycle

        self.bootstrap_unmanaged(status='verified', exit_code=0)
        self.manifest.update(vm_lifecycle_mode='managed', deployment_mode='blue-green', online_migration={})
        self.runner['deployment_mode'] = 'blue-green'
        self.write('manifest.json', self.manifest)
        self.write('runner.json', self.runner)
        self.write('gate/gate.json', dict(manifest=self.manifest, evidence=dict(candidate_image_id=self.candidate)))
        state = dict(schema=1, release_id=self.identifier, stage='vm_validate', status='verified')
        self.write('state.json', state)
        lease = dict(schema=1, release_id=self.identifier, source_commit=self.manifest['commit_sha'], vm_identity='vm',
                     lease_status='released', vm_cleanup_status='preserved', vm_power_status='running', initially_running=True,
                     vm_started_by_release=False, vm_boot_id='00000000-0000-0000-0000-000000000001', lease_token='f' * 32,
                     pid=self.runner['pid'], process_token=self.runner['process_token'])
        owner = self.root / 'owner.json'
        settings = mock.Mock(identity='vm')
        command = ('resume-blue-green', '--action', 'continue')
        with mock.patch.object(vm_lifecycle, 'load_settings', return_value=settings), \
                mock.patch.object(vm_lifecycle, '_shared_dir', return_value=self.root), \
                mock.patch.object(vm_lifecycle, 'shared_lock', side_effect=lambda *_: nullcontext()), \
                mock.patch.object(vm_lifecycle, '_preserve_running_probe'), mock.patch.object(vm_lifecycle, 'VMLease') as probe, \
                mock.patch.object(supervisor, 'runner_checksum', return_value=self.runner['runner_sha256']), \
                mock.patch.object(supervisor, '_runner_exit_proven', return_value=True), mock.patch.object(supervisor, 'publish_report'), \
                mock.patch('release.production.ProductionRelease') as deploy, mock.patch('release.doctor.ensure_version_watchdog'):
            probe.return_value.settings = settings
            self.write('vm-lifecycle.json', lease)
            supervisor._write_json(owner, lease)
            self.write('runner.json', dict(self.runner, status='failed', exit_code=1))
            self.write('release-state.json', dict(state, stage='production_release', status='running'))
            self.write('gate/production-result.json', dict(state, stage='old_slot_drained', status='running'))
            with self.assertRaisesRegex(RuntimeError, 'cannot resume production'):
                self.run_cli(*command)
            self.write('runner.json', self.runner)
            self.write('release-state.json', dict(state, stage='production_release'))
            self.write('gate/production-result.json', dict(state, stage='production_verified'))
            for bad in (dict(lease, vm_boot_id='bad'), dict(lease, vm_power_status='stopped')):
                self.write('vm-lifecycle.json', bad)
                supervisor._write_json(owner, bad)
                with self.assertRaisesRegex(RuntimeError, 'released VM'):
                    self.run_cli(*command)
            finalization.SSHRunner.assert_not_called()
            self.write('vm-lifecycle.json', lease)
            supervisor._write_json(owner, lease)

            def replace_owner(*args, **kwargs):
                supervisor._write_json(owner, dict(lease, lease_token='a' * 32))
                return self.doctor

            finalization._doctor_checks.side_effect = replace_owner
            with self.assertRaisesRegex(RuntimeError, 'owner changed'):
                self.run_cli(*command)
            self.assertFalse(any((self.run / name).exists() for name in ('finalization-result.json', 'finalization-checks.json', 'runner-terminal-receipt.json')))
            self.assertEqual(json.loads(owner.read_bytes())['lease_token'], 'a' * 32)
            supervisor._write_json(owner, lease)
            finalization._doctor_checks.side_effect = None
            self.run_cli(*command)
            self.assertTrue((self.run / 'finalization-result.json').is_file())
            deploy.assert_not_called()
            finalization._cleanup_vm_tasks.assert_not_called()

    def test_managed_terminal_receipt_interruption_verifies_released_owner_without_vm_actions(self):
        from contextlib import nullcontext
        from release import vm_lifecycle

        self.bootstrap_unmanaged(status='verified', exit_code=0)
        self.manifest['vm_lifecycle_mode'] = 'managed'
        self.write('manifest.json', self.manifest)
        self.write('gate/gate.json', {'manifest': self.manifest, 'evidence': {'candidate_image_id': self.candidate}})
        lease = dict(schema=1, release_id=self.identifier, source_commit=self.manifest['commit_sha'], vm_identity='vm',
                     lease_status='released', vm_cleanup_status='verified', vm_power_status='stopped',
                     initially_running=False, vm_started_by_release=True, vm_boot_id='00000000-0000-0000-0000-000000000001',
                     lease_token='f' * 32, pid=self.runner['pid'], process_token=self.runner['process_token'])
        self.write('vm-lifecycle.json', lease)
        owner = self.root / 'owner.json'
        settings = mock.Mock(identity='vm')
        self.doctor.pop('vm_ready')
        self.doctor.pop('vm_release_unit_status')
        with mock.patch.object(vm_lifecycle, 'load_settings', return_value=settings), \
                mock.patch.object(vm_lifecycle, '_shared_dir', return_value=self.root), \
                mock.patch.object(vm_lifecycle, 'shared_lock', return_value=nullcontext()), \
                mock.patch.object(vm_lifecycle, 'VMLease') as probe, \
                mock.patch.object(supervisor, '_runner_exit_proven', return_value=True), \
                mock.patch('release.doctor.ensure_version_watchdog'):
            probe.return_value.settings = settings
            supervisor._write_json(owner, {**lease, 'pid': 999991})
            with self.assertRaisesRegex(RuntimeError, 'released VM owner'):
                self.finalize()
            finalization.SSHRunner.assert_not_called()
            supervisor._write_json(owner, lease)
            self.finalize()
            result = finalization.finalized_result_view(self.identifier)
            self.assertEqual((result['vm_power_status'], result['original_runner_status']), ('stopped', 'verified'))
            self.assertFalse((self.run / 'runner-terminal-receipt.json').exists())
            self.assertEqual(json.loads(owner.read_bytes()), lease)
            self.assertEqual(json.loads((self.run / 'runner.json').read_bytes()), self.runner)
            probe.return_value._assert_powered_off.assert_called()
            probe.return_value.complete.assert_not_called()
            probe.return_value.ensure_ready.assert_not_called()
            finalization.RetainedVMFinalization.assert_not_called()
            finalization._cleanup_vm_tasks.assert_not_called()

    def test_success_preserves_original_worker_and_application_evidence(self):
        before = {name: (self.run / name).read_bytes() for name in finalization.ORIGINAL_FILES}
        self.finalize()
        self.assertEqual(before, {name: (self.run / name).read_bytes() for name in finalization.ORIGINAL_FILES})
        value = supervisor.verified_result_view(self.identifier)
        self.assertEqual(value["finalization_status"], "verified")
        self.assertEqual(value["original_runner_status"], "failed")
        self.assertEqual(value["original_runner_exit"], 1)
        self.assertEqual(value["vm_power_status"], "stopped")

    def test_idempotent_success_rechecks_live_without_vm_ssh_cleanup_or_shutdown(self):
        self.finalize()
        finalization._cleanup_vm_tasks.reset_mock()
        self.lease.complete.reset_mock()
        finalization._doctor_checks.reset_mock()
        self.finalize()
        self.lease.complete.assert_not_called()
        finalization._cleanup_vm_tasks.assert_not_called()
        finalization._doctor_checks.assert_called_once()
        self.assertFalse(finalization._doctor_checks.call_args.kwargs["include_vm"])

    def test_result_write_failure_resumes_from_verified_stopped_vm_record(self):
        original_write = supervisor._write_json

        def fail_result(path, value):
            if path.name == "finalization-result.json":
                raise OSError("disk write rejected")
            return original_write(path, value)

        with mock.patch.object(supervisor, "_write_json", side_effect=fail_result):
            with self.assertRaises(OSError):
                self.finalize()
        finalization._cleanup_vm_tasks.reset_mock()
        finalization._doctor_checks.reset_mock()
        self.finalize()
        finalization._cleanup_vm_tasks.assert_not_called()
        self.assertTrue(all(call.kwargs.get("include_vm") is False for call in finalization._doctor_checks.call_args_list))
        self.assertTrue((self.run / "finalization-result.json").exists())

    def test_last_owner_commit_failure_can_retry_only_verified_local_completion(self):
        original_complete = self.lease.complete.side_effect

        def fail_owner(**kwargs):
            original_complete(**kwargs)
            raise OSError("owner commit rejected")

        self.lease.complete.side_effect = fail_owner
        with self.assertRaises(OSError):
            self.finalize()
        self.lease.complete.side_effect = original_complete
        finalization._cleanup_vm_tasks.reset_mock()
        self.finalize()
        finalization._cleanup_vm_tasks.assert_not_called()
        self.assertEqual(self.lease.complete.call_count, 2)

    def test_live_failed_pid_and_uncertain_process_identity_are_rejected(self):
        for returned in ("old", RuntimeError("access denied")):
            with self.subTest(returned=returned), mock.patch.object(finalization, "_process_identity", **({"side_effect": returned} if isinstance(returned, Exception) else {"return_value": returned})):
                with self.assertRaises(RuntimeError):
                    self.finalize()
                self.lease.complete.assert_not_called()

    def test_wrong_worker_identity_or_status_is_rejected(self):
        for field, value in (("status", "running"), ("exit_code", 0), ("commit", "b" * 40), ("runner_sha256", "e" * 64), ("pid", None)):
            with self.subTest(field=field):
                self.write("runner.json", {**self.runner, field: value})
                with self.assertRaisesRegex(RuntimeError, "identified failed"):
                    self.finalize()
        self.lease.complete.assert_not_called()

    def test_unconsumed_changed_image_doctor_or_owner_failure_never_shuts_down(self):
        for target in ("_remote_consumed", "_doctor_checks", "RetainedVMFinalization"):
            with self.subTest(target=target), mock.patch.object(finalization, target, side_effect=RuntimeError("unproven")):
                with self.assertRaises(RuntimeError):
                    self.finalize()
                self.lease.complete.assert_not_called()
                self.assertFalse((self.run / "finalization-result.json").exists())

    def test_original_evidence_or_helper_drift_rejects_formal_verification(self):
        self.finalize()
        original_bytes = (self.run / "state.json").read_bytes()
        self.write("state.json", {"schema": 1, "changed": True})
        with self.assertRaisesRegex(RuntimeError, "original evidence differs"):
            supervisor.verified_result_view(self.identifier)
        (self.run / "state.json").write_bytes(original_bytes)
        with mock.patch.object(finalization, "_helper_identity", return_value={**self.helper, "commit_sha": "d" * 40}):
            with self.assertRaisesRegex(RuntimeError, "original evidence differs"):
                supervisor.verified_result_view(self.identifier)

    def test_finalization_record_drift_or_unverified_vm_owner_is_rejected(self):
        self.finalize()
        result = json.loads((self.run / "finalization-result.json").read_text())
        self.write("finalization-result.json", {**result, "checks_sha256": "e" * 64})
        with self.assertRaisesRegex(RuntimeError, "checksum differs"):
            supervisor.verified_result_view(self.identifier)
        self.write("finalization-result.json", result)
        with mock.patch.object(finalization, "verify_retained_finalization", side_effect=RuntimeError("owner unproven")):
            with self.assertRaisesRegex(RuntimeError, "owner unproven"):
                supervisor.verified_result_view(self.identifier)

    def test_failed_runner_without_finalization_is_still_rejected(self):
        with self.assertRaisesRegex(RuntimeError, "not successfully terminal"):
            supervisor.verified_result_view(self.identifier)

    def test_recorded_checks_reject_extra_remote_sensitive_fields(self):
        self.finalize()
        checks = json.loads((self.run / "finalization-checks.json").read_text())
        checks["production"]["raw_log"] = "never expose"
        self.write("finalization-checks.json", checks)
        with self.assertRaisesRegex(RuntimeError, "allowlist"):
            finalization.finalized_result_view(self.identifier)

    def test_status_retains_failed_runner_and_projects_independent_verified_cleanup(self):
        self.finalize()
        self.write("vm-lifecycle.json", {"schema": 1})  # Same original fixture bytes.
        value = supervisor.status_view(self.identifier)
        self.assertEqual(value["runner_status"], "failed")
        self.assertEqual(value["runner_exit"], 1)
        self.assertEqual(value["finalization_status"], "verified")
        self.assertEqual(value["vm_cleanup_status"], "verified")

    def test_remote_probe_requires_consumed_signature_claim_inventory_and_current_identity(self):
        manifest = {**self.manifest, "release_asset_sha256": {".agents/skills/sub2api-production-deploy/scripts/maintenance/release/context.sh": "e" * 64}}
        ssh = mock.Mock()
        ssh.run.return_value.values = self.production
        ssh.deployment_environment = SimpleNamespace(
            public_domain="sub2api.example.test",
            direct_route={"address": "198.51.100.10", "observer": "direct-observer", "target_node": "app-node"},
            relay_route={"address": "198.51.100.20", "observer": "relay-observer", "target_node": "app-node"},
            assert_current=mock.Mock(),
        )
        backup = {"pre_switch_image_id": "sha256:" + "c" * 64, "artifact": "fixture.tar.age", "transport_artifact": "transport.tar.age", "artifact_size": "1", "artifact_sha256": "d" * 64, "release_sha256": "d" * 64, "traffic_preserved": "true", "redis_backup_mode": "rdb", "no_restart_path_proven": "true", "local_restore_point_ready": "true"}
        REMOTE_CONSUMED(ssh, manifest, self.candidate, finalization._original_hashes(self.run), backup_evidence=backup)
        script = ssh.run.call_args_list[0].args[1]
        for required in ("sha256sum --strict -c CLAIM_SHA256SUMS", "openssl pkeyutl -verify", "root:root:400:1", "gate.sig", ".active-release", "candidate_image_id=", "flock -xn", "test \"$container\" = sub2api"):
            self.assertIn(required, script)

    def test_doctor_filters_snapshot_and_checks_live_application_migration_catalog(self):
        snapshot = {"current_image_id": self.candidate, "production_current_commit_sha": "a" * 40, "schema_migrations": []}
        remote = {**self.doctor, "production_snapshot_b64": base64.b64encode(canonical_json(snapshot)).decode(), "backup_public_ip": "do-not-persist"}
        doctor_mock = mock.Mock()
        doctor_mock.run.side_effect = [{"local_ready": "true", "host_keys_ready": "true"}, remote]
        with mock.patch.object(finalization, "ReleaseDoctor", return_value=doctor_mock):
            values = DOCTOR_CHECKS({**self.manifest, "schema": 2, "migration_catalog": []}, self.helper, mock.Mock())
        self.assertNotIn("production_snapshot_b64", values)
        self.assertNotIn("backup_public_ip", values)
        self.assertEqual(values["migration_catalog_verified"], "true")

    def test_doctor_consumes_real_backup_relay_health_producer(self):
        environment = SimpleNamespace(
            public_domain="sub2api.example.test",
            relay_route={"address": "198.51.100.20", "observer": "relay-observer"},
            deployment={"backup_upload": {"node": "backup-uploader"}},
            profile_values=lambda: {}, assert_current=lambda: None,
        )
        producer_runner = SimpleNamespace(
            deployment_environment=environment, assert_configuration_current=lambda: None,
            run=mock.Mock(side_effect=[
                SimpleNamespace(values={"backup_ready": "true", "backup_free_bytes": "9000000000"}),
                SimpleNamespace(values={"relay_external_health": "pass", "relay_health_curl_exit": "0", "relay_health_http_code": "200", "relay_health_attempts": "1"}),
            ]),
        )
        produced = ReleaseDoctor("265", runner=producer_runner, environment=environment).check_backup()
        self.assertEqual(produced, {"backup_ready": "true", "backup_free_bytes": "9000000000", "relay_external_health": "pass"})
        self.assertEqual(producer_runner.run.call_args.args[0], "relay-observer")
        self.assertEqual(producer_runner.run.call_args.args[2], {"relay_external_health", "relay_health_curl_exit", "relay_health_http_code", "relay_health_attempts"})
        remote = {key: value for key, value in self.doctor.items() if key not in {"backup_ready", "relay_external_health"}}
        remote.update(produced)
        for include_vm in (True, False):
            with self.subTest(include_vm=include_vm):
                doctor = mock.Mock()
                doctor.run.side_effect = [{"local_ready": "true", "host_keys_ready": "true"}, remote]
                with mock.patch.object(finalization, "ReleaseDoctor", return_value=doctor):
                    checked = DOCTOR_CHECKS(self.manifest, self.helper, mock.Mock(), include_vm=include_vm)
                self.assertEqual(checked["relay_external_health"], "pass")
                self.assertNotIn("dmit_external_health", checked)

    def test_relay_health_or_application_drift_blocks_completion_before_owner_release(self):
        before = {name: (self.run / name).read_bytes() for name in finalization.ORIGINAL_FILES}
        for drift in ("missing", "failed", "legacy_only", "image", "application_commit"):
            with self.subTest(drift=drift):
                remote = dict(self.doctor)
                if drift in {"missing", "legacy_only"}:
                    remote.pop("relay_external_health")
                if drift == "legacy_only":
                    remote["dmit_external_health"] = "pass"
                elif drift == "failed":
                    remote["relay_external_health"] = "fail"
                elif drift == "image":
                    remote["production_current_image_id"] = "sha256:" + "e" * 64
                elif drift == "application_commit":
                    remote["production_current_commit_sha"] = "e" * 40
                doctor = mock.Mock()
                doctor.run.side_effect = lambda nodes: {"local_ready": "true", "host_keys_ready": "true"} if nodes == ("local",) else remote
                with mock.patch.object(finalization, "ReleaseDoctor", return_value=doctor), mock.patch.object(finalization, "_doctor_checks", side_effect=DOCTOR_CHECKS):
                    with self.assertRaisesRegex(RuntimeError, "doctor evidence is incomplete|different application identity"):
                        self.finalize(preserve=True)
                self.lease.complete.assert_not_called()
                finalization._cleanup_vm_tasks.assert_not_called()
                for name in ("finalization-checks.json", "vm-finalization.json", "finalization-result.json"):
                    self.assertFalse((self.run / name).exists())
                self.assertEqual(before, {name: (self.run / name).read_bytes() for name in finalization.ORIGINAL_FILES})

    def test_recorded_doctor_accepts_relay_and_rejects_legacy_external_health_field(self):
        self.finalize(preserve=True)
        checks = json.loads((self.run / "finalization-checks.json").read_bytes())
        originals = finalization._original_hashes(self.run)
        finalization._validate_checks(self.run, checks, self.manifest, self.helper, originals)
        self.assertEqual(checks["doctor"]["relay_external_health"], "pass")
        for retain_relay in (True, False):
            with self.subTest(retain_relay=retain_relay):
                doctor = {**checks["doctor"], "dmit_external_health": "pass"}
                if not retain_relay:
                    doctor.pop("relay_external_health")
                with self.assertRaisesRegex(RuntimeError, "field allowlist differs"):
                    finalization._validate_checks(self.run, {**checks, "doctor": doctor}, self.manifest, self.helper, originals)

    def test_retained_encrypted_recovery_binds_signed_baseline_and_original_backup(self):
        backup = {"pre_switch_image_id": "sha256:" + "c" * 64, "artifact": "fixture.tar.age", "transport_artifact": "transport.tar.age", "artifact_size": "1", "artifact_sha256": "d" * 64, "release_sha256": "d" * 64, "traffic_preserved": "true", "redis_backup_mode": "rdb", "no_restart_path_proven": "true", "local_restore_point_ready": "true"}
        manifest = {**self.manifest, "schema": 2, "production_current_image_id": backup["pre_switch_image_id"]}
        script = finalization._retained_recovery_script(manifest, backup)
        text = "".join(f"{field}={backup[field]}\n" for field in ("artifact", "transport_artifact", "artifact_size", "artifact_sha256", "traffic_preserved", "redis_backup_mode", "no_restart_path_proven", "local_restore_point_ready"))
        self.assertIn(hashlib.sha256(text.encode()).hexdigest() + "  backup-result", script)
        self.assertIn("sha256sum --strict -c recovery-point.age.sha256", script)
        self.assertIn("root:root:600:1", script)
        self.assertNotIn("rm ", script)
        with self.assertRaisesRegex(RuntimeError, "signed baseline"):
            finalization._retained_recovery_script({**manifest, "production_current_image_id": self.candidate}, backup)
        for field, value in (("release_sha256", "f" * 64), ("artifact_size", "0"), ("artifact", "../fixture.tar.age"), ("traffic_preserved", "false")):
            with self.subTest(field=field), self.assertRaises(RuntimeError):
                finalization._retained_recovery_script(manifest, {**backup, field: value})

    def test_preserve_success_binds_three_schema2_records_and_keeps_originals(self):
        before = {name: (self.run / name).read_bytes() for name in finalization.ORIGINAL_FILES}
        self.finalize(preserve=True)
        self.assertEqual(before, {name: (self.run / name).read_bytes() for name in finalization.ORIGINAL_FILES})
        for name in ("finalization-checks.json", "finalization-result.json", "vm-finalization.json"):
            value = json.loads((self.run / name).read_bytes())
            self.assertEqual((value["schema"], value["mode"]), (2, "preserve-running"))
        value = supervisor.verified_result_view(self.identifier)
        self.assertEqual((value["vm_power_status"], value["vm_cleanup_status"]), ("running", "preserved"))
        self.assertEqual((value["original_runner_status"], value["original_runner_exit"]), ("failed", 1))
        self.assertTrue(all(call.kwargs["include_vm"] is True for call in finalization._doctor_checks.call_args_list))

    def test_preserve_success_retry_rechecks_vm_and_never_repeats_cleanup(self):
        self.finalize(preserve=True)
        self.lease.complete.reset_mock()
        finalization._cleanup_vm_tasks.reset_mock()
        finalization._doctor_checks.reset_mock()
        self.finalize(preserve=True)
        self.lease.complete.assert_not_called()
        finalization._cleanup_vm_tasks.assert_not_called()
        finalization._doctor_checks.assert_called_once()
        self.assertTrue(finalization._doctor_checks.call_args.kwargs["include_vm"])
        with self.assertRaisesRegex(RuntimeError, "mode mismatch"):
            self.finalize()

    def test_shutdown_result_cannot_be_replayed_as_preserve(self):
        self.finalize()
        self.lease.complete.reset_mock()
        finalization._cleanup_vm_tasks.reset_mock()
        with self.assertRaisesRegex(RuntimeError, "mode mismatch"):
            self.finalize(preserve=True)
        self.lease.complete.assert_not_called()
        finalization._cleanup_vm_tasks.assert_not_called()

    def test_preserve_owner_and_result_write_failure_retry_skips_cleanup_but_keeps_vm_doctor(self):
        for failure in ("owner", "result"):
            with self.subTest(failure=failure):
                for name in ("finalization-checks.json", "finalization-result.json", "vm-finalization.json"):
                    (self.run / name).unlink(missing_ok=True)
                self.lease.record = {"vm_boot_id": "00000000-0000-0000-0000-000000000001"}
                complete = self.lease.complete.side_effect
                write = supervisor._write_json

                def fail_owner(**kwargs):
                    complete(**kwargs)
                    raise OSError("owner commit rejected")

                def fail_result(path, value):
                    if path.name == "finalization-result.json":
                        raise OSError("result commit rejected")
                    return write(path, value)

                patch = mock.patch.object(self.lease, "complete", side_effect=fail_owner) if failure == "owner" else mock.patch.object(supervisor, "_write_json", side_effect=fail_result)
                with patch, self.assertRaises(OSError):
                    self.finalize(preserve=True)
                self.assertEqual(self.lease.record["status"], "verified")
                finalization._cleanup_vm_tasks.reset_mock()
                finalization._doctor_checks.reset_mock()
                self.finalize(preserve=True)
                finalization._cleanup_vm_tasks.assert_not_called()
                self.assertTrue(all(call.kwargs["include_vm"] is True for call in finalization._doctor_checks.call_args_list))

    def test_preserve_failures_before_and_after_cleanup_do_not_create_success(self):
        for target in ("_doctor_checks", "_cleanup_vm_tasks", "complete"):
            with self.subTest(target=target):
                before = {name: (self.run / name).read_bytes() for name in finalization.ORIGINAL_FILES}
                patch = mock.patch.object(self.lease, target, side_effect=RuntimeError("completion failed")) if target == "complete" else mock.patch.object(finalization, target, side_effect=RuntimeError("preflight failed"))
                finalization._cleanup_vm_tasks.reset_mock()
                with patch, self.assertRaises(RuntimeError):
                    self.finalize(preserve=True)
                if target == "_doctor_checks":
                    finalization._cleanup_vm_tasks.assert_not_called()
                self.assertFalse((self.run / "finalization-result.json").exists())
                self.assertEqual(before, {name: (self.run / name).read_bytes() for name in finalization.ORIGINAL_FILES})

    def test_preserve_late_original_helper_and_checks_drift_reject_owner_commit(self):
        original_complete = self.lease.complete.side_effect
        for drift in ("original", "helper", "checks"):
            with self.subTest(drift=drift):
                for name in ("finalization-checks.json", "finalization-result.json", "vm-finalization.json"):
                    (self.run / name).unlink(missing_ok=True)
                self.lease.record = {"vm_boot_id": "00000000-0000-0000-0000-000000000001"}
                before = (self.run / "manifest.json").read_bytes()

                def change_before_completion(**kwargs):
                    if drift == "original":
                        self.write("manifest.json", {**self.manifest, "changed": True})
                    elif drift == "checks":
                        checks = json.loads((self.run / "finalization-checks.json").read_bytes())
                        self.write("finalization-checks.json", {**checks, "checked_at": 0})
                    else:
                        finalization._helper_identity.return_value = {**self.helper, "commit_sha": "e" * 40}
                    return original_complete(**kwargs)

                with mock.patch.object(self.lease, "complete", side_effect=change_before_completion), self.assertRaisesRegex(RuntimeError, "before owner commit"):
                    self.finalize(preserve=True)
                self.assertFalse((self.run / "finalization-result.json").exists())
                (self.run / "manifest.json").write_bytes(before)
                finalization._helper_identity.return_value = self.helper

    def test_preserve_unknown_schema_mode_and_cross_record_modes_are_rejected(self):
        self.finalize(preserve=True)
        for name in ("finalization-checks.json", "finalization-result.json", "vm-finalization.json"):
            original = (self.run / name).read_bytes()
            for change in ({"schema": 3}, {"schema": True}, {"mode": "shutdown-owned"}, {"mode": None}):
                with self.subTest(name=name, change=change):
                    self.write(name, {**json.loads(original), **change})
                    with self.assertRaises(RuntimeError):
                        supervisor.verified_result_view(self.identifier)
            (self.run / name).write_bytes(original)
        checks = json.loads((self.run / "finalization-checks.json").read_bytes())
        checks.pop("mode")
        self.write("finalization-checks.json", {**checks, "schema": 1})
        finalization._cleanup_vm_tasks.reset_mock()
        with self.assertRaisesRegex(RuntimeError, "mode mismatch"):
            self.finalize(preserve=True)
        finalization._cleanup_vm_tasks.assert_not_called()

    def test_preserve_checks_mode_is_rechecked_inside_lease(self):
        self.finalize(preserve=True)
        (self.run / "finalization-result.json").unlink()
        read = supervisor._read_json
        checks_path = self.run / "finalization-checks.json"
        reads = 0

        def changed_checks(path, **kwargs):
            nonlocal reads
            value = read(path, **kwargs)
            if path == checks_path:
                reads += 1
                if reads > 1:
                    value = {**value, "schema": 1}
                    value.pop("mode")
            return value

        self.lease.complete.reset_mock()
        with mock.patch.object(supervisor, "_read_json", side_effect=changed_checks), self.assertRaisesRegex(RuntimeError, "mode mismatch"):
            self.finalize(preserve=True)
        self.lease.complete.assert_not_called()
        self.assertFalse((self.run / "finalization-result.json").exists())

    def test_preserve_doctor_requires_complete_current_catalog_and_all_nodes(self):
        from release.migration_planner import discover_migration_catalog

        catalog = discover_migration_catalog(finalization.WORKSPACE)
        self.assertTrue(any(row["filename"] == "311_group_force_openai_ultrafast.sql" for row in catalog))
        self.assertTrue(any(row["filename"] == "312_group_usage_rollup_nonblocking_build.sql" for row in catalog))
        self.assertTrue(any(row["filename"] == "305_scoped_admin_api_keys.sql" for row in catalog))
        self.assertTrue(any(row["filename"] == "306_group_image_count_billing.sql" for row in catalog))
        self.assertTrue(any(row["filename"] == "303_group_strip_optional_image_tools.sql" for row in catalog))
        self.assertTrue(any(row["filename"] == "302_enable_gemini_image_generation_groups.sql" for row in catalog))
        self.assertTrue(any(row["filename"] == "301_upstream_cache_guard_admissions.sql" for row in catalog))
        self.assertTrue(any(row["filename"] == "298_group_scheduling_protection_policies.sql" for row in catalog))
        self.assertTrue(any(row["filename"] == "299_upstream_cache_guard_revisions.sql" for row in catalog))
        self.assertTrue(any(row["filename"] == "296_upstream_cache_guard.sql" for row in catalog))
        rows = [{"filename": row["filename"], "checksum": row["checksum"]} for row in catalog]
        for drift in ("none", "pending", "checksum", "unknown", "backup"):
            with self.subTest(drift=drift):
                observed = [dict(row) for row in rows]
                if drift == "pending":
                    observed = [row for row in observed if row["filename"] != "296_upstream_cache_guard.sql"]
                elif drift == "checksum":
                    next(row for row in observed if row["filename"] == "296_upstream_cache_guard.sql")["checksum"] = "0" * 64
                elif drift == "unknown":
                    observed.append({"filename": "999_unregistered.sql", "checksum": "0" * 64})
                snapshot = {"current_image_id": self.candidate, "production_current_commit_sha": "a" * 40, "schema_migrations": observed}
                remote = {**self.doctor, "production_snapshot_b64": base64.b64encode(canonical_json(snapshot)).decode()}
                if drift == "backup":
                    remote["backup_ready"] = "false"
                doctor = mock.Mock()
                doctor.run.side_effect = [{"local_ready": "true", "host_keys_ready": "true"}, remote]
                manifest = {**self.manifest, "schema": 2, "migration_catalog": catalog}
                with mock.patch.object(finalization, "ReleaseDoctor", return_value=doctor):
                    if drift == "none":
                        self.assertEqual(DOCTOR_CHECKS(manifest, self.helper, mock.Mock(), include_vm=True)["migration_catalog_verified"], "true")
                    else:
                        with self.assertRaises((RuntimeError, ValueError)):
                            DOCTOR_CHECKS(manifest, self.helper, mock.Mock(), include_vm=True)
                self.assertEqual(doctor.run.call_args_list[1].args[0], ("vm", "racknerd", "dmit", "backup"))


if __name__ == "__main__":
    unittest.main()
