"""Offline, standard-library tests. No real Docker or database is contacted."""

import ast
import contextlib
import copy
import hashlib
import importlib.util
import io
import json
from pathlib import Path
import runpy
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch


SCRIPT = Path(__file__).resolve().parents[2] / "maintenance/release/billing_history.py"
spec = importlib.util.spec_from_file_location("billing_history", SCRIPT)
history = importlib.util.module_from_spec(spec)
spec.loader.exec_module(history)
snapshot = history._snapshot()
TIME = "2026-12-17T08:00:00.100000Z"
DATABASE = "sub2api_history_0123456789ab"
CONTAINER = "sub2api-history-0123456789ab"
USAGE, HOT, COLD = history.USAGE, history.HOT, history.COLD


def fixture_row(table):
    values = {
        "id": 1, "user_id": 1, "api_key_id": 1, "group_id": 1, "account_id": 1,
        "subscription_id": None, "platform": "fixture-platform", "type": "fixture-type",
        "group_platform": "fixture-group", "status": "active", "deleted_at": None,
        "starts_at": TIME, "expires_at": TIME, "created_at": TIME, "archived_at": TIME,
        "input_tokens": 2, "output_tokens": 3, "image_count": 0, "cache_read_tokens": 0,
        "cache_creation_tokens": 0, "billing_type": 0, "request_sha256": "a" * 64,
        "request_fingerprint": "f" * 64, "balance": "11.00000001",
    }
    return {k: values.get(k, None if k.endswith(("_start", "_at")) else "1.00")
            for k in snapshot.COLUMNS[table]}


def fixture_payload(start=10):
    items = {t: [fixture_row(t)] for t in snapshot.COLUMNS}
    items[USAGE][0]["id"] = start
    items[USAGE].append(dict(items[USAGE][0], id=start + 2, request_sha256="b" * 64))
    items[COLD][0]["request_sha256"] = "b" * 64
    items["users"].append(dict(items["users"][0], id=2, balance="0.00000001"))
    return {"captured_at": TIME, "items": items, "history": []}


def window(payload):
    return {t: copy.deepcopy(payload["items"][t]) for t in (USAGE, HOT, COLD)}


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def proof(kind):
    return dict(history.BACKUPS[kind], schema=1, source_kind=kind, source_profile=296,
                release_id=history.RELEASE, drill_id=history.DRILL,
                recovery_evidence_sha256=history.RECOVERY_SHA256,
                dump_sha256=digest(kind.encode()), container_id="c" * 64,
                image_id="sha256:" + "d" * 64, database=DATABASE, restored_at=1797460000,
                network_none=True, restore_verified=True)


def inspect_result():
    return ["c" * 64, "/" + CONTAINER, "sha256:" + "d" * 64, True, TIME, "none",
            False, {}, {"5432/tcp": None}, [{"Type": "tmpfs"}]]


class HistoryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.payloads = [fixture_payload(), fixture_payload(20)]
        self.production = fixture_payload(40)
        self.production["history"] = [window(p) for p in self.payloads]

    def invoke(self, args, success=True):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = history.main(list(map(str, args)))
        if success:
            self.assertEqual(code, 0, err.getvalue())
            self.assertFalse(err.getvalue())
            return json.loads(out.getvalue())
        self.assertEqual(code, 1)
        self.assertFalse(out.getvalue())
        self.assertRegex(err.getvalue(), r"^billing_history_[a-z0-9_]+\n$")
        return err.getvalue()

    def capture(self, index=0, updates=None, inspected=None, end=None, success=True,
                bad_cipher=False, fail_exec=False):
        kind = ("release", "daily")[index]
        age = self.root / (kind + ".age")
        encrypted = b"test ciphertext " + kind.encode()
        age.write_bytes(encrypted[::-1] if bad_cipher else encrypted)
        receipt = self.root / (kind + ".proof")
        output = self.root / (kind + ".report")
        pin = dict(history.BACKUPS[kind], ciphertext_bytes=len(encrypted),
                   ciphertext_sha256=digest(encrypted))
        with patch.dict(history.BACKUPS, {kind: pin}):
            receipt.write_text(json.dumps(dict(proof(kind), **(updates or {}))), encoding="utf-8")
            calls = [inspected or inspect_result(), self.payloads[index], end or inspect_result()]
            results = [subprocess.CompletedProcess([], 0, json.dumps(v).encode()) for v in calls]
            if fail_exec:
                results[1] = subprocess.CalledProcessError(1, ["secret"], stderr=b"secret")
            with patch.object(subprocess, "run", side_effect=results) as run, \
                    patch.object(time, "time", return_value=1797500000):
                summary = self.invoke([
                    "capture", "--ciphertext", age, "--ciphertext-sha256", pin["ciphertext_sha256"],
                    "--restore-evidence", receipt, "--container", CONTAINER, "--user", "sub2api",
                    "--database", DATABASE, "--output", output], success)
            if not success:
                self.assertFalse(output.exists())
                return run.call_count
            self.assertEqual(run.call_count, 3)
            query = run.call_args_list[1]
            command = query.args[0]
            self.assertEqual(command[:5], ["docker", "exec", "-i", "c" * 64, "psql"])
            self.assertIn("/var/run/postgresql", command)
            self.assertEqual(command[-1], DATABASE)
            self.assertIs(query.kwargs["stderr"], subprocess.DEVNULL)
            sql = query.kwargs["input"].decode()
            self.assertIn("BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY", sql)
            self.assertIn(snapshot.SNAPSHOT_SQL, sql)
            self.assertTrue(sql.rstrip().endswith("ROLLBACK;"))
            self.assertEqual(summary["sha256"], digest(output.read_bytes()))
            source = json.loads(output.read_bytes())["sources"][0]
            self.assertEqual(source["restore_evidence_sha256"], digest(receipt.read_bytes()))
        # The fixture above exercises the file verifier with small local inputs.
        # Use the real pins again for the report validator and merge tests.
        source.update(history.BACKUPS[kind])
        output.write_bytes(history._encode(history._report([source])))
        return output

    def merged(self):
        paths = [self.capture(i) for i in range(2)]
        output = self.root / "billing-history-report.json"
        result = self.invoke(["merge", "--output", output, *paths])
        raw = output.read_bytes()
        self.assertLessEqual(len(raw), 40 * 1024)
        self.assertEqual(result, {"sha256": digest(raw), "bytes": len(raw), "sources": 2})
        for value in (DATABASE, CONTAINER, "fixture-", TIME, "a" * 64, "f" * 64, "request_id"):
            self.assertNotIn(value, raw.decode())
        return json.loads(raw)

    def test_real_import_and_crosscheck(self):
        ast.parse(SCRIPT.read_text(encoding="utf-8"), feature_version=(3, 9))
        report = self.merged()
        self.assertIsNone(runpy.run_path(str(SCRIPT))["validate_report"](report))
        self.assertEqual(history.history_windows(report), ((10, 12), (20, 22)))
        result = history.crosscheck(report, snapshot.from_payload(self.production))
        self.assertIs(result["independent"], False)
        self.assertEqual(result["sources"][0]["usage_rows"], 2)
        self.assertEqual(result["sources"][1]["dedup_rows"], 2)
        self.assertFalse(result["sources"][0]["states"]["users"]["mutable_changed"])

    def test_deltas_ignore_new_rows_and_expose_config_changes(self):
        report = self.merged()
        items = self.production["items"]
        items["users"][0].update(balance="11.00000000", deleted_at=TIME)
        items["users"].append(dict(items["users"][1], id=3, balance="100000"))
        items["api_keys"][0].update(quota="3.00", group_id=2)
        items["user_subscriptions"][0]["status"] = "expired"
        items["accounts"][0]["quota_limit"] = None
        items["user_platform_quotas"][0]["daily_usage_usd"] = "3.00000001"
        result = history.crosscheck(report, snapshot.from_payload(self.production))
        states = result["sources"][0]["states"]
        self.assertEqual(states["users"]["deltas"]["balance"], "-0.00000001")
        self.assertEqual(states["users"]["added_rows"], 1)
        self.assertEqual(states["users"]["deleted_rows_delta"], 1)
        self.assertEqual(states["api_keys"]["changed_config_fields"], 2)
        self.assertEqual(states["accounts"]["deltas"]["quota_limit"], "-1.00")
        self.assertEqual(states["user_platform_quotas"]["deltas"]["daily_usage_usd"], "2.00000001")
        self.assertIn("status", states["user_subscriptions"]["changed_config_sha256"])
        self.assertNotIn("expired", json.dumps(result))

    def test_offsetting_balance_changes_do_not_disappear(self):
        report = self.merged()
        rows = self.production["items"]["users"]
        rows[0]["balance"], rows[1]["balance"] = rows[1]["balance"], rows[0]["balance"]
        state = history.crosscheck(report, snapshot.from_payload(self.production))["sources"][0]["states"]["users"]
        self.assertTrue(state["mutable_changed"])
        self.assertEqual(state["deltas"]["balance"], "0.00000000")

    def test_hot_to_cold_migration_keeps_common_identity(self):
        report = self.merged()
        for item in self.production["history"]:
            row = item[HOT].pop()
            del row["id"]
            item[COLD].insert(0, dict(row, archived_at=TIME))
        history.crosscheck(report, snapshot.from_payload(self.production))

    def test_ledger_and_identity_changes_rejected_even_with_new_snapshot_hashes(self):
        report = self.merged()
        for change in (
            lambda p: p["history"].pop(),
            lambda p: p["history"].reverse(),
            lambda p: p["history"][0][USAGE][0].update(actual_cost="1.00000001"),
            lambda p: p["history"][1][USAGE][1].update(account_id=2),
            lambda p: p["history"][0][HOT][0].update(request_fingerprint="0" * 64),
            lambda p: p["history"][1][COLD].clear(),
            lambda p: p["history"][1][COLD][0].update(created_at=TIME.replace("17", "16")),
            lambda p: p["items"]["users"].pop(),
            lambda p: p["items"]["api_keys"][0].update(user_id=2),
            lambda p: p["items"]["user_platform_quotas"][0].update(platform="changed"),
        ):
            payload = copy.deepcopy(self.production)
            change(payload)
            with self.subTest(change=change), self.assertRaises(ValueError):
                history.crosscheck(report, snapshot.from_payload(payload))
        bad = snapshot.from_payload(self.production)
        bad["items"]["users"][0]["balance"] = "1"
        with self.assertRaises(ValueError):
            history.crosscheck(report, bad)

    def test_release_is_required_and_daily_only_extends_coverage(self):
        report = self.merged()
        single = history._report([s for s in report["sources"] if s["source_kind"] == "release"])
        self.assertEqual(history.history_windows(single), ((10, 12),))
        self.production["history"] = self.production["history"][:1]
        result = history.crosscheck(single, snapshot.from_payload(self.production))
        self.assertEqual(len(result["sources"]), 1)
        self.assertFalse(result["independent"])

    def test_release_pin_and_strict_fields_are_mandatory(self):
        report = self.merged()
        for change in (
            lambda r: r.update(schema=True),
            lambda r: r.update(source_profile=296.0),
            lambda r: r.update(independent=0),
            lambda r: r["sources"].pop(0),
            lambda r: r["sources"].clear(),
            lambda r: r["sources"][0].update(r["sources"][1]),
            lambda r: r["sources"][0].update(ciphertext_sha256="0" * 64),
            lambda r: r["sources"][0].update(manifest_sha256="0" * 64),
            lambda r: r["sources"][0].update(recovery_evidence_sha256="0" * 64),
            lambda r: r["sources"][0].update(secret="raw"),
            lambda r: r["sources"][0]["ledger"].update(dedup_rows=0),
            lambda r: r["sources"][0]["ledger"].update(usage_max_id=True),
            lambda r: r["sources"][0]["states"]["users"]["totals"].update(balance="NaN"),
        ):
            bad = copy.deepcopy(report)
            change(bad)
            bad["report_sha256"] = history._digest({**history.HEADER, "sources": bad["sources"]})
            with self.subTest(change=change), self.assertRaises(ValueError):
                history.validate_report(bad)
        report["sources"][0]["states"]["users"]["totals"]["balance"] = "999"
        with self.assertRaises(ValueError):
            history.validate_report(report)

    def test_untrusted_source_fails_before_docker(self):
        for change in ({"restore_verified": 1}, {"network_none": False}, {"release_id": "wrong"},
                       {"drill_id": "wrong"}, {"source_profile": 295}, {"database": "sub2api"},
                       {"restored_at": True}, {"dump_sha256": "not-digest"}, {"unexpected": "data"}):
            with self.subTest(change=change):
                self.assertEqual(self.capture(updates=change, success=False), 0)
        self.assertEqual(self.capture(bad_cipher=True, success=False), 0)

    def test_isolation_rechecked_and_errors_redacted(self):
        for idx, value in ((0, "1" * 64), (1, "/sub2api-postgres"), (2, "sha256:" + "1" * 64),
                           (3, False), (5, "bridge"), (6, True), (7, {"5432": [{}]}),
                           (8, {"5432": [{}]}), (9, [{"Type": "bind"}])):
            inspected = inspect_result()
            inspected[idx] = value
            with self.subTest(field=idx):
                self.assertEqual(self.capture(inspected=inspected, success=False), 1)
        restarted = inspect_result()
        restarted[4] = "changed"
        self.assertEqual(self.capture(end=restarted, success=False), 3)
        self.assertEqual(self.capture(fail_exec=True, success=False), 2)

    def test_invalid_merge_never_replaces_an_existing_report(self):
        single = self.capture()
        output = self.root / "report"
        args = ["merge", "--output", output, single]
        self.invoke([*args, single], False)
        self.assertFalse(output.exists())
        bad = self.root / "bad"
        for raw in (b" " * 40961, b'{"schema":1,"schema":2}', b"not json"):
            bad.write_bytes(raw)
            self.invoke([*args, bad], False)
            self.assertFalse(output.exists())
        output.write_bytes(b"keep")
        self.invoke([*args, self.capture(1)], False)
        self.assertEqual(output.read_bytes(), b"keep")


if __name__ == "__main__":
    unittest.main()
