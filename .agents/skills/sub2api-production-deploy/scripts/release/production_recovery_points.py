"""Recovery-point inventory and receipts. Only invoked by the locked retention shell."""
from __future__ import annotations

import base64
import calendar
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
import time

POLICY = "production-recovery-points/v4"
TRUST = Path("/opt/sub2api-release-trust/vm-gate-ed25519.pub")
ROUTE = Path("/etc/nginx/conf.d/sub2api-release-upstream.conf")
RID = re.compile(r"([1-9][0-9]{0,8})-([0-9a-f]{12})-[0-9]+-[0-9a-f]{8}")
IMAGE = re.compile(r"sha256:[0-9a-f]{64}")
SHA = re.compile(r"[0-9a-f]{64}")
AGE = "recovery-point.age"
RESULT = "backup-result"
LEGACY = {AGE, AGE + ".sha256", "pre-image-id"}
CURRENT = LEGACY | {RESULT, RESULT + ".sha256"}
CHECKSUM_SIDECARS = {AGE + ".sha256", RESULT + ".sha256"}
ISOLATION_RELEASE_DIRS = {".consumed", "assets", "logs"}
ISOLATION_RELEASE_FILES = {".prepared", "gate.json", "gate.sig", "profile-contract.json",
                           "ASSET_SHA256SUMS", "backup-recipient.txt"}
RECEIPT = ".recovery-point-retirement.json"
# Fixed historical observations. Use them only to protect scoped exceptions.
# The 197 replacement restore.sh is the exact blob from Git 599e851fcb6e and
# 879cab35e564. Its only change is Redis access and TTL checks. Its hash is also
# signed by the later consumed 879cab35e564 release, never by the failed release.
HISTORICAL_RESTORE_ID = "197-014144a1c21f-1784560416-353d50f3"
HISTORICAL_RESTORE_WITNESS = "197-879cab35e564-1784563783-559b22d4"
HISTORICAL_RESTORE_HASHES = (
    "c10334aafdfaeb0dcc92fd863566ca2966e025ddc87a7d4dcfbbc6ab6602193e",
    "a2d26d771cd9799161bbf601bfa7c8858b5ce4354200ea18863d1a152fa07a7a",
)
HISTORICAL_RESTORE_AUTHORITY = {
    ".prepared": "07b4b84870f44782ace4ff1cddcff647caf85724e86ae48ff7a6fc1904b843aa",
    "plaintext-cleaned": "2e54fa8f55a804ecaab616929b3ff7a16401c1c6ee07fd5e733cec3dff12e4da",
    "CLAIM_SHA256SUMS": "74e2e230640e2fdf4851a76de8ba328f97577d4af3d15bc534510fd4574b9074",
    "release_id": "79e36915ed484d278c1a4a2cc6270923fc8ac862a0e032bf23db1b750ab5be4c",
    "gate.sig": "f65d3ff752eabb677addf5983417c91a8810853e4f4518b61bfc4741264dbfe6",
    "candidate-archive-retired.json": "b3fe664a0efa47f0dfa18f3950c65c2e6a013d605b6eb4e5c99b185673854f76",
    "marker": "66e445213a57d6fe3d1449144aa347e5d496f09ba692cdd87082c0e897c54a1b",
    "gate.json": "82aac2931dd7f962ed56d62eb95fe2fc3820cd0cdad202151bfb65e5ff3aa407",
}
HISTORICAL_RESTORE_BACKUP = ("d3c7044360f341591a6c1e63fdda22f7b05f0c0d300780fb9d1da66c22c55958", 142944532)
HISTORICAL_RESTORE_CONTEXT = "829b9f3e08f00c897d801981aedd6fc4ed7c6e4ab7150f25b5ffe0f5f2ecbe90"
HISTORICAL_RESTORE_WITNESS_GATE = "e138a052d70dbf0331a5303ca448677e80a09f295e7bc3031d3b8857269a7a44"

# Hand-operated rollback log and configuration, kept as a fixed opaque artifact.
MANUAL_ROLLBACK_NAME = "rollback-243-to-242-20260901T070000Z"
MANUAL_ROLLBACK_FILES = {
    ".env.current": ("3b2e32ae9dc1f72af921fe55ac1c680eac2088037928c360702c2302b09221f2", 19050),
    ".env.target": ("2647942dbce3f87a6acd88a2e55c1bde4d531d30e824695a11fd2345776c464b", 19050),
    "active-app.current": ("cd1fc54f9c72c4aab9ddb5c248c8f923c007422538a7c25e192f63cc681a3bce", 214),
    "current-image-id": ("98eded220a281433f1d5dac9c636aec9a70df784fe4ed14c37f70106f9ed8497", 72),
    "docker-compose.release-active.target.yml": ("f84534ca7064a4b9d28c2711e1ce263254758eb66e64c2b4207cc6deb208efa1", 467),
    "docker-compose.release-active.yml": ("b439ddf190e14b1d4d45beb7ad83c981b7df8b896338db890f0d69404e8ad14a", 467),
    "docker-compose.yml": ("19c35875a56a651906a7d215c2adbe15000b57f46a36cc5c78b71874aa59cb6d", 2697),
    "rollback-apply.log": ("6113be7aedc58bf96d7cee5e338a4a06303c12464b96b2a1fe6f6149840a15cd", 1046),
    "target-image-id": ("c952f8a5160b1abbf82c392238cc05dbcf97825288cf401e1bc45206b55a3fc7", 72),
}
MANUAL_ROLLBACK_OWNERS = {
    "242-15530894d38b-1788106824-2dacfb60": (
        "2c96149e838fd67634524016e73dc608113ff937e03b1ce590a5add3e3505826",
        "ab467e3bbbf9902827a732f5550887fcdd0e222e7a287c94572ff08fe18e7325",
        "84d3fdb9a83a90b73bb816d6d964676ddffb8c07e81be1056e2cc760c03b8fac",
    ),
    "243-7eaccfb47df4-1788240755-087c550b": (
        "c454db28888dfa8e590673db1b518056049a6e39e6b7f6d6859a4d8764bb7930",
        "abf24fd4067fb1f89f4abe7e4907693c698f2a80106486d8a22a463c3546c20a",
        "d9242ac72b4929ee3984471297e299b26152ae67f583f315889a8f26c3cd7f69",
    ),
    "244-e8e6e879b34e-1788291295-29a6c15e": (
        "f5e6abdb7f2b137e6456e6de96d64b9f7a5b299326f62a0d98471b478b25aac0",
        "ec76f30d78dedc181378f58d5f020b1deed3473deec97824ce3d1205eeed2921",
        "7f5d3e990edc5801f9fc3a537a492571ea9b907db67f322442bf4c4300a2e748",
    ),
}
MANUAL_ROLLBACK_REFERENCES = {
    "187-8e2aa94a2305-1784076503-8dc7a273",
    "195-fb077eaff708-1784374851-fdb1b62a",
    "195-fc911323e553-1784373211-ab999491",
    "197-014144a1c21f-1784560416-353d50f3",
    "197-599e851fcb6e-1784562642-d5722c39",
    "235-b3cff87e1bf9-1786646612-7369c9e0",
    "235-c99f5cd9db1c-1786651174-496f0f37",
    "238-c328e0b99996-1786900201-49a94de1",
    "239-618e91e8cc3a-1786969364-d4788e0c",
    "239-97edc418a80f-1786965869-6c2f2fdb",
    "240-e7718eae9c2e-1787010490-0c21850c",
    "242-83cd14c27df7-1787311920-4bbe07e1",
    "242-fd4118aa7d51-1787313622-de03870e",
}
# This historical consume.sh required plaintext-cleaned before writing marker.
# Earlier and current consumed writers allow cleanup after consumption.
CLEAN_BEFORE_CONSUME = "ad6a3c8f91ae5e452f8d43390750d32d5b28f22fddffb9c1829fc7a1f08147a5"
# Three-file cleanup versions identified by their signed asset digest, never by age.
FROZEN_V1 = "4e39300dc857cd187f4058a3223e13b007b89d0979e0ec50343028e6f9f9ff9f"
FROZEN_V2 = "4c1477761a5a3f46f4f5c2c6e49bb088a5d5e3aeb00e73498901aebef7c68eab"
FROZEN_CLEANERS = {FROZEN_V1, FROZEN_V2}
# Gate-pinned pairs from historical receipts. Backup scripts changed independently
# of cleanup-state.sh, including while the frozen three-file layout was constant.
FROZEN_PAIRS = {
    FROZEN_V1: {
        "ded824930f0e0b998e683bdd4d29ca8ec6f0a562af3d17a7a6ccee176f3d4211",
        "78d6bb0d07ece925c6379c980a39c20b6cb7257e3a7e0a4ab6f0124cb6f03436",
        "b8440cf6fcaafcd089f842d4cb687c5f423fd4a56d8667a9852ef45d06da13b8",
        "27a49355bfd2c59724b779109cf92ac38bd711f9520fa720efd68cf4bf6d1aa6",
    },
    FROZEN_V2: {
        "78d6bb0d07ece925c6379c980a39c20b6cb7257e3a7e0a4ab6f0124cb6f03436",
        "1c03af8be4a5911f27abf00cf866d6f3d43d425d6191bb9a141da7436d45fc9b",
        "27a49355bfd2c59724b779109cf92ac38bd711f9520fa720efd68cf4bf6d1aa6",
        "2ffc68e40b501802df5e46c1290d28a8763d11051d0d3b6a0c3972fd0c44a726",
    },
}
READY_WRITERS = {
    "1a40ad6cc02024b2fb915541694efdf576358ec45cdc0ce45eb108f6256757a9",
    "4fd6f0e7294bcbad93daa1ab0f493adee06f2c0f5249ef50b00cc06b0eeca12a",
    "5e81fa6b1bceaf5802c1a3c8d42f2aa5cd66a47a1c74a045955a5bb9086569bf",
    "7b3c30721c979945a6c62786a0f7f048f9d964b3c1c44e51c1848a12b4d9af33",
    "8282d7550e2d509e3a74df39263d12b3a4e03db3edaac1a19e12e9572748aca1",
    "8e774d7a65ee3f7a41f89dc32082d2c18c399ea9cad76a212f7d644c8ff0bcdf",
}
TRAFFIC_PAIRS = {
    "2bb1be90732fd19f8dc2c67a1c415ce3293883f792284670ac92ad1a47df319e": {
        "9fa4c11a8b780b866b0ca66630bf9ec8e3a96b41567058e3b7f4b665d9737c82"},
    "39dfacdd3fcdff7820478b823607abe7ea50a6a51fb5e26b394dd57ec40fb3c1": {
        "9fa4c11a8b780b866b0ca66630bf9ec8e3a96b41567058e3b7f4b665d9737c82",
        "1c58d05b2c0d61fdb239ba6ed69decbe4a3036818c1dae4e53f2c8d509518b48"},
    "a824f48bdbf8ce488d9a323ff9da51bf62d7277d3687414859a640692cc0e4d1": {
        "10d409d8dd58735c10f8992c7f50b44f3410b29bd4265c66d6b5b8c321d23261",
        "02caa2f87c131d29894293813e404d37e16851855227eb6df5d7224a636bfe96"},
}
TRAFFIC_CLEANERS = set(TRAFFIC_PAIRS)
HOLDS = (".reconciliation", ".rollback", ".rollback-pending", ".hold", ".protected",
         "rollback-input", "recovery-checkpoints", "backup-failure")
