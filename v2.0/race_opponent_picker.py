# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
"""Select the opponents whose saved laps appear beside the player's race history."""

from collections import Counter
import tkinter as tk
from tkinter import ttk


VALIDITY_LABELS = {"valid": "有效", "invalid": "无效", "unknown": "有效性待确认"}
CHANNEL_LABELS = {"speed": "速度", "throttle": "油门", "brake": "刹车", "steering": "转角"}
LAP_KIND_LABELS = {"grid": "发车圈", "out": "出站圈", "in": "进站圈", "normal": "正常圈"}


def driver_label(row):
    slot = f"AI #{row['driver_id']}"
    name = row["driver_name"]
    return slot if name == slot else f"{name}（{slot}）"


def channel_summary(row):
    channels = "、".join(label for key, label in CHANNEL_LABELS.items() if key in row["channels"])
    return channels or ("仅圈时" if row["lap_time"] is not None else "无曲线")


def validity_label(row):
    if row["validity"] == "unknown":
        version = row.get("details", {}).get("probe_version")
        if version in ("0.1", "0.2", "0.3"):
            return "旧记录未采集"
        if version:
            return "游戏未提供"
    return VALIDITY_LABELS[row["validity"]]


def lap_kind_label(row):
    return LAP_KIND_LABELS.get(row.get("details", {}).get("lap_kind"), "未记录")


def track_limits_label(row):
    details = row.get("details", {})
    if details.get("off_track") is True:
        return f"出界 · {details['max_wheels_out']} 轮"
    if details.get("off_track") is False:
        return "未检出"
    return "未采集" if details.get("max_wheels_out") is None else "采样不全"


class OpponentPicker:
    def __init__(self, parent, race, request_rows, on_change, format_time, car_name):
        self.parent = parent
        self.race = race
        self.request_rows = request_rows
        self.on_change = on_change
        self.format_time = format_time
        self.car_name = car_name
        self.button = ttk.Button(parent, text="选择同场对手", command=self.open)
        self.button.pack(side="left", padx=(10, 0))
        self.selected = set()
        self.dialog = None
        self.reset()

    def reset(self):
        self.selected.clear()
        if self.dialog is not None and self.dialog.winfo_exists():
            self.dialog.destroy()
        self.button.configure(text="选择同场对手", state="normal" if self.race.get() else "disabled")

    def open(self):
        race = self.race.get()
        if race:
            self.request_rows(race, lambda rows: self.show(race, rows))

    def included_laps(self, rows):
        return [row for row in rows if row["driver_id"] in self.selected]

    def show(self, race, rows):
        if not self.parent.winfo_exists() or not self.parent.winfo_viewable() or self.race.get() != race:
            return
        if self.dialog is not None and self.dialog.winfo_exists():
            self.dialog.lift()
            return
        drivers = {}
        for row in rows:
            drivers.setdefault(row["driver_id"], []).append(row)
        dialog = tk.Toplevel(self.parent)
        self.dialog = dialog
        dialog.title("选择同场对手")
        dialog.transient(self.parent.winfo_toplevel())
        dialog.resizable(True, True)
        body = ttk.Frame(dialog, padding=10)
        body.pack(fill="both", expand=True)
        if drivers:
            holder = ttk.Frame(body)
            holder.pack(fill="both", expand=True)
            canvas = tk.Canvas(holder, width=590, height=min(330, 34 * len(drivers)), highlightthickness=0)
            scroll = ttk.Scrollbar(holder, orient="vertical", command=canvas.yview)
            canvas.configure(yscrollcommand=scroll.set)
            canvas.pack(side="left", fill="both", expand=True)
            scroll.pack(side="right", fill="y")
            choices = ttk.Frame(canvas)
            canvas.create_window(0, 0, anchor="nw", window=choices)
            choices.bind("<Configure>", lambda _: canvas.configure(scrollregion=canvas.bbox("all")))
            dialog.bind("<MouseWheel>", lambda event: canvas.yview_scroll(-int(event.delta / 120), "units"))
        else:
            ttk.Label(body, text="这场比赛没有可读取的对手圈时。").pack(anchor="w", pady=8)
        checked = {}
        for car_id, laps in sorted(drivers.items()):
            checked[car_id] = tk.BooleanVar(body, value=car_id in self.selected)
            self._driver_section(choices, laps, checked[car_id])
        controls = ttk.Frame(body)
        controls.pack(fill="x", pady=(8, 0))

        def check_all(value):
            for flag in checked.values():
                flag.set(value)

        def apply():
            selected = {driver for driver, var in checked.items() if var.get()}
            self.selected = selected
            self.button.configure(text=f"选择同场对手（{len(selected)}）" if selected else "选择同场对手")
            dialog.destroy()
            self.on_change(self.included_laps(rows))

        if drivers:
            ttk.Button(controls, text="全选", command=lambda: check_all(True)).pack(side="left")
            ttk.Button(controls, text="清除", command=lambda: check_all(False)).pack(side="left", padx=4)
        ttk.Button(controls, text="确定", command=apply).pack(side="right")
        dialog.grab_set()

    def _driver_section(self, choices, laps, checked):
        section = ttk.Frame(choices)
        section.pack(fill="x", pady=1)
        header = ttk.Frame(section)
        header.pack(fill="x")
        details = ttk.Frame(section)
        counts = Counter(validity_label(lap) for lap in laps)
        summary = " · ".join(f"{number} 圈{label}" for label, number in counts.items())
        ttk.Checkbutton(header, text=f"{driver_label(laps[0])}　{summary}", variable=checked).pack(side="left")

        def toggle():
            if details.winfo_manager():
                details.pack_forget()
                toggle_button.configure(text="展开")
                return
            if not details.winfo_children():
                ttk.Label(details, text=self.car_name(laps[0])).pack(anchor="w", pady=1)
                for lap in sorted(laps, key=lambda item: item["lap_number"]):
                    time = self.format_time(lap["lap_time"]) if lap["lap_time"] is not None else "无官方圈时"
                    text = (f"第 {lap['lap_number']} 圈　{time}　{validity_label(lap)}"
                            f"　{lap_kind_label(lap)}　{track_limits_label(lap)}　{channel_summary(lap)}")
                    ttk.Label(details, text=text).pack(anchor="w", pady=1)
            details.pack(fill="x", padx=(28, 0), pady=(0, 4))
            toggle_button.configure(text="收起")

        toggle_button = ttk.Button(header, text="展开", width=5, command=toggle)
        toggle_button.pack(side="left", padx=6)
