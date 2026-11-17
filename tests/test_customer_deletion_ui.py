# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
"""Customer deletion confirmation and state guards; no real files are deleted."""
from copy import deepcopy
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import desktop_app as ui
from tests import test_records_ui as fixtures
from tests import test_customer_creation_order as creation


class Controller(creation.CustomerController):
    def __init__(self):
        super().__init__()
        self.profile["legacy"] = True
        self.profiles[self.profile["id"]] = dict(self.profile)
        self.profiles["b" * 32] = {"id": "b" * 32, "nickname": "另一个客户", "address": "车手", "legacy": False}
        self.records["b" * 32] = [{"id": 3, "lap_time": 95.4}]
        self.delete_customer = Mock(side_effect=self.delete)
        self.current_customer = Mock(side_effect=lambda: dict(self.profile))

    def delete(self, identifier):
        del self.profiles[identifier]
        del self.records[identifier]
        if identifier == "a" * 32:
            replacement = {"id": "c" * 32, "nickname": "原有用户", "address": "哥哥", "legacy": True}
            self.profiles[replacement["id"]] = replacement
            self.records[replacement["id"]] = []
        if self.profile["id"] == identifier:
            self.profile = dict(self.profiles["c" * 32])
            self.state["customer_id"] = self.profile["id"]
        return {"deleted_customer_id": identifier, "current": dict(self.profile), "cleanup_complete": True,
                "error": None, "pending_directory": None}


