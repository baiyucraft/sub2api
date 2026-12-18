"""296 停写核账的数据库可见证据。调用方只可将快照保存在 root 私有目录。

状态表逐行采集。大表只取有索引的尾部及至多两个历史 ID 区间，归档按联合
主键查。所有计数和摘要仅涵盖返回行，不能证明历史完整或缓存已结清。
"""
import hashlib
import json
import re
import subprocess
from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP, localcontext

WINDOW = 2048
_MAX_ID = 2**63 - 1
_USAGE = "usage_logs"
_HOT = "usage_billing_dedup"
_COLD = "usage_billing_dedup_archive"
_EVENTS = (_USAGE, _HOT, _COLD)
_PERIODS = ("daily", "weekly", "monthly")
_RATES = ("5h", "1d", "7d")
_USAGE_FIELDS = tuple(p + "_usage_usd" for p in _PERIODS)
_STARTS = tuple(p + "_window_start" for p in _PERIODS)
_LIMITS = tuple(p + "_limit_usd" for p in _PERIODS)
_ACCOUNT_LIMITS = ("quota_limit", "quota_daily_limit", "quota_weekly_limit")
_KEY_LIMITS = tuple("rate_limit_" + p for p in _RATES)
_KEY_USAGE = tuple("usage_" + p for p in _RATES)
_KEY_STARTS = tuple("window_" + p + "_start" for p in _RATES)
_ACCOUNT_USAGE = ("quota_used", "quota_daily_used", "quota_weekly_used")
_ACCOUNT_TIMES = ("quota_daily_start", "quota_weekly_start",
                  "quota_daily_reset_at", "quota_weekly_reset_at")
_DEDUP = ("api_key_id", "request_sha256", "request_fingerprint", "created_at")
_TOKENS = ("input_tokens", "output_tokens", "cache_creation_tokens", "cache_read_tokens",
           "image_count")
MUTABLE = {
    "users": ("balance", "frozen_balance"),
    "api_keys": ("quota_used", "status") + _KEY_USAGE + _KEY_STARTS,
    "accounts": _ACCOUNT_USAGE + _ACCOUNT_TIMES,
    "user_subscriptions": _USAGE_FIELDS + _STARTS,
    "user_platform_quotas": _USAGE_FIELDS + _STARTS,
}
COLUMNS = {
    "users": ("id", "deleted_at") + MUTABLE["users"],
    "api_keys": ("id", "user_id", "group_id", "group_platform", "deleted_at", "quota")
                + _KEY_LIMITS + MUTABLE["api_keys"],
    "accounts": ("id", "type", "platform", "deleted_at") + _ACCOUNT_LIMITS + MUTABLE["accounts"],
    "user_subscriptions": ("id", "user_id", "group_id", "status", "starts_at", "expires_at",
                           "deleted_at") + MUTABLE["user_subscriptions"],
    "user_platform_quotas": ("id", "user_id", "platform", "deleted_at") + _LIMITS
                            + MUTABLE["user_platform_quotas"],
    _USAGE: ("id", "api_key_id", "request_sha256", "user_id", "account_id", "group_id",
             "subscription_id", "billing_type", "actual_cost", "total_cost", "rate_multiplier",
             "account_rate_multiplier", "created_at") + _TOKENS,
    _HOT: ("id",) + _DEDUP,
    _COLD: _DEDUP + ("archived_at",),
}
_AMOUNTS = frozenset(("balance", "frozen_balance", "quota", "actual_cost", "total_cost",
                      "rate_multiplier", "account_rate_multiplier") + _KEY_LIMITS + _KEY_USAGE
                     + _ACCOUNT_LIMITS + _ACCOUNT_USAGE + _LIMITS + _USAGE_FIELDS)
_TIMES = frozenset(("created_at", "archived_at", "deleted_at", "starts_at", "expires_at")
                   + _STARTS + _KEY_STARTS + _ACCOUNT_TIMES)


def _column(table, field):
    # 所有列都来自固定白名单。金额在 PostgreSQL 内转成文本，避免 JSON 浮点转换。
    if field == "request_sha256":
        return "encode(sha256(convert_to(NULLIF(t.request_id, ''), 'UTF8')), 'hex')"
    if field == "group_platform":
        return "(SELECT g.platform FROM public.groups g WHERE g.id = t.group_id)"
    if table == "accounts" and field.startswith("quota_"):
        return "t.extra->>'%s'" % field
    if field in _TIMES:
        return """to_char(t.%s AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US"Z"')""" % field
    return "t." + field + ("::text" if field in _AMOUNTS else "")


