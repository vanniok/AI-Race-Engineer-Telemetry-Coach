# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
"""Configured live phrases keep coaching decisions and fake speech snapshots intact."""
from dataclasses import replace
from types import MappingProxyType, SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from coach_engine import CoachEngine, run_voice_test
import voice_packs
from voice_packs import corner_label, metric_label, render_event


class CoachVoiceEventTests(unittest.TestCase):
    def setUp(self):
        self.now = 0.0
        self.coach = CoachEngine(voice_enabled=False, clock=lambda: self.now)
        self.addCleanup(self.coach.close)
        self.coach.set_benchmark([
            {"distance_pct": d, "speed": 150, "throttle": .8,
             "brake": .1, "steering": 0}
            for d in (0, .5, 1)], 10)

    @staticmethod
    def frame(**changes):
        values = dict(lap_dist_pct=.27, speed_kmh=135, throttle=.5, brake=0, steering=0)
        values.update(changes)
        return SimpleNamespace(**values)

    def reset_for_next_message(self):
        self.coach.reset_lap()
        self.now += 9

    def test_advice_events_use_custom_or_cleared_address_for_all_evidence_paths(self):
        for address in ("  小林  ", "", None):
            self.coach.set_voice_address(address)
            normalized = "小林" if address else ""
            self.assertEqual(self.coach.voice_address, normalized)
            for event, changes in (("advice_brake", {"brake": .3}),
                                   ("advice_throttle", {}),
                                   ("advice_speed", {"throttle": .8})):
                with self.subTest(address=address, event=event):
                    self.reset_for_next_message()
                    message = self.coach.analyze(self.frame(**changes))
                    self.assertEqual(message, render_event(event, style="friendly",
                                                          address=normalized, deficit=15.0))
                    self.assertNotIn("哥哥", message)
                    self.assertFalse(message.startswith("，"))

    def test_engineer_advice_ignores_custom_address(self):
        self.coach.set_voice_style("engineer")
        self.coach.set_voice_address("小林")
        message = self.coach.analyze(self.frame())
        self.assertEqual(message, render_event("advice_throttle", style="engineer",
                                              address="小林", deficit=15.0))
        self.assertNotIn("小林", message)
        self.assertNotIn("哥哥", message)

    def test_focus_shortening_uses_labels_and_reminder_uses_current_address(self):
        target = {"end_pct": .25, "corner_name": "名称超过十二个字符的一个测试弯道",
                  "metric": "unknown-metric", "message": "很长的复盘说明，" * 10}
        self.coach.set_voice_address("旧称呼")
        with patch("coach_engine.render_event", wraps=render_event) as renderer:
            self.coach.set_focus_targets([target], 10)
        corner = corner_label(style="friendly")
        topic = metric_label("unknown-metric", style="friendly")
        shortened = render_event("focus_short", style="friendly", address="",
                                 corner=corner, topic=topic)
        renderer.assert_called_once_with("focus_short", style="friendly", address="",
                                         corner=corner, topic=topic)
        self.assertEqual(self.coach._focus_targets[0]["message"], shortened)
        self.assertEqual(target["message"], "很长的复盘说明，" * 10)
        self.coach.set_voice_address("新称呼")
        self.assertIsNone(self.coach.analyze(self.frame()))
        self.now = .51
        with patch("coach_engine.render_event", wraps=render_event) as renderer:
            message = self.coach.analyze(self.frame())
        self.assertEqual(renderer.call_count, 2)
        renderer.assert_any_call("focus_short", style="friendly", address="",
                                 corner=corner, topic=topic)
        renderer.assert_any_call("focus_reminder", style="friendly", address="新称呼",
                                 message=shortened, corner=corner, topic=topic)
        self.assertIn("新称呼", message)
        self.assertNotIn("旧称呼", message)

    def test_focus_style_switch_renders_current_short_template_and_labels(self):
        packs = {}
        for style, prefix in (("friendly", "F"), ("engineer", "E")):
            base = voice_packs.get_pack(style)
            messages = {**base.messages,
                        "focus_short": (prefix + "-short({corner}|{topic})",),
                        "focus_reminder": (prefix + "-reminder:{message}",)}
            labels = MappingProxyType({
                "corner_default": prefix + "-corner",
                "metric": MappingProxyType({**base.labels["metric"], "default": prefix + "-topic"})})
            packs[style] = replace(base, messages=MappingProxyType(messages), labels=labels)
        raw_message = "原始复盘目标，保持三圈的分析内容。" * 5
        self.coach.begin_lap(1)
        with patch.object(voice_packs, "get_pack", side_effect=packs.__getitem__):
            self.coach.set_focus_targets([{"end_pct": .25, "message": raw_message}], 10)
            self.assertEqual(self.coach._focus_targets[0]["_raw_message"], raw_message)
            self.assertIsNone(self.coach.analyze(self.frame()))
            self.now = .51
            self.assertEqual(self.coach.analyze(self.frame()),
                             "F-reminder:F-short(F-corner|F-topic)")
            self.coach.set_voice_style("engineer")
            self.assertEqual(self.coach._focus_laps_remaining, 3)
            self.assertEqual(self.coach._last_advice_at, .51)
            self.assertEqual(self.coach._announced_focus, {0})
            self.coach.begin_lap(2)
            self.assertEqual(self.coach._focus_laps_remaining, 2)
            self.now = 1
            self.assertIsNone(self.coach.analyze(self.frame()))
            self.now = 1.6
            self.assertIsNone(self.coach.analyze(self.frame()))
            self.now = 8.51
            self.assertEqual(self.coach.analyze(self.frame()),
                             "E-reminder:E-short(E-corner|E-topic)")
            self.assertEqual(self.coach._focus_laps_remaining, 2)

    def test_focus_reminder_supports_empty_and_engineer_address(self):
        for style, address in (("friendly", ""), ("friendly", None), ("engineer", "小林")):
            with self.subTest(style=style, address=address):
                self.coach.clear_focus_targets()
                self.reset_for_next_message()
                self.coach.set_voice_style(style)
                self.coach.set_voice_address(address)
                self.coach.set_focus_targets([{
                    "end_pct": .25, "corner_name": "测试弯", "metric": "brake_release",
                    "message": "下圈检查测试弯的刹车释放。"}], 10)
                self.assertIsNone(self.coach.analyze(self.frame()))
                self.now += .51
                message = self.coach.analyze(self.frame())
                self.assertIn("复盘目标", message)
                self.assertNotIn("小林", message)
                self.assertNotIn("哥哥", message)
                self.assertFalse(message.startswith("，"))

    def test_analyze_uses_one_style_voice_and_address_snapshot(self):
        speech = Mock()
        speech.close.return_value = True
        self.coach._speech = speech
        self.coach.voice_enabled = True
        self.coach.set_voice_id("old-voice")
        self.coach.set_voice_address("旧称呼")

        def change_settings_during_render(event, **values):
            self.coach.set_voice_style("engineer")
            self.coach.set_voice_id("new-voice")
            self.coach.set_voice_address("新称呼")
            return render_event(event, **values)

        with patch("coach_engine.render_event", side_effect=change_settings_during_render):
            message = self.coach.analyze(self.frame())
        self.assertIn("旧称呼", message)
        self.assertNotIn("新称呼", message)
        speech.submit.assert_called_once_with(message, style="friendly", voice_id="old-voice", gain_db=0)

    def test_changing_address_preserves_threshold_cooldown_and_segment_limits(self):
        self.coach.set_voice_address("小林")
        self.assertIsNone(self.coach.analyze(self.frame(speed_kmh=145)))
        self.assertIsNotNone(self.coach.analyze(self.frame(speed_kmh=144.9)))
        self.coach.set_voice_address("")
        self.now = 1
        self.assertIsNone(self.coach.analyze(self.frame(lap_dist_pct=.35)))
        self.now = 8
        self.assertIsNone(self.coach.analyze(self.frame(lap_dist_pct=.28)))
        self.assertIsNotNone(self.coach.analyze(self.frame(lap_dist_pct=.35)))

    def test_address_remains_literal_and_closed_engine_keeps_its_settings(self):
        address = "<pitch>小林</pitch>{corner}"
        self.coach.set_voice_address(address)
        self.assertIn(address, self.coach.analyze(self.frame()))
        with self.assertRaises(ValueError):
            self.coach.set_voice_address({"address": "小林"})
        self.coach.close()
        self.coach.set_voice_address(None)
        self.assertEqual(self.coach.voice_address, address)


