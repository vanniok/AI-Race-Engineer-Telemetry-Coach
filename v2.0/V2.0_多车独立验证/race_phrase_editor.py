"""Local editor for the offline AI race radio phrase file."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from string import Formatter
import tempfile
import tkinter as tk
from tkinter import messagebox, ttk

ROOT = Path(__file__).resolve().parent
CURRENT = ROOT / "V2.0_语音提示词_zh-CN.json"
DEFAULT = ROOT / "V2.0_语音提示词_默认.json"

LABELS = {
    "pit.welcome": "维修区欢迎",
    "spotter.left": "左侧首次有车",
    "spotter.right": "右侧首次有车",
    "spotter.both": "左右同时有车",
    "spotter.hold": "两侧持续有车",
    "spotter.hold_left": "右侧持续有车",
    "spotter.hold_right": "左侧持续有车",
    "spotter.clear_left": "左侧清空、右侧仍有车",
    "spotter.clear_right": "右侧清空、左侧仍有车",
    "spotter.clear": "两侧清空",
    "race.ready": "准备起跑",
    "race.start": "绿旗起跑",
    "race.resume": "恢复比赛",
    "race.lead": "升到第一",
    "race.position": "比赛名次变化",
    "race.laps_remaining": "剩余圈数",
    "race.final_lap": "最后一圈",
    "race.finish": "普通完赛",
    "race.win": "第一名获胜",
    "pace.lap_time": "上一圈用时",
    "pace.gap_ahead_closing": "与前车差距",
    "pace.gap_behind_closing": "后车正在接近",
    "flag.yellow": "黄旗",
    "flag.blue": "蓝旗",
    "hazard.ahead": "前方慢车或停车",
    "hazard.rejoin": "重返赛道注意来车",
    "hazard.spin": "车辆旋转",
    "pit.opponent_entered": "对手进站",
    "pit.exit_traffic": "出站口有车",
    "fuel.low": "低油量提醒",
    "fuel.range": "剩余油量可跑圈数",
    "fuel.box_this_lap": "本圈进站加油",
    "car.possible_damage": "撞击后检查车辆",
    "car.contact": "与其他车辆碰撞",
    "rules.track_limits": "赛道限制或四轮出界",
    "rules.pit_speeding": "维修区超速",
    "rules.penalty": "比赛处罚",
    "pace.overall_best": "玩家全场最快",
    "pace.personal_best": "玩家个人最快",
    "pace.opponent_overall_best": "对手全场最快",
}


def _decode(raw: bytes) -> dict:
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError(f"JSON 存在重复字段：{key}")
            result[key] = value
        return result

    data = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=unique)
    if (not isinstance(data, dict) or data.get("schema_version") != 1
            or data.get("language") != "zh-CN" or not isinstance(data.get("phrases"), dict)):
        raise ValueError("提示词文件格式不正确。")
    return data


def _fields(text: str) -> set[str]:
    fields = set()
    for _, name, spec, conversion in Formatter().parse(text):
        if name is not None:
            if not name or not name.isidentifier() or spec or conversion:
                raise ValueError("变量格式不正确，请使用 {变量名}。")
            fields.add(name)
    return fields


def _phrases(value, label):
    options = [value] if isinstance(value, str) else value
    if not isinstance(options, list) or not options or any(
        not isinstance(item, str) or not item.strip() or "\n" in item or "\r" in item for item in options
    ):
        raise ValueError(f"「{label}」每条文案都需要有文字，随机文案请每行一条。")
    return options


def _validate(data: dict, baseline: dict) -> None:
    phrases, defaults = data["phrases"], baseline["phrases"]
    missing = defaults.keys() - phrases.keys()
    if missing:
        raise ValueError("缺少提示词事件：" + "、".join(sorted(missing)))
    for event, value in phrases.items():
        label = LABELS.get(event, event)
        options = _phrases(value, label)
        reference = _phrases(defaults.get(event, value), label)
        expected = _fields(reference[0])
        for example in reference:
            if _fields(example) != expected:
                raise ValueError(f"「{label}」的默认随机文案变量不一致。")
        for option in options:
            if _fields(option) != expected:
                names = "、".join("{" + name + "}" for name in sorted(expected)) or "无"
                raise ValueError(f"「{label}」的每条文案必须使用以下变量：{names}")


def _write_bytes_atomically(path: Path, data: bytes) -> None:
    staged = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
            staged = Path(stream.name)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(staged, path)
    finally:
        if staged is not None:
            staged.unlink(missing_ok=True)


def open_editor(root, race_active):
    try:
        default_bytes = DEFAULT.read_bytes()
        baseline = _decode(default_bytes)
        _validate(baseline, baseline)
        source = CURRENT.read_bytes()
        try:
            document = _decode(source)
            _validate(document, baseline)
            initial_error = ""
        except (UnicodeError, ValueError) as exc:
            document = baseline
            initial_error = f"当前提示词文件读取失败：{exc}\n已显示默认内容，点「应用」后恢复。"
    except (OSError, UnicodeError, ValueError) as exc:
        messagebox.showerror("无法打开提示词", str(exc), parent=root)
        return

    window = tk.Toplevel(root)
    window.title("AI 多车竞赛提示词")
    window.geometry("900x740")
    window.minsize(720, 500)
    window.transient(root)
    window.grab_set()

    top = ttk.Frame(window, padding=10)
    top.pack(fill="x")
    ttk.Label(top, text="修改播报文字。随机文案每行一条，花括号里的变量请保留。").pack(anchor="w")
    if initial_error:
        ttk.Label(top, text=initial_error, foreground="#a42f2f", wraplength=820).pack(anchor="w")
    panel = ttk.Frame(window, padding=(10, 0))
    panel.pack(fill="both", expand=True)
    canvas = tk.Canvas(panel, highlightthickness=0)
    scroll = ttk.Scrollbar(panel, orient="vertical", command=canvas.yview)
    canvas.configure(yscrollcommand=scroll.set)
    scroll.pack(side="right", fill="y")
    canvas.pack(side="left", fill="both", expand=True)
    form = ttk.Frame(canvas)
    holder = canvas.create_window(0, 0, anchor="nw", window=form)
    canvas.bind("<Configure>", lambda event: canvas.itemconfigure(holder, width=event.width))
    form.bind("<Configure>", lambda _: canvas.configure(scrollregion=canvas.bbox("all")))
    form.columnconfigure(1, weight=1)

    editors = {}
    kinds = {}
    def populate(values):
        for child in form.winfo_children():
            child.destroy()
        editors.clear()
        kinds.clear()
        for row, (event, value) in enumerate(values["phrases"].items()):
            label = LABELS.get(event, event)
            options = _phrases(value, label)
            ttk.Label(form, text=label, width=22, anchor="w").grid(row=row, column=0, sticky="nw", padx=(0, 8), pady=3)
            editor = tk.Text(form, height=max(1, min(4, len(options))), wrap="word", width=45)
            editor.insert("1.0", "\n".join(options))
            editor.grid(row=row, column=1, sticky="ew", pady=3)
            editors[event] = editor
            kinds[event] = isinstance(value, list)
        canvas.yview_moveto(0)

    working = document
    original_hash = hashlib.sha256(source).digest()
    populate(working)

    def reset():
        nonlocal working
        if messagebox.askyesno("恢复默认", "将编辑窗口中的提示词恢复到默认内容。点击「应用」后保存，是否继续？", parent=window):
            working = _decode(default_bytes)
            populate(working)

    def apply():
        nonlocal source, original_hash, working
        if race_active():
            messagebox.showerror("无法应用", "请先退出 AI 多车竞赛，再应用提示词。", parent=window)
            return
        try:
            current = CURRENT.read_bytes()
            if hashlib.sha256(current).digest() != original_hash:
                raise ValueError("提示词文件已被其他程序修改，请关闭窗口后重新打开。")
            document = dict(working)
            document["phrases"] = {}
            for event, editor in editors.items():
                text = editor.get("1.0", "end-1c")
                document["phrases"][event] = text.split("\n") if kinds[event] else text
            _validate(document, baseline)
            encoded = (json.dumps(document, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
            _write_bytes_atomically(CURRENT, encoded)
            source = encoded
            original_hash = hashlib.sha256(encoded).digest()
            working = document
        except (OSError, UnicodeError, ValueError) as exc:
            messagebox.showerror("应用失败", str(exc), parent=window)
            return
        messagebox.showinfo("已应用", "提示词已保存。下次开启 AI 多车竞赛时生效。", parent=window)

    controls = ttk.Frame(window, padding=10)
    controls.pack(fill="x")
    ttk.Button(controls, text="恢复默认", command=reset).pack(side="left")
    ttk.Button(controls, text="应用", command=apply).pack(side="right")
    ttk.Button(controls, text="关闭", command=window.destroy).pack(side="right", padx=8)
    window.bind("<MouseWheel>", lambda event: canvas.yview_scroll(-int(event.delta / 120), "units"))
