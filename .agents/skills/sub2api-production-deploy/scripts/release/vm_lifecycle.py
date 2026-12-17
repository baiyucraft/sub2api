"""Owned, fail-closed power management for the local release VM."""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import stat
import subprocess
import time
from typing import Callable
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

import yaml
import paramiko

from .atomic import atomic_write, canonical_json, read_replaceable_bytes
from .process import run_hidden
from .ssh import SSH_CONFIG, SSHRunner
from .state import RunLock


class VMLifecycleError(RuntimeError):
    pass


@dataclass(frozen=True)
class VMSettings:
    vmrun_path: Path
    vmx_path: Path
    startup_timeout_seconds: int = 180
    shutdown_timeout_seconds: int = 180
    shared_dir: Path | None = None

    @property
    def identity(self) -> str:
        return hashlib.sha256(os.path.normcase(str(self.vmx_path)).encode()).hexdigest()


def load_settings() -> VMSettings | None:
    if not SSH_CONFIG.exists():
        return None
    try:
        document = yaml.safe_load(SSH_CONFIG.read_text(encoding="utf-8"))
        if not isinstance(document, dict):
            raise ValueError
        config = document.get("vm_lifecycle")
        if config is None:
            return None
        if not isinstance(config, dict) or type(config.get("enabled")) is not bool:
            raise ValueError
        if set(config) - {"enabled", "vmrun_path", "vmx_path", "startup_timeout_seconds", "shutdown_timeout_seconds", "shared_dir"}:
            raise ValueError
        if not config["enabled"]:
            return None
        paths = []
        for key in ("vmrun_path", "vmx_path"):
            value = config.get(key)
            if not isinstance(value, str) or not value or any(ord(c) < 32 for c in value):
                raise ValueError
            path = Path(value)
            if not path.is_absolute() or not path.is_file() or path.is_symlink():
                raise ValueError
            paths.append(path.resolve(strict=True))
        if paths[1].suffix.lower() != ".vmx":
            raise ValueError
        timeouts = []
        for key in ("startup_timeout_seconds", "shutdown_timeout_seconds"):
            value = config.get(key, 180)
            if type(value) is not int or not 30 <= value <= 600:
                raise ValueError
            timeouts.append(value)
        shared = None
        if "shared_dir" in config:
            value = config["shared_dir"]
            if not isinstance(value, str) or not value or any(ord(c) < 32 for c in value):
                raise ValueError
            shared = Path(value)
        settings = VMSettings(*paths, *timeouts, shared_dir=shared)
        if shared is not None:
            _validate_shared_dir(settings, shared)
        return settings
    except (OSError, ValueError, yaml.YAMLError) as error:
        raise VMLifecycleError("vm_lifecycle_config_invalid") from None


def _shared_dir(settings: VMSettings) -> Path:
    if settings.shared_dir is not None:
        _validate_shared_dir(settings, settings.shared_dir)
        return settings.shared_dir
    root = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / ".local" / "state"))
    return root / "sub2api-release" / "vm-lifecycle" / settings.identity


def _validate_shared_dir(settings: VMSettings, shared: Path) -> None:
    """A configured directory must refer to the existing VM ownership domain."""
    try:
        if (not shared.is_absolute() or shared != shared.resolve(strict=True)
                or shared != settings.shared_dir or shared.name != settings.identity):
            raise ValueError
        for parent in (shared, *shared.parents):
            info = parent.lstat()
            if (not stat.S_ISDIR(info.st_mode) or parent.is_symlink()
                    or getattr(info, "st_file_attributes", 0) & 0x400):
                raise ValueError
        for name in ("owner.json", "lease.lock"):
            info = (shared / name).lstat()
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                    or getattr(info, "st_file_attributes", 0) & 0x400):
                raise ValueError
        if _read_state(shared / "owner.json").get("vm_identity") != settings.identity:
            raise ValueError
    except (OSError, ValueError, RuntimeError):
        raise VMLifecycleError("vm_lifecycle_shared_dir_invalid") from None


@contextmanager
def shared_lock(settings: VMSettings, shared: Path):
    require_existing = getattr(settings, "shared_dir", None) is not None
    if require_existing:
        _validate_shared_dir(settings, shared)
    with RunLock(shared / "lease.lock", require_existing=require_existing):
        if require_existing:
            _validate_shared_dir(settings, shared)
        yield


def _state_snapshot(path: Path, *, finalization: bool = False) -> tuple[dict, bytes]:
    if path.is_symlink() or path.parent.is_symlink():
        raise VMLifecycleError("vm_lifecycle_state_unsafe")
    if not path.exists():
        return {}, b""
    try:
        if not path.is_file() or path.stat().st_size > 16384:
            raise ValueError
        raw = read_replaceable_bytes(path, max_bytes=16384)
        value = json.loads(raw.decode("utf-8"))
        if not isinstance(value, dict):
            raise ValueError
        if finalization:
            finalization_mode(value)
        elif type(value.get("schema")) is not int or value["schema"] != 1:
            raise ValueError
        return value, raw
    except (OSError, ValueError) as error:
        raise VMLifecycleError("vm_lifecycle_state_invalid") from None


def _read_state(path: Path, *, finalization: bool = False) -> dict:
    return _state_snapshot(path, finalization=finalization)[0]


def lifecycle_view(run_dir: Path) -> dict:
    state = _read_state(run_dir / "vm-lifecycle.json")
    power = state.get("vm_power_status", "unmanaged")
    cleanup = state.get("vm_cleanup_status", "not_applicable")
    return {
        "vm_power_status": power if isinstance(power, str) and power in {"unmanaged", "checking", "starting", "waiting_for_ssh", "running", "stopping", "stopped", "unknown"} else "unknown",
        "vm_started_by_release": state.get("vm_started_by_release") is True,
        "vm_cleanup_status": cleanup if isinstance(cleanup, str) and cleanup in {"not_applicable", "pending", "preserved", "running", "verified", "retained_failure", "shutdown_reply_uncertain", "failed"} else "unknown",
    }


def _assert_free(shared: Path) -> None:
    owner = _read_state(shared / "owner.json")
    if owner and owner.get("lease_status") != "released":
        raise VMLifecycleError("vm_lifecycle_reconciliation_required")


@contextmanager
def vm_guard():
    """Protect manual VM consumers without changing power or ownership."""
    settings = load_settings()
    if settings is None:
        yield
        return
    shared = _shared_dir(settings)
    if shared.is_symlink():
        raise VMLifecycleError("vm_lifecycle_state_unsafe")
    with shared_lock(settings, shared):
        _assert_free(shared)
        yield


