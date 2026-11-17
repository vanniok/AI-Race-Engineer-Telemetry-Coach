# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
"""Only synthetic telemetry and fake application boundaries; no SDK or audio."""
from dataclasses import replace
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from pit_welcome import PitWelcomeObserver, welcome_message
from telemetry_reader import TelemetrySample


def sample(at: float, **changes) -> TelemetrySample:
    return replace(TelemetrySample(
        monotonic_time=at, session_id="epoch-one:10:20:0", track_name="Synthetic Track",
        car_model="Synthetic Car", speed_kmh=0, rpm=1000, throttle=0, brake=0,
        steering=0, gear=0, lap=3, lap_dist_pct=.2, track_temp_c=30, air_temp_c=24,
        on_pit_road=True, is_on_track=True, session_time=100 + at,
        current_lap_time=30 + at, frame_tick=round(at * 100)), **changes)


class PitWelcomeTests(unittest.TestCase):
    def observe(self, observer, at, *, enabled=True, name="小林", **changes):
        return observer.observe(sample(at, **changes), voice_enabled=enabled, customer_name=name)

    def enter(self, observer, start=0.0, **changes):
        values = [self.observe(observer, start + offset, **changes) for offset in (0, .25, .5)]
        return [value for value in values if value is not None]

    def leave(self, observer, start=.75):
        for index in range(9):
            self.assertIsNone(self.observe(observer, start + index * .25, on_pit_road=False))

    def test_exact_nickname_message_and_explicit_legacy_fallback(self):
        self.assertEqual(welcome_message(" 小林 "), "小林，欢迎使用赛车教练，祝您练习顺利。")
        self.assertEqual(welcome_message("原有用户"), "原有用户，欢迎使用赛车教练，祝您练习顺利。")
        self.assertEqual(welcome_message(""), "车手，欢迎使用赛车教练，祝您练习顺利。")

    def test_initial_pit_connection_waits_then_speaks_once_per_stay(self):
        observer = PitWelcomeObserver()
        self.assertEqual(self.enter(observer), [welcome_message("小林")])
        for index in range(3, 40):
            self.assertIsNone(self.observe(observer, index * .25))

    def test_both_games_accept_live_pit_and_ignore_lap_validity(self):
        for game in ("iracing", "ac"):
            with self.subTest(game=game):
                self.assertEqual(self.enter(PitWelcomeObserver(), game_id=game, lap_valid=False),
                                 [welcome_message("小林")])

    def test_stable_live_exit_rearms_following_entry(self):
        observer = PitWelcomeObserver()
        self.enter(observer)
        self.leave(observer)
        self.assertEqual(self.enter(observer, start=3.0), [welcome_message("小林")])

    def test_pit_flag_jitter_does_not_rearm(self):
        observer = PitWelcomeObserver()
        self.enter(observer)
        self.observe(observer, .75, on_pit_road=False)
        self.assertEqual(self.enter(observer, start=1.0), [])
        # A nearly two-second excursion is still one visit.
        for index in range(8):
            self.observe(observer, 1.75 + index * .25, on_pit_road=False)
        self.assertEqual(self.enter(observer, start=3.75), [])

    def test_muted_entry_is_consumed_and_never_backfilled(self):
        observer = PitWelcomeObserver()
        self.assertEqual(self.enter(observer, enabled=False), [])
        self.assertEqual(self.enter(observer, start=.75), [])
        self.leave(observer, start=1.5)
        self.assertEqual(self.enter(observer, start=3.75), [welcome_message("小林")])

    def test_fast_pitlane_waits_for_low_speed_and_discards_on_exit(self):
        observer = PitWelcomeObserver()
        self.assertEqual(self.enter(observer, speed_kmh=60), [])
        self.assertIsNone(self.observe(observer, .75, speed_kmh=20))
        self.assertEqual(self.observe(observer, 1, speed_kmh=19.9), welcome_message("小林"))
        observer = PitWelcomeObserver()
        self.enter(observer, speed_kmh=60)
        self.assertIsNone(self.observe(observer, .75, on_pit_road=False, speed_kmh=80))
        self.assertEqual(self.enter(observer, start=1), [])

    def test_muting_while_waiting_for_low_speed_consumes_event(self):
        observer = PitWelcomeObserver()
        self.enter(observer, speed_kmh=60)
        self.observe(observer, .75, speed_kmh=60, enabled=False)
        self.assertEqual(self.enter(observer, start=1), [])

    def test_non_live_states_neither_greet_nor_rearm(self):
        for changes, phase in (({"is_replay": True}, None), ({"is_on_track": False}, None),
                               ({}, "paused"), ({}, "replay"), ({}, "waiting_session")):
            with self.subTest(changes=changes, phase=phase):
                observer = PitWelcomeObserver()
                for index in range(12):
                    self.assertIsNone(observer.observe(sample(index * .25, **changes),
                                                       voice_enabled=True, phase=phase))
                self.assertEqual(self.enter(observer, start=3), [welcome_message("小林")])
                for index in range(12):
                    observer.observe(sample(3.75 + index * .25, on_pit_road=False, **changes),
                                     voice_enabled=True, phase=phase)
                self.assertEqual(self.enter(observer, start=7), [])
        for flag in ("is_ai_controlled", "is_paused"):
            observer = PitWelcomeObserver()
            for index in range(4):
                fields = {name: getattr(sample(index * .25), name)
                          for name in TelemetrySample.__dataclass_fields__}
                self.assertIsNone(observer.observe(SimpleNamespace(**fields, **{flag: True}), voice_enabled=True))

    def test_short_gaps_and_reconnect_epochs_keep_the_existing_visit(self):
        for game, old_id, new_id in (("iracing", "old:10:20:0", "new:10:20:0"),
                                      ("ac", "ac:old:0", "ac:new:0")):
            with self.subTest(game=game):
                observer = PitWelcomeObserver()
                self.enter(observer, game_id=game, session_id=old_id)
                observer.observe(None, voice_enabled=False)
                self.assertEqual(self.enter(observer, start=1.25, game_id=game, session_id=new_id), [])

    def test_gaps_interrupt_stability_and_cannot_prove_an_exit(self):
        observer = PitWelcomeObserver()
        self.observe(observer, 0)
        observer.observe(None, voice_enabled=False)
        self.assertIsNone(self.observe(observer, 1))
        self.assertIsNone(self.observe(observer, 1.25))
        self.assertEqual(self.observe(observer, 1.5), welcome_message("小林"))
        self.observe(observer, 1.75, on_pit_road=False)
        observer.observe(None, voice_enabled=False)
        self.observe(observer, 4, on_pit_road=False)
        self.assertEqual(self.enter(observer, start=4.25), [])

    def test_replay_epoch_changes_do_not_create_a_second_live_welcome(self):
        observer = PitWelcomeObserver()
        self.enter(observer, game_id="ac", session_id="ac:original:0", session_time=None)
        for index in range(30):
            self.assertIsNone(self.observe(observer, .75 + index * .25, game_id="ac",
                                           session_id="ac:replay-seek:0", is_replay=True,
                                           is_on_track=False, session_time=None, lap=1))
        self.assertEqual(self.enter(observer, start=8.5, game_id="ac",
                                    session_id="ac:resumed:0", session_time=None), [])

    def test_game_track_car_and_session_changes_reset_visit(self):
        for changes in ({"game_id": "ac"}, {"track_name": "Other Track"},
                        {"car_model": "Other Car"}, {"session_id": "epoch-one:10:21:0"},
                        {"session_id": "new-session"}, {"session_id": "new:10:20:0"}):
            with self.subTest(changes=changes):
                observer = PitWelcomeObserver()
                self.enter(observer)
                self.assertEqual(self.enter(observer, start=.75, **changes), [welcome_message("小林")])

    def test_explicit_session_or_lap_rollback_resets_even_after_short_gap(self):
        for changes in ({"lap": 1}, {"session_time": 10},
                        {"session_id": "new:10:20:0", "current_lap_time": 1}):
            observer = PitWelcomeObserver()
            self.enter(observer)
            observer.observe(None, voice_enabled=False)
            messages = []
            for index in range(3):
                fields = dict(changes)
                if "session_time" in fields:
                    fields["session_time"] += index * .25
                value = self.observe(observer, 1 + index * .25, **fields)
                if value:
                    messages.append(value)
            self.assertEqual(messages, [welcome_message("小林")])

    def test_frozen_frames_invalid_times_and_missing_metadata_do_not_confirm(self):
        for changes in ({"frame_tick": 1}, {"session_time": 100},
                        {"monotonic_time": float("nan")}, {"track_name": ""}, {"session_id": ""}):
            observer = PitWelcomeObserver()
            for index in range(8):
                self.assertIsNone(self.observe(observer, index * .25, **changes))


