from copy import deepcopy
import json
from pathlib import Path, PurePosixPath
import shutil
import subprocess
from types import SimpleNamespace

import pytest

from release import vm_migration_capacity as vm_capacity
from release.production_snapshot import snapshot_sha256


OLD = "sha256:" + "1" * 64
CANDIDATE = "sha256:" + "2" * 64


@pytest.fixture
def release_inputs():
    old = [{"filename": f"{index:04d}_old.sql", "checksum": "a" * 64} for index in range(369)]
    pending = [{"filename": f"{number}_new.sql", "checksum": "b" * 64, "status": "pending", "non_transactional": False}
               for number in range(319, 330)]
    snapshot = {"current_image_id": OLD, "production_current_commit_sha": "9" * 40, "schema_migrations": old}
    manifest = {"schema": 2, "profile": "301", "deployment_mode": "downtime", "recovery_gate": {"mode": "full"},
                "production_snapshot_sha256": snapshot_sha256(snapshot), "production_current_image_id": OLD,
                "catalog_sha256": "c" * 64, "checksum_policy_sha256": "d" * 64}
    plan = {"existing": old, "pending": pending, "existing_checksums_verified": True, "unknown": [], "conflicts": [],
            "catalog_sha256": manifest["catalog_sha256"], "checksum_policy_sha256": manifest["checksum_policy_sha256"]}
    return manifest, snapshot, plan


def test_exact_upgrade_plan_bound_to_production_snapshot(release_inputs):
    old, new, pending = vm_capacity.bind(*release_inputs, CANDIDATE)
    assert len(old) == 369 and len(new) == 380
    assert all(new[filename] == checksum for filename, checksum in old.items())
    assert pending[0] == {"filename": "319_new.sql", "checksum": "b" * 64}


@pytest.mark.parametrize("tamper", ["snapshot", "catalog", "profile", "partial", "nontransactional", "online", "image"])
def test_rejects_inputs_outside_signed_measurement_scope(release_inputs, tamper):
    manifest, snapshot, plan = release_inputs
    candidate = CANDIDATE
    if tamper == "snapshot":
        snapshot["schema_migrations"][0]["checksum"] = "3" * 64
    elif tamper == "catalog":
        plan["catalog_sha256"] = "3" * 64
    elif tamper == "profile":
        manifest["profile"] = "300"
    elif tamper == "partial":
        plan["pending"].pop()
    elif tamper == "nontransactional":
        plan["pending"][0]["non_transactional"] = True
    elif tamper == "online":
        manifest["deployment_mode"] = "blue-green"
    else:
        candidate = OLD
    with pytest.raises(ValueError):
        vm_capacity.bind(manifest, snapshot, plan, candidate)


def test_counts_deduplicated_filesystem_low_water_and_allocation_peaks(tmp_path, monkeypatch):
    paths = {role: tmp_path / role for role in ("data", "database", "wal", "temp")}
    for path in paths.values():
        path.mkdir()
    free_blocks = iter((100, 88, 98))
    allocations = iter((200, 100, 0, 208, 104, 16, 220, 100, 0))
    times = iter((0, 200_000_000, 401_000_000))

    def space(path):
        assert path == paths["data"]
        return SimpleNamespace(f_bavail=next(free_blocks), f_frsize=4096, f_favail=200)

    monkeypatch.setattr(vm_capacity.os, "statvfs", space, raising=False)
    monkeypatch.setattr(vm_capacity, "allocated_files", lambda *args, **kwargs: next(allocations))
    monkeypatch.setattr(vm_capacity.time, "monotonic_ns", lambda: next(times))
    sampler = vm_capacity.Sampler(paths)
    for _ in range(3):
        sampler.sample()
    assert sampler.peaks == {"data": 12 * 4096, "database": 20, "wal": 4, "temp": 16}
    assert sampler.count == 3 and sampler.largest_gap_ms == 201


def test_database_oid_is_serialized_as_a_json_integer():
    # PostgreSQL's JSON conversion serializes an uncast oid as a string.
    assert "'database_oid', (SELECT oid::bigint FROM pg_database" in vm_capacity.POSTGRES_SQL


@pytest.mark.skipif(not shutil.which("jq"), reason="jq required for Gate construction")
def test_gate_passes_only_watermark_to_jq(tmp_path):
    shell = Path(vm_capacity.__file__).with_name("vm-validate.sh").read_text(encoding="utf-8")
    fragment = shell.split("required_query_64=$(jq -ecs '", 1)[1].split("' \"$state_dir/plan-before.json\"", 1)[0]
    plan = tmp_path / "plan-before.json"
    plan.write_text(json.dumps({"catalog": ["a" * 140000], "database_high_watermark": "318_sample.sql"}))
    result = subprocess.run(["jq", "-ecs", fragment, str(plan)], capture_output=True, check=True)
    assert json.loads(result.stdout) == {"database_high_watermark": "318_sample.sql"}
    plan.write_text("{}\n{}\n")
    assert subprocess.run(["jq", "-ecs", fragment, str(plan)], capture_output=True).returncode != 0


