# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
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
import webbrowser

from local_voice_pack import MODEL_ROOT, VOICE_DOWNLOADS, import_voice_pack, is_natural_voice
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
    from tkinter import filedialog, messagebox, simpledialog, ttk
except ImportError:
    # Keep source-only fallback support; a frozen release must retain the tested Tk UI.
    tk = filedialog = messagebox = ttk = None

from runtime_paths import app_root
from customer_profiles import DEFAULT_VOICE_GAIN_DB, VOICE_GAIN_DB_CHOICES, validate_customer_text

PROJECT_DIR = app_root()
REFRESH_MS = 500
GAME_LABELS = {"iracing": "iRacing", "ac": "Assetto Corsa"}
STATUS_LABELS = {
    "idle": "尚未连接", "stopped": "已停止", "waiting": "等待游戏",
    "connecting": "正在连接", "connected": "已连接", "recording": "正在记录完整圈",
    "stopping": "正在停止", "error": "发生错误", "starting": "正在准备",
    "live": "已连接 · 正在采集", "paused": "已连接 · 采集暂停",
    "waiting_game": "等待游戏遥测", "waiting_session": "等待进入驾驶会话",
    "waiting_line": "已连接 · 等待有效过线", "pit": "已连接 · 维修区",
    "replay": "已连接 · 回放中", "unsupported": "游戏版本不支持",
}
CSV_IMPORT_HINT = "仅导入本软件导出的当前游戏完整遥测 CSV；无需配套文件；跨游戏不可混用，对比需匹配车型和布局。"
REFERENCE_MANAGER_HINT = "这里管理 CSV / 平台导入的参考圈；个人历史圈仍从原复盘入口查看。"
SURFACE_MODES = {"dry": "干地", "wet": "湿地"}
SURFACE_LABELS = {"dry": "干地", "wet": "湿地", "unknown": "未知"}
SURFACE_HINT = "赛前核对干湿地。选择会随客户保存，圈中改选从下一有效圈生效。"
AUTO_VOICE_LABEL = "自动中文（默认慧慧）"
DEFAULT_VOICE_HINT = "中文推荐慧慧 / Tracy"
LOGGER = logging.getLogger(__name__)
DIAGNOSTICS_UNAVAILABLE = "当前自检未启用诊断。"
GARAGE61_MAPPING_FIELDS = (
    ("elapsed_time", "圈内时间", ("s", "ms")),
    ("distance_pct", "圈距离比例", ("fraction", "percent", "m")),
    ("speed", "速度", ("km/h", "m/s")),
    ("throttle", "油门", ("fraction", "percent")),
    ("brake", "刹车", ("fraction", "percent")),
    ("steering", "方向盘", ("rad", "deg")),
)


def validate_garage61_mapping(columns: dict[str, str], units: dict[str, str], headers: list[str],
                              track_length_m: float | None = None) -> None:
    for key, label, choices in GARAGE61_MAPPING_FIELDS:
        if columns.get(key) not in headers:
            raise ValueError("请为“" + label + "”选择 CSV 列。")
        if units.get(key) not in choices:
            raise ValueError("请确认“" + label + "”的原始单位。")
    if len(set(columns.values())) != len(GARAGE61_MAPPING_FIELDS):
        raise ValueError("每个遥测通道需要选择不同的 CSV 列。")
    if units.get("distance_pct") == "m" and (track_length_m is None or not math.isfinite(track_length_m) or track_length_m <= 0):
        raise ValueError("距离列为米时，请填写已核实的赛道长度（米）。")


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


def garage61_status_text(value: dict[str, Any]) -> str:
    configured = bool(value.get("configured"))
    message = value.get("message") or value.get("detail") or value.get("status") or ""
    return ("已配置本机凭证" if configured else "尚未配置本机凭证") + ("；" + str(message) if message else "")


def garage61_numeric_id(value: str, label: str) -> int:
    raw = value.split(" | ", 1)[0].strip()
    if not raw.isdecimal() or int(raw) < 1:
        raise ValueError(label + "必须为 Garage 61 的正整数 ID，可从目录选择。")
    return int(raw)


def garage61_catalog_labels(records: list[dict[str, Any]]) -> list[str]:
    return [f"{item.get('id')} | {item.get('name') or item.get('display_name') or item.get('model') or item.get('id')}"
            + (" / " + str(item['variant']) if item.get('variant') else "") for item in records]


def garage61_context_changed(expected: dict[str, Any], current: dict[str, Any]) -> bool:
    """Compare known session identifiers without guessing from similar names."""
    return any(expected.get(key) not in (None, "") and current.get(key) not in (None, "")
               and expected[key] != current[key]
               for key in ("session_id", "car_model", "track_name", "iracing_car_id", "iracing_track_id"))


def ensure_garage61_panel_context(expected: dict[str, Any], current: dict[str, Any],
                                  car: str | None = None, track: str | None = None) -> None:
    ensure_game_context(expected.get("game_id", "iracing"), current.get("game_id", "iracing"))
    if not current.get("connected"):
        return  # Offline imports deliberately allow explicit local identifiers.
    if garage61_context_changed(expected, current) or any(
            entered and current.get(key) and entered != current[key]
            for entered, key in ((car, "car_model"), (track, "track_name"))):
        raise ValueError("当前 iRacing 会话、车型或赛道布局已变化，或本地标识不符；请关闭并重新打开 Garage 61 窗口。")


def garage61_catalog_view(value: dict[str, Any], current: dict[str, Any]) -> dict[str, Any]:
    """One selection policy for Tk and Win32; IDs must exist in the returned catalog."""
    selection = value.get("selection") or {}
    result: dict[str, Any] = {key: garage61_catalog_labels(value.get(key) or []) for key in ("cars", "tracks")}
    result["stale"] = bool(current.get("connected") and garage61_context_changed(value.get("identity") or {}, current))
    for field, key in (("car", "cars"), ("track", "tracks")):
        chosen = selection.get(field + "_label")
        if chosen not in result[key]:
            chosen = next((label for label in result[key]
                           if label.split(" | ", 1)[0] == str(selection.get(field + "_id"))), "")
        result[field + "_label"] = "" if result["stale"] else chosen
    count = f"目录已读取：{len(result['cars'])} 个车型、{len(result['tracks'])} 个赛道 / 布局。"
    if result["stale"]:
        detail = "读取期间 iRacing 会话、车型或布局已变化；已清除旧选择和圈结果，请重新读取目录。"
    else:
        detail = str(selection.get("message") or value.get("message") or "")
        if not result["car_label"] or not result["track_label"]:
            detail += " 请从目录选择未匹配的车型和具体布局，或填写平台数字 ID。"
    result["message"] = count + " " + detail.strip()
    return result


