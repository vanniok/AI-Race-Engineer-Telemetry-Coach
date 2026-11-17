# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
"""Stage-two end-to-end synthetic customer exports/imports, without games/audio."""
from pathlib import Path
import unittest
from unittest.mock import patch

from customer_profiles import CustomerProfileStore
from local_telemetry_csv import decode_local_csv
import reference_cli
from reference_library import ExternalReferenceLibrary
import tests.test_customer_record_flow as record_fixtures


class LocalCsvFlowTests(unittest.TestCase):
    setUp = record_fixtures.CustomerRecordFlowTests.setUp
    controller = record_fixtures.CustomerRecordFlowTests.controller
    save = record_fixtures.CustomerRecordFlowTests.save

    def test_manual_export_import_into_another_customer_keeps_source_and_target_separate(self):
        value = self.controller()
        source = value.create_customer("来源车手", "阿源")
        value.select_game("ac")
        number = self.save(value)
        original = value._storage().get_lap(number)
        first = value.export_lap(number)
        second = value.export_lap(number)
        self.assertIsNone(first["metadata"])
        self.assertFalse(Path(first["csv"]).with_suffix(".json").exists())
        points, metadata = decode_local_csv(Path(first["csv"]).read_bytes())
        self.assertEqual(metadata["customer_id"], source["id"])
        self.assertTrue(metadata["complete"] and metadata["valid"])
        self.assertTrue(points.startswith(b"elapsed_time,distance_pct"))
        target = value.create_customer("接收车手", "阿收")
        result = value.import_reference(first["csv"], expected_customer_id=target["id"], expected_game_id="ac")
        again = value.import_reference(second["csv"])
        self.assertEqual(result["id"], again["id"])
        self.assertEqual(result["status"], "review_only")
        self.assertEqual(result["customer_id"], source["id"])  # Source provenance only.
        self.assertEqual(value.current_customer()["id"], target["id"])
        self.assertEqual(value.get_laps(), [])  # Import is not a target personal lap.
        self.assertEqual(len(value.list_references()), 1)
        value.select_customer(source["id"])
        self.assertEqual(value._storage().get_lap(number), original)
        self.assertEqual(value.list_references(), [])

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

    def test_wrong_game_and_stale_customer_context_cannot_import(self):
        value = self.controller()
        old = value.create_customer("甲", "")
        number = self.save(value)
        exported = value.export_lap(number)["csv"]
        value.select_game("ac")
        with self.assertRaisesRegex(ValueError, "游戏"):
            value.import_reference(exported)
        self.assertEqual(value.list_references(), [])
        value.create_customer("乙", "")
        with self.assertRaisesRegex(ValueError, "切换"):
            value.import_reference(exported, expected_customer_id=old["id"], expected_game_id="iracing")
        self.assertEqual(value.list_references(), [])

    def test_score_table_and_legacy_plain_csv_are_rejected_without_inserting(self):
        value = self.controller()
        value.create_customer("测试车手", "")
        score = self.folder / "score.csv"
        score.write_text("LAP;TYRES;LAPTIME;VALIDITY;SPLIT1;SPLIT2;SPLIT3\n1;S;90;1;30;30;30\n",
                         encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "成绩|逐点"):
            value.import_reference(score)
        plain = self.folder / "old.csv"
        plain.write_text("elapsed_time,distance_pct,speed,throttle,brake,steering\n0,0,100,1,0,0\n",
                         encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "重新导出|旧|格式"):
            value.import_reference(plain)
        self.assertEqual(value.list_references(), [])

    def test_cli_default_follows_current_customer_without_migrating_legacy(self):
        with patch("reference_cli.PROJECT_DIR", self.folder):
            store = CustomerProfileStore(self.folder / "data/customer_profiles.json")
            customer = store.create_customer("命令行车手", "")
            with patch("reference_cli.prepare_game_database", side_effect=AssertionError("legacy copied")):
                result = reference_cli._default_database("ac")
            self.assertEqual(result, self.folder / "data/customers" / customer["id"] / "ac/telemetry.db")
        self.assertFalse(result.exists())


if __name__ == "__main__":
    unittest.main()
