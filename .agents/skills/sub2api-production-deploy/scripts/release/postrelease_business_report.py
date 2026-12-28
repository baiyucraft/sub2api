"""Reduce cursor rows on the database host. Validate the aggregate again locally."""

import json
import re
import sys


MAX_REPORT_BYTES = 16 * 1024
KINDS = {'balance', 'subscription'}
BASES = {'group_pct', 'group_fixed', 'user_pct', 'frozen', 'base', 'unknown', 'no_sample'}
SYNC_USERS = {
    'computed_gap_users', 'natural_grants_users', 'multi_step_matched', 'today_raw_multi_matched',
    'unmatched_short', 'unmatched_over', 'pending_floor', 'ambiguous_users', 'gap_with_draw',
    'gap_with_today_crossing',
}
SYNC_COUNTS = SYNC_USERS | {'sampled_users', 'duplicate_indices', 'gap_credits', 'closed_day_gap_credits'}


def require(condition):
    if not condition:
        raise ValueError('invalid business evidence')


def unique_object(pairs):
    result = dict(pairs)
    require(len(result) == len(pairs))
    return result


def fields(row, counts, flags, labels=None):
    labels = labels or {}
    require(type(row) is dict and set(row) == counts | flags | set(labels))
    require(all(type(row[key]) is int and 0 <= row[key] < 10**15 for key in counts))
    require(all(type(row[key]) is bool for key in flags))
    require(all(row[key] in allowed for key, allowed in labels.items()))


def check_sync(row, batch=None):
    fields(row, SYNC_COUNTS if batch is None else SYNC_COUNTS | {'batch'}, {'capped', 'usable'})
    if batch is not None:
        require(row['batch'] == batch)
    count = row['sampled_users']
    require(count <= (8 if batch is None else 1) and (row['usable'] or not count))
    require(all(row[key] <= count for key in SYNC_USERS))
    require(row['unmatched_short'] + row['unmatched_over'] <= count)
    require(row['closed_day_gap_credits'] <= row['gap_credits'])
    require(bool(row['gap_credits']) == bool(row['unmatched_short']))
    require(row['today_raw_multi_matched'] <= row['multi_step_matched'] <= row['natural_grants_users'])
    require(max(row['gap_with_draw'], row['gap_with_today_crossing']) <= row['unmatched_short'])


def validate(report):
    require(set(report) == {'snapshot_us', 'migrations', 'publication', 'billing', 'sync'})
    require(type(report['snapshot_us']) is int and 10**15 <= report['snapshot_us'] < 10**16)
    fields(report['migrations'], {'exact_migrations', 'missing', 'altered', 'matching_names', 'relations'},
           {'late_trigger', 'credit_key', 'read_only', 'time_valid'})
    require(report['migrations']['read_only'] and report['migrations']['time_valid'])
    publication = report['publication']
    fields(publication, {'sampled', 'inconsistent', 'qualified', 'now_differs_from_frozen_32'},
           {'covered', 'capped'}, {'publication': {'published', 'no_sample', 'insufficient'}})
    require(max(publication['qualified'], publication['inconsistent']) <= publication['sampled'] <= 1000)
    require(publication['now_differs_from_frozen_32'] <= min(32, publication['sampled']))
    billing = report['billing']
    require(type(billing) is list and 2 <= len(billing) <= 12)
    counters = {'positive_paid', 'explicit_zero', 'type_conflicts', 'rate_deltas', 'cost_deltas'}
    for row in billing:
        fields(row, counters | {'sampled'}, {'capped'}, {'kind': KINDS, 'rate_basis': BASES})
        require(all(row[key] <= row['sampled'] for key in counters))
        require((row['rate_basis'] == 'no_sample') == (row['sampled'] == 0))
    require(len({row['capped'] for row in billing}) == 1 and sum(row['sampled'] for row in billing) <= 500)
    for kind in KINDS:
        bases = [row['rate_basis'] for row in billing if row['kind'] == kind]
        require(bases and len(bases) == len(set(bases)) and ('no_sample' not in bases or len(bases) == 1))
    check_sync(report['sync'])
    return report


def reduce_rows(text):
    lines = text.splitlines()
    require(14 <= len(lines) <= 24 and lines[-1] == '1' and re.fullmatch('[0-9]{16}', lines[0]))
    rows = [json.loads(line, object_pairs_hook=unique_object) for line in lines[1:-1]]
    batches = rows[-8:]
    for index, row in enumerate(batches):
        check_sync(row, index)
    sync = {key: sum(row[key] for row in batches) for key in sorted(SYNC_COUNTS)}
    for flag in ('capped', 'usable'):
        require(len({row[flag] for row in batches}) == 1)
        sync[flag] = batches[0][flag]
    return validate({'snapshot_us': int(lines[0]), 'migrations': rows[0], 'publication': rows[1],
                     'billing': rows[2:-8], 'sync': sync})


if __name__ == '__main__':
    try:
        payload = sys.stdin.read(16385)
        require(len(payload) <= 16384)
        report = json.dumps(reduce_rows(payload), separators=(',', ':'))
        require(len(report.encode('utf-8')) <= MAX_REPORT_BYTES)
        print('report=' + report)
    except Exception:
        sys.exit(1)
