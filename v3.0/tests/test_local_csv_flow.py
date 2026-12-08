# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
"""Stage-two end-to-end synthetic customer exports/imports, without games/audio."""
from pathlib import Path
import unittest

from local_telemetry_csv import decode_local_csv
import tests.test_customer_record_flow as record_fixtures


class LocalCsvFlowTests(unittest.TestCase):
    setUp = record_fixtures.CustomerRecordFlowTests.setUp
    controller = record_fixtures.CustomerRecordFlowTests.controller
    save = record_fixtures.CustomerRecordFlowTests.save


    def test_automatic_best_and_manual_export_share_format_and_resume(self):
        first = self.controller()
        owner = first.create_customer("本机车手", "车手")
        fast = self.save(first, 88)
        self.save(first, 92)
        history = first.get_history()
        best = history["bests"][0]["export"]
        manual = first.export_lap(fast)
        self.assertEqual(decode_local_csv(Path(best["csv"]).read_bytes()),
                         decode_local_csv(Path(manual["csv"]).read_bytes()))
        first.update_customer("改名车手", "")
        resumed = self.controller()
        self.assertEqual(resumed.current_customer()["id"], owner["id"])
        self.assertEqual(resumed.get_history()["bests"][0]["export"]["csv"], best["csv"])
        self.assertEqual(len(resumed.get_laps()), 2)


if __name__ == "__main__":
    unittest.main()
