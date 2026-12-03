# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
"""Compare stage-one extraction with its saved source, using synthetic input only.

The before snapshot is read only. No games, audio, user databases, credentials,
network requests, or real customer records participate in these checks.
"""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import random
import sys
from types import SimpleNamespace
import unittest


PROJECT = Path(__file__).resolve().parents[1]


def _before_module(folder: Path, filename: str):
    path = (folder / filename).resolve()
    if not path.is_relative_to((PROJECT / "work").resolve()):
        raise AssertionError("Before source must remain inside project work.")
    name = "_stage1_before_" + path.stem
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module  # Dataclasses resolve annotations through this entry.
    spec.loader.exec_module(module)
    return module


def _reference(speed=150.0):
    return [{"distance_pct": distance, "speed": speed, "throttle": .8,
             "brake": .1, "steering": 0.0} for distance in (0, .5, 1)]


def _frame(**changes):
    values = {"lap_dist_pct": .25, "speed_kmh": 135., "throttle": .5,
              "brake": 0., "steering": 0., "on_pit_road": False,
              "is_on_track": True, "is_replay": False}
    values.update(changes)
    return SimpleNamespace(**values)


def _welcome_frame(at: float, **changes):
    values = {"monotonic_time": at, "session_id": "ac:connection:3",
              "track_name": "Synthetic Track / layout", "car_model": "Synthetic Car",
              "game_id": "ac", "speed_kmh": 0., "throttle": 0.,
              "brake": 0., "steering": 0., "lap": 1, "lap_dist_pct": .88,
              "on_pit_road": False, "is_on_track": True, "is_replay": False,
              "is_paused": False, "is_ai_controlled": False,
              "frame_tick": round(at * 100), "session_time": None,
              "current_lap_time": 30 + at}
    values.update(changes)
    return SimpleNamespace(**values)


class StageOneBehaviorEquivalenceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        pointer = PROJECT / "work/change_records/stage1-current.json"
        if not pointer.is_file():
            raise unittest.SkipTest("Stage-one before-source checkpoint is unavailable.")
        audit = Path(json.loads(pointer.read_text(encoding="utf-8"))["audit"]).resolve()
        if not audit.is_relative_to((PROJECT / "work").resolve()):
            raise AssertionError("Checkpoint must remain inside project work.")
        before = audit / "before"
        if not before.is_dir():
            raise unittest.SkipTest("Stage-one before-source directory is unavailable.")
        cls.old_coach = _before_module(before, "coach_engine.py")
        cls.old_lap = _before_module(before, "lap_feedback.py")
        cls.old_welcome = _before_module(before, "pit_welcome.py")
        import coach_engine
        import lap_feedback
        import pit_welcome
        cls.new_coach = coach_engine
        cls.new_lap = lap_feedback
        cls.new_welcome = pit_welcome

    def pair(self, **options):
        clock = [0.]
        before = self.old_coach.CoachEngine(voice_enabled=False, clock=lambda: clock[0], **options)
        after = self.new_coach.CoachEngine(voice_enabled=False, clock=lambda: clock[0], **options)
        self.addCleanup(before.close)
        self.addCleanup(after.close)
        for coach in (before, after):
            coach.set_benchmark(_reference(), 10)
        return before, after, clock

    def assert_coach_state_equal(self, before, after):
        for key in ("_announced_segments", "_announced_focus", "_last_advice_at",
                    "_advice_suspended", "_straight_since", "_focus_laps_remaining",
                    "benchmark_id", "_focus_targets", "_focus_reference"):
            self.assertEqual(getattr(before, key), getattr(after, key), key)

    def test_default_parameters_and_explicit_overrides_match_before(self):
        for options in ({}, {"speed_loss_threshold_kmh": 7., "brake_delta_threshold": .2,
                             "throttle_delta_threshold": .3, "cooldown_s": 3.,
                             "spatial_points": 250, "speech_max_age_s": 2.,
                             "min_coaching_speed_kmh": 12., "max_speed_deficit_kmh": 60.}):
            with self.subTest(options=options):
                before, after, _ = self.pair(**options)
                for key in ("speed_loss_threshold_kmh", "brake_delta_threshold",
                            "throttle_delta_threshold", "cooldown_s", "spatial_points",
                            "min_coaching_speed_kmh", "max_speed_deficit_kmh",
                            "_speech_max_age_s"):
                    self.assertEqual(getattr(before, key), getattr(after, key), key)

    def test_driving_threshold_boundaries_preserve_messages_and_silence(self):
        values = [
            {"speed_kmh": speed} for speed in (0, 19.999, 20, 20.001, 69.999, 70,
                                               70.001, 144.999, 145, 145.001, 160)
        ]
        values.extend({"brake": brake} for brake in (.219999, .22, .220001, .3))
        values.extend({"brake": brake, "throttle": throttle}
                      for brake in (.049999, .05, .050001)
                      for throttle in (.599999, .6, .600001, .8))
        values.extend(({"on_pit_road": True}, {"is_on_track": False}, {"is_replay": True},
                       {"speed_kmh": float("nan")}, {"lap_dist_pct": -.01},
                       {"throttle": float("inf")}, {"brake": 1.01}))
        for changes in values:
            with self.subTest(changes=changes):
                before, after, _ = self.pair()
                frame = _frame(**changes)
                self.assertEqual(before.analyze(frame), after.analyze(frame))
                self.assert_coach_state_equal(before, after)

    def test_cooldown_and_segments_survive_lap_and_reference_changes(self):
        before, after, clock = self.pair()
        actions = [(0., "lap", 1), (0., "frame", .25), (1., "frame", .35),
                   (7.999, "frame", .35), (8., "frame", .35), (9., "frame", .28),
                   (9., "lap", 2), (9., "frame", .25), (16., "frame", .25),
                   (17., "reference", 11), (17., "frame", .45), (24., "frame", .45),
                   (25., "clear", None), (25., "frame", .6),
                   (26., "reference", 12), (32., "frame", .6)]
        for at, action, value in actions:
            clock[0] = at
            if action == "frame":
                frame = _frame(lap_dist_pct=value)
                self.assertEqual(before.analyze(frame), after.analyze(frame), (at, action))
            else:
                for coach in (before, after):
                    if action == "lap":
                        coach.begin_lap(value)
                    elif action == "clear":
                        coach.clear_benchmark()
                    else:
                        coach.set_benchmark(_reference(), value)
            self.assert_coach_state_equal(before, after)

    def test_seeded_driving_stream_keeps_event_times_and_text(self):
        randomizer = random.Random(20261030)
        before, after, clock = self.pair()
        events_before, events_after = [], []
        for index in range(600):
            clock[0] += randomizer.choice((.1, .25, 1., 4., 8.))
            if index % 80 == 0:
                before.begin_lap(index // 80)
                after.begin_lap(index // 80)
            if index % 150 == 0:
                identifier = 10 + index // 150
                before.set_benchmark(_reference(), identifier)
                after.set_benchmark(_reference(), identifier)
            if index % 120 == 0:
                style = "friendly" if index % 240 == 0 else "engineer"
                before.set_voice_style(style)
                after.set_voice_style(style)
                before.set_voice_address("测试车手" if index % 240 == 0 else "")
                after.set_voice_address("测试车手" if index % 240 == 0 else "")
            frame = _frame(lap_dist_pct=randomizer.randrange(1001) / 1000,
                           speed_kmh=randomizer.choice((0, 19.9, 20, 69.9, 70, 120, 144.9, 145, 160)),
                           brake=randomizer.choice((0, .049, .05, .22, .221, .5)),
                           throttle=randomizer.choice((0, .35, .599, .6, .8, 1.)),
                           on_pit_road=index % 71 == 0, is_replay=index % 97 == 0)
            old_result, new_result = before.analyze(frame), after.analyze(frame)
            if old_result is not None:
                events_before.append((index, clock[0], old_result))
            if new_result is not None:
                events_after.append((index, clock[0], new_result))
            self.assert_coach_state_equal(before, after)
        self.assertGreater(len(events_before), 10)
        self.assertEqual(events_before, events_after)

    def test_focus_reminders_keep_straight_window_shortening_and_lap_expiry(self):
        before, after, clock = self.pair()
        targets = [
            {"end_pct": .25, "corner_name": "测试弯", "metric": "brake_release", "message": "留意刹车释放。"},
            {"end_pct": .99, "corner_name": "过长的弯道名称" * 4,
             "metric": "throttle_recovery", "message": "一段超过长度限制的训练目标文字。" * 6},
            {"end_pct": .5, "message": "第三个目标不应加入。"},
        ]
        for coach in (before, after):
            coach.begin_lap(1)
            coach.set_focus_targets(targets, 10)
        self.assert_coach_state_equal(before, after)
        for at, changes in ((0, {"lap_dist_pct": .27}),
                            (.499, {"lap_dist_pct": .27}),
                            (.5, {"lap_dist_pct": .27}),
                            (8.5, {"lap_dist_pct": .02}),
                            (9, {"lap_dist_pct": .02, "steering": .12}),
                            (9.5, {"lap_dist_pct": .02}),
                            (10., {"lap_dist_pct": .02})):
            clock[0] = at
            frame = _frame(speed_kmh=150., throttle=1., brake=0., **changes)
            self.assertEqual(before.analyze(frame), after.analyze(frame), at)
            self.assert_coach_state_equal(before, after)
        for number in (2, 2, 3, 4):
            before.begin_lap(number)
            after.begin_lap(number)
            self.assert_coach_state_equal(before, after)
        self.assertEqual(after._focus_targets, [])

    def test_lap_feedback_boundary_priority_rotation_and_context_match(self):
        before, after = self.old_lap.LapFeedback(), self.new_lap.LapFeedback()
        changes = [{"lap_time": value} for value in
                   (100., 99.95, 99.9499, 100., 100.05, 100.0501, 99., 98., 97., 96., 89.99)]
        changes.extend(({"lap_time": 110., "session_id": "next"},
                        {"lap_time": 100., "game_id": "ac"},
                        {"lap_time": 99., "track_name": "Other / short"},
                        {"lap_time": 98., "car_model": "Other Car"}))
        for index, change in enumerate(changes):
            lap = {"track_name": "Synthetic / GP", "car_model": "Synthetic Car",
                   "game_id": "iracing", "session_id": "session", **change}
            options = {"personal_best": 90., "address": "测试车手" if index % 2 else "",
                       "style": "friendly" if index % 3 else "engineer"}
            self.assertEqual(before.completed(lap, **options), after.completed(lap, **options), index)
        before.reset()
        after.reset()
        lap = {"lap_time": 120., "track_name": "Synthetic / GP", "car_model": "Synthetic Car",
               "game_id": "iracing", "session_id": "session"}
        self.assertEqual(before.completed(lap), after.completed(lap))

    def welcome_trace(self, module, steps):
        observer = module.PitWelcomeObserver()
        outputs = []
        for at, changes in steps:
            data = dict(changes)
            enabled = data.pop("enabled", True)
            phase = data.pop("phase", "live")
            missing = data.pop("missing", False)
            result = observer.observe(None if missing else _welcome_frame(at, **data),
                                      voice_enabled=enabled, customer_name="测试车手", phase=phase)
            outputs.append((at, result, observer.last_trigger, observer._armed,
                            observer._pending, observer._entry_since, observer._exit_since,
                            observer._session_welcomed, observer._fallback_await_departure))
        return outputs

    def test_welcome_missing_duplicate_frozen_and_long_gap_traces_match(self):
        traces = [
            [(0, {"on_pit_road": True}), (.1, {"missing": True}),
             (.25, {"on_pit_road": True}), (.3, {"missing": True}), (.5, {"on_pit_road": True})],
            [(0, {"on_pit_road": True, "frame_tick": 1}),
             (.125, {"on_pit_road": True, "frame_tick": 1}),
             (.25, {"on_pit_road": True, "frame_tick": 2}),
             (.375, {"on_pit_road": True, "frame_tick": 2}),
             (.5, {"on_pit_road": True, "frame_tick": 3})],
            [(index * .25, {"on_pit_road": True, "frame_tick": 1}) for index in range(17)]
            + [(4.25, {"on_pit_road": True}), (4.5, {"on_pit_road": True}),
               (4.75, {"on_pit_road": True})],
            [(0, {}), (.25, {}), (.5, {}), (1, {"missing": True})]
            + [(10 + index * .25, {}) for index in range(9)],
        ]
        for index, steps in enumerate(traces):
            with self.subTest(trace=index):
                self.assertEqual(self.welcome_trace(self.old_welcome, steps),
                                 self.welcome_trace(self.new_welcome, steps))

    def test_welcome_stationary_fallback_mute_and_reentry_match(self):
        for mute in (False, True):
            steps = [(index * .25, {"enabled": not mute}) for index in range(9)]
            steps += [(2.25 + index * .25, {"on_pit_road": True}) for index in range(7)]
            steps += [(4 + index * .25, {"speed_kmh": 10., "throttle": .4}) for index in range(9)]
            steps += [(6.25 + index * .25, {"on_pit_road": True}) for index in range(5)]
            old = self.welcome_trace(self.old_welcome, steps)
            new = self.welcome_trace(self.new_welcome, steps)
            self.assertEqual(old, new)
            self.assertEqual(sum(item[1] is not None for item in old), 1 if mute else 2)

    def test_seeded_welcome_stream_keeps_events_times_and_state(self):
        randomizer = random.Random(610302)
        at = 0.
        steps = []
        for index in range(500):
            at += randomizer.choice((.125, .25, .5, .75, 1.))
            changes = {"on_pit_road": randomizer.random() < .65,
                       "speed_kmh": randomizer.choice((0., .5, 1., 1.01, 5., 19.9, 20., 50.)),
                       "throttle": randomizer.choice((0., .05, .0501, .4)),
                       "enabled": randomizer.random() >= .1,
                       "phase": "paused" if index % 67 == 0 else "live",
                       "is_ai_controlled": index % 73 == 0,
                       "is_replay": index % 89 == 0,
                       "missing": index % 11 == 0,
                       "session_id": "ac:connection:" + str(3 + index // 120)}
            if index % 17 == 0:
                changes["frame_tick"] = round((at - .25) * 100)
            steps.append((at, changes))
        old = self.welcome_trace(self.old_welcome, steps)
        new = self.welcome_trace(self.new_welcome, steps)
        self.assertGreater(sum(item[1] is not None for item in old), 0)
        self.assertEqual(old, new)

    def test_welcome_literal_nickname_and_empty_name_match_before(self):
        for name in ("测试车手", "  测试车手  ", "", None, "{customer_name}{address}", "客户甲"):
            with self.subTest(name=name):
                self.assertEqual(self.old_welcome.welcome_message(name),
                                 self.new_welcome.welcome_message(name))


if __name__ == "__main__":
    unittest.main()
