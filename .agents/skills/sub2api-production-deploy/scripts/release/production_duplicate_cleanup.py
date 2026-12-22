"""Registered maintenance entry for old production publication duplicates."""

from __future__ import annotations

import re
import shlex

from .manifest import sha256_file
from .paths import MAINTENANCE_ROOT, RELEASE_PACKAGE_ROOT, RUN_ROOT
from .production_recovery_points import RID, SHA, canonical, digest, document
from .production_recovery_retention import _proofs, _read_local
from .ssh import SSHRunner
from .state import RunLock


GUEST = RELEASE_PACKAGE_ROOT / "production_duplicate_backups.py"
ASSETS = (GUEST, RELEASE_PACKAGE_ROOT / "production_recovery_points.py",
          RELEASE_PACKAGE_ROOT / "production-capture-clean.py", MAINTENANCE_ROOT / "slot-identity.sh")
UINT_FIELDS = {"cutoff_epoch", "candidate_count", "candidate_bytes", "deleted_count", "deleted_bytes",
               "root_free_before_bytes", "root_free_after_bytes"}
FIELDS = UINT_FIELDS | {"cleanup_mode", "cleanup_status", "plan_sha256", "candidate_ids", "root_free_delta_bytes"}


def _validate(values, mode, expected, cutoff_epoch):
    status = "ready" if mode == "dry-run" else "completed"
    if (set(values) != FIELDS or values["cleanup_mode"] != mode or values["cleanup_status"] != status
            or not SHA.fullmatch(values["plan_sha256"])
            or (expected is not None and values["plan_sha256"] != expected)
            or any(not re.fullmatch(r"0|[1-9][0-9]{0,17}", values[key]) for key in UINT_FIELDS)
            or not re.fullmatch(r"0|-?[1-9][0-9]{0,17}", values["root_free_delta_bytes"])):
        raise RuntimeError("invalid production duplicate cleanup receipt")
    numbers = {key: int(values[key]) for key in UINT_FIELDS}
    ids = values["candidate_ids"].split(",") if values["candidate_ids"] else []
    counts = (numbers["candidate_count"], numbers["candidate_bytes"]) if mode == "apply" else (0, 0)
    if (numbers["cutoff_epoch"] <= 0 or (cutoff_epoch is not None and cutoff_epoch != numbers["cutoff_epoch"])
            or len(ids) != numbers["candidate_count"] or ids != sorted(set(ids))
            or any(not RID.fullmatch(rid) for rid in ids)
            or bool(ids) != bool(numbers["candidate_bytes"])
            or (numbers["deleted_count"], numbers["deleted_bytes"]) != counts
            or numbers["root_free_after_bytes"] - numbers["root_free_before_bytes"]
            != int(values["root_free_delta_bytes"])):
        raise RuntimeError("inconsistent production duplicate cleanup receipt")


def _annotate_native_finishes(history, root):
    from .supervisor import _assert_recovery_finish_source, _recovery_finish_originals

    for rid, proof in history.items():
        if proof["reason"] != "blocked_reconciliation":
            continue
        run = root / rid
        receipt = run / "recovery-finish-result.json"
        if not receipt.exists() and not receipt.is_symlink():
            continue
        value = document(_read_local(receipt))
        originals = _recovery_finish_originals(run)
        source = [document(_read_local(run / name)) for name in
                  ("runner.json", "release-state.json", "gate/production-result.json")]
        _assert_recovery_finish_source(rid, *source)
        if value["original_sha256"] != originals:
            raise RuntimeError("original recovery finish evidence changed")
        proof["duplicate_finish"] = value


def cleanup_production_duplicates(mode, plan_sha256=None, cutoff_epoch=None, runner=None):
    if mode == "apply":
        if (not isinstance(plan_sha256, str) or not SHA.fullmatch(plan_sha256)
                or type(cutoff_epoch) is not int or not 0 < cutoff_epoch < 10**12):
            raise ValueError("apply requires the exact dry-run plan and cutoff")
    elif mode != "dry-run" or plan_sha256 is not None or cutoff_epoch is not None:
        raise ValueError("dry-run does not accept a plan or cutoff")
    runner = runner or SSHRunner(require_environment=True)
    with RunLock(RUN_ROOT / ".release.lock"):
        environment = runner.deployment_environment
        environment.assert_current()
        runner.assert_configuration_current()
        endpoint = [environment.public_domain, environment.direct_route["address"]]
        history = document(_proofs(RUN_ROOT))
        _annotate_native_finishes(history, RUN_ROOT)
        evidence = canonical({"endpoint": endpoint, "proofs": history})
        node = "racknerd"
        remote = runner.create_temp_dir(node, "/tmp", "production-duplicate-backups")
        if not re.fullmatch(r"/tmp/production-duplicate-backups\.[A-Za-z0-9]{8,24}", remote):
            raise RuntimeError("unexpected production duplicate cleanup directory")
        try:
            checks = []
            for asset in ASSETS:
                target = f"{remote}/{asset.name}"
                checksum = sha256_file(asset)
                runner.upload_file(node, asset, target, 0o600)
                checks.append(f"{checksum}  {target}\n")
            runner.upload(node, evidence, f"{remote}/receipts.json")
            environment.assert_current()
            runner.assert_configuration_current()
            args = [f"{remote}/{GUEST.name}", mode, plan_sha256 or "-",
                    str(cutoff_epoch) if cutoff_epoch is not None else "-", digest(evidence)]
            run = shlex.join(["python3", "-I", "-S", "-B", *args])
            hashes = shlex.quote("".join(checks))
            command = (
                "set -Eeuo pipefail; umask 077; export LC_ALL=C; "
                f"printf %s {hashes} | sha256sum -c --status -; "
                "for lock in /run/lock/sub2api-production-release.lock /run/lock/sub2api-backup-global.lock; do "
                "[[ -f $lock && ! -L $lock ]]; done; "
                "exec 9</run/lock/sub2api-production-release.lock; flock -n 9; "
                "exec 8</run/lock/sub2api-backup-global.lock; flock -n 8; "
                + run
            )
            values = runner.run(node, command, FIELDS, timeout=1200).values
            _validate(values, mode, plan_sha256, cutoff_epoch)
            return values
        finally:
            runner.run(node, f"rm -rf -- {shlex.quote(remote)} && printf 'cleanup=true\\n'", {"cleanup"})
