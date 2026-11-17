# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
"""F13 overlay lifecycle and native Win32 window checks, without launching a simulator."""
import ctypes
from ctypes import wintypes
import os
import threading
import unittest
from unittest.mock import patch

from game_subtitle_overlay import GameSubtitleOverlay, _NativeOverlayWindow


class _FakeWindow:
    def __init__(self):
        self.signal = threading.Event()
        self.changed = threading.Condition()
        self.latest = None

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def wake(self):
        self.signal.set()

    def refresh(self, text, processes):
        with self.changed:
            self.latest = (text, processes)
            self.changed.notify_all()

    def wait(self, timeout):
        self.signal.wait(None if timeout == 0xFFFFFFFF else timeout / 1000)
        self.signal.clear()

    def observed(self, expected):
        with self.changed:
            return self.changed.wait_for(lambda: self.latest == expected, timeout=2)


@unittest.skipUnless(os.name == "nt", "Windows overlay")
class SubtitleTests(unittest.TestCase):
    def test_disabled_stale_end_toggle_and_shutdown(self):
        overlay = GameSubtitleOverlay()
        self.addCleanup(overlay.close)
        window = _FakeWindow()
        ac = frozenset({"acs.exe", "acs_x86.exe"})

        with patch("game_subtitle_overlay._NativeOverlayWindow", return_value=window) as factory:
            first = overlay.begin_session("iracing")
            first("start", "disabled")
            factory.assert_not_called()

            overlay.set_enabled(True)
            second = overlay.begin_session("ac")
            second("start", "current")
            self.assertTrue(window.observed(("current", ac)))
            first("start", "old session")
            second("end", "wrong sentence")
            self.assertEqual(overlay._text, "current")
            second("start", "next")
            self.assertTrue(window.observed(("next", ac)))
            second("end", "next")
            self.assertTrue(window.observed(("", ac)))

            second("start", "active")
            self.assertTrue(window.observed(("active", ac)))
            overlay.set_enabled(False)
            self.assertTrue(window.observed(("", ac)))
            overlay.set_enabled(True)
            second("start", "re-enabled")
            self.assertTrue(window.observed(("re-enabled", ac)))
            overlay.end_session()
            second("start", "stopped")
            self.assertEqual(overlay._text, "")
            self.assertTrue(window.observed(("", frozenset())))

            overlay.close()
            self.assertFalse(overlay._thread.is_alive())
            factory.assert_called_once()

    def test_native_overlay_is_click_through_and_follows_only_allowed_window(self):
        with _NativeOverlayWindow() as window:
            user = window.user
            # Real native HWND kept off screen. Only foreground selection is substituted.
            target = user.CreateWindowExW(0, "Static", "Test game client", 0x80000000,
                                          -24000, -24000, 1280, 720, None, None, None, None)
            self.assertTrue(target)
            self.addCleanup(user.DestroyWindow, target)
            real_foreground = user.GetForegroundWindow
            foreground_before = real_foreground()
            user.GetForegroundWindow = lambda: target
            process_name = window._process_name(target)
            self.assertTrue(process_name and process_name.endswith(".exe"))

            window.refresh("本圈快零点三秒", frozenset({"other.exe"}))
            self.assertFalse(window.visible)
            window.refresh("本圈快零点三秒", frozenset({process_name}))
            self.assertTrue(window.visible)
            self.assertEqual(real_foreground(), foreground_before)

            user.GetWindowLongW.argtypes = (wintypes.HWND, ctypes.c_int)
            user.GetWindowLongW.restype = wintypes.LONG
            style = user.GetWindowLongW(window.hwnd, -20)
            self.assertTrue(style & 0x20)  # WS_EX_TRANSPARENT
            self.assertTrue(style & 0x80000)  # WS_EX_LAYERED
            self.assertTrue(style & 0x8000000)  # WS_EX_NOACTIVATE

            user.GetWindowRect.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.RECT))
            user.GetWindowRect.restype = wintypes.BOOL
            game, subtitle = wintypes.RECT(), wintypes.RECT()
            self.assertTrue(user.GetWindowRect(target, ctypes.byref(game)))
            self.assertTrue(user.GetWindowRect(window.hwnd, ctypes.byref(subtitle)))
            self.assertLessEqual(abs(game.left + game.right - subtitle.left - subtitle.right), 1)
            self.assertLess(game.top, subtitle.top)
            self.assertLess(subtitle.bottom, game.bottom)

            user.GetForegroundWindow = lambda: None
            window.refresh("本圈快零点三秒", frozenset({process_name}))
            self.assertFalse(window.visible)
            window.wake()
            window.wait(0)


if __name__ == "__main__":
    unittest.main()
