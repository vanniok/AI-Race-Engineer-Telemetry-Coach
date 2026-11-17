# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
"""Desktop helpers and background admission, with no game or real audio."""
from pathlib import Path
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace

import desktop_app


class DesktopHelpersTests(unittest.TestCase):
    def test_lap_time_handles_rounding_and_unknowns(self):
        self.assertEqual(desktop_app.format_lap_time(90.234), "1:30.234")
        self.assertEqual(desktop_app.format_lap_time(59.9996), "1:00.000")
        self.assertEqual(desktop_app.format_lap_time(0), "0:00.000")
        for value in (None, "bad", float("nan"), float("inf"), -1, True):
            self.assertEqual(desktop_app.format_lap_time(value), "—")

    def test_file_paths_cannot_escape_project(self):
        self.assertEqual(desktop_app.local_path("imports/a.csv"), desktop_app.PROJECT_DIR / "imports" / "a.csv")
        with self.assertRaises(ValueError):
            desktop_app.local_path("../outside.csv")

    def test_report_selection_and_utf8_read_stay_project_local(self):
        folder = desktop_app.PROJECT_DIR / "work"
        folder.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=folder) as location:
            path = Path(location) / "report.md"
            path.write_text("# 中文复盘\n", encoding="utf-8")
            self.assertEqual(desktop_app.report_markdown_path([path.with_suffix(".json"), path]), path)
            self.assertEqual(desktop_app.read_report(path), "# 中文复盘\n")
        with self.assertRaises(ValueError):
            desktop_app.report_markdown_path([])

    def test_smoke_controller_is_only_local_fixture(self):
        controller = desktop_app._SmokeController()
        controller.select_game("ac")
        controller.set_voice_enabled(False)
        controller.set_voice_style("engineer")
        self.assertEqual(controller.snapshot()["game_id"], "ac")
        self.assertFalse(controller.snapshot()["voice_enabled"])
        self.assertFalse(controller.snapshot()["connected"])
        self.assertTrue(controller.close())

    def test_stale_game_actions_are_rejected(self):
        desktop_app.ensure_game_context("ac", "ac")
        with self.assertRaises(ValueError):
            desktop_app.ensure_game_context("iracing", "ac")

    def test_start_request_does_not_claim_game_connected(self):
        message = desktop_app.operation_result_message("开始连接")
        self.assertIn("已提交", message)
        self.assertNotIn("连接完成", message)
        self.assertIn("未完成", desktop_app.operation_result_message("开始连接", ValueError("fixture")))

    def test_stopping_task_updates_when_worker_really_finishes(self):
        previous = {"running": True, "phase": "stopping"}
        waiting = "正在停止采集并排空已经完成的圈。"
        self.assertEqual(desktop_app.runtime_task_message(previous, previous, waiting), waiting)
        finished = desktop_app.runtime_task_message(previous, {"running": False, "phase": "stopped"}, waiting)
        self.assertIn("已退出", finished)
        self.assertNotIn("正在停止", finished)
        failed = desktop_app.runtime_task_message(previous, {"running": False, "phase": "error", "error": "写入失败"}, waiting)
        self.assertIn("错误", failed)

    def test_status_keeps_detailed_pause_reason_and_long_error(self):
        details = "遥测暂停：" + "等待游戏提供新样本。" * 40
        result = desktop_app.status_message({"last_message": "等待", "status_details": details})
        self.assertIn(details, result)

    def test_garage61_catalog_ids_and_variants_are_explicit(self):
        labels = desktop_app.garage61_catalog_labels([{"id": 19, "name": "Test track", "variant": "GP"}])
        self.assertEqual(labels, ["19 | Test track / GP"])
        self.assertEqual(desktop_app.garage61_numeric_id(labels[0], "赛道"), 19)
        for raw in ("", "-1", "0", "track-name"):
            with self.assertRaises(ValueError):
                desktop_app.garage61_numeric_id(raw, "赛道")

    def test_mapping_requires_six_distinct_columns_and_explicit_units(self):
        fields = desktop_app.GARAGE61_MAPPING_FIELDS
        columns = {key: key for key, _, _ in fields}
        units = {key: choices[0] for key, _, choices in fields}
        desktop_app.validate_garage61_mapping(columns, units, list(columns))
        with self.assertRaises(ValueError):
            desktop_app.validate_garage61_mapping(columns, {}, list(columns))
        duplicate = {**columns, "throttle": "brake"}
        with self.assertRaises(ValueError):
            desktop_app.validate_garage61_mapping(duplicate, units, list(columns))

    def test_garage61_uses_official_lap_time_and_does_not_invent_empty_success(self):
        self.assertIn("1:31.500", desktop_app.garage61_laps_text([{"id": "a-lap", "lapTime": 91.5}]))
        self.assertIn("没有返回", desktop_app.garage61_laps_text([]))
        identity = desktop_app.garage61_identity_text({"car": {"name": "Source car"}, "track": {"name": "Source track", "variant": "GP"}}, "local_car", "local_track")
        for value in ("Source car", "Source track / GP", "local_car", "local_track"):
            self.assertIn(value, identity)

    def test_voice_nonzero_result_is_an_error(self):
        desktop_app.check_voice_result(0)
        with self.assertRaises(ValueError):
            desktop_app.check_voice_result(1)


