# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
"""Offline AC finish timing through SDK pages, the adapter, and LapDetector."""
from __future__ import annotations

import math
import unittest

from ac_reader import (ACGraphics, ACPhysics, ACStatic, ACTelemetryReader,
                       AC_LIVE, AC_OFF)
from main import LapDetector


def put_text(field, value):
    raw = value.encode("utf-16-le")
    for index in range(len(field)):
        field[index] = int.from_bytes(raw[index * 2:index * 2 + 2], "little")


class Buffer:
    def __init__(self, value):
        self.value = value

    def read(self):
        return bytes(self.value)

    def close(self):
        pass


class FakeAC:
    def __init__(self):
        self.now = 100.0
        self.physics, self.graphics, self.static = ACPhysics(), ACGraphics(), ACStatic()
        self.physics.speedKmh, self.physics.gas, self.physics.gear = 180, .5, 4
        self.physics.packetId, self.graphics.packetId = 5, 10
        self.graphics.status = AC_LIVE
        self.graphics.iLastTime = 40000
        self.static.trackSPlineLength = 2000
        for field, value in ((self.static.smVersion, "1.7"),
                             (self.static.acVersion, "1.16.4"),
                             (self.static.carModel, "offline_test_car"),
                             (self.static.track, "offline_test_track")):
            put_text(field, value)
        pages = {"acpmf_physics": Buffer(self.physics),
                 "acpmf_graphics": Buffer(self.graphics),
                 "acpmf_static": Buffer(self.static)}
        self.reader = ACTelemetryReader(lambda name, size: pages[name], lambda: self.now)

    def read(self, position, current_ms, completed=1, *, delta=.05, update=None):
        self.now += delta
        self.physics.packetId += 1
        self.graphics.packetId += 1
        self.graphics.normalizedCarPosition = position
        self.graphics.iCurrentTime = current_ms
        self.graphics.completedLaps = completed
        if update:
            update(self)
        return self.reader.read_sample()


