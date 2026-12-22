from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from release import capacity, migration_peak as peak
from release.migration_planner import plan_migrations
from release.production_snapshot import snapshot_sha256


FIRST = "001_base.sql"
SECOND = "002_add_table.sql"
BASELINE = "6" * 40
TARGET = "7" * 40
OLD_IMAGE = "sha256:" + "1" * 64
NEW_IMAGE = "sha256:" + "2" * 64


@pytest.fixture
def release_inputs() -> tuple[dict, dict, dict]:
    catalog = [
        {"filename": FIRST, "checksum": "a" * 64, "non_transactional": False},
        {"filename": SECOND, "checksum": "b" * 64, "non_transactional": False},
    ]
    existing = [{"filename": FIRST, "checksum": "a" * 64}]
    plan = plan_migrations(catalog, existing)
    snapshot = {"current_image_id": OLD_IMAGE, "production_current_commit_sha": BASELINE,
                "schema_migrations": existing, "plan": plan}
    manifest = {"schema": 2, "deployment_mode": "downtime", "profile": "300", "version": "0.2.31-baiyu",
                "release_id": f"300-{TARGET[:12]}-1-aaaaaaaa", "commit_sha": TARGET,
                "production_current_image_id": OLD_IMAGE, "production_snapshot_sha256": snapshot_sha256(snapshot),
                "migration_catalog": catalog, "catalog_sha256": plan["catalog_sha256"],
                "checksum_policy_sha256": plan["checksum_policy_sha256"]}
    restored = {"drill_id": "full-dr-00000000-0000-4000-8000-000000000000",
                "recovery_helper_bundle_sha256": "3" * 64,
                "source": {"pre_image_id": OLD_IMAGE, "release_id": f"298-{BASELINE[:12]}-1-aaaaaaaa",
                           "artifact_sha256": "4" * 64, "recovery_point_sha256": "5" * 64,
                           "archive_inventory": {"postgres_dump_sha256": "8" * 64}}}
    return manifest, snapshot, restored


def test_bind_frozen_catalog_and_restored_postgres(release_inputs):
    binding = peak.bind_inputs(*release_inputs, NEW_IMAGE)
    assert binding["target_commit"] == TARGET
    assert binding["baseline_commit"] == BASELINE
    assert binding["candidate_image_id"] == NEW_IMAGE
    assert binding["candidate_image_tag"] == f"sub2api:baiyu-0.2.31-baiyu-{TARGET}"
    assert binding["source_artifact_sha256"] == "4" * 64
    assert binding["postgres_dump_sha256"] == "8" * 64
    assert binding["pending"] == [{"filename": SECOND, "checksum": "b" * 64, "non_transactional": False}]


@pytest.mark.parametrize("change", ["candidate", "source", "snapshot", "catalog", "profile", "mode"])
def test_reject_mismatch_before_any_migration(release_inputs, change):
    manifest, snapshot, restored = release_inputs
    candidate = NEW_IMAGE
    if change == "candidate":
        candidate = OLD_IMAGE
    elif change == "source":
        restored["source"]["pre_image_id"] = NEW_IMAGE
    elif change == "snapshot":
        snapshot["production_current_commit_sha"] = TARGET
    elif change == "catalog":
        manifest["migration_catalog"][1]["checksum"] = "e" * 64
    elif change == "profile":
        manifest["profile"] = "301"
    else:
        manifest["deployment_mode"] = "blue-green"
    with pytest.raises(peak.MeasurementError):
        peak.bind_inputs(manifest, snapshot, restored, candidate)


def fs(available: int, inodes: int = 50):
    return SimpleNamespace(f_fsid=31, f_frsize=4096, f_blocks=1000, f_files=100,
                           f_bavail=available, f_favail=inodes)


