"""纯离线。即使本机安装了 Docker，也只用模拟的 psql 输出。"""
import copy
import importlib.util
import json
import subprocess
import unittest
from pathlib import Path
from unittest.mock import patch

SOURCE = Path(__file__).resolve().parents[2] / "maintenance/release/billing_snapshot.py"
SPEC = importlib.util.spec_from_file_location("billing_snapshot", SOURCE)
snap = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(snap)

START = "2026-12-18T00:00:00.000000Z"
END = "2026-12-18T00:01:00.000000Z"
USAGE, HOT, COLD = "usage_logs", "usage_billing_dedup", "usage_billing_dedup_archive"
SUB, PLATFORM = "user_subscriptions", "user_platform_quotas"


def fixture():
    items = {t: [] for t in snap.COLUMNS}
    items["users"] = [dict(id=i, balance="10.00000000", frozen_balance="1", deleted_at=None)
                      for i in (1, 2)]
    items["api_keys"] = [
        dict(id=3, user_id=1, group_id=4, group_platform="openai", status="active",
             quota="3", quota_used="2", deleted_at=None,
             rate_limit_5h="5", rate_limit_1d="0", rate_limit_7d="0",
             usage_5h="0", usage_1d="0", usage_7d="0",
             window_5h_start=START, window_1d_start=START, window_7d_start=START)]
    items["accounts"] = [
        dict(id=5, type="apikey", platform="openai", deleted_at=None,
             quota_limit="8", quota_used="1", quota_daily_limit="5", quota_daily_used="1",
             quota_daily_start=START, quota_daily_reset_at=None,
             quota_weekly_limit=None, quota_weekly_used=None,
             quota_weekly_start=None, quota_weekly_reset_at=None)]
    windows = dict(user_id=1, deleted_at=None, daily_usage_usd="0", weekly_usage_usd="0",
                   monthly_usage_usd="0", daily_window_start=START, weekly_window_start=START,
                   monthly_window_start=START)
    items[SUB] = [dict(windows, id=6, group_id=4, starts_at=START, expires_at=END, status="active")]
    items[PLATFORM] = [dict(windows, id=7, platform="openai", daily_limit_usd="9",
                            weekly_limit_usd=None, monthly_limit_usd=None)]
    return {"captured_at": START, "items": items, "history": []}


def request(items, i=11, subscription=False):
    ident = dict(api_key_id=3, request_sha256="%064x" % i, created_at=START)
    items[USAGE].append(dict(
        ident, id=i, user_id=1, group_id=4, account_id=5,
        subscription_id=6 if subscription else None, billing_type=int(subscription),
        actual_cost="1.0000000050", total_cost="2", rate_multiplier="0.5",
        account_rate_multiplier="0.25", input_tokens=5, output_tokens=8, cache_read_tokens=0,
        cache_creation_tokens=0, image_count=0))
    items[HOT].append(dict(ident, id=i + 9, request_fingerprint="b" * 64))


def settled(before, subscription=False):
    raw = copy.deepcopy(before)
    raw["captured_at"] = END
    items = raw["items"]
    request(items, subscription=subscription)
    if not subscription:
        items["users"][0]["balance"] = "8.99999999"
    items["accounts"][0].update(quota_used="1.5", quota_daily_used="1.5")
    items["api_keys"][0].update(quota_used="3.00000001", status="quota_exhausted",
                                usage_5h="1.00000001", usage_1d="1.00000001", usage_7d="1.00000001")
    for row in items[SUB if subscription else PLATFORM]:
        for p in ("daily", "weekly", "monthly"):
            row[p + "_usage_usd"] = "1.00000001" if subscription else "1.0000000050"
    return raw


def freeze(raw):
    return snap.from_payload(copy.deepcopy(raw))


def archive(items):
    row = items[HOT].pop()
    del row["id"]
    items[COLD].append(dict(row, archived_at=END))


