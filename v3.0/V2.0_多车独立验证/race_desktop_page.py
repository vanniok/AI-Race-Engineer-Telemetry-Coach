"""Desktop views of the independent V2 radio and its existing local API."""

from datetime import datetime
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPException
import json
from time import monotonic


TITLE = "AI 多车竞赛"
BACK = "退出多车竞赛并返回首页"
HUD = "多车顶部字幕"
DETAILS = {"events": "最近事件与播放记录", "raw": "CSP Lua 原始数据"}
UNITS = "车速 km/h，速度向量 m/s。空值和缺失字段不代表零。约 3 秒未收到数据显示中断。"


def display_state(state):
    source = state.get("csp")
    deployment = state.get("deployment", {})
    radio = state.get("radio", {})
    data = source["data"] if source else {}
    probe = data.get("probe") or {}
    fresh = bool(source and source["age_seconds"] <= 3)
    if not source:
        status = "等待游戏连接"
    elif not fresh:
        status = "遥测已中断"
    else:
        monitor = ("正在监测离线比赛" if radio.get("tracking") else
                   "需要 schema 3 插件" if radio.get("schema_version") != 3 else "等待有效的离线 AI 比赛")
        status = f"已连接 · {data.get('car_count', '？')} 辆车 · {monitor}"
    if radio.get("voice"):
        voice = radio["voice"]
        if radio.get("voice_ready"):
            voice = voice.replace("Microsoft Xiaoxiao", "晓晓 Microsoft Xiaoxiao").replace(
                "Microsoft Huihui", "慧慧 Microsoft Huihui")
            voice = "当前播报：" + voice
            if radio.get("gain_db") is not None:
                voice += f" · 增强 {radio['gain_db']} dB"
        status += " · " + voice

    version = probe.get("csp") or deployment.get("version")
    plugin = (f"CSP {version} · " if version else "") + deployment.get("message", "")
    if not source and deployment.get("ok"):
        plugin += " 进入离线比赛后应自动连接。若仍在等待，请检查 CM 的 CSP / Lua Apps 是否启用。"

    cars = data.get("cars", []) if fresh else []
    player = next((car for car in cars if car.get("id") == 0), None)
    missing = []
    if player and (data.get("session") or {}).get("type") == 3:
        active = [car for car in cars if car.get("active") is not False and car.get("connected") is not False]
        if any(car.get(key) is None for car in active
               for key in ("active", "connected", "speed_kmh", "look_xyz", "position_xyz")):
            missing.append("并排判定")
        if any(car.get("best_lap_ms") is None or car.get("race_position") is None for car in active):
            missing.append("最快圈及名次")
        if player.get("fuel_l") is None:
            missing.append("低油量提醒")
    hud_messages = {
        "waiting": "等待游戏画面回调",
        "ready": "游戏画面回调已连接",
        "drawn": "游戏已执行字幕绘制",
        "unavailable": "当前 CSP 缺少字幕绘制接口，可使用电台语音",
        "error": "游戏字幕绘制失败，可使用电台语音",
    }
    hud_state = probe.get("pit_hud", probe.get("hud")) if (data.get("session") or {}).get("menu") else probe.get("hud")
    hud_status = ("已关闭" if not radio.get("hud_enabled", True) else
                  "等待游戏确认字幕接口" if not fresh else
                  "游戏正在运行旧插件，请重启 AC" if not probe else
                  hud_messages.get(hud_state, "等待插件确认"))
    return {
        "status": status, "plugin": plugin,
        "inputs": "本场遥测缺少部分字段，可能影响" + "、".join(missing) + "。" if missing else "",
        "hud_status": hud_status,
        "subtitle": radio.get("subtitle", ""),
    }


def details_text(name, state):
    if name == "raw":
        source = state.get("csp")
        if not source:
            return "等待数据"
        status = "数据已中断" if source["age_seconds"] > 3 else "正在接收"
        return status + "\n" + json.dumps(source["data"], ensure_ascii=False, indent=2)
    rows = state.get("radio", {}).get("events", [])
    return "\n".join(" ".join(str(row[key]) for key in ("at", "event", "stage", "text", "reason") if row.get(key))
                     for row in rows) or "暂无播放记录"

