# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
from __future__ import annotations

import dataclasses
import math
import unittest
from unittest.mock import patch

from telemetry_reader import TelemetryReader, TelemetrySample


class FakeSDK:
    def __init__(self) -> None:
        self.is_initialized = False
        self.is_connected = False
        self.session_info_update = 1
        self.start_ok = True
        self.start_calls = 0
        self.shutdown_calls = 0
        self.freeze_calls = 0
        self.unfreeze_calls = 0
        self.frozen = None
        self.fail_key = None
        self.advance_time = True
        self.data = {
            "Speed": 30.0, "RPM": 5200.0, "Throttle": 0.7, "Brake": 0.2,
            "SteeringWheelAngle": -0.4, "Gear": 3, "Lap": 4,
            "LapDistPct": 0.25, "TrackTempCrew": 32.0, "TrackTemp": 29.0,
            "AirTemp": 22.0, "SessionNum": 1, "SessionTime": 125.0,
            "OnPitRoad": False, "IsOnTrackCar": True, "IsReplayPlaying": False,
            "LapCompleted": 3, "LapLastLapTime": 89.5, "PlayerCarMyIncidentCount": 2,
            "WeekendInfo": {
                "TrackName": "test-track", "TrackConfigName": "Grand Prix",
                "TrackLength": "5.432 km", "SessionID": 123, "SubSessionID": 456,
            },
            "DriverInfo": {
                "DriverCarIdx": 7,
                "Drivers": [
                    {"CarIdx": 0, "CarPath": "wrong-car"},
                    {"CarIdx": 7, "CarPath": "player-car", "CarScreenName": "Player Car"},
                ],
            },
        }

    def __contains__(self, key):
        raise AssertionError("SDK membership tests are unsafe")

    def __getitem__(self, key):
        if not isinstance(key, str):
            raise AssertionError("Only explicit string keys may be read")
        if key == self.fail_key:
            raise RuntimeError("shared memory disappeared")
        if self.frozen is None:
            raise AssertionError("Telemetry must be read from a frozen snapshot")
        return self.frozen.get(key)

    def startup(self):
        self.start_calls += 1
        self.is_initialized = self.is_connected = self.start_ok
        return self.start_ok

    def shutdown(self):
        self.shutdown_calls += 1
        self.is_initialized = self.is_connected = False

    def freeze_var_buffer_latest(self):
        self.freeze_calls += 1
        self.frozen = dict(self.data)
        if self.advance_time:
            self.frozen["SessionTime"] += (self.freeze_calls - 1) / 60.0

    def unfreeze_var_buffer_latest(self):
        self.unfreeze_calls += 1
        self.frozen = None


