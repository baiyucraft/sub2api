"""Run and verify the isolated blue-green part of Gate v2."""

from __future__ import annotations

from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile


SCRIPTS = ".agents/skills/sub2api-production-deploy/scripts/"
DRILL_ASSETS = (
    "release/bluegreen_vm.py", "release/bluegreen_fixture.py", "release/bluegreen_peak.py",
    "release/bluegreen_traffic.py", "release/vm-validate.sh", "release/sign-gate.sh",
    "maintenance/release/blue-green.sh", "maintenance/release/slot-identity.sh",
    "maintenance/release/rollback-input.sh", "maintenance/release/downtime.sh",
    "maintenance/release/freeze-recovery.sh", "maintenance/release/switch.sh", "maintenance/release/compose-contract.sh",
)
SCENARIOS = (
    "online_failure_recovery", "old_read_write", "concurrent_writes", "online_apply",
    "no_migration_replay", "candidate_read_write", "http2", "sse", "websocket",
    "timeout_resume", "rollback_read_write", "midnight_handoff", "container_restart",
    "reverse_release", "blue_green_to_downtime", "downtime_to_blue_green", "billing",
)


def require(condition: bool, name: str) -> None:
    if not condition:
        raise RuntimeError(f"blue-green VM Gate: invalid {name}")


def digest(value: object) -> str:
    raw = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    return hashlib.sha256(raw).hexdigest()


def valid_sha(value: object) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[a-f0-9]{64}", value) is not None


def valid_image(value: object) -> bool:
    return isinstance(value, str) and re.fullmatch(r"sha256:[a-f0-9]{64}", value) is not None


def binding(manifest: dict, evidence: dict) -> dict:
    old = manifest.get("production_current_image_id")
    candidate = evidence.get("candidate_image_id")
    require(valid_image(old) and valid_image(candidate) and candidate != old, "image pair")
    require(evidence.get("production_current_image_id") == old, "old image")
    require(manifest.get("recovery_gate", {}).get("mode") in {"specialized", "full"}, "recovery mode")
    for key in ("production_snapshot_sha256", "catalog_sha256", "checksum_policy_sha256"):
        require(valid_sha(manifest.get(key)) and evidence.get(key) == manifest[key], key)
    require(valid_sha(manifest.get("runner_sha256")), "runner")
    assets = manifest.get("release_asset_sha256")
    require(isinstance(assets, dict) and all(valid_sha(assets.get(SCRIPTS + path)) for path in DRILL_ASSETS), "assets")
    plan = manifest.get("online_migration")
    require(isinstance(plan, dict) and type(plan.get("schema")) is int and plan["schema"] == 1, "plan")
    steps = plan.get("steps")
    migration = evidence.get("migration_evidence")
    require(isinstance(migration, dict) and migration.get("existing_checksums_verified") is True, "migration evidence")
    pending = migration.get("pending")
    require(isinstance(steps, list) and isinstance(pending, list) and len(steps) >= len(pending), "pending count")
    ordered = []
    for step in steps:
        require(isinstance(step, dict) and valid_sha(step.get("raw_sha256")) and valid_sha(step.get("checksum"))
                and isinstance(step.get("filename"), str) and re.fullmatch(r"[0-9]+_[a-z0-9_]+\.sql", step["filename"])
                and (not ordered or step["filename"] > ordered[-1]["filename"])
                and step.get("kind") in {"expand", "online_index", "backfill", "compat_trigger"}, "pending step")
        ordered.append({key: step[key] for key in ("filename", "checksum")})
    offset = len(steps) - len(pending)
    require(ordered[offset:] == pending, "pending suffix")
    return {
        "schema": 1, "deployment_mode": manifest["deployment_mode"], "release_id": manifest["release_id"],
        "commit_sha": manifest["commit_sha"], "old_image_id": old, "candidate_image_id": candidate,
        "runner_sha256": manifest["runner_sha256"], "assets_sha256": digest(assets),
        "migration_sha256": digest([plan, migration]), "manifest_sha256": digest(manifest),
        "completed_prefix": ordered[:offset],
    }


