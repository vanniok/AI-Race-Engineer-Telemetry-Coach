# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
"""New customer record/export scenarios only; no games, audio, or real data."""
from copy import deepcopy
import csv
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from lap_records import LapRecordService
from local_telemetry_csv import decode_local_csv
from reference_library import ExternalReferenceLibrary
from storage import TelemetryStorage


PROJECT = Path(__file__).resolve().parents[1]
CUSTOMER_A, CUSTOMER_B = "a" * 32, "b" * 32


def record(duration=90.0, *, track="Track / short", car="Car A", game="ac", wetness=None):
    return {"session_id": "synthetic-session", "track_name": track, "car_model": car,
            "lap_number": 1, "lap_time": duration, "track_temp": 30., "air_temp": 24.,
            "track_length_m": 2000., "track_wetness": wetness, "game_id": game,
            "points": [{"distance_pct": i / 300, "elapsed_time": duration * i / 300,
                        "speed": 120., "throttle": .5, "brake": .1, "steering": -.03}
                       for i in range(301)]}


class LapRecordServiceTests(unittest.TestCase):
    def setUp(self):
        work = PROJECT / "work" / "record_service_tests"
        work.mkdir(parents=True, exist_ok=True)
        self.temporary = tempfile.TemporaryDirectory(dir=work)
        self.root = Path(self.temporary.name)
        self.storage = self.make_storage(CUSTOMER_A)
        self.service = LapRecordService(self.storage, CUSTOMER_A)

    def tearDown(self):
        self.temporary.cleanup()

    def make_storage(self, customer, game="ac"):
        return TelemetryStorage(self.root / "customers" / customer / game / "telemetry.db", game_id=game)

    def save(self, duration=90., *, storage=None, wetness=1, **kwargs):
        target = storage or self.storage
        return target.save_lap(**record(duration, game=target.game_id, wetness=wetness, **kwargs))

    def test_reopen_history_preserves_combinations_and_customer_game_isolation(self):
        first = self.save(90.)
        faster = self.save(88.)
        wet = self.save(93., wetness=7)
        unknown = self.save(50., wetness=0)
        other_layout = self.save(60., track="Track / long")
        other_car = self.save(70., car="Car B")
        storage_b = self.make_storage(CUSTOMER_B)
        b_id = self.save(40., storage=storage_b)
        storage_ir = self.make_storage(CUSTOMER_A, "iracing")
        ir_id = self.save(30., storage=storage_ir)
        reopened = LapRecordService(self.make_storage(CUSTOMER_A), CUSTOMER_A)
        history = reopened.history()
        self.assertEqual([(row["id"], row["surface"]) for row in history["laps"]],
                         [(first, "dry"), (faster, "dry"), (wet, "wet"), (unknown, "unknown"),
                          (other_layout, "dry"), (other_car, "dry")])
        self.assertEqual({(row["id"], row["surface"]) for row in history["bests"]},
                         {(faster, "dry"), (wet, "wet"), (other_layout, "dry"), (other_car, "dry")})
        self.assertEqual(LapRecordService(storage_b, CUSTOMER_B).history()["laps"][0]["lap_time"], 40.)
        self.assertEqual(LapRecordService(storage_ir, CUSTOMER_A).history()["laps"][0]["lap_time"], 30.)
        self.assertEqual(b_id, ir_id)  # Reused local IDs do not cross database boundaries.

    def test_manual_export_reimports_with_explicit_units_and_unknown_ac_surface(self):
        identifier = self.save(wetness=None)
        self.assertIsNone(self.service.ensure_best(identifier))
        result = self.service.export_lap(identifier)
        self.assertIsNone(result["metadata"])
        _, metadata = decode_local_csv(Path(result["csv"]).read_bytes())
        self.assertEqual(metadata["customer_id"], CUSTOMER_A)
        self.assertEqual(metadata["source_lap_id"], identifier)
        self.assertTrue(metadata["complete"])
        self.assertEqual(metadata["conditions"], {"surface": "unknown", "comparable": False})
        self.assertEqual(metadata["units"]["steering"], "rad")
        target = ExternalReferenceLibrary(self.root / "import-target.db", game_id="ac")
        imported = target.import_local_csv(result["csv"])
        self.assertEqual(imported["status"], "review_only")
        self.assertEqual(imported["point_count"], 301)
        self.assertEqual(len(self.storage.list_laps()), 1)

    def test_best_is_written_only_for_improved_combination_and_reused_without_rewrite(self):
        first = self.save()
        initial = self.service.ensure_best(first)
        csv_path = Path(initial["csv"])
        json_path = csv_path.parent / "best.json"  # Internal index, not a required sidecar.
        before = (csv_path.stat().st_mtime_ns, json_path.stat().st_mtime_ns, csv_path.read_bytes())
        self.assertEqual(self.service.ensure_best(first), initial)
        self.assertEqual((csv_path.stat().st_mtime_ns, json_path.stat().st_mtime_ns, csv_path.read_bytes()), before)
        slower = self.save(94.)
        self.assertIsNone(self.service.ensure_best(slower))
        self.assertTrue(csv_path.exists())
        improved = self.save(87.)
        newest = self.service.ensure_best(improved)
        self.assertEqual(newest["lap_id"], improved)
        self.assertFalse(csv_path.exists())
        self.assertEqual(len(list(Path(newest["csv"]).parent.glob("*.csv"))), 1)
        self.assertEqual(self.service.history()["bests"][0]["export"], newest)

    def test_historical_bests_can_be_repaired_after_restart(self):
        first = self.save()
        second = self.save(80., car="Car B")
        restarted = LapRecordService(self.make_storage(CUSTOMER_A), CUSTOMER_A)
        exports = restarted.ensure_bests()
        self.assertEqual({item["lap_id"] for item in exports}, {first, second})
        self.assertTrue(all(row["export"] for row in restarted.history()["bests"]))
        damaged = Path(exports[0]["csv"])
        damaged.write_bytes(b"corrupt")
        self.assertIsNone(restarted.history()["bests"][0]["export"])
        self.assertIsNotNone(restarted.ensure_best(first))

    def test_fragment_is_separate_and_rejected_as_a_reference_even_when_it_spans_a_lap(self):
        fragment = record()
        fragment["customer_id"] = CUSTOMER_A
        result = self.service.write_fragment(fragment)
        self.assertFalse(result["complete"])
        self.assertIn("fragments", Path(result["csv"]).parts)
        metadata = json.loads(Path(result["metadata"]).read_text(encoding="utf-8"))
        self.assertEqual(metadata["status"], "incomplete")
        self.assertFalse(metadata["complete"])
        target = ExternalReferenceLibrary(self.root / "reject-fragment.db", game_id="ac")
        with self.assertRaisesRegex(ValueError, "status"):
            target.import_csv(result["csv"], result["metadata"])
        self.assertEqual(self.storage.list_laps(), [])
        self.assertEqual(self.service.history()["bests"], [])

    def test_fragment_rejects_insufficient_or_foreign_data_without_writing(self):
        for change in ({"points": record()["points"][:1]},
                       {"customer_id": CUSTOMER_B}, {"game_id": "iracing"}):
            data = {**record(), **change}
            with self.subTest(change=tuple(change)):
                with self.assertRaises(ValueError):
                    self.service.write_fragment(data)
        self.assertFalse((self.storage.db_path.parent / "fragments").exists())

    def test_report_history_survives_restart_and_ignores_broken_or_other_game_reports(self):
        identifier = self.save()
        folder = self.storage.db_path.parent / "reviews"
        folder.mkdir()
        base = {"current": {"id": identifier, "game_id": "ac", "track_name": "Track / short",
                            "car_model": "Car A", "lap_time": 90.},
                "reference": {"id": 9, "game_id": "ac"}, "created_at": "2026-10-29T10:00:00+08:00"}
        for name, time in (("old", "10:00:00"), ("new", "11:00:00")):
            value = {**base, "created_at": "2026-10-29T" + time + "+08:00"}
            (folder / (name + ".json")).write_text(json.dumps(value), encoding="utf-8")
            (folder / (name + ".md")).write_text("# Synthetic review", encoding="utf-8")
        broken = deepcopy(base)
        broken["current"]["game_id"] = "iracing"
        (folder / "foreign.json").write_text(json.dumps(broken), encoding="utf-8")
        (folder / "foreign.md").write_text("foreign", encoding="utf-8")
        (folder / "broken.json").write_text("{", encoding="utf-8")
        restarted = LapRecordService(self.make_storage(CUSTOMER_A), CUSTOMER_A)
        reports = restarted.history()["reports"]
        self.assertEqual([Path(row["path"]).name for row in reports], ["new.md", "old.md"])
        self.assertEqual(reports[0]["lap_id"], identifier)

    def test_wrong_customer_binding_and_aliases_are_rejected(self):
        with self.assertRaises(ValueError):
            LapRecordService(self.storage, CUSTOMER_B)
        identifier = self.save()
        target = self.root / "elsewhere"
        target.mkdir()
        alias = self.storage.db_path.parent / "exports"
        try:
            alias.symlink_to(target, target_is_directory=True)
        except OSError:
            self.skipTest("This Windows account cannot create directory symlinks")
        with self.assertRaises(ValueError):
            self.service.export_lap(identifier)
        self.assertEqual(list(target.iterdir()), [])

    def test_pair_publication_failure_leaves_no_half_export_or_best_pointer(self):
        identifier = self.save()
        with patch.object(self.service, "_atomic_json", side_effect=OSError("synthetic disk error")):
            with self.assertRaises(OSError):
                self.service.ensure_best(identifier)
        export_root = self.storage.db_path.parent / "exports"
        self.assertEqual([p for p in export_root.rglob("*") if p.is_file()], [])
        self.assertEqual(len(self.storage.list_laps()), 1)

    def test_old_lap_without_elapsed_time_stays_queryable_but_export_does_not_invent_it(self):
        data = record()
        for point in data["points"]:
            point["elapsed_time"] = None
        identifier = self.storage.save_lap(**data)
        self.assertEqual(self.service.history()["laps"][0]["id"], identifier)
        with self.assertRaisesRegex(ValueError, "累计时间"):
            self.service.export_lap(identifier)
        self.assertEqual(len(self.storage.list_laps()), 1)
        self.assertFalse((self.storage.db_path.parent / "exports").exists())

    def test_parallel_old_best_job_cannot_override_a_newer_faster_export(self):
        old = self.save(90.)
        published, release = threading.Event(), threading.Event()
        original = self.service._publish
        errors = []
        results = []

        def delayed_publish(*args, **kwargs):
            result = original(*args, **kwargs)
            published.set()
            if not release.wait(3):
                raise RuntimeError("test release timed out")
            return result

        def run(service, identifier):
            try:
                results.append(service.ensure_best(identifier))
            except BaseException as exc:
                errors.append(exc)

        with patch.object(self.service, "_publish", side_effect=delayed_publish):
            older_job = threading.Thread(target=run, args=(self.service, old))
            older_job.start()
            try:
                self.assertTrue(published.wait(3))
                newest = self.save(80.)
                new_service = LapRecordService(self.make_storage(CUSTOMER_A), CUSTOMER_A)
                newer_job = threading.Thread(target=run, args=(new_service, newest))
                newer_job.start()
            finally:
                release.set()
            older_job.join(3)
            newer_job.join(3)
        self.assertEqual(errors, [])
        self.assertFalse(older_job.is_alive())
        self.assertFalse(newer_job.is_alive())
        best = self.service.history()["bests"][0]
        self.assertEqual(best["id"], newest)
        self.assertEqual(best["export"]["lap_id"], newest)
        self.assertIn(None, results)


if __name__ == "__main__":
    unittest.main()