def export_session(v2, session_id, include_lua, *, summary=None):
    if not re.fullmatch(r"\d{8}_\d{6}", session_id or ""):
        raise ValueError("尚未取得本次电台的日志编号。")

    source = v2 / "测试结果"
    root = v2.parent / "logs" / "AI多车竞赛"
    names = [f"radio_{session_id}.jsonl", f"three_wide_radio_{session_id}.jsonl"]
    if include_lua:
        names += [f"csp_{session_id}.jsonl", f"three_wide_csp_{session_id}.jsonl"]

    paths = [source / name for name in names if (source / name).is_file()]
    if not paths:
        raise FileNotFoundError("本次电台还没有可导出的记录。")

    root.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    target = root / f"{session_id}_{stamp}"

    with TemporaryDirectory(dir=root) as temp:
        staged = Path(temp) / target.name
        staged.mkdir()
        for path in paths:
            with path.open("rb") as incoming, (staged / path.name).open("wb") as output:
                remaining = path.stat().st_size
                complete = 0
                while remaining:
                    chunk = incoming.read(min(remaining, 1024 * 1024))
                    if not chunk:
                        break
                    newline = chunk.rfind(b"\n")
                    if newline >= 0:
                        complete = output.tell() + newline + 1
                    output.write(chunk)
                    remaining -= len(chunk)
                output.truncate(complete)
        if summary is not None:
            (staged / "比赛摘要.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
        staged.rename(target)

    missing = include_lua and not any("csp_" in path.name for path in paths)
    suffix = "（本次未收到 Lua 数据）" if missing else ""
    return f"已导出 {len(paths) + int(summary is not None)} 个文件到 logs/AI多车竞赛/{target.name}{suffix}"

class PageConnection:
    """Run HTTP work off the desktop thread, one request at a time."""

    def __init__(self, viewer):
        self.viewer = viewer
        self.worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="race-page")
        self.poll = None
        self.command = None
        self.state = {}
        self.connected = False
        self.error = ""
        self.next_poll = 0.0

    def send(self, action):
        if self.connected and self.command is None:
            self.command = self.worker.submit(self.viewer.control, action)

    def refresh(self):
        if self.poll is not None and self.poll.done():
            try:
                self.state = self.poll.result()
                self.connected = True
            except (OSError, ValueError, HTTPException):
                self.connected = False
            self.poll = None
        if self.command is not None and self.command.done():
            try:
                self.state = self.command.result()
                self.connected = True
                self.error = ""
            except (OSError, ValueError, HTTPException) as exc:
                self.error = f"电台操作未完成。{exc}"
            self.command = None
        if self.poll is None and self.command is None and monotonic() >= self.next_poll:
            self.poll = self.worker.submit(self.viewer.snapshot)
            self.next_poll = monotonic() + 0.3

    def close(self):
        self.worker.shutdown(wait=False, cancel_futures=True)


