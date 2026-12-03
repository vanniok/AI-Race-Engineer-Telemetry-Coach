# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
"""UI clarity and voice selection with fake widgets; no game, database or audio."""
import ctypes
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import desktop_app as tk_ui
import desktop_win32 as native_ui


VOICES = [
    {"id": "huihui", "name": "Microsoft Huihui Desktop", "language": "804", "gender": "Female", "default": True},
    {"id": "tracy", "name": "Microsoft Tracy Desktop", "language": "c04", "gender": "Female", "default": False},
    {"id": "zira", "name": "Microsoft Zira Desktop", "language": "409", "gender": "Female", "default": False},
]


class FakeVar:
    def __init__(self, *args, value="", **kwargs):
        self.value = value

    def get(self):
        return self.value

    def set(self, value):
        self.value = value


class FakeWidget:
    created = []

    def __init__(self, *args, **kwargs):
        self.options = kwargs
        self.visible = False
        self.created.append(self)

    def configure(self, *args, **kwargs):
        self.options.update(kwargs)

    def pack(self, **kwargs):
        self.visible = True

    def pack_forget(self):
        self.visible = False

    def winfo_exists(self):
        return True

    def winfo_reqwidth(self):
        return 100

    def winfo_reqheight(self):
        return 28

    def winfo_children(self):
        return []

    def theme_names(self):
        return []

    def __getattr__(self, name):
        return lambda *args, **kwargs: None


class FakeNative:
    def __init__(self):
        self.items = {}
        self.width, self.height = 824, 581

    def window(self, kind, text, style, x, y, width, height, parent=None, identifier=0, extended=0):
        handle = len(self.items) + 1
        self.items[handle] = {"kind": kind, "text": text, "choices": [], "selected": -1,
                              "rect": (x, y, width, height), "visible": True, "enabled": True}
        return handle

    def SendMessageW(self, handle, message, wparam, lparam):
        item = self.items[handle]
        if message == native_ui.CB_ADDSTRING:
            item["choices"].append(ctypes.wstring_at(lparam))
        elif message == native_ui.CB_RESETCONTENT:
            item["choices"] = []
        elif message == native_ui.CB_SETCURSEL:
            item["selected"] = wparam
        elif message == native_ui.CB_GETCURSEL:
            return item["selected"]
        elif message == native_ui.EM_SETCUEBANNER:
            item["cue"] = ctypes.wstring_at(lparam)
        return 0

    def SetWindowTextW(self, handle, text):
        self.items[handle]["text"] = text

    def EnableWindow(self, handle, enabled):
        self.items[handle]["enabled"] = bool(enabled)

    def ShowWindow(self, handle, value):
        self.items[handle]["visible"] = bool(value)

    def MoveWindow(self, handle, x, y, width, height, repaint):
        self.items[handle]["rect"] = (x, y, width, height)

    def GetClientRect(self, handle, rect):
        rect._obj.right, rect._obj.bottom = self.width, self.height

    def SetTimer(self, *args):
        return 1

    def __getattr__(self, name):
        return lambda *args: None