class TelemetryReaderTests(unittest.TestCase):
    def setUp(self):
        self.sdk = FakeSDK()
        self.reader = TelemetryReader(self.sdk, reconnect_interval_s=0)
        self.addCleanup(self.reader.shutdown)

    def test_snapshot_units_metadata_and_status(self):
        sample = self.reader.read_sample()
        self.assertIsNotNone(sample)
        self.assertAlmostEqual(sample.speed_kmh, 108.0)
        self.assertEqual(sample.steering, -0.4)
        self.assertEqual(sample.track_temp_c, 32.0)
        self.assertEqual(sample.track_name, "test-track / Grand Prix")
        self.assertEqual(sample.car_model, "player-car")
        self.assertAlmostEqual(sample.track_length_m, 5432.0)
        self.assertTrue(sample.is_on_track)
        self.assertFalse(sample.on_pit_road)
        self.assertFalse(sample.is_replay)
        self.assertEqual(sample.lap_completed, 3)
        self.assertEqual(sample.last_lap_time, 89.5)
        self.assertEqual(sample.incident_count, 2)
        self.assertEqual(sample.session_time, 125.0)
        self.assertIsNone(sample.frame_tick)
        self.assertEqual(self.sdk.freeze_calls, self.sdk.unfreeze_calls)
        with self.assertRaises(dataclasses.FrozenInstanceError):
            sample.lap = 99
        self.assertFalse(hasattr(sample, "__dict__"))

    def test_required_missing_nan_and_infinite_signals_are_rejected(self):
        for key in ("Speed", "RPM", "Throttle", "Brake", "SteeringWheelAngle", "LapDistPct", "Gear", "Lap"):
            original = self.sdk.data[key]
            for bad in (None, math.nan, math.inf, -math.inf):
                with self.subTest(key=key, bad=bad):
                    self.sdk.data[key] = bad
                    self.assertIsNone(self.reader.read_sample())
                    self.assertEqual(self.sdk.freeze_calls, self.sdk.unfreeze_calls)
            self.sdk.data[key] = original

    def test_invalid_distance_and_lap_rejected(self):
        for key, bad in (("LapDistPct", -1), ("LapDistPct", 1.5), ("Lap", -1), ("Lap", 2.5), ("Speed", -3)):
            original = self.sdk.data[key]
            with self.subTest(key=key, bad=bad):
                self.sdk.data[key] = bad
                self.assertIsNone(self.reader.read_sample())
            self.sdk.data[key] = original

    def test_inputs_clamped_and_invalid_optional_temperature_falls_back(self):
        self.sdk.data.update(Throttle=1.2, Brake=-0.1, TrackTempCrew=math.nan, AirTemp=math.inf)
        sample = self.reader.read_sample()
        self.assertEqual(sample.throttle, 1)
        self.assertEqual(sample.brake, 0)
        self.assertEqual(sample.track_temp_c, 29)
        self.assertIsNone(sample.air_temp_c)

    def test_session_identity_stable_changes_for_session_and_reconnect(self):
        first = self.reader.read_sample()
        second = self.reader.read_sample()
        self.assertEqual(first.session_id, second.session_id)
        self.assertIn(":123:456:1", first.session_id)
        self.sdk.data["SessionNum"] = 2
        changed = self.reader.read_sample()
        self.assertNotEqual(first.session_id, changed.session_id)
        self.sdk.is_connected = False
        self.assertIsNone(self.reader.read_sample())
        reconnected = self.reader.read_sample()
        self.assertIsNotNone(reconnected)
        self.assertNotEqual(changed.session_id, reconnected.session_id)

    def test_metadata_refresh_distinguishes_configuration_and_player_car(self):
        first = self.reader.read_sample()
        self.sdk.data["WeekendInfo"] = dict(self.sdk.data["WeekendInfo"], TrackConfigName="Short", TrackLength="2300 m")
        self.sdk.data["DriverInfo"] = {"DriverCarIdx": 0, "Drivers": [{"CarIdx": 0, "CarScreenName": "New Car"}]}
        self.sdk.session_info_update += 1
        second = self.reader.read_sample()
        self.assertNotEqual(first.track_name, second.track_name)
        self.assertEqual(second.car_model, "New Car")
        self.assertEqual(second.track_length_m, 2300)

    def test_missing_metadata_never_records_unknown_track_or_car(self):
        self.sdk.data["DriverInfo"] = {"DriverCarIdx": 7, "Drivers": [{"CarIdx": 0, "CarPath": "other"}]}
        self.assertIsNone(self.reader.read_sample())

    def test_status_fields_and_on_track_fallback(self):
        self.sdk.data.update(OnPitRoad=True, IsReplayPlaying=True, IsOnTrack=True)
        del self.sdk.data["IsOnTrackCar"]
        sample = self.reader.read_sample()
        self.assertTrue(sample.on_pit_road)
        self.assertTrue(sample.is_replay)
        self.assertTrue(sample.is_on_track)
        del self.sdk.data["IsOnTrack"]
        self.assertFalse(self.reader.read_sample().is_on_track)

    def test_auto_connect_attempts_are_throttled(self):
        self.sdk.start_ok = False
        self.reader.reconnect_interval_s = 2
        with patch("telemetry_reader.time.monotonic", return_value=100.0):
            self.assertIsNone(self.reader.read_sample())
            self.assertIsNone(self.reader.read_sample())
            self.assertEqual(self.sdk.start_calls, 1)
        self.sdk.start_ok = True
        with patch("telemetry_reader.time.monotonic", return_value=102.1):
            self.assertIsNotNone(self.reader.read_sample())
        self.assertEqual(self.sdk.start_calls, 2)

    def test_sdk_errors_release_snapshot_and_do_not_escape(self):
        self.sdk.fail_key = "Speed"
        self.assertIsNone(self.reader.read_sample())
        self.assertEqual(self.sdk.freeze_calls, self.sdk.unfreeze_calls)
        self.assertFalse(self.reader.is_connected)
        self.sdk.fail_key = None
        self.assertIsNotNone(self.reader.read_sample())

    def test_missing_sdk_dependency_is_nonfatal_and_import_is_lazy(self):
        with patch("telemetry_reader.importlib.import_module", side_effect=ImportError("not installed")) as importer:
            reader = TelemetryReader()
            self.assertIsNone(reader.ir)
            importer.assert_not_called()
            self.assertIsNone(reader.read_sample())
            importer.assert_called_once_with("irsdk")
            self.assertFalse(reader.is_connected)
            reader.shutdown()

    def test_duplicate_session_time_is_skipped_before_signals_and_metadata(self):
        self.sdk.advance_time = False
        self.assertIsNotNone(self.reader.read_sample())
        self.sdk.fail_key = "Speed"
        self.assertIsNone(self.reader.read_sample())
        self.assertTrue(self.reader.is_connected)
        self.assertEqual(self.sdk.freeze_calls, self.sdk.unfreeze_calls)
        # A new session must still be visible even when its time matches.
        self.sdk.fail_key = None
        self.sdk.data["SessionNum"] += 1
        self.assertIsNotNone(self.reader.read_sample())

    def test_valid_metadata_is_cached_until_sdk_version_changes(self):
        self.assertIsNotNone(self.reader.read_sample())
        self.sdk.fail_key = "WeekendInfo"
        with patch("telemetry_reader.time.monotonic", return_value=1e12):
            self.assertIsNotNone(self.reader.read_sample())
        self.assertTrue(self.reader.is_connected)

    def test_snapshot_release_failure_drops_sample_and_disconnects(self):
        with patch.object(self.sdk, "unfreeze_var_buffer_latest", side_effect=RuntimeError("release failed")):
            self.assertIsNone(self.reader.read_sample())
        self.assertFalse(self.reader.is_connected)

    def test_invalidated_metadata_does_not_reuse_old_car_or_track(self):
        self.assertIsNotNone(self.reader.read_sample())
        self.sdk.data["WeekendInfo"] = None
        self.sdk.session_info_update += 1
        self.assertIsNone(self.reader.read_sample())

    def test_invalid_reconnect_interval_rejected(self):
        for interval in (-1, math.inf, math.nan):
            with self.subTest(interval=interval), self.assertRaises(ValueError):
                TelemetryReader(self.sdk, reconnect_interval_s=interval)


if __name__ == "__main__":
    unittest.main()
