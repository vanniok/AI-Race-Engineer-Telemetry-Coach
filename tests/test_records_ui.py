# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
"""New customer/history controls with synthetic state; no Tk, SDK or audio device."""
from copy import deepcopy
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import desktop_app as ui
from customer_profiles import CustomerProfileStore
from runtime_paths import app_root


class Var:
    def __init__(self, *args, value="", **kwargs):
        self.value = value

    def get(self):
        return self.value

    def set(self, value):
        self.value = value


class Widget:
    all = []

    def __init__(self, *args, **kwargs):
        self.options, self.rows, self.bindings, self.selected = kwargs, {}, {}, ()
        self.exists = True
        self.all.append(self)

    def configure(self, **kwargs):
        self.options.update(kwargs)

    def winfo_exists(self):
        return self.exists

    def destroy(self):
        self.exists = False

    def bind(self, event, callback):
        self.bindings[event] = callback

    def get_children(self):
        return tuple(self.rows)

    def delete(self, item):
        self.rows.pop(item)

    def insert(self, parent, position, iid, values):
        self.rows[iid] = values

    def selection(self):
        return self.selected

    def item(self, item, option):
        return self.rows[item]

    def current(self):
        value = self.options.get("textvariable").get()
        choices = self.options.get("values", [])
        return choices.index(value) if value in choices else -1

    def __getattr__(self, name):
        return lambda *args, **kwargs: None


class Controller:
    def __init__(self):
        self.profile = {"id": "a" * 32, "nickname": "小林", "address": "阿林"}
        self.state = {"customer_id": self.profile["id"], "game_id": "ac", "running": False, "phase": "idle"}
        self.history = {**self.state, "customer_nickname": "小林", "data_directory": "synthetic/ac",
                        "laps": [{"id": 2, "lap_time": 90, "created_at": "2026-10-29T10:00:00Z",
                                  "car_model": "Synthetic car", "track_name": "Synthetic track / A"}],
                        "bests": [{"id": 2}],
                        "reports": [{"markdown": "synthetic/reviews/test.md", "lap_id": 2, "created_at": "2026-10-29"}]}
        self.create_customer = Mock(side_effect=self.create)
        self.update_customer = Mock(side_effect=self.update)
        self.get_history = Mock(side_effect=lambda **options: deepcopy(self.history))
        self.export_lap = Mock(return_value={"csv": "synthetic/lap.csv", "metadata": "synthetic/lap.json"})
        self.read_history_report = Mock(return_value=(Path("synthetic/reviews/test.md"), "Synthetic report"))
        self.request_fragment = Mock(return_value={"csv": "synthetic/fragment.csv", "metadata": "synthetic/fragment.json"})

    def snapshot(self):
        return dict(self.state)

    def list_customers(self):
        return [dict(self.profile)]

    def create(self, nickname, address):
        self.profile = {"id": "b" * 32, "nickname": nickname, "address": address}
        return dict(self.profile)

    def update(self, nickname, address):
        self.profile.update(nickname=nickname, address=address)
        return dict(self.profile)


