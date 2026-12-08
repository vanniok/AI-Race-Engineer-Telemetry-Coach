# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
"""Rule wiring at the live/CLI boundaries, with synthetic data and no real IO."""
from dataclasses import replace
from pathlib import Path
import unittest
from unittest.mock import Mock, patch

import main
import pit_welcome
from coaching_rules import get_rules
from tests.test_welcome_compatibility import sample


class RuleRuntimeTests(unittest.TestCase):
    def run_frames(self, rules, frames, **options):
        clock = [0.0]
        values = iter(frames)
        reader = Mock(is_connected=True, connection_details={"phase": "live"})

        def read():
            try:
                current = next(values)
            except StopIteration:
                raise KeyboardInterrupt
            clock[0] = current.monotonic_time
            return current

        reader.read_sample.side_effect = read
        coach = Mock()
        coach.close.return_value = True
        coach.announce_welcome.return_value = True
        writer = Mock(revision=0, saved_count=0, failed_count=0, pending_count=0)
        writer.close.return_value = True
        loader = Mock()
        loader.best_for.return_value = None
        loader.poll.return_value = (False, None)
        loader.close.return_value = True
        review = Mock(completed_count=0, failed_count=0, dropped_count=0)
        review.poll.return_value = None
        review.close.return_value = True
        events = []
        with (patch("main.get_rules", return_value=rules),
              patch("pit_welcome.get_rules", return_value=rules),
              patch("main.TelemetryStorage"), patch("main.AsyncLapWriter", return_value=writer),
              patch("main.CoachEngine", return_value=coach) as constructor,
              patch("main.BenchmarkLoader", return_value=loader),
              patch("main.ReviewWorker", return_value=review),
              patch("main.time.monotonic", side_effect=lambda: clock[0]), patch("main.time.sleep")):
            result = main.run_live(main.PROJECT_DIR / "work" / "fake-rule-runtime.db", 30, 5, True,
                                   game_id="ac", reader_factory=lambda: reader, event_sink=events.append,
                                   voice_settings=lambda: {"enabled": True, "customer_name": "测试车手"},
                                   **options)
        self.assertEqual(result, 0)
        return constructor.call_args.kwargs, coach, events

    def test_live_defaults_use_configuration_but_explicit_arguments_win(self):
        base = get_rules()
        rules = replace(base, driving=replace(base.driving, min_coaching_speed_kmh=12,
                                             max_speed_deficit_kmh=65))
        for overrides, expected in (({}, (12, 65)),
                                    ({"min_coaching_speed_kmh": 35, "max_speed_deficit_kmh": 90}, (35, 90))):
            with self.subTest(overrides=overrides):
                kwargs, _, _ = self.run_frames(rules, [sample(0)], **overrides)
                self.assertEqual((kwargs["min_coaching_speed_kmh"], kwargs["max_speed_deficit_kmh"]), expected)

    def test_custom_fallback_thresholds_are_shared_by_start_and_cancellation(self):
        base = get_rules()
        rules = replace(base, welcome=replace(base.welcome, fallback_speed_max=3,
                                              fallback_throttle_max=.2, fallback_stable_s=1))
        stationary = [sample(index * .25, speed_kmh=2, throttle=.1) for index in range(7)]
        _, coach, events = self.run_frames(rules, stationary)
        coach.announce_welcome.assert_called_once_with(pit_welcome.welcome_message("测试车手"))
        coach.cancel_welcome.assert_not_called()
        self.assertEqual([event["welcome_trigger"] for event in events if event["kind"] == "welcome"],
                         ["session_stop"])
        _, departed, _ = self.run_frames(rules, [*stationary, sample(1.75, speed_kmh=4, throttle=.1)])
        departed.announce_welcome.assert_called_once()
        departed.cancel_welcome.assert_called_once_with()

    def test_welcome_explicit_constructor_override_is_preserved(self):
        base = get_rules()
        rules = replace(base, welcome=replace(base.welcome, entry_stable_s=1.5, exit_stable_s=3,
                                              max_speed_kmh=10, max_sample_gap_s=.6,
                                              reconnect_grace_s=4, fallback_stable_s=3))
        with patch("pit_welcome.get_rules", return_value=rules):
            default = pit_welcome.PitWelcomeObserver()
            explicit = pit_welcome.PitWelcomeObserver(entry_stable_s=.25, exit_stable_s=1,
                                                     max_speed_kmh=15, max_sample_gap_s=.5,
                                                     reconnect_grace_s=2, fallback_stable_s=1)
        self.assertEqual((default.entry_stable_s, default.exit_stable_s, default.fallback_stable_s),
                         (1.5, 3, 3))
        self.assertEqual((explicit.entry_stable_s, explicit.exit_stable_s, explicit.max_speed_kmh,
                          explicit.max_sample_gap_s, explicit.reconnect_grace_s, explicit.fallback_stable_s),
                         (.25, 1, 15, .5, 2, 1))

    def test_cli_defaults_and_explicit_override(self):
        base = get_rules()
        rules = replace(base, driving=replace(base.driving, min_coaching_speed_kmh=12,
                                             max_speed_deficit_kmh=65))
        for arguments, expected in ((["--no-voice"], (12, 65)),
                                    (["--no-voice", "--min-coaching-speed", "33",
                                      "--max-speed-deficit", "88"], (33, 88))):
            with self.subTest(arguments=arguments):
                with (patch("main.get_rules", return_value=rules),
                      patch("main.prepare_game_database", return_value=Path(main.PROJECT_DIR) / "work/fake-cli.db"),
                      patch("main.run_live", return_value=0) as run):
                    self.assertEqual(main.main(arguments), 0)
                self.assertEqual((run.call_args.kwargs["min_coaching_speed_kmh"],
                                  run.call_args.kwargs["max_speed_deficit_kmh"]), expected)


if __name__ == "__main__":
    unittest.main()
