# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
"""Four-page customer-center behavior with synthetic widgets and memory state.

No real Tk, customers, games, audio, network or telemetry databases are opened.
"""
from collections import deque
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import desktop_app as ui


PAGES = ("客户档案", "声音设置", "参考圈", "成绩与复盘")


class Var:
    def __init__(self, *args, value="", **kwargs):
        self.value = value

    def get(self):
        return self.value

    def set(self, value):
        self.value = value


class Widget:
    all = []
    kind = "Widget"

    def __init__(self, *args, **kwargs):
        self.parent = args[0] if args and isinstance(args[0], Widget) else None
        self.children = []
        if self.parent is not None:
            self.parent.children.append(self)
        self.options = dict(kwargs)
        self.bindings, self.protocols, self.rows = {}, {}, {}
        self.exists, self.visible = True, True
        self.selected = ()
        self.text = ""
        self.tab_items = []
        self.current_tab = None
        Widget.all.append(self)
        self.identifier = "synthetic_widget_" + str(len(Widget.all))

    def __str__(self):
        return self.identifier

    def __getitem__(self, key):
        return self.options[key]

    def configure(self, *args, **kwargs):
        if not self.exists:
            raise AssertionError("Destroyed widget was configured")
        self.options.update(kwargs)

    config = configure

    def bind(self, event, callback, *args, **kwargs):
        self.bindings[event] = callback

    def event_generate(self, event):
        callback = self.bindings.get(event)
        if callback:
            callback(SimpleNamespace(widget=self))

    def protocol(self, name, callback):
        self.protocols[name] = callback

    def withdraw(self):
        self.visible = False

    def deiconify(self):
        self.visible = True

    def winfo_exists(self):
        return self.exists

    def winfo_children(self):
        return [child for child in self.children if child.exists]

    def destroy(self):
        for child in self.children:
            child.destroy()
        self.exists = False
        self.visible = False

    def add(self, child, **options):
        self.tab_items.append((child, options))
        if self.current_tab is None:
            self.current_tab = child

    def tabs(self):
        return tuple(str(child) for child, _ in self.tab_items)

    def tab(self, child, option=None, **options):
        item = next(values for candidate, values in self.tab_items if str(candidate) == str(child))
        item.update(options)
        return item.get(option) if option else dict(item)

    def select(self, child=None):
        if child is not None:
            self.current_tab = next(candidate for candidate, _ in self.tab_items
                                    if str(candidate) == str(child))
        return str(self.current_tab) if self.current_tab is not None else ""

    def index(self, child):
        if child == "current":
            child = self.current_tab
        return next(index for index, (candidate, _) in enumerate(self.tab_items)
                    if str(candidate) == str(child))

    def current(self, index=None):
        if index is not None:
            self.options["textvariable"].set(self.options["values"][index])
        value = self.options.get("textvariable", Var()).get()
        values = self.options.get("values", [])
        return values.index(value) if value in values else -1

    def get_children(self):
        return tuple(self.rows)

    def delete(self, *items):
        if self.kind == "Treeview":
            for item in items:
                self.rows.pop(item, None)
        else:
            self.text = ""

    def insert(self, *args, **options):
        if self.kind == "Treeview":
            self.rows[options.get("iid", str(len(self.rows)))] = options["values"]
        elif len(args) >= 2:
            self.text += str(args[1])

    def item(self, item, option=None, **options):
        if "values" in options:
            self.rows[item] = options["values"]
        return self.rows[item] if option == "values" else {"values": self.rows[item]}

    def selection(self):
        return self.selected

    def theme_names(self):
        return []

    def after(self, *args):
        return "synthetic-after"

    def __getattr__(self, name):
        return lambda *args, **kwargs: None


