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
from customer_profiles import CustomerProfileStore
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


    def test_wait_connect_stop_restart_has_truthful_states(self):
        (PROJECT_DIR / "work").mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=PROJECT_DIR / "work") as temporary:
            readers = []
            def factory():
                reader = ControlledReader()
                readers.append(reader)
                return reader
            root = Path(temporary)
            controller = SessionController(runner=run_live, reader_factories={"ac": factory},
                                           database_factory=lambda game: root / game / "test.db",
                                           customer_store=CustomerProfileStore(root / "customer_profiles.json"))
            controller.select_game("ac")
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
