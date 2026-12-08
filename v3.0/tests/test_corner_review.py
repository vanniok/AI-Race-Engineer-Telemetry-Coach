# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
"""Completed-lap analysis with explicit synthetic distance/time/input traces."""
from copy import deepcopy
import json
import math
import unittest

import numpy as np

from corner_review import review_lap


def make_lap(count=1001, *, centers=(.25, .65), time_offset=0.0,
             time_scale=1.0, delays=(), brake_shift=0.0, release_shift=0.0,
             throttle_shift=0.0, speed_offset=0.0):
    result = []
    for distance in np.linspace(0, 1, count):
        elapsed = time_offset + 100 * distance * time_scale
        for left, right, delay in delays:
            elapsed += delay * max(0, min(1, (distance - left) / (right - left)))
        speed, brake, throttle, steering = 200.0 + speed_offset, 0.0, 1.0, 0.0
        for center in centers:
            relative = (distance - center + .5) % 1 - .5
            speed -= 100 * max(0, 1 - abs(relative) / .08)
            if -.07 + brake_shift <= relative <= -.01 + release_shift:
                brake = .55
            if -.07 <= relative <= .05 + throttle_shift:
                throttle = .4
            if abs(relative) <= .07:
                steering = .2 * (1 if center < .5 else -1)
        result.append({"distance_pct": float(distance), "elapsed_time": float(elapsed),
                       "speed": speed, "brake": brake, "throttle": throttle,
                       "steering": steering})
    return result


TWO_WINDOWS = [{"name": "第一组合弯", "start_pct": .14, "end_pct": .36},
               {"name": "第二弯", "start_pct": .54, "end_pct": .76}]


