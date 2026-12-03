# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
import unittest

import numpy as np
import pandas as pd

from alignment import align_lap, compute_spatial_deltas, interpolate_profile_at


def make_lap(speeds=(100.0, 120.0, 100.0)):
    return [
        {"distance_pct": distance, "speed": speed, "throttle": throttle,
         "brake": brake, "steering": steering}
        for distance, speed, throttle, brake, steering in zip(
            (0.0, 0.5, 1.0), speeds, (0.5, 0.8, 0.6), (0.0, 0.0, 0.1), (0.0, 0.2, 0.0))
    ]


class AlignmentTests(unittest.TestCase):
    def test_uniform_grid_interpolates_same_location(self):
        result = align_lap(make_lap(), n_points=5)
        np.testing.assert_allclose(result.distance_pct, [0, .25, .5, .75, 1])
        np.testing.assert_allclose(result.speed, [100, 110, 120, 110, 100])
        self.assertAlmostEqual(result.iloc[1].steering, .1)

    def test_sorts_averages_duplicate_distances_and_leaves_input_unchanged(self):
        lap = make_lap()
        lap.append({**lap[1], "speed": 140})
        frame = pd.DataFrame(reversed(lap))
        original = frame.copy(deep=True)
        result = align_lap(frame, 3)
        self.assertAlmostEqual(result.iloc[1].speed, 130)
        pd.testing.assert_frame_equal(frame, original)

    def test_delta_sign_is_current_minus_benchmark(self):
        current = make_lap((90, 105, 90))
        current[1]["brake"] = .4
        current[1]["throttle"] = .4
        current[1]["steering"] = .3
        result = compute_spatial_deltas(current, make_lap(), 3)
        self.assertEqual(result.iloc[1].speed_delta, -15)
        self.assertAlmostEqual(result.iloc[1].brake_delta, .4)
        self.assertAlmostEqual(result.iloc[1].throttle_delta, -.4)
        self.assertAlmostEqual(result.iloc[1].steering_delta, .1)

    def test_interpolates_live_reference_between_grid_points(self):
        profile = align_lap(make_lap(), 3)
        values = interpolate_profile_at(profile, .25)
        self.assertEqual(values["speed"], 110)
        self.assertAlmostEqual(values["throttle"], .65)
        self.assertEqual(interpolate_profile_at(profile, 1)["speed"], 100)

    def test_small_boundary_sampling_gap_is_supported(self):
        lap = make_lap()
        lap[0]["distance_pct"] = .005
        lap[-1]["distance_pct"] = .995
        self.assertEqual(len(align_lap(lap)), 1000)

    def test_missing_columns_and_incomplete_laps_rejected(self):
        with self.assertRaises(ValueError):
            align_lap([{"distance_pct": 0}])
        with self.assertRaisesRegex(ValueError, "Incomplete"):
            align_lap(make_lap()[1:])
        with self.assertRaises(ValueError):
            align_lap([])
        with self.assertRaises(ValueError):
            align_lap([make_lap()[0]] * 2)

    def test_nonfinite_out_of_range_and_invalid_grid_rejected(self):
        for key, value in (("speed", float("nan")), ("steering", float("inf")),
                           ("brake", 1.1), ("throttle", -.1), ("distance_pct", 1.01),
                           ("speed", -1)):
            with self.subTest(key=key, value=value):
                lap = make_lap()
                lap[1][key] = value
                with self.assertRaises(ValueError):
                    align_lap(lap)
        for invalid in (0, 1, 2.5, True):
            with self.assertRaises(ValueError):
                align_lap(make_lap(), invalid)

    def test_live_interpolation_rejects_bad_profile_or_distance(self):
        profile = align_lap(make_lap(), 3)
        for distance in (float("nan"), float("inf"), -.1, 1.1, None):
            with self.assertRaises(ValueError):
                interpolate_profile_at(profile, distance)
        with self.assertRaises(ValueError):
            interpolate_profile_at(profile.iloc[::-1], .5)
        with self.assertRaises(ValueError):
            interpolate_profile_at(profile.drop(columns="speed"), .5)


if __name__ == "__main__":
    unittest.main()
