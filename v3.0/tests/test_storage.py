# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
from __future__ import annotations

from contextlib import closing
from copy import deepcopy
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest

from storage import AsyncLapWriter, TelemetryStorage

PROJECT = Path(__file__).resolve().parents[1]


def make_points(speed: float = 100.0) -> list[dict[str, float]]:
    return [
        {"distance_pct": distance, "speed": speed, "throttle": 0.5,
         "brake": 0.0, "steering": 0.1, "elapsed_time": distance * 90.0}
        for distance in (0.0, 0.5, 1.0)
    ]


def make_lap(**changes):
    lap = dict(session_id="session-1", track_name="track-full", car_model="car-gt3",
               lap_number=1, lap_time=90.0, track_temp=30.0, air_temp=22.0,
               points=make_points(), lap_time_source="measured")
    lap.update(changes)
    return lap


class StorageTests(unittest.TestCase):
    def setUp(self) -> None:
        test_root = PROJECT / "work" / "storage-tests"
        test_root.mkdir(parents=True, exist_ok=True)
        self.temporary = tempfile.TemporaryDirectory(dir=test_root)
        self.addCleanup(self.temporary.cleanup)
        self.storage = TelemetryStorage(Path(self.temporary.name) / "history.db")

    def save(self, **changes) -> int:
        return self.storage.save_lap(**make_lap(**changes))

    def test_roundtrip_keeps_units_and_metadata(self):
        lap_id = self.save(lap_time_source="official")
        benchmark = self.storage.find_benchmark("track-full", "car-gt3", 30.0)
        self.assertEqual(benchmark["id"], lap_id)
        self.assertEqual(benchmark["lap_time_source"], "official")
        self.assertEqual(benchmark["points"], make_points())
        self.assertEqual(benchmark["track_temp"], 30.0)
        self.assertEqual(benchmark["air_temp"], 22.0)
        self.assertEqual(benchmark["point_count"], 3)
        self.assertEqual(len(self.storage.list_laps()), 1)

    def test_fastest_eligible_not_fastest_overall(self):
        self.save(lap_time=90.0)
        best = self.save(lap_time=88.0, track_temp=31.0)
        self.save(lap_time=80.0, track_temp=32.01)
        self.save(lap_time=70.0, track_name="track-short")
        self.save(lap_time=60.0, car_model="other-car")
        self.assertEqual(self.storage.find_benchmark("track-full", "car-gt3", 30.0)["id"], best)

    def test_both_temperature_edges_are_inclusive(self):
        cold = self.save(lap_time=89.0, track_temp=28.0)
        self.assertEqual(self.storage.find_benchmark("track-full", "car-gt3", 30.0)["id"], cold)
        warm = self.save(lap_time=88.0, track_temp=32.0)
        self.assertEqual(self.storage.find_benchmark("track-full", "car-gt3", 30.0)["id"], warm)
        self.assertIsNone(self.storage.find_benchmark("track-full", "car-gt3", 35.0))

    def test_missing_or_invalid_temperature_never_falls_back(self):
        self.save(track_temp=None)
        self.assertIsNone(self.storage.find_benchmark("track-full", "car-gt3", 30.0))
        self.save()
        for temperature in (None, float("nan"), float("inf")):
            self.assertIsNone(self.storage.find_benchmark("track-full", "car-gt3", temperature))

    def test_track_and_car_require_exact_match(self):
        self.save()
        self.assertIsNone(self.storage.find_benchmark("track-short", "car-gt3", 30.0))
        self.assertIsNone(self.storage.find_benchmark("track-full", "car-gt4", 30.0))

    def test_surface_benchmark_and_personal_best_ignore_temperature(self):
        dry = self.save(lap_time=90, track_wetness=1, track_temp=None)
        wet = self.save(lap_time=88, track_wetness=7, track_temp=50)
        self.save(lap_time=80, track_wetness=1, track_name="track-short")
        self.save(lap_time=75, track_wetness=1, car_model="car-gt4")
        self.save(lap_time=70, track_wetness=0)
        context = ("track-full", "car-gt3")

        reference = self.storage.find_surface_benchmark(*context, "dry")
        self.assertEqual(reference["id"], dry)
        self.assertEqual(reference["surface"], "dry")
        self.assertEqual(reference["source_kind"], "personal")
        self.assertIsNone(reference["track_temp"])
        self.assertEqual(self.storage.find_surface_benchmark(*context, "wet")["id"], wet)
        self.assertIsNone(self.storage.find_surface_benchmark(*context, "unknown"))
        self.assertIsNone(self.storage.find_surface_benchmark(*context, "dry", exclude_lap_id=dry))
        self.assertEqual(self.storage.get_personal_best(*context, surface="dry"), 90)
        self.assertEqual(self.storage.get_personal_best(*context, surface="wet"), 88)
        self.assertIsNone(self.storage.get_personal_best(*context, surface="unknown"))
        self.assertEqual(self.storage.get_personal_best(*context), 70)

    def test_legacy_personal_lap_can_be_classified_without_changing_recorded_wetness(self):
        unknown = self.save(lap_time=85, track_wetness=0)
        dry = self.save(lap_time=90, track_wetness=1)
        database = self.storage.db_path
        with closing(sqlite3.connect(database)) as connection, connection:
            connection.execute("ALTER TABLE laps DROP COLUMN surface_override")
        self.storage = TelemetryStorage(database)

        before = self.storage.get_lap(unknown)
        self.assertEqual(before["surface"], "unknown")
        self.assertTrue(self.storage.classify_lap_surface(unknown, "wet"))
        after = self.storage.get_lap(unknown)
        self.assertEqual(after["surface"], "wet")
        self.assertEqual(after["surface_override"], "wet")
        self.assertEqual(after["track_wetness"], 0)
        self.assertEqual(after["points"], before["points"])
        self.assertEqual(self.storage.find_surface_benchmark("track-full", "car-gt3", "wet")["id"], unknown)
        self.assertFalse(self.storage.classify_lap_surface(999, "dry"))
        for identifier in (unknown, dry):
            with self.subTest(identifier=identifier), self.assertRaises(ValueError):
                self.storage.classify_lap_surface(identifier, "wet")

    def test_results_do_not_share_mutable_points(self):
        self.save()
        result = self.storage.find_benchmark("track-full", "car-gt3", 30.0)
        result["points"][0]["speed"] = 999.0
        result["track_name"] = "changed"
        self.assertEqual(self.storage.find_benchmark("track-full", "car-gt3", 30.0)["points"][0]["speed"], 100.0)
        self.assertEqual(self.storage.list_laps()[0]["track_name"], "track-full")

    def test_invalid_input_cannot_create_a_partial_lap(self):
        bad_points = make_points()
        bad_points[1]["speed"] = float("nan")
        invalid = (
            dict(points=bad_points), dict(lap_time=float("inf")), dict(lap_time=0),
            dict(track_temp=float("nan")), dict(points=[]), dict(lap_number=-1),
            dict(lap_time_source="unknown"),
        )
        for changes in invalid:
            with self.subTest(changes=changes):
                with self.assertRaises(ValueError):
                    self.save(**changes)
        self.assertEqual(self.storage.list_laps(), [])

    def test_transaction_rolls_back_lap_if_point_insert_fails(self):
        connection = sqlite3.connect(self.storage.db_path)
        try:
            connection.execute("""CREATE TRIGGER reject_point BEFORE INSERT ON telemetry_points
                                  BEGIN SELECT RAISE(ABORT, 'injected point failure'); END""")
            connection.commit()
        finally:
            connection.close()
        with self.assertRaises(sqlite3.IntegrityError):
            self.save()
        self.assertEqual(self.storage.list_laps(), [])

    def test_rejects_backwards_distance_and_controls(self):
        for field, value in (("distance_pct", -0.1), ("throttle", 1.1), ("brake", -0.1),
                             ("steering", float("inf")), ("elapsed_time", -1.0)):
            points = make_points()
            points[1][field] = value
            with self.subTest(field=field), self.assertRaises(ValueError):
                self.save(points=points)
        points = make_points()
        points[2]["distance_pct"] = 0.25
        with self.assertRaises(ValueError):
            self.save(points=points)

    def test_async_close_drains_and_updates_revision(self):
        writer = AsyncLapWriter(self.storage)
        self.addCleanup(writer.close)
        for index in range(4):
            self.assertTrue(writer.submit(make_lap(lap_number=index + 1)))
        self.assertTrue(writer.close())
        self.assertEqual(writer.saved_count, 4)
        self.assertEqual(writer.revision, 4)
        self.assertEqual(writer.failed_count, 0)
        self.assertEqual(writer.pending_count, 0)
        self.assertEqual(len(self.storage.list_laps()), 4)
        with self.assertLogs("storage", level="WARNING"):
            self.assertFalse(writer.submit(make_lap()))


