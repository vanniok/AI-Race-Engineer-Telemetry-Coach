# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
import threading
import time
from types import SimpleNamespace
import unittest

from coach_engine import CoachEngine


def reference():
    return [{"distance_pct": d, "speed": 150.0, "throttle": .8,
             "brake": .1, "steering": 0.0} for d in (0, .5, 1)]


def sample(**overrides):
    fields = dict(lap_dist_pct=.25, speed_kmh=135.0, throttle=.5,
                  brake=0.0, on_pit_road=False, is_on_track=True, is_replay=False)
    fields.update(overrides)
    return SimpleNamespace(**fields)


class Clock:
    def __init__(self):
        self.value = 0.0

    def __call__(self):
        return self.value


class CoachTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.coach = CoachEngine(voice_enabled=False, clock=self.clock)
        self.addCleanup(self.coach.close)
        self.coach.set_benchmark(reference(), benchmark_id=10)

    def test_advice_follows_brake_and_throttle_evidence(self):
        self.assertIn("刹车", self.coach.analyze(sample(brake=.3)))
        self.coach.reset_lap()
        self.clock.value += 9
        self.assertIn("油门", self.coach.analyze(sample()))
        self.coach.reset_lap()
        self.clock.value += 9
        self.assertIn("弯道速度", self.coach.analyze(sample(throttle=.8)))

    def test_once_per_segment_per_lap_and_global_cooldown(self):
        self.assertIsNotNone(self.coach.analyze(sample()))
        self.clock.value = 1
        self.assertIsNone(self.coach.analyze(sample(lap_dist_pct=.35)))
        self.clock.value = 9
        self.assertIsNone(self.coach.analyze(sample(lap_dist_pct=.28)))
        self.assertIsNotNone(self.coach.analyze(sample(lap_dist_pct=.35)))
        self.coach.reset_lap()
        self.clock.value = 10
        self.assertIsNone(self.coach.analyze(sample()))
        self.clock.value = 18
        self.assertIsNotNone(self.coach.analyze(sample()))

    def test_begin_lap_same_key_does_not_reset_segment(self):
        self.coach.begin_lap(("session", 1))
        self.assertIsNotNone(self.coach.analyze(sample()))
        self.clock.value = 9
        self.coach.begin_lap(("session", 1))
        self.assertIsNone(self.coach.analyze(sample()))
        self.coach.begin_lap(("session", 2))
        self.assertIsNotNone(self.coach.analyze(sample()))

    def test_pit_replay_offtrack_and_invalid_values_suppressed(self):
        for override in ({"on_pit_road": True}, {"is_on_track": False}, {"is_replay": True},
                         {"speed_kmh": float("nan")}, {"lap_dist_pct": -.1},
                         {"throttle": 1.5}, {"brake": float("inf")}):
            self.assertIsNone(self.coach.analyze(sample(**override)))
        self.assertIsNotNone(self.coach.analyze(sample()))

    def test_no_loss_or_benchmark_means_no_advice(self):
        self.assertIsNone(self.coach.analyze(sample(speed_kmh=145)))
        self.assertIsNone(self.coach.analyze(sample(speed_kmh=160)))
        self.coach.clear_benchmark()
        self.assertIsNone(self.coach.analyze(sample()))

    def test_closed_coach_stays_silent(self):
        self.coach.close()
        self.assertIsNone(self.coach.analyze(sample()))

    def test_invalid_configuration_rejected(self):
        for fields in ({"cooldown_s": -1}, {"speed_loss_threshold_kmh": 0},
                       {"brake_delta_threshold": float("nan")}, {"spatial_points": 1}):
            with self.assertRaises(ValueError):
                CoachEngine(voice_enabled=False, **fields)


class SpeechTests(unittest.TestCase):
    def test_stale_queued_speech_is_discarded(self):
        entered = threading.Event()
        release = threading.Event()
        spoken = []
        clock = Clock()

        class FakeSpeech:
            def say(self, text):
                spoken.append(text)

            def runAndWait(self):
                entered.set()
                release.wait(2)

            def stop(self):
                pass

        coach = CoachEngine(speech_factory=FakeSpeech, cooldown_s=0, clock=clock)
        try:
            coach.set_benchmark(reference())
            coach.analyze(sample())
            self.assertTrue(entered.wait(1))
            coach.analyze(sample(lap_dist_pct=.35))
            coach.analyze(sample(lap_dist_pct=.45))
            clock.value = 10
            release.set()
            coach._speech._queue.join()
            self.assertEqual(len(spoken), 1)
        finally:
            release.set()
            self.assertTrue(coach.close(timeout=2))

    def test_blocking_speech_does_not_block_analysis_and_close_reports_timeout(self):
        entered = threading.Event()
        release = threading.Event()
        events = []

        class FakeSpeech:
            def say(self, text):
                events.append(("say", threading.get_ident(), text))

            def runAndWait(self):
                entered.set()
                release.wait(2)

            def stop(self):
                events.append(("stop", threading.get_ident()))

        def factory():
            events.append(("init", threading.get_ident()))
            return FakeSpeech()

        coach = CoachEngine(speech_factory=factory, cooldown_s=0)
        try:
            coach.set_benchmark(reference())
            start = time.monotonic()
            self.assertIsNotNone(coach.analyze(sample()))
            self.assertLess(time.monotonic() - start, .5)
            self.assertTrue(entered.wait(1))
            self.assertFalse(coach.close(timeout=.01))
        finally:
            release.set()
            self.assertTrue(coach.close(timeout=2))
        self.assertEqual(events[0][0], "init")
        self.assertNotEqual(events[0][1], threading.get_ident())
        self.assertEqual(events[0][1], events[-1][1])

    def test_speech_initialization_failure_keeps_console_analysis_running(self):
        failed = threading.Event()

        def broken_factory():
            failed.set()
            raise RuntimeError("fake speech failure")

        with self.assertLogs("coach_engine", level="ERROR"):
            coach = CoachEngine(speech_factory=broken_factory)
            self.assertTrue(failed.wait(1))
            coach.set_benchmark(reference())
            self.assertIsNotNone(coach.analyze(sample()))
            coach.close(timeout=1)


if __name__ == "__main__":
    unittest.main()
