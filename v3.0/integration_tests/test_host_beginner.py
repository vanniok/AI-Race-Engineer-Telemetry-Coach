"""Regression checks for the host seam of the accepted beginner rules."""
from dataclasses import replace
import os
from pathlib import Path
import time
import wave
from tempfile import TemporaryDirectory
from threading import Event as StopSignal
import unittest
from unittest.mock import Mock, patch

from ac_reader import ACGraphics, ACPhysics, ACStatic, ACTelemetryReader, AC_LIVE, TelemetrySample
from beginner_integration import BeginnerSession
from beginner_playback import BeginnerPlayback
from beginner_phrases import load_phrases, save_phrases
from main import run_live
from single_coach import Context, Event, Frame, SingleCoach
from single_coach.voice_lines import DEFAULT_PHRASES
from speech_gain import WindowsGainSpeech

ROOT = Path(__file__).resolve().parents[1]
VOICE = {"enabled": True, "style": "friendly", "voice_id": None, "gain_db": 21}


def sample(t, **changes):
    base = TelemetrySample(t, "practice", "Brands Hatch / Indy", "ks_mazda_mx5_cup",
                           0, 950, 0, 1, 0, 0, 1, 0, None, None,
                           on_pit_road=True, frame_tick=int(t * 1000), track_length_m=1900,
                           tyres_out=0, auto_shifter=False, max_rpm=8000)
    return replace(base, **changes)


class FakePlayback:
    def __init__(self, observer):
        self.observer = observer
        self.submissions = []
        self.busy = False
        self.pending = None

    def submit(self, event, text, generation, voice):
        self.pending = (event, text)
        self.busy = True
        self.submissions.append((event, text, voice))

    def update(self, now, coach):
        result = self.pending
        self.pending = None
        self.busy = False
        return result

    def cancel(self):
        self.pending = None
        self.busy = False

    close = cancel


class ImmediateThread:
    def __init__(self, *, target, **kwargs):
        self.target = target

    def start(self):
        self.target()