DUPLICATE_POLICY = "production-duplicate-backups/v1"
DUPLICATE_INTENT = ".duplicate-backup-retirement.json"
LEGACY_COPY = re.compile(r"sub2api-([1-9][0-9]{0,8}-[0-9a-f]{12}-[0-9]+-[0-9a-f]{8})-[0-9]{8}T[0-9]{6}Z\.tar\.age")
DUPLICATE_ROW_FIELDS = ("release_id", "filename", "checksum", "identity", "allocated", "retained")
CHECKPOINT_PHASES = ("compose_restored", "postgres_restored", "redis_restored", "app_healthy", "nginx_restored",
                     "backup_units_restored", "state_cleanup", "claim_reconciled")
CHECKPOINT_SHA = re.compile(rb"[0-9a-f]{64}\n")
CHECKPOINT_NUMBER = re.compile(rb"[0-9]+\n")
CHECKPOINT_AUX = {
    "postgres.fingerprint": CHECKPOINT_SHA,
    "postgres.metadata": CHECKPOINT_SHA,
    "redis.persistent": CHECKPOINT_NUMBER,
    "redis.health-wait-seconds": CHECKPOINT_NUMBER,
    "redis.run-id.sha256": CHECKPOINT_SHA,
    "backup-units.fingerprint": re.compile(
        rb"sub2api-backup\.service\|[0-9a-f]{64}\|(enabled|disabled|static|indirect|generated|alias)"
        rb"\|(failed|inactive)\nsub2api-backup\.timer\|[0-9a-f]{64}\|enabled\|active\n"),
    "nginx.fingerprint": CHECKPOINT_SHA,
}
INCOMPLETE = (ValueError, TypeError, KeyError, IndexError, AttributeError, FileNotFoundError)


def require(condition, message="invalid recovery point evidence"):
    if not condition:
        raise ValueError(message)


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def digest(data):
    return hashlib.sha256(data).hexdigest()


def unique(items):
    result = {}
    for key, value in items:
        require(key and key not in result)
        result[key] = value
    return result


def document(raw):
    return json.loads(raw, object_pairs_hook=unique)


def fields(raw):
    return unique(line.split("=", 1) for line in raw.decode("ascii").splitlines())


def epoch(text, pattern="%Y-%m-%dT%H:%M:%SZ"):
    stamp = dt.datetime.strptime(text, pattern)
    require(stamp.strftime(pattern) == text)
    return calendar.timegm(stamp.timetuple())


def snapshot(st):
    return [st.st_dev, st.st_ino, st.st_mode, st.st_uid, st.st_gid, st.st_nlink,
            st.st_size, st.st_mtime_ns, st.st_ctime_ns]


def exists(path):
    try:
        path.lstat()
        return True
    except FileNotFoundError:
        return False


def private(st):
    return os.name == "nt" or (st.st_uid == 0 and st.st_gid == 0 and not st.st_mode & 0o022)


def directory(path):
    st = path.lstat()
    require(stat.S_ISDIR(st.st_mode) and private(st) and path.resolve(strict=True) == path)
    return [st.st_dev, st.st_ino, st.st_mode, st.st_uid, st.st_gid]


def read(path, *, stream=False):
    before = path.lstat()
    require(stat.S_ISREG(before.st_mode) and before.st_nlink == 1 and private(before))
    require(stream or before.st_size <= 16 * 1024 * 1024)
    with os.fdopen(os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
                           | getattr(os, "O_BINARY", 0)), "rb") as handle:
        require(snapshot(os.fstat(handle.fileno())) == snapshot(before))
        if stream:
            checksum = hashlib.sha256()
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                checksum.update(chunk)
            raw = checksum.hexdigest()
        else:
            raw = handle.read()
        require(snapshot(os.fstat(handle.fileno())) == snapshot(before))
    require(snapshot(path.lstat()) == snapshot(before))
    return raw


def verify_signature(claim):
    trust = TRUST
    directory(trust.parent)
    read(trust)
    result = subprocess.run(["openssl", "pkeyutl", "-verify", "-pubin", "-inkey", str(trust),
                             "-rawin", "-in", str(claim / "gate.json"), "-sigfile", str(claim / "gate.sig")],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30)
    require(result.returncode == 0)


def verify_review_signature(envelope):
    """Verify the native, domain-separated Full DR payload again under the production trust root."""
    trust = TRUST
    directory(trust.parent)
    signature = envelope["signature"]
    require(signature["algorithm"] == "Ed25519" and digest(read(trust)) == signature["key_sha256"]
            == envelope["payload"]["trusted_public_key_sha256"])
    raw = base64.b64decode(signature["value"], validate=True)
    require(len(raw) == 64)
    signed = {key: envelope[key] for key in ("schema", "type", "payload")}
    with tempfile.TemporaryDirectory(prefix="sub2api-recovery-review-") as directory_name:
        root = Path(directory_name)
        (root / "payload").write_bytes(canonical(signed))
        (root / "signature").write_bytes(raw)
        result = subprocess.run(["openssl", "pkeyutl", "-verify", "-pubin", "-inkey", str(trust),
                                 "-rawin", "-in", str(root / "payload"), "-sigfile", str(root / "signature")],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30)
        require(result.returncode == 0)


def replacement_review(rid, proof, point, cutoff):
    """A Gate restore claim and a promoted receipt alone cannot qualify a replacement."""
    try:
        envelope = proof["review"]
        payload = envelope["payload"]
        source = payload["source"]
        require(envelope["schema"] == 2 and envelope["type"] == "sub2api-full-recovery-review"
                and source["kind"] == "encrypted-production-baseline" and source["release_id"] == rid
                and source["artifact_sha256"] == source["observed_artifact_sha256"] == point["checksum"]
                and source["artifact_bytes"] == point["size"] and source["pre_image_id"] == proof["pre"]
                and source["decryption_verified"] is True
                and source["archive_inventory"]["artifact_sha256"] == point["checksum"]
                and payload["measurements"]["compose"]["old_image_id"] == proof["pre"]
                and point["completed"] <= payload["completed_at"] <= payload["review"]["approved_at"] <= cutoff)
        verify_review_signature(envelope)
        return digest(canonical(envelope))
    except INCOMPLETE:
        return None


