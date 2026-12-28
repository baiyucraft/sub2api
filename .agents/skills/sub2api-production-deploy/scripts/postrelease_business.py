"""Independent read-only acceptance for the 317/318 activity and billing contracts."""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import hashlib
import json
import logging
from pathlib import Path
import re
import runpy
import shlex
import sys


SCRIPTS = Path(__file__).resolve().parent
runpy.run_path(str(SCRIPTS / 'release.py'))['_maintenance_imports'](SCRIPTS)
from release import postrelease_business_report as evidence
from release.production_snapshot import runtime_commit_script
from release.ssh import RemoteCommandFailed, SSHRunner, SSH_TRANSPORT_ERRORS, UnexpectedRemoteStderr


SQL = SCRIPTS / 'release' / 'postrelease_business.sql'
SHANGHAI = timezone(timedelta(hours=8))
# Only these private remote exit codes can contribute a stage and failure to the report.
REMOTE_FAILURES = {
    40: ('pre_maintenance', 'active'),
    41: ('pre_maintenance', 'unverifiable'),
    42: ('pre_identity', 'mismatch'),
    43: ('pre_identity', 'unverifiable'),
    44: ('clock', 'invalid_app_time'),
    45: ('sql', 'execution_failed'),
    46: ('sql', 'connection_failed'),
    47: ('sql', 'timeout'),
    48: ('sql', 'lock_unavailable'),
    49: ('sql', 'cancelled_or_timed_out'),
    50: ('sql', 'preflight_failed'),
    51: ('sql', 'query_failed'),
    52: ('post_maintenance', 'active'),
    53: ('post_maintenance', 'unverifiable'),
    54: ('post_identity', 'mismatch'),
    55: ('post_identity', 'unverifiable'),
    56: ('post_identity', 'container_changed'),
    57: ('remote_report', 'invalid_rows'),
}


class ProbeFailure(ValueError):
    def __init__(self, stage: str, failure: str):
        super().__init__('business probe failed')
        self.stage = stage
        self.failure = failure


SQL_FAILURE_HANDLER = r'''
sqlstate_pattern=$'(^|\n)(psql:<stdin>:[0-9]+:[[:blank:]]*)?(ERROR|FATAL):[[:blank:]]+([0-9A-Z]{5})\r?($|\n)'
if [[ $status == 124 ]]; then
  exit 47
elif [[ $status == 2 ]]; then
  exit 46
elif [[ $status == 3 ]]; then
  if [[ $rows =~ $sqlstate_pattern ]]; then
    case "${BASH_REMATCH[4]}" in
      08*) exit 46 ;;
      55P03) exit 48 ;;
      57014) exit 49 ;;
      25P03) exit 47 ;;
      22012)
        first_row_pattern=$'^[0-9]{16}(\r?\n|$)'
        if [[ $rows =~ $first_row_pattern ]]; then
          exit 51
        fi
        exit 50
        ;;
    esac
  fi
  exit 51
fi
exit 45
'''


PROBE = r'''
check_idle() {
  local active=$1 failed=$2 held backup_state
  [[ ! -e /opt/sub2api/releases/.active-release && ! -L /opt/sub2api/releases/.active-release ]] || exit "$active"
  held=$(lslocks --noheadings --notruncate --output PATH) || exit "$failed"
  [[ $held != *sub2api-production-release.lock* && $held != *sub2api-backup-global.lock* && $held != *sub2api-maintenance* ]] || exit "$active"
  backup_state=$(systemctl show sub2api-backup.service -p ActiveState --value) || exit "$failed"
  case "$backup_state" in
    inactive) ;;
    active|activating|deactivating|reloading|refreshing) exit "$active" ;;
    *) exit "$failed" ;;
  esac
}
check_live() {
  local mismatch=$1 failed=$2 slot=/opt/sub2api/active-app ref slot_container slot_port slot_image live_image tz
  check_idle "$3" "$4"
  [[ -f $slot && ! -L $slot ]] || exit "$failed"
  slot_container=$(sed -n 's/^container=//p' "$slot") || exit "$failed"
  slot_port=$(sed -n 's/^port=//p' "$slot") || exit "$failed"
  slot_image=$(sed -n 's/^image_id=//p' "$slot") || exit "$failed"
  [[ $slot_container == sub2api && $slot_port == 18080 && $slot_image == "$image" ]] || exit "$mismatch"
  live_image=$(docker inspect -f '{{.Image}}' sub2api) || exit "$failed"
  [[ $live_image == "$image" ]] || exit "$mismatch"
  ref=$(docker inspect -f '{{.Config.Image}}' sub2api) || exit "$failed"
  resolve_production_commit "$image" "$ref" || exit "$failed"
  [[ $production_current_commit_sha == "$commit" ]] || exit "$mismatch"
  current=$(docker inspect -f '{{.Id}}:{{.State.StartedAt}}:{{.State.Health.Status}}' sub2api sub2api-postgres sub2api-redis) || exit "$failed"
  [[ $(grep -c ':healthy$' <<<"$current") == 3 ]] || exit "$mismatch"
  tz=$(docker inspect -f '{{range .Config.Env}}{{if eq (index (split . "=") 0) "TZ"}}{{println .}}{{end}}{{end}}' sub2api) || exit "$failed"
  [[ $tz == TZ=Asia/Shanghai ]] || exit "$mismatch"
}
check_live </dev/null 42 43 40 41
before=$current
app_time=$(docker exec sub2api date +%s </dev/null) || exit 44
[[ $app_time =~ ^[0-9]{10}$ ]] || exit 44
check_idle </dev/null 40 41
# Only docker exec -i may read SSH stdin. Collect output until the command succeeds
# and the final identity checks pass. The SQLSTATE matcher never returns raw text.
if rows=$(docker exec -i -e PGCONNECT_TIMEOUT=3 -e LC_ALL=C \
  -e 'PGOPTIONS=-c default_transaction_read_only=on -c statement_timeout=5000 -c lock_timeout=300 -c idle_in_transaction_session_timeout=8000' \
  sub2api-postgres timeout 19 psql -X -q -w -A -t -U sub2api -d sub2api -v ON_ERROR_STOP=1 \
  -v VERBOSITY=sqlstate -v live_at="$live_at" -v app_time="$app_time" -f - 2>&1); then
  :
else
  status=$?
  SQL_FAILURE_HANDLER
fi
check_live </dev/null 54 55 52 53
[[ $before == "$current" ]] || exit 56
'''
PROBE = PROBE.replace('  SQL_FAILURE_HANDLER', SQL_FAILURE_HANDLER.replace('\n', '\n  ').rstrip())