class PitWelcomeMainIntegrationTests(unittest.TestCase):
    def run_fake_live(self, *, legacy_coach=False, extra_frames=(), extra_phase=None):
        import main

        clock = [0.0]
        frames = iter([sample(index * .25) for index in range(4)] + list(extra_frames))
        voice = {"enabled": True, "style": "friendly", "customer_name": "旧昵称",
                 "address": "哥哥", "gain_db": 24, "surface_mode": "dry"}
        reader = Mock(is_connected=True, connection_details={"phase": "pit"})

        def read_sample():
            try:
                current = next(frames)
            except StopIteration:
                raise KeyboardInterrupt
            if current is None:
                clock[0] += .1
                return None
            clock[0] = current.monotonic_time
            if extra_phase is not None and current.monotonic_time >= 1:
                reader.connection_details = {"phase": extra_phase}
            if current.monotonic_time >= .5:
                voice["customer_name"] = "当前昵称"
            return current

        reader.read_sample.side_effect = read_sample
        coach = Mock()
        coach.close.return_value = True
        coach.announce_welcome.return_value = True
        if legacy_coach:
            del coach.announce_welcome
            del coach.set_voice_gain_db
            del coach.cancel_welcome
        writer = Mock(revision=0, saved_count=0, failed_count=0)
        writer.close.return_value = True
        loader = Mock()
        loader.best_for.return_value = None
        loader.close.return_value = True
        reference = {"id": "synthetic-reference", "track_name": "Synthetic Track",
                     "car_model": "Synthetic Car", "track_temp": 30,
                     "lap_time": 90, "profile": [], "source_name": "fake", "surface": "dry"}
        # The entry-confirming frame also changes the reference/voice queue.
        polls = iter([(False, None), (False, None), (True, reference)])
        loader.poll.side_effect = lambda: next(polls, (False, None))
        reviewer = Mock(completed_count=0, failed_count=0, dropped_count=0)
        reviewer.poll.return_value = None
        reviewer.close.return_value = True
        events = []
        with (patch("main.TelemetryStorage") as storage,
              patch("main.AsyncLapWriter", return_value=writer),
              patch("main.TelemetryReader", return_value=reader),
              patch("main.CoachEngine", return_value=coach),
              patch("main.BenchmarkLoader", return_value=loader),
              patch("main.ReviewWorker", return_value=reviewer),
              patch("garage61_catalog.read_iracing_content_ids", return_value={}),
              patch("main.time.monotonic", side_effect=lambda: clock[0]),
              patch("main.time.sleep"), self.assertLogs("main", level="INFO") as logs):
            result = main.run_live(main.PROJECT_DIR / "work" / "unused_welcome_fake.db",
                                   30, 5, True, event_sink=events.append,
                                   voice_settings=lambda: dict(voice))
        self.assertEqual(result, 0)
        storage.return_value.save_lap.assert_not_called()
        reader.shutdown.assert_called_once()
        return coach, events, logs.output

    def test_current_nickname_is_enqueued_after_reference_clear_and_emitted(self):
        coach, events, logs = self.run_fake_live()
        message = welcome_message("当前昵称")
        coach.announce_welcome.assert_called_once_with(message)
        methods = [call[0] for call in coach.method_calls]
        self.assertLess(methods.index("set_benchmark"), methods.index("announce_welcome"))
        coach.analyze.assert_not_called()
        coach.announce_feedback.assert_not_called()
        self.assertTrue(any(event.get("last_message") == message and event["kind"] == "welcome"
                            for event in events))
        self.assertTrue(any(message in entry for entry in logs))
        self.assertTrue(all(call.args == (24,) for call in coach.set_voice_gain_db.call_args_list))

    def test_legacy_coach_without_optional_methods_remains_compatible(self):
        _, events, _ = self.run_fake_live(legacy_coach=True)
        self.assertFalse(any(event["kind"] == "welcome" for event in events))

    def test_departure_non_live_state_and_context_change_cancel_queued_welcome(self):
        for changes, phase in (({"on_pit_road": False}, None), ({"is_replay": True}, None),
                               ({"is_on_track": False}, None), ({}, "paused"),
                               ({"session_id": "another-session"}, None)):
            with self.subTest(changes=changes, phase=phase):
                coach, _, _ = self.run_fake_live(extra_frames=[sample(1, **changes)], extra_phase=phase)
                coach.announce_welcome.assert_called_once()
                coach.cancel_welcome.assert_called_once_with()
                methods = [call[0] for call in coach.method_calls]
                self.assertLess(methods.index("announce_welcome"), methods.index("cancel_welcome"))

    def test_short_missing_frame_keeps_queued_welcome_and_legacy_departure_is_safe(self):
        coach, _, _ = self.run_fake_live(extra_frames=[None, sample(1)])
        coach.announce_welcome.assert_called_once()
        coach.cancel_welcome.assert_not_called()
        self.run_fake_live(legacy_coach=True, extra_frames=[sample(1, on_pit_road=False)])


if __name__ == "__main__":
    unittest.main()
