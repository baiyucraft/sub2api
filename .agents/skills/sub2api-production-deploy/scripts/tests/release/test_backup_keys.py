from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

SCRIPTS = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(SCRIPTS))
from release import backup_keys as keys


class BackupKeyBoundaryTest(unittest.TestCase):
    def test_workspace_private_root_rejected_before_creation(self):
        with self.assertRaises(keys.KeyPreparationError):
            keys.prepare_root(keys.WORKSPACE / '.tmp/forbidden-private-key')

    def test_hardlinked_identity_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            original = Path(temp) / 'identity'
            original.write_bytes(b'private-placeholder')
            linked = Path(temp) / 'linked'
            os.link(original, linked)
            with self.assertRaises(keys.KeyPreparationError):
                keys.no_links(linked)

    def test_exclusive_creation_preserves_existing_identity(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'identity'
            path.write_bytes(b'preserve')
            with self.assertRaises(keys.KeyPreparationError):
                keys.exclusive_write(path, b'overwrite')
            self.assertEqual(path.read_bytes(), b'preserve')

    def test_failed_tool_output_withheld(self):
        with tempfile.TemporaryDirectory() as temp:
            tool = Path(temp) / 'tool'
            tool.write_bytes(b'executable-placeholder')
            with mock.patch.object(keys, 'run_hidden', return_value=mock.Mock(returncode=1, stdout=b'AGE-SECRET-KEY', stderr=b'private-path')):
                with self.assertRaises(keys.KeyPreparationError) as raised:
                    keys.tool_run(tool, [])
            self.assertNotIn('SECRET', str(raised.exception))
            self.assertNotIn('private-path', str(raised.exception))

    def test_public_result_never_exposes_storage_or_recipient(self):
        private = keys.PreparedIdentity(Path('/private/identity'), {'version':'version', 'created_at':'time', 'recipient':'age1public', 'identity_sha256':'a'*64, 'recipient_sha256':'b'*64})
        result = private.public()
        self.assertEqual(result['full_recovery_status'], 'not_checked')
        self.assertNotIn('identity_path', result)
        self.assertNotIn('recipient', result)
        self.assertNotIn('/private', json.dumps(result))

    def test_wrong_selftest_readback_cleans_owned_material(self):
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            identity = directory / 'identity'
            identity.write_bytes(b'keep')
            def fake_tool(_tool, args, **_):
                output = Path(args[args.index('-o') + 1])
                output.write_bytes(b'incorrect-readback')
                return b''
            with mock.patch.object(keys, 'private_permissions'), mock.patch.object(keys, 'tool_run', side_effect=fake_tool):
                with self.assertRaises(keys.KeyPreparationError):
                    keys.selftest(directory, identity, 'recipient', Path('/tool'))
            self.assertEqual(list(directory.iterdir()), [identity])
            self.assertEqual(identity.read_bytes(), b'keep')

    def test_existing_registry_mismatch_fails_before_decryption(self):
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp) / 'age-x25519-20261015T010203Z-0123456789abcdef'
            directory.mkdir()
            (directory / 'identity.agekey').write_bytes(b'identity')
            metadata = {'schema':1,'version':directory.name,'created_at':'time','recipient':'recipient','recipient_sha256':'b'*64,'identity_sha256':'c'*64,'tool_sha256':{}}
            (directory / 'registry.json').write_text(json.dumps(metadata))
            with mock.patch.object(keys, 'private_permissions'), mock.patch.object(keys, 'tool_run') as tool:
                with self.assertRaises(keys.KeyPreparationError):
                    keys._validate_existing(directory, Path('/age'), Path('/keygen'))
                tool.assert_not_called()

    def test_missing_historical_key_cannot_generate_replacement_for_old_ciphertext(self):
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            tool_dir = directory / 'tools'
            tool_dir.mkdir()
            for name in ('age', 'age-keygen'):
                (tool_dir / (name + ('.exe' if os.name == 'nt' else ''))).write_bytes(b'tool')
            root = directory / 'private'
            root.mkdir()
            with mock.patch.object(keys,'prepare_root'), mock.patch.object(keys,'private_permissions'), mock.patch.object(keys,'verify_tool_version'), mock.patch.object(keys,'tool_run') as tool:
                with self.assertRaisesRegex(keys.KeyPreparationError, 'matching historical identity unavailable'):
                    keys.prepare_identity(root=root,tool_dir=tool_dir,expected_recipient_sha256='a'*64)
                tool.assert_not_called()
                self.assertEqual(list(root.iterdir()), [])

    def test_original_tool_junction_is_rejected_before_resolve(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / 'private'
            tools = Path(temp) / 'linked-tools'
            with mock.patch.object(keys, 'prepare_root'), mock.patch.object(keys, 'no_links', side_effect=keys.KeyPreparationError('linked path')):
                with self.assertRaisesRegex(keys.KeyPreparationError, 'linked path'):
                    keys.prepare_identity(root=root, tool_dir=tools)

    def test_pinned_version_failure_never_generates_identity(self):
        with tempfile.TemporaryDirectory() as temp:
            tools = Path(temp) / 'tools'
            tools.mkdir()
            for name in ('age', 'age-keygen'):
                (tools / (name + ('.exe' if os.name == 'nt' else ''))).write_bytes(b'tool')
            with mock.patch.object(keys, 'prepare_root'), mock.patch.object(keys, 'verify_tool_version', side_effect=keys.KeyPreparationError('version differs')), mock.patch.object(keys, 'tool_run') as run:
                with self.assertRaisesRegex(keys.KeyPreparationError, 'version differs'):
                    keys.prepare_identity(root=Path(temp) / 'private', tool_dir=tools)
                run.assert_not_called()

    def test_tool_version_output_is_not_exposed(self):
        with mock.patch.object(keys, 'tool_run', return_value=b'wrong-version-sensitive-placeholder'):
            with self.assertRaises(keys.KeyPreparationError) as raised:
                keys.verify_tool_version(Path('/tool'))
            self.assertNotIn('sensitive', str(raised.exception))

    def test_unix_tool_mode_retains_owner_execute(self):
        if os.name == 'nt':
            self.skipTest('Unix executable mode only')
        with tempfile.TemporaryDirectory() as temp:
            tool = Path(temp) / 'age'
            tool.write_bytes(b'tool')
            keys.private_permissions(tool, initialize=True, executable=True)
            self.assertEqual(tool.stat().st_mode & 0o777, 0o700)

    def test_build_failure_summary_is_fixed_allowlisted_code(self):
        self.assertEqual(keys.install_failure_category(b'https://private.invalid failed TLS handshake timeout secret'), 'tls_timeout')
        self.assertEqual(keys.install_failure_category(b'unknown private-path credentials'), 'unclassified_install_failure')


class ReviewedBackupIdentityTests(unittest.TestCase):
    drill = "full-dr-11111111-1111-4111-8111-111111111111"
    recipient = "age1" + "a" * 58

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve() / "private"
        self.root.mkdir()
        self.tools = self.root.parent / "tools"
        self.tools.mkdir()
        for name in ("age", "age-keygen"):
            (self.tools / (name + (".exe" if os.name == "nt" else ""))).write_bytes(name.encode())
        self.options = dict(root=self.root, tool_dir=self.tools, drill_id=self.drill,
                            expected_recipient_sha256=keys.sha(self.recipient.encode()),
                            expected_identity_sha256=keys.sha(b"approved"))
        for name, effect in (("private_permissions", lambda path, **kwargs: keys.no_links(path)),
                             ("tool_run", self.tool), ("prepare_tools", AssertionError("install")),
                             ("prepare_root", AssertionError("create")), ("exclusive_write", AssertionError("write"))):
            patch = mock.patch.object(keys, name, side_effect=effect)
            patch.start()
            self.addCleanup(patch.stop)

    def tool(self, tool, args, *, input_data=None):
        if args == ["--version"]:
            return keys.AGE_VERSION.encode()
        if args[0] == "-y":
            return self.recipient.encode()
        if args[0] == "-r":
            return b"encrypted" + input_data
        if args[0] == "--decrypt":
            return input_data.removeprefix(b"encrypted")
        self.fail("unexpected tool invocation")

    def version(self, parent, identity=b"approved", index=1):
        directory = parent / f"age-x25519-20261015T010203Z-{index:016x}"
        directory.mkdir(parents=True)
        (directory / "identity.agekey").write_bytes(identity)
        document = dict(schema=1, version=directory.name, created_at="time", recipient=self.recipient,
                        identity_sha256=keys.sha(identity), recipient_sha256=keys.sha(self.recipient.encode()),
                        tool_sha256={name: keys.sha(name.encode()) for name in ("age", "age-keygen")})
        (directory / "registry.json").write_text(json.dumps(document), encoding="utf-8")
        return directory

    def test_exact_drill_and_both_digests_select_only_the_approved_version(self):
        self.version(self.root)
        self.version(self.root / self.drill.replace("1111", "2222"))
        selected = self.version(self.root / self.drill)
        self.version(self.root / self.drill, b"same recipient, different identity", index=2)
        result = keys.prepare_identity(**self.options)
        self.assertEqual(result.identity_path.parent, selected)
        self.assertNotIn(str(self.root), json.dumps(result.public()))
        self.assertNotIn(self.recipient, json.dumps(result.public()))

    def test_missing_drill_uses_only_exact_legacy_identity(self):
        self.version(self.root / self.drill.replace("1111", "2222"))
        with self.assertRaisesRegex(keys.KeyPreparationError, "unavailable"):
            keys.prepare_identity(**self.options)
        selected = self.version(self.root)
        self.assertEqual(keys.prepare_identity(**self.options).identity_path.parent, selected)
        self.assertFalse((self.root / self.drill).exists())

    def test_damaged_or_other_tool_versions_do_not_block_scoped_or_legacy_lookup(self):
        self.version(self.root / self.drill.replace("1111", "2222"))
        for parent in (self.root, self.root / self.drill):
            with self.subTest(scoped=parent != self.root):
                selected = self.version(parent)
                old = self.version(parent, b"previous identity", index=2)
                registry = old / "registry.json"
                document = json.loads(registry.read_bytes())
                document["tool_sha256"]["age"] = "0" * 64
                registry.write_text(json.dumps(document), encoding="utf-8")
                damaged = self.version(parent, b"damaged", index=3)
                (damaged / "identity.agekey").unlink()
                malformed = self.version(parent, b"malformed", index=4)
                (malformed / "registry.json").write_bytes(b"{")
                with mock.patch.object(keys, "_validate_existing", wraps=keys._validate_existing) as validate:
                    self.assertEqual(keys.prepare_identity(**self.options).identity_path.parent, selected)
                    self.assertEqual([call.args[0] for call in validate.call_args_list], [selected])

    def test_selected_version_must_match_tool_and_identity_bytes(self):
        self.version(self.root)
        self.version(self.root / self.drill.replace("1111", "2222"))
        selected = self.version(self.root / self.drill)
        registry = selected / "registry.json"
        document = json.loads(registry.read_bytes())
        document["tool_sha256"]["age"] = "0" * 64
        registry.write_text(json.dumps(document), encoding="utf-8")
        with self.assertRaisesRegex(keys.KeyPreparationError, "tool bytes"):
            keys.prepare_identity(**self.options)
        (selected / "identity.agekey").write_bytes(b"changed")
        with self.assertRaisesRegex(keys.KeyPreparationError, "fingerprint differs"):
            keys.prepare_identity(**self.options)

    def test_legacy_recipient_only_lookup_skips_unrelated_versions(self):
        selected = self.version(self.root)
        unrelated = self.version(self.root, b"old", index=2)
        registry = unrelated / "registry.json"
        document = json.loads(registry.read_bytes())
        document["recipient"] = "age1" + "c" * 58
        document["recipient_sha256"] = keys.sha(document["recipient"].encode())
        document["tool_sha256"]["age"] = "0" * 64
        registry.write_text(json.dumps(document), encoding="utf-8")
        with mock.patch.object(keys, "prepare_root"), mock.patch.object(keys, "exclusive_write", side_effect=Path.write_bytes):
            result = keys.prepare_identity(root=self.root, tool_dir=self.tools,
                                           expected_recipient_sha256=self.options["expected_recipient_sha256"])
        self.assertEqual(result.identity_path.parent, selected)
        self.assertFalse((self.root / ".preparation.lock").exists())

    def test_failed_in_memory_selftest_does_not_release_identity(self):
        directory = self.version(self.root / self.drill)
        keys.tool_run.side_effect = lambda tool, args, **kwargs: (
            b"incorrect" if args[0] == "--decrypt" else self.tool(tool, args, **kwargs)
        )
        with self.assertRaisesRegex(keys.KeyPreparationError, "selftest"):
            keys.prepare_identity(**self.options)
        self.assertEqual({path.name for path in directory.iterdir()}, {"registry.json", "identity.agekey"})

    def test_existing_drill_never_falls_through_to_a_matching_legacy_identity(self):
        self.version(self.root)
        directory = self.version(self.root / self.drill, b"wrong")
        with self.assertRaisesRegex(keys.KeyPreparationError, "unavailable"):
            keys.prepare_identity(**self.options)
        (directory / "identity.agekey").write_bytes(b"approved")
        with self.assertRaisesRegex(keys.KeyPreparationError, "unavailable"):
            keys.prepare_identity(**self.options)
        keys.tool_run.assert_not_called()

    def test_digest_mismatch_duplicate_or_incomplete_scope_blocks(self):
        self.version(self.root / self.drill)
        for invalid in ({"expected_recipient_sha256": "0" * 64}, {"expected_identity_sha256": "0" * 64},
                        {"expected_identity_sha256": None}, {"expected_recipient_sha256": None},
                        {"drill_id": None}, {"drill_id": "../" + self.drill}, {"drill_id": self.drill.upper()}):
            with self.subTest(fields=list(invalid)), self.assertRaises(keys.KeyPreparationError):
                keys.prepare_identity(**{**self.options, **invalid})
        self.version(self.root / self.drill, index=2)
        with self.assertRaisesRegex(keys.KeyPreparationError, "ambiguous"):
            keys.prepare_identity(**self.options)

    def test_busy_or_linked_drill_rejected_without_fallback(self):
        self.version(self.root)
        directory = self.version(self.root / self.drill)
        lock = directory.parent / ".preparation.lock"
        lock.write_bytes(b"busy")
        with self.assertRaisesRegex(keys.KeyPreparationError, "busy"):
            keys.prepare_identity(**self.options)
        lock.unlink()
        os.link(directory / "registry.json", self.root / "hardlink")
        with self.assertRaisesRegex(keys.KeyPreparationError, "unavailable"):
            keys.prepare_identity(**self.options)
        keys.tool_run.assert_not_called()
        (self.root / "hardlink").unlink()
        os.link(directory / "identity.agekey", self.root / "hardlink")
        with self.assertRaisesRegex(keys.KeyPreparationError, "hard-linked"):
            keys.prepare_identity(**self.options)


if __name__ == '__main__':
    unittest.main()
