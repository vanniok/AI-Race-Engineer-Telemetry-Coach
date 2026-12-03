# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
"""Review targets respect shared cooldown, reference identity, and quiet corners."""
from types import SimpleNamespace
import unittest

from coach_engine import CoachEngine


class FocusTests(unittest.TestCase):
    def setUp(self):
        self.now = 0.0
        self.coach = CoachEngine(voice_enabled=False, clock=lambda: self.now)
        self.addCleanup(self.coach.close)
        self.coach.set_benchmark([
            {"distance_pct": d, "speed": 120, "throttle": 1, "brake": 0, "steering": 0}
            for d in (0, .5, 1)], 10)
        self.coach.begin_lap(1)
        self.targets = [{"corner_name": "测试弯", "start_pct": .15, "end_pct": .25,
                         "loss_s": .5, "message": "下圈检查测试弯的刹车释放。"}]

    def frame(self, **values):
        data = {"lap_dist_pct": .27, "speed_kmh": 120, "throttle": 1, "brake": 0, "steering": 0}
        data.update(values)
        return SimpleNamespace(**data)

    def arm(self):
        self.coach.set_focus_targets(self.targets, 10)

    def test_post_corner_target_requires_straight_interval_and_does_not_require_speed_loss(self):
        self.arm()
        self.assertIsNone(self.coach.analyze(self.frame()))
        self.now = .51
        message = self.coach.analyze(self.frame())
        self.assertIn("复盘目标", message)
        self.now = 20
        self.assertIsNone(self.coach.analyze(self.frame()))

    def test_braking_and_turning_reset_straight_window(self):
        self.arm()
        self.coach.analyze(self.frame())
        self.now = 1
        self.assertIsNone(self.coach.analyze(self.frame(brake=.1)))
        self.now = 2
        self.assertIsNone(self.coach.analyze(self.frame(steering=.2)))
        self.now = 3
        self.assertIsNone(self.coach.analyze(self.frame()))
        self.now = 3.51
        self.assertIsNotNone(self.coach.analyze(self.frame()))

    def test_low_speed_and_excessive_deficit_never_speak_targets(self):
        self.arm()
        for speed in (0, 19, 30):
            self.now += 1
            self.assertIsNone(self.coach.analyze(self.frame(speed_kmh=speed)))
        self.assertIsNone(self.coach._straight_since)

    def test_wrong_reference_cannot_set_goals_and_change_clears_them(self):
        self.coach.set_focus_targets(self.targets, 11)
        self.assertEqual(self.coach._focus_targets, [])
        self.arm()
        self.coach.set_benchmark([
            {"distance_pct": d, "speed": 120, "throttle": 1, "brake": 0, "steering": 0}
            for d in (0, .5, 1)], 11)
        self.assertEqual(self.coach._focus_targets, [])

    def test_goal_stays_stable_for_three_lap_periods_and_expires(self):
        self.arm()
        changed = [{**self.targets[0], "message": "别的目标"}]
        self.coach.set_focus_targets(changed, 10)
        self.assertEqual(self.coach._focus_targets[0]["message"], self.targets[0]["message"])
        for lap in (2, 3):
            self.coach.begin_lap(lap)
            self.assertTrue(self.coach._focus_targets)
        self.coach.begin_lap(4)
        self.assertEqual(self.coach._focus_targets, [])

    def test_target_obeys_existing_rule_cooldown(self):
        self.assertIsNotNone(self.coach.analyze(self.frame(speed_kmh=110)))
        self.arm()
        self.now = 1
        self.assertIsNone(self.coach.analyze(self.frame()))
        self.now = 2
        self.assertIsNone(self.coach.analyze(self.frame()))
        self.now = 8.01
        self.assertIsNotNone(self.coach.analyze(self.frame()))

    def test_targets_suppress_generic_speed_messages(self):
        self.arm()
        self.assertIsNone(self.coach.analyze(self.frame(lap_dist_pct=.5, speed_kmh=100)))

    def test_finish_wrapping_target_uses_same_post_corner_rule(self):
        self.coach.set_focus_targets([{**self.targets[0], "end_pct": .99}], 10)
        self.assertIsNone(self.coach.analyze(self.frame(lap_dist_pct=.02)))
        self.now = 1
        self.assertIsNotNone(self.coach.analyze(self.frame(lap_dist_pct=.02)))


if __name__ == "__main__":
    unittest.main()