class TkRacePage:
    def __init__(self, tk, ttk, root, viewer, back, *, embedded=False):
        self.connection = PageConnection(viewer)
        self.embedded = embedded
        self.frame = frame = (ttk.LabelFrame(root, text=TITLE, padding=6)
                              if embedded else ttk.Frame(root, padding=14))
        frame.columnconfigure(0, weight=1)
        frame.rowconfigure(4, weight=1)
        self.back = None
        if not embedded:
            header = ttk.Frame(frame)
            header.grid(row=0, column=0, sticky="ew", pady=(0, 8))
            ttk.Label(header, text=TITLE, style="Title.TLabel").pack(side="left")
            self.back = ttk.Button(header, text=BACK, command=back)
            self.back.pack(side="right")
        self.detail_panel = ttk.Frame(frame)
        if embedded:
            radio = ttk.Frame(self.detail_panel)
            radio.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, 3))
            radio.grid_remove()
        else:
            radio = ttk.LabelFrame(frame, text="比赛电台", padding=8)
            radio.grid(row=1, column=0, sticky="ew")
        self.radio_controls = radio
        radio.columnconfigure(0, weight=1)
        self.labels = {}

        def label(name, row):
            widget = ttk.Label(radio, style="Hint.TLabel", wraplength=770)
            widget.grid(row=row, column=0, sticky="ew", pady=1 if embedded else 2)
            self.labels[name] = widget

        for row, name in enumerate(("status", "plugin", "inputs")):
            label(name, row)
        actions = ttk.Frame(radio)
        actions.grid(row=3, column=0, sticky="ew", pady=3 if embedded else 6)
        self.test = ttk.Button(actions, text="测试中文语音", command=lambda: self.send("test"))
        self.mute = ttk.Button(actions, text="静音", command=lambda: self.send("mute"))
        for button in (self.test, self.mute):
            button.pack(side="left", padx=(0, 7))
        self.hud_value = tk.BooleanVar(master=root, value=True)
        self.hud = ttk.Checkbutton(actions, text=HUD, variable=self.hud_value,
                                   command=lambda: self.send("hud-on" if self.hud_value.get() else "hud-off"))
        self.hud.pack(side="left")
        for row, name in enumerate(("hud_status", "subtitle"), start=4):
            label(name, row)
        self.labels["error"] = ttk.Label(frame, style="Error.TLabel", wraplength=770)
        self.labels["error"].grid(row=2, column=0, sticky="ew")
        selectors = ttk.Frame(frame)
        selectors.grid(row=3, column=0, sticky="ew", pady=(4, 2) if embedded else (8, 5))
        self.details = None
        self.detail_buttons = {}
        for name, text in DETAILS.items():
            button = ttk.Button(selectors, text="展开" + text, command=lambda key=name: self.toggle_details(key))
            button.pack(side="left", padx=(0, 8))
            self.detail_buttons[name] = button

        self.export_job = None
        self.export_message = ""
        self.export_button = ttk.Button(
            selectors, text="导出本次记录", command=self.export_logs
        )
        self.export_button.pack(side="left")
        self.detail_panel.grid(row=4, column=0, sticky="nsew")
        self.detail_panel.columnconfigure(0, weight=1)
        self.detail_panel.rowconfigure(2, weight=1)
        self.units = ttk.Label(self.detail_panel, text=UNITS, style="Hint.TLabel")
        self.units.grid(row=1, column=0, columnspan=2, sticky="w")
        scroll = ttk.Scrollbar(self.detail_panel)
        self.text = tk.Text(self.detail_panel, wrap="word", height=3 if embedded else 7,
                            yscrollcommand=scroll.set, state="disabled")
        scroll.configure(command=self.text.yview)
        scroll.grid(row=2, column=1, sticky="ns")
        self.text.grid(row=2, column=0, sticky="nsew")
        self.detail_panel.grid_remove()
        self.last_details = None
        self.render(False)

    def send(self, action):
        self.connection.send(action)
        self.render(False)

    def export_logs(self):
        from tkinter import messagebox

        session_id = self.connection.state.get("session_id")
        if not session_id or self.export_job is not None:
            return

        include_lua = messagebox.askyesnocancel(
            "导出本次记录",
            "是否同时导出 CSP Lua 原始数据？\n\n是：日志和 Lua 数据\n否：只导出日志",
            default="no",
            parent=self.frame.winfo_toplevel(),
        )
        if include_lua is None:
            return

        self.export_message = "正在导出…"
        self.export_job = self.connection.worker.submit(
            self.connection.viewer.export_records, self.connection.viewer.customer_id, session_id, include_lua, live=True
        )
        self.render(False)

    def toggle_details(self, name):
        self.details = None if self.details == name else name
        self.last_details = None
        for key, button in self.detail_buttons.items():
            button.configure(text=("收起" if self.details == key else "展开") + DETAILS[key])
        if self.embedded:
            if self.details == "events":
                self.radio_controls.grid()
                self.units.grid_remove()
            else:
                self.radio_controls.grid_remove()
                self.units.grid()
        if self.details:
            self.detail_panel.grid()
        else:
            self.detail_panel.grid_remove()
        self.update_details()

    def update_details(self):
        if not self.details:
            return
        text = details_text(self.details, self.connection.state)
        if text == self.last_details:
            return
        top = self.text.yview()[0] if self.last_details is not None else 0
        self.last_details = text
        self.text.configure(state="normal")
        self.text.delete("1.0", "end")
        self.text.insert("1.0", text)
        self.text.yview_moveto(top)
        self.text.configure(state="disabled")

    def refresh(self, busy):
        if not busy:
            self.connection.refresh()
        self.render(busy)

    def render(self, busy):
        state = self.connection.state
        values = display_state(state)
        if not self.connection.connected:
            values["status"] = ("多车电台后台已断开，请返回首页后重进。"
                                if state or not self.connection.viewer.running else "多车电台已启动 · 等待读取状态")
            values["subtitle"] = ""
        for name, value in values.items():
            label = self.labels[name]
            label.configure(text=value)
            if self.embedded:
                if value:
                    label.grid()
                else:
                    label.grid_remove()
        if self.export_job is not None and self.export_job.done():
            try:
                self.export_message = self.export_job.result()
            except (OSError, ValueError) as exc:
                self.export_message = f"导出失败。{exc}"
            self.export_job = None

        can_export = state.get("session_id") and self.export_job is None and not busy
        self.export_button.configure(state="normal" if can_export else "disabled")
        issue = self.connection.error or state.get("archive_error", "")
        if self.embedded and not issue:
            deployment = state.get("deployment") or {}
            if not self.connection.viewer.running:
                issue = "多车电台已断开。取消勾选后重新进入。"
            elif deployment.get("ok") is False:
                issue = deployment.get("message", "")
        feedback = issue or self.export_message
        self.labels["error"].configure(
            text=feedback,
            style="Error.TLabel" if issue or self.export_message.startswith("导出失败") else "Hint.TLabel",
        )
        if self.embedded:
            if feedback:
                self.labels["error"].grid()
            else:
                self.labels["error"].grid_remove()
        radio = state.get("radio", {})
        self.hud_value.set(radio.get("hud_enabled", True))
        enabled = self.connection.connected and self.connection.command is None and not busy
        for item in (self.test, self.mute, self.hud):
            item.configure(state="normal" if enabled else "disabled")
        if self.back is not None:
            self.back.configure(state="disabled" if busy else "normal")
        self.mute.configure(text="恢复声音" if radio.get("muted") else "静音")
        self.update_details()

    def close(self):
        self.connection.close()
        self.frame.destroy()