class BlockingStorage:
    def __init__(self):
        self.entered = threading.Event()
        self.release = threading.Event()
        self.received = []

    def save_lap(self, **lap):
        self.entered.set()
        if not self.release.wait(3):
            raise TimeoutError("test did not release fake storage")
        self.received.append(deepcopy(lap))
        return len(self.received)


class AsyncWriterTests(unittest.TestCase):
    def test_queue_overflow_is_nonblocking_and_snapshot_is_independent(self):
        storage = BlockingStorage()
        writer = AsyncLapWriter(storage, max_queue_size=1)
        self.addCleanup(writer.close)
        self.addCleanup(storage.release.set)
        lap = make_lap()
        self.assertTrue(writer.submit(lap))
        self.assertTrue(storage.entered.wait(2))
        self.assertTrue(writer.submit(make_lap(lap_number=2)))
        with self.assertLogs("storage", level="ERROR"):
            self.assertFalse(writer.submit(make_lap(lap_number=3)))
        lap["points"][0]["speed"] = 999.0
        self.assertEqual(writer.pending_count, 2)
        storage.release.set()
        self.assertTrue(writer.close())
        self.assertEqual(storage.received[0]["points"][0]["speed"], 100.0)
        self.assertEqual(len(storage.received), 2)

    def test_shutdown_timeout_is_explicit_and_can_be_retried(self):
        storage = BlockingStorage()
        writer = AsyncLapWriter(storage)
        self.addCleanup(writer.close)
        self.addCleanup(storage.release.set)
        writer.submit(make_lap())
        self.assertTrue(storage.entered.wait(2))
        with self.assertLogs("storage", level="ERROR"):
            self.assertFalse(writer.close(timeout=0.01))
        self.assertEqual(writer.pending_count, 1)
        storage.release.set()
        self.assertTrue(writer.close(timeout=2))
        self.assertEqual(writer.saved_count, 1)

    def test_failed_write_does_not_stop_subsequent_laps(self):
        class IntermittentStorage:
            count = 0

            def save_lap(self, **lap):
                self.count += 1
                if self.count == 1:
                    raise sqlite3.OperationalError("injected disk failure")
                return self.count

        writer = AsyncLapWriter(IntermittentStorage())
        self.addCleanup(writer.close)
        with self.assertLogs("storage", level="ERROR"):
            self.assertTrue(writer.submit(make_lap()))
            self.assertTrue(writer.submit(make_lap(lap_number=2)))
            self.assertTrue(writer.close())
        self.assertEqual(writer.failed_count, 1)
        self.assertEqual(writer.saved_count, 1)
        self.assertEqual(writer.pending_count, 0)


if __name__ == "__main__":
    unittest.main()