@contextmanager
def recovery_vm_guard(identifier: str, *, stopped_helper_dir: Path | None = None):
    """Validate a helper on the idle VM retained by an interrupted recovery."""
    from . import supervisor

    run_dir = supervisor._run_dir(identifier)
    settings = load_settings()
    if settings is None:
        raise VMLifecycleError("vm_recovery_guard_requires_managed_vm")
    shared = _shared_dir(settings)
    if shared.is_symlink():
        raise VMLifecycleError("vm_lifecycle_state_unsafe")
    with shared_lock(settings, shared):
        owner_path = shared / "owner.json"
        lease_path = run_dir / "vm-lifecycle.json"
        runner_path = run_dir / "runner.json"
        owner, owner_raw = _state_snapshot(owner_path)
        lease, lease_raw = _state_snapshot(lease_path)
        runner, runner_raw = supervisor._json_snapshot(runner_path, required=True)
        if (
            not runner or owner != lease
            or owner.get("release_id") != identifier or runner.get("release_id") != identifier
            or owner.get("vm_identity") != settings.identity
            or owner.get("lease_status") != "retained"
            or owner.get("vm_cleanup_status") != "retained_failure"
            or owner.get("vm_power_status") != "running"
            or owner.get("pid") != runner.get("pid")
            or owner.get("process_token") != runner.get("process_token")
            or owner.get("source_commit") != runner.get("commit")
            or not supervisor._runner_exit_proven(runner)
        ):
            raise VMLifecycleError("vm_recovery_guard_owner_unproven")
        boot_id = owner.get("vm_boot_id")
        if not isinstance(boot_id, str) or not re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", boot_id):
            raise VMLifecycleError("vm_recovery_guard_boot_unproven")
        probe = VMLease(run_dir, identifier)
        if probe.settings != settings:
            raise VMLifecycleError("vm_recovery_guard_config_changed")

        def verify_original_owner() -> None:
            if (
                _state_snapshot(owner_path)[1] != owner_raw
                or _state_snapshot(lease_path)[1] != lease_raw
                or supervisor._json_snapshot(runner_path, required=True)[1] != runner_raw
                or not supervisor._runner_exit_proven(runner)
            ):
                raise VMLifecycleError("vm_recovery_guard_owner_changed")

        inspection = supervisor._inspect_reconciliation(identifier)
        expected = {
            "decision": "coordinated_restore_required", "runner_exit_proven": True,
            "active_claim": "matching", "ingress_transaction": "recovery_restored",
            "candidate_exists": "false", "app_health": "healthy",
            "nginx_active": "true", "backup_timer_enabled": "true",
        }
        if stopped_helper_dir is not None:
            expected.update(decision="already_recovered", active_claim="absent")
            del expected["ingress_transaction"]
            manifest = supervisor._read_json(run_dir / "manifest.json", required=True)
            production = supervisor._read_json(run_dir / "gate/production-result.json", required=True)
            release_state = supervisor._read_json(run_dir / "release-state.json", required=True)
            supervisor._assert_recovery_finish_source(identifier, runner, release_state, production)
            gate = supervisor.verify_gate(
                run_dir / "gate", supervisor.TRUSTED_VM_PUBLIC_KEY, str(manifest["profile"]),
                allow_expired=True, allow_historical_runner=True,
            )
            if gate["manifest"] != manifest or owner.get("source_commit") != manifest.get("commit_sha"):
                raise VMLifecycleError("vm_recovery_guard_production_unproven")
            expected["running_image_id"] = gate["evidence"]["production_current_image_id"]
            if owner.get("initially_running") is not False or owner.get("vm_started_by_release") is not True:
                raise VMLifecycleError("vm_recovery_guard_owner_unproven")
        if any(inspection.get(key) != value for key, value in expected.items()):
            raise VMLifecycleError("vm_recovery_guard_production_unproven")
        if stopped_helper_dir is None:
            _preserve_running_probe(probe, boot_id)
            verify_original_owner()
            yield
            _preserve_running_probe(probe, boot_id)
            verify_original_owner()
            return

        verify_original_owner()
        with _StoppedRecoveryHelperVM(
            stopped_helper_dir, identifier, settings, verify_original_owner,
            hashlib.sha256(owner_raw).hexdigest(), boot_id,
        ):
            yield


