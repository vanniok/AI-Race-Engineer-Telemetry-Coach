# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
"""Fact-based lap messages and dynamic voice switches with fake workers only."""
import unittest
from unittest.mock import Mock

from coach_engine import CoachEngine
from lap_feedback import LapFeedback


def lap(duration, **updates):
    value = {"lap_time": duration, "track_name": "Track / GP", "car_model": "GT3",
             "game_id": "iracing", "session_id": "session"}
    value.update(updates)
    return value


class LapFeedbackTests(unittest.TestCase):
    def test_first_valid_lap_does_not_invent_a_previous_lap(self):
        result = LapFeedback().completed(lap(100))
        self.assertEqual(result["event"], "first")
        self.assertIsNone(result["previous_lap_time"])
        self.assertIsNone(result["delta_previous"])
        self.assertEqual(result["personal_best"], 100)

    def test_previous_lap_and_personal_best_are_different_comparisons(self):
        feedback = LapFeedback()
        feedback.completed(lap(100), personal_best=90)
        result = feedback.completed(lap(95))
        self.assertEqual(result["event"], "faster")
        self.assertEqual(result["previous_lap_time"], 100)
        self.assertEqual(result["personal_best"], 90)
        self.assertEqual(result["delta_previous"], -5)
        self.assertIn("上圈", result["message"])

    def test_personal_best_takes_priority_over_faster_than_previous(self):
        feedback = LapFeedback()
        feedback.completed(lap(100), personal_best=90)
        result = feedback.completed(lap(89))
        self.assertEqual(result["event"], "best")
        self.assertEqual(result["personal_best"], 89)
        self.assertIn("个人最佳", result["message"])

    def test_first_lap_can_improve_an_existing_historical_best(self):
        result = LapFeedback().completed(lap(89), personal_best=90)
        self.assertEqual(result["event"], "best")
        self.assertIsNone(result["previous_lap_time"])

    def test_slower_and_small_delta_use_correct_events(self):
        feedback = LapFeedback()
        feedback.completed(lap(100), personal_best=90)
        slower = feedback.completed(lap(101))
        steady = feedback.completed(lap(101.02))
        self.assertEqual(slower["event"], "slower")
        self.assertEqual(slower["delta_previous"], 1)
        self.assertEqual(steady["event"], "steady")

    def test_game_car_layout_and_session_changes_reset_previous_relationship(self):
        for changes in ({"game_id": "ac"}, {"car_model": "GT4"},
                        {"track_name": "Track / Short"}, {"session_id": "next"}):
            with self.subTest(changes=changes):
                feedback = LapFeedback()
                feedback.completed(lap(80), personal_best=75)
                result = feedback.completed(lap(120, **changes), personal_best=110)
                self.assertEqual(result["event"], "first")
                self.assertEqual(result["personal_best"], 110)
                self.assertIsNone(result["previous_lap_time"])

    def test_faster_templates_rotate_without_changing_the_underlying_fact(self):
        feedback = LapFeedback()
        feedback.completed(lap(100), personal_best=90)
        messages = []
        for duration in (99, 98, 97, 96):
            result = feedback.completed(lap(duration))
            self.assertEqual(result["event"], "faster")
            messages.append(result["message"])
        self.assertEqual(len(set(messages[:3])), 3)
        self.assertEqual(messages[0], messages[3])

    def test_engineer_style_uses_short_neutral_messages(self):
        feedback = LapFeedback()
        feedback.completed(lap(100), personal_best=90, style="engineer")
        result = feedback.completed(lap(95), style="engineer")
        self.assertNotIn("哥哥", result["message"])
        self.assertEqual(result["event"], "faster")

    def test_invalid_times_and_styles_are_rejected(self):
        for duration in (0, -1, float("nan"), float("inf")):
            with self.subTest(duration=duration), self.assertRaises(ValueError):
                LapFeedback().completed(lap(duration))
        with self.assertRaises(ValueError):
            LapFeedback().completed(lap(100), style="unknown")

    def test_explicit_reset_does_not_keep_previous_session_best(self):
        feedback = LapFeedback()
        feedback.completed(lap(80), personal_best=75)
        feedback.reset()
        result = feedback.completed(lap(100))
        self.assertEqual(result["event"], "first")
        self.assertEqual(result["personal_best"], 100)


class DynamicVoiceTests(unittest.TestCase):
    def setUp(self):
        self.now = 0.0
        self.coach = CoachEngine(voice_enabled=False, clock=lambda: self.now)
        self.addCleanup(self.coach.close)
        self.speech = Mock()
        self.speech.close.return_value = True
        self.coach._speech = self.speech

    def test_enabling_existing_worker_and_muting_never_construct_real_audio(self):
        self.coach.set_voice_enabled(True)
        self.assertTrue(self.coach.announce_feedback("有效圈反馈"))
        self.speech.submit.assert_called_once_with("有效圈反馈", style="friendly", voice_id=None, gain_db=0)
        self.coach.set_voice_enabled(False)
        self.speech.invalidate.assert_called_once()
        self.now = 20
        self.assertTrue(self.coach.announce_feedback("静音期间的反馈"))
        self.assertEqual(self.speech.submit.call_count, 1)
        self.coach.set_voice_enabled(False)
        self.speech.invalidate.assert_called_once()

    def test_lap_feedback_shares_voice_cooldown(self):
        self.coach.set_voice_enabled(True)
        self.assertTrue(self.coach.announce_feedback("第一条"))
        self.now = 1
        self.assertFalse(self.coach.announce_feedback("第二条"))
        self.now = 8.01
        self.assertTrue(self.coach.announce_feedback("第二条"))
        self.assertEqual(self.speech.submit.call_count, 2)

    def test_closed_coach_cannot_restart_voice(self):
        self.coach.close()
        self.coach.set_voice_enabled(True)
        self.assertFalse(self.coach.voice_enabled)
        self.assertFalse(self.coach.announce_feedback("关闭后"))
        self.speech.submit.assert_not_called()


if __name__ == "__main__":
    unittest.main()
