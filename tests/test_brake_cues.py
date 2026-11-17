# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
from dataclasses import replace
from pathlib import Path
import tempfile
from threading import Event
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import numpy as np
import pandas as pd

from app_controller import SessionController
from brake_cues import BrakeCueTracker, _BrakeCue, _fixed_trigger_positions, _load_rules, reference_brake_points
from coach_engine import _SpeechWorker
from customer_profiles import CustomerProfileStore
from game_profiles import PROJECT_DIR
from main import demo_samples, run_live
from storage import TelemetryStorage


BRAKE_CUE_MESSAGE = "前方刹车点94米"
PREPARE_MESSAGE = "前方准备刹车"


def profile():
    return pd.DataFrame({
        "distance_pct": [0, .49, .50, .55, .56, .65, .651, .652, 1],
        "brake": [0, 0, .5, .5, 0, 0, .2, 0, 0],
    })


def reference_at(*zones):
    """One kilometre lap with measured braking onsets, troughs and exits in metres."""
    metres = np.arange(2001) / 2
    brake = np.zeros_like(metres)
    speed = np.full_like(metres, 130)
    steering = np.zeros_like(metres)
    for pulses, trough in zones:
        onset = pulses[0]
        for point in pulses:
            brake[(metres >= point) & (metres <= point + 12)] = .05
        if len(pulses) == 1:
            region = (metres >= onset) & (metres <= trough + 14)
            brake[region] = np.interp(metres[region], [onset, trough - 6, trough + 14], [.6, .6, 0])
        turning = (metres >= onset) & (metres < trough + 30)
        steering[turning] = .10
        slowing = (metres >= onset) & (metres <= trough + 20)
        speed[slowing] = np.interp(metres[slowing], (onset, trough, trough + 20), (130, 70, 130))
    return pd.DataFrame({"distance_pct": metres / 1000, "brake": brake, "speed": speed,
                         "steering": steering, "throttle": .5})


