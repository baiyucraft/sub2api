from __future__ import annotations

import sys
import unittest
import os
import shutil
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import yaml


DEPLOY_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(DEPLOY_ROOT))

from release.doctor import ReleaseDoctor, import_trusted_host_keys
from release.worker_errors import DoctorFailure, failure_details
from release.production_bootstrap import bootstrap_production
from release.process import run_hidden
from release.environment import load_deployment_environment
from test_deployment_environment import fixture_config


class DoctorTest(unittest.TestCase):
    @staticmethod
    def environment():
        return SimpleNamespace(
            public_domain="sub2api.example.test",
            direct_route={"address": "198.51.100.10", "observer": "app", "target_node": "app"},
            relay_route={"address": "198.51.100.20", "observer": "backup", "target_node": "app"},
            servers={"upload": {"host": "upload.example.test"}},
            deployment={
                "backup_upload": {"node": "upload", "user": "fixture", "key_path": "/tmp/fixture-key", "port": 2202},
                "relay_probe": {
                    "node": "relay", "service": "sub2api-relay.service", "listen_address": "192.0.2.10",
                    "allowed_sources": ["192.0.2.0/24"], "listen_port": 1080,
                    "legacy_port": 8888, "connect_port": 1030,
                },
                "vm_health": {"address": "127.0.0.1", "port": 18080},
            },
            profile_values=lambda: {
                "public_domain": "sub2api.example.test",
                "direct_public_ip": "198.51.100.10",
                "relay_public_ip": "198.51.100.20",
            },
            assert_current=mock.Mock(),
        )

    def doctor(self, profile="182", *, runner=None, commit=None):
        runner_adapter = None
        if runner is not None:
            runner_adapter = SimpleNamespace(
                run=runner.run,
                assert_configuration_current=lambda: None,
                deployment_environment=None,
            )
        return ReleaseDoctor(profile, commit=commit, runner=runner_adapter, environment=self.environment())

    def vm_script(self):
        runner = mock.Mock()
        runner.run.return_value.values = {"vm_ready": "true", "vm_free_bytes": str(20 * 1024 ** 3), "vm_database_bytes": "0", "vm_release_unit_status": "verified"}
        self.doctor("268", runner=runner).check_vm()
        return runner.run.call_args.args[1]

    def bash(self):
        candidate = Path("C:/Program Files/Git/bin/bash.exe")
        value = str(candidate) if candidate.is_file() else shutil.which("bash")
        if not value:
            self.skipTest("Bash is required for the inert VM doctor preflight fixture")
        return value

    def test_vm_unit_lock_missing_symlink_or_permissions_fail_before_open(self):
        self.check_vm_unit_lock_fixtures(("missing", "bad-mode", "healthy"))

    def test_vm_unit_lock_real_symlink_is_rejected_before_touching_target(self):
        self.check_vm_unit_lock_fixtures(("symlink",))

    def check_vm_unit_lock_fixtures(self, kinds):
        lines = self.vm_script().splitlines()
        start = lines.index('unit_lock=/usr/local/libexec/.sub2api-release-unit.lock')
        end = lines.index('flock -s 8')
        self.assertEqual(lines[start + 1:start + 3], ['test -f "$unit_lock"', 'test ! -L "$unit_lock"'])
        checks = "\n".join(lines[start + 1:end + 1])
        for kind in kinds:
            with self.subTest(kind=kind), tempfile.TemporaryDirectory(prefix="doctor-lock-fixture-") as directory:
                root = Path(directory)
                lock = root / "unit.lock"
                target = root / "untouched-target"
                target.write_bytes(b"sentinel")
                marker = root / "stat-reached"
                if kind in ("bad-mode", "healthy"):
                    lock.touch()
                environment = {**os.environ, "LOCK_PATH": lock.as_posix(), "TARGET_PATH": target.as_posix(),
                               "STAT_MARKER": marker.as_posix(), "MODE": "root:root:644:1" if kind == "bad-mode" else "root:root:600:1"}
                environment.pop("BASH_ENV", None)
                environment.pop("ENV", None)
                prepare = 'ln -s "$TARGET_PATH" "$LOCK_PATH"\ntest -L "$LOCK_PATH"\nprintf "SYMLINK_READY\\n"\n' if kind == "symlink" else ""
                stubs = ('stat() { printf x >> "$STAT_MARKER"; printf "%s\\n" "$MODE"; }\n'
                         'flock() { test "$*" = "-s 8"; }\n')
                script = ('set -Eeuo pipefail\n' + prepare + stubs + 'unit_lock="$LOCK_PATH"\n' + checks
                          + "\nprintf 'LOCK_CHECK_PASSED\\n'\n")
                result = run_hidden([self.bash(), "--noprofile", "--norc", "-s"], input=script, env=environment,
                                    text=True, capture_output=True, timeout=10)
                if kind == "symlink" and "SYMLINK_READY" not in result.stdout:
                    self.skipTest("Host Bash cannot prepare a real symlink; this guard scenario was not verified")
                self.assertEqual(target.read_bytes(), b"sentinel")
                if kind == "healthy":
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertIn("LOCK_CHECK_PASSED", result.stdout)
                else:
                    self.assertNotEqual(result.returncode, 0)
                    self.assertNotIn("LOCK_CHECK_PASSED", result.stdout)
                    if kind in ("missing", "symlink"):
                        self.assertFalse(marker.exists())
                    if kind == "symlink":
                        self.assertIn("SYMLINK_READY", result.stdout, result.stderr)
                    if kind == "missing":
                        self.assertFalse(lock.exists())

    def test_vm_directory_and_asset_assertions_stop_before_later_checks(self):
        script = self.vm_script()
        # Select actual VM directory assertions independently of profile paths.
        lines = script.splitlines()
        start = lines.index('flock -s 8') + 1
        directory_lines = lines[start:start + 6]
        self.assertEqual(len(directory_lines), 6)
        self.assertTrue(all('&&' not in line for line in directory_lines))
        for position, line in enumerate(directory_lines):
            with self.subTest(directory_assertion=position):
                code = 'set -Eeuo pipefail\n' + line
                if line.startswith("test ! -L"):
                    code = 'set -Eeuo pipefail\ntest() { if [[ $1 == "!" && $2 == -L ]]; then return 1; fi; command test "$@"; }\n' + line
                environment = dict(os.environ, MISSING_PATH="/nonexistent-doctor-fixture-path")
                environment.pop("BASH_ENV", None)
                environment.pop("ENV", None)
                # Missing checks are executed against their exact asserted path.
                if line.startswith("test -d"):
                    code = 'set -Eeuo pipefail\n' + 'test -d "$MISSING_PATH"'
                result = run_hidden([self.bash(), "-s"], input=code + "\nprintf 'LATER_CHECK_REACHED\\n'\n",
                                    env=environment, text=True, capture_output=True, timeout=10)
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn("LATER_CHECK_REACHED", result.stdout)
        self.assertIn('  test -f "$asset"\n  test ! -L "$asset"\n  required_value=$(stat', script)
        self.assertIn('  test -f "$asset"\n  test ! -L "$asset"\ndone', script)

    def test_dmit_check_requires_release_proxy_and_disables_legacy_proxy(self) -> None:
        runner = mock.Mock()
        runner.run.return_value.values = {
            "dmit_ready": "true",
            "proxy_v2_ready": "true",
            "release_proxy_ready": "true",
            "legacy_proxy_disabled": "true",
        }
        self.doctor(runner=runner).check_dmit()
        script = runner.run.call_args.args[1]
        allowed = runner.run.call_args.args[2]
        self.assertIn("tinyproxy.service", script)
        self.assertIn('systemctl is-active "$RELAY_SERVICE"', script)
        self.assertIn('sport = :"$RELAY_LISTEN_PORT"', script)
        self.assertIn('sport = :"$RELAY_LEGACY_PORT"', script)
        self.assertIn('grep -Fqx "ConnectPort $RELAY_CONNECT_PORT"', script)
        self.assertIn("release_proxy_ready", allowed)
        self.assertIn("legacy_proxy_disabled", allowed)

    def test_complete_repo_host_key_snapshot_does_not_read_user_home(self) -> None:
        private_hosts = mock.Mock()
        private_hosts.lookup.return_value = {"ssh-ed25519": mock.Mock()}
        ssh_config = mock.Mock()
        ssh_config.read_text.return_value = "servers:\n  vm:\n    host: vm.example\n"
        known_hosts = mock.Mock()
        known_hosts.exists.return_value = True
        with (
            mock.patch("release.doctor.SSH_CONFIG", ssh_config),
            mock.patch("release.doctor.KNOWN_HOSTS", known_hosts),
            mock.patch("release.doctor.paramiko.HostKeys", return_value=private_hosts),
            mock.patch("release.doctor.pathlib.Path.home", side_effect=AssertionError("user home must not be read")),
        ):
            import_trusted_host_keys()
        private_hosts.load.assert_called_once()
        private_hosts.save.assert_not_called()

    def test_local_git_reads_use_retrying_helper(self) -> None:
        commit = "a" * 40
        profile = {"origin": "https://example.invalid/repo.git"}
        outputs = ["", profile["origin"] + "\n", commit + "\n", b""]
        with (
            mock.patch("release.doctor.get_profile", return_value=profile),
            mock.patch("release.doctor.SSH_CONFIG", mock.Mock(is_file=mock.Mock(return_value=True))),
            mock.patch("release.doctor.TRUSTED_KEY", mock.Mock(is_file=mock.Mock(return_value=True))),
            mock.patch("release.doctor.import_trusted_host_keys"),
            mock.patch("release.doctor._git_output", side_effect=outputs) as git_output,
        ):
            self.assertEqual(
                self.doctor(commit=commit, runner=mock.Mock()).check_local(),
                {"local_ready": "true", "host_keys_ready": "true"},
            )
        self.assertEqual(git_output.call_count, 4)
        self.assertEqual(git_output.call_args_list[-1].args[0][1:3], ["merge-base", "--is-ancestor"])

    def test_requested_nodes_only_are_checked(self) -> None:
        doctor = self.doctor(runner=mock.Mock())
        doctor.check_vm = mock.Mock(return_value={"vm_ready": "true"})
        doctor.check_backup = mock.Mock(return_value={"backup_ready": "true"})
        result = doctor.run(("vm", "backup"))
        self.assertEqual(result, {"vm_ready": "true", "backup_ready": "true"})

    def test_failure_stops_later_nodes(self) -> None:
        doctor = self.doctor(runner=mock.Mock())
        doctor.check_vm = mock.Mock(side_effect=RuntimeError("vm failed"))
        doctor.check_backup = mock.Mock()
        with self.assertRaisesRegex(RuntimeError, "doctor.vm failed"):
            doctor.run(("vm", "backup"))
        doctor.check_backup.assert_not_called()

    def test_bootstrap_does_not_check_or_create_a_canary_key(self) -> None:
        runner = mock.Mock()
        runner.run.return_value.values = {"production_bootstrap": "true"}
        bootstrap_production("182", runner)
        scripts = "\n".join(call.args[1] for call in runner.run.call_args_list)
        allowed = runner.run.call_args.args[2]
        self.assertNotIn("SELECT key FROM api_keys", scripts)
        self.assertNotIn("canary-api-key", scripts)
        self.assertNotIn("docker system prune", scripts)
        self.assertNotIn("install -o root -g root -m 644", scripts)
        self.assertNotIn("systemctl daemon-reload", scripts)
        health_check = scripts.index("for container in sub2api-postgres sub2api-redis")
        first_app_check = scripts.index("docker inspect -f '{{.State.Health.Status}}' sub2api", scripts.index('if test ! -e "$active_slot"'))
        claim_check = scripts.index("test ! -e /opt/sub2api/releases/.active-release")
        directory_install = scripts.index("install -d -m 700")
        self.assertLess(health_check, directory_install)
        self.assertLess(claim_check, directory_install)
        self.assertGreater(first_app_check, directory_install)
        self.assertIn("active_container=$(sed -n 's/^container=//p'", scripts)
        self.assertIn("legacy_proxy_count=$(grep -Ec", scripts)
        self.assertNotIn("proxy_request_buffering", scripts)
        self.assertNotIn("sub2api_upstream", scripts)
        self.assertNotIn("nginx_ingress_policy", allowed)

    def test_racknerd_doctor_requires_managed_ingress_policy(self) -> None:
        runner = mock.Mock()
        runner.run.return_value.values = {"racknerd_ready": "true"}
        self.doctor(runner=runner).check_racknerd()
        script = runner.run.call_args.args[1]
        allowed = runner.run.call_args.args[2]
        self.assertIn("require_ingress_policy=true", script)
        self.assertIn("sub2api-release-ingress.conf", script)
        self.assertIn("proxy_request_buffering on;", script)
        self.assertIn("proxy_buffering off;", script)
        self.assertIn("sub2api-release-observability.conf", script)
        self.assertIn("sub2api-upstream-access", script)
        self.assertIn("nginx -T", script)
        self.assertNotIn("conflicting server name|duplicate", script)
        self.assertIn("nginx_ingress_policy", allowed)

    def test_racknerd_pre_gate_doctor_allows_ingress_update(self) -> None:
        runner = mock.Mock()
        runner.run.return_value.values = {"racknerd_ready": "true"}
        self.doctor(runner=runner).check_racknerd(require_ingress_policy=False)
        script = runner.run.call_args.args[1]
        self.assertIn("require_ingress_policy=false", script)
        self.assertIn("nginx_ingress_policy=needs_update", script)

    def test_racknerd_snapshot_allowlists_verified_production_commit(self) -> None:
        runner = mock.Mock()
        runner.run.return_value.values = {"racknerd_ready": "true"}
        self.doctor(runner=runner).check_racknerd(require_ingress_policy=False)
        script = runner.run.call_args.args[1]
        allowed = runner.run.call_args.args[2]
        self.assertIn("active_image_ref=$(docker inspect -f '{{.Config.Image}}'", script)
        self.assertIn("production_current_commit_sha=", script)
        self.assertIn("docker image inspect -f '{{.Id}}'", script)
        self.assertIn("resolve_production_commit \"$active_image\" \"$active_image_ref\"", script)
        self.assertIn("{{json .RepoTags}}", script)
        self.assertIn("production_current_commit_sha:$commit", script)
        self.assertIn("production_current_commit_sha", allowed)

    def test_run_forwards_ingress_policy_mode_only_to_racknerd(self) -> None:
        doctor = self.doctor(runner=mock.Mock())
        doctor.check_racknerd = mock.Mock(return_value={"racknerd_ready": "true"})
        doctor.check_backup = mock.Mock(return_value={"backup_ready": "true"})
        doctor.run(("racknerd", "backup"), require_ingress_policy=False)
        doctor.check_racknerd.assert_called_once_with(require_ingress_policy=False)
        doctor.check_backup.assert_called_once_with()

    def test_recovery_doctor_binds_local_and_remote_claim_to_the_same_gate(self) -> None:
        identifier = "293-0123456789ab-1700000000-01234567"
        image = "sha256:" + "a" * 64
        signature = b"s" * 64
        document = {"manifest": {"release_id": identifier}, "evidence": {"production_current_image_id": image}}
        gate_bytes = b'{"fixture":"gate"}\n'
        inspection = {
            "release_id": identifier, "decision": "coordinated_restore_required",
            "active_claim": "matching", "runner_exit_proven": True, "runner_alive": False,
            "candidate_exists": "false", "ingress_transaction": "recovery_restored",
            "running_image_id": image,
        }
        runner = mock.Mock()
        runner.run.return_value.values = {"racknerd_ready": "true"}
        doctor = self.doctor("242", runner=runner)
        with (
            mock.patch("release.supervisor._run_dir", return_value=Path("fixture")),
            mock.patch("release.supervisor._json_snapshot", return_value=(document, gate_bytes)),
            mock.patch("release.supervisor._inspect_reconciliation", return_value=inspection) as inspect,
            mock.patch("release.doctor.read_replaceable_bytes", return_value=signature),
        ):
            doctor.run(("racknerd",), require_ingress_policy=False, recovery_release_id=identifier)
            inspect.assert_called_once_with(identifier)
            self.assertEqual(runner.run.call_args.args[0], "app")
            script = runner.run.call_args.args[1]
            runner.run.reset_mock()
            inspect.return_value = {**inspection, "active_claim": "other"}
            with self.assertRaisesRegex(RuntimeError, "production claim is unproven"):
                doctor.check_racknerd(recovery_release_id=identifier)
            runner.run.assert_not_called()
        self.assertIn(f'test "$active_image" = {image}', script)
        lines = script.splitlines()
        start = lines.index("production_lock=/run/lock/sub2api-production-release.lock")
        end = lines.index("active_slot=/opt/sub2api/active-app")
        checks = "\n".join(lines[start:end])
        checks = checks.replace("/run/lock/sub2api-production-release.lock", '"$FIXTURE/lock"')
        checks = checks.replace("/opt/sub2api/releases/.active-release", '"$FIXTURE/claim"')
        environment = {key: value for key, value in os.environ.items() if key not in {"BASH_ENV", "ENV"}}
        for case in ("matching", "other_release", "extra_line", "gate_drift", "signature_drift", "symlink"):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                claim = root / "claim"
                claim.mkdir()
                (root / "lock").touch()
                (claim / "release_id").write_bytes(f"release_id={identifier}\n".encode())
                (claim / "gate.json").write_bytes(gate_bytes)
                (claim / "gate.sig").write_bytes(signature)
                (claim / "CLAIM_SHA256SUMS").touch()
                if case == "other_release":
                    (claim / "release_id").write_bytes(b"release_id=other\n")
                elif case == "extra_line":
                    (claim / "release_id").write_bytes(f"release_id={identifier}\nunknown=true\n".encode())
                elif case == "gate_drift":
                    (claim / "gate.json").write_bytes(b"changed")
                elif case == "signature_drift":
                    (claim / "gate.sig").write_bytes(b"x" * 64)
                stubs = r'''set -Eeuo pipefail
test() {
  if [[ $1 == '!' && $2 == -L && $3 == "$FIXTURE/claim/release_id" && $CASE_NAME == symlink ]]; then
    return 1
  fi
  command test "$@"
}
stat() {
  case "$2" in
    %d:%i:%u:%g:%a:%h) printf '12:34:0:0:600:1\n' ;;
    %u:%g:%a) printf '0:0:700\n' ;;
    %u:%g:%a:%h) printf '0:0:400:1\n' ;;
    *) return 1 ;;
  esac
}
flock() { [[ $* == '-sn 8' ]]; }
openssl() { [[ $1 == pkeyutl && $2 == -verify ]]; }
'''
                result = run_hidden(
                    [self.bash(), "--noprofile", "--norc", "-s"],
                    input=stubs + checks + "\nprintf 'PROBE_READY\\n'\n",
                    env={**environment, "FIXTURE": root.as_posix(), "CASE_NAME": case},
                    text=True, capture_output=True, timeout=10,
                )
                self.assertEqual(result.returncode == 0, case == "matching", result.stderr)
                self.assertEqual(result.stdout, "PROBE_READY\n" if case == "matching" else "")

    def test_backup_health_route_uses_configured_observer_and_upload_node(self) -> None:
        runner = mock.Mock()
        runner.run.side_effect = [
            mock.Mock(values={"backup_ready": "true", "backup_free_bytes": "1024"}),
            mock.Mock(values={"relay_external_health": "pass", "relay_health_curl_exit": "0", "relay_health_http_code": "200", "relay_health_attempts": "1"}),
        ]
        values = self.doctor(runner=runner).check_backup()
        self.assertEqual(values, {"backup_ready": "true", "backup_free_bytes": "1024", "relay_external_health": "pass"})
        self.assertEqual(runner.run.call_args_list[1].args[2], {"relay_external_health", "relay_health_curl_exit", "relay_health_http_code", "relay_health_attempts"})
        self.assertEqual(runner.run.call_args_list[0].args[0], "upload")
        self.assertEqual(runner.run.call_args_list[1].args[0], "backup")
        self.assertIn("--resolve sub2api.example.test:443:198.51.100.20", runner.run.call_args_list[1].args[1])

    def test_two_environment_files_drive_the_same_doctor_code(self) -> None:
        for index in (1, 2):
            with self.subTest(environment=index), tempfile.TemporaryDirectory() as temporary:
                document = fixture_config()
                deployment = document["deployment"]
                deployment["public_domain"] = f"app-{index}.example.test"
                deployment["health_routes"]["relay"]["address"] = f"203.0.113.{index}"
                deployment["backup_upload"]["user"] = f"fixture{index}"
                deployment["backup_upload"]["key_path"] = f"/tmp/fixture-{index}-key"
                deployment["backup_upload"]["port"] = 2200 + index
                document["servers"]["upload-node"]["host"] = f"upload-{index}.example.test"
                deployment["relay_probe"]["service"] = f"relay-{index}.service"
                deployment["relay_probe"]["listen_address"] = f"192.0.2.{index}"
                deployment["vm_health"] = {"address": f"198.51.100.{index}", "port": 8200 + index}
                path = Path(temporary) / ".ssh.local"
                path.write_text(yaml.safe_dump(document), encoding="utf-8")
                environment = load_deployment_environment(path)
                run = mock.Mock(return_value=mock.Mock(values={"relay_external_health": "pass", "relay_health_curl_exit": "0", "relay_health_http_code": "200", "relay_health_attempts": "1"}))
                runner = SimpleNamespace(run=run, assert_configuration_current=lambda: None)
                doctor = ReleaseDoctor("182", runner=runner, environment=environment)
                doctor.check_backup()
                doctor.check_dmit()
                doctor.check_vm()
                doctor.check_racknerd()
                scripts = "\n".join(call.args[1] for call in run.call_args_list)
                self.assertIn(f"app-{index}.example.test:443:203.0.113.{index}", scripts)
                self.assertIn(f"fixture{index}@upload-{index}.example.test", scripts)
                self.assertIn(f"/tmp/fixture-{index}-key -p {2200 + index}", scripts)
                self.assertIn(f"RELAY_SERVICE=relay-{index}.service", scripts)
                self.assertIn(f"http://198.51.100.{index}:{8200 + index}/health", scripts)

    def test_remote_scripts_do_not_contain_control_characters(self) -> None:
        runner = mock.Mock()
        runner.run.return_value.values = {"racknerd_ready": "true"}
        self.doctor(runner=runner).check_racknerd()
        script = runner.run.call_args.args[1]
        self.assertTrue(all(character in "\n\t" or ord(character) >= 32 for character in script))
        self.assertIn("production_migration_status=verified", script)
        self.assertIn("production_migration_status=absent", script)
        self.assertIn("if ssh -i /tmp/fixture-key -p 2202", script)
        self.assertIn("fixture@upload.example.test doctor-probe", script)
        self.assertNotIn("192.0.2.29", script)

        bootstrap_runner = mock.Mock()
        bootstrap_runner.run.return_value.values = {"production_bootstrap": "true"}
        bootstrap_production("182", bootstrap_runner)
        bootstrap_scripts = "\n".join(call.args[1] for call in bootstrap_runner.run.call_args_list)
        self.assertTrue(all(character in "\n\t" or ord(character) >= 32 for character in bootstrap_scripts))

    def test_racknerd_readonly_probe_retries_transport_loss(self) -> None:
        runner = mock.Mock()
        success = mock.Mock(values={"racknerd_ready": "true"})
        runner.run.side_effect = [RuntimeError("racknerd stage failed with exit code -1; remote stderr withheld"), success]
        doctor = self.doctor(runner=runner)
        with mock.patch("release.doctor.time.sleep") as sleep:
            result = doctor._run_racknerd_readonly("printf ok", {"racknerd_ready"}, timeout=300)
        self.assertEqual(result, {"racknerd_ready": "true"})
        self.assertEqual(runner.run.call_count, 2)
        sleep.assert_called_once_with(2)

    def test_racknerd_readonly_probe_does_not_retry_remote_failure(self) -> None:
        runner = mock.Mock()
        runner.run.side_effect = RuntimeError("racknerd stage failed with exit code 1; remote stderr withheld")
        doctor = self.doctor(runner=runner)
        with self.assertRaisesRegex(RuntimeError, "exit code 1"):
            doctor._run_racknerd_readonly("false", {"racknerd_ready"}, timeout=300)
        runner.run.assert_called_once()

    def test_backup_health_retries_only_bounded_transport_failures(self):
        cases = (
            ([(35, "000"), (0, "200")], ["1"], None),
            ([(28, "000")] * 3, ["1", "2"], "transport"),
            ([(60, "000")], [], "tls"),
            ([(0, "503")], [], "http"),
            ([(35, "000"), (60, "000")], ["1"], "tls"),
        )
        for responses, delays, failure in cases:
            with self.subTest(responses=responses), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                fixture = root / "responses"
                calls = root / "calls"
                sleeps = root / "sleeps"
                fixture.write_text("".join(f"{code} {http}\n" for code, http in responses), encoding="utf-8")
                environment = {**os.environ, "RESPONSES": fixture.as_posix(), "CALLS": calls.as_posix(), "SLEEPS": sleeps.as_posix()}
                environment.pop("BASH_ENV", None)
                environment.pop("ENV", None)
                stubs = '''curl() {
  printf x >> "$CALLS"
  count=$(wc -c < "$CALLS")
  read -r code http < <(sed -n "${count}p" "$RESPONSES")
  printf 'fixture secret' >&2
  printf '%s' "$http"
  return "$code"
}
sleep() { printf '%s\\n' "$1" >> "$SLEEPS"; }
'''
                runner = mock.Mock()
                def run(node, script, allowed):
                    if node == "upload":
                        return SimpleNamespace(values={"backup_ready": "true", "backup_free_bytes": "1024"})
                    self.assertIn("--resolve sub2api.example.test:443:198.51.100.20", script)
                    self.assertNotIn("--insecure", script)
                    self.assertNotIn(" -k", script)
                    result = run_hidden([self.bash(), "--noprofile", "--norc", "-s"], input=stubs + script, env=environment,
                                        text=True, capture_output=True, timeout=10)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(result.stderr, "")
                    self.assertNotIn("secret", result.stdout)
                    return SimpleNamespace(values=dict(line.split("=", 1) for line in result.stdout.splitlines()))
                runner.run.side_effect = run
                doctor = self.doctor(runner=runner)
                if failure:
                    with self.assertRaises(DoctorFailure) as caught:
                        doctor.run(("backup",))
                    self.assertEqual(failure_details(caught.exception)["doctor_failure_code"], f"doctor_backup_health_{failure}_failed")
                else:
                    self.assertEqual(doctor.check_backup()["relay_external_health"], "pass")
                self.assertEqual(calls.read_text(), "x" * len(responses))
                self.assertEqual(sleeps.read_text().splitlines() if sleeps.exists() else [], delays)

    def test_doctor_wraps_unknown_failures_with_fixed_node_code(self):
        doctor = self.doctor(runner=mock.Mock())
        doctor.check_vm = mock.Mock(side_effect=RuntimeError("secret"))
        doctor.check_backup = mock.Mock()
        with self.assertRaises(DoctorFailure) as caught:
            doctor.run(("vm", "backup"))
        self.assertEqual(failure_details(caught.exception), {"error_type": "DoctorFailure", "doctor_failure_code": "doctor_vm_failed"})
        doctor.check_backup.assert_not_called()

    def test_failure_details_rejects_forged_doctor_code(self):
        error = RuntimeError("secret")
        error.doctor_failure_code = "doctor_backup_failed secret"
        self.assertEqual(failure_details(error), {"error_type": "RuntimeError"})


if __name__ == "__main__":
    unittest.main()
