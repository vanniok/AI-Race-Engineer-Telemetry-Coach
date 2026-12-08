# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
"""Only synthetic customer trees under project/work are moved or deleted."""
import hashlib
import json
from pathlib import Path
import stat
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from customer_deletion import CustomerDeletionError, CustomerDeletionService
from customer_profiles import CustomerProfileStore
from runtime_paths import app_root


PROJECT = app_root()


class CustomerDeletionServiceTests(unittest.TestCase):
    def setUp(self):
        work = PROJECT / "work" / "customer_delete_tests"
        work.mkdir(parents=True, exist_ok=True)
        self.temporary = tempfile.TemporaryDirectory(dir=work)
        self.root = Path(self.temporary.name) / "data"
        self.store = CustomerProfileStore(self.root / "customer_profiles.json")
        self.store.ensure_persisted()
        self.legacy = self.store.current_customer()
        self.service = CustomerDeletionService(self.root, self.store)

    def tearDown(self):
        self.temporary.cleanup()

    def put(self, relative, value=b"synthetic-record"):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(value)
        return path

    def customer_tree(self, identifier):
        paths = []
        for game in ("ac", "iracing"):
            for relative in ("telemetry.db", "telemetry.db-wal", "telemetry.db-shm",
                             "exports/best/best.csv", "exports/best/best.json",
                             "fragments/fragment.csv", "fragments/fragment.json",
                             "reviews/lap.json", "reviews/lap.md", "references/reference.csv"):
                paths.append(self.put(f"customers/{identifier}/{game}/{relative}"))
        return paths

    def protected(self):
        return [self.put("credentials/synthetic.dpapi"), self.put("device_identity.json"),
                self.put("runtime_temp/cache.bin"), self.put("logs/synthetic.log")]

    def snapshot(self, paths):
        return {str(path): hashlib.sha256(path.read_bytes()).hexdigest() for path in paths}

    def assert_preserved(self, snapshot):
        self.assertEqual(self.snapshot([Path(path) for path in snapshot]), snapshot)

    def test_normal_customer_removes_both_games_and_preferences_but_preserves_other_customers(self):
        removed = self.store.create_customer("客户甲", "甲")
        self.store.update_voice(style="engineer", gain_db=24)
        owned = self.customer_tree(removed["id"])
        other = self.store.create_customer("客户乙", "乙")
        protected = self.snapshot(self.customer_tree(other["id"]) + self.protected()
                                  + [self.put("ac/telemetry.db"), self.put("iracing/telemetry.db")])
        result = self.service.delete(removed["id"])
        self.assertTrue(result["cleanup_complete"])
        self.assertEqual(result["current"]["id"], other["id"])
        self.assertIsNone(result["error"])
        self.assertTrue(all(not path.exists() for path in owned))
        resumed = CustomerProfileStore(self.store.path)
        self.assertNotIn(removed["id"], {item["id"] for item in resumed.list_customers()})
        self.assert_preserved(protected)

    def test_deleting_selected_customer_selects_legacy_without_moving_legacy_records(self):
        customer = self.store.create_customer("甲", "甲")
        self.customer_tree(customer["id"])
        legacy_bytes = self.snapshot([self.put("ac/telemetry.db")])
        result = self.service.delete(customer["id"])
        self.assertEqual(result["current"]["id"], self.legacy["id"])
        self.assert_preserved(legacy_bytes)

    def test_deleting_only_legacy_removes_old_migration_source_and_creates_empty_new_default(self):
        self.customer_tree(self.legacy["id"])
        removed = [self.put("ac/telemetry.db"), self.put("iracing/reviews/old.md")]
        removed += [self.put("sim_telemetry.db" + suffix) for suffix in ("", "-wal", "-shm")]
        protected = self.snapshot(self.protected())
        self.store.update_voice(style="engineer", gain_db=24)
        result = self.service.delete(self.legacy["id"])
        self.assertTrue(result["cleanup_complete"])
        self.assertTrue(result["current"]["legacy"])
        self.assertNotEqual(result["current"]["id"], self.legacy["id"])
        self.assertEqual(result["current"]["voice_gain_db"], 18)
        self.assertEqual(result["current"]["voice_style"], "friendly")
        self.assertEqual(len(self.store.list_customers()), 1)
        self.assertTrue(all(not path.exists() for path in removed))
        self.assertFalse((self.root / "customers" / self.legacy["id"]).exists())
        self.assert_preserved(protected)

    def test_deleting_nonselected_legacy_does_not_change_selected_customer(self):
        customer = self.store.create_customer("甲", "甲")
        protected = self.snapshot(self.customer_tree(customer["id"]))
        self.put("ac/telemetry.db")
        result = self.service.delete(self.legacy["id"])
        self.assertEqual(result["current"]["id"], customer["id"])
        defaults = [row for row in self.store.list_customers() if row["legacy"]]
        self.assertEqual(len(defaults), 1)
        self.assertNotEqual(defaults[0]["id"], self.legacy["id"])
        self.assert_preserved(protected)

    def test_profile_json_failure_restores_every_file_and_profile(self):
        customer = self.store.create_customer("甲", "甲")
        before = self.snapshot(self.customer_tree(customer["id"]) + self.protected() + [self.store.path])
        with patch.object(self.store, "_write", side_effect=OSError("synthetic profile write failure")):
            with self.assertRaises(CustomerDeletionError) as caught:
                self.service.delete(customer["id"])
        self.assertTrue(caught.exception.rollback_complete)
        self.assertIsNone(caught.exception.pending_directory)
        self.assert_preserved(before)
        self.assertEqual(self.store.current_customer()["id"], customer["id"])
        self.assertEqual(list((self.root / ".customer_delete_pending").iterdir()), [])

    def test_second_move_failure_rolls_back_first_game_before_changing_profile_json(self):
        before = self.snapshot([self.put("ac/telemetry.db"), self.put("iracing/telemetry.db"),
                                self.put("sim_telemetry.db"), self.store.path])
        original = self.service._move

        def fail_second(source, destination, kind):
            if source == self.root / "iracing":
                raise OSError("synthetic second move failure")
            return original(source, destination, kind)

        with patch.object(self.service, "_move", side_effect=fail_second):
            with self.assertRaises(CustomerDeletionError) as caught:
                self.service.delete(self.legacy["id"])
        self.assertTrue(caught.exception.rollback_complete)
        self.assert_preserved(before)

    def test_initial_manifest_failure_leaves_data_and_profile_intact(self):
        customer = self.store.create_customer("甲", "甲")
        before = self.snapshot(self.customer_tree(customer["id"]) + [self.store.path])
        with patch.object(self.service, "_write_manifest", side_effect=OSError("synthetic manifest write failure")):
            with self.assertRaises(CustomerDeletionError) as caught:
                self.service.delete(customer["id"])
        self.assertTrue(caught.exception.rollback_complete)
        self.assert_preserved(before)

    def test_cleanup_failure_is_reported_and_committed_pending_can_be_retried_after_restart(self):
        customer = self.store.create_customer("甲", "甲")
        self.customer_tree(customer["id"])
        protected = self.snapshot(self.protected())
        with patch.object(self.service, "_remove_owned", side_effect=PermissionError("synthetic busy file")):
            result = self.service.delete(customer["id"])
        self.assertFalse(result["cleanup_complete"])
        self.assertIn("尚未全部清理", result["error"])
        pending = Path(result["pending_directory"])
        self.assertTrue(pending.is_relative_to(self.root / ".customer_delete_pending"))
        self.assertEqual(json.loads((pending / "manifest.json").read_text())["state"], "committed")
        resumed_store = CustomerProfileStore(self.store.path)
        self.assertNotIn(customer["id"], {item["id"] for item in resumed_store.list_customers()})
        retried = CustomerDeletionService(self.root, resumed_store).cleanup_pending()
        self.assertTrue(retried["cleanup_complete"])
        self.assertEqual(retried["cleaned_count"], 1)
        self.assertFalse(pending.exists())
        self.assert_preserved(protected)

    def test_final_receipt_failure_rolls_back_before_profile_commit(self):
        customer = self.store.create_customer("甲", "甲")
        before = self.snapshot(self.customer_tree(customer["id"]) + self.protected() + [self.store.path])
        original = self.service._write_manifest

        def fail_commit_receipt(transaction, manifest):
            if manifest["state"] == "committed":
                raise OSError("synthetic final receipt failure")
            return original(transaction, manifest)

        with patch.object(self.service, "_write_manifest", side_effect=fail_commit_receipt), \
                patch.object(self.store, "delete_customer", wraps=self.store.delete_customer) as commit:
            with self.assertRaises(CustomerDeletionError) as caught:
                self.service.delete(customer["id"])
        commit.assert_not_called()
        self.assertTrue(caught.exception.rollback_complete)
        self.assertIsNone(caught.exception.pending_directory)
        self.assert_preserved(before)
        self.assertEqual(self.store.current_customer()["id"], customer["id"])

    def test_committed_receipt_exists_before_profile_commit_and_needs_no_later_write(self):
        customer = self.store.create_customer("甲", "甲")
        paths = self.customer_tree(customer["id"])
        original_write = self.service._write_manifest
        original_commit = self.store.delete_customer
        committed = [False]

        def write_before_commit(transaction, manifest):
            if committed[0]:
                raise OSError("No metadata receipt may be needed after profile commit")
            return original_write(transaction, manifest)

        def check_then_commit(identifier):
            transactions = list((self.root / ".customer_delete_pending").iterdir())
            self.assertEqual(len(transactions), 1)
            receipt = json.loads((transactions[0] / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(receipt["state"], "committed")
            self.assertEqual(receipt["customer_id"], identifier)
            result = original_commit(identifier)
            committed[0] = True
            return result

        with patch.object(self.service, "_write_manifest", side_effect=write_before_commit), \
                patch.object(self.store, "delete_customer", side_effect=check_then_commit):
            result = self.service.delete(customer["id"])
        self.assertTrue(committed[0])
        self.assertTrue(result["cleanup_complete"])
        self.assertTrue(all(not path.exists() for path in paths))

    def stage_interrupted(self, customer, *, state="committed"):
        transaction_id = ("f" * 31) + str(len(list((self.root / ".customer_delete_pending").glob("*"))))
        transaction = self.root / ".customer_delete_pending" / transaction_id
        transaction.mkdir(parents=True)
        source = self.root / "customers" / customer["id"]
        manifest = {"version": 1, "transaction_id": transaction_id, "customer_id": customer["id"],
                    "legacy": False, "root": str(self.root), "state": state,
                    "targets": [{"source": f"customers/{customer['id']}", "stage": "0", "kind": "directory"}],
                    "moved": ["0"]}
        self.service._move(source, transaction / "0", "directory")
        self.service._write_manifest(transaction, manifest)
        return transaction, manifest

    def test_precommitted_receipt_cannot_purge_an_active_profile(self):
        customer = self.store.create_customer("甲", "甲")
        self.customer_tree(customer["id"])
        transaction, manifest = self.stage_interrupted(customer)
        before = self.snapshot([path for path in transaction.rglob("*") if path.is_file()] + [self.store.path])
        with self.assertRaisesRegex(ValueError, "仍存在"):
            self.service._purge(transaction, manifest)
        result = self.service.cleanup_pending()
        self.assertFalse(result["cleanup_complete"])
        self.assertEqual(result["pending_directories"], [str(transaction)])
        self.assert_preserved(before)

    def test_same_customer_interrupted_transaction_blocks_new_empty_deletion(self):
        for state in ("staged", "committed", "rollback_needed"):
            with self.subTest(state=state):
                customer = self.store.create_customer("待恢复", "甲")
                self.customer_tree(customer["id"])
                transaction, _ = self.stage_interrupted(customer, state=state)
                before = self.snapshot([path for path in transaction.rglob("*") if path.is_file()]
                                       + [self.store.path])
                pending_before = set((self.root / ".customer_delete_pending").iterdir())
                with self.assertRaisesRegex(CustomerDeletionError, "历史删除事务") as caught:
                    self.service.delete(customer["id"])
                self.assertEqual(caught.exception.pending_directory, str(transaction))
                self.assertFalse(caught.exception.rollback_complete)
                self.assertEqual(set((self.root / ".customer_delete_pending").iterdir()), pending_before)
                self.assert_preserved(before)
                self.assertIn(customer["id"], {item["id"] for item in self.store.list_customers()})

    def test_pending_customer_with_recreated_source_preserves_both_locations(self):
        customer = self.store.create_customer("待恢复", "甲")
        self.customer_tree(customer["id"])
        transaction, _ = self.stage_interrupted(customer)
        recreated = self.put(f"customers/{customer['id']}/ac/new.csv", b"new synthetic data")
        before = self.snapshot([path for path in transaction.rglob("*") if path.is_file()]
                               + [recreated, self.store.path])
        with self.assertRaises(CustomerDeletionError):
            self.service.delete(customer["id"])
        self.assert_preserved(before)

    def test_unknown_pending_ownership_blocks_delete_without_moving_current_records(self):
        customer = self.store.create_customer("甲", "甲")
        unknown = self.put(".customer_delete_pending/unknown/keep.bin", b"unknown synthetic data")
        before = self.snapshot(self.customer_tree(customer["id"]) + [unknown, self.store.path])
        with self.assertRaisesRegex(CustomerDeletionError, "无法核对归属") as caught:
            self.service.delete(customer["id"])
        self.assertEqual(caught.exception.pending_directory, str(unknown.parent))
        self.assert_preserved(before)

    def test_known_other_customer_pending_does_not_block_selected_customer(self):
        interrupted = self.store.create_customer("待恢复", "甲")
        self.customer_tree(interrupted["id"])
        transaction, _ = self.stage_interrupted(interrupted)
        before = self.snapshot([path for path in transaction.rglob("*") if path.is_file()])
        customer = self.store.create_customer("可以删除", "乙")
        self.customer_tree(customer["id"])
        result = self.service.delete(customer["id"])
        self.assertTrue(result["cleanup_complete"])
        self.assert_preserved(before)
        self.assertIn(interrupted["id"], {item["id"] for item in self.store.list_customers()})

    def test_partial_legacy_purge_can_retry_without_deleting_new_default_records(self):
        self.put("ac/telemetry.db")
        self.put("iracing/telemetry.db")
        self.put("sim_telemetry.db")
        original = self.service._remove_owned
        calls = []

        def fail_second(path, anchor):
            calls.append(path)
            if len(calls) == 2:
                raise PermissionError("synthetic partial purge")
            return original(path, anchor)

        with patch.object(self.service, "_remove_owned", side_effect=fail_second):
            result = self.service.delete(self.legacy["id"])
        self.assertFalse(result["cleanup_complete"])
        new_data = self.put("ac/telemetry.db", b"new-default-data")
        retried = self.service.cleanup_pending()
        self.assertTrue(retried["cleanup_complete"])
        self.assertEqual(new_data.read_bytes(), b"new-default-data")

    def make_pending(self):
        customer = self.store.create_customer("待删除", "甲")
        self.customer_tree(customer["id"])
        with patch.object(self.service, "_remove_owned", side_effect=PermissionError("synthetic busy")):
            result = self.service.delete(customer["id"])
        return customer, Path(result["pending_directory"])

    def test_cleanup_refuses_unknown_directory_or_extra_transaction_files(self):
        _, pending = self.make_pending()
        extra = pending / "unknown.txt"
        extra.write_text("do not delete", encoding="utf-8")
        unknown = self.root / ".customer_delete_pending" / "unknown"
        unknown.mkdir()
        (unknown / "keep.txt").write_text("keep", encoding="utf-8")
        result = self.service.cleanup_pending()
        self.assertFalse(result["cleanup_complete"])
        self.assertEqual(set(result["pending_directories"]), {str(pending), str(unknown)})
        self.assertEqual(extra.read_text(), "do not delete")
        self.assertTrue((pending / "0").exists())
        self.assertTrue((unknown / "keep.txt").exists())

    def test_cleanup_refuses_uncommitted_active_customer_and_tampered_targets(self):
        for mutation in ("staged", "active", "target"):
            with self.subTest(mutation=mutation):
                _, pending = self.make_pending()
                path = pending / "manifest.json"
                manifest = json.loads(path.read_text())
                if mutation == "staged":
                    manifest["state"] = "staged"
                elif mutation == "active":
                    active = self.store.create_customer("保留", "乙")
                    manifest["customer_id"] = active["id"]
                    manifest["targets"][0]["source"] = "customers/" + active["id"]
                else:
                    manifest["targets"][0]["source"] = "credentials"
                path.write_text(json.dumps(manifest), encoding="utf-8")
                result = self.service.cleanup_pending()
                self.assertFalse(result["cleanup_complete"])
                self.assertTrue((pending / "0").exists())

    def test_invalid_customer_ids_and_data_roots_are_rejected_before_any_change(self):
        before = self.store.path.read_bytes()
        for identifier in ("../outside", "a" * 31, "A" * 32, "a" * 33, None):
            with self.subTest(identifier=identifier), self.assertRaises(ValueError):
                self.service.delete(identifier)
        with self.assertRaises(ValueError):
            CustomerDeletionService(PROJECT.parent, self.store)
        with self.assertRaises(ValueError):
            CustomerDeletionService(PROJECT, self.store)
        self.assertEqual(self.store.path.read_bytes(), before)

    def test_wrong_target_type_and_unknown_customer_do_not_commit(self):
        self.put("ac", b"not-a-game-folder")
        before = self.store.path.read_bytes()
        with self.assertRaises(ValueError):
            self.service.delete(self.legacy["id"])
        with self.assertRaises(ValueError):
            self.service.delete("e" * 32)
        self.assertEqual(self.store.path.read_bytes(), before)
        self.assertEqual((self.root / "ac").read_bytes(), b"not-a-game-folder")

    def test_reparse_parent_and_nested_record_are_refused_without_moving_data(self):
        customer = self.store.create_customer("甲", "甲")
        files = self.customer_tree(customer["id"])
        before = self.snapshot(files + [self.store.path])
        original_lstat = Path.lstat
        for flagged in (self.root / "customers", files[0]):
            def reparse(path, *args, **kwargs):
                value = original_lstat(path, *args, **kwargs)
                if path == flagged:
                    return SimpleNamespace(st_mode=value.st_mode, st_file_attributes=0x400)
                return value
            with self.subTest(flagged=str(flagged)), patch.object(Path, "lstat", reparse):
                with self.assertRaisesRegex(ValueError, "链接|重解析"):
                    self.service.delete(customer["id"])
            self.assert_preserved(before)

    def test_real_nested_symlink_is_refused_when_windows_allows_creating_it(self):
        customer = self.store.create_customer("甲", "甲")
        self.customer_tree(customer["id"])
        target = self.root / "keep"
        target.mkdir()
        (target / "keep.txt").write_text("keep", encoding="utf-8")
        alias = self.root / "customers" / customer["id"] / "alias"
        try:
            alias.symlink_to(target, target_is_directory=True)
        except OSError:
            self.skipTest("Windows account cannot create a real symlink; reparse simulation is separately covered")
        with self.assertRaisesRegex(ValueError, "链接|重解析"):
            self.service.delete(customer["id"])
        self.assertTrue(alias.is_symlink())
        self.assertEqual((target / "keep.txt").read_text(), "keep")


if __name__ == "__main__":
    unittest.main()