def online_evidence(identity: dict) -> dict:
    return {
        **({"completed_prefix": identity["completed_prefix"]} if identity["completed_prefix"] else {}),
        "old_image_id": identity["old_image_id"], "candidate_image_id": identity["candidate_image_id"],
        "old_read_write_verified": True, "candidate_read_write_verified": True,
        "rollback_read_write_verified": True, "concurrent_writes_verified": True,
    }


def recovery_probe(manifest: dict, candidate: str, snapshot: Path, plan: dict) -> dict:
    require(manifest["deployment_mode"] == "blue-green" and int(manifest["profile"]) >= 297
            and plan.get("existing_checksums_verified") is True and plan.get("unknown") == plan.get("conflicts") == []
            and all(plan[key] == manifest[key] for key in ("catalog_sha256", "checksum_policy_sha256")), "probe plan")
    evidence = {key: manifest[key] for key in ("production_current_image_id", "production_snapshot_sha256",
                                               "catalog_sha256", "checksum_policy_sha256")}
    evidence.update(candidate_image_id=candidate, migration_evidence={"existing_checksums_verified": True,
                    "pending": [{key: row[key] for key in ("filename", "checksum")} for row in plan["pending"]]})
    identity = binding(manifest, evidence)
    verify_snapshot(snapshot, manifest, identity)
    evidence["online_migration"] = online_evidence(identity)
    return {"gate_version": 2, "profile_id": int(manifest["profile"]), "manifest": manifest, "evidence": evidence,
            "isolated_fixture": "restored-vm-probe"}


def prepare_recovery_probe(manifest_path: Path, candidate: str) -> None:
    manifest = json.loads(manifest_path.read_bytes())
    identifier = manifest["release_id"]
    require(os.geteuid() == 0 and re.fullmatch(r"[1-9][0-9]{2,8}-[a-f0-9]{12}-[0-9]+-[a-f0-9]{8}", identifier),
            "probe identity")
    state = Path("/opt/sub2api-deploy/release-gates") / identifier
    require(state.resolve(strict=True) == state, "probe directory")
    document = recovery_probe(manifest, candidate, state / "production-snapshot.json",
                              json.loads((state / "plan-actual.json").read_bytes()))
    folder = state / "probe-online"
    folder.mkdir()
    folder.chmod(0o755)
    with tempfile.TemporaryDirectory(dir="/dev/shm", prefix="vm-probe-") as temporary:
        key = Path(temporary) / "key"
        (folder / "gate.json").write_text(json.dumps(document, allow_nan=False))
        subprocess.run(["openssl", "genpkey", "-algorithm", "ED25519", "-out", key], check=True)
        subprocess.run(["openssl", "pkey", "-in", key, "-pubout", "-out", folder / "gate.pub"], check=True)
        subprocess.run(["openssl", "pkeyutl", "-sign", "-rawin", "-inkey", key, "-in", folder / "gate.json",
                        "-out", folder / "gate.sig"], check=True)
    for name in ("gate.json", "gate.pub", "gate.sig"):
        (folder / name).chmod(0o444)


def verify_snapshot(path: Path, manifest: dict, identity: dict) -> None:
    require(path.is_file() and not path.is_symlink(), "snapshot path")
    snapshot = json.loads(path.read_bytes())
    require(isinstance(snapshot, dict) and snapshot.get("current_image_id") == identity["old_image_id"]
            and isinstance(snapshot.get("production_current_commit_sha"), str)
            and re.fullmatch(r"[a-f0-9]{40}", snapshot["production_current_commit_sha"])
            and digest({key: snapshot.get(key) for key in ("current_image_id", "production_current_commit_sha",
                       "schema_migrations")}) == manifest["production_snapshot_sha256"], "snapshot digest")
    history = snapshot.get("schema_migrations")
    require(isinstance(history, list) and all(isinstance(row, dict) and isinstance(row.get("filename"), str)
            and valid_sha(row.get("checksum")) for row in history), "migration history")
    applied = {row["filename"]: row["checksum"] for row in history}
    require(len(applied) == len(history), "duplicate migration")
    for index, step in enumerate(manifest["online_migration"]["steps"]):
        expected = step["checksum"] if index < len(identity["completed_prefix"]) else None
        require(applied.get(step["filename"]) == expected, "snapshot prefix")


