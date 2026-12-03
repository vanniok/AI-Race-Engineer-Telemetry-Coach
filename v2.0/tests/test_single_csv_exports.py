# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
"""Synthetic single-file exports, legacy preservation and atomic failure paths."""
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from lap_records import LapRecordService
from local_telemetry_csv import FORMAT_VERSION, decode_local_csv, encode_local_csv
from storage import TelemetryStorage
from tests.test_lap_records_service import CUSTOMER_A, CUSTOMER_B, record


PROJECT = Path(__file__).resolve().parents[1]


class SingleCsvExportTests(unittest.TestCase):
    def setUp(self):
        work = PROJECT / "work" / "single_csv_export_tests"
        work.mkdir(parents=True, exist_ok=True)
        temporary = tempfile.TemporaryDirectory(dir=work)
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.storage = TelemetryStorage(self.root / "customers" / CUSTOMER_A / "ac" / "telemetry.db", game_id="ac")
        self.service = LapRecordService(self.storage, CUSTOMER_A)

    def save(self, duration=90., *, wetness=1):
        return self.storage.save_lap(**record(duration, wetness=wetness))

    def read(self, result):
        return decode_local_csv(Path(result["csv"]).read_bytes())

    def test_manual_export_is_one_self_describing_file_and_preserves_saved_lap(self):
        identifier = self.save(wetness=None)
        original = deepcopy(self.storage.get_lap(identifier))
        result = self.service.export_lap(identifier)
        self.assertIsNone(result["metadata"])
        self.assertEqual(result["format_version"], FORMAT_VERSION)
        files = list(Path(result["csv"]).parent.iterdir())
        self.assertEqual(files, [Path(result["csv"])])
        body, metadata = self.read(result)
        self.assertTrue(body.startswith(b"elapsed_time,distance_pct,speed,throttle,brake,steering\n"))
        self.assertTrue(metadata["valid"])
        self.assertTrue(metadata["complete"])
        self.assertEqual(metadata["customer_id"], CUSTOMER_A)
        self.assertEqual(metadata["source_lap_id"], identifier)
        self.assertEqual(metadata["status"], "review_only")
        self.assertEqual(metadata["conditions"], {"surface": "unknown", "comparable": False})
        self.assertEqual(self.storage.get_lap(identifier), original)

    def test_manual_and_automatic_best_share_the_same_format(self):
        identifier = self.save()
        manual = self.service.export_lap(identifier)
        best = self.service.ensure_best(identifier)
        self.assertEqual(self.read(manual), self.read(best))
        best_folder = Path(best["csv"]).parent
        self.assertEqual(sorted(path.suffix for path in best_folder.iterdir()), [".csv", ".json"])
        self.assertTrue((best_folder / "best.json").is_file())
        self.assertFalse(Path(best["csv"]).with_suffix(".json").exists())
        index = json.loads((best_folder / "best.json").read_text(encoding="utf-8"))
        self.assertEqual(index["csv_sha256"], hashlib.sha256(Path(best["csv"]).read_bytes()).hexdigest())
        self.assertNotIn("metadata_relative", index)

    def test_existing_best_is_reused_after_restart_without_new_write(self):
        identifier = self.save()
        initial = self.service.ensure_best(identifier)
        folder = Path(initial["csv"]).parent
        before = {path.name: (path.stat().st_mtime_ns, path.read_bytes()) for path in folder.iterdir()}
        reopened = LapRecordService(TelemetryStorage(self.storage.db_path, game_id="ac"), CUSTOMER_A)
        with patch.object(reopened, "_publish", side_effect=AssertionError("unexpected re-export")):
            self.assertEqual(reopened.ensure_best(identifier), initial)
            self.assertEqual(reopened.history()["bests"][0]["export"], initial)
        self.assertEqual({path.name: (path.stat().st_mtime_ns, path.read_bytes()) for path in folder.iterdir()}, before)

    def test_dry_and_wet_best_exports_stay_independent(self):
        dry = self.save()
        self.save(92., wetness=2)
        original_publish = self.service._publish

        def publish_while_a_faster_wet_lap_is_saved(*args, **kwargs):
            result = original_publish(*args, **kwargs)
            self.save(85., wetness=7)
            return result

        with patch.object(self.service, "_publish", side_effect=publish_while_a_faster_wet_lap_is_saved):
            dry_export = self.service.ensure_best(dry)
        exports = {item["surface"]: item for item in self.service.ensure_bests()}
        self.assertEqual(exports["dry"], dry_export)
        dry_path = Path(dry_export["csv"])
        wet_export = exports["wet"]
        wet_path = Path(wet_export["csv"])
        self.assertNotEqual(dry_path.parent, wet_path.parent)
        for surface, export in exports.items():
            _, metadata = self.read(export)
            self.assertEqual(metadata["conditions"], {"surface": surface, "comparable": False})
        self.assertEqual(self.read(wet_export)[1]["lap_time"], 85.)

        wet_before = wet_path.read_bytes()
        faster_dry = self.service.ensure_best(self.save(87.))
        self.assertEqual(Path(faster_dry["csv"]).parent, dry_path.parent)
        self.assertFalse(dry_path.exists())
        self.assertEqual(wet_path.read_bytes(), wet_before)
        self.assertEqual(self.service.ensure_best(wet_export["lap_id"]), wet_export)

    def test_legacy_best_cache_stays_intact_when_surface_best_changes(self):
        identifier = self.save()
        saved = self.storage.get_lap(identifier)
        old_key = json.dumps(["ac", saved["track_name"], saved["car_model"]],
                             ensure_ascii=False, separators=(",", ":"))
        old_hash = hashlib.sha256(old_key.encode("utf-8")).hexdigest()[:24]
        folder = self.storage.db_path.parent / "exports/best" / old_hash
        folder.mkdir(parents=True)
        csv_path, json_path = folder / f"lap_{identifier}_legacy.csv", folder / f"lap_{identifier}_legacy.json"
        body = self.service._points_csv(saved["points"])
        metadata = self.service._metadata(saved, complete=True)
        (folder / f"lap_{identifier}_v1.csv").write_bytes(encode_local_csv(body, metadata))
        metadata.pop("valid")  # Reproduce an actual pre-stage-two complete pair.
        metadata["export_info"] = {"csv_filename": csv_path.name, "csv_sha256": hashlib.sha256(body).hexdigest()}
        csv_path.write_bytes(body)
        json_path.write_text(json.dumps(metadata), encoding="utf-8")
        index = {"customer_id": CUSTOMER_A, "game_id": "ac", "lap_id": identifier, "complete": True,
                 "csv_relative": str(csv_path.relative_to(self.service.root)),
                 "metadata_relative": str(json_path.relative_to(self.service.root))}
        (folder / "best.json").write_text(json.dumps(index), encoding="utf-8")
        original = {path.name: path.read_bytes() for path in folder.iterdir()}
        new = self.service.ensure_best(identifier)
        self.assertNotEqual(Path(new["csv"]).parent, folder)
        self.assertIsNone(new["metadata"])
        self.read(new)
        faster = self.save(87.)
        self.service.ensure_best(faster)
        self.assertEqual({path.name: path.read_bytes() for path in folder.iterdir()}, original)
        self.assertEqual(len(self.storage.list_laps()), 2)

    def test_new_best_pruning_keeps_foreign_and_unknown_files(self):
        first = self.save()
        original = self.service.ensure_best(first)
        folder = Path(original["csv"]).parent
        body, metadata = self.read(original)
        preserved = []
        for suffix, change in (("c", {"customer_id": CUSTOMER_B}),
                               ("l", {"track_name": "Other Track / layout"}),
                               ("s", {"conditions": {"surface": "wet", "comparable": False}})):
            target = folder / f"lap_{first}_{suffix}.csv"
            target.write_bytes(encode_local_csv(body, {**metadata, **change}))
            preserved.append((target, target.read_bytes()))
        broken = folder / f"lap_{first}_unknown.csv"
        broken.write_bytes(b"unknown legacy or damaged data")
        preserved.append((broken, broken.read_bytes()))
        newest = self.service.ensure_best(self.save(80.))
        self.assertFalse(Path(original["csv"]).exists())
        self.assertTrue(Path(newest["csv"]).exists())
        for path, raw in preserved:
            self.assertEqual(path.read_bytes(), raw)

    def test_atomic_csv_replace_failure_does_not_leave_half_export(self):
        identifier = self.save()
        with patch("lap_records.os.replace", side_effect=OSError("synthetic replace error")):
            with self.assertRaises(OSError):
                self.service.export_lap(identifier)
        exports = self.storage.db_path.parent / "exports"
        self.assertEqual([path for path in exports.rglob("*") if path.is_file()], [])
        self.assertEqual(len(self.storage.list_laps()), 1)

    def test_best_index_failure_preserves_old_pointer_and_removes_only_new_csv(self):
        initial = self.service.ensure_best(self.save())
        folder = Path(initial["csv"]).parent
        index = folder / "best.json"
        before_index, before_csv = index.read_bytes(), Path(initial["csv"]).read_bytes()
        faster = self.save(80.)
        with patch.object(self.service, "_atomic_json", side_effect=OSError("synthetic index error")):
            with self.assertRaises(OSError):
                self.service.ensure_best(faster)
        self.assertEqual(index.read_bytes(), before_index)
        self.assertEqual(Path(initial["csv"]).read_bytes(), before_csv)
        self.assertEqual(list(folder.glob("*.csv")), [Path(initial["csv"])])
        self.assertEqual(len(self.storage.list_laps()), 2)
        self.assertEqual(self.service.ensure_best(faster)["lap_id"], faster)

    def test_fragment_stays_incomplete_legacy_pair_and_does_not_get_valid_marker(self):
        fragment = {**record(), "customer_id": CUSTOMER_A}
        result = self.service.write_fragment(fragment)
        self.assertFalse(result["complete"])
        self.assertTrue(Path(result["metadata"]).is_file())
        self.assertTrue(Path(result["csv"]).read_text(encoding="utf-8-sig").startswith("elapsed_time,"))
        metadata = json.loads(Path(result["metadata"]).read_text(encoding="utf-8"))
        self.assertFalse(metadata["complete"])
        self.assertNotIn("valid", metadata)
        self.assertEqual(metadata["record_type"], "practice_fragment")
        with self.assertRaises(ValueError):
            decode_local_csv(Path(result["csv"]).read_bytes())
        self.assertEqual(self.storage.list_laps(), [])

    def test_tampered_best_is_not_reused_and_can_be_reexported_from_saved_lap(self):
        identifier = self.save()
        first = self.service.ensure_best(identifier)
        target = Path(first["csv"])
        target.write_bytes(target.read_bytes() + b"tampered")
        self.assertIsNone(self.service.history()["bests"][0]["export"])
        repaired = self.service.ensure_best(identifier)
        self.assertNotEqual(repaired["csv"], first["csv"])
        self.read(repaired)
        self.assertEqual(len(self.storage.list_laps()), 1)

    def test_best_cache_rejects_mismatched_surface_even_when_hash_matches(self):
        identifier = self.save()
        dry = self.service.ensure_best(identifier)
        body, metadata = self.read(dry)
        metadata["conditions"]["surface"] = "wet"
        target = Path(dry["csv"])
        changed_csv = encode_local_csv(body, metadata)
        target.write_bytes(changed_csv)
        index_path = target.parent / "best.json"
        index = json.loads(index_path.read_text(encoding="utf-8"))
        index["csv_sha256"] = hashlib.sha256(changed_csv).hexdigest()
        index_path.write_text(json.dumps(index), encoding="utf-8")

        self.assertIsNone(self.service.history()["bests"][0]["export"])
        repaired = self.service.ensure_best(identifier)
        self.assertEqual(self.read(repaired)[1]["conditions"]["surface"], "dry")
        self.assertEqual(target.read_bytes(), changed_csv)


if __name__ == "__main__":
    unittest.main()
