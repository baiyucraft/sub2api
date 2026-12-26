from __future__ import annotations

import hashlib
import os
import stat
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from release import capacity, capacity_policy, install_backup_capacity
from release.manifest import git_blob_sha256, profile_contract_digest
from release.profiles import get_profile


BASELINE = "2b94196b31fbd8820040f57c3169c183d1daeb04"
INSTALL_BASE = "70b6735d6596ad565835404f2c6536f32f3ea774"
PROFILE_301_SHA = "ec964e7392afc5a3fb9f41de95e87a7d5e06189adb156d80b99ba8b7841a1b60"
SCRIPTS = Path(__file__).resolve().parents[2]


def test_profile_301_fingerprint_and_historical_capacity():
    profile = get_profile("301")
    assert profile_contract_digest(BASELINE, profile) == PROFILE_301_SHA
    assert not capacity_policy.commit_capacity_v1(BASELINE)
    assert capacity_policy.rack_free_bytes(profile, False) == 10737418240
    assert capacity_policy.backup_free_bytes(profile, False, reserve=True) == 5905580032
    assert capacity_policy.rack_free_bytes(profile, True) == 1073741824
    assert capacity_policy.backup_free_bytes(profile, True, reserve=True) == 1073741824


def test_capacity_policy_rejects_unbound_or_mixed_helpers():
    policy = capacity_policy
    assets = {policy.ASSET: hashlib.sha256(Path(policy.__file__).read_bytes()).hexdigest()}
    manifest = {"schema": 2, "release_asset_sha256": assets}
    assert policy.capacity_v1(manifest)
    with pytest.raises(RuntimeError, match="missing release backup transport"):
        capacity.release_transport_v2(manifest)
    assets[policy.ASSET] = "e" * 64
    with pytest.raises(RuntimeError, match="differs from the signed helper"):
        policy.capacity_v1(manifest)


@pytest.mark.parametrize("role", sorted(install_backup_capacity.ASSETS))
def test_managed_installation_pins_source_and_rejects_tamper(tmp_path, role):
    relative, _, expected, prior = install_backup_capacity.ASSETS[role]
    data = install_backup_capacity.verified_source(SCRIPTS / relative, expected)
    if prior is not None:
        assert prior == git_blob_sha256(INSTALL_BASE, capacity.skill_asset_path(relative))
    tampered = tmp_path / "tampered"
    tampered.write_bytes(data + b"\n")
    with pytest.raises(RuntimeError, match="source digest differs"):
        install_backup_capacity.verified_source(tampered, expected)


@pytest.mark.parametrize("promotion_allowed", [False, True])
def test_managed_receiver_requires_exact_empty_sudo_arguments(monkeypatch, promotion_allowed):
    installer = install_backup_capacity
    verify = Mock()
    sudo = Mock(side_effect=lambda args, **kwargs: Mock(
        returncode=int(args[-1] == "--promote" and not promotion_allowed)))
    monkeypatch.setattr(installer, "verify_installed", verify)
    monkeypatch.setattr(installer.subprocess, "run", sudo)
    if promotion_allowed:
        with pytest.raises(RuntimeError, match="can pass arguments"):
            installer.verify_sudo_rule("backup_upload")
    else:
        installer.verify_sudo_rule("backup_upload")
    exact = f'backup_upload ALL=(root) NOPASSWD: {installer.HELPER} ""\n'.encode("ascii")
    verify.assert_called_once_with(installer.SUDO_RULE, frozenset({installer.sha(exact)}), 0o440)
    assert sudo.call_args_list[0].args[0] == ["/usr/sbin/visudo", "-c", "-q"]
    checked = [call.args[0][-1] for call in sudo.call_args_list[1:]]
    assert checked == [str(installer.LEGACY_HELPER), "--promote"] + (
        [] if promotion_allowed else [str(installer.HELPER), "--promote"])


