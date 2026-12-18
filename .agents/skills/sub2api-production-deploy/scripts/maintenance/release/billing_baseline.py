"""Local, signed 296 -> 298 downtime evidence. Never print balances or identities."""
from __future__ import annotations

import base64
import ctypes
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

# Executed with -IB. Load only the signed helpers beside this file.
if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))

import billing_history
import billing_snapshot


def require(ok):
    if not ok:
        raise ValueError("database baseline rejected")


def unique(pairs):
    obj = dict(pairs)
    require(len(pairs) == len(obj))
    return obj


def encode(value):
    return (json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n").encode("ascii")


def sha(data):
    return hashlib.sha256(data).hexdigest()


def read(path, mode=0o600):
    before = path.lstat()
    require(stat.S_ISREG(before.st_mode) and before.st_nlink == 1 and before.st_uid == before.st_gid == 0)
    require((mode is None or stat.S_IMODE(before.st_mode) == mode) and 0 < before.st_size <= 128 * 1024**2)
    with path.open("rb") as stream:
        require(os.path.samestat(before, os.fstat(stream.fileno())))
        data = stream.read(before.st_size + 1)
    require(len(data) == before.st_size and os.path.samestat(before, path.lstat()))
    return data


def publish(path, data):
    # Linux renameat2(RENAME_NOREPLACE). Never overwrite a stale proof, nor
    # leave a two-link inode in the cleanup inventory on process loss.
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".billing-")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(fd)
        rename = ctypes.CDLL(None, use_errno=True).renameat2
        rename.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint)
        if rename(-100, os.fsencode(tmp), -100, os.fsencode(path), 1):
            raise OSError(ctypes.get_errno(), "cannot publish billing evidence")
    finally:
        Path(tmp).unlink(missing_ok=True)
    folder = os.open(path.parent, os.O_DIRECTORY)
    try:
        os.fsync(folder)
    finally:
        os.close(folder)
    require(read(path) == data)


def binding(gate, state, receipt):
    manifest, evidence = gate["manifest"], gate["evidence"]
    release = state.name
    target = manifest["commit_sha"]
    source = manifest["recovery_gate"]["base_commit"]
    report_sha = manifest["billing_database_baseline_sha256"]
    require(manifest["schema"] == 2 and str(manifest["profile"]) == "298"
            and manifest["deployment_mode"] == "downtime" and manifest["release_id"] == release
            and evidence["migration_evidence"]["pending"] == [])
    require(re.fullmatch("[0-9a-f]{40}", target) and re.fullmatch("[0-9a-f]{40}", source))
    require(re.fullmatch("298-" + target[:12] + "-[0-9]+-[0-9a-f]{8}", release))
    old = read(state / "pre-image-id", None).decode().strip()
    candidate = evidence["candidate_image_id"]
    require(old == evidence["production_current_image_id"] and old != candidate
            and all(re.fullmatch("sha256:[a-f0-9]{64}", i) for i in (candidate, old)))
    slot = dict(line.split("=", 1) for line in read(state / "pre-active-app", None).decode().splitlines())
    previous = slot["release_id"]
    require(previous == billing_history.RELEASE
            and re.fullmatch("296-" + source[:12] + "-[0-9]+-[0-9a-f]{8}", previous)
            and slot["instance_id"] in (previous + "-active", previous + "-candidate"))
    backup = read(state / "backup-result", 0o400)
    require(sha(backup) == receipt and re.fullmatch("[a-f0-9]{64}", report_sha))
    require(b"traffic_preserved=true" in backup.splitlines()
            and b"local_restore_point_ready=true" in backup.splitlines()
            and re.search(rb"^backup_attempt_id=" + release.encode() + rb"-[123]$", backup, re.M))
    return {"schema": 2, "mode": "database_baseline", "historical_quota": "unproven",
            "independent_history": False, "release_id": release, "source_release_id": previous,
            "source_commit": source, "target_commit": target, "old_image_id": old,
            "candidate_image_id": candidate, "backup_receipt_sha256": receipt,
            "report_sha256": report_sha}


