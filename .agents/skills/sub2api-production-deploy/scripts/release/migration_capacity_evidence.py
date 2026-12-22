from __future__ import annotations

import hashlib
import json
import re
import time


MIGRATION_319_329_BUDGET_BYTES = 256 * 1024 ** 2
BASELINE_COMMIT = '475438424f8a841411f2a183f76fe8e668c7b8f6'
BASELINE_IMAGE = 'sha256:c3190cb281d655892486c74e3e269ceac9e7b75da9d870bd780c32376330980d'
BASELINE_SNAPSHOT_SHA256 = '4b5255a27df3657325e413994204f78c63194ae21eda56ff4b177fa14e67b1e2'
CATALOG_SHA256 = '927fdf230c9b62719488167a92e3a88959903aa4c49085055767c467749d0525'
CHECKSUM_POLICY_SHA256 = 'a1e348b06388a8efb2e1d4d39690c578f323ced5392174b5709bc43340edce6f'
# Existing relations used by the 319 index, 320 backfill and 322 indexes/constraints.
WORKLOAD_TABLES = frozenset({'activity_draw_requests', 'extra_cost_entries', 'redeem_codes', 'users'})
# Extra rows must actually be present in the second restore before migration.
GROWTH_ROWS = {'activity_draw_requests': 4096, 'extra_cost_entries': 1024, 'redeem_codes': 1024, 'users': 1024}
_TRUE_FIELDS = {
    'completed', 'usage_logs_filenode_unchanged', 'replay_verified', 'pgdata_wal_same_filesystem',
}
_DIGEST_FIELDS = {'recovery_archive_sha256', 'postgres_dump_sha256', 'postgres_settings_sha256'}
_BYTE_FIELDS = {
    'database_bytes_before', 'database_bytes_after', 'peak_data_growth_bytes', 'peak_wal_growth_bytes',
    'peak_temp_growth_bytes', 'wal_generated_bytes', 'temp_generated_bytes', 'usage_logs_heap_bytes_before',
}
_PINS = {
    'production_snapshot_sha256': BASELINE_SNAPSHOT_SHA256, 'catalog_sha256': CATALOG_SHA256,
    'checksum_policy_sha256': CHECKSUM_POLICY_SHA256,
}
_FIELDS = _TRUE_FIELDS | _DIGEST_FIELDS | _BYTE_FIELDS | _PINS.keys() | {
    'schema', 'measurement_source', 'candidate_image_id', 'pending', 'started_at', 'completed_at',
    'sample_count', 'largest_sample_gap_ms', 'existing_count', 'applied_count', 'workload_rows_before',
}


def _require(condition: bool, reason: str) -> None:
    if not condition:
        raise ValueError(f'migration capacity evidence {reason}')


def _matches(value: object, pattern: str) -> bool:
    return isinstance(value, str) and re.fullmatch(pattern, value) is not None


def _integer(value: object, minimum: int = 0, maximum: int = 2 ** 63 - 1) -> bool:
    return type(value) is int and minimum <= value <= maximum


def migration_capacity_contract(manifest: dict) -> list[dict]:
    """Check the only manifest scope for a reduced migration allowance."""
    report = manifest.get('recovery_gate')
    target = manifest.get('commit_sha')
    _require(manifest.get('schema') == 2 and manifest.get('profile') == '301'
             and manifest.get('deployment_mode') == 'downtime' and 'online_migration' not in manifest
             and _matches(target, r'[0-9a-f]{40}')
             and _matches(manifest.get('release_id'), rf'301-{str(target)[:12]}-[0-9]+-[0-9a-f]{{8}}')
             and manifest.get('production_current_image_id') == BASELINE_IMAGE
             and all(manifest.get(key) == value for key, value in _PINS.items()), 'outside profile 301 downtime scope')
    _require(isinstance(report, dict) and report.get('schema') == 2 and report.get('mode') == 'full'
             and report.get('base_commit') == BASELINE_COMMIT and report.get('target_commit') == target
             and _matches(report.get('evidence_sha256'), r'[0-9a-f]{64}')
             and isinstance(report.get('full_recovery_evidence'), dict), 'missing Full DR binding')
    payload = report['full_recovery_evidence'].get('payload')
    source = payload.get('source') if isinstance(payload, dict) else None
    _require(isinstance(source, dict) and source.get('pre_image_id') == BASELINE_IMAGE,
             'Full DR source image differs')
    catalog = manifest.get('migration_catalog')
    _require(isinstance(catalog, list) and len(catalog) == 380, 'catalog length differs')
    fields = ('filename', 'checksum', 'non_transactional')
    _require(all(isinstance(item, dict) and set(item) == set(fields) and isinstance(item['filename'], str)
                 and _matches(item['checksum'], r'[0-9a-f]{64}') and type(item['non_transactional']) is bool
                 for item in catalog), 'catalog shape differs')
    ordered = {'entries': [{key: item[key] for key in fields} for item in catalog]}
    _require(hashlib.sha256(json.dumps(ordered, separators=(',', ':')).encode()).hexdigest() == CATALOG_SHA256,
             'catalog digest differs')
    prefixes = [f'{number}_' for number in range(319, 330)]
    pending = [item for item in catalog if item['filename'][:4] in prefixes]
    _require([item['filename'][:4] for item in pending] == prefixes
             and all(item['non_transactional'] is False for item in pending), 'pending migration order differs')
    return [{key: item[key] for key in fields[:2]} for item in pending]


