# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
"""Local customer persistence uses synthetic names and temporary files only."""
import json
from pathlib import Path
import tempfile
import unittest

from customer_profiles import CustomerProfileStore
from runtime_paths import app_root


class CustomerProfileStoreTests(unittest.TestCase):
    def setUp(self):
        work = app_root() / "work"
        work.mkdir(exist_ok=True)
        temporary = tempfile.TemporaryDirectory(dir=work)
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / "customers.json"

    def test_selected_profile_and_independent_voice_preferences_survive_restart(self):
        store = CustomerProfileStore(self.path)
        legacy = store.current_customer()
        self.assertFalse(self.path.exists())
        self.assertEqual((legacy["nickname"], legacy["address"], legacy["legacy"]), ("原有用户", "哥哥", True))
        created = store.create_customer(" 阿杰 ", "车手")
        store.update_voice(enabled=False, style="engineer", voice_id="synthetic-voice")
        resumed = CustomerProfileStore(self.path)
        self.assertEqual(resumed.current_customer()["id"], created["id"])
        self.assertEqual(resumed.current_customer()["nickname"], "阿杰")
        self.assertEqual(resumed.current_customer()["voice_id"], "synthetic-voice")
        self.assertFalse(resumed.current_customer()["voice_enabled"])
        resumed.update_voice(voice_id=None)
        resumed.update_customer("阿杰", "")
        self.assertEqual(CustomerProfileStore(self.path).current_customer()["address"], "")
        resumed.select_customer(legacy["id"])
        self.assertTrue(resumed.current_customer()["voice_enabled"])
        self.assertEqual(resumed.current_customer()["voice_style"], "friendly")
        self.assertEqual(CustomerProfileStore(self.path).current_customer()["id"], legacy["id"])

    def test_display_text_validation_and_returned_records_cannot_mutate_store(self):
        store = CustomerProfileStore(self.path)
        store.select_customer(store.current_customer()["id"])
        original = self.path.read_bytes()
        for nickname, address in (("", "哥哥"), ("人" * 25, "哥哥"), ("阿杰", "人" * 13),
                                  ("../阿杰", "哥哥"), ("阿杰", "姐\\姐"), ("阿\n杰", "哥哥"),
                                  ("阿杰", "姐\u200b姐")):
            with self.subTest(nickname=nickname, address=address), self.assertRaises(ValueError):
                store.create_customer(nickname, address)
        self.assertEqual(self.path.read_bytes(), original)
        profile = store.current_customer()
        profile["address"] = "外部修改"
        store.list_customers()[0]["nickname"] = "外部修改"
        self.assertEqual(store.current_customer()["nickname"], "原有用户")
        self.assertEqual(store.current_customer()["address"], "哥哥")

    def test_corruption_and_unsafe_ids_are_reported_without_replacing_original(self):
        store = CustomerProfileStore(self.path)
        store.select_customer(store.current_customer()["id"])
        data = json.loads(self.path.read_text(encoding="utf-8"))
        data["customers"][0]["id"] = "../outside"
        data["selected_id"] = "../outside"
        invalid_documents = ["{broken", json.dumps(data), '{"version":1,"version":1}']
        for document in invalid_documents:
            with self.subTest(document=document):
                self.path.write_text(document, encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "原文件已保留"):
                    CustomerProfileStore(self.path)
                self.assertEqual(self.path.read_text(encoding="utf-8"), document)


if __name__ == "__main__":
    unittest.main()