class Review:
    def __init__(self, state, context):
        self.state = state
        self.context = context

    def path(self, name):
        return self.state / ("billing-" + name)

    def report(self, raw):
        require(0 < len(raw) <= 40960 and sha(raw) == self.context["report_sha256"])
        report = json.loads(raw, object_pairs_hook=unique)
        billing_history.validate_report(report)
        return report

    def capture(self, report):
        snapshot = billing_snapshot.capture(history_windows=billing_history.history_windows(report))
        billing_snapshot.validate(snapshot)
        return snapshot

    def precheck(self, raw):
        report = self.report(raw)
        snapshot = self.capture(report)
        crosscheck = billing_history.crosscheck(report, snapshot)
        history = encode({"source_b64": base64.b64encode(raw).decode(), "snapshot": snapshot,
                          "crosscheck": crosscheck})
        publish(self.path("history"), history)
        publish(self.path("precheck.json"), encode(dict(self.context, history_sha256=sha(history),
                sources=[s["source_kind"] for s in report["sources"]])))

    def verify(self):
        raw = read(self.path("history"))
        history = json.loads(raw, object_pairs_hook=unique)
        report = self.report(base64.b64decode(history["source_b64"], validate=True))
        expected = encode(dict(self.context, history_sha256=sha(raw),
                               sources=[s["source_kind"] for s in report["sources"]]))
        require(read(self.path("precheck.json")) == expected)
        snapshot = history["snapshot"]
        billing_snapshot.validate(snapshot)
        require(encode(billing_history.crosscheck(report, snapshot)) == encode(history["crosscheck"]))
        return sha(expected), report, snapshot

    def request(self, baseline):
        require(read(self.path("baseline")) == (baseline + "\n").encode())
        raw = read(self.path("request"))
        release, runtime, stopped, image = raw.decode("ascii").splitlines()
        require(release == self.context["release_id"] and image == self.context["candidate_image_id"])
        require(read(self.path("review-required")) == f"{release}\n{runtime}\n{image}\n{baseline}\n".encode())
        require(raw == f"{release}\n{runtime}\n{stopped}\n{image}\n".encode())
        return raw

    def window(self):
        raw = read(self.path("window"))
        request = read(self.path("request"))
        lines = raw.decode().splitlines()
        require(lines[:3] == request.decode().splitlines()[:3] and len(lines) == 5)
        start, end = map(int, lines[-2:])
        require(end == start + 120)
        return sha(raw), start, end

    def audit(self, create=False):
        baseline, report, before = self.verify()
        request = self.request(baseline)
        window, start, end = self.window()
        path = self.path("ledger")
        if create:
            require(start <= time.time() < end)
            opening = self.capture(report)
        else:
            opening = json.loads(read(path), object_pairs_hook=unique)["opening"]
        billing_snapshot.validate(opening)
        delta = billing_snapshot.delta(before, opening)
        ledger = encode({"opening": opening, "visible_delta": delta,
                         "crosscheck": billing_history.crosscheck(report, opening)})
        audit = encode(dict(self.context, request_sha256=sha(request), window_sha256=window,
                            precheck_sha256=baseline, ledger_sha256=sha(ledger),
                            basis="frozen_database", deferred_writes="no_pending_observed"))
        proof = request + (sha(audit) + "\n").encode()
        for name, content in (("ledger", ledger), ("audit.json", audit), ("reconciliation", proof)):
            if create:
                require(start <= time.time() < end)
                publish(self.path(name), content)
            else:
                require(read(self.path(name)) == content)
            require(self.path(name).stat().st_mtime_ns > self.path("request").stat().st_mtime_ns)
        return sha(proof), report, opening

    def compare(self, approved, step):
        digest, report, opening = self.audit()
        require(digest == approved)
        current = self.capture(report)
        billing_snapshot.assert_equal(opening, current)
        return encode({"step": step, "proof_sha256": digest, "opening_sha256": sha(encode(opening)),
                       "observation_sha256": sha(encode({k: v for k, v in current.items() if k != "captured_at"})),
                       "equal": True})

    def return_only(self, create):
        # Deliberately independent of any partial final audit or failed capture.
        # This digest can only authorize returning to the same stopped writer.
        baseline, _, _ = self.verify()
        request = self.request(baseline)
        require(read(self.path("restore-required")) == request)
        payload = encode(dict(self.context, action="return_original_writer_only",
                              request_sha256=sha(request), precheck_sha256=baseline))
        path = self.path("return-only")
        if create and not os.path.lexists(path):
            publish(path, payload)
        require(read(path) == payload)
        return sha(payload)