class RecordHelperTests(unittest.TestCase):
    def test_form_normalizes_short_names_and_allows_empty_address(self):
        values, errors = ui.customer_form_validation(" 小林 ", " ")
        self.assertEqual(values, {"nickname": "小林", "address": ""})
        self.assertEqual(errors, {})

    def test_long_welcome_sentence_is_address_error_not_customer_identity_error(self):
        values, errors = ui.customer_form_validation("小林", "欢迎您来到弯心模拟器店，请尽情输出，我的大人")
        self.assertEqual(values["nickname"], "小林")
        self.assertEqual(set(errors), {"address"})
        self.assertIn("12", errors["address"])

    def test_empty_or_long_nickname_is_identified_separately(self):
        for name in ("", "字" * 25):
            values, errors = ui.customer_form_validation(name, "车手")
            self.assertEqual(set(errors), {"nickname"})
            self.assertIn("24", errors["nickname"])

    def test_history_context_rejects_customer_or_game_switch_but_allows_disconnect(self):
        expected = {"customer_id": "a", "game_id": "ac"}
        ui.ensure_record_context(expected, {**expected, "connected": False})
        with self.assertRaisesRegex(ValueError, "客户"):
            ui.ensure_record_context(expected, {**expected, "customer_id": "b"})
        with self.assertRaisesRegex(ValueError, "游戏"):
            ui.ensure_record_context(expected, {**expected, "game_id": "iracing"})

    def test_save_state_never_treats_pending_as_committed(self):
        text = ui.record_save_status_text({"saved_laps": 3, "pending_laps": 1, "save_status": "pending"})
        self.assertIn("已保存 3", text)
        self.assertIn("写入中 1", text)
        self.assertIn("等待实际写入确认", text)
        text = ui.record_save_status_text({"failed_laps": 1, "save_error": "磁盘写入失败"})
        self.assertIn("失败 1", text)
        self.assertIn("磁盘写入失败", text)

    def test_history_row_preserves_ids_car_layout_and_best_marker(self):
        row = ui.history_lap_values({"id": 9, "lap_time": 90.123, "car_model": "Car", "track_name": "Track / B",
                                     "created_at": "2026-10-29T10:00:00Z"}, {9})
        self.assertEqual(row, (9, "1:30.123", "个人最佳", "2026-10-29 18:00:00", "未知", "Car", "Track / B"))

    def test_first_default_customer_id_can_be_persisted_without_overwriting_existing_preferences(self):
        work = app_root() / "work" / "records_ui_tests"
        work.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=work) as folder:
            path = Path(folder) / "synthetic_customers.json"
            store = CustomerProfileStore(path)
            identifier = store.current_customer()["id"]
            self.assertFalse(path.exists())
            store.ensure_persisted()
            self.assertEqual(CustomerProfileStore(path).current_customer()["id"], identifier)
            store.update_voice(gain_db=24)
            original = path.read_bytes()
            with patch.object(store, "_write", wraps=store._write) as write:
                store.ensure_persisted()
                write.assert_not_called()
            self.assertEqual(path.read_bytes(), original)


