from __future__ import annotations

import hashlib
import importlib.util
import io
import os
import stat
import sys
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest import mock


SCRIPT = Path(__file__).parents[2] / "daily" / "receive.py"
SPEC = importlib.util.spec_from_file_location("daily_receive", SCRIPT)
receive = importlib.util.module_from_spec(SPEC)
if os.name == "nt":
    with mock.patch.dict(sys.modules, {"fcntl": SimpleNamespace(LOCK_EX=2, LOCK_NB=4, flock=mock.Mock())}):
        SPEC.loader.exec_module(receive)
else:
    SPEC.loader.exec_module(receive)


STAMP = "20261215T123456Z"
NAME = f"sub2api-{STAMP}.tar.age"
PAYLOAD = b"age-encryption.org/v1\nencrypted daily backup"
DIGEST = hashlib.sha256(PAYLOAD).hexdigest()
UPLOAD = f"upload scheduled {NAME} {DIGEST} {len(PAYLOAD)}"
CONFIRM = f"confirm scheduled {NAME} {DIGEST} {len(PAYLOAD)}"
UPLOAD_CAPACITY = UPLOAD.replace("scheduled", "scheduled-v1")
CONFIRM_CAPACITY = CONFIRM.replace("scheduled", "scheduled-v1")
UNIT = 16384
PROTECTION = (
    f"protected_name={NAME}\nprotected_sha256={DIGEST}\n"
    f"free_before={receive.FLOOR}\nfree_after={receive.FLOOR}\n"
)


