# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
"""Only customer-creation order regressions; synthetic widgets and local state."""
from copy import deepcopy
import unittest
from unittest.mock import Mock

from tests import test_records_ui as fixtures


class CustomerController(fixtures.Controller):
    def __init__(self):
        super().__init__()
        self.profiles = {self.profile["id"]: deepcopy(self.profile)}
        self.records = {self.profile["id"]: [{"id": 8, "lap_time": 83.4}]}

    def list_customers(self):
        return [dict(profile) for profile in self.profiles.values()]

    def create(self, nickname, address):
        identifier = "b" * 32
        self.profile = {"id": identifier, "nickname": nickname, "address": address}
        self.profiles[identifier] = dict(self.profile)
        self.records[identifier] = []
        self.state["customer_id"] = identifier
        return dict(self.profile)

    def update(self, nickname, address):
        self.profile.update(nickname=nickname, address=address)
        self.profiles[self.profile["id"]] = dict(self.profile)
        return dict(self.profile)

    def select_customer(self, identifier):
        self.profile = dict(self.profiles[identifier])
        self.state["customer_id"] = identifier
        return dict(self.profile)


class CustomerCreationOrderTests(unittest.TestCase):
    run_task = fixtures.RecordWindowTests.run_task
    button = fixtures.RecordWindowTests.button
    customer_window = fixtures.RecordWindowTests.customer_window

    def setUp(self):
        fixtures.RecordWindowTests.setUp(self)
        self.app.controller = CustomerController()
        self.original_id = self.app.controller.profile["id"]
        self.original_profile = deepcopy(self.app.controller.profile)
        self.original_records = deepcopy(self.app.controller.records[self.original_id])
        self.panel = self.customer_window()

    def new(self):
        self.button("新建客户").options["command"]()

    def create(self):
        self.button("创建并使用").options["command"]()

    def values(self):
        return self.panel["nickname"].get(), self.panel["address"].get()

    def assert_original_unchanged(self):
        self.assertEqual(self.app.controller.profiles[self.original_id], self.original_profile)
        self.assertEqual(self.app.controller.records[self.original_id], self.original_records)
        self.app.controller.update_customer.assert_not_called()

    def test_fill_then_new_then_create_preserves_draft_and_old_customer_records(self):
        self.panel["nickname"].set("新客户小周")
        self.panel["address"].set("周哥")
        self.new()
        self.assertEqual(self.values(), ("新客户小周", "周哥"))
        self.assertEqual(self.panel["mode"], "new")
        self.create()
        self.app.controller.create_customer.assert_called_once_with("新客户小周", "周哥")
        self.assertNotEqual(self.app.controller.profile["id"], self.original_id)
        self.assertEqual(self.app.controller.records[self.app.controller.profile["id"]], [])
        self.assert_original_unchanged()

    def test_new_then_fill_then_create_uses_independent_customer(self):
        self.new()
        self.assertEqual(self.values(), ("", "车手"))
        self.panel["nickname"].set("新客户")
        self.panel["address"].set("新称呼")
        self.create()
        self.app.controller.create_customer.assert_called_once_with("新客户", "新称呼")
        self.assert_original_unchanged()

    def test_repeated_new_keeps_both_fields(self):
        self.new()
        self.panel["nickname"].set("继续填写")
        self.panel["address"].set("称呼")
        self.new()
        self.new()
        self.assertEqual(self.values(), ("继续填写", "称呼"))
        self.assertEqual(self.tasks, [])

    def test_changed_nickname_with_empty_address_is_preserved(self):
        self.panel["nickname"].set("不需要称呼")
        self.panel["address"].set("")
        self.new()
        self.assertEqual(self.values(), ("不需要称呼", ""))
        self.create()
        self.app.controller.create_customer.assert_called_once_with("不需要称呼", "")
        self.assert_original_unchanged()

    def test_unchanged_form_new_does_not_copy_existing_customer_nickname(self):
        self.assertEqual(self.values(), ("小林", "阿林"))
        self.new()
        self.assertEqual(self.values(), ("", "车手"))
        self.assert_original_unchanged()

    def test_selecting_existing_customer_after_new_restores_edit_and_original_values(self):
        self.new()
        self.panel["nickname"].set("未保存草稿")
        chooser = next(widget for widget in fixtures.Widget.all
                       if widget.options.get("state") == "readonly" and "textvariable" in widget.options)
        chooser.options["textvariable"].set("小林 · " + self.original_id[-6:])
        self.button("使用所选客户").options["command"]()
        self.assertEqual(self.panel["mode"], "edit")
        self.assertEqual(self.values(), ("小林", "阿林"))
        self.button("保存当前修改")
        self.app.controller.create_customer.assert_not_called()
        self.assert_original_unchanged()

    def test_save_button_text_matches_edit_new_and_saved_modes(self):
        save = self.button("保存当前修改")
        self.new()
        self.assertEqual(save.options["text"], "创建并使用")
        self.panel["nickname"].set("模式测试")
        self.create()
        self.assertEqual(self.panel["mode"], "edit")
        self.assertEqual(save.options["text"], "保存当前修改")
        self.assertIn("已保存", self.panel["status"].get())

    def test_validation_failure_keeps_new_draft_and_never_submits(self):
        self.panel["nickname"].set("先填的客户")
        self.panel["address"].set("过长称呼" * 5)
        self.new()
        self.create()
        self.assertEqual(self.values(), ("先填的客户", "过长称呼" * 5))
        self.assertEqual(self.panel["mode"], "new")
        self.assertIn("12", self.panel["field_errors"]["address"].get())
        self.app.controller.create_customer.assert_not_called()
        self.assertEqual(self.tasks, [])
        self.assert_original_unchanged()

    def test_empty_new_name_does_not_overwrite_existing_customer(self):
        self.new()
        self.create()
        self.assertEqual(self.values(), ("", "车手"))
        self.assertEqual(self.panel["mode"], "new")
        self.assertIn("24", self.panel["field_errors"]["nickname"].get())
        self.app.controller.create_customer.assert_not_called()
        self.assert_original_unchanged()

    def test_write_failure_keeps_draft_and_does_not_claim_saved(self):
        self.panel["nickname"].set("磁盘失败草稿")
        self.panel["address"].set("测试")
        self.new()
        error = OSError("synthetic write failure")
        self.app.controller.create_customer.side_effect = error
        failures = []

        def background_task(name, action, callback=None):
            try:
                result = action()
            except OSError as exc:
                failures.append(exc)
                return
            if callback:
                callback(result)

        self.app._task = background_task
        self.create()
        self.assertEqual(failures, [error])
        self.assertEqual(self.values(), ("磁盘失败草稿", "测试"))
        self.assertEqual(self.panel["mode"], "new")
        self.assertNotIn("已保存并使用", self.panel["status"].get())
        self.assertEqual(self.app.controller.profile["id"], self.original_id)
        self.assert_original_unchanged()


if __name__ == "__main__":
    unittest.main()