def _rows_sql(table, source):
    fields = ", ".join("%s AS %s" % (_column(table, f), f) for f in COLUMNS[table])
    order = "r.api_key_id, r.request_sha256 COLLATE \"C\"" if table == _COLD else "r.id"
    return ("(SELECT COALESCE(json_agg(r ORDER BY %s), '[]'::json) "
            "FROM (SELECT %s FROM %s t) r)" % (order, fields, source))


def _window_sql(bounds=None):
    # 两张大表只读索引尾段。LATERAL + LIMIT 保持冷热查找为逐键查询。
    # 冷表没有 archived_at 索引。时间水位只表示命中的归档行。
    cols = ", ".join("request_id" if f == "request_sha256" else f for f in COLUMNS[_USAGE])
    if bounds is None:
        tail = "ORDER BY id DESC LIMIT %d" % WINDOW
        extra = ("UNION SELECT api_key_id, request_id FROM "
                 "(SELECT api_key_id, request_id FROM public.usage_billing_dedup "
                 "ORDER BY id DESC LIMIT %d) hot_tail" % WINDOW)
    else:
        lo, hi = bounds
        tail = "WHERE id BETWEEN %d AND %d ORDER BY id LIMIT %d" % (lo, hi, WINDOW + 1)
        extra = ""
    queries = ["logs AS MATERIALIZED (SELECT %s FROM public.usage_logs %s)" % (cols, tail),
               "requests AS MATERIALIZED (SELECT DISTINCT api_key_id, request_id FROM logs %s)" % extra]
    for table in (_HOT, _COLD):
        queries.append(
            "%s AS (SELECT hit.* FROM requests k CROSS JOIN LATERAL "
            "(SELECT * FROM public.%s d WHERE d.request_id = k.request_id "
            "AND d.api_key_id = k.api_key_id LIMIT 2) hit)" % (table, table))
    pairs = []
    if bounds is None:
        pairs.extend("'%s', %s" % (t, _rows_sql(t, "public." + t)) for t in MUTABLE)
    pairs.extend("'%s', %s" % (t, _rows_sql(t, "logs" if t == _USAGE else t)) for t in _EVENTS)
    return "(WITH %s SELECT json_build_object(%s))" % (",\n".join(queries), ",\n".join(pairs))


def _snapshot_sql(history_windows):
    _require(type(history_windows) in (list, tuple) and len(history_windows) <= 2)
    for pair in history_windows:
        _require(type(pair) in (list, tuple) and len(pair) == 2
                 and all(type(i) is int for i in pair) and 0 < pair[0] <= pair[1] <= _MAX_ID)
    return """SELECT json_build_object(
        'captured_at', to_char(transaction_timestamp() AT TIME ZONE 'UTC',
                               'YYYY-MM-DD"T"HH24:MI:SS.US"Z"'),
        'items', %s,
        'history', json_build_array(%s))""" % (
            _window_sql(), ", ".join(_window_sql(w) for w in history_windows))


def _require(ok, reason="billing snapshot invalid"):
    if not ok:
        raise ValueError(reason)


# 可由历史库工具在其只读一致事务内复用，单行、单列、不含事务边界。
SNAPSHOT_SQL = _snapshot_sql(())


def _unique_object(pairs):
    obj = dict(pairs)
    _require(len(obj) == len(pairs))
    return obj


def capture(history_windows=()) -> dict:
    """只通过本机数据库容器的 stdin 执行固定 SQL。禁止回显原始输出及异常。"""
    sql = """BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;
SET LOCAL statement_timeout = '30s';
SET LOCAL lock_timeout = '3s';
SET LOCAL search_path = pg_catalog;
SET LOCAL TIME ZONE 'UTC';
%s;
COMMIT;
""" % _snapshot_sql(history_windows)
    try:
        result = subprocess.run(
            ["docker", "exec", "-i", "sub2api-postgres", "psql", "-X", "-qAt", "-w",
             "-v", "ON_ERROR_STOP=1", "-h", "/var/run/postgresql", "-U", "sub2api", "-d", "sub2api"],
            input=sql.encode("utf-8"), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=35, check=True)
        payload = json.loads(result.stdout, object_pairs_hook=_unique_object)
    except (OSError, subprocess.SubprocessError, ValueError, RecursionError):
        raise RuntimeError("billing snapshot capture failed") from None
    snapshot = from_payload(payload)
    _require(len(snapshot["history"]) == len(history_windows))
    for (lo, hi), window in zip(history_windows, snapshot["history"]):
        logs = window[_USAGE]
        _require(logs and logs[0]["id"] == lo and logs[-1]["id"] == hi,
                 "billing history window incomplete")
    return snapshot


