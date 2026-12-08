# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
"""AC byte-layout and adapter tests never open a real named mapping."""
import ctypes
import math
import struct
import unittest
from unittest.mock import patch

from ac_reader import (ACGraphics, ACPhysics, ACStatic, ACTelemetryReader,
                       AC_LIVE, AC_OFF, AC_PAUSE, AC_REPLAY, PAGES, ReadOnlyACMapping)


def text(field, value):
    raw = value.encode("utf-16-le")
    for index in range(len(field)):
        field[index] = int.from_bytes(raw[index * 2:index * 2 + 2], "little")


class Buffer:
    def __init__(self, value):
        self.value = value
        self.closed = False
        self.reads = 0
        self.error = None

    def read(self):
        if self.error:
            raise self.error
        self.reads += 1
        return bytes(self.value)

    def close(self):
        self.closed = True


class ACReaderTests(unittest.TestCase):
    def setUp(self):
        self.now = 100.0
        self.physics = ACPhysics()
        self.physics.packetId = 5
        self.physics.speedKmh = 123.4
        self.physics.rpms = 6100
        self.physics.gear = 4
        self.physics.gas = .7
        self.physics.brake = .1
        self.physics.steerAngle = -.25
        self.physics.airTemp = 24
        self.physics.roadTemp = 31
        self.graphics = ACGraphics()
        self.graphics.packetId = 10
        self.graphics.status = AC_LIVE
        self.graphics.session = 0
        self.graphics.completedLaps = 2
        self.graphics.iCurrentTime = 12345
        self.graphics.iLastTime = 90567
        self.graphics.normalizedCarPosition = .4
        self.static = ACStatic()
        self.static.numCars = 1
        self.static.trackSPlineLength = 4700
        text(self.static.smVersion, "1.7")
        text(self.static.acVersion, "1.16.4")
        text(self.static.carModel, "ks_porsche_911_gt3_cup_2017")
        text(self.static.track, "ks_brands_hatch")
        text(self.static.trackConfiguration, "indy")
        self.buffers = {
            "acpmf_physics": Buffer(self.physics),
            "acpmf_graphics": Buffer(self.graphics),
            "acpmf_static": Buffer(self.static),
        }
        self.calls = []

        def factory(name, size):
            self.calls.append((name, size))
            return self.buffers[name]

        self.reader = ACTelemetryReader(factory, lambda: self.now)
        self.addCleanup(self.reader.shutdown)

    def advance(self, delta=.05):
        self.now += delta
        self.physics.packetId += 1
        self.graphics.packetId += 1

    def test_exact_windows_abi_sizes_offsets_and_utf16(self):
        self.assertEqual(ctypes.sizeof(ACPhysics), 580)
        self.assertEqual(ctypes.sizeof(ACGraphics), 288)
        self.assertEqual(ctypes.sizeof(ACStatic), 684)
        self.assertEqual(ACPhysics.roadTemp.offset, 292)
        self.assertEqual(ACPhysics.numberOfTyresOut.offset, 244)
        self.assertEqual(ACGraphics.completedLaps.offset, 132)
        self.assertEqual(ACGraphics.normalizedCarPosition.offset, 248)
        self.assertEqual(ACGraphics.isInPitLane.offset, 276)
        self.assertEqual(ACStatic.carModel.offset, 68)
        self.assertEqual(ACStatic.trackSPlineLength.offset, 520)
        self.assertEqual(ACStatic.trackConfiguration.offset, 524)
        raw = bytearray(684)
        struct.pack_into("<f", raw, 520, 1234.5)
        encoded = "中文布局".encode("utf-16-le")
        raw[524:524 + len(encoded)] = encoded
        self.buffers["acpmf_static"].value = ACStatic.from_buffer_copy(raw)
        self.assertAlmostEqual(self.buffers["acpmf_static"].value.trackSPlineLength, 1234.5)

    def test_fields_units_identity_and_only_ac_mappings(self):
        sample = self.reader.read_sample()
        self.assertIsNotNone(sample)
        self.assertEqual(sample.game_id, "ac")
        self.assertAlmostEqual(sample.speed_kmh, 123.4, places=3)
        self.assertAlmostEqual(sample.steering, -.25)
        self.assertEqual(sample.gear, 3)
        self.assertEqual(sample.lap, 3)
        self.assertEqual(sample.lap_completed, 2)
        self.assertAlmostEqual(sample.last_lap_time, 90.567)
        self.assertAlmostEqual(sample.current_lap_time, 12.345)
        self.assertIsNone(sample.session_time)
        self.assertIsNone(sample.track_wetness)
        self.assertEqual(sample.track_name, "ks_brands_hatch / indy")
        self.assertEqual(sample.car_model, "ks_porsche_911_gt3_cup_2017")
        self.assertEqual(sample.track_temp_c, 31)
        self.assertEqual(sample.track_length_m, 4700)
        self.assertTrue(sample.is_on_track)
        self.assertTrue(sample.lap_valid)
        self.assertEqual([name for name, _ in self.calls], [page[0] for page in PAGES.values()])

    def test_optional_csp_surface_requires_live_data_and_keeps_puddles_wet(self):
        surface = Buffer(struct.pack("<Iff", 2, 0, 0))
        reader = ACTelemetryReader(lambda name, size: self.buffers[name], lambda: self.now,
                                  surface_factory=lambda name, size: surface)
        self.addCleanup(reader.shutdown)
        self.assertIsNone(reader.read_sample().track_wetness)  # A single snapshot can be stale.
        for sequence, wetness, water, expected in (
            (4, 0, 0, 1), (6, .2, 0, 2), (8, 0, .2, 2), (10, -1, -1, None),
            (12, float("nan"), 0, None), (14, 0, 0, 1),
        ):
            with self.subTest(sequence=sequence):
                surface.value = struct.pack("<Iff", sequence, wetness, water)
                self.advance(.25)
                self.assertEqual(reader.read_sample().track_wetness, expected)
        self.advance(1.6)
        self.assertIsNone(reader.read_sample().track_wetness)
        self.assertTrue(surface.closed)
        self.assertTrue(reader.is_connected)

    def test_collision_counter_is_opt_in_and_only_forwarded_during_live_driving(self):
        counter = Buffer(struct.pack("<I", 7))
        reader = ACTelemetryReader(lambda name, size: self.buffers[name], lambda: self.now,
                                  collision_factory=lambda name, size: counter)
        self.addCleanup(reader.shutdown)
        self.assertIsNone(reader.read_sample().collision_sequence)
        self.assertEqual(counter.reads, 0)
        reader.enable_collision_feed()
        self.advance()
        self.assertEqual(reader.read_sample().collision_sequence, 7)
        self.graphics.status = AC_REPLAY
        self.advance()
        self.assertIsNone(reader.read_sample().collision_sequence)
        self.assertEqual(counter.reads, 1)
        reader.shutdown()
        self.assertTrue(counter.closed)

    def test_short_original_release_is_accepted_and_live_status_is_explicit(self):
        text(self.static.acVersion, "1.16")
        self.assertIsNotNone(self.reader.read_sample())
        self.assertEqual(self.reader.connection_details["phase"], "live")
        self.assertIn("实时遥测", self.reader.connection_details["detail"])

    def test_missing_game_and_unsupported_version_have_different_status(self):
        def missing(*_):
            raise OSError("no shared memory")
        missing_reader = ACTelemetryReader(missing, lambda: self.now)
        self.addCleanup(missing_reader.shutdown)
        self.assertIsNone(missing_reader.read_sample())
        self.assertEqual(missing_reader.connection_details["phase"], "waiting_game")
        text(self.static.acVersion, "1.8.12")
        self.assertIsNone(self.reader.read_sample())
        self.assertEqual(self.reader.connection_details["phase"], "unsupported")
        self.assertIn("1.8.12", self.reader.connection_details["detail"])

    def test_pause_and_shutdown_status_are_explicit(self):
        self.graphics.status = AC_PAUSE
        self.assertIsNotNone(self.reader.read_sample())
        self.assertEqual(self.reader.connection_details["phase"], "paused")
        self.reader.shutdown()
        self.assertEqual(self.reader.connection_details["phase"], "stopped")

    def test_duplicate_graphics_packet_not_new_distance_sample(self):
        self.assertIsNotNone(self.reader.read_sample())
        self.physics.packetId += 1
        self.assertIsNone(self.reader.read_sample())
        self.advance()
        self.assertIsNotNone(self.reader.read_sample())

    def test_metadata_read_cached_and_refreshed_without_player_identity(self):
        self.reader.read_sample()
        initial = self.buffers["acpmf_static"].reads
        self.advance()
        self.reader.read_sample()
        self.assertEqual(self.buffers["acpmf_static"].reads, initial)
        self.advance(1.01)
        self.reader.read_sample()
        self.assertGreater(self.buffers["acpmf_static"].reads, initial)

    def test_pit_pause_replay_off_and_ai_are_not_driving(self):
        for status in (AC_REPLAY, AC_PAUSE, AC_OFF):
            self.advance()
            self.graphics.status = status
            sample = self.reader.read_sample()
            self.assertFalse(sample.is_on_track)
            self.assertEqual(sample.is_replay, status == AC_REPLAY)
        self.advance()
        self.graphics.status = AC_LIVE
        self.physics.isAIControlled = 1
        self.assertFalse(self.reader.read_sample().is_on_track)
        self.advance()
        self.physics.isAIControlled = 0
        self.graphics.isInPitLane = 1
        self.assertTrue(self.reader.read_sample().on_pit_road)

    def test_tyres_and_penalty_conservative_validity(self):
        self.physics.numberOfTyresOut = 3
        self.assertFalse(self.reader.read_sample().lap_valid)
        self.advance()
        self.physics.numberOfTyresOut = 0
        self.graphics.penaltyTime = 2.0
        self.assertFalse(self.reader.read_sample().lap_valid)
        self.advance()
        self.graphics.penaltyTime = 0.0
        self.assertTrue(self.reader.read_sample().lap_valid)

    def test_clock_reset_lap_reset_and_session_type_change_change_epoch(self):
        current = self.reader.read_sample().session_id
        for update in (lambda: setattr(self.graphics, "completedLaps", 0),
                       lambda: setattr(self.graphics, "session", 2),
                       lambda: setattr(self.graphics, "packetId", 1)):
            self.advance()
            update()
            changed = self.reader.read_sample().session_id
            self.assertNotEqual(changed, current)
            current = changed

    def test_car_layout_change_starts_new_identity(self):
        first = self.reader.read_sample()
        text(self.static.trackConfiguration, "gp")
        self.advance(1.1)
        changed = self.reader.read_sample()
        self.assertEqual(changed.track_name, "ks_brands_hatch / gp")
        self.assertNotEqual(changed.session_id, first.session_id)

    def test_empty_layout_is_explicit_base_identity(self):
        text(self.static.trackConfiguration, "")
        self.assertEqual(self.reader.read_sample().track_name, "ks_brands_hatch / [base]")

    def test_missing_metadata_and_wrong_sdk_version_never_make_sample(self):
        text(self.static.carModel, "")
        self.assertIsNone(self.reader.read_sample())
        text(self.static.carModel, "valid_car")
        text(self.static.smVersion, "1.8.12")
        self.advance(1.1)
        self.assertIsNone(self.reader.read_sample())

    def test_acc_game_version_rejected_even_with_same_sdk_prefix(self):
        text(self.static.acVersion, "1.7.4")
        self.assertIsNone(self.reader.read_sample())

    def test_stale_mapping_released_after_two_seconds(self):
        self.assertIsNotNone(self.reader.read_sample())
        self.now += 2.01
        self.assertIsNone(self.reader.read_sample())
        self.assertFalse(self.reader.is_connected)
        self.assertTrue(all(buffer.closed for buffer in self.buffers.values()))
        self.now += .1
        self.assertIsNone(self.reader.read_sample())

    def test_lap_timer_reset_midlap_starts_new_session(self):
        first = self.reader.read_sample()
        self.advance()
        self.graphics.iCurrentTime = 0
        self.graphics.normalizedCarPosition = .1
        changed = self.reader.read_sample()
        self.assertNotEqual(first.session_id, changed.session_id)

    def test_normal_finish_timer_reset_preserves_session(self):
        self.graphics.normalizedCarPosition = .99
        first = self.reader.read_sample()
        self.advance()
        self.graphics.normalizedCarPosition = .001
        self.graphics.iCurrentTime = 100
        self.graphics.completedLaps += 1
        changed = self.reader.read_sample()
        self.assertEqual(first.session_id, changed.session_id)

    def test_invalid_numeric_values_are_not_clamped_into_good_lap(self):
        for field, value in (("speedKmh", math.nan), ("speedKmh", -1),
                             ("gas", 1.1), ("brake", -.1), ("steerAngle", math.inf)):
            original = getattr(self.physics, field)
            setattr(self.physics, field, value)
            self.advance()
            self.assertIsNone(self.reader.read_sample(), field)
            setattr(self.physics, field, original)

    def test_bad_distance_and_negative_counter_rejected(self):
        self.graphics.normalizedCarPosition = 2
        self.assertIsNone(self.reader.read_sample())
        self.advance()
        self.graphics.normalizedCarPosition = .5
        self.graphics.completedLaps = -1
        self.assertIsNone(self.reader.read_sample())

    def test_nonfinite_optional_temperature_and_length_are_unknown(self):
        self.physics.airTemp = math.nan
        self.physics.roadTemp = math.inf
        self.static.trackSPlineLength = math.nan
        sample = self.reader.read_sample()
        self.assertIsNone(sample.air_temp_c)
        self.assertIsNone(sample.track_temp_c)
        self.assertIsNone(sample.track_length_m)

    def test_partial_open_is_closed_and_retries_are_throttled(self):
        entered = []

        def factory(name, size):
            entered.append(name)
            if name == "acpmf_graphics":
                raise FileNotFoundError("not running")
            return self.buffers[name]

        reader = ACTelemetryReader(factory, lambda: self.now)
        self.addCleanup(reader.shutdown)
        self.assertFalse(reader.startup())
        self.assertTrue(self.buffers["acpmf_physics"].closed)
        self.assertFalse(reader.is_connected)
        self.assertFalse(reader.startup())
        self.assertEqual(len(entered), 2)
        self.now += 2
        self.assertFalse(reader.startup())
        self.assertEqual(len(entered), 4)

    def test_shutdown_closes_only_owned_pages_and_reconnect_changes_epoch(self):
        previous = self.reader.read_sample().session_id
        self.reader.shutdown()
        self.assertFalse(self.reader.is_connected)
        self.assertTrue(all(buffer.closed for buffer in self.buffers.values()))
        self.advance()
        self.assertNotEqual(self.reader.read_sample().session_id, previous)

    def test_read_failure_closes_all_pages_and_recovers_after_delay(self):
        self.reader.read_sample()
        self.buffers["acpmf_physics"].error = OSError("mapping gone")
        self.advance()
        self.assertIsNone(self.reader.read_sample())
        self.assertFalse(self.reader.is_connected)
        self.buffers["acpmf_physics"].error = None
        self.assertIsNone(self.reader.read_sample())
        self.advance(2)
        self.assertIsNotNone(self.reader.read_sample())

    def test_torn_bytes_bounded_retries_return_no_sample(self):
        class Changing(Buffer):
            def read(inner):
                self.physics.packetId += 1
                return super().read()

        self.buffers["acpmf_physics"] = Changing(self.physics)
        self.assertIsNone(self.reader.read_sample())
        self.assertEqual(self.buffers["acpmf_physics"].reads, 6)
        self.assertTrue(self.reader.is_connected)

    def test_page_size_mismatch_not_interpreted_as_other_game(self):
        self.buffers["acpmf_graphics"].value = b"short"
        self.assertIsNone(self.reader.read_sample())
        self.assertFalse(self.reader.is_connected)

    def test_readonly_mapping_uses_open_existing_and_read_access(self):
        class Function:
            def __init__(self, result):
                self.result = result
                self.calls = []

            def __call__(self, *args):
                self.calls.append(args)
                return self.result

        class API:
            OpenFileMappingW = Function(42)
            MapViewOfFile = Function(1000)
            UnmapViewOfFile = Function(True)
            CloseHandle = Function(True)

        with patch("ac_reader.ctypes.WinDLL", return_value=API, create=True), patch("ac_reader.os.name", "nt"):
            mapping = ReadOnlyACMapping("acpmf_static", 684)
            mapping.close()
        self.assertEqual(API.OpenFileMappingW.calls, [(0x0004, False, "acpmf_static")])
        self.assertEqual(API.MapViewOfFile.calls, [(42, 0x0004, 0, 0, 684)])
        self.assertEqual(API.CloseHandle.calls, [(42,)])

    def test_bad_reconnect_interval_rejected(self):
        for value in (-1, math.inf, math.nan):
            with self.assertRaises(ValueError):
                ACTelemetryReader(reconnect_interval_s=value)


if __name__ == "__main__":
    unittest.main()
