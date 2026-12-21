from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path


SCRIPT_ROOT = Path(__file__).resolve().parents[2]
HELPER = SCRIPT_ROOT / "maintenance" / "release" / "backup-upload.sh"


def bash_binary() -> str | None:
    git_bash = Path("C:/Program Files/Git/bin/bash.exe")
    return str(git_bash) if git_bash.is_file() else shutil.which("bash")


class BackupUploadConfigTest(unittest.TestCase):
    def setUp(self) -> None:
        self.bash = bash_binary()
        if self.bash is None:
            self.skipTest("Bash is required for the backup upload argument fixture")

    def test_upload_uses_configured_host_user_key_and_port(self) -> None:
        script = f'''source "$1"
unset RELEASE_DIR BACKUP_ATTEMPT_ID RELEASE_TRANSFER_TIMEOUT_SECONDS
timeout() {{ exit 78; }}
backup_upload_init
ssh() {{ printf '%s\\n' "$@"; printf 'OK %s %s\\n' "$6" "$7"; }}
backup_upload_send artifact.tar.age {'a' * 64}
'''
        for host in ("upload.example.test", "2001:db8::20"):
            with self.subTest(host_kind="ipv6" if ":" in host else "domain"):
                environment = {
                    **os.environ,
                    "BACKUP_UPLOAD_HOST": host,
                    "BACKUP_UPLOAD_USER": "fixture",
                    "BACKUP_UPLOAD_KEY": "/tmp/fixture-key",
                    "BACKUP_UPLOAD_PORT": "2202",
                }
                result = subprocess.run(
                    [self.bash, "--noprofile", "--norc", "-c", script, "backup-upload-test", str(HELPER)],
                    env=environment, text=True, capture_output=True, timeout=10,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("/tmp/fixture-key", result.stdout)
                self.assertIn("2202", result.stdout)
                self.assertIn(f"fixture@{host}", result.stdout)
                self.assertIn("upload daily artifact.tar.age", result.stdout)

    def test_missing_upload_configuration_fails_without_values_in_output(self) -> None:
        environment = dict(os.environ)
        for name in ("BACKUP_UPLOAD_HOST", "BACKUP_UPLOAD_USER", "BACKUP_UPLOAD_KEY", "BACKUP_UPLOAD_PORT"):
            environment.pop(name, None)
        environment["BACKUP_UPLOAD_HOST"] = "upload.example.test"
        result = subprocess.run(
            [self.bash, "--noprofile", "--norc", "-c", 'source "$1"; backup_upload_init', "backup-upload-test", str(HELPER)],
            env=environment, text=True, capture_output=True, timeout=10,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("BACKUP_UPLOAD_USER is required", result.stderr)
        self.assertNotIn("upload.example.test", result.stderr + result.stdout)

    def release(self, body, *args, **changes):
        release = "299-164cdfc48a8d-1797829201-00000000"
        env = dict(os.environ, BACKUP_UPLOAD_HOST="upload.example.test", BACKUP_UPLOAD_PORT="2202",
                   BACKUP_UPLOAD_USER="fixture", BACKUP_UPLOAD_KEY="/tmp/fixture-key",
                   RELEASE_DIR="/opt/sub2api/releases/" + release, BACKUP_ATTEMPT_ID=release + "-1",
                   RELEASE_MINIMUM_FREE_BYTES="5905580032", RELEASE_NEXT_DAILY_BYTES="200",
                   RELEASE_TRANSFER_TIMEOUT_SECONDS="18",
                   HELPER_DIGEST=hashlib.sha256((SCRIPT_ROOT / "daily/release_transport.py").read_bytes()).hexdigest(),
                   RID=release, NAME="sub2api-20261215T123456Z.tar.age", SHA="a" * 64)
        env.update(changes)
        script = r'''
set -eu
unset release_id
source "$1"
timeout() {
    [[ $1 == --signal=KILL && $2 == "$RELEASE_TRANSFER_TIMEOUT_SECONDS"s && $3 == ssh ]] || return 125
    shift 2
    "$@"
}
ssh() {
    local request=${!#}
    case "$request" in
        "check release-v2 $RID 5905580032 200")
            printf 'checked\n' >&2
            [[ $(cat) == '' ]] || return 55
            printf 'READY release-v2 %s %s\n' "$RID" "$HELPER_DIGEST" ;;
        "upload release-v2 $RID $NAME $SHA 7 5905580032 200")
            [[ $(cat) == payload ]] || return 56
            printf 'OK %s %s\n' "$NAME" "$SHA" ;;
        *) return 57 ;;
    esac
}
send() { printf payload | backup_upload_send_release "$NAME" "$SHA" 7 "$RID"; }
''' + body
        return subprocess.run([self.bash, "--noprofile", "--norc", "-c", script, "upload", str(HELPER), *args],
                              env=env, text=True, capture_output=True, timeout=15)

    def test_v2_requires_bounded_remaining_seconds_on_each_request(self):
        result = self.release(r'''
for value in unset "" 0 01 1.0 -1 +2 '1s' ' 1' 2401 99999999999999999999 true; do
    if [[ $value == unset ]]; then unset RELEASE_TRANSFER_TIMEOUT_SECONDS
    else RELEASE_TRANSFER_TIMEOUT_SECONDS=$value; fi
    if backup_upload_init; then exit 70; else [[ $? == 1 ]]; fi
    if send; then exit 71; else [[ $? == 1 ]]; fi
done
RELEASE_TRANSFER_TIMEOUT_SECONDS=2400
backup_upload_init
RELEASE_TRANSFER_TIMEOUT_SECONDS=1
send
''')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "OK sub2api-20261215T123456Z.tar.age " + "a" * 64 + "\n")

    def test_timeout_status_precedes_failed_or_matching_receipt(self):
        result = self.release(r'''
set -o pipefail
for expected_timeout in 124 137; do
    for receipt in empty wrong valid; do
        timeout() {
            case "$receipt" in
                wrong) printf 'bad\n' ;;
                valid) shift 2; "$@" ;;
            esac
            return "$expected_timeout"
        }
        if backup_upload_init; then exit 70; else [[ $? == "$expected_timeout" ]]; fi
        if backup_upload_send_release "$NAME" "$SHA" 7 "$RID" < <(printf payload); then
            exit 71
        else
            [[ $? == "$expected_timeout" ]]
        fi
    done
done
''')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(result.stdout)

    def test_real_timeout_stops_stalled_handshake_and_upload(self):
        # No system ssh can be selected. Use a private executable and the real
        # coreutils timer, including the case where the reply is already exact.
        with tempfile.TemporaryDirectory() as directory:
            fake = Path(directory) / "ssh"
            fake.write_bytes(b"""#!/usr/bin/env bash
printf '%s\\n' "$1" >>called
if [[ ${!#} == upload* ]]; then
    cat >/dev/null
    printf 'OK %s %s\\n' "$NAME" "$SHA"
fi
trap '' TERM
exec sleep 9
""")
            fake.chmod(0o700)
            result = self.release(r'''
unset -f timeout
cd "$2"
PATH="$PWD:$PATH"
[[ $(type -P ssh) == "$PWD/ssh" ]] || exit 76
timeout --version | grep -q 'GNU coreutils' || exit 77
RELEASE_TRANSFER_TIMEOUT_SECONDS=1
for action in backup_upload_init send; do
    if "$action"; then exit 72; else rc=$?; fi
    [[ $rc == 124 || $rc == 137 ]] || exit "$rc"
    printf '%s\n' "$rc" >&2
done
''', Path(directory).as_posix())
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertFalse(result.stdout)
            self.assertEqual((Path(directory) / "called").read_text().splitlines(), ["-T", "-T"])

    def test_v2_timeout_command_failure_cannot_fall_back_to_ssh(self):
        result = self.release(r'''
timeout() { return 125; }
if backup_upload_init; then exit 73; fi
if send; then exit 74; fi
''')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(result.stdout)

    def test_release_handshake_and_independent_retransmissions(self):
        result = self.release('backup_upload_init; send; send')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, ("OK sub2api-20261215T123456Z.tar.age " + "a" * 64 + "\n") * 2)
        result = self.release('''ssh() { [[ ${!#} == upload* ]] || return 58; cat >/dev/null; printf 'OK %s %s\\n' "$NAME" "$SHA"; }
send''')
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_release_rechecks_parameters_and_refuses_misbound_requests(self):
        for assignment in ("BACKUP_UPLOAD_HOST=-other", "BACKUP_UPLOAD_PORT=70000", "BACKUP_UPLOAD_USER=-u",
                           "BACKUP_UPLOAD_KEY=relative", "RELEASE_DIR=/opt/sub2api/releases/other",
                           "RELEASE_MINIMUM_FREE_BYTES=5905580031", "RELEASE_NEXT_DAILY_BYTES=6",
                           "RELEASE_NEXT_DAILY_BYTES=true", "unset RELEASE_NEXT_DAILY_BYTES"):
            with self.subTest(assignment=assignment):
                result = self.release("backup_upload_init; " + assignment + "; send")
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse(result.stdout)

    def test_bad_or_unsupported_ack_never_falls_back_to_daily(self):
        for response in ("return 42", "echo OK", "echo 'not supported'",
                         r"""printf 'OK %s %s\n\n' "$NAME" "$SHA" """,
                         r"""printf 'OK %s %s\n' "$NAME" "$SHA"; return 1"""):
            with self.subTest(response=response):
                result = self.release("ssh() { cat >/dev/null; " + response + "; }; send")
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse(result.stdout)
        for script in ("ssh() { echo old; }; backup_upload_init", "BACKUP_ATTEMPT_ID=other; backup_upload_init",
                       "HELPER_DIGEST=wrong; backup_upload_init"):
            self.assertNotEqual(self.release(script).returncode, 0)


if __name__ == "__main__":
    unittest.main()
