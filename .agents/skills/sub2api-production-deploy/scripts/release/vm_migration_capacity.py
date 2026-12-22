"""Measure the legacy-to-301 migration in the VM Gate's disposable database."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import signal
import stat
import subprocess
import sys
import time


PG_CONTAINER = "sub2api-postgres"
SAMPLE_SECONDS = 0.2
MAX_GAP_MS = 2000
MAX_RUN_SECONDS = 1800
SQL_TIMEOUT = 30
stop_requested = False
WORKLOAD_TABLES = ("activity_draw_requests", "extra_cost_entries", "redeem_codes", "users")
NEW_TABLES = (
    "affiliate_ledger", "cash_ledger", "cost_ledger", "refund_receivables", "subscription_ledger",
    "usage_billing_settlements", "usage_cost_ledger_revisions", "usage_export_tasks",
    "wallet_ledger", "wallet_ledger_opening_balances",
)


class MeasurementError(ValueError):
    pass


def require(condition: bool, reason: str) -> None:
    if not condition:
        raise MeasurementError(reason)


def canonical(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def digest(value: object) -> str:
    return hashlib.sha256(canonical(value)).hexdigest()


def settings_digest(observed: dict) -> str:
    return digest({key: observed[key] for key in ("server_version_num", "settings")})


def read_object(path: Path) -> dict:
    info = path.lstat()
    require(stat.S_ISREG(info.st_mode) and info.st_uid == 0 and info.st_nlink == 1
            and not info.st_mode & 0o022 and 0 < info.st_size <= 1024 * 1024,
            "invalid VM measurement input")
    value = json.loads(path.read_bytes())
    require(isinstance(value, dict), "invalid VM measurement object")
    return value


def command(*args: str) -> bytes:
    require(not stop_requested, "VM migration measurement stopped")
    result = subprocess.run(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, timeout=SQL_TIMEOUT, check=False)
    require(not stop_requested, "VM migration measurement stopped")
    require(result.returncode == 0 and 0 < len(result.stdout) <= 1024 * 1024,
            "VM measurement command failed")
    return result.stdout


def query(container: str, database: str, sql: str):
    return json.loads(command(
        "docker", "exec", "-e", "PGOPTIONS=-c default_transaction_read_only=on -c statement_timeout=20000",
        container, "sh", "-c", 'exec psql -XwAt -v ON_ERROR_STOP=1 -U "${POSTGRES_USER:-postgres}" -d "$1" -c "$2"',
        "vm-migration-capacity", database, sql,
    ))


STORAGE_SETTINGS = (
    "block_size", "checkpoint_completion_target", "checkpoint_timeout", "default_tablespace", "full_page_writes",
    "maintenance_work_mem", "max_parallel_maintenance_workers", "max_wal_size", "max_worker_processes",
    "min_wal_size", "shared_buffers", "temp_file_limit", "temp_tablespaces", "wal_compression", "wal_level",
    "wal_log_hints", "wal_segment_size", "work_mem",
)
STORAGE_SETTINGS_SQL = ",".join(f"'{name}'" for name in STORAGE_SETTINGS)
POSTGRES_SQL = f"""
SELECT jsonb_build_object(
    'database_oid', (SELECT oid::bigint FROM pg_database WHERE datname = current_database()),
    'database_bytes', pg_database_size(current_database()),
    'database_name', current_database(),
    'data_directory', current_setting('data_directory'),
    'server_version_num', current_setting('server_version_num')::int,
    'postmaster_started', pg_postmaster_start_time(),
    'system_identifier', (SELECT system_identifier::text FROM pg_control_system()),
    'in_recovery', pg_is_in_recovery(),
    'external_tablespaces', (SELECT count(*) FROM pg_tablespace WHERE spcname NOT IN ('pg_default','pg_global')),
    'wal_bytes', pg_wal_lsn_diff(pg_current_wal_insert_lsn(), '0/0')::bigint,
    'temp_bytes', (SELECT temp_bytes FROM pg_stat_database WHERE datname = current_database()),
    'stats_reset', (SELECT stats_reset FROM pg_stat_database WHERE datname = current_database()),
    'usage_logs_filenode', pg_relation_filenode('public.usage_logs'),
    'usage_logs_heap_bytes', pg_relation_size('public.usage_logs'),
    'settings', (SELECT jsonb_object_agg(name, setting || coalesce(unit,''))
                 FROM pg_settings WHERE name IN ({STORAGE_SETTINGS_SQL})),
    'setting_overrides', EXISTS (
        SELECT 1 FROM pg_db_role_setting CROSS JOIN LATERAL unnest(setconfig) AS options(setting)
        WHERE (setdatabase = 0 OR setdatabase = (SELECT oid FROM pg_database WHERE datname = current_database()))
          AND split_part(setting, '=', 1) IN ({STORAGE_SETTINGS_SQL})),
    'migrations', (SELECT jsonb_agg(jsonb_build_object('filename', filename, 'checksum', checksum)
                       ORDER BY filename) FROM public.schema_migrations)
)
"""


def workload_counts(container: str, database: str) -> dict[str, int]:
    names = ",".join(f"'{name}'" for name in (*WORKLOAD_TABLES, *NEW_TABLES))
    present = query(container, database, f"""
        SELECT coalesce(jsonb_object_agg(relname, relkind), '{{}}'::jsonb) FROM pg_class
        JOIN pg_namespace ON pg_namespace.oid = pg_class.relnamespace
        WHERE nspname = 'public' AND relname IN ({names})
    """)
    require(present == dict.fromkeys(WORKLOAD_TABLES, "r"), "unexpected workload tables")
    items = ",".join(f"'{name}', (SELECT count(*) FROM public.{name})" for name in WORKLOAD_TABLES)
    return query(container, database, f"SELECT jsonb_build_object({items})")


def absolute_path(value: str) -> PurePosixPath:
    path = PurePosixPath(value)
    require(path.is_absolute() and str(path) == value and ".." not in path.parts, "unsafe VM measurement path")
    return path


def mounted_path(path: PurePosixPath, mounts: list[dict]) -> Path:
    matches = []
    for mount in mounts:
        target = absolute_path(mount["Destination"])
        if path.is_relative_to(target):
            matches.append((len(target.parts), mount, path.relative_to(target)))
    matches.sort(key=lambda match: match[0], reverse=True)
    require(bool(matches) and (len(matches) == 1 or matches[0][0] > matches[1][0]), "ambiguous VM database mount")
    _, mount, suffix = matches[0]
    require(mount["RW"] is True and mount["Type"] in {"bind", "volume"}, "unsupported VM database mount")
    host = Path(str(absolute_path(mount["Source"])), *suffix.parts)
    require(host.is_dir() and host.resolve(strict=True) == host, "unsafe VM database mount source")
    return host


def observe(container: str, database: str) -> tuple[dict, dict[str, Path]]:
    pg = json.loads(command("docker", "container", "inspect", PG_CONTAINER))
    require(len(pg) == 1, "missing VM PostgreSQL container")
    pg = pg[0]
    require(pg["Id"] == container and pg["State"]["Running"] is True, "VM PostgreSQL container identity changed")
    observed = query(container, database, POSTGRES_SQL)
    require(observed["database_name"] == database and observed["in_recovery"] is False
            and observed["external_tablespaces"] == 0 and observed["setting_overrides"] is False
            and observed["settings"].keys() == set(STORAGE_SETTINGS) and observed["settings"]["temp_tablespaces"] == ""
            and observed["settings"]["default_tablespace"] in {"", "pg_default"},
            "VM PostgreSQL storage is outside measurement scope")
    observed["container_started"] = pg["State"]["StartedAt"]
    observed["image_id"] = pg["Image"]
    data = absolute_path(observed["data_directory"])
    wal = absolute_path(command("docker", "exec", container, "readlink", "-f", str(data / "pg_wal")).decode().strip())
    base = data / "base"
    # Temp ordinals use pg_default/base/pgsql_tmp. Reject nested mounts in PGDATA
    # other than the resolved WAL root so no role can escape accounting.
    for mount in pg["Mounts"]:
        destination = absolute_path(mount["Destination"])
        require(destination == data or not destination.is_relative_to(data) or destination == wal,
                "unexpected nested VM PostgreSQL mount")
    paths = {"data": mounted_path(data, pg["Mounts"]), "wal": mounted_path(wal, pg["Mounts"]),
             "temp": mounted_path(base, pg["Mounts"])}
    require(paths["temp"] == paths["data"] / "base", "unexpected VM temporary allocation path")
    oid = observed["database_oid"]
    require(type(oid) is int and oid > 0, "invalid VM PostgreSQL database OID")
    paths["database"] = paths["temp"] / str(oid)
    guest_paths = (data, wal, base, base / str(oid))
    guest_identity = command("docker", "exec", container, "stat", "-Lc", "%d:%i", *(str(path) for path in guest_paths))
    host_identity = [f"{device}:{inode}" for device, inode in (directory_identity(path) for path in paths.values())]
    require(guest_identity.decode().splitlines() == host_identity, "VM database mount identity differs")
    return observed, paths


def directory_identity(path: Path) -> tuple[int, int]:
    info = path.lstat()
    require(stat.S_ISDIR(info.st_mode), "VM storage path was replaced")
    return info.st_dev, info.st_ino


def allocated_files(path: Path, *, optional: bool = False) -> int:
    try:
        require(stat.S_ISDIR(path.lstat().st_mode), "VM storage path was replaced")
        entries = os.scandir(path)
    except FileNotFoundError:
        if optional:
            return 0
        raise
    total = 0
    with entries:
        for entry in entries:
            try:
                info = entry.stat(follow_symlinks=False)
            except FileNotFoundError:
                continue
            if stat.S_ISREG(info.st_mode):
                total += info.st_blocks * 512
            elif optional:
                # A parallel query may use a shared short-lived spill directory.
                require(stat.S_ISDIR(info.st_mode), "unsupported VM temporary file")
                total += allocated_files(Path(entry.path), optional=True)
            else:
                require(stat.S_ISDIR(info.st_mode), "unsupported VM WAL file")
    return total


class Sampler:
    def __init__(self, paths: dict[str, Path]):
        self.paths = paths
        self.identities = {role: directory_identity(path) for role, path in paths.items()}
        require(len({identity[0] for identity in self.identities.values()}) == 1, "split VM PostgreSQL filesystems")
        self.count = 0
        self.last_ns = 0
        self.largest_gap_ms = 0
        self.baseline: dict[str, int] = {}
        self.peaks: dict[str, int] = {}

    def sample(self) -> None:
        for role, path in self.paths.items():
            require(directory_identity(path) == self.identities[role], "VM PostgreSQL storage changed")
        temp = self.paths["temp"] / "pgsql_tmp"
        try:
            require(directory_identity(temp)[0] == self.identities["temp"][0], "split VM temporary filesystem")
        except FileNotFoundError:
            pass
        # All roles are on one device. Read free blocks once to avoid counting
        # the same filesystem more than once. WAL and temp here are subsets.
        usage = os.statvfs(self.paths["data"])
        require(usage.f_bavail > 0 and usage.f_favail > 0 and usage.f_frsize > 0, "VM PostgreSQL filesystem exhausted")
        sample = {"data": -usage.f_bavail * usage.f_frsize, "database": allocated_files(self.paths["database"]),
                  "wal": allocated_files(self.paths["wal"]),
                  "temp": allocated_files(temp, optional=True)}
        now = time.monotonic_ns()
        if self.count == 0:
            self.baseline = sample
            self.peaks = {role: 0 for role in sample}
        else:
            gap_ms = (now - self.last_ns + 999_999) // 1_000_000
            self.largest_gap_ms = max(self.largest_gap_ms, gap_ms)
            require(gap_ms <= MAX_GAP_MS, "VM migration peak sampling gap")
            for role, value in sample.items():
                self.peaks[role] = max(self.peaks[role], value - self.baseline[role])
        self.count += 1
        self.last_ns = now


def migration_rows(rows: list[dict]) -> dict[str, str]:
    found = {item["filename"]: item["checksum"] for item in rows}
    require(len(found) == len(rows), "duplicate VM migration history")
    return found


def bind(manifest: dict, snapshot: dict, plan: dict, candidate: str) -> tuple[dict, dict, list]:
    snapshot_values = {key: snapshot[key] for key in ("current_image_id", "production_current_commit_sha", "schema_migrations")}
    snapshot_sha = hashlib.sha256(json.dumps(snapshot_values, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    require(manifest["schema"] == 2 and manifest["profile"] == "301" and manifest["deployment_mode"] == "downtime"
            and manifest["recovery_gate"]["mode"] == "full" and manifest["production_snapshot_sha256"] == snapshot_sha
            and manifest["production_current_image_id"] == snapshot["current_image_id"] != candidate
            and bool(re.fullmatch(r"sha256:[0-9a-f]{64}", candidate)), "VM migration input binding differs")
    old = migration_rows(snapshot["schema_migrations"])
    pending = plan["pending"]
    applied = migration_rows(pending)
    require(len(old) == 369 and not (old.keys() & applied.keys())
            and len(plan["existing"]) == 369 and plan["existing_checksums_verified"] is True
            and not plan["conflicts"] and not plan["unknown"]
            and plan["catalog_sha256"] == manifest["catalog_sha256"]
            and plan["checksum_policy_sha256"] == manifest["checksum_policy_sha256"]
            and [item["filename"][:4] for item in pending] == [f"{number}_" for number in range(319, 330)]
            and all(item["non_transactional"] is False and item["status"] == "pending" for item in pending),
            "unsupported VM migration measurement scope")
    return old, {**old, **applied}, [{"filename": item["filename"], "checksum": item["checksum"]} for item in pending]


def assess(before: dict, after: dict, old: dict, applied: dict) -> None:
    stable = ("database_oid", "database_name", "postmaster_started", "system_identifier", "container_started",
              "data_directory", "server_version_num", "stats_reset", "settings", "image_id", "usage_logs_filenode")
    require(bool(before["usage_logs_filenode"]) and all(before[key] == after[key] for key in stable),
            "VM PostgreSQL identity, statistics, settings or usage_logs filenode changed")
    require(all(type(before[key]) is int and type(after[key]) is int and 0 <= before[key] <= after[key]
                for key in ("wal_bytes", "temp_bytes")), "VM PostgreSQL storage counters reset")
    require(migration_rows(before["migrations"]) == old and migration_rows(after["migrations"]) == applied,
            "VM PostgreSQL migration history differs")


def measure(args: argparse.Namespace) -> dict:
    require(sys.platform.startswith("linux") and os.geteuid() == 0, "VM Linux root measurement required")
    state = args.state
    require(state.resolve(strict=True) == state and state.is_dir() and stat.S_IMODE(state.stat().st_mode) == 0o700
            and state.stat().st_uid == 0, "invalid VM measurement directory")
    ready, finish = state / "migration-capacity-ready", state / "migration-capacity-finish"
    output = state / "migration-capacity.json"
    require(not any(os.path.lexists(path) for path in (ready, finish, output)), "VM measurement files already present")
    require(re.fullmatch(r"sub2api_v2_[0-9a-f]{24}", args.database) is not None
            and all(re.fullmatch(r"[0-9a-f]{64}", value) for value in (args.archive_sha, args.dump_sha)),
            "invalid VM migration source identity")
    manifest, snapshot, plan = (read_object(path) for path in (args.manifest, args.snapshot, args.plan))
    old, applied, pending = bind(manifest, snapshot, plan, args.candidate)
    container = command("docker", "inspect", "-f", "{{.Id}}", PG_CONTAINER).decode().strip()
    require(re.fullmatch(r"[0-9a-f]{64}", container) is not None, "invalid VM PostgreSQL container")
    rows = workload_counts(container, args.database)
    require(rows.keys() == set(WORKLOAD_TABLES) and all(type(value) is int and value >= 0 for value in rows.values()),
            "invalid VM workload count")
    before, paths = observe(container, args.database)
    require(migration_rows(before["migrations"]) == old, "unexpected pre-migration VM history")
    sampler = Sampler(paths)
    started = int(time.time())
    require(manifest["created_at"] <= started < manifest["expires_at"], "VM migration measurement time window")
    deadline = time.monotonic() + MAX_RUN_SECONDS
    sampler.sample()
    ready.touch(mode=0o400, exist_ok=False)
    while not finish.is_file():
        require(not stop_requested, "VM migration measurement stopped")
        require(time.monotonic() < deadline, "VM migration measurement timed out")
        time.sleep(SAMPLE_SECONDS)
        sampler.sample()
    sampler.sample()
    completed = int(time.time())
    after, after_paths = observe(container, args.database)
    require(after_paths == paths and {role: directory_identity(path) for role, path in paths.items()} == sampler.identities,
            "VM PostgreSQL path mapping changed")
    assess(before, after, old, applied)
    require((manifest, snapshot, plan) == tuple(read_object(path) for path in (args.manifest, args.snapshot, args.plan)),
            "VM migration inputs changed while measuring")
    require(started <= completed < manifest["expires_at"] and sampler.count >= 3, "incomplete VM migration measurement")
    return {
        "schema": 1, "measurement_source": "isolated_production_restore", "completed": True,
        "production_snapshot_sha256": manifest["production_snapshot_sha256"], "catalog_sha256": plan["catalog_sha256"],
        "checksum_policy_sha256": plan["checksum_policy_sha256"], "candidate_image_id": args.candidate, "pending": pending,
        "recovery_archive_sha256": args.archive_sha, "postgres_dump_sha256": args.dump_sha,
        "postgres_settings_sha256": settings_digest(before), "workload_rows_before": rows,
        "started_at": started, "completed_at": completed, "existing_count": len(old), "applied_count": len(applied),
        "database_bytes_before": before["database_bytes"], "database_bytes_after": after["database_bytes"],
        "usage_logs_heap_bytes_before": before["usage_logs_heap_bytes"], "usage_logs_filenode_unchanged": True,
        "wal_generated_bytes": after["wal_bytes"] - before["wal_bytes"],
        "temp_generated_bytes": after["temp_bytes"] - before["temp_bytes"],
        "peak_data_growth_bytes": max(sampler.peaks["data"], sampler.peaks["database"]),
        "peak_wal_growth_bytes": sampler.peaks["wal"],
        "peak_temp_growth_bytes": sampler.peaks["temp"], "pgdata_wal_same_filesystem": True,
        "replay_verified": True, "sample_count": sampler.count, "largest_sample_gap_ms": sampler.largest_gap_ms,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("manifest", "snapshot", "plan", "state"):
        parser.add_argument(f"--{name}", type=Path, required=True)
    for name in ("database", "candidate", "archive-sha", "dump-sha"):
        parser.add_argument(f"--{name}", required=True)
    args = parser.parse_args()

    def stop(_signal, _frame):
        global stop_requested
        # Finish the current bounded subprocess before the shell drops the DB.
        stop_requested = True

    signal.signal(signal.SIGTERM, stop)
    try:
        result = measure(args)
        path = args.state / "migration-capacity.json"
        descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_WRONLY, 0o400)
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(canonical(result) + b"\n")
    except MeasurementError as error:
        print(str(error), file=sys.stderr)
        return 1
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
        print(f"VM migration capacity measurement failed ({type(error).__name__})", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