def _keys(obj, names):
    _require(type(obj) is dict and obj.keys() == set(names))


def _timestamp(value, account=False):
    _require(type(value) is str)
    if account:
        _require(re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
                              r"(?:\.[0-9]{1,9})?(?:Z|[+-][0-9]{2}:[0-9]{2})", value))
    else:
        _require(re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
                              r"\.[0-9]{6}Z", value))
    try:
        datetime.fromisoformat(re.sub(r"(\.[0-9]{6})[0-9]+", r"\1", value).replace("Z", "+00:00"))
    except ValueError:
        raise ValueError("billing timestamp invalid") from None


def _check_row(table, row):
    _keys(row, COLUMNS[table])
    for field, value in row.items():
        if value is None:
            _require(field == "deleted_at" or field in _STARTS + _KEY_STARTS + _LIMITS
                     or (table == "accounts" and field.startswith("quota_"))
                     or (field == "group_id" and table in ("api_keys", _USAGE))
                     or field in ("group_platform", "subscription_id", "account_rate_multiplier",
                                  "image_count"))
        elif field in _AMOUNTS:
            _require(type(value) is str and re.fullmatch(
                r"-?(?:0|[1-9][0-9]{0,29})(?:\.[0-9]{1,20})?", value))
            _require(field == "balance" or Decimal(value) >= 0)
        elif field in _TIMES:
            _timestamp(value, field in _ACCOUNT_TIMES)
        elif field in ("request_sha256", "request_fingerprint"):
            _require(type(value) is str and re.fullmatch("[a-f0-9]{64}", value))
        elif field == "id" or field.endswith("_id"):
            _require(type(value) is int and 0 < value <= _MAX_ID)
        elif field in _TOKENS:
            _require(type(value) is int and 0 <= value <= _MAX_ID)
        elif field == "billing_type":
            _require(type(value) is int and value in (0, 1))
        else:
            _require(type(value) is str and re.fullmatch("[a-zA-Z0-9_.-]{1,64}", value))


def _identity(row):
    return row["api_key_id"], row["request_sha256"]


def _check_items(items, historical=False):
    _keys(items, _EVENTS if historical else COLUMNS)
    for table, rows in items.items():
        _require(type(rows) is list)
        if table in _EVENTS:
            _require(len(rows) <= (WINDOW if historical or table == _USAGE else 2 * WINDOW))
        prev = None
        for row in rows:
            _check_row(table, row)
            key = _identity(row) if table == _COLD else row["id"]
            _require(prev is None or prev < key, "billing items unordered or duplicated")
            prev = key
    logs = {_identity(r) for r in items[_USAGE]}
    hot = {_identity(r) for r in items[_HOT]}
    cold = {_identity(r) for r in items[_COLD]}
    _require(len(logs) == len(items[_USAGE]) and len(hot) == len(items[_HOT])
             and hot.isdisjoint(cold) and cold <= logs and logs <= (hot | cold),
             "billing request conflict or missing dedup")
    if historical:
        _require(logs and hot <= logs)
    else:
        _require(all(items[t] for t in ("users", "api_keys", "accounts")), "billing state missing")
        _require(all(_identity(r) in logs for r in items[_HOT][:-WINDOW]))
        active = [(r["user_id"], r["platform"]) for r in items["user_platform_quotas"]
                  if r["deleted_at"] is None]
        _require(len(active) == len(set(active)), "duplicate active platform quota")


def _sha(value):
    data = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(data.encode("ascii")).hexdigest()


