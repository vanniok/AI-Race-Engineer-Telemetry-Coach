# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
"""Real session-loop lifecycle with simulated game data, no shared memory/audio."""
from dataclasses import replace
from pathlib import Path
import tempfile
import threading
import time
import unittest

from app_controller import SessionController
from game_profiles import PROJECT_DIR
from main import demo_samples, run_live


class ControlledReader:
    def __init__(self):
        self.opened = False
        self.closed = False
        self.base = next(demo_samples())
        self.tick = 0

    @property
    def is_connected(self):
        return self.opened and not self.closed

    @property
    def connection_details(self):
        return {"phase": "live" if self.opened else "waiting_game",
                "detail": "已收到 AC 实时遥测。" if self.opened else "未找到 AC 赛道共享内存，请进入驾驶会话。"}

    def read_sample(self):
        if not self.opened:
            return None
        self.tick += 1
        return replace(self.base, game_id="ac", session_id="ac-fixture", monotonic_time=time.monotonic(),
                       session_time=None, frame_tick=self.tick, lap_dist_pct=.25, track_wetness=None)

    def shutdown(self):
        self.closed = True


class ConnectionLifecycleTests(unittest.TestCase):
    def wait(self, predicate, timeout=3):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return
            time.sleep(.005)
        self.fail("Lifecycle state did not arrive")

    def test_iracing_native_content_ids_arrive_when_late_metadata_is_filled(self):
        class SessionSDK(dict):
            session_info_update = 1

        class IRReader(ControlledReader):
            def __init__(self):
                super().__init__()
                self.opened = True
                self.ir = SessionSDK(WeekendInfo={"TrackName": "brandshatch indy", "TrackConfigName": "Indy"},
                                     DriverInfo={"DriverCarIdx": 7, "Drivers": [{"CarIdx": 7, "CarPath": "porsche9922cup"}]})

            def read_sample(self):
                sample = super().read_sample()
                return replace(sample, game_id="iracing", session_id="ir-fixture",
                               car_model="porsche9922cup", track_name="brandshatch indy / Indy")

        with tempfile.TemporaryDirectory(dir=PROJECT_DIR / "work") as temporary:
            reader = IRReader()
            controller = SessionController(runner=run_live, reader_factories={"iracing": lambda: reader},
                                           process_probe=lambda _: False,
                                           database_factory=lambda game: Path(temporary) / game / "test.db")
            controller.select_game("iracing")
            self.addCleanup(controller.close)
            controller.set_voice_enabled(False)
            controller.start()
            self.wait(lambda: controller.snapshot()["connected"])
            self.assertIsNone(controller.snapshot()["iracing_car_id"])
            reader.ir["WeekendInfo"]["TrackID"] = 146
            reader.ir["DriverInfo"]["Drivers"][0]["CarID"] = 208
            reader.ir.session_info_update += 1
            self.wait(lambda: controller.snapshot().get("iracing_car_id") == 208)
            self.assertEqual(controller.snapshot()["iracing_track_id"], 146)
            self.assertEqual(controller.snapshot()["session_id"], "ir-fixture")
            self.assertTrue(controller.close(3))
            self.assertIsNone(controller.snapshot()["iracing_track_id"])

    def test_wait_connect_stop_restart_has_truthful_states(self):
        (PROJECT_DIR / "work").mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=PROJECT_DIR / "work") as temporary:
            readers = []
            def factory():
                reader = ControlledReader()
                readers.append(reader)
                return reader
            controller = SessionController(runner=run_live, reader_factories={"ac": factory},
                                           process_probe=lambda _: False,
                                           database_factory=lambda game: Path(temporary) / game / "test.db")
            controller.select_game("iracing")
            controller.set_voice_enabled(False)
            self.addCleanup(controller.close)
            controller.select_game("ac")
            controller.start()
            self.wait(lambda: controller.snapshot().get("phase") == "waiting_game")
            self.assertFalse(controller.snapshot()["connected"])
            self.assertTrue(controller.snapshot()["running"])
            self.assertIn("共享内存", controller.snapshot()["last_message"])
            readers[0].opened = True
            self.wait(lambda: controller.snapshot()["connected"])
            self.assertIn(controller.snapshot()["phase"], ("live", "waiting_line", "recording"))
            controller.stop()
            self.assertTrue(controller.close(3))
            state = controller.snapshot()
            self.assertFalse(state["running"])
            self.assertEqual(state["phase"], "stopped")
            self.assertIn("停止完成", state["last_message"])
            self.assertTrue(readers[0].closed)
            controller.start()
            self.wait(lambda: len(readers) == 2)
            self.assertTrue(controller.close(3))


if __name__ == "__main__":
    unittest.main()
