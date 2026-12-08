"""Editable text for the host's beginner coach."""
from collections import Counter
import json
import logging
from pathlib import Path
from string import Formatter
from tempfile import NamedTemporaryFile

from runtime_paths import app_root
from single_coach.voice_lines import DEFAULT_PHRASES, UNUSED_COLLISION_PHRASES

logger = logging.getLogger(__name__)


def phrases_path() -> Path:
    return app_root() / "data" / "beginner_voice_lines.json"


def _fields(text):
    return Counter((field, spec, conversion) for _, field, spec, conversion in Formatter().parse(text)
                   if field is not None)


def _validate(overrides):
    if not isinstance(overrides, dict) or overrides.keys() - DEFAULT_PHRASES.keys():
        raise ValueError("初级提示词文件包含未知项目。")
    for key, value in overrides.items():
        default = DEFAULT_PHRASES[key]
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"「{default}」的播报文字不能为空。")
        try:
            matches = _fields(value) == _fields(default)
        except ValueError:
            matches = False
        if not matches:
            raise ValueError(f"请保留「{default}」中的花括号及变量。")
    return overrides


def _read(path):
    try:
        with path.open(encoding="utf-8-sig") as file:
            overrides = json.load(file)
    except FileNotFoundError:
        return dict(DEFAULT_PHRASES)
    return DEFAULT_PHRASES | _validate(overrides)


def load_phrases(path=None):
    try:
        return _read(path if path is not None else phrases_path())
    except (OSError, ValueError):
        logger.warning("初级提示词读取失败，使用默认话术。", exc_info=True)
        return dict(DEFAULT_PHRASES)


def save_phrases(values, path=None):
    path = path if path is not None else phrases_path()
    overrides = {key: value.strip() for key, value in _validate(values).items()
                 if value.strip() != DEFAULT_PHRASES[key]}
    path.parent.mkdir(parents=True, exist_ok=True)
    staged = None
    try:
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                prefix=".beginner-voice-", delete=False) as file:
            staged = Path(file.name)
            json.dump(overrides, file, ensure_ascii=False, indent=2)
            file.write("\n")
        staged.replace(path)
    finally:
        if staged is not None:
            staged.unlink(missing_ok=True)


def open_editor(root, coach_active):
    import tkinter as tk
    from tkinter import messagebox, ttk

    path = phrases_path()
    try:
        values = _read(path)
        warning = ""
    except (OSError, ValueError) as exc:
        values = DEFAULT_PHRASES
        warning = f"当前提示词读取失败，已显示默认内容。{exc}"

    window = tk.Toplevel(root)
    window.title("初级提醒提示词")
    window.geometry("820x640")
    window.minsize(620, 420)
    window.transient(root)
    window.grab_set()

    info = ttk.Frame(window, padding=10)
    info.pack(fill="x")
    ttk.Label(info, text="修改初级播报文字，保留花括号中的变量。").pack(anchor="w")
    if warning:
        ttk.Label(info, text=warning, foreground="#a42f2f", wraplength=590).pack(anchor="w")
    panel = ttk.Frame(window, padding=(10, 0))
    panel.pack(fill="both", expand=True)
    canvas = tk.Canvas(panel, highlightthickness=0)
    scroll = ttk.Scrollbar(panel, orient="vertical", command=canvas.yview)
    canvas.configure(yscrollcommand=scroll.set)
    scroll.pack(side="right", fill="y")
    canvas.pack(side="left", fill="both", expand=True)
    form = ttk.Frame(canvas)
    content = canvas.create_window(0, 0, anchor="nw", window=form)
    form.columnconfigure(1, weight=1)
    canvas.bind("<Configure>", lambda event: canvas.itemconfigure(content, width=event.width))
    form.bind("<Configure>", lambda _: canvas.configure(scrollregion=canvas.bbox("all")))
    window.bind("<MouseWheel>", lambda event: canvas.yview_scroll(-int(event.delta / 120), "units"))

    fields = {}
    for row, (key, default) in enumerate(DEFAULT_PHRASES.items()):
        if key == "lap_time" or key in UNUSED_COLLISION_PHRASES:
            continue  # The host supplies its own official lap-time feedback.
        value = tk.StringVar(master=window, value=values[key])
        fields[key] = value
        ttk.Label(form, text=default, wraplength=240).grid(
            row=row, column=0, sticky="w", padx=(0, 8), pady=4)
        ttk.Entry(form, textvariable=value).grid(row=row, column=1, sticky="ew", pady=4)

    def reset():
        if messagebox.askyesno("恢复默认", "将编辑窗口恢复到默认文案，点击「应用」后保存。", parent=window):
            for key, value in fields.items():
                value.set(DEFAULT_PHRASES[key])

    def apply():
        if coach_active():
            messagebox.showerror("无法应用", "请先停止教练，再应用初级提示词。", parent=window)
            return
        try:
            save_phrases({key: variable.get() for key, variable in fields.items()}, path)
        except (OSError, ValueError) as exc:
            messagebox.showerror("应用失败", str(exc), parent=window)
            return
        messagebox.showinfo("已应用", "下次开启初级提醒时生效。", parent=window)

    controls = ttk.Frame(window, padding=10)
    controls.pack(fill="x")
    ttk.Button(controls, text="恢复默认", command=reset).pack(side="left")
    ttk.Button(controls, text="应用", command=apply).pack(side="right")
    ttk.Button(controls, text="关闭", command=window.destroy).pack(side="right", padx=8)
    return window
