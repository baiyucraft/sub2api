from __future__ import annotations

import hashlib
import json
from pathlib import Path
import runpy
import shutil
import subprocess
import sys
from types import SimpleNamespace

import pytest

SCRIPTS = Path(__file__).resolve().parents[2]
DRIVERS = SCRIPTS / "full_dr" / "driver"
TARGET = "a" * 40
BASE = "b" * 40
IMAGE = "sha256:" + "d" * 64
RELEASE = f"314-{BASE[:12]}-123-cafeface"
DRILL = "full-dr-11111111-2222-3333-4444-555555555555"
CAPTURE = f"315-{TARGET[:12]}-123-decaface"
BUNDLE = "4" * 64
EVENT = "授权对本次目标运行独立灾备，并由指定人员审阅。"


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def raw_json(value):
    return json.dumps(value, ensure_ascii=False).encode("utf-8")


def write(path, raw):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(raw)
    return digest(raw)


@pytest.fixture
def episode(tmp_path):
    package = tmp_path / ".tmp" / "full-dr" / "test-session"
    run = package / f"run-{TARGET[:12]}-r3"
    run.mkdir(parents=True)
    for script in ("active-source.py", "capacity-policy.py", "independent-review-offline.py",
                   "independent-review-post-v3.py"):
        shutil.copyfile(DRIVERS / script, run / script)
    origin = tmp_path / ".tmp" / "releases" / RELEASE
    active_manifest = {"release_id": RELEASE, "profile": "314", "version": "0.9.4-baiyu",
                       "commit_sha": BASE, "deployment_mode": "downtime"}
    gate = {"manifest": active_manifest, "evidence": {"candidate_image_id": IMAGE}}
    active_files = {
        "manifest.json": raw_json(active_manifest),
        "gate/gate.json": raw_json(gate),
        "gate/gate.sig": b"signature fixture",
        "gate/production-result.json": raw_json({"release_id": RELEASE, "deployment_mode": "downtime",
                                                  "status": "verified"}),
        "release-report.json": raw_json({"release_id": RELEASE, "commit": BASE, "claim_consumed": True,
                                         "profile": "314", "version": "0.9.4-baiyu", "deployment_mode": "downtime",
                                         "production_status": "verified", "runner_status": "verified",
                                         "images": {"running": IMAGE}}),
    }
    manifest = {"schema": 1, "target_commit": TARGET, "profile": "315", "mode": "downtime",
                "active_release_id": RELEASE,
                "active_files": {name: write(origin / name, raw) for name, raw in active_files.items()}}
    source = raw_json({
        "item": 501,
        "entry": {"role": "user", "text": "合并后按本次发布门禁续办。"},
        "owner_event": {"id": "e104", "actor": {"kind": "owner"}, "data": {"text": EVENT}},
    })
    item = raw_json({"item": 501, "events": [{"id": "e103", "text": "核对变更。"},
                                             {"id": "e104", "actor": "owner", "text": EVENT}]})
    manifest["owner_source_sha256"] = write(run / "owner-source.json", source)
    manifest["owner_item_sha256"] = write(run / "owner-item-readback.json", item)
    owner_scope = {
        **{key: manifest[key] for key in ("target_commit", "profile", "mode", "active_release_id",
                                         "owner_source_sha256", "owner_item_sha256")},
        "schema": 1, "type": "full-dr-owner-authorization", "scope": "offline-full-dr-only",
        "decision": "approve", "session": package.name, "run": run.name, "operator": "operator-a",
        "reviewer": "reviewer-b", "owner_event_id": "e104", "owner_event_text_sha256": digest(EVENT.encode()),
    }
    manifest["owner_scope_sha256"] = write(package / "owner-scope.json", raw_json(owner_scope))
    write(package / "source-manifest.json", raw_json(manifest))
    pin = {
        "active_app": {"release_id": RELEASE, "container": "sub2api-test", "port": 18081, "instance_id": "iid-123"},
        "slot_sha256": "e" * 64, "docker_instance_id": "iid-123", "image_id": IMAGE,
    }
    write(run / "active-pin.json", raw_json(pin))
    intent = {
        "schema": 1, "target_commit": TARGET, "profile": "315", "base_commit": BASE,
        "production_identity": pin, "production_current_image_id": IMAGE, "drill_id": DRILL,
        "source_release_id": CAPTURE, "bundle_sha256": BUNDLE,
    }
    write(run / "drill-intent.json", raw_json(intent))
    return run, origin, manifest, owner_scope, intent