def test_managed_preflight_rejects_unproven_remote_assets():
    runner = Mock(assert_configuration_current=Mock())
    environment = SimpleNamespace(assert_current=Mock(), direct_route={"target_node": "production"},
                                  deployment={"backup_upload": {"node": "storage"}})
    runner.run.side_effect = [
        SimpleNamespace(values={"backup_capacity_assets": "verified"}),
        SimpleNamespace(values={}),
    ]
    with pytest.raises(RuntimeError, match="unproven"):
        capacity_policy.verify_managed_backup_capacity(runner, environment)
    production, storage = (call.args for call in runner.run.call_args_list)
    assert production[0] == "production" and storage[0] == "storage"
    assert f"/usr/local/sbin/sub2api-backup 755 {install_backup_capacity.SENDER_SHA}" in production[1]
    assert f"/usr/local/sbin/sub2api-backup-receiver 755 {install_backup_capacity.RECEIVER_SHA}" in storage[1]
    assert f"/usr/local/libexec/sub2api-release-transport-v2 755 {install_backup_capacity.LEGACY_HELPER_SHA}" in storage[1]
    assert f"/usr/local/libexec/sub2api-release-transport-capacity-v1 755 {install_backup_capacity.HELPER_SHA}" in storage[1]


@pytest.mark.parametrize("rollback", [False, True])
def test_production_install_takes_release_then_backup_lock(monkeypatch, tmp_path, rollback):
    installer = install_backup_capacity
    calls = []

    @contextmanager
    def lock(path, mode):
        calls.append((path.name, mode))
        yield

    monkeypatch.setattr(installer, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr(installer, "existing_lock", lock)
    monkeypatch.setattr(installer, "ACTIVE_CLAIM", tmp_path / "active-claim")
    monkeypatch.setattr(installer, "verified_source", Mock(return_value=b"checked source"))
    monkeypatch.setattr(installer, "activate", Mock(return_value="active digest"))
    for name in ("getuid", "geteuid", "getegid"):
        monkeypatch.setattr(installer.os, name, lambda: 0, raising=False)
    assert installer.install("production", tmp_path, rollback=rollback) == "active digest"
    assert calls == [("sub2api-production-release.lock", 0o600), ("sub2api-backup-global.lock", 0o644)]
    installer.activate.assert_called_once_with(installer.SENDER, b"checked source", installer.SENDER_SHA,
                                              installer.LEGACY_SENDER_SHA, rollback)


@pytest.mark.skipif(os.name != "posix" or getattr(os, "geteuid", lambda: -1)() != 0, reason="Linux root filesystem fixture")
def test_managed_installation_retains_exact_previous_bytes(monkeypatch, tmp_path):
    installer = install_backup_capacity
    monkeypatch.setattr(installer, "trusted_directory", lambda path: None)
    target = tmp_path / "receiver"
    target.write_bytes(b"unknown")
    target.chmod(0o755)
    old, new = b"trusted old bytes", b"trusted new bytes"
    prior, expected = installer.sha(old), installer.sha(new)
    with pytest.raises(RuntimeError, match="installed backup asset differs"):
        installer.activate(target, new, expected, prior, False)
    assert target.read_bytes() == b"unknown"
    target.write_bytes(old)
    assert installer.activate(target, new, expected, prior, False) == expected
    assert installer.activate(target, new, expected, prior, False) == expected
    before = tmp_path / ".receiver.before-capacity-v1"
    receipt = tmp_path / ".receiver.capacity-v1.receipt"
    assert before.read_bytes() == old and stat.S_IMODE(before.stat().st_mode) == 0o755
    assert target.read_bytes() == new and "status=installed" in receipt.read_text()
    before.write_bytes(b"tampered")
    with pytest.raises(RuntimeError, match="installed backup asset differs"):
        installer.activate(target, new, expected, prior, True)
    assert target.read_bytes() == new
    before.write_bytes(old)
    assert installer.activate(target, new, expected, prior, True) == prior
    assert target.read_bytes() == old and "status=rolled_back" in receipt.read_text()
