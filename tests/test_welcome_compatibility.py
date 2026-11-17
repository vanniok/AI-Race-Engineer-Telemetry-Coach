# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
"""Synthetic AC welcome compatibility checks; no game, files, reference or audio."""
from dataclasses import asdict, replace
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from pit_welcome import PitWelcomeObserver, welcome_message
from telemetry_reader import TelemetrySample


def sample(at, **changes):
    current = TelemetrySample(
        monotonic_time=at, session_id="ac:connection:3", track_name="Generic Layout / [base]",
        car_model="Generic Car", speed_kmh=0, rpm=900, throttle=0, brake=0,
        steering=0, gear=0, lap=1, lap_dist_pct=.888, track_temp_c=None,
        air_temp_c=None, game_id="ac", on_pit_road=False, is_on_track=True,
        frame_tick=round(at * 100), session_time=None, current_lap_time=30 + at,
        lap_valid=False)
    extra = {key: value for key, value in changes.items() if key not in current.__dataclass_fields__}
    current = replace(current, **{key: value for key, value in changes.items() if key not in extra})
    return SimpleNamespace(**asdict(current), **extra) if extra else current


class WelcomeCompatibilityTests(unittest.TestCase):
    def observe(self, observer, at, *, enabled=True, phase="live", **changes):
        return observer.observe(sample(at, **changes), voice_enabled=enabled,
                                customer_name="测试车手", phase=phase)


    def period(self, observer, start, end, *, step=.25, **changes):
        outputs = []
        for index in range(round((end - start) / step) + 1):
            result = self.observe(observer, start + index * step, **changes)
            if result is not None:
                outputs.append(result)
        return outputs

    def test_short_missing_polls_preserve_half_second_pit_confirmation(self):
        for game in ("ac", "iracing"):
            with self.subTest(game=game):
                observer = PitWelcomeObserver()
                for at in (0, .25):
                    self.assertIsNone(self.observe(observer, at, game_id=game, on_pit_road=True, phase="pit"))
                    self.assertIsNone(observer.observe(None, voice_enabled=True))
                self.assertEqual(self.observe(observer, .5, game_id=game, on_pit_road=True, phase="pit"),
                                 welcome_message("测试车手"))
                self.assertEqual(observer.last_trigger, "pit")

    def test_short_duplicate_frames_preserve_confirmation_without_providing_evidence(self):
        observer = PitWelcomeObserver()
        self.assertIsNone(self.observe(observer, 0, on_pit_road=True, frame_tick=1))
        self.assertIsNone(self.observe(observer, .125, on_pit_road=True, frame_tick=1))
        self.assertIsNone(self.observe(observer, .25, on_pit_road=True, frame_tick=2))
        self.assertIsNone(self.observe(observer, .375, on_pit_road=True, frame_tick=2))
        self.assertEqual(self.observe(observer, .5, on_pit_road=True, frame_tick=3), welcome_message("测试车手"))

    def test_long_frozen_stream_never_greets_and_fresh_pit_needs_confirmation_again(self):
        for frozen in ({"frame_tick": 1}, {"session_time": 100}):
            with self.subTest(frozen=frozen):
                observer = PitWelcomeObserver()
                self.assertEqual(self.period(observer, 0, 4, on_pit_road=True, **frozen), [])
                self.assertIsNone(self.observe(observer, 4.25, on_pit_road=True))
                self.assertIsNone(self.observe(observer, 4.5, on_pit_road=True))
                self.assertEqual(self.observe(observer, 4.75, on_pit_road=True), welcome_message("测试车手"))

    def test_long_missing_stream_never_counts_as_stationary_confirmation(self):
        observer = PitWelcomeObserver()
        self.assertEqual(self.period(observer, 0, .5), [])
        for _ in range(30):
            self.assertIsNone(observer.observe(None, voice_enabled=True))
        self.assertEqual(self.period(observer, 10, 11.75), [])
        self.assertEqual(self.observe(observer, 12), welcome_message("测试车手"))

    def test_long_frozen_fallback_stream_requires_two_seconds_of_fresh_evidence(self):
        observer = PitWelcomeObserver()
        self.assertEqual(self.period(observer, 0, 4, frame_tick=1), [])
        self.assertEqual(self.period(observer, 4.25, 6), [])
        self.assertEqual(self.observe(observer, 6.25), welcome_message("测试车手"))

    def test_short_missing_polls_do_not_starve_the_ac_stationary_fallback(self):
        observer = PitWelcomeObserver()
        outputs = []
        for index in range(13):
            result = self.observe(observer, index * .25)
            if result:
                outputs.append(result)
            observer.observe(None, voice_enabled=True)
        self.assertEqual(outputs, [welcome_message("测试车手")])
        self.assertEqual(observer.last_trigger, "session_stop")

    def test_generic_ac_cars_and_tracks_work_once_without_pit_flags_or_valid_lap(self):
        for track, car in (("st_stctk / [base]", "ks_ferrari_296_gt3"),
                           ("Another Mod Track / layout b", "Unlisted Mod Car"),
                           ("中文赛道 / 自定义布局", "中文车型")):
            with self.subTest(track=track, car=car):
                observer = PitWelcomeObserver()
                self.assertEqual(self.period(observer, 0, 6, track_name=track, car_model=car),
                                 [welcome_message("测试车手")])
                self.assertEqual(observer.last_trigger, "session_stop")

    def test_stationary_fallback_is_not_enabled_for_iracing(self):
        self.assertEqual(self.period(PitWelcomeObserver(), 0, 5, game_id="iracing"), [])

    def test_stationary_speed_and_throttle_thresholds_are_conservative(self):
        for changes in ({"speed_kmh": 1.01}, {"throttle": .05001},
                        {"speed_kmh": -1}, {"throttle": -.01},
                        {"speed_kmh": float("nan")}, {"throttle": float("nan")}):
            with self.subTest(changes=changes):
                self.assertEqual(self.period(PitWelcomeObserver(), 0, 4, **changes), [])
        self.assertEqual(self.period(PitWelcomeObserver(), 0, 2, speed_kmh=1, throttle=.05),
                         [welcome_message("测试车手")])

    def test_replay_pause_ai_and_non_live_states_cannot_fallback(self):
        states = (({"is_replay": True}, "replay"), ({"is_on_track": False}, "live"),
                  ({"is_paused": True}, "live"), ({"is_ai_controlled": True}, "live"),
                  ({}, "paused"), ({}, "waiting_game"), ({}, "waiting_session"), ({}, "unsupported"))
        for changes, phase in states:
            with self.subTest(changes=changes, phase=phase):
                self.assertEqual(self.period(PitWelcomeObserver(), 0, 4, phase=phase, **changes), [])

    def test_motion_throttle_and_pause_restart_stationary_confirmation(self):
        for changes, phase in (({"speed_kmh": 2}, "live"), ({"throttle": .1}, "live"),
                               ({}, "paused")):
            with self.subTest(changes=changes, phase=phase):
                observer = PitWelcomeObserver()
                self.assertEqual(self.period(observer, 0, 1.75), [])
                self.assertIsNone(self.observe(observer, 2, phase=phase, **changes))
                self.assertEqual(self.period(observer, 2.25, 4), [])
                self.assertEqual(self.observe(observer, 4.25), welcome_message("测试车手"))

    def test_muted_fallback_is_consumed_and_enabling_does_not_backfill(self):
        observer = PitWelcomeObserver()
        self.assertEqual(self.period(observer, 0, 2, enabled=False), [])
        self.assertEqual(observer.last_trigger, "session_stop")
        self.assertEqual(self.period(observer, 2.25, 7), [])

    def test_real_session_car_or_track_change_allows_one_new_session_welcome(self):
        for changes in ({"session_id": "ac:connection:4"}, {"car_model": "Other Car"},
                        {"track_name": "Other Track / layout"}):
            with self.subTest(changes=changes):
                observer = PitWelcomeObserver()
                self.assertEqual(self.period(observer, 0, 2), [welcome_message("测试车手")])
                self.assertEqual(self.period(observer, 2.25, 6, **changes), [welcome_message("测试车手")])

    def test_fallback_then_immediate_real_pit_does_not_repeat(self):
        observer = PitWelcomeObserver()
        self.assertEqual(self.period(observer, 0, 2), [welcome_message("测试车手")])
        self.assertEqual(self.period(observer, 2.25, 6, on_pit_road=True), [])

    def test_fallback_then_delayed_pit_flag_at_same_stationary_stop_does_not_repeat(self):
        observer = PitWelcomeObserver()
        self.assertEqual(self.period(observer, 0, 5), [welcome_message("测试车手")])
        self.assertEqual(self.period(observer, 5.25, 6, on_pit_road=True), [])

    def test_fallback_then_real_departure_and_pit_reentry_can_welcome(self):
        observer = PitWelcomeObserver()
        self.assertEqual(self.period(observer, 0, 2), [welcome_message("测试车手")])
        self.assertEqual(self.period(observer, 2.25, 4.25, speed_kmh=40, throttle=.4), [])
        self.assertEqual(self.period(observer, 4.5, 5, on_pit_road=True), [welcome_message("测试车手")])
        self.assertEqual(observer.last_trigger, "pit")

    def test_fallback_departure_requires_sustained_five_kmh_motion(self):
        observer = PitWelcomeObserver()
        self.period(observer, 0, 2)
        self.assertEqual(self.period(observer, 2.25, 5, speed_kmh=4.9), [])
        self.assertEqual(self.period(observer, 5.25, 6, on_pit_road=True), [])
        self.assertEqual(self.period(observer, 6.25, 8.25, speed_kmh=5), [])
        self.assertEqual(self.period(observer, 8.5, 9, on_pit_road=True), [welcome_message("测试车手")])

    def test_a_long_gap_cannot_complete_fallback_departure_confirmation(self):
        observer = PitWelcomeObserver()
        self.period(observer, 0, 2)
        self.assertEqual(self.period(observer, 2.25, 3.75, speed_kmh=10), [])
        observer.observe(None, voice_enabled=True)
        self.assertIsNone(self.observe(observer, 5.25, speed_kmh=10))
        self.assertEqual(self.period(observer, 5.5, 6, on_pit_road=True), [])

    def test_muted_fallback_cannot_be_backfilled_by_a_delayed_pit_flag(self):
        observer = PitWelcomeObserver()
        self.assertEqual(self.period(observer, 0, 2, enabled=False), [])
        self.assertEqual(self.period(observer, 2.25, 5), [])
        self.assertEqual(self.period(observer, 5.25, 6, on_pit_road=True), [])
        self.assertEqual(self.period(observer, 6.25, 8.25, speed_kmh=10), [])
        self.assertEqual(self.period(observer, 8.5, 9, on_pit_road=True), [welcome_message("测试车手")])

    def test_normal_pit_greeting_prevents_additional_session_fallback(self):
        observer = PitWelcomeObserver()
        self.assertEqual(self.period(observer, 0, .5, on_pit_road=True), [welcome_message("测试车手")])
        self.assertEqual(self.period(observer, .75, 5), [])
        self.assertEqual(observer.last_trigger, "pit")


