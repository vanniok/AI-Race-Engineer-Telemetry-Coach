# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
# Modified for the AC-only V2.0 release.
"""Tk view for offline comparisons on a shared track progress axis."""
import math
import tkinter as tk
from tkinter import ttk

import numpy as np

from telemetry_curves import CHANNEL_LABELS, GRID, SURFACE_LABELS


COLORS = {"current": "#066b96", "reference": "#a24712"}


def _time(seconds):
    if seconds is None:
        return "无官方圈时"
    minutes, remainder = divmod(round(seconds * 1000), 60_000)
    return f"{minutes}:{remainder / 1000:06.3f}"


class CurveWindow:
    def __init__(self, parent, *, bests=(), selected=None, reference_id="", submit=None,
                 comparison=None, display_name=None):
        showing_pair = comparison is not None
        self.display_name = display_name or (lambda kind, value: value)
        self.window = tk.Toplevel(parent)
        self.window.title("对比曲线 · 两个历史圈" if showing_pair else "对比曲线 · 个人最佳与参考圈")
        self.window.geometry("1000x780")
        self.window.minsize(640, 600)
        frame = ttk.Frame(self.window, padding=12)
        frame.pack(fill="both", expand=True)
        frame.columnconfigure(1, weight=1)
        frame.rowconfigure(5, weight=1)
        self.data = None
        self.bounds = None
        self.readout_titles = ("圈 A", "圈 B") if showing_pair else ("个人最佳", "参考圈")
        if showing_pair:
            models = comparison.get("car_models", (comparison["car"],))
            model_text = " / ".join(self.display_name("car", model) if model else "车型未知"
                                    for model in models)
            track_text = self.display_name("track", comparison["track"])
            ttk.Label(
                frame,
                text=track_text if comparison.get("driver_titles") else f"{track_text}  ·  {model_text}",
                wraplength=590,
            ).grid(
                row=2, column=0, columnspan=3, sticky="w", pady=(6, 0))
        else:
            self._reference_picker(frame, bests, selected, reference_id, submit)
        self.legend = {}
        for row, key in enumerate(COLORS, start=0 if showing_pair else 3):
            self.legend[key] = tk.Label(frame, foreground=COLORS[key], anchor="w")
            self.legend[key].grid(row=row, column=0, columnspan=3, sticky="ew", pady=(5, 0))
        self.canvas = tk.Canvas(frame, background="white", highlightthickness=0)
        self.canvas.grid(row=5, column=0, columnspan=3, sticky="nsew", pady=8)
        self.note = ttk.Label(frame, text="选择个人最佳组后，点击「绘制对比」。")
        self.note.grid(row=6, column=0, columnspan=3, sticky="w")
        self.readouts = []
        for row in (7, 8):
            line = ttk.Label(frame, text=" ")
            line.grid(row=row, column=0, columnspan=3, sticky="w")
            self.readouts.append(line)
        self.canvas.bind("<Configure>", self._draw)
        self.canvas.bind("<Motion>", self._hover)
        self.canvas.bind("<Leave>", self._clear_hover)
        if showing_pair:
            self.render(comparison)

    def _reference_picker(self, frame, bests, selected, reference_id, submit):
        groups = [(lap["track_name"], lap["car_model"], lap["surface"]) for lap in bests]
        ttk.Label(frame, text="个人最佳组").grid(row=0, column=0, sticky="w", padx=(0, 12))
        group = ttk.Combobox(frame, state="readonly", values=[
            f"{self.display_name('track', track)}  ·  {self.display_name('car', car)}  ·  "
            f"{SURFACE_LABELS[surface]}" for track, car, surface in groups])
        group.grid(row=0, column=1, sticky="ew")
        group.current(groups.index(selected) if selected in groups else 0)
        ttk.Label(frame, text="参考圈 ID").grid(row=1, column=0, sticky="w", pady=6)
        reference = ttk.Entry(frame)
        reference.grid(row=1, column=1, sticky="ew")
        reference.insert(0, reference_id)
        ttk.Button(frame, text="绘制对比", command=lambda: submit(
            self, groups[group.current()], reference.get().strip() or None)
        ).grid(row=1, column=2, padx=(10, 0))
        hint = "留空自动选择个人历史圈，也可填写个人圈数字 ID。"
        ttk.Label(frame, text=hint).grid(
            row=2, column=0, columnspan=3, sticky="w")

    def render(self, data):
        self.data = data
        if data.get("driver_titles"):
            self.readout_titles = data["driver_titles"]
            self.note.configure(wraplength=590)
        for key, label in self.legend.items():
            lap = data[key]
            title = lap["title"]
            if "driver" in lap:
                model = lap["car_model"]
                name = self.display_name("car", model) if model else ""
                car = name if name and name != model else lap["car_display_name"]
                title = f"{lap['driver']} · {car} · 第 {lap['lap_number']} 圈"
            label.configure(text=f"{title}    {_time(lap['lap_time'])}    "
                                 f"{SURFACE_LABELS[lap['surface']]}    {lap['origin']}")
        self.note.configure(text="  ".join(data["notes"]) or "移动鼠标查看两圈在同一位置的数值。空白处缺少采样。")
        self._draw()

    def _draw(self, _event=None):
        self.canvas.delete("all")
        self._clear_hover()
        if self.data is None:
            return
        canvas = self.canvas
        left, right = 68, canvas.winfo_width() - 22
        height = (canvas.winfo_height() - 30) / len(CHANNEL_LABELS)
        if right <= left or height < 36:
            self.bounds = None
            return
        self.bounds = left, right, 20, height * len(CHANNEL_LABELS) - 12
        x = left + GRID * (right - left)
        for index, (name, (label, unit)) in enumerate(CHANNEL_LABELS.items()):
            top, bottom = 20 + height * index, height * (index + 1) - 12
            series = [self.data[key]["values"][name] for key in COLORS]
            if name in ("speed", "steering"):
                peak = max((np.max(np.abs(v[np.isfinite(v)])) for v in series if np.isfinite(v).any()), default=0)
            if name == "speed":
                low, high = 0, max(50, 50 * math.ceil(peak / 50))
            elif name == "steering":
                high = max(30, 30 * math.ceil(peak / 30))
                low = -high
            else:
                low, high = 0, 100
            canvas.create_text(left, top - 5, text=f"{label}（{unit}）", anchor="sw", fill="#223344")
            for value in (low, (low + high) / 2, high):
                y = bottom - (value - low) * (bottom - top) / (high - low)
                canvas.create_line(left, y, right, y, fill="#e1e6eb")
                canvas.create_text(left - 6, y, text=f"{value:g}", anchor="e", fill="#465361")
            for fraction in np.linspace(0, 1, 6):
                tick = left + fraction * (right - left)
                canvas.create_line(tick, top, tick, bottom, fill="#e1e6eb")
                if index == len(CHANNEL_LABELS) - 1:
                    canvas.create_text(tick, bottom + 5, text=f"{fraction:.0%}", anchor="n")
            for values, color in zip(series, COLORS.values()):
                y = bottom - (values - low) * (bottom - top) / (high - low)
                valid = np.flatnonzero(np.isfinite(y))
                for run in np.split(valid, np.flatnonzero(np.diff(valid) > 1) + 1):
                    if len(run) > 1:
                        coords = np.column_stack((x[run], y[run])).ravel().tolist()
                        canvas.create_line(*coords, fill=color, width=2)
        canvas.create_text((left + right) / 2, height * len(CHANNEL_LABELS) + 12,
                           text="赛道进度", anchor="n")

    def _clear_hover(self, _event=None):
        self.canvas.delete("cursor")
        for line in self.readouts:
            line.configure(text=" ")

    def _hover(self, event):
        if self.bounds is None:
            return
        left, right, top, bottom = self.bounds
        self._clear_hover()
        if not (left <= event.x <= right and top <= event.y <= bottom):
            return
        index = round((event.x - left) / (right - left) * (len(GRID) - 1))
        x = left + GRID[index] * (right - left)
        self.canvas.create_line(x, top, x, bottom, fill="#465361", dash=(3, 3), tags="cursor")
        for key, title, line in zip(COLORS, self.readout_titles, self.readouts):
            values = []
            for name, (label, unit) in CHANNEL_LABELS.items():
                value = self.data[key]["values"][name][index]
                display = f"{value:.1f} {unit}" if np.isfinite(value) else "—"
                values.append(f"{label} {display}")
            line.configure(text=f"{GRID[index]:.1%}  {title}    " + "    ".join(values))
