from __future__ import annotations

import sys
import ast
import json
import stat
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from pathlib import Path
from unittest import mock

import paramiko


DEPLOY_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(DEPLOY_ROOT))

from release.ssh import (
    DIRECT_SSH_KEEPALIVE_SECONDS,
    KNOWN_HOSTS,
    PROXY_SSH_KEEPALIVE_SECONDS,
    REMOTE_RAW_LOGS,
    ROOT,
    SSH_CONFIG,
    SSHResult,
    SSHRunner,
    UnexpectedRemoteStderr,
    TRANSFER_MAX_ACTIVE_CONNECTIONS,
)


class FakeClient:
    def __init__(self, stdout: bytes, stderr: bytes = b"", exit_code: int = 0):
        self.closed = threading.Event()
        self.channel = paramiko.Channel(1)
        self.channel.in_buffer.feed(stdout)
        self.channel.in_stderr_buffer.feed(stderr)
        self.channel.eof_received = True
        self.channel.exit_status = exit_code
        self.channel.status_event.set()
        self.channel.exec_command = mock.Mock()
        self.channel.sendall = mock.Mock()
        self.channel.shutdown_write = mock.Mock()
        self.open_session = mock.Mock(return_value=self.channel)

    def get_transport(self):
        return self

    def close(self) -> None:
        self.closed.set()


class FakeSFTPFile:
    def __init__(self, value: bytes):
        self.value = value

    def __enter__(self):
        return self

    def __exit__(self, *_args) -> None:
        pass

    def read(self, _size: int) -> bytes:
        return self.value


class FakeSFTP:
    def __init__(self, value: bytes):
        self.value = value

    def stat(self, _path: str):
        return SimpleNamespace(st_size=len(self.value), st_mode=stat.S_IFREG | 0o600, st_nlink=1)

    def lstat(self, path: str):
        return self.stat(path)

    def file(self, _path: str, _mode: str):
        return FakeSFTPFile(self.value)

    def close(self) -> None:
        pass


class FakeSFTPClient(FakeClient):
    def __init__(self, value: bytes):
        super().__init__(b"")
        self.value = value

    def open_sftp(self):
        return FakeSFTP(self.value)


