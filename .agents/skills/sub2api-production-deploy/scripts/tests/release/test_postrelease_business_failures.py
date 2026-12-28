from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import shutil
import shlex
import subprocess
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock


SCRIPTS = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(SCRIPTS))
import postrelease_business as audit


ARGS = [
    '--commit', '1' * 40,
    '--image-id', 'sha256:' + '2' * 64,
    '--live-at', '2026-12-28T19:00:00+08:00',
    '--execute-read-only',
]
BASH = shutil.which('bash')
if BASH is None:
    WINDOWS_BASH = Path('C:/Program Files/Git/bin/bash.exe')
    BASH = str(WINDOWS_BASH) if WINDOWS_BASH.is_file() else None


def bash_path(path: Path) -> str:
    if os.name != 'nt':
        return str(path)
    cygpath = shutil.which('cygpath')
    if cygpath is None:
        cygpath = str(Path(BASH).parent.parent / 'usr' / 'bin' / 'cygpath.exe')
    converted = subprocess.run(
        [cygpath, '-u', str(path)],
        text=True,
        capture_output=True,
        check=True,
        timeout=10,
    )
    return converted.stdout.strip()


def bash_command_path(tools: Path) -> str:
    return bash_path(tools) + ':/usr/bin:/bin'


class BusinessFailureTests(unittest.TestCase):
    def cli_result(self, failure):
        with mock.patch.object(audit, 'SSHRunner', autospec=True) as factory:
            runner = factory.return_value
            if isinstance(failure, dict):
                runner.run_with_input.return_value.values = {'report': json.dumps(failure)}
            else:
                runner.run_with_input.side_effect = failure
            stdout, stderr = io.StringIO(), io.StringIO()
            with redirect_stdout(stdout), redirect_stderr(stderr):
                code = audit.main(ARGS)
        return code, stdout.getvalue(), stderr.getvalue()

    def test_timeout_and_interrupt_have_fixed_redacted_failure_contracts(self):
        cases = [
            (TimeoutError('SYNTHETIC_PRIVATE_TIMEOUT_DETAIL'),
             {'stage': 'ssh', 'failure': 'timeout'}),
            (KeyboardInterrupt(),
             {'stage': 'local', 'failure': 'interrupted'}),
            ({'status': 'insufficient', 'reason': 'probe_failed', 'raw': 'SYNTHETIC_PRIVATE_REPORT'},
             {'stage': 'local_report', 'failure': 'invalid_report'}),
        ]
        for error, classification in cases:
            with self.subTest(classification=classification):
                code, stdout, stderr = self.cli_result(error)
                self.assertEqual(code, 1)
                self.assertEqual(json.loads(stdout), {
                    'status': 'insufficient',
                    'reason': 'probe_failed',
                    **classification,
                })
                self.assertEqual(stderr, '')
                self.assertNotIn('SYNTHETIC_PRIVATE', stdout)

    def test_paramiko_logging_and_remote_error_text_are_suppressed(self):
        with mock.patch.object(audit, 'SSHRunner', autospec=True) as factory:
            factory.return_value.run_with_input.side_effect = audit.RemoteCommandFailed(
                'racknerd SYNTHETIC_PRIVATE_REMOTE_DETAIL', 46
            )
            output = io.StringIO()
            with redirect_stdout(output), redirect_stderr(output):
                code = audit.main(ARGS)
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(output.getvalue()), {
            'status': 'insufficient',
            'reason': 'probe_failed',
            'stage': 'sql',
            'failure': 'connection_failed',
        })
        self.assertNotIn('SYNTHETIC_PRIVATE', output.getvalue())

    @unittest.skipUnless(BASH, 'bash is unavailable')
    def test_assembled_remote_script_failure_crosses_runner_without_leaking_output(self):
        with tempfile.TemporaryDirectory() as temporary:
            tools = Path(temporary) / 'bin'
            tools.mkdir()
            lslocks = tools / 'lslocks'
            lslocks.write_text(
                '#!/bin/sh\nprintf "SYNTHETIC_PRIVATE_LOCK_DATA\\n"\nexit 9\n',
                encoding='utf-8',
            )
            lslocks.chmod(0o755)
            command_path = bash_command_path(tools)

            def run_assembled(name, script, allowed, query, timeout):
                self.assertEqual((name, allowed, timeout), ('racknerd', {'report'}, 25))
                completed = subprocess.run(
                    [BASH, '-c', script],
                    input=query,
                    capture_output=True,
                    env={**os.environ, 'PATH': command_path},
                    check=False,
                    timeout=20,
                )
                self.assertNotIn(b'SYNTHETIC_PRIVATE', completed.stdout + completed.stderr)
                if completed.returncode:
                    raise audit.RemoteCommandFailed(name, completed.returncode)
                return SimpleNamespace(values={'report': completed.stdout.decode('utf-8')})

            with mock.patch.object(audit, 'SSHRunner', autospec=True) as factory:
                factory.return_value.run_with_input.side_effect = run_assembled
                stdout = io.StringIO()
                with redirect_stdout(stdout), redirect_stderr(stdout):
                    code = audit.main(ARGS)
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(stdout.getvalue()), {
            'status': 'insufficient',
            'reason': 'probe_failed',
            'stage': 'pre_maintenance',
            'failure': 'unverifiable',
        })

    @unittest.skipUnless(BASH, 'bash is unavailable')
    def test_assembled_script_rechecks_maintenance_after_app_clock_read_before_sql(self):
        with tempfile.TemporaryDirectory() as temporary:
            tools = Path(temporary) / 'bin'
            tools.mkdir()
            marker = Path(temporary) / 'maintenance.started'
            commit = '1' * 40
            image = 'sha256:' + '2' * 64

            (tools / 'lslocks').write_text(
                '#!/bin/sh\n'
                'if [ -e "$MAINTENANCE_MARKER" ]; then\n'
                '  printf "sub2api-maintenance\\n"\n'
                'fi\n',
                encoding='utf-8',
            )
            (tools / 'systemctl').write_text(
                '#!/bin/sh\nprintf "inactive\\n"\n',
                encoding='utf-8',
            )
            (tools / 'jq').write_text(
                '#!/bin/sh\n'
                'case "$*" in\n'
                '  *"length"*) printf "1\\n" ;;\n'
                '  *".[0]"*) printf "%s\\n" "$COMMIT" ;;\n'
                '  *) printf "[\\"%s\\"]\\n" "$COMMIT" ;;\n'
                'esac\n',
                encoding='utf-8',
            )
            (tools / 'docker').write_text(
                '#!/bin/sh\n'
                'args="$*"\n'
                'case "$args" in\n'
                '  "inspect -f {{.Image}} sub2api") printf "%s\\n" "$IMAGE" ;;\n'
                '  "inspect -f {{.Config.Image}} sub2api") printf "sub2api:baiyu-0.2.33-%s\\n" "$COMMIT" ;;\n'
                '  "inspect -f {{.Id}}:{{.State.StartedAt}}:{{.State.Health.Status}} sub2api sub2api-postgres sub2api-redis") printf "container:started:healthy\\ncontainer:started:healthy\\ncontainer:started:healthy\\n" ;;\n'
                '  "inspect -f {{range .Config.Env}}{{if eq (index (split . \\"=\\") 0) \\"TZ\\"}}{{println .}}{{end}}{{end}} sub2api") printf "TZ=Asia/Shanghai\\n" ;;\n'
                '  "image inspect -f {{.Id}} sub2api:baiyu-0.2.33-"*) printf "%s\\n" "$IMAGE" ;;\n'
                '  "image inspect -f {{json .RepoTags}}"*) printf "[\\"sub2api:baiyu-0.2.33-%s\\"]\\n" "$COMMIT" ;;\n'
                '  *"date +%s"*) : > "$MAINTENANCE_MARKER"; printf "1766919600\\n" ;;\n'
                '  *" -i "*) exit 99 ;;\n'
                '  *) printf "unexpected docker invocation\\n" >&2; exit 1 ;;\n'
                'esac\n',
                encoding='utf-8',
            )
            for command in tools.iterdir():
                command.chmod(0o755)

            slot = Path(temporary) / 'active-app'
            slot.write_text(
                f'container=sub2api\nport=18080\nimage_id={image}\n',
                encoding='utf-8',
            )
            fixture_root = bash_path(Path(temporary))
            marker_path = bash_path(marker)
            bootstrap = (
                'set -Eeuo pipefail\n'
                f'FIXTURE_ROOT={shlex.quote(fixture_root)}\n'
                f'MAINTENANCE_MARKER={shlex.quote(marker_path)}\n'
                f'COMMIT={commit}\nIMAGE={image}\n'
            )
            command_path = bash_command_path(tools)

            def run_assembled(name, remote, allowed, query, timeout):
                self.assertEqual((name, allowed, timeout), ('racknerd', {'report'}, 25))
                script = remote.replace('/opt/sub2api/active-app', '"$FIXTURE_ROOT/active-app"')
                script = script.replace(
                    '/opt/sub2api/releases/.active-release', '"$FIXTURE_ROOT/active-release"',
                )
                completed = subprocess.run(
                    [BASH, '-c', bootstrap + script],
                    input=query,
                    capture_output=True,
                    env={
                        **os.environ,
                        'PATH': command_path,
                        'FIXTURE_ROOT': fixture_root,
                        'MAINTENANCE_MARKER': marker_path,
                        'COMMIT': commit,
                        'IMAGE': image,
                    },
                    check=False,
                    timeout=20,
                )
                if completed.returncode:
                    raise audit.RemoteCommandFailed(name, completed.returncode)
                return SimpleNamespace(values={'report': completed.stdout.decode('utf-8')})

            with mock.patch.object(audit, 'SSHRunner', autospec=True) as factory:
                factory.return_value.run_with_input.side_effect = run_assembled
                output = io.StringIO()
                with redirect_stdout(output), redirect_stderr(output):
                    code = audit.main(ARGS)
            self.assertTrue(marker.is_file(), 'app clock stub did not create the maintenance marker')

        self.assertEqual(code, 1)
        self.assertEqual(json.loads(output.getvalue()), {
            'status': 'insufficient',
            'reason': 'probe_failed',
            'stage': 'pre_maintenance',
            'failure': 'active',
        })

    def test_remote_exit_codes_are_fixed_and_allowlisted(self):
        self.assertEqual(audit.REMOTE_FAILURES[40], ('pre_maintenance', 'active'))
        self.assertEqual(audit.REMOTE_FAILURES[42], ('pre_identity', 'mismatch'))
        self.assertEqual(audit.REMOTE_FAILURES[44], ('clock', 'invalid_app_time'))
        self.assertEqual(audit.REMOTE_FAILURES[47], ('sql', 'timeout'))
        self.assertEqual(audit.REMOTE_FAILURES[48], ('sql', 'lock_unavailable'))
        self.assertEqual(audit.REMOTE_FAILURES[51], ('sql', 'query_failed'))
        self.assertEqual(audit.REMOTE_FAILURES[56], ('post_identity', 'container_changed'))
        self.assertEqual(audit.REMOTE_FAILURES[57], ('remote_report', 'invalid_rows'))
        self.assertEqual(audit.REMOTE_FAILURES.get(255, ('remote_shell', 'command_failed')),
                         ('remote_shell', 'command_failed'))
        self.assertEqual(audit.ssh_runtime_failure(RuntimeError('SSH deployment configuration is missing')),
                         ('ssh', 'connection_failed'))
        self.assertEqual(audit.ssh_runtime_failure(RuntimeError('racknerd returned non-structured output')),
                         ('remote_report', 'invalid_envelope'))

    @unittest.skipUnless(BASH, 'bash is unavailable')
    def test_sql_failure_handler_classifies_fixed_postgres_states(self):
        cases = [
            (124, '', 47),
            (2, '', 46),
            (3, 'psql:<stdin>:7:ERROR: 55P03', 48),
            (3, 'psql:<stdin>:7: ERROR:  57014', 49),
            (3, 'ERROR:  57014', 49),
            (3, 'psql:<stdin>:7:ERROR: 25P03\r\n', 47),
            (3, 'psql:<stdin>:7:ERROR: 22012', 50),
            (3, '1767301999123456\npsql:<stdin>:7:ERROR: 22012', 51),
            (3, '1767301999123456\r\npsql:<stdin>:7:ERROR: 22012\r\n', 51),
            (3, 'SYNTHETIC_PRIVATE_POSTGRES_OUTPUT', 51),
            (1, 'SYNTHETIC_PRIVATE_EXECUTION_OUTPUT', 45),
        ]
        for status, rows, expected in cases:
            with self.subTest(status=status, expected=expected):
                completed = subprocess.run(
                    [BASH, '-c', 'status=$1; rows=$(cat <<<"$2"); ' + audit.SQL_FAILURE_HANDLER,
                     '--', str(status), rows],
                    text=True,
                    capture_output=True,
                    check=False,
                    timeout=10,
                )
                self.assertEqual(completed.returncode, expected)
                self.assertEqual(completed.stdout + completed.stderr, '')

    @unittest.skipUnless(BASH, 'bash is unavailable')
    def test_shell_checks_command_exit_before_accepting_its_output(self):
        script = r'''
set -Eeuo pipefail
failure() {
  printf 'SYNTHETIC_PRIVATE_PARTIAL_OUTPUT\n'
  return 46
}
if rows=$(failure 2>&1); then
  exit 57
else
  status=$?
fi
[[ $status == 46 && $rows == 'SYNTHETIC_PRIVATE_PARTIAL_OUTPUT' ]]
exit 51
'''
        completed = subprocess.run(
            [BASH, '-c', script],
            text=True,
            capture_output=True,
            check=False,
            timeout=10,
        )
        self.assertEqual(completed.returncode, 51)
        self.assertNotIn('SYNTHETIC_PRIVATE', completed.stdout + completed.stderr)

    @unittest.skipUnless(BASH, 'bash is unavailable')
    def test_shell_preserves_sql_stdin_and_suppresses_remote_stderr(self):
        script = r'''
set -Eeuo pipefail
docker() {
  [[ $* == *-i* ]] || return 46
  cat
}
if rows=$(docker exec -i pg psql -f - 2>&1); then
  :
else
  exit 45
fi
[[ $rows == synthetic_sql ]]
'''
        completed = subprocess.run(
            [BASH, '-c', script],
            input='synthetic_sql\n',
            text=True,
            capture_output=True,
            check=False,
            timeout=10,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(completed.stdout, '')

    @unittest.skipUnless(BASH, 'bash is unavailable')
    def test_remote_script_passes_bash_syntax_and_keeps_redacted_classification(self):
        script = audit.remote_script(*(
            '1' * 40,
            'sha256:' + '2' * 64,
            '2026-12-28T19:00:00+08:00',
        ))
        completed = subprocess.run(
            [BASH, '-n'],
            input=script,
            text=True,
            capture_output=True,
            check=False,
            timeout=10,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn('docker exec -i -e PGCONNECT_TIMEOUT=3', audit.PROBE)
        self.assertIn('sqlstate_pattern=', audit.PROBE)
        self.assertIn('exit 57', script)


if __name__ == '__main__':
    unittest.main()
