# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
"""Exercise the production Tk curve entry with the portable check's synthetic laps."""
import time
import tkinter as tk
from tkinter import ttk

from app_controller import SessionController
from customer_profiles import CustomerProfileStore
from desktop_app import DesktopApp, format_lap_time


def _find_widget(parent, kind, text=None):
    for child in parent.winfo_children():
        if isinstance(child, kind) and (text is None or child.cget("text") == text):
            return child
        found = _find_widget(child, kind, text)
        if found is not None:
            return found
    return None


def check_curve_window(fixture, database, laps):
    controller = SessionController(
        customer_store=CustomerProfileStore(fixture / "curve-customers.json"),
        database_factory=lambda _game: database, garage61=object(), process_probe=lambda _: False)
    # The synthetic database is explicitly iRacing; the desktop default may be AC.
    controller.select_game("iracing")
    root = None
    try:
        root = tk.Tk()
        root.withdraw()
        app = DesktopApp(root, controller)
        errors = []
        app._show_error = lambda error, **_options: errors.append(str(error))

        def wait_for(predicate):
            deadline = time.monotonic() + 8
            while time.monotonic() < deadline:
                root.update()
                if errors:
                    raise RuntimeError(errors[0])
                value = predicate()
                if value:
                    return value
                time.sleep(.02)
            raise RuntimeError("Timed out waiting for the portable telemetry chart.")

        app._open_customer_center()
        notebook = app._center["notebook"]
        notebook.select(next(tab for tab in notebook.tabs() if notebook.tab(tab, "text") == "成绩与复盘"))
        button = wait_for(lambda: _find_widget(notebook, ttk.Button, "对比曲线"))
        table = app._center["history_table"]
        first, second = reversed(laps)
        table.selection_set(str(first["id"]), str(second["id"]))
        root.update()
        button.invoke()
        window = wait_for(lambda: app._data_windows[-1] if app._data_windows else None)
        canvas = _find_widget(window, tk.Canvas)
        assert canvas is not None
        wait_for(lambda: len(canvas.find_all()) > 25)
        labels = {canvas.itemcget(item, "text") for item in canvas.find_all() if canvas.type(item) == "text"}
        channels = ("速度（km/h）", "油门（%）", "刹车（%）", "方向盘转角（°）")
        assert set(channels) <= labels
        assert _find_widget(window, ttk.Button, "绘制对比") is None
        titles = [widget.cget("text") for widget in window.winfo_children()[0].winfo_children()
                  if isinstance(widget, tk.Label)]
        for label, lap in zip(("圈 A", "圈 B"), (first, second)):
            assert any(f"{label} · #{lap['id']}" in line and format_lap_time(lap["lap_time"]) in line for line in titles)
        canvas.event_generate("<Motion>", x=canvas.winfo_width() // 2, y=35)
        wait_for(lambda: canvas.find_withtag("cursor"))
        return {"ui_backend": "tk", "two_selected_laps": True, "selected_lap_ids": [first["id"], second["id"]],
                "channels": list(channels), "shared_hover": True}
    finally:
        if root is not None:
            root.destroy()
        controller.close()
