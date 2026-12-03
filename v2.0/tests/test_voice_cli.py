# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
"""The voice-only test must not open a telemetry connection or database."""
from contextlib import redirect_stderr
import io
import unittest
from unittest.mock import patch

import main


class VoiceCliTests(unittest.TestCase):
    def test_voice_only_mode_skips_sdk_and_database(self):
        with (patch("main.run_voice_test", return_value=0) as voice,
              patch("main.TelemetryStorage") as storage,
              patch("ac_reader.ACTelemetryReader") as reader,
              patch("main.project_path") as path):
            self.assertEqual(main.main(["--test-voice"]), 0)
        voice.assert_called_once_with()
        storage.assert_not_called()
        reader.assert_not_called()
        path.assert_not_called()

    def test_voice_test_failure_code_is_preserved(self):
        with patch("main.run_voice_test", return_value=1):
            self.assertEqual(main.main(["--test-voice"]), 1)

    def test_conflicting_voice_modes_are_rejected(self):
        for args in (["--test-voice", "--demo"], ["--test-voice", "--no-voice"]):
            with self.subTest(args=args), redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as error:
                    main.main(args)
                self.assertEqual(error.exception.code, 2)


if __name__ == "__main__":
    unittest.main()