class VMLease:
    def __init__(self, run_dir: Path, release_id: str, ssh=None, *, process_token: str | None = None, commit: str | None = None):
        self.run_dir = run_dir
        self.release_id = release_id
        self.ssh = ssh
        self.process_token = process_token
        self.settings = load_settings()
        self.enabled = self.settings is not None
        self.lock = None
        self.shared = None
        self.ready = False
        self.completed = False
        self.state = {
            "schema": 1, "release_id": release_id, "pid": os.getpid(),
            "source_commit": commit,
            "process_token": process_token, "lease_token": secrets.token_hex(16),
            "vm_power_status": "unmanaged", "vm_started_by_release": False,
            "vm_cleanup_status": "not_applicable", "lease_status": "active",
        }

    def _save(self, *, shared_owner: bool = True, **changes) -> None:
        self.state.update(changes, updated_at=int(time.time()))
        atomic_write(self.run_dir / "vm-lifecycle.json", canonical_json(self.state) + b"\n")
        if shared_owner and self.shared is not None:
            atomic_write(self.shared / "owner.json", canonical_json(self.state) + b"\n")

    def _owns_owner(self, owner: dict) -> bool:
        identity_keys = ("vm_identity", "release_id", "source_commit", "pid", "process_token", "lease_token", "initially_running", "vm_started_by_release")
        return bool(owner) and all(owner.get(key) == self.state.get(key) for key in identity_keys)

    def __enter__(self):
        if self.settings is None:
            return self
        self.shared = _shared_dir(self.settings)
        if self.shared.is_symlink():
            raise VMLifecycleError("vm_lifecycle_state_unsafe")
        self.lock = shared_lock(self.settings, self.shared)
        self.lock.__enter__()
        try:
            _assert_free(self.shared)
            self.state["vm_identity"] = self.settings.identity
            self._save(vm_power_status="checking", vm_cleanup_status="pending")
        except BaseException:
            self.lock.__exit__(None, None, None)
            self.lock = None
            raise
        return self

    def _vmrun(self, *arguments: str, timeout: int = 30) -> str:
        assert self.settings is not None
        try:
            result = run_hidden(
                [str(self.settings.vmrun_path), "-T", "ws", *arguments],
                capture_output=True, text=True, timeout=timeout, check=False,
            )
        except (OSError, subprocess.SubprocessError):
            raise VMLifecycleError("vm_lifecycle_vmware_command_uncertain") from None
        if result.returncode != 0:
            raise VMLifecycleError("vm_lifecycle_vmware_command_failed")
        return result.stdout

    def _running(self) -> bool:
        assert self.settings is not None
        lines = self._vmrun("list").strip().splitlines()
        if not lines or not re.fullmatch(r"Total running VMs: [0-9]+", lines[0]):
            raise VMLifecycleError("vm_lifecycle_vmware_state_unknown")
        count = int(lines[0].rsplit(" ", 1)[1])
        if len(lines) != count + 1 or any(not Path(line).is_absolute() for line in lines[1:]):
            raise VMLifecycleError("vm_lifecycle_vmware_state_unknown")
        return any(os.path.normcase(str(Path(line).resolve())) == os.path.normcase(str(self.settings.vmx_path)) for line in lines[1:])

    def _assert_powered_off(self) -> None:
        assert self.settings is not None
        vmx = self.settings.vmx_path

        def checkpoint() -> bytes:
            info = vmx.lstat()
            if (
                not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or getattr(info, "st_file_attributes", 0) & 0x400
                or vmx.resolve(strict=True) != vmx
            ):
                raise VMLifecycleError("vm_finalization_stopped_unproven")
            contents = read_replaceable_bytes(vmx, max_bytes=1024 * 1024)
            assignments = []
            for line in contents.splitlines():
                key, separator, value = line.partition(b"=")
                if separator and key.strip().lower() == b"checkpoint.vmstate":
                    assignments.append(value.strip())
            if assignments != [b'""'] or any(
                entry.suffix.lower() == ".vmss" or entry.name.lower() == vmx.name.lower() + ".lck"
                for entry in vmx.parent.iterdir()
            ):
                raise VMLifecycleError("vm_finalization_stopped_unproven")
            return contents

        try:
            before = checkpoint()
            if self._running() or checkpoint() != before:
                raise VMLifecycleError("vm_finalization_stopped_unproven")
        except (OSError, ValueError):
            raise VMLifecycleError("vm_finalization_stopped_unproven") from None

    def ensure_ready(self) -> None:
        if not self.enabled or self.ready:
            return
        assert self.settings is not None and self.lock is not None
        self._start_or_reuse(self._running())

    def _start_or_reuse(self, initially_running: bool) -> None:
        assert self.settings is not None
        if self.ssh is None:
            self.ssh = SSHRunner()
        self._save(initially_running=initially_running)
        deadline = time.monotonic() + self.settings.startup_timeout_seconds
        if not initially_running:
            # Record intent before the side effect; a crash is never a free lease.
            self._save(vm_power_status="starting", vm_started_by_release=True)
            self._vmrun("start", str(self.settings.vmx_path), "nogui", timeout=60)
        if not self._running():
            raise VMLifecycleError("vm_lifecycle_start_not_verified")
        self._save(vm_power_status="waiting_for_ssh")
        while True:
            try:
                result = self.ssh.run(
                    "local_vm",
                "set -Eeuo pipefail\ntest -d /opt/sub2api-deploy\nobserved_boot_id=$(cat /proc/sys/kernel/random/boot_id) || exit $?\nprintf 'vm_ssh_ready=true\\nvm_boot_id=%s\\n' \"$observed_boot_id\"",
                    {"vm_ssh_ready", "vm_boot_id"}, timeout=10,
                )
                if result.values.get("vm_ssh_ready") != "true":
                    raise VMLifecycleError("vm_lifecycle_identity_not_verified")
                boot_id = result.values.get("vm_boot_id", "")
                if not re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", boot_id):
                    raise VMLifecycleError("vm_lifecycle_identity_not_verified")
                self._save(vm_boot_id=boot_id)
                break
            except (paramiko.AuthenticationException, paramiko.BadHostKeyException):
                raise VMLifecycleError("vm_lifecycle_ssh_identity_failed") from None
            except (OSError, EOFError, paramiko.SSHException):
                if time.monotonic() >= deadline:
                    raise VMLifecycleError("vm_lifecycle_ssh_ready_timeout") from None
                time.sleep(2)
        if self.state["vm_started_by_release"]:
            self.ssh.run("local_vm", """set -Eeuo pipefail
state=$(docker inspect -f '{{.State.Status}}' sub2api-dev)
case "$state" in
  exited|created) docker start sub2api-dev >/dev/null ;;
  running) ;;
  *) exit 1 ;;
esac
printf 'vm_app_started=true\\n'
""", {"vm_app_started"}, timeout=30)
            while True:
                result = self.ssh.run("local_vm", """set -Eeuo pipefail
health=$(docker inspect -f '{{.State.Health.Status}}' sub2api-dev)
printf 'vm_app_health=%s\\n' "$health"
""", {"vm_app_health"}, timeout=10)
                if result.values.get("vm_app_health") == "healthy":
                    break
                if result.values.get("vm_app_health") not in {"starting", "unhealthy"} or time.monotonic() >= deadline:
                    raise VMLifecycleError("vm_lifecycle_app_ready_timeout")
                time.sleep(2)
        self.ready = True
        self._save(vm_power_status="running")

    def complete(self) -> None:
        if not self.enabled or self.completed:
            return
        assert self.settings is not None and self.shared is not None
        owner = _read_state(self.shared / "owner.json")
        if not self._owns_owner(owner) or not self.ready:
            raise VMLifecycleError("vm_lifecycle_owner_mismatch")
        if not self.state["vm_started_by_release"]:
            self._save(vm_power_status="running" if self._running() else "stopped", vm_cleanup_status="preserved", lease_status="released")
            self.completed = True
            return
        self._save(vm_power_status="stopping", vm_cleanup_status="running")
        self._shutdown_owned_guest()
        self._save(vm_power_status="stopped", vm_cleanup_status="verified", lease_status="released")
        self.completed = True

    def _shutdown_owned_guest(self) -> None:
        assert self.settings is not None
        try:
            # The validator holds this shared lock for its entire remote lifetime.
            # Exclusive acquisition rejects even an orphaned Gate worker.
            result = self.ssh.run("local_vm", """set -Eeuo pipefail
required_value=$(id -u)
test "$required_value" = 0
required_value=$(cat /proc/sys/kernel/random/boot_id)
test "$required_value" = BOOT_ID
lock=/usr/local/libexec/.sub2api-release-unit.lock
test -f "$lock"
test ! -L "$lock"
required_value=$(stat -c '%U:%G:%a:%h' "$lock")
test "$required_value" = root:root:600:1
exec 8<>"$lock"
flock -xn 8
names=$(docker ps -a --format '{{.Names}}')
while IFS= read -r name; do
  case "$name" in sub2api-v2-*|sub2api-probe-*|sub2api-preview-*) exit 1 ;; esac
done <<<"$names"
running=$(docker inspect -f '{{.State.Running}}' sub2api-dev)
[[ $running == true || $running == false ]]
if test "$running" = true; then
  docker stop -t 30 sub2api-dev >/dev/null
fi
status=$(docker inspect -f '{{.State.Status}}' sub2api-dev)
test "$status" = exited
listeners=$(ss -ltnH '( sport = :8211 )')
test -z "$listeners"
shutdown -h +1 >/dev/null 2>&1
printf 'vm_shutdown_scheduled=true\\n'
""".replace("BOOT_ID", self.state["vm_boot_id"]), {"vm_shutdown_scheduled"}, timeout=60)
            if result.values.get("vm_shutdown_scheduled") != "true":
                raise VMLifecycleError("vm_lifecycle_shutdown_preflight_failed")
        except RuntimeError as error:
            if "exit code -1" not in str(error):
                self._save(vm_power_status="running", vm_cleanup_status="failed")
                raise VMLifecycleError("vm_lifecycle_shutdown_preflight_failed") from None
            self._save(vm_cleanup_status="shutdown_reply_uncertain")
        except (OSError, EOFError, paramiko.SSHException):
            # A lost SSH reply is ambiguous; never resend a shutdown request.
            self._save(vm_cleanup_status="shutdown_reply_uncertain")
        deadline = time.monotonic() + self.settings.shutdown_timeout_seconds
        try:
            while self._running():
                if time.monotonic() >= deadline:
                    raise VMLifecycleError("vm_lifecycle_shutdown_timeout")
                time.sleep(2)
        except VMLifecycleError:
            self._save(vm_power_status="unknown", vm_cleanup_status="failed")
            raise

    def __exit__(self, exc_type, exc, traceback):
        try:
            if self.enabled and not self.completed:
                shared_owner = False
                if self.shared is not None:
                    try:
                        shared_owner = self._owns_owner(_read_state(self.shared / "owner.json"))
                    except (VMLifecycleError, OSError):
                        pass
                self._save(shared_owner=shared_owner, lease_status="retained", vm_cleanup_status="retained_failure" if self.state["vm_cleanup_status"] == "pending" else self.state["vm_cleanup_status"])
        finally:
            if self.lock is not None:
                self.lock.__exit__(exc_type, exc, traceback)
                self.lock = None


