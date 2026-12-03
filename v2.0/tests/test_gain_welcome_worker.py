# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
"""New gain tickets and independent pit greetings; injected speakers only."""
import math
import threading
import unittest
from unittest.mock import Mock, patch

from coach_engine import CoachEngine, _SpeechWorker, run_voice_test


class GainWelcomeWorkerTests(unittest.TestCase):
    def test_preview_applies_each_new_gain_to_all_sentences(self):
        for gain in (18, 21, 24):
            with self.subTest(gain=gain):
                events = []
                class Speaker:
                    def set_gain_db(self, value):
                        self.gain = value
                    def set_style(self, value):
                        pass
                    def set_voice(self, value):
                        pass
                    def say(self, text):
                        self.text = text
                    def speak_prepared(self, current):
                        if not current():
                            return False
                        events.append((self.gain, self.text))
                        return True
                    def stop(self):
                        pass
                result = run_voice_test(style="friendly", gain_db=gain,
                                        test_phrases=("甲", "乙"), speech_factory=Speaker)
                self.assertEqual(result, 0)
                self.assertEqual(events, [(gain, "甲"), (gain, "乙")])

    def test_welcome_survives_advice_reset_without_consuming_driving_cooldown(self):
        entered, release = threading.Event(), threading.Event()
        spoken = []
        class Speaker:
            def __init__(self):
                entered.set()
                release.wait(2)
            def set_gain_db(self, gain):
                self.gain = gain
            def say(self, text):
                self.text = text
            def runAndWait(self):
                spoken.append((self.text, self.gain))
            def stop(self):
                pass
        coach = CoachEngine(speech_factory=Speaker)
        try:
            self.assertTrue(entered.wait(1))
            coach.set_voice_gain_db(24)
            self.assertTrue(coach.announce_welcome("欢迎测试客户"))
            coach.suspend()
            coach.begin_lap(1)
            coach.clear_benchmark()
            self.assertEqual(coach._last_advice_at, -math.inf)
            release.set()
            coach._speech._queue.join()
            self.assertEqual(spoken, [("欢迎测试客户", 24)])
        finally:
            release.set()
            self.assertTrue(coach.close(2))

    def test_mute_cancels_queued_welcome(self):
        entered, release = threading.Event(), threading.Event()
        speaker = Mock()
        def factory():
            entered.set()
            release.wait(2)
            return speaker
        coach = CoachEngine(speech_factory=factory)
        try:
            self.assertTrue(entered.wait(1))
            self.assertTrue(coach.announce_welcome("不应播出"))
            coach.set_voice_enabled(False)
            release.set()
            coach._speech._queue.join()
            speaker.say.assert_not_called()
            self.assertFalse(coach.announce_welcome("静音不排队"))
        finally:
            release.set()
            self.assertTrue(coach.close(2))

    def test_cancel_welcome_leaves_driving_ticket_current(self):
        entered, release = threading.Event(), threading.Event()
        spoken = []
        class Speaker:
            def say(self, text):
                self.text = text
            def runAndWait(self):
                spoken.append(self.text)
            def stop(self):
                pass
        def factory():
            entered.set()
            release.wait(2)
            return Speaker()
        worker = _SpeechWorker(factory, lambda: 0, 4)
        try:
            self.assertTrue(entered.wait(1))
            welcome = worker.submit("过期欢迎", gain_db=18, welcome=True)
            advice = worker.submit("仍有效建议", gain_db=18)
            worker.cancel_welcome()
            release.set()
            self.assertTrue(welcome.done.wait(1))
            self.assertTrue(advice.done.wait(1))
            self.assertEqual((welcome.status, advice.status), ("dropped", "completed"))
            self.assertEqual(spoken, ["仍有效建议"])
        finally:
            release.set()
            self.assertTrue(worker.close(2))

    def test_synthesis_that_finishes_after_deadline_is_not_reported_as_played(self):
        now = [0.0]
        class Speaker:
            def say(self, text):
                pass
            def set_gain_db(self, value):
                pass
            def speak_prepared(self, current):
                now[0] = 5
                return current()
            def stop(self):
                pass
        worker = _SpeechWorker(Speaker, lambda: now[0], 4)
        try:
            ticket = worker.submit("合成后已过期", gain_db=21)
            self.assertTrue(ticket.done.wait(1))
            self.assertEqual(ticket.status, "dropped")
        finally:
            self.assertTrue(worker.close(2))

    def test_invalid_gain_never_starts_preview_worker(self):
        with patch("coach_engine._SpeechWorker") as worker:
            for gain in (True, 19, 18.0):
                with self.subTest(gain=gain), self.assertRaises(ValueError):
                    run_voice_test(gain_db=gain)
            worker.assert_not_called()


if __name__ == "__main__":
    unittest.main()