def offline(run):
    return runpy.run_path(str(run / "independent-review-offline.py"))


def authorize(run, intent):
    module = offline(run)
    return module["authorization_record"](
        raw_json(intent), (run / "owner-source.json").read_bytes(),
        (run / "owner-item-readback.json").read_bytes(),
    )


def test_authorizes_distinct_normal_owner_messages_and_actual_serving_release(episode):
    run, _, _, _, intent = episode
    raw = authorize(run, intent)
    record = json.loads(raw)
    assert record["owner_message"] != record["owner_event_text"] == EVENT
    assert record["production_release_id"] == RELEASE
    assert record["target_commit"] == TARGET
    request = {
        "target_commit": TARGET, "drill_id": DRILL, "release_id": CAPTURE, "reviewer": "reviewer-b",
        "recovery_helper_bundle_sha256": BUNDLE, "intended_use": "offline-full-dr-only",
        "user_authorization_sha256": digest(raw),
        "drill_context": {"release_id": CAPTURE, "commit_sha": BASE, "deployment_mode": "downtime",
                          "version": "0.9.4-baiyu", "candidate_image_id": IMAGE, "profile": 314},
    }
    matches = offline(run)["authorization_matches"]
    read = lambda name: (run / name).read_bytes()
    assert matches(raw, request, read)
    assert not matches(raw, {**request, "reviewer": "operator-a"}, read)
    assert not matches(raw, {**request, "intended_use": "production-deploy"}, read)
    assert not matches(raw, {**request, "drill_context": {**request["drill_context"], "profile": 315}}, read)


@pytest.mark.parametrize(("field", "value"), [
    ("target_commit", BASE), ("profile", "314"), ("mode", "blue-green"),
    ("active_release_id", f"313-{BASE[:12]}-123-cafeface"), ("session", "previous-session"),
    ("run", f"run-{TARGET[:12]}-r2"), ("reviewer", "OPERATOR-A"), ("decision", "reject"),
    ("scope", "production-deploy"), ("owner_source_sha256", "1" * 64),
    ("owner_item_sha256", "1" * 64), ("owner_event_id", "e105"), ("owner_event_text_sha256", "1" * 64),
])
def test_rejects_wrong_authority_even_if_scope_digest_is_current(episode, field, value):
    run, _, manifest, owner_scope, intent = episode
    manifest["owner_scope_sha256"] = write(run.parent / "owner-scope.json", raw_json({**owner_scope, field: value}))
    write(run.parent / "source-manifest.json", raw_json(manifest))
    with pytest.raises(RuntimeError, match="owner_authorization"):
        authorize(run, intent)


def test_rejects_changed_originals_and_production_identity(episode):
    run, origin, _, _, intent = episode
    with pytest.raises(RuntimeError, match="authorization_intent"):
        authorize(run, {**intent, "production_identity": None})
    (origin / "gate/gate.sig").write_bytes(b"changed")
    with pytest.raises(RuntimeError, match="production_identity_differs"):
        authorize(run, intent)
    (run / "owner-source.json").write_bytes(b"changed")
    with pytest.raises(RuntimeError, match="owner_originals_changed"):
        authorize(run, intent)


def test_rejects_changed_owner_scope_bytes_and_missing_scope(episode):
    run, _, _, _, intent = episode
    scope = run.parent / "owner-scope.json"
    scope.write_bytes(scope.read_bytes() + b"\n")
    with pytest.raises(RuntimeError, match="owner_scope_changed"):
        authorize(run, intent)
    scope.unlink()
    with pytest.raises(FileNotFoundError):
        authorize(run, intent)


@pytest.mark.parametrize(("field", "value", "error"), [
    ("item", 502, "item_differs"),
    ("events", [{"id": "e104", "actor": "agent", "text": EVENT}], "event_differs"),
    ("events", [{"id": "e104", "text": EVENT}, {"id": "e104", "text": EVENT}], "invalid_owner_event_identity"),
])
def test_rejects_inconsistent_readback_even_if_repinned(episode, field, value, error):
    run, _, manifest, owner_scope, intent = episode
    item_path = run / "owner-item-readback.json"
    item = json.loads(item_path.read_bytes())
    item[field] = value
    manifest["owner_item_sha256"] = write(item_path, raw_json(item))
    owner_scope["owner_item_sha256"] = manifest["owner_item_sha256"]
    manifest["owner_scope_sha256"] = write(run.parent / "owner-scope.json", raw_json(owner_scope))
    write(run.parent / "source-manifest.json", raw_json(manifest))
    with pytest.raises(RuntimeError, match=error):
        authorize(run, intent)


