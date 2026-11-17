# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
"""Garage 61 directory UI fixtures; no windows, credentials, network, game or audio."""
import ctypes
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import desktop_app
import desktop_win32


def snapshot(**changes):
    return {"game_id": "iracing", "connected": True, "session_id": "session-a",
            "car_model": "fixture-car", "track_name": "fixture-track / GP",
            "iracing_car_id": 42, "iracing_track_id": 51, **changes}


def catalog(**changes):
    return {"cars": [{"id": 1007, "name": "Fixture car"}],
            "tracks": [{"id": 3009, "name": "Fixture track", "variant": "GP"}],
            "selection": {"car_id": 1007, "track_id": 3009, "message": "精确匹配当前会话。"},
            "identity": snapshot(), **changes}


class CatalogSelectionTests(unittest.TestCase):
    def test_both_backends_use_the_same_selection_policy(self):
        self.assertIs(desktop_win32.garage61_catalog_view, desktop_app.garage61_catalog_view)

    def test_id_selection_uses_full_labels_and_shows_counts(self):
        value = desktop_app.garage61_catalog_view(catalog(), snapshot())
        self.assertEqual((value["car_label"], value["track_label"]),
                         ("1007 | Fixture car", "3009 | Fixture track / GP"))
        self.assertIn("1 个车型、1 个赛道 / 布局", value["message"])
        self.assertIn("精确匹配", value["message"])

    def test_label_selection_and_missing_or_invalid_selection_keep_catalog(self):
        value = catalog(selection={"car_label": "1007 | Fixture car", "track_label": "3009 | Fixture track / GP"})
        self.assertEqual(desktop_app.garage61_catalog_view(value, snapshot())["car_label"], "1007 | Fixture car")
        for selection in (None, {}, {"car_id": 100, "track_id": 300}):
            with self.subTest(selection=selection):
                view = desktop_app.garage61_catalog_view(catalog(selection=selection), snapshot())
                self.assertEqual((view["car_label"], view["track_label"]), ("", ""))
                self.assertEqual(len(view["cars"]), 1)
                self.assertEqual(len(view["tracks"]), 1)
                self.assertIn("选择", view["message"])
                self.assertEqual(desktop_app.garage61_query_ids("1007", "3009"), (1007, 3009))

    def test_async_session_car_or_layout_change_drops_selection_but_keeps_lists(self):
        for changes in ({"session_id": "session-b"}, {"car_model": "other"},
                        {"track_name": "fixture-track / Indy"}, {"iracing_car_id": 43},
                        {"iracing_track_id": 52}):
            with self.subTest(changes=changes):
                view = desktop_app.garage61_catalog_view(catalog(), snapshot(**changes))
                self.assertTrue(view["stale"])
                self.assertEqual((view["car_label"], view["track_label"]), ("", ""))
                self.assertTrue(view["cars"] and view["tracks"])
                self.assertIn("重新读取目录", view["message"])

    def test_online_panel_checks_session_and_explicit_local_names(self):
        desktop_app.ensure_garage61_panel_context(snapshot(), snapshot(), "fixture-car", "fixture-track / GP")
        for current, car, track in ((snapshot(session_id="new"), None, None),
                                    (snapshot(), "other-car", None),
                                    (snapshot(), None, "fixture-track / Indy")):
            with self.subTest(current=current, car=car, track=track):
                with self.assertRaisesRegex(ValueError, "重新打开"):
                    desktop_app.ensure_garage61_panel_context(snapshot(), current, car, track)

    def test_offline_explicit_identifiers_are_allowed(self):
        offline = snapshot(connected=False, session_id="historic", iracing_car_id=None, iracing_track_id=None)
        desktop_app.ensure_garage61_panel_context(snapshot(), offline, "manual-car", "manual-track")
        self.assertFalse(desktop_app.garage61_catalog_view(catalog(), offline)["stale"])
        with self.assertRaises(ValueError):
            desktop_app.ensure_garage61_panel_context(snapshot(), {**offline, "game_id": "ac"})

    def test_query_requires_two_parseable_ids_or_explains_waiting_inline(self):
        for car, track in (("", ""), ("1007", ""), ("-1", "3009")):
            with self.assertRaisesRegex(ValueError, "选择车型及具体赛道布局"):
                desktop_app.garage61_query_ids(car, track)
        with self.assertRaisesRegex(ValueError, "等待目录加载"):
            desktop_app.garage61_query_ids("1007", "3009", busy=True)