class UiClarityTests(unittest.TestCase):
    def test_recording_status_does_not_infer_recording_from_game_timer(self):
        base = {"connected": True, "current_lap_time": 31, "recording": False}
        for phase, expected in (("pit", "维修区"), ("waiting_line", "等待有效过线"),
                                ("live", "等待有效过线"), ("paused", "暂停 / 回放"), ("replay", "暂停 / 回放")):
            self.assertIn(expected, tk_ui.recording_status_text({**base, "phase": phase}))
        self.assertIn("记录中", tk_ui.recording_status_text({**base, "recording": True, "phase": "recording"}))
        self.assertIn("未连接", tk_ui.recording_status_text({**base, "connected": False, "recording": True}))
        for connected in (False, True):
            self.assertEqual(tk_ui.recording_status_text({**base, "phase": "stopping", "connected": connected}),
                             "正在停止 · 已停止记录")
        self.assertEqual(tk_ui.game_lap_time_text({**base, "timer_source": "game"}), "0:31.000")
        self.assertEqual(tk_ui.game_lap_time_text({**base, "timer_source": "unavailable"}), "—")
        self.assertEqual(tk_ui.game_lap_time_text({"timer_source": "measured"}), "—")
        self.assertEqual(tk_ui.lap_timer_label({"timer_source": "measured"}), "教练估算计时")
        for source in ("game", "unavailable", None):
            self.assertEqual(tk_ui.lap_timer_label({"timer_source": source}), "游戏圈内计时")
        self.assertIs(native_ui.recording_status_text, tk_ui.recording_status_text)

    def test_surface_status_separates_pending_choice_from_effective_game_data(self):
        selected = {"running": True, "surface_mode": "wet"}
        self.assertEqual(tk_ui.surface_status_text(selected), "当前生效：未知 · 等待下一有效圈")
        self.assertEqual(tk_ui.surface_status_text({**selected, "surface": "dry", "surface_source": "game"}),
                         "当前生效：干地（游戏遥测）")
        self.assertEqual(tk_ui.surface_status_text({**selected, "surface": "wet", "surface_source": "manual"}),
                         "当前生效：湿地（手动）")

    def test_voice_labels_keep_automatic_default_and_distinguish_languages(self):
        choices = tk_ui.voice_choices(VOICES + [VOICES[0], {"id": "male", "gender": "Male"}])
        self.assertEqual(choices[0], (tk_ui.AUTO_VOICE_LABEL, None))
        self.assertEqual([identifier for _, identifier in choices], [None, "huihui", "tracy", "zira"])
        for (label, _), language in zip(choices[1:], ("普通话", "粤语", "英语，用于英语播报")):
            self.assertIn(language, label)
        self.assertEqual(tk_ui.available_voice_records(object()), [])
        self.assertEqual(tk_ui.voice_selection_hint(choices, "zira"), "Zira 英语；中文提示自动回退")
        self.assertEqual(tk_ui.voice_selection_hint(choices, "tracy"), tk_ui.DEFAULT_VOICE_HINT)


