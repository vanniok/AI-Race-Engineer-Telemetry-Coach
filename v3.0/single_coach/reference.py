"""Reference validation and brake preview geometry for the single-driver coach."""
from bisect import bisect_left
from dataclasses import replace
from itertools import pairwise
from math import isfinite

from .model import Corner, Point, Reference, Settings, reached


def interpolate(left: Point, right: Point, position: float) -> Point:
    ratio = (position - left.progress) / (right.progress - left.progress)
    return Point(position, *(a + ratio * (b - a) for a, b in (
        (left.time, right.time), (left.speed, right.speed),
        (left.throttle, right.throttle), (left.brake, right.brake),
        (left.steering, right.steering))))


def sustained_runs(points, predicate, seconds):
    start = None
    for index, point in enumerate(points):
        if predicate(point):
            if start is None:
                start = index
        elif start is not None:
            if reached(points[index - 1].time - points[start].time, seconds):
                yield start, index - 1
            start = None
    if start is not None and reached(points[-1].time - points[start].time, seconds):
        yield start, len(points) - 1


def reference_for(reference: Reference, cfg: Settings) -> Reference | None:
    points = reference.points
    if (len(points) < 10 or abs(points[0].progress) > 1e-8 or abs(points[-1].progress - 1) > 1e-8
            or any(not all(isfinite(x) for x in (p.progress, p.time, p.speed, p.brake, p.throttle, p.steering))
                   or p.speed < 0 or not 0 <= p.brake <= 1 or not 0 <= p.throttle <= 1 for p in points)
            or any(not 0 < b.progress - a.progress <= .02 + 1e-8
                   or not 0 < b.time - a.time <= cfg.gap + 1e-8 for a, b in pairwise(points))):
        return None
    if reference.corners:
        if any(not 0 <= c.start < c.brake_point < c.finish <= 1 for c in reference.corners):
            return None
        if any(a.finish > b.start for a, b in pairwise(reference.corners)):
            return None
        return reference

    corners = []
    length = reference.length
    brakes = list(sustained_runs(points, lambda p: p.brake >= cfg.brake_threshold, cfg.brake_hold))
    for i, (first, last) in enumerate(brakes):
        onset = points[first]
        if first == 0 or (points[last].progress - onset.progress) * length < 10:
            continue
        end = brakes[i + 1][0] if i + 1 < len(brakes) else len(points)
        finish = next((p for p in points[last + 1:end]
                       if (p.progress - points[last].progress) * length >= 20
                       and p.brake < cfg.brake_threshold and p.throttle >= .35
                       and abs(p.steering) <= cfg.straight_steering), None)
        start = max(0, onset.progress - 80 / length)
        if (finish is None or finish.progress - start > 0.35
                or onset.speed - min(p.speed for p in points[first:end]
                                    if p.progress <= finish.progress) < cfg.speed_drop):
            continue
        if corners and start < corners[-1].finish:
            # Treat overlapping braking and turning windows as a combination.
            previous = corners.pop()
            corners.append(Corner(previous.start, finish.progress, previous.brake_point))
        else:
            corners.append(Corner(start, finish.progress, onset.progress))
    return replace(reference, corners=tuple(corners))


def segment(points, corner: Corner):
    start = bisect_left(points, corner.start, key=lambda p: p.progress)
    end = bisect_left(points, corner.finish, lo=start, key=lambda p: p.progress)
    if end == len(points):
        return ()
    left = points[start]
    right = points[end]
    if left.progress != corner.start:
        if start == 0:
            return ()
        left = interpolate(points[start - 1], left, corner.start)
    if right.progress != corner.finish:
        right = interpolate(points[end - 1], right, corner.finish)
    middle = points[start + int(points[start].progress == corner.start):end]
    return (left, *middle, right)


def has_continuous_segment(points, corner: Corner, cfg: Settings) -> bool:
    window = segment(points, corner)
    return len(window) >= 10 and all(0 < b.time - a.time <= cfg.gap + 1e-8
                                     for a, b in pairwise(window))