def test_serving_manifest_must_match_gate_and_terminal_even_if_repinned(episode):
    run, origin, manifest, _, _ = episode
    result = origin / "gate/production-result.json"
    terminal = json.loads(result.read_bytes())
    manifest["active_files"]["gate/production-result.json"] = write(result, raw_json({
        **terminal, "status": "failed",
    }))
    write(run.parent / "source-manifest.json", raw_json(manifest))
    with pytest.raises(RuntimeError, match="production_identity_differs"):
        runpy.run_path(str(run / "active-source.py"))


def test_active_probe_binds_remote_readback_to_frozen_slot(episode):
    run, _, _, _, intent = episode
    active = runpy.run_path(str(run / "active-source.py"))
    pin = intent["production_identity"]

    def reply(identity):
        def run_with_input(host, command, names, payload, *, timeout):
            assert (host, command, names, timeout) == (
                "racknerd", "python3 -X utf8 -I -S -B -", {"production_identity"}, 45,
            )
            assert RELEASE.encode() in payload
            return SimpleNamespace(values={"production_identity": raw_json(identity).decode()})
        return SimpleNamespace(run_with_input=run_with_input)

    assert active["confirm"](reply(pin)) == pin
    assert active["guard"]().startswith("python3 -X utf8 -I -S -B -")
    with pytest.raises(RuntimeError, match="production_identity_differs"):
        active["confirm"](reply({**pin, "slot_sha256": "f" * 64}))


def test_preview_and_explicit_initial_review_cli(episode):
    run, _, _, _, _ = episode
    root = run.parents[3]
    scripts = root / ".agents/skills/sub2api-production-deploy/scripts"
    write(scripts / "release.py", b"def _maintenance_imports(scripts): pass\n")
    write(run / "run.py", b"""
def review_material(intent):
    return {'reviewed_files': {'source-transfer.py': '0' * 64}, 'target_commit': intent['target_commit']}
def capacity_admission(intent):
    return {}, {'capacity_source_sha256': '1' * 64, 'budget_sha256': '2' * 64}
def reviewed_driver(intent):
    return '3' * 64
def guest_storage_policy(intent, transfer):
    if transfer['guest_storage_policy'] != {'test': 'verified'}:
        raise RuntimeError('invalid fixture storage evidence')
    return 'verified'
""")
    command = [sys.executable, "-X", "utf8", "-I", "-S", "-B",
               str(run / "independent-review-offline.py"), "--prepare-reviews"]

    def invoke(*args):
        return subprocess.run(command + list(args), capture_output=True, text=True, timeout=30)

    preview = json.loads(invoke().stdout)
    code = run / "followup-driver-independent-review.json"
    transfer = run / "source-transfer-independent-review.json"
    assert not code.exists() and not transfer.exists()
    flags = ["--approve", "--role", "independent-reviewer", "--reviewer", preview["reviewer"],
             "--driver-reviewed", "--transfer-checks-sha256", preview["transfer_checks_sha256"]]
    assert invoke(*flags, "--material-sha256", preview["material_sha256"]).returncode != 0
    assert invoke(*flags, "--owner-scope-reviewed", "--material-sha256", "0" * 64).returncode != 0
    assert not code.exists() and not transfer.exists()
    flags.extend(("--owner-scope-reviewed", "--material-sha256", preview["material_sha256"]))
    policy_path = run.parent / "guest-approval.json"
    policy_digest = write(policy_path, raw_json({"test": "verified"}))
    assert invoke(*flags, "--guest-storage-approval", str(policy_path)).returncode != 0
    assert invoke(*flags, "--guest-storage-approval", str(policy_path),
                  "--guest-storage-approval-sha256", "0" * 64).returncode != 0
    rejected_policy = run.parent / "invalid-guest-approval.json"
    rejected_digest = write(rejected_policy, raw_json({"test": "unverified"}))
    assert invoke(*flags, "--guest-storage-approval", str(rejected_policy),
                  "--guest-storage-approval-sha256", rejected_digest).returncode != 0
    assert not code.exists() and not transfer.exists()
    accepted = invoke(*flags)
    assert accepted.returncode == 0, accepted.stderr
    driver = json.loads(code.read_bytes())
    source = json.loads(transfer.read_bytes())
    assert driver["owner_scope_reviewed"] is True
    assert driver["role"] == "independent-reviewer" and driver["reviewer"] == "reviewer-b"
    assert source["driver_review_sha256"] == digest(code.read_bytes())
    assert source["checks"] and all(value is True for value in source["checks"].values())
    assert "guest_storage_policy" not in source
    assert invoke(*flags).returncode == 0
    assert invoke(*flags, "--guest-storage-approval", str(policy_path),
                  "--guest-storage-approval-sha256", policy_digest).returncode != 0
    transfer.chmod(0o600)
    transfer.unlink()
    compact = invoke(*flags, "--guest-storage-approval", str(policy_path),
                     "--guest-storage-approval-sha256", policy_digest)
    assert compact.returncode == 0, compact.stderr
    assert json.loads(transfer.read_bytes())["guest_storage_policy"] == {"test": "verified"}