def garage61_query_ids(car: str, track: str, *, busy: bool = False) -> tuple[int, int]:
    if busy:
        raise ValueError("正在读取 Garage 61 数据，请等待目录加载完成后再查询。")
    try:
        return garage61_numeric_id(car, "车型 ID"), garage61_numeric_id(track, "赛道 ID")
    except ValueError:
        raise ValueError("请等待目录加载完成，并选择车型及具体赛道布局；也可填写两个有效的平台数字 ID。") from None


def garage61_laps_text(records: list[dict[str, Any]]) -> str:
    if not records:
        return "没有返回可访问的圈。平台访问权限或查询条件可能限制结果。"
    return "\n\n".join(f"ID {item.get('id')} | {format_lap_time(item.get('lap_time', item.get('lapTime')))} | "
                         f"{'有效圈' if item.get('clean') else '有效性待核对'}" for item in records)


def garage61_identity_text(source: dict[str, Any] | None, car: str | None, track: str | None) -> str:
    source = source or {}
    source_car, source_track = source.get("car") or {}, source.get("track") or {}
    if isinstance(source_car, dict):
        source_car = source_car.get("name") or source_car.get("id")
    if isinstance(source_track, dict):
        source_track = str(source_track.get("name") or source_track.get("id") or "") + (" / " + str(source_track["variant"]) if source_track.get("variant") else "")
    return (f"平台车型：{source_car or source.get('car_model') or '尚未读取'}\n"
            f"平台赛道 / 布局：{source_track or source.get('track_name') or '尚未读取'}\n"
            f"本地车型：{car or '使用当前已连接会话标识'}\n"
            f"本地赛道 / 布局：{track or '使用当前已连接会话标识'}")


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
               "将删除该客户的 iRacing 和 AC 圈记录、CSV／JSON、参考圈、练习片段、复盘报告"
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
    def __init__(self, root: tk.Tk, controller: Any) -> None:
        self.root, self.controller = root, controller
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
        self._game_buttons: dict[str, ttk.Button] = {}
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
        root.title("本地赛车语音教练 · V1.3 · iRacing / Assetto Corsa")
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
        page = ttk.Frame(root, padding=14)
        page.pack(fill="both", expand=True)
        page.columnconfigure(0, weight=1)
        ttk.Label(page, text="本地赛车语音教练", style="Title.TLabel").grid(row=0, column=0, sticky="w")
        ttk.Label(page, text="轻量运行 · 本地记录与参考 · 中文语音", style="Hint.TLabel").grid(
            row=1, column=0, sticky="w", pady=(2, 6))
        ttk.Label(page, textvariable=self._vars["customer"], style="Hint.TLabel", wraplength=240).grid(
            row=1, column=0, sticky="e", pady=(2, 6))

        game_bar = ttk.Frame(page)
        game_bar.grid(row=2, column=0, sticky="ew")
        for game_id, label in GAME_LABELS.items():
            button = self._button(game_bar, label, lambda identifier=game_id: self._select_game(identifier))
            button.pack(side="left", padx=(0, 8))
            self._game_buttons[game_id] = button
        self._start_button = self._button(game_bar, "开始连接", self._start)
        self._start_button.pack(side="left", padx=(16, 8))
        self._stop_button = self._button(game_bar, "停止教练", self._stop)
        self._stop_button.pack(side="left")
        self._customer_button = self._button(game_bar, "客户中心", self._customers)
        self._customer_button.pack(side="right")
        ttk.Label(page, text="切换游戏前，请先退出当前游戏。一次只连接一款游戏。", style="Hint.TLabel").grid(
            row=3, column=0, sticky="w", pady=(4, 6))

        state = ttk.LabelFrame(page, text="连接与车辆", padding=6)
        state.grid(row=4, column=0, sticky="ew")
        state.columnconfigure(1, weight=1)
        state.columnconfigure(3, weight=1)
        for row, (a, b) in enumerate((("game", "status"), ("track", "car"))):
            for column, key in ((0, a), (2, b)):
                title = {"game": "当前游戏", "status": "连接状态", "track": "赛道 / 布局", "car": "车型"}[key]
                ttk.Label(state, text=title + "：", style="Hint.TLabel").grid(row=row, column=column, sticky="w", padx=(0, 8), pady=2)
                ttk.Label(state, textvariable=self._vars[key], wraplength=290).grid(row=row, column=column + 1, sticky="w")

        ttk.Button(
            state, text="修改显示名称", command=self._rename_current_identity
        ).grid(row=3, column=3, sticky="e")        
        ttk.Label(state, text="路面：").grid(row=2, column=0, sticky="w", pady=3)
        surface_controls = ttk.Frame(state)
        surface_controls.grid(row=2, column=1, columnspan=3, sticky="ew", pady=3)
        self._surface_box = ttk.Combobox(surface_controls, textvariable=self.surface_mode, state="readonly",
                                         width=9, values=tuple(SURFACE_MODES.values()))
        self._surface_box.pack(side="left")
        self._surface_box.bind("<<ComboboxSelected>>", self._surface_changed)
        ttk.Label(surface_controls, textvariable=self._vars["surface"]).pack(side="left", padx=(10, 0))
        ttk.Label(state, text=SURFACE_HINT, style="Hint.TLabel").grid(
            row=3, column=1, columnspan=3, sticky="w")

        times = ttk.LabelFrame(page, text="圈速", padding=6)
        times.grid(row=5, column=0, sticky="ew", pady=6)
        for column, (key, title) in enumerate((("current", "游戏圈内计时"), ("last", "上一有效圈"), ("best", "个人最佳"))):
            times.columnconfigure(column, weight=1)
            label_options = {"textvariable": self._vars["timer_label"]} if key == "current" else {"text": title}
            ttk.Label(times, **label_options, style="Hint.TLabel").grid(row=0, column=column, sticky="w", padx=8)
            ttk.Label(times, textvariable=self._vars[key], style="Number.TLabel").grid(row=1, column=column, sticky="w", padx=8, pady=(2, 4))
        ttk.Label(times, text="当前圈：").grid(row=2, column=0, sticky="w", padx=8)
        ttk.Label(times, textvariable=self._vars["lap"]).grid(row=2, column=0, sticky="e", padx=35)
        ttk.Label(times, text="参考圈：").grid(row=2, column=1, sticky="w", padx=8)
        ttk.Label(times, textvariable=self._vars["reference"]).grid(row=2, column=1, sticky="e", padx=30)
        ttk.Label(times, textvariable=self._vars["source"], style="Hint.TLabel", wraplength=270).grid(row=2, column=2, sticky="w", padx=8)
        ttk.Label(times, text="教练有效圈：", style="Hint.TLabel").grid(row=3, column=0, sticky="w", padx=8, pady=(4, 0))
        ttk.Label(times, textvariable=self._vars["recording"]).grid(row=3, column=1, columnspan=2, sticky="w", pady=(4, 0))
        ttk.Label(times, text="本次存储：", style="Hint.TLabel").grid(row=4, column=0, sticky="w", padx=8, pady=(3, 0))
        ttk.Label(times, textvariable=self._vars["save"], style="Hint.TLabel", wraplength=650).grid(
            row=4, column=1, columnspan=2, sticky="w", pady=(3, 0))

        voice = ttk.Frame(page)
        voice.grid(row=6, column=0, sticky="ew", pady=(0, 4))
        self._voice_enabled_checkbox = ttk.Checkbutton(voice, text="开启语音", variable=self.voice_enabled,
                                                      command=self._voice_changed)
        self._voice_enabled_checkbox.pack(side="left")
        ttk.Checkbutton(voice, text="游戏顶部字幕", variable=self.subtitle_enabled,
                        command=self._subtitle_changed).pack(side="left", padx=(12, 0))
        self._beginner_brake_checkbox = ttk.Checkbutton(
            voice, text="新手", variable=self.beginner_brake_cues,
            command=self._beginner_brake_changed)
        self._beginner_brake_checkbox.pack(side="left", padx=(12, 0))

        self._brake_cues_checkbox = ttk.Checkbutton(
            voice, text="进阶", variable=self.brake_cues_enabled,
            command=self._brake_cues_changed)
        self._brake_cues_checkbox.pack(side="left", padx=(12, 0))
        ttk.Label(voice, textvariable=self._vars["voice_apply_status"], style="Hint.TLabel",
                  wraplength=490).pack(side="left", padx=12)
        actions = ttk.Frame(page)
        actions.grid(row=7, column=0, sticky="ew")
        self._diagnostics_button = self._button(actions, "日志与设备", self._diagnostics)
        self._diagnostics_button.pack(side="left")
        ttk.Label(actions, text="客户、声音、参考和历史记录请在客户中心操作。", style="Hint.TLabel").pack(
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
        self._build_customer_center()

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
        for name in ("客户档案", "声音设置", "参考圈", "成绩与复盘"):
            page = ttk.Frame(notebook, padding=8)
            notebook.add(page, text=name)
            pages[name] = page
        self._center = {"window": window, "notebook": notebook, "pages": pages,
                        "containers": containers, "loaded": {}, "visible": False,
                        "context": None, "identity": identity}
        for name in ("客户档案", "参考圈", "成绩与复盘"):
            page = pages[name]
            toolbar = ttk.Frame(page)
            toolbar.pack(fill="x", pady=(0, 6))
            self._button(toolbar, "刷新" + name, lambda key=name: self._load_center_page(key, force=True)).pack(side="left")
            explanation = {"客户档案": "新建独立客户、改名或选择使用；删除包括该客户关联记录。",
                           "参考圈": "导入完整圈或管理启停；仅复盘与实时参考资格不同。",
                           "成绩与复盘": "已保存完整圈直接显示在「历史圈速」表格中。"}[name]
            ttk.Label(toolbar, text=explanation, style="Hint.TLabel", wraplength=600).pack(side="left", padx=10)
            if name == "参考圈":
                actions = ttk.Frame(page)
                actions.pack(fill="x", pady=(0, 6))
                self._button(actions, "导入参考 CSV", self._import_reference).pack(side="left")
                self._garage_button = self._button(actions, "Garage 61", self._garage61)
                self._garage_button.pack(side="left", padx=8)
                ttk.Label(page, text=CSV_IMPORT_HINT, style="Hint.TLabel", wraplength=760).pack(fill="x", pady=(0, 4))
                ttk.Label(page, text="Garage 61：打开授权目录、查询和下载窗口；凭证仍属于本设备。",
                          style="Hint.TLabel", wraplength=760).pack(fill="x")
            elif name == "成绩与复盘":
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
        ttk.Label(voice_controls, text="测试 / 应用前先停止教练", style="Hint.TLabel").pack(side="left", padx=4)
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
        ttk.Label(voice, text="声线使用本机有权使用的 Windows SAPI 声音。表达风格影响措辞与播报参数。\n"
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
        key = (state.get("customer_id"), state.get("game_id", "iracing"))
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
            elif name == "参考圈":
                value = self.controller.list_references()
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
            elif name == "参考圈":
                self._reference_window(value, parent=container)
            else:
                self._review_window(value, parent=container)
            self._update_buttons()

        self._task("读取" + name, load, mounted)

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

    def _select_game(self, game_id: str) -> None:
        self._task("切换到 " + GAME_LABELS[game_id], lambda: self.controller.select_game(game_id))

    def _start(self) -> None:
        state = self.controller.snapshot()
        if state.get("running"):
            return
        if self.tasks.busy or self._closing:
            self._vars["task"].set("请等待当前操作完成。")
            return
        self._stop_requested = False
        self._sync_voice_draft(state)
        pending = self._voice_draft_pending()
        notice = "使用已应用的声音、表达风格和增强；未应用的选择仍保留。"
        callback = (lambda _: self._vars["task"].set(operation_result_message("开始连接") + notice)) if pending else None
        self._task("开始连接", self.controller.start, callback)
        if pending:
            self._vars["task"].set("开始连接…" + notice)

    def _open_voice_downloads(self) -> None:
        window = self._center["window"]
        if not messagebox.askokcancel(
            "下载微软离线声线",
            "确定后在浏览器打开声线列表。下载微软签名的 x64 MSIX 文件，"
            "再回到此页点「导入微软离线声线」。",
            parent=window,
        ):
            return
        try:
            if not webbrowser.open(VOICE_DOWNLOADS, new=2):
                raise RuntimeError("系统未能打开浏览器。")
        except Exception as exc:
            self._show_error(exc, parent=window)

    def _import_natural_voice(self) -> None:
        if not self._voice_edit_allowed("导入微软离线声线"):
            return
        window = self._center["window"]
        filename = filedialog.askopenfilename(
            parent=window, title="选择微软离线声线 MSIX", filetypes=(("微软声线", "*.msix"),))
        window.lift()
        if filename:
            def complete(name: str) -> None:
                if self._center["visible"]:
                    messagebox.showinfo(
                        "导入完成", f"{name} 已保存。关闭并重开教练后可在声音下拉框选用。", parent=window)

            self._task("导入微软离线声线", lambda: import_voice_pack(Path(filename)),
                       complete)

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

    def _beginner_brake_changed(self) -> None:
        try:
            self.controller.set_beginner_brake_cues(self.beginner_brake_cues.get())
            self.brake_cues_enabled.set(False)
        except Exception as exc:
            self.beginner_brake_cues.set(bool(self.controller.snapshot().get("beginner_brake_cues")))
            self._show_error(exc)

    def _brake_cues_changed(self) -> None:
        try:
            self.controller.set_brake_cues_enabled(self.brake_cues_enabled.get())
            self.beginner_brake_cues.set(False)
        except Exception as exc:
            state = self.controller.snapshot()
            self.brake_cues_enabled.set(bool(state.get("brake_cues_enabled")) and
                                        not bool(state.get("beginner_brake_cues")))
            self._show_error(exc)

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
            self._vars["task"].set(operation_result_message(result.name, result.error))
            if result.name == "测试女声" and self._voice_preview is not None:
                if self._voice_preview.cancelled and result.error is None:
                    self._vars["task"].set("已结束试听。")
                self._voice_preview = None
            if result.error is not None:
                if result.name == "关闭教练":
                    self._closing = False
                    self._close_started = False
                parent = self._center["window"] if result.name == "导入微软离线声线" and self._center["visible"] else None
                self._show_error(result.error, parent=parent)
            elif result.callback is not None and (not self._closing or result.name == "关闭教练"):
                try:
                    result.callback(result.value)
                except Exception as exc:
                    self._vars["task"].set(operation_result_message(result.name, exc))
                    self._show_error(exc)
        if self._destroyed:
            return
        try:
            state = self.controller.snapshot()
            game_id = state.get("game_id", "iracing")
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
            self._vars["message"].set(status_message(state))
            if state.get("error"):
                self._vars["error"].set(str(state["error"]))
            self.voice_enabled.set(bool(state.get("voice_enabled", True)))
            self.subtitle_enabled.set(bool(state.get("subtitle_enabled", False)))
            beginner = bool(state.get("beginner_brake_cues", False))
            self.beginner_brake_cues.set(beginner)
            self.brake_cues_enabled.set(bool(state.get("brake_cues_enabled", False)) and not beginner)
            self._sync_voice_draft(state)
            self._sync_customer_center(state)
            surface_mode = SURFACE_MODES.get(state.get("surface_mode"), "")
            if self.surface_mode.get() != surface_mode:
                self.surface_mode.set(surface_mode)
            self._vars["surface"].set(surface_status_text(state))
            for identifier, button in self._game_buttons.items():
                button.configure(text=("✓ " if identifier == game_id else "") + GAME_LABELS[identifier])
        except Exception as exc:
            LOGGER.exception("Desktop status refresh failed")
            self._vars["error"].set("状态读取失败：" + str(exc))
        if self._closing and not self.tasks.busy and not self._close_started:
            self._close_started = True
            self.tasks.submit("关闭教练", lambda: self.controller.close(timeout=6.0), self._finish_close)
        self._update_buttons()
        self._render_messages()
        self._after_id = self.root.after(REFRESH_MS, self._refresh)

    def _update_buttons(self) -> None:
        enabled = not self.tasks.busy and not self._closing
        self._buttons = [button for button in self._buttons if button.winfo_exists()]
        for button in self._buttons:
            button.configure(state="normal" if enabled else "disabled")
        running = bool(self._last_snapshot.get("running"))
        self._start_button.configure(state="normal" if enabled and not running else "disabled")
        if hasattr(self, "_beginner_brake_checkbox"):
            self._beginner_brake_checkbox.configure(state="normal" if enabled and not running else "disabled")
        if hasattr(self, "_brake_cues_checkbox"):
            self._brake_cues_checkbox.configure(state="normal" if enabled and not running else "disabled")
        self._stop_button.configure(state="normal" if running and not self._closing and not self._stop_requested else "disabled")
        self._surface_box.configure(state="disabled" if self._closing or self._stop_requested
                                    or self._last_snapshot.get("phase") == "stopping" else "readonly")
        fragment_button = getattr(self, "_fragment_button", None)
        if fragment_button is not None:
            fragment_button.configure(state="normal" if enabled and running and not self._stop_requested
                                      and self._last_snapshot.get("phase") not in ("starting", "stopping", "error") else "disabled")
        voice_tasks = getattr(self, "_voice_tasks", None)
        voice_ready = enabled and not running and not (voice_tasks is not None and voice_tasks.busy)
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
                delete_button.configure(state="normal" if can_delete else "disabled")
        self._garage_button.configure(state="normal" if enabled and self._last_snapshot.get("game_id", "iracing") == "iracing" else "disabled")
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
        panel: dict[str, Any] = {"window": window, "buttons": [], "mode": "edit"}
        self._customer_panel = panel
        selected, nickname, address = tk.StringVar(), tk.StringVar(), tk.StringVar()
        status = tk.StringVar()
        field_errors = {key: tk.StringVar() for key in ("nickname", "address")}
        panel.update(nickname=nickname, address=address, selected=selected, field_errors=field_errors, status=status)
        ttk.Label(frame, text="客户档案仅保存在本机；每位客户分别保存个人圈和参考圈。",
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

        def form_context() -> dict[str, Any]:
            expected = {"customer_id": panel.get("customer_id"), "game_id": panel.get("game_id")}
            ensure_record_context(expected, self.controller.snapshot())
            if not alive():
                raise ValueError("客户页面已关闭，请重新打开。")
            if self._closing or self.controller.snapshot().get("running"):
                raise ValueError("请先停止教练，再新建、编辑或切换客户档案。")
            return expected

        def use() -> None:
            try:
                expected = form_context()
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
                form_context()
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
                expected = form_context()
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
                if not messagebox.askyesno("永久删除客户档案", customer_deletion_prompt(target),
                                         parent=window, default="no", icon="warning"):
                    return
                state = deletion_idle(check_busy=True)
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

    def _import_reference(self) -> None:
        if self._closing or self.tasks.busy:
            return
        folder = local_path("imports")
        folder.mkdir(exist_ok=True)
        state = self.controller.snapshot()
        expected = {key: state.get(key) for key in ("customer_id", "game_id")}
        game_label = GAME_LABELS.get(state.get("game_id", "iracing"), "当前游戏")
        csv_name = filedialog.askopenfilename(parent=self.root, title=f"选择本软件导出的 {game_label} 完整遥测 CSV（单文件）", initialdir=str(folder),
                                               filetypes=(("遥测 CSV", "*.csv"), ("所有文件", "*.*")))
        if not csv_name:
            return
        try:
            csv_path = local_path(csv_name)
            ensure_record_context(expected, self.controller.snapshot())
        except ValueError as exc:
            self._show_error(exc)
            return

        def success(record: dict[str, Any]) -> None:
            ensure_record_context(expected, self.controller.snapshot())
            self._vars["task"].set(f"已导入 {record.get('id')}，状态 {record.get('status')}，来源 {record.get('source_name')}。")
            messagebox.showinfo("导入完成", self._vars["task"].get(), parent=self.root)
            if getattr(self, "_center", None):
                self._load_center_page("参考圈", force=True)

        def import_current() -> dict[str, Any]:
            ensure_record_context(expected, self.controller.snapshot())
            return self.controller.import_reference(csv_path, expected_customer_id=expected["customer_id"],
                                                     expected_game_id=expected["game_id"])

        self._task("导入参考圈", import_current, success)

    def _list_references(self) -> None:
        if getattr(self, "_center", None) is not None:
            self._open_customer_center()
            self._center["notebook"].select(self._center["pages"]["参考圈"])
            self._load_center_page("参考圈", force=True)
            return
        self._task("读取参考圈管理", self.controller.list_references, self._reference_window)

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

    def _reference_window(self, records: list[dict[str, Any]], *, parent: Any = None) -> None:
        snapshot = self.controller.snapshot()
        expected = {key: snapshot.get(key) for key in ("customer_id", "game_id")}
        window = tk.Toplevel(self.root) if parent is None else parent
        if parent is None:
            self._data_windows.append(window)
            window.title("参考圈管理")
            window.geometry("940x420")
        frame = ttk.Frame(window, padding=10)
        frame.pack(fill="both", expand=True)
        ttk.Label(frame, text=REFERENCE_MANAGER_HINT, style="Hint.TLabel", wraplength=760).pack(anchor="w", pady=(0, 8))
        columns = ("id", "time", "source", "track", "car", "surface", "status")
        table = ttk.Treeview(frame, columns=columns, show="headings", selectmode="browse", height=7)
        for column, label, width in (("id", "ID", 95), ("time", "圈速", 90), ("source", "来源", 180),
                                     ("track", "赛道 / 布局", 185), ("car", "车型", 130), ("surface", "路面", 70),
                                     ("status", "状态", 100)):
            table.heading(column, text=label)
            table.column(column, width=width, minwidth=55)
        table.pack(fill="both", expand=True)
        rows = {}
        for record in records:
            identifier = str(record["id"])
            table.insert("", "end", values=(identifier, format_lap_time(record.get("lap_time")),
                                             record.get("source_name"), record.get("track_name"), record.get("car_model"),
                                             surface_label(record.get("surface")), record.get("status")))
            rows[identifier] = dict(record)
        if parent is not None and getattr(self, "_center", None):
            self._center["reference_table"] = table
        ttk.Label(frame, text="review_only：仅用于复盘；active：允许参与实时筛选，仍须现场条件匹配。",
                  style="Hint.TLabel", wraplength=760).pack(anchor="w", pady=7)

        def valid() -> None:
            ensure_record_context(expected, self.controller.snapshot())
            if not frame.winfo_exists():
                raise ValueError("参考页面已关闭，请重新打开。")

        def change(enable: bool) -> None:
            try:
                valid()
                selected = table.selection()
                if not selected:
                    raise ValueError("请先选择一个参考圈。")
                item = selected[0]
                identifier = str(table.item(item, "values")[0])
                record = rows[identifier]
                surface = None
                if enable:
                    if record.get("status") == "review_only" and record.get("surface") not in ("dry", "wet"):
                        surface = self._choose_surface(window, "确认参考圈路面",
                                                       "请选择这条参考圈实际使用的路面。")
                        if surface is None:
                            return
                    if not messagebox.askyesno(
                            "确认可比条件", "已核对车型 / 布局及路面条件可比，允许作为实时参考？", parent=window):
                        return
                valid()
            except ValueError as exc:
                self._show_error(exc)
                return

            def work():
                ensure_record_context(expected, self.controller.snapshot())
                context = {"expected_customer_id": expected["customer_id"], "expected_game_id": expected["game_id"]}
                if enable:
                    return self.controller.enable_reference(identifier, surface=surface, **context)
                return self.controller.disable_reference(identifier, **context)

            def success(found: Any) -> None:
                valid()
                if not found:
                    raise ValueError("参考圈已不存在。")
                record["status"] = "active" if enable else "review_only"
                if surface is not None:
                    record["surface"] = surface
                values = table.item(item, "values")
                table.item(item, values=(*values[:-2], surface_label(record.get("surface")), record["status"]))
                self._vars["task"].set(("已启用 " if enable else "已停用 ") + identifier
                                       + "；后台刷新候选后，在有效圈边界按现场匹配条件应用。")

            self._task(("启用 " if enable else "停用 ") + identifier, work, success)

        actions = ttk.Frame(frame)
        actions.pack(fill="x")
        self._button(actions, "停用所选实时参考", lambda: change(False)).pack(side="left", padx=(0, 8))
        self._button(actions, "校验并启用所选实时参考", lambda: change(True)).pack(side="left")
        ttk.Label(frame, text="停用后保留复盘资格。启用前须确认可比条件；路面未知时可明确标记干地或湿地。",
                  style="Hint.TLabel", wraplength=760).pack(anchor="w", pady=(5, 0))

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
            self._load_center_page("成绩与复盘", force=True)
            return
        self._task("读取客户历史圈与复盘", self.controller.get_history, self._review_window)

    def _review_window(self, history: dict[str, Any], *, parent: Any = None) -> None:
        if isinstance(history, list):  # Preserve source-only callers of the former window helper.
            history = {**self.controller.snapshot(), "laps": history, "bests": [], "reports": []}
        expected = {key: history.get(key) for key in ("customer_id", "game_id")}
        ensure_record_context(expected, self.controller.snapshot())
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
        ttk.Label(frame, text="选择车型和赛道筛选历史圈；按住 Ctrl 在表格中选中两圈，再点「对比曲线」。",
                  style="Hint.TLabel", wraplength=900).grid(row=3, column=0, columnspan=3, sticky="w")
        actions = ttk.Frame(frame)
        actions.grid(row=4, column=0, columnspan=3, sticky="w", pady=7)
        table_frame = ttk.LabelFrame(frame, text="历史圈速（已保存的完整圈）")
        table_frame.grid(row=5, column=0, columnspan=3, sticky="nsew")
        table_frame.columnconfigure(0, weight=1)
        table_frame.rowconfigure(0, weight=1)
        columns = ("id", "time", "best", "date", "surface", "car", "track")
        table = ttk.Treeview(table_frame, columns=columns, show="headings", height=8, selectmode="extended")
        for key, title, width in zip(columns, ("圈 ID", "圈速", "标记", "记录日期", "路面", "车型", "赛道 / 布局"),
                                     (60, 95, 80, 165, 65, 165, 200)):
            table.heading(key, text=title)
            table.column(key, width=width, minwidth=50, stretch=key in ("car", "track"))
        vertical = ttk.Scrollbar(table_frame, orient="vertical", command=table.yview)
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

        def valid() -> None:
            ensure_record_context(expected, self.controller.snapshot())
            if not frame.winfo_exists():
                raise ValueError("历史窗口已关闭，请重新打开。")

        def options() -> dict[str, Any]:
            return {"expected_customer_id": expected["customer_id"], "expected_game_id": expected["game_id"]}

        def filter_label(kind: str, raw: str) -> str:
            display = self._display_name(expected["game_id"], kind, raw)
            return f"{display} [{raw}]" if display != raw else raw

        def show_filtered_laps(_event=None) -> None:
            car = panel["cars"].get(car_value.get())
            track = panel["tracks"].get(track_value.get())
            for item in table.get_children():
                table.delete(item)
            lap_value.set("")
            best_ids = {item["id"] for item in panel["bests"]}
            for lap in reversed(list(panel["laps"].values())):
                if car is not None and lap["car_model"] != car:
                    continue
                if track is not None and lap["track_name"] != track:
                    continue
                display_lap = {
                    **lap,
                    "track_name": self._display_name(expected["game_id"], "track", lap["track_name"]),
                    "car_model": self._display_name(expected["game_id"], "car", lap["car_model"]),
                }
                table.insert("", "end", iid=str(lap["id"]), values=history_lap_values(display_lap, best_ids))

        car_box.bind("<<ComboboxSelected>>", show_filtered_laps)
        track_box.bind("<<ComboboxSelected>>", show_filtered_laps)

        def render(value: dict[str, Any]) -> None:
            valid()
            ensure_record_context(expected, value)
            laps, bests = value.get("laps") or [], value.get("bests") or []
            panel["reports"] = value.get("reports") or []
            panel["laps"] = {str(lap["id"]): lap for lap in laps}
            panel["bests"] = bests
            label.set("当前客户：" + str(value.get("customer_nickname") or "原有用户") + " · "
                      + GAME_LABELS.get(expected["game_id"], str(expected["game_id"])) + "\n数据位置："
                      + str(value.get("data_directory") or "—"))
            panel["cars"] = {"全部车型": None}
            panel["tracks"] = {"全部赛道": None}
            for raw in sorted({lap["car_model"] for lap in laps}):
                label_text = filter_label("car", raw)
                if label_text in panel["cars"]:
                    label_text = f"{label_text} [{raw}]"
                panel["cars"][label_text] = raw
            for raw in sorted({lap["track_name"] for lap in laps}):
                label_text = filter_label("track", raw)
                if label_text in panel["tracks"]:
                    label_text = f"{label_text} [{raw}]"
                panel["tracks"][label_text] = raw
            car_box.configure(values=list(panel["cars"]))
            track_box.configure(values=list(panel["tracks"]))
            if car_value.get() not in panel["cars"]:
                car_value.set("全部车型")
            if track_value.get() not in panel["tracks"]:
                track_value.set("全部赛道")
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
            def work():
                ensure_record_context(expected, self.controller.snapshot())
                value = self.controller.get_history(**options())
                ensure_record_context(expected, value)
                return value
            self._task("刷新当前客户历史", work, render)

        def classify_surface() -> None:
            try:
                valid()
                selected = table.selection()
                if len(selected) != 1:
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
                if not self.controller.classify_lap_surface(number, surface, **options()):
                    raise ValueError("该个人圈已不存在。")
                return self.controller.get_history(**options())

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
                ensure_record_context(expected, self.controller.snapshot())
                return self.controller.export_lap(number, **options())
            def complete(value):
                valid()
                status.set("完整圈已导出为单个 CSV，可直接重新导入。\nCSV：" + str(value["csv"]))
            self._task("导出所选完整圈", work, complete)

        def compare_curves() -> None:
            try:
                valid()
                selected_rows = table.selection()
                if len(selected_rows) > 2:
                    raise ValueError("请只选中要对比的两条历史圈。")
                if len(selected_rows) < 2 and not panel["bests"]:
                    raise ValueError("当前客户和游戏没有干地或湿地的完整成绩。请先跑完一圈，或标记旧圈路面，再刷新历史。")
            except ValueError as exc:
                self._show_error(exc)
                return
            from f14_chart import CurveWindow
            if len(selected_rows) == 2:
                first, second = map(int, sorted(selected_rows, key=table.index))

                def open_comparison(data):
                    if frame.winfo_exists():
                        valid()
                        view = CurveWindow(
                            self.root,
                            comparison=data,
                            display_name=lambda kind, value: self._display_name(
                                expected["game_id"], kind, value
                            ),
                        )
                        self._data_windows.append(view.window)

                self._task("读取所选两圈的曲线", lambda: self.controller.get_lap_curves(
                    selected_lap_ids=(first, second), **options()), open_comparison)
                return

            lap = panel["laps"].get(lap_value.get().strip())
            selected = (lap["track_name"], lap["car_model"], lap["surface"]) if lap else None

            def submit(view, group, reference):
                def complete(data):
                    if view.window.winfo_exists():
                        valid()
                        view.render(data)
                self._task("读取对比曲线", lambda: self.controller.get_lap_curves(group, reference, **options()),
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
        self._button(actions, "导出所选圈 CSV", export).pack(side="left", padx=(0, 8))
        self._button(actions, "标记所选圈路面", classify_surface).pack(side="left", padx=(0, 8))
        self._button(actions, "对比曲线", compare_curves).pack(side="left")
        report_button = ttk.Button(frame, text="打开复盘报告", command=read_existing)
        
        if parent is not None and getattr(self, "_center", None):
            self._center["history_table"] = table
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

    def _garage61(self) -> None:
        if self.controller.snapshot().get("game_id", "iracing") != "iracing":
            self._show_error("Garage 61 仅用于当前 iRacing 数据。")
            return
        existing = getattr(self, "_garage_window", None)
        if existing is not None and existing.winfo_exists():
            existing.lift()
            return
        self._task("读取 Garage 61 配置", self.controller.garage61_status, self._garage61_window)

    def _garage61_window(self, initial: dict[str, Any]) -> None:
        panel_snapshot = dict(self.controller.snapshot())
        game_id = panel_snapshot.get("game_id", "iracing")
        window = tk.Toplevel(self.root)
        self._garage_window = window
        self._data_windows.append(window)
        window.title("Garage 61 · iRacing 授权参考")
        window.geometry("900x670")
        frame = ttk.Frame(window, padding=16)
        frame.pack(fill="both", expand=True)
        frame.columnconfigure(1, weight=1)
        frame.rowconfigure(9, weight=1)
        status = tk.StringVar(value=garage61_status_text(initial))
        token = tk.StringVar()
        queried_laps: dict[str, dict[str, Any]] = {}
        car_id, track_id, lap_id = tk.StringVar(), tk.StringVar(), tk.StringVar()
        local_car = tk.StringVar(value=panel_snapshot.get("car_model") or "")
        local_track = tk.StringVar(value=panel_snapshot.get("track_name") or "")
        ttk.Label(frame, textvariable=status, wraplength=830).grid(row=0, column=0, columnspan=3, sticky="w", pady=(0, 10))
        ttk.Label(frame, text="可选更新凭证：").grid(row=1, column=0, sticky="w")
        ttk.Entry(frame, textvariable=token, show="●").grid(row=1, column=1, columnspan=2, sticky="ew")
        buttons = ttk.Frame(frame)
        buttons.grid(row=2, column=0, columnspan=3, sticky="w", pady=8)

        def guard() -> None:
            ensure_record_context(panel_snapshot, self.controller.snapshot())
            ensure_game_context(game_id, self.controller.snapshot().get("game_id", "iracing"))
            if game_id != "iracing" or not window.winfo_exists():
                raise ValueError("请重新打开当前 iRacing 的 Garage 61 窗口。")

        def clear_laps() -> None:
            queried_laps.clear()
            lap_id.set("")
            output.configure(state="normal")
            output.delete("1.0", "end")
            output.configure(state="disabled")

        def panel_task(name: str, action: Callable[[], Any], callback=None, *,
                       session_context: bool = False, local_identity=None) -> None:
            identity = local_identity if local_identity is not None else (local_car.get().strip(), local_track.get().strip())

            def session_guard() -> None:
                if session_context:
                    ensure_garage61_panel_context(panel_snapshot, self.controller.snapshot(), *identity)

            try:
                guard()
                session_guard()
            except ValueError as exc:
                clear_laps()
                status.set(str(exc))
                return

            context_failure: list[str] = []

            def work() -> Any:
                try:
                    ensure_record_context(panel_snapshot, self.controller.snapshot())
                    ensure_game_context(game_id, self.controller.snapshot().get("game_id", "iracing"))
                    session_guard()
                except ValueError as exc:
                    context_failure.append(str(exc))
                    return None
                return action()

            def done(value: Any) -> None:
                if window.winfo_exists():
                    if context_failure:
                        clear_laps()
                        status.set(context_failure[0])
                        return
                    try:
                        guard()
                        session_guard()
                    except ValueError as exc:
                        clear_laps()
                        status.set(str(exc))
                        return
                    if callback:
                        callback(value)

            self._task(name, work, done)

        def save() -> None:
            secret = token.get().strip()
            if not secret:
                status.set("请填写新凭证；留空会继续使用已配置凭证。")
                return
            token.set("")

            def work() -> dict[str, Any]:
                try:
                    return self.controller.configure_garage61(secret)
                except Exception as exc:
                    raise ValueError(str(exc).replace(secret, "[凭证已隐藏]")) from None

            panel_task("保存 Garage 61 凭证", work, lambda value: status.set(garage61_status_text(value)))

        def clear() -> None:
            def work() -> dict[str, Any]:
                self.controller.clear_garage61()
                return self.controller.garage61_status()
            panel_task("清除 Garage 61 凭证", work, lambda value: status.set(garage61_status_text(value)))

        def checked(value: dict[str, Any]) -> None:
            status.set(str(value.get("message") or "连接检查返回：" + str(value.get("display_name") or value.get("status") or value.get("state") or "已获得账户响应")))
            permissions = value.get("api_permissions")
            if permissions:
                status.set(status.get() + "；权限：" + ", ".join(str(item) for item in permissions))

        self._button(buttons, "保存凭证", save).pack(side="left", padx=(0, 6))
        self._button(buttons, "检查连接 / 权限", lambda: panel_task("检查 Garage 61 权限", self.controller.check_garage61, checked)).pack(side="left", padx=6)
        self._button(buttons, "清除凭证", clear).pack(side="left", padx=6)
        ttk.Label(frame, text="车型 ID / 目录：").grid(row=3, column=0, sticky="w")
        car_choice = ttk.Combobox(frame, textvariable=car_id)
        car_choice.grid(row=3, column=1, sticky="ew", pady=4)
        ttk.Label(frame, text="赛道布局 ID：").grid(row=4, column=0, sticky="w")
        track_choice = ttk.Combobox(frame, textvariable=track_id)
        track_choice.grid(row=4, column=1, sticky="ew", pady=4)

        def catalog(value: dict[str, Any]) -> None:
            view = garage61_catalog_view(value, self.controller.snapshot())
            car_choice.configure(values=view["cars"])
            track_choice.configure(values=view["tracks"])
            car_id.set(view["car_label"])
            track_id.set(view["track_label"])
            clear_laps()
            status.set(view["message"])

        self._button(frame, "读取车型 / 赛道目录", lambda: panel_task("读取 Garage 61 目录", self.controller.garage61_catalog, catalog)).grid(row=3, column=2, rowspan=2, padx=(8, 0))
        ttk.Label(frame, text="本地车型标识：").grid(row=5, column=0, sticky="w")
        ttk.Entry(frame, textvariable=local_car).grid(row=5, column=1, columnspan=2, sticky="ew", pady=4)
        ttk.Label(frame, text="本地赛道 / 布局：").grid(row=6, column=0, sticky="w")
        ttk.Entry(frame, textvariable=local_track).grid(row=6, column=1, columnspan=2, sticky="ew", pady=4)
        ttk.Label(frame, text="未连接游戏时请填写本地准确标识；平台圈下载后还需通过车型、布局和条件校验。", wraplength=830, style="Hint.TLabel").grid(row=7, column=0, columnspan=3, sticky="w", pady=6)
        operations = ttk.Frame(frame)
        operations.grid(row=8, column=0, columnspan=3, sticky="ew", pady=6)
        output = tk.Text(frame, wrap="word", height=10, font=("Segoe UI", 10))
        output.grid(row=9, column=0, columnspan=2, sticky="nsew")
        scroll = ttk.Scrollbar(frame, command=output.yview)
        scroll.grid(row=9, column=2, sticky="ns")
        output.configure(yscrollcommand=scroll.set, state="disabled")

        def found(records: list[dict[str, Any]]) -> None:
            clear_laps()
            queried_laps.update({str(item.get("id")): item for item in records})
            output.configure(state="normal")
            output.delete("1.0", "end")
            output.insert("1.0", garage61_laps_text(records))
            output.configure(state="disabled")
            if records:
                lap_id.set(str(records[0].get("id") or ""))
            status.set(f"查询返回 {len(records)} 圈；仅显示当前凭证有权访问的数据。")

        def query() -> None:
            try:
                car, track = garage61_query_ids(car_id.get(), track_id.get(), busy=self.tasks.busy)
            except ValueError as exc:
                status.set(str(exc))
                return
            panel_task("查询 Garage 61 圈", lambda: self.controller.garage61_find_laps(car, track), found, session_context=True)

        def download() -> None:
            car, track = local_car.get().strip() or None, local_track.get().strip() or None
            try:
                ensure_garage61_panel_context(panel_snapshot, self.controller.snapshot(), car, track)
            except ValueError as exc:
                clear_laps()
                status.set(str(exc))
                return
            identifier = lap_id.get().strip()
            if not identifier:
                status.set("请选择或填写 Garage 61 圈 ID。")
                return
            source = queried_laps.get(identifier)
            if not messagebox.askyesno("确认 Garage 61 车型 / 布局", garage61_identity_text(source, car, track)
                                      + "\n\n下载并校验此圈？", parent=window):
                return

            def import_task(name, action, callback=None):
                panel_task(name, action, callback, session_context=True, local_identity=(car, track))

            def imported(value: dict[str, Any]) -> None:
                if value.get("requires_mapping"):
                    status.set(str(value.get("message") or "CSV 已下载，等待确认列和单位；尚未导入。"))
                    self._garage61_mapping_window(window, value, identifier, car, track, import_task, imported)
                    return
                status.set(f"已导入 {value.get('id')}；状态 {value.get('status')}；{value.get('source_name') or 'Garage 61'}。")
                if getattr(self, "_center", None):
                    self._load_center_page("参考圈", force=True)

            import_task("下载并校验 Garage 61 圈", lambda: self.controller.garage61_import_lap(identifier, car_model=car, track_name=track), imported)

        self._button(operations, "查询可访问圈", query).pack(side="left")
        ttk.Label(operations, text="圈 ID：").pack(side="left", padx=(10, 4))
        ttk.Entry(operations, textvariable=lap_id, width=28).pack(side="left", fill="x", expand=True)
        self._button(operations, "下载并校验导入", download).pack(side="left", padx=(8, 0))
        self._update_buttons()
        if initial.get("configured"):
            status.set(garage61_status_text(initial) + "；正在读取车型 / 赛道目录…")
            panel_task("读取 Garage 61 目录", self.controller.garage61_catalog, catalog)

    def _garage61_mapping_window(self, parent: tk.Toplevel, pending: dict[str, Any], lap_id: str,
                                 car: str | None, track: str | None, panel_task: Callable,
                                 callback: Callable) -> None:
        window = tk.Toplevel(parent)
        self._data_windows.append(window)
        window.title("Garage 61 · 确认 CSV 列和原始单位")
        frame = ttk.Frame(window, padding=16)
        frame.pack(fill="both", expand=True)
        headers = [str(value) for value in pending.get("headers") or []]
        ttk.Label(frame, text="CSV 已下载，尚未导入。请依据平台 CSV 的真实含义确认六个通道及原始单位。\n"
                  + garage61_identity_text(pending.get("source") or pending.get("lap") or pending, car, track), wraplength=780).grid(row=0, column=0, columnspan=3, sticky="w", pady=(0, 12))
        column_vars, unit_vars = {}, {}
        track_length = tk.StringVar(value=str(self._last_snapshot.get("track_length_m") or ""))
        for row, (key, label, choices) in enumerate(GARAGE61_MAPPING_FIELDS, 1):
            column_vars[key], unit_vars[key] = tk.StringVar(), tk.StringVar()
            ttk.Label(frame, text=label).grid(row=row, column=0, sticky="w", padx=(0, 10))
            ttk.Combobox(frame, textvariable=column_vars[key], values=headers, state="readonly", width=36).grid(row=row, column=1, pady=4, padx=4)
            ttk.Combobox(frame, textvariable=unit_vars[key], values=choices, state="readonly", width=14).grid(row=row, column=2, pady=4, padx=4)
        ttk.Label(frame, text="赛道长度（米，距离列为 m 时必填）：").grid(row=8, column=0, columnspan=2, sticky="w", pady=6)
        ttk.Entry(frame, textvariable=track_length, width=16).grid(row=8, column=2, sticky="ew")
        preview = tk.Text(frame, wrap="word", height=7, width=85)
        preview.grid(row=9, column=0, columnspan=3, sticky="ew", pady=10)
        preview.insert("1.0", "原始数据预览：\n" + str(pending.get("preview") or "请核对 CSV 文件：" + str(pending.get("csv_path") or "")))
        preview.configure(state="disabled")

        def confirm() -> None:
            columns = {key: value.get() for key, value in column_vars.items()}
            units = {key: value.get() for key, value in unit_vars.items()}
            try:
                length = float(track_length.get().strip()) if track_length.get().strip() else None
                validate_garage61_mapping(columns, units, headers, length)
            except ValueError as exc:
                self._show_error(exc)
                return

            def completed(value: dict[str, Any]) -> None:
                if not value.get("requires_mapping") and window.winfo_exists():
                    window.destroy()
                callback(value)

            panel_task("确认 Garage 61 CSV 并导入", lambda: self.controller.garage61_import_lap(lap_id, car_model=car, track_name=track, columns=columns, units=units, track_length_m=length), completed)

        self._button(frame, "确认列和单位后校验导入", confirm).grid(row=10, column=0, columnspan=3, sticky="w")
        self._update_buttons()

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

    def garage61_status(self) -> dict[str, Any]:
        return {"configured": False, "message": "界面自检，不读取凭证或访问外部平台。"}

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

    def list_references(self) -> list:
        return []

    def import_reference(self, csv_path: str | Path, **options) -> dict[str, Any]:
        raise ValueError("界面自检不导入真实参考文件。")

    def test_voice(self, style: str | None = None, voice_id: str | None = None,
                   gain_db: int | None = None, *, preview_control=None) -> int:
        return 0


def _run_application(args: argparse.Namespace, controller: Any) -> int:
    if args.native or args.smoke_screenshot:
        from desktop_win32 import run_native
        return run_native(controller, smoke_test=args.smoke_test, screenshot_path=args.smoke_screenshot)
    if tk is None:
        if getattr(sys, "frozen", False):
            raise RuntimeError("安装包缺少原界面所需的 tkinter，请重新打包并包含 Tcl/Tk 资源。")
        from desktop_win32 import run_native
        return run_native(controller, smoke_test=args.smoke_test)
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
        return run_native(controller, smoke_test=args.smoke_test)
    app = DesktopApp(root, controller)
    if args.smoke_test:
        root.after(700, app.request_close)
    try:
        root.mainloop()
    except KeyboardInterrupt:
        if not app._destroyed:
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