class FakeVar:
    def __init__(self, value="", **kwargs):
        self.value = value

    def get(self):
        return self.value

    def set(self, value):
        self.value = value


class FakeWidget:
    created = []

    def __init__(self, *args, **kwargs):
        self.options = kwargs
        self.text = ""
        self.created.append(self)

    def configure(self, **kwargs):
        self.options.update(kwargs)

    def winfo_exists(self):
        return True

    def insert(self, position, value):
        self.text += value

    def delete(self, *args):
        self.text = ""

    def __getattr__(self, name):
        return lambda *args, **kwargs: None


class FakeNative:
    def __init__(self):
        self.controls = {}

    def window(self, kind, text, *args):
        handle = len(self.controls) + 1
        self.controls[handle] = {"text": text, "items": [], "kind": kind}
        return handle

    def GetWindowTextLengthW(self, handle):
        return len(self.controls[handle]["text"])

    def GetWindowTextW(self, handle, buffer, length):
        buffer.value = self.controls[handle]["text"]

    def SetWindowTextW(self, handle, text):
        self.controls[handle]["text"] = str(text)

    def SendMessageW(self, handle, message, wparam, lparam):
        item = self.controls[handle]
        if message == desktop_win32.CB_RESETCONTENT:
            item["items"] = []
            item["text"] = ""
        elif message == desktop_win32.CB_ADDSTRING:
            item["items"].append(ctypes.wstring_at(lparam))
        elif message == desktop_win32.CB_SETCURSEL:
            item["text"] = item["items"][wparam] if wparam >= 0 else ""
        return 0

    def __getattr__(self, name):
        return lambda *args: 0