@pytest.mark.parametrize(("remaining", "timeout"), [(1199, None), (1200, 600), (1201, 601), (8000, 7200)])
def test_offline_review_uses_launch_timeout(remaining, timeout):
    allowed_timeout = offline(DRIVERS)["allowed_timeout"]
    request = {"created_at": 100, "expires_at": 100 + remaining}
    if timeout is None:
        with pytest.raises(RuntimeError, match="insufficient_remaining_authorization_window"):
            allowed_timeout(request, 100)
    else:
        assert allowed_timeout(request, 100) == timeout


def test_offline_review_rejects_request_before_start():
    allowed_timeout = offline(DRIVERS)["allowed_timeout"]
    with pytest.raises(RuntimeError, match="authorization_not_yet_valid"):
        allowed_timeout({"created_at": 101, "expires_at": 7300}, 100)


@pytest.mark.parametrize(("times", "findings_written", "approved"), [
    ((101,), False, False),
    ((100, 101), True, False),
    ((100, 100), True, True),
])
def test_offline_approval_rechecks_launch_window_before_writing(episode, monkeypatch, times, findings_written, approved):
    run, _, _, _, _ = episode
    publish = offline(run)["write_offline_approval"]
    clock = iter(times)
    monkeypatch.setitem(publish.__globals__, "time", SimpleNamespace(time=lambda: next(clock)))
    request = {"created_at": 100, "expires_at": 1300, "reviewer": "reviewer-b",
               "audit_id": "audit-" + "0" * 32, "user_authorization_sha256": "a" * 64}
    request_sha = "b" * 64
    approval_file = run / "review-offline-approval.json"
    findings_file = run / "review-offline-findings.json"
    if approved:
        findings_sha, approval_sha = publish(request, {"checks": {"example": True}}, request_sha)
        assert findings_sha == digest(findings_file.read_bytes())
        assert approval_sha == digest(approval_file.read_bytes())
        approval = json.loads(approval_file.read_bytes())
        assert approval["findings_sha256"] == findings_sha
        assert approval["request_sha256"] == request_sha
        assert approval["approved_at"] == json.loads(findings_file.read_bytes())["reviewed_at"] == 100
    else:
        with pytest.raises(RuntimeError, match="insufficient_remaining_authorization_window"):
            publish(request, {"checks": {"example": True}}, request_sha)
    assert findings_file.exists() == findings_written
    assert approval_file.exists() == approved


def test_post_review_requires_exact_offline_findings_and_launch_binding():
    post = runpy.run_path(str(DRIVERS / "independent-review-post-v3.py"))
    findings = "6" * 64
    approval = {"schema": 2, "type": "sub2api-isolated-recovery-approval", "independent": True,
                "findings_sha256": findings}
    assert post["offline_approval_schema_matches"](approval)
    assert not post["offline_approval_schema_matches"]({**approval, "independent": 1})
    assert post["findings_binding_matches"](approval, findings, {"findings_sha256": findings})
    assert not post["findings_binding_matches"](approval, findings, {"findings_sha256": "7" * 64})
    assert not post["findings_binding_matches"](approval, "7" * 64, {"findings_sha256": findings})
