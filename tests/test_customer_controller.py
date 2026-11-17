# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
"""Customer ownership checks with isolated JSON, databases and silent fake runners."""
import hashlib
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from app_controller import SessionController
from customer_profiles import CustomerProfileStore
from game_profiles import PROJECT_DIR
from storage import TelemetryStorage


class CustomerControllerTests(unittest.TestCase):
    def setUp(self):
        work = PROJECT_DIR / "work"
        work.mkdir(exist_ok=True)
        self.temporary = tempfile.TemporaryDirectory(dir=work)
        self.addCleanup(self.temporary.cleanup)
        self.folder = Path(self.temporary.name)
        self.path = self.folder / "customer_profiles.json"
        self.root_patch = patch("app_controller.PROJECT_DIR", self.folder)
        self.root_patch.start()
        self.addCleanup(self.root_patch.stop)

    def controller(self, **kwargs):
        controller = SessionController(customer_store=CustomerProfileStore(self.path),
                                       process_probe=lambda _: False, garage61=Mock(), **kwargs)
        controller.select_game("iracing")
        self.addCleanup(controller.close)
        return controller

    @staticmethod
    def save_sample(storage, duration=90):
        return storage.save_lap(session_id="synthetic-session", track_name="synthetic-track",
                                car_model="synthetic-car", lap_number=1, lap_time=duration,
                                track_temp=20, air_temp=20,
                                points=[{"distance_pct": distance, "speed": 100,
                                         "throttle": 1, "brake": 0, "steering": 0}
                                        for distance in (0, 1)])

    def test_selection_voice_preferences_and_address_resume_without_snapshot_disk_reads(self):
        controller = self.controller()
        legacy = controller.current_customer()
        created = controller.create_customer("阿杰", "姐姐")
        controller.set_voice_enabled(False)
        controller.set_voice_style("engineer")
        controller.set_voice_id("synthetic-voice")
        resumed = self.controller()
        state = resumed.snapshot()
        self.assertEqual((state["customer_id"], state["customer_nickname"], state["customer_address"]),
                         (created["id"], "阿杰", "姐姐"))
        self.assertEqual((state["voice_enabled"], state["voice_style"], state["voice_id"]),
                         (False, "engineer", "synthetic-voice"))
        self.assertEqual(resumed._voice_settings()["address"], "姐姐")
        self.assertNotIn("nickname", resumed._voice_settings())
        with patch.object(resumed._customer_store, "current_customer", side_effect=AssertionError("cached")), \
                patch.object(Path, "read_text", side_effect=AssertionError("no disk reads")):
            resumed.snapshot()
            resumed._voice_settings()
        resumed.select_customer(legacy["id"])
        self.assertTrue(resumed.snapshot()["voice_enabled"])
        self.assertEqual(resumed.snapshot()["voice_style"], "friendly")

    def test_customer_changes_are_rejected_during_collection_and_injected_database_is_preserved(self):
        entered = threading.Event()
        captured = []

        def runner(database, *args, **kwargs):
            captured.append(database)
            entered.set()
            kwargs["stop_event"].wait(3)
            return 0

        factory = Mock(return_value=self.folder / "injected.db")
        controller = self.controller(runner=runner, reader_factories={"iracing": Mock()},
                                     database_factory=factory)
        first = controller.current_customer()
        second = controller.create_customer("乙", "车手")
        factory.reset_mock()
        controller.start()
        self.assertTrue(entered.wait(1))
        for operation in (lambda: controller.create_customer("丙", ""),
                          lambda: controller.update_customer("乙修改", "哥哥"),
                          lambda: controller.select_customer(first["id"])):
            with self.assertRaisesRegex(ValueError, "先停止采集"):
                operation()
        self.assertEqual(controller.current_customer()["id"], second["id"])
        self.assertEqual(captured, [self.folder / "injected.db"])
        factory.assert_called_once_with("iracing")
        self.assertTrue(controller.close(1))
        self.assertEqual(controller.select_customer(first["id"])["id"], first["id"])

    def test_personal_laps_and_external_reference_databases_are_isolated_by_customer_and_game(self):
        legacy_path = self.folder / "legacy" / "telemetry.db"
        legacy_storage = TelemetryStorage(legacy_path)
        self.save_sample(legacy_storage, 95)
        before = hashlib.sha256(legacy_path.read_bytes()).hexdigest()
        controller = self.controller()
        legacy = controller.current_customer()
        with patch("app_controller.prepare_game_database", return_value=legacy_path) as migrate:
            self.assertEqual(controller.get_laps()[0]["lap_time"], 95)
            migrate.assert_called_once_with("iracing")
            migrate.reset_mock()
            first = controller.create_customer("甲", "哥哥")
            first_path = self.folder / "data" / "customers" / first["id"] / "iracing" / "telemetry.db"
            self.assertEqual(controller._storage().db_path, first_path)
            self.assertEqual(controller.get_laps(), [])
            self.assertEqual(controller.list_references(), [])
            self.save_sample(controller._storage(), 90)
            controller.select_game("ac")
            ac_path = controller._storage().db_path
            self.assertEqual(ac_path, first_path.parent.parent / "ac" / "telemetry.db")
            self.assertEqual(controller.get_laps(), [])
            controller.select_game("iracing")
            self.assertEqual(controller.get_laps()[0]["lap_time"], 90)
            second = controller.create_customer("乙", "姐姐")
            self.assertNotEqual(second["id"], first["id"])
            self.assertNotEqual(controller._storage().db_path, first_path)
            self.assertEqual(controller.get_laps(), [])
            self.assertEqual(controller.list_references(), [])
            migrate.assert_not_called()
            controller.select_customer(legacy["id"])
            self.assertEqual(controller.get_laps()[0]["lap_time"], 95)
        self.assertEqual(hashlib.sha256(legacy_path.read_bytes()).hexdigest(), before)

    def test_switch_keeps_game_and_local_voices_but_clears_customer_session_state(self):
        controller = self.controller()
        first = controller.current_customer()
        controller.select_game("ac")
        controller._voices = [{"id": "synthetic", "name": "Synthetic", "default": True}]
        controller._event({"game_id": "ac", "lap": 8, "personal_best": 90,
                           "reference_time": 88, "last_report": "old-report", "track_name": "old-track"})
        controller.set_ac_dry_confirmed(True)
        controller.create_customer("新客户", "")
        state = controller.snapshot()
        self.assertEqual(state["game_id"], "ac")
        self.assertEqual(state["voice_name"], "Synthetic")
        for key in ("lap", "personal_best", "reference_time", "last_report", "track_name"):
            self.assertIsNone(state[key])
        self.assertFalse(state["ac_dry_confirmed"])
        controller.update_customer("新昵称", "车手")
        self.assertEqual(controller._voice_settings()["address"], "车手")
        controller.select_customer(first["id"])
        self.assertEqual(controller.snapshot()["customer_nickname"], "原有用户")

    def test_voice_preview_uses_spoken_address_and_can_omit_it(self):
        controller = self.controller()
        controller.create_customer("昵称不朗读", "阿杰")
        with patch("coach_engine.run_voice_test", return_value=0) as preview:
            controller.test_voice()
            phrase = preview.call_args.kwargs["test_phrases"][0]
            self.assertTrue(phrase.startswith("阿杰，"))
            self.assertNotIn("昵称不朗读", phrase)
            controller.update_customer("昵称不朗读", "")
            controller.test_voice()
            self.assertTrue(preview.call_args.kwargs["test_phrases"][0].startswith("我会"))
            controller.set_voice_style("engineer")
            controller.update_customer("昵称不朗读", "阿杰")
            phrases = ("阿杰，工程师测试一。", "工程师测试二。", "工程师测试三。")
            with patch("voice_packs.preview_phrases", return_value=phrases) as render:
                controller.test_voice()
                render.assert_called_once_with("engineer", address="阿杰", language="zh")
            self.assertEqual(preview.call_args.kwargs, {"style": "engineer", "gain_db": 18, "test_phrases": phrases})


if __name__ == "__main__":
    unittest.main()
