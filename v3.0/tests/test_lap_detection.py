# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
from __future__ import annotations

from dataclasses import replace
import unittest

from main import LapDetector, demo_samples, is_lap_transition


class LapTransitionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        samples = list(demo_samples(laps=1, points_per_lap=1000))
        cls.before = samples[499]
        cls.after = samples[500]

    def test_distance_wrap_is_authoritative_even_if_lap_increment_is_delayed(self):
        self.assertTrue(is_lap_transition(self.before, self.after))
        self.assertTrue(is_lap_transition(self.before, replace(self.after, lap=self.before.lap)))

    def test_lap_change_without_distance_wrap_is_not_transition(self):
        self.assertFalse(is_lap_transition(self.before, replace(self.after, lap_dist_pct=0.999)))

    def test_invalid_driver_states_and_session_changes_are_not_transitions(self):
        for changes in (
            {"on_pit_road": True}, {"is_on_track": False}, {"is_replay": True},
            {"session_id": "another-session"}, {"lap": self.before.lap - 1},
            {"lap": self.before.lap + 2},
        ):
            with self.subTest(changes=changes):
                self.assertFalse(is_lap_transition(self.before, replace(self.after, **changes)))


class LapDetectorTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.samples = tuple(demo_samples(laps=3, points_per_lap=1000))
        # Demo starts with 500 samples of lap 0, then 1000 samples per lap.
        cls.lap_one_mid = 1000
        cls.lap_two_start = 1500

    @staticmethod
    def collect(samples, detector=None, *, finish=True):
        detector = detector or LapDetector()
        completed = []
        for sample in samples:
            completed.extend(detector.feed(sample))
        if finish:
            completed.extend(detector.finish())
        return completed

    def test_startup_partial_lap_discarded_then_three_full_laps_recorded(self):
        laps = self.collect(self.samples)
        self.assertEqual([lap.lap_number for lap in laps], [1, 2, 3])
        self.assertEqual(len(laps), 3)
        for lap, duration in zip(laps, (90, 94, 94)):
            self.assertAlmostEqual(lap.lap_time, duration, places=6)
            self.assertEqual(lap.points[0]["distance_pct"], 0)
            self.assertEqual(lap.points[-1]["distance_pct"], 1)
            self.assertAlmostEqual(lap.points[0]["elapsed_time"], 0, places=6)
            self.assertAlmostEqual(lap.points[-1]["elapsed_time"], lap.lap_time, places=6)
            self.assertGreaterEqual(len(lap.points), 200)

    def test_finish_does_not_save_current_partial_lap(self):
        detector = LapDetector()
        self.assertEqual(self.collect(self.samples[:1200], detector), [])
        self.assertFalse(detector.recording)
        self.assertEqual(detector.finish(), [])

    def test_finish_flushes_completed_pending_lap_without_waiting(self):
        detector = LapDetector()
        completed = self.collect(self.samples[:1501], detector, finish=False)
        self.assertEqual(completed, [])
        completed = detector.finish()
        self.assertEqual([lap.lap_number for lap in completed], [1])
        self.assertEqual(completed[0].lap_time_source, "measured")
        self.assertEqual(detector.finish(), [])

    def test_delayed_lap_counter_increment_does_not_double_count(self):
        delayed = []
        for sample in self.samples:
            if sample.lap >= 1 and sample.lap_dist_pct < 0.004:
                sample = replace(sample, lap=sample.lap - 1)
            delayed.append(sample)
        laps = self.collect(delayed)
        self.assertEqual([lap.lap_number for lap in laps], [1, 2, 3])

    def test_counter_increment_without_wrap_does_not_finish_a_lap(self):
        detector = LapDetector()
        for sample in self.samples[:900]:
            self.assertEqual(detector.feed(sample), [])
        token = detector.lap_token
        current = replace(self.samples[900], lap=self.samples[900].lap + 1)
        self.assertEqual(detector.feed(current), [])
        self.assertEqual(detector.lap_token, token)
        self.assertTrue(detector.recording)
        self.assertEqual(detector.finish(), [])

    def test_pit_replay_and_out_of_car_interrupt_current_lap(self):
        for changes in ({"on_pit_road": True}, {"is_replay": True}, {"is_on_track": False}):
            with self.subTest(changes=changes):
                stream = list(self.samples)
                stream[self.lap_one_mid] = replace(stream[self.lap_one_mid], **changes)
                laps = self.collect(stream)
                self.assertEqual([lap.lap_number for lap in laps], [2, 3])

    def test_disconnect_discards_current_lap_and_waits_for_new_crossing(self):
        detector = LapDetector()
        completed = []
        for index, sample in enumerate(self.samples):
            if index == self.lap_one_mid:
                detector.disconnect()
            completed.extend(detector.feed(sample))
        completed.extend(detector.finish())
        self.assertEqual([lap.lap_number for lap in completed], [2, 3])

    def test_session_track_and_car_changes_discard_current_lap(self):
        for changes in ({"session_id": "new-session"}, {"track_name": "new-config"}, {"car_model": "new-car"}):
            with self.subTest(changes=changes):
                stream = [replace(sample, **changes) if index >= self.lap_one_mid else sample
                          for index, sample in enumerate(self.samples)]
                self.assertEqual([lap.lap_number for lap in self.collect(stream)], [2, 3])

    def test_reverse_teleport_and_counter_reset_discard_current_lap(self):
        for changes in ({"lap_dist_pct": 0.40}, {"lap_dist_pct": 0.9}, {"lap": 0}, {"lap": 5}):
            with self.subTest(changes=changes):
                stream = list(self.samples)
                stream[self.lap_one_mid] = replace(stream[self.lap_one_mid], **changes)
                self.assertEqual([lap.lap_number for lap in self.collect(stream)], [2, 3])

    def test_gap_or_time_reversal_discards_current_lap(self):
        for offset in (1.0, -1.0):
            with self.subTest(offset=offset):
                stream = [replace(sample, monotonic_time=sample.monotonic_time + offset,
                                  session_time=sample.session_time + offset)
                          if index >= self.lap_one_mid else sample
                          for index, sample in enumerate(self.samples)]
                self.assertEqual([lap.lap_number for lap in self.collect(stream)], [2, 3])

    def test_incident_count_change_discards_current_lap(self):
        stream = [replace(sample, incident_count=int(index >= self.lap_one_mid))
                  for index, sample in enumerate(self.samples)]
        self.assertEqual([lap.lap_number for lap in self.collect(stream)], [2, 3])

    def test_duplicate_frames_do_not_add_points_or_crossings(self):
        expected = self.collect(self.samples)
        stream = [copy for sample in self.samples for copy in (sample, sample)]
        actual = self.collect(stream)
        self.assertEqual([lap.lap_number for lap in actual], [1, 2, 3])
        self.assertEqual([len(lap.points) for lap in actual], [len(lap.points) for lap in expected])
        self.assertEqual([lap.lap_time for lap in actual], [lap.lap_time for lap in expected])

    def test_official_time_can_arrive_half_a_second_after_crossing(self):
        stream = []
        for index, sample in enumerate(self.samples[:1520]):
            updated = index >= self.lap_two_start + 6
            stream.append(replace(sample, last_lap_time=90.0 if updated else 88.0,
                                  lap_completed=1 if updated else 0))
        laps = self.collect(stream)
        self.assertEqual(len(laps), 1)
        self.assertEqual(laps[0].lap_time_source, "official")
        self.assertAlmostEqual(laps[0].lap_time, 90.0)

    def test_unchanged_official_time_uses_measured_fallback(self):
        stream = [replace(sample, last_lap_time=90.0) for sample in self.samples[:1520]]
        laps = self.collect(stream)
        self.assertEqual(len(laps), 1)
        self.assertEqual(laps[0].lap_time_source, "measured")
        self.assertAlmostEqual(laps[0].lap_time, 90.0, places=6)

    def test_unrelated_or_invalid_official_time_is_not_bound_to_lap(self):
        for official, completed in ((89.0, 1), (90.0, 0), (float("nan"), 1), (0.0, 1)):
            with self.subTest(official=official, completed=completed):
                stream = [replace(sample, last_lap_time=official if index >= 1500 else 88.0,
                                  lap_completed=completed if index >= 1500 else 0)
                          for index, sample in enumerate(self.samples[:1520])]
                laps = self.collect(stream)
                self.assertEqual(len(laps), 1)
                self.assertEqual(laps[0].lap_time_source, "measured")

    def test_exact_finish_and_start_endpoints_do_not_divide_by_zero(self):
        stream = [replace(sample, lap_dist_pct=1.0) if sample.lap_dist_pct == 0.999 else sample
                  for sample in self.samples]
        laps = self.collect(stream)
        self.assertEqual([lap.lap_number for lap in laps], [1, 2, 3])
        for lap in laps:
            self.assertEqual(lap.points[0]["distance_pct"], 0)
            self.assertEqual(lap.points[-1]["distance_pct"], 1)

    def test_missing_session_clock_uses_monotonic_time(self):
        laps = self.collect(replace(sample, session_time=None) for sample in self.samples)
        self.assertEqual([lap.lap_number for lap in laps], [1, 2, 3])
        for lap, duration in zip(laps, (90, 94, 94)):
            self.assertAlmostEqual(lap.lap_time, duration, places=6)

    def test_memory_cap_abandons_oversized_laps(self):
        detector = LapDetector(max_points=250)
        completed = self.collect(self.samples, detector)
        self.assertEqual(completed, [])
        self.assertFalse(detector.recording)


if __name__ == "__main__":
    unittest.main()
