# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
# Modified for the AC-only V2.0 release.
"""Dependency-free Windows desktop fallback for Python installs without Tcl scripts."""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import logging
import os
from pathlib import Path
import struct
import time
from typing import Any
import uuid
import zlib

from desktop_app import (BackgroundTask, GAME_LABELS, PROJECT_DIR, STATUS_LABELS,
                         ensure_game_context, ensure_record_context, format_lap_time, local_path, read_report, report_markdown_path,
                         operation_result_message, runtime_task_message, status_message, personal_laps_text,
                         check_voice_result, SURFACE_MODES, SURFACE_HINT, AUTO_VOICE_LABEL,
                         recording_status_text, game_lap_time_text, lap_timer_label, surface_label, surface_status_text,
                         voice_choices, available_voice_records, voice_selection_hint, DEFAULT_VOICE_HINT,
                         start_race_with_applied_voice, RACE_VOICE_LOCK_HINT)
from desktop_app import (diagnostics_info, diagnostics_identity_text, export_diagnostics_local,
                         diagnostics_export_message, DIAGNOSTICS_UNAVAILABLE)

LOGGER = logging.getLogger(__name__)

WM_DESTROY, WM_SIZE, WM_CLOSE, WM_COMMAND, WM_TIMER = 2, 5, 16, 273, 275
WM_GETMINMAXINFO = 36
WM_SETFONT, BM_GETCHECK, BM_SETCHECK = 48, 240, 241
CB_ADDSTRING, CB_GETCURSEL, CB_SETCURSEL, CB_RESETCONTENT = 323, 327, 334, 331
EM_SETCUEBANNER = 0x1501
EM_SETLIMITTEXT = 0x00C5
WS_CHILD, WS_VISIBLE, WS_TABSTOP = 0x40000000, 0x10000000, 0x10000
WS_OVERLAPPEDWINDOW = 0x00CF0000
WS_BORDER, WS_VSCROLL = 0x00800000, 0x00200000
ES_MULTILINE, ES_AUTOVSCROLL, ES_READONLY, ES_PASSWORD = 4, 64, 2048, 32
BS_AUTOCHECKBOX, CBS_DROPDOWNLIST = 3, 3
LRESULT = ctypes.c_ssize_t
WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)


class WNDCLASSEXW(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.UINT), ("style", wintypes.UINT), ("lpfnWndProc", WNDPROC),
                ("cbClsExtra", ctypes.c_int), ("cbWndExtra", ctypes.c_int),
                ("hInstance", wintypes.HINSTANCE), ("hIcon", wintypes.HICON),
                ("hCursor", wintypes.HANDLE), ("hbrBackground", wintypes.HBRUSH),
                ("lpszMenuName", wintypes.LPCWSTR), ("lpszClassName", wintypes.LPCWSTR),
                ("hIconSm", wintypes.HICON)]


class OPENFILENAMEW(ctypes.Structure):
    _fields_ = [("lStructSize", wintypes.DWORD), ("hwndOwner", wintypes.HWND),
                ("hInstance", wintypes.HINSTANCE), ("lpstrFilter", wintypes.LPCWSTR),
                ("lpstrCustomFilter", wintypes.LPWSTR), ("nMaxCustFilter", wintypes.DWORD),
                ("nFilterIndex", wintypes.DWORD), ("lpstrFile", wintypes.LPWSTR),
                ("nMaxFile", wintypes.DWORD), ("lpstrFileTitle", wintypes.LPWSTR),
                ("nMaxFileTitle", wintypes.DWORD), ("lpstrInitialDir", wintypes.LPCWSTR),
                ("lpstrTitle", wintypes.LPCWSTR), ("Flags", wintypes.DWORD),
                ("nFileOffset", wintypes.WORD), ("nFileExtension", wintypes.WORD),
                ("lpstrDefExt", wintypes.LPCWSTR), ("lCustData", wintypes.LPARAM),
                ("lpfnHook", ctypes.c_void_p), ("lpTemplateName", wintypes.LPCWSTR),
                ("pvReserved", ctypes.c_void_p), ("dwReserved", wintypes.DWORD),
                ("FlagsEx", wintypes.DWORD)]


class MINMAXINFO(ctypes.Structure):
    _fields_ = [(name, wintypes.POINT) for name in
                ("reserved", "max_size", "max_position", "min_track", "max_track")]


def _api() -> tuple[Any, Any, Any]:
    if os.name != "nt":
        raise RuntimeError("原生桌面界面仅用于 Windows。")
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    comdlg32 = ctypes.WinDLL("comdlg32", use_last_error=True)
    user32.RegisterClassExW.argtypes = [ctypes.POINTER(WNDCLASSEXW)]
    user32.RegisterClassExW.restype = wintypes.ATOM
    user32.CreateWindowExW.argtypes = [wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR,
                                       wintypes.DWORD, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                       ctypes.c_int, wintypes.HWND, wintypes.HMENU,
                                       wintypes.HINSTANCE, ctypes.c_void_p]
    user32.CreateWindowExW.restype = wintypes.HWND
    user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    user32.DefWindowProcW.restype = LRESULT
    user32.SendMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    user32.SendMessageW.restype = LRESULT
    user32.SetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPCWSTR]
    user32.SetWindowTextW.restype = wintypes.BOOL
    user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetWindowTextW.restype = ctypes.c_int
    user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
    user32.GetWindowTextLengthW.restype = ctypes.c_int
    user32.EnableWindow.argtypes = [wintypes.HWND, wintypes.BOOL]
    user32.EnableWindow.restype = wintypes.BOOL
    user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.UpdateWindow.argtypes = [wintypes.HWND]
    user32.DestroyWindow.argtypes = [wintypes.HWND]
    user32.SetTimer.argtypes = [wintypes.HWND, ctypes.c_size_t, wintypes.UINT, ctypes.c_void_p]
    user32.SetTimer.restype = ctypes.c_size_t
    user32.KillTimer.argtypes = [wintypes.HWND, ctypes.c_size_t]
    user32.PostQuitMessage.argtypes = [ctypes.c_int]
    user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
    user32.GetMessageW.restype = wintypes.BOOL
    user32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
    user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
    user32.DispatchMessageW.restype = LRESULT
    user32.MessageBoxW.argtypes = [wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.UINT]
    user32.GetClientRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    user32.MoveWindow.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.BOOL]
    user32.LoadCursorW.argtypes = [wintypes.HINSTANCE, ctypes.c_void_p]
    user32.LoadCursorW.restype = wintypes.HANDLE
    kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
    kernel32.GetModuleHandleW.restype = wintypes.HMODULE
    comdlg32.GetOpenFileNameW.argtypes = [ctypes.POINTER(OPENFILENAMEW)]
    comdlg32.GetOpenFileNameW.restype = wintypes.BOOL
    return user32, kernel32, comdlg32


