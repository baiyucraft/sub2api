from copy import deepcopy
from pathlib import Path
import shutil
import subprocess
from types import SimpleNamespace

import pytest

from release import vm_migration_capacity as worker


PROBE = "sub2api_v2_" + "a" * 24
OWNER = "probe_owner"
CONTAINER = "c" * 64
ORIGINAL_OID = 17000
GROWTH_OID = 2147483700
BASE_ROWS = {"users": 9, "redeem_codes": 8, "extra_cost_entries": 7, "activity_draw_requests": 6}
GROWN_ROWS = {"users": 1033, "redeem_codes": 1032, "extra_cost_entries": 1031, "activity_draw_requests": 4102}
VALIDATOR = Path(worker.__file__).with_name("vm-validate.sh")


@pytest.mark.parametrize("reported", [BASE_ROWS, GROWN_ROWS, {**BASE_ROWS, "users": 10}])
def test_growth_seed_requires_exact_restored_counts_before_a_single_transaction(monkeypatch, reported):
    calls = []
    counts = iter((reported, GROWN_ROWS))

    def count(container, database):
        assert (container, database) == (CONTAINER, PROBE)
        return next(counts)

    monkeypatch.setattr(worker, "workload_counts", count)
    monkeypatch.setattr(worker, "command", lambda *args: calls.append(args))
    if reported != BASE_ROWS:
        with pytest.raises(worker.MeasurementError, match="restored workload"):
            worker.prepare_growth(CONTAINER, PROBE, OWNER, GROWTH_OID, {}, BASE_ROWS)
        assert not calls
        return
    assert worker.prepare_growth(CONTAINER, PROBE, OWNER, GROWTH_OID, {"318_sample.sql": "d" * 64}, BASE_ROWS) == GROWN_ROWS
    assert len(calls) == 1 and calls[0][4] == CONTAINER and calls[0][-2] == PROBE
    sql = calls[0][-1]
    assert sql.index("BEGIN;") < sql.index("SET LOCAL ROLE") < sql.index("LOCK TABLE")
    assert sql.index("pg_get_userbyid(datdba) = current_user") < sql.index("growth restored baseline changed")
    assert sql.index("growth restored baseline changed") < sql.index("INSERT INTO")
    assert "318_sample.sql" in sql and str(GROWTH_OID) in sql
    assert "SELECT id, 'recharge_draw'" in sql and "FROM added_users" in sql
    assert "999999999999.99999999, 'disabled'" in sql
    assert "UPDATE public." not in sql and sql.count("INSERT INTO public.") == 4
    assert sql.index("growth workload counts changed") < sql.index("COMMIT;")


@pytest.mark.parametrize("database,owner,oid", [(PROBE, "invalid-owner", GROWTH_OID), ("sub2api_dev", OWNER, GROWTH_OID),
                                               (PROBE, OWNER, 0)])
def test_seed_rejects_unsafe_target_before_connecting(monkeypatch, database, owner, oid):
    monkeypatch.setattr(worker, "workload_counts", lambda *args: pytest.fail("unexpected connection"))
    with pytest.raises(worker.MeasurementError, match="probe identity"):
        worker.prepare_growth(CONTAINER, database, owner, oid, {}, BASE_ROWS)


