"""Eligibility for the independent, signed blue-green migration runner."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
import subprocess

from .migration_planner import catalog_sha256, checksum_policy_sha256, migration_checksum
from .paths import WORKSPACE


POLICY_PATH = ".release/online-migration.json"
DEFAULT_LIMITS = {
    "lock_timeout_ms": 2000, "statement_timeout_ms": 30000, "index_timeout_ms": 900000,
    "batch_size": 1000, "batch_interval_ms": 100,
}
MAX_LIMITS = {
    "lock_timeout_ms": 60000, "statement_timeout_ms": 900000, "index_timeout_ms": 86400000,
    "batch_size": 100000, "batch_interval_ms": 60000,
}
_IDENT = r"[a-z_][a-z0-9_]{0,62}"
_STATEMENTS = {
    "expand": rf"ALTER TABLE {_IDENT} ADD COLUMN {_IDENT} (?:text|integer|bigint|boolean|timestamp|timestamptz|jsonb|uuid);",
    "online_index": rf"CREATE INDEX CONCURRENTLY IF NOT EXISTS {_IDENT} ON {_IDENT} \({_IDENT}\);",
    "backfill": rf"UPDATE {_IDENT} SET (?P<dst>{_IDENT}) = (?P<src>{_IDENT}) WHERE (?P=dst) IS NULL AND (?P=src) IS NOT NULL;",
    "compat_trigger": (
        rf"CREATE FUNCTION (?P<fn>{_IDENT})\(\) RETURNS trigger LANGUAGE plpgsql AS \$\$ BEGIN "
        rf"IF TG_OP = 'UPDATE' AND NEW\.(?P<dst>{_IDENT}) IS DISTINCT FROM OLD\.(?P=dst) AND "
        rf"NEW\.(?P<src>{_IDENT}) IS NOT DISTINCT FROM OLD\.(?P=src) THEN NEW\.(?P=src) := NEW\.(?P=dst); "
        r"ELSIF TG_OP = 'INSERT' AND NEW\.(?P=src) IS NULL THEN NEW\.(?P=src) := NEW\.(?P=dst); "
        r"ELSE NEW\.(?P=dst) := NEW\.(?P=src); END IF; RETURN NEW; END; \$\$; "
        rf"CREATE TRIGGER {_IDENT} BEFORE INSERT OR UPDATE ON {_IDENT} FOR EACH ROW EXECUTE FUNCTION (?P=fn)\(\);"
    ),
}


def _require(condition: bool, field: str) -> None:
    if not condition:
        raise RuntimeError(f"online migration paused: invalid or unsupported {field}")


def _blob(root: Path, commit: str, path: str) -> bytes:
    return subprocess.check_output(["git", "show", f"{commit}:{path}"], cwd=root)


def _unique_object(pairs: list[tuple]) -> dict:
    result = dict(pairs)
    _require(len(result) == len(pairs), "duplicate policy field")
    return result


def build_online_migration(root: Path, commit: str, catalog: list) -> dict:
    _require(isinstance(commit, str) and bool(re.fullmatch(r"[a-f0-9]{40}", commit)), "target commit")
    entry = subprocess.check_output(["git", "ls-tree", commit, "--", POLICY_PATH], cwd=root)
    if not entry:
        return {"schema": 1, "limits": DEFAULT_LIMITS.copy(), "steps": []}
    _require(entry.startswith(b"100644 blob "), "policy file")
    policy = json.loads(_blob(root, commit, POLICY_PATH), object_pairs_hook=_unique_object)
    _require(isinstance(policy, dict) and set(policy) in ({"schema", "steps"}, {"schema", "steps", "limits"})
             and type(policy["schema"]) is int and policy["schema"] == 1, "policy schema")
    overrides = policy.get("limits", {})
    _require(isinstance(overrides, dict) and all(
        type(value) is int and 0 < value <= MAX_LIMITS.get(key, 0) for key, value in overrides.items()
    ), "timeouts or batch limits")
    steps = policy["steps"]
    _require(isinstance(steps, list), "steps")
    previous = ""
    for step in steps:
        _require(isinstance(step, dict) and set(step) == {"filename", "kind", "raw_sha256", "checksum"}, "step")
        name, kind = step["filename"], step["kind"]
        _require(isinstance(name, str) and bool(re.fullmatch(r"[0-9]+_[a-z0-9_]+\.sql", name)) and name > previous
                 and isinstance(kind, str) and kind in _STATEMENTS, "filename, order or kind")
        previous = name
        non_tx = kind == "online_index"
        _require(non_tx == name.endswith("_notx.sql") and any(
            item["filename"] == name and item["checksum"] == step["checksum"] and item["non_transactional"] is non_tx
            for item in catalog
        ), "catalog entry")
        raw = _blob(root, commit, f"backend/migrations/{name}")
        _require(hashlib.sha256(raw).hexdigest() == step["raw_sha256"] and migration_checksum(raw) == step["checksum"], "SQL digest")
        match = re.fullmatch(_STATEMENTS[kind], " ".join(raw.decode("utf-8").split()))
        _require(match is not None and ("src" not in match.groupdict() or match["src"] != match["dst"]), "SQL template")
    return {"schema": 1, "limits": DEFAULT_LIMITS | overrides, "steps": steps}


def validate_online_contract(manifest: dict) -> None:
    profile = manifest.get("profile")
    _require(manifest.get("deployment_mode") == "blue-green" and isinstance(profile, str)
             and bool(re.fullmatch(r"[1-9][0-9]*", profile)) and int(profile) >= 297, "release mode")
    catalog = manifest.get("migration_catalog")
    _require(isinstance(catalog, list) and manifest.get("catalog_sha256") == catalog_sha256(catalog)
             and manifest.get("checksum_policy_sha256") == checksum_policy_sha256(), "catalog or checksum policy")
    expected = build_online_migration(WORKSPACE, manifest.get("commit_sha"), catalog)
    _require(json.dumps(manifest.get("online_migration"), sort_keys=True) == json.dumps(expected, sort_keys=True), "committed contract")


def validate_online_migration(manifest: dict, evidence: dict) -> None:
    validate_online_contract(manifest)
    old, candidate = manifest.get("production_current_image_id"), evidence.get("candidate_image_id")
    _require(old != candidate and all(isinstance(image, str) and re.fullmatch(r"sha256:[0-9a-f]{64}", image)
                                      for image in (old, candidate)), "dual-image identity")
    snapshot = manifest.get("production_snapshot_sha256")
    _require(isinstance(snapshot, str) and bool(re.fullmatch(r"[a-f0-9]{64}", snapshot)) and all(
        manifest[key] == evidence.get(key) for key in ("catalog_sha256", "checksum_policy_sha256", "production_snapshot_sha256", "production_current_image_id")
    ), "production baseline")
    proof = evidence.get("online_migration")
    flags = {"old_read_write_verified", "candidate_read_write_verified", "rollback_read_write_verified", "concurrent_writes_verified"}
    _require(isinstance(proof, dict) and set(proof) - {"completed_prefix"} == flags | {"old_image_id", "candidate_image_id"}
             and proof["old_image_id"] == old and proof["candidate_image_id"] == candidate and all(proof[key] is True for key in flags),
             "dual-image read/write proof")
    migration = evidence.get("migration_evidence")
    steps = [{key: step[key] for key in ("filename", "checksum")} for step in manifest["online_migration"]["steps"]]
    prefix = proof.get("completed_prefix", [])
    _require(isinstance(migration, dict) and migration.get("existing_checksums_verified") is True
             and isinstance(prefix, list) and ("completed_prefix" not in proof or len(prefix) > 0)
             and isinstance(migration.get("pending"), list)
             and prefix + migration["pending"] == steps, "signed completed prefix or pending suffix")
