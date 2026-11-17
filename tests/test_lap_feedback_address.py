# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
"""Customer address rendering with deterministic templates and no audio or I/O."""
import unittest

from lap_feedback import LapFeedback


def lap(duration, session="session"):
    return {"lap_time": duration, "track_name": "Test Track", "car_model": "Test Car",
            "game_id": "iracing", "session_id": session}


class LapFeedbackAddressTests(unittest.TestCase):
    def test_omitted_address_keeps_existing_default_message(self):
        result = LapFeedback().completed(lap(100))
        self.assertEqual(result["message"], "第一圈有效成绩记下来啦，哥哥，我们继续。")

    def test_custom_address_replaces_named_templates_without_forcing_every_message(self):
        scenarios = {
            "first": [(100, "first"), (100, "next")],
            "best": [(100, "session"), (79, "session"), (78, "session")],
            "faster": [(100, "session"), (99, "session"), (98, "session"), (97, "session")],
            "steady": [(100, "session"), (100.01, "session"), (100.02, "session")],
            "slower": [(100, "session"), (101, "session"), (102, "session")],
        }
        for event, laps in scenarios.items():
            with self.subTest(event=event):
                feedback = LapFeedback()
                messages = []
                for duration, session in laps:
                    result = feedback.completed(lap(duration, session), personal_best=80, address=" 阿杰 ")
                    if result["event"] == event:
                        messages.append(result["message"])
                self.assertTrue(any("阿杰，" in message for message in messages))
                self.assertTrue(all("哥哥" not in message and "{address}" not in message for message in messages))
                if event != "best":
                    self.assertTrue(any("阿杰" not in message for message in messages))

    def test_empty_address_omits_vocative_and_its_punctuation(self):
        for address in ("", "   ", None):
            with self.subTest(address=address):
                feedback = LapFeedback()
                first = feedback.completed(lap(100), address=address)
                best = feedback.completed(lap(99), address=address)
                self.assertEqual(first["message"], "第一圈有效成绩记下来啦，我们继续。")
                self.assertEqual(best["message"], "哇，新的个人最佳，好棒！")

    def test_engineer_style_remains_neutral_with_custom_address(self):
        feedback = LapFeedback()
        messages = [feedback.completed(lap(duration), style="engineer", personal_best=80,
                                       address="姐姐")["message"]
                    for duration in (100, 99, 99.01, 101, 79)]
        self.assertTrue(all("哥哥" not in message and "姐姐" not in message for message in messages))
        self.assertEqual(messages[0], "首个有效圈已记录。")


if __name__ == "__main__":
    unittest.main()