def gate_identity(raw, rid, proof):
    require(digest(raw) == proof["gate"])
    gate = document(raw)
    manifest, evidence = gate["manifest"], gate["evidence"]
    profile, commit = RID.fullmatch(rid).groups()
    require(manifest["release_id"] == rid and manifest["profile"] == profile
            and re.fullmatch(commit + "[0-9a-f]{28}", manifest["commit_sha"]))
    require(evidence["integration_verified"] is True
            and type(manifest["created_at"]) is int and type(manifest["schema"]) is int)
    if manifest["schema"] == 2:
        mode = manifest.get("recovery_gate", {}).get("mode", "specialized")
        restored = mode in ("specialized", "full")
        require(gate["gate_version"] == 2 and gate["profile_id"] == int(profile)
                and mode in ("fast", "specialized", "full")
                and (restored or int(profile) < 297 or manifest.get("deployment_mode") != "blue-green")
                and evidence["vm_restore_verified"] is restored
                and evidence["release_policy"]["restore_points_verified"] is restored
                and evidence["production_current_image_id"] == manifest["production_current_image_id"] == proof["pre"]
                and SHA.fullmatch(manifest["production_snapshot_sha256"])
                and evidence["production_snapshot_sha256"] == manifest["production_snapshot_sha256"])
    else:
        require(manifest["schema"] == 1 and "gate_version" not in gate and evidence["vm_restore_verified"] is True)
    if int(profile) > 286:
        require(manifest["schema"] == 2 and SHA.fullmatch(proof["contract"])
                and proof["contract"] == manifest["profile_contract_sha256"])
    require(IMAGE.fullmatch(evidence["candidate_image_id"]))
    return manifest, evidence["candidate_image_id"]


def legacy_format(manifest):
    require(manifest["schema"] == 1)
    assets = manifest["release_asset_sha256"]
    cleanup = assets["deploy/maintenance/release/cleanup-state.sh"]
    writer = assets["deploy/maintenance/release/backup.sh"]
    if writer in FROZEN_PAIRS.get(cleanup, ()):
        return "frozen"
    if cleanup == FROZEN_V2 and writer in READY_WRITERS:
        return "frozen_ready"
    require(writer in TRAFFIC_PAIRS.get(cleanup, ()))
    return "traffic"


def validate_legacy_fields(manifest, proof):
    backup = proof["backup"]
    kind = legacy_format(manifest)
    require(proof["receipt"] is None)
    expected = {"artifact", "transport_artifact", "artifact_sha256", "artifact_size", "release_artifact",
                "release_sha256", "backup_promotion", "no_restart_path_proven"}
    if kind == "traffic":
        require(backup["traffic_preserved"] == "true" and backup["redis_backup_mode"] == "rdb")
        expected.update(("traffic_preserved", "redis_backup_mode"))
    else:
        require(backup["writes_frozen"] == "true")
        expected.add("writes_frozen")
    if kind != "frozen":
        require(backup["local_restore_point_ready"] == "true")
        expected.add("local_restore_point_ready")
    require(set(backup) == expected)
    return kind


def validate_backup(rid, proof, manifest, files, size, checksum, terminal_at, *, missing_sidecar=None):
    backup = proof["backup"]
    require(backup["artifact_sha256"] == backup["release_sha256"] == checksum
            and backup["artifact_size"] == str(size) and size > 0
            and backup["release_artifact"] == rid and backup["backup_promotion"] == "verified"
            and backup["no_restart_path_proven"] == "true")
    stamp = re.fullmatch(r"sub2api-([0-9]{8}T[0-9]{6}Z)\.tar\.age", backup["transport_artifact"])[1]
    require(backup["artifact"] == f"sub2api-{rid}-{stamp}.tar.age")
    captured = epoch(stamp, "%Y%m%dT%H%M%SZ")
    completed = proof["verified_at"]
    if missing_sidecar != AGE + ".sha256":
        require(files[AGE + ".sha256"] == f"{checksum}  {AGE}\n".encode())
    pre = proof["pre"]
    require(IMAGE.fullmatch(pre) and files["pre-image-id"] in (pre.encode(), pre.encode() + b"\n"))
    require(manifest.get("production_current_image_id", pre) == pre)
    cleaner, = [checksum for name, checksum in manifest["release_asset_sha256"].items()
                if name in {"deploy/maintenance/release/cleanup-state.sh",
                            ".agents/skills/sub2api-production-deploy/scripts/maintenance/release/cleanup-state.sh"}]
    require(SHA.fullmatch(cleaner))
    if completed is None:
        # Before f878bdc8f6 the writer emitted no per-event clock. The terminal
        # marker bounds completion but is not a fabricated verification time.
        require(RESULT not in files and legacy_format(manifest) == "frozen")
        completed = terminal_at
    require(type(completed) is int and 0 < manifest["created_at"] <= captured <= completed <= terminal_at)
    if RESULT not in files:
        validate_legacy_fields(manifest, proof)
    else:
        require(cleaner not in FROZEN_CLEANERS | TRAFFIC_CLEANERS)
        receipt_digest = digest(files[RESULT])
        if missing_sidecar != RESULT + ".sha256":
            require(files[RESULT + ".sha256"] == f"{receipt_digest}  {RESULT}\n".encode())
        if proof["receipt"] is not None or missing_sidecar is not None:
            require(proof["receipt"] == receipt_digest)
        values = fields(files[RESULT])
        require(all(values.get(k) == backup[k] for k in (
            "artifact", "transport_artifact", "artifact_size", "artifact_sha256", "local_restore_point_ready")))
        require(values["local_restore_point_ready"] == "true" and values["no_restart_path_proven"] == "true"
                and values["redis_backup_mode"] == "rdb")
        require(values == {k: v for k, v in backup.items()
                           if k not in {"backup_promotion", "release_artifact", "release_sha256"}})
        require((values.get("traffic_preserved") == "true") != (values.get("writes_frozen") == "true"))
        if "backup_capture" in values or int(rid.split("-")[0]) > 293:
            require(values["backup_capture"] == "online" and values["traffic_preserved"] == "true"
                    and values["cross_store_writes_frozen"] == "false"
                    and values["postgres_consistency"] == "single_export_snapshot"
                    and values["postgres_globals_consistency"] == "independent_catalog_read"
                    and values["redis_consistency"] == "single_rdb_snapshot"
                    and values["files_consistency"] == "online_copy"
                    and values["backup_attempt_id"] in {f"{rid}-{i}" for i in (1, 2, 3)})
            times = [epoch(values[k], "%Y%m%dT%H%M%SZ") for k in (
                "redis_started_at", "postgres_snapshot_at", "files_copied_at", "backup_completed_at")]
            require(captured <= times[0] and times == sorted(times) and times[-1] <= completed)
        if "backup_completed_at" in values:
            require(captured <= epoch(values["backup_completed_at"], "%Y%m%dT%H%M%SZ") <= completed)
    return captured, completed


def file_set(path):
    directory(path)
    return {p.name: snapshot(p.lstat()) for p in path.iterdir()}


