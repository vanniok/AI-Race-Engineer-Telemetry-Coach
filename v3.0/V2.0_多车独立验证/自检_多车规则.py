# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
"""Exercise the configured events and the offline replay input."""
import json
import math
import unittest
from pathlib import Path

from v2_rules import Rules

ROOT = Path(__file__).resolve().parent


def car(i, x=0, z=0, **changes):
    return dict(id=i, active=True, connected=True, position_xyz=[x, 0, z],
                look_xyz=[0, 0, 1], speed_kmh=100, spline=0.2, lap_count=0,
                race_position=i+1, race_finished=False, in_pit=False, in_pit_lane=False,
                **changes)


class Drive:
    def __init__(self):
        self.rules = Rules()
        self.session = dict(type=3, index=0, track_id='test', started=True,
                            timed=False, total_laps=5, track_m=3800, pit_limit_kmh=80, flag=0)
        self.me = car(0, physics=True, cuts=0, penalty=0, collision_depth=0,
                      damage=[0, 0, 0, 0], wheels_out=0, fuel_l=20, fuel_per_lap_l=2)
        self.t = 0
        self.events = []

    def run(self, ticks=1, cars=()):
        for _ in range(ticks):
            self.t += 1
            frame = dict(sequence=self.t, schema_version=3, session=self.session.copy(),
                         cars=[self.me.copy(), *[c.copy() for c in cars]])
            self.events += [call.event for call in self.rules.update(frame, self.t / 10)]
        return self


