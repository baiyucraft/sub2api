"""Independent read-only acceptance for the 317/318 activity and billing contracts."""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import re
import runpy
import shlex
import sys


SCRIPTS = Path(__file__).resolve().parent
runpy.run_path(str(SCRIPTS / 'release.py'))['_maintenance_imports'](SCRIPTS)
from release import postrelease_business_report as evidence
from release.production_snapshot import runtime_commit_script
from release.ssh import SSHRunner


SQL = SCRIPTS / 'release' / 'postrelease_business.sql'
SHANGHAI = timezone(timedelta(hours=8))
PROBE = r'''
check_idle() {
  local held
  [[ ! -e /opt/sub2api/releases/.active-release && ! -L /opt/sub2api/releases/.active-release ]]
  held=$(lslocks --noheadings --notruncate --output PATH)
  [[ $held != *sub2api-production-release.lock* && $held != *sub2api-backup-global.lock* && $held != *sub2api-maintenance* ]]
  [[ $(systemctl show sub2api-backup.service -p ActiveState --value) == inactive ]]
}
check_live() {
  local slot=/opt/sub2api/active-app ref
  check_idle
  [[ -f $slot && ! -L $slot ]]
  [[ $(sed -n 's/^container=//p' "$slot") == sub2api && $(sed -n 's/^port=//p' "$slot") == 18080 ]]
  [[ $(sed -n 's/^image_id=//p' "$slot") == "$image" && $(docker inspect -f '{{.Image}}' sub2api) == "$image" ]]
  ref=$(docker inspect -f '{{.Config.Image}}' sub2api)
  resolve_production_commit "$image" "$ref"
  [[ $production_current_commit_sha == "$commit" ]]
  current=$(docker inspect -f '{{.Id}}:{{.State.StartedAt}}:{{.State.Health.Status}}' sub2api sub2api-postgres sub2api-redis)
  [[ $(grep -c ':healthy$' <<<"$current") == 3 ]]
  [[ $(docker inspect -f '{{range .Config.Env}}{{if eq (index (split . "=") 0) "TZ"}}{{println .}}{{end}}{{end}}' sub2api) == TZ=Asia/Shanghai ]]
}
check_live </dev/null
before=$current
app_time=$(docker exec sub2api date +%s </dev/null)
[[ $app_time =~ ^[0-9]{10}$ ]]
check_idle </dev/null
rows=$(docker exec -i -e PGCONNECT_TIMEOUT=3 \
  -e 'PGOPTIONS=-c default_transaction_read_only=on -c statement_timeout=5000 -c lock_timeout=300 -c idle_in_transaction_session_timeout=8000' \
  sub2api-postgres timeout 19 psql -X -q -w -A -t -U sub2api -d sub2api -v ON_ERROR_STOP=1 \
  -v VERBOSITY=sqlstate -v live_at="$live_at" -v app_time="$app_time" -f - 2>&1)
check_live </dev/null
[[ $before == "$current" ]]
'''


def remote_script(commit: str, image: str, live_at: str) -> str:
    evidence.require(re.fullmatch('[0-9a-f]{40}', commit) and re.fullmatch('sha256:[0-9a-f]{64}', image))
    evidence.require(re.fullmatch(r'\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|[+-]\d{2}:\d{2})', live_at))
    timestamp = datetime.fromisoformat(live_at.replace('Z', '+00:00')).astimezone(SHANGHAI)
    reducer = Path(evidence.__file__).read_text(encoding='utf-8')
    return ('set +x\nset -Eeuo pipefail\n' + runtime_commit_script() + '\n'
            + f'commit={commit}\nimage={image}\nlive_at={timestamp.isoformat()}\n' + PROBE
            + 'python3 -I -B -S -c ' + shlex.quote(reducer) + ' <<<"$rows"\n')


def classify(report: dict) -> str:
    migration = report['migrations']
    publication = report['publication']
    billing = report['billing']
    sync = report['sync']
    if sync['duplicate_indices']:
        sync['sync_status'] = 'duplicate_index'
    elif not sync['usable'] or sync['ambiguous_users'] or sync['unmatched_over']:
        sync['sync_status'] = 'insufficient'
    elif not sync['sampled_users']:
        sync['sync_status'] = 'no_sample'
    elif not sync['natural_grants_users']:
        sync['sync_status'] = 'no_natural_grant'
    elif sync['unmatched_short'] or sync['pending_floor']:
        sync['sync_status'] = 'insufficient'
    else:
        sync['sync_status'] = 'sample_consistent'
    paid = {kind: sum(row['positive_paid'] for row in billing if row['kind'] == kind)
            for kind in sorted(evidence.KINDS)}
    paid['frozen'] = sum(row['positive_paid'] for row in billing if row['rate_basis'] == 'frozen')
    report['positive_paid'] = paid
    if (migration['exact_migrations'] != 2 or migration['matching_names'] != 2 or migration['missing']
            or migration['altered'] or migration['relations'] != 4 or not migration['late_trigger']
            or not migration['credit_key'] or publication['inconsistent']
            or any(row['type_conflicts'] or row['rate_deltas'] or row['cost_deltas'] for row in billing)
            or sync['unmatched_over'] or sync['duplicate_indices']):
        return 'review'
    if (not publication['covered'] or publication['publication'] != 'published' or not publication['qualified']
            or not all(paid.values()) or any(row['rate_basis'] == 'unknown' for row in billing)
            or sync['sync_status'] != 'sample_consistent' or not sync['today_raw_multi_matched']):
        return 'insufficient'
    return 'sample_consistent'


def run(commit: str, image: str, live_at: str) -> dict:
    script = remote_script(commit, image, live_at)
    query = SQL.read_bytes()
    runner = SSHRunner(require_environment=True)
    runner.event_log_path = runner.release_id = runner.deployment_mode = None
    runner.assert_configuration_current()
    result = runner.run_with_input('racknerd', script, {'report'}, query, timeout=25)
    report = evidence.validate(json.loads(result.values['report'], object_pairs_hook=evidence.unique_object))
    stamp = datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(microseconds=report.pop('snapshot_us'))
    snapshot = stamp.astimezone(SHANGHAI)
    start = datetime.fromisoformat(live_at.replace('Z', '+00:00')).astimezone(SHANGHAI)
    evidence.require(start < snapshot)
    today = snapshot.replace(hour=0, minute=0, second=0, microsecond=0)
    report.update(commit=commit, image_id=image, sql_sha256=hashlib.sha256(query).hexdigest(),
                  live_at=start.isoformat(), snapshot_at=snapshot.isoformat(),
                  billing_from=max(start, today, snapshot - timedelta(minutes=15)).isoformat(),
                  sync_from=max(start, today, snapshot - timedelta(minutes=30)).isoformat())
    report['status'] = classify(report)
    return report


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument('--commit', required=True)
    parser.add_argument('--image-id', required=True)
    parser.add_argument('--live-at', required=True, help='Verified cutover timestamp with UTC offset')
    parser.add_argument('--execute-read-only', action='store_true', required=True)
    args = parser.parse_args(argv)
    try:
        report = run(args.commit, args.image_id, args.live_at)
    except (Exception, KeyboardInterrupt):
        print('{"status":"insufficient","reason":"probe_failed"}')
        return 1
    print(json.dumps(report, sort_keys=True))
    return {'sample_consistent': 0, 'insufficient': 2, 'review': 3}[report['status']]


if __name__ == '__main__':
    sys.exit(main())