class CustomerDeletionUITests(unittest.TestCase):
    run_task = fixtures.RecordWindowTests.run_task
    button = fixtures.RecordWindowTests.button
    customer_window = fixtures.RecordWindowTests.customer_window

    def setUp(self):
        fixtures.RecordWindowTests.setUp(self)
        self.app.controller = Controller()
        self.panel = self.customer_window()
        patcher = patch.object(ui.messagebox, "askyesno", return_value=True)
        self.confirm = patcher.start()
        self.addCleanup(patcher.stop)

    def select(self, identifier):
        record = self.app.controller.profiles[identifier]
        self.panel["selected"].set(record["nickname"] + " · " + identifier[-6:])

    def delete(self):
        self.button("删除所选客户").options["command"]()

    def test_cancel_does_not_submit_or_change_any_profile(self):
        original = deepcopy(self.app.controller.profiles)
        records = deepcopy(self.app.controller.records)
        self.confirm.return_value = False
        self.delete()
        self.app.controller.delete_customer.assert_not_called()
        self.assertEqual(self.app.controller.profiles, original)
        self.assertEqual(self.app.controller.records, records)
        self.assertEqual(self.tasks, [])

    def test_selected_noncurrent_customer_is_deleted_by_id_only(self):
        self.select("b" * 32)
        original = deepcopy(self.app.controller.profiles["a" * 32])
        records = deepcopy(self.app.controller.records["a" * 32])
        self.delete()
        self.app.controller.delete_customer.assert_called_once_with("b" * 32)
        self.assertEqual(self.app.controller.profiles["a" * 32], original)
        self.assertEqual(self.app.controller.records["a" * 32], records)
        self.assertIn("另一个客户", self.panel["status"].get())
        self.assertIn("已删除", self.panel["status"].get())

    def test_confirmation_names_scope_identity_and_defaults_to_no(self):
        self.select("b" * 32)
        self.delete()
        title, message = self.confirm.call_args.args
        self.assertIn("永久删除", title)
        for text in ("另一个客户", "bbbbbb", "iRacing", "AC", "CSV", "JSON", "参考圈", "练习片段", "复盘", "声音偏好"):
            self.assertIn(text, message)
        self.assertEqual(self.confirm.call_args.kwargs["default"], "no")

    def test_default_customer_deletion_warns_using_legacy_flag_even_after_rename(self):
        self.app.controller.profile["nickname"] = "改名后的默认客户"
        self.app.controller.profiles["a" * 32] = dict(self.app.controller.profile)
        self.panel["records"] = self.app.controller.list_customers()
        self.select("a" * 32)
        self.delete()
        self.assertIn("全新、空记录的默认档案", self.confirm.call_args.args[1])
        self.assertEqual(self.app.controller.records["c" * 32], [])
        self.assertEqual(self.app.controller.profile["id"], "c" * 32)

    def test_normal_customer_called_original_user_is_not_mistaken_for_default(self):
        target = self.app.controller.profiles["b" * 32]
        target["nickname"] = "原有用户"
        self.panel["records"] = self.app.controller.list_customers()
        self.select("b" * 32)
        self.delete()
        self.assertNotIn("这是默认档案", self.confirm.call_args.args[1])
        self.app.controller.delete_customer.assert_called_once_with("b" * 32)

    def test_new_mode_without_selection_does_not_confirm_or_delete(self):
        self.button("新建客户").options["command"]()
        self.delete()
        self.confirm.assert_not_called()
        self.app.controller.delete_customer.assert_not_called()
        self.app._show_error.assert_called_once()

    def test_running_and_stopping_reject_before_confirmation(self):
        for running, phase in ((True, "live"), (False, "stopping"), (False, "starting")):
            with self.subTest(running=running, phase=phase):
                self.app.controller.state.update(running=running, phase=phase)
                self.delete()
        self.confirm.assert_not_called()
        self.app.controller.delete_customer.assert_not_called()

    def test_another_background_operation_rejects_deletion(self):
        self.app.tasks = SimpleNamespace(busy=True)
        self.delete()
        self.confirm.assert_not_called()
        self.app.controller.delete_customer.assert_not_called()

    def test_stale_removed_or_renamed_choice_does_not_delete(self):
        self.select("b" * 32)
        self.app.controller.profiles["b" * 32]["nickname"] = "已被另处改名"
        self.delete()
        self.confirm.assert_not_called()
        self.app.controller.delete_customer.assert_not_called()

    def test_ambiguous_display_labels_are_rejected(self):
        target = dict(self.app.controller.profiles["b" * 32])
        target["id"] = "d" * 26 + "b" * 6
        self.app.controller.profiles[target["id"]] = target
        self.panel["records"] = self.app.controller.list_customers()
        self.select("b" * 32)
        self.delete()
        self.confirm.assert_not_called()
        self.app.controller.delete_customer.assert_not_called()

    def test_selection_change_during_confirmation_is_rejected(self):
        self.select("b" * 32)
        self.confirm.side_effect = lambda *args, **kwargs: (self.select("a" * 32), True)[1]
        self.delete()
        self.app.controller.delete_customer.assert_not_called()
        self.app._show_error.assert_called_once()

    def test_active_customer_change_during_confirmation_is_rejected(self):
        self.select("b" * 32)
        def change(*args, **kwargs):
            self.app.controller.state["customer_id"] = "b" * 32
            return True
        self.confirm.side_effect = change
        self.delete()
        self.app.controller.delete_customer.assert_not_called()
        self.app._show_error.assert_called_once()

    def test_queued_deletion_revalidates_controller_context_before_execution(self):
        self.select("b" * 32)
        queued = []
        self.app._task = lambda name, action, callback: queued.append(action)
        self.delete()
        self.app.controller.state["customer_id"] = "b" * 32
        with self.assertRaisesRegex(ValueError, "客户已切换"):
            queued[0]()
        self.app.controller.delete_customer.assert_not_called()

    def test_partial_cleanup_refreshes_list_and_does_not_claim_complete_success(self):
        self.select("b" * 32)
        def partial(identifier):
            outcome = self.app.controller.delete(identifier)
            outcome.update(cleanup_complete=False, error="文件被占用", pending_directory="synthetic/pending-delete")
            return outcome
        self.app.controller.delete_customer.side_effect = partial
        self.delete()
        message = self.panel["status"].get()
        self.assertIn("删除未全部完成", message)
        self.assertIn("synthetic/pending-delete", message)
        self.assertIn("重新打开客户档案", message)
        self.assertNotIn("已删除客户", message)
        self.assertNotIn("b" * 32, [record["id"] for record in self.panel["records"]])

    def test_wrong_result_identity_cannot_claim_success(self):
        self.select("b" * 32)
        self.app.controller.delete_customer.return_value = {"deleted_customer_id": "wrong", "current": self.app.controller.profile}
        self.app.controller.delete_customer.side_effect = None
        with self.assertRaisesRegex(ValueError, "不一致"):
            self.delete()
        self.assertNotIn("已删除客户", self.panel["status"].get())

    def test_opening_window_retries_only_controller_pending_cleanup_and_displays_warning(self):
        self.app._customer_panel = None
        self.app._customers_window = Mock()
        self.app.controller.cleanup_deleted_customers = Mock(return_value={
            "cleanup_complete": False, "error": "占用尚未释放", "pending_directories": ["synthetic/trash"]})
        self.app._customers()
        self.app.controller.cleanup_deleted_customers.assert_called_once_with()
        result = self.app._customers_window.call_args.args[0]
        self.assertIn("占用尚未释放", result["cleanup_warning"])
        self.assertIn("synthetic/trash", result["cleanup_warning"])
        self.app.controller.delete_customer.assert_not_called()

    def test_cleanup_exception_does_not_hide_customer_list(self):
        self.app._customer_panel = None
        self.app._customers_window = Mock()
        self.app.controller.cleanup_deleted_customers = Mock(side_effect=ValueError("正在停止，请稍候"))
        with self.assertLogs(ui.LOGGER, level="WARNING"):
            self.app._customers()
        result = self.app._customers_window.call_args.args[0]
        self.assertTrue(result["customers"])
        self.assertIn("正在停止", result["cleanup_warning"])

    def test_initial_cleanup_warning_survives_first_render(self):
        self.app._customers_window({"current": self.app.controller.profile, "cleanup_warning": "synthetic occupied file"})
        message = self.app._customer_panel["status"].get()
        self.assertIn("此前删除仍未清理完", message)
        self.assertIn("synthetic occupied file", message)

    def test_delete_button_obeys_selection_busy_and_stopping_state(self):
        self.app.tasks = SimpleNamespace(busy=False)
        self.app._last_snapshot = self.app.controller.snapshot()
        self.app._stop_requested = False
        self.app._start_button = fixtures.Widget()
        self.app._stop_button = fixtures.Widget()
        self.app._voice_button = fixtures.Widget()
        self.app._surface_box = fixtures.Widget()
        self.app._garage_button = fixtures.Widget()
        self.app._voice_draft_pending = lambda: False
        button = self.button("删除所选客户")
        ui.DesktopApp._update_buttons(self.app)
        self.assertEqual(button.options["state"], "normal")
        self.assertEqual(self.panel["chooser"].options["state"], "readonly")
        for busy, running, phase, selected in ((True, False, "idle", True), (False, True, "live", True),
                                              (False, False, "stopping", True), (False, False, "idle", False)):
            with self.subTest(busy=busy, running=running, phase=phase, selected=selected):
                self.app.tasks.busy = busy
                self.app._last_snapshot.update(running=running, phase=phase)
                if selected:
                    self.select("a" * 32)
                else:
                    self.panel["selected"].set("")
                ui.DesktopApp._update_buttons(self.app)
                self.assertEqual(button.options["state"], "disabled")
                if busy or running:
                    self.assertEqual(self.panel["chooser"].options["state"], "disabled")

    def test_existing_creation_order_still_preserves_draft_with_delete_button_present(self):
        self.panel["nickname"].set("待新建客户")
        self.panel["address"].set("")
        self.button("新建客户").options["command"]()
        self.assertEqual(self.panel["nickname"].get(), "待新建客户")
        self.assertEqual(self.panel["address"].get(), "")
        self.assertEqual(self.button("删除所选客户").options["state"], "disabled")
        self.button("创建并使用")
        self.app.controller.delete_customer.assert_not_called()


if __name__ == "__main__":
    unittest.main()
