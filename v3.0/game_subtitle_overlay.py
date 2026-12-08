# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
"""Game subtitles driven by device playback events."""
from __future__ import annotations

from contextlib import ExitStack
import ctypes
from ctypes import wintypes
from dataclasses import dataclass
import logging
import ntpath
import os
import threading
import time
from typing import Callable

from csp_subtitles import CspSubtitles

logger = logging.getLogger(__name__)
_REFRESH_MS = 25
_INFINITE = 0xFFFFFFFF
_WINDOW_STYLE = 0x80000000  # WS_POPUP
_EX_WINDOW_STYLE = (
    0x00000008  # WS_EX_TOPMOST
    | 0x00000020  # WS_EX_TRANSPARENT
    | 0x00000080  # WS_EX_TOOLWINDOW
    | 0x00080000  # WS_EX_LAYERED
    | 0x08000000  # WS_EX_NOACTIVATE
)
_DRAW_FLAGS = 0x0001 | 0x0010 | 0x0800  # CENTER, WORDBREAK, NOPREFIX


@dataclass
class _PitSubtitleTrace:
    rule: str
    submitted_ns: int
    painted: bool = False
    csp_confirmed: bool = False


class GameSubtitleOverlay:
    """One-line mailbox shared with speech. All window work runs off the caller's thread."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._enabled = False
        self._closed = False
        self._generation = 0
        self._processes: frozenset[str] = frozenset()
        self._text = ""
        self._caption = time.monotonic_ns() & 0xffffffff
        self._keep_menu_clear = False
        self._pit_trace: _PitSubtitleTrace | None = None
        self._thread: threading.Thread | None = None
        self._wake: Callable[[], None] | None = None

    def _changed(self) -> None:
        """Called with the lock held. Windows signaling never waits for a repaint."""
        if self._wake is not None:
            self._wake()

    def _ensure_thread(self) -> None:
        inactive = self._thread is None or not self._thread.is_alive()
        if self._enabled and self._processes and inactive and os.name == "nt":
            thread = threading.Thread(target=self._run, name="game-subtitles", daemon=True)
            try:
                thread.start()
            except RuntimeError:
                logger.exception("无法启动游戏顶部字幕线程。")
            else:
                self._thread = thread

    def set_enabled(self, enabled: bool) -> None:
        with self._lock:
            if self._closed:
                return
            self._enabled = bool(enabled)
            if not self._enabled:
                self._text = ""
                self._keep_menu_clear = False
                self._pit_trace = None
            self._ensure_thread()
            self._changed()

    def begin_session(self, game_id: str) -> Callable[..., None]:
        from game_profiles import validate_game_id
        validate_game_id(game_id)

        with self._lock:
            self._processes = frozenset(("acs.exe", "acs_x86.exe"))
            self._text = ""
            self._keep_menu_clear = False
            self._pit_trace = None
            self._generation += 1
            generation = self._generation
            if not self._closed:
                self._ensure_thread()
            self._changed()

        def notify(event: str, text: str, *, keep_menu_clear: bool = False,
                   diagnostic_rule: str | None = None) -> None:
            with self._lock:
                if self._closed or not self._enabled or generation != self._generation:
                    return
                if event == "start" and text:
                    self._text = text
                    self._caption = ((self._caption + 1) & 0xffffffff) or 1
                    self._keep_menu_clear = keep_menu_clear
                    self._pit_trace = None
                    if diagnostic_rule is not None:
                        self._pit_trace = _PitSubtitleTrace(diagnostic_rule, time.monotonic_ns())
                        logger.info("初级维修区字幕已提交 [%s]，提交编号 %d。",
                                    diagnostic_rule, self._pit_trace.submitted_ns)
                elif event == "end" and text == self._text:
                    self._text = ""
                    self._keep_menu_clear = False
                    self._pit_trace = None
                self._changed()

        return notify

    def end_session(self) -> None:
        with self._lock:
            self._generation += 1
            self._processes = frozenset()
            self._text = ""
            self._keep_menu_clear = False
            self._pit_trace = None
            self._changed()

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._text = ""
            self._pit_trace = None
            self._changed()
            thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=0.5)

    def _run(self) -> None:
        try:
            with ExitStack() as resources:
                try:
                    csp = resources.enter_context(CspSubtitles())
                except OSError as error:
                    logger.warning("AC 游戏内字幕桥不可用，尝试 Windows 字幕：%s", error)
                    csp = None
                native = resources.enter_context(ExitStack())
                wake = threading.Event()
                try:
                    window = native.enter_context(_NativeOverlayWindow())
                except Exception:
                    logger.exception("Windows 游戏顶部字幕不可用。")
                    window = None
                with self._lock:
                    self._wake = window.wake if window is not None else wake.set
                try:
                    while True:
                        with self._lock:
                            if self._closed:
                                return
                            text = self._text
                            processes = self._processes
                            keep_menu_clear = self._keep_menu_clear
                            pit_trace = self._pit_trace
                            caption = self._caption if text else 0
                        in_game = False
                        if csp is not None:
                            try:
                                in_game = csp.refresh(caption, text, keep_menu_clear)
                            except OSError:
                                logger.exception("AC 游戏内字幕桥已中断，尝试 Windows 字幕。")
                                csp = None
                        if in_game and pit_trace is not None and not pit_trace.csp_confirmed:
                            pit_trace.csp_confirmed = True
                            logger.info("初级维修区字幕 CSP 绘制已确认 [%s]，提交编号 %d，%.1f ms。",
                                        pit_trace.rule, pit_trace.submitted_ns,
                                        (time.monotonic_ns() - pit_trace.submitted_ns) / 1e6)
                        if window is not None:
                            try:
                                window.refresh("" if in_game else text, processes, keep_menu_clear=keep_menu_clear,
                                               pit_trace=None if in_game else pit_trace)
                                window.wait(_REFRESH_MS if text else _INFINITE)
                                continue
                            except Exception:
                                logger.exception("Windows 游戏顶部字幕不可用。")
                                with self._lock:
                                    self._wake = wake.set
                                native.close()
                                window = None
                        wake.wait(_REFRESH_MS / 1000 if text else None)
                        wake.clear()
                finally:
                    with self._lock:
                        self._wake = None
        except Exception:
            logger.exception("游戏顶部字幕不可用。")


class _PaintStruct(ctypes.Structure):
    _fields_ = [
        ("hdc", wintypes.HDC),
        ("erase", wintypes.BOOL),
        ("rect", wintypes.RECT),
        ("restore", wintypes.BOOL),
        ("inc_update", wintypes.BOOL),
        ("reserved", wintypes.BYTE * 32),
    ]


def _bind(dll, signatures) -> None:
    for name, result, *arguments in signatures:
        function = getattr(dll, name)
        function.restype = result
        function.argtypes = arguments


class _NativeOverlayWindow:
    """A per-thread-DPI-aware, click-through window over the foreground simulator."""

    def __init__(self) -> None:
        self.user = ctypes.WinDLL("user32", use_last_error=True)
        self.kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        self.gdi = ctypes.WinDLL("gdi32", use_last_error=True)
        self.event = self.hwnd = self.font = self.brush = None
        self.registered = False
        self.old_dpi_context = None
        self.text = ""
        self.padding_x = self.padding_y = 0
        self.dpi = 0
        self.layout = self.placement = None
        self.height = 0
        self.visible = False
        self._pit_trace: _PitSubtitleTrace | None = None
        self.focus_key = None
        self.focus_exe = None
        self.class_name = f"MilyunCoachSubtitle{threading.get_ident()}"
        self._bind_functions()

    def _bind_functions(self) -> None:
        from ctypes import POINTER, c_int, c_ssize_t, c_void_p
        from ctypes.wintypes import (ATOM, BOOL, DWORD, HANDLE, HBRUSH, HDC, HFONT, HINSTANCE, HWND,
                                     LPARAM, LPCWSTR, LPWSTR, MSG, POINT, RECT, UINT, WPARAM)

        wndproc = ctypes.WINFUNCTYPE(c_ssize_t, HWND, UINT, WPARAM, LPARAM)

        class WindowClass(ctypes.Structure):
            _fields_ = [
                ("style", UINT), ("proc", wndproc), ("class_extra", c_int), ("window_extra", c_int),
                ("instance", HINSTANCE), ("icon", HANDLE), ("cursor", HANDLE),
                ("background", HBRUSH), ("menu", LPCWSTR), ("name", LPCWSTR),
            ]

        self._window_class = WindowClass
        self._window_proc = wndproc(self._dispatch)
        _bind(self.user, [
            ("RegisterClassW", ATOM, POINTER(WindowClass)),
            ("UnregisterClassW", BOOL, LPCWSTR, HINSTANCE),
            ("CreateWindowExW", HWND, DWORD, LPCWSTR, LPCWSTR, DWORD, c_int, c_int,
             c_int, c_int, HWND, HANDLE, HINSTANCE, c_void_p),
            ("DestroyWindow", BOOL, HWND),
            ("DefWindowProcW", c_ssize_t, HWND, UINT, WPARAM, LPARAM),
            ("SetLayeredWindowAttributes", BOOL, HWND, DWORD, ctypes.c_ubyte, DWORD),
            ("SetWindowPos", BOOL, HWND, HWND, c_int, c_int, c_int, c_int, UINT),
            ("ShowWindow", BOOL, HWND, c_int),
            ("GetForegroundWindow", HWND),
            ("GetWindowThreadProcessId", DWORD, HWND, POINTER(DWORD)),
            ("IsIconic", BOOL, HWND),
            ("GetClientRect", BOOL, HWND, POINTER(RECT)),
            ("ClientToScreen", BOOL, HWND, POINTER(POINT)),
            ("GetDC", HDC, HWND),
            ("ReleaseDC", c_int, HWND, HDC),
            ("BeginPaint", HDC, HWND, POINTER(_PaintStruct)),
            ("EndPaint", BOOL, HWND, POINTER(_PaintStruct)),
            ("FillRect", c_int, HDC, POINTER(RECT), HBRUSH),
            ("DrawTextW", c_int, HDC, LPCWSTR, c_int, POINTER(RECT), UINT),
            ("InvalidateRect", BOOL, HWND, POINTER(RECT), BOOL),
            ("UpdateWindow", BOOL, HWND),
            ("MsgWaitForMultipleObjectsEx", DWORD, DWORD, POINTER(HANDLE), DWORD, DWORD, DWORD),
            ("PeekMessageW", BOOL, POINTER(MSG), HWND, UINT, UINT, UINT),
            ("TranslateMessage", BOOL, POINTER(MSG)),
            ("DispatchMessageW", c_ssize_t, POINTER(MSG)),
        ])
        if hasattr(self.user, "SetThreadDpiAwarenessContext"):
            _bind(self.user, [("SetThreadDpiAwarenessContext", HANDLE, HANDLE)])
        if hasattr(self.user, "GetDpiForWindow"):
            _bind(self.user, [("GetDpiForWindow", UINT, HWND)])
        _bind(self.kernel, [
            ("GetModuleHandleW", HINSTANCE, LPCWSTR),
            ("CreateEventW", HANDLE, c_void_p, BOOL, BOOL, LPCWSTR),
            ("SetEvent", BOOL, HANDLE),
            ("CloseHandle", BOOL, HANDLE),
            ("OpenProcess", HANDLE, DWORD, BOOL, DWORD),
            ("QueryFullProcessImageNameW", BOOL, HANDLE, DWORD, LPWSTR, POINTER(DWORD)),
        ])
        _bind(self.gdi, [
            ("CreateSolidBrush", HBRUSH, DWORD),
            ("CreateFontW", HFONT, *([c_int] * 5), *([DWORD] * 8), LPCWSTR),
            ("SelectObject", HANDLE, HDC, HANDLE),
            ("DeleteObject", BOOL, HANDLE),
            ("SetBkMode", c_int, HDC, c_int),
            ("SetTextColor", DWORD, HDC, DWORD),
        ])

    def __enter__(self):
        try:
            awareness = getattr(self.user, "SetThreadDpiAwarenessContext", None)
            if awareness is not None:
                # PER_MONITOR_AWARE_V2 applies only to the overlay thread.
                self.old_dpi_context = awareness(ctypes.c_void_p(-4))
            self.event = self.kernel.CreateEventW(None, False, False, None)
            self.brush = self.gdi.CreateSolidBrush(0x00221814)
            self.instance = self.kernel.GetModuleHandleW(None)
            if not self.event or not self.brush or not self.instance:
                raise ctypes.WinError(ctypes.get_last_error())
            registration = self._window_class()
            registration.proc = self._window_proc
            registration.instance = self.instance
            registration.name = self.class_name
            if not self.user.RegisterClassW(ctypes.byref(registration)):
                raise ctypes.WinError(ctypes.get_last_error())
            self.registered = True
            self.hwnd = self.user.CreateWindowExW(
                _EX_WINDOW_STYLE, self.class_name, "游戏顶部字幕", _WINDOW_STYLE,
                0, 0, 1, 1, None, None, self.instance, None,
            )
            if not self.hwnd or not self.user.SetLayeredWindowAttributes(self.hwnd, 0, 232, 2):
                raise ctypes.WinError(ctypes.get_last_error())
            return self
        except Exception:
            self.__exit__()
            raise

    def __exit__(self, *exc_info) -> None:
        if self.hwnd:
            self.user.DestroyWindow(self.hwnd)
        if self.registered:
            self.user.UnregisterClassW(self.class_name, self.instance)
        if self.font:
            self.gdi.DeleteObject(self.font)
        if self.brush:
            self.gdi.DeleteObject(self.brush)
        if self.event:
            self.kernel.CloseHandle(self.event)
        if self.old_dpi_context:
            self.user.SetThreadDpiAwarenessContext(self.old_dpi_context)

    def wake(self) -> None:
        self.kernel.SetEvent(self.event)

    def wait(self, timeout: int) -> None:
        event = wintypes.HANDLE(self.event)
        result = self.user.MsgWaitForMultipleObjectsEx(1, ctypes.byref(event), timeout, 0x04FF, 0x0004)
        if result == _INFINITE:
            raise ctypes.WinError(ctypes.get_last_error())
        message = wintypes.MSG()
        while self.user.PeekMessageW(ctypes.byref(message), None, 0, 0, 1):
            self.user.TranslateMessage(ctypes.byref(message))
            self.user.DispatchMessageW(ctypes.byref(message))

    def _dispatch(self, hwnd, message, wparam, lparam):
        if message == 0x0084:  # WM_NCHITTEST
            return -1  # HTTRANSPARENT
        if message == 0x0021:  # WM_MOUSEACTIVATE
            return 3  # MA_NOACTIVATE
        if message == 0x0014:  # WM_ERASEBKGND
            return 1  # WM_PAINT fills the entire client area.
        if message == 0x000F:  # WM_PAINT
            self._paint(hwnd)
            return 0
        return self.user.DefWindowProcW(hwnd, message, wparam, lparam)

    def _paint(self, hwnd) -> None:
        paint = _PaintStruct()
        dc = self.user.BeginPaint(hwnd, ctypes.byref(paint))
        if not dc:
            return
        drawn = False
        try:
            rect = wintypes.RECT()
            if not self.user.GetClientRect(hwnd, ctypes.byref(rect)):
                return
            self.user.FillRect(dc, ctypes.byref(rect), self.brush)
            if self.text and self.font:
                rect.left += self.padding_x
                rect.right -= self.padding_x
                rect.top += self.padding_y
                old_font = self.gdi.SelectObject(dc, self.font)
                try:
                    self.gdi.SetTextColor(dc, 0x00F6F6F6)
                    self.gdi.SetBkMode(dc, 1)  # TRANSPARENT
                    drawn = bool(self.user.DrawTextW(dc, self.text, -1, ctypes.byref(rect), _DRAW_FLAGS))
                finally:
                    if old_font:
                        self.gdi.SelectObject(dc, old_font)
        finally:
            self.user.EndPaint(hwnd, ctypes.byref(paint))
        trace = self._pit_trace
        if drawn and trace is not None and not trace.painted:
            trace.painted = True
            logger.info("初级维修区字幕首次绘制 [%s]，提交编号 %d，提交到绘制 %.1f ms。",
                        trace.rule, trace.submitted_ns, (time.monotonic_ns() - trace.submitted_ns) / 1e6)

    def _process_name(self, hwnd) -> str | None:
        pid = wintypes.DWORD()
        if not self.user.GetWindowThreadProcessId(hwnd, ctypes.byref(pid)):
            return None
        key = (hwnd, pid.value)
        if key != self.focus_key:
            self.focus_key, self.focus_exe = key, None
            process = self.kernel.OpenProcess(0x1000, False, pid.value)  # QUERY_LIMITED_INFORMATION
            if process:
                try:
                    buffer = ctypes.create_unicode_buffer(32768)
                    size = wintypes.DWORD(len(buffer))
                    if self.kernel.QueryFullProcessImageNameW(process, 0, buffer, ctypes.byref(size)):
                        self.focus_exe = ntpath.basename(buffer.value).casefold()
                finally:
                    self.kernel.CloseHandle(process)
        return self.focus_exe

    def _measure(self, text: str, width: int, dpi: int) -> int:
        if self.dpi != dpi:
            font = self.gdi.CreateFontW(-round(25 * dpi / 96), 0, 0, 0, 600,
                                        0, 0, 0, 1, 0, 0, 5, 0, "Microsoft YaHei UI")
            if not font:
                raise ctypes.WinError(ctypes.get_last_error())
            if self.font:
                self.gdi.DeleteObject(self.font)
            self.font = font
            self.dpi = dpi
            self.padding_x = round(18 * dpi / 96)
            self.padding_y = round(10 * dpi / 96)

        dc = self.user.GetDC(self.hwnd)
        if not dc:
            raise ctypes.WinError(ctypes.get_last_error())
        old_font = self.gdi.SelectObject(dc, self.font)
        try:
            rect = wintypes.RECT(0, 0, width - 2 * self.padding_x, 0)
            height = self.user.DrawTextW(dc, text, -1, ctypes.byref(rect), _DRAW_FLAGS | 0x0400)
            return max(height, round(25 * dpi / 96)) + 2 * self.padding_y
        finally:
            if old_font:
                self.gdi.SelectObject(dc, old_font)
            self.user.ReleaseDC(self.hwnd, dc)

    def _hide(self) -> None:
        if self.visible:
            self.user.ShowWindow(self.hwnd, 0)  # SW_HIDE
            self.visible = False

    def refresh(self, text: str, processes: frozenset[str], *, keep_menu_clear: bool = False,
                pit_trace: _PitSubtitleTrace | None = None) -> None:
        self._pit_trace = None
        if not text:
            self.focus_key = self.focus_exe = None
            self.text = ""
            self.layout = None
            self._hide()
            return
        game = self.user.GetForegroundWindow()
        if not game or self._process_name(game) not in processes or self.user.IsIconic(game):
            self._hide()
            return
        bounds, origin = wintypes.RECT(), wintypes.POINT()
        if not self.user.GetClientRect(game, ctypes.byref(bounds)) or not self.user.ClientToScreen(
                game, ctypes.byref(origin)):
            self._hide()
            return
        client_width = bounds.right - bounds.left
        client_height = bounds.bottom - bounds.top
        dpi_for_window = getattr(self.user, "GetDpiForWindow", None)
        dpi = (dpi_for_window(game) if dpi_for_window else 96) or 96
        side_margin = round(16 * dpi / 96)
        left_margin = round(160 * dpi / 96) if keep_menu_clear else side_margin
        width = min(client_width - left_margin - side_margin, round(960 * dpi / 96))
        top_margin = round(16 * dpi / 96)
        if width < round(200 * dpi / 96):
            self._hide()
            return
        layout = (text, width, dpi)
        changed = layout != self.layout
        if changed:
            self.height = self._measure(text, width, dpi)
            self.layout = layout
            self.text = text
        if self.height + top_margin >= client_height:
            self._hide()
            return
        placement = (origin.x + max(left_margin, (client_width - width) // 2),
                     origin.y + top_margin, width, self.height)
        self._pit_trace = pit_trace
        if not self.visible or placement != self.placement:
            # SWP_NOACTIVATE | SWP_SHOWWINDOW, insert after HWND_TOPMOST.
            if not self.user.SetWindowPos(self.hwnd, ctypes.c_void_p(-1), *placement, 0x0050):
                raise ctypes.WinError(ctypes.get_last_error())
            self.visible, self.placement = True, placement
            changed = True
        if changed or (pit_trace is not None and not pit_trace.painted):
            self.user.InvalidateRect(self.hwnd, None, False)
            self.user.UpdateWindow(self.hwnd)