@pytest.fixture
def measurement(tmp_path, monkeypatch):
    args = SimpleNamespace(state=tmp_path, container=CONTAINER, database=PROBE, candidate="sha256:" + "b" * 64,
                           original_oid=ORIGINAL_OID, probe_oid=GROWTH_OID, archive_sha="e" * 64, dump_sha="f" * 64)
    args.manifest, args.snapshot, args.plan, args.growth_base = [tmp_path / name for name in ("m", "s", "p", "base")]
    manifest = {"created_at": 100, "expires_at": 1000, "production_snapshot_sha256": "a" * 64}
    snapshot = {}
    plan = {"catalog_sha256": "b" * 64, "checksum_policy_sha256": "c" * 64}
    old = {f"{number:03d}_old.sql": "d" * 64 for number in range(369)}
    pending = [{"filename": f"{number}_new.sql", "checksum": "e" * 64} for number in range(319, 330)]
    applied = {**old, **worker.migration_rows(pending)}
    before = {"database_oid": GROWTH_OID, "database_name": PROBE, "database_bytes": 100,
              "postmaster_started": 1, "system_identifier": "1", "container_started": 2, "data_directory": "/pg",
              "server_version_num": 180007, "stats_reset": None, "settings": {}, "image_id": "sha256:" + "1" * 64,
              "usage_logs_filenode": 12, "usage_logs_heap_bytes": 10, "wal_bytes": 20, "temp_bytes": 0,
              "migrations": [{"filename": name, "checksum": sha} for name, sha in old.items()]}
    after = {**before, "database_bytes": 120, "wal_bytes": 25, "temp_bytes": 4,
             "migrations": [{"filename": name, "checksum": sha} for name, sha in applied.items()]}
    base = {"schema": 1, "completed": True, "measurement_source": "isolated_production_restore",
            "production_snapshot_sha256": manifest["production_snapshot_sha256"], **plan,
            "candidate_image_id": args.candidate, "pending": pending, "recovery_archive_sha256": args.archive_sha,
            "postgres_dump_sha256": args.dump_sha, "postgres_settings_sha256": worker.settings_digest(before),
            "existing_count": 369, "applied_count": 380, "replay_verified": True, "completed_at": 150,
            "workload_rows_before": deepcopy(BASE_ROWS)}
    workload = [GROWN_ROWS, GROWN_ROWS]
    fake_objects = {args.manifest: manifest, args.snapshot: snapshot, args.plan: plan, args.growth_base: base}
    monkeypatch.setattr(worker, "read_object", fake_objects.__getitem__)
    monkeypatch.setattr(worker, "load_context", lambda _: (manifest, snapshot, plan, old, applied, pending))
    monkeypatch.setattr(worker, "resolve_container", lambda expected: expected)
    monkeypatch.setattr(worker, "workload_counts", lambda *_, migrated=False: workload[int(migrated)])
    observations = iter((before, after))
    monkeypatch.setattr(worker, "observe", lambda *_: (next(observations), {}))
    fake_sampler = SimpleNamespace(identities={}, count=3, largest_gap_ms=200, sample=lambda: None,
                                   peaks={"data": 20, "database": 20, "wal": 4, "temp": 3})
    monkeypatch.setattr(worker, "Sampler", lambda _: fake_sampler)
    monkeypatch.setattr(worker.time, "time", lambda: 160)
    monkeypatch.setattr(worker.time, "sleep", lambda _: (tmp_path / "migration-capacity-finish").touch())
    return args, before, after, base, workload


def test_growth_observation_reports_actual_augmented_counts(measurement):
    args, _, _, _, _ = measurement
    result = worker.measure(args)
    assert result["schema"] == 1 and result["measurement_source"] == "isolated_production_restore_with_growth"
    assert result["workload_rows_before"] == GROWN_ROWS
    assert result["existing_count"] == 369 and result["applied_count"] == 380 and result["replay_verified"] is True
    assert result["wal_generated_bytes"] == 5 and result["temp_generated_bytes"] == 4
    assert "growth_trial" not in result


@pytest.mark.parametrize("failure", ["same_oid", "wrong_oid", "wrong_dump", "wrong_settings", "time", "pre_count",
                                     "post_count", "pre_history", "post_history"])
def test_growth_observation_rejects_an_unbound_or_unfinished_trial(measurement, failure):
    args, before, after, base, workload = measurement
    if failure == "same_oid":
        args.original_oid = args.probe_oid
    elif failure == "wrong_oid":
        before["database_oid"] = ORIGINAL_OID
    elif failure == "wrong_dump":
        base["postgres_dump_sha256"] = "0" * 64
    elif failure == "wrong_settings":
        base["postgres_settings_sha256"] = "0" * 64
    elif failure == "time":
        base["completed_at"] = 161
    elif failure == "pre_count":
        workload[0] = BASE_ROWS
    elif failure == "post_count":
        workload[1] = BASE_ROWS
    elif failure == "pre_history":
        before["migrations"] = []
    else:
        after["migrations"] = before["migrations"]
    with pytest.raises(worker.MeasurementError):
        worker.measure(args)


