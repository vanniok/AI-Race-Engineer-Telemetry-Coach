# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
"""Personal AC benchmark selection, existing database upgrades and saved-lap reviews."""
from contextlib import closing
import json
import math
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest
from unittest.mock import patch

from review_service import ReviewWorker, make_review, review_saved_lap, write_review
from storage import TelemetryStorage


PROJECT = Path(__file__).resolve().parents[1]


def raw_points(duration=90):
    rows = []
    for index in range(401):
        distance = index / 400
        angle = distance * 4 * math.pi
        brake = max(0, math.sin(angle)) * .6
        rows.append({"elapsed_time": duration * distance, "distance_pct": distance,
                     "speed": 170 + 50 * math.cos(angle), "throttle": 1 - brake,
                     "brake": brake, "steering": math.sin(angle) * .3})
    return rows


class ReferenceIntegrationTests(unittest.TestCase):
    def setUp(self):
        root = PROJECT / "work" / "reference-integration-tests"
        root.mkdir(parents=True, exist_ok=True)
        self.temporary = tempfile.TemporaryDirectory(dir=root)
        self.addCleanup(self.temporary.cleanup)
        self.folder = Path(self.temporary.name)
        self.storage = TelemetryStorage(self.folder / "history.db")
        self.serial = 0

    def personal(self, duration=90, **changes):
        self.serial += 1
        lap = dict(session_id="test", track_name="Circuit / GP", car_model="GT3",
                   lap_number=self.serial, lap_time=duration, track_temp=30, air_temp=25,
                   points=raw_points(duration), lap_time_source="measured",
                   track_wetness=1, track_length_m=4000)
        lap.update(changes)
        return self.storage.save_lap(**lap)


    def select(self, temperature=30, wetness=1, track="Circuit / GP", car="GT3"):
        return self.storage.find_coaching_reference(track, car, temperature, wetness)

    def test_review_rejects_different_games_even_with_identical_car_and_layout(self):
        current_id = self.personal()
        current = self.storage.get_lap(current_id)
        reference = {**current, "game_id": "iracing"}
        with self.assertRaisesRegex(ValueError, "跨游戏"):
            make_review(current, reference)

    def test_report_displays_game_conditions_and_local_reference_date(self):
        current_id = self.personal()
        reference = self.storage.get_lap(self.personal(duration=85))
        report = review_saved_lap(self.storage, current_id, reference["id"])
        _, path = write_review(report, self.folder / "readable_report")
        text = path.read_text(encoding="utf-8")
        self.assertIn("游戏：Assetto Corsa", text)
        self.assertIn("赛道温度", text)
        self.assertIn("北京时间", text)
        self.assertIn("本圈 干地，参考 干地", text)


    def test_wetness_and_unknown_conditions_keep_personal_reference(self):
        personal = self.personal()
        for wetness in (None, 0, 2, 3, 7, True):
            with self.subTest(wetness=wetness):
                selected = self.select(wetness=wetness)
                self.assertEqual(selected["id"], personal)
                self.assertEqual(selected["source_kind"], "personal")


    def test_exact_temperature_boundary_and_dynamic_personal_improvement(self):
        self.personal(duration=90)
        nearby = self.personal(duration=85, track_temp=28)
        self.assertEqual(self.select()["id"], nearby)
        self.assertNotEqual(self.select(temperature=30.0001)["id"], nearby)
        new_best = self.personal(duration=84)
        self.assertEqual(self.select()["id"], new_best)


    def test_legacy_external_rows_never_override_personal_ac_benchmarks(self):
        personal = self.personal(duration=90, track_wetness=1)
        self.personal(duration=75, track_wetness=2)
        self.personal(duration=70, track_wetness=1, track_name="Circuit / Short")
        self.personal(duration=65, track_wetness=1, car_model="GT4")
        with closing(sqlite3.connect(self.storage.db_path)) as db, db:
            db.execute("CREATE TABLE external_references (id INTEGER PRIMARY KEY, lap_time REAL)")
            db.execute("INSERT INTO external_references VALUES (1, 60)")
        for selected in (self.storage.find_surface_coaching_reference("Circuit / GP", "GT3", "dry"),
                         self.select()):
            self.assertEqual(selected["source_kind"], "personal")
        self.assertEqual(self.storage.find_surface_coaching_reference(
            "Circuit / GP", "GT3", "dry")["id"], personal)
        self.assertIsNone(self.storage.find_surface_coaching_reference("Circuit / GP", "GT3", "unknown"))

    def test_empty_personal_history_returns_no_benchmark(self):
        self.assertIsNone(self.select())
        self.assertIsNone(self.select(wetness=None))
        self.assertIsNone(self.select(temperature=None))


    def test_get_lap_returns_independent_raw_data_and_new_context(self):
        identifier = self.personal()
        lap = self.storage.get_lap(identifier)
        self.assertEqual(lap["points"], raw_points())
        self.assertEqual(lap["track_wetness"], 1)
        self.assertEqual(lap["track_length_m"], 4000)
        lap["points"][0]["speed"] = -1
        self.assertGreaterEqual(self.storage.get_lap(identifier)["points"][0]["speed"], 0)
        self.assertIsNone(self.storage.get_lap(1000))
        for value in (True, 0, -1, 1.5, "1", None):
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.storage.get_lap(value)

    def test_excluding_current_best_selects_another_matching_personal_lap(self):
        previous = self.personal(duration=91)
        current = self.personal(duration=90)
        self.personal(duration=80, car_model="GT4")
        self.assertEqual(self.storage.find_benchmark("Circuit / GP", "GT3", 30)["id"], current)
        selected = self.storage.find_benchmark("Circuit / GP", "GT3", 30, exclude_lap_id=current)
        self.assertEqual(selected["id"], previous)
        single = self.personal(duration=80, track_name="Another")
        self.assertIsNone(self.storage.find_benchmark("Another", "GT3", 30, exclude_lap_id=single))

    def test_original_schema_upgrades_without_altering_historical_data(self):
        path = self.folder / "original_schema.db"
        with closing(sqlite3.connect(path)) as connection:
            connection.executescript("""
                CREATE TABLE laps (
                    id INTEGER PRIMARY KEY, session_id TEXT NOT NULL, track_name TEXT NOT NULL,
                    car_model TEXT NOT NULL, lap_number INTEGER NOT NULL, lap_time REAL NOT NULL,
                    lap_time_source TEXT NOT NULL, track_temp REAL, air_temp REAL,
                    point_count INTEGER NOT NULL, created_at TEXT NOT NULL
                );
                CREATE TABLE telemetry_points (
                    lap_id INTEGER NOT NULL REFERENCES laps(id), sample_index INTEGER NOT NULL,
                    distance_pct REAL NOT NULL, speed REAL NOT NULL, throttle REAL NOT NULL,
                    brake REAL NOT NULL, steering REAL NOT NULL, elapsed_time REAL,
                    PRIMARY KEY(lap_id, sample_index)
                );
                CREATE TABLE app_metadata(key TEXT PRIMARY KEY,value TEXT);
                INSERT INTO app_metadata VALUES('game_id','ac');
                INSERT INTO laps VALUES(5,'historical','Circuit / GP','GT3',2,90,'official',30,25,2,'2026-10-26T00:00:00Z');
                INSERT INTO telemetry_points VALUES(5,0,0,150,1,0,0,0),(5,1,1,150,1,0,0,90);
            """)
        migrated = TelemetryStorage(path)
        lap = migrated.get_lap(5)
        self.assertEqual(lap["lap_time"], 90)
        self.assertEqual(lap["lap_time_source"], "official")
        self.assertEqual(lap["created_at"], "2026-10-26T00:00:00Z")
        self.assertIsNone(lap["track_wetness"])
        self.assertIsNone(lap["track_length_m"])
        self.assertEqual(len(lap["points"]), 2)
        self.assertEqual(len(migrated.list_laps()), 1)
        # Running migration twice is harmless and does not create an extra lap.
        self.assertEqual(TelemetryStorage(path).get_lap(5), lap)

    def test_saved_review_auto_selection_uses_same_surface_without_temperature_filter(self):
        other = self.personal(duration=91, track_wetness=7, track_temp=41)
        current = self.personal(duration=90, track_wetness=2, track_temp=None)
        self.personal(duration=88, track_wetness=1)
        self.personal(duration=87, track_wetness=None)
        report = review_saved_lap(self.storage, current)
        self.assertEqual(report["current"]["id"], current)
        self.assertEqual(report["reference"]["id"], other)
        self.assertAlmostEqual(report["comparison"]["lap_delta_s"], -1)
        self.assertEqual(report["reference"]["source_kind"], "personal")
        self.assertEqual(report["current"]["surface"], "wet")
        self.assertEqual(report["reference"]["surface"], "wet")

    def test_saved_review_unknown_surface_can_be_selected_manually(self):
        unknown = self.personal(track_wetness=None)
        wet = self.personal(track_wetness=2)
        with self.assertRaisesRegex(ValueError, "路面未知"):
            review_saved_lap(self.storage, unknown)
        report = review_saved_lap(self.storage, unknown, wet)
        self.assertEqual(report["current"]["surface"], "unknown")
        self.assertEqual(report["reference"]["surface"], "wet")
        self.assertTrue(any("干湿" in warning for warning in report["warnings"]))


    def test_saved_review_rejects_self_missing_and_wrong_context(self):
        current = self.personal()
        wrong = self.personal(car_model="GT4")
        for reference in (current, "external:999", 999, wrong):
            with self.subTest(reference=reference), self.assertRaises(ValueError):
                review_saved_lap(self.storage, current, reference)
        with self.assertRaises(ValueError):
            review_saved_lap(self.storage, 999)

    def test_saved_review_requires_another_reference(self):
        current = self.personal()
        with self.assertRaisesRegex(ValueError, "没有另一圈"):
            review_saved_lap(self.storage, current)

    def test_review_rejects_missing_elapsed_time_in_either_lap(self):
        current = self.storage.get_lap(self.personal())
        reference = self.storage.get_lap(self.personal(duration=85))
        for label in ("current", "reference"):
            broken_current, broken_reference = dict(current), dict(reference)
            broken = broken_current if label == "current" else broken_reference
            broken["points"] = [{key: value for key, value in row.items() if key != "elapsed_time"}
                                for row in broken["points"]]
            with self.subTest(label=label), self.assertRaises(ValueError):
                make_review(broken_current, broken_reference)

    def test_saved_review_writes_readable_json_and_markdown_inside_project(self):
        current = self.personal()
        personal = self.storage.get_lap(self.personal(duration=85))
        report = review_saved_lap(self.storage, current, personal["id"])
        json_path, markdown_path = write_review(report, self.folder / "reports")
        self.assertTrue(json_path.is_relative_to(self.folder))
        self.assertEqual(json.loads(json_path.read_text(encoding="utf-8"))["reference"]["id"], personal["id"])
        markdown = markdown_path.read_text(encoding="utf-8")
        self.assertIn("按弯段比较", markdown)
        self.assertIn("个人", markdown)
        self.assertIn("5.000", markdown)
        with self.assertRaisesRegex(ValueError, "项目目录"):
            write_review(report, PROJECT.parent / "forbidden")

    def test_review_worker_drains_real_report_and_idle_close_is_idempotent(self):
        current = self.storage.get_lap(self.personal())
        reference = self.storage.get_lap(self.personal(duration=85))
        worker = ReviewWorker(self.folder / "background_reports")
        self.addCleanup(worker.close)
        self.assertFalse(worker.submit({**current, "surface": "unknown"}, reference))
        self.assertFalse(worker.submit({**current, "surface": "wet"}, reference))
        self.assertTrue(worker.submit(current, reference))
        self.assertTrue(worker.close(timeout=5))
        report = worker.poll()
        self.assertIsNotNone(report)
        self.assertEqual(worker.completed_count, 1)
        self.assertEqual(worker.failed_count, 0)
        self.assertEqual(len(report["files"]), 2)
        self.assertTrue(all(Path(path).is_file() for path in report["files"]))
        self.assertTrue(worker.close(timeout=.2))
        self.assertFalse(worker.submit(current, reference))

    def test_review_worker_fault_isolation_and_bounded_queue(self):
        current = self.storage.get_lap(self.personal())
        reference = self.storage.get_lap(self.personal(duration=85))
        entered, release = threading.Event(), threading.Event()

        def blocked_failure(*_):
            entered.set()
            if not release.wait(3):
                raise TimeoutError("test release timed out")
            raise ValueError("intentional invalid input")

        with patch("review_service.make_review", side_effect=blocked_failure), self.assertLogs("review_service", level="WARNING"):
            worker = ReviewWorker(self.folder / "worker_failures")
            self.addCleanup(worker.close)
            try:
                self.assertTrue(worker.submit(current, reference))
                self.assertTrue(entered.wait(1))
                self.assertTrue(worker.submit(current, reference))
                self.assertTrue(worker.submit(current, reference))
                self.assertFalse(worker.submit(current, reference))
                self.assertEqual(worker.dropped_count, 1)
            finally:
                release.set()
                self.assertTrue(worker.close(timeout=3))
            self.assertEqual(worker.failed_count, 3)
            self.assertEqual(worker.completed_count, 0)

    def test_review_worker_continues_with_success_after_one_bad_lap(self):
        current = self.storage.get_lap(self.personal())
        reference = self.storage.get_lap(self.personal(duration=85))
        report = make_review(current, reference)
        with patch("review_service.make_review", side_effect=[ValueError("bad first lap"), report]), self.assertLogs("review_service", level="ERROR"):
            worker = ReviewWorker(self.folder / "recovered_worker")
            self.addCleanup(worker.close)
            self.assertTrue(worker.submit(current, reference))
            self.assertTrue(worker.submit(current, reference))
            self.assertTrue(worker.close(timeout=5))
        self.assertEqual(worker.failed_count, 1)
        self.assertEqual(worker.completed_count, 1)
        self.assertIsNotNone(worker.poll())


if __name__ == "__main__":
    unittest.main()
