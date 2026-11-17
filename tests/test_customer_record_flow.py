# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
"""New customer/history integrations using project-local synthetic data only."""
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from app_controller import SessionController
from customer_profiles import CustomerProfileStore
from game_profiles import PROJECT_DIR
from lap_records import LapRecordService


class CustomerRecordFlowTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=PROJECT_DIR / "work", prefix="cf-")
        self.addCleanup(self.temp.cleanup)
        self.folder = Path(self.temp.name)
        for name in ("app_controller.PROJECT_DIR", "game_profiles.PROJECT_DIR"):
            active = patch(name, self.folder)
            active.start()
            self.addCleanup(active.stop)

    def controller(self, **options):
        value = SessionController(customer_store=CustomerProfileStore(self.folder / "profiles.json"),
                                  garage61=Mock(), process_probe=lambda _: False, **options)
        value.select_game("iracing")
        self.addCleanup(value.close)
        return value

    def save(self, controller, time=90, track="Track / Full", car="Car"):
        return controller._storage().save_lap(
            session_id="synthetic", track_name=track, car_model=car, lap_number=1,
            lap_time=time, track_temp=25, air_temp=20, track_length_m=2000, track_wetness=1,
            points=[{"distance_pct": n / 200, "elapsed_time": n * time / 200,
                     "speed": 100, "throttle": .5, "brake": .1 if n < 30 else 0,
                     "steering": .1 if n < 30 else 0} for n in range(201)])

    def test_default_identity_persists_before_any_preference_is_edited(self):
        first = self.controller()
        identifier = first.current_customer()["id"]
        self.assertEqual(self.controller().current_customer()["id"], identifier)
        self.assertTrue((self.folder / "profiles.json").is_file())

    def test_restart_and_rename_keep_records_best_csv_and_voice_preferences(self):
        first = self.controller()
        customer = first.create_customer("小林", "阿林")
        first.select_game("ac")
        first.apply_voice("engineer", None, 21)
        first.set_voice_enabled(False)
        slow, best = self.save(first, 95), self.save(first, 90)
        before = first.get_history()
        self.assertEqual(before["bests"][0]["id"], best)
        exported = before["bests"][0]["export"]
        self.assertTrue(Path(exported["csv"]).is_file())
        first.update_customer("林先生", "")
        resumed = self.controller()
        resumed.select_game("ac")
        after = resumed.get_history()
        self.assertEqual(after["customer_id"], customer["id"])
        self.assertEqual(after["customer_nickname"], "林先生")
        self.assertEqual([item["id"] for item in after["laps"]], [slow, best])
        self.assertEqual(after["bests"][0]["export"]["csv"], exported["csv"])
        self.assertEqual((resumed.snapshot()["voice_style"], resumed.snapshot()["voice_gain_db"],
                          resumed.snapshot()["voice_enabled"]), ("engineer", 21, False))

    def test_customer_game_car_and_layout_have_independent_records(self):
        value = self.controller()
        a = value.create_customer("甲", "哥哥")
        self.save(value)
        self.save(value, 85, track="Track / Short")
        self.save(value, 88, car="Other")
        self.assertEqual(len(value.get_history()["bests"]), 3)
        value.select_game("ac")
        self.assertEqual(value.get_history()["laps"], [])
        self.save(value, 80)
        b = value.create_customer("乙", "姐姐")
        self.assertEqual(value.get_history()["laps"], [])
        value.apply_voice("friendly", None, 24)
        value.select_customer(a["id"])
        self.assertEqual(len(value.get_history()["laps"]), 1)
        self.assertEqual(value.snapshot()["voice_gain_db"], 18)
        value.select_customer(b["id"])
        self.assertEqual(value.snapshot()["voice_gain_db"], 24)

    def test_old_window_cannot_export_review_or_read_new_customer(self):
        value = self.controller()
        a = value.create_customer("甲", "")
        number = self.save(value)
        path = value.export_lap(number)["metadata"]
        value.create_customer("乙", "")
        arguments = dict(expected_customer_id=a["id"], expected_game_id="iracing")
        for action in (lambda: value.get_history(**arguments),
                       lambda: value.export_lap(number, **arguments),
                       lambda: value.review_lap(number, **arguments),
                       lambda: value.read_history_report(path, **arguments),
                       lambda: value.request_fragment(**arguments)):
            with self.assertRaisesRegex(ValueError, "切换"):
                action()

    def test_history_reports_reload_after_restart_without_live_game(self):
        value = self.controller()
        value.create_customer("甲", "")
        first, second = self.save(value, 90), self.save(value, 92)
        paths = value.review_lap(second, first)
        resumed = self.controller()
        self.assertIsNone(resumed.snapshot()["last_report"])
        history = resumed.get_history()
        self.assertEqual(len(history["reports"]), 1)
        path, text = resumed.read_history_report(paths[1])
        self.assertEqual(path, paths[1])
        self.assertIn("弯道复盘", text)

    def test_failed_export_does_not_hide_persisted_history(self):
        value = self.controller()
        value.create_customer("甲", "")
        self.save(value)
        with self.assertLogs("app_controller", level="ERROR"), \
                patch.object(LapRecordService, "ensure_bests", side_effect=OSError("synthetic disk error")):
            history = value.get_history()
        self.assertEqual(len(history["laps"]), 1)
        self.assertIn("synthetic disk error", history["export_error"])

    def test_cancelled_fragment_is_not_published(self):
        value = self.controller()
        value.create_customer("甲", "")
        number = self.save(value)
        storage = value._storage()
        record = storage.get_lap(number)
        record["customer_id"] = value.current_customer()["id"]
        service = LapRecordService(storage, record["customer_id"])
        checks = iter((True, False))
        with self.assertRaisesRegex(ValueError, "取消"):
            service.write_fragment(record, is_current=lambda: next(checks))
        self.assertEqual(list((storage.db_path.parent / "fragments").glob("*.json")), [])
        self.assertEqual(list((storage.db_path.parent / "fragments").glob("*.csv")), [])
        self.assertEqual(len(storage.list_laps()), 1)

    def test_optional_attachment_error_cannot_hide_database_laps(self):
        value = self.controller()
        value.create_customer("甲", "")
        self.save(value)
        with patch.object(LapRecordService, "_existing_best", side_effect=ValueError("synthetic rejected alias")), \
                patch.object(LapRecordService, "_reports", side_effect=PermissionError("synthetic denied folder")):
            service = LapRecordService(value._storage(), value.current_customer()["id"])
            history = service.history()
        self.assertEqual(len(history["laps"]), 1)
        self.assertEqual(history["reports"], [])
        self.assertEqual(len(history["history_errors"]), 2)

    def test_history_report_keeps_existing_display_size_limit(self):
        value = self.controller()
        value.create_customer("甲", "")
        first, second = self.save(value, 90), self.save(value, 92)
        report = value.review_lap(second, first)[1]
        report.write_text("a" * (1024 * 1024 + 1), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "上限"):
            value.read_history_report(report)

    def test_fragment_request_uses_customer_and_session_channel_then_finishes(self):
        started = threading.Event()
        captured = {}
        def runner(database, hz, coach_hz, voice_enabled, **options):
            captured.update(options)
            options["event_sink"]({"kind": "telemetry", "game_id": "iracing",
                                    "connected": True, "recording": True, "session_id": "live-one"})
            started.set()
            while not options["stop_event"].is_set():
                try:
                    request = options["record_requests"].get(timeout=.05)
                except __import__("queue").Empty:
                    continue
                request["result"] = {"complete": False, "customer_id": request["customer_id"],
                                     "session_id": request["session_id"], "csv": "fixture.csv", "metadata": "fixture.json"}
                request["done"].set()
                options["record_requests"].task_done()
            return 0
        value = self.controller(runner=runner, reader_factories={"iracing": Mock()})
        customer = value.create_customer("甲", "")
        value.start()
        self.assertTrue(started.wait(2))
        result = value.request_fragment(customer["id"], "iracing")
        self.assertEqual(result["session_id"], "live-one")
        self.assertFalse(result["complete"])
        old_sink = captured["event_sink"]
        self.assertTrue(value.close())
        value.create_customer("乙", "")
        old_sink({"kind": "save_status", "game_id": "iracing", "saved_laps": 999})
        self.assertEqual(value.snapshot()["saved_laps"], 0)


if __name__ == "__main__":
    unittest.main()
