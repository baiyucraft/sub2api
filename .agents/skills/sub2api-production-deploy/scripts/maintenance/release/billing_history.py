#!/usr/bin/env python3
"""Bounded, same-source corroboration of billing data for the 296 preflight.

Run capture beside billing_snapshot.py on an already verified isolated restore.
Transfer only the report. Pin the exact report bytes in the trusted handoff:
the internal digest detects corruption and is not a signature. A verified
release capture is required. A daily capture can be merged for extra coverage.
"""

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import runpy
import stat
import subprocess
import sys
import time
from decimal import Decimal, localcontext
from functools import lru_cache
from types import SimpleNamespace


@lru_cache(maxsize=1)
def _snapshot():
    # read_report uses runpy outside the assets directory. Keep validation
    # standalone and never search sys.path for a similarly named SQL helper.
    return SimpleNamespace(**runpy.run_path(str(Path(__file__).with_name("billing_snapshot.py"))))


MAX_BYTES = 40 * 1024
MAX_ID = 2**63 - 1
WINDOW = 2048
RELEASE = "296-3aeb71ec44cd-1797441587-139b4eb5"
DRILL = "full-dr-345371c5-d118-40f4-a776-b41a36382058"
RECOVERY_SHA256 = "38da86a7e3ea5be2a4c98bfcadcc436431aa4cba7cedcf288485c2fca7d0f375"
# Original encrypted files and their external manifests, checked off-host.
BACKUPS = {
    "release": {
        "ciphertext_sha256": "2a5823b33b7f26ece7bf20ee56a128371980bb6998675511b74d1eb10aea0e3e",
        "ciphertext_bytes": 2011330152,
        "manifest_sha256": "66dcfd1e8b59003fdc95c94acb6834b2c180de7e212b23fd40e33a9456550e70",
    },
    "daily": {
        "ciphertext_sha256": "fc67539aaba3c796cc7e1d1c8e695566b9b88e27873661ecda7983e5ac8eee89",
        "ciphertext_bytes": 1836019540,
        "manifest_sha256": "23c4ebf98cf2ecc4bebb96a1aa4bd0e5e5fbb16f81a7cdeac4137444a3899e4a",
    },
}
HEADER = {"schema": 1, "source_profile": 296, "independent": False}
USAGE = "usage_logs"
HOT = "usage_billing_dedup"
COLD = "usage_billing_dedup_archive"
AMOUNTS = {
    "users": ("balance", "frozen_balance"),
    "api_keys": ("quota_used", "usage_5h", "usage_1d", "usage_7d", "quota",
                 "rate_limit_5h", "rate_limit_1d", "rate_limit_7d"),
    "accounts": ("quota_used", "quota_daily_used", "quota_weekly_used",
                 "quota_limit", "quota_daily_limit", "quota_weekly_limit"),
    "user_subscriptions": ("daily_usage_usd", "weekly_usage_usd", "monthly_usage_usd"),
    "user_platform_quotas": ("daily_usage_usd", "weekly_usage_usd", "monthly_usage_usd",
                             "daily_limit_usd", "weekly_limit_usd", "monthly_limit_usd"),
}
# History spans normal changes in assignment, expiry, limits and soft deletion.
# The stop-window comparison in billing_snapshot has a stricter contract.
IDENTITY = {
    "users": ("id",),
    "api_keys": ("id", "user_id"),
    "accounts": ("id", "type", "platform"),
    "user_subscriptions": ("id", "user_id", "group_id"),
    "user_platform_quotas": ("id", "user_id", "platform"),
}
CONFIG = {
    "users": ("deleted_at",),
    "api_keys": ("deleted_at", "group_id", "group_platform", "status", "quota",
                 "rate_limit_5h", "rate_limit_1d", "rate_limit_7d"),
    "accounts": ("deleted_at", "quota_limit", "quota_daily_limit", "quota_weekly_limit"),
    "user_subscriptions": ("deleted_at", "status", "starts_at", "expires_at"),
    "user_platform_quotas": ("deleted_at", "daily_limit_usd", "weekly_limit_usd", "monthly_limit_usd"),
}