def archive(review, destination, gate, step, observation):
    """Retain encrypted originals outside the plaintext state cleanup."""
    recipient = Path("/root/.config/sub2api-backup/age-recipient.txt")
    recovery = gate["manifest"]["recovery_gate"]
    if recovery.get("schema") == 2:
        recipient = destination / "backup-recipient.txt"
        approved = recovery["full_recovery_evidence"]["payload"]["source"]["approved_recipient_sha256"]
        require(sha(read(recipient, 0o400).rstrip(b"\n")) == approved)
    key = read(recipient, None).strip()
    require(re.fullmatch(rb"age1[023456789acdefghjklmnpqrstuvwxyz]{58}", key))
    names = ["history", "precheck.json"]
    if step != "precheck":
        names.extend(["baseline", "review-required", "window", "request", "ledger", "audit.json", "reconciliation"])
    payload = encode({"binding": review.context, "stage": step, "observation": json.loads(observation),
                      "originals": {k: base64.b64encode(read(review.path(k))).decode() for k in names}})
    target = destination / ("billing-" + step)
    if os.path.lexists(target):
        require(target.is_dir() and not target.is_symlink())
        receipt = encode({"ciphertext": sha(read(target / "records.age")), "originals": sha(payload)})
        require(read(target / "receipt.json") == receipt)
        return
    encrypted = subprocess.run(["age", "-r", key.decode()], input=payload, stdout=subprocess.PIPE,
                               stderr=subprocess.DEVNULL, timeout=20, check=True).stdout
    require(encrypted.startswith(b"age-encryption.org/v1\n"))
    # Publish ciphertext and receipt in a single directory rename. A killed
    # writer can leave only a private, unreferenced staging directory.
    staging = Path(tempfile.mkdtemp(dir=destination, prefix=".billing-archive-"))
    publish(staging / "records.age", encrypted)
    publish(staging / "receipt.json", encode({"ciphertext": sha(encrypted), "originals": sha(payload)}))
    os.rename(staging, target)
    folder = os.open(destination, os.O_DIRECTORY)
    try:
        os.fsync(folder)
    finally:
        os.close(folder)


def main(argv):
    action, release, receipt, *args = argv
    require(re.fullmatch(r"298-[0-9a-f]{12}-[0-9]+-[0-9a-f]{8}", release))
    state = Path("/opt/sub2api/backups/release-state") / release
    destination = Path("/opt/sub2api/releases") / release
    for directory in (state, destination):
        require(directory.resolve(strict=True) == directory and directory.is_dir())
    gate = json.loads(read(Path(__file__).resolve().parent.parent / "gate.json", None), object_pairs_hook=unique)
    review = Review(state, binding(gate, state, receipt))
    if action == "precheck":
        review.precheck(base64.b64decode(os.environ.pop("BILLING_DATABASE_BASELINE_B64"), validate=True))
        archive(review, destination, gate, "precheck", encode({"baseline": review.verify()[0]}))
    elif action == "precheck-digest":
        print(review.verify()[0])
    elif action == "audit":
        review.audit(create=True)
    elif action == "audit-digest":
        print(review.audit()[0])
    elif action in ("restore", "restore-digest"):
        print(review.return_only(action == "restore"))
    elif action == "compare":
        approved, step = args
        require(step in ("ordinary-to-managed-before", "ordinary-to-managed-after",
                         "managed-to-ordinary-before", "managed-to-ordinary-after", "return-before"))
        observation = review.compare(approved, step)
        if step.endswith("-after") or step == "ordinary-to-managed-before":
            archive(review, destination, gate, step, observation)
    else:
        raise ValueError("invalid stage")


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except Exception:
        sys.exit("database billing evidence rejected")
