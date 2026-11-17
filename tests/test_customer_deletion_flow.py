# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
"""Customer deletion integration; only disposable project-local synthetic files."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, PropertyMock, patch

from app_controller import SessionController
import customer_deletion  # Import before per-fixture root patches are applied.
from customer_profiles import CustomerProfileStore
from game_profiles import PROJECT_DIR


class CustomerDeletionFlowTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(dir=PROJECT_DIR / "work", prefix="delete-flow-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        assert self.root.resolve().is_relative_to((PROJECT_DIR / "work").resolve())
        self.path = self.root / "data/customer_profiles.json"
        for variable in ("app_controller.PROJECT_DIR", "game_profiles.PROJECT_DIR"):
            active = patch(variable, self.root)
            active.start()
            self.addCleanup(active.stop)

    def controller(self, **options):
        value = SessionController(customer_store=CustomerProfileStore(self.path),
                                  garage61=Mock(), process_probe=lambda _: False, **options)
        self.addCleanup(value.close)
        return value

    def seed(self, customer_id):
        root = self.root / "data/customers" / customer_id
        for game in ("ac", "iracing"):
            for relative in ("telemetry.db", "exports/best/reference.csv", "exports/best/reference.json",
                             "fragments/practice.csv", "reviews/report.md", "references/import.json"):
                path = root / game / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("synthetic owned data", encoding="utf-8")
        return root

    def test_selected_customer_full_deletion_switches_voice_and_survives_restart(self):
        value = self.controller()
        original = value.current_customer()
        selected = value.create_customer("待删除", "阿杰")
        value.apply_voice("engineer", None, 24)
        owned = self.seed(selected["id"])
        outcome = value.delete_customer(selected["id"])
        self.assertTrue(outcome["cleanup_complete"])
        self.assertFalse(owned.exists())
        self.assertEqual(value.current_customer()["id"], original["id"])
        self.assertEqual(value.snapshot()["voice_gain_db"], 18)
        resumed = self.controller()
        self.assertNotIn(selected["id"], {item["id"] for item in resumed.list_customers()})
        self.assertEqual(resumed.current_customer()["id"], original["id"])

    def test_noncurrent_deletion_preserves_active_customer_and_all_its_files(self):
        value = self.controller()
        target = value.create_customer("甲", "")
        target_root = self.seed(target["id"])
        active = value.create_customer("乙", "姐姐")
        active_root = self.seed(active["id"])
        value.apply_voice("friendly", None, 21)
        before = {path.relative_to(active_root): path.read_bytes() for path in active_root.rglob("*") if path.is_file()}
        outcome = value.delete_customer(target["id"])
        self.assertTrue(outcome["cleanup_complete"])
        self.assertFalse(target_root.exists())
        self.assertEqual(value.current_customer()["id"], active["id"])
        self.assertEqual(value.snapshot()["voice_gain_db"], 21)
        self.assertEqual(before, {path.relative_to(active_root): path.read_bytes() for path in active_root.rglob("*") if path.is_file()})

    def test_renamed_default_is_deletable_and_replaced_by_empty_new_identity(self):
        value = self.controller()
        original = value.current_customer()["id"]
        value.update_customer("11", "22")
        game_root = self.root / "data/ac"
        game_root.mkdir(parents=True)
        (game_root / "telemetry.db").write_bytes(b"synthetic old database")
        old_migration = self.root / "data/sim_telemetry.db"
        old_migration.write_bytes(b"synthetic migration source")
        other = value.create_customer("保留", "")
        other_root = self.seed(other["id"])
        outcome = value.delete_customer(original)
        self.assertTrue(outcome["cleanup_complete"])
        self.assertFalse(game_root.exists())
        self.assertFalse(old_migration.exists())
        self.assertTrue(other_root.is_dir())
        self.assertEqual(value.current_customer()["id"], other["id"])
        defaults = [item for item in value.list_customers() if item["legacy"]]
        self.assertEqual(len(defaults), 1)
        self.assertNotEqual(defaults[0]["id"], original)
        self.assertEqual(defaults[0]["nickname"], "原有用户")

    def test_last_default_deletion_leaves_new_empty_default_and_no_other_settings_deleted(self):
        value = self.controller()
        before = value.current_customer()["id"]
        for name in ("device_identity.json", "credentials/keep.dpapi", "cache/catalog.json"):
            path = self.root / "data" / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"synthetic device setting")
        outcome = value.delete_customer(before)
        self.assertTrue(outcome["cleanup_complete"])
        self.assertEqual(len(value.list_customers()), 1)
        self.assertNotEqual(value.current_customer()["id"], before)
        self.assertEqual(value.get_laps(), [])
        for name in ("device_identity.json", "credentials/keep.dpapi", "cache/catalog.json"):
            self.assertEqual((self.root / "data" / name).read_bytes(), b"synthetic device setting")

    def test_running_or_incomplete_shutdown_prevents_any_deletion(self):
        value = self.controller()
        target = value.create_customer("甲", "")
        owned = self.seed(target["id"])
        with patch.object(SessionController, "is_running", new_callable=PropertyMock, return_value=True):
            with self.assertRaises(ValueError):
                value.delete_customer(target["id"])
        self.assertTrue(owned.is_dir())
        value._state["shutdown_warning"] = True
        with self.assertRaisesRegex(ValueError, "后台"):
            value.delete_customer(target["id"])
        self.assertTrue(owned.is_dir())

    def test_busy_deletion_rejects_record_access_and_voice_mutation(self):
        value = self.controller()
        value._deleting_customer = True
        try:
            for action in (value.get_laps, value.get_history, lambda: value.set_voice_enabled(False), value.request_fragment):
                with self.assertRaisesRegex(ValueError, "删除"):
                    action()
        finally:
            value._deleting_customer = False


if __name__ == "__main__":
    unittest.main()