def _watermarks(items):
    return {
        "usage_max_id": max((r["id"] for r in items[_USAGE]), default=0),
        "dedup_max_id": max((r["id"] for r in items[_HOT]), default=0),
        "usage_max_created_at": max((r["created_at"] for r in items[_USAGE]), default=None),
        "dedup_max_created_at": max((r["created_at"] for r in items[_HOT]), default=None),
        "archive_max_archived_at": max((r["archived_at"] for r in items[_COLD]), default=None),
    }


def from_payload(payload) -> dict:
    """为 PostgreSQL 返回的有序明细生成可复算的计数、水位与哈希。"""
    _keys(payload, ("captured_at", "items", "history"))
    _timestamp(payload["captured_at"])
    items, history = payload["items"], payload["history"]
    _check_items(items)
    _require(type(history) is list and len(history) <= 2)
    for window in history:
        _check_items(window, historical=True)
    return dict(payload, schema=1, counts={k: len(v) for k, v in items.items()},
                sha256={k: _sha(v) for k, v in items.items()}, history_sha256=_sha(history),
                watermarks=_watermarks(items))


def validate(snapshot) -> None:
    _keys(snapshot, ("schema", "captured_at", "items", "history", "counts", "sha256",
                     "history_sha256", "watermarks"))
    _require(type(snapshot["schema"]) is int and snapshot["schema"] == 1)
    _keys(snapshot["counts"], COLUMNS)
    _keys(snapshot["sha256"], COLUMNS)
    _require(all(type(n) is int for n in snapshot["counts"].values()))
    marks = snapshot["watermarks"]
    _require(type(marks) is dict and all(type(marks.get(k)) is int
                                        for k in ("usage_max_id", "dedup_max_id")))
    expected = from_payload({k: snapshot[k] for k in ("captured_at", "items", "history")})
    _require(snapshot == expected, "billing snapshot digest or watermark mismatch")


def assert_equal(before, after) -> None:
    """停写后只允许采集时间不同，业务时间、窗口、水位和所有明细逐项不变。"""
    validate(before)
    validate(after)
    _require(all(before[k] == after[k] for k in before if k != "captured_at"),
             "billing state changed after stop")


def _appended(old, new):
    # 序列可以跳号，但必须能看到旧水位以及完整重叠段。迟到、覆盖或删改都阻断。
    through = old[-1]["id"] if old else 0
    added = [r for r in new if r["id"] > through]
    _require(len(added) < WINDOW and (old + added)[-WINDOW:] == new,
             "billing event window discontinuity")
    return added


def _events(old, new):
    logs = _appended(old[_USAGE], new[_USAGE])
    hot = _appended(old[_HOT][-WINDOW:], new[_HOT][-WINDOW:])
    prior = {_identity(r) for t in _EVENTS for r in old[t]}
    added = {_identity(r) for r in logs}
    _require(added.isdisjoint(prior) and added == {_identity(r) for r in hot},
             "billing delta unmatched request")
    # 同一请求的指纹、原始时间及冷热位置必须稳定。只有离开窗口的旧行可以消失。
    visible = {_identity(r) for r in new[_USAGE]}
    for t in (_HOT, _COLD):
        previous = {_identity(r): r for r in old[t]}
        current = {_identity(r): r for r in new[t]}
        _require(all(key in added or previous.get(key) == row for key, row in current.items())
                 and (previous.keys() & visible) <= current.keys(), "billing dedup drift")
    return logs


def _amount(row, name):
    return Decimal(row[name] or "0")


def _charge(value):
    # 与 UsageBillingCommand.quantizeMonetaryFields 一样逐笔舍入。
    return value.quantize(Decimal("0.00000001"), rounding=ROUND_HALF_UP)