class WelcomeRuntimeCompatibilityTests(unittest.TestCase):
    def run_stationary_session(self, departure=False):
        import main
        clock = [0.0]
        frames = [sample(index * .25) for index in range(10)]
        if departure:
            frames.append(sample(2.5, speed_kmh=10, throttle=.4))
        frames = iter(frames)
        reader = Mock(is_connected=True, connection_details={"phase": "live"})
        def read():
            try:
                value = next(frames)
            except StopIteration:
                raise KeyboardInterrupt
            clock[0] = value.monotonic_time
            return value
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
        with (patch("main.TelemetryStorage"), patch("main.AsyncLapWriter", return_value=writer),
              patch("main.CoachEngine", return_value=coach), patch("main.BenchmarkLoader", return_value=loader),
              patch("main.ReviewWorker", return_value=review),
              patch("main.time.monotonic", side_effect=lambda: clock[0]), patch("main.time.sleep")):
            code = main.run_live(main.PROJECT_DIR / "work/fake-welcome-runtime.db", 30, 5, True,
                                 game_id="ac", reader_factory=lambda: reader, event_sink=events.append,
                                 voice_settings=lambda: {"enabled": True, "customer_name": "当前昵称"})
        self.assertEqual(code, 0)
        return coach, events

    def test_fallback_enters_real_coach_queue_without_lap_or_reference(self):
        coach, events = self.run_stationary_session()
        coach.announce_welcome.assert_called_once_with(welcome_message("当前昵称"))
        coach.cancel_welcome.assert_not_called()
        welcome = [value for value in events if value["kind"] == "welcome"]
        self.assertEqual(welcome[0]["welcome_trigger"], "session_stop")
        coach.analyze.assert_not_called()

    def test_accelerating_cancels_queued_fallback_without_changing_coach(self):
        coach, _ = self.run_stationary_session(departure=True)
        coach.announce_welcome.assert_called_once()
        coach.cancel_welcome.assert_called_once_with()

if __name__ == "__main__":
    unittest.main()
