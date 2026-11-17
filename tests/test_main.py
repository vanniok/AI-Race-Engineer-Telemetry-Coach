# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
"""End-to-end offline pipeline and CLI boundaries, with project-local files."""
from contextlib import redirect_stderr
import io
from pathlib import Path
import tempfile
import unittest

from main import PROJECT_DIR, main, project_path, run_demo
from storage import TelemetryStorage


class MainTests(unittest.TestCase):
    def test_paths_are_project_relative_and_escape_is_rejected(self):
        self.assertEqual(project_path("work/example.db"), PROJECT_DIR / "work" / "example.db")
        with self.assertRaises(ValueError):
            project_path("../outside.db")

    def test_invalid_polling_and_duration_rejected_before_startup(self):
        for args in (["--hz", "nan"], ["--hz", "0"], ["--coach-hz", "inf"],
                     ["--duration", "-1"], ["--demo-laps", "0"],
                     ["--min-coaching-speed", "-1"], ["--min-coaching-speed", "nan"],
                     ["--max-speed-deficit", "5"], ["--max-speed-deficit", "inf"]):
            with self.subTest(args=args), redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as error:
                    main(args)
                self.assertEqual(error.exception.code, 2)

    def test_demo_stores_only_complete_laps_with_valid_profiles(self):
        (PROJECT_DIR / "work").mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=PROJECT_DIR / "work") as folder:
            db = Path(folder) / "demo.db"
            self.assertEqual(run_demo(db, laps=3), 0)
            storage = TelemetryStorage(db)
            laps = storage.list_laps()
            self.assertEqual(len(laps), 3)
            self.assertEqual([lap["lap_number"] for lap in laps], [1, 2, 3])
            reference = storage.find_benchmark("DEMO Circuit", "DEMO Car", 30)
            self.assertAlmostEqual(reference["lap_time"], 90, places=5)
            self.assertEqual(reference["points"][0]["distance_pct"], 0)
            self.assertEqual(reference["points"][-1]["distance_pct"], 1)
            self.assertIsNone(storage.find_benchmark("DEMO Circuit", "DEMO Car", 33))


if __name__ == "__main__":
    unittest.main()
