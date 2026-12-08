"""Frozen 3.0 assertions for functions consumed by the integrated review."""
from dataclasses import asdict, replace
import math
from unittest import TestCase
from unittest.mock import Mock, patch

from advanced_review.analysis import compare_corner, prepare_corners, resample_window
from advanced_review.model import Sample
from advanced_review.native_drawing import lane_point
from advanced_review.replay import Replay


def sample(p, t=None, *, brake=None, offset=0):
    angle = p * math.tau
    turning = .21 <= p < .27 or .61 <= p < .67
    if brake is None:
        brake = .7 if .21 <= p < .23 or .61 <= p < .63 else 0.
    return Sample(30 * p if t is None else t, p, 75 if turning else 110,
                  .35 if turning else 1., brake, .2 if turning else .01,
                  (100 + offset) * math.sin(angle), 0., (100 + offset) * math.cos(angle), angle)


def lap(slower=0., *, previous_brake=False, no_brake=False):
    result = []
    for i in range(301):
        p = i / 300
        loss = slower * min(1., max(0., (p - .21) / .06))
        brake = None
        if previous_brake:
            brake = .7 if .48 <= p < .51 or .21 <= p < .23 else 0.
        elif no_brake:
            brake = 0.
        result.append(sample(p, 30 * p + loss, brake=brake, offset=3 if slower else 0))
    return result


class ReviewBaseline(TestCase):
    def test_corner_intervals_reject_pit_gap_and_reset(self):
        source = lap()
        corners = prepare_corners(source)
        self.assertEqual(len(corners), 2)
        corner = corners[0]
        self.assertAlmostEqual(source[corner.start_index].p, corner.start)
        self.assertAlmostEqual(source[corner.end_index].p, corner.end)
        self.assertAlmostEqual(compare_corner(source, lap(.6), corner)["loss"], .6)
        def middle(s):
            return .22 < s.p < .25

        variants = (
            [s for s in source if not middle(s)],
            [replace(s, pit=True) if middle(s) else s for s in source],
            [replace(s, z=s.z + 200) if middle(s) else s for s in source],
        )
        for samples in variants:
            self.assertIsNone(compare_corner(source, samples, corner)["loss"])

    def test_resample_high_rate_preserves_endpoints_and_wraps_heading(self):
        points = [replace(sample(i / 100, i / 100), heading=3.13 if i < 2 else -3.13) for i in range(101)]
        reduced = resample_window(points)
        self.assertEqual(len(reduced), 31)
        self.assertEqual((reduced[0], reduced[-1]), (points[0], points[-1]))
        wrapped = resample_window([replace(points[i], heading=3.13 if i < 4 else -3.13) for i in range(9)])
        self.assertGreater(abs(wrapped[1].heading), 3.)
        self.assertAlmostEqual(wrapped[1].t, 1 / 30)

    def test_replay_sync_uses_original_corner_for_accumulated_loss(self):
        reference = [asdict(s) for s in lap()]
        customer = [asdict(s) for s in lap(.6)]
        clip = Replay(dict(reference=reference, customer=customer), delta_start=.23)
        a, b, offset = clip.read("position", .2)
        self.assertEqual(a.p, b.p)
        self.assertEqual(offset, 0.)
        a, b, _ = clip.read("time", 7.5)
        self.assertGreater(a.p, b.p)
        self.assertAlmostEqual(clip.read("time", clip.max_time)[2], .4)
        self.assertAlmostEqual(clip.read("position", 1.)[2], .4)

    def test_lane_offsets_follow_heading_and_car_nose_meets_marker(self):
        anchor = (130., 100.)
        for rotation in (0, 90):
            for heading in (0., 1.3, -2.1):
                angle = math.radians(round(rotation - math.degrees(heading)))
                dx, dy = math.sin(angle), math.cos(angle)
                for side, nose in ((0, 21 * 1.16), (1, 21.)):
                    marker = lane_point(anchor, heading, rotation, side)
                    centre = lane_point(anchor, heading, rotation, side, nose)
                    self.assertAlmostEqual(centre[0] + nose * dx, marker[0])
                    self.assertAlmostEqual(centre[1] + nose * dy, marker[1])
                    self.assertAlmostEqual((marker[0] - anchor[0]) * dy - (marker[1] - anchor[1]) * dx,
                                           16 if side == 0 else -16)
        self.assertEqual(lane_point(anchor, None, 0, 1), anchor)

    def test_sixty_refresh_schedule_and_all_five_rates(self):
        from advanced_review import window as desktop
        Desktop = desktop.ReviewWindow

        self.assertEqual(desktop.REPLAY_FPS, 60)
        points = [asdict(replace(sample(i / 30, i / 30), gas=i / 30, brake=1 - i / 30))
                  for i in range(31)]
        clip = Replay({"reference": points, "customer": points})
        for mode in ("position", "time"):
            for index, rate in enumerate((.05, .1, .25, .5, 1.)):
                with self.subTest(mode=mode, rate=rate):
                    desk = Desktop.__new__(Desktop)
                    desk.root, desk.rate, desk.play_button = Mock(), Mock(), Mock()
                    desk.replay, desk.mode, desk.value, desk.animation = clip, mode, 0., None
                    desk.timer_resolution = None
                    desk.rate.current.return_value = index
                    now = 0.
                    drawn = []

                    def draw():
                        nonlocal now
                        drawn.append((now, clip.read(mode, desk.value)[0]))
                        now += .003

                    desk._draw_cursor = draw
                    with patch.object(desktop, "monotonic", side_effect=lambda: now):
                        desk.toggle_play()
                        try:
                            for _ in range(60):
                                delay, tick = desk.root.after.call_args.args
                                now += delay / 1000
                                tick()
                            now += .12
                            tick()
                        finally:
                            desk.pause()
                    self.assertAlmostEqual(drawn[59][0], 59 / 60, delta=.0011)
                    for seconds, s in drawn:
                        self.assertAlmostEqual(s.gas, min(seconds * rate, 1.))
                        self.assertAlmostEqual(s.brake, 1 - min(seconds * rate, 1.))