class Checks(unittest.TestCase):
    def test_fastest_lap_announcements_and_stream_baseline(self):
        for car_id, event in ((0, 'pace.overall_best'), (1, 'pace.opponent_overall_best')):
            with self.subTest(first_record=car_id):
                first = Drive()
                first.me['best_lap_ms'] = 0
                other = car(1, x=40, best_lap_ms=0)
                first.run(1, [other])
                record = first.me if car_id == 0 else other
                record['best_lap_ms'] = 98000
                first.run(3, [other])
                self.assertEqual([e for e in first.events if 'best' in e], [event])

                # A temporary all-zero result after the record cannot repeat the first announcement.
                record['best_lap_ms'] = 0
                first.run(1, [other])
                record['best_lap_ms'] = 98000
                first.run(2, [other])
                self.assertEqual(first.events.count(event), 1)

        with self.subTest(first_record='tied'):
            tied = Drive()
            tied.me['best_lap_ms'] = 0
            other = car(1, x=40, best_lap_ms=0)
            tied.run(1, [other])
            tied.me['best_lap_ms'] = other['best_lap_ms'] = 98000
            tied.run(2, [other])
            self.assertFalse(any('best' in e for e in tied.events))

        with self.subTest(first_record='missing data'):
            incomplete = Drive()
            incomplete.me['best_lap_ms'] = 0
            unknown = car(1, x=40)
            incomplete.run(1, [unknown])
            incomplete.me['best_lap_ms'] = 98000
            incomplete.run(1, [unknown])
            self.assertNotIn('pace.overall_best', incomplete.events)

        drive = Drive()
        drive.me['best_lap_ms'] = 100000
        opponent = car(1, x=40, best_lap_ms=98000, last_lap_ms=98000)
        drive.run(1, [opponent])
        self.assertFalse(any(e.startswith('pace.') for e in drive.events))

        drive.me['best_lap_ms'] = 99000
        drive.run(1, [opponent])
        self.assertEqual(drive.events.count('pace.personal_best'), 1)
        drive.me['best_lap_ms'] = 97000
        drive.run(2, [opponent])
        self.assertEqual(drive.events.count('pace.overall_best'), 1)
        opponent.update(best_lap_ms=96000, last_lap_ms=96000)
        drive.run(2, [opponent])
        self.assertEqual(drive.events.count('pace.opponent_overall_best'), 1)
        opponent.update(best_lap_ms=96500, last_lap_ms=96500)
        drive.run(1, [opponent])
        self.assertEqual(drive.events.count('pace.opponent_overall_best'), 1)

        missing = Drive()
        missing.me['best_lap_ms'] = 100000
        unknown = car(1, x=40)
        missing.run(1, [unknown])
        missing.me['best_lap_ms'] = 97000
        missing.run(1, [unknown])
        self.assertNotIn('pace.overall_best', missing.events)
        self.assertIn('pace.personal_best', missing.events)

    def test_three_wide_low_speed_confirmation_clearance_and_reentry(self):
        left, right = car(1, 5.5, 8), car(2, -5.5, -8)
        for remaining, clear in ((left, 'spotter.clear_right'), (right, 'spotter.clear_left')):
            with self.subTest(clear=clear):
                drive = Drive()

                def step(now, others, speed=15):
                    cars = {c['id']: c for c in ({**drive.me, 'speed_kmh': speed}, *others)}
                    drive.rules.spotter(cars, now, drive.events.append)

                step(0, [left, right], speed=14.9)
                step(.5, [left, right], speed=14.9)
                step(1, [left, right])
                step(1.149, [left, right])
                self.assertEqual(drive.events, [])
                step(1.151, [left, right])
                self.assertEqual(drive.events, ['spotter.both'])

                step(1.2, [remaining])
                self.assertFalse(drive.rules.side_valid('spotter.both'))
                step(1.45, [left, right])  # A brief gap must not produce a clearance.
                self.assertTrue(drive.rules.side_valid('spotter.both'))
                step(1.5, [remaining])
                step(1.799, [remaining])
                self.assertNotIn(clear, drive.events)
                step(1.801, [remaining])
                self.assertEqual(drive.events, ['spotter.both', clear])

                step(1.9, [left, right])
                step(2.049, [left, right])
                self.assertEqual(drive.events.count('spotter.both'), 1)
                step(2.051, [left, right])
                self.assertEqual(drive.events, ['spotter.both', clear, 'spotter.both'])

    def test_standard_three_wide_uses_broader_geometry_without_widening_solo_calls(self):
        left, right = car(1, 5.5, 8), car(2, -5.5, -8)
        for remaining, clear in ((left, 'spotter.clear_right'), (right, 'spotter.clear_left')):
            with self.subTest(clear=clear):
                drive = Drive()
                drive.me['speed_kmh'] = 35
                drive.run(20, [remaining])
                self.assertEqual(drive.events, [])
                drive.run(25, [left, right])
                self.assertEqual(drive.events[0], 'spotter.both')
                self.assertIn('spotter.hold', drive.events)
                self.assertTrue(drive.rules.side_valid('spotter.both'))
                drive.run(1, [remaining])
                self.assertFalse(drive.rules.side_valid('spotter.both'))
                self.assertFalse(drive.rules.side_valid('spotter.hold'))
                self.assertNotIn(clear, drive.events)
                drive.run(7, [remaining])
                self.assertEqual(drive.events[-1], clear)
                self.assertTrue(drive.rules.side_valid(clear))
                drive.run(1)
                self.assertFalse(drive.rules.side_valid(clear))
                drive.run(7)
                self.assertEqual(drive.events[-1], 'spotter.clear')
                self.assertEqual(drive.events.count('spotter.clear'), 1)

        solo = Drive().run(40, [car(1, 3)])
        self.assertEqual(solo.events, ['spotter.left', 'spotter.hold_right'])

    def test_black_flag_is_detected_when_player_is_moved_to_pit(self):
        drive = Drive().run()
        drive.me.update(position_xyz=[245, 0, 0], in_pit_lane=True, speed_kmh=5, penalty=4)
        drive.run(10)
        self.assertEqual(drive.events, ['rules.penalty', 'pit.welcome'])

        unchanged = Drive()
        unchanged.me['penalty'] = 4
        unchanged.run()
        unchanged.me.update(position_xyz=[245, 0, 0], in_pit_lane=True, speed_kmh=5)
        unchanged.run(10)
        self.assertEqual(unchanged.events, ['pit.welcome'])

    def test_low_fuel_warning_without_a_lap_estimate(self):
        drive = Drive()
        drive.me.update(fuel_l=10.1, fuel_per_lap_l=0)
        drive.run()
        drive.me.update(fuel_l=10, in_pit_lane=True, speed_kmh=5)
        drive.run(5)
        self.assertEqual(drive.events, [])

        drive.me['in_pit_lane'] = False
        drive.run(10)
        self.assertEqual(drive.events, ['fuel.low'])

        drive.me['fuel_l'] = 12
        drive.run()
        drive.me['fuel_l'] = 9.9
        drive.run(10)
        self.assertEqual(drive.events, ['fuel.low', 'fuel.low'])

    def test_low_fuel_warning_with_a_lap_estimate(self):
        drive = Drive()
        drive.me.update(lap_count=2, fuel_l=10.1, fuel_per_lap_l=0.843)
        drive.run()
        self.assertEqual(drive.events, [])
        drive.me['fuel_l'] = 10
        drive.run(10)
        self.assertEqual(drive.events, ['fuel.low'])

        simultaneous = Drive()
        simultaneous.me.update(lap_count=2, fuel_l=10, fuel_per_lap_l=2)
        simultaneous.run(10)
        self.assertEqual(simultaneous.events, ['fuel.range'])

    def test_same_side_remains_occupied_within_current_range(self):
        for side, first_call in ((1, 'spotter.left'), (-1, 'spotter.right')):
            with self.subTest(side=first_call):
                near = [car(1, side * 3)]
                wide = [car(1, side * 5)]
                drive = Drive().run(5, near).run(20, wide)
                self.assertEqual(drive.events, [first_call])
                self.assertTrue(drive.rules.side_valid(first_call))

                drive.run(5, [car(1, side * 3, 5.5)])
                drive.run(24, near)
                self.assertEqual(drive.events.count(first_call), 1)
                self.assertTrue(drive.rules.side_valid(first_call))

                brief = Drive().run(5, near).run(5, wide).run(10, near)
                self.assertEqual(brief.events, [first_call])
                replaced = Drive().run(5, near).run(20, wide).run(10, [car(2, side * 3)])
                self.assertEqual(replaced.events, [first_call])

    def test_wider_limits_apply_only_to_the_car_already_alongside(self):
        for side, first_call in ((1, 'spotter.left'), (-1, 'spotter.right')):
            with self.subTest(side=first_call):
                entry = Drive().run(10, [car(1, side * 10.01)]).run(10, [car(1, side * 3, 5.9)])
                self.assertNotIn(first_call, entry.events)

                for x, z, car_id in ((10.01, 0, 1), (3, 6.01, 1), (10.01, 0, 2)):
                    with self.subTest(outside=(x, z, car_id)):
                        drive = Drive().run(5, [car(1, side * 3)])
                        drive.run(10, [car(1, side * 10, 5.9)])
                        self.assertEqual(drive.events, [first_call])
                        self.assertTrue(drive.rules.side_valid(first_call))
                        drive.run(10, [car(car_id, side * x, z)])
                        self.assertEqual(drive.events, [first_call, 'spotter.clear'])

    def test_store_side_entry_distance_boundaries(self):
        for x, expected in ((0.49, False), (0.5, True), (10, True), (10.01, False)):
            with self.subTest(distance=x):
                drive = Drive().run(10, [car(1, x)])
                self.assertEqual('spotter.left' in drive.events, expected)

    def test_vehicle_contacts_merge_and_keep_different_cars(self):
        drive = Drive()
        drive.me.update(vehicle_contact_count=0, collided_with=-1)
        drive.run()
        for count, other in ((1, 4), (2, 4), (3, 5)):
            drive.me.update(vehicle_contact_count=count, vehicle_contact_other=other)
            drive.run()
        self.assertEqual(drive.events.count('car.contact'), 2)
        drive.run(11)
        drive.me.update(vehicle_contact_count=4, vehicle_contact_other=4)
        drive.run()
        self.assertEqual(drive.events.count('car.contact'), 3)

    def test_configured_rules_and_session(self):
        left, right = car(1, 3), car(2, -3)
        side = Drive().run(40, [left]).run(40, [left, right]).run(10, [right]).run(10)
        other = Drive().run(40, [right]).run(5, [right, left]).run(10, [left]).run(10)
        self.assertEqual(side.events[:4], ['spotter.left', 'spotter.hold_right', 'spotter.both', 'spotter.hold'])
        self.assertIn('spotter.clear_left', side.events)
        self.assertIn('spotter.clear_right', other.events)
        self.assertEqual(side.events[-1], 'spotter.clear')
        stopped = Drive().run(8, [left])
        stopped.session['paused'] = True
        stopped.run(20)
        self.assertNotIn('spotter.clear', stopped.events)

        race = Drive()
        race.session.update(started=False, to_start_ms=6000)
        race.run(15)
        race.session.update(started=True, flag=1)
        race.me['race_position'] = 3
        race.run(5)
        race.me['race_position'] = 2
        race.run(15)
        race.me['race_position'] = 1
        race.run(15)
        for flag in (2, 1, 12, 0):
            race.session['flag'] = flag
            race.run()
        for lap in range(1, 5):
            race.me.update(lap_count=lap, last_lap_ms=99000-lap*123)
            race.run(2)
        self.assertNotIn('race.win', race.events)
        race.me['race_finished'] = True
        race.run(25)
        self.assertEqual(race.events.count('race.win'), 1)
        finish = Drive()
        finish.me['race_position'] = 2
        finish.run()
        finish.me['race_finished'] = True
        finish.run(25)
        self.assertIn('race.finish', finish.events)

        safety = Drive()
        safety.me.update(fuel_l=10, fuel_per_lap_l=0)
        safety.run()
        safety.me.update(cuts=1, penalty=3, collision_depth=0.1, damage=[4, 0, 0, 0])
        safety.run()
        safety.me.update(vehicle_contact_count=0)
        safety.run()
        safety.me.update(vehicle_contact_count=1)
        safety.run()
        safety.me.update(in_pit_lane=True, speed_kmh=90)
        safety.run(8)
        self.assertEqual(safety.events.count('rules.pit_speeding'), 1)
        safety.me.update(in_pit_lane=False, speed_kmh=70, spline=0.22, lap_count=2, fuel_l=9, fuel_per_lap_l=2)
        safety.run()
        safety.me.update(in_pit_lane=True, spline=0.21)
        near_exit = car(1, 0, 20)
        near_exit.update(spline=0.218, speed_kmh=140)
        safety.run(7, [near_exit])
        safety.me.update(in_pit_lane=False, spline=0.22, fuel_l=1.8)
        near_exit.update(spline=0.232, speed_kmh=10, position_xyz=[0, 0, 45])
        safety.run(8, [near_exit])
        near_exit.update(in_pit_lane=True)
        safety.run(2, [near_exit])
        safety.me['wheels_out'] = 4
        safety.run()
        safety.me['wheels_out'] = 3
        near_exit.update(in_pit_lane=False, spline=0.205, speed_kmh=155, position_xyz=[0, 0, -60])
        safety.run(2, [near_exit])

        gaps = Drive().run(150)
        gaps.me['race_position'] = 2
        ahead = car(1, 8)
        behind = car(2, -8)
        for i in range(120):
            t = i / 10
            gaps.me['spline'] = 0.2 + 0.025*t
            ahead.update(spline=0.25 + 0.020*t, race_position=1)
            behind.update(spline=0.12 + 0.033*t, race_position=3)
            gaps.run(cars=[ahead, behind])

        welcome = Drive()
        welcome.session.update(menu=True, started=False)
        welcome.me.update(speed_kmh=0, throttle=0)
        welcome.run(3)
        self.assertNotIn('pit.welcome', welcome.events)
        welcome.t += 25  # The Lua stream disconnected before the wait ended.
        welcome.run(3)
        self.assertNotIn('pit.welcome', welcome.events)
        welcome.run(4)
        self.assertEqual(welcome.events.count('pit.welcome'), 1)
        welcome.session['menu'] = False
        welcome.me['in_pit'] = True
        welcome.run(15)
        self.assertEqual(welcome.events.count('pit.welcome'), 1)

        config = json.loads((ROOT / 'V2.0_语音提示词_zh-CN.json').read_text(encoding='utf-8'))['phrases']
        seen = set(side.events + other.events + race.events + finish.events + safety.events + gaps.events + welcome.events)
        fastest_events = {'pace.overall_best', 'pace.personal_best', 'pace.opponent_overall_best', 'hazard.spin'}
        self.assertEqual(set(config) - fastest_events, seen)

    def test_track_limits_cut_counter_or_four_wheels_and_cooldown(self):
        drive = Drive().run()
        drive.me['wheels_out'] = 3
        drive.run()
        self.assertNotIn('rules.track_limits', drive.events)
        drive.me['wheels_out'] = 4
        drive.run(3)
        self.assertEqual(drive.events.count('rules.track_limits'), 1)
        drive.me['wheels_out'] = 3
        drive.run()
        drive.me['wheels_out'] = 4
        drive.run()
        self.assertEqual(drive.events.count('rules.track_limits'), 1)
        drive.run(31)
        drive.me['wheels_out'] = 2
        drive.run()
        drive.me['cuts'] = 1
        drive.run()
        self.assertEqual(drive.events.count('rules.track_limits'), 2)

    def test_pit_lobby_welcome_requires_stability_and_is_once(self):
        drive = Drive()
        drive.session.update(menu=True, started=False)
        drive.me.update(speed_kmh=0, throttle=0)
        drive.run(5)
        self.assertNotIn('pit.welcome', drive.events)
        drive.run(2)
        self.assertEqual(drive.events.count('pit.welcome'), 1)
        drive.run(20)
        self.assertEqual(drive.events.count('pit.welcome'), 1)

    def test_ahead_gap_reports_first_valid_reading_once_per_opponent(self):
        drive = Drive()
        drive.me['race_position'] = 3
        second = car(1, z=20)
        leader = car(2, z=40)
        leader['race_position'] = 1
        event = 'pace.gap_ahead_closing'

        def advance(ticks):
            for _ in range(ticks):
                progress = 0.2 + drive.t / 2000
                drive.me['spline'] = progress
                second['spline'] = progress + 0.004
                leader['spline'] = progress + 0.007
                drive.run(cars=[second, leader])

        advance(150)
        self.assertNotIn(event, drive.events)
        advance(1)
        self.assertEqual(drive.events.count(event), 1)
        advance(220)
        self.assertEqual(drive.events.count(event), 1)

        drive.me['race_position'], second['race_position'] = 2, 3
        advance(1)
        self.assertEqual(drive.events.count(event), 2)
        drive.me['race_position'], second['race_position'] = 3, 2
        advance(220)
        self.assertEqual(drive.events.count(event), 2)

        drive.session['index'] += 1
        advance(150)
        self.assertEqual(drive.events.count(event), 2)
        advance(1)
        self.assertEqual(drive.events.count(event), 3)

    def test_spin_confirmation_and_stop(self):
        for target, expected in ((350, 0), (540, 1), (730, 2), (1090, 3)):
            with self.subTest(target=target):
                drive = Drive()
                for angle in range(0, target + 1, 10):
                    radians = math.radians(angle)
                    drive.me['look_xyz'] = [math.sin(radians), 0, math.cos(radians)]
                    drive.run()
                self.assertNotIn('hazard.spin', drive.events)
                if expected:
                    self.assertTrue(drive.rules.spin_confirmed)
                    self.assertEqual(int(drive.rules.spin_degrees // 360), expected)
                drive.run(8)
                self.assertEqual(drive.events.count('hazard.spin'), int(expected > 0))
                self.assertFalse(drive.rules.spin_confirmed)

    def test_spin_interrupted_by_pause_does_not_report(self):
        drive = Drive()
        for angle in range(0, 541, 10):
            radians = math.radians(angle)
            drive.me['look_xyz'] = [math.sin(radians), 0, math.cos(radians)]
            drive.run()
        self.assertTrue(drive.rules.spin_confirmed)
        drive.session['paused'] = True
        drive.run(8)
        self.assertNotIn('hazard.spin', drive.events)

    def test_side_transitions_and_pit_entry_on_synthetic_drive(self):
        expected = [
            'spotter.left', 'spotter.both', 'spotter.clear_left', 'spotter.clear',
            'spotter.right', 'spotter.both', 'spotter.clear_right', 'spotter.clear', 'pit.welcome',
        ]
        left, right = car(1, 3), car(2, -3)
        for limit, margin in ((4.2, 0.8), (10, 1.3)):
            with self.subTest(hold_width=limit, release_margin=margin):
                drive = Drive()
                drive.rules.module.defaults.holdLaneMax = limit
                drive.rules.module.defaults.holdLeave = margin
                drive.run(5, [left]).run(4, [left, right]).run(7, [right]).run(10)
                drive.run(5, [right]).run(4, [left, right]).run(7, [left]).run(10)
                drive.me.update(in_pit=True, speed_kmh=0)
                drive.run(15)
                self.assertEqual(drive.events, expected)


if __name__ == '__main__':
    unittest.main(verbosity=2)