def render_status(state: dict[str, Any], *, task: str = "", error: str = "") -> str:
    message = status_message(state)
    parts = [str(message)]
    if task:
        parts.append(task)
    if error or state.get("error"):
        parts.append("提示：" + str(error or state["error"]))
    return "\r\n\r\n".join(parts)


def capture_own_window(hwnd: int, output_path: str | Path) -> None:
    """Print only the supplied application's own HWND; never capture the desktop."""
    output = local_path(output_path)
    user32, _, _ = _api()
    gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
    user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    user32.GetWindowDC.argtypes = [wintypes.HWND]
    user32.GetWindowDC.restype = wintypes.HDC
    user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
    user32.PrintWindow.argtypes = [wintypes.HWND, wintypes.HDC, wintypes.UINT]
    user32.PrintWindow.restype = wintypes.BOOL
    gdi32.CreateCompatibleDC.argtypes = [wintypes.HDC]
    gdi32.CreateCompatibleDC.restype = wintypes.HDC
    gdi32.CreateCompatibleBitmap.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int]
    gdi32.CreateCompatibleBitmap.restype = wintypes.HBITMAP
    gdi32.SelectObject.argtypes = [wintypes.HDC, wintypes.HANDLE]
    gdi32.SelectObject.restype = wintypes.HANDLE
    gdi32.DeleteObject.argtypes = [wintypes.HANDLE]
    gdi32.DeleteDC.argtypes = [wintypes.HDC]
    gdi32.GetDIBits.argtypes = [wintypes.HDC, wintypes.HBITMAP, wintypes.UINT, wintypes.UINT,
                               ctypes.c_void_p, ctypes.c_void_p, wintypes.UINT]
    gdi32.GetDIBits.restype = ctypes.c_int
    rect = wintypes.RECT()
    if not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
        raise ctypes.WinError(ctypes.get_last_error())
    width, height = rect.right - rect.left, rect.bottom - rect.top
    if width <= 0 or height <= 0 or width * height > 16_000_000:
        raise ValueError("自检窗口尺寸异常。")
    window_dc = user32.GetWindowDC(hwnd)
    memory_dc = gdi32.CreateCompatibleDC(window_dc)
    bitmap = gdi32.CreateCompatibleBitmap(window_dc, width, height)
    if not window_dc or not memory_dc or not bitmap:
        raise ctypes.WinError(ctypes.get_last_error())
    old_bitmap = None
    try:
        old_bitmap = gdi32.SelectObject(memory_dc, bitmap)
        if not user32.PrintWindow(hwnd, memory_dc, 0):
            raise ctypes.WinError(ctypes.get_last_error())
        gdi32.SelectObject(memory_dc, old_bitmap)
        old_bitmap = None
        buffer = ctypes.create_string_buffer(width * height * 4)
        header = ctypes.create_string_buffer(struct.pack("<IiiHHIIiiII", 40, width, -height,
                                                        1, 32, 0, len(buffer), 0, 0, 0, 0))
        if gdi32.GetDIBits(memory_dc, bitmap, 0, height, buffer, header, 0) != height:
            raise ctypes.WinError(ctypes.get_last_error())
        raw = buffer.raw
    finally:
        if old_bitmap:
            gdi32.SelectObject(memory_dc, old_bitmap)
        gdi32.DeleteObject(bitmap)
        gdi32.DeleteDC(memory_dc)
        user32.ReleaseDC(hwnd, window_dc)
    rgba = bytearray(len(raw))
    rgba[0::4], rgba[1::4], rgba[2::4] = raw[2::4], raw[1::4], raw[0::4]
    rgba[3::4] = b"\xff" * (width * height)
    stride = width * 4
    scanlines = b"".join(b"\0" + rgba[start:start + stride] for start in range(0, len(rgba), stride))

    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xffffffff)

    png = (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0))
           + chunk(b"IDAT", zlib.compress(scanlines)) + chunk(b"IEND", b""))
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_bytes(png)