def _effects(old, logs):
    states = {t: {r["id"]: r for r in old[t]} for t in MUTABLE}
    platforms = {(r["user_id"], r["platform"]): r for r in old["user_platform_quotas"]
                 if r["deleted_at"] is None and any(r[f] is not None for f in _LIMITS)}
    metered = {uid for uid, _ in platforms}
    amounts = {}

    def lookup(table, ident):
        row = states[table].get(ident)
        _require(row is not None and row["deleted_at"] is None, "billing owner unavailable")
        return row

    def add(table, row, fields, value):
        for field in fields:
            key = table, row["id"], field
            amounts[key] = amounts.get(key, Decimal(0)) + value

    for log in logs:
        uid = log["user_id"]
        user = lookup("users", uid)
        key = lookup("api_keys", log["api_key_id"])
        account = lookup("accounts", log["account_id"])
        _require(key["user_id"] == uid and key["group_id"] == log["group_id"],
                 "billing key attribution mismatch")
        actual = _amount(log, "actual_cost")
        total = _amount(log, "total_cost")
        cost = _charge(actual)
        quota = _amount(key, "quota") > 0
        limited = any(_amount(key, f) > 0 for f in _KEY_LIMITS)
        platform = None
        if log["billing_type"] == 1:
            sub = lookup("user_subscriptions", log["subscription_id"])
            _require(sub["user_id"] == uid and sub["group_id"] == log["group_id"],
                     "billing subscription attribution mismatch")
            add("user_subscriptions", sub, _USAGE_FIELDS, cost)
        else:
            _require(log["subscription_id"] is None, "billing subscription unexpected")
            add("users", user, ("balance",), -cost)
            if uid in metered:
                route = key["group_platform"]
                _require(route and route != "composite" and route == account["platform"],
                         "billing quota platform ambiguous")
                platform = platforms.get((uid, route))
                if platform:
                    # 平台异步用量按实际费用计量，不经过命令的 8 位舍入。
                    add("user_platform_quotas", platform, _USAGE_FIELDS, actual)
        # 零倍率可能按原组价计量，usage_logs 不含 quotaMeterCost，无法复算时拒绝。
        _require(not (actual == 0 and total > 0 and (quota or limited or platform)),
                 "billing quota meter unavailable")
        if quota:
            add("api_keys", key, ("quota_used",), cost)
        if limited:
            add("api_keys", key, _KEY_USAGE, cost)
        if (account["type"].lower() in ("apikey", "bedrock", "service_account")
                and any(_amount(account, f) > 0 for f in _ACCOUNT_LIMITS) and total):
            _require(log["account_rate_multiplier"] is not None, "billing account rate absent")
            fee = _charge(total * _amount(log, "account_rate_multiplier"))
            add("accounts", account, ("quota_used",), fee)
            for period in ("daily", "weekly"):
                prefix = "quota_" + period
                if _amount(account, prefix + "_limit") > 0:
                    add("accounts", account, (prefix + "_used",), fee)
    return amounts


def _check_state(table, old, new, amounts):
    _require(len(old) == len(new), "billing state cardinality changed")
    changed = 0
    for a, b in zip(old, new):
        changed += int(a != b)
        for field in COLUMNS[table]:
            value = amounts.get((table, a["id"], field))
            if value:
                _require(b[field] is not None and _amount(b, field) == _amount(a, field) + value,
                         "billing amount mismatch: " + table + "." + field)
                continue
            if table == "api_keys" and field == "status" and a[field] == "active":
                if _amount(a, "quota_used") < _amount(a, "quota") <= _amount(b, "quota_used"):
                    _require(b[field] == "quota_exhausted", "billing key status mismatch")
                    continue
            # 首次使用可初始化空窗口。既有窗口重置或冻结变化没有可复算的流水。
            if a[field] is None:
                if field in _KEY_STARTS:
                    meter = _KEY_USAGE[_KEY_STARTS.index(field)]
                elif field in _STARTS and table == "user_platform_quotas":
                    meter = _USAGE_FIELDS[_STARTS.index(field)]
                elif field in ("quota_daily_start", "quota_weekly_start"):
                    meter = field[:-5] + "used"
                else:
                    meter = None
                if meter and not _amount(a, meter) and amounts.get((table, a["id"], meter)):
                    _require(b[field] is not None, "billing window not initialized")
                    continue
            _require(a[field] == b[field], "billing unexpected change: " + table + "." + field)
    return changed


def delta(before, after) -> dict:
    """只核对两次快照间可见的新增请求和逐项净变化，不保证历史结清。"""
    validate(before)
    validate(after)
    _require(before["captured_at"] <= after["captured_at"], "billing time regressed")
    _require(before["history"] == after["history"], "billing history window drift")
    old, new = before["items"], after["items"]
    logs = _events(old, new)
    with localcontext() as ctx:
        ctx.prec = 120
        amounts = _effects(old, logs)
        changed = {t: _check_state(t, old[t], new[t], amounts) for t in MUTABLE}
    return {"schema": 1, "historical_quota": "unproven", "usage_added": len(logs),
            "dedup_added": len(logs), "changed": changed}