class RecordWindowTests(unittest.TestCase):
    def setUp(self):
        Widget.all = []
        for patcher in (patch.object(ui.tk, "Toplevel", Widget), patch.object(ui.tk, "StringVar", Var),
                        *(patch.object(ui.ttk, name, Widget) for name in ("Frame", "LabelFrame", "Label", "Entry", "Combobox", "Button", "Treeview", "Scrollbar"))):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.app = object.__new__(ui.DesktopApp)
        self.app.root, self.app.controller = Widget(), Controller()
        self.app._closing = self.app._destroyed = False
        self.app._customer_panel = None
        self.app._data_windows, self.app._buttons = [], []
        self.app._vars = {key: Var() for key in ("task", "error")}
        self.app._update_buttons = Mock()
        self.app._show_error = Mock()
        self.app._report_window = Mock()
        self.app._task = self.run_task
        self.tasks = []

    def run_task(self, name, action, callback=None):
        self.tasks.append(name)
        value = action()
        if callback:
            callback(value)

    def button(self, title):
        return next(widget for widget in reversed(Widget.all) if widget.options.get("text") == title)

    def customer_window(self):
        self.app._customers_window({"current": self.app.controller.profile})
        return self.app._customer_panel

    def test_invalid_address_is_inline_keeps_values_and_does_not_submit(self):
        panel = self.customer_window()
        panel["address"].set("称呼" * 10)
        self.button("保存当前修改").options["command"]()
        self.assertEqual(panel["address"].get(), "称呼" * 10)
        self.assertIn("12", panel["field_errors"]["address"].get())
        self.assertEqual(self.tasks, [])
        self.app.controller.update_customer.assert_not_called()

    def test_new_customer_is_explicit_and_success_message_follows_persistence(self):
        panel = self.customer_window()
        self.button("新建客户").options["command"]()
        self.assertEqual(panel["mode"], "new")
        panel["nickname"].set("小周")
        panel["address"].set("")
        self.button("创建并使用").options["command"]()
        self.app.controller.create_customer.assert_called_once_with("小周", "")
        self.assertIn("新客户已保存并使用", panel["status"].get())

    def test_rename_updates_existing_customer_without_creating_another_identity(self):
        panel = self.customer_window()
        original_id = self.app.controller.profile["id"]
        panel["nickname"].set("新昵称")
        self.button("保存当前修改").options["command"]()
        self.assertEqual(self.app.controller.profile["id"], original_id)
        self.app.controller.create_customer.assert_not_called()
        self.assertIn("客户修改已保存", panel["status"].get())

    def test_history_table_displays_committed_rows_and_best_marker_offline(self):
        self.app._review_window(self.app.controller.history)
        table = next(widget for widget in Widget.all if widget.rows)
        self.assertEqual(table.rows["2"][2], "个人最佳")
        self.assertEqual(table.rows["2"][-2:], ("Synthetic car", "Synthetic track / A"))
        self.button("刷新历史圈速").options["command"]()
        self.app.controller.get_history.assert_called_once()

    def test_history_report_reopens_from_disk_listing_without_last_report_pointer(self):
        self.app._review_window(self.app.controller.history)
        self.button("打开复盘报告").options["command"]()
        self.app.controller.read_history_report.assert_called_once_with(
            "synthetic/reviews/test.md", expected_customer_id="a" * 32, expected_game_id="ac")
        self.app._report_window.assert_called_once()

    def test_history_remains_visible_when_no_review_report_exists(self):
        self.app.controller.history["reports"] = []
        self.app._review_window(self.app.controller.history)
        self.assertTrue(any("2" in widget.rows for widget in Widget.all))
        button = self.button("打开复盘报告")
        self.assertEqual(button.options["state"], "disabled")
        button.options["command"]()
        self.app._show_error.assert_not_called()
        self.app.controller.read_history_report.assert_not_called()
        self.app.controller.history["reports"] = [{"markdown": "synthetic/reviews/test.md", "lap_id": 2}]
        self.button("刷新历史圈速").options["command"]()
        self.assertEqual(button.options["state"], "normal")

    def test_history_refresh_rejects_old_customer_before_query(self):
        self.app._review_window(self.app.controller.history)
        self.app.controller.state["customer_id"] = "b" * 32
        self.button("刷新历史圈速").options["command"]()
        self.app.controller.get_history.assert_not_called()
        self.app._show_error.assert_called_once()

    def test_selected_lap_export_freezes_customer_and_game(self):
        self.app._review_window(self.app.controller.history)
        table = next(widget for widget in Widget.all if widget.rows)
        table.selected = ("2",)
        table.bindings["<<TreeviewSelect>>"]()
        self.button("导出所选圈 CSV").options["command"]()
        self.app.controller.export_lap.assert_called_once_with(2, expected_customer_id="a" * 32, expected_game_id="ac")

    def test_stopped_fragment_save_is_rejected(self):
        self.app._save_fragment()
        self.app.controller.request_fragment.assert_not_called()
        self.app._show_error.assert_called_once()

    def test_running_fragment_export_preserves_customer_and_explains_incomplete(self):
        self.app.controller.state.update(running=True, phase="live")
        self.app._save_fragment()
        self.app.controller.request_fragment.assert_called_once_with(expected_customer_id="a" * 32, expected_game_id="ac")
        self.assertIn("不参与个人最佳或有效参考", self.app._vars["task"].get())

    def test_background_fragment_cannot_follow_customer_change(self):
        self.app.controller.state.update(running=True, phase="live")
        pending = []
        self.app._task = lambda name, action, callback: pending.append(action)
        self.app._save_fragment()
        self.app.controller.state["customer_id"] = "b" * 32
        with self.assertRaisesRegex(ValueError, "客户"):
            pending[0]()
        self.app.controller.request_fragment.assert_not_called()


if __name__ == "__main__":
    unittest.main()