def test_gate_switches_databases_only_after_ordinary_integration_and_checks_second_plan():
    shell = VALIDATOR.read_text(encoding="utf-8")
    body = shell[shell.index("  run_capacity_growth_trial() {"):shell.index("  mark_v2_stage candidate_archive")]
    sequence = ("sha256sum", "capacity_probe_identity", 'docker stop --time 45 "$probe_app_id"',
                'docker rm -v "$probe_app_id"', 'drop_capacity_probe_database "$original_oid"',
                "probe_database_oid=$growth_oid", "CREATE DATABASE", 'restore_probe_database "$probe_db" "$probe_role"',
                '--prepare-growth "$database_owner"', "--migration-plan-json", ".[0] == .[1]",
                "/migration-capacity-ready", "--migration-apply-plan-json", "length) == 380", '>"$growth_state/replay.log"',
                "start_growth_candidate", "/migration-capacity-finish", 'wait "$migration_capacity_pid"', '[[ $growth_within_budget == true ]]',
                "growth_trial:$growth[0]", 'drop_capacity_probe_database "$probe_database_oid"')
    offset = 0
    for step in sequence:
        offset = body.index(step, offset) + len(step)
    assert shell.index("  integration_verified=true", shell.index("migration_capacity_complete")) < shell.index(body)
    assert 'if [[ $migration_capacity_evidence != /dev/null ]]; then' in body
    assert "dropdb --force" not in body


@pytest.mark.parametrize("outcome,receipt,admitted", [(0, "verified", "combined"), (1, "measurement_unavailable", "original"),
                                                      (2, "exceeds_256_mib", "original"),
                                                      (3, "candidate_unhealthy", None)])
def test_failed_or_over_budget_trial_keeps_first_observation(tmp_path, outcome, receipt, admitted):
    bash = shutil.which("bash")
    if bash is None:
        pytest.skip("Bash required")
    shell = VALIDATOR.read_text(encoding="utf-8")
    block = shell[shell.index("  if [[ $migration_capacity_evidence != /dev/null ]]; then"):
                  shell.index("  mark_v2_stage candidate_archive")]
    fixture = r'''
set -eu
state_dir=$1
trial_status=$2
migration_capacity_evidence=original
migration_capacity_pid=
probe_database_identity_required=false
probe_database_created=true
growth_probe_started=false
probe_app_created=false
probe_database_oid=314
mark_v2_stage() { :; }
docker() { printf '%s\n' "$*" >>"$state_dir/lifecycle"; }
drop_capacity_probe_database() { [[ $1 == 314 ]]; }
run_capacity_growth_trial() {
  probe_database_identity_required=true
  growth_probe_started=true
  if [[ $trial_status == 0 ]]; then migration_capacity_evidence=combined; fi
  if [[ $trial_status == 3 ]]; then probe_app_created=true; probe_app_id=owned; fi
  return "$trial_status"
}
'''
    proc = subprocess.run([bash, "--noprofile", "--norc", "-c",
                           fixture + block + '\nprintf "%s %s\\n" "$migration_capacity_evidence" "$probe_database_created"\n',
                           "fixture", tmp_path.as_posix(), str(outcome)],
                          capture_output=True, text=True, timeout=15, check=False)
    if outcome == 3:
        assert proc.returncode == 1 and not proc.stdout.strip(), proc.stderr
        assert (tmp_path / "lifecycle").read_text().splitlines() == ["stop --time 45 owned", "rm -v owned"]
    else:
        assert proc.returncode == 0, proc.stderr
        assert proc.stdout.strip() == f"{admitted} false"
    assert (tmp_path / "migration-capacity-growth-disposition").read_text().strip() == receipt