def valid_vm_values(drill, peak):
    def counts(record, keys, minimum=1):
        return all(type(record.get(key)) is int and minimum <= record[key] < 2**53 for key in keys)

    if not isinstance(drill, dict) or not isinstance(peak, dict):
        return False
    metrics, lifecycle, binding = drill.get("measurements"), drill.get("lifecycle"), drill.get("binding")
    if not all(isinstance(group, dict) for group in (metrics, lifecycle, binding)):
        return False
    stop, replay, successor = lifecycle.get("promoted_stop"), lifecycle.get("replay"), lifecycle.get("successor")
    if "successor" in lifecycle and not (isinstance(successor, dict) and counts(successor, ("created_at", "expires_at"))
            and isinstance(successor.get("interruptions"), list) and all(type(code) is int and code == 75 for code in successor["interruptions"])):
        return False
    fields = {"start_ms", "end_ms", "seen_ms", "deltas", "cost_e8", "max_gap_ms"}
    return (counts(binding, ("schema",)) and counts(metrics, metrics) and counts(peak, set(peak) - {"image_ids", "container_ids"})
            and isinstance(stop, dict) and counts(stop, ("stale_exit", "interrupted_exit"))
            and isinstance(replay, dict) and counts(replay, ("unknown_pending", "replayed_rows", "missing_exit", "damaged_exit"))
            and isinstance(drill.get("ledger"), list) and all(isinstance(row, dict) and set(row) == fields | {"phase", "request_id"}
                and counts(row, fields, 0) for row in drill["ledger"]))


def valid_slot_window(stop, metrics, phases, expires_at):
    def timestamp_ns(stamp):
        if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,9})?Z", stamp):
            raise ValueError
        seconds = int(datetime.fromisoformat(stamp[:19] + "+00:00").timestamp())
        return seconds * 10**9 + int(stamp[20:-1].ljust(9, "0"))

    def wall_ns(phase, field):
        return metrics["activated_epoch"] * 10**9 + (phases[phase][field] - metrics["activated_ms"]) * 10**6

    try:
        prior, start, finish = map(timestamp_ns, [stop["stale_generation"].split(" ")[2], *stop["exit"].split(" ")[1:3]])
    except (IndexError, ValueError, OverflowError, OSError):
        return False
    return (wall_ns("restarted", "seen_ms") <= prior < wall_ns("reverse", "start_ms") + 10**9
            and prior < start < finish < (metrics["completed_epoch"] + 1) * 10**9 <= expires_at * 10**9
            and wall_ns("reverse_active", "seen_ms") <= start and finish < wall_ns("downtime", "start_ms") + 10**9)


def verify_successor(manifest, drill, prefix, suffix):
    lifecycle = drill["lifecycle"]
    successor = lifecycle.get("successor")
    restarts = lifecycle["old_restarts"]
    require(isinstance(successor, dict) and set(successor) == {"previous_release_id", "release_id", "gate_sha256",
            "previous_gate_sha256", "created_at", "expires_at", "interruptions", "rejections", "history_sha256",
            "final_history_sha256", "committed", "instance", "successor_sha256", "accepted_sha256", "eligible_boot",
            "resumed_boot", "claim_sha256"}, "successor fields")
    previous = manifest["release_id"]
    current = successor["release_id"]
    instance = successor["instance"]
    require(previous == successor["previous_release_id"] and previous != current and isinstance(current, str)
            and type(successor["created_at"]) is type(successor["expires_at"]) is int
            and manifest["created_at"] < successor["expires_at"] <= successor["created_at"] <= drill["measurements"]["launch_epoch"]
            and re.fullmatch(f'{manifest["profile"]}-{manifest["commit_sha"][:12]}-{successor["created_at"]}-[0-9a-f]{{8}}', current)
            and isinstance(instance, str) and re.fullmatch(r"bg-[a-f0-9]{20}-blue", instance)
            and valid_sha(successor["gate_sha256"]) and valid_sha(successor["previous_gate_sha256"])
            and successor["gate_sha256"] != successor["previous_gate_sha256"] and successor["committed"] == suffix
            and successor["eligible_boot"] == successor["resumed_boot"] == restarts[0]["after"] == restarts[1]["before"]
            and valid_sha(successor["history_sha256"]) and all(successor["history_sha256"] != row["history_sha256"] for row in restarts)
            and successor["final_history_sha256"] == restarts[1]["history_sha256"] == restarts[-1]["history_sha256"]
            and successor["interruptions"] == [75, 75] and successor["rejections"] == ["expired", "stale_boot", "unrelated", "digest"],
            "successor identity")
    for key, lines in (("successor_sha256", [previous, current, successor["previous_gate_sha256"], str(len(prefix)),
            instance, manifest["production_current_image_id"], drill["binding"]["candidate_image_id"]]),
            ("claim_sha256", [previous, current, successor["previous_gate_sha256"], str(len(prefix))]),
            ("accepted_sha256", [current, successor["gate_sha256"]])):
        require(hashlib.sha256(("\n".join(lines) + "\n").encode()).hexdigest() == successor[key], "handoff digest")