def _require(condition, message):
    if not condition:
        raise ValueError("billing_history_" + message)


def _fields(obj, names):
    _require(type(obj) is dict and set(obj) == set(names), "fields")


def _int(value, lo=1, hi=MAX_ID):
    _require(type(value) is int and lo <= value <= hi, "integer")
    return value


def _sha(value):
    _require(type(value) is str and re.fullmatch("[0-9a-f]{64}", value), "sha256")


def _encode(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("ascii")


def _digest(obj):
    return hashlib.sha256(_encode(obj)).hexdigest()


def _unique(pairs):
    obj = dict(pairs)
    _require(len(obj) == len(pairs), "duplicate_field")
    return obj


def _read(path):
    with path.open("rb") as stream:
        raw = stream.read(MAX_BYTES + 1)
    _require(len(raw) <= MAX_BYTES, "size")
    return json.loads(raw.decode("utf-8"), object_pairs_hook=_unique), hashlib.sha256(raw).hexdigest()


def _amount(value):
    _require(type(value) is str and re.fullmatch(r"-?[0-9]{1,60}(?:\.[0-9]{1,30})?", value), "decimal")
    return Decimal(value)


def _rows(items, table):
    rows = items.get(table)
    _require(type(rows) is list, "missing_table")
    previous = 0
    for row in rows:
        _fields(row, _snapshot().COLUMNS[table])
        if table != COLD:
            previous = _int(row["id"], previous + 1)
    return rows


def _states(items, table, limit=MAX_ID):
    rows = [row for row in _rows(items, table) if row["id"] <= limit]
    columns = set(IDENTITY[table]) | set(CONFIG[table]) | set(_snapshot().MUTABLE[table])
    _require(columns == set(_snapshot().COLUMNS[table]), "state_contract")
    identities = [[row[k] for k in IDENTITY[table]] for row in rows]
    config = {k: _digest([[row["id"], row[k]] for row in rows]) for k in CONFIG[table]}
    totals = {}
    with localcontext() as ctx:
        ctx.prec = 120
        for name in AMOUNTS[table]:
            total = sum((_amount(row[name]) for row in rows if row[name] is not None), Decimal(0))
            totals[name] = format(total, "f")
    return {
        "rows": len(rows), "max_id": rows[-1]["id"] if rows else 0,
        "immutable_sha256": _digest(identities), "rows_sha256": _digest(rows),
        "totals": totals, "config_sha256": config,
        "deleted_rows": sum(row["deleted_at"] is not None for row in rows),
    }


def _key(row):
    _sha(row["request_sha256"])
    return _int(row["api_key_id"]), row["request_sha256"]


def _ledger(items):
    usage = _rows(items, USAGE)
    _int(len(usage), 1, WINDOW)
    keys = {_key(row) for row in usage}
    _require(len(keys) == len(usage), "duplicate_usage")
    # An archived row has a different PK and extra archived_at. Bind all
    # common immutable columns, in usage order, including the original time.
    by_request = {}
    for table in (HOT, COLD):
        for row in _rows(items, table):
            key = _key(row)
            if key in keys:
                _require(key not in by_request, "duplicate_dedup")
                by_request[key] = [*key, row["request_fingerprint"], row["created_at"]]
    _require(by_request.keys() == keys, "missing_dedup")
    return {
        "usage_min_id": usage[0]["id"], "usage_max_id": usage[-1]["id"],
        "usage_rows": len(usage), "dedup_rows": len(by_request),
        "usage_sha256": _digest(usage),
        "dedup_sha256": _digest([by_request[_key(row)] for row in usage]),
    }


def _backup(source):
    kind = source["source_kind"]
    _require(type(kind) is str and kind in BACKUPS, "source")
    _int(source["ciphertext_bytes"])
    _require(all(source[k] == v for k, v in BACKUPS[kind].items()), "backup_identity")
    _require(source["recovery_evidence_sha256"] == RECOVERY_SHA256, "recovery_evidence")
    _sha(source["dump_sha256"])


def _validate_source(source):
    _fields(source, {"source_kind", "ciphertext_sha256", "ciphertext_bytes", "manifest_sha256",
                     "dump_sha256", "recovery_evidence_sha256", "restore_evidence_sha256",
                     "ledger", "states"})
    _backup(source)
    _sha(source["restore_evidence_sha256"])
    ledger = source["ledger"]
    _fields(ledger, {"usage_min_id", "usage_max_id", "usage_rows", "dedup_rows",
                     "usage_sha256", "dedup_sha256"})
    lo = _int(ledger["usage_min_id"])
    hi = _int(ledger["usage_max_id"], lo)
    count = _int(ledger["usage_rows"], 1, min(WINDOW, hi - lo + 1))
    _int(ledger["dedup_rows"], count, count)
    _sha(ledger["usage_sha256"])
    _sha(ledger["dedup_sha256"])
    _fields(source["states"], AMOUNTS)
    for table, state in source["states"].items():
        _fields(state, {"rows", "max_id", "immutable_sha256", "rows_sha256", "totals",
                        "config_sha256", "deleted_rows"})
        n = _int(state["rows"], 1 if table in ("users", "api_keys", "accounts") else 0)
        _int(state["deleted_rows"], 0, n)
        _fields(state["config_sha256"], CONFIG[table])
        for digest in state["config_sha256"].values():
            _sha(digest)
        _int(state["max_id"], n, MAX_ID if n else 0)
        _sha(state["immutable_sha256"])
        _sha(state["rows_sha256"])
        _fields(state["totals"], AMOUNTS[table])
        for value in state["totals"].values():
            _require(_amount(value) == 0 or n > 0, "empty_state_total")
        if not n:
            _require(state["immutable_sha256"] == state["rows_sha256"] == _digest([]), "empty_state")


def _validate(report, count):
    _fields(report, {*HEADER, "report_sha256", "sources"})
    for k, v in HEADER.items():
        _require(type(report[k]) is type(v) and report[k] == v, "header")
    sources = report["sources"]
    _require(type(sources) is list and len(sources) == count, "sources")
    for source in sources:
        _validate_source(source)
    for field in ("source_kind", "restore_evidence_sha256", "dump_sha256"):
        _require(len({s[field] for s in sources}) == len(sources), "duplicate_source")
    _require(len(_encode(report)) + 1 <= MAX_BYTES, "size")
    _require(report["report_sha256"] == _digest({**HEADER, "sources": sources}), "report_digest")


def validate_report(report: dict) -> None:
    _fields(report, {*HEADER, "report_sha256", "sources"})
    sources = report["sources"]
    _require(type(sources) is list and len(sources) in (1, 2), "sources")
    _validate(report, len(sources))
    _require(any(s["source_kind"] == "release" for s in sources), "release_required")


def history_windows(report: dict) -> tuple:
    validate_report(report)
    return tuple((s["ledger"]["usage_min_id"], s["ledger"]["usage_max_id"])
                 for s in report["sources"])


def _report(sources):
    report = {**HEADER, "sources": sources}
    report["report_sha256"] = _digest(report)
    _validate(report, len(sources))
    return report


def _compare_state(old, items, table):
    now = _states(items, table, old["max_id"])
    for field in ("rows", "max_id", "immutable_sha256"):
        _require(old[field] == now[field], "state_mismatch_" + table)
    changed = now["rows_sha256"] != old["rows_sha256"]
    with localcontext() as ctx:
        ctx.prec = 120
        deltas = {key: format(_amount(value) - _amount(old["totals"][key]), "f")
                  for key, value in now["totals"].items()}
    config = {k: v for k, v in now["config_sha256"].items() if v != old["config_sha256"][k]}
    deleted_delta = now["deleted_rows"] - old["deleted_rows"]
    _require(changed or (not config and not deleted_delta and all(Decimal(v) == 0 for v in deltas.values())),
             "inconsistent_total")
    return {"matched_rows": now["rows"], "added_rows": len(items[table]) - now["rows"],
            "mutable_changed": changed, "deltas": deltas, "deleted_rows_delta": deleted_delta,
            "changed_config_fields": len(config), "changed_config_sha256": config,
            "current_rows_sha256": now["rows_sha256"]}


def crosscheck(report: dict, snapshot: dict) -> dict:
    """Compare each full historical window to rows selected in the preflight transaction."""
    validate_report(report)
    _snapshot().validate(snapshot)
    windows = snapshot.get("history")
    _require(type(windows) is list and len(windows) == len(report["sources"]), "window_count")
    checked = []
    for source, window in zip(report["sources"], windows):
        _fields(window, {USAGE, HOT, COLD})
        ledger = _ledger(window)
        _require(ledger == source["ledger"], "ledger_mismatch")
        _require(len(window[HOT]) + len(window[COLD]) == ledger["dedup_rows"], "window_dedup")
        states = {table: _compare_state(old, snapshot["items"], table)
                  for table, old in source["states"].items()}
        checked.append({"ciphertext_sha256": source["ciphertext_sha256"],
                        "usage_rows": ledger["usage_rows"], "dedup_rows": ledger["dedup_rows"],
                        "states": states})
    return {**HEADER, "report_sha256": report["report_sha256"], "sources": checked}


def _evidence(evidence, args):
    _fields(evidence, {"schema", "source_kind", "source_profile", "release_id", "drill_id",
                       "ciphertext_sha256", "ciphertext_bytes", "manifest_sha256", "dump_sha256",
                       "container_id", "image_id", "database", "restored_at", "network_none",
                       "restore_verified", "recovery_evidence_sha256"})
    _int(evidence["schema"], 1, 1)
    _int(evidence["source_profile"], 296, 296)
    _require(evidence["release_id"] == RELEASE and evidence["drill_id"] == DRILL, "release")
    _backup(evidence)
    _require(evidence["network_none"] is True and evidence["restore_verified"] is True, "restore")
    _int(evidence["restored_at"], 1797441587, int(time.time()) + 60)
    _sha(evidence["container_id"])
    _require(type(evidence["image_id"]) is str and
             re.fullmatch("sha256:[0-9a-f]{64}", evidence["image_id"]), "image")
    _require(re.fullmatch("sub2api-history-[0-9a-f]{12}", args.container)
             and re.fullmatch("sub2api_history_[0-9a-f]{12}", args.database)
             and args.database == evidence["database"] and args.user == "sub2api", "target")
    _require(args.ciphertext_sha256 == evidence["ciphertext_sha256"], "ciphertext_pin")


def _verify_file(path, evidence):
    _require(stat.S_ISREG(path.lstat().st_mode), "ciphertext_type")
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        before = os.fstat(stream.fileno())
        _require(before.st_size == evidence["ciphertext_bytes"], "ciphertext_size")
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
        after = os.fstat(stream.fileno())
    _require(before.st_mtime_ns == after.st_mtime_ns and before.st_size == after.st_size
             and digest.hexdigest() == evidence["ciphertext_sha256"], "ciphertext_digest")


def _docker(command, sql=None):
    result = subprocess.run(["docker", *command], input=sql, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, check=True, timeout=75 if sql else 10)
    return json.loads(result.stdout, object_pairs_hook=_unique)


def _isolation(evidence, container):
    # Limit inspect output at its source. Do not read Config.Env.
    fields = ("Id", "Name", "Image", "State.Running", "State.StartedAt",
              "HostConfig.NetworkMode", "HostConfig.Privileged", "HostConfig.PortBindings",
              "NetworkSettings.Ports", "Mounts")
    template = "[" + ",".join("{{json ." + f + "}}" for f in fields) + "]"
    values = _docker(["inspect", "--type", "container", "--format", template,
                      evidence["container_id"]])
    _require(type(values) is list and len(values) == len(fields), "inspect")
    identity, name, image, running, started, network, privileged, bindings, ports, mounts = values
    _require(identity == evidence["container_id"] and image == evidence["image_id"]
             and name == "/" + container and running is True and type(started) is str and started
             and network == "none" and privileged is False and bindings in (None, {})
             and (ports is None or (type(ports) is dict and all(v is None for v in ports.values())))
             and type(mounts) is list and all(
                 m["Type"] == "tmpfs" or (m["Type"] == "volume" and m["Driver"] == "local"
                                          and re.fullmatch("[0-9a-f]{64}", m["Name"]))
                 for m in mounts), "isolation")
    return started


def _capture(args):
    evidence, proof = _read(args.restore_evidence)
    _evidence(evidence, args)
    _verify_file(args.ciphertext, evidence)
    started = _isolation(evidence, args.container)
    sql = """BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;
SET LOCAL search_path = pg_catalog;
SET LOCAL statement_timeout = '60s';
SET LOCAL lock_timeout = '3s';
SET LOCAL TIME ZONE 'UTC';
SET LOCAL DateStyle = 'ISO, YMD';
%s;
ROLLBACK;
""" % _snapshot().SNAPSHOT_SQL
    payload = _docker(["exec", "-i", evidence["container_id"], "psql", "-X", "-qAt", "-w",
                       "-v", "ON_ERROR_STOP=1", "-h", "/var/run/postgresql", "-U", args.user,
                       "-d", args.database], sql.encode())
    _require(started == _isolation(evidence, args.container), "restarted")
    items = _snapshot().from_payload(payload)["items"]
    source = {k: evidence[k] for k in ("source_kind", "ciphertext_sha256", "ciphertext_bytes",
                                       "manifest_sha256", "dump_sha256", "recovery_evidence_sha256")}
    source["restore_evidence_sha256"] = proof
    source["ledger"] = _ledger(items)
    source["states"] = {table: _states(items, table) for table in AMOUNTS}
    return _report([source])


def _merge(paths):
    sources = []
    for path in paths:
        report, _ = _read(path)
        _validate(report, 1)
        sources.extend(report["sources"])
    return _report(sources)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    commands = parser.add_subparsers(dest="command", required=True)
    capture = commands.add_parser("capture", allow_abbrev=False)
    capture.add_argument("--ciphertext", type=Path, required=True)
    capture.add_argument("--ciphertext-sha256", required=True)
    capture.add_argument("--restore-evidence", type=Path, required=True)
    capture.add_argument("--container", required=True)
    capture.add_argument("--user", required=True)
    capture.add_argument("--database", required=True)
    merge = commands.add_parser("merge", allow_abbrev=False)
    merge.add_argument("reports", nargs=2, type=Path)
    for command in (capture, merge):
        command.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        report = _capture(args) if args.command == "capture" else _merge(args.reports)
        raw = _encode(report) + b"\n"
        # Never replace an existing proof or follow an existing output symlink.
        with os.fdopen(os.open(args.output, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as out:
            out.write(raw)
            out.flush()
            os.fsync(out.fileno())
    except Exception as exc:
        # No subprocess errors, paths, database values or evidence contents in task logs.
        code = str(exc) if type(exc) is ValueError else ""
        print(code if re.fullmatch(r"billing_history_[a-z_0-9]+", code)
              else "billing_history_failed", file=sys.stderr)
        return 1
    print(json.dumps({"sha256": hashlib.sha256(raw).hexdigest(), "bytes": len(raw),
                      "sources": len(report["sources"])}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