class UiWindowTests(unittest.TestCase):
    def setUp(self):
        self.state = {"game_id": "ac", "connected": False, "running": False,
                      "voice_id": None, "phase": "idle", "timer_source": "unavailable"}
        self.voice_threads, self.selected, self.styles, self.tested, self.applied = [], [], [], [], []
        self.controller = SimpleNamespace(snapshot=lambda: dict(self.state), list_voices=self.list_voices,
                                          set_voice_id=self.selected.append, set_voice_style=self.styles.append,
                                          set_surface_mode=lambda mode: self.state.update(surface_mode=mode),
                                          apply_voice=self.apply_voice,
                                          test_voice=lambda **kwargs: self.tested.append(kwargs.get(
                                              "voice_id", self.selected[-1] if self.selected else self.state.get("voice_id"))) or 0)

    def apply_voice(self, style, voice_id, gain_db=None):
        self.applied.append((style, voice_id))
        self.state.update(voice_style=style, voice_id=voice_id)

    def list_voices(self):
        self.voice_threads.append(threading.get_ident())
        return VOICES

    def wait_for_voices(self, app, attr):
        deadline = time.monotonic() + 2
        while getattr(app, attr).busy and time.monotonic() < deadline:
            app._refresh()
            threading.Event().wait(.001)
        app._refresh()
        self.assertFalse(getattr(app, attr).busy)
        self.assertEqual(len(self.voice_threads), 1)
        self.assertNotEqual(self.voice_threads[0], threading.get_ident())

    def tk_app(self):
        FakeWidget.created = []
        self.enterContext(patch.multiple(tk_ui.tk, StringVar=FakeVar, BooleanVar=FakeVar, Text=FakeWidget, Toplevel=FakeWidget))
        self.enterContext(patch.multiple(tk_ui.ttk, Style=FakeWidget, Frame=FakeWidget, Label=FakeWidget,
                                         LabelFrame=FakeWidget, Button=FakeWidget, Checkbutton=FakeWidget, Notebook=FakeWidget,
                                         Combobox=FakeWidget, Scrollbar=FakeWidget))
        return tk_ui.DesktopApp(FakeWidget(), self.controller)

    def native_app(self):
        app = object.__new__(native_ui.NativeDesktop)
        app.controller, app.user32 = self.controller, FakeNative()
        app.fonts = {"normal": 1, "title": 2, "number": 3}
        app.class_name, app.hwnd = "fixture", None
        app._window = app.user32.window
        app.tasks, app.voice_tasks = tk_ui.BackgroundTask(), tk_ui.BackgroundTask()
        app.voice_options = tk_ui.voice_choices([])
        app.controls, app.actions, app.report_edits, app.panel_actions = {}, {}, {}, {}
        app.action_handles, app.callback_errors = [], []
        app.snapshot = {}
        app.input_game = "ac"
        app.task_message = app.error = ""
        app.closing = app.close_started = app.destroyed = app.stop_requested = app.smoke_test = False
        app.garage_panel = None
        app.child_windows = set()
        app.build()
        return app

    def test_tk_loads_voices_and_requires_stopped_draft_apply(self):
        app = self.tk_app()
        self.wait_for_voices(app, "_voice_tasks")
        self.assertEqual(len(app._voice_choice_box.options["values"]), 4)
        self.state.update(running=True, connected=True, phase="recording", recording=True)
        app._refresh()
        app.voice_choice.set(app._voice_choices[2][0])
        app.voice_style.set("简洁工程师")
        app._voice_selection_changed()
        app._style_changed()
        self.assertEqual((self.selected, self.styles), ([], []))
        self.assertEqual(app._voice_draft, ("friendly", None, 18))
        app._test_voice()
        self.assertEqual(self.tested, [])
        self.assertEqual(app._voice_button.options["state"], "disabled")
        self.assertEqual(app._voice_choice_box.options["state"], "disabled")
        self.assertEqual(app._voice_style_box.options["state"], "disabled")
        self.state.update(running=False)
        app._refresh()
        app.voice_choice.set(app._voice_choices[2][0])
        app._voice_selection_changed()
        app.voice_style.set("简洁工程师")
        app._style_changed()
        app._test_voice()
        deadline = time.monotonic() + 2
        while app.tasks.busy and time.monotonic() < deadline:
            app._refresh()
            threading.Event().wait(.001)
        self.assertEqual(self.tested, ["tracy"])
        self.assertEqual(self.applied, [])
        self.assertIsNone(self.state["voice_id"])
        self.assertIn("待应用", app._vars["voice_apply_status"].get())
        app._apply_voice()
        deadline = time.monotonic() + 2
        while app.tasks.busy and time.monotonic() < deadline:
            app._refresh()
            threading.Event().wait(.001)
        self.assertEqual(self.applied, [("engineer", "tracy")])
        self.assertEqual(app._vars["voice_apply_status"].get(), "已应用：Tracy（粤语） · 简洁工程师 · 增强 18 dB")

    def test_tk_surface_selector_is_available_before_connection_and_during_recording(self):
        app = self.tk_app()
        self.assertTrue(app._surface_box.visible)
        self.assertEqual(app._surface_box.options["values"], ("自动", "干地", "湿地"))
        app.surface_mode.set("湿地")
        app._surface_changed()
        self.assertEqual(self.state["surface_mode"], "wet")
        self.state.update(game_id="ac", connected=True, running=True, phase="pit",
                          surface="dry", surface_source="game", current_lap_time=35, timer_source="game")
        app._refresh()
        self.assertEqual(app._surface_box.options["state"], "readonly")
        self.assertEqual(app.surface_mode.get(), "湿地")
        self.assertEqual(app._vars["surface"].get(), "当前生效：干地（游戏遥测）")
        self.assertEqual(app._vars["current"].get(), "0:35.000")
        self.assertIn("维修区", app._vars["recording"].get())
        self.state.update(connected=False, surface="unknown", surface_source="unknown")
        app._refresh()
        self.assertTrue(app._surface_box.visible)
        self.assertEqual(app.surface_mode.get(), "湿地")
        texts = [widget.options.get("text", "") for widget in FakeWidget.created]
        self.assertNotIn("导入参考 CSV", texts)
        self.assertIn(tk_ui.SURFACE_HINT, texts)
        self.assertEqual(app._vars["timer_label"].get(), "游戏圈内计时")
        self.state.update(timer_source="measured", current_lap_time=36.5, voice_id="zira")
        self.wait_for_voices(app, "_voice_tasks")
        self.assertEqual(app._vars["timer_label"].get(), "教练估算计时")
        self.assertEqual(app._vars["current"].get(), "0:36.500")
        self.assertEqual(app._vars["voice_hint"].get(), "Zira 英语；中文提示自动回退")

    def test_native_loads_voices_and_keeps_selector_active_while_running(self):
        app = self.native_app()
        self.wait_for_voices(app, "voice_tasks")
        self.state.update(running=True, connected=True, phase="waiting_line")
        app._refresh()
        combo = app.controls["voice_choice"]
        app.user32.SendMessageW(combo, native_ui.CB_SETCURSEL, 3, 0)
        app._window_proc(app.hwnd, native_ui.WM_COMMAND, 203 | (1 << 16), combo)
        self.assertEqual(self.selected[-1], "zira")
        self.assertEqual(app.user32.items[app.controls["voice_change_hint"]]["text"], "Zira 英语；中文提示自动回退")
        self.assertTrue(app.user32.items[combo]["enabled"])
        self.assertFalse(app.user32.items[app.controls["test_voice"]]["enabled"])
        app._test_voice()
        self.assertEqual(self.tested, [])
        self.assertIn("等待有效过线", app.user32.items[app.controls["recording"]]["text"])
        self.assertIn("游戏计时： —", app.user32.items[app.controls["current"]]["text"])
        self.state.update(timer_source="measured", current_lap_time=62.5)
        app._refresh()
        self.assertEqual(app.user32.items[app.controls["current"]]["text"], "教练估算计时： 1:02.500")

    def test_native_small_window_fits_actions_and_surface_controls(self):
        app = self.native_app()
        self.state.update(game_id="ac", connected=True, phase="pit", surface="dry", surface_source="game")
        app._refresh()
        items = app.user32.items
        self.assertEqual(items[app.controls["lap_label"]]["text"], "个人圈 ID：")
        self.assertEqual(items[app.controls["ref_label"]]["text"], "对比圈 ID：")
        for name, cue in (("lap_id", "最新"), ("ref_id", "自动")):
            self.assertEqual(items[app.controls[name]]["text"], "")
            self.assertEqual(items[app.controls[name]]["cue"], cue)
        combo = app.controls["surface_mode"]
        self.assertTrue(items[combo]["visible"])
        self.assertEqual(items[combo]["choices"], ["自动", "干地", "湿地"])
        app.user32.SendMessageW(combo, native_ui.CB_SETCURSEL, items[combo]["choices"].index("湿地"), 0)
        app._window_proc(app.hwnd, native_ui.WM_COMMAND, 202 | (1 << 16), combo)
        self.assertEqual(self.state["surface_mode"], "wet")
        self.assertIn("干地（游戏遥测）", items[app.controls["surface_status"]]["text"])
        for name in ("recent", "diagnostics", "laps", "review", "messages"):
            x, y, width, height = items[app.controls[name]]["rect"]
            self.assertLessEqual(x + width, app.user32.width)
            self.assertLessEqual(y + height, app.user32.height)
        messages_y = items[app.controls["messages"]]["rect"][1]
        self.assertGreater(messages_y, items[app.controls["review"]]["rect"][1] + 30)
        self.state["connected"] = False
        app._refresh()
        self.assertTrue(items[combo]["visible"])
        self.assertEqual(items[combo]["choices"][items[combo]["selected"]], "湿地")
        self.assertNotIn("refs", app.controls)
        self.assertNotIn("import", app.controls)


if __name__ == "__main__":
    unittest.main()