class BrakeCueTests(unittest.TestCase):
    def setUp(self):
        self.profile = profile()
        self.target, = reference_brake_points(self.profile, 1000)
        self.tracker = BrakeCueTracker()
        self.tracker.set_reference(self.profile)
        self.announce = Mock(return_value=True)

    def drive(self, remaining, *, lap=1, brake=0, length=1000, speed=200):
        sample = SimpleNamespace(lap_dist_pct=(self.target - remaining / 1000) % 1,
                                 brake=brake, track_length_m=length, speed_kmh=speed)
        self.tracker.observe(sample, lap, self.announce)

    def test_uses_brake_rising_edge_and_ignores_brief_tap(self):
        self.assertAlmostEqual(self.target, .491)

    def test_crossed_window_is_seen_at_any_speed_once_per_lap(self):
        self.drive(209, speed=10)
        self.drive(194, speed=10)
        self.drive(192, speed=10)
        self.announce.assert_called_once()
        self.drive(10)
        self.tracker.suspend()
        self.drive(205, lap=2, speed=300)
        self.assertEqual(self.announce.call_count, 2)

    def test_busy_retries_before_latest_and_stops_after_latest(self):
        self.announce.return_value = False
        self.drive(200)
        self.drive(193)
        self.assertEqual(self.announce.call_count, 2)
        self.drive(120)
        self.assertEqual(self.announce.call_count, 3)
        self.announce.return_value = True
        self.drive(119)
        self.assertEqual(self.announce.call_count, 3)

    def test_missing_length_and_suspension_do_not_emit(self):
        self.drive(209, length=None)
        self.drive(200, length=None)
        self.announce.assert_not_called()
        self.tracker.suspend()
        self.drive(209, lap=2)
        self.tracker.suspend()
        self.drive(194, lap=2)
        self.announce.assert_not_called()

    def test_cue_valid_until_target_or_reference_change_even_when_braking(self):
        self.drive(200)
        current = self.announce.call_args.args[1]
        self.assertTrue(current())
        self.drive(199, brake=.2)
        self.assertTrue(current())
        self.drive(0)
        self.assertFalse(current())
        self.tracker.set_reference(profile())
        self.assertFalse(current())

    def test_three_fixed_trigger_positions_follow_new_reference(self):
        previous = ()
        for points, measured, expected in (
            ((.400, .600, .800), (94, 76, 104), (94, 76, 104)),
            ((.403, .605, .810), (72, 75, 90), (91, 71, 94)),
            ((.397, .600, .790), (73, 70, 90), (97, 76, 114)),
        ):
            cues = _fixed_trigger_positions(tuple(zip(points, measured)), previous, 1000, _load_rules())
            self.assertEqual(len(cues), 3)
            for cue, trigger, distance in zip(cues, (.2, .4, .6), expected):
                self.assertAlmostEqual(cue.trigger, trigger)
                spoken = round(200 + cue.initial_measured_m - cue.metres_to_target)
                self.assertEqual(spoken, distance)
            previous = cues

    def test_input_landmarks_form_three_separate_brake_groups(self):
        from brake_cues import _reference_groups
        curve = reference_at(((400,), 493.5), ((600,), 675.5), ((800,), 903.5))
        groups = _reference_groups(curve, 1000, _load_rules())
        self.assertEqual(len(groups), 3)
        for (onset, measured), expected_onset, expected_distance in zip(groups, (.4,.6,.8), (94,76,104)):
            self.assertAlmostEqual(onset, expected_onset, delta=.001)
            self.assertAlmostEqual(measured, expected_distance, delta=1)

    def test_three_brakes_in_one_group_give_one_cue_and_next_group_can_speak(self):
        curve = reference_at(((350, 405, 470), 510), ((660,), 730))
        self.tracker.set_reference(curve)
        for position in (.12, .15, .205, .27, .46, .51):
            sample = SimpleNamespace(lap_dist_pct=position, brake=0, track_length_m=1000)
            self.tracker.observe(sample, 1, self.announce)
        self.assertEqual([call.args[0] for call in self.announce.call_args_list],
                         [PREPARE_MESSAGE, "前方刹车点70米"])

    def test_trigger_before_finish_is_repeated_on_later_laps(self):
        curve = pd.DataFrame({"distance_pct": [0, .09, .10, .16, .17, 1.0],
                              "brake": [0, 0, .5, .5, 0, 0]})
        self.tracker.set_reference(curve)
        for lap in range(1, 6):
            for position in (.001, .10, .30, .60, .88, .891, .999):
                sample = SimpleNamespace(lap_dist_pct=position, brake=0, track_length_m=1000)
                self.tracker.observe(sample, lap, self.announce)
        self.assertEqual([call.args[0] for call in self.announce.call_args_list], [PREPARE_MESSAGE] * 5)

    def test_reference_refresh_does_not_repeat_trigger_whose_window_straddles_finish(self):
        curve = pd.DataFrame({"distance_pct": [0, .197, .207, .24, .25, 1],
                              "brake": [0, 0, .5, .5, 0, 0]})
        self.tracker.set_reference(curve)
        before_line = SimpleNamespace(lap_dist_pct=.998, brake=0, track_length_m=1000)
        self.tracker.observe(before_line, 1, self.announce)
        self.tracker.set_reference(curve.copy())
        after_line = SimpleNamespace(lap_dist_pct=.001, brake=0, track_length_m=1000)
        self.tracker.observe(after_line, 2, self.announce)
        self.announce.assert_called_once()

    def test_reference_matching_wraps_and_restarts_ambiguous_or_distant_points(self):
        rules = _load_rules()
        matched = _fixed_trigger_positions(((.005, 78),), (_BrakeCue(.995, .795, 200, 94),), 1000, rules)
        self.assertAlmostEqual(matched[0].trigger, .795)
        self.assertAlmostEqual(matched[0].metres_to_target, 210)
        self.assertEqual(matched[0].initial_measured_m, 94)
        distant = _fixed_trigger_positions(((.50, 78),), (_BrakeCue(.20, 0, 200, 94),), 1000, rules)
        self.assertAlmostEqual(distant[0].trigger, .30)
        self.assertEqual(distant[0].initial_measured_m, 78)
        ambiguous = _fixed_trigger_positions(((.45, None), (.55, 60)), (_BrakeCue(.50, .30, 200, 94),), 1000, rules)
        self.assertAlmostEqual(ambiguous[0].trigger, .25)
        self.assertAlmostEqual(ambiguous[1].trigger, .35)
        self.assertIsNone(ambiguous[0].initial_measured_m)

    def test_reference_change_does_not_carry_anchors_into_another_context(self):
        self.tracker.set_reference(self.profile, ("track", "car", "dry"))
        self.drive(200)
        self.assertEqual(self.announce.call_args.args[0], PREPARE_MESSAGE)
        shifted = self.profile.copy()
        shifted["distance_pct"] = shifted["distance_pct"].where(
            shifted["distance_pct"].isin((0, 1)), shifted["distance_pct"] + .01
        )
        self.tracker.set_reference(shifted, ("other track", "car", "dry"))
        self.announce.reset_mock()
        self.drive(190, lap=2)
        self.assertEqual(self.announce.call_args.args[0], PREPARE_MESSAGE)

    def test_reference_braking_zone_spanning_finish_has_one_onset(self):
        curve = pd.DataFrame({"distance_pct": [0, .03, .04, .97, .98, 1],
                              "brake": [.5, .5, 0, 0, .5, .5]})
        point, = reference_brake_points(curve, 1000)
        self.assertAlmostEqual(point, .971)

    def test_release_at_finish_does_not_inflate_braking_distance(self):
        curve = pd.DataFrame({"distance_pct": [0, .99, .999, 1],
                              "brake": [0, 0, 1, 1]})
        self.assertEqual(reference_brake_points(curve, 1000), ())