@pytest.mark.parametrize("result,success", [("DROP DATABASE\nt", True), ("t", True), ("f", False)])
def test_drop_checks_name_oid_role_and_connections_in_postgres(result, success):
    bash = shutil.which("bash")
    if bash is None:
        pytest.skip("Bash required")
    shell = VALIDATOR.read_text(encoding="utf-8")
    function = shell[shell.index("drop_capacity_probe_database() {"):shell.index("# All images and commands")]
    fixture = r'''
probe_db=$1
database_owner=$2
mock_result=$3
capacity_probe_psql() {
  [[ $1 == postgres ]] || return 99
  cat >&2
  printf '%s\n' "$mock_result"
}
'''
    proc = subprocess.run([bash, "--noprofile", "--norc", "-c",
                           fixture + function + '\ndrop_capacity_probe_database "$4"\n',
                           "fixture", PROBE, OWNER, result, str(GROWTH_OID)],
                          capture_output=True, text=True, timeout=15, check=False)
    assert (proc.returncode == 0) is success
    assert f"datname = '{PROBE}' AND oid = {GROWTH_OID} AND pg_get_userbyid(datdba) = '{OWNER}'" in proc.stderr
    assert f"pg_stat_activity WHERE datid = {GROWTH_OID}" in proc.stderr
    assert f"pg_prepared_xacts WHERE database = '{PROBE}'" in proc.stderr
    assert r"\gexec" in proc.stderr and "FORCE" not in proc.stderr


@pytest.mark.parametrize("problem", ["ok", "image", "health", "port", "http", "create"])
def test_growth_start_requires_owned_healthy_candidate_and_loopback(problem):
    bash = shutil.which("bash")
    if bash is None:
        pytest.skip("Bash required")
    shell = VALIDATOR.read_text(encoding="utf-8")
    function = shell[shell.index("  start_growth_candidate() {"):shell.index("  run_capacity_growth_trial() {")]
    fixture = r'''
set -eu
problem=$1
probe_app=isolated
probe_network=isolated_net
probe_connection_env=/tmp/config
candidate_probe_options=(-e SUB2API_RELEASE_MODE=downtime)
probe_dir=/tmp/fixture
probe_app_created=false
candidate_image_id=sha256:sample
id=$(printf '%064d' 1)
docker() {
  case "$1" in
    create)
      [[ $problem != create && "$*" == *"--name isolated --network=isolated_net --env-file /tmp/config"* &&
         "$*" == *"SUB2API_RELEASE_MODE=downtime"* && "$*" == *"-p 127.0.0.1::8080"* ]] || return 1
      echo "$id" ;;
    inspect)
      [[ $4 == "$id" ]] || return 1
      if [[ $3 == '{{.Image}}' ]]; then
        if [[ $problem == image ]]; then echo other; else echo "$candidate_image_id"; fi
      elif [[ $3 == '{{.State.Health.Status}}' ]]; then
        if [[ $problem == health ]]; then echo unhealthy; else echo healthy; fi
      else return 1
      fi ;;
    start) [[ $2 == "$id" ]] ;;
    port)
      [[ $2 == "$id" && $3 == 8080/tcp ]] || return 1
      if [[ $problem == port ]]; then echo 0.0.0.0:12222; else echo 127.0.0.1:12222; fi ;;
    *) return 1 ;;
  esac
}
curl() {
  [[ "${!#}" == http://127.0.0.1:12222/health ]] || return 1
  if [[ $problem == http ]]; then echo 503; else echo 200; fi
}
'''
    proc = subprocess.run([bash, "--noprofile", "--norc", "-c",
                           fixture + function + '\nif start_growth_candidate; then echo "$probe_app_created"; else exit 3; fi\n',
                           "fixture", problem], capture_output=True, text=True, timeout=15, check=False)
    assert proc.returncode == (0 if problem == "ok" else 3), proc.stderr
    if problem == "ok":
        assert proc.stdout.strip() == "true"