class ManualTask:
    def __init__(self):
        self.busy = False
        self.pending = None
        self.results = deque()

    def submit(self, name, action, callback=None):
        if self.busy:
            return False
        self.busy = True
        self.pending = name, action, callback
        return True

    def complete(self):
        name, action, callback = self.pending
        self.pending = None
        try:
            result = ui.TaskResult(name, callback, value=action())
        except Exception as exc:
            result = ui.TaskResult(name, callback, error=exc)
        self.results.append(result)

    def poll(self):
        if not self.results:
            return None
        self.busy = False
        return self.results.popleft()


class Controller:
    def __init__(self):
        self.profiles = {
            "a" * 32: {"id": "a" * 32, "nickname": "测试客户甲", "address": "阿甲", "legacy": True},
            "b" * 32: {"id": "b" * 32, "nickname": "测试客户乙", "address": "阿乙", "legacy": False}}
        self.state = {"customer_id": "a" * 32, "customer_nickname": "测试客户甲", "game_id": "iracing",
                      "phase": "idle", "running": False, "connected": False, "voice_enabled": True,
                      "voice_style": "friendly", "voice_id": "huihui", "voice_gain_db": 18,
                      "surface_mode": "auto", "surface": "unknown", "surface_source": "unknown"}
        self.lap_surface = "unknown"
        self.cleanup_deleted_customers = Mock(return_value={"cleanup_complete": True, "error": None})
        self.current_customer = Mock(side_effect=lambda: deepcopy(self.profiles[self.state["customer_id"]]))
        self.list_customers = Mock(side_effect=lambda: deepcopy(list(self.profiles.values())))
        self.get_history = Mock(side_effect=self.history)
        self.list_references = Mock(side_effect=lambda: [{"id": "external:7", "lap_time": 88,
            "source_name": "本机完整圈", "track_name": "Synthetic / Full", "car_model": "Synthetic Car",
            "game_id": self.state["game_id"], "status": "review_only", "surface": "unknown"}])
        self.export_lap = Mock(return_value={"csv": "synthetic/complete.csv", "metadata": None})
        self.classify_lap_surface = Mock(side_effect=self.classify)
        self.request_fragment = Mock(return_value={"csv": "synthetic/fragment.csv", "metadata": "synthetic/fragment.json"})
        self.import_reference = Mock(return_value={"id": "external:8", "source_name": "本机完整圈", "status": "review_only"})
        self.enable_reference = Mock(return_value=True)
        self.disable_reference = Mock(return_value=True)
        self.test_voice = Mock(return_value=0)
        self.apply_voice = Mock(side_effect=self.apply)
        self.create_customer = Mock(side_effect=self.create)
        self.update_customer = Mock(side_effect=self.update)
        self.delete_customer = Mock()
        self.select_customer = Mock(side_effect=self.select)
        self.set_voice_enabled = Mock(side_effect=lambda enabled: self.state.update(voice_enabled=enabled))
        self.close = Mock(return_value=True)

    @property
    def is_running(self):
        return self.state["running"]

    def snapshot(self):
        return dict(self.state)

    def list_voices(self):
        return [{"id": "huihui", "name": "Microsoft Huihui", "language": "804", "gender": "Female"},
                {"id": "tracy", "name": "Microsoft Tracy", "language": "c04", "gender": "Female"}]

    def history(self, **options):
        return {**self.state, "laps": [{"id": 5, "lap_time": 90, "created_at": "2026-10-30T10:00:00Z",
                "car_model": "Synthetic Car", "track_name": "Synthetic / Full", "surface": self.lap_surface}],
                "bests": [{"id": 5}], "reports": [], "data_directory": "synthetic/customer/game"}

    def classify(self, lap_id, surface, **options):
        self.lap_surface = surface
        return True

    def apply(self, style, voice_id, gain_db):
        self.state.update(voice_style=style, voice_id=voice_id, voice_gain_db=gain_db)

    def select(self, identifier):
        profile = self.profiles[identifier]
        self.state.update(customer_id=identifier, customer_nickname=profile["nickname"])
        return deepcopy(profile)

    def create(self, nickname, address):
        profile = {"id": "c" * 32, "nickname": nickname, "address": address, "legacy": False}
        self.profiles[profile["id"]] = profile
        return self.select(profile["id"])

    def update(self, nickname, address):
        profile = self.profiles[self.state["customer_id"]]
        profile.update(nickname=nickname, address=address)
        self.state["customer_nickname"] = nickname
        return deepcopy(profile)