class BrakeCueSpeechTests(unittest.TestCase):
    def test_cue_does_not_interrupt_or_queue_behind_feedback(self):
        entering, release = Event(), Event()
        engine = Mock(spec=["say", "speak_prepared", "close", "stop"])

        def play(current):
            entering.set()
            release.wait(2)
            return current()

        engine.speak_prepared.side_effect = play
        worker = _SpeechWorker(lambda: engine, lambda: 0, 4)
        try:
            feedback = worker.submit("刷新个人最佳。")
            self.assertTrue(entering.wait(2))
            self.assertIsNone(worker.submit(BRAKE_CUE_MESSAGE, still_current=lambda: True))
            release.set()
            self.assertTrue(feedback.done.wait(2))
            worker._queue.join()
            cue = worker.submit(BRAKE_CUE_MESSAGE, still_current=lambda: True)
            self.assertTrue(cue.done.wait(2))
            self.assertEqual(cue.status, "completed")
        finally:
            release.set()
            worker.close(3)

    def test_expiry_during_synthesis_prevents_playback_and_subtitle_events(self):
        rendering, release = Event(), Event()
        active = Event()
        active.set()
        events = []
        engine = Mock(spec=["say", "speak_prepared", "close", "stop"])

        def play(current):
            rendering.set()
            release.wait(2)
            if not current():
                return False
            events.extend(["start", "end"])
            return True

        engine.speak_prepared.side_effect = play
        worker = _SpeechWorker(lambda: engine, lambda: 0, 4)
        try:
            cue = worker.submit(BRAKE_CUE_MESSAGE, still_current=active.is_set)
            self.assertTrue(rendering.wait(2))
            active.clear()
            release.set()
            self.assertTrue(cue.done.wait(2))
            self.assertEqual(cue.status, "dropped")
            self.assertEqual(events, [])
        finally:
            release.set()
            worker.close(3)