class BeginnerIntegrationTests(unittest.TestCase):
    def session(self, phrases=None):
        self.output = FakePlayback(None)
        return BeginnerSession("customer", playback_factory=lambda _: self.output,
                               find_cars=lambda: Path("cars"), count_gears=lambda *_: 6,
                               phrases=DEFAULT_PHRASES if phrases is None else phrases)

    def test_collision_phrases_follow_reverse_and_return_without_duplicate_out_callouts(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "beginner_voice_lines.json"
            save_phrases({"collision_first": "别急，我们先停稳。", "collision_forward": "旧版回场指引。"}, path)
            session = self.session(load_phrases(path))
            elapsed = 1.0

            def drive(seconds, *, speed, gear, tyres, collision):
                nonlocal elapsed
                for _ in range(round(seconds * 30)):
                    elapsed += 1 / 30
                    frame = sample(elapsed, on_pit_road=False, speed_kmh=speed, gear=gear,
                                   brake=0, tyres_out=tyres, collision_sequence=collision)
                    session.update(elapsed, frame, "dry", None, VOICE)

            drive(.4, speed=20, gear=1, tyres=0, collision=0)
            drive(.4, speed=0, gear=1, tyres=4, collision=1)
            drive(.2, speed=0, gear=-1, tyres=4, collision=1)
            drive(.3, speed=4, gear=-1, tyres=4, collision=1)
            drive(.3, speed=0, gear=-1, tyres=1, collision=1)
            drive(1.4, speed=15, gear=1, tyres=0, collision=1)
            calls = self.output.submissions
            self.assertEqual([event.window for event, _, _ in calls if event.rule == "初10撞车"],
                             ["collision_notice", "collision_reverse"])
            self.assertEqual(next(text for event, text, _ in calls if event.window == "collision_notice"),
                             "别急，我们先停稳。 " + DEFAULT_PHRASES["collision_shift"])
            self.assertNotIn("初7", [event.rule for event, _, _ in calls])
            self.assertEqual(session.coach.beginner.completed_recoveries, 1)

    def test_second_confirmed_wall_reassures_again_and_reads_actual_gear(self):
        session = self.session()
        elapsed = 1.0

        def drive(frames, speed, collision, *, gear=1, paused=False, in_pit=False, brake=0):
            nonlocal elapsed
            for _ in range(frames):
                elapsed += 1 / 30
                frame = sample(elapsed, on_pit_road=in_pit, speed_kmh=speed, gear=gear, brake=brake,
                               collision_sequence=collision, is_on_track=not paused)
                session.update(elapsed, frame, "dry", None, VOICE)

        drive(10, 20, 17)
        drive(25, 0, 18, gear=0)
        drive(3, 20, 18, gear=-1)
        drive(25, 0, 19, gear=-1)
        drive(45, 15, 19)
        drive(4, 0, 23, paused=True)
        drive(3, 0, 24, in_pit=True)
        drive(8, 35, 24)
        drive(1, 2, 24, brake=1)
        drive(9, 2, None, brake=1)
        self.assertEqual([text for event, text, _ in self.output.submissions if event.window == "collision_notice"],
                         [DEFAULT_PHRASES["collision_first"] + " " + DEFAULT_PHRASES["collision_shift_any"],
                          DEFAULT_PHRASES["collision_repeat"]])
        self.assertEqual([text for event, text, _ in self.output.submissions if event.window == "collision_reverse"],
                         [DEFAULT_PHRASES["collision_reverse"]] * 2)

    def test_contact_requires_eight_kmh_drop_within_point_three_seconds(self):
        session = self.session()
        for t, speed, collision in ((1.0, 40, 0), (1.1, 33, 1), (1.2, 32.1, 1),
                                    (1.41, 31, 1)):
            session.update(t, sample(t, on_pit_road=False, speed_kmh=speed, gear=1, brake=0,
                                     collision_sequence=collision), "dry", None, VOICE)
        self.assertEqual(session.coach.beginner.collisions.count, 0)
        for t, speed, collision in ((2.0, 40, 1), (2.1, 33, 2), (2.2, 32, 2)):
            session.update(t, sample(t, on_pit_road=False, speed_kmh=speed, gear=1, brake=0,
                                     collision_sequence=collision), "dry", None, VOICE)
        self.assertEqual(session.coach.beginner.collisions.count, 1)

    def test_collision_diagnostics_follow_contact_decision_playback_and_shutdown(self):
        sound = Mock(SND_FILENAME=1, SND_ASYNC=2, SND_NODEFAULT=4)
        session = BeginnerSession(
            "customer", playback_factory=lambda _: BeginnerPlayback(render=lambda *_: 3, sound=sound),
            find_cars=lambda: None, phrases=DEFAULT_PHRASES)
        self.addCleanup(session.close)

        def drive(t, speed, sequence):
            session.update(t, sample(t, on_pit_road=False, speed_kmh=speed, gear=1, brake=0,
                                     tyres_out=4, lap_dist_pct=.559, collision_sequence=sequence),
                           "dry", None, VOICE)

        with patch("beginner_playback.Thread", ImmediateThread), self.assertLogs(
                "single_coach.beginner_collisions", level="INFO") as audit:
            for frame in ((1.0, 40, None), (1.05, 40, 0), (1.1, 33, 1), (1.2, 32.1, 1),
                          (1.42, 30, 1), (1.7, 40, 1), (1.95, 40, 1), (2.0, 0, 2),
                          (2.25, 0, 2), (2.28, 0, 2), (2.55, 20, 2), (2.7, 20, 2),
                          (2.85, 4, 3)):
                drive(*frame)
            session.close()

        lines = [record.getMessage() for record in audit.records]
        self.assertTrue(any("计数不可读" in line for line in lines))
        contacts = [line for line in lines if "收到 CSP 接触" in line]
        self.assertEqual(len(contacts), 3)
        self.assertTrue(all("赛道进度 55.9%" in line for line in contacts))
        rejected, played, waiting = [line.split("]", 1)[0] for line in contacts]
        self.assertTrue(any(line.startswith(rejected) and "未确认" in line and "7.9 km/h" in line
                            for line in lines))
        played_lines = [line for line in lines if line.startswith(played)]
        for stage in ("判定确认", "等待停稳", "已排队", "已提交语音合成", "已开播", "中断"):
            self.assertTrue(any(stage in line for line in played_lines), stage)
        self.assertTrue(any(line.startswith(waiting) and "结束且未开播：关闭初级教练" in line
                            for line in lines))
        sound.PlaySound.assert_called_with(None, 0)

    def test_in_bounds_wall_impact_waits_through_deceleration_until_stopped(self):
        session = self.session()

        def drive(t, speed, sequence, gear=1):
            session.update(t, sample(t, on_pit_road=False, speed_kmh=speed, gear=gear, brake=0,
                                     tyres_out=0, lap_dist_pct=.49, collision_sequence=sequence),
                           "dry", None, VOICE)

        for frame in ((1.0, 63, 22), (1.1, 61, 23), (1.2, 46, 23), (1.45, 20, 24),
                      (1.7, 17, 24), (1.95, 13, 24), (2.2, 9, 24), (2.45, 6, 25)):
            drive(*frame)
        self.assertTrue(session.coach.beginner.collisions.active)
        self.assertFalse(any(event.collision_id for event, _, _ in self.output.submissions))
        for frame in ((2.7, 0, 25), (2.95, 0, 25), (3.0, 0, 25), (3.1, 0, 25, -1)):
            drive(*frame)
        windows = [event.window for event, _, _ in self.output.submissions if event.collision_id]
        self.assertEqual(windows, ["collision_notice", "collision_reverse"])

    def test_custom_beginner_phrases_take_effect_and_keep_format_fields(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "beginner_voice_lines.json"
            save_phrases({"welcome": "欢迎开始练习。"}, path)
            with self.assertRaisesRegex(ValueError, "花括号"):
                save_phrases({"first_lap_finish": "很好，完成了。"}, path)
            session = self.session(load_phrases(path))
            for i in range(25):
                t = 1 + i / 30
                session.update(t, sample(t), "unknown", None, VOICE)
            self.assertEqual(self.output.submissions[0][1], "欢迎开始练习。")
            save_phrases({}, path)
            self.assertEqual(load_phrases(path)["welcome"], "欢迎来到模拟器。")

    def test_host_fields_enable_audi_upshift_while_turning(self):
        session = self.session()
        for tick in range(58):
            t = 1 + tick / 30
            frame = sample(t, car_model="ks_audi_tt_cup", on_pit_road=tick < 53,
                           gear=1, rpm=7910 if tick >= 40 else 6000, throttle=1, brake=0,
                           steering=.35, speed_kmh=45, lap_dist_pct=.4 + tick * .0002)
            session.update(t, frame, "unknown", None, VOICE)
        played = [(event, voice) for event, _, voice in self.output.submissions if event.rule == "初3升挡"]
        self.assertEqual(len(played), 1)
        self.assertEqual(played[0][1], VOICE)
        self.assertEqual(session.coach.last.max_gear, 6)

    def test_turning_does_not_reset_a_valid_downshift(self):
        session = self.session()
        for i, (speed, rpm, steering) in enumerate(((90, 4800, 0), (87, 4380, .17),
                                                    (83, 3700, .47), (79, 3500, .47))):
            t = 1 + i / 30
            frame = sample(t, car_model="ks_audi_tt_cup", on_pit_road=False,
                           gear=3, speed_kmh=speed, rpm=rpm, brake=.7, steering=steering)
            session.update(t, frame, "unknown", None, VOICE)
        downshifts = [event for event, _, _ in self.output.submissions if event.window == "downshift"]
        self.assertEqual(len(downshifts), 1)
        self.assertEqual(downshifts[0].created, 1 + 2 / 30)
        self.assertTrue(session.coach.is_playable(downshifts[0]))

    def test_turning_downshift_keeps_other_safety_conditions(self):
        for changes in ({"speed_kmh": 86}, {"rpm": 3900}, {"auto_shifter": True},
                        {"tyres_out": 1}, {"on_pit_road": True}, {"speed_kmh": 19}):
            with self.subTest(changes=changes):
                session = self.session()
                start = sample(1, gear=3, speed_kmh=90, rpm=4800, brake=.7,
                               steering=.3, on_pit_road=False)
                end = sample(1.1, **({"gear": 3, "speed_kmh": 80, "rpm": 3700, "brake": .7,
                                     "steering": .3, "on_pit_road": False} | changes))
                session.update(1, start, "unknown", None, VOICE)
                session.update(1.1, end, "unknown", None, VOICE)
                self.assertFalse(any(event.window == "downshift" for event, _, _ in self.output.submissions))

    def test_ac_reader_forwards_beginner_fields_from_original_pages(self):
        physics, graphics, static = ACPhysics(), ACGraphics(), ACStatic()
        physics.numberOfTyresOut = 4
        physics.autoShifterOn = 1
        graphics.status = AC_LIVE
        static.maxRpm = 7200
        for field, value in ((static.smVersion, "1.7"), (static.acVersion, "1.16.4"),
                             (static.carModel, "car"), (static.track, "track")):
            field[:len(value)] = list(map(ord, value))
        pages = {"acpmf_physics": physics, "acpmf_graphics": graphics, "acpmf_static": static}
        reader = ACTelemetryReader(lambda name, _: Mock(read=lambda: bytes(pages[name])))
        self.addCleanup(reader.shutdown)
        value = reader.read_sample()
        self.assertEqual((value.tyres_out, value.auto_shifter, value.max_rpm), (4, True, 7200))
        self.assertFalse(value.lap_valid)

    def test_host_passes_four_wheels_out_and_clears_on_replay(self):
        session = self.session()
        for tick in range(15):
            t = 1 + tick / 30
            frame = sample(t, gear=2, speed_kmh=30, on_pit_road=False,
                           tyres_out=4, lap_valid=False, lap_dist_pct=.4 + tick * .0001)
            session.update(t, frame, "unknown", None, VOICE)
        self.assertTrue(any(event.rule == "初7" for event, _, _ in self.output.submissions))
        session.update(2, sample(2, is_replay=True, is_on_track=False), "unknown", None, VOICE)
        self.assertTrue(session.coach.suspended)

    def test_reference_uses_host_points_and_rejects_unknown_surface(self):
        session = self.session()
        points = [{"distance_pct": i / 100, "elapsed_time": i / 3, "speed": 90,
                   "throttle": .5, "brake": 0, "steering": 0} for i in range(101)]
        benchmark = {"id": 12, "track_length_m": 1900, "review_points": [points[0], *points]}
        session.update(1, sample(1), "dry", benchmark, VOICE)
        self.assertEqual(session.coach.reference.version, "12")
        self.assertEqual(len(session.coach.reference.points), 101)
        session.update(1.1, sample(1.1), "unknown", benchmark, VOICE)
        self.assertIsNone(session.coach.reference)

    def test_beginner_brake_preview_uses_saved_lap_and_skips_existing_braking(self):
        points = []
        for i in range(301):
            distance = i / 300
            speed = 110 - max(0, min(.12, distance - .36)) * 350
            points.append({"distance_pct": distance, "elapsed_time": i / 10, "speed": speed,
                           "throttle": .6 if distance >= .52 else 0,
                           "brake": .3 if .38 <= distance < .47 else 0, "steering": .03})
        benchmark = {"id": 12, "track_length_m": 1000, "review_points": points}
        for actively_braking in (False, True):
            with self.subTest(actively_braking=actively_braking):
                session = self.session()
                for i in range(60):
                    t = 1 + i / 10
                    position = .13 + i / 300
                    frame = sample(t, on_pit_road=False, speed_kmh=100, gear=3, track_length_m=1000,
                                   lap_dist_pct=position, brake=.3 if actively_braking and position < .25 else 0)
                    session.update(t, frame, "dry", benchmark, VOICE)
                count = sum(event.rule == "初6" for event, _, _ in self.output.submissions)
                self.assertEqual(count, 0 if actively_braking else 1)

    def test_delayed_official_lap_message_is_spoken_once(self):
        session = self.session()
        lap_positions = [i / 360 for i in range(360)]
        timeline = [.999, *lap_positions, *lap_positions, *lap_positions[:22]]
        for index, pos in enumerate(timeline):
            t = 1 + index / 30
            lap_number = 2 + (index - 1) // 360
            frame = sample(t, on_pit_road=False, speed_kmh=115, gear=3, brake=0, throttle=.55,
                           lap=lap_number, lap_completed=lap_number - 1, lap_dist_pct=pos)
            official = {362: (2, "这一圈用时十二秒。"), 722: (3, "成绩已更新。")}.get(index)
            session.update(t, frame, "dry", None, VOICE, official)
        starts = [text for event, text, _ in self.output.submissions if event.rule == "初8"]
        self.assertEqual(len(starts), 2)
        self.assertIn("计时圈开始了", starts[0])
        self.assertNotIn("很好", starts[0])
        self.assertIn("很好，第一圈完成了", starts[1])
        self.assertIn("这一圈用时十二秒。", starts[1])
        finishes = [text for event, text, _ in self.output.submissions if event.rule == "初9"]
        self.assertEqual(len(finishes), 1)
        self.assertIn("成绩已更新。", finishes[0])

    def test_first_line_reminder_can_play_after_shift_during_turn_in(self):
        session = self.session()
        elapsed = 1.0

        def drive(progress, *, gear=4, steering=0):
            nonlocal elapsed
            session.update(elapsed, sample(elapsed, on_pit_road=False, lap_dist_pct=progress,
                                           speed_kmh=140, gear=gear, steering=steering, brake=.1,
                                           collision_sequence=0), "unknown", None, VOICE)
            elapsed += .1

        drive(.998)
        with patch.object(self.output, "update", return_value=None):
            self.output.busy = True  # Another prompt has already begun playing.
            drive(0)
            for index in range(1, 12):
                drive(index / 500, steering=.2)
        self.assertFalse(any(event.rule == "初8" for event, _, _ in self.output.submissions))
        self.output.busy = False
        drive(.024, gear=0, steering=.2)
        self.assertFalse(any(event.rule == "初8" for event, _, _ in self.output.submissions))
        drive(.026, steering=.2)
        drive(.028, steering=.2)
        reminders = [text for event, text, _ in self.output.submissions if event.rule == "初8"]
        self.assertEqual(reminders, [DEFAULT_PHRASES["timed_lap_start"]])

    def test_run_live_uses_only_beginner_rule_source(self):
        stop = StopSignal()
        now = time.monotonic()
        frames = iter(sample(now + tick / 30) for tick in range(44))
        reader = Mock(is_connected=True, connection_details={"phase": "pit"})

        def read():
            try:
                return next(frames)
            except StopIteration:
                stop.set()
                return None

        reader.read_sample.side_effect = read
        events = []
        with TemporaryDirectory(dir=ROOT / "integration_tests") as folder, \
                patch("beginner_integration.load_phrases", return_value=DEFAULT_PHRASES), \
                patch("brake_cues.BrakeCueTracker") as legacy_brake, \
                patch("main.CoachEngine.announce_welcome") as legacy_welcome, \
                patch("main.CoachEngine.announce_feedback") as legacy_feedback:
            result = run_live(Path(folder) / "run.db", 1000, 5, True, game_id="ac",
                              reader_factory=lambda: reader, stop_event=stop,
                              event_sink=events.append, voice_settings=lambda: VOICE,
                              brake_cues_enabled=True, beginner_brake_cues=True,
                              beginner_playback_factory=FakePlayback)
        self.assertEqual(result, 0)
        legacy_brake.assert_not_called()
        legacy_welcome.assert_not_called()
        legacy_feedback.assert_not_called()
        welcomes = [event["last_message"] for event in events if event["kind"] == "welcome"]
        self.assertEqual(welcomes, ["欢迎来到模拟器。"])
        self.assertTrue(any("开始按钮" in event.get("last_message", "") for event in events))


class BeginnerPlaybackTests(unittest.TestCase):
    def setUp(self):
        self.sound = Mock(SND_FILENAME=1, SND_ASYNC=2, SND_NODEFAULT=4)
        self.subtitle = Mock()
        self.renderer = Mock(return_value=5)
        self.player = BeginnerPlayback(self.subtitle, render=self.renderer, sound=self.sound)
        self.addCleanup(self.player.close)
        thread = patch("beginner_playback.Thread", ImmediateThread)
        thread.start()
        self.addCleanup(thread.stop)
        self.coach = SingleCoach()
        self.context = Context("customer", "session", "car", "track", "beginner")
        self.frame = Frame(1, 1, 0, 0, 0, 1, 0, 0, 0, 1900, in_pit=True)
        self.coach.observe(self.frame, self.context)
        self.coach.beginner.awaiting_start = Mock(return_value=True)

    def test_dragging_window_preserves_playback_and_takeover_stops_prompt(self):
        item = Event("初0", "点击开始", 0, 1, 8, 80, "pit_start")
        self.player.submit(item, item.message, self.coach.generation, VOICE)
        self.assertEqual(self.player.update(1, self.coach)[0], item)
        self.subtitle.assert_called_with("start", item.message, keep_menu_clear=True, diagnostic_rule="初0")
        self.coach.expire(2)
        self.player.update(2, self.coach)
        self.assertEqual(self.sound.PlaySound.call_count, 1)
        self.coach.observe(replace(self.frame, time=2.3, tick=2, speed=10, gear=1), self.context)
        self.player.update(2.3, self.coach)
        self.sound.PlaySound.assert_called_with(None, 0)
        self.subtitle.assert_called_with("end", item.message)

    def test_pit_welcome_marks_subtitle_for_diagnostics(self):
        item = Event("欢迎", "欢迎来到模拟器。", 0, 1, 5, 90, "pit_welcome")
        self.player.submit(item, item.message, self.coach.generation, VOICE)
        self.assertEqual(self.player.update(1, self.coach)[0], item)
        self.subtitle.assert_called_once_with("start", item.message, keep_menu_clear=True, diagnostic_rule="欢迎")

    def test_collision_waits_until_an_already_playing_shift_finishes(self):
        self.coach.reset()
        before = replace(self.frame, in_pit=False, speed=65, gear=2, tyres_out=0, collision_sequence=0)
        self.coach.observe(before, self.context)
        item = Event("初3升挡", "升一挡。", 0, 1, 8, 70, "upshift")
        with patch.object(self.coach, "is_playable", return_value=True):
            self.player.submit(item, item.message, self.coach.generation, VOICE)
            self.assertEqual(self.player.update(1, self.coach), (item, item.message))
        for tick in range(2, 51):
            now = 1 + tick / 10
            after = replace(before, time=now, tick=tick, speed=0, tyres_out=4, collision_sequence=1)
            self.coach.observe(after, self.context)
            self.player.update(now, self.coach)
            if now < 6:
                self.assertEqual(self.sound.PlaySound.call_count, 1)
        self.sound.PlaySound.assert_called_with(None, 0)
        self.assertEqual(self.coach.pop_ready(6).window, "collision_notice")

    def test_collision_phrases_finish_and_check_reverse_again_before_next_start(self):
        self.coach.reset()
        frame = replace(self.frame, in_pit=False, speed=20, brake=0, gear=1, tyres_out=4, collision_sequence=0)

        def observe(t, **changes):
            nonlocal frame
            frame = replace(frame, time=t, tick=frame.tick + 1, **changes)
            self.coach.observe(frame, self.context)
            return self.player.update(t, self.coach)

        observe(1)
        observe(1.1, speed=0, collision_sequence=1)
        observe(1.35)
        notice = self.coach.pop_ready(1.35)
        self.assertIn("拨两下", notice.message)
        self.player.submit(notice, notice.message, self.coach.generation, VOICE)
        self.coach.beginner.collisions.started(self.player.update(1.35, self.coach)[0])

        observe(1.5, gear=-1)
        self.assertEqual(self.sound.PlaySound.call_count, 1)
        observe(1.7, gear=0)
        for tick in range(20, 63, 3):
            observe(tick / 10)
        observe(6.36)
        self.sound.PlaySound.assert_called_with(None, 0)
        self.assertIsNone(self.coach.pop_ready(6.36))

        observe(6.5, gear=-1)
        reverse = self.coach.pop_ready(6.5)
        self.assertEqual(reverse.window, "collision_reverse")
        self.player.submit(reverse, reverse.message, self.coach.generation, VOICE)
        self.coach.beginner.collisions.started(self.player.update(6.5, self.coach)[0])
        for t, gear, tyres, speed in ((6.7, -1, 4, 2), (6.9, -1, 0, 2),
                                     (7.2, 1, 0, 15), (7.5, 1, 0, 15),
                                     (7.8, 1, 0, 15), (8.1, 1, 0, 15), (8.4, 1, 0, 15)):
            observe(t, gear=gear, tyres_out=tyres, speed=speed)
        self.assertFalse(self.coach.beginner.collisions.active)
        self.assertTrue(self.player.busy)
        self.assertEqual(self.sound.PlaySound.call_count, 3)
        for tick in range(87, 114, 3):
            observe(tick / 10)
        observe(11.5)
        self.assertFalse(self.player.busy)
        self.sound.PlaySound.assert_called_with(None, 0)

    def test_collision_notice_can_stop_when_game_pauses(self):
        self.coach.reset()
        frame = replace(self.frame, in_pit=False, speed=20, gear=1, tyres_out=0, collision_sequence=0)
        self.coach.observe(frame, self.context)
        for t, tick in ((1.1, 2), (1.35, 3)):
            self.coach.observe(replace(frame, time=t, tick=tick, speed=0, collision_sequence=1), self.context)
        notice = self.coach.pop_ready(1.35)
        self.player.submit(notice, notice.message, self.coach.generation, VOICE)
        self.assertIsNotNone(self.player.update(1.35, self.coach))
        frame = replace(frame, time=1.5, tick=4, driving=False)
        self.coach.observe(frame, self.context)
        self.player.update(1.5, self.coach)
        self.sound.PlaySound.assert_called_with(None, 0)

    def test_second_impact_waits_for_the_already_playing_collision_notice(self):
        self.coach.reset()
        frame = replace(self.frame, in_pit=False, speed=20, gear=1, tyres_out=4, collision_sequence=0)
        self.coach.observe(frame, self.context)
        for t, tick in ((1.1, 2), (1.35, 3)):
            frame = replace(frame, time=t, tick=tick, speed=0, collision_sequence=1)
            self.coach.observe(frame, self.context)
        notice = self.coach.pop_ready(1.35)
        self.player.submit(notice, notice.message, self.coach.generation, VOICE)
        self.coach.beginner.collisions.started(self.player.update(1.35, self.coach)[0])
        changes = [(1.6, 1), (1.9, 1), (2.05, 2)]
        changes.extend((tick / 10, 2) for tick in range(22, 65))
        for t, collision in changes:
            frame = replace(frame, time=t, tick=frame.tick + 1, speed=20 if t == 1.9 else 0, collision_sequence=collision)
            self.coach.observe(frame, self.context)
            self.player.update(t, self.coach)
            if t < 6.35:
                self.assertEqual(self.sound.PlaySound.call_count, 1)
        self.sound.PlaySound.assert_called_with(None, 0)
        self.assertTrue(self.coach.pop_ready(6.4).message.startswith(DEFAULT_PHRASES["collision_repeat"]))

    def test_started_shift_uses_playback_gear_and_expired_new_speech_is_dropped(self):
        self.coach.reset()
        self.coach.observe(replace(self.frame, gear=1), self.context)
        self.coach.is_playable = Mock(side_effect=lambda event, playback_gear=None:
                                     self.coach.last.time == 1 or playback_gear == 1)
        event = Event("初3降挡", "降一挡", 0, 1, 4, 70, "downshift")
        self.player.submit(event, event.message, self.coach.generation, VOICE)
        self.assertIsNotNone(self.player.update(1, self.coach))
        self.subtitle.assert_called_once_with("start", event.message)
        self.coach.observe(replace(self.frame, time=1.1, tick=2, gear=1), self.context)
        self.player.update(1.1, self.coach)
        self.assertEqual(self.sound.PlaySound.call_count, 1)
        self.player.cancel()
        self.player.submit(event, event.message, self.coach.generation, VOICE)
        self.assertIsNone(self.player.update(5, self.coach))
        self.assertEqual(self.sound.PlaySound.call_count, 2)

    def test_host_renderer_can_reuse_clip_path_with_gain(self):
        def render(path):
            with wave.open(str(path), "wb") as clip:
                clip.setparams((1, 2, 22050, 0, "NONE", "not compressed"))
                clip.writeframes(b"\x01\x00" * 2205)

        engine = Mock(_gain_db=21, _render_to_file=render)
        with TemporaryDirectory() as directory:
            path = Path(directory) / "clip.wav"
            for text in ("请点击开始。", "请轻踩一下刹车。"):
                self.assertAlmostEqual(WindowsGainSpeech.render_wav(engine, text, path), .1)
            self.assertFalse(path.with_name("source.wav").exists())

    def test_prepared_downshift_reuses_audio_and_checks_playability(self):
        event = Event("初3降挡", "降一挡。", 0, 1, 4, 62, "downshift")
        self.coach.is_playable = Mock(return_value=True)
        self.player.prepare_downshift(event.message, VOICE)
        self.player.prepare_downshift(event.message, VOICE)
        self.assertFalse(self.player.busy)
        self.sound.PlaySound.assert_not_called()
        for now in (1.033, 2.033):
            self.player.submit(event, event.message, self.coach.generation, VOICE)
            self.assertEqual(self.player.update(now, self.coach), (event, event.message))
            self.player.cancel()
        self.coach.is_playable.return_value = False
        self.player.submit(event, event.message, self.coach.generation, VOICE)
        self.assertIsNone(self.player.update(3, self.coach))
        self.assertEqual(self.renderer.call_count, 1)
        self.assertEqual(self.sound.PlaySound.call_count, 4)

    def test_downshift_cache_falls_back_for_changed_gain_or_failed_render(self):
        event = Event("初3降挡", "降一挡。", 0, 1, 4, 62, "downshift")
        self.coach.is_playable = Mock(return_value=True)
        for fail in (False, True):
            with self.subTest(fail=fail):
                renderer = Mock(side_effect=[RuntimeError("render failed") if fail else 1, 1])
                player = BeginnerPlayback(render=renderer, sound=self.sound)
                self.addCleanup(player.close)
                player.prepare_downshift(event.message, VOICE)
                voice = VOICE if fail else VOICE | {"gain_db": 24}
                player.submit(event, event.message, self.coach.generation, voice)
                self.assertEqual(player.update(1.033, self.coach), (event, event.message))
                cached, fallback = (call.args for call in renderer.call_args_list)
                self.assertNotEqual(cached[0].parent, fallback[0].parent)
                self.assertEqual(fallback[2], voice)
                player.cancel()

    def test_stopping_while_preparing_downshift_cleans_clip_after_render(self):
        callbacks = []
        thread = Mock(side_effect=lambda *, target, **kwargs: Mock(start=lambda: callbacks.append(target)))
        with patch("beginner_playback.Thread", thread):
            self.player.prepare_downshift("降一挡。", VOICE)
        cache = self.player._downshift_cache[2]
        self.player.close()
        self.assertTrue(Path(cache.name).exists())
        self.assertEqual(len(callbacks), 1)
        callbacks.pop()()
        self.assertFalse(Path(cache.name).exists())


@unittest.skipUnless(os.environ.get("ADVANCED_TK_TEST") == "1", "启用原生 Tk 验证")
class BeginnerDesktopTests(unittest.TestCase):
    def test_expand_enables_subtitles_and_button_edits_beginner_text_only(self):
        import tkinter as tk
        from tkinter import ttk
        from desktop_app import DesktopApp, _SmokeController

        root = tk.Tk()
        root.withdraw()
        self.addCleanup(root.destroy)
        controller = _SmokeController()
        with patch("desktop_app.BackgroundTask"), patch.object(DesktopApp, "_refresh"):
            desktop = DesktopApp(root, controller, race_viewer=Mock(running=False))
        desktop.tasks.busy = False
        self.assertFalse(controller.snapshot()["subtitle_enabled"])
        desktop._single_options_checkbox.invoke()
        self.assertTrue(controller.snapshot()["subtitle_enabled"])
        self.assertTrue(desktop.subtitle_enabled.get())
        desktop._subtitle_checkbox.invoke()
        self.assertFalse(controller.snapshot()["subtitle_enabled"])
        desktop._single_options_checkbox.invoke()
        desktop._single_options_checkbox.invoke()
        self.assertTrue(controller.snapshot()["subtitle_enabled"])
        button = desktop._beginner_phrase_button
        self.assertEqual(button.cget("style"), desktop._phrase_button.cget("style"))
        self.assertEqual(button.master.grid_info()["column"], desktop._beginner_brake_checkbox.grid_info()["column"])
        self.assertGreater(button.master.grid_info()["row"], desktop._beginner_brake_checkbox.grid_info()["row"])

        def descendants(widget):
            for child in widget.winfo_children():
                yield child
                yield from descendants(child)

        with TemporaryDirectory() as directory:
            path = Path(directory) / "beginner_voice_lines.json"
            with patch("beginner_phrases.phrases_path", return_value=path), \
                    patch("tkinter.messagebox.showinfo"), patch("tkinter.messagebox.askyesno", return_value=True):
                button.invoke()
                window = next(child for child in root.winfo_children()
                              if isinstance(child, tk.Toplevel) and child.title() == "初级提醒提示词")
                widgets = list(descendants(window))
                entry = next(widget for widget in widgets if isinstance(widget, ttk.Entry))
                actions = {widget.cget("text"): widget for widget in widgets if isinstance(widget, ttk.Button)}
                entry.delete(0, "end")
                entry.insert(0, "开始本次练习。")
                actions["应用"].invoke()
                self.assertEqual(load_phrases(path)["welcome"], "开始本次练习。")
                actions["恢复默认"].invoke()
                actions["应用"].invoke()
                self.assertEqual(load_phrases(path)["welcome"], "欢迎来到模拟器。")


if __name__ == "__main__":
    unittest.main()
