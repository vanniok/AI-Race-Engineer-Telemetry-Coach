# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
"""F13 overlay lifecycle and native Win32 window checks, without launching a simulator."""
import ctypes
from ctypes import wintypes
import mmap
import os
from struct import Struct
import threading
import unittest
from unittest.mock import patch

from game_subtitle_overlay import GameSubtitleOverlay, _NativeOverlayWindow
from ac_reader import ReadOnlyACMapping
from csp_subtitles import CspSubtitles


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

    def refresh(self, text, processes, *, keep_menu_clear=False, pit_trace=None):
        with self.changed:
            self.latest = (text, processes)
            self.pit_trace = pit_trace
            self.changed.notify_all()

    def wait(self, timeout):
        self.signal.wait(None if timeout == 0xFFFFFFFF else timeout / 1000)
        self.signal.clear()

    def observed(self, expected):
        with self.changed:
            return self.changed.wait_for(lambda: self.latest == expected, timeout=2)


@unittest.skipUnless(os.name == "nt", "Windows overlay")
class SubtitleTests(unittest.TestCase):
    def test_csp_subtitle_page_retains_text_until_matching_draw_and_clears(self):
        layout = Struct("<IIII1024s")
        with mmap.mmap(-1, 4, tagname="MilyunACSubtitleDrawn1") as ack:
            with CspSubtitles() as bridge, patch("csp_subtitles.time.monotonic", return_value=1.0) as clock:
                reader = ReadOnlyACMapping("MilyunACSubtitle1", layout.size)
                self.addCleanup(reader.close)
                self.assertFalse(bridge.refresh(11, "欢迎", True))
                seq, caption, length, inset, payload = layout.unpack(reader.read())
                self.assertEqual((seq % 2, caption, length, inset), (0, 11, 6, 1))
                self.assertEqual(payload[:length].decode("utf-8"), "欢迎")
                ack[:] = bytes.fromhex("0a000000")
                self.assertFalse(bridge.refresh(11, "欢迎", True))
                ack[:] = bytes.fromhex("0b000000")
                self.assertTrue(bridge.refresh(11, "欢迎", True))
                clock.return_value = 1.3
                self.assertTrue(bridge.refresh(11, "欢迎", True))
                self.assertGreater(layout.unpack(reader.read())[0], seq)
                self.assertFalse(bridge.refresh(12, "准备刹车", False))
                self.assertFalse(bridge.refresh(0, "", False))
                self.assertEqual(layout.unpack(reader.read())[1:4], (0, 0, 0))
            self.assertEqual(layout.unpack(reader.read())[1:4], (0, 0, 0))

    def test_disabled_stale_end_toggle_and_shutdown(self):
        overlay = GameSubtitleOverlay()
        self.addCleanup(overlay.close)
        window = _FakeWindow()
        ac = frozenset({"acs.exe", "acs_x86.exe"})

        with patch("game_subtitle_overlay._NativeOverlayWindow", return_value=window) as factory:
            first = overlay.begin_session("ac")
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

    def test_pit_subtitle_is_logged_on_submission_and_first_native_paint(self):
        with _NativeOverlayWindow() as window:
            user = window.user
            target = user.CreateWindowExW(0, "Static", "Test game client", 0x80000000,
                                          -24000, -24000, 1280, 720, None, None, None, None)
            self.assertTrue(target)
            self.addCleanup(user.DestroyWindow, target)
            overlay = GameSubtitleOverlay()
            self.addCleanup(overlay.close)
            window_mailbox = _FakeWindow()
            with patch("game_subtitle_overlay._NativeOverlayWindow", return_value=window_mailbox):
                overlay.set_enabled(True)
                notify = overlay.begin_session("ac")
                for rule, caption in (("欢迎", "欢迎来到模拟器。"), ("初0", "请点击开始。")):
                    with self.subTest(rule=rule), self.assertLogs("game_subtitle_overlay") as logs:
                        notify("start", caption, keep_menu_clear=True, diagnostic_rule=rule)
                        self.assertTrue(window_mailbox.observed((caption, frozenset({"acs.exe", "acs_x86.exe"}))))
                        trace = window_mailbox.pit_trace
                        user.GetForegroundWindow = lambda: None
                        processes = frozenset({window._process_name(target)})
                        window.refresh(caption, processes, keep_menu_clear=True, pit_trace=trace)
                        self.assertFalse(trace.painted)
                        user.GetForegroundWindow = lambda: target
                        window.refresh(caption, processes, keep_menu_clear=True, pit_trace=trace)
                        self.assertTrue(trace.painted)
                        user.InvalidateRect(window.hwnd, None, False)
                        user.UpdateWindow(window.hwnd)
                        notify("end", caption)
                    self.assertEqual(len(logs.output), 2)
                    self.assertIn(f"已提交 [{rule}]，提交编号 {trace.submitted_ns}", logs.output[0])
                    self.assertIn(f"首次绘制 [{rule}]，提交编号 {trace.submitted_ns}", logs.output[1])
                    self.assertRegex(logs.output[1], r"提交到绘制 \d+\.\d ms。")
                overlay.close()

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
