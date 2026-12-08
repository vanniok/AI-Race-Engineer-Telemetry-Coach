# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
"""Fake-host, fake-state diagnostic tests; all artifacts stay under project/work."""
from datetime import datetime
import hashlib
import json
import logging
from pathlib import Path
import shutil
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import zipfile

import diagnostics
from diagnostics import APP_VERSION, DiagnosticsError, DiagnosticsService, PROJECT_DIR, local_path


class DiagnosticsTests(unittest.TestCase):
    def setUp(self):
        directory = PROJECT_DIR / "work" / "diagnostics-tests"
        directory.mkdir(parents=True, exist_ok=True)
        self.temporary = tempfile.TemporaryDirectory(dir=directory)
        self.addCleanup(self.temporary.cleanup)
        self.folder = Path(self.temporary.name)

    def service(self, root=None, **kwargs):
        service = DiagnosticsService(root=root or self.folder, host_key_provider=kwargs.pop("host_key_provider", lambda: "fake-host-a"),
                                     attach_logging=kwargs.pop("attach_logging", False), **kwargs)
        self.addCleanup(service.close)
        return service

    def contents(self, path):
        with zipfile.ZipFile(path) as archive:
            return {name: archive.read(name).decode("utf-8") for name in archive.namelist()}

    def test_identity_stable_on_same_host_new_session_and_alias_survives(self):
        first = self.service()
        identity = first.identity()
        self.assertRegex(identity["device_id"], r"^SIM-[0-9A-F]{12}$")
        self.assertEqual(identity["app_version"], "2026.11.08-local.2")
        self.assertEqual(first.set_alias("  二号模拟器  ")["device_alias"], "二号模拟器")
        self.assertTrue(first.close())
        second = self.service()
        self.assertEqual(second.identity()["device_id"], identity["device_id"])
        self.assertNotEqual(second.identity()["session_id"], identity["session_id"])
        self.assertEqual(second.identity()["device_alias"], "二号模拟器")
        persisted = json.loads((self.folder / "data/device_identity.json").read_text(encoding="utf-8"))
        self.assertEqual(persisted["host_fingerprint"], hashlib.sha256(b"fake-host-a").hexdigest())
        self.assertNotIn("fake-host-a", json.dumps(persisted))

    def test_copied_directory_on_other_host_regenerates_id_and_clears_alias(self):
        original_root = self.folder / "original"
        first = self.service(original_root)
        first.set_alias("模拟器A")
        first.close()
        copied_root = self.folder / "copied"
        shutil.copytree(original_root, copied_root)
        copied = self.service(copied_root, host_key_provider=lambda: "fake-host-b")
        self.assertNotEqual(copied.identity()["device_id"], first.identity()["device_id"])
        self.assertEqual(copied.identity()["device_alias"], "")
        self.assertIn(copied.identity()["device_id"], str(copied.log_path))
        self.assertNotIn(first.identity()["device_id"], "\n".join(self.contents(copied.export_bundle({})).values()))

    def test_alias_validation_never_reflects_rejected_input(self):
        service = self.service()
        service.set_alias("a" * 40)
        for invalid in ("a" * 41, "bad\nalias", "bad\ralias", "bad\talias", "bad\x00alias", "bad\u0085alias", "bad\u2028alias", None):
            with self.subTest(invalid=repr(invalid)):
                with self.assertRaises(DiagnosticsError):
                    service.set_alias(invalid)
        self.assertEqual(service.identity()["device_alias"], "a" * 40)

    def test_corrupt_identity_or_wrong_schema_fields_get_fresh_valid_identity(self):
        identity_path = self.folder / "data/device_identity.json"
        identity_path.parent.mkdir()
        identity_path.write_text('{"device_id": "../../bad", "device_alias": "secret"}', encoding="utf-8")
        service = self.service()
        self.assertRegex(service.identity()["device_id"], r"^SIM-[0-9A-F]{12}$")
        self.assertEqual(service.identity()["device_alias"], "")

    def test_read_and_write_paths_reject_lexical_escape_and_unapproved_root(self):
        with self.assertRaises(DiagnosticsError):
            local_path(self.folder.parent / "outside.json", root=self.folder)
        with self.assertRaises(DiagnosticsError):
            local_path("../../outside.json", root=self.folder)
        with self.assertRaises(DiagnosticsError):
            DiagnosticsService(root=PROJECT_DIR.parent, host_key_provider=lambda: "fake", attach_logging=False)
        with self.assertRaises(DiagnosticsError):
            DiagnosticsService(root=PROJECT_DIR / "data", host_key_provider=lambda: "fake", attach_logging=False)

    def test_symlink_escape_and_internal_credential_alias_are_rejected(self):
        target = self.folder / "target"
        target.mkdir()
        link = self.folder / "link"
        try:
            link.symlink_to(target, target_is_directory=True)
        except OSError:
            self.skipTest("Windows does not permit symlink creation for this account")
        with self.assertRaises(DiagnosticsError):
            local_path(link / "credentials.dpapi", root=self.folder)

    def test_resolved_junction_escape_is_rejected_without_symlink_privileges(self):
        real_resolve = Path.resolve
        alias = self.folder / "fake-junction" / "diagnostics.log"
        outside_root = self.folder.parent / "outside-log.txt"

        def fake_resolve(path, *args, **kwargs):
            if path == alias:
                return outside_root
            return real_resolve(path, *args, **kwargs)

        with patch.object(Path, "resolve", autospec=True, side_effect=fake_resolve):
            with self.assertRaises(DiagnosticsError):
                local_path(alias, root=self.folder)

    def test_ring_is_bounded_and_recent_logs_never_reads_disk(self):
        service = self.service()
        for index in range(520):
            service.record_event("sample", index=index)
        with patch.object(Path, "open", side_effect=AssertionError("recent_logs read a file")):
            text = service.recent_logs(10000)
        self.assertEqual(len(text.splitlines()), diagnostics.RING_SIZE)
        self.assertIn('"index": 519', text)
        self.assertNotIn('"index": 0}', text)
        self.assertEqual(service.recent_logs(0), "")
        self.assertEqual(service.recent_logs(-1), "")
        self.assertEqual(len(service.recent_logs(2).splitlines()), 2)

    def test_persistent_log_has_beijing_timestamp_module_thread_device_and_session(self):
        service = self.service()
        record = logging.LogRecord("fake.adapter", logging.WARNING, "fake.py", 10, "连接等待", (), None)
        record.threadName = "fake-telemetry-thread"
        diagnostics._CaptureHandler(service).emit(record)
        self.assertTrue(service.close())
        text = Path(service.identity()["log_path"]).read_text(encoding="utf-8")
        self.assertIn("WARNING fake.adapter [fake-telemetry-thread]", text)
        self.assertIn("device=" + service.identity()["device_id"], text)
        self.assertIn("session=" + service.identity()["session_id"], text)
        stamp = text.splitlines()[-1].split(" ")[0]
        self.assertEqual(datetime.fromisoformat(stamp).utcoffset().total_seconds(), 8 * 3600)

    def test_logging_redacts_message_traceback_stack_and_user_paths_before_queue(self):
        service = self.service()
        service.register_secret("exact-private-value")
        secret_text = (r'C:\Users\Alice\fake.py Bearer bearer-private token=token-private '
                       'password="password-private value" secret=secret-private '
                       'api_key=apikey-private {"access_token": "json-private"} '
                       'username=remote-private eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.signature '
                       'exact-private-value')
        try:
            raise RuntimeError(secret_text)
        except RuntimeError:
            import sys
            record = logging.LogRecord("fake.adapter", logging.ERROR, "fake.py", 1, secret_text, (), sys.exc_info())
        record.stack_info = "stack password=stack-private"
        diagnostics._CaptureHandler(service).emit(record)
        ring = service.recent_logs()
        self.assertNotIn("Alice", ring)
        self.assertIn(r"C:\Users\<user>\fake.py", ring)
        for secret in ("bearer-private", "token-private", "password-private", "secret-private", "apikey-private",
                       "json-private", "remote-private", "eyJhbGci", "exact-private-value", "stack-private"):
            self.assertNotIn(secret, ring)
        service.close()
        disk = service.log_path.read_text(encoding="utf-8")
        self.assertNotIn("exact-private-value", disk)
        self.assertNotIn("stack-private", disk)

    def test_structured_secret_fields_are_redacted_even_with_nonstandard_value(self):
        service = self.service()
        service.record_event("fake", token={"nested": "private-structured"}, password="private-password",
                             nested={"apiKey": "private-api", "safe": True})
        text = service.recent_logs()
        self.assertNotIn("private-structured", text)
        self.assertNotIn("private-password", text)
        self.assertNotIn("private-api", text)
        self.assertIn('"safe": true', text)

    def test_prefixed_secret_keys_basic_auth_and_unquoted_password_spaces_are_redacted(self):
        service = self.service()
        cases = ("client_secret=client-private", "id_token=id-private", "api_token=api-private",
                 "accessToken=camel-access-private refreshToken=camel-refresh-private clientSecret=camel-secret-private",
                 "Authorization: Basic basic-private", "password=space-private remaining-private")
        for message in cases:
            service._record("ERROR", "fake", "fake", message)
        contents = self.contents(service.export_bundle({"error": 'password="json-private"'}, "\n".join(cases)))
        text = "\n".join(contents.values())
        for secret in ("client-private", "id-private", "api-private", "basic-private", "space-private",
                       "remaining-private", "json-private", "camel-access-private", "camel-refresh-private",
                       "camel-secret-private"):
            self.assertNotIn(secret, text)
        self.assertIn("[REDACTED]", json.loads(contents["diagnostics.json"])["snapshot"]["error"])

    def test_registered_keyword_secrets_cannot_disable_generic_redaction(self):
        service = self.service()
        for secret in ("Bearer", "token", "password"):
            service.register_secret(secret)
        service._record("ERROR", "fake", "fake", "Bearer bearer-private token=token-private password=password-private")
        text = service.recent_logs()
        for secret in ("bearer-private", "token-private", "password-private"):
            self.assertNotIn(secret, text)

    def test_escaped_and_unclosed_quoted_credentials_are_redacted(self):
        service = self.service()
        cases = (
            json.dumps({"password": 'prefix"escaped-private'}),
            repr({"password": "prefix'quoted-private\"suffix"}),
            'password="unclosed-private',
            "token='unclosed-token-private",
            json.dumps({"error": 'password="nested-private"'}),
            json.dumps(json.dumps({"password": "encoded-private"})),
        )
        for message in cases:
            service._record("ERROR", "fake", "fake", message)
        contents = self.contents(service.export_bundle({}, "\n".join(cases)))
        text = "\n".join(contents.values())
        for secret in ("escaped-private", "quoted-private", "unclosed-private", "unclosed-token-private",
                       "nested-private", "encoded-private"):
            self.assertNotIn(secret, text)

    def test_large_whitespace_secret_does_not_stall_log_producer(self):
        service = self.service()
        started = time.monotonic()
        service._record("ERROR", "fake", "fake", "password=private" + " " * 8000 + "suffix-private")
        self.assertLess(time.monotonic() - started, 0.5)
        self.assertNotIn("suffix-private", service.recent_logs())

    def test_user_path_anonymization_handles_spaces_and_json_escaped_slashes(self):
        service = self.service()
        for text in (r"C:\Users\Alice Smith\fake.py", json.dumps({"path": r"C:\Users\Alice Smith\fake.py"})):
            service._record("ERROR", "fake", "fake", text)
        contents = self.contents(service.export_bundle({"error": r"C:\Users\Alice Smith\fake.py"}))
        text = "\n".join(contents.values())
        self.assertNotIn("Alice", text)
        self.assertNotIn("Smith", text)
        self.assertIn("<user>", text)

    def test_late_secret_registration_redacts_ring_and_export_again(self):
        service = self.service()
        service.record_event("earlier", detail="private-registered-later")
        service._flush()
        service.register_secret("private-registered-later")
        self.assertNotIn("private-registered-later", service.recent_logs())
        contents = self.contents(service.export_bundle({"error": "private-registered-later"}, "private-registered-later"))
        self.assertNotIn("private-registered-later", "\n".join(contents.values()))

    def test_export_is_fixed_allowlist_only_no_credentials_database_csv_or_host_details(self):
        service = self.service()
        forbidden = self.folder / "data/credentials"
        forbidden.mkdir(parents=True, exist_ok=True)
        for path in (forbidden / "fake.dpapi", self.folder / "data/fake.db", self.folder / "data/fake.csv"):
            path.write_text("forbidden-file-private", encoding="utf-8")
        service.record_event("before-export", phase="waiting_game")
        path = service.export_bundle({"game_id": "ac", "connected": False, "track_name": "Fake Track",
                                      "account_name": "remote-account-private", "token": "private-token",
                                      "database": str(self.folder / "data/fake.db"),
                                      "error": r"C:\Users\Alice\run.py password=private-password",
                                      "last_report": {"secret": "nested-private"}},
                                     "首次连接等待 token=issue-private")
        self.assertTrue(path.is_relative_to(self.folder))
        contents = self.contents(path)
        self.assertEqual(set(contents), {"diagnostics.json", "issue.txt", "logs/diagnostics.log", "logs/recent.log"})
        text = "\n".join(contents.values())
        for value in ("forbidden-file-private", "fake-host-a", "host_fingerprint", "remote-account-private",
                      "private-token", "private-password", "nested-private", "issue-private", "Alice"):
            self.assertNotIn(value, text)
        payload = json.loads(contents["diagnostics.json"])
        self.assertEqual(payload["snapshot"]["game_id"], "ac")
        self.assertEqual(payload["snapshot"]["track_name"], "Fake Track")
        self.assertNotIn("last_report", payload["snapshot"])
        self.assertNotIn("log_path", payload["device"])
        self.assertIn("before-export", contents["logs/diagnostics.log"])
        self.assertEqual(payload["device"]["app_version"], APP_VERSION)

    def test_export_reads_only_fixed_logs_and_sanitizes_preexisting_log_content(self):
        service = self.service()
        service.close()
        service.log_path.write_text('token=old-private C:\\Users\\Alice\\old.py\n', encoding="utf-8")
        contents = self.contents(service.export_bundle({}))
        self.assertNotIn("old-private", contents["logs/diagnostics.log"])
        self.assertNotIn("Alice", contents["logs/diagnostics.log"])

    def test_export_does_not_use_issue_note_for_path(self):
        service = self.service()
        path = service.export_bundle({}, "../../outside.zip\n用户现象")
        self.assertRegex(path.name, r"^diagnostics-SIM-[0-9A-F]{12}-\d{8}-\d{6}-[0-9a-f]{8}\.zip$")

    def test_queue_overflow_does_not_block_and_close_can_retry_until_drained(self):
        service = self.service()
        service._flush()
        entered = threading.Event()
        release = threading.Event()
        self.addCleanup(release.set)

        def slow_write(line):
            entered.set()
            release.wait(5)

        with patch.object(service, "_write_line", side_effect=slow_write):
            service.record_event("blocked-writer")
            self.assertTrue(entered.wait(1))
            started = time.monotonic()
            for index in range(diagnostics.QUEUE_SIZE + 50):
                service.record_event("burst", index=index)
            self.assertLess(time.monotonic() - started, 2)
            self.assertEqual(service._queue.qsize(), diagnostics.QUEUE_SIZE)
            self.assertGreaterEqual(service.identity()["dropped_log_count"], 50)
            self.assertFalse(service.close(timeout=0.01))
            release.set()
            self.assertTrue(service.close(timeout=3))
        self.assertEqual(service._queue.unfinished_tasks, 0)
        self.assertTrue(service.close(timeout=0))

    def test_disk_failure_never_propagates_to_event_producer_or_hangs_close(self):
        service = self.service()
        service._flush()
        before = service.identity()["disk_error_count"]
        with patch.object(service, "_path", side_effect=DiagnosticsError("fake unavailable disk")):
            service.record_event("disk-failure-event")
            self.assertTrue(service.close())
        self.assertGreater(service.identity()["disk_error_count"], before)
        self.assertIn("disk-failure-event", service.recent_logs())

    def test_slow_alias_save_does_not_block_log_producer_or_bounded_close(self):
        service = self.service()
        entered = threading.Event()
        release = threading.Event()
        producer_finished = threading.Event()
        closer_finished = threading.Event()
        self.addCleanup(release.set)

        def save(**kwargs):
            entered.set()
            release.wait(3)

        def producer():
            service.record_event("while-alias-saves")
            producer_finished.set()

        def closer():
            service.close(timeout=0.01)
            closer_finished.set()

        with patch.object(service, "_save_identity", side_effect=save):
            alias_thread = threading.Thread(target=service.set_alias, args=("fake-alias",))
            alias_thread.start()
            self.assertTrue(entered.wait(1))
            producer_thread = threading.Thread(target=producer)
            producer_thread.start()
            self.assertTrue(producer_finished.wait(0.5))
            closer_thread = threading.Thread(target=closer)
            closer_thread.start()
            self.assertTrue(closer_finished.wait(0.5))
            release.set()
            alias_thread.join(1)
            producer_thread.join(1)
            closer_thread.join(1)
        self.assertTrue(service.close())

    def test_failed_alias_save_does_not_change_memory_identity(self):
        service = self.service()
        service.set_alias("previous")
        with patch.object(service, "_save_identity", side_effect=DiagnosticsError("fake unavailable disk")):
            with self.assertRaises(DiagnosticsError):
                service.set_alias("unsaved")
        self.assertEqual(service.identity()["device_alias"], "previous")

    def test_rotation_is_bounded_and_export_includes_backups(self):
        with patch.object(diagnostics, "MAX_LOG_BYTES", 1500):
            service = self.service()
            for index in range(60):
                service.record_event("rotation", index=index, detail="x" * 250)
            service._flush()
            contents = self.contents(service.export_bundle({}))
            service.close()
        self.assertIn("logs/diagnostics.log.1", contents)
        self.assertIn("logs/diagnostics.log.4", contents)
        self.assertFalse(Path(str(service.log_path) + ".5").exists())
        self.assertLessEqual(len(list(service.log_path.parent.glob("diagnostics.log*"))), 5)
        self.assertIn('"index": 59', contents["logs/diagnostics.log"])

    def test_root_logging_preserves_existing_handlers_and_restores_level(self):
        root = logging.getLogger()
        previous_level = root.level
        original_handlers = list(root.handlers)
        self.addCleanup(root.setLevel, previous_level)
        root.setLevel(logging.WARNING)
        service = self.service(attach_logging=True)
        self.assertEqual(root.level, logging.INFO)
        self.assertEqual(root.handlers[:-1], original_handlers)
        logging.getLogger("diagnostics.fake.logger").info("captured-fake-info")
        self.assertIn("captured-fake-info", service.recent_logs())
        service.close()
        self.assertEqual(root.level, logging.WARNING)
        self.assertEqual(root.handlers, original_handlers)

    def test_multiple_services_restore_root_only_after_last_close(self):
        root = logging.getLogger()
        previous_level = root.level
        self.addCleanup(root.setLevel, previous_level)
        root.setLevel(logging.ERROR)
        first = self.service(self.folder / "one", attach_logging=True)
        second = self.service(self.folder / "two", attach_logging=True)
        first.close()
        self.assertEqual(root.level, logging.INFO)
        second.close()
        self.assertEqual(root.level, logging.ERROR)

    def test_closed_service_does_not_accept_new_events_but_can_export_finished_logs(self):
        service = self.service()
        service.record_event("accepted-before-close")
        self.assertTrue(service.close())
        before = service.recent_logs()
        service.record_event("rejected-after-close")
        self.assertEqual(service.recent_logs(), before)
        self.assertIn("accepted-before-close", self.contents(service.export_bundle({}))["logs/diagnostics.log"])
        with self.assertRaises(DiagnosticsError):
            service.set_alias("after-close")


if __name__ == "__main__":
    unittest.main()