class BillingSnapshotTests(unittest.TestCase):
    @patch.object(snap.subprocess, "run")
    def test_single_private_read_transaction_with_two_indexed_windows(self, run):
        raw = fixture()
        request(raw["items"])
        window = {k: copy.deepcopy(raw["items"][k]) for k in (USAGE, HOT, COLD)}
        archive(window)
        raw["history"] = [window, window]
        run.return_value.stdout = json.dumps(raw).encode()
        data = snap.capture(history_windows=((11, 11), (11, 11)))
        self.assertEqual(data["watermarks"]["dedup_max_id"], 20)
        self.assertEqual(data["counts"][USAGE], 1)
        self.assertEqual(data["history"][0][COLD], window[COLD])
        run.assert_called_once()
        args, opts = run.call_args
        self.assertEqual(args[0][:5], ["docker", "exec", "-i", "sub2api-postgres", "psql"])
        self.assertIn("ON_ERROR_STOP=1", args[0])
        self.assertIs(opts["stderr"], subprocess.DEVNULL)
        self.assertTrue(opts["check"])
        self.assertLess(opts["timeout"], 120)
        sql = opts["input"].decode()
        self.assertEqual(sql.count("BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY"), 1)
        self.assertEqual(sql.count("COMMIT;"), 1)
        self.assertEqual(sql.count("BETWEEN 11 AND 11 ORDER BY id LIMIT 2049"), 2)
        self.assertEqual(sql.count("ORDER BY id DESC LIMIT 2048"), 2)
        self.assertIn("d.request_id = k.request_id AND d.api_key_id = k.api_key_id", sql)
        self.assertNotIn("ORDER BY archived_at", sql)
        self.assertIn("statement_timeout", sql)
        self.assertNotRegex(sql, r"(?i)\b(email|credentials|password|count|sum|copy|update|insert)\b")
        self.assertNotIn("request_id", json.dumps(data))

    @patch.object(snap.subprocess, "run")
    def test_capture_rejects_bad_bounds_and_incomplete_results(self, run):
        for windows in (((True, 9),), (("1", 2),), ((1, 2),) * 3, ((5, 4),), ((0, 3),),
                        ((1, 2**63),), ((1, "1; SELECT 1"),)):
            with self.assertRaises(ValueError):
                snap.capture(windows)
        run.assert_not_called()
        run.return_value.stdout = json.dumps(fixture()).encode()
        with self.assertRaises(ValueError):
            snap.capture(((1, 2),))
        for data in (b"{}", b'{"secret":1,"secret":2}', b"{} {}", b"secret"):
            run.return_value.stdout = data
            with self.assertRaises((ValueError, RuntimeError)) as exc:
                snap.capture()
            self.assertNotIn("secret", str(exc.exception))

    @patch.object(snap.subprocess, "run")
    def test_capture_errors_are_sanitized(self, run):
        for error in (subprocess.TimeoutExpired("customer", 30),
                      subprocess.CalledProcessError(1, "customer"), OSError("customer")):
            run.side_effect = error
            with self.assertRaises(RuntimeError) as exc:
                snap.capture()
            self.assertNotIn("customer", str(exc.exception))

    def test_strict_schema_hash_and_watermarks(self):
        raw = fixture()
        request(raw["items"])
        good = freeze(raw)
        self.assertIsNone(snap.validate(json.loads(json.dumps(good))))
        for change in (
            lambda s: s.update(schema=True), lambda s: s.update(unexpected=None),
            lambda s: s["counts"].update(api_keys=True), lambda s: s["counts"].pop(PLATFORM),
            lambda s: s["sha256"].update(users="a" * 64),
            lambda s: s["watermarks"].update(usage_max_id=11.0),
            lambda s: s["watermarks"].update(usage_max_created_at=END),
            lambda s: s.update(captured_at="2026-99-31T00:00:00.000000Z"),
            lambda s: s["items"]["accounts"][0].update(quota_used="2"),
            lambda s: s["items"][USAGE][0].update(input_tokens=6),
            lambda s: s.update(history_sha256="a" * 64),
        ):
            bad = copy.deepcopy(good)
            change(bad)
            with self.assertRaises(ValueError):
                snap.validate(bad)

    def test_invalid_rows_even_with_recomputed_digest(self):
        for change in (
            lambda i: i["users"].reverse(), lambda i: i["users"][0].update(id=True),
            lambda i: i["users"][0].update(frozen_balance="-1"),
            lambda i: i["users"][0].update(balance=1.25),
            lambda i: i["users"][0].update(balance="NaN"),
            lambda i: i["accounts"][0].update(quota_used="1e400"),
            lambda i: i["api_keys"][0].update(key="secret"),
            lambda i: i[USAGE][0].update(request_sha256=None),
            lambda i: i[HOT][0].update(request_fingerprint="secret"),
            lambda i: i[PLATFORM].append(dict(i[PLATFORM][0], id=42)),
            lambda i: i[HOT].append(dict(i[HOT][0], id=42)),
        ):
            raw = fixture()
            request(raw["items"])
            change(raw["items"])
            with self.assertRaises(ValueError):
                freeze(raw)

    def test_balance_and_subscription_use_separate_meters(self):
        for subscription in (False, True):
            raw = fixture()
            before = freeze(raw)
            after = freeze(settled(raw, subscription))
            report = snap.delta(before, after)
            self.assertEqual(report["usage_added"], 1)
            self.assertEqual(report["dedup_added"], 1)
            self.assertEqual(report["historical_quota"], "unproven")
            self.assertNotIn("verified", json.dumps(report))
            self.assertEqual(report["changed"], {
                "users": int(not subscription), "api_keys": 1, "accounts": 1,
                SUB: int(subscription), PLATFORM: int(not subscription)})
            with self.assertRaises(ValueError):
                snap.assert_equal(before, after)

    def test_empty_platform_history_and_capture_time_only(self):
        raw = fixture()
        raw["items"][PLATFORM] = []
        before = freeze(raw)
        later = freeze(dict(raw, captured_at=END))
        self.assertIsNone(snap.assert_equal(before, later))
        self.assertEqual(snap.delta(before, later)["usage_added"], 0)
        self.assertEqual(snap.delta(before, freeze(settled(raw)))["changed"][PLATFORM], 0)
        with self.assertRaises(ValueError):
            snap.delta(later, before)

    def test_first_meter_window_and_unprovable_quota(self):
        before = fixture()
        before["items"]["api_keys"][0]["window_5h_start"] = None
        after = settled(before)
        with self.assertRaisesRegex(ValueError, "not initialized"):
            snap.delta(freeze(before), freeze(after))
        after["items"]["api_keys"][0]["window_5h_start"] = START
        self.assertEqual(snap.delta(freeze(before), freeze(after))["usage_added"], 1)
        after["items"][USAGE][0]["actual_cost"] = "0"
        with self.assertRaisesRegex(ValueError, "quota meter unavailable"):
            snap.delta(freeze(before), freeze(after))
        before["items"]["api_keys"][0]["group_platform"] = "composite"
        with self.assertRaisesRegex(ValueError, "platform ambiguous"):
            snap.delta(freeze(before), freeze(settled(before)))

    def test_precision_and_zero_net_transfer(self):
        before = fixture()
        before["items"]["users"][0]["balance"] = "999999999999.00000001"
        after = copy.deepcopy(before)
        after["items"]["users"][0]["balance"] = "999999999999.00000000"
        after["items"]["users"][1]["balance"] = "10.00000001"
        self.assertNotEqual(freeze(before)["sha256"]["users"], freeze(after)["sha256"]["users"])
        for check in (snap.assert_equal, snap.delta):
            with self.assertRaises(ValueError):
                check(freeze(before), freeze(after))

    def test_history_and_tail_reject_dangling_usage(self):
        before = fixture()
        request(before["items"])
        before["items"][HOT].clear()
        with self.assertRaisesRegex(ValueError, "missing dedup"):
            freeze(before)
        raw = fixture()
        raw["history"] = [{t: before["items"][t] for t in (USAGE, HOT, COLD)}]
        with self.assertRaisesRegex(ValueError, "missing dedup"):
            freeze(raw)

    def test_wrong_owner_or_single_meter_blocks_even_when_totals_match(self):
        before = fixture()
        for sub, table, updates in (
            (False, "users", {"frozen_balance": "0"}),
            (False, "api_keys", {"usage_7d": "1.00000000"}),
            (False, "api_keys", {"status": "active"}),
            (False, "api_keys", {"quota": "999"}),
            (False, "accounts", {"quota_daily_used": "1.50000000000001"}),
            (False, "accounts", {"quota_weekly_used": "0"}),
            (False, PLATFORM, {"monthly_usage_usd": "1.00000001"}),
            (False, PLATFORM, {"daily_window_start": END}),
            (False, USAGE, {"user_id": 2}),
            (True, SUB, {"daily_usage_usd": "1.0000000050"}),
            (True, USAGE, {"subscription_id": 99}),
            (True, USAGE, {"group_id": 99}),
        ):
            after = settled(before, sub)
            after["items"][table][0].update(updates)
            with self.subTest(table=table, updates=updates), self.assertRaises(ValueError):
                snap.delta(freeze(before), freeze(after))
        after = settled(before)
        a, b = after["items"]["users"]
        a["balance"], b["balance"] = b["balance"], a["balance"]
        with self.assertRaises(ValueError):
            snap.delta(freeze(before), freeze(after))

    def test_ledger_rewrite_missing_and_duplicate_requests(self):
        before = fixture()
        request(before["items"], 1)
        for change in (
            lambda i: i[HOT].pop(), lambda i: i[USAGE].pop(),
            lambda i: i[HOT][0].update(request_fingerprint="f" * 64),
            lambda i: i[USAGE][0].update(input_tokens=12),
            lambda i: i[HOT][-1].update(request_sha256="c" * 64),
            lambda i: i[USAGE].pop(0), lambda i: i[HOT].pop(0),
            lambda i: i[HOT][-1].update(api_key_id=5),
        ):
            after = settled(before)
            change(after["items"])
            with self.assertRaises(ValueError):
                snap.delta(freeze(before), freeze(after))
        items = before["items"]
        old = items[HOT][0]
        archive(items)
        valid = freeze(before)
        items[HOT].append(old)
        with self.assertRaises(ValueError):
            freeze(before)
        items[HOT].clear()
        items[COLD][0]["archived_at"] = START
        with self.assertRaises(ValueError):
            snap.assert_equal(valid, freeze(before))

    def test_window_rollover_requires_overlap(self):
        with patch.object(snap, "WINDOW", 2):
            before = fixture()
            request(before["items"], 1)
            request(before["items"], 3)
            after = settled(before)
            for t in (USAGE, HOT):
                after["items"][t].pop(0)
            self.assertEqual(snap.delta(freeze(before), freeze(after))["usage_added"], 1)
            for t in (USAGE, HOT):
                after["items"][t].pop(0)
            request(after["items"], 15)
            with self.assertRaisesRegex(ValueError, "discontinuity"):
                snap.delta(freeze(before), freeze(after))

    def test_fixed_history_window_must_remain_identical(self):
        before = fixture()
        window = {k: [] for k in (USAGE, HOT, COLD)}
        request(window, 3)
        before["history"] = [window]
        after = copy.deepcopy(before)
        after["history"][0][HOT][0]["request_fingerprint"] = "d" * 64
        for check in (snap.assert_equal, snap.delta):
            with self.assertRaises(ValueError):
                check(freeze(before), freeze(after))


if __name__ == "__main__":
    unittest.main()
