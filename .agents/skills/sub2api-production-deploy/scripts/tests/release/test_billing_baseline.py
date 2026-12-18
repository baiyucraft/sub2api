"""Exercise the signed billing evidence offline, never reading the deployment configuration."""
import copy
import importlib.util
import json
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

HERE = Path(__file__).resolve().parent
ASSETS = HERE.parents[1] / "maintenance/release"
spec = importlib.util.spec_from_file_location("downtime_baseline", ASSETS / "billing_baseline.py")
review = importlib.util.module_from_spec(spec)
sys.path.insert(0, str(ASSETS))
try:
    spec.loader.exec_module(review)
finally:
    sys.path.pop(0)
examples = runpy.run_path(str(HERE / "test_billing_history.py"))
RELEASE = "298-" + "b" * 12 + "-123-efefefef"
OLD = "sha256:" + "1" * 64
NEW = "sha256:" + "2" * 64


@pytest.fixture
def evidence(tmp_path, monkeypatch):
    data = examples["HistoryTests"]()
    data.setUp()
    try:
        report = review.encode(data.merged())
    finally:
        data.doCleanups()
    state = tmp_path / RELEASE
    state.mkdir()
    # Metadata emulation only. Windows cannot express the production uid/mode.
    if os.name == "nt" or os.geteuid() != 0:
        monkeypatch.setattr(review, "read", lambda p, mode=None: p.read_bytes())
    if os.name == "nt":
        def publish(path, raw):
            with path.open("xb") as f:
                f.write(raw)
        monkeypatch.setattr(review, "publish", publish)
    previous = review.billing_history.RELEASE
    (state / "pre-active-app").write_bytes(f"release_id={previous}\ninstance_id={previous}-active\n".encode())
    (state / "pre-image-id").write_bytes((OLD + "\n").encode())
    receipt = f"backup_attempt_id={RELEASE}-1\ntraffic_preserved=true\nlocal_restore_point_ready=true\n".encode()
    (state / "backup-result").write_bytes(receipt)
    (state / "backup-result").chmod(0o400)
    manifest = {"profile": "298", "schema": 2, "release_id": RELEASE, "deployment_mode": "downtime",
                "commit_sha": "b" * 40, "billing_database_baseline_sha256": review.sha(report),
                "recovery_gate": {"base_commit": previous.split("-")[1] + "d" * 28}}
    gate = {"manifest": manifest, "evidence": {"production_current_image_id": OLD,
            "candidate_image_id": NEW, "migration_evidence": {"pending": []}}}
    context = review.binding(gate, state, review.sha(receipt))
    helper = review.Review(state, context)
    def capture(history_windows):
        assert history_windows == ((10, 12), (20, 22))
        return review.billing_snapshot.from_payload(copy.deepcopy(data.production))
    monkeypatch.setattr(review.billing_snapshot, "capture", capture)
    return SimpleNamespace(helper=helper, report=report, payload=data.production, gate=gate,
                           state=state, receipt=review.sha(receipt))


def prepare(e):
    helper = e.helper
    helper.precheck(e.report)
    baseline, _, _ = helper.verify()
    request = f"{RELEASE}\nold {OLD} started\nold started stopped exited 0\n{NEW}\n".encode()
    start = int(time.time())
    for name, text in (
        ("baseline", baseline + "\n"),
        ("review-required", f"{RELEASE}\nold {OLD} started\n{NEW}\n{baseline}\n"),
        ("request", request.decode()),
        ("window", f"{RELEASE}\nold {OLD} started\nold started stopped exited 0\n{start}\n{start + 120}\n"),
    ):
        review.publish(helper.path(name), text.encode())
    os.utime(helper.path("request"), (start - 1, start - 1))
    return request


@pytest.mark.parametrize("bad", ["source", "target", "active", "pending", "old_image", "candidate", "backup", "mode"])
def test_binding_rejects_other_release(evidence, bad):
    e = evidence
    gate = e.gate
    if bad == "source":
        gate["manifest"]["recovery_gate"]["base_commit"] = "a" * 40
    elif bad == "target":
        gate["manifest"]["commit_sha"] = "c" * 40
    elif bad == "active":
        (e.state / "pre-active-app").write_bytes(b"release_id=297-unknown\ninstance_id=297-unknown-active\n")
    elif bad == "pending":
        gate["evidence"]["migration_evidence"]["pending"] = [{}]
    elif bad == "old_image":
        gate["evidence"]["production_current_image_id"] = NEW
    elif bad == "candidate":
        gate["evidence"]["candidate_image_id"] = OLD
    elif bad == "backup":
        e.receipt = "5" * 64
    elif bad == "mode":
        gate["manifest"]["deployment_mode"] = "blue-green"
    with pytest.raises(ValueError):
        review.binding(gate, e.state, e.receipt)