class DailyReceiveTest(unittest.TestCase):
    def setUp(self) -> None:
        stack = ExitStack()
        self.addCleanup(stack.close)
        temporary = stack.enter_context(tempfile.TemporaryDirectory())
        self.root = Path(temporary).resolve() / "backup-root"
        self.folder = self.root / "daily"
        self.folder.mkdir(mode=0o700, parents=True)
        (self.root / ".backup-retention.lock").touch()
        stack.enter_context(mock.patch.object(receive, "ROOT", self.root))
        stack.enter_context(mock.patch.object(receive.shutil, "disk_usage", return_value=self.usage(receive.FLOOR + 65536)))
        if os.name == "nt":
            portable_os = mock.Mock(wraps=os)
            portable_os.geteuid = mock.Mock(return_value=self.folder.stat().st_uid)
            portable_os.O_DIRECTORY = 0
            portable_os.open.return_value = 91273
            portable_os.fsync.return_value = None
            portable_os.close.return_value = None
            def allocated_fstat(fd):
                info = os.fstat(fd)
                blocks = (info.st_size + UNIT - 1) // UNIT * (UNIT // 512)
                return SimpleNamespace(st_size=info.st_size, st_dev=info.st_dev, st_ino=info.st_ino, st_blocks=blocks)

            portable_os.fstat.side_effect = allocated_fstat
            stack.enter_context(mock.patch.object(receive, "os", portable_os))
            original_stat = Path.stat

            def private_folder_stat(path: Path, *args, **kwargs):
                observed = original_stat(path, *args, **kwargs)
                if path != self.folder:
                    return observed
                fields = list(observed)
                fields[stat.ST_MODE] = stat.S_IFDIR | 0o700
                return os.stat_result(fields)

            stack.enter_context(mock.patch.object(Path, "stat", private_folder_stat))
        stack.enter_context(mock.patch.object(receive.os, "statvfs", return_value=SimpleNamespace(f_frsize=UNIT), create=True))
        if not hasattr(hashlib, "file_digest"):
            stack.enter_context(mock.patch.object(
                hashlib, "file_digest", lambda stream, algorithm: hashlib.new(algorithm, stream.read()), create=True,
            ))

    @staticmethod
    def usage(free: int):
        return SimpleNamespace(total=free, used=0, free=free)

    def test_upload_then_confirmation_verifies_artifact_before_cleanup(self) -> None:
        with mock.patch.object(receive, "rotate") as rotate:
            uploaded = receive.handle(UPLOAD, io.BytesIO(PAYLOAD))
            self.assertEqual(uploaded, f"OK upload {NAME} {DIGEST} {len(PAYLOAD)} {receive.FLOOR + 65536}")
            rotate.assert_not_called()
            self.assertEqual((self.folder / NAME).read_bytes(), PAYLOAD)
            self.assertEqual((self.folder / f"{NAME}.sha256").read_bytes(), f"{DIGEST}  {NAME}\n".encode())

            confirmed = receive.handle(CONFIRM, io.BytesIO())
            self.assertEqual(confirmed, f"OK confirm {NAME} {DIGEST} {len(PAYLOAD)} {receive.FLOOR + 65536}")
            rotate.assert_called_once_with(NAME, DIGEST, receive.FLOOR)

    def test_capacity_probe_and_exact_block_reservation_keep_legacy_floor(self) -> None:
        floor = 1073741824
        required = floor + 3 * UNIT  # one block each for archive, sidecar and staging directory
        self.assertEqual(receive.handle("check scheduled-v1", io.BytesIO()), f"READY scheduled-v1 {floor}")
        with self.assertRaises(ValueError):
            receive.handle("check scheduled-v1", io.BytesIO(b"x"))
        for command in (UPLOAD, f"upload daily {NAME} {DIGEST}"):
            receive.shutil.disk_usage.return_value = self.usage(required)
            with self.assertRaises(ValueError):
                receive.handle(command, io.BytesIO(PAYLOAD))
            self.assertEqual(list(self.folder.iterdir()), [])
        receive.shutil.disk_usage.return_value = self.usage(required - 1)
        with self.assertRaises(ValueError):
            receive.handle(UPLOAD_CAPACITY, io.BytesIO(PAYLOAD))
        self.assertEqual(list(self.folder.iterdir()), [])
        receive.shutil.disk_usage.side_effect = [
            self.usage(free) for free in (required, floor + 2 * UNIT, floor + UNIT, floor, floor)
        ]
        self.assertEqual(receive.handle(UPLOAD_CAPACITY, io.BytesIO(PAYLOAD)),
                         f"OK upload {NAME} {DIGEST} {len(PAYLOAD)} {floor}")
        receive.shutil.disk_usage.side_effect = None
        with mock.patch.object(receive, "rotate") as rotate:
            receive.shutil.disk_usage.return_value = self.usage(floor - 1)
            with self.assertRaises(ValueError):
                receive.handle(CONFIRM_CAPACITY, io.BytesIO())
            rotate.assert_not_called()
            receive.shutil.disk_usage.return_value = self.usage(floor)
            self.assertEqual(receive.handle(CONFIRM_CAPACITY, io.BytesIO()),
                             f"OK confirm {NAME} {DIGEST} {len(PAYLOAD)} {floor}")
            rotate.assert_called_once_with(NAME, DIGEST, floor)

    def test_capacity_drop_during_write_or_sidecar_never_publishes(self) -> None:
        floor = receive.CAPACITY_FLOOR
        chunk = 1024 * 1024
        payload = PAYLOAD.ljust(chunk + 1, b"x")
        digest = hashlib.sha256(payload).hexdigest()
        command = f"upload scheduled-v1 {NAME} {digest} {len(payload)}"
        first = floor + chunk + 3 * UNIT
        for free_values in ((first, first - UNIT, floor + 2 * UNIT - 1),
                            (first, first - UNIT, floor + 2 * UNIT, floor + UNIT, floor - 1)):
            with self.subTest(free_values=free_values):
                receive.shutil.disk_usage.side_effect = [self.usage(free) for free in free_values]
                with self.assertRaises(ValueError):
                    receive.handle(command, io.BytesIO(payload))
                self.assertEqual(list(self.folder.iterdir()), [])

    def test_upload_rejects_wrong_content_without_publishing_partial_files(self) -> None:
        for payload in (PAYLOAD[:-1], PAYLOAD + b"!", b"!" + PAYLOAD[1:]):
            with self.subTest(length=len(payload)), self.assertRaises(ValueError):
                receive.handle(UPLOAD, io.BytesIO(payload))
            self.assertEqual(list(self.folder.iterdir()), [])

    def test_plain_upload_rejected_even_when_digest_matches(self) -> None:
        data = b"plaintext"
        command = f"upload scheduled {NAME} {hashlib.sha256(data).hexdigest()} {len(data)}"
        with self.assertRaises(ValueError):
            receive.handle(command, io.BytesIO(data))
        self.assertEqual(list(self.folder.iterdir()), [])

    def test_interrupted_publish_allows_only_matching_sidecar(self) -> None:
        sidecar = self.folder / f"{NAME}.sha256"
        with mock.patch.object(receive, "sync_folder", side_effect=OSError):
            with self.assertRaises(OSError):
                receive.handle(UPLOAD, io.BytesIO(PAYLOAD))
        self.assertEqual({path.name for path in self.folder.iterdir()}, {sidecar.name})
        original = sidecar.read_bytes()
        sidecar.write_bytes(b"!" + original[1:])
        with self.assertRaises(ValueError):
            receive.handle(UPLOAD, io.BytesIO(PAYLOAD))
        self.assertFalse((self.folder / NAME).exists())
        sidecar.write_bytes(original)
        receive.handle(UPLOAD, io.BytesIO(PAYLOAD))
        self.assertEqual((self.folder / NAME).read_bytes(), PAYLOAD)

    def test_confirmation_rejects_changed_artifact_before_cleanup(self) -> None:
        artifact = self.folder / NAME
        receive.handle(UPLOAD, io.BytesIO(PAYLOAD))
        with mock.patch.object(receive, "rotate") as rotate:
            with self.assertRaises(ValueError):
                receive.handle(CONFIRM, io.BytesIO(b"unexpected request body"))
            artifact.write_bytes(b"!" + PAYLOAD[1:])
            with self.assertRaises(ValueError):
                receive.handle(CONFIRM, io.BytesIO())
            rotate.assert_not_called()

    def test_insufficient_capacity_leaves_daily_empty(self) -> None:
        required = receive.FLOOR + len(PAYLOAD) + 8192
        for free_values in ([required - 1], [required, receive.FLOOR - 1]):
            with self.subTest(free_values=free_values):
                receive.shutil.disk_usage.side_effect = [self.usage(free) for free in free_values]
                with self.assertRaises(ValueError):
                    receive.handle(UPLOAD, io.BytesIO(PAYLOAD))
            self.assertEqual(list(self.folder.iterdir()), [])

    def test_duplicate_upload_preserves_existing_artifact_and_checksum(self) -> None:
        receive.handle(UPLOAD, io.BytesIO(PAYLOAD))
        replacement = b"replacement"
        digest = hashlib.sha256(replacement).hexdigest()
        command = f"upload scheduled {NAME} {digest} {len(replacement)}"
        with self.assertRaises(ValueError):
            receive.handle(command, io.BytesIO(replacement))
        self.assertEqual((self.folder / NAME).read_bytes(), PAYLOAD)
        self.assertEqual((self.folder / f"{NAME}.sha256").read_bytes(), f"{DIGEST}  {NAME}\n".encode())

    def test_rotation_uses_exact_dry_run_plan_for_apply(self) -> None:
        plan_sha = "a" * 64
        dry_run = (
            "cleanup_mode=dry-run\ncleanup_status=ready\n"
            f"plan_sha256={plan_sha}\ncandidate_count=2\ncandidate_bytes=4096\n"
            f"{PROTECTION}"
        )
        applied = (
            "cleanup_mode=apply\ncleanup_status=completed\n"
            f"plan_sha256={plan_sha}\ncandidate_count=2\ncandidate_bytes=4096\n"
            f"{PROTECTION}"
        )

        for floor in (5368709120, 1073741824):
            replies = [reply.replace(str(receive.FLOOR), str(floor)) for reply in (dry_run, applied)]
            with self.subTest(floor=floor), mock.patch.object(
                receive.subprocess, "check_output", side_effect=replies,
            ) as cleaner:
                receive.rotate(NAME, DIGEST, floor)
                self.assertEqual(cleaner.call_count, 2)
                first, second = (call.args[0] for call in cleaner.call_args_list)
                self.assertEqual(first, [receive.CLEANER, "dry-run"])
                self.assertEqual(second, [receive.CLEANER, "apply", plan_sha])
                for call in cleaner.call_args_list:
                    self.assertEqual(call.kwargs["env"], {
                        "PATH": "/usr/bin:/bin", "LC_ALL": "C",
                        "VERIFIED_DAILY_NAME": NAME, "VERIFIED_DAILY_SHA256": DIGEST,
                        "MINIMUM_KEEP_DAILY": "1", "MINIMUM_FREE_BYTES": str(floor),
                    })

    def test_rotation_rejects_apply_receipt_for_different_plan(self) -> None:
        dry_run = (
            "cleanup_mode=dry-run\ncleanup_status=ready\n"
            f"plan_sha256={'a' * 64}\ncandidate_count=2\ncandidate_bytes=4096\n"
            f"{PROTECTION}"
        )
        wrong_apply = (
            "cleanup_mode=apply\ncleanup_status=completed\n"
            f"plan_sha256={'b' * 64}\ncandidate_count=2\ncandidate_bytes=4096\n"
            f"{PROTECTION}"
        )
        with mock.patch.object(receive.subprocess, "check_output", side_effect=[dry_run, wrong_apply]):
            with self.assertRaises(ValueError):
                receive.rotate(NAME, DIGEST, receive.FLOOR)

    def test_rotation_does_not_apply_an_invalid_plan(self) -> None:
        plan = "cleanup_mode=dry-run\ncleanup_status=ready\nplan_sha256=invalid\n"
        with mock.patch.object(receive.subprocess, "check_output", return_value=plan) as cleaner:
            with self.assertRaises(ValueError):
                receive.rotate(NAME, DIGEST, receive.FLOOR)
        self.assertEqual(cleaner.call_count, 1)
        self.assertEqual(cleaner.call_args.args[0], [receive.CLEANER, "dry-run"])

    def test_protection_mismatch_or_duplicate_receipt_never_applies(self) -> None:
        plan = (
            "cleanup_mode=dry-run\ncleanup_status=ready\n"
            f"plan_sha256={'a' * 64}\ncandidate_count=2\ncandidate_bytes=4096\n{PROTECTION}"
        )
        for invalid in (plan.replace(NAME, "other"), plan.replace(DIGEST, "b" * 64), plan + PROTECTION):
            with mock.patch.object(receive.subprocess, "check_output", return_value=invalid) as cleaner:
                with self.assertRaises(ValueError):
                    receive.rotate(NAME, DIGEST, receive.FLOOR)
                self.assertEqual(cleaner.call_count, 1)

    def test_release_upload_preserves_receipt_and_never_rotates(self) -> None:
        old_release_command = f"upload daily {NAME} {DIGEST}"
        with mock.patch.object(receive, "rotate") as rotate:
            result = receive.handle(old_release_command, io.BytesIO(PAYLOAD))
            self.assertEqual(result, f"OK {NAME} {DIGEST}")
            self.assertEqual((self.folder / NAME).read_bytes(), PAYLOAD)
            rotate.assert_not_called()

    def test_only_baseline_can_use_legacy_entrypoint(self) -> None:
        command = f"upload baseline sub2api-{STAMP}-baseline.tar.age {DIGEST}"
        with mock.patch.object(receive.os, "execl", side_effect=SystemExit) as execute:
            with self.assertRaises(SystemExit):
                receive.handle(command, io.BytesIO(PAYLOAD))
            with self.assertRaises(ValueError):
                receive.handle(command + " extra", io.BytesIO(PAYLOAD))
            execute.assert_called_once_with(receive.LEGACY, receive.LEGACY)

    def test_release_helper_digest_matches_installed_contract(self):
        digest = hashlib.sha256(SCRIPT.with_name("release_transport.py").read_bytes()).hexdigest()
        self.assertEqual(digest, receive.CAPACITY_RELEASE_HELPER_SHA256)
        self.assertEqual(receive.RELEASE_HELPER_SHA256, "8a32becd90172d17b8911d518986600d9e49ed8f46b92f832076d09f3754b07e")
        promote = (SCRIPT.parents[1] / "maintenance/release/promote-backup.sh").read_text()
        sender = (SCRIPT.parents[1] / "maintenance/release/backup-upload.sh").read_text()
        self.assertIn("helper_sha256=" + digest + "\n", promote)
        self.assertIn("helper_sha256=" + digest + "\n", sender)
        self.assertIn("helper=" + str(receive.CAPACITY_RELEASE_HELPER).replace("\\", "/") + "\n", promote)

    def test_release_uses_fixed_argumentless_helper_and_no_daily_action(self):
        rid = "299-164cdfc48a8d-1797829201-00000000"
        for minimum, helper, digest in (
            (1073741824, receive.CAPACITY_RELEASE_HELPER, receive.CAPACITY_RELEASE_HELPER_SHA256),
            (5905580032, receive.RELEASE_HELPER, receive.RELEASE_HELPER_SHA256),
            (5905580033, receive.RELEASE_HELPER, receive.RELEASE_HELPER_SHA256),
        ):
            budget = f"{minimum} 8192"
            for command, body, reply in (
                (f"check release-v2 {rid} {budget}", b"", f"READY release-v2 {rid}"),
                (f"upload release-v2 {rid} {NAME} {DIGEST} {len(PAYLOAD)} {budget}", PAYLOAD, f"OK {NAME} {DIGEST}"),
            ):
                with self.subTest(command=command), mock.patch.object(receive, "check_helper") as check, \
                        mock.patch.object(receive.subprocess, "Popen") as start, mock.patch.object(receive, "rotate") as rotate:
                    proc = start.return_value.__enter__.return_value
                    proc.stdout = io.BytesIO((reply + "\n").encode())
                    proc.wait.return_value = 0
                    self.assertEqual(receive.handle(command, io.BytesIO(body)), reply if body else f"{reply} {digest}")
                    check.assert_called_once_with(helper, digest)
                    self.assertEqual(start.call_args.args[0], ["/usr/bin/sudo", "-n", "--", str(helper)])
                    self.assertEqual(start.call_args.kwargs["env"], {"PATH": "/usr/bin:/bin", "LC_ALL": "C"})
                    self.assertEqual(b"".join(c.args[0] for c in proc.stdin.write.call_args_list),
                                     (command + "\n").encode() + body)
                    self.assertFalse(list(self.folder.iterdir()))
                    rotate.assert_not_called()

    def test_release_does_not_accept_helper_failures_or_legacy_fallback(self):
        rid = "299-164cdfc48a8d-1797829201-00000000"
        command = f"check release-v2 {rid} 5905580032 8192"
        reply = f"READY release-v2 {rid}\n".encode()
        with mock.patch.object(receive.subprocess, "Popen") as start, mock.patch.object(receive.os, "execl") as legacy:
            with mock.patch.object(receive, "check_helper", side_effect=PermissionError):
                with self.assertRaises(PermissionError):
                    receive.handle(command, io.BytesIO())
            for invalid in (command + " extra", command.replace("check", "promote"),
                            command.replace(rid, "/tmp/x"), "upload release-v2 --promote", command + "\n",
                            command.replace("5905580032", "1073741823"),
                            command.replace("5905580032", "1073741825"),
                            command.replace("5905580032", "5905580031")):
                with self.assertRaises(ValueError):
                    receive.handle(invalid, io.BytesIO())
            start.assert_not_called()
            with mock.patch.object(receive, "check_helper"):
                for output, code, body in [(reply, 1, b""), (reply + b"\n", 0, b""), (reply, 0, b"!"), (b"", 0, b"")]:
                    proc = start.return_value.__enter__.return_value
                    proc.stdout = io.BytesIO(output)
                    proc.wait.return_value = code
                    with self.assertRaises(ValueError):
                        receive.handle(command, io.BytesIO(body))
            legacy.assert_not_called()


if __name__ == "__main__":
    unittest.main()