class DesktopButtonPolicyTests(unittest.TestCase):
    class Button:
        state = None

        def winfo_exists(self):
            return True

        def configure(self, **kwargs):
            self.state = kwargs.get("state", self.state)

    def application(self, *, running, game="iracing"):
        app = object.__new__(desktop_app.DesktopApp)
        app.tasks = SimpleNamespace(busy=False)
        app._closing = app._stop_requested = False
        app._last_snapshot = {"running": running, "game_id": game}
        app._surface_box = self.Button()
        app._start_button, app._stop_button, app._voice_button, app._garage_button = [self.Button() for _ in range(4)]
        app._buttons = [app._start_button, app._stop_button, app._voice_button, app._garage_button]
        return app

    def test_running_disables_start_and_voice_but_can_stop(self):
        app = self.application(running=True)
        app._update_buttons()
        self.assertEqual((app._start_button.state, app._stop_button.state, app._voice_button.state), ("disabled", "normal", "disabled"))
        app._stop_requested = True
        app._update_buttons()
        self.assertEqual(app._stop_button.state, "disabled")

    def test_stopped_disables_stop_and_ac_disables_garage61(self):
        app = self.application(running=False, game="ac")
        app._update_buttons()
        self.assertEqual((app._start_button.state, app._stop_button.state, app._garage_button.state), ("normal", "disabled", "disabled"))

    def test_queued_start_does_not_resubmit_while_running(self):
        app = self.application(running=True)
        calls = []
        app.controller = SimpleNamespace(snapshot=lambda: {"running": True})
        app._task = lambda *args: calls.append(args)
        app._start()
        self.assertEqual(calls, [])


class BackgroundTaskTests(unittest.TestCase):
    def wait_result(self, worker):
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            result = worker.poll()
            if result is not None:
                return result
            threading.Event().wait(.001)
        self.fail("Background task did not finish")

    def test_callback_is_not_called_by_worker(self):
        worker = desktop_app.BackgroundTask()
        callback_threads = []
        caller = threading.get_ident()
        self.assertTrue(worker.submit("fixture", threading.get_ident, lambda _: callback_threads.append(threading.get_ident())))
        result = self.wait_result(worker)
        self.assertNotEqual(result.value, caller)
        self.assertEqual(callback_threads, [])
        result.callback(result.value)
        self.assertEqual(callback_threads, [caller])

    def test_only_one_task_is_admitted_until_result_is_drained(self):
        worker = desktop_app.BackgroundTask()
        entered, release = threading.Event(), threading.Event()

        def blocked():
            entered.set()
            if not release.wait(2):
                raise RuntimeError("test release missing")
            return 42

        self.assertTrue(worker.submit("one", blocked))
        try:
            self.assertTrue(entered.wait(1))
            self.assertTrue(worker.busy)
            self.assertFalse(worker.submit("two", lambda: 99))
        finally:
            release.set()
        result = self.wait_result(worker)
        self.assertEqual(result.value, 42)
        self.assertFalse(worker.busy)
        self.assertTrue(worker.submit("two", lambda: 99))
        self.assertEqual(self.wait_result(worker).value, 99)

    def test_failure_is_a_result_and_does_not_block_next_task(self):
        worker = desktop_app.BackgroundTask()

        def failure():
            raise ValueError("bad fixture")

        self.assertTrue(worker.submit("bad", failure))
        self.assertIsInstance(self.wait_result(worker).error, ValueError)
        self.assertTrue(worker.submit("next", lambda: "ok"))
        self.assertEqual(self.wait_result(worker).value, "ok")


if __name__ == "__main__":
    unittest.main()