def test_bound_precheck_delta_and_both_directions(evidence):
    e = evidence
    prepare(e)
    h = e.helper
    digest, _, _ = h.audit(create=True)
    assert h.audit()[0] == digest
    for name in ("precheck.json", "audit.json"):
        data = json.loads(h.path(name).read_bytes())
        assert data["historical_quota"] == "unproven" and not data["independent_history"]
        assert "verified" not in str(data)
    for step in ("ordinary-to-managed-before", "ordinary-to-managed-after",
                 "managed-to-ordinary-before", "managed-to-ordinary-after"):
        first = h.compare(digest, step)
        e.payload["captured_at"] = "2026-12-18T08:00:01.123456Z"
        assert h.compare(digest, step) == first
    e.payload["items"]["users"][0]["balance"] = "11.00000002"
    with pytest.raises(ValueError):
        h.compare(digest, "managed-to-ordinary-after")


@pytest.mark.parametrize("name", ["request", "window", "baseline", "review-required", "precheck.json",
                                  "history", "ledger", "audit.json", "reconciliation"])
def test_cannot_reuse_rewritten_originals(evidence, name):
    h = evidence.helper
    prepare(evidence)
    h.audit(create=True)
    original = h.path(name)
    original.write_bytes(original.read_bytes() + b"x")
    with pytest.raises(ValueError):
        h.audit()


def test_timeout_and_partial_ledger_allow_only_return_to_old(evidence, monkeypatch):
    h = evidence.helper
    request = prepare(evidence)
    monkeypatch.setattr(time, "time", lambda: h.window()[2])
    with pytest.raises(ValueError):
        h.audit(create=True)
    review.publish(h.path("ledger"), b"incomplete")
    review.publish(h.path("restore-required"), request)
    monkeypatch.setattr(review.billing_snapshot, "capture", lambda **kw: pytest.fail("must not resample"))
    digest = h.return_only(True)
    assert h.return_only(False) == digest == review.sha(h.path("return-only").read_bytes())
    assert not h.path("reconciliation").exists()
    with pytest.raises(ValueError):
        h.audit()
    h.path("restore-required").write_bytes(request + b"x")
    with pytest.raises(ValueError):
        h.return_only(False)


def test_wrong_report_bytes_rejected_before_sample(evidence, monkeypatch):
    monkeypatch.setattr(review.billing_snapshot, "capture", lambda **kw: pytest.fail("unexpected sample"))
    with pytest.raises(ValueError):
        evidence.helper.precheck(evidence.report + b"\n")


def test_signed_entry_imports_and_hides_errors():
    p = subprocess.run([sys.executable, "-I", "-S", "-B", str(ASSETS / "billing_baseline.py"),
                        "precheck", "bogus", "bogus"], capture_output=True)
    assert p.returncode != 0 and not p.stdout and p.stderr.strip() == b"database billing evidence rejected"


def test_release_only_opens_without_claiming_daily(evidence, monkeypatch):
    h = evidence.helper
    report = json.loads(evidence.report)
    source = next(s for s in report["sources"] if s["source_kind"] == "release")
    evidence.report = review.encode(review.billing_history._report([source]))
    h.context["report_sha256"] = review.sha(evidence.report)
    evidence.payload["history"] = evidence.payload["history"][:1]
    def capture(history_windows):
        assert history_windows == ((10, 12),)
        return review.billing_snapshot.from_payload(evidence.payload)
    monkeypatch.setattr(review.billing_snapshot, "capture", capture)
    prepare(evidence)
    assert json.loads(h.path("precheck.json").read_bytes())["sources"] == ["release"]
    assert h.audit(create=True)[0] == h.audit()[0]


