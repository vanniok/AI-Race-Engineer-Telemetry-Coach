# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
"""Diagnostic UI wiring with memory fixtures; no game, audio, credentials or driver DB."""
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import desktop_app
import desktop_win32


SIMULATED_HOME = desktop_app.PROJECT_DIR / "work" / "diagnostics-ui-home"


class IsolatedHomeTests(unittest.TestCase):
    def setUp(self):
        home = patch.object(Path, "home", return_value=SIMULATED_HOME)
        home.start()
        self.addCleanup(home.stop)


class FakeController:
    def __init__(self):
        self.calls = []
        self.info = {"device_id": "fixture-device", "device_alias": "店A-01", "app_version": "fixture-v1",
                     "session_id": "fixture-session", "log_path": "work/fixture.log", "logs": "fixture log"}

    def diagnostics_info(self):
        self.calls.append(("info",))
        return dict(self.info)

    def set_device_alias(self, alias):
        self.calls.append(("alias", alias))
        self.info["device_alias"] = alias
        return dict(self.info)

    def export_diagnostics(self, note):
        self.calls.append(("export", note))
        return desktop_app.app_root() / "fixture-diagnostics.zip"


class Variable:
    instances = []

    def __init__(self, *args, value="", **kwargs):
        self.value = value
        self.instances.append(self)

    def get(self):
        return self.value

    def set(self, value):
        self.value = value


class Widget:
    instances = []

    def __init__(self, *args, **kwargs):
        self.options, self.exists, self.text, self.writes = kwargs, True, "", 0
        self.protocols = {}
        self.instances.append(self)

    def configure(self, **kwargs):
        self.options.update(kwargs)
        self.writes += 1

    def winfo_exists(self):
        return self.exists

    def destroy(self):
        self.exists = False

    def protocol(self, name, action):
        self.protocols[name] = action

    def get(self, *args):
        return self.text

    def delete(self, *args):
        self.text = ""
        self.writes += 1

    def insert(self, index, text, *args):
        self.text = text
        self.writes += 1

    def __getattr__(self, name):
        if name in {"pack", "grid", "columnconfigure", "rowconfigure", "title", "geometry", "minsize",
                    "deiconify", "lift", "see", "yview", "set"}:
            return lambda *args, **kwargs: None
        raise AttributeError(name)


class DiagnosticsHelpersTests(IsolatedHomeTests):
    def test_smoke_has_no_real_diagnostics_or_device_identity(self):
        info = desktop_app.diagnostics_info(desktop_app._SmokeController())
        self.assertFalse(info["enabled"])
        self.assertIn("当前自检未启用诊断", info["logs"])
        self.assertNotIn("device_id", info)

    def test_identity_and_success_message_are_explicit(self):
        info = FakeController().info
        text = desktop_app.diagnostics_identity_text(info)
        for value in ("fixture-v1", "fixture-session", "work/fixture.log"):
            self.assertIn(value, text)
        path = desktop_app.export_diagnostics_local(FakeController(), "12:34 窗口卡住")
        self.assertEqual(path, desktop_app.app_root() / "fixture-diagnostics.zip")
        message = desktop_app.diagnostics_export_message(path)
        self.assertIn(str(path), message)
        self.assertIn("请将ZIP与问题发生时间/现象反馈", message)

    def test_export_rejects_paths_outside_desktop_and_non_zip(self):
        for result in (SIMULATED_HOME / "exports" / "outside.zip", SIMULATED_HOME / "Desktop" / "bad.txt"):
            controller = SimpleNamespace(export_diagnostics=lambda note, result=result: result)
            with self.assertRaises(ValueError):
                desktop_app.export_diagnostics_local(controller, "fixture")


