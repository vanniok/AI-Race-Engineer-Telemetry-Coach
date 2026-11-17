# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
"""Exercise the real session pipeline with injected samples, no SDK or audio."""
from dataclasses import replace
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from game_profiles import PROJECT_DIR
from main import BenchmarkLoader, demo_samples, run_live
from storage import TelemetryStorage

REAL_SLEEP = time.sleep


class SampleReader:
    def __init__(self, game_id):
        self._samples = iter(replace(sample, game_id=game_id,
                                     track_wetness=None if game_id == "ac" else 2)
                             for sample in demo_samples(laps=3))
        self.is_connected = True
        self.closed = False
        self.before_second = None
        self._reads = 0

    def read_sample(self):
        self._reads += 1
        if self._reads == 2 and self.before_second is not None:
            self.before_second()
        try:
            return next(self._samples)
        except StopIteration:
            raise KeyboardInterrupt

    def shutdown(self):
        self.closed = True


class AdapterPipelineTests(unittest.TestCase):
    def test_both_games_share_pipeline_and_keep_data_bound_to_selected_game(self):
        (PROJECT_DIR / "work").mkdir(exist_ok=True)
        for game in ("iracing", "ac"):
            with self.subTest(game=game), tempfile.TemporaryDirectory(dir=PROJECT_DIR / "work") as temporary:
                database = Path(temporary) / "telemetry.db"
                storage = TelemetryStorage(database, game_id=game)
                points = [{"distance_pct": index / 1000, "elapsed_time": index / 1000 * 89,
                           "speed": 150, "throttle": 1, "brake": 0, "steering": 0}
                          for index in range(1001)]
                storage.save_lap(session_id="seed", track_name="DEMO Circuit", car_model="DEMO Car",
                                 lap_number=99, lap_time=89, track_temp=30, air_temp=24, points=points,
                                 game_id=game, track_wetness=1)
                reader = SampleReader(game)
                events = []
                loaders = []
                class ObservedLoader(BenchmarkLoader):
                    def __init__(self, *args):
                        super().__init__(*args)
                        self.delivered = False
                        loaders.append(self)

                    def poll(self):
                        result = super().poll()
                        self.delivered = self.delivered or result[0]
                        return result

                def wait_first_reference():
                    # Real laps give this asynchronous operation many seconds.
                    # Accelerated replay explicitly waits once for publication.
                    deadline = time.monotonic() + 3
                    loader = loaders[0]
                    while not loader.delivered and loader._results.empty() and time.monotonic() < deadline:
                        REAL_SLEEP(.001)
                    self.assertTrue(loader.delivered or not loader._results.empty())

                reader.before_second = wait_first_reference
                with (patch("main.time.sleep", side_effect=lambda _: REAL_SLEEP(0)),
                      patch("main.BenchmarkLoader", ObservedLoader)):
                    result = run_live(database, 30, 5, False, game_id=game,
                                      reader_factory=lambda: reader, event_sink=events.append,
                                      manual_surface_only=True,
                                      voice_settings=lambda: {"enabled": False, "style": "friendly", "surface_mode": "dry"})
                self.assertEqual(result, 0)
                self.assertTrue(reader.closed)
                laps = storage.list_laps()
                self.assertEqual(len(laps), 4)
                self.assertTrue(all(lap["game_id"] == game for lap in laps))
                self.assertTrue(all(lap["surface"] == "dry" for lap in laps))
                completed = [event for event in events if event["kind"] == "lap_completed"]
                self.assertEqual(len(completed), 3)
                self.assertTrue(all(event["game_id"] == game for event in events))
                self.assertAlmostEqual(completed[-1]["personal_best"], 89)
                reports = list((database.parent / "reviews").glob("*.json"))
                self.assertGreaterEqual(len(reports), 1)

    def test_foreign_adapter_sample_is_rejected_before_recording(self):
        (PROJECT_DIR / "work").mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=PROJECT_DIR / "work") as temporary:
            reader = SampleReader("ac")
            with self.assertRaisesRegex(ValueError, "其他游戏"):
                run_live(Path(temporary) / "wrong.db", 30, 5, False,
                         game_id="iracing", reader_factory=lambda: reader)
            self.assertTrue(reader.closed)


if __name__ == "__main__":
    unittest.main()