def verify_migration_capacity_evidence(manifest: dict, evidence: dict, *, now: int | None = None) -> dict:
    """Validate the claim inside a Gate. The caller verifies its signature and the Full DR signature."""
    pending = migration_capacity_contract(manifest)
    measured = evidence.get('migration_capacity')
    _require(isinstance(measured, dict) and set(measured) in (_FIELDS, _FIELDS | {'growth_trial'}), 'shape differs')
    current = int(time.time()) if now is None else now
    _verify_observation(manifest, evidence, measured, pending, current, 'isolated_production_restore')
    if 'growth_trial' in measured:
        trial = measured['growth_trial']
        _require(isinstance(trial, dict) and set(trial) == _FIELDS, 'growth shape differs')
        _verify_observation(manifest, evidence, trial, pending, current, 'isolated_production_restore_with_growth')
        _require(measured['completed_at'] <= trial['started_at']
                 and all(measured[key] == trial[key] for key in _DIGEST_FIELDS), 'growth source or timing differs')
        expected = {table: measured['workload_rows_before'][table] + delta for table, delta in GROWTH_ROWS.items()}
        _require(trial['workload_rows_before'] == expected, 'growth workload differs')
    return measured


def _verify_observation(manifest: dict, evidence: dict, measured: dict, pending: list[dict],
                        current: int, source: str) -> None:
    migration = evidence.get('migration_evidence')
    _require(_integer(measured['schema'], 1, 1) and measured['measurement_source'] == source
             and all(measured[field] is True for field in _TRUE_FIELDS)
             and evidence.get('vm_restore_verified') is True and evidence.get('vm_database_boundary') is True,
             'isolated production restore not verified')
    _require(evidence.get('production_current_image_id') == BASELINE_IMAGE
             and all(measured[key] == evidence.get(key) == value for key, value in _PINS.items())
             and _matches(measured['candidate_image_id'], r'sha256:[0-9a-f]{64}')
             and measured['candidate_image_id'] == evidence.get('candidate_image_id')
             and measured['candidate_image_id'] != BASELINE_IMAGE
             and all(_matches(measured[key], r'[0-9a-f]{64}') for key in _DIGEST_FIELDS), 'identity differs')
    _require(isinstance(migration, dict) and migration.get('pending') == measured['pending'] == pending
             and all(migration.get(field) is True for field in ('existing_checksums_verified', 'isolated_upgrade_verified', 'final_schema_verified'))
             and _integer(measured['existing_count'], 369, 369) and _integer(measured['applied_count'], 380, 380),
             'applied migrations differ')
    start, end = measured['started_at'], measured['completed_at']
    created, expires = manifest.get('created_at'), manifest.get('expires_at')
    _require(all(_integer(t, 1) for t in (created, start, end, expires, current))
             and created <= start <= end < expires and end <= current, 'timestamps differ')
    _require(_integer(measured['sample_count'], 3) and _integer(measured['largest_sample_gap_ms'], 1, 2000)
             and (measured['sample_count'] - 1) * measured['largest_sample_gap_ms'] >= max(0, end - start - 1) * 1000,
             'sampling incomplete')
    rows = measured['workload_rows_before']
    _require(isinstance(rows, dict) and set(rows) == WORKLOAD_TABLES
             and all(_integer(n) for n in rows.values()) and all(_integer(measured[key]) for key in _BYTE_FIELDS)
             and 0 < measured['usage_logs_heap_bytes_before'] <= measured['database_bytes_before']
             and measured['database_bytes_after'] > 0 and measured['wal_generated_bytes'] > 0,
             'workload or storage counters invalid')
    # WAL can recycle files and sort spill can disappear between samples. Count
    # generated bytes as well as the observed free-space and allocation peaks.
    peak = max(measured['peak_data_growth_bytes'], measured['database_bytes_after'] - measured['database_bytes_before'])
    wal = max(measured['peak_wal_growth_bytes'], measured['wal_generated_bytes'])
    temp = max(measured['peak_temp_growth_bytes'], measured['temp_generated_bytes'])
    _require(peak + wal + temp <= MIGRATION_319_329_BUDGET_BYTES, 'exceeds 256 MiB')