def sync_dir(path):
    if os.name == "nt":  # Synthetic tests only. The production entry requires Linux locks.
        return
    fd = os.open(path, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def receipt_identity(path, expected=None):
    before = snapshot(path.lstat())
    raw = read(path)
    value = document(raw)
    require(isinstance(value, dict) and raw == canonical(value) + b"\n"
            and before == snapshot(path.lstat()), "noncanonical or changed retirement receipt")
    if expected is not None:
        require(raw == canonical(expected) + b"\n", "retirement bytes changed")
    return value, [digest(raw), before]


def retirement_records(releases, pending=None):
    records = {}
    for parent in releases.iterdir():
        rid = parent.name
        if not RID.fullmatch(rid):
            continue
        directory(parent)
        receipt = parent / RECEIPT
        done_path = receipt.with_suffix(".done")
        if not exists(receipt) and not exists(done_path):
            continue
        require(exists(receipt) and (exists(done_path) == (rid != pending)), "unfinished retirement intent")
        intent, first = receipt_identity(receipt)
        require(set(intent) == {"policy", "phase", "release_id", "plan_sha256", "cutoff_epoch", "point",
                                "keeper", "keeper_sha256", "verified_reviews"}
                and intent["phase"] == "intent" and intent["policy"] in {POLICY, "production-recovery-points/v3"}
                and intent["release_id"] == rid and RID.fullmatch(intent["keeper"]) and intent["keeper"] != rid
                and SHA.fullmatch(intent["keeper_sha256"]) and SHA.fullmatch(intent["plan_sha256"])
                and type(intent["cutoff_epoch"]) is int and intent["cutoff_epoch"] > 0
                and intent["point"]["valid"] is True and SHA.fullmatch(intent["point"]["checksum"]),
                "invalid retirement intent")
        records[rid] = [first]
        if rid != pending:
            # v3 hashed the JSON document without the final LF. Always bind the
            # complete file and inode in the plan, including for old receipts.
            expected = {"plan_sha256": intent["plan_sha256"], "release_id": rid,
                        "intent_sha256": first[0] if intent["policy"] == POLICY else digest(canonical(intent))}
            records[rid].append(receipt_identity(done_path, expected)[1])
    return records


def publish(path, value):
    # Publish only fully durable bytes. link() cannot replace a competing intent.
    fd, staged = tempfile.mkstemp(prefix=".recovery-retirement-stage-", dir=path.parent)
    with os.fdopen(fd, "wb") as handle:
        handle.write(canonical(value) + b"\n")
        handle.flush()
        os.fsync(handle.fileno())
        staged_info = os.fstat(handle.fileno())
    os.link(staged, path)
    os.unlink(staged)
    sync_dir(path.parent)
    identity = receipt_identity(path, value)[1]
    require(identity[1][:2] == [staged_info.st_dev, staged_info.st_ino], "receipt replaced at publication")
    return identity


def slot_asset():
    local = Path(__file__).with_name("slot-identity.sh")
    return local if exists(local) else Path(__file__).parents[1] / "maintenance/release/slot-identity.sh"


def check_health(url, instance, *options):
    # Like bg_http, retain no response body, server identifiers or headers.
    response = subprocess.run(
        ["curl", "-q", "-fsS", "--max-time", "4", "--noproxy", "*", "-H", "Connection: close",
         "-H", "Cache-Control: no-cache", "-D", "-", "-o", "/dev/null", *options, url + "/health"],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=6)
    lines = response.stdout.splitlines()
    require(response.returncode == 0 and lines and re.fullmatch(rb"HTTP/\d(?:\.\d)? 200(?: .*)?", lines[0]),
            "ingress health unavailable")
    for name, expected in ((b"x-sub2api-instance", instance.encode()), (b"x-sub2api-background-ready", b"true")):
        require([line.partition(b":")[2].strip() for line in lines[1:]
                 if line.partition(b":")[0].lower() == name] == [expected], "ingress health differs")


def active_runtime(slot, endpoint):
    """Reuse the native read-only Gate, runtime version, activation marker and readiness checks."""
    route = ROUTE
    require(route.resolve(strict=True) == route)
    raw_route = read(route)
    # expose.sh and blue-green.sh own the entire file. No extra upstream or directive.
    expected = ("upstream sub2api_release_backend {\n"
                f"    server 127.0.0.1:{slot['port']};\n"
                "    keepalive 128;\n}\n")
    require(raw_route == expected.encode(), "active ingress route differs")
    command = r"""
set -Eeuo pipefail
source "$1"
bg_slot_identity "$2" "$3" "$4"
systemctl is-active --quiet nginx
timeout 5 docker inspect -f 'runtime={{.Id}}:{{.State.StartedAt}}:{{.State.Status}}' "$2"
"""
    result = subprocess.run(["bash", "--noprofile", "--norc", "-c", command, "slot",
                             str(slot_asset()), slot["container"], slot["port"], slot["image_id"]],
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=40)
    require(result.returncode == 0, "active runtime unproven")
    values = fields(result.stdout)
    identity = values.pop("runtime")
    require(values == slot and re.fullmatch(r"[0-9a-f]{64}:[0-9T:.Z-]+:running", identity),
            "active runtime differs")
    domain, address = endpoint
    require(re.fullmatch(r"[A-Za-z0-9.-]+", domain) and re.fullmatch(r"[0-9a-fA-F:.]+", address))
    check_health("http://127.0.0.1:" + slot["port"], slot["instance_id"])
    check_health("https://" + domain, slot["instance_id"], "--resolve", f"{domain}:443:{address}")
    require(read(route) == raw_route, "ingress route changed")
    return [identity, digest(raw_route), digest(canonical(endpoint))]


def guard_context(states, inputs_hash):
    import fcntl
    locks = []
    for number, name in ((9, "production-release"), (8, "backup-global")):
        path = Path("/run/lock") / ("sub2api-" + name + ".lock")
        info = path.lstat()
        require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and private(info)
                and os.path.samestat(info, os.fstat(number)), "retention lock drift")
        fcntl.flock(number, fcntl.LOCK_EX | fcntl.LOCK_NB)
        locks.append([info.st_dev, info.st_ino])
    require(digest(read(Path(__file__).with_name("receipts.json"))) == inputs_hash, "receipt inputs drift")
    # Only compare open inode identities. Never read process environments or open files.
    targets = set()
    for point in states.iterdir():
        directory(point)
        for entry in [point, *point.iterdir()]:
            st = entry.lstat()
            targets.add((st.st_dev, st.st_ino))
    for proc in Path("/proc").iterdir():
        if not proc.name.isdigit():
            continue
        try:
            for fd in [proc / "cwd", *(proc / "fd").iterdir()]:
                try:
                    st = fd.stat()
                except (FileNotFoundError, ProcessLookupError):
                    continue
                require((st.st_dev, st.st_ino) not in targets, "recovery point in use")
        except (FileNotFoundError, ProcessLookupError):
            continue
    return locks


def assets():
    return [digest(read(path)) for path in (Path(__file__), Path(__file__).with_name(
        "production-recovery-retention-clean.sh"), slot_asset(), TRUST)]


def claim_assets(manifest):
    require("release_asset_layout" not in manifest or manifest["release_asset_layout"] == "skill-v1")
    prefix = ("deploy/" if "release_asset_layout" not in manifest
              else ".agents/skills/sub2api-production-deploy/scripts/")
    assets = {}
    for source, checksum in manifest["release_asset_sha256"].items():
        if not source.startswith(prefix):
            continue
        relative = source[len(prefix):]
        if relative.startswith("maintenance/release/"):
            name = relative[len("maintenance/release/"):]
        elif relative in ("maintenance/181/mask-backup-units.sh", "maintenance/181/restore-backup-units.sh",
                          "release/backfill-activity-reward-costs.sh"):
            name = relative.rsplit("/", 1)[1]
        else:
            continue
        require(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", name)
                and SHA.fullmatch(checksum) and name not in assets)
        assets[name] = checksum
    require({"backup.sh", "cleanup-state.sh", "prepare.sh", "consume.sh", "reconcile.sh"} <= assets.keys())
    return assets


def verify_claim(claim, gate, signature, marker, cleaned, manifest, terminal, cached, *, historical_scope=False):
    """The signed package inventory and the original claim must agree in both directions."""
    raw = read(claim / "CLAIM_SHA256SUMS")
    require(raw.endswith(b"\n"))
    entries = {}
    for line in raw[:-1].split(b"\n"):
        match = re.fullmatch(rb"([0-9a-f]{64})  ([A-Za-z0-9_./-]+)", line)
        require(match)
        name = match[2].decode()
        require(name not in entries)
        entries[name] = match[1].decode()
    archive_sha = document(gate)["evidence"]["candidate_archive_sha256"]
    require(SHA.fullmatch(archive_sha))
    expected = {"gate.json": digest(gate), "gate.sig": digest(signature), "candidate.tar.gz": archive_sha}
    if "profile_contract_sha256" in manifest:
        require(digest(read(claim / "profile-contract.json")) == manifest["profile_contract_sha256"])
        expected["profile-contract.json"] = manifest["profile_contract_sha256"]
    else:
        require(not exists(claim / "profile-contract.json"))
    assets = claim_assets(manifest)
    if historical_scope:
        require(manifest["release_id"] == HISTORICAL_RESTORE_ID and terminal == "recovered")
        require(assets["restore.sh"] == HISTORICAL_RESTORE_HASHES[0]
                and assets["context.sh"] == HISTORICAL_RESTORE_CONTEXT)
        require(not exists(claim / "candidate.tar.gz"))
        require(file_set(claim).keys() == HISTORICAL_RESTORE_AUTHORITY.keys() - {".prepared"} | {"assets"})
        for name, checksum in HISTORICAL_RESTORE_AUTHORITY.items():
            path = claim.parent / name if name == ".prepared" else claim / name
            require(digest(read(path)) == checksum, "historical release evidence differs")
        # This substitution is confined to the non-eligible recorded claim.
        assets["restore.sh"] = HISTORICAL_RESTORE_HASHES[1]
    expected.update({"assets/" + name: checksum for name, checksum in assets.items()})
    require(entries == expected and list(entries) == sorted(expected), "incomplete release claim")
    directory(claim / "assets")
    identities = file_set(claim / "assets")
    require(identities.keys() == assets.keys())
    if cached is None:
        for name, checksum in assets.items():
            require(digest(read(claim / "assets" / name)) == checksum)
    else:
        require(identities == cached["asset_files"])
    archive = claim / "candidate.tar.gz"
    retired = claim / "candidate-archive-retired.json"
    if exists(archive):
        require(not exists(retired))
        if cached is None:
            require(read(archive, stream=True) == archive_sha)
    elif terminal == "recovered":
        # production-space-clean.sh writes this receipt only for recovered owners.
        value = {"schema": 1, "release_id": manifest["release_id"], "candidate_archive_sha256": archive_sha,
                 "gate_sha256": digest(gate), "gate_signature_sha256": digest(signature),
                 "claim_sha256": digest(raw), "recovery_marker_sha256": digest(marker),
                 "plaintext_cleaned_sha256": digest(cleaned)}
        require(read(retired) == canonical(value) + b"\n"
                and (os.name == "nt" or stat.S_IMODE(retired.lstat().st_mode) == 0o400))
    else:
        require(not exists(retired))
    return digest(raw), identities, assets["consume.sh"]


