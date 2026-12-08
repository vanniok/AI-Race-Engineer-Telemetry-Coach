# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
# Modified for the AC-only V2.0 release.
"""Small Tk desktop shell; telemetry and file work stay outside the UI thread."""
from __future__ import annotations

import argparse
import json
from dataclasses import dataclass
from datetime import datetime
import logging
import math
import os
from pathlib import Path

from local_voice_pack import is_natural_voice
import queue
import threading
import sys
from typing import Any, Callable

for _thread_option in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS", "NUMEXPR_NUM_THREADS"):
    os.environ.setdefault(_thread_option, "1")

if getattr(sys, "frozen", False):
    # Set before _tkinter loads Tcl and caches its library environment.
    for _variable, _folder in (("TCL_LIBRARY", "_tcl_data"), ("TK_LIBRARY", "_tk_data")):
        os.environ[_variable] = Path(os.path.relpath(Path(sys._MEIPASS) / _folder, Path.cwd())).as_posix()

try:
    import tkinter as tk
    from tkinter import messagebox, simpledialog, ttk
except ImportError:
    # Keep source-only fallback support; a frozen release must retain the tested Tk UI.
    tk = messagebox = ttk = None

from runtime_paths import app_root
from customer_profiles import DEFAULT_VOICE_GAIN_DB, VOICE_GAIN_DB_CHOICES, validate_customer_text

PROJECT_DIR = app_root()
REFRESH_MS = 500
GAME_LABELS = {"ac": "Assetto Corsa"}
STATUS_LABELS = {
    "idle": "尚未连接", "stopped": "已停止", "waiting": "等待游戏",
    "connecting": "正在连接", "connected": "已连接", "recording": "正在记录完整圈",
    "stopping": "正在停止", "error": "发生错误", "starting": "正在准备",
    "live": "已连接 · 正在采集", "paused": "已连接 · 采集暂停",
    "waiting_game": "等待游戏遥测", "waiting_session": "等待进入驾驶会话",
    "waiting_line": "已连接 · 等待有效过线", "pit": "已连接 · 维修区",
    "replay": "已连接 · 回放中", "unsupported": "游戏版本不支持",
}
SURFACE_MODES = {"auto": "自动", "dry": "干地", "wet": "湿地"}
SURFACE_LABELS = {"dry": "干地", "wet": "湿地", "unknown": "未知"}
SURFACE_HINT = "优先读取 CSP 路面。没有可用数据时，可手选干地或湿地。圈中改选从下一圈生效。"
AUTO_VOICE_LABEL = "自动中文（默认慧慧）"
DEFAULT_VOICE_HINT = "中文推荐慧慧 / Tracy"
LOGGER = logging.getLogger(__name__)
DIAGNOSTICS_UNAVAILABLE = "当前自检未启用诊断。"


def operation_result_message(name: str, error: Exception | None = None) -> str:
    if error:
        return name + "未完成。"
    if name == "开始连接":
        return "已提交开始请求；实际连接情况见连接状态。"
    return name + "完成。"


def runtime_task_message(previous: dict[str, Any], state: dict[str, Any], task: str) -> str:
    """A completed UI request never claims the telemetry worker connected or stopped."""
    phase = state.get("phase") or state.get("status")
    if not state.get("running") and (previous.get("running") or task.startswith("正在停止")):
        return "教练已退出；" + ("请查看错误信息。" if state.get("error") or phase == "error" else "已完成停止和完整圈保存。")
    return task


def status_message(state: dict[str, Any]) -> str:
    message = str(state.get("last_message") or "选择游戏后点击“开始连接”。")
    details = state.get("status_details")
    if isinstance(details, dict):
        details = "\n".join(f"{key}：{value}" for key, value in details.items() if value is not None)
    elif isinstance(details, (list, tuple)):
        details = "\n".join(str(value) for value in details)
    if details and str(details) not in message:
        message += "\n" + str(details)
    return message


def personal_laps_text(records: list[dict[str, Any]]) -> str:
    return "\n\n".join(f"ID {item.get('id')} · Lap {item.get('lap_number', '?')} · {format_lap_time(item.get('lap_time'))}"
                         f" · {surface_label(item.get('surface'))}\n"
                         f"{item.get('car_model') or ''} · {item.get('track_name') or ''}" for item in records) or "尚无已保存完整个人圈。"


def diagnostics_info(controller: Any) -> dict[str, Any]:
    """Read the controller's memory snapshot, including UI-only smoke fixtures."""
    getter = getattr(controller, "diagnostics_info", None)
    if not callable(getter):
        return {"enabled": False, "logs": DIAGNOSTICS_UNAVAILABLE}
    return dict(getter())


def diagnostics_identity_text(info: dict[str, Any]) -> str:
    return (f"软件版本：{info.get('app_version') or '—'}\n"
            f"当前诊断会话：{info.get('session_id') or '—'}\n"
            f"日志文件：{info.get('log_path') or '—'}\n"
            f"日志队列丢弃：{info.get('dropped_log_count', 0)}；磁盘写入异常：{info.get('disk_error_count', 0)}")


def export_diagnostics_local(controller: Any, issue_note: str) -> Path:
    exporter = getattr(controller, "export_diagnostics", None)
    if not callable(exporter):
        raise ValueError(DIAGNOSTICS_UNAVAILABLE)

    result = Path(exporter(issue_note)).resolve()
    desktop = Path(app_root()).resolve()

    if result.suffix.lower() != ".zip" or result.parent != desktop:
        raise ValueError("诊断包必须是程序所在文件夹中的 ZIP 文件。")

    return result


def diagnostics_export_message(path: Path) -> str:
    return f"诊断包已保存：\n{path}\n请将ZIP与问题发生时间/现象反馈。"


def check_voice_result(value: Any) -> None:
    if isinstance(value, int) and value != 0:
        raise ValueError("声音测试未成功，请查看音频设备及终端提示。")


def recording_status_text(state: dict[str, Any]) -> str:
    """Describe coach recording independently of the game's lap timer."""
    phase = state.get("phase")
    if phase == "stopping":
        return "正在停止 · 已停止记录"
    if not state.get("connected") or phase in {"idle", "stopped", "starting", "connecting", "error", "waiting_game"}:
        return "未连接 · 未开始记录"
    if phase == "pit":
        return "维修区 · 未开始记录"
    if phase in {"paused", "replay"}:
        return "暂停 / 回放 · 暂停记录"
    if state.get("recording"):
        return "记录中 · 已通过有效起点"
    return "等待有效过线 · 尚未开始完整圈记录"


def game_lap_time_text(state: dict[str, Any]) -> str:
    if state.get("timer_source") == "unavailable":
        return "—"
    return format_lap_time(state.get("current_lap_time"))


def lap_timer_label(state: dict[str, Any]) -> str:
    return "教练估算计时" if state.get("timer_source") == "measured" else "游戏圈内计时"


def surface_label(surface: str | None) -> str:
    return SURFACE_LABELS.get(surface, SURFACE_LABELS["unknown"])


def surface_status_text(state: dict[str, Any]) -> str:
    surface = state.get("surface", "unknown")
    source = state.get("surface_source")
    source_label = {"game": "游戏遥测", "manual": "手动"}.get(source)
    text = "当前生效：" + surface_label(surface)
    if source_label and surface in ("dry", "wet"):
        text += f"（{source_label}）"
    mode = state.get("surface_mode", "auto")
    if state.get("running") and source != "game" and (mode == "auto" and source == "manual"
                                                     or mode in ("dry", "wet") and mode != surface):
        text += " · 等待下一有效圈"
    return text


def voice_choices(records: list[dict[str, Any]] | None) -> list[tuple[str, str | None]]:
    """Scalar labels and IDs only; COM objects never reach either UI thread."""
    choices: list[tuple[str, str | None]] = [(AUTO_VOICE_LABEL, None)]
    seen: set[str] = set()
    for record in records or []:
        identifier, name = record.get("id"), str(record.get("name") or "")
        if not isinstance(identifier, str) or not identifier or identifier in seen:
            continue
        if is_natural_voice(identifier):
            name = "晓晓" if "xiaoxiao.1" in identifier.casefold() else name or identifier
            label = name + "（微软自然声线 · 离线）"
            if any(existing == label for existing, _ in choices):
                label += " · " + str(len(choices))
            choices.append((label, identifier))
            seen.add(identifier)
            continue
        gender = str(record.get("gender") or "").lower()
        if gender not in {"female", "女", "女性"}:
            continue
        language = str(record.get("language") or "").lower().replace("_", "-")
        lowered = name.lower()
        if "tracy" in lowered or language in {"zh-hk", "zh-hant-hk", "c04", "0c04", "yue", "yue-hk"}:
            tag = "粤语"
        elif "zira" in lowered or language.startswith("en") or language in {"409", "0409"}:
            tag = "英语，用于英语播报"
        elif "huihui" in lowered or "慧慧" in name or language.startswith("zh") or language in {"804", "0804"}:
            tag = "普通话"
        else:
            tag = str(record.get("language") or "语言未标明")
        display_name = ("慧慧 Huihui" if "huihui" in lowered else "Tracy" if "tracy" in lowered
                        else "Zira" if "zira" in lowered else name or identifier)
        label = display_name + "（" + tag + "）"
        if any(existing == label for existing, _ in choices):
            label += " · " + str(len(choices))
        choices.append((label, identifier))
        seen.add(identifier)
    return choices


def available_voice_records(controller: Any) -> list[dict[str, Any]]:
    enumerate_voices = getattr(controller, "list_voices", None)
    return enumerate_voices() if callable(enumerate_voices) else []


RACE_VOICE_LOCK_HINT = "请先退出 AI 多车竞赛，再更换音色。"


def start_race_with_applied_voice(controller: Any, viewer: Any) -> None:
    state = controller.snapshot()
    identifier = state.get("voice_id")
    label = state.get("voice_name")
    if identifier is None:
        try:
            voices = available_voice_records(controller)
        except Exception:
            LOGGER.warning("获取客户中心默认声线失败，多车电台将自动选择本机声线。", exc_info=True)
            voices = []
        default = next((record for record in voices if record.get("default")), {})
        identifier, label = default.get("id"), default.get("name")
    if label == "自动中文 / 尚未读取":
        label = None
    viewer.start(voice_id=identifier, voice_label=label,
                 customer_id=state["customer_id"], customer_name=state.get("customer_nickname"),
                 gain_db=state.get("voice_gain_db", DEFAULT_VOICE_GAIN_DB))


def voice_selection_hint(choices: list[tuple[str, str | None]], selected_id: str | None) -> str:
    label = next((label for label, identifier in choices if identifier == selected_id), "")
    if selected_id is not None and is_natural_voice(selected_id) and label:
        return "微软自然声线 · 本机离线合成"
    if selected_id is not None and not label:
        return "已保存声线本机未找到；中文提示自动回退"
    if "英语" in label:
        return "Zira 英语；中文提示自动回退" if "zira" in label.lower() else "英语声线；中文提示自动回退"
    return DEFAULT_VOICE_HINT


def format_lap_time(value: Any) -> str:
    """Use a stable display for absent, invalid and positive lap times."""
    if isinstance(value, bool):
        return "—"
    try:
        seconds = float(value)
    except (TypeError, ValueError, OverflowError):
        return "—"
    if not math.isfinite(seconds) or seconds < 0:
        return "—"
    milliseconds = round(seconds * 1000)
    minutes, remainder = divmod(milliseconds, 60000)
    whole_seconds, fraction = divmod(remainder, 1000)
    return f"{minutes}:{whole_seconds:02d}.{fraction:03d}"


def local_path(value: str | Path) -> Path:
    """Validate before reading; imported files remain within this project."""
    candidate = Path(value)
    lexical = Path(os.path.abspath(candidate if candidate.is_absolute() else PROJECT_DIR / candidate))
    if not lexical.is_relative_to(PROJECT_DIR):
        raise ValueError("请先将文件复制到本项目的 imports 文件夹，再从这里选择。")
    resolved = lexical.resolve()
    if not resolved.is_relative_to(PROJECT_DIR):
        raise ValueError("文件链接指向项目外；请把实际文件复制到项目内。")
    return resolved


def read_report(value: str | Path) -> str:
    path = local_path(value)
    with path.open("r", encoding="utf-8-sig") as stream:
        content = stream.read(1024 * 1024 + 1)
    if len(content) > 1024 * 1024:
        raise ValueError("报告超过 1 MiB，请在项目编辑器中查看。")
    return content


def report_markdown_path(paths: Any) -> Path:
    if isinstance(paths, (str, Path)):
        return local_path(paths)
    for candidate in paths or ():
        if str(candidate).lower().endswith(".md"):
            return local_path(candidate)
    raise ValueError("未找到 Markdown 复盘报告。")


def ensure_game_context(expected: str, current: str) -> None:
    if expected != current:
        raise ValueError("游戏已切换，请关闭旧窗口并重新打开当前游戏的数据。")


def ensure_record_context(expected: dict[str, Any], current: dict[str, Any]) -> None:
    """A history action is owned by the customer and game that opened it."""
    ensure_game_context(expected.get("game_id"), current.get("game_id"))
    if expected.get("customer_id") != current.get("customer_id"):
        raise ValueError("客户已切换，请关闭旧窗口并重新打开当前客户的记录。")


def record_save_status_text(state: dict[str, Any]) -> str:
    summary = (f"本次已保存 {state.get('saved_laps', 0)} 圈 · "
               f"写入中 {state.get('pending_laps', 0)} 圈 · 失败 {state.get('failed_laps', 0)} 圈")
    if state.get("save_error"):
        return summary + "；保存失败：" + str(state["save_error"])
    if state.get("save_status") in ("saving", "pending"):
        return summary + "；等待实际写入确认"
    if state.get("export_error"):
        return summary + "；CSV导出未完成：" + str(state["export_error"])
    return summary


def customer_form_validation(nickname: str, address: str) -> tuple[dict[str, str], dict[str, str]]:
    values, errors = {}, {}
    for key, value in (("nickname", nickname), ("address", address)):
        try:
            values[key] = validate_customer_text(value, address=key == "address")
        except ValueError as exc:
            errors[key] = str(exc)
    return values, errors


def customer_deletion_prompt(profile: dict[str, Any]) -> str:
    message = ("确定永久删除客户“" + str(profile["nickname"]) + "”（ID 后6位："
               + str(profile["id"])[-6:] + "）？\n\n"
               "将删除该客户的 AC 圈记录、CSV／JSON、练习片段、复盘报告"
               "以及声音偏好。此操作无法撤销。")
    if profile.get("legacy") is True:
        message += "\n\n这是默认档案，删除后将创建一个全新、空记录的默认档案。"
    return message


def history_lap_values(lap: dict[str, Any], best_ids: set[int]) -> tuple:
    recorded_at = str(lap.get("created_at") or "")

    try:
        timestamp = datetime.fromisoformat(recorded_at.replace("Z", "+00:00"))
        if timestamp.tzinfo is not None:
            recorded_at = timestamp.astimezone().strftime("%Y-%m-%d %H:%M:%S")
        else:
            recorded_at = recorded_at.replace("T", " ")
    except ValueError:
        recorded_at = recorded_at.replace("T", " ")

    return (
        lap["id"],
        format_lap_time(lap.get("lap_time")),
        "个人最佳" if lap["id"] in best_ids else "",
        recorded_at,
        surface_label(lap.get("surface")),
        lap.get("car_model") or "",
        lap.get("track_name") or "",
    )


@dataclass
class TaskResult:
    name: str
    callback: Callable[[Any], None] | None
    value: Any = None
    error: Exception | None = None


