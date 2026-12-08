# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
"""Configured rule consumers and explicit overrides; no audio, games or data."""
from dataclasses import replace
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from coaching_rules import get_rules
from coach_engine import CoachEngine
from lap_feedback import LapFeedback


def configured(**sections):
    base = get_rules()
    return replace(base, **{name: replace(getattr(base, name), **values)
                            for name, values in sections.items()})


def reference():
    return [{"distance_pct": distance, "speed": 100., "throttle": .9,
             "brake": 0., "steering": 0.} for distance in (0., .5, 1.)]


def sample(**changes):
    values = {"lap_dist_pct": .26, "speed_kmh": 90., "throttle": .2,
              "brake": 0., "steering": 0., "on_pit_road": False,
              "is_on_track": True, "is_replay": False}
    values.update(changes)
    return SimpleNamespace(**values)


def lap(duration):
    return {"lap_time": duration, "game_id": "ac", "track_name": "Synthetic / GP",
            "car_model": "Synthetic Car", "session_id": "synthetic-session"}


class ConfiguredCoachConsumersTests(unittest.TestCase):
    def make_coach(self, rules, **options):
        with patch("coach_engine.get_rules", return_value=rules):
            coach = CoachEngine(voice_enabled=False, **options)
        self.addCleanup(coach.close)
        coach.set_voice_style("engineer")
        return coach

    def test_constructor_uses_configured_defaults_including_speech_age(self):
        values = {"speed_loss_threshold_kmh": 7., "brake_delta_threshold": .2,
                  "throttle_delta_threshold": .3, "cooldown_s": 2.,
                  "spatial_points": 200, "speech_max_age_s": 9.,
                  "min_coaching_speed_kmh": 35., "max_speed_deficit_kmh": 70.}
        coach = self.make_coach(configured(driving=values))
        for name, expected in values.items():
            with self.subTest(name=name):
                self.assertEqual(getattr(coach, "_speech_max_age_s" if name == "speech_max_age_s" else name), expected)

    def test_explicit_constructor_arguments_keep_priority_over_configuration(self):
        rules = configured(driving={"speed_loss_threshold_kmh": 7., "cooldown_s": 12.,
                                    "min_coaching_speed_kmh": 35., "max_speed_deficit_kmh": 70.})
        coach = self.make_coach(rules, speed_loss_threshold_kmh=2., cooldown_s=0.,
                                min_coaching_speed_kmh=0., max_speed_deficit_kmh=100.)
        self.assertEqual(coach.speed_loss_threshold_kmh, 2.)
        self.assertEqual(coach.cooldown_s, 0.)
        self.assertEqual(coach.min_coaching_speed_kmh, 0.)
        self.assertEqual(coach.max_speed_deficit_kmh, 100.)

    def test_explicit_none_is_not_silently_replaced_with_configuration(self):
        with patch("coach_engine.get_rules", return_value=get_rules()):
            with self.assertRaises(TypeError):
                CoachEngine(voice_enabled=False, speed_loss_threshold_kmh=None)
            with self.assertRaises(ValueError):
                CoachEngine(voice_enabled=False, cooldown_s=-1)

    def test_analysis_uses_one_snapshot_and_configured_speed_threshold(self):
        coach = self.make_coach(configured(driving={"speed_loss_threshold_kmh": 15., "cooldown_s": 0.}))
        coach.set_benchmark(reference(), 1)
        with patch("coach_engine.get_rules", side_effect=AssertionError("rules reread in live path")):
            self.assertIsNone(coach.analyze(sample(speed_kmh=90.)))
            self.assertIsNotNone(coach.analyze(sample(speed_kmh=80.)))
            coach.begin_lap(2)
            self.assertIsNotNone(coach.analyze(sample(speed_kmh=80.)))

    def test_configured_segment_count_keeps_once_per_segment_policy(self):
        coach = self.make_coach(configured(driving={"segment_count": 4, "cooldown_s": 0.}))
        coach.set_benchmark(reference(), 1)
        self.assertIsNotNone(coach.analyze(sample(lap_dist_pct=.26)))
        self.assertIsNone(coach.analyze(sample(lap_dist_pct=.4)))
        self.assertIsNotNone(coach.analyze(sample(lap_dist_pct=.51)))

    def test_configured_throttle_brake_limit_reaches_existing_advice_branch(self):
        coach = self.make_coach(configured(driving={"throttle_brake_max": .15,
                                                    "brake_delta_threshold": .2}))
        coach.set_benchmark(reference(), 1)
        self.assertIn("油门输入较低", coach.analyze(sample(brake=.1)))

    def test_focus_configuration_controls_safe_window_and_target_lifetime(self):
        now = [0.]
        rules = configured(focus={"max_targets": 1, "lap_count": 2,
                                  "max_message_chars": 5, "max_corner_chars": 3,
                                  "steering_max": .3, "brake_max": .2, "throttle_min": .1,
                                  "min_speed_kmh": 30., "straight_stable_s": 1.,
                                  "after_corner_min": .05, "after_corner_max": .12})
        coach = self.make_coach(rules, clock=lambda: now[0])
        coach.set_benchmark(reference(), 1)
        coach.begin_lap(1)
        coach.set_focus_targets([{"end_pct": .2, "corner_name": "测试很长弯名",
                                  "message": "下圈检查测试弯道的刹车释放。"},
                                 {"end_pct": .3, "message": "第二目标"}], 1)
        self.assertEqual(len(coach._focus_targets), 1)
        self.assertNotIn("测试很长弯名", coach._focus_targets[0]["message"])
        current = sample(speed_kmh=40., throttle=.2, brake=.1, steering=.2)
        self.assertIsNone(coach.analyze(current))
        now[0] = .9
        self.assertIsNone(coach.analyze(current))
        now[0] = 1.01
        self.assertIn("复盘目标", coach.analyze(current))
        coach.begin_lap(2)
        self.assertTrue(coach._focus_targets)
        coach.begin_lap(3)
        self.assertEqual(coach._focus_targets, [])


class ConfiguredLapFeedbackTests(unittest.TestCase):
    def test_lap_feedback_uses_configured_delta_and_keeps_best_priority(self):
        with patch("lap_feedback.get_rules", return_value=configured(lap_feedback={"delta_s": .5})):
            feedback = LapFeedback()
        feedback.completed(lap(100.), personal_best=90.)
        with patch("lap_feedback.get_rules", side_effect=AssertionError("rules reread per lap")):
            self.assertEqual(feedback.completed(lap(99.5))["event"], "steady")
            self.assertEqual(feedback.completed(lap(98.))["event"], "faster")
            self.assertEqual(feedback.completed(lap(100.))["event"], "slower")
            self.assertEqual(feedback.completed(lap(89.))["event"], "best")


if __name__ == "__main__":
    unittest.main()