class NativeDesktop:

    """Stock Win32 controls; one background task and a 500 ms refresh timer."""

    race_viewer = None
    _race_page = None

    def __init__(self, controller: Any, *, smoke_test: bool = False,
                 screenshot_path: str | Path | None = None, race_viewer=None) -> None:
        self.controller = controller
        self.race_viewer = race_viewer
        self.smoke_test = smoke_test
        self.started_at = time.monotonic()
        self.screenshot_path = local_path(screenshot_path) if screenshot_path else None
        self._captured = False
        self.user32, self.kernel32, self.comdlg32 = _api()
        self.gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
        self.gdi32.CreateFontW.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                          ctypes.c_int, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
                                          wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
                                          wintypes.DWORD, wintypes.LPCWSTR]
        self.gdi32.CreateFontW.restype = wintypes.HANDLE
        self.gdi32.DeleteObject.argtypes = [wintypes.HANDLE]
        self.fonts = {"normal": self.gdi32.CreateFontW(-17, 0, 0, 0, 400, 0, 0, 0, 1, 0, 0, 5, 0, "Microsoft YaHei UI"),
                      "title": self.gdi32.CreateFontW(-24, 0, 0, 0, 700, 0, 0, 0, 1, 0, 0, 5, 0, "Microsoft YaHei UI"),
                      "number": self.gdi32.CreateFontW(-21, 0, 0, 0, 700, 0, 0, 0, 1, 0, 0, 5, 0, "Microsoft YaHei UI")}
        self.instance = self.kernel32.GetModuleHandleW(None)
        self.tasks = BackgroundTask()
        self.voice_tasks = BackgroundTask()
        self.voice_options = voice_choices([])
        self.hwnd = None
        self.controls: dict[str, int] = {}
        self.actions: dict[int, Any] = {}
        self.action_handles: list[int] = []
        self.report_edits: dict[int, int] = {}
        self.snapshot: dict[str, Any] = {}
        self.input_game = controller.snapshot().get("game_id", "ac")
        self.task_message = ""
        self.error = ""
        self.closing = False
        self.close_started = False
        self.destroyed = False
        self.callback_errors: list[str] = []
        self.stop_requested = False
        self.diagnostics_panel: dict[str, Any] | None = None
        self.child_windows: set[int] = set()
        self.panel_actions: dict[int, list[tuple[int, int]]] = {}
        self.next_panel_action = 1000
        self._wndproc = WNDPROC(self._window_proc)
        self.class_name = "LocalRaceCoach_" + uuid.uuid4().hex
        definition = WNDCLASSEXW()
        definition.cbSize = ctypes.sizeof(definition)
        definition.lpfnWndProc = self._wndproc
        definition.hInstance = self.instance
        definition.hCursor = self.user32.LoadCursorW(None, ctypes.c_void_p(32512))
        definition.hbrBackground = ctypes.cast(ctypes.c_void_p(16), wintypes.HBRUSH)
        definition.lpszClassName = self.class_name
        if not self.user32.RegisterClassExW(ctypes.byref(definition)):
            raise ctypes.WinError(ctypes.get_last_error())

    def _window(self, class_name: str, text: str, style: int, x: int, y: int,
                width: int, height: int, parent=None, identifier=0, extended=0):
        handle = self.user32.CreateWindowExW(extended, class_name, text, style,
                                              x, y, width, height, parent, identifier,
                                              self.instance, None)
        if not handle:
            raise ctypes.WinError(ctypes.get_last_error())
        self.user32.SendMessageW(handle, WM_SETFONT, self.fonts["normal"], 1)
        return handle

    def _control(self, name: str, kind: str, text: str, x: int, y: int, width: int,
                 height=24, extra=0, identifier=0):
        handle = self._window(kind, text, WS_CHILD | WS_VISIBLE | extra, x, y, width, height,
                              self.hwnd, identifier)
        self.controls[name] = handle
        return handle

    def _button(self, name: str, text: str, x: int, y: int, width: int, action: Any):
        identifier = 100 + len(self.actions)
        handle = self._control(name, "BUTTON", text, x, y, width, 30, WS_TABSTOP, identifier)
        self.actions[identifier] = action
        self.action_handles.append(handle)
        return handle

    def _text(self, name: str) -> str:
        handle = self.controls[name]
        buffer = ctypes.create_unicode_buffer(self.user32.GetWindowTextLengthW(handle) + 1)
        self.user32.GetWindowTextW(handle, buffer, len(buffer))
        return buffer.value

    def _set(self, name: str, text: Any) -> None:
        self.user32.SetWindowTextW(self.controls[name], str(text))

    def _message(self, title: str, message: str, *, error=False) -> None:
        self.user32.MessageBoxW(self.hwnd, message, title, 0x10 if error else 0x40)

    def _choose_surface(self, hwnd: int, title: str, message: str) -> str | None:
        choice = self.user32.MessageBoxW(hwnd, message + "\r\n\r\n是＝干地　否＝湿地", title, 0x223)
        return {6: "dry", 7: "wet"}.get(choice)

    def _fail(self, exc: Exception | str) -> None:
        if isinstance(exc, BaseException):
            LOGGER.exception("Native desktop operation failed", exc_info=(type(exc), exc, exc.__traceback__))
        else:
            LOGGER.error("Native desktop operation failed: %s", exc)
        self.error = str(exc)
        if not self.closing and not self.smoke_test:
            self._message("操作未完成", self.error, error=True)

    def _job(self, name: str, action: Any, callback=None) -> None:
        if self.closing:
            return
        if not self.tasks.submit(name, action, callback):
            self.task_message = "请等待当前操作完成。"
            return
        self.task_message, self.error = name + "…", ""
        self._enable_actions(False)

    def _race_active(self) -> bool:
        return ((self._race_page is not None and self._race_page.connection is not None)
                or (self.race_viewer is not None and self.race_viewer.running))

    def _enable_actions(self, enabled: bool) -> None:
        for handle in self.action_handles:
            self.user32.EnableWindow(handle, bool(enabled))
        running = bool(self.snapshot.get("running"))
        racing = self._race_active()
        for name, allowed in (("start", enabled and not running and not racing),
                              ("ai_race", enabled and not running and not racing),
                              ("stop", running and not self.closing and not self.stop_requested),
                              ("test_voice", enabled and not running and not racing),
                              ("style", enabled and not racing),
                              ("voice_choice", enabled and not racing)):
            if name in self.controls:
                self.user32.EnableWindow(self.controls[name], allowed)
        panel = getattr(self, "diagnostics_panel", None)
        if panel:
            for name, method in (("save", "set_device_alias"), ("export", "export_diagnostics")):
                self.user32.EnableWindow(panel["controls"][name], bool(enabled and panel.get("enabled", True) and callable(getattr(self.controller, method, None))))

    def build(self) -> None:
        self.hwnd = self._window(self.class_name, "本地赛车语音教练 · V2.0 · Windows 原生轻量版",
                                  WS_OVERLAPPEDWINDOW, -2147483648, -2147483648, 1020, 790)
        games = GAME_LABELS["ac"]
        self._control("title", "STATIC", "本地赛车语音教练  |  " + games, 22, 14, 950, 34)
        self.user32.SendMessageW(self.controls["title"], WM_SETFONT, self.fonts["title"], 1)
        self._control("subtitle", "STATIC", "低占用 · 本地记录与参考 · 中文女声鼓励 · 首次打开不会自动连接或播音", 22, 50, 950)
        self._button("start", "开始连接", 330, 82, 120, self._start)
        self._button("stop", "停止教练", 460, 82, 120, self._stop)
        if self.race_viewer is not None:
            self._button("ai_race", "AI多车竞赛", 420, 100, 160, self._toggle_race_viewer)
            self._button("ai_archive", "AI 比赛归档", 585, 100, 125, self._race_archive)
        self._control("connection", "STATIC", "", 22, 156, 950)
        self._control("identity", "STATIC", "", 22, 185, 950, 40)
        self._control("current", "STATIC", "", 22, 228, 300, 40)
        self._control("last", "STATIC", "", 350, 228, 300, 40)
        self._control("best", "STATIC", "", 670, 228, 300, 40)
        for name in ("current", "last", "best"):
            self.user32.SendMessageW(self.controls[name], WM_SETFONT, self.fonts["number"], 1)
        self._control("reference", "STATIC", "", 22, 283, 950, 30)
        self._control("recording", "STATIC", "", 22, 308, 950, 24)
        self._control("voice", "BUTTON", "开启语音", 22, 326, 150, 25,
                      WS_TABSTOP | BS_AUTOCHECKBOX, 200)
        self._control("game_subtitles", "BUTTON", "游戏顶部字幕", 598, 68, 145, 26,
                      WS_TABSTOP | BS_AUTOCHECKBOX, 204)
        self._control("brake_cues", "BUTTON", "新手刹车提示", 598, 98, 145, 26,
                      WS_TABSTOP | BS_AUTOCHECKBOX, 205)
        self._control("style_label", "STATIC", "表达风格：", 190, 329, 92)
        style = self._control("style", "COMBOBOX", "", 285, 325, 150, 110,
                               WS_TABSTOP | CBS_DROPDOWNLIST, 201)
        for value in ("亲切鼓励", "简洁工程师"):
            buffer = ctypes.create_unicode_buffer(value)
            self.user32.SendMessageW(style, CB_ADDSTRING, 0, ctypes.cast(buffer, ctypes.c_void_p).value)
        self._control("voice_hint", "STATIC", "测试前先停止教练", 555, 326, 350)
        self._control("voice_choice_label", "STATIC", "声音：", 22, 358, 60)
        voice_choice = self._control("voice_choice", "COMBOBOX", "", 82, 354, 410, 160,
                                     WS_TABSTOP | CBS_DROPDOWNLIST, 203)
        buffer = ctypes.create_unicode_buffer(AUTO_VOICE_LABEL)
        self.user32.SendMessageW(voice_choice, CB_ADDSTRING, 0, ctypes.cast(buffer, ctypes.c_void_p).value)
        self._control("voice_change_hint", "STATIC", DEFAULT_VOICE_HINT, 500, 358, 460)
        self._control("surface_label", "STATIC", "路面：", 22, 329, 48)
        surface = self._control("surface_mode", "COMBOBOX", "", 70, 326, 92, 106,
                                WS_TABSTOP | CBS_DROPDOWNLIST, 202)
        for label in SURFACE_MODES.values():
            buffer = ctypes.create_unicode_buffer(label)
            self.user32.SendMessageW(surface, CB_ADDSTRING, 0, ctypes.cast(buffer, ctypes.c_void_p).value)
        self._control("surface_status", "STATIC", "", 172, 329, 360)
        self._button("test_voice", "测试女声", 445, 323, 100,
                     self._test_voice)
        self._button("recent", "查看最近报告", 297, 450, 140, self._recent_report)
        self._button("diagnostics", "日志与设备", 607, 450, 150, self._diagnostics)
        self._button("laps", "个人圈列表", 22, 492, 130, self._personal_laps)
        self._control("lap_label", "STATIC", "个人圈 ID：", 22, 496, 165)
        self._control("lap_id", "EDIT", "", 190, 492, 80, 27, WS_BORDER | WS_TABSTOP)
        self._control("ref_label", "STATIC", "对比圈 ID：", 285, 496, 155)
        self._control("ref_id", "EDIT", "", 445, 492, 140, 27, WS_BORDER | WS_TABSTOP)
        for name, cue in (("lap_id", "最新"), ("ref_id", "自动")):
            buffer = ctypes.create_unicode_buffer(cue)
            self.user32.SendMessageW(self.controls[name], EM_SETCUEBANNER, 1, ctypes.cast(buffer, ctypes.c_void_p).value)
        self._button("review", "生成复盘", 600, 491, 115, self._review)
        self._control("messages", "EDIT", "", 22, 540, 950, 160,
                      WS_BORDER | WS_VSCROLL | ES_MULTILINE | ES_AUTOVSCROLL | ES_READONLY)
        self.voice_tasks.submit("读取声线", lambda: available_voice_records(self.controller), self._voices_loaded)
        self._refresh()
        self._layout_main()
        if not self.user32.SetTimer(self.hwnd, 1, 500, None):
            raise ctypes.WinError(ctypes.get_last_error())
        self.user32.ShowWindow(self.hwnd, 5)
        self.user32.UpdateWindow(self.hwnd)

    def _layout_main(self, width: int | None = None, height: int | None = None) -> None:
        if width is None or height is None:
            rect = wintypes.RECT()
            self.user32.GetClientRect(self.hwnd, ctypes.byref(rect))
            width, height = rect.right, rect.bottom
        left, content = 22, max(740, width - 44)

        def move(name, x, y, w, h=24):
            if name in self.controls:
                self.user32.MoveWindow(self.controls[name], x, y, w, h, True)

        for name, y, h in (("title", 8, 32), ("subtitle", 42, 24), ("switch_hint", 100, 24),
                           ("connection", 124, 24), ("identity", 148, 24), ("reference", 214, 24),
                           ("recording", 240, 24)):
            move(name, left, y, content, h)
        game_controls = (("start", 22, 120), ("stop", 152, 120))
        for name, x, w in game_controls:
            move(name, x, 66, w, 30)
        if "ai_race" in self.controls:
            move("ai_race", left + content - 160, 99, 160, 30)
            move("ai_archive", left + content - 290, 99, 125, 30)
        column = content // 3
        for index, name in enumerate(("current", "last", "best")):
            move(name, left + index * column, 178, column - 8, 34)
        for name, x, y, w, h in (("voice", 22, 268, 140, 25), ("style_label", 174, 270, 92, 24),
                                 ("style", 266, 266, 140, 110), ("test_voice", 416, 264, 100, 30),
                                 ("voice_hint", 526, 270, content - 504, 24),
                                 ("voice_choice_label", 22, 302, 60, 24),
                                 ("voice_choice", 82, 298, min(410, content - 370), 160),
                                 ("voice_change_hint", min(502, content - 278), 302, 310, 24)):
            move(name, x, y, w, h)
        move("surface_label", 22, 330, 48)
        move("surface_mode", 70, 326, 92, 106)
        move("surface_status", 172, 330, content - 150)
        offset = -54
        buttons = (("recent", 135), ("diagnostics", 130))
        x = left
        for name, size in buttons:
            if name in self.controls:
                move(name, x, 420 + offset, size, 30)
                x += size + 8
        for name, x, w in (("laps", 22, 125), ("lap_label", 153, 80), ("lap_id", 237, 48),
                           ("ref_label", 291, 80), ("ref_id", 375, 95),
                           ("review", 478, 90)):
            move(name, x, 458 + offset, w, 27 if name.endswith("id") else 30)
        message_y = 496 + offset
        move("messages", left, message_y, content, max(55, height - message_y - 16))

    def _diagnostics(self) -> None:
        if self.diagnostics_panel:
            self.user32.ShowWindow(self.diagnostics_panel["hwnd"], 5)
            return
        self._job("读取日志与设备", lambda: diagnostics_info(self.controller), self._diagnostics_window)

    def _diagnostics_window(self, initial: dict[str, Any]) -> None:
        panel: dict[str, Any] = {"controls": {}}
        handle = self._window(self.class_name, "日志与设备", WS_OVERLAPPEDWINDOW,
                              -2147483648, -2147483648, 900, 720, self.hwnd)
        panel["hwnd"] = handle
        self.diagnostics_panel = panel
        self.panel_actions[handle] = []

        def control(name, kind, text, extra=0):
            value = self._window(kind, text, WS_CHILD | WS_VISIBLE | extra,
                                 18, 12, 820, 26, handle)
            panel["controls"][name] = value
            return value

        def read(name):
            value = panel["controls"][name]
            buffer = ctypes.create_unicode_buffer(self.user32.GetWindowTextLengthW(value) + 1)
            self.user32.GetWindowTextW(value, buffer, len(buffer))
            return buffer.value

        def alive():
            return self.diagnostics_panel is panel and not self.destroyed

        def put(name, text):
            if alive():
                value = str(text).replace("\r\n", "\n").replace("\n", "\r\n")
                self.user32.SetWindowTextW(panel["controls"][name], value)

        def render(info, *, update_alias=False):
            if not alive():
                return
            panel["enabled"] = info.get("enabled", True)
            put("device", info.get("device_id") or "—")
            put("identity", diagnostics_identity_text(info))
            put("logs", info.get("logs") or "暂无运行日志。")
            if update_alias:
                put("alias", info.get("device_alias") or "")
            if info.get("enabled") is False:
                put("status", info.get("message") or info.get("logs") or DIAGNOSTICS_UNAVAILABLE)

        def save():
            captured_alias = read("alias")

            def complete(info):
                if alive():
                    render(info, update_alias=True)
                    put("status", "设备别名已保存。")

            self._job("保存设备别名", lambda: self.controller.set_device_alias(captured_alias), complete)

        def refresh():
            self._job("刷新运行日志", lambda: diagnostics_info(self.controller), render)

        def export():
            captured_note = read("note")

            def complete(path):
                if alive():
                    put("status", diagnostics_export_message(path))

            self._job("导出诊断包", lambda: export_diagnostics_local(self.controller, captured_note), complete)

        control("device_label", "STATIC", "自动设备编号：")
        control("device", "EDIT", str(initial.get("device_id") or "—"), WS_BORDER | ES_READONLY)
        control("alias_label", "STATIC", "设备别名：")
        control("alias", "EDIT", str(initial.get("device_alias") or ""), WS_BORDER | WS_TABSTOP)
        control("alias_hint", "STATIC", "例如店A-01；设备编号由软件自动生成。")
        control("identity", "EDIT", "", ES_MULTILINE | ES_READONLY | ES_AUTOVSCROLL | WS_VSCROLL)
        control("logs_label", "STATIC", "当前会话近期日志（只读）；导出含本机保留的轮转日志")
        log_handle = control("logs", "EDIT", "", WS_BORDER | ES_MULTILINE | ES_READONLY | ES_AUTOVSCROLL | WS_VSCROLL)
        self.user32.SendMessageW(log_handle, EM_SETLIMITTEXT, 1_000_000, 0)
        control("note_label", "STATIC", "问题发生时间 / 现象：")
        control("note", "EDIT", "", WS_BORDER | WS_TABSTOP | ES_MULTILINE | ES_AUTOVSCROLL | WS_VSCROLL)
        control("status", "EDIT", "仅本地保存；运行日志只读，不改变游戏或删除数据，不自动上传。",
                ES_MULTILINE | ES_READONLY | ES_AUTOVSCROLL | WS_VSCROLL)
        for name, title, action in (("save", "保存别名", save), ("refresh", "刷新日志", refresh), ("export", "导出诊断包", export)):
            identifier = self.next_panel_action
            self.next_panel_action += 1
            value = self._window("BUTTON", title, WS_CHILD | WS_VISIBLE | WS_TABSTOP,
                                 18, 12, 140, 30, handle, identifier)
            panel["controls"][name] = value
            self.actions[identifier] = action
            self.action_handles.append(value)
            self.panel_actions[handle].append((identifier, value))
        render(initial)
        self._layout_diagnostics()
        self._enable_actions(not self.tasks.busy and not self.closing)
        self.user32.ShowWindow(handle, 5)
        self.user32.UpdateWindow(handle)

    def _layout_diagnostics(self) -> None:
        panel = self.diagnostics_panel
        if not panel:
            return
        rect = wintypes.RECT()
        self.user32.GetClientRect(panel["hwnd"], ctypes.byref(rect))
        content = max(640, rect.right - 36)
        note_label_y = rect.bottom - 234

        def move(name, x, y, w, h=24):
            self.user32.MoveWindow(panel["controls"][name], x, y, w, h, True)

        for name, x, y, w, h in (("device_label", 18, 16, 126, 24), ("device", 146, 12, content - 128, 27),
                                 ("alias_label", 18, 51, 126, 24), ("alias", 146, 47, content - 128, 27),
                                 ("alias_hint", 146, 78, content - 128, 24),
                                 ("identity", 18, 108, content, 100), ("logs_label", 18, 216, content, 24),
                                 ("logs", 18, 244, content, max(84, note_label_y - 254)),
                                 ("note_label", 18, note_label_y, content, 24),
                                 ("note", 18, note_label_y + 28, content, 68),
                                 ("save", 18, rect.bottom - 128, 130, 30),
                                 ("refresh", 158, rect.bottom - 128, 130, 30),
                                 ("export", 298, rect.bottom - 128, 150, 30),
                                 ("status", 18, rect.bottom - 88, content, 76)):
            move(name, x, y, w, h)


    def _start(self) -> None:
        if self.controller.snapshot().get("running") or (self.race_viewer is not None and self.race_viewer.running):
            return
        self.stop_requested = False

        def start():
            install = self.race_viewer.prepare_probe() if self.race_viewer is not None else {}
            self.controller.start()
            return install

        def started(install):
            if install.get("changed") or install.get("ok") is False:
                self.task_message += " 自动路面：" + install["message"]

        self._job("开始连接", start, started)

    def _toggle_race_viewer(self) -> None:
        if self.controller.snapshot().get("running") or self._race_active():
            return
        self._job("AI多车竞赛", lambda: start_race_with_applied_voice(self.controller, self.race_viewer),
                  self._show_race_page)

    def _show_race_page(self, _) -> None:
        try:
            if self._race_page is None:
                self._race_page = self.race_viewer.page.NativeRacePage(self, self.race_viewer, self._return_from_race)
            self._race_page.open()
        except Exception:
            self._job("退出AI多车竞赛", self.race_viewer.close)
            raise

    def _return_from_race(self) -> None:
        self._job("退出AI多车竞赛", self.race_viewer.close, lambda _: self._race_page.close())

    def _stop(self) -> None:
        if not self.controller.snapshot().get("running"):
            self.task_message = "教练已停止。"
            return
        self.controller.stop()
        self.stop_requested = True
        self.task_message = "正在停止采集并排空已经完成的圈。"
        self._enable_actions(not self.tasks.busy and not self.closing)

    def _test_voice(self) -> None:
        if self._race_active():
            self.task_message = RACE_VOICE_LOCK_HINT
            return
        if self.controller.snapshot().get("running"):
            self.task_message = "请先停止教练，再测试女声。"
            return
        selection = self.user32.SendMessageW(self.controls["style"], CB_GETCURSEL, 0, 0)
        self.controller.set_voice_style("friendly" if selection == 0 else "engineer")
        self._voice_selection_changed()
        self._job("测试女声", self.controller.test_voice, check_voice_result)

    def _voices_loaded(self, records: list[dict[str, Any]]) -> None:
        self.voice_options = voice_choices(records)
        combo = self.controls["voice_choice"]
        self.user32.SendMessageW(combo, CB_RESETCONTENT, 0, 0)
        for label, _ in self.voice_options:
            buffer = ctypes.create_unicode_buffer(label)
            self.user32.SendMessageW(combo, CB_ADDSTRING, 0, ctypes.cast(buffer, ctypes.c_void_p).value)

    def _voice_selection_changed(self) -> None:
        if self._race_active():
            self.task_message = RACE_VOICE_LOCK_HINT
            return
        setter = getattr(self.controller, "set_voice_id", None)
        if callable(setter):
            index = self.user32.SendMessageW(self.controls["voice_choice"], CB_GETCURSEL, 0, 0)
            identifier = self.voice_options[index][1] if 0 <= index < len(self.voice_options) else None
            setter(identifier)
            self._set("voice_change_hint", voice_selection_hint(self.voice_options, identifier))


    def _personal_laps(self) -> None:
        self._job("读取个人圈", self.controller.get_laps, self._personal_laps_window)

    def _race_archive(self):
        viewer = self.race_viewer
        customer = self.controller.snapshot()["customer_id"]

        def show(rows):
            if customer != self.controller.snapshot()["customer_id"]:
                return
            if not rows:
                self._message("AI 比赛归档", "当前客户还没有 AC 离线 AI 比赛记录。")
                return
            handle = self._window(self.class_name, "AI 比赛归档", WS_OVERLAPPEDWINDOW,
                                  -2147483648, -2147483648, 880, 480, self.hwnd)
            self.child_windows.add(handle)
            listing = self._window("LISTBOX", "", WS_CHILD | WS_VISIBLE | WS_BORDER | WS_VSCROLL | WS_TABSTOP,
                                   16, 18, 820, 325, handle)
            for row in rows:
                values = viewer.archive.race_columns(row)
                label = "{}  |  {}  |  {} 圈  |  {}  |  {}".format(*values)
                buf = ctypes.create_unicode_buffer(label)
                self.user32.SendMessageW(listing, 0x0180, 0, ctypes.cast(buf, ctypes.c_void_p).value)
            self.user32.SendMessageW(listing, 0x0186, 0, 0)

            def export():
                index = self.user32.SendMessageW(listing, 0x0188, 0, 0)
                if index < 0 or customer != self.controller.snapshot()["customer_id"]:
                    return
                choice = self.user32.MessageBoxW(handle, "同时导出 CSP Lua 原始数据？", "导出所选电台记录", 0x123)
                if choice not in (6, 7):
                    return
                sid = rows[index]["session_id"]
                self._job("导出所选电台记录", lambda: viewer.export_records(customer, sid, choice == 6),
                          lambda result: self._message("AI 比赛归档", result))

            identifier = self.next_panel_action
            self.next_panel_action += 1
            button = self._window("BUTTON", "导出所选电台记录", WS_CHILD | WS_VISIBLE | WS_TABSTOP,
                                  16, 362, 200, 34, handle, identifier)
            self.actions[identifier] = export
            self.action_handles.append(button)
            self.panel_actions[handle] = [(identifier, button)]
            self.user32.ShowWindow(handle, 5)

        self._job("读取 AI 比赛归档", lambda: viewer.archive.list_races(viewer.folder.parent, customer), show)

    def _personal_laps_window(self, records) -> None:
        if not records:
            self._message("个人历史圈", "尚无已保存完整圈；请先完成有效驾驶圈。")
            return
        expected = self.controller.snapshot()
        handle = self._window(self.class_name, "选择个人历史圈", WS_OVERLAPPEDWINDOW,
                              -2147483648, -2147483648, 940, 610, self.hwnd)
        self.child_windows.add(handle)
        self.panel_actions[handle] = []
        self._window("STATIC", "选择完整圈后点击下方按钮，会填入主窗口圈 ID；随后可生成复盘。",
                     WS_CHILD | WS_VISIBLE, 18, 16, 880, 50, handle)
        listing = self._window("LISTBOX", "", WS_CHILD | WS_VISIBLE | WS_BORDER | WS_VSCROLL | WS_TABSTOP | 1,
                               18, 78, 880, 390, handle)
        ordered = [dict(item) for item in reversed(records)]

        def render(index=0):
            self.user32.SendMessageW(listing, 0x0184, 0, 0)
            for item in ordered:
                text = (f"ID {item['id']}  |  Lap {item.get('lap_number', '?')}  |  "
                        f"{format_lap_time(item.get('lap_time'))}  |  {surface_label(item.get('surface'))}  |  "
                        f"{item.get('car_model', '')}  |  {item.get('track_name', '')}")
                buffer = ctypes.create_unicode_buffer(text)
                self.user32.SendMessageW(listing, 0x0180, 0, ctypes.cast(buffer, ctypes.c_void_p).value)
            self.user32.SendMessageW(listing, 0x0186, index, 0)

        def selected():
            ensure_record_context(expected, self.controller.snapshot())
            index = self.user32.SendMessageW(listing, 0x0188, 0, 0)
            if index < 0 or index >= len(ordered):
                raise ValueError("请先选择一个完整圈。")
            return index, ordered[index]

        def choose():
            _, lap = selected()
            self._set("lap_id", lap["id"])
            self.task_message = f"已选择个人圈 {lap['id']}，可点击生成复盘。"
            self.user32.DestroyWindow(handle)

        def classify():
            index, lap = selected()
            if lap.get("surface") in ("dry", "wet"):
                raise ValueError("该圈的路面已明确。")
            if self.controller.snapshot().get("running"):
                raise ValueError("请先停止教练，再标记已保存圈的路面。")
            surface = self._choose_surface(handle, "标记历史圈路面", f"请选择个人圈 {lap['id']} 实际使用的路面。")
            if surface is None:
                return

            def work():
                return self.controller.classify_lap_surface(lap["id"], surface,
                    expected_customer_id=expected.get("customer_id"), expected_game_id=expected.get("game_id"))

            def complete(found):
                if not found:
                    raise ValueError("该个人圈已不存在。")
                if handle in self.child_windows:
                    ensure_record_context(expected, self.controller.snapshot())
                    lap["surface"] = surface
                    render(index)
                self.task_message = f"个人圈 {lap['id']} 已标记为{surface_label(surface)}。"

            self._job("标记历史圈路面", work, complete)

        render()
        for x, title, action in ((18, "使用选中的圈", choose), (260, "标记所选圈路面", classify)):
            identifier = self.next_panel_action
            self.next_panel_action += 1
            button = self._window("BUTTON", title, WS_CHILD | WS_VISIBLE | WS_TABSTOP,
                                  x, 490, 230, 35, handle, identifier)
            self.actions[identifier] = action
            self.action_handles.append(button)
            self.panel_actions[handle].append((identifier, button))
        self.user32.ShowWindow(handle, 5)
        self.user32.UpdateWindow(handle)

    def _recent_report(self) -> None:
        value = self.snapshot.get("last_report")
        if not value:
            raise ValueError("还没有最近报告；请先完成有效圈或生成复盘。")

        def work():
            path = report_markdown_path(value)
            return path, read_report(path)

        self._job("读取报告", work, lambda result: self._document(result[0].name, result[1]))

    def _review(self) -> None:
        ensure_game_context(self.input_game, self.controller.snapshot().get("game_id", "ac"))
        raw_lap, raw_reference = self._text("lap_id").strip(), self._text("ref_id").strip()
        lap_id = int(raw_lap) if raw_lap else None
        if lap_id is not None and lap_id < 1:
            raise ValueError("个人圈 ID 必须为正整数。")
        reference_id = int(raw_reference) if raw_reference.isdecimal() else raw_reference or None

        def work():
            path = report_markdown_path(self.controller.review_lap(lap_id, reference_id))
            return path, read_report(path)

        self._job("生成复盘", work, lambda result: self._document(result[0].name, result[1]))


    def _document(self, title: str, content: str) -> None:
        handle = self._window(self.class_name, title, WS_OVERLAPPEDWINDOW,
                               -2147483648, -2147483648, 920, 680, self.hwnd)
        edit = self._window("EDIT", "", WS_CHILD | WS_VISIBLE | WS_VSCROLL | ES_MULTILINE | ES_AUTOVSCROLL | ES_READONLY,
                            0, 0, 900, 630, handle)
        self.user32.SendMessageW(edit, 197, 1024 * 1024, 0)  # EM_SETLIMITTEXT
        self.user32.SetWindowTextW(edit, content.replace("\r\n", "\n").replace("\n", "\r\n"))
        self.report_edits[handle] = edit
        self.user32.ShowWindow(handle, 5)
        self.user32.UpdateWindow(handle)

    def request_close(self) -> None:
        if not self.closing:
            self.closing = True
            self.task_message = "正在停止教练并保存已经完成的圈…"
            self.controller.stop()
            self._enable_actions(False)

    def _finish_close(self, finished) -> None:
        if finished is False:
            self.closing = self.close_started = False
            raise RuntimeError("后台仍在退出，请稍后再次关闭窗口。")
        self.user32.DestroyWindow(self.hwnd)

    def _refresh(self) -> None:
        voice_result = self.voice_tasks.poll()
        if voice_result is not None and not self.closing:
            if voice_result.error:
                self.error = "读取声线失败，仍可选择自动中文：" + str(voice_result.error)
            elif voice_result.callback:
                voice_result.callback(voice_result.value)
        result = self.tasks.poll()
        if result is not None:
            self.task_message = operation_result_message(result.name, result.error)
            if result.error:
                if result.name == "关闭教练":
                    self.closing = self.close_started = False
                self._fail(result.error)
            elif result.callback and (not self.closing or result.name == "关闭教练"):
                try:
                    result.callback(result.value)
                except Exception as exc:
                    self.task_message = operation_result_message(result.name, exc)
                    self._fail(exc)
        if self.destroyed:
            return
        previous = self.snapshot
        self.snapshot = self.controller.snapshot()
        self.task_message = runtime_task_message(previous, self.snapshot, self.task_message)
        if not self.snapshot.get("running"):
            self.stop_requested = False
        state = self.snapshot
        game = state.get("game_id", "ac")
        if game != self.input_game:
            self.input_game = game
            self._set("lap_id", "")
            self._set("ref_id", "")
            for window in list(self.report_edits):
                self.user32.DestroyWindow(window)
            for window in list(self.child_windows):
                self.user32.DestroyWindow(window)
        status = state.get("phase") or state.get("status", "idle")
        self._set("connection", f"当前游戏：{state.get('game_label') or GAME_LABELS.get(game, game)}     连接状态：{STATUS_LABELS.get(status, status)}")
        self._set("identity", f"赛道 / 布局：{state.get('track_name') or '—'}     车型：{state.get('car_model') or '—'}")
        timer_label = lap_timer_label(state).replace("游戏圈内计时", "游戏计时")
        self._set("current", timer_label + "： " + game_lap_time_text(state))
        self._set("last", "上一有效圈： " + format_lap_time(state.get("last_lap_time")))
        self._set("best", "个人最佳： " + format_lap_time(state.get("personal_best")))
        self._set("reference", f"参考圈：{format_lap_time(state.get('reference_time'))}     来源：{state.get('reference_source') or '暂无匹配参考'}")
        self._set("recording", f"教练有效圈：{recording_status_text(state)}     当前圈：{state.get('lap') or '—'}")
        self.user32.SendMessageW(self.controls["voice"], BM_SETCHECK, int(bool(state.get("voice_enabled", True))), 0)
        self.user32.SendMessageW(self.controls["game_subtitles"], BM_SETCHECK,
                                 int(bool(state.get("subtitle_enabled", False))), 0)
        self.user32.SendMessageW(self.controls["brake_cues"], BM_SETCHECK,
                                 int(bool(state.get("brake_cues_enabled", False))), 0)
        self.user32.EnableWindow(self.controls["brake_cues"],
                                 not self.closing and not self.tasks.busy and not state.get("running"))
        self.user32.SendMessageW(self.controls["style"], CB_SETCURSEL, int(state.get("voice_style", "friendly") != "friendly"), 0)
        voice_index = next((index for index, (_, identifier) in enumerate(self.voice_options) if identifier == state.get("voice_id")), 0)
        self.user32.SendMessageW(self.controls["voice_choice"], CB_SETCURSEL, voice_index, 0)
        self._set("voice_change_hint", RACE_VOICE_LOCK_HINT if self._race_active() else
                  voice_selection_hint(self.voice_options, state.get("voice_id")))
        surface_picker = self.controls["surface_mode"]
        mode = state.get("surface_mode")
        surface_index = next((index for index, value in enumerate(SURFACE_MODES) if value == mode), -1)
        if self.user32.SendMessageW(surface_picker, CB_GETCURSEL, 0, 0) != surface_index:
            self.user32.SendMessageW(surface_picker, CB_SETCURSEL, surface_index, 0)
        self.user32.EnableWindow(surface_picker, not self.closing and not self.stop_requested and status != "stopping")
        self._set("surface_status", surface_status_text(state) + "    " + SURFACE_HINT)
        rendered = render_status(state, task=self.task_message, error=self.error)
        if rendered != getattr(self, "_rendered_messages", None):
            self._set("messages", rendered)
            self._rendered_messages = rendered
        if self.smoke_test and self.screenshot_path and not self._captured and time.monotonic() - self.started_at > .3:
            capture_own_window(self.hwnd, self.screenshot_path)
            self._captured = True
        if self.smoke_test and time.monotonic() - self.started_at > .7:
            self.request_close()
        if self.closing and not self.tasks.busy and not self.close_started:
            self.close_started = True
            self.tasks.submit("关闭教练", lambda: self.controller.close(timeout=6), self._finish_close)
        self._enable_actions(not self.tasks.busy and not self.closing)
        if self._race_page is not None and self._race_page.connection is not None:
            self._race_page.refresh(self.tasks.busy or self.closing)

    def _window_proc(self, hwnd, message, wparam, lparam):
        try:
            if message == WM_GETMINMAXINFO and hwnd == self.hwnd:
                dimensions = ctypes.cast(lparam, ctypes.POINTER(MINMAXINFO)).contents
                dimensions.min_track.x, dimensions.min_track.y = 840, 620
                return 0
            if message == WM_GETMINMAXINFO and getattr(self, "diagnostics_panel", None) and hwnd == self.diagnostics_panel["hwnd"]:
                dimensions = ctypes.cast(lparam, ctypes.POINTER(MINMAXINFO)).contents
                dimensions.min_track.x, dimensions.min_track.y = 720, 620
                return 0
            if hwnd != self.hwnd:
                diagnostic = getattr(self, "diagnostics_panel", None)
                if message == WM_COMMAND and (hwnd in self.child_windows
                                               or (diagnostic and hwnd == diagnostic["hwnd"])):
                    if not self.closing and not self.tasks.busy:
                        identifier, notification = wparam & 0xffff, (wparam >> 16) & 0xffff
                        if identifier in self.actions and notification == 0:
                            self.actions[identifier]()
                    return 0
                if message == WM_SIZE and diagnostic and hwnd == diagnostic["hwnd"]:
                    self._layout_diagnostics()
                    return 0
                if message == WM_SIZE and hwnd in self.report_edits:
                    rect = wintypes.RECT()
                    self.user32.GetClientRect(hwnd, ctypes.byref(rect))
                    self.user32.MoveWindow(self.report_edits[hwnd], 0, 0, rect.right, rect.bottom, True)
                if message == WM_DESTROY:
                    self.report_edits.pop(hwnd, None)
                    for identifier, button in self.panel_actions.pop(hwnd, []):
                        self.actions.pop(identifier, None)
                        if button in self.action_handles:
                            self.action_handles.remove(button)
                    if diagnostic and hwnd == diagnostic["hwnd"]:
                        self.diagnostics_panel = None
                    self.child_windows.discard(hwnd)
                return self.user32.DefWindowProcW(hwnd, message, wparam, lparam)
            if message == WM_SIZE and "messages" in self.controls:
                self._layout_main()
                if self._race_page is not None and self._race_page.connection is not None:
                    self._race_page.layout()
                return 0
            if message == WM_CLOSE:
                self.request_close()
                return 0
            if message == WM_DESTROY:
                if self._race_page is not None and self._race_page.connection is not None:
                    self._race_page.connection.close()
                self.destroyed = True
                self.user32.KillTimer(hwnd, 1)
                self.user32.PostQuitMessage(0)
                return 0
            if message == WM_TIMER:
                self._refresh()
                return 0
            if message == WM_COMMAND:
                if self.closing:
                    return 0
                identifier, notification = wparam & 0xffff, (wparam >> 16) & 0xffff
                if identifier in self.actions and notification == 0:
                    if self.tasks.busy and lparam != self.controls.get("stop"):
                        return 0
                    self.actions[identifier]()
                elif identifier == 200 and notification == 0:
                    self.controller.set_voice_enabled(bool(self.user32.SendMessageW(self.controls["voice"], BM_GETCHECK, 0, 0)))
                elif identifier == 201 and notification == 1:
                    if self._race_active() or self.tasks.busy:
                        return 0
                    selection = self.user32.SendMessageW(self.controls["style"], CB_GETCURSEL, 0, 0)
                    self.controller.set_voice_style("friendly" if selection == 0 else "engineer")
                elif identifier == 202 and notification == 1:
                    selection = self.user32.SendMessageW(self.controls["surface_mode"], CB_GETCURSEL, 0, 0)
                    if 0 <= selection < len(SURFACE_MODES):
                        self.controller.set_surface_mode(tuple(SURFACE_MODES)[selection])
                elif identifier == 203 and notification == 1:
                    if not self.tasks.busy:
                        self._voice_selection_changed()
                elif identifier == 204 and notification == 0:
                    self.controller.set_subtitle_enabled(
                        bool(self.user32.SendMessageW(self.controls["game_subtitles"], BM_GETCHECK, 0, 0)))
                elif identifier == 205 and notification == 0:
                    self.controller.set_brake_cues_enabled(
                        bool(self.user32.SendMessageW(self.controls["brake_cues"], BM_GETCHECK, 0, 0)))
                return 0
        except Exception as exc:
            self.callback_errors.append(str(exc))
            self._fail(exc)
            if self.smoke_test and self.hwnd:
                self.user32.DestroyWindow(self.hwnd)
            return 0
        return self.user32.DefWindowProcW(hwnd, message, wparam, lparam)

    def run(self) -> int:
        self.build()
        message = wintypes.MSG()
        while True:
            result = self.user32.GetMessageW(ctypes.byref(message), None, 0, 0)
            if result == -1:
                raise ctypes.WinError(ctypes.get_last_error())
            if result == 0:
                break
            self.user32.TranslateMessage(ctypes.byref(message))
            self.user32.DispatchMessageW(ctypes.byref(message))
        return 1 if self.callback_errors else 0


def run_native(controller: Any, *, smoke_test=False, screenshot_path=None, race_viewer=None) -> int:
    application = NativeDesktop(controller, smoke_test=smoke_test, screenshot_path=screenshot_path,
                                race_viewer=race_viewer)
    try:
        return application.run()
    finally:
        if not application.destroyed:
            controller.stop()
            controller.close(timeout=6)
            if application.hwnd:
                application.user32.DestroyWindow(application.hwnd)
        for font in application.fonts.values():
            if font:
                application.gdi32.DeleteObject(font)


if __name__ == "__main__":
    from desktop_app import main
    raise SystemExit(main(["--native"]))
