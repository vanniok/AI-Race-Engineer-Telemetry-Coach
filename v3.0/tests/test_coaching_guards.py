# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
"""Regression checks for advice outside useful training speeds; no audio or SDK."""
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from coach_engine import CoachEngine


def profile(speed):
    return [{"distance_pct": distance, "speed": speed, "throttle": .8,
             "brake": .1, "steering": 0.0} for distance in (0.0, .5, 1.0)]


def sample(speed=135.0, distance=.25):
    return SimpleNamespace(lap_dist_pct=distance, speed_kmh=speed,
                           throttle=.5, brake=0.0, on_pit_road=False,
                           is_on_track=True, is_replay=False)


class CoachingGuardTests(unittest.TestCase):
    def setUp(self):
        self.now = 0.0
        self.coach = CoachEngine(voice_enabled=False, clock=lambda: self.now)
        self.addCleanup(self.coach.close)
        self.coach.set_benchmark(profile(150.0), benchmark_id=12)

    def fake_speech(self):
        worker = Mock()
        worker.close.return_value = True
        self.coach._speech = worker
        self.coach.voice_enabled = True
        return worker

    def test_stationary_and_crawling_speeds_do_not_generate_advice(self):
        # Use a slow reference so the upper deficit guard cannot mask this one.
        self.coach.set_benchmark(profile(35.0))
        for speed in (0.0, 1.0, 10.0, 19.999):
            with self.subTest(speed=speed):
                self.assertIsNone(self.coach.analyze(sample(speed)))

    def test_minimum_speed_boundary_remains_coachable(self):
        self.coach.set_benchmark(profile(35.0))
        self.assertIsNotNone(self.coach.analyze(sample(20.0)))

    def test_extreme_166_kmh_deficit_does_not_generate_training_advice(self):
        self.coach.set_benchmark(profile(200.0))
        self.assertIsNone(self.coach.analyze(sample(34.0)))

    def test_maximum_speed_deficit_boundary_remains_coachable(self):
        self.assertIsNotNone(self.coach.analyze(sample(70.0)))  # 150 - 70 = 80

    def test_normal_low_speed_corner_remains_coachable(self):
        self.coach.set_benchmark(profile(45.0))
        self.assertIsNotNone(self.coach.analyze(sample(30.0)))

    def test_stationary_filter_does_not_spend_segment_or_cooldown(self):
        self.assertIsNone(self.coach.analyze(sample(0.0)))
        # Same position and instant: a filtered frame must not consume a chance.
        self.assertIsNotNone(self.coach.analyze(sample(135.0)))

    def test_extreme_filter_does_not_spend_segment_or_cooldown(self):
        self.coach.set_benchmark(profile(200.0))
        self.assertIsNone(self.coach.analyze(sample(34.0)))
        self.assertIsNotNone(self.coach.analyze(sample(185.0)))

    def test_low_speed_clears_queued_speech_even_during_cooldown(self):
        speech = self.fake_speech()
        self.assertIsNotNone(self.coach.analyze(sample()))
        speech.invalidate.reset_mock()
        self.now = 1.0
        self.assertIsNone(self.coach.analyze(sample(0.0, distance=.35)))
        speech.invalidate.assert_called()
        # Only the normal-speed frame was submitted to speech.
        self.assertEqual(speech.submit.call_count, 1)

    def test_extreme_deficit_clears_speech_even_in_announced_segment(self):
        self.coach.set_benchmark(profile(200.0))
        speech = self.fake_speech()
        self.assertIsNotNone(self.coach.analyze(sample(185.0)))
        speech.invalidate.reset_mock()
        self.assertIsNone(self.coach.analyze(sample(34.0)))
        speech.invalidate.assert_called()
        self.assertEqual(speech.submit.call_count, 1)

    def test_suspend_preserves_cooldown_and_announced_segments(self):
        speech = self.fake_speech()
        self.assertIsNotNone(self.coach.analyze(sample()))
        speech.invalidate.reset_mock()
        self.coach.suspend()
        speech.invalidate.assert_called()
        self.now = 1.0
        self.assertIsNone(self.coach.analyze(sample(distance=.35)))
        self.now = 8.0
        self.assertIsNotNone(self.coach.analyze(sample(distance=.35)))
        self.now = 20.0
        self.assertIsNone(self.coach.analyze(sample(distance=.25)))

    def test_continuous_low_speed_clears_speech_once_then_rearms_on_recovery(self):
        speech = self.fake_speech()
        for speed in (0.0, 5.0, 10.0, 15.0):
            self.assertIsNone(self.coach.analyze(sample(speed)))
        speech.invalidate.assert_called_once()
        self.assertIsNotNone(self.coach.analyze(sample(135.0)))
        self.assertIsNone(self.coach.analyze(sample(0.0)))
        self.assertEqual(speech.invalidate.call_count, 2)
        self.coach.suspend()
        self.assertEqual(speech.invalidate.call_count, 2)

    def test_diagnostic_context_is_logged_but_not_spoken(self):
        speech = self.fake_speech()
        with self.assertLogs("coach_engine", level="INFO") as captured:
            message = self.coach.analyze(sample())
        log = "\n".join(captured.output)
        for field in ("reference_id=12", "distance=25.00%", "current=135.0 km/h",
                      "reference=150.0 km/h"):
            self.assertIn(field, log)
            self.assertNotIn(field, message)
        speech.submit.assert_called_once_with(message, style="friendly", voice_id=None, gain_db=0)

    def test_invalid_guard_configuration_is_rejected(self):
        fields = ({"min_coaching_speed_kmh": -1.0},
                  {"min_coaching_speed_kmh": float("nan")},
                  {"min_coaching_speed_kmh": float("inf")},
                  {"max_speed_deficit_kmh": 0.0},
                  {"max_speed_deficit_kmh": 5.0},
                  {"max_speed_deficit_kmh": float("nan")},
                  {"max_speed_deficit_kmh": float("inf")},
                  {"speed_loss_threshold_kmh": 80.0, "max_speed_deficit_kmh": 80.0})
        for overrides in fields:
            with self.subTest(overrides=overrides), self.assertRaises(ValueError):
                CoachEngine(voice_enabled=False, **overrides)

    def test_zero_minimum_speed_configuration_is_supported(self):
        coach = CoachEngine(voice_enabled=False, min_coaching_speed_kmh=0.0)
        try:
            coach.set_benchmark(profile(15.0))
            self.assertIsNotNone(coach.analyze(sample(0.0)))
        finally:
            coach.close()


if __name__ == "__main__":
    unittest.main()