class BrakeCueSessionTests(unittest.TestCase):
    def test_both_games_have_live_cues_and_keep_complete_laps(self):
        root = PROJECT_DIR / "work"
        root.mkdir(exist_ok=True)
        for game in ("ac", "iracing"):
            with self.subTest(game=game), tempfile.TemporaryDirectory(dir=root) as folder:
                db = Path(folder) / "laps.db"
                store = TelemetryStorage(db, game_id=game)
                store.save_lap(session_id="reference", track_name="DEMO Circuit", car_model="DEMO Car",
                               lap_number=1, lap_time=92, track_temp=30, air_temp=24,
                               track_wetness=1, game_id=game,
                               points=[{"distance_pct": i / 1000, "elapsed_time": i * .092, "speed": 120,
                                        "brake": .6 if 500 <= i < 600 else 0,
                                        "throttle": .5, "steering": 0} for i in range(1001)])
                samples = iter(replace(sample, game_id=game, track_length_m=3000, brake=0)
                               for sample in demo_samples(laps=2, points_per_lap=400))
                clock = [1000.0]

                def read():
                    try:
                        sample = next(samples)
                    except StopIteration:
                        raise KeyboardInterrupt
                    clock[0] = sample.monotonic_time
                    return sample

                reader = Mock(is_connected=True, read_sample=read)
                coach = Mock()
                coach.announce_brake_cue.side_effect = lambda _, current: current()
                coach.announce_feedback.return_value = True
                coach.close.return_value = True
                from time import monotonic, sleep
                real_start = monotonic()
                simulated_time = SimpleNamespace(monotonic=lambda: clock[0] + monotonic() - real_start,
                                                 sleep=lambda _: None)
                def yield_to_loader(event):
                    events.append(event)
                    if event["kind"] == "telemetry":
                        sleep(.006)
                events = []
                with patch("main.time", simulated_time), patch("main.CoachEngine", return_value=coach):
                    rc = run_live(db, 30, 5, False, game_id=game, reader_factory=lambda: reader,
                                  event_sink=yield_to_loader, brake_cues_enabled=True, manual_surface_only=True,
                                  voice_settings=lambda: {"enabled": False, "surface_mode": "dry"})
                self.assertEqual(rc, 0)
                advice = [event["last_message"] for event in events if event["kind"] == "advice"]
                self.assertTrue(advice)
                for message in advice:
                    self.assertRegex(message, r"^前方(?:刹车点\d+米|准备刹车)$")
                self.assertEqual(len(store.list_laps()), 3)
                self.assertTrue(any(event.get("feedback_event") == "best" for event in events))
                references = [call.args[1] for call in coach.set_benchmark.call_args_list]
                self.assertGreaterEqual(len(references), 2)
                self.assertEqual(references[0], 1)
                self.assertNotEqual(references[-1], 1)
                coach.announce_feedback.assert_called()
                coach.analyze.assert_not_called()

    def test_controller_freezes_mode_for_the_running_session(self):
        root = PROJECT_DIR / "work"
        root.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=root) as folder:
            scratch = Path(folder)
            entered = Event()
            options = {}

            def runner(*args, **kwargs):
                options.update(kwargs)
                entered.set()
                kwargs["stop_event"].wait(2)
                return 0

            controller = SessionController(customer_store=CustomerProfileStore(scratch / "profiles.json"),
                                           database_factory=lambda game: scratch / (game + ".db"),
                                           runner=runner, process_probe=lambda _: False)
            try:
                self.assertFalse(controller.snapshot()["brake_cues_enabled"])
                controller.set_brake_cues_enabled(True)
                controller.start()
                self.assertTrue(entered.wait(2))
                self.assertTrue(options["brake_cues_enabled"])
                with self.assertRaisesRegex(ValueError, "停止"):
                    controller.set_brake_cues_enabled(False)
            finally:
                controller.close()
                controller.close_subtitles()