class SSHOutputTest(unittest.TestCase):
    def test_sensitive_input_is_not_logged_and_is_zeroed(self) -> None:
        sentinel = b"admin-password-and-totp"
        secret = bytearray(sentinel)
        client = FakeClient(b"result_status=verified\n")
        runner = object.__new__(SSHRunner)
        runner.connect = lambda _name, **kwargs: client
        runner.release_id = "baiyu.codex-state-0.1.0-deadbeef"
        runner.deployment_mode = "plugin-package"
        events: list[dict[str, object]] = []
        runner._emit = lambda _name, **event: events.append(event)
        runner._wrap_remote_raw_logging = mock.Mock(side_effect=AssertionError("sensitive input must not use raw logs"))

        result = runner.run_with_sensitive_input(
            "racknerd",
            "python3 /opt/sub2api/plugin-authorize.py",
            {"result_status"},
            secret,
        )

        self.assertEqual(result.values, {"result_status": "verified"})
        self.assertEqual(secret, bytearray(len(sentinel)))
        serialized = json.dumps(events)
        self.assertNotIn(sentinel.decode(), serialized)
        self.assertNotIn("input_bytes", serialized)
        self.assertIn("sensitive", serialized)
        runner._wrap_remote_raw_logging.assert_not_called()

    def test_sensitive_input_is_zeroed_on_remote_failure_without_echoing_secret(self) -> None:
        sentinel = b"failure-secret-sentinel"
        secret = bytearray(sentinel)
        client = FakeClient(b"", sentinel)
        runner = object.__new__(SSHRunner)
        runner.connect = lambda _name, **kwargs: client
        runner.release_id = "baiyu.codex-state-0.1.0-deadbeef"
        runner.deployment_mode = "plugin-package"
        events: list[dict[str, object]] = []
        runner._emit = lambda _name, **event: events.append(event)
        runner._wrap_remote_raw_logging = mock.Mock(side_effect=AssertionError("sensitive input must not use raw logs"))

        with self.assertRaises(RuntimeError) as raised:
            runner.run_with_sensitive_input(
                "racknerd",
                "python3 /opt/sub2api/plugin-authorize.py",
                {"result_status"},
                secret,
            )

        self.assertEqual(secret, bytearray(len(sentinel)))
        self.assertNotIn(sentinel.decode(), str(raised.exception))
        self.assertNotIn(sentinel.decode(), json.dumps(events))
        runner._wrap_remote_raw_logging.assert_not_called()

    def test_sensitive_input_rejects_sensitive_return_fields_before_connecting(self) -> None:
        runner = object.__new__(SSHRunner)
        runner.connect = mock.Mock()
        for field in ("token", "password", "authorization", "cookie", "body", "headers"):
            secret = bytearray(b"short-lived-secret")
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, "sensitive"):
                runner.run_with_sensitive_input("racknerd", "true", {field}, secret)
            runner.connect.assert_not_called()
            self.assertEqual(secret, bytearray(len(secret)))

    def test_all_structured_transfer_events_declare_stage(self) -> None:
        source = (DEPLOY_ROOT / "release" / "ssh.py").read_text(encoding="utf-8")
        tree = ast.parse(source)
        missing: list[int] = []
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute) or node.func.attr != "_emit":
                continue
            if not any(keyword.arg == "stage" for keyword in node.keywords):
                missing.append(node.lineno)
        self.assertEqual(missing, [])

    def test_transfer_ranges_are_contiguous_and_balanced(self) -> None:
        self.assertEqual(SSHRunner._transfer_ranges(0, 16), [(0, 0)])
        ranges = SSHRunner._transfer_ranges(100, 16)
        self.assertEqual(len(ranges), 16)
        self.assertEqual(ranges[0][0], 0)
        self.assertEqual(ranges[-1][1], 100)
        self.assertTrue(all(end > start for start, end in ranges))
        self.assertLessEqual(max(end - start for start, end in ranges) - min(end - start for start, end in ranges), 1)

    def test_large_upload_uses_eight_parts_and_atomic_assembly(self) -> None:
        runner = object.__new__(SSHRunner)
        runner.temp_dirs = {("vm", "/tmp/transfer")}
        runner._require_temp_path = lambda *_args: None
        uploaded: list[tuple[int, int]] = []
        runner._upload_range = lambda _name, _local, _remote, start, end: uploaded.append((start, end))
        runner.run = mock.Mock(return_value=SSHResult({"assembled_size": str(64 * 1024 * 1024)}))
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "image.tar.gz"
            path.write_bytes(b"x" * (64 * 1024 * 1024))
            runner._upload_file_parallel("vm", path, "/tmp/transfer/image.tar.gz", 0o400)
        self.assertEqual(len(uploaded), 8)
        self.assertEqual(sorted(uploaded)[0][0], 0)
        self.assertEqual(sorted(uploaded)[-1][1], 64 * 1024 * 1024)
        script = runner.run.call_args.args[1]
        self.assertIn("cat --", script)
        self.assertIn("mv -f", script)
        self.assertIn("assembled_size", script)

    def test_large_upload_preserves_parts_when_a_part_fails(self) -> None:
        runner = object.__new__(SSHRunner)
        runner.temp_dirs = {("vm", "/tmp/transfer")}
        runner._require_temp_path = lambda *_args: None
        runner._emit = lambda *_args, **_kwargs: None
        runner.run = mock.Mock()
        runner._upload_range = mock.Mock(side_effect=OSError("disconnect"))
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "image.tar.gz"
            path.write_bytes(b"x" * (64 * 1024 * 1024))
            with self.assertRaisesRegex(OSError, "disconnect"):
                runner._upload_file_parallel("vm", path, "/tmp/transfer/image.tar.gz", 0o400)
        runner.run.assert_not_called()

    def test_large_download_uses_eight_parts_and_atomic_assembly(self) -> None:
        runner = object.__new__(SSHRunner)
        runner.temp_dirs = {("vm", "/tmp/transfer")}
        runner._require_temp_path = lambda *_args: None
        downloaded: list[tuple[int, int]] = []

        def download_range(_name, _remote, local, start, end, _file_size):
            downloaded.append((start, end))
            local.write_bytes(bytes([len(downloaded)]) * (end - start))

        runner._download_range = download_range
        with tempfile.TemporaryDirectory() as directory:
            local = Path(directory) / "image.tar.gz"
            runner._download_file_parallel("vm", "/tmp/transfer/image.tar.gz", local, 64)
            self.assertEqual(local.stat().st_size, 64)
            self.assertEqual(len(downloaded), 8)
            self.assertEqual(sorted(downloaded)[0][0], 0)
            self.assertEqual(sorted(downloaded)[-1][1], 64)
            self.assertFalse(any(local.parent.glob("image.tar.gz.parallel-*")))

    def test_large_download_recovers_failed_parallel_parts_serially(self) -> None:
        runner = object.__new__(SSHRunner)
        runner.temp_dirs = {("vm", "/tmp/transfer")}
        runner._require_temp_path = lambda *_args: None
        events: list[str] = []
        runner._emit = lambda _name, **event: events.append(event["event"])
        attempts: dict[int, int] = {}

        def download_range(_name, _remote, local, start, end, _file_size):
            attempts[start] = attempts.get(start, 0) + 1
            if start != 0 and attempts[start] == 1:
                raise paramiko.SSHException("connection reset")
            local.write_bytes(bytes([start % 251]) * (end - start))

        runner._download_range = download_range
        with tempfile.TemporaryDirectory() as directory:
            local = Path(directory) / "image.tar.gz"
            runner._download_file_parallel("vm", "/tmp/transfer/image.tar.gz", local, 64)
            self.assertEqual(local.stat().st_size, 64)
            self.assertFalse(any(local.parent.glob("image.tar.gz.parallel-*")))
        self.assertIn("transfer_parallel_degraded", events)
        self.assertEqual(TRANSFER_MAX_ACTIVE_CONNECTIONS, 8)

    def test_large_download_keeps_checkpoints_after_part_failure(self) -> None:
        runner = object.__new__(SSHRunner)
        runner.temp_dirs = {("vm", "/tmp/transfer")}
        runner._require_temp_path = lambda *_args: None

        def download_range(_name, _remote, local, start, end, _file_size):
            if start == 0:
                local.write_bytes(b"done" * ((end - start) // 4))
                return
            raise OSError("disconnect")

        runner._download_range = download_range
        with tempfile.TemporaryDirectory() as directory:
            local = Path(directory) / "image.tar.gz"
            with self.assertRaisesRegex(OSError, "disconnect"):
                runner._download_file_parallel("vm", "/tmp/transfer/image.tar.gz", local, 64)
            self.assertTrue((local.parent / "image.tar.gz.parallel-part-00").is_file())
            self.assertFalse(local.exists())

    def test_download_uses_prefetch_and_resumes_local_checkpoint(self) -> None:
        value = b"0123456789"
        runner = object.__new__(SSHRunner)
        runner.temp_dirs = {("vm", "/tmp/transfer")}

        class Source:
            def __init__(self):
                self.position = 0
                self.prefetch_args = None
                self.channel = paramiko.Channel(1)

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                pass

            def settimeout(self, _timeout):
                pass

            def seek(self, position):
                self.position = position

            def prefetch(self, file_size, max_concurrent_requests):
                self.prefetch_args = (file_size, max_concurrent_requests)

            def read(self, size):
                chunk = value[self.position:self.position + size]
                self.position += len(chunk)
                return chunk

        source = Source()

        class SFTP:
            def lstat(self, _path):
                return SimpleNamespace(st_size=len(value), st_mode=stat.S_IFREG | 0o600, st_nlink=1)

            def file(self, _path, _mode):
                return source

            def close(self):
                pass

        class Client:
            def open_sftp(self):
                return SFTP()

            def close(self):
                pass

        runner.connect = lambda _name: Client()
        with tempfile.TemporaryDirectory() as directory:
            local = Path(directory) / "recovery.tar"
            local.write_bytes(value[:3])
            runner.download_file("vm", "/tmp/transfer/recovery.tar", local)
            self.assertEqual(local.read_bytes(), value)
        self.assertEqual(source.prefetch_args, (len(value), 64))

    def test_racknerd_large_download_uses_single_resumable_prefetch_transport(self) -> None:
        runner = object.__new__(SSHRunner)
        runner.temp_dirs = {("racknerd", "/tmp/transfer")}
        runner._require_temp_path = lambda *_args: None
        runner._remote_file_size = mock.Mock(return_value=64 * 1024 * 1024)
        runner._download_file_sequential = mock.Mock()
        runner._download_file_parallel = mock.Mock()
        with tempfile.TemporaryDirectory() as directory:
            local = Path(directory) / "recovery.tar"
            runner.download_file("racknerd", "/tmp/transfer/recovery.tar", local)
        runner._download_file_sequential.assert_called_once_with("racknerd", "/tmp/transfer/recovery.tar", local)
        runner._download_file_parallel.assert_not_called()

    def test_connection_files_are_repo_local(self) -> None:
        self.assertEqual(SSH_CONFIG, ROOT / ".ssh.local")
        self.assertEqual(KNOWN_HOSTS, ROOT / ".tmp" / "known_hosts")

    def test_validates_http_connect_relay_route(self) -> None:
        runner = object.__new__(SSHRunner)
        runner.servers = {
            "dmit": {"host": "relay.test", "user": "root", "password": "secret", "connection": "direct"},
            "racknerd": {
                "host": "rack.test", "user": "root", "password": "secret",
                "connection": "http_connect_via_ssh", "proxy_via": "dmit", "proxy": "192.0.2.30:1080",
            },
        }
        runner._validate_proxy_routes()

    def test_rejects_recursive_http_connect_relay_route(self) -> None:
        runner = object.__new__(SSHRunner)
        runner.servers = {
            "dmit": {
                "host": "relay.test", "user": "root", "password": "secret", "connection": "http_connect_via_ssh",
                "proxy_via": "racknerd", "proxy": "192.0.2.30:1080",
            },
            "racknerd": {
                "host": "rack.test", "user": "root", "password": "secret", "connection": "http_connect_via_ssh",
                "proxy_via": "dmit", "proxy": "192.0.2.30:1080",
            },
        }
        with self.assertRaisesRegex(RuntimeError, "relay"):
            runner._validate_proxy_routes()

    def test_http_connect_consumes_only_proxy_headers(self) -> None:
        class Channel:
            def __init__(self):
                self.response = bytearray(b"HTTP/1.0 200 Connection established\r\nHeader: value\r\n\r\nSSH-banner")
                self.request = b""

            def sendall(self, value: bytes) -> None:
                self.request += value

            def recv(self, size: int) -> bytes:
                value = bytes(self.response[:size])
                del self.response[:size]
                return value

        channel = Channel()
        SSHRunner._establish_http_connect(channel, "rack.test", 1030)
        self.assertEqual(bytes(channel.response), b"SSH-banner")
        self.assertIn(b"CONNECT rack.test:1030 HTTP/1.1", channel.request)

    def test_http_connect_rejects_non_200(self) -> None:
        class Channel:
            response = bytearray(b"HTTP/1.0 403 Access denied\r\n\r\n")

            def sendall(self, _value: bytes) -> None:
                pass

            def recv(self, size: int) -> bytes:
                value = bytes(self.response[:size])
                del self.response[:size]
                return value

        with self.assertRaisesRegex(OSError, "rejected"):
            SSHRunner._establish_http_connect(Channel(), "rack.test", 1030)

    def test_connection_retries_transport_banner_failures(self) -> None:
        runner = object.__new__(SSHRunner)
        runner.servers = {"vm": {"host": "example.test", "user": "root", "password": "secret"}}
        runner.temp_dirs = set()
        clients = []
        attempts = {"count": 0}

        class Transport:
            def set_keepalive(self, _seconds: int) -> None:
                pass

        class Client:
            def load_host_keys(self, _path: str) -> None:
                pass

            def get_host_keys(self):
                return {}

            def set_missing_host_key_policy(self, _policy) -> None:
                pass

            def connect(self, **_kwargs) -> None:
                attempts["count"] += 1
                if attempts["count"] < 3:
                    raise paramiko.SSHException("banner")

            def get_transport(self):
                return Transport()

            def close(self) -> None:
                pass

        clients.extend([Client(), Client(), Client()])
        with mock.patch("release.ssh.paramiko.SSHClient", side_effect=clients), mock.patch("release.ssh.time.sleep"):
            self.assertIs(clients[2], runner.connect("vm"))

    def test_connection_uses_shorter_keepalive_for_socks_proxy(self) -> None:
        keepalive_seconds: list[int] = []

        class Transport:
            def set_keepalive(self, seconds: int) -> None:
                keepalive_seconds.append(seconds)

        class Client:
            def load_host_keys(self, _path: str) -> None:
                pass

            def get_host_keys(self):
                return {}

            def set_missing_host_key_policy(self, _policy) -> None:
                pass

            def connect(self, **_kwargs) -> None:
                pass

            def get_transport(self):
                return Transport()

            def close(self) -> None:
                pass

        runner = object.__new__(SSHRunner)
        runner.servers = {
            "racknerd": {
                "host": "example.test",
                "user": "root",
                "password": "secret",
                "proxy": "127.0.0.1:7897",
            },
            "vm": {"host": "example.test", "user": "root", "password": "secret"},
        }
        runner.temp_dirs = set()
        proxy_socket = mock.Mock()
        with (
            mock.patch("release.ssh.paramiko.SSHClient", side_effect=[Client(), Client()]),
            mock.patch("release.ssh.socks.socksocket", return_value=proxy_socket),
        ):
            runner.connect("racknerd").close()
            runner.connect("vm").close()
        self.assertEqual(keepalive_seconds, [PROXY_SSH_KEEPALIVE_SECONDS, DIRECT_SSH_KEEPALIVE_SECONDS])

    def runner(self, stdout: bytes, stderr: bytes = b"", exit_code: int = 0) -> SSHRunner:
        instance = object.__new__(SSHRunner)
        instance.connect = lambda name, **kwargs: FakeClient(stdout, stderr, exit_code)
        instance.temp_dirs = set()
        return instance

    def test_accepts_only_declared_fields(self) -> None:
        result = self.runner(b"health=pass\nimage=sha256\n").run("vm", "true", {"health", "image"})
        self.assertEqual(result.values["health"], "pass")

    def test_connection_and_channel_open_cannot_dispatch_late(self) -> None:
        for phase in ('connect', 'open_session'):
            with self.subTest(phase=phase):
                runner = object.__new__(SSHRunner)
                client = FakeClient(b'health=pass\n')
                unblock = threading.Event()

                def delayed(**_kwargs):
                    unblock.wait(2)
                    return client if phase == 'connect' else client.channel

                runner.connect = mock.Mock(return_value=client)
                if phase == 'connect':
                    runner.connect.side_effect = lambda _name, **kwargs: delayed(**kwargs)
                else:
                    client.open_session.side_effect = delayed
                started = time.monotonic()
                try:
                    with self.assertRaises(TimeoutError):
                        runner.run('vm', 'once', {'health'}, timeout=0.15)
                    self.assertLess(time.monotonic() - started, 1)
                finally:
                    unblock.set()
                self.assertTrue(client.closed.wait(1))
                runner.connect.assert_called_once()
                client.channel.exec_command.assert_not_called()

    def test_ack_input_and_status_waits_have_a_hard_deadline(self) -> None:
        for phase in ('exec_command', 'sendall', 'shutdown_write', 'recv_exit_status'):
            with self.subTest(phase=phase):
                runner = object.__new__(SSHRunner)
                client = FakeClient(b'health=pass\n')
                runner.connect = mock.Mock(return_value=client)
                client.close = mock.Mock(wraps=client.close)
                blocked = mock.Mock(side_effect=lambda *_args: client.closed.wait(2))
                setattr(client.channel, phase, blocked)
                started = time.monotonic()
                with self.assertRaises(TimeoutError):
                    runner.run_with_input('vm', 'once', {'health'}, b'fixture', timeout=0.15)
                self.assertLess(time.monotonic() - started, 1)
                self.assertTrue(client.closed.wait(1))
                runner.connect.assert_called_once()
                client.close.assert_called_once()
                client.channel.exec_command.assert_called_once()
                blocked.assert_called_once()
                if phase == 'exec_command':
                    client.channel.sendall.assert_not_called()

    def test_eof_without_exit_status_times_out_without_logging_or_retry(self) -> None:
        for sensitive in (False, True):
            with self.subTest(sensitive=sensitive):
                runner = object.__new__(SSHRunner)
                client = FakeClient(b'health=pass\n', b'private-output')
                client.channel.status_event.clear()
                client.channel.recv_exit_status = mock.Mock(side_effect=AssertionError('no exit status'))
                runner.connect = mock.Mock(return_value=client)
                events = []
                runner._emit = lambda _name, **event: events.append(event)
                data = bytearray(b'private-input')
                run = runner.run_with_sensitive_input if sensitive else runner.run_with_input
                started = time.monotonic()
                with self.assertRaises(TimeoutError):
                    run('vm', 'private-command', {'health'}, data, timeout=0.15)
                self.assertLess(time.monotonic() - started, 1)
                self.assertTrue(client.closed.wait(1))
                runner.connect.assert_called_once()
                client.channel.exec_command.assert_called_once()
                client.channel.recv_exit_status.assert_not_called()
                self.assertEqual([event['event'] for event in events], ['command_started', 'command_failed'])
                self.assertNotIn('private', json.dumps(events))
                if sensitive:
                    self.assertEqual(data, bytearray(len(data)))

    def test_closed_channel_without_status_is_disconnected(self) -> None:
        client = FakeClient(b'\xff', exit_code=-1)
        client.channel.closed = True
        runner = object.__new__(SSHRunner)
        runner.connect = mock.Mock(return_value=client)
        with self.assertRaises(EOFError):
            runner.run('vm', 'once', set(), timeout=1)
        client.channel.exec_command.assert_called_once()

    def test_sensitive_input_zeroed_even_when_connection_fails(self) -> None:
        runner = object.__new__(SSHRunner)
        runner.connect = mock.Mock(side_effect=TimeoutError())
        secret = bytearray(b'fixture')
        with self.assertRaises(TimeoutError):
            runner.run_with_sensitive_input('vm', 'once', set(), secret)
        self.assertEqual(secret, bytearray(len(secret)))
        runner.connect.assert_called_once()

    def test_output_trickle_cannot_reset_the_command_deadline(self) -> None:
        client = FakeClient(b'')
        client.channel.eof_received = False
        client.channel.status_event.clear()
        runner = object.__new__(SSHRunner)
        runner.connect = mock.Mock(return_value=client)

        def trickle(_size):
            time.sleep(0.02)
            return b'x'

        client.channel.recv_ready = mock.Mock(return_value=True)
        client.channel.recv = mock.Mock(side_effect=trickle)
        started = time.monotonic()
        with self.assertRaises(TimeoutError):
            runner.run('vm', 'once', set(), timeout=0.2)
        self.assertLess(time.monotonic() - started, 1)
        self.assertGreater(client.channel.recv.call_count, 1)
        self.assertTrue(client.closed.wait(1))
        client.channel.exec_command.assert_called_once()

    def test_both_streams_drain_before_status_and_share_connect_budget(self) -> None:
        client = FakeClient(b'health=' + b'x' * 70000 + b'\n', b'w' * 70000)
        runner = object.__new__(SSHRunner)
        now = [20.0]
        reads = []

        def connect(_name, **_kwargs):
            now[0] += 2
            return client

        def read(stream, receive, size):
            reads.append(stream)
            now[0] += 1
            return receive(size)

        runner.connect = connect
        stdout, stderr = client.channel.recv, client.channel.recv_stderr
        client.channel.recv = lambda size: read('stdout', stdout, size)
        client.channel.recv_stderr = lambda size: read('stderr', stderr, size)
        with mock.patch('release.ssh.time.monotonic', side_effect=lambda: now[0]):
            with self.assertRaises(TimeoutError):
                runner.run('vm', 'once', {'health'}, timeout=5, allow_stderr=True)
        client.open_session.assert_called_once_with(timeout=3)
        self.assertEqual(reads, ['stdout', 'stderr', 'stdout'])
        client.channel.exec_command.assert_called_once()

    def test_eof_can_precede_a_valid_exit_status(self) -> None:
        client = FakeClient(b'health=pass\n', b'warning\n')
        client.channel.status_event.clear()
        runner = object.__new__(SSHRunner)
        runner.connect = mock.Mock(return_value=client)
        with mock.patch('release.ssh.time.sleep', side_effect=lambda _delay: client.channel.status_event.set()):
            result = runner.run('vm', 'once', {'health'}, timeout=1, allow_stderr=True)
        self.assertEqual(result.values, {'health': 'pass'})
        self.assertFalse(client.channel.recv_ready() or client.channel.recv_stderr_ready())
        client.channel.exec_command.assert_called_once()

    def test_connection_retries_and_relay_share_one_deadline(self) -> None:
        runner = object.__new__(SSHRunner)
        runner.servers = {
            'relay': {'host': 'relay.test', 'user': 'root', 'password': 'fixture'},
            'vm': {'host': 'vm.test', 'user': 'root', 'password': 'fixture',
                   'proxy_via': 'relay', 'proxy': '192.0.2.30:1080'},
        }
        clients = [mock.Mock(), mock.Mock(), mock.Mock()]
        clients[0].connect.side_effect = paramiko.SSHException('banner')
        channel = clients[1].get_transport.return_value.open_channel.return_value
        now = [1.0]

        def advance(delay):
            now[0] += delay

        def trickle(_size):
            advance(0.5)
            return b'x'

        channel.recv.side_effect = trickle
        with (mock.patch('release.ssh.paramiko.SSHClient', side_effect=clients) as create,
              mock.patch('release.ssh.time.monotonic', side_effect=lambda: now[0]),
              mock.patch('release.ssh.time.sleep', side_effect=advance)):
            with self.assertRaises(TimeoutError):
                runner.run('vm', 'once', set(), timeout=3)
        self.assertEqual(create.call_count, 2)
        self.assertEqual(clients[0].connect.call_args.kwargs['timeout'], 3)
        self.assertEqual(clients[1].connect.call_args.kwargs['timeout'], 2)
        self.assertEqual(channel.settimeout.call_args.args, (0.5,))
        self.assertEqual(channel.recv.call_count, 4)
        clients[1].close.assert_called_once()
        clients[2].connect.assert_not_called()

    def test_structured_ssh_events_never_record_command_or_input(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "events.jsonl"
            runner = self.runner(b"health=pass\n")
            runner.event_log_path = str(path)
            runner.release_id = "235-aaaaaaaaaaaa-1-deadbeef"
            runner.deployment_mode = "blue-green"
            runner.run_with_input("vm", "echo api_key=secret", {"health"}, b"password=secret\n")
            content = path.read_text(encoding="utf-8")
            events = [json.loads(line) for line in content.splitlines()]
            self.assertNotIn("api_key", content)
            self.assertNotIn("password", content)
            self.assertNotIn("secret", content)
            self.assertEqual(events[0]["event"], "command_started")
            self.assertEqual(events[-1]["event"], "command_finished")
            self.assertTrue(all(event["node"] == "vm" for event in events))

    def test_release_remote_commands_write_root_only_raw_logs_on_every_node(self) -> None:
        runner = object.__new__(SSHRunner)
        runner.release_id = "235-aaaaaaaaaaaa-1-deadbeef"
        runner.deployment_mode = "downtime"
        command_id = "0123456789abcdef"
        for node, template in REMOTE_RAW_LOGS.items():
            command = runner._wrap_remote_raw_logging(node, "printf 'health=pass\\n'", command_id)
            expected = template.format(release_id=runner.release_id)
            self.assertIn(expected, command)
            self.assertIn("install -d -o 0 -g 0 -m 700", command)
            self.assertIn("0:0:600:1", command)
            self.assertIn(command_id, command)
            self.assertIn("stream=stdout", command)
            self.assertIn("stream=stderr", command)

    def test_non_release_remote_commands_do_not_create_raw_logs(self) -> None:
        runner = object.__new__(SSHRunner)
        runner.release_id = None
        runner.deployment_mode = None
        command = runner._wrap_remote_raw_logging("backup", "printf 'health=pass\\n'", "0123456789abcdef")
        self.assertNotIn("remote.raw.log", command)

    def test_reads_only_protected_structured_remote_event_log(self) -> None:
        value = b'{"schema":1}\n'
        runner = object.__new__(SSHRunner)
        runner.connect = lambda _name: FakeSFTPClient(value)
        runner.temp_dirs = set()
        self.assertEqual(runner.read_release_events("racknerd", "235-aaaaaaaaaaaa-1-deadbeef"), value)

    def test_run_with_input_keeps_structured_output_contract(self) -> None:
        result = self.runner(b"health=pass\n").run_with_input("vm", "read secret", {"health"}, b"secret\n")
        self.assertEqual(result.values, {"health": "pass"})

    def test_rejects_non_structured_or_unknown_output(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "non-structured"):
            self.runner(b"hello\n").run("vm", "true", {"health"})
        with self.assertRaisesRegex(RuntimeError, "undeclared"):
            self.runner(b"health=pass\nsecret=value\n").run("vm", "true", {"health"})

    def test_rejects_any_stderr(self) -> None:
        with self.assertRaisesRegex(UnexpectedRemoteStderr, "unexpected stderr") as caught:
            self.runner(b"health=pass\n", b"token=secret\n").run("vm", "true", {"health"})
        self.assertEqual(caught.exception.values, {"health": "pass"})

    def test_opt_in_accepts_stderr_only_for_a_valid_success_response(self) -> None:
        runner = self.runner(b"first=done\nsecond=verified\n", b"harmless warning\n")
        result = runner.run("vm", "true", {"first", "second"}, allow_stderr=True)
        self.assertEqual(result.values, {"first": "done", "second": "verified"})
        with self.assertRaisesRegex(RuntimeError, "undeclared"):
            self.runner(b"first=done\nother=value\n", b"warning\n").run(
                "vm", "true", {"first"}, allow_stderr=True
            )
        with self.assertRaisesRegex(RuntimeError, "omitted required fields"):
            self.runner(b"first=done\n", b"warning\n").run(
                "vm", "true", {"first", "second"}, allow_stderr=True
            )
        with self.assertRaisesRegex(RuntimeError, "exit code 7"):
            self.runner(b"first=done\nsecond=verified\n", b"warning\n", exit_code=7).run(
                "vm", "true", {"first", "second"}, allow_stderr=True
            )

    def test_successful_remote_wrapper_does_not_promote_stderr_to_exit_97(self) -> None:
        runner = object.__new__(SSHRunner)
        runner.release_id = "235-aaaaaaaaaaaa-1-deadbeef"
        runner.deployment_mode = "downtime"
        wrapped = runner._wrap_remote_raw_logging("racknerd", "printf 'health=pass\\n'; printf 'warning\\n' >&2", "0123456789abcdef")
        self.assertNotIn("code=97", wrapped)
        self.assertIn("stream=stderr exit=%s", wrapped)

    def test_temp_dir_rejects_path_outside_base(self) -> None:
        runner = self.runner(b"temp_dir=/tmp/escape\n")
        with self.assertRaisesRegex(RuntimeError, "invalid temporary"):
            runner.create_temp_dir("vm", "/opt/release", "stage")

    def test_sftp_rejects_unregistered_path(self) -> None:
        runner = self.runner(b"")
        with self.assertRaisesRegex(RuntimeError, "outside a registered"):
            runner.upload("vm", b"data", "/tmp/predictable")

    def test_copy_file_between_retries_transient_sftp_disconnect(self) -> None:
        runner = object.__new__(SSHRunner)
        runner.temp_dirs = {("racknerd", "/tmp/source"), ("vm", "/tmp/target")}
        runner._emit = lambda *_args, **_kwargs: None
        attempts = {"source": 0}

        class SourceFile:
            def __init__(self, fail: bool):
                self.fail = fail

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                pass

            def read(self, _size: int) -> bytes:
                if self.fail:
                    raise paramiko.SSHException("connection dropped")
                return b"payload"

        class TargetFile:
            def __init__(self, owner):
                self.owner = owner

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                pass

            def write(self, value: bytes) -> None:
                self.owner.value = value

            def flush(self) -> None:
                pass

        class SFTP:
            def __init__(self, source: bool, fail: bool = False):
                self.source = source
                self.fail = fail
                self.value = b""

            def stat(self, _path: str):
                return SimpleNamespace(st_size=7, st_mode=stat.S_IFREG | 0o600, st_nlink=1)

            lstat = stat

            def file(self, _path: str, mode: str):
                if self.source:
                    return SourceFile(self.fail)
                return TargetFile(self)

            def chmod(self, _path: str, _mode: int) -> None:
                pass

            def close(self) -> None:
                pass

        class Client:
            def __init__(self, source: bool, fail: bool = False):
                self.sftp = SFTP(source, fail)

            def open_sftp(self):
                return self.sftp

            def close(self) -> None:
                pass

        def connect(name: str):
            if name == "racknerd":
                attempts["source"] += 1
                return Client(True, attempts["source"] == 1)
            return Client(False)

        runner.connect = connect
        self.assertEqual(runner.copy_file_between("racknerd", "/tmp/source/file", "vm", "/tmp/target/file"), 7)
        self.assertEqual(attempts["source"], 2)


if __name__ == "__main__":
    unittest.main()
