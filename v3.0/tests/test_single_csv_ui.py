# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
"""Customer history single-lap CSV export messages."""
import unittest

from tests.test_records_ui import Widget
import tests.test_records_ui as record_fixtures


class SingleCsvExportMessageTests(unittest.TestCase):
    def test_complete_export_message_omits_metadata_and_none(self):
        fixture = record_fixtures.RecordWindowTests(methodName="test_selected_lap_export_freezes_customer_and_game")
        fixture.setUp()
        try:
            fixture.app.controller.export_lap.return_value = {"csv": "synthetic/lap.csv", "metadata": None}
            fixture.app._review_window(fixture.app.controller.history)
            # The existing UI fixture retains actual callback/identity wiring.
            table = next(widget for widget in Widget.all if widget.rows)
            table.selected = ("2",)
            table.bindings["<<TreeviewSelect>>"]()
            fixture.button("导出所选圈 CSV").options["command"]()
            texts = [widget.options["textvariable"].get() for widget in Widget.all
                     if "textvariable" in widget.options]
            text = next(value for value in texts if "单个 CSV" in value)
            self.assertIn("单个 CSV", text)
            self.assertIn("synthetic/lap.csv", text)
            self.assertNotIn("None", text)
            self.assertNotIn("配套信息", text)
        finally:
            fixture.doCleanups()


if __name__ == "__main__":
    unittest.main()