def duplicate_retirement_records(releases, automated, pending=None):
    records = {}
    for parent in releases.iterdir():
        rid = parent.name
        if not RID.fullmatch(rid):
            continue
        intent = parent / DUPLICATE_INTENT
        done = intent.with_suffix(".done")
        if not exists(intent) and not exists(done):
            continue
        require(exists(intent) and exists(done) == (rid != pending),
                       "unfinished legacy duplicate retirement")
        entry, identity = receipt_identity(intent)
        match = LEGACY_COPY.fullmatch(entry["filename"])
        require(set(entry) == set(DUPLICATE_ROW_FIELDS) | {"policy", "plan_sha256", "cutoff_epoch"}
                       and entry["policy"] == DUPLICATE_POLICY and entry["release_id"] == rid
                       and match and match[1] == rid and SHA.fullmatch(entry["checksum"])
                       and SHA.fullmatch(entry["plan_sha256"]) and type(entry["cutoff_epoch"]) is int
                       and entry["cutoff_epoch"] > 0,
                       "invalid legacy duplicate retirement")
        records[rid] = [identity]
        if rid != pending:
            directory(automated)
            require(not exists(automated / entry["filename"]), "retired legacy copy reappeared")
            expected = {"plan_sha256": entry["plan_sha256"], "release_id": rid, "intent_sha256": identity[0]}
            records[rid].append(receipt_identity(done, expected)[1])
    return records


def finished_checkpoints(recovery, rid, authority):
    """Keep a finished restore and its references, with a bound terminal cutoff."""
    proof = recovery.proofs[rid]
    finish = proof["duplicate_finish"]
    original = finish["original_sha256"]
    evidence = finish["evidence"]
    required = {"release_claim_reconciled": "true", "plaintext_state_removed": "true",
                "backup_units_restored": "true", "application_health": "pass"}
    require(authority[1] == "recovered" and proof["reason"] == "blocked_reconciliation"
                   and set(finish) == {"schema", "release_id", "status", "original_sha256", "evidence"}
                   and type(finish["schema"]) is int and finish["schema"] == 1
                   and finish["release_id"] == rid and finish["status"] == "recovered"
                   and original["gate/gate.json"] == proof["gate"]
                   and original["gate/production-result.json"] == proof["result"]
                   and all(evidence.get(name) == expected for name, expected in required.items())
                   and set(evidence) == set(required) | {"restored_image_id", "coordinated_restore",
                                                          "recovery_helper_bundle_sha256"}
                   and evidence["coordinated_restore"] in {"verified", "already_restored"}
                   and SHA.fullmatch(evidence["recovery_helper_bundle_sha256"])
                   and proof["pre"] == evidence["restored_image_id"]
                   and not exists(recovery.states / rid),
                   "checkpoint holder recovery unproven")
    release = recovery.releases / rid
    claim = release / ".recovered"
    gate = read(claim / "gate.json")
    sig = read(claim / "gate.sig")
    require(digest(sig) == original["gate/gate.sig"])
    verify_signature(claim)
    manifest, candidate = gate_identity(gate, rid, proof)
    require(read(claim / "gate.json") == gate and read(claim / "gate.sig") == sig
                   and candidate != proof["pre"], "checkpoint holder Gate changed")
    marker = read(claim / "marker")
    cleaned = read(claim / "plaintext-cleaned")
    terminal = fields(marker)
    terminal_at = epoch(terminal["recovered_at"])
    require(terminal["release_id"] == rid and 0 < epoch(fields(cleaned)["cleaned_at"])
                   <= terminal_at <= recovery.cutoff, "checkpoint holder terminal order unproven")
    verify_claim(claim, gate, sig, marker, cleaned, manifest, "recovered", None)
    root = release / "recovery-checkpoints"
    checkpoints = file_set(root)
    names = {"identity", *(f"{phase}.{suffix}" for phase in CHECKPOINT_PHASES
                          for suffix in ("started", "done"))}
    require(set(checkpoints) == names | CHECKPOINT_AUX.keys(), "recovery checkpoint inventory differs")
    if os.name != "nt":
        require(stat.S_IMODE(root.lstat().st_mode) == 0o700
                       and all(stat.S_IMODE(info[2]) == 0o400 for info in checkpoints.values()),
                       "unsafe recovery checkpoint permission")
    checkpoint_identity = read(root / "identity")
    identity = fields(checkpoint_identity)
    point_sha = identity["recovery_point_sha256"]
    bundle = manifest["recovery_helper_bundle_sha256"]
    require(SHA.fullmatch(point_sha) and SHA.fullmatch(bundle))
    expected = (f"schema=1\nrelease_id={rid}\nrecovery_point_sha256={point_sha}\npre_image_id={proof['pre']}\n"
                f"recovery_helper_bundle_sha256={bundle}\n").encode()
    require(checkpoint_identity == expected, "recovery checkpoint identity differs")
    digests = {"identity": digest(checkpoint_identity)}
    for phase in CHECKPOINT_PHASES:
        content = checkpoint_identity + f"phase={phase}\n".encode()
        for suffix in ("started", "done"):
            name = f"{phase}.{suffix}"
            require(read(root / name) == content, "recovery checkpoint gap or mismatch")
            digests[name] = digest(content)
    for name, pattern in CHECKPOINT_AUX.items():
        content = read(root / name)
        require(pattern.fullmatch(content), "invalid checkpoint fingerprint or count")
        digests[name] = digest(content)
    require(file_set(root) == checkpoints and not exists(recovery.states / rid),
                   "recovery checkpoint inventory changed")
    return {"pre": proof["pre"], "terminal_at": terminal_at, "digests": digests}


