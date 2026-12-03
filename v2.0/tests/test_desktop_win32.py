# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
"""Windows status helpers, no process memory, game, or audio access."""
import os
from types import SimpleNamespace
import unittest

from desktop_win32 import NativeDesktop, WM_COMMAND, render_status


@unittest.skipUnless(os.name == "nt", "Win32 module")
class NativeDesktopHelpersTests(unittest.TestCase):
    def test_status_exposes_action_and_errors(self):
        result = render_status({"last_message": "准备", "error": "游戏未退出"}, task="切换游戏")
        self.assertIn("准备", result)
        self.assertIn("切换游戏", result)
        self.assertIn("游戏未退出", result)



    def test_status_keeps_complete_long_detail_and_error(self):
        details = "采集暂停，等待新样本。" * 100
        error = "教练已经运行。" * 100
        text = render_status({"last_message": "等待", "status_details": details}, error=error)
        self.assertIn(details, text)
        self.assertTrue(text.endswith(error))

    def test_worker_state_controls_start_stop_and_voice_buttons(self):
        application = object.__new__(NativeDesktop)
        enabled = {}
        application.user32 = SimpleNamespace(EnableWindow=lambda handle, value: enabled.update({handle: bool(value)}))
        application.action_handles = [1, 2, 3]
        application.controls = {"start": 1, "stop": 2, "test_voice": 3}
        application.snapshot = {"running": True, "game_id": "ac"}
        application.closing = application.stop_requested = False
        application._enable_actions(True)
        self.assertEqual(enabled, {1: False, 2: True, 3: False})
        application.snapshot = {"running": False, "game_id": "ac"}
        application._enable_actions(True)
        self.assertEqual(enabled, {1: True, 2: False, 3: True})

    def test_queued_start_is_ignored_after_worker_started(self):
        application = object.__new__(NativeDesktop)
        application.controller = SimpleNamespace(snapshot=lambda: {"running": True})
        calls = []
        application._job = lambda *args: calls.append(args)
        application._start()
        self.assertEqual(calls, [])

    def test_queued_stop_when_finished_does_not_leave_stopping_text(self):
        application = object.__new__(NativeDesktop)
        application.controller = SimpleNamespace(snapshot=lambda: {"running": False})
        application._stop()
        self.assertEqual(application.task_message, "教练已停止。")

    def test_closing_rejects_queued_button_commands(self):
        application = object.__new__(NativeDesktop)
        application.hwnd = 1
        application.closing = True
        calls = []
        application.actions = {100: lambda: calls.append("started")}
        self.assertEqual(application._window_proc(1, WM_COMMAND, 100, 5), 0)
        self.assertEqual(calls, [])

    def test_busy_rejects_queued_native_action(self):
        application = object.__new__(NativeDesktop)
        application.hwnd = 1
        application.closing = False
        application.tasks = SimpleNamespace(busy=True)
        application.controls = {"stop": 99}
        calls = []
        application.actions = {100: lambda: calls.append("switched")}
        self.assertEqual(application._window_proc(1, WM_COMMAND, 100, 5), 0)
        self.assertEqual(calls, [])


if __name__ == "__main__":
    unittest.main()