class BackgroundTask:
    """One admitted task at a time, with all callbacks run by the UI caller."""

    def __init__(self) -> None:
        self._results: queue.Queue[TaskResult] = queue.Queue(maxsize=1)
        self._busy = False
        self._lock = threading.Lock()

    @property
    def busy(self) -> bool:
        with self._lock:
            return self._busy

    def submit(self, name: str, action: Callable[[], Any],
               callback: Callable[[Any], None] | None = None) -> bool:
        with self._lock:
            if self._busy:
                return False
            self._busy = True

        def run() -> None:
            try:
                result = TaskResult(name, callback, value=action())
            except Exception as exc:
                LOGGER.exception("Desktop background task failed: %s", name)
                result = TaskResult(name, callback, error=exc)
            self._results.put(result)

        threading.Thread(target=run, name="desktop-file-task", daemon=True).start()
        return True

    def poll(self) -> TaskResult | None:
        try:
            result = self._results.get_nowait()
        except queue.Empty:
            return None
        with self._lock:
            self._busy = False
        return result


class DesktopApp:

    race_viewer = None
    _race_page = None
    _starting_single_mode: str | None = None

    def __init__(self, root: tk.Tk, controller: Any, *, race_viewer=None) -> None:
        self.root, self.controller = root, controller
        self.race_viewer = race_viewer
        self.tasks = BackgroundTask()
        self._voice_tasks = BackgroundTask()
        self._voice_preview = None
        self._voice_available_choices = voice_choices([])
        self._voice_choices = list(self._voice_available_choices)
        self._voice_list_loaded = False
        self._voice_active: tuple[str, str | None, int] | None = None
        self._voice_draft: tuple[str, str | None, int] = ("friendly", None, DEFAULT_VOICE_GAIN_DB)
        self._voice_customer_id: str | None = None
        self._closing = False
        self._close_started = False
        self._destroyed = False
        self._last_snapshot: dict[str, Any] = {}
        self._data_windows: list[tk.Toplevel] = []
        self._diagnostics_panel: dict[str, Any] | None = None
        self._customer_panel: dict[str, Any] | None = None
        self._buttons: list[ttk.Button] = []
        self._after_id: str | None = None
        self._stop_requested = False
        self._vars = {key: tk.StringVar(value="—") for key in (
            "game", "status", "track", "car", "lap", "current", "last", "best",
            "reference", "source", "surface", "recording", "save", "timer_label", "voice_hint", "voice_apply_status",
            "message", "error", "task", "customer")}
        from voice_packs import config_warnings
        from coaching_rules import config_warnings as rule_config_warnings
        self._vars["voice_pack_warning"] = tk.StringVar(
            value="；".join((*config_warnings(), *rule_config_warnings())))
        self.voice_enabled = tk.BooleanVar(value=True)
        self.subtitle_enabled = tk.BooleanVar(value=False)
        self._single_options_open = tk.BooleanVar(value=False)
        self.brake_cues_enabled = tk.BooleanVar(value=False)
        self.beginner_brake_cues = tk.BooleanVar(value=False)
        self.voice_style = tk.StringVar(value="亲切鼓励")
        self.voice_choice = tk.StringVar(value=AUTO_VOICE_LABEL)
        self.voice_gain = tk.StringVar(value=f"{DEFAULT_VOICE_GAIN_DB} dB")
        self.surface_mode = tk.StringVar(value="")
        root.report_callback_exception = self._report_callback_exception
        self._build()
        self._voice_tasks.submit("读取声线", lambda: available_voice_records(self.controller), self._voices_loaded)
        root.protocol("WM_DELETE_WINDOW", self.request_close)
        self._refresh()

    def _display_name(self, game_id: str, kind: str, original: str) -> str:
        path = PROJECT_DIR / "data" / "display_names.json"
        try:
            with path.open("r", encoding="utf-8") as stream:
                names = json.load(stream)
        except FileNotFoundError:
            return original
        except (OSError, ValueError, TypeError):
            LOGGER.exception("读取显示名称失败")
            return original

        key = f"{game_id}|{kind}|{original}"
        value = names.get(key) if isinstance(names, dict) else None
        return value if isinstance(value, str) and value else original

    def _rename_current_identity(self) -> None:
        snapshot = self.controller.snapshot()
        game_id = snapshot.get("game_id")
        track = snapshot.get("track_name")
        car = snapshot.get("car_model")
        if not game_id or not track or not car:
            messagebox.showinfo(
                "修改显示名称",
                "请先连接游戏，等首页显示赛道和车型后再修改。",
                parent=self.root,
            )
            return

        track_name = simpledialog.askstring(
            "修改赛道显示名称",
            f"当前赛道 / 布局 ID：{track}\n请输入显示名称：",
            initialvalue=self._display_name(game_id, "track", track),
            parent=self.root,
        )
        if track_name is None:
            return

        car_name = simpledialog.askstring(
            "修改车型显示名称",
            f"当前车型 ID：{car}\n请输入显示名称：",
            initialvalue=self._display_name(game_id, "car", car),
            parent=self.root,
        )
        if car_name is None:
            return

        path = PROJECT_DIR / "data" / "display_names.json"
        temporary = path.with_suffix(".tmp")
        try:
            if path.exists():
                with path.open("r", encoding="utf-8") as stream:
                    names = json.load(stream)
                if not isinstance(names, dict):
                    raise ValueError("名称映射文件格式不正确。")
            else:
                names = {}

            for kind, original, value in (
                ("track", track, track_name.strip()),
                ("car", car, car_name.strip()),
            ):
                key = f"{game_id}|{kind}|{original}"
                if value and value != original:
                    names[key] = value
                else:
                    names.pop(key, None)

            path.parent.mkdir(parents=True, exist_ok=True)
            with temporary.open("w", encoding="utf-8") as stream:
                json.dump(names, stream, ensure_ascii=False, indent=2)
            os.replace(temporary, path)
        except (OSError, ValueError, TypeError) as exc:
            messagebox.showerror("保存失败", str(exc), parent=self.root)
            return

        messagebox.showinfo(
            "保存完成",
            "显示名称已保存，重新打开曲线窗口后生效。",
            parent=self.root,
        )    

    def _build(self) -> None:
        root = self.root
        games = GAME_LABELS["ac"]
        root.title("本地赛车语音教练 · V2.0 · " + games)
        root.geometry("1000x700")
        root.minsize(840, 620)
        root.configure(background="#f2f5f8")
        style = ttk.Style(root)
        if "clam" in style.theme_names():
            style.theme_use("clam")
        style.configure("TFrame", background="#f2f5f8")
        style.configure("TLabel", background="#f2f5f8", font=("Segoe UI", 10))
        style.configure("Title.TLabel", font=("Segoe UI", 21, "bold"), foreground="#16324d")
        style.configure("Hint.TLabel", foreground="#526679")
        style.configure("Number.TLabel", font=("Segoe UI", 22, "bold"), foreground="#145a73")
        style.configure("Error.TLabel", foreground="#a42f2f")
        style.configure("TButton", font=("Segoe UI", 10), padding=(10, 5))
        style.configure("TLabelframe", background="#f2f5f8")
        style.configure("TLabelframe.Label", background="#f2f5f8", font=("Segoe UI", 10, "bold"))
        if self.race_viewer is None:
            page = ttk.Frame(root, padding=14)
            page.pack(fill="both", expand=True)
        else:
            container = ttk.Frame(root)
            container.pack(fill="both", expand=True)
            self._home_canvas = tk.Canvas(container, background="#f2f5f8", highlightthickness=0)
            self._home_canvas.pack(side="left", fill="both", expand=True)
            self._home_scrollbar = ttk.Scrollbar(container, orient="vertical", command=self._home_canvas.yview)
            self._home_canvas.configure(yscrollcommand=self._home_scrollbar.set)
            page = ttk.Frame(self._home_canvas, padding=14)
            self._home_window = self._home_canvas.create_window(0, 0, anchor="nw", window=page)
            self._home_canvas.bind("<Configure>", self._fit_home_page)
        self._home_page = page
        page.columnconfigure(0, weight=1)
        ttk.Label(page, text="本地赛车语音教练", style="Title.TLabel").grid(row=0, column=0, sticky="w")
        from company_brand import create_brand_button
        from diagnostics import APP_VERSION

        self._brand_button = create_brand_button(page, version=APP_VERSION)
        self._brand_button.grid(row=0, column=0, sticky="e")
        ttk.Label(page, text="轻量运行 · 本地记录与参考 · 中文语音", style="Hint.TLabel").grid(
            row=1, column=0, sticky="w", pady=(2, 6))
        ttk.Label(page, textvariable=self._vars["customer"], style="Hint.TLabel", wraplength=240).grid(
            row=1, column=0, sticky="e", pady=(2, 6))

        game_bar = ttk.Frame(page)
        game_bar.grid(row=2, column=0, sticky="ew", pady=(0, 4))
        self._customer_button = self._button(game_bar, "客户中心", self._customers)
        self._customer_button.pack(side="right")
        
        self._voice_enabled_checkbox = ttk.Checkbutton(game_bar, text="开启语音", variable=self.voice_enabled,
                                                      command=self._voice_changed)
        self._voice_enabled_checkbox.pack(side="left")
        previous_controls = [ttk.Checkbutton(game_bar, text=label)
                             for label in ("游戏顶部字幕", "新手", "进阶")]
        game_bar.update_idletasks()
        original_width = sum(control.winfo_reqwidth() for control in previous_controls) + 24
        for control in previous_controls:
            control.destroy()

        single_slot = ttk.Frame(game_bar, width=original_width, height=28)
        single_slot.pack(side="left", padx=(12, 0))
        single_slot.pack_propagate(False)

        self._single_options_checkbox = ttk.Checkbutton(
            single_slot, text="单人模式", variable=self._single_options_open,
            command=self._toggle_single_options)
        self._single_options_checkbox.pack(side="left")

        self._single_options = ttk.Frame(page)
        self._single_options.grid(row=3, column=0, sticky="w", pady=(0, 4))
        self._single_options.grid_remove()

        self._subtitle_checkbox = ttk.Checkbutton(
            self._single_options, text="游戏顶部字幕",
            variable=self.subtitle_enabled, command=self._subtitle_changed)
        self._subtitle_checkbox.grid(row=0, column=0, sticky="w", padx=(12, 0))

        self._beginner_brake_checkbox = ttk.Checkbutton(
            self._single_options, text="初级提醒",
            variable=self.beginner_brake_cues,
            command=lambda: self._toggle_single_mode("beginner"))
        self._beginner_brake_checkbox.grid(row=0, column=1, sticky="w", padx=(12, 0))

        self._brake_cues_checkbox = ttk.Checkbutton(
            self._single_options, text="进阶提醒",
            variable=self.brake_cues_enabled,
            command=lambda: self._toggle_single_mode("advanced"))
        self._brake_cues_checkbox.grid(row=0, column=2, sticky="w", padx=(12, 0))

        style.configure("SmallPhrase.TButton", font=("Segoe UI", 9), padding=0,
                        borderwidth=1, relief="raised")
        beginner_slot = ttk.Frame(self._single_options)
        beginner_slot.grid(row=1, column=1, sticky="w", padx=(12, 0))
        self._beginner_phrase_button = ttk.Button(
            beginner_slot, text="语音提示词修改", style="SmallPhrase.TButton",
            command=self._edit_beginner_phrases)
        self._beginner_phrase_button.pack()
        advanced_slot = ttk.Frame(self._single_options)
        advanced_slot.grid(row=1, column=2, sticky="w", padx=(12, 0))
        self._advanced_review_button = ttk.Button(
            advanced_slot, text="进阶复盘", style="SmallPhrase.TButton",
            command=self._open_advanced_review)
        self._advanced_review_button.pack()

        
        if self.race_viewer is not None:
            race_group = ttk.Frame(game_bar)
            race_group.pack(side="left", padx=(12, 0))

            self._race_enabled = tk.BooleanVar(master=root, value=False)
            self._race_button = ttk.Checkbutton(
                race_group, text="AI多车竞赛", variable=self._race_enabled,
                command=self._toggle_race_viewer)
            self._race_button.pack(anchor="w")

            original_button = ttk.Button(race_group, text="语音提示词修改")
            race_group.update_idletasks()
            small_height = max(1, original_button.winfo_reqheight() * 3 // 4)
            original_button.destroy()

            button_slot = ttk.Frame(race_group, height=small_height)
            button_slot.pack(anchor="w", fill="x")
            button_slot.pack_propagate(False)

            self._phrase_button = self._button(
                button_slot, "语音提示词修改", self._edit_race_phrases
            )
            self._phrase_button.configure(style="SmallPhrase.TButton")
            self._phrase_button.pack(fill="both", expand=True)
        ttk.Label(game_bar, textvariable=self._vars["voice_apply_status"], style="Hint.TLabel",
                  wraplength=270).pack(side="left", padx=12)

        state = ttk.LabelFrame(page, text="连接与车辆", padding=6)
        state.grid(row=4, column=0, sticky="ew")
        state.columnconfigure(1, weight=1)
        state.columnconfigure(3, weight=1)
        for row, (a, b) in enumerate((("game", "status"), ("track", "car"))):
            for column, key in ((0, a), (2, b)):
                title = {"game": "当前游戏", "status": "连接状态", "track": "赛道 / 布局", "car": "车型"}[key]
                ttk.Label(state, text=title + "：", style="Hint.TLabel").grid(row=row, column=column, sticky="w", padx=(0, 8), pady=2)
                ttk.Label(state, textvariable=self._vars[key], wraplength=290).grid(row=row, column=column + 1, sticky="w")

        self._single_home_widgets = []
        self._home_showing_race = False

        def single_grid(widget, **options):
            self._single_home_widgets.append(widget)
            widget.grid(**options)

        single_grid(ttk.Button(state, text="修改显示名称", command=self._rename_current_identity),
                    row=3, column=3, sticky="e")
        single_grid(ttk.Label(state, text="路面："), row=2, column=0, sticky="w", pady=3)
        surface_controls = ttk.Frame(state)
        single_grid(surface_controls, row=2, column=1, columnspan=3, sticky="ew", pady=3)
        self._surface_box = ttk.Combobox(surface_controls, textvariable=self.surface_mode, state="readonly",
                                         width=9, values=tuple(SURFACE_MODES.values()))
        self._surface_box.pack(side="left")
        self._surface_box.bind("<<ComboboxSelected>>", self._surface_changed)
        ttk.Label(surface_controls, textvariable=self._vars["surface"]).pack(side="left", padx=(10, 0))
        single_grid(ttk.Label(state, text=SURFACE_HINT, style="Hint.TLabel"),
                    row=3, column=1, columnspan=3, sticky="w")

        times = ttk.LabelFrame(page, text="圈速", padding=6)
        times.grid(row=5, column=0, sticky="ew", pady=6)
        self._lap_titles = {}
        for column, (key, title) in enumerate((("current", "游戏圈内计时"), ("last", "上一有效圈"), ("best", "个人最佳"))):
            times.columnconfigure(column, weight=1)
            label_options = {"textvariable": self._vars["timer_label"]} if key == "current" else {"text": title}
            heading = ttk.Label(times, **label_options, style="Hint.TLabel")
            heading.grid(row=0, column=column, sticky="w", padx=8)
            self._lap_titles[key] = heading
            ttk.Label(times, textvariable=self._vars[key], style="Number.TLabel").grid(row=1, column=column, sticky="w", padx=8, pady=(2, 4))
        ttk.Label(times, text="当前圈：").grid(row=2, column=0, sticky="w", padx=8)
        ttk.Label(times, textvariable=self._vars["lap"]).grid(row=2, column=0, sticky="e", padx=35)
        single_grid(ttk.Label(times, text="参考圈："), row=2, column=1, sticky="w", padx=8)
        single_grid(ttk.Label(times, textvariable=self._vars["reference"]), row=2, column=1, sticky="e", padx=30)
        single_grid(ttk.Label(times, textvariable=self._vars["source"], style="Hint.TLabel", wraplength=270),
                    row=2, column=2, sticky="w", padx=8)
        single_grid(ttk.Label(times, text="教练有效圈：", style="Hint.TLabel"),
                    row=3, column=0, sticky="w", padx=8, pady=(4, 0))
        single_grid(ttk.Label(times, textvariable=self._vars["recording"]),
                    row=3, column=1, columnspan=2, sticky="w", pady=(4, 0))
        single_grid(ttk.Label(times, text="本次存储：", style="Hint.TLabel"),
                    row=4, column=0, sticky="w", padx=8, pady=(3, 0))
        single_grid(ttk.Label(times, textvariable=self._vars["save"], style="Hint.TLabel", wraplength=650),
                    row=4, column=1, columnspan=2, sticky="w", pady=(3, 0))

        actions = ttk.Frame(page)
        actions.grid(row=8, column=0, sticky="ew")
        self._diagnostics_button = self._button(actions, "日志与设备", self._diagnostics)
        self._diagnostics_button.pack(side="left")
        customer_hint = ("客户、声音和历史记录请在客户中心操作。")
        ttk.Label(actions, text=customer_hint, style="Hint.TLabel").pack(
            side="left", padx=12)
        message_area = ttk.LabelFrame(page, text="教练与运行信息", padding=6)
        message_area.grid(row=9, column=0, sticky="nsew", pady=(6, 0))
        page.rowconfigure(9, weight=1)
        message_area.columnconfigure(0, weight=1)
        message_area.rowconfigure(0, weight=1)
        self._message_text = tk.Text(message_area, wrap="word", height=3, relief="flat",
                                     background="#f2f5f8", font=("Segoe UI", 10), padx=2, pady=2)
        scroll = ttk.Scrollbar(message_area, orient="vertical", command=self._message_text.yview)
        self._message_text.configure(yscrollcommand=scroll.set, state="disabled")
        self._message_text.tag_configure("error", foreground="#a42f2f")
        self._message_text.grid(row=0, column=0, sticky="nsew")
        scroll.grid(row=0, column=1, sticky="ns")
        if self.race_viewer is not None:
            root.bind_class("RaceHomeWheel", "<MouseWheel>", self._scroll_home_wheel)
            self._bind_home_wheel(self._home_canvas)
        self._build_customer_center()

    def _bind_home_wheel(self, widget) -> None:
        # Comboboxes and scrollbars keep their own wheel actions.
        if isinstance(widget, (ttk.Combobox, ttk.Scrollbar)):
            return
        tags = widget.bindtags()
        widget.bindtags((tags[0], "RaceHomeWheel", *tags[1:]))
        for child in widget.winfo_children():
            self._bind_home_wheel(child)

    def _scroll_home_wheel(self, event) -> str | None:
        # Leave Shift-wheel and Ctrl-wheel to the widget's native bindings.
        if not event.delta or event.state & 0x0005 or not self._home_scrollbar.winfo_manager():
            return None
        if isinstance(event.widget, tk.Text):
            first, last = event.widget.yview()
            if (event.delta > 0 and first > 0) or (event.delta < 0 and last < 1):
                return None  # Let Tk scroll the text until it reaches the edge.
        canvas = self._home_canvas
        # Match the Windows Tk Text wheel speed (40 pixels per 120-unit notch).
        pixels = max(1, round(abs(event.delta) / 3))
        offset = -pixels if event.delta > 0 else pixels
        canvas.yview_moveto(canvas.yview()[0] + offset / self._home_page.winfo_height())
        return "break"

    def _fit_home_page(self, _=None) -> None:
        canvas = self._home_canvas
        width, height = canvas.winfo_width(), canvas.winfo_height()
        panel_open = self._race_page is not None
        content_height = max(height, self._home_page.winfo_reqheight()) if panel_open else height
        canvas.itemconfigure(self._home_window, width=width, height=content_height)
        canvas.configure(scrollregion=(0, 0, width, content_height))
        if panel_open and content_height > height:
            if not self._home_scrollbar.winfo_manager():
                self._home_scrollbar.pack(side="right", fill="y", before=canvas)
        else:
            self._home_scrollbar.pack_forget()
            canvas.yview_moveto(0)

    def _build_customer_center(self) -> None:
        """Keep one hidden center so existing voice widgets always remain valid."""
        window = tk.Toplevel(self.root)
        window.withdraw()
        window.title("客户中心 · 本机客户与驾驶记录")
        window.geometry("1020x720")
        window.minsize(840, 620)
        outer = ttk.Frame(window, padding=12)
        outer.pack(fill="both", expand=True)
        identity = tk.StringVar(window, value="正在读取当前客户…")
        ttk.Label(outer, textvariable=identity, wraplength=780).pack(fill="x", pady=(0, 8))
        notebook = ttk.Notebook(outer)
        notebook.pack(fill="both", expand=True)
        pages, containers = {}, {}
        race_tabs = ("AI 比赛归档",) if self.race_viewer is not None else ()
        for name in ("客户档案", "声音设置") + ("成绩与复盘",):
            page = ttk.Frame(notebook, padding=8)
            notebook.add(page, text=name)
            pages[name] = page
        self._center = {"window": window, "notebook": notebook, "pages": pages,
                        "containers": containers, "loaded": {}, "visible": False,
                        "context": None, "identity": identity}
        modes = ttk.Notebook(pages["成绩与复盘"])
        modes.pack(fill="both", expand=True)
        single = ttk.Frame(modes)
        modes.add(single, text="单车练习")

        self._center["review_modes"] = modes
        if race_tabs:
            race = ttk.Frame(modes)
            modes.add(race, text="AI 多车竞赛")
            pages["AI 比赛归档"] = race
        def on_review_mode_changed(_event):
            
            self._load_center_page()

        modes.bind("<<NotebookTabChanged>>", on_review_mode_changed)
        for name in ("客户档案",) + ("成绩与复盘",) + race_tabs:
            page = single if name == "成绩与复盘" else pages[name]
            toolbar = ttk.Frame(page)
            toolbar.pack(fill="x", pady=(0, 6))
            self._button(toolbar, "刷新" + name, lambda key=name: self._load_center_page(key, force=True)).pack(side="left")
            explanation = {"客户档案": "新建独立客户、改名或选择使用；删除包括该客户关联记录。",
                           "成绩与复盘": "已保存完整圈直接显示在「历史圈速」表格中。",
                           "AI 比赛归档": "选一场比赛后可勾选同场对手。选择「全部比赛」可跨场对比自己的完整圈。"}[name]
            ttk.Label(toolbar, text=explanation, style="Hint.TLabel", wraplength=600).pack(side="left", padx=10)
            if name == "成绩与复盘":
                actions = ttk.Frame(page)
                actions.pack(fill="x", pady=(0, 6))
                self._fragment_button = self._button(actions, "保存当前片段", self._save_fragment)
                self._fragment_button.pack(side="left")
                ttk.Label(actions, text="采集中保存未完成练习片段；不参与个人最佳或实时参考。",
                          style="Hint.TLabel", wraplength=650).pack(side="left", padx=10)
            container = ttk.Frame(page)
            container.pack(fill="both", expand=True)
            containers[name] = container
            ttk.Label(container, text="打开此分页后读取当前客户的数据。", style="Hint.TLabel").pack(anchor="w", pady=14)
        voice = pages["声音设置"]
        ttk.Label(voice, text="试听只预览；点击应用才用于教练。运行期间声音、风格、增强、试听和应用锁定。",
                  style="Hint.TLabel", wraplength=760).pack(fill="x", pady=(0, 12))
        voice_controls = ttk.Frame(voice)
        voice_controls.pack(fill="x")
        ttk.Label(voice_controls, text="表达风格：").pack(side="left", padx=(18, 4))
        self._voice_style_box = ttk.Combobox(voice_controls, textvariable=self.voice_style, state="readonly", width=14,
                                            values=("亲切鼓励", "简洁工程师"))
        self._voice_style_box.pack(side="left")
        self._voice_style_box.bind("<<ComboboxSelected>>", lambda _: self._style_changed())
        self._voice_button = self._button(voice_controls, "测试女声", self._test_voice)
        self._voice_button.pack(side="left", padx=8)
        self._voice_pause_button = ttk.Button(
            voice_controls, text="暂停试听", command=self._toggle_voice_preview, state="disabled")
        self._voice_pause_button.pack(side="left", padx=(0, 8))
        self._voice_end_button = ttk.Button(
            voice_controls, text="结束试听",
            command=self._cancel_voice_preview, state="disabled")
        self._voice_end_button.pack(side="left", padx=(0, 8))
        self._voice_apply_button = self._button(voice_controls, "应用到游戏教练", self._apply_voice)
        self._voice_apply_button.pack(side="left", padx=(0, 8))
        self._voice_mode_hint = ttk.Label(voice_controls, text="测试 / 应用前先停止教练", style="Hint.TLabel")
        self._voice_mode_hint.pack(side="left", padx=4)
        voice_picker = ttk.Frame(voice)
        voice_picker.pack(fill="x", pady=(3, 0))
        ttk.Label(voice_picker, text="声音：").pack(side="left")
        self._voice_choice_box = ttk.Combobox(voice_picker, textvariable=self.voice_choice, state="readonly", width=44,
                                               values=(AUTO_VOICE_LABEL,))
        self._voice_choice_box.pack(side="left")
        self._voice_choice_box.bind("<<ComboboxSelected>>", lambda _: self._voice_selection_changed())
        ttk.Label(voice_picker, text="增强：").pack(side="left", padx=(12, 4))
        self._voice_gain_box = ttk.Combobox(voice_picker, textvariable=self.voice_gain, state="readonly", width=7,
                                           values=[f"{gain} dB" for gain in VOICE_GAIN_DB_CHOICES])
        self._voice_gain_box.pack(side="left")
        self._voice_gain_box.bind("<<ComboboxSelected>>", lambda _: self._gain_changed())
        
        ttk.Label(voice, textvariable=self._vars["voice_hint"], style="Hint.TLabel", wraplength=760).pack(
            fill="x", pady=(5, 0))
        ttk.Label(voice, textvariable=self._vars["voice_apply_status"], style="Hint.TLabel", wraplength=780).pack(
            fill="x", pady=(3, 0))
        ttk.Label(voice, text="选择本机已安装且有权使用的 Windows 声音。表达风格影响措辞与播报参数。\n"
                  "增强：18／21／24 dB。试听不覆盖已应用设置，偏好随当前客户保存。",
                  style="Hint.TLabel", wraplength=760).pack(fill="x", pady=12)
        ttk.Label(outer, textvariable=self._vars["task"], style="Hint.TLabel", wraplength=780).pack(fill="x", pady=(8, 0))
        notebook.bind("<<NotebookTabChanged>>", lambda _event: self._load_center_page())
        window.protocol("WM_DELETE_WINDOW", self._close_customer_center)

    def _open_customer_center(self) -> None:
        if self._closing:
            return
        center = self._center
        center["visible"] = True
        center["window"].deiconify()
        center["window"].lift()
        self._sync_customer_center(self.controller.snapshot())
        selected = str(center["notebook"].tab(center["notebook"].select(), "text"))
        self._load_center_page(force=selected != "客户档案")

    def _close_customer_center(self) -> None:
        self._cancel_voice_preview()
        center = getattr(self, "_center", None)
        if center:
            center["visible"] = False
            center["window"].withdraw()

    def _sync_customer_center(self, state: dict[str, Any]) -> None:
        center = getattr(self, "_center", None)
        if not center or not center["window"].winfo_exists():
            return
        key = (state.get("customer_id"), state.get("game_id", "ac"))
        center["identity"].set("当前客户：" + str(state.get("customer_nickname") or "原有用户")
                              + " · 客户编号：" + str(state.get("customer_id") or "—")
                              + "\n当前游戏：" + GAME_LABELS.get(key[1], str(key[1])))
        if center["context"] != key:
            center["context"] = key
            center["loaded"].clear()
            self._customer_panel = None
            for container in center["containers"].values():
                for child in container.winfo_children():
                    child.destroy()
                ttk.Label(container, text="当前身份已更新，打开分页读取记录。", style="Hint.TLabel").pack(anchor="w", pady=14)
        if center["visible"] and not self.tasks.busy:
            self._load_center_page()

    def _load_center_page(self, name: str | None = None, *, force: bool = False) -> None:
        center = getattr(self, "_center", None)
        if not center or not center["visible"] or self._closing or self.tasks.busy:
            return
        if name is None:
            name = str(center["notebook"].tab(center["notebook"].select(), "text"))
            modes = center.get("review_modes")
            if name == "成绩与复盘" and modes is not None:
                selected_tab = modes.select()
                
                race_tab = center["pages"].get("AI 比赛归档")
                if race_tab is not None and selected_tab == str(race_tab):
                    name = "AI 比赛归档"
        if name == "声音设置" or name not in center["containers"]:
            return
        state = self.controller.snapshot()
        expected = {key: state.get(key) for key in ("customer_id", "game_id")}
        context = (expected["customer_id"], expected["game_id"])
        if not force and center["loaded"].get(name) == context:
            return
        # Mark the attempted context too: a failed read waits for explicit refresh,
        # rather than becoming a half-second filesystem/error polling loop.
        center["loaded"][name] = context

        def load():
            ensure_record_context(expected, self.controller.snapshot())
            if name == "客户档案":
                warning = ""
                cleanup = getattr(self.controller, "cleanup_deleted_customers", None)
                if callable(cleanup) and not self.controller.snapshot().get("running"):
                    try:
                        result = cleanup()
                        if isinstance(result, dict) and result.get("cleanup_complete") is False:
                            warning = str(result.get("error") or "部分文件仍被占用。")
                            pending = result.get("pending_directories") or []
                            if pending:
                                warning += "\n待清理位置：" + "、".join(str(path) for path in pending)
                    except Exception as exc:
                        warning = str(exc)
                value = {"current": self.controller.current_customer(), "customers": self.controller.list_customers(),
                         "cleanup_warning": warning}
            elif name == "AI 比赛归档":
                from race_review import RaceReview
                project = self.race_viewer.folder.parent
                source = RaceReview(project, expected["customer_id"], state.get("customer_nickname"))
                rows = self.race_viewer.archive.list_races(project, expected["customer_id"])
                value = source, rows, source.get_history(expected_customer_id=expected["customer_id"], expected_game_id="ac")
            else:
                value = self.controller.get_history(expected_customer_id=expected["customer_id"],
                                                    expected_game_id=expected["game_id"])
            ensure_record_context(expected, self.controller.snapshot())
            return value

        def mounted(value):
            current = self.controller.snapshot()
            if (self._destroyed or not center["window"].winfo_exists()
                    or (current.get("customer_id"), current.get("game_id")) != context):
                return
            container = center["containers"][name]
            for child in container.winfo_children():
                child.destroy()
            if name == "客户档案":
                self._customers_window(value, parent=container)
            elif name == "AI 比赛归档":
                source, rows, history = value
                selected_race = tk.StringVar(container) if rows else None
                race_controls = self._race_archive_table(container, expected, rows, selected_race, history["laps"])
                self._review_window(history, parent=container, race_source=source, selected_race=selected_race,
                                    race_controls=race_controls)
            else:
                self._review_window(value, parent=container)
            self._update_buttons()

        self._task("读取" + name, load, mounted)

    def _race_archive_table(self, parent, expected, rows, selected_race, laps):
        if not rows:
            ttk.Label(parent, text="当前客户还没有 AC 离线 AI 比赛记录。").pack(anchor="w", pady=12)
            return
        table = ttk.Treeview(parent, columns=("race", "time", "track", "laps", "result", "session"),
                             show="headings", selectmode="browse", height=3)
        for key, label, width in zip(table["columns"], ("比赛名称", "首次记录时间", "赛道", "已跑圈", "结果", "电台编号"),
                                     (165, 152, 100, 55, 105, 139)):
            table.heading(key, text=label)
            table.column(key, width=width, minwidth=45)
        for index, row in enumerate(rows):
            track = self._display_name("ac", "track", row["track_id"]) if row["track_id"] else "未知赛道"
            title = f"{track} · 第 {row['number']} 场"
            table.insert("", "end", iid=str(index), values=(title, *self.race_viewer.archive.race_columns(row)))
        table.pack(fill="x")
        bar = ttk.Frame(parent)
        bar.pack(fill="x", pady=3)
        official = ttk.Combobox(bar, state="readonly", width=28)
        saved_laps = {}
        for lap in laps:
            saved_laps.setdefault(lap["session_id"], {})[lap["lap_number"]] = lap

        def select(_event=None):
            selection = table.selection()
            row = rows[int(selection[0])] if selection else None
            race_id = f"{row['session_id']}/{row['number']}" if row else ""
            if selected_race.get() != race_id:
                selected_race.set(race_id)
            times = {lap["lap"]: (lap["ms"] / 1000, bool(lap.get("full")))
                     for lap in (row or {}).get("lap_times", [])}
            for number, lap in saved_laps.get(race_id, {}).items():
                times[number] = (lap["lap_time"], lap.get("has_curve", isinstance(lap["id"], int)))
            entries = [
                f"第 {number} 圈  {format_lap_time(seconds)}  " + ("完整曲线" if full else "仅圈时")
                for number, (seconds, full) in sorted(times.items())
            ]
            official.configure(values=entries, state="readonly" if entries else "disabled")
            official.set(entries[0] if entries else ("本场暂无自己的圈速" if row else "请先选择一场比赛"))
            export_button.configure(state="normal" if row else "disabled")

        table.bind("<<TreeviewSelect>>", select)

        def export():
            selected = table.selection()
            if not selected:
                return
            ensure_record_context(expected, self.controller.snapshot())
            session_id = rows[int(selected[0])]["session_id"]
            include_lua = messagebox.askyesnocancel("导出所选电台记录", "同时导出 CSP Lua 原始数据？",
                                                    parent=parent.winfo_toplevel(), default="no")
            if include_lua is None:
                return
            def work():
                ensure_record_context(expected, self.controller.snapshot())
                return self.race_viewer.export_records(expected["customer_id"], session_id, include_lua)
            self._task("导出所选电台记录", work, lambda result: self._vars["task"].set(result))

        ttk.Button(bar, text="全部比赛", command=lambda: table.selection_remove(*table.selection())).pack(side="left")
        export_button = ttk.Button(bar, text="导出所选电台记录", command=export)
        export_button.pack(side="left", padx=6)
        ttk.Label(bar, text="自己的圈速").pack(side="left", padx=(4, 5))
        official.pack(side="left")
        select()
        return bar

    def _render_messages(self) -> None:
        parts = tuple(self._vars[key].get() for key in ("message", "task", "error"))
        warning = self._vars.get("voice_pack_warning")
        parts += (warning.get() if warning is not None else "",)
        if getattr(self, "_rendered_messages", None) == parts:
            return
        self._rendered_messages = parts
        self._message_text.configure(state="normal")
        self._message_text.delete("1.0", "end")
        for index, content in enumerate(parts):
            if content:
                self._message_text.insert("end", ("\n\n" if index else "") + content, "error" if index == 2 else ())
        self._message_text.configure(state="disabled")
        self._message_text.see("end")

    def _button(self, parent: Any, title: str, command: Callable[[], None]) -> ttk.Button:
        button = ttk.Button(parent, text=title, command=command)
        self._buttons.append(button)
        return button

    def _task(self, name: str, action: Callable[[], Any], callback: Callable[[Any], None] | None = None) -> None:
        if self._closing:
            return
        if not self.tasks.submit(name, action, callback):
            self._vars["task"].set("请等待当前操作完成。")
            return
        self._vars["task"].set(name + "…")
        self._vars["error"].set("")
        self._update_buttons()

    def _toggle_single_options(self) -> None:
        if self._single_options_open.get():
            self.subtitle_enabled.set(True)
            self._subtitle_changed()
        elif self.controller.snapshot().get("running"):
            self._stop()
        self._update_buttons()
    
    @staticmethod
    def _running_single_mode(state: dict[str, Any]) -> str | None:
        if state.get("running"):
            if state.get("beginner_brake_cues"):
                return "beginner"
            if state.get("brake_cues_enabled"):
                return "advanced"
        return None

    def _toggle_single_mode(self, mode: str) -> None:
        beginner = mode == "beginner"
        selection = self.beginner_brake_cues if beginner else self.brake_cues_enabled
        state = self.controller.snapshot()
        if self._closing or self._race_active() or self._stop_requested:
            self._update_buttons()
            return
        if state.get("running"):
            if not selection.get() and self._running_single_mode(state) == mode and state.get("phase") != "stopping":
                self._stop()
            else:
                self._update_buttons()
            return
        if self.tasks.busy:
            self._vars["task"].set("请等待当前操作完成。")
            self._update_buttons()
            return
        if not selection.get():
            return

        def start() -> str:
            install = self.race_viewer.prepare_probe() if self.race_viewer is not None else {}
            if beginner:
                self.controller.set_beginner_brake_cues(True)
            else:
                self.controller.set_brake_cues_enabled(True)
            self.controller.start()
            return install.get("message", "") if install.get("changed") or install.get("ok") is False else ""

        self._sync_voice_draft(state)
        pending = self._voice_draft_pending()
        notice = "使用已应用的声音、表达风格和增强；未应用的选择仍保留。"
        def started(install_message: str) -> None:
            if pending or install_message:
                parts = [operation_result_message("开始连接")]
                if pending:
                    parts.append(notice)
                if install_message:
                    parts.append("自动路面：" + install_message)
                self._vars["task"].set(" ".join(parts))

        self._starting_single_mode = mode
        self._task("开始连接", start, started)
        if pending:
            self._vars["task"].set("开始连接…" + notice)

    def _open_advanced_review(self) -> None:
        if self._closing or self._race_active():
            return
        from advanced_review.saved_laps import SavedLapReview
        from advanced_review.window import ReviewWindow

        existing = getattr(self, "_advanced_review", None)
        if existing is not None and existing.root.winfo_exists():
            if existing.app.valid_context():
                existing.root.lift()
                return
            existing.close()
        window = None
        try:
            reader = SavedLapReview(self.controller)
            window = tk.Toplevel(self.root)
            self._advanced_review = ReviewWindow(
                window, reader, available=lambda: not self._closing and not self._race_active())
        except (ValueError, OSError, tk.TclError) as exc:
            if window is not None:
                window.destroy()
            self._show_error(exc)

    def _edit_beginner_phrases(self) -> None:
        def coach_active() -> bool:
            return bool(self._closing or self.tasks.busy or self._race_active()
                        or self.controller.snapshot().get("running"))

        if coach_active():
            return
        from beginner_phrases import open_editor

        open_editor(self.root, coach_active)

    def _edit_race_phrases(self) -> None:
        if self._race_active() or self.tasks.busy:
            messagebox.showinfo(
                "AI 多车提示词",
                "请先退出 AI 多车竞赛，再修改提示词。",
                parent=self.root
            )
            return

        try:
            editor = self.race_viewer._load_module("race_phrase_editor")
            editor.open_editor(self.root, self._race_active)
        except Exception as exc:
            self._show_error(exc)

    def _toggle_race_viewer(self) -> None:
        if self.tasks.busy or self._closing or self.controller.snapshot().get("running"):
            self._update_buttons()
            return
        if self._race_enabled.get():
            self._task("AI多车竞赛", lambda: start_race_with_applied_voice(self.controller, self.race_viewer),
                       self._show_race_page)
        elif self._race_page is not None:
            self._return_from_race()

    def _show_race_page(self, _) -> None:
        try:
            self._race_page = self.race_viewer.page.TkRacePage(
                tk, ttk, self._home_page, self.race_viewer, self._return_from_race, embedded=True)
        except Exception:
            self._task("退出AI多车竞赛", self.race_viewer.close)
            raise
        self._race_page.frame.grid(row=7, column=0, sticky="ew", pady=(2, 6))
        self._bind_home_wheel(self._race_page.frame)

    def _return_from_race(self) -> None:
        self._task("退出AI多车竞赛", self.race_viewer.close, self._show_home_page)
        self._race_page.refresh(self.tasks.busy)

    def _show_home_page(self, _) -> None:
        self._race_page.close()
        self._race_page = None
        self._race_button.focus_set()

    def _test_voice(self) -> None:
        if not self._voice_edit_allowed("测试女声"):
            return
        style, identifier, gain_db = self._voice_draft
        if sys.platform != "win32":
            self._task("测试女声", lambda: self.controller.test_voice(
                style=style, voice_id=identifier, gain_db=gain_db), check_voice_result)
            return
        from voice_preview import VoicePreview
        preview = self._voice_preview = VoicePreview()
        self._task("测试女声", lambda: self.controller.test_voice(
            style=style, voice_id=identifier, gain_db=gain_db, preview_control=preview), check_voice_result)

    def _toggle_voice_preview(self) -> None:
        if self._voice_preview is not None and not self._voice_preview.cancelled:
            self._voice_preview.toggle_pause()
            self._update_voice_preview_button()

    def _cancel_voice_preview(self) -> None:
        if self._voice_preview is not None:
            self._voice_preview.cancel()
            self._update_voice_preview_button()

    def _update_voice_preview_button(self) -> None:
        preview = self._voice_preview
        active = preview is not None and not preview.cancelled
        state = "normal" if active and not self._closing else "disabled"
        self._voice_pause_button.configure(
            state=state,
            text="继续试听" if active and preview.paused else "暂停试听")
        self._voice_end_button.configure(state=state)

    def _apply_voice(self) -> None:
        if not self._voice_edit_allowed("应用声音、表达风格和增强"):
            return
        style, identifier, gain_db = self._voice_draft
        self._task("应用到游戏教练", lambda: self.controller.apply_voice(style, identifier, gain_db=gain_db), self._voice_applied)

    def _voice_applied(self, _: Any) -> None:
        self._sync_voice_draft(self.controller.snapshot())
        self._vars["task"].set("声音、表达风格和增强已应用到游戏教练。")

    def _voice_edit_allowed(self, operation: str) -> bool:
        if self._race_active():
            self._vars["task"].set(RACE_VOICE_LOCK_HINT)
            return False
        state = self.controller.snapshot()
        customer_changed = self._voice_active is not None and state.get("customer_id") != self._voice_customer_id
        self._sync_voice_draft(state)
        if customer_changed:
            self._vars["task"].set("客户已切换，已恢复该客户应用的声音、表达风格和增强。")
            return False
        if state.get("running"):
            self._vars["task"].set("请先停止教练，再" + operation + "。")
            return False
        if self.tasks.busy or self._voice_tasks.busy or self._closing:
            self._vars["task"].set("请等待当前操作完成。")
            return False
        return True

    def _voice_draft_pending(self) -> bool:
        return getattr(self, "_voice_active", None) is not None and self._voice_draft != self._voice_active

    def _sync_voice_draft(self, state: dict[str, Any]) -> None:
        active = ("engineer" if state.get("voice_style") == "engineer" else "friendly", state.get("voice_id"),
                  state.get("voice_gain_db", DEFAULT_VOICE_GAIN_DB))
        customer_id = state.get("customer_id")
        if self._voice_active is None or customer_id != self._voice_customer_id or self._voice_draft == self._voice_active:
            self._voice_draft = active
        self._voice_active, self._voice_customer_id = active, customer_id
        self._render_voice_draft()

    def _render_voice_draft(self) -> None:
        style, identifier, gain_db = self._voice_draft
        self._voice_choices = list(self._voice_available_choices)
        if identifier is not None and not any(voice_id == identifier for _, voice_id in self._voice_choices):
            detail = "本机未找到" if self._voice_list_loaded else "正在读取"
            self._voice_choices.append(("已保存声线（" + detail + "）", identifier))
        self._voice_choice_box.configure(values=[label for label, _ in self._voice_choices])
        self.voice_style.set("亲切鼓励" if style == "friendly" else "简洁工程师")
        self.voice_choice.set(next(label for label, voice_id in self._voice_choices if voice_id == identifier))
        self.voice_gain.set(f"{gain_db} dB")
        if not self._voice_list_loaded:
            hint = "正在读取本机声线；已保留当前选择。"
        else:
            hint = voice_selection_hint(self._voice_available_choices, identifier)
        self._vars["voice_hint"].set(hint)
        active_style, active_id, active_gain = self._voice_active or self._voice_draft
        active_label = next((label for label, voice_id in self._voice_available_choices if voice_id == active_id),
                            "已保存声线（本机未找到）" if self._voice_list_loaded else "已保存声线（正在读取）")
        active_text = active_label + " · " + ("亲切鼓励" if active_style == "friendly" else "简洁工程师") + f" · 增强 {active_gain} dB"
        self._vars["voice_apply_status"].set(("待应用；当前教练：" + active_text + "（试听不会应用）")
                                              if self._voice_draft_pending() else "已应用：" + active_text)

    def _stop(self) -> None:
        try:
            if not self.controller.snapshot().get("running"):
                self._vars["task"].set("教练已停止。")
                return
            self.controller.stop()
            self._stop_requested = True
            self._vars["task"].set("正在停止采集并排空已经完成的圈。")
            self._update_buttons()
        except Exception as exc:
            self._show_error(exc)

    def _voice_changed(self) -> None:
        try:
            self.controller.set_voice_enabled(bool(self.voice_enabled.get()))
        except Exception as exc:
            self._show_error(exc)

    def _subtitle_changed(self) -> None:
        try:
            self.controller.set_subtitle_enabled(bool(self.subtitle_enabled.get()))
        except Exception as exc:
            self.subtitle_enabled.set(bool(self.controller.snapshot().get("subtitle_enabled")))
            self._show_error(exc)

    def _style_changed(self) -> None:
        selected = "friendly" if self.voice_style.get() == "亲切鼓励" else "engineer"
        if self._voice_edit_allowed("修改表达风格"):
            self._voice_draft = (selected, self._voice_draft[1], self._voice_draft[2])
        self._render_voice_draft()
        self._update_buttons()

    def _voices_loaded(self, records: list[dict[str, Any]]) -> None:
        self._voice_available_choices = voice_choices(records)
        self._voice_list_loaded = True
        self._render_voice_draft()

    def _voice_selection_changed(self) -> None:
        identifier = next((identifier for label, identifier in self._voice_choices if label == self.voice_choice.get()), None)
        if self._voice_edit_allowed("修改声音"):
            self._voice_draft = (self._voice_draft[0], identifier, self._voice_draft[2])
        self._render_voice_draft()
        self._update_buttons()

    def _gain_changed(self) -> None:
        selected = next((gain for gain in VOICE_GAIN_DB_CHOICES if self.voice_gain.get() == f"{gain} dB"), None)
        if selected is not None and self._voice_edit_allowed("修改增强"):
            self._voice_draft = (self._voice_draft[0], self._voice_draft[1], selected)
        self._render_voice_draft()
        self._update_buttons()

    def _surface_changed(self, _event=None) -> None:
        try:
            mode = next(key for key, label in SURFACE_MODES.items() if label == self.surface_mode.get())
            self.controller.set_surface_mode(mode)
            self._vars["surface"].set(surface_status_text(self.controller.snapshot()))
        except Exception as exc:
            self._show_error(exc)

    def _report_callback_exception(self, kind: type[BaseException], value: BaseException, trace: Any) -> None:
        LOGGER.error("Unhandled Tk callback", exc_info=(kind, value, trace))
        self._show_error(value)

    def _show_error(self, message: Exception | str, *, parent: Any = None) -> None:
        if isinstance(message, BaseException):
            LOGGER.error("Desktop UI operation failed", exc_info=(type(message), message, message.__traceback__))
        else:
            LOGGER.error("Desktop UI operation failed: %s", message)
        message = str(message)
        self._vars["error"].set(message)
        if not self._closing:
            messagebox.showerror("操作未完成", message, parent=parent or self.root)

    def _refresh(self) -> None:
        if self._destroyed:
            return
        voice_result = self._voice_tasks.poll()
        if voice_result is not None and not self._closing:
            if voice_result.error is not None:
                self._vars["error"].set("读取声线失败，仍可选择自动中文：" + str(voice_result.error))
                self._voice_list_loaded = True
                self._render_voice_draft()
            elif voice_result.callback is not None:
                voice_result.callback(voice_result.value)
        result = self.tasks.poll()
        if result is not None:
            if result.name == "开始连接":
                self._starting_single_mode = None
            self._vars["task"].set(operation_result_message(result.name, result.error))
            if result.name == "测试女声" and self._voice_preview is not None:
                if self._voice_preview.cancelled and result.error is None:
                    self._vars["task"].set("已结束试听。")
                self._voice_preview = None
            if result.error is not None:
                if result.name == "关闭教练":
                    self._closing = False
                    self._close_started = False
                self._show_error(result.error)
            elif result.callback is not None and (not self._closing or result.name == "关闭教练"):
                try:
                    result.callback(result.value)
                except Exception as exc:
                    self._vars["task"].set(operation_result_message(result.name, exc))
                    self._show_error(exc)
        if self._destroyed:
            return
        if self._race_page is not None:
            self._race_page.refresh(self.tasks.busy or self._closing)
        try:
            state = self.controller.snapshot()
            game_id = state.get("game_id", "ac")
            previous_game = self._last_snapshot.get("game_id")
            previous_customer = self._last_snapshot.get("customer_id")
            if ((previous_game is not None and previous_game != game_id)
                    or (previous_customer is not None and previous_customer != state.get("customer_id"))):
                for window in self._data_windows:
                    if window.winfo_exists():
                        window.destroy()
                self._data_windows.clear()
            self._vars["task"].set(runtime_task_message(self._last_snapshot, state, self._vars["task"].get()))
            self._last_snapshot = state
            self._vars["customer"].set("当前客户：" + str(state.get("customer_nickname") or "原有用户"))
            if not state.get("running"):
                self._stop_requested = False
            self._vars["game"].set(state.get("game_label") or GAME_LABELS.get(game_id, game_id))

            race_page = self._race_page
            showing_race = race_page is not None
            if showing_race != self._home_showing_race:
                self._home_showing_race = showing_race
                for widget in self._single_home_widgets:
                    if showing_race:
                        widget.grid_remove()
                    else:
                        widget.grid()
                self._lap_titles["last"].configure(text="上一圈用时" if showing_race else "上一有效圈")
                self._lap_titles["best"].configure(text="本场个人最快" if showing_race else "个人最佳")

            if showing_race:
                connection = race_page.connection
                snapshot = connection.state
                source = snapshot.get("csp")
                data = {}
                if not connection.viewer.running:
                    status = "电台后台已断开"
                elif not connection.connected:
                    status = "状态读取中断" if snapshot else "正在等待电台状态"
                elif not source:
                    status = "等待游戏连接"
                elif source["age_seconds"] > 3:
                    status = "遥测已中断"
                else:
                    data = source["data"]
                    status = f"已连接 · {data.get('car_count', '？')} 辆车"

                session = data.get("session") or {}
                player = next((car for car in data.get("cars", []) if car.get("id") == 0), {})
                if data:
                    if not snapshot.get("radio", {}).get("tracking"):
                        status += " · 等待有效 AI 比赛"
                    elif player.get("race_finished") is True:
                        status += " · 已完赛"
                    elif session.get("menu") or player.get("in_pit") or player.get("in_pit_lane"):
                        status += " · 维修区"
                    elif session.get("started") is False:
                        status += " · 等待发车"
                    else:
                        status += " · 正在监测比赛"

                self._vars["status"].set("AI 多车 · " + status)
                for key, value in (("track", session.get("track_id")), ("car", player.get("car_model"))):
                    self._vars[key].set(self._display_name(game_id, key, value) if value else "—")
                laps = player.get("lap_count")
                self._vars["lap"].set(
                    str(laps if player.get("race_finished") is True else laps + 1)
                    if type(laps) is int and laps >= 0 else "—")
                self._vars["timer_label"].set("游戏圈内计时")
                for key, field in (("current", "lap_ms"), ("last", "last_lap_ms"), ("best", "best_lap_ms")):
                    value = player.get(field)
                    seconds = value / 1000 if type(value) in (int, float) and (value > 0 or key == "current") else None
                    self._vars[key].set(format_lap_time(seconds))
                self._vars["message"].set("多车电台详情和播放记录可在下方展开。")
            else:
                status = state.get("phase") or state.get("status", "idle")
                self._vars["status"].set(STATUS_LABELS.get(status, str(status)))
                for key, source in (("track", "track_name"), ("car", "car_model"), ("lap", "lap")):
                    value = state.get(source)
                    if key in ("track", "car") and value:
                        value = self._display_name(game_id, key, str(value))
                    self._vars[key].set("—" if value is None or value == "" else str(value))
                self._vars["current"].set(game_lap_time_text(state))
                self._vars["timer_label"].set(lap_timer_label(state))
                self._vars["recording"].set(recording_status_text(state))
                self._vars["save"].set(record_save_status_text(state))
                for key, source in (("last", "last_lap_time"),
                                    ("best", "personal_best"), ("reference", "reference_time")):
                    self._vars[key].set(format_lap_time(state.get(source)))
                self._vars["source"].set(state.get("reference_source") or "暂无匹配参考")
                display_state = state
                if status == "idle":
                    display_state = {**state, "last_message": "展开「单人模式」，勾选「初级提醒」或「进阶提醒」开始连接 Assetto Corsa。"}
                self._vars["message"].set(status_message(display_state))
                if state.get("error"):
                    self._vars["error"].set(str(state["error"]))

            self.voice_enabled.set(bool(state.get("voice_enabled", True)))
            single_mode = self._race_page is None
            self.subtitle_enabled.set(single_mode and bool(state.get("subtitle_enabled", False)))
            self._sync_voice_draft(state)
            self._sync_customer_center(state)
            surface_mode = SURFACE_MODES.get(state.get("surface_mode"), "")
            if self.surface_mode.get() != surface_mode:
                self.surface_mode.set(surface_mode)
            self._vars["surface"].set(surface_status_text(state))
        except Exception as exc:
            LOGGER.exception("Desktop status refresh failed")
            self._vars["error"].set("状态读取失败：" + str(exc))
        if self._closing and not self.tasks.busy and not self._close_started:
            self._close_started = True
            self.tasks.submit("关闭教练", lambda: self.controller.close(timeout=6.0), self._finish_close)
        self._update_buttons()
        self._render_messages()
        if self.race_viewer is not None:
            self.root.after_idle(self._fit_home_page)
        self._after_id = self.root.after(REFRESH_MS, self._refresh)

    def _race_active(self) -> bool:
        return self._race_page is not None or (self.race_viewer is not None and self.race_viewer.running)

    def _update_buttons(self) -> None:
        enabled = not self.tasks.busy and not self._closing
        self._buttons = [button for button in self._buttons if button.winfo_exists()]
        for button in self._buttons:
            button.configure(state="normal" if enabled else "disabled")
        race_actions = (getattr(self, "_center", None) or {}).get("race_personal_actions")
        if race_actions and race_actions[0].winfo_exists():
            race_table, *personal_buttons = race_actions
            selected = race_table.selection()
            can_edit = enabled and len(selected) == 1 and selected[0].isdecimal()
            for button in personal_buttons:
                button.configure(state="normal" if can_edit else "disabled")
        running = bool(self._last_snapshot.get("running"))
        racing = self._race_active()
        if hasattr(self, "_race_button"):
            self._race_enabled.set(self._race_page is not None)
            self._race_button.configure(state="normal" if enabled and not running else "disabled")
        if hasattr(self, "_single_options_checkbox"):
            stopping = self._stop_requested or self._last_snapshot.get("phase") == "stopping"
            if racing:
                self._single_options_open.set(False)
            self._single_options_checkbox.configure(
                state="normal" if enabled and not racing and not stopping else "disabled")
            if self._single_options_open.get():
                self._single_options.grid()
            else:
                self._single_options.grid_remove()
        if hasattr(self, "_subtitle_checkbox"):
            self._subtitle_checkbox.configure(state="disabled" if racing or self._closing else "normal")
        if hasattr(self, "_beginner_brake_checkbox"):
            active_mode = self._running_single_mode(self._last_snapshot)
            stopping = self._stop_requested or self._last_snapshot.get("phase") == "stopping"
            selected_mode = None if stopping else self._starting_single_mode or active_mode
            can_start = enabled and not running and not racing and not stopping
            can_stop = not (self._closing or racing or stopping or self._starting_single_mode)
            if hasattr(self, "_beginner_phrase_button"):
                self._beginner_phrase_button.configure(state="normal" if can_start else "disabled")
                if hasattr(self, "_advanced_review_button"):
                    self._advanced_review_button.configure(
                        state="normal" if enabled and not racing and not stopping else "disabled")
            for mode, checkbutton, selection in (
                ("beginner", self._beginner_brake_checkbox, self.beginner_brake_cues),
                ("advanced", self._brake_cues_checkbox, self.brake_cues_enabled),
            ):
                selection.set(selected_mode == mode)
                checkbutton.configure(state="normal" if can_start or (can_stop and active_mode == mode) else "disabled")
        self._surface_box.configure(state="disabled" if self._closing or self._stop_requested
                                    or self._last_snapshot.get("phase") == "stopping" else "readonly")
        fragment_button = getattr(self, "_fragment_button", None)
        if fragment_button is not None:
            fragment_button.configure(state="normal" if enabled and running and not self._stop_requested
                                      and self._last_snapshot.get("phase") not in ("starting", "stopping", "error") else "disabled")
        voice_tasks = getattr(self, "_voice_tasks", None)
        voice_ready = enabled and not running and not racing and not (voice_tasks is not None and voice_tasks.busy)
        if hasattr(self, "_voice_mode_hint"):
            self._voice_mode_hint.configure(text=RACE_VOICE_LOCK_HINT if racing else "测试 / 应用前先停止教练")
        for name in ("_voice_style_box", "_voice_choice_box", "_voice_gain_box"):
            control = getattr(self, name, None)
            if control is not None:
                control.configure(state="readonly" if voice_ready else "disabled")
        apply_button = getattr(self, "_voice_apply_button", None)
        if apply_button is not None:
            apply_button.configure(state="normal" if voice_ready and self._voice_draft_pending() else "disabled")
        self._voice_button.configure(state="normal" if voice_ready else "disabled")
        if hasattr(self, "_voice_pause_button"):
            self._update_voice_preview_button()
        voice_checkbox = getattr(self, "_voice_enabled_checkbox", None)
        if voice_checkbox is not None:
            voice_checkbox.configure(state="disabled" if self._closing else "normal")
        customer_button = getattr(self, "_customer_button", None)
        if customer_button is not None:
            customer_button.configure(state="normal" if enabled else "disabled")
        customer_panel = getattr(self, "_customer_panel", None)
        if customer_panel and customer_panel["window"].winfo_exists():
            for button in customer_panel["buttons"]:
                button.configure(state="normal" if enabled and not running else "disabled")
            if racing:
                for button in customer_panel.get("switch_buttons", ()):
                    button.configure(state="disabled")
                if customer_panel.get("mode") == "new":
                    customer_panel["save_button"].configure(state="disabled")
            for entry in customer_panel.get("entries", ()):
                entry.configure(state="normal" if enabled and not running else "disabled")
            chooser = customer_panel.get("chooser")
            if chooser is not None:
                chooser.configure(state="readonly" if enabled and not running else "disabled")
            delete_button = customer_panel.get("delete_button")
            if delete_button is not None:
                can_delete = (enabled and not running
                              and self._last_snapshot.get("phase") not in ("starting", "stopping")
                              and bool(customer_panel["selected"].get()))
                if racing and can_delete:
                    can_delete = customer_panel["selected"].get() != customer_panel.get("current_label")
                delete_button.configure(state="normal" if can_delete else "disabled")
        panel = getattr(self, "_diagnostics_panel", None)
        if panel:
            for name, method in (("save", "set_device_alias"), ("export", "export_diagnostics")):
                panel[name].configure(state="normal" if enabled and panel.get("enabled", True) and callable(getattr(self.controller, method, None)) else "disabled")

    def _customers(self) -> None:
        if getattr(self, "_center", None) is not None:
            self._open_customer_center()
            return
        panel = self._customer_panel
        if panel and panel["window"].winfo_exists():
            panel["window"].deiconify()
            panel["window"].lift()
            return
        if self.controller.snapshot().get("running"):
            self._vars["task"].set("请先停止教练，再切换或编辑客户档案。")
            return
        def load() -> dict[str, Any]:
            warning = ""
            cleanup = getattr(self.controller, "cleanup_deleted_customers", None)
            if callable(cleanup):
                try:
                    result = cleanup()
                    if isinstance(result, dict) and result.get("cleanup_complete") is False:
                        warning = str(result.get("error") or "部分文件仍被占用。")
                        pending = result.get("pending_directories") or []
                        if pending:
                            warning += "\n待清理位置：" + "、".join(str(path) for path in pending)
                except Exception as exc:
                    LOGGER.warning("此前删除的客户文件暂未清理完成", exc_info=True)
                    warning = str(exc)
            return {"current": self.controller.current_customer(), "customers": self.controller.list_customers(),
                    "cleanup_warning": warning}

        self._task("读取客户档案", load, self._customers_window)

    def _customers_window(self, initial: dict[str, Any], *, parent: Any = None) -> None:
        window = tk.Toplevel(self.root) if parent is None else parent
        if parent is None:
            window.title("客户档案 · 本地记忆")
            window.geometry("660x490")
            window.minsize(600, 470)
        frame = ttk.Frame(window, padding=16)
        frame.pack(fill="both", expand=True)
        frame.columnconfigure(1, weight=1)
        panel: dict[str, Any] = {"window": window, "buttons": [], "switch_buttons": [], "mode": "edit"}
        self._customer_panel = panel
        selected, nickname, address = tk.StringVar(), tk.StringVar(), tk.StringVar()
        status = tk.StringVar()
        field_errors = {key: tk.StringVar() for key in ("nickname", "address")}
        panel.update(nickname=nickname, address=address, selected=selected, field_errors=field_errors, status=status)
        profile_hint = ("客户档案仅保存在本机，每位客户独立保存个人圈和比赛记录。")
        ttk.Label(frame, text=profile_hint,
                  style="Hint.TLabel", wraplength=580).grid(row=0, column=0, columnspan=3, sticky="w", pady=(0, 12))
        ttk.Label(frame, text="选择档案：").grid(row=1, column=0, sticky="w")
        chooser = ttk.Combobox(frame, textvariable=selected, state="readonly")
        chooser.grid(row=1, column=1, sticky="ew", padx=8)
        panel["chooser"] = chooser
        chooser.bind("<<ComboboxSelected>>", lambda _event: self._update_buttons())
        ttk.Label(frame, textvariable=status, style="Hint.TLabel", wraplength=580).grid(
            row=2, column=0, columnspan=3, sticky="w", pady=12)
        ttk.Label(frame, text="客户昵称：").grid(row=3, column=0, sticky="w")
        nickname_entry = ttk.Entry(frame, textvariable=nickname)
        nickname_entry.grid(row=3, column=1, columnspan=2, sticky="ew", padx=8, pady=6)
        ttk.Label(frame, textvariable=field_errors["nickname"], style="Error.TLabel", wraplength=490).grid(
            row=4, column=1, columnspan=2, sticky="w", padx=8)
        ttk.Label(frame, text="语音称呼：").grid(row=5, column=0, sticky="w")
        address_entry = ttk.Entry(frame, textvariable=address)
        address_entry.grid(row=5, column=1, columnspan=2, sticky="ew", padx=8, pady=6)
        panel["entries"] = [nickname_entry, address_entry]
        ttk.Label(frame, textvariable=field_errors["address"], style="Error.TLabel", wraplength=490).grid(
            row=6, column=1, columnspan=2, sticky="w", padx=8)
        ttk.Label(frame, text="昵称最多24字；称呼最多12字，例如阿杰、哥哥、姐姐、车手，留空则省略。\n"
                  "称呼只填短称呼，不填整段欢迎语。声音、风格和增强随客户记忆。\n"
                  "编辑改名会保留成绩；点击“新建客户”才建立独立空记录。",
                  style="Hint.TLabel", wraplength=590).grid(row=7, column=0, columnspan=3, sticky="w", pady=12)
        actions = ttk.Frame(frame)
        actions.grid(row=8, column=0, columnspan=3, sticky="w", pady=6)
        ttk.Label(frame, text="使用：载入所选客户。新建：建立独立记录。保存：提交当前填写。删除：清除所选客户全部关联记录。",
                  style="Hint.TLabel", wraplength=760).grid(row=9, column=0, columnspan=3, sticky="w", pady=(4, 0))

        def alive() -> bool:
            return not self._destroyed and bool(window.winfo_exists())

        def label(profile: dict[str, Any]) -> str:
            return str(profile["nickname"]) + " · " + str(profile["id"])[-6:]

        def render(profile: dict[str, Any]) -> None:
            if not alive():
                return
            panel["mode"] = "edit"
            panel["customer_id"] = profile["id"]
            panel["current_label"] = label(profile)
            panel["game_id"] = self.controller.snapshot().get("game_id")
            panel["records"] = self.controller.list_customers()
            chooser.configure(values=[label(record) for record in panel["records"]])
            selected.set(label(profile))
            nickname.set(profile["nickname"])
            address.set(profile.get("address", ""))
            panel["loaded_values"] = (nickname.get(), address.get())
            panel["save_button"].configure(text="保存当前修改")
            for value in field_errors.values():
                value.set("")
            status.set("编辑当前客户：" + str(profile["nickname"]) + "。改名不会新建档案或清空成绩。")

        def form_context(*, switches_customer: bool = False) -> dict[str, Any]:
            expected = {"customer_id": panel.get("customer_id"), "game_id": panel.get("game_id")}
            ensure_record_context(expected, self.controller.snapshot())
            if not alive():
                raise ValueError("客户页面已关闭，请重新打开。")
            if switches_customer and self._race_active():
                raise ValueError("请先退出 AI 多车竞赛，再切换当前客户。")
            if self._closing or self.controller.snapshot().get("running"):
                raise ValueError("请先停止教练，再新建、编辑或切换客户档案。")
            return expected

        def use() -> None:
            try:
                expected = form_context(switches_customer=True)
            except ValueError as exc:
                self._show_error(exc)
                return
            identifier = next((record["id"] for record in panel["records"] if label(record) == selected.get()), None)
            if identifier is not None:
                def work():
                    ensure_record_context(expected, self.controller.snapshot())
                    if not alive():
                        raise ValueError("客户页面已关闭，请重新打开。")
                    return self.controller.select_customer(identifier)
                self._task("切换客户档案", work, render)

        def new() -> None:
            try:
                form_context(switches_customer=True)
            except ValueError as exc:
                self._show_error(exc)
                return
            values = (nickname.get(), address.get())
            keep_draft = panel["mode"] == "new" or values != panel.get("loaded_values")
            panel["mode"] = "new"
            if not keep_draft:
                nickname.set("")
                address.set("车手")
            selected.set("")
            panel["save_button"].configure(text="创建并使用")
            panel["delete_button"].configure(state="disabled")
            for value in field_errors.values():
                value.set("")
            status.set("新建客户：" + ("已保留刚填写的昵称和称呼，" if keep_draft else "填写昵称和称呼，")
                       + "点击“创建并使用”；原客户档案和成绩不变。")
            nickname_entry.focus_set()

        def save() -> None:
            try:
                expected = form_context(switches_customer=panel["mode"] == "new")
            except ValueError as exc:
                self._show_error(exc)
                return
            captured_name, captured_address = nickname.get(), address.get()
            values, errors = customer_form_validation(captured_name, captured_address)
            for key, field in field_errors.items():
                field.set(errors.get(key, ""))
            if errors:
                status.set("尚未保存，请修正标出的输入；当前内容已保留。")
                return
            creating = panel["mode"] == "new"
            action = self.controller.create_customer if creating else self.controller.update_customer

            def saved(profile: dict[str, Any]) -> None:
                render(profile)
                if alive():
                    status.set(("新客户已保存并使用：" if creating else "客户修改已保存：") + str(profile["nickname"]))

            def work():
                ensure_record_context(expected, self.controller.snapshot())
                if not alive():
                    raise ValueError("客户页面已关闭，请重新打开。")
                return action(values["nickname"], values["address"])

            self._task("保存客户档案", work, saved)

        def deletion_idle(*, check_busy: bool = False) -> dict[str, Any]:
            state = self.controller.snapshot()
            ensure_record_context({"customer_id": panel.get("customer_id"), "game_id": panel.get("game_id")}, state)
            task = getattr(self, "tasks", None)
            if (self._closing or state.get("running") or state.get("phase") in ("starting", "stopping")
                    or check_busy and task is not None and task.busy):
                raise ValueError("请先停止教练并等待当前操作完成，再删除客户档案。")
            return state

        def selected_profile() -> dict[str, Any]:
            choices = [profile for profile in panel["records"] if label(profile) == selected.get()]
            if len(choices) != 1:
                raise ValueError("请先从下拉框明确选择要删除的客户档案。")
            recorded = choices[0]
            matches = [profile for profile in self.controller.list_customers() if profile["id"] == recorded["id"]]
            if len(matches) != 1 or label(matches[0]) != selected.get():
                raise ValueError("所选客户已变化，请重新打开客户档案后选择。")
            return dict(matches[0])

        def delete() -> None:
            try:
                if not alive():
                    return
                context = deletion_idle(check_busy=True)
                target = selected_profile()
                identifier, chosen_label = target["id"], label(target)
                if identifier == context.get("customer_id") and self._race_active():
                    raise ValueError("请先退出 AI 多车竞赛，再删除当前客户。")
                if not messagebox.askyesno("永久删除客户档案", customer_deletion_prompt(target),
                                         parent=window, default="no", icon="warning"):
                    return
                state = deletion_idle(check_busy=True)
                if identifier == state.get("customer_id") and self._race_active():
                    raise ValueError("请先退出 AI 多车竞赛，再删除当前客户。")
                if (selected.get() != chosen_label or selected_profile()["id"] != identifier
                        or context.get("customer_id") != state.get("customer_id")):
                    raise ValueError("确认期间客户选择已变化，本次未删除；请重新选择。")
            except ValueError as exc:
                self._show_error(exc)
                return

            def work() -> dict[str, Any]:
                state = deletion_idle()
                matches = [profile for profile in self.controller.list_customers() if profile["id"] == identifier]
                if (context.get("customer_id") != state.get("customer_id") or len(matches) != 1
                        or label(matches[0]) != chosen_label):
                    raise ValueError("删除前客户档案已变化，本次未删除；请重新选择。")
                return self.controller.delete_customer(identifier)

            def complete(outcome: dict[str, Any]) -> None:
                if outcome.get("deleted_customer_id") != identifier:
                    raise ValueError("删除结果与所选客户不一致，请刷新档案并查看日志。")
                render(outcome["current"])
                if not alive():
                    return
                if outcome.get("cleanup_complete") is True and not outcome.get("error"):
                    status.set("已删除客户“" + str(target["nickname"]) + "”（" + str(identifier)[-6:] + "）及其关联记录。")
                else:
                    detail = str(outcome.get("error") or "部分文件尚未清理，请查看日志。")
                    pending = outcome.get("pending_directory")
                    status.set("删除未全部完成：档案列表已更新。" + detail
                               + ("\n待清理位置：" + str(pending) if pending else "")
                               + "\n关闭文件占用后，重新打开客户档案会自动重试清理。")

            self._task("删除所选客户档案", work, complete)

        for button_parent, title, command in ((frame, "使用所选客户", use), (actions, "新建客户", new),
                                              (actions, "保存当前修改", save), (actions, "删除所选客户", delete)):
            button = self._button(button_parent, title, command)
            if command in (use, new):
                panel["switch_buttons"].append(button)
            if command is save:
                panel["save_button"] = button
            if command is delete:
                panel["delete_button"] = button
            panel["buttons"].append(button)
            if button_parent is frame:
                button.grid(row=1, column=2)
            else:
                button.pack(side="left", padx=(0, 10))

        def close() -> None:
            if self._customer_panel is panel:
                self._customer_panel = None
            window.destroy()

        if parent is None:
            window.protocol("WM_DELETE_WINDOW", close)
        render(initial["current"])
        if initial.get("cleanup_warning"):
            status.set("此前删除仍未清理完：" + str(initial["cleanup_warning"])
                       + "\n关闭文件占用后，重新打开客户档案会自动重试清理。")
        self._update_buttons()

    def _diagnostics(self) -> None:
        panel = self._diagnostics_panel
        if panel and panel["window"].winfo_exists():
            panel["window"].deiconify()
            panel["window"].lift()
            return
        self._task("读取日志与设备", lambda: diagnostics_info(self.controller), self._diagnostics_window)

    def _diagnostics_window(self, initial: dict[str, Any]) -> None:
        window = tk.Toplevel(self.root)
        window.title("日志与设备")
        window.geometry("900x720")
        window.minsize(720, 600)
        panel: dict[str, Any] = {"window": window}
        self._diagnostics_panel = panel
        frame = ttk.Frame(window, padding=14)
        frame.pack(fill="both", expand=True)
        frame.columnconfigure(1, weight=1)
        frame.rowconfigure(4, weight=1)
        device = tk.StringVar(window, value=str(initial.get("device_id") or "—"))
        alias = tk.StringVar(window, value=str(initial.get("device_alias") or ""))
        identity = tk.StringVar(window)
        status = tk.StringVar(window, value="仅本地保存；运行日志只读，不改变游戏或删除数据，不自动上传。")
        ttk.Label(frame, text="自动设备编号：").grid(row=0, column=0, sticky="w", pady=4)
        ttk.Entry(frame, textvariable=device, state="readonly").grid(row=0, column=1, sticky="ew")
        ttk.Label(frame, text="设备别名：").grid(row=1, column=0, sticky="w", pady=4)
        ttk.Entry(frame, textvariable=alias).grid(row=1, column=1, sticky="ew")
        ttk.Label(frame, text="例如店A-01；设备编号由软件自动生成。", style="Hint.TLabel").grid(row=2, column=1, sticky="w")
        ttk.Label(frame, textvariable=identity, wraplength=820).grid(row=3, column=0, columnspan=2, sticky="w", pady=(8, 6))
        log_frame = ttk.LabelFrame(frame, text="当前会话近期日志（只读，手动刷新）；导出含本机保留的轮转日志", padding=6)
        log_frame.grid(row=4, column=0, columnspan=2, sticky="nsew")
        log_frame.columnconfigure(0, weight=1)
        log_frame.rowconfigure(0, weight=1)
        logs = tk.Text(log_frame, wrap="word", height=10, state="disabled", font=("Consolas", 10))
        scroll = ttk.Scrollbar(log_frame, orient="vertical", command=logs.yview)
        logs.configure(yscrollcommand=scroll.set)
        logs.grid(row=0, column=0, sticky="nsew")
        scroll.grid(row=0, column=1, sticky="ns")
        ttk.Label(frame, text="问题发生时间 / 现象：").grid(row=5, column=0, columnspan=2, sticky="w", pady=(8, 3))
        note = tk.Text(frame, height=3, wrap="word", font=("Segoe UI", 10))
        note.grid(row=6, column=0, columnspan=2, sticky="ew")
        actions = ttk.Frame(frame)
        actions.grid(row=7, column=0, columnspan=2, sticky="w", pady=8)
        ttk.Label(frame, textvariable=status, wraplength=820).grid(row=8, column=0, columnspan=2, sticky="ew")

        def alive() -> bool:
            if self._diagnostics_panel is not panel or self._destroyed:
                return False
            try:
                return bool(window.winfo_exists())
            except tk.TclError:
                return False

        def render(info: dict[str, Any], *, update_alias: bool = False) -> None:
            if not alive():
                return
            panel["enabled"] = info.get("enabled", True)
            device.set(str(info.get("device_id") or "—"))
            identity.set(diagnostics_identity_text(info))
            if update_alias:
                alias.set(str(info.get("device_alias") or ""))
            logs.configure(state="normal")
            logs.delete("1.0", "end")
            logs.insert("1.0", str(info.get("logs") or "暂无运行日志。"))
            logs.configure(state="disabled")
            logs.see("end")
            if info.get("enabled") is False:
                status.set(str(info.get("message") or info.get("logs") or DIAGNOSTICS_UNAVAILABLE))

        def save() -> None:
            captured_alias = alias.get()

            def complete(info: dict[str, Any]) -> None:
                if alive():
                    render(info, update_alias=True)
                    status.set("设备别名已保存。")

            self._task("保存设备别名", lambda: self.controller.set_device_alias(captured_alias), complete)

        def refresh() -> None:
            self._task("刷新运行日志", lambda: diagnostics_info(self.controller), render)

        def export() -> None:
            captured_note = note.get("1.0", "end-1c")

            def complete(path: Path) -> None:
                if alive():
                    status.set(diagnostics_export_message(path))

            self._task("导出诊断包", lambda: export_diagnostics_local(self.controller, captured_note), complete)

        for name, title, command in (("save", "保存别名", save), ("refresh", "刷新日志", refresh), ("export", "导出诊断包", export)):
            panel[name] = self._button(actions, title, command)
            panel[name].pack(side="left", padx=(0, 8))

        def close() -> None:
            if self._diagnostics_panel is panel:
                self._diagnostics_panel = None
            window.destroy()

        window.protocol("WM_DELETE_WINDOW", close)
        render(initial)
        self._update_buttons()



    def _choose_surface(self, parent: Any, title: str, prompt: str) -> str | None:
        dialog = tk.Toplevel(parent)
        dialog.title(title)
        dialog.transient(parent.winfo_toplevel())
        dialog.resizable(False, False)
        frame = ttk.Frame(dialog, padding=16)
        frame.pack(fill="both", expand=True)
        ttk.Label(frame, text=prompt, wraplength=360).pack(anchor="w", pady=(0, 10))
        chosen = None

        def pick(surface: str) -> None:
            nonlocal chosen
            chosen = surface
            dialog.destroy()

        actions = ttk.Frame(frame)
        actions.pack(anchor="e")
        for surface in ("dry", "wet"):
            ttk.Button(actions, text=surface_label(surface), command=lambda value=surface: pick(value)).pack(
                side="left", padx=(0, 6))
        ttk.Button(actions, text="取消", command=dialog.destroy).pack(side="left")
        dialog.bind("<Escape>", lambda _: dialog.destroy())
        dialog.wait_visibility()
        dialog.grab_set()
        parent.wait_window(dialog)
        return chosen


    def _save_fragment(self) -> None:
        expected = dict(self.controller.snapshot())
        if not expected.get("running") or expected.get("phase") in ("starting", "stopping", "error"):
            self._show_error("请在教练采集中保存当前片段；完整有效圈会自动保存。")
            return

        def work() -> dict[str, Any]:
            ensure_record_context(expected, self.controller.snapshot())
            return self.controller.request_fragment(expected_customer_id=expected.get("customer_id"),
                                                    expected_game_id=expected.get("game_id"))

        def complete(value: dict[str, Any]) -> None:
            ensure_record_context(expected, self.controller.snapshot())
            self._vars["task"].set("练习片段已保存，不参与个人最佳或有效参考。\nCSV：" + str(value["csv"])
                                   + "\n配套信息：" + str(value["metadata"]))

        self._task("保存当前练习片段", work, complete)

    def _review_options(self) -> None:
        if getattr(self, "_center", None) is not None:
            self._open_customer_center()
            self._center["notebook"].select(self._center["pages"]["成绩与复盘"])
            if self._center.get("review_modes") is not None:
                self._center["review_modes"].select(0)
            self._load_center_page("成绩与复盘", force=True)
            return
        self._task("读取客户历史圈与复盘", self.controller.get_history, self._review_window)

    def _review_window(self, history: dict[str, Any], *, parent: Any = None,
                       race_source=None, selected_race=None, race_controls=None) -> None:
        if isinstance(history, list):  # Preserve source-only callers of the former window helper.
            history = {**self.controller.snapshot(), "laps": history, "bests": [], "reports": []}
        expected = {key: history.get(key) for key in ("customer_id", "game_id")}
        source = race_source or self.controller
        desktop_context = dict(expected)
        if race_source is not None:
            from race_opponent_picker import (
                CHANNEL_LABELS, OpponentPicker, channel_summary, driver_label, lap_kind_label,
                track_limits_label, validity_label,
            )
            desktop_context["game_id"] = self.controller.snapshot()["game_id"]
        ensure_record_context(desktop_context, self.controller.snapshot())
        window = tk.Toplevel(self.root) if parent is None else parent
        if parent is None:
            self._data_windows.append(window)
            window.title("生成 / 查看本地复盘")
            window.geometry("1000x650")
            window.minsize(840, 590)
        frame = ttk.Frame(window, padding=16)
        frame.pack(fill="both", expand=True)
        frame.columnconfigure(1, weight=1)
        frame.rowconfigure(5, weight=1)
        label = tk.StringVar(window)
        status = tk.StringVar(window, value="完整圈自动保存；可在游戏退出后查看。导出不会停止采集。")
        ttk.Label(frame, textvariable=label, wraplength=760).grid(row=0, column=0, columnspan=3, sticky="w", pady=(0, 8))
        lap_value, ref_value = tk.StringVar(), tk.StringVar()
        car_value, track_value = tk.StringVar(value="全部车型"), tk.StringVar(value="全部赛道")
        ttk.Label(frame, text="车型：").grid(row=1, column=0, sticky="w")
        car_box = ttk.Combobox(frame, textvariable=car_value, state="readonly", width=35)
        car_box.grid(row=1, column=1, sticky="ew", pady=4)
        ttk.Label(frame, text="赛道 / 布局：").grid(row=2, column=0, sticky="w")
        track_box = ttk.Combobox(frame, textvariable=track_value, state="readonly", width=38)
        track_box.grid(row=2, column=1, sticky="ew", pady=4)
        review_hint = ("按 Ctrl 选中两圈对比。四轮出界或游戏判无效时显示无效，其他圈按游戏判定。出界记录显示三轮及以上。"
                       if race_source else "选择车型和赛道筛选历史圈；按住 Ctrl 在表格中选中两圈，再点「对比曲线」。")
        ttk.Label(frame, text=review_hint,
                  style="Hint.TLabel", wraplength=900).grid(row=3, column=0, columnspan=3, sticky="w")
        actions = ttk.Frame(frame)
        actions.grid(row=4, column=0, columnspan=3, sticky="w", pady=7)
        table_frame = ttk.LabelFrame(frame, text="历史圈速" if race_source else "历史圈速（已保存的完整圈）")
        table_frame.grid(row=5, column=0, columnspan=3, sticky="nsew")
        table_frame.columnconfigure(0, weight=1)
        table_frame.rowconfigure(0, weight=1)
        columns = ("id", "time", "best", "date", "surface", "car", "track")
        if race_source is not None:
            columns += ("race_lap", "driver", "channels", "lap_kind", "track_limits")
        table = ttk.Treeview(table_frame, columns=columns, show="headings", height=8, selectmode="extended")
        for key, title, width in zip(columns, ("圈 ID", "圈速", "标记", "记录日期", "路面", "车型", "赛道 / 布局"),
                                     (60, 95, 80, 165, 65, 165, 200)):
            table.heading(key, text=title)
            table.column(key, width=width, minwidth=50, stretch=key in ("car", "track"))
        vertical = ttk.Scrollbar(table_frame, orient="vertical", command=table.yview)
        if race_source is not None:
            table.heading("race_lap", text="比赛圈")
            table.column("race_lap", width=110, stretch=False)
            table.heading("driver", text="车手")
            table.column("driver", width=100, minwidth=65)
            table.heading("channels", text="已采集曲线")
            table.column("channels", width=146, minwidth=120)
            table.heading("best", text="有效性")
            table.column("best", width=98, minwidth=88)
            table.heading("lap_kind", text="圈况")
            table.column("lap_kind", width=66, minwidth=57)
            table.heading("track_limits", text="出界记录")
            table.column("track_limits", width=80, minwidth=70)
            table.column("car", width=165, minwidth=135)
            table.configure(displaycolumns=("driver", "car", "race_lap", "time", "lap_kind", "best",
                                            "track_limits", "channels", "track", "date", "surface", "id"))
        horizontal = ttk.Scrollbar(table_frame, orient="horizontal", command=table.xview)
        table.configure(yscrollcommand=vertical.set, xscrollcommand=horizontal.set)
        table.grid(row=0, column=0, sticky="nsew")
        vertical.grid(row=0, column=1, sticky="ns")
        horizontal.grid(row=1, column=0, sticky="ew")
        
        report_value = tk.StringVar(window)
        report_box = ttk.Combobox(frame, textvariable=report_value, state="readonly")
        
        ttk.Label(frame, textvariable=status, style="Hint.TLabel", wraplength=760).grid(
            row=7, column=0, columnspan=3, sticky="ew", pady=(8, 0))
        panel: dict[str, Any] = {"reports": [], "laps": {}, "bests": []}
        opponents = {}

        def valid() -> None:
            ensure_record_context(desktop_context, self.controller.snapshot())
            if not frame.winfo_exists():
                raise ValueError("历史窗口已关闭，请重新打开。")

        def options() -> dict[str, Any]:
            return {"expected_customer_id": expected["customer_id"], "expected_game_id": expected["game_id"]}

        def filter_label(kind: str, raw: str) -> str:
            display = self._display_name(expected["game_id"], kind, raw)
            return f"{display} [{raw}]" if display != raw else raw

        def race_car_name(lap):
            return race_source.model_name(lap["car_model"], lap.get("details", {}).get("car_display_name"),
                                          display_name=lambda model: self._display_name("ac", "car", model))

        def refresh_filters() -> None:
            available = (*panel["laps"].values(), *opponents.values())
            if race_source is not None and selected_race is not None and selected_race.get():
                available = tuple(lap for lap in available if lap["session_id"] == selected_race.get())
            for group, key, kind, default, box, choice in (
                ("cars", "car_model", "car", "全部车型", car_box, car_value),
                ("tracks", "track_name", "track", "全部赛道", track_box, track_value),
            ):
                options_by_label = {default: None}
                by_id = {row.get(key) or "": row for row in available if row.get(key) or (race_source and kind == "car")}
                for raw in sorted(by_id):
                    text = race_car_name(by_id[raw]) if race_source is not None and kind == "car" else filter_label(kind, raw)
                    if text in options_by_label:
                        text = f"{text} [{raw}]"
                    options_by_label[text] = raw
                panel[group] = options_by_label
                box.configure(values=list(options_by_label))
                if choice.get() not in options_by_label:
                    choice.set(default)

        def show_filtered_laps(_event=None) -> None:
            car = panel["cars"].get(car_value.get())
            track = panel["tracks"].get(track_value.get())
            for item in table.get_children():
                table.delete(item)
            lap_value.set("")
            best_ids = {item["id"] for item in panel["bests"]}
            for lap in [*reversed(panel["laps"].values()), *opponents.values()]:
                if selected_race is not None and selected_race.get() and lap["session_id"] != selected_race.get():
                    continue
                if (race_source is not None and selected_race is not None and not selected_race.get()
                        and not lap.get("has_curve", isinstance(lap["id"], int))):
                    continue  # The all-races view is the existing cross-race full-curve comparison.
                if car is not None and (lap["car_model"] or "") != car:
                    continue
                if track is not None and lap["track_name"] != track:
                    continue
                display_lap = {
                    **lap,
                    "track_name": self._display_name(expected["game_id"], "track", lap["track_name"]),
                    "car_model": self._display_name(expected["game_id"], "car", lap["car_model"]),
                }
                values = history_lap_values(display_lap, best_ids)
                if race_source is not None:
                    personal_record = isinstance(lap["id"], int)
                    driver = driver_label(lap) if str(lap["id"]) in opponents else "自己"
                    validity = validity_label(lap) if "validity" in lap else ("有效" if personal_record else "未记录")
                    channels = channel_summary(lap) if "channels" in lap else (
                        "、".join(CHANNEL_LABELS.values()) if personal_record else "仅圈时")
                    race_number = str(lap.get("session_id") or "").rpartition("/")[2]
                    race_lap = f"第{race_number}场-{lap['lap_number']}" if race_number.isdecimal() else str(lap["lap_number"])
                    valid_best = values[2] and validity == "有效"
                    values = (lap["id"] if personal_record else "", values[1],
                              f"{validity} · 个人最佳" if valid_best else validity, *values[3:5],
                              race_car_name(lap), values[6], race_lap, driver,
                              channels, lap_kind_label(lap), track_limits_label(lap))
                table.insert("", "end", iid=str(lap["id"]), values=values)
            if opponents:
                shown = sum(table.exists(key) for key in opponents)
                if shown < len(opponents):
                    status.set(f"已选对手 {len(opponents)} 圈，当前显示 {shown} 圈。请检查车型或赛道筛选。")
                else:
                    status.set(f"已选对手 {shown} 圈。按 Ctrl 选中要对比的两圈，再点「对比曲线」。")

        car_box.bind("<<ComboboxSelected>>", show_filtered_laps)
        track_box.bind("<<ComboboxSelected>>", show_filtered_laps)
        if selected_race is not None:
            def read_opponents(race, callback):
                valid()
                self._task("读取本场对手圈速", lambda: source.get_opponent_history(race, **options()), callback)

            def apply_opponents(rows, *, reveal=True):
                opponents.clear()
                opponents.update((row["id"], row) for row in rows)
                car = panel["cars"].get(car_value.get())
                if reveal and car is not None and any(row["car_model"] != car for row in rows):
                    car_value.set("全部车型")
                refresh_filters()
                show_filtered_laps()
                if not rows:
                    status.set("所选对手暂无逐圈记录。" if picker.selected else "当前显示自己的比赛圈。")

            def change_race(*_):
                picker.reset()
                apply_opponents([])

            picker = OpponentPicker(race_controls, selected_race, read_opponents, apply_opponents, format_lap_time,
                                    race_car_name)
            trace = selected_race.trace_add("write", change_race)
            frame.bind("<Destroy>", lambda event: selected_race.trace_remove("write", trace)
                       if event.widget is frame else None, add="+")

        def render(value: dict[str, Any]) -> None:
            valid()
            ensure_record_context(expected, value)
            laps, bests = value.get("laps") or [], value.get("bests") or []
            panel["reports"] = [] if race_source is not None else (value.get("reports") or [])
            panel["laps"] = {str(lap["id"]): lap for lap in laps}
            panel["bests"] = bests
            label.set("当前客户：" + str(value.get("customer_nickname") or "原有用户") + " · "
                      + GAME_LABELS.get(expected["game_id"], str(expected["game_id"])) + "\n数据位置："
                      + str(value.get("data_directory") or "—"))
            refresh_filters()
            show_filtered_laps()
            def report_label(index: int, item: dict[str, Any]) -> str:
                recorded_at = str(item.get("created_at") or "")
                try:
                    timestamp = datetime.fromisoformat(recorded_at.replace("Z", "+00:00"))
                    if timestamp.tzinfo is not None:
                        recorded_at = timestamp.astimezone().strftime("%Y-%m-%d %H:%M:%S")
                    else:
                        recorded_at = recorded_at.replace("T", " ")
                except ValueError:
                    recorded_at = recorded_at.replace("T", " ")

                lap = item.get("lap_id")
                lap_label = f"圈 ID {lap}" if lap is not None else "自动复盘"
                return f"{index + 1} · {recorded_at} · {lap_label} · 圈速 {format_lap_time(item.get('lap_time'))}"

            report_labels = [report_label(index, item) for index, item in enumerate(panel["reports"])]
            report_box.configure(values=report_labels, state="readonly" if report_labels else "disabled")
            report_button.configure(state="normal" if report_labels else "disabled")
            report_value.set(report_labels[0] if report_labels else "暂无已保存的复盘报告。")
            status.set(f"已保存 {len(laps)} 圈 · {len(bests)} 组个人最佳。")
            if not laps:
                status.set(status.get() + "\n当前客户和游戏暂无已保存的完整圈。")
            if value.get("export_error"):
                status.set(status.get() + "\n数据库记录仍保留；最佳CSV导出未完成：" + str(value["export_error"]))

        def select_lap(_event=None) -> None:
            selected = table.selection()
            if race_source is not None:
                can_edit = not self.tasks.busy and len(selected) == 1 and selected[0].isdecimal()
                state = "normal" if can_edit else "disabled"
                export_button.configure(state=state)
                surface_button.configure(state=state)
            if len(selected) == 1:
                lap_value.set(str(table.item(selected[0], "values")[0]))
            elif len(selected) > 1:
                lap_value.set("")
        table.bind("<<TreeviewSelect>>", select_lap)

        def identifier(*, required=False) -> int | None:
            if len(table.selection()) > 1:
                raise ValueError("此操作需要一条个人圈，请在表格中单选一圈。")
            raw = lap_value.get().strip()
            if not raw and not required:
                return None
            if not raw.isdecimal() or int(raw) < 1:
                raise ValueError("请选择一个已保存圈，或填写正整数个人圈 ID。")
            return int(raw)

        def refresh() -> None:
            try:
                valid()
            except ValueError as exc:
                self._show_error(exc)
                return
            race = selected_race.get() if selected_race is not None else None
            refresh_opponents = bool(race and picker.selected)
            def work():
                ensure_record_context(desktop_context, self.controller.snapshot())
                value = source.get_history(**options())
                ensure_record_context(expected, value)
                rows = source.get_opponent_history(race, **options()) if refresh_opponents else None
                return value, rows
            def complete(result):
                value, rows = result
                render(value)
                if rows is not None and selected_race.get() == race:
                    apply_opponents(picker.included_laps(rows), reveal=False)
            self._task("刷新当前客户历史", work, complete)

        def classify_surface() -> None:
            try:
                valid()
                selected = table.selection()
                if (len(selected) != 1 or selected[0] not in panel["laps"]
                        or (race_source is not None and not selected[0].isdecimal())):
                    raise ValueError("请先在表格中单选一条路面未知的已保存圈。")
                lap = panel["laps"][selected[0]]
                if lap.get("surface") in ("dry", "wet"):
                    raise ValueError("该圈的路面已明确。")
                if self.controller.snapshot().get("running"):
                    raise ValueError("请先停止教练，再标记已保存圈的路面。")
                number = lap["id"]
                surface = self._choose_surface(window, "标记历史圈路面", f"请选择个人圈 {number} 实际使用的路面。")
                if surface is None:
                    return
                valid()
            except ValueError as exc:
                self._show_error(exc)
                return

            def work():
                ensure_record_context(desktop_context, self.controller.snapshot())
                if not source.classify_lap_surface(number, surface, **options()):
                    raise ValueError("该个人圈已不存在。")
                return source.get_history(**options())

            def complete(value):
                render(value)
                status.set(f"个人圈 {number} 已标记为{surface_label(surface)}。\n" + status.get())

            self._task("标记历史圈路面", work, complete)

        def export() -> None:
            try:
                valid()
                number = identifier(required=True)
            except ValueError as exc:
                self._show_error(exc)
                return
            def work():
                ensure_record_context(desktop_context, self.controller.snapshot())
                return source.export_lap(number, **options())
            def complete(value):
                valid()
                status.set("完整圈已导出为单个 CSV。\nCSV：" + str(value["csv"]))
            self._task("导出所选完整圈", work, complete)

        def compare_curves() -> None:
            try:
                valid()
                selected_rows = table.selection()
                if len(selected_rows) > 2:
                    raise ValueError("请只选中要对比的两条历史圈。")
                if (race_source is not None and len(selected_rows) == 1
                        and not selected_rows[0].isdecimal()):
                    raise ValueError("按住 Ctrl 再选一圈，可选择自己或同场对手的圈。")
                if len(selected_rows) < 2 and not panel["bests"]:
                    raise ValueError("当前客户和游戏没有干地或湿地的完整成绩。请先跑完一圈，或标记旧圈路面，再刷新历史。")
            except ValueError as exc:
                self._show_error(exc)
                return
            from f14_chart import CurveWindow
            if len(selected_rows) == 2:
                first, second = (int(row) if row.isdecimal() else row
                                 for row in sorted(selected_rows, key=table.index))

                def open_comparison(data):
                    if frame.winfo_exists():
                        valid()
                        if race_source is not None and data.get("timing_only"):
                            messagebox.showinfo("圈时对比", data["summary"], parent=frame.winfo_toplevel())
                            return
                        view = CurveWindow(
                            self.root,
                            comparison=data,
                            display_name=lambda kind, value: self._display_name(
                                expected["game_id"], kind, value
                            ),
                        )
                        self._data_windows.append(view.window)

                self._task("读取所选两圈的曲线", lambda: source.get_lap_curves(
                    selected_lap_ids=(first, second), **options()), open_comparison)
                return

            lap = panel["laps"].get(lap_value.get().strip())
            selected = (lap["track_name"], lap["car_model"], lap["surface"]) if lap else None

            def submit(view, group, reference):
                def complete(data):
                    if view.window.winfo_exists():
                        valid()
                        view.render(data)
                self._task("读取对比曲线", lambda: source.get_lap_curves(group, reference, **options()),
                           complete)

            view = CurveWindow(
                self.root,
                bests=panel["bests"],
                selected=selected,
                reference_id=ref_value.get().strip(),
                submit=submit,
                display_name=lambda kind, value: self._display_name(
                    expected["game_id"], kind, value
                ),
            )
            self._data_windows.append(view.window)

        def read_existing() -> None:
            try:
                valid()
                selected_index = report_box.current()
                if selected_index < 0 or selected_index >= len(panel["reports"]):
                    return
                item = panel["reports"][selected_index]
                path = item.get("markdown") or item.get("path")
            except ValueError as exc:
                self._show_error(exc)
                return
            def work():
                ensure_record_context(expected, self.controller.snapshot())
                return self.controller.read_history_report(path, **options())
            def complete(value):
                valid()
                self._report_window(*value)
            self._task("读取历史报告", work, complete)

        self._button(actions, "刷新历史圈速", refresh).pack(side="left", padx=(0, 8))
        export_button = self._button(actions, "导出所选圈 CSV", export)
        export_button.pack(side="left", padx=(0, 8))
        surface_button = self._button(actions, "标记所选圈路面", classify_surface)
        surface_button.pack(side="left", padx=(0, 8))
        self._button(actions, "对比曲线", compare_curves).pack(side="left")
        report_button = ttk.Button(frame, text="打开复盘报告", command=read_existing)
        
        if parent is not None and getattr(self, "_center", None):
            self._center["race_history_table" if race_source is not None else "history_table"] = table
            if race_source is not None:
                self._center["race_personal_actions"] = (table, export_button, surface_button)
        render(history)
        self._update_buttons()



    def _report_window(self, path: Path, content: str) -> None:
        window = tk.Toplevel(self.root)
        self._data_windows.append(window)
        window.title("弯段复盘 · " + path.name)
        window.geometry("920x680")
        text = tk.Text(window, wrap="word", padx=16, pady=16, font=("Consolas", 11), background="white")
        scroll = ttk.Scrollbar(window, orient="vertical", command=text.yview)
        text.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        text.pack(fill="both", expand=True)
        text.insert("1.0", content)
        text.configure(state="disabled")


    def request_close(self) -> None:
        if self._closing:
            return
        self._closing = True
        self._cancel_voice_preview()
        self._vars["task"].set("正在退出：等待当前文件任务，停止采集并保存完整圈。")
        try:
            self.controller.stop()
        except Exception as exc:
            LOGGER.exception("Desktop stop during close failed")
            self._vars["error"].set(str(exc))
        self._update_buttons()

    def _finish_close(self, finished: Any) -> None:
        if finished is False:
            self._closing = False
            self._close_started = False
            self._show_error("后台仍在退出，请稍后再次关闭窗口。")
            return
        self._destroyed = True
        review = getattr(self, "_advanced_review", None)
        if review is not None and review.root.winfo_exists():
            review.close()
        if self._race_page is not None:
            self._race_page.close()
            self._race_page = None
        if self._after_id is not None:
            self.root.after_cancel(self._after_id)
        self.root.destroy()


class _SmokeController:
    """UI-only fixture; importing or starting this fixture never opens a game."""
    selected_game = "ac"
    is_running = False

    def __init__(self) -> None:
        self._voice = True
        self._subtitle_enabled = False
        self._brake_cues_enabled = False
        self._beginner_brake_cues = False
        self._style = "friendly"
        self._voice_id: str | None = None
        self._gain_db = DEFAULT_VOICE_GAIN_DB
        self._surface_mode = "auto"
        self._profiles = [{"id": "smoke-customer", "nickname": "界面自检客户", "address": "车手", "legacy": True,
                           "voice_enabled": True, "voice_style": "friendly", "voice_id": None,
                           "voice_gain_db": DEFAULT_VOICE_GAIN_DB}]
        self._customer_id = "smoke-customer"
        self._profile_sequence = 1

    def current_customer(self) -> dict[str, Any]:
        return dict(next(item for item in self._profiles if item["id"] == self._customer_id))

    def list_customers(self) -> list[dict[str, Any]]:
        return [dict(item) for item in self._profiles]

    def _remember_voice(self) -> None:
        for item in self._profiles:
            if item["id"] == self._customer_id:
                item.update(voice_enabled=self._voice, voice_style=self._style,
                            voice_id=self._voice_id, voice_gain_db=self._gain_db)

    def create_customer(self, nickname: str, address: str) -> dict[str, Any]:
        values, errors = customer_form_validation(nickname, address)
        if errors:
            raise ValueError("；".join(errors.values()))
        self._profile_sequence += 1
        identifier = "smoke-customer-" + str(self._profile_sequence)
        self._profiles.append({"id": identifier, **values, "legacy": False, "voice_enabled": True,
                               "voice_style": "friendly", "voice_id": None, "voice_gain_db": DEFAULT_VOICE_GAIN_DB})
        return self.select_customer(identifier)

    def update_customer(self, nickname: str, address: str) -> dict[str, Any]:
        values, errors = customer_form_validation(nickname, address)
        if errors:
            raise ValueError("；".join(errors.values()))
        for item in self._profiles:
            if item["id"] == self._customer_id:
                item.update(values)
        return self.current_customer()

    def select_customer(self, identifier: str) -> dict[str, Any]:
        chosen = next((item for item in self._profiles if item["id"] == identifier), None)
        if chosen is None:
            raise ValueError("界面自检客户不存在。")
        self._customer_id = identifier
        self._surface_mode = "auto"
        self._voice, self._style = chosen["voice_enabled"], chosen["voice_style"]
        self._voice_id, self._gain_db = chosen["voice_id"], chosen["voice_gain_db"]
        return self.current_customer()

    def cleanup_deleted_customers(self) -> dict[str, Any]:
        return {"cleanup_complete": True, "pending_directories": [], "error": None}

    def delete_customer(self, identifier: str) -> dict[str, Any]:
        chosen = next((item for item in self._profiles if item["id"] == identifier), None)
        if chosen is None:
            raise ValueError("界面自检客户不存在。")
        self._profiles = [item for item in self._profiles if item["id"] != identifier]
        if chosen.get("legacy"):
            self._profile_sequence += 1
            self._profiles.append({"id": "smoke-default-" + str(self._profile_sequence), "nickname": "原有用户",
                                   "address": "哥哥", "legacy": True, "voice_enabled": True,
                                   "voice_style": "friendly", "voice_id": None, "voice_gain_db": DEFAULT_VOICE_GAIN_DB})
        if self._customer_id == identifier:
            self.select_customer(next(item["id"] for item in self._profiles if item.get("legacy")))
        return {"deleted_customer_id": identifier, "current": self.current_customer(),
                "cleanup_complete": True, "error": None, "pending_directory": None}


    def snapshot(self) -> dict[str, Any]:
        return {"game_id": self.selected_game, "game_label": GAME_LABELS[self.selected_game],
                "status": "live" if self.is_running else "idle", "phase": "live" if self.is_running else "idle",
                "running": bool(self.is_running), "connected": False, "voice_enabled": self._voice,
                "subtitle_enabled": self._subtitle_enabled,
                "brake_cues_enabled": self._brake_cues_enabled,
                "beginner_brake_cues": self._beginner_brake_cues,
                "voice_style": self._style, "voice_id": self._voice_id, "voice_gain_db": self._gain_db,
                "surface_mode": self._surface_mode, "surface": "unknown", "surface_source": "unknown",
                "customer_id": self._customer_id, "customer_nickname": self.current_customer()["nickname"],
                "saved_laps": 0, "pending_laps": 0, "failed_laps": 0,
                "save_status": "idle", "save_error": None,
                "last_message": "界面自检：未连接游戏，未启用真实声音。"}

    def select_game(self, game_id: str) -> None:
        if game_id != self.selected_game:
            self._surface_mode = "auto"
        self.selected_game = game_id

    def start(self) -> None:
        self.is_running = True

    def stop(self) -> None:
        self.is_running = False
        self._surface_mode = "auto"

    def close(self, timeout: float = 6) -> bool:
        return True

    def set_voice_enabled(self, enabled: bool) -> None:
        self._voice = enabled
        self._remember_voice()

    def set_subtitle_enabled(self, enabled: bool) -> None:
        self._subtitle_enabled = enabled

    def set_brake_cues_enabled(self, enabled: bool) -> None:
        self._brake_cues_enabled = enabled
        self._beginner_brake_cues = False

    def set_beginner_brake_cues(self, enabled: bool) -> None:
        self._beginner_brake_cues = enabled
        self._brake_cues_enabled = enabled

    def set_voice_style(self, style: str) -> None:
        self._style = style
        self._remember_voice()

    def apply_voice(self, style: str, voice_id: str | None, gain_db: int | None = None) -> None:
        self._style, self._voice_id = style, voice_id
        if gain_db is not None:
            self._gain_db = gain_db
        self._remember_voice()

    def set_surface_mode(self, mode: str) -> None:
        self._surface_mode = mode

    def get_laps(self) -> list:
        return []

    def get_history(self, **options) -> dict[str, Any]:
        return {**self.snapshot(), "data_directory": "界面自检，不读取实际客户数据",
                "laps": [], "bests": [], "reports": []}

    def request_fragment(self, **options) -> dict[str, Any]:
        raise ValueError("界面自检不连接游戏，没有当前圈片段。")

    def export_lap(self, lap_id: int, **options) -> dict[str, Any]:
        raise ValueError("界面自检没有真实圈记录。")

    def read_history_report(self, path: str, **options) -> tuple[Path, str]:
        raise ValueError("界面自检没有真实历史报告。")



    def test_voice(self, style: str | None = None, voice_id: str | None = None,
                   gain_db: int | None = None, *, preview_control=None) -> int:
        return 0


def _run_application(args: argparse.Namespace, controller: Any) -> int:
    from race_viewer import RaceViewer

    race_viewer = RaceViewer(PROJECT_DIR)
    try:
        return _run_desktop(args, controller, race_viewer)
    finally:
        race_viewer.close()


def _run_desktop(args: argparse.Namespace, controller: Any, race_viewer: Any) -> int:
    if args.native or args.smoke_screenshot:
        from desktop_win32 import run_native
        return run_native(controller, smoke_test=args.smoke_test, screenshot_path=args.smoke_screenshot,
                          race_viewer=race_viewer)
    if tk is None:
        if getattr(sys, "frozen", False):
            raise RuntimeError("安装包缺少原界面所需的 tkinter，请重新打包并包含 Tcl/Tk 资源。")
        from desktop_win32 import run_native
        return run_native(controller, smoke_test=args.smoke_test, race_viewer=race_viewer)
    if getattr(sys, "frozen", False):
        # Some Tcl 8.6 builds fail to open absolute paths containing Unicode.
        # Launchers use the EXE directory as cwd, so bundled resources can use
        # short relative paths without depending on the installation drive.
        resources = Path(sys._MEIPASS)
        for variable, folder in (("TCL_LIBRARY", "_tcl_data"), ("TK_LIBRARY", "_tk_data")):
            os.environ[variable] = Path(os.path.relpath(resources / folder, Path.cwd())).as_posix()
    try:
        root = tk.Tk()
    except tk.TclError as exc:
        if getattr(sys, "frozen", False):
            raise RuntimeError("原界面启动失败，请检查安装包中的 Tcl/Tk 资源；程序不会自动切换界面。") from exc
        LOGGER.warning("Tk unavailable; using native desktop", exc_info=True)
        print("Tk 窗口不可用，切换 Windows 原生界面。")
        from desktop_win32 import run_native
        return run_native(controller, smoke_test=args.smoke_test, race_viewer=race_viewer)
    app = DesktopApp(root, controller, race_viewer=race_viewer)
    if args.smoke_test:
        root.after(700, app.request_close)
    try:
        root.mainloop()
    except KeyboardInterrupt:
        if not app._destroyed:
            if app._race_page is not None:
                app._race_page.close()
            app._cancel_voice_preview()
            root.destroy()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="本地轻量赛车语音教练界面")
    parser.add_argument("--smoke-test", action="store_true", help="仅检查窗口，自动退出；不连接游戏、不播放音频")
    parser.add_argument("--native", action="store_true", help="使用 Windows 原生轻量界面")
    parser.add_argument("--smoke-screenshot", help="自检时仅保存本程序窗口截图到项目内 PNG")
    args = parser.parse_args(argv)
    if args.smoke_screenshot and not args.smoke_test:
        parser.error("--smoke-screenshot 只能与 --smoke-test 一起使用")
    controller: Any = None
    service: Any = None
    try:
        if args.smoke_test:
            controller = _SmokeController()
        else:
            try:
                from diagnostics import DiagnosticsService
                service = DiagnosticsService()
            except Exception:
                LOGGER.warning("Local diagnostics could not start; desktop remains available", exc_info=True)
            from app_controller import SessionController
            controller = SessionController(diagnostics=service)
        return _run_application(args, controller)
    except Exception:
        LOGGER.exception("Desktop startup or application failed")
        raise
    finally:
        if controller is not None:
            try:
                controller.stop()
            except Exception:
                LOGGER.exception("Desktop controller stop during cleanup failed")
            try:
                controller.close(timeout=6)
            except Exception:
                LOGGER.exception("Desktop controller cleanup failed")
            close_subtitles = getattr(controller, "close_subtitles", None)
            if callable(close_subtitles):
                close_subtitles()
        if service is not None:
            service.close()


if __name__ == "__main__":
    raise SystemExit(main())