class Inventory:
    def __init__(self, base, proofs, cutoff, endpoint=None):
        self.endpoint = endpoint
        self.base = base
        self.states = base / "backups" / "release-state"
        self.releases = base / "releases"
        self.proofs = proofs
        self.cutoff = cutoff

    def inputs_digest(self):
        return digest(canonical({"proofs": self.proofs, "endpoint": self.endpoint}))

    def references(self):
        for root in (self.base, self.base / "backups", self.states, self.releases):
            directory(root)
        require(not exists(self.releases / ".active-release"), "active release claim")
        slot = read(self.base / "active-app")
        data = fields(slot)
        active = data["release_id"]
        require(set(data) == {"container", "port", "image_id", "release_id", "instance_id"}
                and RID.fullmatch(active) and IMAGE.fullmatch(data["image_id"])
                and data["port"] in {"18080", "18081"}, "active slot identity incomplete")
        mode = "downtime" if data["container"] == "sub2api" else "blue-green"
        if mode == "downtime":
            require(data["instance_id"] == active + "-active", "active instance mismatch")
        else:
            require(data["container"] == "sub2api-candidate-" + active and
                    data["instance_id"] == active + "-candidate", "candidate instance mismatch")
        consumed, holds, authority = {}, {}, {}
        for parent in self.releases.iterdir():
            rid = parent.name
            if not RID.fullmatch(rid):
                require(rid not in {".reconciliation", ".rollback", ".rollback-pending", ".active-release"},
                        "unresolved global release state")
                continue
            identity = directory(parent)
            require(not any(p.name.startswith(".recovery-retirement-stage-") for p in parent.iterdir()),
                    "unresolved receipt publication")
            for kind in HOLDS:
                if exists(parent / kind):
                    holds.setdefault(rid, {})[kind] = snapshot((parent / kind).lstat())
            kinds = [name for name in ("consumed", "recovered") if exists(parent / ("." + name))]
            if not kinds and not exists(parent / ".prepared"):
                continue
            require(len(kinds) == 1, "unresolved prepared release")
            kind = kinds[0]
            claim = parent / ("." + kind)
            authority[rid] = [identity, kind, directory(claim), snapshot((parent / ".prepared").lstat()),
                              file_set(claim)]
            marker = read(claim / "marker")
            values = fields(marker)
            require(values["release_id"] == rid)
            require(kind + "_at" in values, "unknown terminal order")
            stamp = epoch(values[kind + "_at"])
            require(0 < stamp <= self.cutoff, "terminal outside cutoff")
            authority[rid].append(digest(marker))
            if exists(claim / "assets"):
                authority[rid].append(file_set(claim / "assets"))
            if kind == "consumed":
                image = values["candidate_image_id"]
                require(IMAGE.fullmatch(image))
                if rid == active:
                    require(image == data["image_id"], "consumption image differs from active slot")
                consumed[rid] = [stamp, image]
            for name in ("rollback-input", "restart-input", "recovery-checkpoints"):
                path = parent / name
                if exists(path):
                    authority[rid].append([name, directory(path), file_set(path)])
                    if name == "restart-input" and exists(path / "active"):
                        holds.setdefault(rid, {})["restart"] = file_set(path / "active")
        require(active in consumed and consumed[active][0] == max(x[0] for x in consumed.values()),
                "active release differs from consumption history")
        return {"active": active, "mode": mode, "runtime": active_runtime(data, self.endpoint), "slot": digest(slot),
                "consumed": consumed, "holds": holds, "authority": authority,
                "locks": guard_context(self.states, self.inputs_digest()),
                "roots": [directory(self.states), directory(self.releases)]}

    def point(self, rid, *, intent=None, cached=None, allow_isolation=False):
        path = self.states / rid
        parent = self.releases / rid
        proof = self.proofs.get(rid, {})
        record = {"valid": False, "proof": digest(canonical(proof)), "terminal_at": None}
        try:
            record["dir"] = directory(path)
            record["files"] = file_set(path)
            require(RID.fullmatch(rid))
            record["parent"] = directory(parent)
            terminal, = [kind for kind in ("consumed", "recovered") if exists(parent / ("." + kind))]
            claim = parent / ("." + terminal)
            record["claim"] = directory(claim)
            record["terminal"] = terminal
            raw = read(claim / "marker")
            marker = fields(raw)
            require(marker["release_id"] == rid)
            record["marker"] = digest(raw)
            record["terminal_at"] = epoch(marker[terminal + "_at"])
            require(0 < record["terminal_at"] <= self.cutoff)
            receipt = parent / RECEIPT
            require(not exists(receipt.with_suffix(".done")) and not exists(parent / ".reconciliation"))
            if intent is None:
                require(not exists(receipt))
            else:
                receipt_identity(receipt, intent)
            reason = proof["reason"]
            require(terminal == proof["terminal"] or
                    (reason == "blocked_reconciliation" and proof["terminal"] is None))
            require(fields(read(claim / "release_id")) == {"release_id": rid})
            prepared = read(parent / ".prepared")
            cleaned = read(claim / "plaintext-cleaned")
            cleaned_fields = fields(cleaned)
            require(set(cleaned_fields) == {"cleaned_at"})
            cleaned_at = epoch(cleaned_fields["cleaned_at"])
            require(0 < cleaned_at <= self.cutoff)
            gate, signature = read(claim / "gate.json"), read(claim / "gate.sig")
            require(signature)
            verify_signature(claim)
            require(read(claim / "gate.json") == gate and read(claim / "gate.sig") == signature)
            manifest, candidate = gate_identity(gate, rid, proof)
            rollback = parent / "rollback-input"
            if exists(rollback):
                # A completed blue-green restart binding depends on these files.
                # Keep it and its point, but it need not block use of a verified replacement.
                record["rollback"] = file_set(rollback)
                require("online_migration" in manifest and set(record["rollback"]) == {"gate.json", "gate.sig", "gate.pub"})
                require(read(rollback / "gate.json") == gate and read(rollback / "gate.sig") == signature
                        and read(rollback / "gate.pub") == read(TRUST))
            historical_scope = allow_isolation and rid == HISTORICAL_RESTORE_ID
            if historical_scope:
                require(reason == "blocked_reconciliation" and proof["stage"] == "blocked_reconciliation")
                require(manifest["schema"] == 1 and not proof["billing"])
            record["claim_digest"], record["asset_files"], consume_sha = verify_claim(
                claim, gate, signature, raw, cleaned, manifest, terminal, cached,
                historical_scope=historical_scope)
            if terminal == "recovered" or consume_sha == CLEAN_BEFORE_CONSUME:
                require(cleaned_at <= record["terminal_at"], "terminal preceded required plaintext removal")
            require(fields(prepared) == {"release_id": rid, "candidate_image_id": candidate})
            if terminal == "consumed":
                require(marker["candidate_image_id"] == candidate)
            record["authority"] = list(map(digest, (prepared, cleaned, gate, signature)))
            names = set(record["files"])
            missing_sidecar = None
            if names not in (LEGACY, CURRENT):
                missing = CURRENT - names
                require(allow_isolation and names < CURRENT and len(missing) == 1 and missing <= CHECKSUM_SIDECARS
                        and reason is None and terminal == "consumed"
                        and proof.get("closed_at") is not None
                        and manifest["schema"] == 2 and manifest.get("deployment_mode") == "downtime"
                        and "online_migration" not in manifest and manifest.get("launch_mode") == "worker"
                        and manifest.get("billing_database_baseline_sha256") is None
                        and not exists(rollback)
                        and proof["backup"].get("backup_capture") == "online")
                missing_sidecar, = missing
            require(all(v[0] == record["dir"][0] for v in record["files"].values()))
            files = {name: read(path / name) for name in names - {AGE}}
            # A stable dev/inode/size/mode/ctime/mtime snapshot allows the same locked
            # apply to reuse the streamed checksum, never a checksum from a prior dry run.
            if cached is not None:
                require(cached["files"] == record["files"] and cached["dir"] == record["dir"])
            checksum = cached["checksum"] if cached else read(path / AGE, stream=True)
            size = record["files"][AGE][6]
            require(size > 0)
            if missing_sidecar != AGE + ".sha256":
                require(files[AGE + ".sha256"] == f"{checksum}  {AGE}\n".encode())
            pre = files["pre-image-id"].decode("ascii").removesuffix("\n")
            require(IMAGE.fullmatch(pre) and proof["pre"] in (None, pre))
            require(manifest.get("billing_database_baseline_sha256") == (proof["billing"] or {}).get("digest"))
            if reason in {"missing_backup_receipt", "conflicting_closure"}:
                # No backup time or verified promotion is inferred from a receipt-less point.
                require(names == LEGACY and legacy_format(manifest) and terminal == "recovered")
                require(manifest["created_at"] <= cleaned_at <= record["terminal_at"])
                captured, completed = None, None
            else:
                captured, completed = validate_backup(rid, proof, manifest, files, size, checksum,
                                                      record["terminal_at"], missing_sidecar=missing_sidecar)
                require(captured <= cleaned_at)
            isolation = {}
            if historical_scope:
                require(names == LEGACY and (checksum, size) == HISTORICAL_RESTORE_BACKUP)
                isolation = {"isolation_end": record["terminal_at"], "historical_restore": True}
                reason = "historical_restore_asset_exception"
            if missing_sidecar is not None:
                # Keep the entire cohort that may have been prepared while this point was in use.
                # This exception supplies a scope bound, never a verified replacement or candidate.
                require(completed <= proof["closed_at"] <= self.cutoff)
                parent_files = file_set(parent)
                require(parent_files.keys() <= ISOLATION_RELEASE_DIRS | ISOLATION_RELEASE_FILES | set(HOLDS))
                for name, identity in parent_files.items():
                    if name in ISOLATION_RELEASE_DIRS:
                        require(directory(parent / name)[0] == record["dir"][0])
                    elif name in ISOLATION_RELEASE_FILES:
                        require(identity[0] == record["dir"][0])
                        read(parent / name)
                isolation = {"isolation_end": max(cleaned_at, record["terminal_at"], proof["closed_at"]),
                             "missing_sidecar": missing_sidecar, "isolation_release_files": parent_files}
                reason = "missing_checksum_sidecar"
            require(file_set(path) == record["files"])
            record.update(valid=reason is None, reason=reason, captured=captured, completed=completed, size=size,
                          verified_at=proof["verified_at"], commit=manifest["commit_sha"], pre=pre,
                          mode=manifest.get("deployment_mode"), checksum=checksum, candidate=candidate,
                          metadata={key: digest(value) for key, value in files.items()})
            if allow_isolation:
                record.update(created_at=manifest["created_at"], **isolation)
        except INCOMPLETE:
            # An invalid older point never counts as a replacement or a retirement candidate.
            pass
        return record

    def manual_rollback(self, refs):
        path = self.states / MANUAL_ROLLBACK_NAME
        identity = directory(path)
        files = file_set(path)
        require(files.keys() == MANUAL_ROLLBACK_FILES.keys() and not os.path.ismount(path))
        require(not (MANUAL_ROLLBACK_OWNERS.keys() & refs["holds"].keys()))
        owners = {}
        for rid, hashes in MANUAL_ROLLBACK_OWNERS.items():
            proof = self.proofs[rid]
            require(proof["terminal"] == "consumed" and proof["reason"] is None and not proof["billing"])
            base = self.releases / rid
            claim = base / ".consumed"
            gate, sig, marker = (read(claim / name) for name in ("gate.json", "gate.sig", "marker"))
            require(tuple(digest(raw) for raw in (gate, sig, marker)) == hashes)
            verify_signature(claim)
            require(gate == read(claim / "gate.json") and sig == read(claim / "gate.sig"))
            manifest, image = gate_identity(gate, rid, proof)
            require(manifest["deployment_mode"] == "downtime" and "online_migration" not in manifest)
            require(fields(read(base / ".prepared")) == {"release_id": rid, "candidate_image_id": image})
            cleaned = read(claim / "plaintext-cleaned")
            require(set(fields(cleaned)) == {"cleaned_at"})
            verify_claim(claim, gate, sig, marker, cleaned, manifest, "consumed", None)
            consumed_at, consumed_image = refs["consumed"][rid]
            require(consumed_image == image and 0 < manifest["created_at"] < consumed_at <= self.cutoff)
            require(0 < epoch(fields(cleaned)["cleaned_at"]) <= self.cutoff)
            owners[rid] = [manifest["created_at"], consumed_at, image, proof["pre"], proof["backup"]["artifact_sha256"]]

        target, current, successor = owners.values()
        for name, (checksum, size) in MANUAL_ROLLBACK_FILES.items():
            item = path / name
            info = files[name]
            require(info[0] == identity[0] and info[6] == size and not os.path.ismount(item))
            require(current[1] * 10**9 < info[7] < successor[0] * 10**9)
            require(read(item, stream=True) == checksum, "manual rollback archive differs")
        slot = fields(read(path / "active-app.current"))
        current_id = tuple(owners)[1]
        require(slot == {"release_id": current_id, "image_id": current[2], "container": "sub2api",
                         "instance_id": current_id + "-active", "port": slot["port"]}
                and slot["port"] in {"18080", "18081"})
        require(read(path / "current-image-id") == (current[2] + "\n").encode()
                and read(path / "target-image-id") == (target[2] + "\n").encode())
        require(target[1] < current[0] and current[1] < successor[0]
                and current[3] == successor[3] == target[2])
        require(refs["active"] not in owners and directory(path) == identity and file_set(path) == files)
        return {"dir": identity, "files": files, "owners": owners, "isolation_end": successor[1]}

    def closed_checkpoint_holds(self, refs):
        closed = {}
        for rid, flags in refs["holds"].items():
            if set(flags) == {"recovery-checkpoints"}:
                try:
                    checkpoint = finished_checkpoints(self, rid, refs["authority"][rid])
                    checksum = self.proofs[rid]["backup"]["artifact_sha256"]
                    require(SHA.fullmatch(checksum), "checkpoint backup identity unproven")
                    closed[rid] = {**checkpoint, "backup_checksum": checksum}
                except INCOMPLETE:
                    pass
        return closed

    def plan(self):
        refs = self.references()
        closed = self.closed_checkpoint_holds(refs)
        points = {p.name: self.point(p.name, allow_isolation=True) for p in self.states.iterdir()}
        archives = {}
        if MANUAL_ROLLBACK_NAME in points:
            try:
                archive = self.manual_rollback(refs)
            except INCOMPLETE:
                pass
            else:
                archives[MANUAL_ROLLBACK_NAME] = archive
                del points[MANUAL_ROLLBACK_NAME]
        prior = retirement_records(self.releases)
        duplicate_prior = duplicate_retirement_records(self.releases, self.base / "backups" / "automated")
        require(not prior.keys() & points.keys() and prior.keys() <= refs["authority"].keys(),
                "retired release identity drift")
        valid = {k: v for k, v in points.items() if v["valid"]}
        active = refs["active"]
        live = points.get(active, {})
        isolated = {k: p for k, p in points.items() if "isolation_end" in p}
        protected = set(refs["holds"]) | {active}
        consumed = refs["consumed"]
        previous = {k: v[0] for k, v in consumed.items() if k != active}
        if previous:
            protected.update(k for k, t in previous.items() if t == max(previous.values()))
            earlier = [t for t in previous.values() if t < consumed[active][0]]
            if earlier:
                protected.update(k for k, t in previous.items() if t == max(earlier))
        limit = "none"
        if (live.get("mode") != refs["mode"] or live.get("terminal") != "consumed"
                or not (live.get("valid") or (live.get("reason") == "blocked_reconciliation"
                        and self.proofs[active]["stage"] == "downtime_exposure_requires_reconciliation"
                        and refs["mode"] == "downtime"))):
            limit = "active_unproven"
        elif any("checksum" not in p for p in points.values()):
            limit = "scope_unproven"
        elif isolated.keys() & refs["holds"].keys() or any(
                set(flags) & {".reconciliation", ".rollback-pending", "recovery-checkpoints", "restart"}
                for name, flags in refs["holds"].items() if name not in closed):
            limit = "reference_unproven"

        isolation_end = max([0, *(p["isolation_end"] for p in isolated.values()),
                             *(p["isolation_end"] for p in archives.values()),
                             *(p["terminal_at"] for p in closed.values())])
        historical_witness = None
        if HISTORICAL_RESTORE_ID in isolated:
            incident = isolated[HISTORICAL_RESTORE_ID]
            witness = points.get(HISTORICAL_RESTORE_WITNESS, {})
            if not (witness.get("valid") and witness.get("terminal") == "consumed"
                    and witness["created_at"] > incident["terminal_at"] and witness["pre"] == incident["pre"]
                    and witness["authority"][2] == HISTORICAL_RESTORE_WITNESS_GATE
                    and HISTORICAL_RESTORE_WITNESS not in refs["holds"]):
                limit = "reference_unproven"
            else:
                isolation_end = max(isolation_end, witness["terminal_at"])
                protected.add(HISTORICAL_RESTORE_WITNESS)
                historical_witness = witness
        if isolated or archives or closed:
            checksums = {p["checksum"] for p in isolated.values()}
            images = {p["candidate"] for p in isolated.values()} | {p["pre"] for p in isolated.values()}
            if historical_witness:
                checksums.add(historical_witness["checksum"])
                images.update((historical_witness["pre"], historical_witness["candidate"]))
            images.update(p["pre"] for p in closed.values())
            checksums.update(p["backup_checksum"] for p in closed.values())
            for archive in archives.values():
                protected.update(archive["owners"])
                protected.update(MANUAL_ROLLBACK_REFERENCES)
                checksums.update(owner[4] for owner in archive["owners"].values())
                images.update(owner[2] for owner in archive["owners"].values())
                images.update(owner[3] for owner in archive["owners"].values())
            protected.update(k for k, p in valid.items() if p["created_at"] <= isolation_end
                             or p["checksum"] in checksums or {p["pre"], p["candidate"]} & images)

        # Pin image owners independently of marker order. A signed billing baseline
        # survives later releases even after its consumer stops being the active slot.
        anchors = {active} | set(refs["holds"]) | set(isolated)
        anchors.update(k for k, p in points.items() if p.get("reason") == "blocked_reconciliation")
        for rid in anchors:
            point = closed.get(rid) or points.get(rid, {})
            image = point.get("pre")
            if not image:
                if limit == "none":
                    limit = "reference_unproven"
                continue
            owners = {k for k, (_, candidate) in consumed.items() if candidate == image and k != rid}
            protected.update(k for k, info in points.items() if info.get("candidate") == image)
            earlier = [k for k, (t, _) in consumed.items() if t < point["terminal_at"] and k != rid]
            if earlier and (not owners or not owners.intersection(earlier)):
                limit = "reference_unproven"
            protected.update(owners)
        for rid, proof in self.proofs.items():
            billing = proof.get("billing")
            if not billing:
                continue
            sources = {k for k, p in points.items() if p.get("checksum") == billing["sha"]
                       and p["size"] == billing["size"] and p["commit"] == billing["commit"]
                       and k.split("-")[0] == billing["profile"] and p["candidate"] == proof["pre"]}
            if not sources or sources & isolated.keys() or rid not in points or "checksum" not in points[rid]:
                limit = "reference_unproven"
            protected.update(sources)
            protected.add(rid)

        reviewed = {}
        for rid, point in points.items():
            proof = self.proofs.get(rid, {})
            if proof.get("review_conflicts"):
                limit = "restore_conflict"
            for key, envelope in proof.get("reviews", {}).items():
                if not point.get("completed"):
                    if limit == "none":
                        limit = "restore_conflict"
                    continue
                checked = replacement_review(rid, {**proof, "review": envelope}, point, self.cutoff)
                if not checked or checked != key:
                    limit = "restore_conflict"
                else:
                    reviewed.setdefault(rid, []).append(key)

        keeper = None
        if limit == "none":
            if not valid:
                limit = "no_replacement"
            else:
                newest = max(valid, key=lambda k: valid[k]["completed"])
                top = valid[newest]
                if top["created_at"] <= isolation_end:
                    limit = "order_unproven"
                # Only a fully scoped, closed self-contained exception may be
                # later than the keeper. It never contributes to the valid count.
                for key, point in points.items():
                    if key == newest or point["terminal_at"] < top["captured"]:
                        continue
                    if (point.get("reason") != "blocked_reconciliation" or
                            point["captured"] <= top["terminal_at"] or point["terminal"] != "consumed"):
                        limit = "order_unproven"
                if limit == "none":
                    keeper = newest
        if keeper:
            protected.add(keeper)
            # Preserve the last independently restored copy when the new point
            # has integrity evidence only. Never infer restoration from a Gate.
            if keeper not in reviewed:
                restored = valid.keys() & reviewed.keys()
                if restored:
                    latest_restored = max(restored, key=lambda k: valid[k]["completed"])
                    protected.update(k for k in restored if
                                     valid[k]["terminal_at"] >= valid[latest_restored]["captured"])
        else:
            protected.update(valid)
        candidates = sorted(valid.keys() - protected)
        return {"policy": POLICY, "prior": prior, "duplicate_prior": duplicate_prior,
                "inputs": self.inputs_digest(), "cutoff_epoch": self.cutoff, "closed_checkpoint_holds": closed,
                "isolated_archives": archives,
                "assets": assets(), "points": points, "references": refs, "reviewed": reviewed, "limit": limit,
                "keeper": keeper, "protected": sorted(points.keys() - set(candidates)),
                "candidates": candidates, "valid_count": len(valid)}

    def check(self, plan, rid, remaining, completed, intent=None, published=None):
        require(assets() == plan["assets"] and self.inputs_digest() == plan["inputs"],
                "evidence or asset drift")
        require({p.name for p in self.states.iterdir()} == remaining, "inventory drift")
        for name, old in plan["points"].items():
            receipt = self.releases / name / RECEIPT
            done = receipt.with_suffix(".done")
            if name in completed:
                continue
            require(not exists(done) and exists(receipt) == (name == rid and intent is not None))
            path = self.states / name
            require(directory(path) == old["dir"] and file_set(path) == old["files"], "point metadata drift")
        for name in (plan["keeper"], rid):
            expected = plan["points"][name]
            require(expected["valid"] and self.point(name, intent=intent if name == rid else None,
                                                     cached=expected, allow_isolation=True) == expected,
                    "recovery point drift")
        for name, old in plan["points"].items():
            if "isolation_end" in old:
                require(self.point(name, cached=old, allow_isolation=True) == old, "isolated recovery point drift")
        if HISTORICAL_RESTORE_ID in plan["points"] and plan["points"][HISTORICAL_RESTORE_ID].get("historical_restore"):
            old = plan["points"][HISTORICAL_RESTORE_WITNESS]
            require(self.point(HISTORICAL_RESTORE_WITNESS, cached=old, allow_isolation=True) == old,
                    "historical witness drift")
        for name in plan["reviewed"]:
            if name not in remaining or name not in plan["protected"]:
                continue
            proof = self.proofs[name]
            for key in plan["reviewed"][name]:
                require(replacement_review(name, {**proof, "review": proof["reviews"][key]},
                                           plan["points"][name], self.cutoff) == key, "restore proof drift")
        # Last operation before unlink. Includes all consumed AND recovered markers,
        # signed claim file identities, runtime, holds, open inodes and inherited locks.
        refs = self.references()
        require(refs == plan["references"] and self.closed_checkpoint_holds(refs) == plan["closed_checkpoint_holds"],
                "release reference drift")
        require(duplicate_retirement_records(self.releases, self.base / "backups" / "automated")
                == plan["duplicate_prior"], "duplicate retirement receipt drift")
        for archive in plan["isolated_archives"].values():
            require(canonical(self.manual_rollback(plan["references"])) == canonical(archive),
                    "manual rollback archive drift")
        current = {rid: [published]} if intent else {}
        require(retirement_records(self.releases, rid if intent else None) ==
                {**plan["prior"], **completed, **current}, "retirement receipt drift")

    def apply(self, plan, expected):
        require(plan_output(plan, "dry-run")["plan_sha256"] == expected and self.plan() == plan, "retention plan changed")
        remaining = set(plan["points"]) | set(plan["isolated_archives"])
        completed = {}
        for rid in plan["candidates"]:
            require(plan["keeper"] and rid != plan["keeper"] and rid not in plan["protected"])
            self.check(plan, rid, remaining, completed)
            old = plan["points"][rid]
            path = self.states / rid
            receipt = self.releases / rid / RECEIPT
            intent = {"policy": POLICY, "phase": "intent", "release_id": rid,
                      "plan_sha256": expected, "cutoff_epoch": self.cutoff, "point": old,
                      "keeper": plan["keeper"], "keeper_sha256": plan["points"][plan["keeper"]]["checksum"],
                      "verified_reviews": plan["reviewed"]}
            published = publish(receipt, intent)
            self.check(plan, rid, remaining, completed, intent, published)
            for name in (AGE, AGE + ".sha256", RESULT, RESULT + ".sha256", "pre-image-id"):
                if name in old["files"]:
                    require(directory(path) == old["dir"] and snapshot((path / name).lstat()) == old["files"][name])
                    (path / name).unlink()
            path.rmdir()
            sync_dir(self.states)
            done = {"plan_sha256": expected, "release_id": rid, "intent_sha256": published[0]}
            completed[rid] = [published, publish(receipt.with_suffix(".done"), done)]
            require(retirement_records(self.releases) == {**plan["prior"], **completed}, "completion receipt drift")
            remaining.remove(rid)
        require({p.name for p in self.states.iterdir()} == remaining, "unexpected inventory after retirement")
        if completed:
            require(self.point(plan["keeper"], allow_isolation=True) == plan["points"][plan["keeper"]],
                    "replacement changed")
            require(retirement_records(self.releases) == {**plan["prior"], **completed}, "final receipt drift")
            require(self.references() == plan["references"], "final release reference drift")