class VoiceTestPhraseSourceTests(unittest.TestCase):
    @staticmethod
    def speaker(spoken):
        class Speaker:
            def say(self, message):
                spoken.append(message)

            def runAndWait(self):
                pass

            def stop(self):
                pass

        return Speaker

    def test_selected_style_reads_rendered_pack_preview(self):
        phrases = ("配置试听一。", "配置试听二。", "配置试听三。")
        spoken = []
        with patch("coach_engine.preview_phrases", return_value=phrases) as preview:
            result = run_voice_test(style="friendly", speech_factory=self.speaker(spoken), timeout_s=1)
        self.assertEqual(result, 0)
        self.assertEqual(spoken, list(phrases))
        preview.assert_called_once_with("friendly")

    def test_explicit_preview_keeps_caller_rendered_address(self):
        phrases = ("小林，试听一。", "小林，试听二。", "小林，试听三。")
        spoken = []
        with patch("coach_engine.preview_phrases") as preview:
            result = run_voice_test(style="friendly", test_phrases=phrases,
                                    speech_factory=self.speaker(spoken), timeout_s=1)
        self.assertEqual(result, 0)
        self.assertEqual(spoken, list(phrases))
        preview.assert_not_called()

    def test_legacy_diagnostic_reads_pack_without_setting_a_style(self):
        phrases = ("语音测试，第一句。", "语音测试，第二句。", "语音测试，第三句。")
        spoken = []
        with patch("coach_engine.event_templates", return_value=phrases) as templates:
            result = run_voice_test(speech_factory=self.speaker(spoken), timeout_s=1)
        self.assertEqual(result, 0)
        self.assertEqual(spoken, list(phrases))
        templates.assert_called_once_with("diagnostic", "engineer")


if __name__ == "__main__":
    unittest.main()