def test_rejects_cross_device_mounts_and_sampling_gaps(tmp_path, monkeypatch):
    paths = {role: tmp_path / role for role in ("data", "database", "wal", "temp")}
    monkeypatch.setattr(vm_capacity, "directory_identity", lambda path: (1 if path == paths["wal"] else 2, 7))
    with pytest.raises(ValueError, match="split VM PostgreSQL"):
        vm_capacity.Sampler(paths)
    monkeypatch.setattr(vm_capacity, "directory_identity", lambda path: (1, 7))
    monkeypatch.setattr(vm_capacity.os, "statvfs", lambda _: SimpleNamespace(f_bavail=100, f_frsize=4096, f_favail=3),
                        raising=False)
    monkeypatch.setattr(vm_capacity, "allocated_files", lambda *args, **kwargs: 0)
    times = iter((0, 2_000_001_000))
    monkeypatch.setattr(vm_capacity.time, "monotonic_ns", lambda: next(times))
    sampler = vm_capacity.Sampler(paths)
    sampler.sample()
    with pytest.raises(ValueError, match="sampling gap"):
        sampler.sample()


def test_cancelled_measurement_waits_for_current_command_without_starting_another(monkeypatch):
    started = []

    def run(*args, **kwargs):
        started.append(args[0])
        monkeypatch.setattr(vm_capacity, "stop_requested", True)
        return SimpleNamespace(returncode=0, stdout=b"ok")

    monkeypatch.setattr(vm_capacity.subprocess, "run", run)
    with pytest.raises(vm_capacity.MeasurementError, match="stopped"):
        vm_capacity.command("one")
    with pytest.raises(vm_capacity.MeasurementError, match="stopped"):
        vm_capacity.command("two")
    assert started == [("one",)]


@pytest.mark.parametrize("unexpected", ["wallet_ledger_opening_balances", "usage_export_tasks", "users", None])
def test_workload_counts_require_existing_inputs_and_absent_new_tables(monkeypatch, unexpected):
    present = dict.fromkeys(vm_capacity.WORKLOAD_TABLES, "r")
    expected = dict.fromkeys(vm_capacity.WORKLOAD_TABLES, 10)
    if unexpected:
        present[unexpected] = "v"

    def query(container, database, sql):
        if "pg_class" in sql:
            assert all(name in sql for name in vm_capacity.NEW_TABLES)
            return present
        assert not unexpected
        assert all(f"FROM public.{name}" in sql for name in expected)
        return expected

    monkeypatch.setattr(vm_capacity, "query", query)
    if unexpected:
        with pytest.raises(ValueError, match="unexpected workload tables"):
            vm_capacity.workload_counts("pg", "probe")
    else:
        assert vm_capacity.workload_counts("pg", "probe") == expected


def test_mount_prefers_tip_and_refuses_ambiguous_source(tmp_path, monkeypatch):
    # PurePosixPath is used for container paths, even with a Windows test runner.
    class LinuxHostPath(PurePosixPath):
        def is_dir(self):
            return True

        def resolve(self, strict=False):
            return self

    monkeypatch.setattr(vm_capacity, "Path", LinuxHostPath)
    data = {"Destination": "/pg", "Source": "/data", "Type": "bind", "RW": True}
    wal = {"Destination": "/pg/pg_wal", "Source": "/wal", "Type": "volume", "RW": True}
    assert vm_capacity.mounted_path(PurePosixPath("/pg/pg_wal"), [data, wal]) == PurePosixPath("/wal")
    with pytest.raises(ValueError, match="ambiguous"):
        vm_capacity.mounted_path(PurePosixPath("/pg/pg_wal"), [data, wal, deepcopy(wal)])


@pytest.mark.parametrize("issue", ["split_tablespace", "role_override", "wrong_inode", None])
def test_storage_layout_requires_host_container_identity(tmp_path, monkeypatch, issue):
    pg = {"Id": "pg", "Image": OLD, "State": {"Running": True, "StartedAt": "stamp"}, "Mounts": []}
    settings = dict.fromkeys(vm_capacity.STORAGE_SETTINGS, "")
    observed = {"database_name": "test", "in_recovery": False, "external_tablespaces": 0, "setting_overrides": False,
                "settings": settings, "data_directory": "/pg", "database_oid": 42}
    paths = {"data": tmp_path / "pg", "wal": tmp_path / "wal", "temp": tmp_path / "pg" / "base",
             "database": tmp_path / "pg" / "base" / "42"}
    if issue == "split_tablespace":
        observed["external_tablespaces"] = 1
    if issue == "role_override":
        observed["setting_overrides"] = True

    def command(*args):
        if args[1:3] == ("container", "inspect"):
            return json.dumps([pg]).encode()
        if "readlink" in args:
            return b"/wal\n"
        assert args[-4:] == ("/pg", "/wal", "/pg/base", "/pg/base/42")
        inode = "3" if issue == "wrong_inode" else "2"
        return ("1:2\n" * 3 + f"1:{inode}\n").encode()

    monkeypatch.setattr(vm_capacity, "command", command)
    monkeypatch.setattr(vm_capacity, "query", lambda *args: observed)
    monkeypatch.setattr(vm_capacity, "mounted_path", lambda path, _: {"/pg": paths["data"], "/wal": paths["wal"],
                                                                 "/pg/base": paths["temp"]}[str(path)])
    monkeypatch.setattr(vm_capacity, "directory_identity", lambda path: (1, 2))
    if issue:
        with pytest.raises(ValueError):
            vm_capacity.observe("pg", "test")
    else:
        state, storage = vm_capacity.observe("pg", "test")
        assert storage == paths and state["container_started"] == "stamp"