def write_plan(work, plan):
    publish(work / "inventory.json", plan)
    with (work / "valid-records").open("x", encoding="ascii") as valid, \
            (work / "protected-records").open("x", encoding="ascii") as protected:
        for rid, point in plan["points"].items():
            if point["valid"]:
                valid.write(f"{rid}\t{point['terminal']}\t{point['completed']}\t{point['size']}\t1\n")
                if rid in plan["protected"]:
                    protected.write(rid + "\n")


PLAN_FIELDS = {
    "cutoff_epoch", "inventory_sha256", "valid_count", "protected_count", "candidate_count", "candidate_bytes",
    "candidate_ids", "latest_id", "retention_limit", "restore_status", "plan_restore_ids", "exception_ids",
    "unknown_count", "unknown_ids", "unlisted_unknown_count", "isolated_archive", "closed_checkpoint_ids",
}


def plan_binding(values):
    return digest(canonical({"policy": POLICY, **{key: values[key] for key in PLAN_FIELDS}}))


def plan_output(plan, phase):
    ids, latest, reviewed = plan["candidates"], plan["keeper"], set(plan["reviewed"])
    exceptions = [rid for rid in plan["protected"] if rid != latest and RID.fullmatch(rid)]
    unknown = {rid for rid, v in plan["points"].items() if not v["valid"]}
    listed = sorted(rid for rid in unknown if RID.fullmatch(rid))
    result = {
        "inventory_sha256": digest(canonical(plan)), "cutoff_epoch": str(plan["cutoff_epoch"]),
        "valid_count": str(plan["valid_count"]), "protected_count": str(len(plan["protected"])),
        "candidate_count": str(len(ids)), "candidate_bytes": str(sum(plan["points"][k]["size"] for k in ids)),
        "candidate_ids": ",".join(ids), "latest_id": latest or "", "retention_limit": plan["limit"],
        "restore_status": ("same_package_verified" if latest in reviewed else
                           "integrity_only" if latest else "no_replacement"),
        "plan_restore_ids": ",".join(sorted(reviewed)), "exception_ids": ",".join(exceptions),
        "unknown_count": str(len(unknown)), "unknown_ids": ",".join(listed),
        "unlisted_unknown_count": str(len(unknown) - len(listed)),
        "isolated_archive": ",".join(sorted(plan["isolated_archives"])),
        "closed_checkpoint_ids": ",".join(sorted(plan["closed_checkpoint_holds"])),
    }
    result["plan_sha256"] = plan_binding(result)
    result["restore_ids"] = ",".join(sorted(reviewed - set(ids) if phase == "apply" else reviewed))
    return result