def test_archive_interruption_and_retry(evidence, monkeypatch, tmp_path):
    h = evidence.helper
    prepare(evidence)
    proof = h.audit(create=True)[0]
    step = "managed-to-ordinary-after"
    payload = h.compare(proof, step)
    dest = tmp_path / "encrypted"
    dest.mkdir()
    key = b"age1" + b"q" * 58
    path = dest / "backup-recipient.txt"
    path.write_bytes(key)
    path.chmod(0o400)
    gate = {"manifest": {"recovery_gate": {"schema": 2, "full_recovery_evidence": {
        "payload": {"source": {"approved_recipient_sha256": review.sha(key)}}}}}}
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: SimpleNamespace(stdout=b"age-encryption.org/v1\ncipher"))
    with monkeypatch.context() as m:
        m.setattr(os, "rename", lambda *a: (_ for _ in ()).throw(InterruptedError()))
        with pytest.raises(InterruptedError):
            review.archive(h, dest, gate, step, payload)
    assert not (dest / ("billing-" + step)).exists()
    if os.name == "nt":
        monkeypatch.setattr(os, "open", lambda *a, **k: 123)
        monkeypatch.setattr(os, "O_DIRECTORY", 0, raising=False)
        monkeypatch.setattr(os, "fsync", lambda fd: None)
        monkeypatch.setattr(os, "close", lambda fd: None)
    review.archive(h, dest, gate, step, payload)
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: pytest.fail("must not recreate archive"))
    review.archive(h, dest, gate, step, payload)
    (dest / ("billing-" + step) / "records.age").write_bytes(b"other")
    with pytest.raises(ValueError):
        review.archive(h, dest, gate, step, payload)


def shell(tmp_path, script):
    bash = shutil.which("bash") or "C:/Program Files/Git/bin/bash.exe"
    if not Path(bash).is_file():
        pytest.skip("requires Bash")
    source = (ASSETS / "downtime.sh").read_text(encoding="utf-8")
    result = subprocess.run([bash, "--noprofile", "--norc", "-s"], cwd=tmp_path,
                            input="set -Eeuo pipefail\n" + source + "\n" + script,
                            text=True, encoding="utf-8", capture_output=True, timeout=40)
    assert result.returncode == 0, (result.returncode, result.stderr)


def test_dirty_keys_and_volume_markers_block_handoff(tmp_path):
    shell(tmp_path, r'''
mkdir data
downtime_nginx_state() { echo inactive; }
assert_no_application_writers() { :; }
assert_downtime_storage_idle() { :; }
release_redis_password() { echo mock; }
timeout() { cat >/dev/null; echo "$pending"; }
pending=1
if billing_database_idle "$PWD/data"; then exit 11; fi
pending=0
billing_database_idle "$PWD/data"
touch data/.sub2api-ordinary-quota-active
if billing_database_idle "$PWD/data"; then exit 12; fi
''')


def test_interrupted_inverse_handoff_verifies_both_markers_before_skipping(tmp_path):
    shell(tmp_path, r'''
mkdir data state
state_dir=state release_id=fixture candidate_image_id=candidate context_profile=298
proof=$(printf 'f%.0s' {1..64})
echo old >state/old-container-id
echo image >state/pre-image-id
echo 'old image start' >state/downtime-stop-intent
echo 'old start stop exited 0' >state/downtime-stopped
printf '%s\n' fixture 'old image start' ordinary "$PWD/data" no >state/billing-fence
echo yes >state/billing-database
for file in approved ordinary-to-managed-intent managed-to-ordinary-intent; do
  echo "$proof" >"state/billing-$file"
done
printf 'managed-to-ordinary:%s' "$proof" >data/.sub2api-billing-mode
printf '%s:fixture-active' "$proof" >data/.sub2api-billing-candidate
billing_private_file() { [[ -s $1 ]]; }
billing_audit_digest() { echo "$proof"; }
billing_database_compare() { echo "$3" >>measured; }
billing_handoff_command() { touch redispatched; return 1; }
release_redis_password() { echo mock; }
timeout() { cat >/dev/null; [[ $redis == ok ]] || return 1; echo "managed-to-ordinary:$proof"; }
stat() { echo root:root:600:1; }
sync() { :; }
downtime_nginx_state() { echo inactive; }
assert_no_application_writers() { :; }
redis=unreadable
if assert_legacy_handoff managed-to-ordinary; then exit 11; fi
[[ ! -e redispatched && ! -e state/billing-managed-to-ordinary-done ]]
redis=ok
assert_legacy_handoff managed-to-ordinary
assert_legacy_handoff managed-to-ordinary
[[ ! -e redispatched && $(<state/billing-managed-to-ordinary-done) == "$proof" ]]
[[ $(grep -c '^managed-to-ordinary-after$' measured) == 1 ]]
''')
