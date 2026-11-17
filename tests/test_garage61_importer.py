# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
"""Full reference flow with fake authorized downloads; no API, token or game use."""
from copy import deepcopy
import csv
import io
import json
from pathlib import Path
import tempfile
import unittest

from game_profiles import PROJECT_DIR
from garage61_importer import import_garage61_lap, CHANNELS, CANONICAL_UNITS
from reference_library import ExternalReferenceLibrary
from storage import TelemetryStorage


class FakeGateway:
    def __init__(self):
        self.source = {"id": "test-lap", "car": {"id": 194, "name": "Synthetic Car", "platform": "iracing"},
                       "track": {"id": 153, "name": "Synthetic Track", "variant": "Indy", "platform": "iracing"},
                       "startTime": "2026-10-27T12:00:00Z", "lapTime": 90.0, "clean": True,
                       "incomplete": False, "missing": False, "discontinuity": False,
                       "offtrack": False, "pitlane": False, "pitIn": False, "pitOut": False,
                       "trackTemp": 30, "airTemp": 24, "trackWetness": 0}
        handle = io.StringIO(newline="")
        writer = csv.DictWriter(handle, fieldnames=CHANNELS)
        writer.writeheader()
        for index in range(301):
            writer.writerow(dict(zip(CHANNELS, (index * .3 + 100, index / 300, 150, .7, .1, .05))))
        self.content = handle.getvalue().encode()
        self.calls = 0

    def get_lap(self, lap_id):
        self.calls += 1
        return deepcopy(self.source)

    def download_lap(self, lap_id):
        self.calls += 1
        return self.content


class ImporterTests(unittest.TestCase):
    def setUp(self):
        (PROJECT_DIR / "work").mkdir(exist_ok=True)
        self.folder = tempfile.TemporaryDirectory(dir=PROJECT_DIR / "work")
        self.addCleanup(self.folder.cleanup)
        self.storage = TelemetryStorage(Path(self.folder.name) / "iracing.db")
        self.gateway = FakeGateway()
        self.columns = {field: field for field in CHANNELS}

    def run_import(self, **overrides):
        args = dict(car_model="local_car", track_name="local_track / Indy")
        args.update(overrides)
        return import_garage61_lap(self.storage, self.gateway, "test-lap", **args)

    def test_download_requires_explicit_mapping_and_does_not_create_reference(self):
        pending = self.run_import()
        self.assertTrue(pending["requires_mapping"])
        self.assertEqual(pending["headers"], list(CHANNELS))
        self.assertEqual(len(pending["preview"]), 3)
        self.assertTrue(Path(pending["csv_path"]).is_file())
        self.assertEqual(ExternalReferenceLibrary(self.storage.db_path).list_references(), [])

    def test_explicit_mapping_imports_caches_provenance_and_is_idempotent(self):
        self.run_import()
        result = self.run_import(columns=self.columns, units=CANONICAL_UNITS)
        self.assertFalse(result["requires_mapping"])
        self.assertEqual(result["status"], "review_only")
        self.assertEqual(result["identity_mapping"]["local_car_model"], "local_car")
        self.assertEqual(result["points"][0]["elapsed_time"], 0)
        self.assertAlmostEqual(result["points"][-1]["elapsed_time"], 90)
        again = self.run_import(columns=self.columns, units=CANONICAL_UNITS)
        self.assertEqual(again["id"], result["id"])
        self.assertEqual(self.gateway.calls, 2)

    def test_enable_requires_explicit_comparability_and_valid_conditions(self):
        result = self.run_import(columns=self.columns, units=CANONICAL_UNITS)
        library = ExternalReferenceLibrary(self.storage.db_path)
        with self.assertRaises(ValueError):
            library.enable_reference(result["id"])
        self.assertTrue(library.enable_reference(result["id"], confirm_comparable=True))
        selected = library.find_reference("local_track / Indy", "local_car", 30, personal_lap_time=94)
        self.assertEqual(selected["id"], result["id"])
        self.assertTrue(library.disable_reference(result["id"]))
        self.assertIsNone(library.find_reference("local_track / Indy", "local_car", 30))

    def test_unknown_conditions_cannot_be_enabled(self):
        self.gateway.source["trackWetness"] = None
        result = self.run_import(columns=self.columns, units=CANONICAL_UNITS)
        with self.assertRaises(ValueError):
            ExternalReferenceLibrary(self.storage.db_path).enable_reference(result["id"], confirm_comparable=True)

    def test_unclean_or_mismatched_platform_is_rejected_before_download(self):
        for field in ("clean", "incomplete", "offtrack", "missing", "pitIn"):
            with self.subTest(field=field):
                source = deepcopy(self.gateway.source)
                source[field] = False if field == "clean" else True
                self.gateway.source = source
                with self.assertRaises(ValueError):
                    self.run_import()
                self.gateway = FakeGateway()
        self.gateway.source["car"]["platform"] = "ac"
        with self.assertRaises(ValueError):
            self.run_import()

    def test_cross_game_database_is_rejected(self):
        ac = TelemetryStorage(Path(self.folder.name) / "ac.db", game_id="ac")
        with self.assertRaises(ValueError):
            import_garage61_lap(ac, self.gateway, "test-lap", car_model="car", track_name="track")
        self.assertEqual(self.gateway.calls, 0)

    def test_metre_distance_requires_reliable_length_and_converts_units(self):
        rows = io.StringIO(newline="")
        writer = csv.DictWriter(rows, fieldnames=CHANNELS)
        writer.writeheader()
        for index in range(301):
            writer.writerow(dict(zip(CHANNELS, (index * 300, index * 10, 150 / 3.6, 70, 10, 10))))
        self.gateway.content = rows.getvalue().encode()
        units = {**CANONICAL_UNITS, "elapsed_time": "ms", "distance_pct": "m", "speed": "m/s",
                 "throttle": "percent", "brake": "percent", "steering": "deg"}
        with self.assertRaises(ValueError):
            self.run_import(columns=self.columns, units=units)
        result = self.run_import(columns=self.columns, units=units, track_length_m=3000)
        self.assertAlmostEqual(result["points"][-1]["distance_pct"], 1)
        self.assertAlmostEqual(result["points"][0]["speed"], 150)
        self.assertAlmostEqual(result["points"][0]["throttle"], .7)

    def test_invalid_mapping_or_incomplete_lap_never_writes_reference(self):
        with self.assertRaises(ValueError):
            self.run_import(columns={**self.columns, "speed": "missing"}, units=CANONICAL_UNITS)
        with self.assertRaises(ValueError):
            self.run_import(columns=self.columns, units={**CANONICAL_UNITS, "speed": "mph"})
        self.assertEqual(ExternalReferenceLibrary(self.storage.db_path).list_references(), [])

    def test_path_like_id_is_rejected_without_network(self):
        with self.assertRaises(ValueError):
            import_garage61_lap(self.storage, self.gateway, "../escape", car_model="car", track_name="track")
        self.assertEqual(self.gateway.calls, 0)

    def test_cache_does_not_contain_driver_identity_or_account_information(self):
        self.gateway.source["driver"] = {"displayName": "private test user", "custid": 12345}
        pending = self.run_import()
        source = Path(pending["csv_path"]).with_name("source.json").read_text(encoding="utf-8")
        self.assertNotIn("private test user", source)
        self.assertNotIn("custid", source)


if __name__ == "__main__":
    unittest.main()