class TkDiagnosticsTests(IsolatedHomeTests):
    def setUp(self):
        super().setUp()
        Widget.instances, Variable.instances = [], []
        self.tk_patch = patch.multiple(desktop_app.tk, Toplevel=Widget, Text=Widget, StringVar=Variable)
        self.ttk_patch = patch.multiple(desktop_app.ttk, Frame=Widget, LabelFrame=Widget, Label=Widget,
                                       Entry=Widget, Scrollbar=Widget, Button=Widget)
        self.tk_patch.start()
        self.ttk_patch.start()
        self.addCleanup(self.tk_patch.stop)
        self.addCleanup(self.ttk_patch.stop)
        self.app = object.__new__(desktop_app.DesktopApp)
        self.app.root = Widget()
        self.app.controller = FakeController()
        self.app.tasks = SimpleNamespace(busy=False)
        self.app._closing = self.app._destroyed = self.app._stop_requested = False
        self.app._diagnostics_panel = None
        self.app._data_windows = []
        self.app._surface_box = Widget()
        self.app._last_snapshot = {"game_id": "iracing", "running": False}
        self.app._buttons = []
        for name in ("_start_button", "_stop_button", "_voice_button", "_garage_button", "_diagnostics_button"):
            button = Widget()
            setattr(self.app, name, button)
            self.app._buttons.append(button)
        self.app._vars = {"error": Variable(), "task": Variable()}
        self.jobs = []
        self.app._task = lambda *args: self.jobs.append(args)

    def test_button_is_available_in_both_games_and_when_stopped(self):
        for game in ("iracing", "ac"):
            for running in (False, True):
                self.app._last_snapshot = {"game_id": game, "running": running}
                self.app._update_buttons()
                self.assertEqual(self.app._diagnostics_button.options["state"], "normal")
        self.app.tasks.busy = True
        self.app._update_buttons()
        self.assertEqual(self.app._diagnostics_button.options["state"], "disabled")

    def test_window_queues_io_and_ignores_callbacks_after_close(self):
        self.app._diagnostics_window(self.app.controller.info)
        panel = self.app._diagnostics_panel
        self.assertNotIn(panel["window"], self.app._data_windows)
        alias = next(value for value in Variable.instances if value.get() == "店A-01")
        alias.set("店B-02")
        panel["save"].options["command"]()
        self.assertEqual(self.app.controller.calls, [])
        name, action, callback = self.jobs.pop()
        alias.set("later edit")
        result = action()
        self.assertEqual(self.app.controller.calls, [("alias", "店B-02")])
        panel["window"].protocols["WM_DELETE_WINDOW"]()
        writes = sum(widget.writes for widget in Widget.instances)
        callback(result)
        self.assertEqual(sum(widget.writes for widget in Widget.instances), writes)
        self.assertIsNone(self.app._diagnostics_panel)

    def test_export_captures_note_and_displays_full_desktop_path(self):
        self.app._diagnostics_window(self.app.controller.info)
        note = next(widget for widget in Widget.instances if widget.options.get("height") == 3)
        note.text = "12:34 窗口卡住"
        self.app._diagnostics_panel["export"].options["command"]()
        self.assertEqual(self.app.controller.calls, [])
        name, action, callback = self.jobs.pop()
        note.text = "later edit"
        path = action()
        callback(path)
        self.assertEqual(path, desktop_app.app_root() / "fixture-diagnostics.zip")
        self.assertEqual(self.app.controller.calls, [("export", "12:34 窗口卡住")])
        self.assertTrue(any(str(path) in str(value.get()) and "请将ZIP" in str(value.get()) for value in Variable.instances))

    def test_smoke_window_disables_unavailable_actions(self):
        self.app.controller = desktop_app._SmokeController()
        self.app._diagnostics_window(desktop_app.diagnostics_info(self.app.controller))
        for name in ("save", "export"):
            self.assertEqual(self.app._diagnostics_panel[name].options["state"], "disabled")

    def test_callback_exception_is_logged_with_trace(self):
        with patch.object(desktop_app.messagebox, "showerror"), self.assertLogs("desktop_app", level="ERROR") as logs:
            try:
                raise ValueError("fixture callback")
            except ValueError as exc:
                self.app._report_callback_exception(type(exc), exc, exc.__traceback__)
        self.assertIn("Unhandled Tk callback", "\n".join(logs.output))
        self.assertIsNotNone(logs.records[0].exc_info)


