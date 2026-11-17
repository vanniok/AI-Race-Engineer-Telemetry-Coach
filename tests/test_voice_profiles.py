# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
"""Profile delivery and live wording regressions. All speakers are fake."""
from dataclasses import FrozenInstanceError
import threading
import time
from types import SimpleNamespace
import unittest

from coach_engine import CoachEngine, SpeechTicket, _SpeechWorker, run_voice_test
from voice_profiles import VOICE_PROFILES, get_voice_profile


class ProfileTests(unittest.TestCase):
    def test_profiles_are_immutable_and_have_distinct_delivery_and_samples(self):
        friendly = get_voice_profile("friendly")
        engineer = get_voice_profile("engineer")
        self.assertLess(friendly.sapi_rate, engineer.sapi_rate)
        self.assertLess(friendly.volume, engineer.volume)
        self.assertGreater(friendly.pitch, engineer.pitch)
        self.assertTrue(set(friendly.test_phrases).isdisjoint(engineer.test_phrases))
        with self.assertRaises(FrozenInstanceError):
            friendly.pitch = 10
        with self.assertRaises(TypeError):
            VOICE_PROFILES["other"] = friendly
        for value in (None, "unknown", [], "<pitch>"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                get_voice_profile(value)

    def test_old_ticket_constructor_remains_valid(self):
        ticket = SpeechTicket("旧接口", 1, 0.0, 0)
        self.assertIsNone(ticket.style)
        self.assertEqual(ticket.status, "queued")

    def test_selected_style_test_applies_style_before_each_different_phrase(self):
        scripts = {}
        for style in ("friendly", "engineer"):
            events = []

            class Speaker:
                def set_style(self, value):
                    events.append(("style", value, threading.get_ident()))

                def say(self, text):
                    events.append(("say", text, threading.get_ident()))

                def runAndWait(self):
                    pass

                def stop(self):
                    pass

            self.assertEqual(run_voice_test(style=style, speech_factory=Speaker, timeout_s=1), 0)
            self.assertEqual([(kind, value) for kind, value, _ in events],
                             [entry for phrase in get_voice_profile(style).test_phrases
                              for entry in (("style", style), ("say", phrase))])
            self.assertTrue(all(owner != threading.get_ident() for _, _, owner in events))
            scripts[style] = [value for kind, value, _ in events if kind == "say"]
        self.assertNotEqual(scripts["friendly"], scripts["engineer"])

    def test_invalid_voice_test_style_fails_before_constructing_a_worker(self):
        calls = []
        with self.assertRaises(ValueError):
            run_voice_test(style="unknown", speech_factory=lambda: calls.append("init"))
        self.assertEqual(calls, [])


class WorkerProfileTests(unittest.TestCase):
    def completed(self, ticket, status="completed"):
        self.assertIsNotNone(ticket)
        self.assertTrue(ticket.done.wait(1))
        self.assertEqual(ticket.status, status)

    def test_queued_ticket_keeps_its_profile_while_coach_style_changes(self):
        entered = threading.Event()
        release = threading.Event()
        played = []

        class Speaker:
            def set_style(self, style):
                self.style = style

            def say(self, text):
                played.append((text, self.style))

            def runAndWait(self):
                entered.set()
                release.wait(1)

            def stop(self):
                pass

        coach = CoachEngine(speech_factory=Speaker, cooldown_s=0)
        try:
            coach.set_voice_style("friendly")
            self.assertTrue(coach.announce_feedback("正在播放"))
            self.assertTrue(entered.wait(1))
            self.assertTrue(coach.announce_feedback("已排队的温柔提示"))
            queued = list(coach._speech._queue.queue)[0]
            coach.set_voice_style("engineer")
            self.assertEqual(queued.style, "friendly")
            release.set()
            coach._speech._queue.join()
            self.assertTrue(coach.announce_feedback("新的工程师提示"))
            coach._speech._queue.join()
            self.assertEqual(played, [("正在播放", "friendly"),
                                      ("已排队的温柔提示", "friendly"),
                                      ("新的工程师提示", "engineer")])
        finally:
            release.set()
            self.assertTrue(coach.close(1))

    def test_recreated_engine_gets_ticket_style_before_say(self):
        events = []
        instances = []

        class Speaker:
            def __init__(self):
                self.number = len(instances)
                instances.append(self)

            def set_style(self, style):
                events.append((self.number, "style", style))

            def say(self, text):
                events.append((self.number, "say", text))

            def runAndWait(self):
                if self.number == 0:
                    raise RuntimeError("fake first speaker failure")

            def stop(self):
                pass

        worker = _SpeechWorker(Speaker, time.monotonic, 4)
        try:
            with self.assertLogs("coach_engine", level="ERROR"):
                self.completed(worker.submit("第一条", style="friendly"), "failed")
            self.completed(worker.submit("下一条", style="engineer"))
            self.assertEqual(events, [(0, "style", "friendly"), (0, "say", "第一条"),
                                      (1, "style", "engineer"), (1, "say", "下一条")])
        finally:
            self.assertTrue(worker.close(1))

    def test_style_set_while_muted_applies_to_cold_engine_when_enabled(self):
        events = []

        class Speaker:
            def set_style(self, style):
                events.append(("style", style))

            def say(self, text):
                events.append(("say", text))

            def runAndWait(self):
                pass

            def stop(self):
                pass

        coach = CoachEngine(voice_enabled=False, speech_factory=Speaker)
        try:
            coach.set_voice_style("engineer")
            coach.set_voice_enabled(True)
            self.assertTrue(coach.announce_feedback("冷启动"))
            coach._speech._queue.join()
            self.assertEqual(events, [("style", "engineer"), ("say", "冷启动")])
        finally:
            self.assertTrue(coach.close(1))


class LiveWordingTests(unittest.TestCase):
    def coach(self, style):
        self.now = 0.0
        coach = CoachEngine(voice_enabled=False, clock=lambda: self.now)
        coach.set_voice_style(style)
        coach.set_benchmark([{"distance_pct": d, "speed": 150, "throttle": .8,
                              "brake": .1, "steering": 0} for d in (0, .5, 1)], 10)
        self.addCleanup(coach.close)
        return coach

    @staticmethod
    def frame(**changes):
        values = dict(lap_dist_pct=.27, speed_kmh=135, throttle=.5, brake=0, steering=0)
        values.update(changes)
        return SimpleNamespace(**values)

    def test_style_changes_wording_but_keeps_speed_and_input_facts(self):
        for changes, evidence in (({"brake": .3}, "刹车输入较高"), ({}, "油门输入较低"),
                                  ({"throttle": .8}, "弯道速度和行车路线")):
            messages = {style: self.coach(style).analyze(self.frame(**changes))
                        for style in ("friendly", "engineer")}
            self.assertNotEqual(*messages.values())
            for message in messages.values():
                self.assertIn("慢 15 公里每小时", message)
                self.assertIn(evidence, message)
            self.assertIn("我们一起", messages["friendly"])
            self.assertNotIn("哥哥", messages["engineer"])

    def test_focus_reminder_uses_current_style_and_preserves_target(self):
        messages = {}
        for style in ("friendly", "engineer"):
            coach = self.coach(style)
            coach.set_focus_targets([{"end_pct": .25, "message": "下圈检查测试弯的刹车释放。"}], 10)
            self.assertIsNone(coach.analyze(self.frame()))
            self.now = .51
            messages[style] = coach.analyze(self.frame())
            self.assertIn("复盘目标", messages[style])
            self.assertIn("下圈检查测试弯的刹车释放。", messages[style])
        self.assertNotEqual(*messages.values())

    def test_invalid_style_keeps_existing_style_and_closed_coach_does_not_change(self):
        coach = self.coach("engineer")
        with self.assertRaises(ValueError):
            coach.set_voice_style("unknown")
        self.assertEqual(coach.voice_style, "engineer")
        coach.close()
        coach.set_voice_style("friendly")
        self.assertEqual(coach.voice_style, "engineer")


if __name__ == "__main__":
    unittest.main()
