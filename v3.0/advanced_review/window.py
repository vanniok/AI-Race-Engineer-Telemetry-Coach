"""Standalone Tk review window using the host’s saved laps."""
from math import ceil, floor
from pathlib import Path
import sys
from time import monotonic
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from .native_drawing import BG, INK, MUTED, PANEL, Scene, loss_color, parts, projector
from .replay import Replay
from .model import Identity
from game_profiles import PROJECT_DIR


LABELS = {"valid": "有效", "invalid": "无效", "partial": "未完", "recording": "当前未完"}
CLOCKS = {"legacy": "2.0 记录时间", "csv": "基准 CSV 时间"}
REPLAY_FPS = 60


def lap_time(sec):
    if sec is None:
        return "—"
    ms = round(sec * 1000)
    return f"{ms // 60000}:{(ms // 1000) % 60:02d}.{ms % 1000:03d}"


def delta(value):
    return "—" if value is None else f"{value:+.3f} 秒"


class ReviewWindow:
    def __init__(self, root, app, *, available=lambda: True):
        self.root, self.app = root, app
        self.available = available
        self.lap = self.corner = self.overview = self.replay = None
        self.animation = None
        self.timer_resolution = None
        self.value = 0.
        self.mode = "position"
        self.updating_seek = False
        self.markers = []
        root.title("3.0 单人进阶教练 · " + app.customer)
        root.geometry("1260x850")
        root.minsize(980, 745)
        root.configure(bg=BG)
        root.protocol("WM_DELETE_WINDOW", self.close)
        self.review = ttk.Frame(root, padding=10)
        self.review.pack(fill="both", expand=True)
        self._review()
        self.refresh_history()
        self.context_job = root.after(250, self._check_context)

    def _check_context(self):
        self.context_job = None
        if not self.available() or not self.app.valid_context():
            self.close()
            return
        self.context_job = self.root.after(250, self._check_context)

    def _review(self):
        toolbar = ttk.Frame(self.review)
        toolbar.pack(fill="x")
        ttk.Label(toolbar, text="赛道布局 / 车型").pack(side="left")
        self.group_box = ttk.Combobox(toolbar, state="readonly", width=32)
        self.group_box.pack(side="left", padx=(6, 10))
        self.group_box.bind("<<ComboboxSelected>>", lambda _event: self.refresh_history())
        self.lap_groups = []
        ttk.Label(toolbar, text="客户圈").pack(side="left")
        self.lap_box = ttk.Combobox(toolbar, state="readonly", width=24)
        self.lap_box.pack(side="left", padx=6)
        self.lap_box.bind("<<ComboboxSelected>>", self._lap_selected)
        ttk.Button(toolbar, text="刷新历史", command=self.refresh_history).pack(side="left")
        self.set_reference_button = ttk.Button(
            toolbar, text="设为基准圈", command=self._set_reference, state="disabled")
        self.set_reference_button.pack(side="left", padx=(10, 0))
        ttk.Button(
            toolbar, text="导入基准圈 CSV", command=self._import_reference
        ).pack(side="left", padx=6)
        ttk.Button(
            toolbar, text="导出基准圈 CSV", command=self.export_reference
        ).pack(side="left")
        self.auto_promote = tk.BooleanVar(master=self.root, value=False)
        ttk.Checkbutton(
            self.review, text="更快有效圈自动更新基准",
            variable=self.auto_promote, command=self.refresh_history,
        ).pack(anchor="w", pady=(5, 0))
        self.summary = tk.StringVar(value="选择一个客户圈")
        ttk.Label(self.review, textvariable=self.summary).pack(anchor="w", pady=(7, 3))
        self.note = tk.StringVar()
        ttk.Label(self.review, textvariable=self.note).pack(anchor="w")

        top = ttk.Frame(self.review)
        top.pack(fill="both", expand=True)
        self.map = tk.Canvas(top, bg=PANEL, height=146, highlightthickness=0)
        self.map.pack(side="left", fill="both", expand=True)
        self.map.bind("<Configure>", self._draw_map)
        self.map.bind("<Button-1>", self._pick_map)
        self.corners = ttk.Treeview(top, columns=("corner", "loss"), show="headings", height=6, selectmode="browse")
        self.corners.heading("corner", text="弯段")
        self.corners.heading("loss", text="区间差")
        self.corners.column("corner", width=125, stretch=False)
        self.corners.column("loss", width=115, stretch=False)
        scrollbar = ttk.Scrollbar(top, command=self.corners.yview)
        self.corners.configure(yscrollcommand=scrollbar.set)
        scrollbar.pack(side="right", fill="y")
        self.corners.pack(side="right", fill="y", padx=(8, 0))
        self.corners.bind("<<TreeviewSelect>>", self._corner_selected)

        self.detail_line = tk.StringVar(value="选择地图弯号或弯段列表")
        ttk.Label(self.review, textvariable=self.detail_line).pack(anchor="w", pady=(6, 2))
        cv = tk.Canvas(self.review, bg=BG, height=268, highlightthickness=0)
        cv.pack(fill="both", expand=True)
        self.scene = Scene(cv)
        control = ttk.Frame(self.review)
        control.pack(fill="x", pady=4)
        self.controls = []
        for text, method in (("上一帧", lambda: self.step(-1)), ("播放", self.toggle_play), ("下一帧", lambda: self.step(1))):
            button = ttk.Button(control, text=text, command=method)
            button.pack(side="left", padx=(0, 3))
            self.controls.append(button)
        self.play_button = self.controls[1]
        self.seek_pos = tk.DoubleVar(value=0)
        self.seek = ttk.Scale(control, from_=0., to=1., variable=self.seek_pos, command=self.seek_to)
        self.seek.pack(side="left", fill="x", expand=True, padx=8)
        self.controls.append(self.seek)
        self.progress = tk.StringVar(value="—")
        ttk.Label(control, textvariable=self.progress, width=15).pack(side="right")

        tools = ttk.Frame(self.review)
        tools.pack(fill="x", pady=(0, 5))
        self.sync_mode = ttk.Combobox(tools, state="readonly", values=("位置同步", "时间同步"), width=10)
        self.sync_mode.current(0)
        self.sync_mode.pack(side="left")
        self.sync_mode.bind("<<ComboboxSelected>>", self.change_mode)
        self.rate = ttk.Combobox(tools, state="readonly", values=("0.05×", "0.1×", "0.25×", "0.5×", "1×"), width=7)
        self.rate.current(4)
        self.rate.pack(side="left", padx=8)
        self.rate.bind("<<ComboboxSelected>>", self._rate_changed)
        ttk.Label(tools, text="客户透明度").pack(side="left")
        self.alpha = tk.DoubleVar(value=45)
        self.alpha_value = tk.StringVar(value="45%")
        ttk.Scale(tools, from_=0., to=100., variable=self.alpha, command=self._transparency, length=110).pack(side="left")
        ttk.Label(tools, textvariable=self.alpha_value, width=6).pack(side="left", padx=4)

        
        self.advice = tk.StringVar()
        ttk.Label(self.review, textvariable=self.advice, wraplength=940).pack(anchor="w", pady=5)
        self._enable_play(False)

    def _enable_play(self, enabled):
        for widget in self.controls:
            widget.state(["!disabled"] if enabled else ["disabled"])

    def _error(self, exc):
        messagebox.showerror("进阶教练", str(exc), parent=self.root)

    def refresh_history(self, lap_id=None):
        try:
            history = self.app.history()
        except (ValueError, OSError) as exc:
            self._error(exc)
            return

        groups = {}
        for lap in history:
            identity = Identity(**lap["identity"])
            groups.setdefault(identity, []).append(lap)

        index = self.group_box.current()
        selected = self.lap_groups[index] if 0 <= index < len(self.lap_groups) else None
        if lap_id is not None:
            selected = next((key for key, laps in groups.items()
                             if any(lap["id"] == lap_id for lap in laps)), selected)

        self.lap_groups = list(groups)
        self.group_box["values"] = [
            f"{key.track} / {key.layout or '默认布局'} · {key.car}"
            for key in self.lap_groups
        ]
        if groups:
            if selected not in groups:
                selected = self.lap_groups[0]
            self.group_box.current(self.lap_groups.index(selected))
        else:
            self.group_box.set("")
        self.laps = groups.get(selected, [])
        self.lap_box["values"] = [
            f"#{lap['id']} · 圈 {lap['number']} · {LABELS.get(lap['status'], '—')} · "
            f"{lap_time(lap['duration'])} · {lap['identity']['track']}" for lap in self.laps
        ]
        if not self.laps:
            self.set_reference_button.state(["disabled"])
            self.lap_box.set("")
            
            self.note.set("")
            self.lap = None
            self.summary.set("当前客户还没有圈记录。开始试跑后可在这里刷新。")
            self.overview = None
            self._clear_detail()
            self.detail_line.set("选择地图弯号或弯段列表")
            self.corners.delete(*self.corners.get_children())
            self._draw_map()
            return
        requested = lap_id or self.lap
        fallback = next((i for i, lap in enumerate(self.laps) if lap["status"] == "valid"), 0)
        index = next((i for i, lap in enumerate(self.laps) if lap["id"] == requested), fallback)
        self.lap_box.current(index)
        self.choose_lap(self.laps[index]["id"], promote_faster=self.auto_promote.get())

    def _lap_selected(self, _):
        if self.lap_box.current() >= 0:
            self.choose_lap(self.laps[self.lap_box.current()]["id"])

    

    def _set_reference(self):
        if self.lap is None:
            return
        try:
            self.app.set_reference(self.lap)
            self.choose_lap(self.lap)
        except (ValueError, OSError) as exc:
            self._error(exc)

    def _import_reference(self):
        expected = Identity(**self.overview["lap"]["identity"]) if self.overview else None
        folder = PROJECT_DIR / "data" / "基准圈"
        try:
            path = filedialog.askopenfilename(
                parent=self.root, title="导入基准圈 CSV", filetypes=(("遥测 CSV", "*.csv"),),
                initialdir=str(folder if folder.is_dir() else PROJECT_DIR))
            if not path or not self.root.winfo_exists():
                return
            imported = self.app.import_reference(path)
            if self.lap is not None and imported.identity == expected:
                self.choose_lap(self.lap)
            else:
                self.note.set(f"已保存 CSV 基准 {imported.source}。选择匹配的客户圈即可对比。")
        except (ValueError, OSError, tk.TclError) as exc:
            if self.root.winfo_exists():
                self._error(exc)

    def export_reference(self):
        ref = self.overview.get("reference") if self.overview else None
        if not ref:
            self._error("当前复盘没有可导出的基准圈。")
            return
        identity = ref["identity"]
        components = (identity["track"], identity["layout"], identity["car"],
                      lap_time(ref["duration"]).replace(":", "-"), "基准圈")
        filename = ("_".join(part for part in components if part) + ".CSV").translate(
            str.maketrans({ch: "_" for ch in '<>:"/\\|?*'}))
        folder = PROJECT_DIR / "data" / "基准圈"
        try:
            folder.mkdir(parents=True, exist_ok=True)
            path = filedialog.asksaveasfilename(parent=self.root, title="导出基准圈 CSV",
                                                 initialdir=str(folder), initialfile=filename,
                                                 defaultextension=".CSV", filetypes=(("遥测 CSV", "*.csv"),))
            if not path:
                return
            if Path(path).suffix.lower() != ".csv":
                raise ValueError("请使用 .csv 扩展名。")
            self.app.export_reference(ref["id"], path)
        except (ValueError, OSError, tk.TclError) as exc:
            if self.root.winfo_exists():
                self._error(exc)
            return
        messagebox.showinfo("导出基准圈", f"已保存到\n{path}", parent=self.root)

    def choose_lap(self, lap_id, *, promote_faster=False):
        previous = self.corner if self.lap == lap_id else None
        self._clear_detail()
        self.set_reference_button.state(["disabled"])
        self.lap = lap_id
        self.corner = None
        self.detail_line.set("选择地图弯号或弯段列表")
        try:
            self.overview = self.app.overview(lap_id, promote_faster=promote_faster)
        except (ValueError, OSError) as exc:
            self._error(exc)
            return
        v = self.overview
        self.set_reference_button.state(["!disabled"])
        
        self.note.set(v["note"])
        ref = v["reference"]
        track = v["lap"]["identity"]
        self.summary.set(f"{track['track']} / {track['layout'] or '默认布局'} · {track['car']}   "
                         f"客户 {lap_time(v['lap']['duration'])}   "
                         f"基准 {lap_time(ref['duration']) if ref else '—'}"
                         f"{'  ' + ref['label'] if ref else ''}   整圈差 {delta(v['delta'])}")
        self.corners.delete(*self.corners.get_children())
        for c in v["corners"]:
            tag = loss_color(c["delta"])
            self.corners.tag_configure(tag, foreground=tag)
            label = f"第 {c['id']} 弯" + (" · 重点" if c["id"] == v["focus"] else "")
            self.corners.insert("", "end", iid=str(c["id"]), values=(label, delta(c["delta"])), tags=(tag,))
        self._draw_map()
        chosen = previous or v["focus"]
        if chosen and self.corners.exists(str(chosen)):
            self.choose_corner(chosen)

    def _draw_map(self, _=None):
        self.map.delete("all")
        self.markers = []
        w, h = self.map.winfo_width(), self.map.winfo_height()
        if self.overview is None or w < 40 or h < 40:
            return
        track = parts(self.overview["track"])
        project = projector(track, 20, 27, w - 20, h - 24)
        if not project:
            self.map.create_text(w / 2, h / 2, fill=MUTED, text="没有整圈走线。可从右侧选择弯段。")
            return
        for path in track:
            if len(path) < 2:
                continue
            self.map.create_line(*(n for s in path for n in project(s["x"], s["z"])), fill=MUTED, width=2)
        first = track[0][0]
        if first["p"] < .005:
            self.map.create_text(*project(first["x"], first["z"]), text="起终点", anchor="s", fill=INK)
        for turn in self.overview["corners"]:
            p = turn["action"]
            candidates = [s for path in track if path[0]["p"] <= p <= path[-1]["p"] for s in path]
            if not candidates:
                continue
            s = min(candidates, key=lambda s: abs(s["p"] - p))
            if abs(s["p"] - p) > .01:
                continue
            x, y = project(s["x"], s["z"])
            color = loss_color(turn["delta"])
            self.map.create_oval(x - 9, y - 9, x + 9, y + 9, fill=color,
                                 outline=INK if turn["id"] == self.corner else "")
            self.map.create_text(x, y, text=str(turn["id"]), fill=BG, font=("Microsoft YaHei UI", 8, "bold"))
            if turn["delta"] is not None:
                self.map.create_text(x + 11, y - 8, text=f"{turn['delta']:+.2f}s", fill=color, anchor="w")
            self.markers.append((turn["id"], x, y))
        self.map.create_text(8, 8, text=self.overview["track_source"], anchor="nw", fill=MUTED,
                             font=("Microsoft YaHei UI", 8))

    def _pick_map(self, event):
        if not self.markers:
            return
        corner, x, y = min(self.markers, key=lambda m: (m[1] - event.x) ** 2 + (m[2] - event.y) ** 2)
        if (x - event.x) ** 2 + (y - event.y) ** 2 <= 18 ** 2:
            self.choose_corner(corner)

    def _corner_selected(self, _):
        selected = self.corners.selection()
        if selected and int(selected[0]) != self.corner:
            self.choose_corner(int(selected[0]))

    def _clear_detail(self):
        self.pause()
        self.replay = None
        self.scene.clear()
        
        self.progress.set("—")
        self.advice.set("")
        self._enable_play(False)

    def choose_corner(self, corner):
        self._clear_detail()
        self.corner = corner
        self.corners.selection_set(str(corner))
        self._draw_map()
        try:
            detail = self.app.detail(self.lap, corner)
        except (ValueError, OSError) as exc:
            self.detail_line.set(str(exc))
            return
        if not detail["comparable"]:
            self.detail_line.set(f"第 {corner} 弯 · {detail['reason']}")
            return
        info = [f"第 {corner} 弯", f"区间差 {delta(detail['corner']['delta'])}",
                f"基准 {CLOCKS[detail['reference_clock']]} / 客户 {CLOCKS[detail['customer_clock']]}"]
        for side, label in (("reference", "基准"), ("customer", "客户")):
            if not any(s["x"] is not None and s["z"] is not None for s in detail[side]):
                info.append(label + "未记录实际走线")
        self.detail_line.set(" · ".join(info))
        metrics = "   ".join(f"{metric['label']} {metric['reference']} / {metric['customer']}"
                             for metric in detail["metric_rows"])
        self.advice.set(detail["advice"] + "\n" + metrics)
        self.value = 0.
        self.replay = Replay(detail)
        self.scene.load(detail, self.replay)
        history = detail.get("brake_history")
        if history:
            paths = history["paths"]
            ref_prefix, own_prefix = paths["reference"], paths["customer"]
            if ref_prefix and own_prefix and ref_prefix[0]["p"] == own_prefix[0]["p"]:
                start = ref_prefix[0]["p"]
                playback = dict(
                    detail,
                    corner=dict(detail["corner"], start=start),
                    reference=ref_prefix + detail["reference"],
                    customer=own_prefix + detail["customer"],
                )
                self.replay = Replay(playback, delta_start=detail["corner"]["start"])
                self.scene.start = start
                
        self._enable_play(True)
        self._draw_cursor()

    def _transparency(self, value):
        percent = round(float(value))
        self.alpha_value.set(str(percent) + "%")
        self.scene.transparency(percent)

    def _limit(self):
        return self.replay.max_time if self.mode == "time" else 1.

    def _draw_cursor(self):
        if not self.replay:
            return
        ref, own, difference = self.replay.read(self.mode, self.value)
        self.scene.update(ref, own, difference)
        
        position = f"{self.value:.2f} s" if self.mode == "time" else f"{ref.p:.2%}"
        self.progress.set(f"{position} · {delta(difference)}")
        self.updating_seek = True
        self.seek_pos.set(self.value / self._limit())
        self.updating_seek = False

    def seek_to(self, value):
        if self.replay and not self.updating_seek:
            self.pause()
            self.value = float(value) * self._limit()
            self._draw_cursor()

    def step(self, direction):
        if self.replay:
            self.pause()
            self.value = self.replay.step(self.mode, self.value, direction)
            self._draw_cursor()

    def change_mode(self, _):
        new_mode = "time" if self.sync_mode.current() == 1 else "position"
        if self.replay:
            self.pause()
            elapsed = self.replay.to_clock(self.mode, self.value)
            self.value = self.replay.from_clock(new_mode, elapsed)
        self.mode = new_mode
        self._draw_cursor()

    def _rate_changed(self, _):
        if self.animation:
            self.pause()
            self.toggle_play()

    def pause(self):
        if self.animation is not None:
            self.root.after_cancel(self.animation)
            self.animation = None
        if self.timer_resolution is not None:
            self.timer_resolution.timeEndPeriod(1)
            self.timer_resolution = None
        self.play_button.configure(text="播放")

    def toggle_play(self):
        if not self.replay:
            return
        if self.animation is not None:
            self.pause()
            return
        if self.value >= self._limit():
            self.value = 0.
        # Tk uses Windows message timers. Request millisecond waits only while playing.
        if sys.platform == "win32":
            from ctypes import windll
            winmm = windll.winmm
            if winmm.timeBeginPeriod(1) == 0:
                self.timer_resolution = winmm
        initial = self.replay.to_clock(self.mode, self.value)
        start = monotonic()
        rate = (0.05, 0.1, 0.25, 0.5, 1.0)[self.rate.current()]
        self.play_button.configure(text="暂停")

        def tick():
            limit = self.replay.duration(self.mode)
            clock = min(limit, initial + (monotonic() - start) * rate)
            self.value = self.replay.from_clock(self.mode, clock)
            self._draw_cursor()
            self.animation = None
            if clock < limit:
                # Keep frame deadlines on the playback clock, including time spent drawing.
                elapsed = monotonic() - start
                next_frame = floor(elapsed * REPLAY_FPS) + 1
                delay_ms = ceil((next_frame / REPLAY_FPS - elapsed) * 1000)
                self.animation = self.root.after(max(1, delay_ms), tick)
            else:
                self.pause()

        self.animation = self.root.after(0, tick)

    def close(self):
        self.pause()
        if self.context_job is not None:
            self.root.after_cancel(self.context_job)
            self.context_job = None
        self.root.destroy()

