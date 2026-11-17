# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
"""Live coordination regressions with fake SDK, storage, detector and speech."""
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import pandas as pd

import main


def sample(**overrides):
    fields = {
        "session_id": "test-session", "track_name": "Test Circuit",
        "car_model": "Test Car", "track_temp_c": 30.0,
        "speed_kmh": 100.0, "lap_dist_pct": .25, "lap": 2,
        "on_pit_road": False, "track_wetness": 1,
        "brake": 0.0, "track_length_m": 1000,
    }
    fields.update(overrides)
    return SimpleNamespace(**fields)


def benchmark(**overrides):
    fields = {
        "id": 4, "lap_number": 7, "lap_time": 46.302,
        "track_name": "Test Circuit", "car_model": "Test Car",
        "track_temp": 30.0, "surface": "dry",
        "profile": [{"distance_pct": distance, "speed": 150.0,
                     "throttle": .8, "brake": 0.0, "steering": 0.0}
                    for distance in (0, .5, 1)],
    }
    fields.update(overrides)
    return fields


class _FakeClock:
    def __init__(self):
        self.tick = 0

    def __call__(self):
        return self.tick * .2


class _FakeDetector:
    def __init__(self, states, tokens=None):
        self.states = iter(states)
        self.tokens = iter(tokens) if tokens is not None else None
        self.recording = False
        self.lap_token = 1
        self.last_reset_reason = "fake detector state"
        self.max_gap_s = .5
        self._previous = None

    def feed(self, current):
        self._previous = current
        self.recording = next(self.states)
        if self.tokens is not None:
            self.lap_token = next(self.tokens)
        return []

    def finish(self):
        return []