class CornerReviewTests(unittest.TestCase):
    def test_same_distance_elapsed_time_localizes_loss_without_uniform_grid(self):
        reference = make_lap()
        current = make_lap(2001, delays=((.15, .35, 1.75), (.55, .75, .5)))
        report = review_lap(current, reference, corners=TWO_WINDOWS)
        self.assertEqual(report["method"], "manual_windows")
        self.assertAlmostEqual(report["corners"][0]["loss_s"], 1.75)
        self.assertAlmostEqual(report["corners"][1]["loss_s"], .5)
        self.assertAlmostEqual(report["lap_time_delta_s"], 2.25)
        self.assertAlmostEqual(report["covered_loss_s"], 2.25)
        self.assertEqual(len(report["focus"]), 2)
        self.assertEqual(report["focus"][0]["corner_name"], "第一组合弯")
        self.assertIn("相关性", report["warnings"][0])
        json.dumps(report, allow_nan=False)

    def test_brake_release_minimum_and_throttle_deltas_are_current_minus_reference(self):
        reference = make_lap(2001)
        current = make_lap(2001, brake_shift=-.01, release_shift=.02,
                           throttle_shift=.02, speed_offset=-12,
                           delays=((.15, .35, 1.0),))
        report = review_lap(current, reference, corners=TWO_WINDOWS, track_length_m=2000)
        metrics = report["corners"][0]["metrics"]
        self.assertAlmostEqual(metrics["brake_start"]["delta_pct"], -.01, delta=.001)
        self.assertAlmostEqual(metrics["brake_start"]["delta_m"], -20, delta=2)
        self.assertAlmostEqual(metrics["brake_release"]["delta_pct"], .02, delta=.001)
        self.assertAlmostEqual(metrics["throttle_recovery"]["delta_pct"], .02, delta=.001)
        self.assertAlmostEqual(metrics["min_speed"]["delta_kmh"], -12)
        self.assertEqual(report["focus"][0]["metric"], "throttle_recovery")
        self.assertNotIn("晚刹", report["focus"][0]["message"])

    def test_no_length_does_not_invent_meter_precision(self):
        report = review_lap(make_lap(), make_lap(), corners=TWO_WINDOWS)
        metric = report["corners"][0]["metrics"]["brake_start"]
        self.assertEqual(metric["delta_pct"], 0)
        self.assertIsNone(metric["delta_m"])
        self.assertIsNone(report["track_length_m"])

    def test_sampling_density_changes_do_not_become_fixed_grid_brake_positions(self):
        fine = make_lap(4001)
        coarse = make_lap(501)
        report = review_lap(coarse, fine, corners=TWO_WINDOWS)
        for corner in report["corners"]:
            self.assertAlmostEqual(corner["loss_s"], 0)
            self.assertLess(abs(corner["metrics"]["brake_start"]["delta_pct"]), .003)
            self.assertLess(abs(corner["metrics"]["throttle_recovery"]["delta_pct"]), .003)

    def test_unknown_braking_and_full_throttle_events_are_none_not_zero(self):
        lap = make_lap()
        for point in lap:
            point["brake"] = 0.0
            point["throttle"] = .5
        metrics = review_lap(lap, lap, corners=TWO_WINDOWS)["corners"][0]["metrics"]
        for name in ("brake_start", "brake_release", "throttle_recovery"):
            self.assertIsNone(metrics[name]["current"])
            self.assertIsNone(metrics[name]["reference"])
            self.assertIsNone(metrics[name]["delta_pct"])
            self.assertTrue(metrics[name]["note"])
        self.assertIsNotNone(metrics["min_speed"]["current"])

    def test_already_full_throttle_does_not_invent_recovery_at_window_start(self):
        lap = make_lap()
        for point in lap:
            point["throttle"] = 1.0
        metric = review_lap(lap, lap, corners=TWO_WINDOWS)["corners"][0]["metrics"]["throttle_recovery"]
        self.assertIsNone(metric["current"])
        self.assertIn("未观察到", metric["note"])

    def test_single_sample_input_noise_does_not_become_sustained_braking(self):
        lap = make_lap(1001, centers=())
        lap[200]["brake"] = .8
        lap[280]["throttle"] = .2
        metrics = review_lap(lap, lap, corners=[TWO_WINDOWS[0]])["corners"][0]["metrics"]
        self.assertIsNone(metrics["brake_start"]["current"])
        self.assertIsNone(metrics["brake_release"]["current"])

    def test_window_start_in_braking_does_not_claim_observed_brake_onset(self):
        lap = make_lap()
        window = [{"name": "窄范围", "start_pct": .2, "end_pct": .34}]
        metrics = review_lap(lap, lap, corners=window)["corners"][0]["metrics"]
        self.assertIsNone(metrics["brake_start"]["current"])
        self.assertIn("起点已在制动", metrics["brake_start"]["note"])
        self.assertIsNotNone(metrics["brake_release"]["current"])

    def test_short_window_does_not_claim_release_not_observed_after_threshold(self):
        lap = make_lap()
        window = [{"name": "窄范围", "start_pct": .14, "end_pct": .24}]
        metrics = review_lap(lap, lap, corners=window)["corners"][0]["metrics"]
        self.assertIsNotNone(metrics["brake_start"]["current"])
        self.assertIsNone(metrics["brake_release"]["current"])
        self.assertIn("未观察到持续", metrics["brake_release"]["note"])

    def test_manual_finish_crossing_uses_unwrapped_distance_and_time(self):
        reference = make_lap(2001, centers=(.99,))
        current = make_lap(2001, centers=(.99,), time_scale=1.02,
                           brake_shift=.02, release_shift=.02, throttle_shift=.02)
        windows = [{"name": "跨线组合弯", "start_pct": .88, "end_pct": .12}]
        corner = review_lap(current, reference, corners=windows, track_length_m=3000)["corners"][0]
        self.assertTrue(corner["wraps_finish"])
        self.assertAlmostEqual(corner["end_pct"], .12)
        self.assertAlmostEqual(corner["reference_time_s"], 24)
        self.assertAlmostEqual(corner["current_time_s"], 24.48)
        self.assertAlmostEqual(corner["loss_s"], .48)
        throttle = corner["metrics"]["throttle_recovery"]
        self.assertAlmostEqual(throttle["delta_pct"], .02, delta=.001)
        self.assertAlmostEqual(throttle["delta_m"], 60, delta=3)
        self.assertLess(throttle["current"]["distance_pct"], .1)
        self.assertGreater(throttle["current"]["unwrapped_distance_pct"], 1)

    def test_automatic_sections_group_nearby_actions_and_do_not_claim_official_turn_numbers(self):
        lap = make_lap(2001, centers=(.25, .28, .65))
        report = review_lap(lap, lap)
        self.assertEqual(report["method"], "automatic_activity_windows")
        self.assertEqual(len(report["corners"]), 2)
        self.assertEqual([corner["name"] for corner in report["corners"]],
                         ["自动弯段 1", "自动弯段 2"])
        self.assertEqual(report["focus"], [])
        self.assertGreater(report["corners"][0]["end_pct"], .35)

    def test_automatic_finish_section_is_one_nonduplicated_wrapping_window(self):
        lap = make_lap(2001, centers=(.99,))
        report = review_lap(lap, lap)
        self.assertEqual(len(report["corners"]), 1)
        self.assertTrue(report["corners"][0]["wraps_finish"])
        self.assertAlmostEqual(report["covered_loss_s"], 0)

    def test_no_automatic_activity_returns_explanation_instead_of_fake_corner(self):
        lap = make_lap(centers=())
        report = review_lap(lap, lap)
        self.assertEqual(report["corners"], [])
        self.assertEqual(report["focus"], [])
        self.assertTrue(any("没有识别" in warning for warning in report["warnings"]))

    def test_persistent_steering_does_not_call_almost_entire_lap_a_corner(self):
        lap = make_lap(centers=())
        for point in lap:
            point["steering"] = .2
        report = review_lap(lap, lap)
        self.assertEqual(report["corners"], [])
        self.assertTrue(any("无法可靠拆分" in warning for warning in report["warnings"]))

    def test_multiple_brake_pulses_in_composite_are_explained(self):
        lap = make_lap(centers=(.24,))
        for point in lap:
            if .27 <= point["distance_pct"] <= .29:
                point["brake"] = .4
        metrics = review_lap(lap, lap, corners=[TWO_WINDOWS[0]])["corners"][0]["metrics"]
        self.assertIn("首次", metrics["brake_start"]["note"])
        self.assertIn("末次", metrics["brake_release"]["note"])
        self.assertGreater(metrics["brake_release"]["current"]["distance_pct"], .29)

    def test_faster_lap_and_trivial_losses_do_not_become_training_targets(self):
        reference = make_lap()
        faster = make_lap(time_scale=.98)
        report = review_lap(faster, reference, corners=TWO_WINDOWS)
        self.assertLess(report["lap_time_delta_s"], 0)
        self.assertEqual(report["focus"], [])
        report = review_lap(make_lap(time_scale=1.001), reference, corners=TWO_WINDOWS)
        self.assertEqual(report["focus"], [])

    def test_only_two_largest_loss_targets_are_selected(self):
        windows = [{"name": "A", "start_pct": .1, "end_pct": .3},
                   {"name": "B", "start_pct": .4, "end_pct": .6},
                   {"name": "C", "start_pct": .7, "end_pct": .9}]
        current = make_lap(delays=((.1, .3, .3), (.4, .6, .8), (.7, .9, .5)))
        report = review_lap(current, make_lap(), corners=windows)
        self.assertEqual([focus["corner_name"] for focus in report["focus"]], ["B", "C"])

    def test_time_origin_offsets_do_not_change_segment_comparisons(self):
        current = make_lap(time_offset=123.4)
        report = review_lap(current, make_lap(time_offset=5000), corners=TWO_WINDOWS)
        for corner in report["corners"]:
            self.assertAlmostEqual(corner["loss_s"], 0)

    def test_exact_repeated_position_time_is_collapsed_without_mutating_inputs(self):
        lap = make_lap()
        lap.insert(200, deepcopy(lap[200]))
        original = deepcopy(lap)
        report = review_lap(lap, make_lap(), corners=TWO_WINDOWS)
        self.assertAlmostEqual(report["corners"][0]["loss_s"], 0)
        self.assertEqual(lap, original)

    def test_partial_boundary_coverage_skips_only_uncovered_windows(self):
        lap = make_lap()[10:-10]
        windows = [TWO_WINDOWS[0], {"name": "跨线", "start_pct": .9, "end_pct": .1}]
        report = review_lap(lap, make_lap(), corners=windows)
        self.assertEqual(len(report["corners"]), 1)
        self.assertIsNone(report["lap_time_delta_s"])
        self.assertTrue(any("跨线" in warning and "跳过" in warning for warning in report["warnings"]))

    def test_missing_time_is_rejected_instead_of_speed_based_estimate(self):
        lap = make_lap()
        del lap[200]["elapsed_time"]
        with self.assertRaisesRegex(ValueError, "缺少.*时间"):
            review_lap(lap, make_lap())

    def test_time_and_distance_backtracking_and_ambiguous_duplicates_are_rejected(self):
        for field, value in (("elapsed_time", 1.0), ("distance_pct", .001),
                             ("elapsed_time", 19.9), ("distance_pct", .199)):
            with self.subTest(field=field, value=value):
                lap = make_lap()
                lap[200][field] = value
                with self.assertRaises(ValueError):
                    review_lap(lap, make_lap())

    def test_nonfinite_range_errors_and_large_gaps_are_rejected(self):
        for field, value in (("speed", math.nan), ("elapsed_time", math.inf),
                             ("steering", -math.inf), ("brake", 1.2),
                             ("throttle", -.1), ("distance_pct", 1.2),
                             ("speed", -1), ("brake", True)):
            with self.subTest(field=field, value=value):
                lap = make_lap()
                lap[100][field] = value
                with self.assertRaises(ValueError):
                    review_lap(lap, make_lap())
        lap = make_lap()
        del lap[200:250]
        with self.assertRaisesRegex(ValueError, "缺口"):
            review_lap(lap, make_lap())
        with self.assertRaises(ValueError):
            review_lap(make_lap(60001), make_lap())

    def test_manual_windows_reject_overlap_duplicate_names_invalid_and_entire_lap(self):
        bad_windows = [
            [{"name": "A", "start_pct": .1, "end_pct": .3},
             {"name": "B", "start_pct": .2, "end_pct": .4}],
            [{"name": "A", "start_pct": .9, "end_pct": .1},
             {"name": "B", "start_pct": .05, "end_pct": .2}],
            [{"name": "A", "start_pct": .1, "end_pct": .2},
             {"name": "A", "start_pct": .3, "end_pct": .4}],
            [{"name": "A", "start_pct": .1, "end_pct": .1}],
            [{"name": "A", "start_pct": 0, "end_pct": 1}],
            [{"name": "A", "start_pct": math.nan, "end_pct": .3}],
            [{"name": "A", "start_pct": -.1, "end_pct": .3}],
            [{"name": "A", "start_pct": .3, "end_pct": 1.3}],
        ]
        for corners in bad_windows:
            with self.subTest(corners=corners), self.assertRaises(ValueError):
                review_lap(make_lap(), make_lap(), corners=corners)

    def test_touching_manual_windows_are_not_overlapping(self):
        windows = [{"name": "A", "start_pct": .1, "end_pct": .3},
                   {"name": "B", "start_pct": .3, "end_pct": .5}]
        self.assertEqual(len(review_lap(make_lap(), make_lap(), corners=windows)["corners"]), 2)

    def test_invalid_track_length_is_rejected(self):
        for length in (-1, 0, math.nan, math.inf, True):
            with self.subTest(length=length), self.assertRaises(ValueError):
                review_lap(make_lap(), make_lap(), track_length_m=length)


if __name__ == "__main__":
    unittest.main()