class _StoppedRecoveryHelperVM(VMLease):
    """Use the retained VM under the caller's existing lease lock."""

    def __init__(
        self, helper_dir: Path, identifier: str, settings: VMSettings,
        verify_owner: Callable[[], None], owner_sha256: str, old_boot: str,
    ):
        super().__init__(helper_dir, identifier)
        if self.settings != settings or helper_dir.is_symlink() or not helper_dir.is_dir():
            raise VMLifecycleError("vm_recovery_guard_config_changed")
        self.path = helper_dir / "recovery-helper-vm.json"
        self.verify_owner = verify_owner
        self.old_boot = old_boot
        self.state.update(
            vm_identity=settings.identity, owner_sha256=owner_sha256, helper_id=helper_dir.name,
            process_token=None, lease_status="retained",
        )

    def _save(self, **changes) -> None:
        self.verify_owner()
        self.state.update(changes, updated_at=int(time.time()))
        atomic_write(self.path, canonical_json(self.state) + b"\n")

    def __enter__(self):
        from .process import process_identity

        self._assert_powered_off()
        if self.path.exists() or self.path.is_symlink():
            raise VMLifecycleError("vm_recovery_guard_helper_attempt_exists")
        self.state["process_token"] = process_identity(os.getpid())
        if not self.state["process_token"]:
            raise VMLifecycleError("vm_recovery_guard_helper_process_unproven")
        try:
            self._start_or_reuse(initially_running=False)
            self._verify_helper_boot()
            return self
        except BaseException:
            if self.state.get("vm_boot_id") and self.state["vm_boot_id"] != self.old_boot:
                self._finish()
            raise

    def _verify_helper_boot(self) -> None:
        if self.state.get("initially_running") is not False or self.state.get("vm_boot_id") == self.old_boot:
            raise VMLifecycleError("vm_recovery_guard_helper_boot_unproven")
        _preserve_running_probe(self, self.state["vm_boot_id"])
        self.verify_owner()

    def _finish(self) -> None:
        self._verify_helper_boot()
        self._save(vm_power_status="stopping", vm_cleanup_status="running")
        self._shutdown_owned_guest()
        self._assert_powered_off()
        self._save(vm_power_status="stopped", vm_cleanup_status="verified")

    def __exit__(self, exc_type, exc, traceback):
        self._finish()


_FINALIZATION_IDENTITY = (
    "schema", "vm_identity", "release_id", "source_commit", "pid", "process_token",
    "lease_token", "initially_running", "vm_started_by_release", "vm_boot_id",
)
FINALIZATION_SHUTDOWN = "shutdown-owned"
FINALIZATION_PRESERVE = "preserve-running"
FINALIZATION_ALREADY_STOPPED = "already-stopped"


def finalization_mode(document: dict) -> str:
    """Validate the independent receipt's power operation."""
    if type(document.get("schema")) is int:
        if document["schema"] == 1 and "mode" not in document:
            return FINALIZATION_SHUTDOWN
        if document["schema"] == 2 and document.get("mode") == FINALIZATION_PRESERVE:
            return FINALIZATION_PRESERVE
        if document["schema"] == 3 and document.get("mode") == FINALIZATION_ALREADY_STOPPED:
            return FINALIZATION_ALREADY_STOPPED
    raise VMLifecycleError("vm_finalization_mode_unproven")


def _preserve_running_probe(probe: VMLease, boot_id: str) -> None:
    """Prove the same live boot and idle VM under both remote locks, read-only."""
    if not re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", boot_id):
        raise VMLifecycleError("vm_finalization_boot_changed")
    if not probe._running():
        raise VMLifecycleError("vm_finalization_running_unproven")
    if probe.ssh is None:
        probe.ssh = SSHRunner()
    script = '''set -Eeuo pipefail
required_capture_1=$(id -u) || exit $?
test "$required_capture_1" = 0
required_capture_2=$(cat /proc/sys/kernel/random/boot_id) || exit $?
test "$required_capture_2" = BOOT_ID
lock=/usr/local/libexec/.sub2api-release-unit.lock
test -f "$lock"
test ! -L "$lock"
required_capture_3=$(stat -c '%U:%G:%a:%h' "$lock") || exit $?
test "$required_capture_3" = root:root:600:1
exec 8<>"$lock"
required_capture_4=$(stat -Lc '%U:%G:%a:%h' /proc/self/fd/8) || exit $?
test "$required_capture_4" = root:root:600:1
flock -xn 8
gate_root=/opt/sub2api-deploy/release-gates
test -d "$gate_root"
test ! -L "$gate_root"
required_capture_5=$(stat -c '%U:%G:%a' "$gate_root") || exit $?
test "$required_capture_5" = root:root:700
gate_lock="$gate_root/release.lock"
test -f "$gate_lock"
test ! -L "$gate_lock"
required_capture_6=$(stat -c '%U:%G:%a:%h' "$gate_lock") || exit $?
case "$required_capture_6" in root:root:600:1|root:root:644:1) ;; *) exit 1 ;; esac
exec 9<>"$gate_lock"
required_capture_7=$(stat -Lc '%U:%G:%a:%h' /proc/self/fd/9) || exit $?
case "$required_capture_7" in root:root:600:1|root:root:644:1) ;; *) exit 1 ;; esac
flock -xn 9
processes=$(ps -eo args=)
process_count=$(awk '/vm-space-clean.sh|sub2api-vm-validate|run-validator.sh|docker (build|buildx)|buildctl/ && ! /awk/ {n++} END {print n+0}' <<<"$processes")
test "$process_count" = 0
names=$(docker ps -a --format '{{.Names}}')
while IFS= read -r name; do
  case "$name" in sub2api-v2-*|sub2api-probe-*|sub2api-preview-*) exit 1 ;; esac
done <<<"$names"
networks=$(docker network ls --format '{{.Name}}')
network_count=$(awk '/^sub2api-(v2-|probe-|preview-)/ {n++} END {print n+0}' <<<"$networks")
test "$network_count" = 0
required_capture_8=$(docker inspect -f '{{.State.Running}}' sub2api-dev) || exit $?
test "$required_capture_8" = true
required_capture_9=$(docker inspect -f '{{.State.Health.Status}}' sub2api-dev) || exit $?
test "$required_capture_9" = healthy
required_capture_10=$(curl -sS --max-time 10 -o /dev/null -w '%{http_code}' http://127.0.0.1:8211/health) || exit $?
test "$required_capture_10" = 200
required_capture_11=$(cat /proc/sys/kernel/random/boot_id) || exit $?
test "$required_capture_11" = BOOT_ID
printf 'vm_preserve_verified=true\\n'
'''.replace("BOOT_ID", boot_id)
    try:
        values = probe.ssh.run("local_vm", script, {"vm_preserve_verified"}, timeout=60).values
        if values != {"vm_preserve_verified": "true"}:
            raise VMLifecycleError("vm_finalization_preserve_preflight_failed")
    except (OSError, EOFError, RuntimeError, paramiko.SSHException):
        raise VMLifecycleError("vm_finalization_preserve_preflight_failed") from None
    if not probe._running():
        raise VMLifecycleError("vm_finalization_running_unproven")