def verify_observations(manifest: dict, drill: dict, peak: dict, candidate: str) -> None:
    from .bluegreen_peak import validate_peak

    require(valid_vm_values(drill, peak), "observation types")
    metrics = drill["measurements"]
    full = [{key: step[key] for key in ("filename", "checksum")} for step in manifest["online_migration"]["steps"]]
    prefix = drill["binding"]["completed_prefix"]
    suffix = full[len(prefix):]
    require(isinstance(metrics, dict) and set(metrics) == {
        "sse_seconds", "ws_seconds", "http2_seconds", "http2_requests", "requests", "usage_rows", "dedup_rows",
        "actual_cost_e8", "balance_delta_e8", "concurrent_writes", "midnight_epoch", "activated_epoch",
        "apply_start_ms", "apply_end_ms", "launch_ms", "switch_ms", "switched_ms", "interrupted_ms", "drained_ms",
        "activated_ms", "launch_epoch", "old_exit_epoch", "expiry_epoch", "expiry_updates", "restarted_ms",
        "rollover_epoch", "rollover_updates", "completed_ms", "completed_epoch",
        *(["write_start_ms", "write_end_ms"] if suffix else []),
    }, "measurements")
    lifecycle = drill["lifecycle"]
    roles = ("candidate", "postgres", "redis")
    require(isinstance(lifecycle, dict) and set(lifecycle) == {"boot_before", "boot_after", "old_restarts", "replay", "promoted_stop",
            *(["successor"] if prefix and suffix else []),
            *(role + "_container_id" for role in roles)}
            and lifecycle["boot_before"] != lifecycle["boot_after"] and all(
                isinstance(lifecycle[key], str) and re.fullmatch(r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}", lifecycle[key])
                for key in ("boot_before", "boot_after")), "container restart")
    validate_peak(peak, candidate, drill["images"], metrics["launch_ms"], metrics["activated_ms"],
                  lifecycle["candidate_container_id"])
    require(peak["container_ids"] == {role: lifecycle[role + "_container_id"] for role in roles}, "sampled containers")
    expected = {"armed": full, **({"prefix": []} if prefix else {}), "rollback_restart": []}
    restarts = lifecycle["old_restarts"]
    require(isinstance(restarts, list) and len(restarts) == len(expected), "old restart count")
    boots = set()
    for index, (phase, pending) in enumerate(expected.items()):
        event = restarts[index]
        require(isinstance(event, dict) and set(event) == {"phase", "pending", "history_sha256", "container_id", "before", "after"}
                and event.get("phase") == phase and event.get("pending") == pending
                and valid_sha(event.get("history_sha256")) and valid_sha(event.get("container_id"))
                and event["container_id"] == restarts[0]["container_id"] and event["container_id"] not in peak["container_ids"].values()
                and (index == 0 or event["before"] == restarts[index-1]["after"])
                and all(isinstance(event.get(key), str) and re.fullmatch(r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}", event[key])
                        for key in ("before", "after")), "old restart identity")
        boots.update((event["before"], event["after"]))
        if index:
            prior = restarts[index-1]
            require((prior["pending"] == pending) == (prior["history_sha256"] == event["history_sha256"]), "old restart history")
    require(len(boots) == len(expected) + 1 and boots.isdisjoint((lifecycle["boot_before"], lifecycle["boot_after"])),
            "old restart boots")
    if prefix and suffix:
        verify_successor(manifest, drill, prefix, suffix)
    stop = lifecycle["promoted_stop"]
    require(isinstance(stop, dict) and set(stop) == {"instance", "container_id", "stale_generation", "stale_exit",
            "intent", "interrupted_exit", "exit"} and valid_sha(stop.get("container_id")) and stop.get("interrupted_exit") == 75
            and stop.get("stale_exit") == 73 and isinstance(stop.get("stale_generation"), str)
            and stop["container_id"] not in (*peak["container_ids"].values(), restarts[0]["container_id"])
            and stop.get("instance") == manifest["release_id"] + "-candidate"
            and isinstance(stop.get("intent"), str) and isinstance(stop.get("exit"), str), "promoted slot")
    stale = stop["stale_generation"].split(" ")
    generation = stop["intent"].split(" ")
    observed = stop["exit"].split(" ")
    require(len(generation) == 3 and generation[:2] == [stop["container_id"], manifest["production_current_image_id"]]
            and len(stale) == 3 and stale[:2] == generation[:2]
            and len(observed) == 5 and observed[:2] == [generation[0], generation[2]] and observed[3:] == ["exited", "0"],
            "downtime exit identity")
    require(metrics["apply_start_ms"] < metrics["apply_end_ms"] <= metrics["launch_ms"] < metrics["switch_ms"]
            < metrics["switched_ms"] < metrics["interrupted_ms"] < metrics["drained_ms"] < metrics["activated_ms"]
            <= peak["last_sample_ms"] <= peak["finished_ms"] < metrics["restarted_ms"] <= metrics["completed_ms"]
            and 0 <= metrics["completed_epoch"] - metrics["activated_epoch"] <= 3600
            and abs((metrics["completed_epoch"] - metrics["activated_epoch"]) * 1000
                    - (metrics["completed_ms"] - metrics["activated_ms"])) <= 3000, "phase ordering")
    require(all(type(manifest.get(key)) is int and 0 < manifest[key] < 2**53 for key in ("created_at", "expires_at"))
            and manifest["created_at"] <= metrics["launch_epoch"] < metrics["old_exit_epoch"] < metrics["midnight_epoch"]
            <= metrics["expiry_epoch"] <= metrics["activated_epoch"] < manifest["expires_at"]
            and metrics["midnight_epoch"] % 60 == 0 and metrics["activated_epoch"] - metrics["midnight_epoch"] <= 120
            and metrics["midnight_epoch"] <= metrics["rollover_epoch"] <= metrics["activated_epoch"]
            and metrics["expiry_updates"] == metrics["rollover_updates"] == 1
            and abs((metrics["activated_epoch"] - metrics["launch_epoch"]) * 1000
            - (metrics["activated_ms"] - metrics["launch_ms"])) <= 3000, "handoff")
    records = drill["ledger"]
    require(isinstance(records, list) and len(records) == metrics["requests"] == metrics["usage_rows"]
            == metrics["dedup_rows"], "request cardinality")
    ids = set()
    phases = {}
    cost = 0
    for record in records:
        require(isinstance(record["phase"], str)
                and isinstance(record["request_id"], str) and record["request_id"] not in ids, "unique request")
        phase = record["phase"]
        pattern = r"resp_[a-f0-9]{32}" if phase == "ws" else r"client:[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}"
        require(re.fullmatch(pattern, record["request_id"]) and record["cost_e8"] == 1750000 and record["deltas"] > 0
                and 0 < record["start_ms"] <= record["end_ms"] <= record["seen_ms"] <= metrics["completed_ms"]
                and record["max_gap_ms"] <= 35000,
                "ledger entry")
        ids.add(record["request_id"])
        cost += record["cost_e8"]
        phases.setdefault(phase, []).append(record)
    required = {"old", "lock", "concurrent", "sse", "ws", "http2", "before_h2", "candidate", "after_h2",
                "rollback", "handoff", "activated", "restarted", "reverse", "reverse_active", "downtime", "forward",
                "forward_active", "hot", "replay", *expected}
    require(set(phases) == required and all(len(items) == 1 for key, items in phases.items() if key != "concurrent")
            and cost == metrics["actual_cost_e8"] == metrics["balance_delta_e8"] and metrics["http2_requests"] == 3,
            "billing")
    writes = [row for row in phases["concurrent"] if metrics["apply_start_ms"] <= row["start_ms"]
              and row["seen_ms"] < metrics["apply_end_ms"]]
    require(len(writes) == len(phases["concurrent"]) == metrics["concurrent_writes"], "committed concurrent writes")
    if suffix:
        live = [row for row in writes if metrics["write_start_ms"] <= row["start_ms"] <= row["seen_ms"] < metrics["write_end_ms"]]
        require(metrics["apply_start_ms"] < metrics["write_start_ms"] < metrics["write_end_ms"] < metrics["apply_end_ms"]
                and len(live) >= 2 and live[-1]["seen_ms"] - live[0]["start_ms"] >= 3000
                and all(left["seen_ms"] <= right["start_ms"] for left, right in zip(writes, writes[1:])), "live migration writes")
    replay = lifecycle["replay"]
    require(isinstance(replay, dict) and set(replay) == {"request_id", "job_sha256", "receipt_sha256", "unknown_pending",
            "replayed_rows", "missing_exit", "damaged_exit"} and replay.get("request_id") == phases["replay"][0]["request_id"]
            and valid_sha(replay.get("job_sha256")) and valid_sha(replay.get("receipt_sha256"))
            and replay["job_sha256"] != replay["receipt_sha256"]
            and all(type(replay.get(key)) is int and replay[key] == 1
                    for key in ("unknown_pending", "replayed_rows", "missing_exit", "damaged_exit"))
            and peak["finished_ms"] <= phases["replay"][0]["start_ms"] <= phases["replay"][0]["seen_ms"] < metrics["restarted_ms"],
            "settlement recovery")
    for protocol in ("sse", "ws", "http2"):
        event = phases[protocol][0]
        elapsed = event["end_ms"] - event["start_ms"]
        require(peak["first_sample_ms"] <= event["start_ms"] < metrics["switch_ms"] < metrics["interrupted_ms"]
                < event["end_ms"] <= metrics["drained_ms"] and event["seen_ms"] <= phases["rollback"][0]["start_ms"]
                and event["deltas"] >= 360
                and event["max_gap_ms"] * (event["deltas"] + 1) >= elapsed
                and elapsed // 1000 == metrics[protocol + "_seconds"] >= 1800, "stream coverage")
    sequential = [phases[phase][0] for phase in ("old", "armed", *(["prefix"] if prefix and not suffix else []), "lock",
                                                  *(["prefix"] if prefix and suffix else []), "before_h2",
                                                  "candidate", "after_h2", "hot", "rollback", "rollback_restart", "handoff",
                                                  "activated", "replay", "restarted", "reverse", "reverse_active", "downtime", "forward",
                                                  "forward_active")]
    require(all(left["seen_ms"] <= right["start_ms"] for left, right in zip(sequential, sequential[1:]))
            and phases["lock"][0]["seen_ms"] < metrics["apply_start_ms"]
            and (not prefix or not suffix or metrics["apply_end_ms"] <= phases["prefix"][0]["start_ms"] <=
                 phases["prefix"][0]["seen_ms"] <= metrics["launch_ms"])
            and metrics["launch_ms"] <= phases["before_h2"][0]["start_ms"]
            and phases["before_h2"][0]["seen_ms"] <= metrics["switch_ms"]
            and metrics["switched_ms"] <= phases["candidate"][0]["start_ms"]
            and phases["hot"][0]["seen_ms"] <= metrics["interrupted_ms"]
            and metrics["drained_ms"] <= phases["rollback"][0]["start_ms"] < metrics["activated_ms"]
            and phases["handoff"][0]["seen_ms"] < metrics["activated_ms"]
            and metrics["activated_ms"] <= phases["activated"][0]["start_ms"] <= phases["activated"][0]["seen_ms"] <= peak["last_sample_ms"]
            and phases["restarted"][0]["start_ms"] >= metrics["restarted_ms"], "route coverage")
    require(valid_slot_window(stop, metrics, {name: rows[0] for name, rows in phases.items()}, manifest["expires_at"]),
            "slot generation order")


def verify_bluegreen_gate(manifest: dict, evidence: dict) -> None:
    fields = {"bluegreen_drill", "dual_instance_peak", "online_migration"}
    if int(manifest["profile"]) < 297 or manifest.get("deployment_mode") != "blue-green":
        require(not fields.intersection(evidence) and "online_migration" not in manifest, "unexpected drill")
        return
    identity = binding(manifest, evidence)
    drill = evidence.get("bluegreen_drill")
    require(isinstance(drill, dict) and set(drill) == {"binding", "scenarios", "images", "measurements", "ledger", "lifecycle"}, "drill")
    require(digest(drill.get("binding")) == digest(identity), "binding")
    require(digest(evidence.get("online_migration")) == digest(online_evidence(identity)), "online proof")
    require(drill["scenarios"] == list(SCENARIOS), "scenarios")
    images = drill["images"]
    require(isinstance(images, dict) and set(images) == {"postgres", "redis", "nginx", "python"}
            and all(valid_image(image) for image in images.values()) and len(set(images.values())) == 4, "images")
    verify_observations(manifest, drill, evidence.get("dual_instance_peak"), identity["candidate_image_id"])


def exercise(state: Path, gate: dict) -> None:
    manifest, evidence = gate["manifest"], gate["evidence"]
    require(re.fullmatch(r"[1-9][0-9]{2,8}-[0-9a-f]{12}-[0-9]+-[0-9a-f]{8}", manifest["release_id"])
            and gate["gate_version"] == 2 and gate["profile_id"] == int(manifest["profile"]) >= 297
            and manifest["deployment_mode"] == "blue-green", "VM release")
    identity = binding(manifest, evidence)
    if identity["completed_prefix"] or not gate.get("isolated_only") or "isolated_snapshot" in gate:
        verify_snapshot(state / "production-snapshot.json", manifest, identity)
    scripts = Path(__file__).resolve().parent.parent
    for relative in DRILL_ASSETS:
        source = scripts / relative
        require(not source.is_symlink() and hashlib.sha256(source.read_bytes()).hexdigest()
                == manifest["release_asset_sha256"][SCRIPTS + relative], "drill source")
    from .bluegreen_fixture import rehearse

    drill, peak = rehearse(state, gate)
    evidence["bluegreen_drill"] = {"binding": identity, **drill}
    evidence["dual_instance_peak"] = peak
    evidence["online_migration"] = online_evidence(identity)
    verify_bluegreen_gate(manifest, evidence)


def run(path: Path, isolated=False) -> None:
    require(os.geteuid() == 0 and path.is_absolute() and path.resolve(strict=True) == path, "VM path")
    gate = json.loads(path.read_bytes())
    manifest = gate["manifest"]
    if isolated:
        require(path.name == "isolated-input.json" and gate.get("isolated_only") is True, "isolated input")
        with tempfile.TemporaryDirectory(prefix="vm-bg-") as directory:
            if "isolated_snapshot" in gate:
                (Path(directory) / "production-snapshot.json").write_text(json.dumps(gate["isolated_snapshot"]))
            exercise(Path(directory), gate)
        print(json.dumps({"isolated_only": True, "measurements": gate["evidence"]["bluegreen_drill"]["measurements"]}))
        return
    require(not {"isolated_only", "isolated_snapshot", "isolated_fixture"}.intersection(gate)
            and path == Path("/opt/sub2api-deploy/release-gates")
            / manifest["release_id"] / "output/gate.json", "Gate output path")
    exercise(path.parent.parent, gate)
    with path.with_suffix(".verified").open("x", encoding="utf-8") as output:
        json.dump(gate, output, allow_nan=False, separators=(",", ":"))
    path.with_suffix(".verified").replace(path)


if __name__ == "__main__":
    if len(sys.argv) == 4 and sys.argv[1] == "--recovery-probe":
        prepare_recovery_probe(Path(sys.argv[2]), sys.argv[3])
        raise SystemExit(0)
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from release import bluegreen_vm

    require(len(sys.argv) == 2 or (len(sys.argv) == 3 and sys.argv[1] == "--isolated"), "arguments")
    bluegreen_vm.run(Path(sys.argv[-1]), isolated=len(sys.argv) == 3)