class ACFinishTimingTests(unittest.TestCase):
    def rig(self):
        rig = FakeAC()
        self.addCleanup(rig.reader.shutdown)
        return rig

    def arm_finish(self, rig):
        before = rig.read(.9995, 120000)
        crossing = rig.read(0, 120050, 2)
        self.assertEqual(before.session_id, crossing.session_id)
        return crossing

    def run_two_laps(self, *, timer_lag=2, counter_offset=0, stall=None, invalid=None):
        rig, detector = self.rig(), LapDetector()
        completed, sessions = [], set()
        invalid_seen = False
        # 400 fresh SDK samples per 40-second lap exceed the default detector's
        # 200-point requirement. Start with a partial tail, then drive two laps.
        for tick in range(-3, 815):
            delta = stall if tick == 1 and stall is not None else .1
            rig.physics.numberOfTyresOut = 3 if invalid == "tyres" and tick == 200 else 0
            rig.graphics.penaltyTime = 2 if invalid == "penalty" and tick == 200 else 0
            sample = rig.read((tick % 400) / 400,
                              ((tick - timer_lag) % 400) * 100,
                              max(0, (tick - counter_offset) // 400 + 1), delta=delta)
            self.assertIsNotNone(sample)
            sessions.add(sample.session_id)
            completed.extend(detector.feed(sample))
            if tick == 200 and invalid:
                invalid_seen = True
                self.assertFalse(sample.lap_valid)
                self.assertFalse(detector.recording)
            elif tick >= 0 and (not invalid or tick < 200 or tick >= 400):
                self.assertTrue(detector.recording, (tick, detector.last_reset_reason))
        self.assertEqual(len(sessions), 1)
        self.assertEqual(invalid_seen, invalid is not None)
        self.assertEqual(len(completed), 1 if invalid else 2)
        for lap in completed:
            self.assertEqual(lap.game_id, "ac")
            self.assertGreaterEqual(len(lap.points), 200)
            self.assertEqual(lap.points[0]["distance_pct"], 0)
            self.assertEqual(lap.points[-1]["distance_pct"], 1)
        return completed

    def test_two_complete_laps_with_timer_and_counter_publication_offsets(self):
        for timer_lag in (0, 1, 2):
            for counter_offset in (-2, -1, 0, 1, 2):
                with self.subTest(timer_lag=timer_lag, counter_offset=counter_offset):
                    laps = self.run_two_laps(timer_lag=timer_lag,
                                             counter_offset=counter_offset)
                    for lap in laps:
                        self.assertAlmostEqual(lap.lap_time, 40, places=6)

    def test_short_stall_after_crossing_still_records_two_complete_laps(self):
        for stall in (.30, .45):
            with self.subTest(stall=stall):
                laps = self.run_two_laps(timer_lag=1, stall=stall)
                self.assertAlmostEqual(laps[0].lap_time, 40 + stall - .1, places=6)
                self.assertAlmostEqual(laps[1].lap_time, 40, places=6)

    def test_penalty_and_three_tyres_out_still_discard_affected_lap(self):
        for invalid in ("penalty", "tyres"):
            with self.subTest(invalid=invalid):
                self.run_two_laps(invalid=invalid)

    def test_midlap_timer_reset_is_not_excused_by_counter_increment(self):
        rig = self.rig()
        before = rig.read(.4, 12000)
        after = rig.read(.401, 0, 2)
        self.assertNotEqual(before.session_id, after.session_id)

    def test_crossing_evidence_expires_after_half_second(self):
        rig = self.rig()
        crossing = self.arm_finish(rig)
        after = rig.read(.001, 50, 2, delta=.501)
        self.assertNotEqual(crossing.session_id, after.session_id)

    def test_duplicate_graphics_packets_cannot_extend_crossing_evidence(self):
        rig = self.rig()
        crossing = self.arm_finish(rig)
        for _ in range(2):
            rig.now += .3
            rig.physics.packetId += 1
            self.assertIsNone(rig.reader.read_sample())
        after = rig.read(.001, 50, 2, delta=.01)
        self.assertNotEqual(crossing.session_id, after.session_id)

    def test_same_frame_or_delayed_timer_reset_consumes_crossing_evidence(self):
        for lag in (0, 1, 2):
            with self.subTest(lag=lag):
                rig = self.rig()
                before = rig.read(.9995, 120000)
                for frame in range(3):
                    sample = rig.read(frame * .0005, frame * 50 if frame >= lag else 120050,
                                      2)
                    self.assertEqual(sample.session_id, before.session_id)
                rig.read(.0015, 1500, 2)
                reset = rig.read(.002, 0, 2)
                self.assertNotEqual(reset.session_id, before.session_id)

    def test_timer_drop_to_a_non_start_time_remains_a_session_reset(self):
        rig = self.rig()
        crossing = self.arm_finish(rig)
        after = rig.read(.001, 800, 2)
        self.assertNotEqual(crossing.session_id, after.session_id)

    def test_leaving_start_segment_or_moving_backwards_clears_evidence(self):
        for cause in ("leaves_start", "backwards"):
            with self.subTest(cause=cause):
                rig = self.rig()
                crossing = self.arm_finish(rig)
                if cause == "backwards":
                    rig.read(.01, 120100, 2)
                position = .25 if cause == "leaves_start" else .001
                after = rig.read(position, 50, 2)
                self.assertNotEqual(crossing.session_id, after.session_id)

    def test_hard_resets_override_pending_finish_timer_evidence(self):
        for cause in ("graphics_packet", "physics_packet", "completed", "session", "off"):
            with self.subTest(cause=cause):
                rig = self.rig()
                crossing = self.arm_finish(rig)
                if cause == "off":
                    rig.read(.0005, 120100, 2,
                             update=lambda r: setattr(r.graphics, "status", AC_OFF))
                def update(r):
                    if cause == "graphics_packet":
                        r.graphics.packetId = 1
                    elif cause == "physics_packet":
                        r.physics.packetId = 1
                    elif cause == "completed":
                        r.graphics.completedLaps = 0
                    elif cause == "session":
                        r.graphics.session = 2
                    else:
                        r.graphics.status = AC_LIVE
                after = rig.read(.001, 50, 2, update=update)
                self.assertNotEqual(crossing.session_id, after.session_id)
                rig.read(.0015, 1500, after.lap_completed)
                again = rig.read(.002, 0, after.lap_completed)
                self.assertNotEqual(again.session_id, after.session_id)

    def test_identity_change_overrides_pending_finish_timer_evidence(self):
        rig = self.rig()
        rig.read(.8, 119000, delta=0)
        rig.read(.9995, 120000, delta=.9)
        crossing = rig.read(0, 120050, 2)
        put_text(rig.static.carModel, "another_offline_car")
        after = rig.read(.001, 50, 2, delta=.1)
        self.assertNotEqual(crossing.session_id, after.session_id)
        self.assertEqual(after.car_model, "another_offline_car")

    def test_invalid_previous_position_cannot_arm_finish_evidence(self):
        for position in (2, math.nan):
            with self.subTest(position=position):
                rig = self.rig()
                before = rig.read(.4, 100000)
                self.assertIsNone(rig.read(position, 120000))
                after = rig.read(.001, 50, 2)
                self.assertNotEqual(before.session_id, after.session_id)

    def test_pit_ai_or_invalid_crossing_cannot_arm_finish_evidence(self):
        for cause in ("pit", "ai", "tyres", "penalty"):
            with self.subTest(cause=cause):
                rig = self.rig()
                before = rig.read(.9995, 120000)
                def invalidate(r):
                    if cause == "pit":
                        r.graphics.isInPitLane = 1
                    elif cause == "ai":
                        r.physics.isAIControlled = 1
                    elif cause == "tyres":
                        r.physics.numberOfTyresOut = 3
                    else:
                        r.graphics.penaltyTime = 2
                rig.read(0, 120050, 2, update=invalidate)
                rig.graphics.isInPitLane = rig.physics.isAIControlled = 0
                rig.physics.numberOfTyresOut = rig.graphics.penaltyTime = 0
                after = rig.read(.001, 50, 2)
                self.assertNotEqual(before.session_id, after.session_id)

    def test_shutdown_and_startup_cannot_carry_crossing_evidence(self):
        rig = self.rig()
        crossing = self.arm_finish(rig)
        rig.reader.shutdown()
        fresh = rig.read(.0005, 120100, 2)
        self.assertNotEqual(crossing.session_id, fresh.session_id)
        reset = rig.read(.001, 50, 2)
        self.assertNotEqual(fresh.session_id, reset.session_id)


if __name__ == "__main__":
    unittest.main()