def _file_sha256(path: Path) -> str:
    _, raw = _state_snapshot(path)
    if not raw:
        raise VMLifecycleError("vm_lifecycle_state_invalid")
    return hashlib.sha256(raw).hexdigest()


def release_pre_state_claim_owner(run_dir: Path, settings: VMSettings, shared: Path, verify: Callable[[], None]) -> dict:
    """Commit a preserved owner last, with both caller-held local locks.

    Original lease/runner/production records are evidence and are never edited.
    The independent claim result must already be durable and verified. A
    repeated call only verifies the exact previously committed owner.
    """
    from .process import process_identity

    checks, checks_raw = _state_snapshot(run_dir / "pre-state-claim-checks.json")
    result, result_raw = _state_snapshot(run_dir / "pre-state-claim-result.json")
    lease, _ = _state_snapshot(run_dir / "vm-lifecycle.json")
    original = checks.get("vm_owner", {})
    expected_files = {"manifest.json", "runner.json", "state.json", "release-state.json", "vm-lifecycle.json",
                      "gate/gate.json", "gate/gate.sig", "gate/production-result.json"}
    if (checks.get("schema") != 1 or result.get("schema") != 1
            or not isinstance(checks.get("original_sha256"), dict) or set(checks["original_sha256"]) != expected_files
            or checks.get("type") != "sub2api-pre-state-claim-checks" or checks.get("release_id") != run_dir.name
            or result.get("type") != "sub2api-pre-state-claim-result" or result.get("release_id") != run_dir.name
            or result.get("status") != "claim_recovered" or result.get("application_deployed") is not False
            or result.get("checks_sha256") != hashlib.sha256(checks_raw).hexdigest()
            or checks_raw != canonical_json(checks) + b"\n" or result_raw != canonical_json(result) + b"\n"
            or not isinstance(original, dict) or original.get("vm_identity") != settings.identity
            or original.get("release_id") != run_dir.name or original.get("lease_status") != "retained"
            or original.get("initially_running") is not True or original.get("vm_started_by_release") is not False
            or original.get("vm_power_status") != "running"
            or checks.get("vm_owner_sha256") != hashlib.sha256(canonical_json(original) + b"\n").hexdigest()
            or type(result.get("reconciled_at")) is not int or result["reconciled_at"] <= 0):
        raise VMLifecycleError("pre_state_claim_owner_evidence_unproven")
    keys = ("vm_identity", "release_id", "source_commit", "pid", "process_token", "lease_token",
            "initially_running", "vm_started_by_release", "vm_boot_id")
    if any(original.get(key) != lease.get(key) or original.get(key) is None for key in keys):
        raise VMLifecycleError("pre_state_claim_owner_identity_changed")
    released = {**original, "lease_status": "released", "vm_power_status": "running", "vm_cleanup_status": "preserved",
                "updated_at": result["reconciled_at"], "pre_state_claim_result_sha256": hashlib.sha256(result_raw).hexdigest()}
    current, current_raw = _state_snapshot(shared / "owner.json")
    if current not in (original, released):
        raise VMLifecycleError("pre_state_claim_owner_changed")
    probe = VMLease(run_dir, run_dir.name)
    if probe.settings != settings:
        raise VMLifecycleError("pre_state_claim_config_changed")
    _preserve_running_probe(probe, original["vm_boot_id"])
    verify()
    for name, digest in checks.get("original_sha256", {}).items():
        if (name not in expected_files
                or hashlib.sha256(read_replaceable_bytes(run_dir / name)).hexdigest() != digest):
            raise VMLifecycleError("pre_state_claim_original_changed")
    if (type(original.get("pid")) is not int or not isinstance(original.get("process_token"), str)
            or process_identity(original["pid"]) == original["process_token"]
            or _state_snapshot(shared / "owner.json")[1] != current_raw
            or _state_snapshot(run_dir / "pre-state-claim-checks.json")[1] != checks_raw
            or _state_snapshot(run_dir / "pre-state-claim-result.json")[1] != result_raw):
        raise VMLifecycleError("pre_state_claim_owner_commit_unproven")
    if current == original:
        # This is the final write. A failure before it retains the old owner.
        atomic_write(shared / "owner.json", canonical_json(released) + b"\n")
    if _state_snapshot(shared / "owner.json")[0] != released:
        raise VMLifecycleError("pre_state_claim_owner_commit_unproven")
    return released


def _finalization_owner(original: dict, record: dict) -> dict:
    preserve = finalization_mode(record) == FINALIZATION_PRESERVE
    return {
        **original, "lease_status": "released", "vm_power_status": "running" if preserve else "stopped",
        "vm_cleanup_status": "preserved" if preserve else "verified", "updated_at": record["finished_at"],
        "finalization_sha256": hashlib.sha256(canonical_json(record) + b"\n").hexdigest(),
    }


def _blocked_consumption_worker(runner: dict) -> bool:
    return (runner.get('status') == 'blocked_reconciliation' and type(runner.get('exit_code')) is int
            and runner['exit_code'] == 1 and type(runner.get('terminal_receipt_schema')) is int
            and runner['terminal_receipt_schema'] == 1 and runner.get('deployment_mode') == 'downtime'
            and re.fullmatch(r'[1-9][0-9]{2,8}', str(runner.get('profile'))) is not None and int(runner['profile']) >= 297)


def _finalization_worker_matches(runner: dict, expected: str) -> bool:
    if runner.get('status') != expected:
        return False
    if expected == 'running':
        return (runner.get('terminal_receipt_schema') == 1 and runner.get('deployment_mode') == 'downtime'
                and re.fullmatch(r'[1-9][0-9]{2,8}', str(runner.get('profile'))) is not None
                and int(runner['profile']) >= 297 and 'exit_code' in runner and runner['exit_code'] is None)
    return type(runner.get('exit_code')) is int and runner['exit_code'] != 0


def _finalization_lease_matches(lease: dict, expected: str) -> bool:
    if expected == 'running':
        return (lease.get('vm_power_status') == 'running' and re.fullmatch('[0-9a-f]{32}', str(lease.get('lease_token'))) is not None
                and (lease.get('lease_status'), lease.get('vm_cleanup_status')) in {('active', 'pending'), ('retained', 'retained_failure')})
    return lease.get('lease_status') == 'retained'


