"""Retire only proven redundant legacy publication copies on the production host."""

from __future__ import annotations

import os
from pathlib import Path
import re
import runpy
import stat
import subprocess
import sys
import time

if __name__ == "__main__":
    # The caller checks the hashes of this private, immutable upload set.
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import production_recovery_points as points
else:
    from . import production_recovery_points as points


POLICY = points.DUPLICATE_POLICY
INTENT = points.DUPLICATE_INTENT
LEGACY_COPY = points.LEGACY_COPY
DANGEROUS_HOLDS = {".reconciliation", ".rollback", ".rollback-pending", "restart"}
CHECKPOINT_PHASES = points.CHECKPOINT_PHASES
CHECKPOINT_NUMBER = points.CHECKPOINT_NUMBER
CHECKPOINT_AUX = points.CHECKPOINT_AUX
ROW_FIELDS = points.DUPLICATE_ROW_FIELDS
ASSETS = ("production_duplicate_backups.py", "production_recovery_points.py", "production-capture-clean.py",
          "slot-identity.sh")


def _identity(st):
    return points.snapshot(st) + [getattr(st, "st_blocks", (st.st_size + 511) // 512) * 512]


def _copy_identity(path, device):
    info = path.lstat()
    points.require(stat.S_ISREG(info.st_mode) and points.private(info) and info.st_nlink == 1
                   and info.st_dev == device and info.st_size > 0, "unsafe legacy copy")
    return _identity(info)


def _idle():
    service = subprocess.run(["systemctl", "is-active", "sub2api-backup.service"],
                             capture_output=True, timeout=15)
    points.require(service.returncode == 3 and service.stdout.strip() in (b"inactive", b"failed"),
                   "backup service not idle")
    procs = subprocess.run(["ps", "-eo", "args="], capture_output=True, timeout=15, check=True)
    busy = re.compile(rb"(?:docker (?:build|buildx) |buildctl |release\.py (?:deploy|reconcile)|"
                      rb"release\.supervisor|/(?:backup|restore|reconcile|recovery-finish|resume-old|"
                      rb"cleanup-state|freeze|blue-green)\.sh(?:\s|$))")
    points.require(not any(busy.search(line) for line in procs.stdout.splitlines()), "production maintenance in use")


def _free(automated):
    info = os.statvfs(automated)
    return info.f_frsize * info.f_bavail


class DuplicateInventory:
    def __init__(self, inventory, *, idle, verify_use, asset_digests):
        self.recovery = inventory
        self.automated = inventory.base / "backups" / "automated"
        self.idle = idle
        self.verify_use = verify_use
        self.asset_digests = asset_digests

    def _references(self):
        self.idle()
        refs = self.recovery.references()
        points.require(not any(DANGEROUS_HOLDS.intersection(flags) for flags in refs["holds"].values()),
                       "unresolved rollback or reconciliation")
        return refs

    def _closed_holds(self, refs):
        closed = {}
        for rid, flags in refs["holds"].items():
            if "recovery-checkpoints" in flags:
                points.require(set(flags) == {"recovery-checkpoints"}, "unresolved checkpoint hold")
                try:
                    closed[rid] = points.finished_checkpoints(self.recovery, rid, refs["authority"][rid])
                except points.INCOMPLETE as error:
                    raise ValueError("checkpoint holder recovery unproven") from error
        return closed

    def _artifacts(self):
        return {p.name: _identity(p.lstat()) for p in self.automated.iterdir()
                if LEGACY_COPY.fullmatch(p.name)}

    def _protected(self, refs, closed_holds):
        active = refs["active"]
        live = self.recovery.point(active)
        points.require("checksum" in live and live.get("terminal") == "consumed"
                       and live.get("mode") == refs["mode"]
                       and (live["valid"] or (live.get("reason") == "blocked_reconciliation"
                            and self.recovery.proofs[active].get("stage") == "downtime_exposure_requires_reconciliation"
                            and refs["mode"] == "downtime")), "active recovery identity unproven")
        protected = {active, *refs["holds"]}
        current_time = refs["consumed"][active][0]
        earlier = {rid: t for rid, (t, _) in refs["consumed"].items() if t < current_time}
        protected.update(rid for rid, (stamp, image) in refs["consumed"].items()
                         if stamp == current_time or (earlier and stamp == max(earlier.values()))
                         or image == live["pre"])
        points.require(not earlier or any(image == live["pre"] for _, image in refs["consumed"].values()),
                       "active rollback image origin unproven")
        anchors = set(refs["holds"])
        anchors.update(rid for rid, proof in self.recovery.proofs.items()
                       if proof.get("reason") == "blocked_reconciliation")
        for rid in anchors:
            # Retain owners of the rollback image for every unresolved case.
            # Missing sources may explain an old failed proof, but cannot
            # establish which past publication is independent of the hold.
            ref = self.recovery.proofs.get(rid, {})
            pre_image = live["pre"] if rid == active else ref.get("pre")
            if rid in closed_holds:
                points.require(closed_holds[rid]["pre"] == pre_image, "closed checkpoint pre-image changed")
            elif ref.get("reason") != "blocked_reconciliation" or rid in refs["holds"]:
                point = self.recovery.point(rid)
                points.require("checksum" in point and point.get("pre") == pre_image,
                               "held rollback identity unproven")
            if pre_image:
                protected.update(owner for owner, (_, image) in refs["consumed"].items()
                                 if image == pre_image)
        for rid, proof in self.recovery.proofs.items():
            if proof.get("billing"):
                protected.add(rid)
                protected.update(candidate for candidate in refs["authority"]
                                 if candidate.startswith(proof["billing"]["profile"] + "-"))
        # A signed claim with a billing dependency must have its native projection.
        for rid, authority in refs["authority"].items():
            claim = self.recovery.releases / rid / ("." + authority[1])
            gate_file = claim / "gate.json"
            if not points.exists(gate_file):
                continue
            manifest = points.document(points.read(gate_file))["manifest"]
            selection = manifest.get("billing_database_baseline_sha256")
            if selection:
                billing = self.recovery.proofs.get(rid, {}).get("billing")
                points.require(billing and billing["digest"] == selection, "billing dependency unproven")
        return protected | anchors, live

    def _candidate(self, filename, identity, root_id, protected, counts, closed_holds):
        rid = LEGACY_COPY.fullmatch(filename)[1]
        proof = self.recovery.proofs.get(rid, {})
        if rid in protected or counts[rid] != 1 or proof.get("backup", {}).get("artifact") != filename:
            return None
        try:
            path = self.automated / filename
            if identity != _copy_identity(path, root_id[0]):
                return None
            point = self.recovery.point(rid)
            if (not point["valid"] or point.get("terminal") not in {"consumed", "recovered"}
                    or any(point["captured"] <= record["terminal_at"] for record in closed_holds.values())):
                return None
            original = point["files"][points.AGE]
            # Equal length and hash, independent inode, and a copy with at least
            # the same file access for recovery. Both owners are validated by point().
            if (identity[:2] == original[:2] or identity[6] != point["size"]
                    or identity[2:5] != original[2:5]
                    or identity[7] // 1_000_000_000 > self.recovery.cutoff
                    or point["checksum"] != points.read(path, stream=True)
                    or identity != _copy_identity(path, root_id[0])):
                return None
            return dict(zip(ROW_FIELDS, (rid, filename, point["checksum"], identity, identity[-1], point)))
        except points.INCOMPLETE:
            return None

    def plan(self):
        root_id = points.directory(self.automated)
        refs = self._references()
        closed_holds = self._closed_holds(refs)
        protected, live = self._protected(refs, closed_holds)
        prior = points.duplicate_retirement_records(self.recovery.releases, self.automated)
        # An unfinished v4 operation can still be changing the keeper history.
        retired = points.retirement_records(self.recovery.releases)
        points.require(all(not points.exists(self.recovery.states / rid) for rid in retired),
                       "recovery retirement conflicts with the retained store")
        artifacts = self._artifacts()
        counts = {}
        for filename in artifacts:
            rid = LEGACY_COPY.fullmatch(filename)[1]
            counts[rid] = counts.get(rid, 0) + 1
        candidates = []
        for filename, identity in sorted(artifacts.items()):
            item = self._candidate(filename, identity, root_id, protected | prior.keys(), counts, closed_holds)
            if item:
                candidates.append(item)
        plan = {"policy": POLICY, "root": root_id, "cutoff_epoch": self.recovery.cutoff,
                "refs": refs, "closed_holds": closed_holds, "active_point": live,
                "artifacts": artifacts, "prior": prior,
                "native_retirements": retired,
                "inputs": self.recovery.inputs_digest(), "assets": self.asset_digests(), "candidates": candidates}
        self._check(plan, artifacts, prior)
        self._check_use(candidates)
        return plan

    def _check(self, plan, artifacts, records, pending=None):
        points.require(points.directory(self.automated) == plan["root"] and self._artifacts() == artifacts
                       and self._references() == plan["refs"]
                       and self._closed_holds(plan["refs"]) == plan["closed_holds"]
                       and self.recovery.inputs_digest() == plan["inputs"] and self.asset_digests() == plan["assets"]
                       and self.recovery.point(plan["refs"]["active"], cached=plan["active_point"])
                       == plan["active_point"]
                       and points.retirement_records(self.recovery.releases) == plan["native_retirements"]
                       and points.duplicate_retirement_records(self.recovery.releases, self.automated, pending) == records,
                       "legacy duplicate retirement plan changed")

    def _check_use(self, candidates):
        if candidates:
            roots = [self.automated]
            inodes = set()
            for row in candidates:
                roots.append(self.recovery.states / row["release_id"])
                inodes.add(tuple(row["identity"][:2]))
                inodes.add(tuple(row["retained"]["files"][points.AGE][:2]))
            self.verify_use(roots, inodes)

    def _check_retained(self, row):
        points.require(self.recovery.point(row["release_id"], cached=row["retained"]) == row["retained"],
                       "retained original changed")

    def apply(self, plan, expected):
        points.require(plan_sha256(plan) == expected, "legacy duplicate retirement plan changed")
        records, remaining = dict(plan["prior"]), dict(plan["artifacts"])
        candidates = plan["candidates"]
        self._check(plan, remaining, records)
        self._check_use(candidates)
        for row in candidates:
            self._check_retained(row)
        for row in candidates:
            rid, filename = row["release_id"], row["filename"]
            self._check(plan, remaining, records)
            self._check_retained(row)
            receipt = self.recovery.releases / rid / INTENT
            intent = {**row, "policy": POLICY, "plan_sha256": expected, "cutoff_epoch": self.recovery.cutoff}
            initial = points.publish(receipt, intent)
            self._check(plan, remaining, {**records, rid: [initial]}, rid)
            self._check_use([row])
            self._check_retained(row)
            _remove_copy(self.automated, plan["root"], filename, row["identity"])
            completion = {"release_id": rid, "plan_sha256": expected, "intent_sha256": initial[0]}
            records[rid] = [initial, points.publish(receipt.with_suffix(".done"), completion)]
            del remaining[filename]
        self._check(plan, remaining, records)


def _remove_copy(automated, root_identity, filename, identity):
    fd = os.open(automated, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        points.require(points.snapshot(os.fstat(fd))[:5] == root_identity
                       and _identity(os.stat(filename, dir_fd=fd, follow_symlinks=False)) == identity,
                       "duplicate identity changed before retirement")
        os.unlink(filename, dir_fd=fd)
        os.fsync(fd)
    finally:
        os.close(fd)


def plan_sha256(plan):
    return points.digest(points.canonical(plan))


def main():
    import fcntl

    mode, expected, cutoff_raw, inputs_sha = sys.argv[1:]
    points.require(mode in {"dry-run", "apply"} and points.SHA.fullmatch(inputs_sha))
    if mode == "dry-run":
        points.require(expected == cutoff_raw == "-")
        cutoff = int(time.time())
    else:
        points.require(points.SHA.fullmatch(expected) and re.fullmatch(r"[1-9][0-9]{0,11}", cutoff_raw))
        cutoff = int(cutoff_raw)
        points.require(cutoff <= int(time.time()))
    for number, name in ((9, "production-release"), (8, "backup-global")):
        path = Path("/run/lock") / f"sub2api-{name}.lock"
        info = path.lstat()
        points.require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and points.private(info)
                       and os.path.samestat(info, os.fstat(number)), "production lock identity unproven")
        fcntl.flock(number, fcntl.LOCK_EX | fcntl.LOCK_NB)
    package = Path(__file__).resolve().parent
    inputs_raw = points.read(package / "receipts.json")
    points.require(points.digest(inputs_raw) == inputs_sha, "receipt input drift")
    inputs = points.document(inputs_raw)
    recovery = points.Inventory(Path("/opt/sub2api"), inputs["proofs"], cutoff, inputs["endpoint"])
    verify_use = runpy.run_path(str(package / "production-capture-clean.py"))["verify_references"]
    def assets():
        return [points.digest(points.read(package / filename)) for filename in ASSETS] + [
            points.digest(points.read(points.TRUST))]
    inventory = DuplicateInventory(recovery, idle=_idle, verify_use=verify_use, asset_digests=assets)
    points.require(inventory.automated.stat().st_dev == Path("/").stat().st_dev,
                   "backup copy store is on a separate filesystem")
    before = _free(inventory.automated)
    plan = inventory.plan()
    candidates = plan["candidates"]
    checksum = plan_sha256(plan)
    if mode == "apply":
        inventory.apply(plan, expected)
    after = _free(inventory.automated)
    allocated = sum(item["allocated"] for item in candidates)
    values = {"cleanup_mode": mode, "cleanup_status": "completed" if mode == "apply" else "ready",
              "cutoff_epoch": cutoff, "plan_sha256": checksum, "candidate_count": len(candidates),
              "candidate_ids": ",".join(item["release_id"] for item in candidates),
              "candidate_bytes": allocated, "deleted_count": len(candidates) if mode == "apply" else 0,
              "deleted_bytes": allocated if mode == "apply" else 0,
              "root_free_before_bytes": before, "root_free_after_bytes": after,
              "root_free_delta_bytes": after - before}
    for key, value in values.items():
        print(f"{key}={value}")


if __name__ == "__main__":
    main()
