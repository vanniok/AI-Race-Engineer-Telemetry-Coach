# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
"""Single-session application controller, independent of any desktop toolkit."""
from __future__ import annotations

import ctypes
from ctypes import wintypes
from dataclasses import asdict
from functools import partial
import logging
import os
from pathlib import Path
import queue
import re
import threading
from typing import Any, Callable
import unicodedata

from customer_profiles import CustomerProfileStore, DEFAULT_VOICE_GAIN_DB, validate_voice_gain_db
from game_profiles import GAME_LABELS, PROJECT_DIR, local_path, prepare_game_database, validate_game_id
from garage61_gateway import Garage61Gateway
from garage61_catalog import Garage61Catalog, match_catalog
from game_subtitle_overlay import GameSubtitleOverlay

logger = logging.getLogger(__name__)
_VOICE_UNSET = object()


class GameProcessProbe:
    """Inspect process names only; never read an installation path or file."""
    NAMES = {"iracing": {"iracingsim64dx11.exe", "iracingsim64.exe"},
             "ac": {"acs.exe", "acs_x86.exe"}}

    def __call__(self, game_id: str) -> bool:
        validate_game_id(game_id)
        if os.name != "nt":
            raise RuntimeError("游戏进程检查仅支持 Windows。")
        class Entry(ctypes.Structure):
            _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD),
                        ("th32ProcessID", wintypes.DWORD), ("th32DefaultHeapID", ctypes.c_size_t),
                        ("th32ModuleID", wintypes.DWORD), ("cntThreads", wintypes.DWORD),
                        ("th32ParentProcessID", wintypes.DWORD), ("pcPriClassBase", wintypes.LONG),
                        ("dwFlags", wintypes.DWORD), ("szExeFile", wintypes.WCHAR * 260)]
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.CreateToolhelp32Snapshot.argtypes = (wintypes.DWORD, wintypes.DWORD)
        kernel.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
        kernel.Process32FirstW.argtypes = (wintypes.HANDLE, ctypes.POINTER(Entry))
        kernel.Process32FirstW.restype = wintypes.BOOL
        kernel.Process32NextW.argtypes = (wintypes.HANDLE, ctypes.POINTER(Entry))
        kernel.Process32NextW.restype = wintypes.BOOL
        kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
        kernel.CloseHandle.restype = wintypes.BOOL
        handle = kernel.CreateToolhelp32Snapshot(2, 0)
        if handle == ctypes.c_void_p(-1).value:
            raise OSError(ctypes.get_last_error(), "无法检查游戏是否已退出。")
        try:
            entry = Entry()
            entry.dwSize = ctypes.sizeof(entry)
            if not kernel.Process32FirstW(handle, ctypes.byref(entry)):
                raise OSError(ctypes.get_last_error(), "无法读取游戏进程状态。")
            while True:
                if entry.szExeFile.casefold() in self.NAMES[game_id]:
                    return True
                if not kernel.Process32NextW(handle, ctypes.byref(entry)):
                    break
            return False
        finally:
            kernel.CloseHandle(handle)


