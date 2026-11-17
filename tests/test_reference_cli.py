# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
"""Offline reference commands with only project-local temporary databases."""
from contextlib import redirect_stdout
import csv
from datetime import datetime, timezone
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import reference_cli
from reference_library import ExternalReferenceLibrary
from storage import TelemetryStorage


class ReferenceCLITests(unittest.TestCase):
    def setUp(self):
        (reference_cli.PROJECT_DIR / "work").mkdir(exist_ok=True)
        temporary = tempfile.TemporaryDirectory(dir=reference_cli.PROJECT_DIR / "work")
        self.addCleanup(temporary.cleanup)
        self.folder = Path(temporary.name)
        self.db = self.folder / "cli.db"

    def make_input(self):
        csv_path = self.folder / "reference.csv"
        metadata_path = self.folder / "reference.json"
        points = reference_cli._synthetic_points(0)
        metadata = {
            "source_name": "CLI synthetic fixture", "recorded_at": datetime.now(timezone.utc).isoformat(),
            "track_name": "Fixture Circuit / Short", "car_model": "Fixture Car",
            "lap_time": points[-1]["elapsed_time"], "track_temp": 30.0,
            "status": "review_only", "conditions": {"surface": "unknown", "comparable": False},
            "units": dict(reference_cli.CANONICAL_UNITS),
        }
        with csv_path.open("w", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=reference_cli.CHANNELS)
            writer.writeheader()
            writer.writerows(points)
        metadata_path.write_text(json.dumps(metadata), encoding="utf-8")
        return csv_path, metadata_path

    def make_local_input(self, game_id="iracing"):
        from local_telemetry_csv import encode_local_csv
        csv_path, metadata_path = self.make_input()
        metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
        metadata.update(game_id=game_id, complete=True, valid=True,
                        record_type="completed_lap", customer_id="a" * 32, source_lap_id=1)
        csv_path.write_bytes(encode_local_csv(csv_path.read_bytes(), metadata))
        return csv_path

    def test_import_list_and_repeat_import_preserve_source(self):
        csv_path = self.make_local_input()
        with redirect_stdout(io.StringIO()) as output:
            for _ in range(2):
                self.assertEqual(reference_cli.main([
                    "--db", str(self.db), "import", str(csv_path),
                ]), 0)
            self.assertEqual(reference_cli.main(["--db", str(self.db), "list"]), 0)
        self.assertIn("external:1", output.getvalue())
        self.assertIn("review_only", output.getvalue())
        self.assertIn("CLI synthetic fixture", output.getvalue())
        self.assertEqual(len(ExternalReferenceLibrary(self.db).list_references()), 1)
        self.assertEqual(TelemetryStorage(self.db).list_laps(), [])

    def test_ac_cli_import_uses_its_selected_game_database(self):
        csv_path = self.make_local_input("ac")
        with patch("reference_cli.prepare_game_database", return_value=self.db) as prepare, \
                patch("reference_cli.CustomerProfileStore", return_value=Mock(
                    current_customer=lambda: {"legacy": True})), \
                redirect_stdout(io.StringIO()):
            self.assertEqual(reference_cli.main([
                "--game", "ac", "import", str(csv_path),
            ]), 0)
        prepare.assert_called_once_with("ac")
        imported = ExternalReferenceLibrary(self.db, game_id="ac").list_references()
        self.assertEqual(imported[0]["game_id"], "ac")

    def test_interactive_import_accepts_quoted_project_paths(self):
        csv_path = self.make_local_input()
        with patch("builtins.input", side_effect=[f'"{csv_path}"']) as prompt, \
                redirect_stdout(io.StringIO()) as output:
            self.assertEqual(reference_cli.main(["--db", str(self.db), "import"]), 0)
        prompt.assert_called_once()
        self.assertIn("imports", output.getvalue())
        self.assertEqual(len(ExternalReferenceLibrary(self.db).list_references()), 1)

    def test_path_escape_rejected_before_opening_database(self):
        outside = reference_cli.PROJECT_DIR.parent / "outside.csv"
        with patch("reference_cli.ExternalReferenceLibrary") as constructor, \
                self.assertLogs("reference_cli", level="ERROR"):
            self.assertEqual(reference_cli.main([
                "--db", str(self.db), "import", str(outside),
            ]), 1)
        constructor.assert_not_called()
        self.assertFalse(self.db.exists())

    def test_output_escape_rejected_before_database_access(self):
        outside = reference_cli.PROJECT_DIR.parent / "outside-reviews"
        with patch("reference_cli.TelemetryStorage") as constructor, \
                self.assertLogs("reference_cli", level="ERROR"):
            self.assertEqual(reference_cli.main([
                "--db", str(self.db), "review", "1", "--output-dir", str(outside),
            ]), 1)
        constructor.assert_not_called()
        self.assertFalse(self.db.exists())

    def test_invalid_reference_is_rejected_before_database_access(self):
        for identifier in ("0", "-1", "external:0", "external:x", "x"):
            with self.subTest(identifier=identifier), patch("reference_cli.TelemetryStorage") as constructor, \
                    self.assertLogs("reference_cli", level="ERROR"):
                self.assertEqual(reference_cli.main([
                    "--db", str(self.db), "review", "1", "--reference", identifier,
                ]), 1)
            constructor.assert_not_called()

    def test_cancelled_interactive_import_creates_no_database(self):
        with patch("builtins.input", side_effect=EOFError), redirect_stdout(io.StringIO()) as output:
            self.assertEqual(reference_cli.main(["--db", str(self.db), "import"]), 1)
        self.assertFalse(self.db.exists())
        self.assertIn("已取消", output.getvalue())

    def test_disable_preserves_review_data_and_reimport_does_not_reactivate(self):
        csv_path, metadata_path = self.make_input()
        metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
        metadata.update(status="active", conditions={"surface": "dry", "comparable": True})
        metadata_path.write_text(json.dumps(metadata), encoding="utf-8")
        library = ExternalReferenceLibrary(self.db)
        imported = library.import_csv(csv_path, metadata_path)
        self.assertEqual(imported["status"], "active")
        with redirect_stdout(io.StringIO()) as output:
            for _ in range(2):
                self.assertEqual(reference_cli.main([
                    "--db", str(self.db), "disable", imported["id"],
                ]), 0)
        self.assertIn("15 秒", output.getvalue())
        self.assertIn("过线", output.getvalue())
        disabled = library.get_reference(imported["id"])
        self.assertEqual(disabled["status"], "review_only")
        self.assertTrue(disabled["points"])
        self.assertEqual(library.import_csv(csv_path, metadata_path)["status"], "review_only")
        self.assertIsNone(library.find_reference(metadata["track_name"], metadata["car_model"], 30.0))

    def test_disable_missing_external_reference_reports_error(self):
        with self.assertLogs("reference_cli", level="ERROR") as logs:
            self.assertEqual(reference_cli.main(["--db", str(self.db), "disable", "external:999"]), 1)
        self.assertIn("没有找到", "\n".join(logs.output))

    def test_disable_cannot_address_personal_laps(self):
        with patch("reference_cli.ExternalReferenceLibrary") as constructor, \
                self.assertLogs("reference_cli", level="ERROR"):
            self.assertEqual(reference_cli.main(["--db", str(self.db), "disable", "1"]), 1)
        constructor.assert_not_called()
        self.assertFalse(self.db.exists())

    def test_no_personal_laps_explains_review_cannot_run(self):
        with self.assertLogs("reference_cli", level="ERROR") as logs:
            self.assertEqual(reference_cli.main(["--db", str(self.db), "review"]), 1)
        self.assertIn("还没有保存个人完整圈", "\n".join(logs.output))

    def test_demo_runs_full_import_selection_review_without_sdk_or_audio(self):
        with patch("telemetry_reader.TelemetryReader") as sdk, \
                patch("coach_engine.CoachEngine") as coach, redirect_stdout(io.StringIO()) as output:
            result = reference_cli.run_reference_demo(self.folder / "demo")
        sdk.assert_not_called()
        coach.assert_not_called()
        self.assertEqual(len(TelemetryStorage(result["db_path"]).list_laps()), 2)
        self.assertEqual(len(ExternalReferenceLibrary(result["db_path"]).list_references()), 1)
        self.assertTrue(result["report"]["corners"])
        self.assertTrue(result["json_path"].is_file())
        self.assertTrue(result["markdown_path"].is_file())
        self.assertIn("合成数据", output.getvalue())
        self.assertEqual(json.loads(result["json_path"].read_text(encoding="utf-8"))["reference"]["id"],
                         result["reference_id"])
        cli_output = self.folder / "manual-reviews"
        with redirect_stdout(io.StringIO()):
            self.assertEqual(reference_cli.main([
                "--db", str(result["db_path"]), "review", str(result["personal_lap_ids"][-1]),
                "--reference", result["reference_id"], "--output-dir", str(cli_output),
            ]), 0)
        self.assertEqual(len(list(cli_output.glob("*.json"))), 1)
        with self.assertLogs("reference_cli", level="ERROR") as logs:
            self.assertEqual(reference_cli.main([
                "--db", str(result["db_path"]), "review", str(result["personal_lap_ids"][-1]),
                "--reference", str(result["personal_lap_ids"][-1]),
                "--output-dir", str(cli_output),
            ]), 1)
        self.assertIn("自身", "\n".join(logs.output))
        self.assertEqual(len(list(cli_output.glob("*.json"))), 1)
        with patch("builtins.input", return_value=""), redirect_stdout(io.StringIO()):
            self.assertEqual(reference_cli.main([
                "--db", str(result["db_path"]), "review", "--output-dir", str(cli_output),
            ]), 0)
        self.assertEqual(len(list(cli_output.glob("*.json"))), 2)

    def test_demo_repeated_runs_are_separate(self):
        with redirect_stdout(io.StringIO()):
            first = reference_cli.run_reference_demo(self.folder / "demo")
            second = reference_cli.run_reference_demo(self.folder / "demo")
        self.assertNotEqual(first["db_path"], second["db_path"])
        self.assertTrue(first["db_path"].is_file())
        self.assertTrue(second["db_path"].is_file())


if __name__ == "__main__":
    unittest.main()
