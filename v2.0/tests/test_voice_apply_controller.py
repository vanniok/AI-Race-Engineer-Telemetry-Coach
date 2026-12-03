# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
"""Voice drafts and application with isolated profiles and silent fake workers."""
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from app_controller import SessionController
from customer_profiles import CustomerProfileStore
from game_profiles import PROJECT_DIR
from voice_packs import preview_phrases


class VoiceApplyControllerTests(unittest.TestCase):
    def setUp(self):
        work = PROJECT_DIR / "work" / "voice-apply-tests"
        work.mkdir(parents=True, exist_ok=True)
        self.temporary = tempfile.TemporaryDirectory(dir=work)
        self.addCleanup(self.temporary.cleanup)
        self.folder = Path(self.temporary.name)
        self.profile_path = self.folder / "customers.json"
        self.runner_entered = threading.Event()

    def controller(self, **kwargs):
        def runner(*args, **options):
            self.runner_entered.set()
            options["stop_event"].wait(3)
            return 0

        options = {"customer_store": CustomerProfileStore(self.profile_path),
                   
                   "runner": runner, "reader_factories": {"iracing": Mock(), "ac": Mock()},
                   "database_factory": lambda game: self.folder / game / "fake.db"}
        options.update(kwargs)
        controller = SessionController(**options)
        controller._voices = [{"id": "synthetic-zh", "name": "Chinese", "language": "804", "default": True},
                              {"id": "synthetic-en", "name": "English", "language": "409", "default": False}]
        self.addCleanup(controller.close)
        return controller

    def persisted_baseline(self, controller):
        controller.apply_voice("friendly", "synthetic-zh")
        return controller.snapshot(), controller.current_customer(), self.profile_path.read_bytes()

    def assert_preferences(self, controller, style, voice_id):
        state = controller.snapshot()
        self.assertEqual((state["voice_style"], state["voice_id"]), (style, voice_id))
        customer = controller.current_customer()
        self.assertEqual((customer["voice_style"], customer["voice_id"]), (style, voice_id))

    def test_apply_saves_both_fields_in_one_commit_and_resumes_for_current_customer(self):
        controller = self.controller()
        original = controller.current_customer()
        selected = controller.create_customer("测试昵称", "阿杰")
        with patch.object(controller._customer_store, "update_voice",
                          wraps=controller._customer_store.update_voice) as update, \
                patch.object(controller._customer_store, "_write", wraps=controller._customer_store._write) as write:
            self.assertIsNone(controller.apply_voice("engineer", "synthetic-en"))
            update.assert_called_once_with(style="engineer", voice_id="synthetic-en", gain_db=18)
            self.assertEqual(write.call_count, 1)
        self.assert_preferences(controller, "engineer", "synthetic-en")
        resumed = self.controller()
        self.assertEqual(resumed.current_customer()["id"], selected["id"])
        self.assert_preferences(resumed, "engineer", "synthetic-en")
        resumed.select_customer(original["id"])
        self.assert_preferences(resumed, "friendly", None)

    def test_invalid_pair_is_rejected_before_store_and_keeps_both_active_fields(self):
        controller = self.controller()
        _, customer, contents = self.persisted_baseline(controller)
        invalid = [("unknown", "synthetic-en"), ("engineer", "removed-voice"),
                   ("engineer", 7), ("engineer", "   "), ("engineer", "bad\x00id"),
                   ("engineer", "x" * 2049)]
        with patch.object(controller._customer_store, "update_voice") as update:
            for style, voice_id in invalid:
                with self.subTest(style=style, voice_id=repr(voice_id)[:60]), self.assertRaises(ValueError):
                    controller.apply_voice(style, voice_id)
                self.assertEqual(controller.current_customer(), customer)
                self.assert_preferences(controller, "friendly", "synthetic-zh")
            update.assert_not_called()
        self.assertEqual(self.profile_path.read_bytes(), contents)

    def test_disk_failure_keeps_active_profile_and_file_unchanged(self):
        controller = self.controller()
        _, customer, contents = self.persisted_baseline(controller)
        with patch("customer_profiles.os.replace", side_effect=OSError("synthetic write failure")):
            with self.assertRaisesRegex(OSError, "synthetic write failure"):
                controller.apply_voice("engineer", "synthetic-en")
        self.assertEqual(controller.current_customer(), customer)
        self.assert_preferences(controller, "friendly", "synthetic-zh")
        self.assertEqual(controller._customer_store.current_customer(), customer)
        self.assertEqual(self.profile_path.read_bytes(), contents)
        self.assertEqual(list(self.folder.glob(".*.tmp")), [])

    def test_empty_or_none_voice_applies_automatic_without_changing_mute(self):
        controller = self.controller()
        controller.set_voice_enabled(False)
        for automatic in ("", None):
            with self.subTest(automatic=automatic):
                controller.apply_voice("engineer", automatic)
                self.assert_preferences(controller, "engineer", None)
                self.assertFalse(controller.snapshot()["voice_enabled"])
                self.assertFalse(controller.current_customer()["voice_enabled"])

    def test_explicit_draft_preview_uses_draft_language_and_address_without_saving(self):
        controller = self.controller()
        controller.create_customer("昵称不朗读", "阿杰")
        _, customer, contents = self.persisted_baseline(controller)
        with patch.object(controller._customer_store, "update_voice") as update, \
                patch("coach_engine.run_voice_test", return_value=0) as play, \
                patch("voice_packs.preview_phrases", wraps=preview_phrases) as render:
            self.assertEqual(controller.test_voice(style="engineer", voice_id="synthetic-en"), 0)
            render.assert_called_once_with("engineer", address="阿杰", language="en")
            self.assertEqual(play.call_args.kwargs,
                             {"style": "engineer", "gain_db": 18, "voice_id": "synthetic-en",
                              "test_phrases": preview_phrases("engineer", address="阿杰", language="en")})
            update.assert_not_called()
        self.assertEqual(controller.current_customer(), customer)
        self.assert_preferences(controller, "friendly", "synthetic-zh")
        self.assertEqual(self.profile_path.read_bytes(), contents)

    def test_no_argument_preview_keeps_active_and_explicit_none_selects_automatic(self):
        controller = self.controller()
        self.persisted_baseline(controller)
        with patch("coach_engine.run_voice_test", return_value=0) as play:
            controller.test_voice()
            self.assertEqual(play.call_args.kwargs["style"], "friendly")
            self.assertEqual(play.call_args.kwargs["voice_id"], "synthetic-zh")
            controller.test_voice(style="engineer", voice_id=None)
            self.assertEqual(play.call_args.kwargs,
                             {"style": "engineer", "gain_db": 18, "test_phrases": preview_phrases("engineer", address="哥哥")})
            controller.test_voice(voice_id="synthetic-en")
            self.assertEqual(play.call_args.kwargs["style"], "friendly")
        self.assert_preferences(controller, "friendly", "synthetic-zh")

    def test_missing_saved_voice_preview_preserves_backend_fallback_but_cannot_apply_missing_draft(self):
        controller = self.controller()
        _, customer, contents = self.persisted_baseline(controller)
        controller._voices = [record for record in controller._voices if record["id"] != "synthetic-zh"]
        with patch.object(controller._customer_store, "update_voice") as update, \
                patch("coach_engine.run_voice_test", return_value=0) as play:
            # A saved ID from another computer still reaches the speech
            # backend, which owns its existing automatic Chinese fallback.
            self.assertEqual(controller.test_voice(), 0)
            self.assertEqual(play.call_args.kwargs,
                             {"style": "friendly", "gain_db": 18, "voice_id": "synthetic-zh",
                              "test_phrases": preview_phrases("friendly", address="哥哥")})
            self.assertEqual(controller.test_voice("engineer", "synthetic-zh"), 0)
            self.assertEqual(play.call_args.kwargs["voice_id"], "synthetic-zh")
            self.assertEqual(play.call_args.kwargs["style"], "engineer")
            self.assertEqual(play.call_count, 2)
            with self.assertRaisesRegex(ValueError, "已不可用"):
                controller.test_voice("engineer", "another-missing-draft")
            with self.assertRaisesRegex(ValueError, "已不可用"):
                controller.apply_voice("engineer", "synthetic-zh")
            self.assertEqual(play.call_count, 2)
            update.assert_not_called()
        self.assertEqual(controller.current_customer(), customer)
        self.assert_preferences(controller, "friendly", "synthetic-zh")
        self.assertEqual(self.profile_path.read_bytes(), contents)

    def test_preview_failure_or_exception_never_applies_draft(self):
        controller = self.controller()
        _, customer, contents = self.persisted_baseline(controller)
        with patch.object(controller._customer_store, "update_voice") as update:
            with patch("coach_engine.run_voice_test", return_value=1):
                self.assertEqual(controller.test_voice("engineer", "synthetic-en"), 1)
            with patch("coach_engine.run_voice_test", side_effect=RuntimeError("synthetic preview failure")):
                with self.assertRaisesRegex(RuntimeError, "synthetic preview failure"):
                    controller.test_voice("engineer", "synthetic-en")
            update.assert_not_called()
        self.assertEqual(controller.current_customer(), customer)
        self.assertEqual(self.profile_path.read_bytes(), contents)
        self.assert_preferences(controller, "friendly", "synthetic-zh")
        # Exceptions must release the action lock for later application.
        controller.apply_voice("engineer", "synthetic-en")
        self.assert_preferences(controller, "engineer", "synthetic-en")

    def test_invalid_preview_values_fail_before_speech(self):
        controller = self.controller()
        before = self.profile_path.read_bytes()
        with patch("coach_engine.run_voice_test") as play:
            for style, voice_id in (("unknown", "synthetic-zh"), ("friendly", "removed"),
                                    ("friendly", {}), ("friendly", "bad\nid")):
                with self.subTest(style=style, voice_id=voice_id), self.assertRaises(ValueError):
                    controller.test_voice(style=style, voice_id=voice_id)
            play.assert_not_called()
        self.assertTrue(self.profile_path.exists())
        self.assert_preferences(controller, "friendly", None)

    def test_running_and_stopping_reject_voice_edits_and_preview_but_allow_mute(self):
        release = threading.Event()
        self.addCleanup(release.set)

        def runner(*args, **kwargs):
            self.runner_entered.set()
            release.wait(3)
            return 0

        controller = self.controller(runner=runner)
        self.persisted_baseline(controller)
        controller.start()
        self.assertTrue(self.runner_entered.wait(1))
        with patch.object(controller._customer_store, "update_voice",
                          wraps=controller._customer_store.update_voice) as update, \
                patch("coach_engine.run_voice_test") as play:
            for stopping in (False, True):
                if stopping:
                    controller.stop()
                for operation in (lambda: controller.apply_voice("engineer", "synthetic-en"),
                                  lambda: controller.set_voice_style("engineer"),
                                  lambda: controller.set_voice_id("synthetic-en"),
                                  lambda: controller.test_voice("engineer", "synthetic-en")):
                    with self.subTest(stopping=stopping), self.assertRaisesRegex(ValueError, "先停止教练"):
                        operation()
            update.assert_not_called()
            play.assert_not_called()
            controller.set_voice_enabled(False)
            update.assert_called_once_with(enabled=False)
        self.assert_preferences(controller, "friendly", "synthetic-zh")
        self.assertFalse(controller._voice_settings()["enabled"])
        release.set()
        self.assertTrue(controller.close(1))
        controller.apply_voice("engineer", "synthetic-en")
        self.assert_preferences(controller, "engineer", "synthetic-en")

    def test_preview_excludes_start_and_keeps_snapshots_and_mute_responsive(self):
        controller = self.controller()
        self.persisted_baseline(controller)
        preview_entered = threading.Event()
        release_preview = threading.Event()
        start_attempted = threading.Event()
        start_finished = threading.Event()
        snapshot_finished = threading.Event()
        errors = []
        self.addCleanup(release_preview.set)

        def play(**options):
            self.assertEqual(options["style"], "engineer")
            self.assertEqual(options["voice_id"], "synthetic-en")
            preview_entered.set()
            if not release_preview.wait(3):
                raise TimeoutError("synthetic preview was not released")
            return 0

        def preview():
            try:
                controller.test_voice("engineer", "synthetic-en")
            except Exception as exc:
                errors.append(exc)

        def start():
            start_attempted.set()
            try:
                controller.start()
            except Exception as exc:
                errors.append(exc)
            finally:
                start_finished.set()

        def snapshot_and_mute():
            controller.snapshot()
            controller.set_voice_enabled(False)
            snapshot_finished.set()

        with patch("coach_engine.run_voice_test", side_effect=play):
            preview_thread = threading.Thread(target=preview, daemon=True)
            preview_thread.start()
            self.assertTrue(preview_entered.wait(1))
            start_thread = threading.Thread(target=start, daemon=True)
            start_thread.start()
            self.assertTrue(start_attempted.wait(1))
            reader = threading.Thread(target=snapshot_and_mute, daemon=True)
            reader.start()
            self.assertTrue(snapshot_finished.wait(1), "preview held the state lock")
            self.assertFalse(start_finished.wait(0.05))
            self.assertFalse(self.runner_entered.is_set())
            self.assert_preferences(controller, "friendly", "synthetic-zh")
            release_preview.set()
            preview_thread.join(1)
            start_thread.join(1)
            reader.join(1)
            self.assertTrue(start_finished.is_set())
            self.assertTrue(self.runner_entered.wait(1))
        self.assertEqual(errors, [])
        self.assertFalse(controller._voice_settings()["enabled"])
        self.assertEqual(controller._voice_settings()["style"], "friendly")
        self.assertTrue(controller.close(1))

    def test_start_in_progress_excludes_preview_until_running_guard_rejects_it(self):
        start_entered = threading.Event()
        release_start = threading.Event()
        preview_attempted = threading.Event()
        preview_finished = threading.Event()
        errors = []
        self.addCleanup(release_start.set)

        def observe_start(name, **fields):
            if name != "coach_start_requested":
                return
            start_entered.set()
            if not release_start.wait(3):
                raise TimeoutError("synthetic start was not released")
            return False

        controller = self.controller()
        self.patch_event = patch.object(controller, "_diagnostic_event", side_effect=observe_start)
        self.patch_event.start()
        self.addCleanup(self.patch_event.stop)

        def preview():
            preview_attempted.set()
            try:
                controller.test_voice("engineer", "synthetic-en")
            except Exception as exc:
                errors.append(exc)
            finally:
                preview_finished.set()

        with patch("coach_engine.run_voice_test") as play:
            start_thread = threading.Thread(target=controller.start, daemon=True)
            start_thread.start()
            self.assertTrue(start_entered.wait(1))
            preview_thread = threading.Thread(target=preview, daemon=True)
            preview_thread.start()
            self.assertTrue(preview_attempted.wait(1))
            self.assertFalse(preview_finished.wait(0.05))
            release_start.set()
            start_thread.join(1)
            preview_thread.join(1)
            self.assertTrue(preview_finished.is_set())
            play.assert_not_called()
        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0], ValueError)
        self.assertIn("先停止教练", str(errors[0]))
        self.assertTrue(controller.close(1))


if __name__ == "__main__":
    unittest.main()