class NativeRacePage:
    """Render the same page as child controls of the existing Win32 window."""

    detail_style = 0x00800000 | 0x00200000 | 0x0004 | 0x0040 | 0x0800  # Border, scrollbar, multiline, auto-scroll, read-only.

    def __init__(self, window, viewer, back):
        self.window = window
        self.viewer = viewer
        self.connection = None
        self.home = tuple(window.controls.values())
        self.keys = []
        self.details = None
        self.last_details = None
        self._control("heading", TITLE)
        self._button("back", BACK, back)
        for key in ("status", "plugin", "inputs", "hud_status", "subtitle", "error", "units"):
            self._control(key, UNITS if key == "units" else "")
        self._button("test", "测试中文语音", lambda: self.send("test"))
        self._button("mute", "静音", lambda: self.send("mute"))
        self._button("hud", HUD, self.toggle_hud)
        for name, text in DETAILS.items():
            self._button(name, "展开" + text, lambda key=name: self.toggle_details(key))
        # Read-only multiline EDIT with vertical scrolling.
        self._control("detail_text", "", "EDIT", self.detail_style)
        self.show_controls(False)

    def _control(self, name, text, kind="STATIC", extra=0):
        self.keys.append(name)
        self.window._control("race_" + name, kind, text, 0, 0, 0, 0, extra)

    def _button(self, name, text, action):
        self.keys.append(name)
        self.window._button("race_" + name, text, 0, 0, 0, action)

    def show_controls(self, visible):
        for key in self.keys:
            show = visible and (self.details or key not in ("units", "detail_text"))
            self.window.user32.ShowWindow(self.window.controls["race_" + key], 5 if show else 0)

    def open(self):
        self.connection = PageConnection(self.viewer)
        self.details = None
        self.last_details = None
        for handle in self.home:
            self.window.user32.ShowWindow(handle, 0)
        self.layout()
        for key, text in DETAILS.items():
            self.window._set("race_" + key, "展开" + text)
        self.show_controls(True)
        self.refresh(False)

    def layout(self):
        import ctypes
        from ctypes import wintypes

        bounds = wintypes.RECT()
        self.window.user32.GetClientRect(self.window.hwnd, ctypes.byref(bounds))
        width = bounds.right - 40

        def move(key, left, top, w, height):
            self.window.user32.MoveWindow(self.window.controls["race_" + key], left, top, w, height, True)

        move("heading", 20, 18, 300, 32)
        move("back", width - 206, 13, 226, 32)
        for key, top, height in (("status", 62, 24), ("plugin", 94, 44), ("inputs", 140, 24),
                                 ("hud_status", 218, 28), ("subtitle", 248, 33),
                                 ("error", 317, 42), ("units", 416, 28)):
            move(key, 20, top, width, height)
        for key, left, size in (("test", 20, 135), ("mute", 163, 95), ("hud", 266, 172),
                                 ("events", 20, 202), ("raw", 230, 196)):
            move(key, left, 368 if key in DETAILS else 178, size, 32)
        move("detail_text", 20, 446, width, max(85, bounds.bottom - 461))

    def send(self, action):
        if self.connection:
            self.connection.send(action)
            self.refresh(False)

    def toggle_hud(self):
        if self.connection:
            self.send("hud-off" if self.connection.state.get("radio", {}).get("hud_enabled", True) else "hud-on")

    def toggle_details(self, key):
        if not self.connection:
            return
        self.details = None if self.details == key else key
        self.last_details = None
        for name, text in DETAILS.items():
            self.window._set("race_" + name, ("收起" if self.details == name else "展开") + text)
        self.show_controls(True)
        self.update_details()

    def update_details(self):
        if self.details:
            text = details_text(self.details, self.connection.state)
            if text != self.last_details:
                edit = self.window.controls["race_detail_text"]
                send = self.window.user32.SendMessageW
                top = send(edit, 0x00CE, 0, 0) if self.last_details is not None else 0  # EM_GETFIRSTVISIBLELINE
                self.window._set("race_detail_text", text.replace("\n", "\r\n"))
                if top:
                    send(edit, 0x00B6, 0, top)  # EM_LINESCROLL
                self.last_details = text

    def refresh(self, busy):
        if not busy:
            self.connection.refresh()
        state = self.connection.state
        values = display_state(state)
        if not self.connection.connected:
            values["status"] = ("多车电台后台已断开，请返回首页后重进。"
                                if state or not self.viewer.running else "多车电台已启动 · 等待读取状态")
            values["subtitle"] = ""
        radio = state.get("radio", {})
        values.update(error=self.connection.error or state.get("archive_error", ""), mute="恢复声音" if radio.get("muted") else "静音",
                      hud=HUD + (" · 开" if radio.get("hud_enabled", True) else " · 关"))
        for key, value in values.items():
            name = "race_" + key
            if self.window._text(name) != value:
                self.window._set(name, value)
        enabled = self.connection.connected and self.connection.command is None and not busy
        for key in ("test", "mute", "hud", "back"):
            self.window.user32.EnableWindow(self.window.controls["race_" + key], not busy if key == "back" else enabled)
        self.update_details()

    def close(self):
        self.connection.close()
        self.connection = None
        self.show_controls(False)
        for handle in self.home:
            self.window.user32.ShowWindow(handle, 5)