def descendants(widget, *, skip_windows=False):
    for child in widget.children:
        if child.exists and not (skip_windows and child.kind == "Toplevel"):
            yield child
            yield from descendants(child, skip_windows=skip_windows)


class CustomerCenterTests(unittest.TestCase):
    def setUp(self):
        Widget.all = []
        self.enterContext(patch.object(ui, "BackgroundTask", ManualTask))
        for name in ("StringVar", "BooleanVar"):
            self.enterContext(patch.object(ui.tk, name, Var))
        for name in ("Toplevel", "Text"):
            self.enterContext(patch.object(ui.tk, name, type(name, (Widget,), {"kind": name})))
        for name in ("Style", "Frame", "Label", "LabelFrame", "Button", "Entry", "Checkbutton",
                     "Combobox", "Scrollbar", "Treeview", "Notebook"):
            self.enterContext(patch.object(ui.ttk, name, type(name, (Widget,), {"kind": name})))
        self.enterContext(patch("voice_packs.config_warnings", return_value=()))
        self.enterContext(patch("coaching_rules.config_warnings", return_value=()))
        self.show_error = self.enterContext(patch.object(ui.messagebox, "showerror"))
        self.show_info = self.enterContext(patch.object(ui.messagebox, "showinfo"))
        self.confirm = self.enterContext(patch.object(ui.messagebox, "askyesno", return_value=False))
        self.controller = Controller()
        self.root = Widget()
        self.app = ui.DesktopApp(self.root, self.controller)
        self.flush()

    def flush(self):
        for _ in range(20):
            for tasks in (self.app._voice_tasks, self.app.tasks):
                if tasks.pending is not None:
                    tasks.complete()
            self.app._refresh()
            if not any(tasks.pending is not None or tasks.results for tasks in (self.app._voice_tasks, self.app.tasks)):
                return
        raise AssertionError("Center actions did not settle without repeated polling work")

    def open(self):
        self.app._customers()
        self.flush()
        return self.app._center

    def page(self, name):
        center = self.open()
        center["notebook"].select(center["pages"][name])
        center["notebook"].event_generate("<<NotebookTabChanged>>")
        self.flush()
        return center["pages"][name]

    def button(self, title, page=None):
        pool = descendants(page) if page is not None else Widget.all
        return next(widget for widget in pool if widget.exists and widget.kind == "Button"
                    and widget.options.get("text") == title)

    def assert_belongs_to(self, widget, ancestor):
        current = widget
        while current is not None and current is not ancestor:
            current = current.parent
        self.assertIs(current, ancestor)

    def test_center_is_persistent_hidden_and_has_four_real_pages(self):
        center = self.app._center
        self.assertEqual(tuple(center["pages"]), PAGES)
        self.assertFalse(center["window"].visible)
        self.assertEqual(len(center["notebook"].tabs()), 4)
        self.controller.get_history.assert_not_called()
        self.controller.list_references.assert_not_called()

    def test_main_keeps_runtime_controls_and_moves_editing_actions_out(self):
        main_widgets = list(descendants(self.root, skip_windows=True))
        buttons = {widget.options.get("text") for widget in main_widgets if widget.kind == "Button"}
        self.assertTrue({"客户中心", "开始连接", "停止教练", "日志与设备"} <= buttons)
        self.assertFalse({"导入参考 CSV", "参考圈管理", "生成 / 查看复盘", "测试女声",
                          "应用到游戏教练", "保存当前片段"} & buttons)
        self.assertIn(self.app._voice_enabled_checkbox, main_widgets)
        self.assertTrue(any(widget.options.get("textvariable") is self.app._vars["voice_apply_status"]
                            for widget in main_widgets))

    def test_profile_form_embeds_without_opening_another_toplevel(self):
        page = self.page("客户档案")
        self.assertTrue(any(widget.kind == "Entry" for widget in descendants(page)))
        self.button("新建客户", page)
        self.button("保存当前修改", page)
        self.button("删除所选客户", page)
        self.assertEqual(sum(widget.exists and widget.kind == "Toplevel" for widget in Widget.all), 1)

    def test_voice_controls_are_real_widgets_on_voice_page(self):
        page = self.page("声音设置")
        for control in (self.app._voice_style_box, self.app._voice_choice_box, self.app._voice_gain_box,
                        self.app._voice_button, self.app._voice_pause_button, self.app._voice_apply_button):
            self.assert_belongs_to(control, page)
        self.assertEqual(tuple(self.app._voice_gain_box.options["values"]), ("18 dB", "21 dB", "24 dB"))

    def test_header_names_active_customer_full_identifier_and_game(self):
        center = self.open()
        for text in ("测试客户甲", "a" * 32, "iRacing"):
            self.assertIn(text, center["identity"].get())
        self.controller.select("b" * 32)
        self.controller.state["game_id"] = "ac"
        self.flush()
        for text in ("测试客户乙", "b" * 32, "Assetto Corsa"):
            self.assertIn(text, center["identity"].get())
        self.assertEqual(center["context"], ("b" * 32, "ac"))

    def test_references_table_and_actions_embed_on_reference_page(self):
        page = self.page("参考圈")
        table = next(widget for widget in descendants(page) if widget.kind == "Treeview")
        self.assertIn("surface", table.options["columns"])
        self.assertEqual(next(iter(table.rows.values()))[-2], "未知")
        self.button("导入参考 CSV", page)
        self.assert_belongs_to(self.app._garage_button, page)
        self.assert_belongs_to(self.app._surface_box, self.root)
        self.assertNotIn(self.app._surface_box, descendants(page))
        self.assertEqual(sum(widget.exists and widget.kind == "Toplevel" for widget in Widget.all), 1)

    def test_history_table_and_export_embed_on_history_page(self):
        page = self.page("成绩与复盘")
        table = next(widget for widget in descendants(page) if widget.kind == "Treeview")
        self.assertIn("5", table.rows)
        self.assertEqual(table.rows["5"][2], "个人最佳")
        self.button("导出所选圈 CSV", page)
        self.button("打开复盘报告", page)
        self.button("标记所选圈路面", page)
        self.assert_belongs_to(self.app._fragment_button, page)
        self.assertEqual(sum(widget.exists and widget.kind == "Toplevel" for widget in Widget.all), 1)

    def test_both_games_offer_only_manual_surface_choices(self):
        self.controller.set_surface_mode = Mock()
        for game, label, mode in (("ac", "干地", "dry"), ("iracing", "湿地", "wet")):
            with self.subTest(game=game):
                self.controller.set_surface_mode.reset_mock()
                self.controller.state.update(game_id=game, surface_mode="auto")
                self.flush()
                self.assertEqual(self.app._surface_box.options["values"], ("干地", "湿地"))
                self.assertEqual(self.app.surface_mode.get(), "")
                self.app.surface_mode.set(label)
                self.app._surface_changed()
                self.controller.set_surface_mode.assert_called_once_with(mode)

    def test_idle_refresh_does_not_rescan_customer_history_or_references(self):
        self.page("成绩与复盘")
        before = (self.controller.get_history.call_count, self.controller.list_references.call_count,
                  self.controller.list_customers.call_count)
        for _ in range(8):
            self.app._refresh()
        self.assertEqual(before, (self.controller.get_history.call_count, self.controller.list_references.call_count,
                                  self.controller.list_customers.call_count))

    def test_close_and_reopen_keep_voice_widgets_and_unsaved_draft(self):
        self.page("声音设置")
        control = self.app._voice_choice_box
        self.app.voice_choice.set(next(label for label, identifier in self.app._voice_choices if identifier == "tracy"))
        self.app._voice_selection_changed()
        original_draft = self.app._voice_draft
        self.app._close_customer_center()
        self.assertFalse(self.app._center["window"].visible)
        self.assertTrue(control.exists)
        self.open()
        self.assertIs(self.app._voice_choice_box, control)
        self.assertEqual(self.app._voice_draft, original_draft)

    def test_same_customer_profile_draft_survives_close_and_reopen(self):
        page = self.page("客户档案")
        panel = self.app._customer_panel
        self.button("新建客户", page).options["command"]()
        panel["nickname"].set("未保存的新客户")
        panel["address"].set("新称呼")
        self.app._close_customer_center()
        self.open()
        self.assertIs(self.app._customer_panel, panel)
        self.assertEqual((panel["nickname"].get(), panel["address"].get()),
                         ("未保存的新客户", "新称呼"))
        self.assertEqual(panel["mode"], "new")
        self.controller.create_customer.assert_not_called()

    def test_embedded_profile_create_updates_header_without_overwriting_old_customer(self):
        page = self.page("客户档案")
        self.button("新建客户", page).options["command"]()
        panel = self.app._customer_panel
        panel["nickname"].set("新客户小周")
        panel["address"].set("小周")
        self.button("创建并使用", page).options["command"]()
        self.flush()
        self.controller.create_customer.assert_called_once_with("新客户小周", "小周")
        self.assertEqual(self.controller.profiles["a" * 32]["nickname"], "测试客户甲")
        self.assertIn("新客户小周", self.app._center["identity"].get())
        self.assertEqual(self.app._center["context"], ("c" * 32, "iracing"))

    def test_old_profile_save_rejects_customer_changed_before_refresh(self):
        page = self.page("客户档案")
        self.app._customer_panel["nickname"].set("不应写给乙")
        command = self.button("保存当前修改", page).options["command"]
        self.controller.select("b" * 32)
        command()
        self.assertIsNone(self.app.tasks.pending)
        self.controller.update_customer.assert_not_called()
        self.assertEqual(self.controller.profiles["b" * 32]["nickname"], "测试客户乙")

    def test_queued_profile_save_rechecks_customer_before_write(self):
        page = self.page("客户档案")
        self.app._customer_panel["nickname"].set("不应写给乙")
        self.button("保存当前修改", page).options["command"]()
        self.controller.select("b" * 32)
        with self.assertLogs(ui.LOGGER, level="ERROR"):
            self.flush()
        self.controller.update_customer.assert_not_called()
        self.assertEqual(self.controller.profiles["b" * 32]["nickname"], "测试客户乙")

    def test_stale_profile_delete_neither_confirms_nor_deletes(self):
        page = self.page("客户档案")
        command = self.button("删除所选客户", page).options["command"]
        self.controller.select("b" * 32)
        with self.assertLogs(ui.LOGGER, level="ERROR"):
            command()
        self.confirm.assert_not_called()
        self.controller.delete_customer.assert_not_called()
        self.assertIsNone(self.app.tasks.pending)

    def test_running_center_and_history_stay_accessible_but_editing_is_locked(self):
        self.controller.state.update(running=True, phase="live")
        self.app._refresh()
        self.assertEqual(self.app._customer_button.options["state"], "normal")
        self.page("客户档案")
        self.controller.cleanup_deleted_customers.assert_not_called()
        for button in self.app._customer_panel["buttons"]:
            self.assertEqual(button.options["state"], "disabled")
        self.assertEqual(self.app._customer_panel["chooser"].options["state"], "disabled")
        for entry in self.app._customer_panel["entries"]:
            self.assertEqual(entry.options["state"], "disabled")
        self.page("声音设置")
        for control in (self.app._voice_style_box, self.app._voice_choice_box, self.app._voice_gain_box,
                        self.app._voice_button, self.app._voice_apply_button):
            self.assertEqual(control.options["state"], "disabled")
        page = self.page("成绩与复盘")
        self.assertTrue(any(widget.rows for widget in descendants(page)))
        self.assertEqual(self.app._fragment_button.options["state"], "normal")
        self.assertEqual(self.app._voice_enabled_checkbox.options["state"], "normal")
        self.app._test_voice()
        self.app._apply_voice()
        self.flush()
        self.controller.test_voice.assert_not_called()
        self.controller.apply_voice.assert_not_called()

    def test_preview_uses_draft_without_applying_then_apply_persists_full_group(self):
        self.page("声音设置")
        self.app.voice_choice.set(next(label for label, identifier in self.app._voice_choices if identifier == "tracy"))
        self.app._voice_selection_changed()
        self.app.voice_style.set("简洁工程师")
        self.app._style_changed()
        self.app.voice_gain.set("24 dB")
        self.app._gain_changed()
        self.app._test_voice()
        preview = self.app._voice_preview
        self.assertEqual(self.app._voice_pause_button.options["state"], "normal")
        self.app._toggle_voice_preview()
        self.assertTrue(preview.paused)
        self.assertEqual(self.app._voice_pause_button.options["text"], "继续试听")
        self.app._toggle_voice_preview()
        self.assertFalse(preview.paused)
        self.flush()
        self.controller.test_voice.assert_called_once_with(
            style="engineer", voice_id="tracy", gain_db=24, preview_control=preview)
        self.assertEqual(self.app._voice_pause_button.options["state"], "disabled")
        self.controller.apply_voice.assert_not_called()
        self.assertEqual(self.controller.state["voice_id"], "huihui")
        self.app._apply_voice()
        self.flush()
        self.controller.apply_voice.assert_called_once_with("engineer", "tracy", gain_db=24)
        self.assertEqual(self.app._voice_active, ("engineer", "tracy", 24))

    def test_closing_customer_center_ends_paused_preview(self):
        self.page("声音设置")
        self.app._test_voice()
        preview = self.app._voice_preview
        self.app._toggle_voice_preview()
        self.app._close_customer_center()
        self.assertTrue(preview.cancelled)
        self.flush()
        self.assertIsNone(self.app._voice_preview)
        self.assertEqual(self.app._voice_pause_button.options["state"], "disabled")
        self.controller.apply_voice.assert_not_called()

    def test_old_history_controls_refuse_new_customer_before_export(self):
        page = self.page("成绩与复盘")
        table = next(widget for widget in descendants(page) if widget.kind == "Treeview")
        table.selected = ("5",)
        table.bindings["<<TreeviewSelect>>"]()
        command = self.button("导出所选圈 CSV", page).options["command"]
        self.controller.select("b" * 32)
        with self.assertLogs(ui.LOGGER, level="ERROR"):
            command()
        self.controller.export_lap.assert_not_called()
        self.show_error.assert_called()

    def test_context_change_destroys_old_data_widgets_but_not_voice_controls(self):
        page = self.page("成绩与复盘")
        old_table = next(widget for widget in descendants(page) if widget.kind == "Treeview")
        voice = self.app._voice_choice_box
        self.controller.select("b" * 32)
        self.flush()
        self.assertFalse(old_table.exists)
        self.assertTrue(voice.exists)
        self.assertIs(self.app._voice_choice_box, voice)
        self.assertTrue(any(widget.kind == "Treeview" and widget.rows for widget in descendants(page)))

    def test_stale_pending_page_result_cannot_mount_under_new_customer(self):
        self.open()
        center = self.app._center
        center["notebook"].select(center["pages"]["成绩与复盘"])
        self.app._load_center_page()
        _name, action, mounted = self.app.tasks.pending
        result = action()
        self.controller.select("b" * 32)
        mounted(result)
        # The rejected old callback did not create a history view for the new identity.
        self.assertFalse(any(widget.kind == "Treeview"
                             for widget in descendants(center["containers"]["成绩与复盘"])))

    def test_old_queued_reference_action_cannot_write_new_customer(self):
        page = self.page("参考圈")
        table = next(widget for widget in descendants(page) if widget.kind == "Treeview")
        table.selected = (next(iter(table.rows)),)
        self.button("停用所选实时参考", page).options["command"]()
        self.controller.select("b" * 32)
        with self.assertLogs(ui.LOGGER, level="ERROR"):
            self.flush()
        self.controller.disable_reference.assert_not_called()
        self.assertTrue(any("客户" in str(call.args) for call in self.show_error.call_args_list))

    def test_reference_enable_confirmation_rechecks_customer_before_submit(self):
        page = self.page("参考圈")
        table = next(widget for widget in descendants(page) if widget.kind == "Treeview")
        table.selected = (next(iter(table.rows)),)

        def switch_during_confirmation(*args, **kwargs):
            self.controller.select("b" * 32)
            return True

        self.confirm.side_effect = switch_during_confirmation
        self.enterContext(patch.object(self.app, "_choose_surface", return_value="dry"))
        with self.assertLogs(ui.LOGGER, level="ERROR"):
            self.button("校验并启用所选实时参考", page).options["command"]()
        self.controller.enable_reference.assert_not_called()
        self.assertIsNone(self.app.tasks.pending)

    def test_unknown_reference_uses_manual_surface_and_known_reference_retains_label(self):
        page = self.page("参考圈")
        table = next(widget for widget in descendants(page) if widget.kind == "Treeview")
        item = next(iter(table.rows))
        table.selected = (item,)
        choose = self.enterContext(patch.object(self.app, "_choose_surface", return_value="wet"))
        self.confirm.return_value = True
        enable = self.button("校验并启用所选实时参考", page).options["command"]
        enable()
        self.flush()
        self.controller.enable_reference.assert_called_once_with(
            "external:7", surface="wet", expected_customer_id="a" * 32, expected_game_id="iracing")
        self.assertEqual(table.rows[item][-2:], ("湿地", "active"))
        self.button("停用所选实时参考", page).options["command"]()
        self.flush()
        enable()
        self.flush()
        choose.assert_called_once()
        self.controller.enable_reference.assert_called_with(
            "external:7", surface=None, expected_customer_id="a" * 32, expected_game_id="iracing")

    def test_unknown_history_surface_is_saved_and_refreshed_with_context(self):
        page = self.page("成绩与复盘")
        table = next(widget for widget in descendants(page) if widget.kind == "Treeview")
        self.assertEqual(table.rows["5"][4], "未知")
        table.selected = ("5",)
        self.enterContext(patch.object(self.app, "_choose_surface", return_value="dry"))
        self.button("标记所选圈路面", page).options["command"]()
        self.flush()
        self.controller.classify_lap_surface.assert_called_once_with(
            5, "dry", expected_customer_id="a" * 32, expected_game_id="iracing")
        self.assertEqual(table.rows["5"][4], "干地")

    def test_single_csv_from_reference_page_still_captures_owner_and_game(self):
        page = self.page("参考圈")
        selected = ui.PROJECT_DIR / "work" / "synthetic_center_import.csv"
        with patch.object(ui.filedialog, "askopenfilename", return_value=str(selected)) as choose:
            self.button("导入参考 CSV", page).options["command"]()
            self.flush()
        choose.assert_called_once()
        self.controller.import_reference.assert_called_once_with(
            selected, expected_customer_id="a" * 32, expected_game_id="iracing")

    def test_fragment_remains_available_running_and_keeps_owner_context(self):
        self.controller.state.update(running=True, phase="live")
        self.app._refresh()
        page = self.page("成绩与复盘")
        self.app._fragment_button.options["command"]()
        self.flush()
        self.controller.request_fragment.assert_called_once_with(
            expected_customer_id="a" * 32, expected_game_id="iracing")
        self.assertIn("不参与个人最佳或有效参考", self.app._vars["task"].get())


if __name__ == "__main__":
    unittest.main()