class CatalogWindowTests(unittest.TestCase):
    def controller(self):
        self.current = snapshot()
        self.catalog_calls = []
        self.lap_queries = []
        return SimpleNamespace(snapshot=lambda: self.current,
                               garage61_catalog=lambda: self.catalog_calls.append("worker") or catalog(),
                               check_garage61=lambda: {},
                               garage61_find_laps=lambda *args: self.lap_queries.append(args) or [])

    def tk_window(self, configured):
        app = object.__new__(desktop_app.DesktopApp)
        app.controller = self.controller()
        app.root = object()
        app._data_windows, app._buttons = [], []
        app.tasks = SimpleNamespace(busy=False)
        app._update_buttons = lambda: None
        app._task = lambda *args: self.jobs.append(args)
        app._button = lambda parent, title, command: FakeWidget(text=title, command=command)
        self.jobs = []
        FakeWidget.created = []
        with patch.multiple(desktop_app.tk, Toplevel=FakeWidget, StringVar=FakeVar, Text=FakeWidget), \
                patch.multiple(desktop_app.ttk, Frame=FakeWidget, Label=FakeWidget, Entry=FakeWidget,
                               Combobox=FakeWidget, Scrollbar=FakeWidget):
            app._garage61_window({"configured": configured})
        combos = [w for w in FakeWidget.created if "textvariable" in w.options and "values" not in w.options
                  and not w.options.get("show") and "wraplength" not in w.options]
        # The directory comboboxes precede the two local-identity entries.
        return app, combos[:2]

    def native_window(self, configured):
        app = object.__new__(desktop_win32.NativeDesktop)
        app.controller = self.controller()
        app.garage_panel = None
        app.panel_actions, app.actions = {}, {}
        app.action_handles = []
        app.next_panel_action = 500
        app.class_name, app.hwnd = "fixture", 0
        app.tasks = SimpleNamespace(busy=False)
        app.closing = False
        native = FakeNative()
        app.user32 = native
        app._window = native.window
        app._enable_actions = lambda *args: None
        self.jobs = []
        app._job = lambda *args: self.jobs.append(args)
        app._garage61_window({"configured": configured})
        return app, native

    def test_tk_opens_without_http_then_auto_enqueues_only_when_configured(self):
        for configured in (False, True):
            self.tk_window(configured)
            self.assertEqual(self.catalog_calls, [])
            self.assertEqual(len(self.jobs), int(configured))

    def test_tk_applies_async_catalog_selection_and_drops_changed_session(self):
        app, combos = self.tk_window(True)
        _, action, callback = self.jobs[-1]
        value = action()
        callback(value)
        self.assertEqual([combo.options["textvariable"].get() for combo in combos],
                         ["1007 | Fixture car", "3009 | Fixture track / GP"])
        self.current = snapshot(iracing_track_id=999)
        callback(value)
        self.assertEqual([combo.options["textvariable"].get() for combo in combos], ["", ""])

    def test_native_auto_enqueues_only_when_configured_and_selects_full_labels(self):
        for configured in (False, True):
            app, native = self.native_window(configured)
            self.assertEqual(self.catalog_calls, [])
            self.assertEqual(len(self.jobs), int(configured))
            if configured:
                _, action, callback = self.jobs[-1]
                callback(action())
                controls = app.garage_panel["controls"]
                self.assertEqual(native.controls[controls["car"]]["text"], "1007 | Fixture car")
                self.assertEqual(native.controls[controls["track"]]["text"], "3009 | Fixture track / GP")

    def test_native_missing_selection_stays_inline_and_stale_callback_clears_old_laps(self):
        app, native = self.native_window(True)
        controls = app.garage_panel["controls"]
        query_id = next(key for key, handle in app.panel_actions[app.garage_panel["hwnd"]]
                        if handle == controls["query"])
        app.actions[query_id]()
        self.assertEqual(len(self.jobs), 1)
        self.assertIn("选择车型及具体赛道布局", native.controls[controls["status"]]["text"])
        app.garage_panel["laps"] = {"old-lap": {"id": "old-lap"}}
        native.SetWindowTextW(controls["lap"], "old-lap")
        self.current = snapshot(session_id="new-session")
        self.jobs[0][2](catalog())
        self.assertEqual(app.garage_panel["laps"], {})
        self.assertEqual(native.controls[controls["lap"]]["text"], "")
        self.assertEqual(native.controls[controls["car"]]["text"], "")
        self.assertTrue(native.controls[controls["car"]]["items"])

    def native_action(self, app, name):
        handle = app.garage_panel["controls"][name]
        key = next(key for key, value in app.panel_actions[app.garage_panel["hwnd"]] if value == handle)
        return app.actions[key]

    def test_native_query_race_is_rejected_in_worker_and_reported_in_panel(self):
        app, native = self.native_window(True)
        self.jobs[0][2](catalog())
        self.native_action(app, "query")()
        _, work, callback = self.jobs[1]
        self.current = snapshot(iracing_car_id=99)
        callback(work())
        self.assertEqual(self.lap_queries, [])
        controls = app.garage_panel["controls"]
        self.assertIn("重新打开", native.controls[controls["status"]]["text"])

    def test_native_query_response_cannot_repopulate_laps_after_layout_change(self):
        app, native = self.native_window(True)
        self.jobs[0][2](catalog())
        self.native_action(app, "query")()
        self.current = snapshot(track_name="fixture-track / Indy")
        self.jobs[1][2]([{"id": "old-lap", "lapTime": 91.5}])
        controls = app.garage_panel["controls"]
        self.assertEqual(app.garage_panel["laps"], {})
        self.assertEqual(native.controls[controls["lap"]]["text"], "")
        self.assertIn("重新打开", native.controls[controls["status"]]["text"])

    def test_native_download_with_old_local_identity_rejects_before_confirmation(self):
        app, native = self.native_window(True)
        controls = app.garage_panel["controls"]
        native.SetWindowTextW(controls["lap"], "old-lap")
        self.current = snapshot(car_model="changed-car")
        self.native_action(app, "download")()
        self.assertEqual(len(self.jobs), 1)
        self.assertEqual(native.controls[controls["lap"]]["text"], "")
        self.assertIn("重新打开", native.controls[controls["status"]]["text"])


if __name__ == "__main__":
    unittest.main()
