# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
from contextlib import redirect_stdout, redirect_stderr
import io
from pathlib import Path
import tempfile
import unittest

from game_profiles import PROJECT_DIR
import review_service


class ReferenceCLITests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=PROJECT_DIR / "work")
        self.addCleanup(temp.cleanup)
        self.database = Path(temp.name) / "personal.db"

    def test_output_escape_rejected_before_database_access(self):
        with self.assertRaises(SystemExit), redirect_stderr(io.StringIO()):
            review_service.main(["--db", str(self.database), "--output-dir", "../outside"])
        self.assertFalse(self.database.exists())

    def test_invalid_reference_is_rejected_before_database_access(self):
        for value in ("0", "-1", "external:1", "invalid"):
            with self.subTest(value=value), self.assertRaises(SystemExit), redirect_stderr(io.StringIO()):
                review_service.main(["--db", str(self.database), "--reference", value])
        self.assertFalse(self.database.exists())

    def test_no_personal_laps_explains_review_cannot_run(self):
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(review_service.main(["--db", str(self.database)]), 1)
        self.assertIn("还没有保存个人完整圈", output.getvalue())