def remote_script(commit: str, image: str, live_at: str) -> str:
    try:
        evidence.require(re.fullmatch('[0-9a-f]{40}', commit) and re.fullmatch('sha256:[0-9a-f]{64}', image))
        evidence.require(re.fullmatch(r'\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|[+-]\d{2}:\d{2})', live_at))
        timestamp = datetime.fromisoformat(live_at.replace('Z', '+00:00')).astimezone(SHANGHAI)
    except (TypeError, ValueError, OverflowError):
        raise ProbeFailure('local_input', 'invalid_target') from None
    reducer = Path(evidence.__file__).read_text(encoding='utf-8')
    return ('set +x\nset -Eeuo pipefail\n' + runtime_commit_script() + '\n'
            + f'commit={commit}\nimage={image}\nlive_at={timestamp.isoformat()}\n' + PROBE
            + 'python3 -I -B -S -c ' + shlex.quote(reducer) + ' <<<"$rows" || exit 57\n')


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


def ssh_runtime_failure(error: RuntimeError) -> tuple[str, str]:
    message = str(error)
    if (message == 'racknerd returned non-structured output'
            or message.startswith('racknerd returned an undeclared field:')
            or message.startswith('racknerd omitted required fields:')):
        return 'remote_report', 'invalid_envelope'
    return 'ssh', 'connection_failed'


def run(commit: str, image: str, live_at: str) -> dict:
    try:
        script = remote_script(commit, image, live_at)
        query = SQL.read_bytes()
        runner = SSHRunner(require_environment=True)
        runner.event_log_path = runner.release_id = runner.deployment_mode = None
        runner.assert_configuration_current()
    except ProbeFailure:
        raise
    except Exception:
        raise ProbeFailure('local_setup', 'unavailable') from None
    try:
        result = runner.run_with_input('racknerd', script, {'report'}, query, timeout=25)
    except RemoteCommandFailed as error:
        raise ProbeFailure(*REMOTE_FAILURES.get(error.exit_code, ('remote_shell', 'command_failed'))) from None
    except TimeoutError:
        raise ProbeFailure('ssh', 'timeout') from None
    except SSH_TRANSPORT_ERRORS:
        raise ProbeFailure('ssh', 'connection_failed') from None
    except UnexpectedRemoteStderr:
        raise ProbeFailure('remote_shell', 'unexpected_stderr') from None
    except RuntimeError as error:
        raise ProbeFailure(*ssh_runtime_failure(error)) from None
    except Exception:
        raise ProbeFailure('remote_report', 'invalid_envelope') from None
    try:
        payload = result.values['report']
        evidence.require(len(payload.encode('utf-8')) <= evidence.MAX_REPORT_BYTES)
        report = evidence.validate(json.loads(payload, object_pairs_hook=evidence.unique_object))
        stamp = datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(microseconds=report.pop('snapshot_us'))
        snapshot = stamp.astimezone(SHANGHAI)
        start = datetime.fromisoformat(live_at.replace('Z', '+00:00')).astimezone(SHANGHAI)
        evidence.require(start < snapshot)
    except (KeyError, ValueError, TypeError, OverflowError, RecursionError):
        raise ProbeFailure('local_report', 'invalid_report') from None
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
    # Paramiko may log an exception from its worker thread before re-raising it.
    # The standalone CLI emits only the allowlisted JSON below.
    previous_log_threshold = logging.root.manager.disable
    logging.disable(max(previous_log_threshold, logging.CRITICAL))
    try:
        try:
            report = run(args.commit, args.image_id, args.live_at)
        except ProbeFailure as error:
            stage, failure = error.stage, error.failure
        except KeyboardInterrupt:
            stage, failure = 'local', 'interrupted'
        except Exception:
            stage, failure = 'local', 'unexpected_failure'
        else:
            print(json.dumps(report, sort_keys=True))
            return {'sample_consistent': 0, 'insufficient': 2, 'review': 3}[report['status']]
    finally:
        logging.disable(previous_log_threshold)
    print(json.dumps(dict(status='insufficient', reason='probe_failed', stage=stage, failure=failure)))
    return 1


if __name__ == '__main__':
    sys.exit(main())