def _validate_finalization_record(
    run_dir: Path, settings: VMSettings, release_id: str, commit: str, *,
    expected_runner_status: str = "failed",
) -> tuple[dict, dict]:
    record = _read_state(run_dir / "vm-finalization.json", finalization=True)
    original = _read_state(run_dir / "vm-finalization-owner.json")
    lifecycle = _read_state(run_dir / "vm-lifecycle.json")
    runner = _read_state(run_dir / "runner.json")
    mode = finalization_mode(record)
    preserve = mode == FINALIZATION_PRESERVE
    stopped = mode == FINALIZATION_ALREADY_STOPPED
    if (
        not record or not original or record.get("release_id") != release_id
        or record.get("source_commit") != commit or record.get("vm_identity") != settings.identity
        or record.get("status") != "verified" or record.get("vm_power_status") != ("running" if preserve else "stopped")
        or record.get("vm_cleanup_status") != ("preserved" if preserve else "verified")
        or record.get("vm_started_by_release") is not (not preserve)
        or record.get("shutdown_requested") is not (mode == FINALIZATION_SHUTDOWN)
        or record.get("boot_verified") is not (not stopped)
        or (stopped and expected_runner_status != "blocked_reconciliation")
        or type(record.get("finished_at")) is not int
        or not re.fullmatch(r"[0-9a-f]{64}", str(record.get("evidence_sha256", "")))
        or not _finalization_lease_matches(original, expected_runner_status)
        or not _finalization_lease_matches(lifecycle, expected_runner_status)
        or (expected_runner_status == 'running' and original != lifecycle)
        or original.get("initially_running") is not preserve or original.get("vm_started_by_release") is not (not preserve)
        or ((preserve or stopped) and (
            original != lifecycle or (expected_runner_status != 'running' and original.get("vm_cleanup_status") != "retained_failure")
            or original.get("vm_power_status") != "running"
        ))
        or any(original.get(key) != lifecycle.get(key) for key in _FINALIZATION_IDENTITY)
        or original.get("release_id") != release_id or original.get("source_commit") != commit
        or original.get("vm_identity") != settings.identity or record.get("vm_boot_id") != original.get("vm_boot_id")
        or runner.get("release_id") != release_id or runner.get("commit") != commit
        or not _finalization_worker_matches(runner, expected_runner_status)
        or runner.get("pid") != original.get("pid") or runner.get("process_token") != original.get("process_token")
        or record.get("original_owner_sha256") != _file_sha256(run_dir / "vm-finalization-owner.json")
        or record.get("original_lifecycle_sha256") != _file_sha256(run_dir / "vm-lifecycle.json")
        or record.get("original_runner_sha256") != _file_sha256(run_dir / "runner.json")
    ):
        raise VMLifecycleError("vm_finalization_record_unproven")
    return record, original


def verify_retained_finalization(
    run_dir: Path, release_id: str, commit: str, *, evidence_sha256: str | None = None,
    expected_runner_status: str = "failed",
) -> dict:
    """Verify independent completion evidence without altering power or ownership."""
    settings = load_settings()
    if settings is None:
        raise VMLifecycleError("vm_finalization_config_required")
    record, original = _validate_finalization_record(
        run_dir, settings, release_id, commit, expected_runner_status=expected_runner_status,
    )
    if evidence_sha256 is not None and record["evidence_sha256"] != evidence_sha256:
        raise VMLifecycleError("vm_finalization_evidence_mismatch")
    shared = _shared_dir(settings)
    if shared.is_symlink() or _read_state(shared / "owner.json") != _finalization_owner(original, record):
        raise VMLifecycleError("vm_finalization_owner_unproven")
    probe = VMLease(run_dir, release_id)
    if probe.settings != settings:
        raise VMLifecycleError("vm_finalization_config_required")
    mode = finalization_mode(record)
    if mode == FINALIZATION_PRESERVE:
        _preserve_running_probe(probe, record["vm_boot_id"])
        if _read_state(shared / "owner.json") != _finalization_owner(original, record):
            raise VMLifecycleError("vm_finalization_owner_unproven")
    elif mode == FINALIZATION_ALREADY_STOPPED:
        probe._assert_powered_off()
        if _read_state(shared / "owner.json") != _finalization_owner(original, record):
            raise VMLifecycleError("vm_finalization_owner_unproven")
    elif probe._running():
        raise VMLifecycleError("vm_finalization_stopped_unproven")
    return record