def test_observation_uses_low_watermark_and_does_not_double_count_same_device(tmp_path, monkeypatch):
    available = [100, 60, 90]
    readings = iter([reading for sample in available for reading in (fs(sample, sample // 2),) * 2])
    monkeypatch.setattr(peak.os, "statvfs", lambda _: next(readings), raising=False)
    data = tmp_path / "data"
    data.mkdir()
    sampler = peak.FilesystemSampler({"postgres": data, "wal": data})
    for _ in available:
        sampler.sample()
    report = sampler.report()
    assert report["sample_count"] == 3
    assert len(report["filesystems"]) == 1
    row = report["filesystems"][0]
    assert row["roles"] == ["postgres", "wal"]
    assert row["observed_peak_bytes"] == 40 * 4096
    assert row["observed_peak_inodes"] == 20
    assert row["last_available_bytes"] == 90 * 4096


@pytest.mark.parametrize("changed, reason", [
    (fs(0), "exhausted"),
    (fs(100, 0), "exhausted"),
    (SimpleNamespace(**{**vars(fs(100)), "f_fsid": 42}), "changed"),
])
def test_reject_exhaustion_or_identity_drift(tmp_path, monkeypatch, changed, reason):
    readings = iter([fs(100), changed])
    monkeypatch.setattr(peak.os, "statvfs", lambda _: next(readings), raising=False)
    sampler = peak.FilesystemSampler({"postgres": tmp_path})
    sampler.sample()
    with pytest.raises(peak.MeasurementError, match=reason):
        sampler.sample()


@pytest.mark.parametrize("field, value", [("container_id", "replacement"), ("settings", {}), ("wal_bytes", 0),
                                           ("stats_reset_epoch", 15)])
def test_reject_postgres_replacement_or_counter_reset(field, value):
    first = {"container_id": "postgres", "database_oid": 100, "server_version_num": 180007,
             "settings": {"max_wal_size": "1024MB"}, "stats_reset_epoch": 12, "image_id": OLD_IMAGE,
             "wal_bytes": 10, "temp_bytes": 11, "temp_files": 12}
    next_sample = deepcopy(first)
    next_sample[field] = value
    with pytest.raises(peak.MeasurementError):
        peak.require_postgres_continuity(first, next_sample)


def test_failed_isolated_phase_interrupts_measurement():
    proc = Mock(returncode=17)
    proc.poll.return_value = 17
    proc.__enter__ = Mock(return_value=proc)
    proc.__exit__ = Mock(return_value=False)
    with patch.object(peak.subprocess, "Popen", return_value=proc):
        with pytest.raises(peak.MeasurementError, match="postflight"):
            peak.run_phase(Path("/isolated/driver"), "postflight", {}, Mock(), 10)


def test_reject_unmeasured_or_ambiguous_postgres_mount():
    mount = {"Destination": "/var/lib/postgresql", "Type": "volume", "RW": True}
    with pytest.raises(peak.MeasurementError, match="outside"):
        peak.map_postgres_path("/tmp/data", [mount])
    with pytest.raises(peak.MeasurementError, match="ambiguous"):
        peak.map_postgres_path("/var/lib/postgresql/data", [mount, mount])


def test_usage_requires_all_stages_and_preserves_untrusted_boundary(release_inputs, tmp_path, monkeypatch):
    manifest, snapshot, restored = release_inputs
    source_rows = snapshot["schema_migrations"]
    final_rows = [*source_rows, {"filename": SECOND, "checksum": "b" * 64}]
    restored["measurements"] = {
        "postgres": {"migrations_after_sha256": peak.digest(f"{FIRST}|{'a' * 64}\n".encode())}
    }
    baseline = {"container_id": "postgres", "database_oid": 100, "server_version_num": 180007,
                "settings": {"max_wal_size": "1024MB"}, "stats_reset_epoch": 12, "image_id": OLD_IMAGE,
                "wal_bytes": 10, "temp_bytes": 11, "temp_files": 12, "database_bytes": 100,
                "migrations": source_rows}
    mock_pg = Mock(side_effect=[(baseline, tmp_path, tmp_path)] + [
        ({**baseline, "migrations": final_rows, "wal_bytes": 10 + step, "database_bytes": 100 + step},
         tmp_path, tmp_path)
        for step in range(1, 5)
    ])
    inputs = {peak.GUEST_CONFIG: {}, tmp_path / "manifest.json": manifest,
              tmp_path / "snapshot.json": snapshot, tmp_path / "restored.json": restored}
    mock_sampler = Mock()
    mock_sampler.report.return_value = {"sample_count": 1, "filesystems": []}
    driver = tmp_path / "driver.sh"
    driver.write_bytes(b"exit 0\n")
    args = (tmp_path / "manifest.json", tmp_path / "snapshot.json", tmp_path / "restored.json", driver, NEW_IMAGE)
    with monkeypatch.context() as scoped:
        scoped.setattr(peak.sys, "platform", "linux")
        scoped.setattr(peak.os, "geteuid", lambda: 0, raising=False)
        scoped.setattr(peak.recovery, "read_json", lambda p, **_: inputs[p])
        for name in ("cfg", "validate_guest_receipt", "sf", "guest_environment", "sha"):
            scoped.setattr(peak.recovery, name, Mock(return_value={} if name == "guest_environment" else "9" * 64))
        scoped.setattr(peak, "postgres_observation", mock_pg)
        scoped.setattr(peak, "observe_guest", Mock())
        scoped.setattr(peak, "app_health", Mock())
        scoped.setattr(peak, "FilesystemSampler", Mock(return_value=mock_sampler))
        scoped.setattr(peak, "command", Mock(return_value=(NEW_IMAGE + "\n").encode()))
        run = Mock(side_effect=lambda driver, phase, env, sample, deadline: sample())
        scoped.setattr(peak, "run_phase", run)
        result = peak.observe_run(*args)
    assert result["status"] == "observed_only"
    assert tuple(result["phases"]) == ("migration", "postflight", "startup", "retry")
    assert [call.args[1] for call in run.call_args_list] == list(result["phases"])
    assert result["phases"]["migration"]["wal_inserted_bytes"] == 1
    assert result["phases"]["retry"]["database_bytes_after"] == 104

    # A file with a successful observation cannot reduce the capacity budget.
    (tmp_path / "migration-peak.json").write_bytes(peak.canonical_json(result))
    (tmp_path / "manifest.json").write_bytes(peak.canonical_json(manifest))
    (tmp_path / "production-snapshot.json").write_bytes(peak.canonical_json(snapshot))
    assert capacity.migration_kind(tmp_path, manifest["release_id"]) == "unknown"