@pytest.mark.parametrize("key,value", [("postmaster_started", 8), ("wal_bytes", 0), ("temp_bytes", 0),
                                        ("usage_logs_filenode", 1), ("stats_reset", "changed"),
                                        ("migrations", [{"filename": "000_old.sql", "checksum": "c"}])])
def test_rejects_changed_postgres_identity_or_migration_history(key, value):
    before = {"database_oid": 1, "database_name": "probe", "postmaster_started": 7, "system_identifier": "123",
              "container_started": "first", "data_directory": "/pg", "server_version_num": 180007,
              "stats_reset": None, "settings": {}, "image_id": OLD, "usage_logs_filenode": 42,
              "wal_bytes": 70, "temp_bytes": 80, "migrations": [{"filename": "000_old.sql", "checksum": "a"}]}
    after = deepcopy(before)
    after["migrations"].append({"filename": "001_new.sql", "checksum": "b"})
    vm_capacity.assess(before, after, {"000_old.sql": "a"}, {"000_old.sql": "a", "001_new.sql": "b"})
    after[key] = value
    with pytest.raises(ValueError):
        vm_capacity.assess(before, after, {"000_old.sql": "a"}, {"000_old.sql": "a", "001_new.sql": "b"})


def test_vm_gate_waits_for_measurement_after_replay_and_health_before_signing():
    validator = (Path(vm_capacity.__file__).parent / "vm-validate.sh").read_text(encoding="utf-8")
    prepare = validator.index("mark_v2_stage migration_capacity_prepare")
    apply = validator.index("mark_v2_stage migration_apply", prepare)
    replay = validator.index("mark_v2_stage migration_capacity_replay", apply)
    health = validator.index("mark_v2_stage candidate_health", replay)
    finish = validator.index("mark_v2_stage migration_capacity_complete", health)
    completion = validator.index('wait "$migration_capacity_pid"', finish)
    gate = validator.index(".evidence.migration_capacity = $capacity[0]", completion)
    assert gate < validator.index('/usr/local/libexec/sub2api-sign-gate "$output_dir/gate.json"', gate)


@pytest.mark.parametrize("outcome,disposition", [
    ("failed_before", "measurement_unavailable_before_migration"),
    ("failed_after", "measurement_unavailable_after_migration"),
    ("oversize", "exceeds_256_mib"),
    ("within", ""),
])
def test_unavailable_measurement_preserves_ordinary_gate(tmp_path, outcome, disposition):
    bash = shutil.which("bash") or "C:/Program Files/Git/bin/bash.exe"
    if not Path(bash).is_file():
        pytest.skip("Bash required")
    validator = (Path(vm_capacity.__file__).parent / "vm-validate.sh").read_text(encoding="utf-8")
    receipt = validator.split("  record_capacity_disposition() {\n", 1)[1].split("  cleanup_v2() {", 1)[0]
    if outcome == "failed_before":
        branch = validator.split('      if [[ ! -f $state_dir/migration-capacity-ready ]]', 1)[1].split(
            "\n    fi\n  fi\n  mark_v2_stage migration_apply", 1)[0]
        branch = "if [[ ! -f $state_dir/migration-capacity-ready ]]" + branch
    else:
        branch = validator.split("    mark_v2_stage migration_capacity_complete\n", 1)[1].split(
            "\n  fi\n  integration_verified=true", 1)[0]
    commands = r'''set -Eeuo pipefail
state_dir=$1
outcome=$2
migration_capacity_evidence=/dev/null
if [[ $outcome == failed_before || $outcome == failed_after ]]; then
  (exit 9) &
else
  printf '{}\n' > "$state_dir/migration-capacity.json"
  stat() { printf '0:0:400:1\n'; }
  jq() { if [[ $outcome == within ]]; then printf 'true\n'; else printf 'false\n'; fi; }
  (exit 0) &
fi
migration_capacity_pid=$!
'''
    script = commands + "record_capacity_disposition() {\n" + receipt + branch
    script += '\nprintf "%s\n" "$migration_capacity_evidence"\n'
    result = subprocess.run([bash, "--noprofile", "--norc", "-c", script, "fixture", tmp_path.as_posix(), outcome],
                            text=True, capture_output=True, timeout=10)
    assert result.returncode == 0, result.stderr
    recorded = tmp_path / "migration-capacity-disposition"
    if disposition:
        assert result.stdout.strip() == "/dev/null"
        assert recorded.read_text().strip() == disposition
    else:
        assert result.stdout.strip() == (tmp_path / "migration-capacity.json").as_posix()
        assert not recorded.exists()