def run():
    phase, work_path, cutoff, expected, inputs_hash = sys.argv[1:]
    work = Path(work_path)
    directory(work)
    # Both locks are inherited from the versioned shell, including on re-inventory.
    import fcntl
    for number, name in ((9, "production-release"), (8, "backup-global")):
        require(os.path.samefile(f"/proc/self/fd/{number}", f"/run/lock/sub2api-{name}.lock"))
        fcntl.flock(number, fcntl.LOCK_EX | fcntl.LOCK_NB)
    evidence = read(Path(__file__).with_name("receipts.json"))
    require(digest(evidence) == inputs_hash)
    require(0 < int(cutoff) <= int(time.time()))
    inputs = document(evidence)
    inventory = Inventory(Path("/opt/sub2api"), inputs["proofs"], int(cutoff), inputs["endpoint"])
    if phase == "plan":
        plan = inventory.plan()
        require(plan["inputs"] == inputs_hash)
        write_plan(work, plan)
        return
    require(phase in ("dry-run", "apply"))
    plan = document(read(work / "inventory.json"))
    output = plan_output(plan, phase)
    checksum = output["plan_sha256"]
    require(plan["inputs"] == inputs_hash and plan["cutoff_epoch"] == inventory.cutoff)
    ids = plan["candidates"]
    expected_lines = [
        f"{rid}\t{p['terminal']}\t{p['completed']}\t{p['size']}\t1"
        for rid in ids for p in [plan["points"][rid]]
    ]
    require(sorted(read(work / "candidates").decode().splitlines()) == expected_lines)
    if phase == "apply":
        require(checksum == expected, "retention plan changed")
        inventory.apply(plan, expected)
    else:
        require(expected == "-")
    for key, value in output.items():
        if key != "cutoff_epoch":  # the parent shell emits this once
            print(f"{key}={value}")


if __name__ == "__main__":
    run()