class SessionController:
    def __init__(self, *, runner: Callable | None = None,
                 reader_factories: dict[str, Callable] | None = None,
                 process_probe: Callable[[str], bool] | None = None,
                 database_factory: Callable[[str], Path] | None = None,
                 garage61: Any = None, catalog_cache_path: Path | None = None,
                 diagnostics: Any = None, customer_store: Any = None) -> None:
        self._lock = threading.RLock()
        self._actions = threading.Lock()
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._record_requests: queue.Queue = queue.Queue(maxsize=1)
        self._active_run_token: object | None = None
        self._subtitle_overlay = GameSubtitleOverlay()
        self._subtitle_enabled = False
        self._brake_cues_enabled = False
        self._beginner_brake_cues = False
        self._deleting_customer = False
        self._runner = runner
        self._reader_factories = reader_factories
        self._probe = process_probe or GameProcessProbe()
        # An explicitly injected factory remains authoritative for embedders and
        # tests. Normal app use always resolves data through the selected profile.
        self._database_factory = database_factory
        self._customer_store = customer_store if customer_store is not None else CustomerProfileStore()
        ensure_persisted = getattr(self._customer_store, "ensure_persisted", None)
        if callable(ensure_persisted):
            ensure_persisted()
        self._customer = self._customer_store.current_customer()
        self._garage61 = garage61 if garage61 is not None else Garage61Gateway()
        self._garage61_catalog = Garage61Catalog(self._garage61, cache_path=catalog_cache_path if catalog_cache_path is not None
                                                 else PROJECT_DIR / "data/cache/garage61_catalog.json" if garage61 is None else None)
        self._voices: list[dict[str, Any]] | None = None
        self._diagnostics = diagnostics
        self._device_info: dict[str, Any] = {}
        if diagnostics is not None:
            try:
                identity = diagnostics.identity()
                self._device_info = {key: identity.get(key) for key in
                                     ("device_id", "device_alias", "app_version", "session_id")}
            except Exception:
                logger.warning("设备诊断信息暂不可用，教练仍可启动。", exc_info=True)
        self.selected_game = "ac"
        self._state = self._initial_state("ac")
        self._apply_customer_voice()
        self._restore_history_summary()

    
    def _initial_state(self, game_id: str) -> dict[str, Any]:
        mode = self._customer.get("surface_mode", "auto")
        return {"game_id": game_id, "game_label": GAME_LABELS[game_id], "status": "未连接", "phase": "idle",
                "status_details": "选择游戏后启动采集，进入驾驶会话后才会收到遥测。",
                "connected": False, "track_name": None, "car_model": None, "lap": None,
                "current_lap_time": None, "last_lap_time": None, "personal_best": None,
                "reference_time": None, "reference_source": "暂无有效参考", "voice_enabled": True,
                "voice_style": "friendly", "voice_id": None, "voice_gain_db": DEFAULT_VOICE_GAIN_DB,
                "last_message": "选择游戏后点击开始连接。",
                "last_report": None, "error": None, "garage61_status": "not_checked",
                "track_length_m": None, "session_id": None, "iracing_car_id": None, "iracing_track_id": None,
                "recording": False, "timer_source": "unavailable",
                 "surface_mode": mode, "surface": "unknown", "surface_source": "unknown",
                "ac_dry_confirmed": game_id == "ac" and mode == "dry", "ac_dry_reference_available": False,
                "saved_laps": 0, "pending_laps": 0, "failed_laps": 0,
                "save_status": "idle", "save_error": None, "last_saved_lap_id": None,
                "history_lap_count": 0, "history_best_count": 0, "data_directory": None}

    @property
    def is_running(self) -> bool:
        with self._lock:
            return self._thread is not None and self._thread.is_alive()

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            # The game session and diagnostic session are distinct identifiers.
            device = {key: value for key, value in self._device_info.items() if key != "session_id"}
            selected = next((record for record in self._voices or []
                             if record.get("id") == self._state.get("voice_id")
                             or self._state.get("voice_id") is None and record.get("default")), {})
            return {**self._state, **device, "running": self.is_running,
                    "subtitle_enabled": self._subtitle_enabled,
                    "brake_cues_enabled": self._brake_cues_enabled,
                    "beginner_brake_cues": self._beginner_brake_cues,
                    "customer_id": self._customer["id"], "customer_nickname": self._customer["nickname"],
                    "customer_address": self._customer["address"],
                    "voice_name": str(selected.get("name") or "自动中文 / 尚未读取"),
                    "available_voice_names": ", ".join(str(record.get("name") or "") for record in self._voices or [])[:1500]}

    def _diagnostic_event(self, name: str, **fields: Any) -> None:
        if self._diagnostics is not None:
            try:
                self._diagnostics.record_event(name, **fields)
            except Exception:
                logger.warning("诊断事件暂无法记录，采集继续。", exc_info=True)

    def diagnostics_info(self) -> dict[str, Any]:
        if self._diagnostics is None:
            return {"enabled": False, "device_id": "未启用", "device_alias": "", "app_version": "未启用诊断",
                    "session_id": "", "logs": "当前运行未启用持久诊断，请从桌面主入口启动。"}
        return {"enabled": True, **self._diagnostics.identity(), "logs": self._diagnostics.recent_logs(limit=300)}

    def set_device_alias(self, alias: str) -> dict[str, Any]:
        if self._diagnostics is None:
            raise ValueError("当前运行未启用设备诊断，请从桌面主入口启动。")
        identity = self._diagnostics.set_alias(alias)
        with self._lock:
            self._device_info = {key: identity.get(key) for key in ("device_id", "device_alias", "app_version", "session_id")}
        self._diagnostic_event("device_alias_saved")
        return self.diagnostics_info()

    def export_diagnostics(self, issue_note: str = "") -> Path:
        if self._diagnostics is None:
            raise ValueError("当前运行未启用持久诊断，请从桌面主入口启动。")
        self._diagnostic_event("diagnostics_export_requested")
        path = self._diagnostics.export_bundle(self.snapshot(), issue_note=issue_note)
        self._diagnostic_event("diagnostics_export_completed", filename=path.name)
        return path

    def _voice_settings(self) -> dict[str, Any]:
        with self._lock:
            return {"enabled": self._state["voice_enabled"], "style": self._state["voice_style"], "voice_id": self._state["voice_id"],
                    "gain_db": self._state["voice_gain_db"], "customer_name": self._customer["nickname"],
                    "surface_mode": self._state["surface_mode"],
                    "ac_dry_confirmed": self._state["ac_dry_confirmed"], "address": self._customer["address"]}

    def _apply_customer_voice(self) -> None:
        self._state.update({key: self._customer[key] for key in ("voice_enabled", "voice_style", "voice_id", "voice_gain_db")})

    def list_customers(self) -> list[dict[str, Any]]:
        with self._lock:
            return self._customer_store.list_customers()

    def current_customer(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._customer)

    def _require_customer_idle(self) -> None:
        if self.is_running:
            raise ValueError("请先停止采集，再新建、编辑或切换客户档案。")

    def _activate_customer(self, customer: dict[str, Any]) -> dict[str, Any]:
        self._customer = dict(customer)
        # The selected game and enumerated local voices belong to this app
        # window. Session telemetry, PB and report pointers belong to a customer.
        self._state = self._initial_state(self.selected_game)
        self._apply_customer_voice()
        self._restore_history_summary()
        return dict(self._customer)

    def _restore_history_summary(self) -> None:
        """Read persisted metadata once on activation, never on UI refresh ticks."""
        try:
            path = self._customer_database(self.selected_game, self._customer)
            self._state["data_directory"] = str(path.parent)
            if not path.is_file():
                return
            from storage import TelemetryStorage
            laps = TelemetryStorage(path, game_id=self.selected_game).list_laps()
            self._state.update(history_lap_count=len(laps), history_best_count=len({
                (lap["track_name"], lap["car_model"], lap["surface"])
                for lap in laps if lap.get("surface") in ("dry", "wet")}))
        except Exception:
            logger.exception("历史成绩摘要读取失败，原始记录未删除")
            self._state["save_error"] = "历史成绩摘要读取失败，请打开历史记录或查看日志。"

    def create_customer(self, nickname: str, address: str) -> dict[str, Any]:
        with self._actions, self._lock:
            self._require_customer_idle()
            return self._activate_customer(self._customer_store.create_customer(nickname, address))

    def update_customer(self, nickname: str, address: str) -> dict[str, Any]:
        with self._actions, self._lock:
            self._require_customer_idle()
            self._customer = self._customer_store.update_customer(nickname, address)
            return dict(self._customer)

    def select_customer(self, customer_id: str) -> dict[str, Any]:
        with self._actions, self._lock:
            self._require_customer_idle()
            return self._activate_customer(self._customer_store.select_customer(customer_id))

    def _require_deletion_ready(self) -> None:
        self._require_customer_idle()
        if self._state.get("phase") == "stopping" or self._state.get("shutdown_warning"):
            raise ValueError("后台任务尚未确认完整退出，请先结束程序并重新打开，再删除客户。")
        if self._database_factory is not None:
            raise ValueError("当前使用自定义数据库路径，无法确认客户数据归属，未执行删除。")

    def delete_customer(self, customer_id: str) -> dict[str, Any]:
        """Delete only explicitly selected ownership, while keeping the UI responsive."""
        from customer_deletion import CustomerDeletionService
        with self._actions:
            with self._lock:
                self._require_deletion_ready()
                self._deleting_customer = True
            try:
                result = CustomerDeletionService(PROJECT_DIR / "data", self._customer_store).delete(customer_id)
                self._diagnostic_event("customer_deleted", customer_id=customer_id,
                                       cleanup_complete=result["cleanup_complete"])
                return result
            finally:
                with self._lock:
                    try:
                        current = self._customer_store.current_customer()
                        if current["id"] != self._customer["id"]:
                            self._activate_customer(current)
                        else:
                            self._customer = current
                    finally:
                        self._deleting_customer = False

    def cleanup_deleted_customers(self) -> dict[str, Any]:
        """Retry only remnants of earlier confirmed deletions, on explicit panel load."""
        from customer_deletion import CustomerDeletionService
        with self._actions:
            with self._lock:
                self._require_deletion_ready()
                self._deleting_customer = True
            try:
                return CustomerDeletionService(PROJECT_DIR / "data", self._customer_store).cleanup_pending()
            finally:
                with self._lock:
                    self._deleting_customer = False

    def _customer_database(self, game_id: str, customer: dict[str, Any]) -> Path:
        validate_game_id(game_id)
        if self._database_factory is not None:
            return self._database_factory(game_id)
        if customer["legacy"]:
            return prepare_game_database(game_id)
        # IDs are generated and validated by the profile store. Never pass a new
        # customer's path to the legacy snapshot helper: that would copy another
        # driver's PB and external references into their fresh profile.
        customer_id = customer["id"]
        if not isinstance(customer_id, str) or re.fullmatch(r"[0-9a-f]{32}", customer_id) is None:
            raise ValueError("客户档案标识无效。")
        return local_path(PROJECT_DIR / "data" / "customers" / customer_id / game_id / "telemetry.db")

    def set_voice_enabled(self, enabled: bool) -> None:
        with self._lock:
            if self._deleting_customer:
                raise ValueError("正在删除客户，请等待完成后再修改声音设置。")
            self._customer = self._customer_store.update_voice(enabled=bool(enabled))
            self._state["voice_enabled"] = bool(enabled)
        self._diagnostic_event("voice_enabled_changed", enabled=bool(enabled))

    def set_subtitle_enabled(self, enabled: bool) -> None:
        with self._lock:
            self._subtitle_overlay.set_enabled(bool(enabled))
            self._subtitle_enabled = bool(enabled)

    def set_brake_cues_enabled(self, enabled: bool) -> None:
        with self._actions, self._lock:
            if self.is_running:
                raise ValueError("请先停止教练，再切换新手刹车提示。")
            self._brake_cues_enabled = bool(enabled)
            self._beginner_brake_cues = False

    def set_beginner_brake_cues(self, enabled: bool) -> None:
        with self._actions, self._lock:
            if self.is_running:
                raise ValueError("请先停止教练，再切换新手刹车提示。")
            self._beginner_brake_cues = bool(enabled)
            self._brake_cues_enabled = bool(enabled)

    def close_subtitles(self) -> None:
        self._subtitle_overlay.close()

    def set_voice_style(self, style: str) -> None:
        with self._actions, self._lock:
            self._require_voice_idle()
            self._validate_voice_style(style)
            self._customer = self._customer_store.update_voice(style=style)
            self._state["voice_style"] = style
        self._diagnostic_event("voice_style_changed", style=style)

    def _require_voice_idle(self) -> None:
        if self.is_running:
            raise ValueError("请先停止教练，再更改声音、风格、增强或进行试听。")

    @staticmethod
    def _validate_voice_style(style: str) -> None:
        if style not in ("friendly", "engineer"):
            raise ValueError("请选择亲切鼓励或简洁工程师。")

    def _validate_voice_id(self, voice_id: str | None, *, allow_unavailable: bool = False) -> str | None:
        if voice_id == "":
            voice_id = None
        if voice_id is not None and (
            not isinstance(voice_id, str) or not voice_id.strip() or len(voice_id) > 2048
            or any(unicodedata.category(character).startswith("C") for character in voice_id)
        ):
            raise ValueError("请选择可用的本地声音。")
        if (voice_id is not None and not allow_unavailable and self._voices is not None
                and not any(record.get("id") == voice_id for record in self._voices)):
            raise ValueError("该本地声音已不可用，请刷新声音列表或选择自动中文女声。")
        return voice_id

    def apply_voice(self, style: str, voice_id: str | None, gain_db: int | None = None) -> None:
        """Persist the frozen voice, style and gain draft in one atomic edit."""
        with self._actions, self._lock:
            self._require_voice_idle()
            self._validate_voice_style(style)
            voice_id = self._validate_voice_id(voice_id)
            gain_db = validate_voice_gain_db(self._state["voice_gain_db"] if gain_db is None else gain_db)
            customer = self._customer_store.update_voice(style=style, voice_id=voice_id, gain_db=gain_db)
            self._customer = customer
            self._state.update(voice_style=style, voice_id=voice_id, voice_gain_db=gain_db)
        self._diagnostic_event("voice_preferences_applied", style=style, automatic=voice_id is None, gain_db=gain_db)

    def set_surface_mode(self, mode: str) -> None:
        if mode not in ("auto", "dry", "wet"):
            raise ValueError("路面请选择自动、干地或湿地。")
        with self._lock:
            if self._state["phase"] == "stopping":
                raise ValueError("请等待教练停止后再选择路面。")
            if self._deleting_customer:
                raise ValueError("正在删除客户，请稍后再选择路面。")
            self._customer = self._customer_store.update_surface_mode(mode)
            self._state.update(surface_mode=mode, ac_dry_confirmed=self.selected_game == "ac" and mode == "dry")
        self._diagnostic_event("surface_mode_changed", mode=mode)

    def set_ac_dry_confirmed(self, confirmed: bool) -> None:
        """Compatibility for callers of the former AC dry checkbox."""
        with self._lock:
            if self.selected_game == "ac":
                self.set_surface_mode("dry" if confirmed else "auto")

    def list_voices(self) -> list[dict[str, Any]]:
        """The GUI calls this on its file worker, never on a refresh tick."""
        from speech_backend import list_local_voices
        records = list_local_voices()
        with self._lock:
            self._voices = [dict(record) for record in records]
            return [dict(record) for record in self._voices]

    def set_voice_id(self, voice_id: str | None) -> None:
        with self._actions, self._lock:
            self._require_voice_idle()
            voice_id = self._validate_voice_id(voice_id)
            self._customer = self._customer_store.update_voice(voice_id=voice_id)
            self._state["voice_id"] = voice_id
        self._diagnostic_event("local_voice_changed", automatic=voice_id is None)

    def select_game(self, game_id: str) -> None:
        validate_game_id(game_id)
        with self._actions:
            with self._lock:
                previous = self.selected_game
                if previous == game_id:
                    return
            if self._probe(previous):
                raise ValueError(f"请先退出 {GAME_LABELS[previous]} 游戏，再切换到 {GAME_LABELS[game_id]}。")
            if not self.close(timeout=8):
                raise ValueError("旧采集任务仍在退出，请稍候再切换。")
            with self._lock:
                voice = self._voice_settings()
                self.selected_game = game_id
                self._state = self._initial_state(game_id)
                self._state.update(voice_enabled=voice["enabled"], voice_style=voice["style"], voice_id=voice["voice_id"],
                                   voice_gain_db=voice["gain_db"])
                self._restore_history_summary()
            self._diagnostic_event("game_selected", previous_game=previous, game_id=game_id)

    def start(self) -> None:
        with self._actions:
            self._diagnostic_event("coach_start_requested", game_id=self.selected_game)
            if self.is_running:
                raise ValueError("教练已经运行。")
            with self._lock:
                game_id = self.selected_game
            other = "ac" if game_id == "iracing" else "iracing"
            if self._probe(other):
                raise ValueError(f"请先退出 {GAME_LABELS[other]}，再连接 {GAME_LABELS[game_id]}。")
            self._stop = threading.Event()
            self._record_requests = queue.Queue(maxsize=1)
            with self._lock:
                self._state.update(status="准备连接", phase="starting", error=None, connected=False,
                                   session_id=None, iracing_car_id=None, iracing_track_id=None,
                                   recording=False, ac_dry_reference_available=False,
                                   surface="unknown", surface_source="unknown",
                                   status_details="正在启动采集任务，尚未确认游戏数据连接。",
                                    last_message="正在准备本地数据与游戏适配器。",
                                    saved_laps=0, pending_laps=0, failed_laps=0, save_status="idle",
                                    save_error=None, last_saved_lap_id=None)
                self._thread = threading.Thread(target=self._run, args=(game_id, self._stop),
                                                name=f"coach-{game_id}", daemon=True)
                self._thread.start()

    def _event(self, event: dict[str, Any]) -> None:
        diagnostic_change = None
        with self._lock:
            if event.get("game_id") != self.selected_game:
                return
            summary_keys = ("phase", "connected", "recording", "track_name", "car_model",
                            "surface", "surface_source", "reference_source", "reference_time")
            previous = tuple(self._state.get(key) for key in summary_keys)
            updates = {key: value for key, value in event.items()
                       if key not in ("kind", "surface_mode", "ac_dry_confirmed", "reset_surface_mode")}
            if event.get("kind") == "session" and event.get("reset_surface_mode") is True:
                updates.update(surface_mode="auto", ac_dry_confirmed=False)
            if event.get("connected") is False and event.get("phase") in ("waiting_game", "stopped", "error"):
                updates.update(iracing_car_id=None, iracing_track_id=None)
            if event.get("connected") is False:
                updates.update(recording=False, ac_dry_reference_available=False)
            if event.get("connected") is False or self._stop.is_set():
                updates.update(surface="unknown", surface_source="unknown")
            if (self._stop.is_set() and self.is_running and event.get("kind") not in ("stopped", "error")
                    and event.get("phase") not in ("stopping", "stopped", "error")):
                for key in ("status", "phase", "status_details", "last_message", "connected", "recording", "ac_dry_reference_available"):
                    updates.pop(key, None)
            self._state.update(updates)
            if previous != tuple(self._state.get(key) for key in summary_keys) or event.get("kind") in ("error", "lap_completed", "stopped"):
                diagnostic_change = {key: self._state.get(key) for key in summary_keys}
                if event.get("kind") in ("error", "lap_completed", "stopped"):
                    diagnostic_change.update(last_message=self._state.get("last_message"),
                                             error=self._state.get("error"), last_lap_time=self._state.get("last_lap_time"))
        if diagnostic_change is not None:
            self._diagnostic_event("coach_state_changed", event_kind=event.get("kind"), **diagnostic_change)

    def _run(self, game_id: str, stop: threading.Event) -> None:
        run_token = object()
        with self._lock:
            self._active_run_token = run_token
            customer = dict(self._customer)
            requests = self._record_requests
            brake_cues_enabled = self._brake_cues_enabled
            beginner_brake_cues = self._beginner_brake_cues
            observer = None
            if not stop.is_set():
                try:
                    observer = self._subtitle_overlay.begin_session(game_id)
                except Exception:
                    logger.warning("游戏顶部字幕初始化失败，教练仍可运行。", exc_info=True)

        def receive(event: dict[str, Any]) -> None:
            with self._lock:
                if (self._active_run_token is not run_token or self._stop is not stop
                        or self._customer["id"] != customer["id"]):
                    return
                self._event(event)
        try:
            database = local_path(self._customer_database(game_id, customer))
            if self._reader_factories is None:
                if game_id == "ac":
                    from ac_reader import ACTelemetryReader
                    factory = ACTelemetryReader
                else:
                    from telemetry_reader import TelemetryReader
                    factory = TelemetryReader
            else:
                factory = self._reader_factories[game_id]
            if self._runner is None:
                from main import run_live
                runner = run_live
            else:
                runner = self._runner
            arguments = dict(game_id=game_id, reader_factory=factory, stop_event=stop,
                             event_sink=receive, voice_settings=self._voice_settings)
            # Pass optional desktop settings only to runners that accept them.
            import inspect
            parameters = inspect.signature(runner).parameters
            variadic = any(value.kind == inspect.Parameter.VAR_KEYWORD for value in parameters.values())
            for key, value in (("record_requests", requests), ("customer_id", customer["id"]),
                               ("manual_surface_only", True)):
                if variadic or key in parameters:
                    arguments[key] = value
            if variadic or "speech_factory" in parameters:
                from speech_gain import create_gain_speech_engine
                arguments["speech_factory"] = partial(
                    create_gain_speech_engine, voice_id=customer["voice_id"], playback_observer=observer)
            if brake_cues_enabled and (variadic or "brake_cues_enabled" in parameters):
                arguments["brake_cues_enabled"] = True
            if beginner_brake_cues and (variadic or "beginner_brake_cues" in parameters):
                arguments["beginner_brake_cues"] = True
            result = runner(database, 30, 5, self._voice_settings()["enabled"], **arguments)
            if result:
                raise RuntimeError("教练已退出，部分写入或后台任务失败；请查看终端日志。")
        except Exception as exc:
            logger.exception("教练启动或运行失败")
            receive({"kind": "error", "game_id": game_id, "status": "发生错误",
                         "phase": "error", "connected": False, "error": str(exc), "last_message": str(exc)})
        finally:
            with self._lock:
                if self._active_run_token is run_token:
                    self._active_run_token = None
                    self._subtitle_overlay.end_session()
                if self.selected_game == game_id and self._customer["id"] == customer["id"]:
                    self._state.update(connected=False, recording=False, ac_dry_reference_available=False,
                                       surface="unknown", surface_source="unknown")
                    if self._state.get("error") is None:
                        self._state["status"] = "已停止"
                        self._state["phase"] = "stopped"
                        if not self._state.get("shutdown_warning"):
                            self._state["status_details"] = "采集任务已退出，后台关闭处理结束。"
                        if not str(self._state.get("last_message", "")).startswith("停止完成"):
                            self._state["last_message"] = "停止完成：采集任务及后台处理已退出。"

    def stop(self) -> None:
        was_running = self.is_running
        with self._lock:
            self._state.update(recording=False, ac_dry_reference_available=False,
                surface="unknown", surface_source="unknown")
            self._stop.set()
            self._subtitle_overlay.end_session()
            if self.is_running:
                self._state["status"] = "正在停止并保存完整圈"
                self._state["phase"] = "stopping"
                self._state["status_details"] = "停止请求已发出，正在保存完成圈并结束当前语音；完成后会显示停止结果。"
                self._state["last_message"] = "正在停止采集，等待完成圈保存。"
            elif self._state.get("error") is None:
                self._state.update(status="已停止", phase="stopped", last_message="教练已停止。",
                                   status_details="当前没有运行中的采集任务。")
        if was_running:
            self._diagnostic_event("coach_stop_requested", game_id=self.selected_game)

    def close(self, timeout: float = 6.0) -> bool:
        self.stop()
        with self._lock:
            worker = self._thread
        if worker is not None and worker is not threading.current_thread():
            worker.join(timeout)
        return not self.is_running

    def _storage(self):
        from storage import TelemetryStorage
        with self._lock:
            if self._deleting_customer:
                raise ValueError("正在删除客户，请等待完成后再读取或写入圈记录。")
            game_id = self.selected_game
            customer = dict(self._customer)
        storage = TelemetryStorage(self._customer_database(game_id, customer), game_id=game_id)
        storage._customer_id = customer["id"]
        return storage

    def _record_storage(self, expected_customer_id: str | None = None,
                        expected_game_id: str | None = None):
        with self._lock:
            if self._deleting_customer:
                raise ValueError("正在删除客户，请等待完成后再读取或写入圈记录。")
            if ((expected_customer_id is not None and expected_customer_id != self._customer["id"])
                    or (expected_game_id is not None and expected_game_id != self.selected_game)):
                raise ValueError("客户或游戏已经切换，请重新打开历史记录。")
            customer, game_id = dict(self._customer), self.selected_game
        from storage import TelemetryStorage
        storage = TelemetryStorage(self._customer_database(game_id, customer), game_id=game_id)
        storage._customer_id = customer["id"]
        return storage

    def get_history(self, expected_customer_id: str | None = None,
                    expected_game_id: str | None = None) -> dict[str, Any]:
        from lap_records import LapRecordService
        storage = self._record_storage(expected_customer_id, expected_game_id)
        service = LapRecordService(storage, storage._customer_id)
        export_error = None
        try:
            service.ensure_bests()
        except Exception as exc:
            logger.exception("最佳CSV补充导出失败，数据库历史仍可读取")
            export_error = str(exc)
        history = service.history()
        if history.get("history_errors"):
            export_error = "；".join(([export_error] if export_error else []) + history["history_errors"])
        with self._lock:
            if self._customer["id"] != storage._customer_id or self.selected_game != storage.game_id:
                raise ValueError("客户或游戏已经切换，请重新打开历史记录。")
            history.update(customer_id=storage._customer_id, customer_nickname=self._customer["nickname"],
                           game_id=storage.game_id, data_directory=str(storage.db_path.parent), export_error=export_error)
            self._state.update(history_lap_count=len(history["laps"]), history_best_count=len(history["bests"]),
                               data_directory=str(storage.db_path.parent))
        return history

    def export_lap(self, lap_id: int, expected_customer_id: str | None = None,
                   expected_game_id: str | None = None) -> dict[str, Any]:
        from lap_records import LapRecordService
        storage = self._record_storage(expected_customer_id, expected_game_id)
        return LapRecordService(storage, storage._customer_id).export_lap(lap_id)

    def get_lap_curves(self, group: tuple[str, str, str] | None = None,
                       reference_id: str | int | None = None, *, expected_customer_id: str,
                       expected_game_id: str, selected_lap_ids: tuple[int, int] | None = None) -> dict[str, Any]:
        from telemetry_curves import load_lap_curves, load_selected_lap_curves
        storage = self._record_storage(expected_customer_id, expected_game_id)
        if selected_lap_ids is not None:
            curves = load_selected_lap_curves(storage, storage._customer_id, selected_lap_ids)
        elif group is not None:
            curves = load_lap_curves(storage, storage._customer_id, group, reference_id)
        else:
            raise ValueError("请选择两个历史圈或一组个人最佳成绩。")
        with self._lock:
            if (self._deleting_customer or self._customer["id"] != storage._customer_id
                    or self.selected_game != storage.game_id):
                raise ValueError("客户或游戏已经切换，请重新打开对比曲线。")
        return curves

    def classify_lap_surface(self, lap_id: int, surface: str, *, expected_customer_id: str | None = None,
                             expected_game_id: str | None = None) -> bool:
        with self._actions:
            if self.is_running:
                raise ValueError("请先停止教练，再标记已保存圈的路面。")
            storage = self._record_storage(expected_customer_id, expected_game_id)
            return storage.classify_lap_surface(lap_id, surface)

    def read_history_report(self, path: str | Path, expected_customer_id: str | None = None,
                            expected_game_id: str | None = None) -> tuple[Path, str]:
        from lap_records import LapRecordService
        storage = self._record_storage(expected_customer_id, expected_game_id)
        target = local_path(path)
        reports = LapRecordService(storage, storage._customer_id).history()["reports"]
        if target.suffix.lower() != ".md" or not any(Path(item["path"]).resolve() == target for item in reports):
            raise ValueError("该报告不属于当前客户和游戏，或报告已经不存在。")
        with target.open("r", encoding="utf-8-sig") as handle:
            content = handle.read(1024 * 1024 + 1)
        if len(content) > 1024 * 1024:
            raise ValueError("报告超过显示上限，请直接查看本地报告文件。")
        return target, content

    def request_fragment(self, expected_customer_id: str | None = None,
                         expected_game_id: str | None = None) -> dict[str, Any]:
        with self._lock:
            if self._deleting_customer:
                raise ValueError("正在删除客户，请等待完成后再保存片段。")
            if ((expected_customer_id is not None and expected_customer_id != self._customer["id"])
                    or (expected_game_id is not None and expected_game_id != self.selected_game)):
                raise ValueError("客户或游戏已经切换，请重新打开历史记录。")
            if not self.is_running or self._stop.is_set():
                raise ValueError("请先开始教练，并进入有效驾驶会话后再保存片段。")
            if (self._state.get("session_id") is None or not self._state.get("connected")
                    or self._state.get("phase") in ("paused", "replay", "unsupported", "waiting_game", "waiting_session", "stopping")):
                raise ValueError("当前尚无可保存的实时片段，请进入驾驶会话并继续行驶一段。")
            request = {"kind": "fragment", "done": threading.Event(), "result": None, "error": None,
                       "game_id": self.selected_game, "customer_id": self._customer["id"],
                       "session_id": self._state["session_id"], "cancelled": False}
            try:
                self._record_requests.put_nowait(request)
            except queue.Full as exc:
                raise ValueError("上一次片段请求尚未处理，请稍候。") from exc
        if not request["done"].wait(8):
            request["cancelled"] = True
            raise ValueError("片段保存等待超时，请查看游戏连接状态或日志。")
        if request.get("error"):
            raise ValueError(str(request["error"]))
        if not isinstance(request.get("result"), dict):
            raise ValueError("片段没有保存成功，请查看日志。")
        return request["result"]

    def import_reference(self, csv_path: str | Path, *, expected_customer_id: str | None = None,
                         expected_game_id: str | None = None) -> dict[str, Any]:
        from reference_library import ExternalReferenceLibrary
        csv_path = local_path(csv_path)
        # Profile/game mutations share this action lock. Never attach an import
        # selected in an old window to whichever customer happens to be current.
        with self._actions:
            storage = self._record_storage(expected_customer_id, expected_game_id)
            return ExternalReferenceLibrary(storage.db_path, game_id=storage.game_id).import_local_csv(csv_path)

    def list_references(self) -> list[dict[str, Any]]:
        from reference_library import ExternalReferenceLibrary
        storage = self._storage()
        return ExternalReferenceLibrary(storage.db_path, game_id=storage.game_id).list_references()

    def disable_reference(self, reference_id: str | int, *, expected_customer_id: str | None = None,
                          expected_game_id: str | None = None) -> bool:
        from reference_library import ExternalReferenceLibrary
        with self._actions:
            storage = self._record_storage(expected_customer_id, expected_game_id)
            return ExternalReferenceLibrary(storage.db_path, game_id=storage.game_id).disable_reference(reference_id)

    def enable_reference(self, reference_id: str | int, *, surface: str | None = None,
                         expected_customer_id: str | None = None, expected_game_id: str | None = None) -> bool:
        from reference_library import ExternalReferenceLibrary
        with self._actions:
            storage = self._record_storage(expected_customer_id, expected_game_id)
            return ExternalReferenceLibrary(storage.db_path, game_id=storage.game_id).enable_reference(
                reference_id, confirm_comparable=True, surface=surface)

    def get_laps(self) -> list[dict[str, Any]]:
        return self._storage().list_laps()

    def review_lap(self, lap_id: int | None = None, reference_id: str | int | None = None,
                   expected_customer_id: str | None = None, expected_game_id: str | None = None) -> tuple[Path, Path]:
        from review_service import review_saved_lap, write_review
        storage = self._record_storage(expected_customer_id, expected_game_id)
        if lap_id is None:
            laps = storage.list_laps()
            if not laps:
                raise ValueError("还没有完整个人圈，请先完成几圈驾驶。")
            lap_id = laps[-1]["id"]
        report = review_saved_lap(storage, lap_id, reference_id)
        paths = write_review(report, storage.db_path.parent / "reviews")
        with self._lock:
            if self.selected_game == storage.game_id and self._customer["id"] == storage._customer_id:
                self._state["last_report"] = str(paths[1])
        return paths

    def test_voice(self, style: str | None = None, voice_id: Any = _VOICE_UNSET,
                   gain_db: Any = _VOICE_UNSET, *, preview_control=None) -> int:
        """Preview frozen draft values without applying or saving them.

        Omitted values retain the active preferences; an explicit None voice
        selects automatic Chinese. The action lock also excludes start while
        the independent speech worker is playing, without blocking snapshots.
        """
        with self._actions:
            with self._lock:
                self._require_voice_idle()
                voice = self._voice_settings()
                style = voice["style"] if style is None else style
                voice_id = voice["voice_id"] if voice_id is _VOICE_UNSET else voice_id
                gain_db = validate_voice_gain_db(voice["gain_db"] if gain_db is _VOICE_UNSET else gain_db)
                self._validate_voice_style(style)
                # A profile copied from another computer can retain a missing
                # active voice. Preserve the speech backend's automatic fallback
                # for that saved preference, while rejecting unknown new drafts.
                voice_id = self._validate_voice_id(voice_id, allow_unavailable=voice_id == voice["voice_id"])
                address = voice["address"]
                record = next((item for item in self._voices or [] if item.get("id") == voice_id), {})
                language = str(record.get("language", ""))
            from voice_packs import preview_phrases
            options = {"voice_id": voice_id} if voice_id is not None else {}
            options["gain_db"] = gain_db
            try:
                languages = {int(part, 16) & 0x3FF for part in re.split(r"[;,\s]+", language) if part}
            except ValueError:
                languages = set()
            english = 0x09 in languages and 0x04 not in languages
            options["test_phrases"] = preview_phrases(
                style, address=address, language="en" if english else "zh")
            if preview_control is not None:
                from voice_preview import play_voice_preview
                return play_voice_preview(preview_control, style=style, **options)
            from coach_engine import run_voice_test
            return run_voice_test(style=style, **options)

    @staticmethod
    def _garage_error(exc: Exception) -> ValueError:
        messages = {
            "not_configured": "尚未配置 Garage 61 个人访问令牌。",
            "credential_error": "无法解锁本地凭证，请在当前 Windows 用户下重新保存令牌。",
            "authentication_failed": "Garage 61 拒绝了令牌，请更新个人访问令牌。",
            "access_denied": "没有访问该数据的权限。请检查 driving_data、圈隐私和应用许可范围。",
            "network_error": "无法连接 Garage 61，请检查当前网络；本地个人参考仍可使用。",
            "timeout": "Garage 61 请求超时，请稍后再试。",
            "rate_limited": "Garage 61 请求过于频繁，请稍后再试。",
            "not_found": "Garage 61 没有找到该圈或资源。",
            "unsafe_redirect": "Garage 61 返回了跨站跳转，为避免泄露凭证已停止请求。",
        }
        return ValueError(messages.get(getattr(exc, "code", ""), str(exc)))

    def garage61_status(self) -> dict[str, Any]:
        status = self._garage61.status()
        result = asdict(status) if hasattr(status, "__dataclass_fields__") else dict(status)
        if result.get("configured") and result.get("state") == "configured":
            result["message"] = "已配置加密凭证，点击连接检查验证实际访问权限。"
        elif not result.get("configured"):
            result["message"] = "尚未配置可用凭证；请在本机保存 Garage 61 个人访问令牌。"
        return result

    def configure_garage61(self, token: str) -> dict[str, Any]:
        if self._diagnostics is not None:
            try:
                self._diagnostics.register_secret(token)
                if isinstance(token, str) and token.strip() != token:
                    self._diagnostics.register_secret(token.strip())
            except Exception:
                # The diagnostics helper must never block account configuration;
                # avoid exception text here because it could itself contain input.
                logger.warning("敏感字段登记暂不可用，继续使用通用日志脱敏规则。")
        try:
            self._garage61.set_token(token)
            return self.garage61_status()
        except Exception as exc:
            raise self._garage_error(exc) from None

    def clear_garage61(self) -> None:
        try:
            self._garage61.clear_token()
        except Exception as exc:
            raise self._garage_error(exc) from None

    def check_garage61(self) -> dict[str, Any]:
        try:
            result = self._garage61.check_connection()
            result["message"] = "Garage 61 连接成功；可查询范围仍由账户和应用权限决定。"
            with self._lock:
                self._state["garage61_status"] = "connected"
            return result
        except Exception as exc:
            raise self._garage_error(exc) from None

    def garage61_catalog(self, *, refresh: bool = False) -> dict[str, Any]:
        try:
            with self._lock:
                if self.selected_game != "iracing":
                    raise ValueError("车型和赛道目录仅用于 iRacing，请先切换游戏。")
            catalog = self._garage61_catalog.get(refresh=refresh)
            # Match after the HTTP/cache operation so an old request cannot pin the
            # vehicle that was current before a long network round trip.
            with self._lock:
                if self.selected_game != "iracing":
                    raise ValueError("游戏已切换，请重新打开 Garage 61 面板。")
                identity = {key: self._state.get(key) for key in
                            ("session_id", "car_model", "track_name", "iracing_car_id", "iracing_track_id")}
            return {**catalog, "identity": identity, "selection": match_catalog(catalog, identity)}
        except Exception as exc:
            raise self._garage_error(exc) from None

    def garage61_find_laps(self, car_id: str | int, track_id: str | int) -> list[dict[str, Any]]:
        with self._lock:
            if self.selected_game != "iracing":
                raise ValueError("当前 Garage 61 数据入口仅用于 iRacing，请先切换游戏。")
        try:
            return self._garage61.find_laps(game_id="iracing", car_id=car_id, track_id=track_id, limit=30)
        except Exception as exc:
            raise self._garage_error(exc) from None

    def garage61_import_lap(self, lap_id: str, *, car_model: str | None = None,
                            track_name: str | None = None, columns: dict | None = None,
                            units: dict | None = None, track_length_m: float | None = None) -> dict[str, Any]:
        from garage61_importer import import_garage61_lap
        with self._lock:
            if self.selected_game != "iracing":
                raise ValueError("Garage 61 参考只能导入 iRacing 库。")
            car_model = car_model or self._state.get("car_model")
            track_name = track_name or self._state.get("track_name")
            track_length_m = track_length_m or self._state.get("track_length_m")
        if not car_model or not track_name:
            raise ValueError("请填入本地准确的车型代号与赛道布局，或先连接游戏读取这些标识。")
        try:
            return import_garage61_lap(self._storage(), self._garage61, lap_id,
                                      car_model=car_model, track_name=track_name,
                                      columns=columns, units=units, track_length_m=track_length_m)
        except Exception as exc:
            raise self._garage_error(exc) from None