class NativeDiagnosticsTests(IsolatedHomeTests):
    def setUp(self):
        super().setUp()
        self.app = object.__new__(desktop_win32.NativeDesktop)
        self.app.controller = FakeController()
        self.app.hwnd, self.app.class_name = 1, "fixture"
        self.app.diagnostics_panel = self.app.garage_panel = None
        self.app.controls, self.app.actions, self.app.panel_actions, self.app.report_edits = {}, {}, {}, {}
        self.app.action_handles, self.app.garage_children = [], set()
        self.app.next_panel_action = 1000
        self.app.tasks = SimpleNamespace(busy=False)
        self.app.snapshot = {"game_id": "ac", "running": False}
        self.app.closing = self.app.destroyed = self.app.stop_requested = False
        self.app.smoke_test = True
        self.values, self.moves, self.enabled = {}, {}, {}

        def window(kind, text, *args, **kwargs):
            handle = len(self.values) + 10
            self.values[handle] = text
            return handle

        def rectangle(handle, rect):
            rect._obj.right, rect._obj.bottom = 824, 581

        self.app._window = window
        self.app.user32 = SimpleNamespace(
            GetClientRect=rectangle, ShowWindow=lambda *args: None, UpdateWindow=lambda *args: None,
            SendMessageW=lambda *args: 0,
            MoveWindow=lambda handle, x, y, w, h, repaint: self.moves.update({handle: (x, y, w, h)}),
            EnableWindow=lambda handle, value: self.enabled.update({handle: bool(value)}),
            SetWindowTextW=lambda handle, text: self.values.update({handle: text}),
            GetWindowTextLengthW=lambda handle: len(self.values[handle]),
            GetWindowTextW=lambda handle, buffer, size: setattr(buffer, "value", self.values[handle]),
            DefWindowProcW=lambda *args: 0)
        self.jobs = []
        self.app._job = lambda *args: self.jobs.append(args)

    def command(self, name):
        handle = self.app.diagnostics_panel["controls"][name]
        identifier = next(identifier for identifier, button in self.app.panel_actions[self.app.diagnostics_panel["hwnd"]] if button == handle)
        self.app.actions[identifier]()

    def test_export_is_queued_and_destroyed_panel_drops_result(self):
        self.app._diagnostics_window(self.app.controller.info)
        panel = self.app.diagnostics_panel
        self.assertNotIn(panel["hwnd"], self.app.report_edits)
        self.values[panel["controls"]["note"]] = "12:34 fixture issue"
        self.command("export")
        self.assertEqual(self.app.controller.calls, [])
        name, action, callback = self.jobs.pop()
        result = action()
        self.assertEqual(result, desktop_app.app_root() / "fixture-diagnostics.zip")
        self.app._window_proc(panel["hwnd"], desktop_win32.WM_DESTROY, 0, 0)
        self.assertIsNone(self.app.diagnostics_panel)
        self.assertNotIn(panel["hwnd"], self.app.panel_actions)
        before = dict(self.values)
        callback(result)
        self.assertEqual(self.values, before)

    def test_main_minimum_size_contains_controls_with_surface_selector(self):
        for name in ("title", "subtitle", "switch_hint", "connection", "identity", "reference", "recording", "iracing", "ac", "start", "stop", "current", "last", "best", "voice", "style_label", "style", "test_voice", "voice_hint", "voice_choice_label", "voice_choice", "voice_change_hint", "surface_label", "surface_mode", "surface_status", "csv_hint", "csv_label", "csv", "csv_choose", "import", "refs", "recent", "garage", "diagnostics", "laps", "lap_label", "lap_id", "ref_label", "ref_id", "review", "disable", "enable", "messages"):
            self.app.controls[name] = len(self.app.controls) + 100
        for connected in (False, True):
            self.app.snapshot = {"game_id": "ac", "connected": connected}
            self.app._layout_main(824, 581)
            for name, handle in self.app.controls.items():
                x, y, width, height = self.moves[handle]
                if name in {"style", "voice_choice", "surface_mode"}:
                    height = 30  # Win32 combo height includes its closed dropdown list.
                self.assertLessEqual(x + width, 824, name)
                self.assertLessEqual(y + height, 581, name)
            self.assertGreater(self.moves[self.app.controls["diagnostics"]][0], self.moves[self.app.controls["garage"]][0])
            voice = self.moves[self.app.controls["test_voice"]]
            surface_status = self.moves[self.app.controls["surface_status"]]
            self.assertLessEqual(voice[1] + voice[3], surface_status[1])

    def test_native_failure_keeps_exception_context(self):
        with self.assertLogs("desktop_win32", level="ERROR") as logs:
            self.app._fail(ValueError("fixture failure"))
        self.assertIn("Native desktop operation failed", logs.output[0])
        self.assertIsNotNone(logs.records[0].exc_info)


class DesktopStartupTests(IsolatedHomeTests):
    def test_smoke_avoids_diagnostics_initialization_and_closes_controller(self):
        with patch.object(desktop_app, "_run_application", return_value=7) as run, patch.object(desktop_app._SmokeController, "close", return_value=True) as close:
            self.assertEqual(desktop_app.main(["--smoke-test"]), 7)
            self.assertIsInstance(run.call_args.args[1], desktop_app._SmokeController)
            close.assert_called_once_with(timeout=6)

    def test_live_startup_closes_service_when_controller_creation_fails(self):
        events = []
        service = SimpleNamespace(close=lambda: events.append("service-close"))
        modules = {"diagnostics": SimpleNamespace(DiagnosticsService=lambda: service),
                   "app_controller": SimpleNamespace(SessionController=lambda **kwargs: (_ for _ in ()).throw(ValueError("fixture startup")))}
        with patch.dict("sys.modules", modules), self.assertLogs("desktop_app", level="ERROR") as logs:
            with self.assertRaises(ValueError):
                desktop_app.main([])
        self.assertEqual(events, ["service-close"])
        self.assertIn("Desktop startup or application failed", logs.output[0])

    def test_unavailable_diagnostics_does_not_prevent_desktop(self):
        events = []
        controller = SimpleNamespace(stop=lambda: events.append("stop"), close=lambda **kwargs: events.append("close"))
        def construct(**kwargs):
            self.assertIsNone(kwargs["diagnostics"])
            return controller
        modules = {"diagnostics": SimpleNamespace(DiagnosticsService=lambda: (_ for _ in ()).throw(OSError("fixture readonly"))),
                   "app_controller": SimpleNamespace(SessionController=construct)}
        with patch.dict("sys.modules", modules), patch.object(desktop_app, "_run_application", return_value=0), self.assertLogs("desktop_app", level="WARNING"):
            self.assertEqual(desktop_app.main([]), 0)
        self.assertEqual(events, ["stop", "close"])


if __name__ == "__main__":
    unittest.main()
