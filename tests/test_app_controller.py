# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
"""Desktop coordination tests with fake workers, adapters and process metadata."""
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from app_controller import SessionController
from customer_profiles import CustomerProfileStore
from game_profiles import PROJECT_DIR


class ControllerTests(unittest.TestCase):
    def setUp(self):
        directory = PROJECT_DIR / "work" / "controller-tests"
        directory.mkdir(parents=True, exist_ok=True)
        self.temporary = tempfile.TemporaryDirectory(dir=directory)
        self.addCleanup(self.temporary.cleanup)
        self.folder = Path(self.temporary.name)
        self.started = threading.Event()
        self.calls = []
        self.factories = {"iracing": Mock(name="iRacing-factory"), "ac": Mock(name="AC-factory")}
        self.processes = {"iracing": False, "ac": False}
        self.probe = Mock(side_effect=lambda game: self.processes[game])
        self.database = Mock(side_effect=lambda game: self.folder / game / "fake.db")

    def controller(self, runner=None):
        def default_runner(*args, **kwargs):
            self.calls.append((args, kwargs))
            kwargs["event_sink"]({"kind": "status", "game_id": kwargs["game_id"],
                                   "status": "已连接", "connected": True})
            self.started.set()
            kwargs["stop_event"].wait(3)
            return 0

        controller = SessionController(runner=runner or default_runner,
                                       reader_factories=self.factories,
                                       process_probe=self.probe,
                                       database_factory=self.database,
                                       customer_store=CustomerProfileStore(self.folder / "customers.json"))
        controller.select_game("iracing")
        self.database.reset_mock()
        self.addCleanup(controller.close)
        return controller

    def start(self, controller):
        controller.start()
        self.assertTrue(self.started.wait(1), "fake runner did not enter")

    def test_single_worker_and_adapter_factory_is_not_constructed_by_controller(self):
        controller = self.controller()
        self.start(controller)
        with self.assertRaisesRegex(ValueError, "已经运行"):
            controller.start()
        self.assertEqual(len(self.calls), 1)
        args, kwargs = self.calls[0]
        self.assertEqual(args[1:3], (30, 5))
        self.assertEqual(kwargs["game_id"], "iracing")
        self.assertIs(kwargs["reader_factory"], self.factories["iracing"])
        for factory in self.factories.values():
            factory.assert_not_called()
        self.assertEqual(controller.snapshot()["status"], "已连接")
        self.assertTrue(controller.close(1))
        self.assertFalse(controller.snapshot()["running"])
        self.assertEqual(controller.snapshot()["status"], "已停止")

    def test_live_old_game_prevents_switch_even_after_stopping_coach(self):
        controller = self.controller()
        self.start(controller)
        controller.stop()
        self.assertTrue(controller.close(1))
        self.processes["iracing"] = True
        with self.assertRaisesRegex(ValueError, "先退出 iRacing"):
            controller.select_game("ac")
        self.assertEqual(controller.selected_game, "iracing")
        self.processes["iracing"] = False
        controller.select_game("ac")
        self.assertEqual(controller.snapshot()["game_id"], "ac")

    def test_other_game_running_prevents_start_without_database_work(self):
        controller = self.controller()
        self.processes["ac"] = True
        with self.assertRaisesRegex(ValueError, "先退出 Assetto Corsa"):
            controller.start()
        self.assertFalse(controller.is_running)
        self.database.assert_not_called()

    def test_switch_waits_for_old_worker_to_finish_without_holding_snapshot_lock(self):
        release = threading.Event()
        stop_seen = threading.Event()
        finished = threading.Event()

        def runner(*args, **kwargs):
            self.started.set()
            kwargs["stop_event"].wait(2)
            stop_seen.set()
            if not release.wait(2):
                raise TimeoutError("test did not release fake drain")
            return 0

        controller = self.controller(runner)
        self.addCleanup(release.set)
        self.start(controller)
        errors = []

        def switch():
            try:
                controller.select_game("ac")
            except Exception as exc:
                errors.append(exc)
            finally:
                finished.set()

        thread = threading.Thread(target=switch, daemon=True)
        thread.start()
        self.assertTrue(stop_seen.wait(1))
        self.assertFalse(finished.is_set())
        self.assertEqual(controller.snapshot()["game_id"], "iracing")
        release.set()
        self.assertTrue(finished.wait(1))
        thread.join(1)
        self.assertEqual(errors, [])
        self.assertEqual(controller.selected_game, "ac")

    def test_close_timeout_does_not_claim_worker_finished_or_allow_second_start(self):
        release = threading.Event()

        def runner(*args, **kwargs):
            self.started.set()
            release.wait(2)
            return 0

        controller = self.controller(runner)
        self.addCleanup(release.set)
        self.start(controller)
        self.assertFalse(controller.close(.001))
        self.assertTrue(controller.is_running)
        with self.assertRaises(ValueError):
            controller.start()
        release.set()
        self.assertTrue(controller.close(1))

    def test_settings_callback_keeps_applied_style_allows_mute_and_returns_copy(self):
        controller = self.controller()
        controller.set_voice_style("engineer")
        self.start(controller)
        settings = self.calls[0][1]["voice_settings"]
        controller.set_voice_enabled(False)
        controller.set_surface_mode("wet")
        with self.assertRaisesRegex(ValueError, "停止"):
            controller.set_voice_style("friendly")
        self.assertEqual(settings(), {"enabled": False, "style": "engineer", "voice_id": None, "ac_dry_confirmed": False,
                                      "gain_db": 18, "customer_name": "原有用户", "address": "哥哥", "surface_mode": "wet"})
        copy = settings()
        copy["enabled"] = True
        self.assertFalse(settings()["enabled"])
        with self.assertRaises(ValueError):
            controller.set_voice_style("unknown")

    def test_game_switch_preserves_voice_settings_resets_game_data_and_ac_confirmation(self):
        controller = self.controller()
        controller.set_voice_enabled(False)
        controller.set_voice_style("engineer")
        controller.set_ac_dry_confirmed(True)
        self.assertFalse(controller.snapshot()["ac_dry_confirmed"])
        controller.select_game("ac")
        controller.set_ac_dry_confirmed(True)
        self.assertTrue(controller.snapshot()["ac_dry_confirmed"])
        controller._event({"kind": "telemetry", "game_id": "ac", "lap": 8,
                           "personal_best": 90, "reference_time": 88, "last_report": "old"})
        controller.select_game("iracing")
        state = controller.snapshot()
        self.assertIsNone(state["lap"])
        self.assertIsNone(state["personal_best"])
        self.assertIsNone(state["reference_time"])
        self.assertIsNone(state["last_report"])
        self.assertFalse(state["voice_enabled"])
        self.assertEqual(state["voice_style"], "engineer")
        self.assertFalse(state["ac_dry_confirmed"])

    def test_stop_preserves_applied_manual_dry_surface(self):
        controller = self.controller()
        controller.select_game("ac")
        controller.set_ac_dry_confirmed(True)
        controller.stop()
        self.assertTrue(controller.snapshot()["ac_dry_confirmed"])
        self.assertEqual(controller.snapshot()["surface_mode"], "dry")

    def test_surface_preselection_survives_first_session_until_explicit_context_reset(self):
        controller = self.controller()
        controller.set_surface_mode("wet")
        self.start(controller)
        callbacks = self.calls[0][1]
        self.assertTrue(callbacks["manual_surface_only"])
        event, settings = callbacks["event_sink"], callbacks["voice_settings"]
        session = {"kind": "session", "game_id": "iracing", "connected": True,
                   "surface": "dry", "surface_source": "game"}
        event({**session, "surface_mode": "auto"})
        state = controller.snapshot()
        self.assertEqual((state["surface_mode"], state["surface"], state["surface_source"]), ("wet", "dry", "game"))
        event({"kind": "status", "game_id": "iracing", "connected": False})
        state = controller.snapshot()
        self.assertEqual((state["surface_mode"], state["surface"], state["surface_source"]), ("wet", "unknown", "unknown"))
        event({**session, "reset_surface_mode": True})
        self.assertEqual(settings()["surface_mode"], "auto")
        controller.set_surface_mode("dry")
        self.assertTrue(controller.close(1))
        self.assertEqual(controller.snapshot()["surface_mode"], "dry")

    def test_wrong_game_events_are_ignored_and_snapshot_cannot_mutate_state(self):
        controller = self.controller()
        controller._event({"game_id": "ac", "lap": 99, "connected": True})
        state = controller.snapshot()
        self.assertIsNone(state["lap"])
        self.assertFalse(state["connected"])
        state["voice_enabled"] = False
        self.assertTrue(controller.snapshot()["voice_enabled"])

    def test_selected_ac_factory_and_database_are_forwarded(self):
        controller = self.controller()
        controller.select_game("ac")
        self.start(controller)
        args, kwargs = self.calls[0]
        self.assertEqual(args[0], self.folder / "ac" / "fake.db")
        self.assertEqual(kwargs["game_id"], "ac")
        self.assertIs(kwargs["reader_factory"], self.factories["ac"])

    def test_worker_failure_sets_error_state_and_closes(self):
        def fail(*args, **kwargs):
            self.started.set()
            raise RuntimeError("fake adapter failure")

        controller = self.controller(fail)
        with self.assertLogs("app_controller", level="ERROR"):
            self.start(controller)
            self.assertTrue(controller.close(1))
        state = controller.snapshot()
        self.assertEqual(state["status"], "发生错误")
        self.assertEqual(state["error"], "fake adapter failure")
        self.assertFalse(state["connected"])

    def test_nonzero_runner_exit_is_failure(self):
        def fail(*args, **kwargs):
            self.started.set()
            return 1

        controller = self.controller(fail)
        with self.assertLogs("app_controller", level="ERROR"):
            self.start(controller)
            self.assertTrue(controller.close(1))
        self.assertIn("后台任务失败", controller.snapshot()["error"])

    def test_database_escape_fails_before_runner_is_called(self):
        runner = Mock(return_value=0)
        controller = self.controller(runner)
        self.database.side_effect = lambda game: PROJECT_DIR.parent / "outside.db"
        with self.assertLogs("app_controller", level="ERROR"):
            controller.start()
            self.assertTrue(controller.close(1))
        runner.assert_not_called()
        self.assertIn("本项目文件夹", controller.snapshot()["error"])

    def test_invalid_game_and_probe_error_never_start_worker(self):
        controller = self.controller()
        with self.assertRaises(ValueError):
            controller.select_game("acc")
        self.probe.side_effect = OSError("fake process probe failed")
        with self.assertRaises(OSError):
            controller.start()
        self.assertFalse(controller.is_running)
        self.database.assert_not_called()

    def test_independent_voice_test_disallowed_while_running_and_mocked_when_stopped(self):
        controller = self.controller()
        self.start(controller)
        with self.assertRaisesRegex(ValueError, "先停止"):
            controller.test_voice()
        self.assertTrue(controller.close(1))
        with patch("coach_engine.run_voice_test", return_value=0) as voice:
            self.assertEqual(controller.test_voice(), 0)
            self.assertEqual(voice.call_args.kwargs["style"], "friendly")
            self.assertTrue(voice.call_args.kwargs["test_phrases"][0].startswith("哥哥，"))


if __name__ == "__main__":
    unittest.main()