class LiveCoachingStateTests(unittest.TestCase):
    def run_fake_live(self, samples, *, states=None, results=None, coach_hz=5, tokens=None,
                      brake_cues_enabled=False):
        clock = _FakeClock()
        sequence = iter(samples)
        reader = Mock()
        reader.is_connected = True

        def read_sample():
            try:
                current = next(sequence)
            except StopIteration:
                raise KeyboardInterrupt
            clock.tick += 1
            return current

        reader.read_sample.side_effect = read_sample
        detector = _FakeDetector(states if states is not None else [True] * len(samples), tokens)
        coach = Mock()
        selected_at, cues = [], []
        coach.set_benchmark.side_effect = lambda _, lap_id, **kwargs: selected_at.append((clock.tick, lap_id))

        def announce_cue(message, still_current):
            if not still_current():
                return False
            cues.append((clock.tick, message))
            return True

        coach.announce_brake_cue.side_effect = announce_cue
        coach.close.return_value = True
        writer = Mock(revision=0, saved_count=0, failed_count=0)
        writer.close.return_value = True
        loader = Mock()
        loader.poll.side_effect = results if results is not None else [(True, None)] * len(samples)
        loader.close.return_value = True
        # Every application boundary is fake: no database file is opened and no
        # SDK constructor, worker, audio engine or real sleep can run here.
        with (patch("main.TelemetryStorage"),
              patch("main.AsyncLapWriter", return_value=writer),
              patch("main.TelemetryReader", return_value=reader),
              patch("main.LapDetector", return_value=detector),
              patch("main.CoachEngine", return_value=coach),
              patch("main.BenchmarkLoader", return_value=loader),
              patch("main.ReviewWorker"),
              patch("main.time.monotonic", side_effect=clock),
              patch("main.time.sleep"),
              self.assertLogs("main", level="INFO") as logs):
            result = main.run_live(main.PROJECT_DIR / "work" / "unused_live_fake.db",
                                   hz=30, coach_hz=coach_hz, voice_enabled=False,
                                   brake_cues_enabled=brake_cues_enabled)
        self.assertEqual(result, 0)
        reader.shutdown.assert_called_once()
        loader.close.assert_called_once()
        writer.close.assert_called_once()
        coach.close.assert_called_once()
        return SimpleNamespace(coach=coach, loader=loader, logs=logs.output,
                               selected_at=selected_at, cues=cues)

    @staticmethod
    def no_reference_messages(logs):
        return [message for message in logs if "暂无相同赛道" in message]

    def test_nonrecording_suspends_and_recovery_respects_analysis_frequency(self):
        samples = [sample(lap_dist_pct=.2 + index * .01) for index in range(8)]
        result = self.run_fake_live(samples,
                                   states=[False, False, True, True, True, True, True, True],
                                   coach_hz=1)
        self.assertEqual(result.coach.suspend.call_count, 2)
        # Frames arrive every .2 s, but the 1 Hz coach runs only at t=1.0 after
        # recording resumes. Recovery does not trigger analysis on every frame.
        result.coach.analyze.assert_called_once_with(samples[5])

    def test_repeated_missing_reference_logs_once_but_keeps_requesting(self):
        samples = [sample() for _ in range(4)]
        result = self.run_fake_live(samples)
        self.assertEqual(len(self.no_reference_messages(result.logs)), 1)
        self.assertEqual(result.loader.request.call_count, 4)
        self.assertEqual(result.loader.poll.call_count, 4)
        # Initial context clears once; repeated empty results do not re-clear.
        result.coach.clear_benchmark.assert_called_once()
        result.coach.set_benchmark.assert_not_called()

    def test_context_change_allows_new_missing_reference_message(self):
        result = self.run_fake_live([
            sample(), sample(), sample(session_id="next-session"),
            sample(session_id="next-session"),
        ])
        self.assertEqual(len(self.no_reference_messages(result.logs)), 2)
        self.assertEqual(result.loader.request.call_count, 4)
        self.assertEqual(result.loader.invalidate.call_count, 2)
        self.assertEqual(result.coach.clear_benchmark.call_count, 2)

    def test_reference_loaded_midlap_waits_for_crossing_and_loss_waits_for_next_crossing(self):
        reference = benchmark()
        result = self.run_fake_live([sample() for _ in range(4)], tokens=[1, 1, 2, 3], results=[
            (True, None), (True, reference), (False, None), (True, None),
        ])
        self.assertEqual(len(self.no_reference_messages(result.logs)), 2)
        result.coach.set_benchmark.assert_called_once_with(reference["profile"], 4)
        self.assertEqual(result.coach.clear_benchmark.call_count, 2)
        self.assertEqual(result.loader.request.call_count, 4)

    def test_faster_reference_waits_for_next_crossing(self):
        old, new = benchmark(), benchmark(id=5, lap_time=45.0)
        result = self.run_fake_live([sample() for _ in range(4)], tokens=[1, 1, 1, 2], results=[
            (True, old), (True, new), (False, None), (False, None),
        ])
        self.assertEqual([call.args[1] for call in result.coach.set_benchmark.call_args_list], [4, 5])

    def test_first_reference_can_trigger_during_second_lap_only_in_beginner_mode(self):
        profile = pd.DataFrame({
            "distance_pct": [0, .49, .59, .65, .66, 1],
            "brake": [0, 0, .5, .5, 0, 0],
        })
        first, faster = benchmark(profile=profile), benchmark(id=5, profile=profile, lap_time=45.0)
        frames = [sample(lap_dist_pct=position) for position in (.01, .01, .29, .30, .6, .01)]
        results = [(True, None), (False, None), (True, first), (True, faster),
                   (False, None), (False, None)]
        for enabled, selections, cues in (
            (True, [(3, 4), (6, 5)], [(4, "前方准备刹车")]),
            (False, [(6, 5)], []),
        ):
            with self.subTest(brake_cues_enabled=enabled):
                result = self.run_fake_live(frames, tokens=[1, 2, 2, 2, 2, 3], results=results,
                                            brake_cues_enabled=enabled)
                self.assertEqual(result.selected_at, selections)
                self.assertEqual(result.cues, cues)

    def test_external_reference_rejected_if_current_surface_unknown(self):
        result = self.run_fake_live([sample(track_wetness=None)], results=[
            (True, benchmark(id="external:1", source_kind="external")),
        ])
        result.coach.set_benchmark.assert_not_called()
        self.assertEqual(len(self.no_reference_messages(result.logs)), 1)

    def test_surface_change_clears_dry_and_waits_for_crossing_before_wet(self):
        dry = benchmark()
        wet = benchmark(id="external:1", surface="wet", track_temp=None)
        result = self.run_fake_live(
            [sample(), sample(track_wetness=2), sample(track_wetness=2), sample(track_wetness=2)],
            tokens=[1, 1, 1, 2],
            results=[(True, dry), (True, wet), (False, None), (False, None)])
        self.assertEqual([call.args[1] for call in result.coach.set_benchmark.call_args_list], [4, "external:1"])
        calls = [call[0] for call in result.coach.method_calls]
        first, second = [index for index, method in enumerate(calls) if method == "set_benchmark"]
        self.assertIn("clear_benchmark", calls[first + 1:second])
        self.assertIn("begin_lap", calls[first + 1:second])

    def test_reference_log_identifies_source_lap_and_both_temperatures(self):
        result = self.run_fake_live([sample(track_temp_c=30.0)],
                                   results=[(True, benchmark(track_temp=28.3))])
        messages = [message for message in result.logs if "参考圈 4：" in message]
        self.assertEqual(len(messages), 1)
        self.assertIn("46.302 秒", messages[0])
        self.assertIn("历史 Lap 7", messages[0])
        self.assertIn("平均赛道温度 28.3°C", messages[0])
        self.assertIn("当前 30.0°C", messages[0])
        self.assertEqual(self.no_reference_messages(result.logs), [])


if __name__ == "__main__":
    unittest.main()
