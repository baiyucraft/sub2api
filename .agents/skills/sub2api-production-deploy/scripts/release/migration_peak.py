"""Measure storage use in a restored, offline Full DR Guest.

The receipt describes observed consumption. Sampling does not bound an unseen
peak, future data growth, or an unexercised failure. The publisher must not use
this receipt as a capacity override.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import signal
import stat
import subprocess
import sys
import time
from pathlib import Path, PurePosixPath
from typing import Any, Callable

from . import full_recovery_drill as recovery
from .atomic import canonical_json
from .migration_planner import plan_migrations
from .production_snapshot import snapshot_sha256
from .recovery_drill import verify_helper_bundle


STAGES = ("migration", "postflight", "startup", "retry")
SAMPLE_SECONDS = 0.2
MAX_RUN_SECONDS = 7200
GUEST_CONFIG = Path("/etc/sub2api-full-recovery.json")
HOST_PROOF = Path("/etc/sub2api-full-recovery-host.json")
PG_CONTAINER = "sub2api-postgres"
DATABASE = "sub2api"
APP_CONTAINER = "sub2api"


class MeasurementError(RuntimeError):
    pass


def require(condition: bool, reason: str) -> None:
    if not condition:
        raise MeasurementError(reason)


def digest(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def image_id(value: object) -> bool:
    return isinstance(value, str) and recovery.IMAGE.fullmatch(value) is not None


def bind_inputs(manifest: dict, snapshot: dict, restored: dict, candidate_image: str) -> dict:
    """Bind the exact pending migrations and restored source to the sample."""
    target = manifest.get("commit_sha")
    release_id = manifest.get("release_id")
    version = manifest.get("version")
    source = restored["source"]
    old_image = snapshot.get("current_image_id")
    require(
        manifest.get("schema") == 2
        and manifest.get("deployment_mode") == "downtime"
        and isinstance(target, str)
        and re.fullmatch(r"[0-9a-f]{40}", target) is not None
        and isinstance(release_id, str)
        and re.fullmatch(r"[1-9][0-9]{2,8}-[0-9a-f]{12}-[0-9]+-[0-9a-f]{8}", release_id) is not None
        and release_id.split("-")[1] == target[:12]
        and release_id.split("-")[0] == manifest.get("profile")
        and isinstance(version, str)
        and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]{0,63}", version) is not None
        and image_id(old_image)
        and old_image == manifest.get("production_current_image_id") == source.get("pre_image_id")
        and image_id(candidate_image)
        and candidate_image != old_image,
        "candidate or production image binding differs",
    )
    baseline = snapshot.get("production_current_commit_sha")
    require(
        isinstance(baseline, str)
        and re.fullmatch(r"[0-9a-f]{40}", baseline) is not None
        and snapshot_sha256(snapshot) == manifest.get("production_snapshot_sha256"),
        "production snapshot binding differs",
    )
    plan = plan_migrations(manifest["migration_catalog"], snapshot["schema_migrations"])
    require(
        plan == snapshot.get("plan")
        and plan["catalog_sha256"] == manifest.get("catalog_sha256")
        and plan["checksum_policy_sha256"] == manifest.get("checksum_policy_sha256")
        and plan["existing_checksums_verified"]
        and bool(plan["pending"]),
        "pending migration plan differs",
    )
    return {
        "target_commit": target,
        "baseline_commit": baseline,
        "release_id": release_id,
        "manifest_sha256": digest(canonical_json(manifest)),
        "production_snapshot_sha256": snapshot_sha256(snapshot),
        "catalog_sha256": plan["catalog_sha256"],
        "checksum_policy_sha256": plan["checksum_policy_sha256"],
        "pending": [{key: item[key] for key in ("filename", "checksum", "non_transactional")} for item in plan["pending"]],
        "candidate_image_id": candidate_image,
        "candidate_image_tag": f"sub2api:baiyu-{version}-{target}",
        "baseline_image_id": old_image,
        "drill_id": restored["drill_id"],
        "guest_restore_receipt_sha256": digest(canonical_json(restored)),
        "source_release_id": source["release_id"],
        "source_artifact_sha256": source["artifact_sha256"],
        "source_recovery_point_sha256": source["recovery_point_sha256"],
        "postgres_dump_sha256": source["archive_inventory"]["postgres_dump_sha256"],
        "recovery_helper_bundle_sha256": restored["recovery_helper_bundle_sha256"],
    }


class FilesystemSampler:
    """Group storage telemetry by device while checking every path identity."""

    def __init__(self, paths: dict[str, Path]) -> None:
        self.paths = paths
        self.identity: dict[str, tuple[int, int, int, int]] = {}
        self.devices: dict[int, dict[str, Any]] = {}
        self.samples = 0
        self.last_sample: float | None = None
        self.largest_gap_ms = 0

    def sample(self) -> None:
        current = time.monotonic()
        if self.last_sample is not None:
            self.largest_gap_ms = max(self.largest_gap_ms, round((current - self.last_sample) * 1000))
        self.last_sample = current
        sampled = set()
        for role, path in self.paths.items():
            info = path.stat()
            fs = os.statvfs(path)
            block_size = fs.f_frsize
            require(path.resolve(strict=True) == path and stat.S_ISDIR(info.st_mode), "measurement path changed")
            require(block_size > 0 and fs.f_blocks > 0 and fs.f_files > 0, "unsupported filesystem accounting")
            identity = (info.st_dev, info.st_ino, fs.f_fsid, block_size)
            if self.samples:
                require(self.identity[role] == identity, "measurement device or mount path changed")
            else:
                self.identity[role] = identity
            available = fs.f_bavail * block_size
            inodes = fs.f_favail
            require(available > 0 and inodes > 0, "measurement filesystem exhausted")
            device = info.st_dev
            if device not in self.devices:
                self.devices[device] = {
                    "roles": [],
                    "baseline_available_bytes": available,
                    "minimum_available_bytes": available,
                    "baseline_available_inodes": inodes,
                    "minimum_available_inodes": inodes,
                    "allocation_unit_bytes": block_size,
                }
            entry = self.devices[device]
            if not self.samples:
                entry["roles"].append(role)
            if device not in sampled:
                entry["minimum_available_bytes"] = min(entry["minimum_available_bytes"], available)
                entry["last_available_bytes"] = available
                entry["minimum_available_inodes"] = min(entry["minimum_available_inodes"], inodes)
                entry["last_available_inodes"] = inodes
                sampled.add(device)
        self.samples += 1

    def report(self) -> dict:
        devices = []
        for entry in self.devices.values():
            devices.append({
                **entry,
                "observed_peak_bytes": entry["baseline_available_bytes"] - entry["minimum_available_bytes"],
                "observed_peak_inodes": entry["baseline_available_inodes"] - entry["minimum_available_inodes"],
            })
        return {"sample_count": self.samples, "largest_sample_gap_ms": self.largest_gap_ms, "filesystems": devices}


def command(argv: list[str], env: dict[str, str]) -> bytes:
    result = subprocess.run(argv, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, timeout=30, check=False)
    require(result.returncode == 0 and len(result.stdout) <= 1024 * 1024, "measurement command failed")
    return result.stdout


def observe_guest(config: dict, restored: dict, env: dict[str, str]) -> None:
    helper = recovery.helper(config)
    bundle = config["recovery_helper_bundle_sha256"]
    verify_helper_bundle(helper, bundle)
    command(["/bin/bash", "-c", 'set -Eeuo pipefail; source "$1"; recovery_drill_assert_isolated "$2"',
             "migration-peak", str(helper / "recovery-isolation.sh"), bundle], env)
    proof = recovery.read_json(HOST_PROOF, private=True)
    require(recovery.isolation(config, proof) == restored["measurements"]["isolation"], "Guest isolation binding differs")


def docker_json(name: str, env: dict[str, str]) -> dict:
    rows = json.loads(command(["docker", "container", "inspect", name], env))
    require(isinstance(rows, list) and len(rows) == 1 and isinstance(rows[0], dict), "Guest container identity unavailable")
    return rows[0]


def container_path(value: str) -> PurePosixPath:
    path = PurePosixPath(value)
    require(path.is_absolute() and str(path) == value and ".." not in path.parts, "unsafe PostgreSQL data path")
    return path


def map_postgres_path(data_directory: str, mounts: list[dict]) -> Path:
    destination = container_path(data_directory)
    choices = []
    for mount in mounts:
        mounted = container_path(mount["Destination"])
        if destination.is_relative_to(mounted):
            choices.append((len(mounted.parts), mount, destination.relative_to(mounted)))
    require(bool(choices), "PostgreSQL data volume is outside measured mounts")
    depth = max(choice[0] for choice in choices)
    deepest = [choice for choice in choices if choice[0] == depth]
    require(len(deepest) == 1, "ambiguous PostgreSQL data volume")
    _, mount, relative = deepest[0]
    require(mount["Type"] in {"bind", "volume"} and mount["RW"] is True, "unsupported PostgreSQL volume")
    source = Path(str(container_path(mount["Source"])), *relative.parts)
    require(source.resolve(strict=True) == source and source.is_dir(), "unsafe PostgreSQL volume source")
    return source


POSTGRES_SQL = """
SELECT jsonb_build_object(
    'database_oid', (SELECT oid FROM pg_database WHERE datname = current_database()),
    'database_bytes', pg_database_size(current_database()),
    'data_directory', current_setting('data_directory'),
    'server_version_num', current_setting('server_version_num')::int,
    'external_tablespaces', (SELECT count(*) FROM pg_tablespace WHERE spcname NOT IN ('pg_default', 'pg_global')),
    'wal_bytes', pg_wal_lsn_diff(pg_current_wal_insert_lsn(), '0/0')::bigint,
    'temp_bytes', (SELECT temp_bytes FROM pg_stat_database WHERE datname = current_database()),
    'temp_files', (SELECT temp_files FROM pg_stat_database WHERE datname = current_database()),
    'stats_reset_epoch', (SELECT coalesce(extract(epoch FROM stats_reset)::bigint, 0)
                         FROM pg_stat_database WHERE datname = current_database()),
    'settings', (SELECT jsonb_object_agg(name, setting || coalesce(unit,'')) FROM pg_settings
                 WHERE name IN ('max_wal_size','min_wal_size','wal_segment_size','full_page_writes','wal_compression',
                   'maintenance_work_mem','work_mem','temp_file_limit','maintenance_io_concurrency')),
    'migrations', (SELECT coalesce(jsonb_agg(jsonb_build_object('filename', filename, 'checksum', checksum)
                       ORDER BY filename), '[]'::jsonb) FROM public.schema_migrations)
)
"""


def postgres_observation(env: dict[str, str]) -> tuple[dict, Path, Path]:
    pg = docker_json(PG_CONTAINER, env)
    require(pg["State"]["Running"] is True and image_id(pg["Image"]), "restored PostgreSQL container unavailable")
    args = ["docker", "exec", "-e", "PGOPTIONS=-c default_transaction_read_only=on -c statement_timeout=8000",
            PG_CONTAINER, "psql", "-XAt", "-v", "ON_ERROR_STOP=1", "-U", DATABASE, "-d", DATABASE, "-c"]
    observed = json.loads(command([*args, POSTGRES_SQL], env))
    require(observed["external_tablespaces"] == 0 and bool(observed["settings"]), "unmeasured PostgreSQL tablespace or settings")
    target = str(container_path(observed.pop("data_directory")))
    wal = command(["docker", "exec", PG_CONTAINER, "readlink", "-f", target + "/pg_wal"], env).decode("ascii").strip()
    require(bool(wal), "PostgreSQL WAL path unavailable")
    observed["container_id"] = pg["Id"]
    observed["image_id"] = pg["Image"]
    return observed, map_postgres_path(target, pg["Mounts"]), map_postgres_path(wal, pg["Mounts"])


def require_postgres_continuity(first: dict, later: dict) -> None:
    stable = ("container_id", "database_oid", "server_version_num", "settings", "stats_reset_epoch", "image_id")
    counters = ("wal_bytes", "temp_bytes", "temp_files")
    require(all(first[k] == later[k] for k in stable), "PostgreSQL instance or storage settings drifted")
    require(all(type(first[k]) is int and type(later[k]) is int and 0 <= first[k] <= later[k] for k in counters),
            "PostgreSQL storage counters reset")


def run_phase(driver: Path, phase: str, env: dict[str, str], sample: Callable[[], None], deadline: float) -> None:
    # The Guest driver owns the named stage and its detailed private logs. No
    # request data, database content, or environment is written to this receipt.
    sample()
    with subprocess.Popen(["/bin/bash", str(driver), phase], env=env,
                          stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                          start_new_session=True) as process:
        try:
            while process.poll() is None:
                require(time.monotonic() < deadline, "migration peak measurement timed out")
                sample()
                time.sleep(SAMPLE_SECONDS)
            require(process.returncode == 0, f"migration peak phase failed: {phase}")
            sample()
        finally:
            if process.poll() is None:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                process.wait(timeout=10)


def migration_rows(rows: list[dict]) -> dict[str, str]:
    result = {row["filename"]: row["checksum"] for row in rows}
    require(len(result) == len(rows), "duplicate PostgreSQL migration rows")
    return result


def app_health(image: str, env: dict[str, str]) -> None:
    app = docker_json(APP_CONTAINER, env)
    require(app["Image"] == image and app["State"]["Running"] is True
            and app["State"].get("Health", {}).get("Status") == "healthy", "Guest application image or health differs")


def observe_run(manifest_path: Path, snapshot_path: Path, receipt_path: Path, driver: Path,
                candidate: str) -> dict:
    require(sys.platform.startswith("linux") and os.geteuid() == 0, "offline Linux Full DR Guest required")
    config = recovery.cfg(recovery.read_json(GUEST_CONFIG, private=True))
    restored = recovery.read_json(receipt_path, private=True)
    recovery.validate_guest_receipt(restored, config)
    # The driver is staged by the operator inside the owned Guest. Protected
    # inputs are re-read at the end so their contents cannot drift silently.
    manifest = recovery.read_json(manifest_path, private=True)
    snapshot = recovery.read_json(snapshot_path, private=True)
    recovery.sf(driver, private=True)
    require(0 < driver.stat().st_size <= 256 * 1024, "invalid phase driver length")
    driver_sha = recovery.sha(driver)
    binding = bind_inputs(manifest, snapshot, restored, candidate)
    env = recovery.guest_environment(config)
    env.update(
        SUB2API_PEAK_CANDIDATE_IMAGE=candidate,
        SUB2API_PEAK_MANIFEST=str(manifest_path),
        SUB2API_PEAK_SNAPSHOT=str(snapshot_path),
    )
    observe_guest(config, restored, env)
    observed_image = command(["docker", "image", "inspect", "--format", "{{.Id}}", binding["candidate_image_tag"]], env)
    require(observed_image.decode("ascii").strip() == candidate, "candidate image tag and image ID differ")
    app_health(binding["baseline_image_id"], env)
    prior_active, db_path, wal_path = postgres_observation(env)
    prior_rows = migration_rows(prior_active["migrations"])
    require(
        prior_rows == migration_rows(snapshot["schema_migrations"])
        and digest("".join(f"{name}|{sha}\n" for name, sha in sorted(prior_rows.items())).encode("ascii"))
        == restored["measurements"]["postgres"]["migrations_after_sha256"],
        "actual restored PostgreSQL migration history differs",
    )
    pending_rows = {item["filename"]: item["checksum"] for item in binding["pending"]}
    expect = {**prior_rows, **pending_rows}
    paths = {"postgres": db_path, "wal": wal_path, "app_data": Path("/opt/sub2api/data"),
             "docker": Path("/var/lib/docker"), "temporary": Path("/tmp")}
    if Path("/var/lib/containerd").is_dir():
        paths["containerd"] = Path("/var/lib/containerd")
    whole = FilesystemSampler(paths)
    whole.sample()
    phases = {}
    started = int(time.time())
    deadline = time.monotonic() + MAX_RUN_SECONDS
    previous = prior_active
    for phase in STAGES:
        observe_guest(config, restored, env)
        recovery.sf(driver, private=True)
        require(recovery.sha(driver) == driver_sha, "phase driver changed")
        sampler = FilesystemSampler(paths)

        def sample() -> None:
            whole.sample()
            sampler.sample()

        run_phase(driver, phase, env, sample, deadline)
        after, after_db, after_wal = postgres_observation(env)
        sample()
        require(after_db == db_path and after_wal == wal_path, "PostgreSQL mount mapping changed")
        require_postgres_continuity(previous, after)
        require(migration_rows(after["migrations"]) == expect, "resulting PostgreSQL migration list differs")
        if phase in {"startup", "retry"}:
            app_health(candidate, env)
        phases[phase] = {
            **sampler.report(),
            "database_bytes_before": previous["database_bytes"],
            "database_bytes_after": after["database_bytes"],
            "wal_inserted_bytes": after["wal_bytes"] - previous["wal_bytes"],
            "observed_temp_bytes": after["temp_bytes"] - previous["temp_bytes"],
            "observed_temp_files": after["temp_files"] - previous["temp_files"],
        }
        previous = after
    observe_guest(config, restored, env)
    tag_at_end = command(["docker", "image", "inspect", "--format", "{{.Id}}", binding["candidate_image_tag"]], env)
    require(tag_at_end == observed_image, "candidate image tag changed")
    recovery.sf(driver, private=True)
    require(
        (manifest, snapshot, restored, driver_sha) == (
            recovery.read_json(manifest_path, private=True), recovery.read_json(snapshot_path, private=True),
            recovery.read_json(receipt_path, private=True), recovery.sha(driver),
        ),
        "migration peak inputs changed",
    )
    return {
        "schema": 1,
        "type": "sub2api-migration-peak-observation",
        "status": "observed_only",
        "started_at": started,
        "completed_at": int(time.time()),
        "binding": binding,
        "driver_sha256": driver_sha,
        "postgres_image_id": prior_active["image_id"],
        "postgres_version_num": prior_active["server_version_num"],
        "postgres_settings_sha256": digest(canonical_json(prior_active["settings"])),
        "overall": whole.report(),
        "phases": phases,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("manifest", "snapshot", "guest-receipt", "driver", "output"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--candidate-image", required=True)
    args = parser.parse_args()
    try:
        parent = args.output.parent
        recovery.sd(parent)
        require(not args.output.exists() and not args.output.is_symlink(), "measurement output already exists")
        result = observe_run(args.manifest, args.snapshot, args.guest_receipt, args.driver, args.candidate_image)
        recovery.private_write(args.output, canonical_json(result) + b"\n")
    except MeasurementError as error:
        print(str(error), file=sys.stderr)
        return 1
    except (OSError, ValueError, KeyError, TypeError, RuntimeError, subprocess.SubprocessError) as error:
        print(f"migration peak measurement blocked ({type(error).__name__})", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
