# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
"""Offline credential tests. All scratch files stay inside this project."""
from contextlib import redirect_stdout, redirect_stderr
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import credential_store
from credential_store import CredentialStore, CredentialStoreError, WindowsDPAPICodec

PROJECT = Path(__file__).resolve().parents[1]
FAKE_TOKEN = "offline-only-synthetic-token"


class TestCodec:
    """Explicit test double, never selected by production code."""
    def protect(self, value):
        return b"test-cipher:" + bytes(byte ^ 0xA5 for byte in value)

    def unprotect(self, value):
        if not value.startswith(b"test-cipher:"):
            raise ValueError("bad synthetic ciphertext")
        return bytes(byte ^ 0xA5 for byte in value[len(b"test-cipher:"):])


class CredentialStoreTests(unittest.TestCase):
    def setUp(self):
        root = PROJECT / "work" / "credential-store-tests"
        root.mkdir(parents=True, exist_ok=True)
        self.temporary = tempfile.TemporaryDirectory(dir=root)
        self.addCleanup(self.temporary.cleanup)
        self.path = Path(self.temporary.name) / "nested" / "garage61.dpapi"
        self.store = CredentialStore(self.path, codec=TestCodec())

    def test_roundtrip_only_ciphertext_is_written_and_delete_is_idempotent(self):
        self.assertIsNone(self.store.load_token())
        self.assertFalse(self.store.is_configured())
        self.store.save_token(FAKE_TOKEN)
        self.assertNotIn(FAKE_TOKEN.encode(), self.path.read_bytes())
        self.assertEqual(self.store.load_token(), FAKE_TOKEN)
        self.assertTrue(self.store.is_configured())
        self.assertNotIn(FAKE_TOKEN, repr(self.store))
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])
        self.store.delete_token()
        self.store.delete_token()
        self.assertFalse(self.store.is_configured())

    def test_invalid_tokens_are_rejected_without_reflection_or_file_creation(self):
        for token in (None, "", "space inside", "abc\r\nHeader: value", "x" * 4097, "秘密"):
            with self.subTest(kind=type(token).__name__):
                with self.assertRaises(CredentialStoreError) as raised:
                    self.store.save_token(token)
                if token:
                    self.assertNotIn(token, str(raised.exception))
                self.assertFalse(self.path.exists())

    def test_plaintext_wrong_format_corruption_and_size_are_rejected(self):
        self.path.parent.mkdir(parents=True)
        for value in (FAKE_TOKEN.encode(), b"G61DPAPI\x00\x01garbage", b"x" * 65537):
            self.path.write_bytes(value)
            with self.assertRaises(CredentialStoreError) as raised:
                self.store.load_token()
            self.assertNotIn(FAKE_TOKEN, str(raised.exception))

    def test_codec_failure_has_no_plaintext_fallback_and_preserves_existing_file(self):
        self.store.save_token(FAKE_TOKEN)
        before = self.path.read_bytes()
        with patch.object(self.store._codec, "protect", side_effect=RuntimeError(FAKE_TOKEN)):
            with self.assertRaises(CredentialStoreError) as raised:
                self.store.save_token("other-synthetic-token")
        self.assertNotIn(FAKE_TOKEN, str(raised.exception))
        self.assertEqual(self.path.read_bytes(), before)

    def test_decrypt_exception_is_sanitized(self):
        self.store.save_token(FAKE_TOKEN)
        for error in (RuntimeError(FAKE_TOKEN), CredentialStoreError(FAKE_TOKEN)):
            with patch.object(self.store._codec, "unprotect", side_effect=error):
                with self.assertRaises(CredentialStoreError) as raised:
                    self.store.load_token()
            self.assertNotIn(FAKE_TOKEN, str(raised.exception))

    def test_atomic_replace_failure_cleans_temporary_encrypted_file(self):
        self.store.save_token(FAKE_TOKEN)
        before = self.path.read_bytes()
        with patch.object(credential_store.os, "replace", side_effect=OSError("synthetic failure")):
            with self.assertRaises(CredentialStoreError):
                self.store.save_token("other-synthetic-token")
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])

    def test_path_guard_rejects_parent_escape_and_absolute_outside(self):
        for path in ("../credential-test-outside.dpapi", PROJECT.parent / "outside.dpapi"):
            with self.assertRaises(CredentialStoreError):
                CredentialStore(path, codec=TestCodec())

    def test_default_backend_is_dpapi_and_non_windows_does_not_fall_back(self):
        self.assertIsInstance(CredentialStore(self.path)._codec, WindowsDPAPICodec)
        with patch.object(credential_store.sys, "platform", "linux"):
            with self.assertRaises(CredentialStoreError):
                CredentialStore(self.path).save_token(FAKE_TOKEN)
        self.assertFalse(self.path.exists())

    def test_cli_check_only_never_returns_token(self):
        for value, expected in ((True, "configured\n"), (False, "not_configured\n")):
            output = io.StringIO()
            with patch.object(credential_store, "CredentialStore") as store, redirect_stdout(output):
                store.return_value.is_configured.return_value = value
                self.assertEqual(credential_store.main(["--check-only"]), 0)
            self.assertEqual(output.getvalue(), expected)

    def test_cli_save_uses_hidden_prompt_and_does_not_echo(self):
        output = io.StringIO()
        with patch.object(credential_store, "CredentialStore") as store, \
             patch.object(credential_store.getpass, "getpass", return_value=FAKE_TOKEN), redirect_stdout(output):
            self.assertEqual(credential_store.main(["--save"]), 0)
            store.return_value.save_token.assert_called_once_with(FAKE_TOKEN)
        self.assertNotIn(FAKE_TOKEN, output.getvalue())

    def test_cli_refuses_getpass_echo_fallback(self):
        output, errors = io.StringIO(), io.StringIO()
        with patch.object(credential_store, "CredentialStore") as store, \
             patch.object(credential_store.getpass, "getpass", side_effect=credential_store.getpass.GetPassWarning), \
             redirect_stdout(output), redirect_stderr(errors):
            self.assertEqual(credential_store.main(["--save"]), 1)
            store.return_value.save_token.assert_not_called()
        self.assertNotIn(FAKE_TOKEN, output.getvalue() + errors.getvalue())


if __name__ == "__main__":
    unittest.main()
