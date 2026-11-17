# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
"""External imports use synthetic, project-local CSV/SQLite files only."""
from contextlib import closing
from concurrent.futures import ThreadPoolExecutor
import csv
import hashlib
import json
import math
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import reference_library
from reference_library import ExternalReferenceLibrary, local_path
from storage import TelemetryStorage


PROJECT = Path(__file__).resolve().parents[1]
UNITS = {"elapsed_time": "s", "distance_pct": "fraction", "speed": "km/h",
         "throttle": "fraction", "brake": "fraction", "steering": "rad"}


def metadata(**changes):
    result = {
        "source_name": "Authorized sample", "source_url": "https://example.com/laps/1",
        "recorded_at": "2026-10-27T12:00:00+08:00", "track_name": "Circuit / GP",
        "car_model": "Car GT3", "lap_time": 90.0, "track_temp": 30.0,
        "status": "active", "conditions": {"surface": "dry", "comparable": True},
        "units": dict(UNITS),
    }
    result.update(changes)
    return result


def points(duration=90.0, count=301):
    return [{"elapsed_time": duration * index / (count - 1),
             "distance_pct": index / (count - 1), "speed": 144.0,
             "throttle": .8, "brake": .1, "steering": math.pi / 6}
            for index in range(count)]


class ReferenceLibraryTests(unittest.TestCase):
    def setUp(self):
        root = PROJECT / "work" / "reference-library-tests"
        root.mkdir(parents=True, exist_ok=True)
        self.temporary = tempfile.TemporaryDirectory(dir=root)
        self.addCleanup(self.temporary.cleanup)
        self.folder = Path(self.temporary.name)
        self.library = ExternalReferenceLibrary(self.folder / "test.db")
        self.serial = 0

    def files(self, rows=None, meta=None):
        self.serial += 1
        csv_path = self.folder / f"lap_{self.serial}.csv"
        json_path = csv_path.with_suffix(".json")
        rows = points() if rows is None else rows
        meta = metadata() if meta is None else meta
        with csv_path.open("w", encoding="utf-8", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=list(rows[0]), delimiter=meta.get("delimiter", ","))
            writer.writeheader()
            writer.writerows(rows)
        json_path.write_text(json.dumps(meta), encoding="utf-8")
        return csv_path, json_path

    def add(self, rows=None, meta=None):
        return self.library.import_csv(*self.files(rows, meta))

    def assert_rejected(self, rows=None, meta=None, message=None):
        with self.assertRaisesRegex(ValueError, message or "."):
            self.add(rows, meta)
        self.assertEqual(self.library.list_references(), [])

    def test_roundtrip_provenance_and_all_raw_points(self):
        imported = self.add()
        self.assertEqual(imported["id"], "external:1")
        self.assertEqual(imported["source_kind"], "external")
        self.assertEqual(imported["source_name"], "Authorized sample")
        self.assertEqual(imported["source_url"], "https://example.com/laps/1")
        self.assertEqual(imported["recorded_at"], "2026-10-27T12:00:00+08:00")
        self.assertEqual(imported["conditions"], {"surface": "dry", "comparable": True})
        self.assertEqual(imported["units"], UNITS)
        self.assertEqual(imported["points"], points())
        self.assertEqual(len(imported["csv_sha256"]), 64)
        self.assertEqual(len(imported["sha256"]), 64)
        self.assertTrue(imported["imported_at"].endswith("+00:00"))
        listed = self.library.list_references()
        self.assertEqual(len(listed), 1)
        self.assertNotIn("points", listed[0])
        self.assertEqual(self.library.get_reference(1), imported)
        self.assertIsNone(self.library.get_reference("external:500"))

    def test_game_identity_defaults_to_iracing_and_database_cannot_be_rebound(self):
        self.assertEqual(self.add()["game_id"], "iracing")
        with self.assertRaisesRegex(ValueError, "数据库"):
            ExternalReferenceLibrary(self.library.db_path, game_id="ac")

    def test_pre_game_identity_import_remains_idempotent_and_disabled(self):
        csv_path, metadata_path = self.files()
        imported = self.library.import_csv(csv_path, metadata_path)
        with closing(sqlite3.connect(self.library.db_path)) as connection:
            raw = json.loads(connection.execute(
                "SELECT metadata_json FROM external_references WHERE id=1").fetchone()[0])
            raw.pop("game_id")
            legacy_json = json.dumps(raw, sort_keys=True, ensure_ascii=False, allow_nan=False)
            fingerprint = hashlib.sha256(csv_path.read_bytes() + b"\0" + legacy_json.encode("utf-8")).hexdigest()
            connection.execute("UPDATE external_references SET metadata_json=?,sha256=? WHERE id=1",
                               (legacy_json, fingerprint))
            connection.commit()
        self.library.disable_reference(imported["id"])
        repeated = self.library.import_csv(csv_path, metadata_path)
        self.assertEqual(repeated["id"], imported["id"])
        self.assertEqual(repeated["status"], "review_only")
        self.assertEqual(repeated["game_id"], "iracing")
        self.assertEqual(len(self.library.list_references()), 1)

    def test_ac_reference_requires_explicit_matching_game_identity(self):
        ac_library = ExternalReferenceLibrary(self.folder / "ac.db", game_id="ac")
        with self.assertRaisesRegex(ValueError, "游戏"):
            ac_library.import_csv(*self.files())
        imported = ac_library.import_csv(*self.files(meta=metadata(game_id="ac")))
        self.assertEqual(imported["game_id"], "ac")
        self.assertEqual(ac_library.find_reference("Circuit / GP", "Car GT3", 30)["game_id"], "ac")
        self.assertEqual(self.library.list_references(), [])

    def test_cross_game_csv_rejected_even_when_track_car_and_time_match(self):
        self.assert_rejected(meta=metadata(game_id="ac"), message="游戏")

    def test_invalid_manual_windows_are_rejected_during_import(self):
        for corners in (
            [{"name": "X" * 81, "start_pct": .1, "end_pct": .2}],
            [{"name": "T", "start_pct": 1, "end_pct": .2}],
            [{"name": "T", "start_pct": 0, "end_pct": 1}],
            [{"name": "A", "start_pct": .1, "end_pct": .3},
             {"name": "B", "start_pct": .2, "end_pct": .4}],
            [{"name": "A", "start_pct": .1, "end_pct": .2},
             {"name": "A", "start_pct": .3, "end_pct": .4}],
        ):
            with self.subTest(corners=corners):
                self.assert_rejected(meta=metadata(corners=corners))

    def test_stationary_distance_with_advancing_time_is_rejected_at_import(self):
        rows = points()
        rows[100]["distance_pct"] = rows[99]["distance_pct"]
        self.assert_rejected(rows=rows, message="严格递增")

    def test_explicit_units_and_column_mapping_are_converted(self):
        rows = [{"TimeMs": point["elapsed_time"] * 1000,
                 "Distance": point["distance_pct"] * 100,
                 "Velocity": 40, "Gas": 80, "Brake": 10, "Wheel": 30}
                for point in points()]
        meta = metadata(units={"elapsed_time": "ms", "distance_pct": "percent", "speed": "m/s",
                               "throttle": "percent", "brake": "percent", "steering": "deg"},
                        columns=dict(zip(UNITS, rows[0])), delimiter=";")
        imported = self.add(rows, meta)
        self.assertEqual(imported["point_count"], 301)
        for actual, expected in zip(imported["points"], points()):
            for field in UNITS:
                self.assertAlmostEqual(actual[field], expected[field], places=10)
        # Provenance retains the original declared units, data is canonical.
        self.assertEqual(imported["units"]["speed"], "m/s")

    def test_bom_and_json_key_order_do_not_create_duplicate(self):
        csv_path, json_path = self.files()
        csv_path.write_bytes(b"\xef\xbb\xbf" + csv_path.read_bytes())
        first = self.library.import_csv(csv_path, json_path)
        second_json = self.folder / "reordered.json"
        second_json.write_text(json.dumps(metadata(), sort_keys=True, indent=2), encoding="utf-8-sig")
        second = self.library.import_csv(csv_path, second_json)
        self.assertEqual(first["id"], second["id"])
        self.assertEqual(len(self.library.list_references()), 1)

    def test_different_provenance_is_distinct_even_for_same_telemetry(self):
        first = self.add()
        second = self.add(meta=metadata(source_name="Other permitted source"))
        self.assertNotEqual(first["id"], second["id"])
        self.assertEqual(first["csv_sha256"], second["csv_sha256"])

    def test_concurrent_duplicate_imports_share_one_atomic_reference(self):
        files = self.files()
        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(lambda _: self.library.import_csv(*files), range(2)))
        self.assertEqual(results[0]["id"], results[1]["id"])
        self.assertEqual(len(self.library.list_references()), 1)
        self.assertEqual(results[0]["point_count"], len(results[1]["points"]))

    def test_optional_manual_corners_and_track_length_are_retained(self):
        corners = [{"name": "T1", "start_pct": .1, "end_pct": .25},
                   {"name": "Final complex", "start_pct": .9, "end_pct": .05}]
        result = self.add(meta=metadata(corners=corners, track_length_m=4000))
        self.assertEqual(result["corners"], corners)
        self.assertEqual(result["track_length_m"], 4000)

    def test_default_unknown_conditions_are_review_only(self):
        meta = metadata(track_temp=None)
        del meta["status"]
        del meta["conditions"]
        imported = self.add(meta=meta)
        self.assertEqual(imported["status"], "review_only")
        self.assertEqual(imported["conditions"]["surface"], "unknown")
        self.assertIsNone(self.library.find_reference("Circuit / GP", "Car GT3", 30))
        self.assertIsNotNone(self.library.get_reference(imported["id"]))

    def test_active_requires_known_surface_and_explicit_comparability(self):
        for conditions in ({}, {"surface": "dry"}, {"surface": "wet", "comparable": False},
                           {"surface": "unknown", "comparable": True}):
            with self.subTest(conditions=conditions):
                self.assert_rejected(meta=metadata(conditions=conditions), message="active")

    def test_surface_selection_uses_only_faster_comparable_laps_in_the_same_context(self):
        context = ("Circuit / GP", "Car GT3")
        storage = TelemetryStorage(self.library.db_path)
        dry = storage.save_lap(session_id="test", track_name=context[0], car_model=context[1],
                               lap_number=1, lap_time=89, track_temp=38, air_temp=None,
                               track_wetness=1, points=points(89))
        storage.save_lap(session_id="test", track_name=context[0], car_model=context[1],
                         lap_number=2, lap_time=94, track_temp=15, air_temp=None,
                         track_wetness=2, points=points(94))
        wet_conditions = {"surface": "wet", "comparable": True}
        wet = self.add(meta=metadata(conditions=wet_conditions, track_temp=30))
        dry_tie = self.add(rows=points(89), meta=metadata(lap_time=89, track_temp=None))
        for changes in ({"track_name": "Circuit / Short"}, {"car_model": "Other Car"},
                        {"status": "review_only"}):
            self.add(rows=points(80), meta=metadata(lap_time=80, conditions=wet_conditions, **changes))

        self.assertEqual(self.library.find_surface_reference(*context, "dry")["id"], dry_tie["id"])
        self.assertIsNone(dry_tie["track_temp"])
        self.assertEqual(self.library.find_surface_reference(*context, "wet")["id"], wet["id"])
        self.assertIsNone(self.library.find_surface_reference(*context, "unknown"))
        self.assertIsNone(self.library.find_reference(*context, 30))
        self.assertEqual(storage.find_surface_coaching_reference(*context, "dry")["id"], dry)
        selected = storage.find_surface_coaching_reference(*context, "wet")
        self.assertEqual((selected["id"], selected["surface"], selected["source_kind"]),
                         (wet["id"], "wet", "external"))
        self.assertIsNone(storage.find_surface_coaching_reference(*context, "unknown"))

    def test_enable_unknown_surface_records_manual_source_and_preserves_it_when_disabled(self):
        files = self.files(meta=metadata(
            status="review_only", track_temp=None,
            conditions={"surface": "unknown", "comparable": False},
        ))
        reference = self.library.import_csv(*files)
        identifier = reference["id"]
        with self.assertRaises(ValueError):
            self.library.enable_reference(identifier, confirm_comparable=True)
        with self.assertRaises(ValueError):
            self.library.enable_reference(identifier, surface="wet")
        self.assertTrue(self.library.enable_reference(identifier, confirm_comparable=True, surface="wet"))
        context = ("Circuit / GP", "Car GT3")
        active = self.library.find_surface_reference(*context, "wet")
        self.assertEqual(active["id"], identifier)
        self.assertEqual(active["conditions"]["surface_source"], "user_enabled_reference")
        self.assertIsNone(active["track_temp"])
        with self.assertRaises(ValueError):
            self.library.enable_reference(identifier, confirm_comparable=True, surface="dry")
        self.assertTrue(self.library.disable_reference(identifier))
        repeated = self.library.import_csv(*files)
        self.assertEqual(repeated["id"], identifier)
        self.assertEqual(repeated["surface"], "wet")
        self.assertEqual(repeated["conditions"]["surface_source"], "user_enabled_reference")
        self.assertEqual(repeated["status"], "review_only")
        self.assertIsNone(self.library.find_surface_reference(*context, "wet"))

    def test_selection_exact_context_temperature_and_faster_than_personal(self):
        first = self.add()
        self.add(meta=metadata(track_name="Circuit / Short", lap_time=80), rows=points(80))
        self.add(meta=metadata(car_model="Other Car", lap_time=70), rows=points(70))
        self.add(meta=metadata(track_temp=32.01, lap_time=60), rows=points(60))
        self.add(meta=metadata(status="review_only", lap_time=50), rows=points(50))
        self.assertEqual(self.library.find_reference("Circuit / GP", "Car GT3", 30)["id"], first["id"])
        self.assertIsNone(self.library.find_reference("Circuit / GP", "Car GT3", 30, 90))
        self.assertIsNone(self.library.find_reference("Circuit / GP", "Car GT3", 30, 89))
        self.assertEqual(self.library.find_reference("Circuit / GP", "Car GT3", 30, 91)["id"], first["id"])

    def test_temperature_boundary_is_inclusive_and_unknown_is_never_eligible(self):
        imported = self.add(meta=metadata(track_temp=28))
        self.assertEqual(self.library.find_reference("Circuit / GP", "Car GT3", 30)["id"], imported["id"])
        self.assertIsNone(self.library.find_reference("Circuit / GP", "Car GT3", 30.0001))
        for value in (None, float("nan"), float("inf"), True):
            self.assertIsNone(self.library.find_reference("Circuit / GP", "Car GT3", value))

    def test_fastest_active_eligible_reference_is_selected(self):
        self.add()
        fast = self.add(meta=metadata(lap_time=85), rows=points(85))
        self.assertEqual(self.library.find_reference("Circuit / GP", "Car GT3", 30)["id"], fast["id"])

    def test_disable_keeps_review_data_and_all_metadata_in_sync(self):
        imported = self.add()
        self.assertTrue(self.library.disable_reference(imported["id"]))
        self.assertIsNone(self.library.find_reference("Circuit / GP", "Car GT3", 30))
        disabled = self.library.get_reference(imported["id"])
        self.assertEqual(disabled["status"], "review_only")
        self.assertEqual(disabled["points"], imported["points"])
        self.assertEqual(disabled["source_name"], imported["source_name"])
        self.assertEqual(disabled["sha256"], imported["sha256"])
        self.assertEqual(self.library.list_references()[0]["status"], "review_only")
        with closing(sqlite3.connect(self.library.db_path)) as connection:
            status, raw_metadata = connection.execute(
                "SELECT status, metadata_json FROM external_references WHERE id=1").fetchone()
        self.assertEqual(status, "review_only")
        self.assertEqual(json.loads(raw_metadata)["status"], "review_only")

    def test_disable_is_idempotent_and_missing_id_returns_false(self):
        imported = self.add(meta=metadata(status="review_only"))
        self.assertTrue(self.library.disable_reference(imported["id"]))
        self.assertTrue(self.library.disable_reference(imported["id"]))
        self.assertFalse(self.library.disable_reference("external:999"))
        self.assertEqual(len(self.library.list_references()), 1)
        with self.assertRaises(ValueError):
            self.library.disable_reference(True)

    def test_reimport_original_active_files_does_not_reenable_disabled_reference(self):
        files = self.files()
        imported = self.library.import_csv(*files)
        self.assertTrue(self.library.disable_reference(imported["id"]))
        reopened = ExternalReferenceLibrary(self.library.db_path)
        repeated = reopened.import_csv(*files)
        self.assertEqual(repeated["id"], imported["id"])
        self.assertEqual(repeated["status"], "review_only")
        self.assertIsNone(reopened.find_reference("Circuit / GP", "Car GT3", 30))
        self.assertEqual(len(reopened.list_references()), 1)

    def test_missing_units_are_not_guessed(self):
        meta = metadata()
        del meta["units"]
        self.assert_rejected(meta=meta, message="units")

    def test_missing_channels_are_not_filled(self):
        rows = points()
        for row in rows:
            del row["steering"]
        self.assert_rejected(rows=rows, message="缺少遥测列")

    def test_nonfinite_bad_ranges_multilap_and_bad_times_are_rejected(self):
        invalids = (("speed", "NaN"), ("speed", -1), ("brake", 1.1), ("throttle", -.1),
                    ("distance_pct", 2), ("distance_pct", .1), ("elapsed_time", 0),
                    ("elapsed_time", -1), ("steering", "inf"))
        for field, value in invalids:
            with self.subTest(field=field, value=value):
                rows = points()
                rows[100][field] = value
                self.assert_rejected(rows=rows)

    def test_incomplete_lap_and_insufficient_samples_rejected(self):
        self.assert_rejected(rows=points()[5:], message="残圈")
        self.assert_rejected(rows=points()[:-5], message="残圈")
        self.assert_rejected(rows=points(count=199, duration=50), meta=metadata(lap_time=50),
                             message="至少需要")

    def test_time_and_distance_gaps_rejected(self):
        rows = points()
        del rows[100:103]
        self.assert_rejected(rows=rows, message="缺口")
        rows = points()
        for row in rows[100:]:
            row["distance_pct"] += .025
        # Fail at the gap before the later out-of-range terminal point.
        self.assert_rejected(rows=rows, message="缺口")

    def test_elapsed_start_and_duration_must_match_single_lap(self):
        rows = points()
        for row in rows:
            row["elapsed_time"] += 1
        self.assert_rejected(rows=rows, message="从 0")
        self.assert_rejected(meta=metadata(lap_time=92), message="lap_time")

    def test_file_size_and_row_limits_are_bounded(self):
        files = self.files()
        with patch.object(reference_library, "MAX_CSV_BYTES", 10):
            with self.assertRaisesRegex(ValueError, "过大"):
                self.library.import_csv(*files)
        with patch.object(reference_library, "MAX_POINTS", 200):
            with self.assertRaisesRegex(ValueError, "最多允许"):
                self.library.import_csv(*files)
        self.assertEqual(self.library.list_references(), [])

    def test_duplicate_headers_and_json_fields_rejected(self):
        csv_path, json_path = self.files()
        csv_path.write_text(csv_path.read_text(encoding="utf-8").replace("speed,", "brake,", 1), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "不重复"):
            self.library.import_csv(csv_path, json_path)
        csv_path, json_path = self.files()
        json_path.write_text('{"source_name":"a","source_name":"b"}', encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "重复字段"):
            self.library.import_csv(csv_path, json_path)

    def test_non_utf8_and_inconsistent_rows_rejected(self):
        csv_path, json_path = self.files()
        csv_path.write_bytes(b"\xff\xfe\x80")
        with self.assertRaisesRegex(ValueError, "UTF-8"):
            self.library.import_csv(csv_path, json_path)
        csv_path, json_path = self.files()
        with csv_path.open("a", encoding="utf-8") as stream:
            stream.write("1,2,3,4,5,6,7\n")
        with self.assertRaisesRegex(ValueError, "列数"):
            self.library.import_csv(csv_path, json_path)

    def test_metadata_validation_rejects_ambiguous_or_malformed_values(self):
        changes = ({"recorded_at": "2026-10-27T12:00:00"}, {"recorded_at": "unknown"},
                   {"lap_time": True}, {"status": "automatic"}, {"source_url": "file:///outside"},
                   {"columns": {"speed": "x", "brake": "x"}}, {"units": {**UNITS, "speed": "mph"}},
                   {"conditions": {"surface": "dry", "comparable": "yes"}},
                   {"source_name": ""}, {"track_length_m": -1}, {"additional": float("nan")},
                   {"points": []}, {"review_points": []}, {"profile": []}, {"id": "override"})
        for change in changes:
            with self.subTest(change=change):
                self.assert_rejected(meta=metadata(**change))
        meta = metadata()
        del meta["track_temp"]
        self.assert_rejected(meta=meta, message="track_temp")

    def test_failed_point_transaction_leaves_no_partial_reference(self):
        with closing(sqlite3.connect(self.library.db_path)) as connection:
            connection.executescript("""
                CREATE TRIGGER fail_import BEFORE INSERT ON external_reference_points
                WHEN NEW.sample_index = 100 BEGIN
                    SELECT RAISE(ABORT, 'simulated write failure');
                END;
            """)
        with self.assertRaises(sqlite3.IntegrityError):
            self.add()
        self.assertEqual(self.library.list_references(), [])
        with closing(sqlite3.connect(self.library.db_path)) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM external_reference_points").fetchone()[0], 0)

    def test_older_personal_database_remains_unchanged(self):
        database = self.folder / "existing.db"
        storage = TelemetryStorage(database)
        personal = {"session_id": "test", "track_name": "Circuit / GP", "car_model": "Car GT3",
                    "lap_number": 2, "lap_time": 91, "track_temp": 30, "air_temp": 25,
                    "points": points(91), "lap_time_source": "measured"}
        identifier = storage.save_lap(**personal)
        before = storage.find_benchmark("Circuit / GP", "Car GT3", 30)
        library = ExternalReferenceLibrary(database)
        library.import_csv(*self.files())
        self.assertEqual(storage.find_benchmark("Circuit / GP", "Car GT3", 30), before)
        self.assertEqual(storage.list_laps()[0]["id"], identifier)
        self.assertEqual(len(storage.list_laps()), 1)

    def test_paths_reject_outside_before_access_and_junction_escape(self):
        with self.assertRaisesRegex(ValueError, "项目目录"):
            local_path(PROJECT.parent / "forbidden.csv")
        with self.assertRaisesRegex(ValueError, "项目目录"):
            local_path("../forbidden.csv")
        with patch("reference_library.Path.resolve", return_value=PROJECT.parent / "junction-target"):
            with self.assertRaisesRegex(ValueError, "项目目录"):
                local_path(self.folder / "junction.csv")

    def test_bad_reference_identifiers_are_rejected(self):
        for identifier in (True, 0, -1, "personal:1", "external:-1", "x", 1.1):
            with self.subTest(identifier=identifier), self.assertRaises(ValueError):
                self.library.get_reference(identifier)


if __name__ == "__main__":
    unittest.main()