class RetainedVMFinalization(VMLease):
    """Explicit, bounded completion of one exited worker's retained lease.

    The caller must hold the global release lock and verify the terminal
    production state against signed evidence before completing the lease.
    Original runner/lifecycle documents remain immutable throughout this API.
    """

    def __init__(
        self, run_dir: Path, release_id: str, commit: str, runner: dict, *,
        process_identity: Callable[[int], str | None], ssh=None,
        preserve_running_vm: bool = False, expected_runner_status: str = "failed",
        already_stopped: bool = False, consumed_reconciliation: bool = False,
    ):
        super().__init__(run_dir, release_id, ssh, commit=commit)
        self.commit = commit
        self.runner = runner
        self.process_identity = process_identity
        self.original_owner: dict = {}
        self.original_lifecycle: dict = {}
        self.record: dict = {}
        self.original_bytes: dict[Path, bytes] = {}
        if (
            type(preserve_running_vm) is not bool or type(already_stopped) is not bool
            or (already_stopped and (preserve_running_vm or expected_runner_status != "blocked_reconciliation"))
        ):
            raise VMLifecycleError("vm_finalization_mode_unproven")
        if consumed_reconciliation:
            if (consumed_reconciliation is not True or already_stopped or expected_runner_status != 'blocked_reconciliation'
                    or not _blocked_consumption_worker(runner)):
                raise VMLifecycleError('vm_finalization_worker_unproven')
        elif expected_runner_status not in ("failed", "running") and (
            expected_runner_status != "blocked_reconciliation" or preserve_running_vm
        ):
            raise VMLifecycleError("vm_finalization_worker_unproven")
        self.expected_runner_status = expected_runner_status
        self.consumed_reconciliation = consumed_reconciliation
        self.preserve_running_vm = preserve_running_vm
        self.already_stopped = already_stopped
        self.mode = FINALIZATION_SHUTDOWN
        if preserve_running_vm:
            self.mode = FINALIZATION_PRESERVE
        elif already_stopped:
            self.mode = FINALIZATION_ALREADY_STOPPED

    def ensure_ready(self) -> None:
        raise VMLifecycleError("vm_finalization_start_forbidden")

    def _assert_original_worker_dead(self) -> None:
        pid, token = self.runner.get("pid"), self.runner.get("process_token")
        if type(pid) is not int or pid <= 0 or not isinstance(token, str) or not token:
            raise VMLifecycleError("vm_finalization_worker_unproven")
        try:
            current = self.process_identity(pid)
        except Exception:
            raise VMLifecycleError("vm_finalization_worker_unproven") from None
        if current == token:
            raise VMLifecycleError("vm_finalization_worker_alive")

    def _assert_unchanged(self) -> None:
        self._assert_original_worker_dead()
        for path, content in self.original_bytes.items():
            if _state_snapshot(path)[1] != content:
                raise VMLifecycleError("vm_finalization_original_evidence_changed")
        if _read_state(self.shared / "owner.json") != self.original_owner:
            raise VMLifecycleError("vm_finalization_owner_changed")

    def __enter__(self):
        if self.settings is None:
            raise VMLifecycleError("vm_finalization_config_required")
        if not re.fullmatch(r"[0-9a-f]{40}", self.commit):
            raise VMLifecycleError("vm_finalization_identity_unproven")
        self.shared = _shared_dir(self.settings)
        if self.shared.is_symlink():
            raise VMLifecycleError("vm_lifecycle_state_unsafe")
        self.lock = shared_lock(self.settings, self.shared)
        self.lock.__enter__()
        try:
            self._assert_original_worker_dead()
            self.original_lifecycle = _read_state(self.run_dir / "vm-lifecycle.json")
            current_runner = _read_state(self.run_dir / "runner.json")
            if (
                current_runner != self.runner or current_runner.get("release_id") != self.release_id
                or current_runner.get("commit") != self.commit or not _finalization_worker_matches(current_runner, self.expected_runner_status)
            ):
                raise VMLifecycleError("vm_finalization_worker_unproven")
            existing = _read_state(self.run_dir / "vm-finalization.json", finalization=True)
            if existing and finalization_mode(existing) != self.mode:
                raise VMLifecycleError("vm_finalization_mode_mismatch")
            if existing.get("status") == "verified":
                self.record, self.original_owner = self._validated_record()
                owner = _read_state(self.shared / "owner.json")
                if owner not in (self.original_owner, _finalization_owner(self.original_owner, self.record)):
                    raise VMLifecycleError("vm_finalization_owner_changed")
                if self.preserve_running_vm:
                    _preserve_running_probe(self, self.record["vm_boot_id"])
                elif self.already_stopped:
                    self._assert_powered_off()
                elif self._running():
                    raise VMLifecycleError("vm_finalization_stopped_unproven")
                self.completed = owner == _finalization_owner(self.original_owner, self.record)
                return self
            if existing.get("shutdown_requested") is True:
                # An interrupted shutdown is never permission to send it again.
                raise VMLifecycleError("vm_finalization_shutdown_reconciliation_required")
            self.original_owner = _read_state(self.shared / "owner.json")
            lifecycle = self.original_lifecycle
            if (
                not self.original_owner or self.original_owner != lifecycle
                or not _finalization_lease_matches(lifecycle, self.expected_runner_status)
                or (self.consumed_reconciliation and not _finalization_lease_matches(lifecycle, 'running'))
                or lifecycle.get("release_id") != self.release_id or lifecycle.get("source_commit") != self.commit
                or lifecycle.get("vm_identity") != self.settings.identity
                or lifecycle.get("pid") != current_runner["pid"] or lifecycle.get("process_token") != current_runner["process_token"]
                or lifecycle.get("initially_running") is not self.preserve_running_vm
                or lifecycle.get("vm_started_by_release") is not (not self.preserve_running_vm)
                or ((self.preserve_running_vm or self.already_stopped) and (
                    (self.expected_runner_status != 'running' and lifecycle.get("vm_cleanup_status") != "retained_failure")
                    or lifecycle.get("vm_power_status") != "running"
                ))
                or not isinstance(lifecycle.get("lease_token"), str) or not lifecycle["lease_token"]
                or not re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", str(lifecycle.get("vm_boot_id", "")))
            ):
                raise VMLifecycleError("vm_finalization_owner_unproven")
            if self.already_stopped:
                self._assert_powered_off()
            else:
                if not self._running():
                    raise VMLifecycleError("vm_finalization_running_unproven")
                if self.ssh is None:
                    self.ssh = SSHRunner()
                result = self.ssh.run("local_vm", '''set -Eeuo pipefail
required_capture_12=$(id -u) || exit $?
test "$required_capture_12" = 0
observed_boot_id=$(cat /proc/sys/kernel/random/boot_id) || exit $?
printf 'vm_boot_id=%s\\n' "$observed_boot_id"
''', {"vm_boot_id"}, timeout=10)
                if result.values != {"vm_boot_id": lifecycle["vm_boot_id"]}:
                    raise VMLifecycleError("vm_finalization_boot_changed")
            for path, expected in (
                (self.run_dir / "vm-lifecycle.json", self.original_lifecycle),
                (self.run_dir / "runner.json", self.runner),
            ):
                value, raw = _state_snapshot(path)
                if value != expected:
                    raise VMLifecycleError("vm_finalization_original_evidence_changed")
                self.original_bytes[path] = raw
            snapshot = self.run_dir / "vm-finalization-owner.json"
            owner, owner_bytes = _state_snapshot(self.shared / "owner.json")
            if owner != self.original_owner:
                raise VMLifecycleError("vm_finalization_owner_changed")
            if snapshot.exists() or snapshot.is_symlink():
                if _state_snapshot(snapshot)[1] != owner_bytes:
                    raise VMLifecycleError("vm_finalization_owner_snapshot_changed")
            else:
                atomic_write(snapshot, owner_bytes)
            self.original_bytes[snapshot] = owner_bytes
            self.record = {
                "schema": 2 if self.preserve_running_vm else 1, "release_id": self.release_id, "source_commit": self.commit,
                "vm_identity": self.settings.identity, "vm_boot_id": lifecycle["vm_boot_id"],
                "original_owner_sha256": hashlib.sha256(owner_bytes).hexdigest(),
                "original_lifecycle_sha256": hashlib.sha256(self.original_bytes[self.run_dir / "vm-lifecycle.json"]).hexdigest(),
                "original_runner_sha256": hashlib.sha256(self.original_bytes[self.run_dir / "runner.json"]).hexdigest(),
                "vm_started_by_release": not self.preserve_running_vm, "vm_power_status": "running",
                "vm_cleanup_status": "pending", "status": "ready", "shutdown_requested": False,
                "boot_verified": True,
            }
            if self.preserve_running_vm:
                self.record["mode"] = FINALIZATION_PRESERVE
            elif self.already_stopped:
                self.record.update(schema=3, mode=self.mode, vm_power_status="stopped", boot_verified=False)
            self._assert_unchanged()
            return self
        except BaseException:
            self.lock.__exit__(None, None, None)
            self.lock = None
            raise

    def _save_record(self, **changes) -> None:
        self.record.update(changes)
        atomic_write(self.run_dir / "vm-finalization.json", canonical_json(self.record) + b"\n")

    def _validated_record(self) -> tuple[dict, dict]:
        return _validate_finalization_record(
            self.run_dir, self.settings, self.release_id, self.commit,
            expected_runner_status=self.expected_runner_status,
        )

    def complete(self, *, evidence_sha256: str, before_owner_commit: Callable[[], None] | None = None) -> dict:
        if self.lock is None or self.settings is None:
            raise VMLifecycleError("vm_finalization_lock_required")
        if not re.fullmatch(r"[0-9a-f]{64}", str(evidence_sha256)):
            raise VMLifecycleError("vm_finalization_evidence_unproven")
        if self.already_stopped:
            if before_owner_commit is None:
                raise VMLifecycleError("vm_finalization_evidence_unproven")
            if self.record.get("status") == "verified":
                if self.record.get("evidence_sha256") != evidence_sha256:
                    raise VMLifecycleError("vm_finalization_evidence_mismatch")
            else:
                self._assert_unchanged()
                self._assert_powered_off()
                self._save_record(status="verified", vm_cleanup_status="verified",
                                  evidence_sha256=evidence_sha256, finished_at=int(time.time()))
            owner_path = self.shared / "owner.json"
            owner, owner_raw = _state_snapshot(owner_path)
            released = _finalization_owner(self.original_owner, self.record)
            if owner not in (self.original_owner, released):
                raise VMLifecycleError("vm_finalization_owner_changed")
            before_owner_commit()
            self._assert_original_worker_dead()
            self._assert_powered_off()
            if self._validated_record() != (self.record, self.original_owner):
                raise VMLifecycleError("vm_finalization_record_unproven")
            if _state_snapshot(owner_path)[1] != owner_raw:
                raise VMLifecycleError("vm_finalization_owner_changed")
            if owner != released:
                atomic_write(owner_path, canonical_json(released) + b"\n")
            self.completed = True
            return self.record
        if self.record.get("status") == "verified":
            if self.record.get("evidence_sha256") != evidence_sha256:
                raise VMLifecycleError("vm_finalization_evidence_mismatch")
            self._assert_original_worker_dead()
            if self.preserve_running_vm:
                _preserve_running_probe(self, self.record["vm_boot_id"])
            elif self._running():
                raise VMLifecycleError("vm_finalization_stopped_unproven")
            self._validated_record()
            owner = _read_state(self.shared / "owner.json")
            if owner not in (self.original_owner, _finalization_owner(self.original_owner, self.record)):
                raise VMLifecycleError("vm_finalization_owner_changed")
            if before_owner_commit is not None:
                before_owner_commit()
                if _read_state(self.shared / "owner.json") != owner:
                    raise VMLifecycleError("vm_finalization_owner_changed")
                self._assert_original_worker_dead()
            if self.preserve_running_vm:
                if self._validated_record() != (self.record, self.original_owner):
                    raise VMLifecycleError("vm_finalization_record_unproven")
                if _read_state(self.shared / "owner.json") != owner:
                    raise VMLifecycleError("vm_finalization_owner_changed")
            atomic_write(self.shared / "owner.json", canonical_json(_finalization_owner(self.original_owner, self.record)) + b"\n")
            self.completed = True
            return self.record
        self._assert_unchanged()
        if not self._running():
            raise VMLifecycleError("vm_finalization_running_unproven")
        if self.preserve_running_vm:
            self._save_record(status="finalizing", evidence_sha256=evidence_sha256, shutdown_requested=False,
                              vm_power_status="running", vm_cleanup_status="running")
            try:
                _preserve_running_probe(self, self.record["vm_boot_id"])
                self._assert_unchanged()
                if before_owner_commit is not None:
                    before_owner_commit()
                self._assert_unchanged()
                self._save_record(status="verified", vm_power_status="running", vm_cleanup_status="preserved", finished_at=int(time.time()))
                self._assert_unchanged()
                if before_owner_commit is not None:
                    before_owner_commit()
                self._assert_unchanged()
                if self._validated_record() != (self.record, self.original_owner):
                    raise VMLifecycleError("vm_finalization_record_unproven")
                atomic_write(self.shared / "owner.json", canonical_json(_finalization_owner(self.original_owner, self.record)) + b"\n")
                self.completed = True
                return self.record
            except BaseException:
                if self.record.get("status") != "verified":
                    self._save_record(status="failed", vm_power_status="unknown", vm_cleanup_status="failed")
                raise
        self._save_record(status="finalizing", evidence_sha256=evidence_sha256, shutdown_requested=True,
                          vm_power_status="stopping", vm_cleanup_status="running")
        try:
            result = self.ssh.run("local_vm", '''set -Eeuo pipefail
required_capture_13=$(id -u) || exit $?
test "$required_capture_13" = 0
required_capture_14=$(cat /proc/sys/kernel/random/boot_id) || exit $?
test "$required_capture_14" = BOOT_ID
lock=/usr/local/libexec/.sub2api-release-unit.lock
test -f "$lock"
test ! -L "$lock"
required_capture_15=$(stat -c '%U:%G:%a:%h' "$lock") || exit $?
test "$required_capture_15" = root:root:600:1
exec 8<>"$lock"
required_capture_16=$(stat -Lc '%U:%G:%a:%h' /proc/self/fd/8) || exit $?
test "$required_capture_16" = root:root:600:1
flock -xn 8
gate_root=/opt/sub2api-deploy/release-gates
test -d "$gate_root"
test ! -L "$gate_root"
required_capture_17=$(stat -c '%U:%G:%a' "$gate_root") || exit $?
test "$required_capture_17" = root:root:700
gate_lock="$gate_root/release.lock"
test -f "$gate_lock"
test ! -L "$gate_lock"
required_capture_18=$(stat -c '%U:%G:%a:%h' "$gate_lock") || exit $?
case "$required_capture_18" in root:root:600:1|root:root:644:1) ;; *) exit 1 ;; esac
exec 9<>"$gate_lock"
required_capture_19=$(stat -Lc '%U:%G:%a:%h' /proc/self/fd/9) || exit $?
case "$required_capture_19" in root:root:600:1|root:root:644:1) ;; *) exit 1 ;; esac
flock -xn 9
processes=$(ps -eo args=)
process_count=$(awk '/vm-space-clean.sh|sub2api-vm-validate|run-validator.sh|docker (build|buildx)|buildctl/ && ! /awk/ {n++} END {print n+0}' <<<"$processes")
test "$process_count" = 0
names=$(docker ps -a --format '{{.Names}}')
while IFS= read -r name; do
  case "$name" in sub2api-v2-*|sub2api-probe-*|sub2api-preview-*) exit 1 ;; esac
done <<<"$names"
dev_running=$(docker inspect -f '{{.State.Running}}' sub2api-dev) || exit $?
if test "$dev_running" = true; then
  docker stop -t 30 sub2api-dev >/dev/null
fi
required_capture_20=$(docker inspect -f '{{.State.Status}}' sub2api-dev) || exit $?
test "$required_capture_20" = exited
listeners=$(ss -ltnH '( sport = :8211 )')
test -z "$listeners"
shutdown -h +1 >/dev/null 2>&1
printf 'vm_shutdown_scheduled=true\\n'
'''.replace("BOOT_ID", self.record["vm_boot_id"]), {"vm_shutdown_scheduled"}, timeout=60)
            if result.values != {"vm_shutdown_scheduled": "true"}:
                raise VMLifecycleError("vm_finalization_shutdown_preflight_failed")
        except RuntimeError as error:
            if "exit code -1" not in str(error):
                self._save_record(status="failed", vm_power_status="running", vm_cleanup_status="failed")
                raise VMLifecycleError("vm_finalization_shutdown_preflight_failed") from None
            self._save_record(vm_cleanup_status="shutdown_reply_uncertain")
        except (OSError, EOFError, paramiko.SSHException):
            self._save_record(vm_cleanup_status="shutdown_reply_uncertain")
        try:
            deadline = time.monotonic() + self.settings.shutdown_timeout_seconds
            while self._running():
                if time.monotonic() >= deadline:
                    raise VMLifecycleError("vm_finalization_shutdown_timeout")
                time.sleep(2)
            self._assert_unchanged()
            self._save_record(status="verified", vm_power_status="stopped", vm_cleanup_status="verified", finished_at=int(time.time()))
            if before_owner_commit is not None:
                before_owner_commit()
                self._assert_unchanged()
                if self._validated_record() != (self.record, self.original_owner):
                    raise VMLifecycleError("vm_finalization_record_unproven")
            # Ownership is the final commit marker. Earlier failures retain the
            # original marker, and a verified stopped record permits only this
            # last local write to be retried without another shutdown request.
            atomic_write(self.shared / "owner.json", canonical_json(_finalization_owner(self.original_owner, self.record)) + b"\n")
            self.completed = True
            return self.record
        except BaseException:
            if self.record.get("status") != "verified":
                self._save_record(status="failed", vm_power_status="unknown", vm_cleanup_status="failed")
            raise

    def __exit__(self, exc_type, exc, traceback):
        if self.lock is not None:
            self.lock.__exit__(exc_type, exc, traceback)
            self.lock = None
