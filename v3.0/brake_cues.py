# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
"""Reference-lap brake previews based on forward progress along the circuit."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, fields
import json
import math
from pathlib import Path

import numpy as np

from runtime_paths import app_root


_EPSILON = 1e-8


@dataclass(frozen=True, slots=True)
class BrakeCueRules:
    preview_distance_m: float
    trigger_tolerance_m: float
    latest_announcement_distance_m: float
    preferred_steering_rad: float
    preferred_brake_max: float
    brake_threshold: float
    min_braking_distance_m: float
    max_reference_shift_m: float
    group_exit_distance_m: float
    group_exit_steering_rad: float
    group_exit_throttle: float
    min_speed_drop_kmh: float
    min_speed_recovery_kmh: float
    distance_message: str
    prepare_message: str
    beginner_message: str = "前方注意提前刹车"


def _load_rules() -> BrakeCueRules:
    path = app_root() / "brake_cue_rules.json"
    if not path.exists():
        path = Path(__file__).with_name(path.name)
    with path.open(encoding="utf-8-sig") as stream:
        rules = BrakeCueRules(**json.load(stream))
    for field in fields(rules):
        value = getattr(rules, field.name)
        if field.name.endswith("_message"):
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"刹车提示配置 {field.name} 必须是非空文本。")
        elif type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
            raise ValueError(f"刹车提示配置 {field.name} 必须是有限正数。")
    if rules.brake_threshold > 1 or rules.group_exit_throttle > 1 or rules.preferred_brake_max > 1:
        raise ValueError("刹车和油门阈值的范围为 0 到 1。")
    if rules.latest_announcement_distance_m >= rules.preview_distance_m:
        raise ValueError("最晚提醒距离必须小于提前提醒距离。")
    if rules.distance_message.count("{metres}") != 1:
        raise ValueError("刹车距离文案必须包含一个 {metres} 占位符。")
    return rules


def reference_brake_points(profile, length_m: float, rules: BrakeCueRules | None = None) -> tuple[float, ...]:
    """Find the start of each sustained brake application on an aligned lap."""
    rules = rules or _load_rules()
    distance = profile["distance_pct"].to_numpy()
    brake = profile["brake"].to_numpy()
    pressed = brake >= rules.brake_threshold
    edges = np.flatnonzero(pressed[:-1] != pressed[1:])
    transitions = [
        (float(distance[index] + (distance[index + 1] - distance[index])
               * (rules.brake_threshold - brake[index]) / (brake[index + 1] - brake[index])),
         bool(pressed[index + 1]))
        for index in edges
    ]
    if pressed[-1] != pressed[0]:
        transitions.append((1.0, bool(pressed[0])))
    if not transitions:
        return ()
    points = []
    for index, (onset, applying) in enumerate(transitions):
        if applying:
            end = transitions[(index + 1) % len(transitions)][0]
            if (end - onset) % 1.0 * length_m >= rules.min_braking_distance_m:
                points.append(onset % 1.0)
    return tuple(sorted(points))


def _brake_turn_reference(samples, brakes, steering, onset, length):
    """Confirm the input landmark only after brake pressure reaches 10%."""
    if len(samples) < 5 or not all(np.isfinite(a).all() for a in (samples, brakes, steering)):
        return None
    metres = (samples - onset) * length
    if np.any(np.diff(metres) <= 0):
        return None
    smooth = np.mean([np.interp(metres + offset, metres, brakes)
                      for offset in np.linspace(-2.0, 2.0, 5)], axis=0)
    turn = np.mean([np.interp(metres + offset, metres, steering)
                    for offset in np.linspace(-2.0, 2.0, 5)], axis=0)
    peak = float(smooth[0])
    valley = None
    valley_index = None
    boundary = None
    for i in range(1, len(samples)):
        if valley is None:
            peak = max(peak, float(smooth[i]))
            if peak - smooth[i] >= .10:
                valley, valley_index = float(smooth[i]), i
        else:
            if smooth[i] < valley:
                valley, valley_index = float(smooth[i]), i
            if smooth[i] - valley >= .20:
                k = int(np.searchsorted(metres, metres[i] + 6.0, side="left"))
                if k >= len(samples):
                    return None
                if np.all(smooth[i:k + 1] >= valley + .20):
                    boundary = valley_index
                    break
    end = boundary + 1 if boundary is not None else len(samples)
    peak = 0.0
    for i in range(end):
        peak = max(peak, float(smooth[i]))
        # Experimental thresholds: 15% peak brake, then 30% relative release;
        # steering of 0.06 rad held for 6m. No speed minimum/recovery check.
        if peak < .15 or smooth[i] > .70 * peak or abs(turn[i]) < .06:
            continue
        k = int(np.searchsorted(metres, metres[i] + 6.0, side="left"))
        if k >= end:
            return None
        if (np.all(np.sign(turn[i]) * turn[i:k + 1] >= .06)
                and np.all(smooth[i:k + 1] <= .70 * peak)):
            # Confirmation must occur in this same segment, before a detected
            # reapplication or the next brake group. Retain the candidate point.
            if np.any(smooth[k:end] <= .10):
                return float(metres[i])
            return None
    return None


def _reference_groups(profile, length_m: float, rules: BrakeCueRules) -> tuple[tuple[float, float | None], ...]:
    """Return each group's first braking onset and measured distance to a clear speed minimum."""
    onsets = reference_brake_points(profile, length_m, rules)
    if not onsets:
        return ()
    if not {"speed", "steering", "throttle"}.issubset(profile.columns):
        return tuple((point, None) for point in onsets)

    progress = profile["distance_pct"].to_numpy()
    speed = profile["speed"].to_numpy()
    exits = ((profile["brake"].to_numpy() < rules.brake_threshold)
             & (np.abs(profile["steering"].to_numpy()) < rules.group_exit_steering_rad)
             & (profile["throttle"].to_numpy() > rules.group_exit_throttle))
    # Exclude the duplicate finish sample before tiling a second lap for wrapping intervals.
    before_finish = progress < 1.0
    base = progress[before_finish]
    samples = np.concatenate((base, base + 1.0))
    brakes = np.tile(profile["brake"].to_numpy()[before_finish], 2)
    steering = np.tile(profile["steering"].to_numpy()[before_finish], 2)
    exit_samples = np.tile(exits[before_finish], 2)
    intervals = []
    for index, onset in enumerate(onsets):
        following = onsets[index + 1] if index + 1 < len(onsets) else onsets[0] + 1.0
        start, stop = np.searchsorted(samples, (onset, following))
        edges = np.flatnonzero(np.diff(exit_samples[start:stop], prepend=False, append=False))
        for first, past_last in zip(edges[::2], edges[1::2]):
            exit_start = samples[start + first]
            exit_end = samples[start + past_last - 1]
            if (exit_end - exit_start) * length_m >= rules.group_exit_distance_m:
                # The confirmed exit bounds the low-speed search before another corner.
                intervals.append((start, start + past_last, True))
                break
        else:
            intervals.append((start, stop, False))

    leaders = [index for index in range(len(onsets)) if intervals[index - 1][2]]
    if not leaders:
        # No clear separation anywhere around the lap. Use its first brake for one preparation cue.
        return ((onsets[0], None),)

    groups = []
    for index in leaders:
        onset = onsets[index]
        start, stop, _ = intervals[index]
        measured = _brake_turn_reference(samples[start:stop], brakes[start:stop],
                                         steering[start:stop], onset, length_m)
        groups.append((onset, measured))
    return tuple(groups)


@dataclass(frozen=True, slots=True)
class _BrakeCue:
    target: float
    trigger: float
    metres_to_target: float
    initial_measured_m: float | None


def _fixed_trigger_positions(groups, previous, length, rules: BrakeCueRules) -> tuple[_BrakeCue, ...]:
    """Match unambiguous nearby brake points to their original cue positions."""
    if not groups:
        return ()
    lead = rules.preview_distance_m
    if not previous:
        return tuple(_BrakeCue(point, (point - lead / length) % 1.0, lead, measured)
                     for point, measured in groups)
    new_points = np.asarray([point for point, _ in groups])
    old_points = np.asarray([cue.target for cue in previous])
    shifts = ((new_points[:, None] - old_points[None, :] + 0.5) % 1.0 - 0.5) * length
    distances = np.abs(shifts)
    matches = []
    for index, (point, measured) in enumerate(groups):
        old_index = int(np.argmin(distances[index]))
        distance = distances[index, old_index]
        row_ties = np.count_nonzero(np.isclose(distances[index], distance, atol=1e-6, rtol=0))
        column_ties = np.count_nonzero(np.isclose(distances[:, old_index], distance, atol=1e-6, rtol=0))
        if (distance <= rules.max_reference_shift_m and row_ties == 1 and column_ties == 1
                and int(np.argmin(distances[:, old_index])) == index):
            old = previous[old_index]
            matches.append(_BrakeCue(point, old.trigger, old.metres_to_target + float(shifts[index, old_index]),
                                     old.initial_measured_m))
        else:
            matches.append(_BrakeCue(point, (point - lead / length) % 1.0, lead, measured))
    return tuple(matches)


class BrakeCueTracker:
    def __init__(self, *, beginner: bool = False) -> None:
        self._rules = _load_rules()
        self._beginner = beginner
        self._profile = None
        self._context = None
        self._length: float | None = None
        self._points: tuple[_BrakeCue, ...] | None = None
        self._previous_targets: dict[float, float] = {}
        self._previous_points: tuple[_BrakeCue, ...] = ()
        self._lap: int | None = None
        self._used: set[tuple[int, float]] = set()
        self._pending: dict[tuple[int, float], _BrakeCue] = {}
        self._generation = 0
        # Replace the snapshot in one assignment; the speech worker reads it.
        self._frame: tuple[int, float, bool] | None = None

    def set_reference(self, profile, context=None) -> None:
        if context == self._context and profile is self._profile:
            return
        if context != self._context:
            self._used.clear()
            self._previous_points = ()
        self._context = context
        self._profile = profile
        self._points = None
        self.suspend()

    def suspend(self) -> None:
        self._generation += 1
        self._frame = None
        self._pending.clear()

    def observe(self, sample, lap: int, announce: Callable[[str, Callable[[], bool]], bool]) -> None:
        rules = self._rules
        length = sample.track_length_m
        if (self._profile is None or length is None or not math.isfinite(length)
                or length <= rules.preview_distance_m + rules.trigger_tolerance_m):
            self.suspend()
            return
        if length != self._length:
            self.suspend()
            self._used.clear()
            self._previous_points = ()
            self._length = length
            self._points = None
        if self._points is None:
            self._points = _fixed_trigger_positions(
                _reference_groups(self._profile, length, rules), self._previous_points, length, rules
            )
            if len(self._points) > 1:
                self._previous_targets = {
                    cue.trigger: self._points[index - 1].target
                    for index, cue in enumerate(self._points)
                }
            else:
                self._previous_targets = {}
            self._previous_points = self._points
        if lap != self._lap:
            # The last few metres of a trigger window can extend past the finish.
            self._used = {key for key in self._used if key[0] >= lap - 1}
            self._lap = lap
        previous = self._frame
        progress = sample.lap_dist_pct
        braking = sample.brake >= rules.brake_threshold
        if previous is not None and previous[0] == lap and progress <= previous[1]:
            if braking or previous[2]:
                self._frame = (lap, previous[1], True)
            return
        self._frame = (lap, progress, braking)
        traveled = ((progress - previous[1]) % 1.0 * length if previous is not None else 0.0)
        for cue in self._points:
            trigger = cue.trigger
            offset_pct = (progress - trigger + .5) % 1.0 - .5
            offset = offset_pct * length
            tolerance = rules.trigger_tolerance_m
            in_window = abs(offset) <= tolerance + _EPSILON
            crossed = offset > tolerance and offset - traveled < -tolerance
            if not (in_window or crossed):
                continue
            # Use the lap of the trigger, even when its window crosses the line.
            key = (lap + round(progress - trigger - offset_pct), trigger)
            if key not in self._used:
                self._pending.setdefault(key, cue)

        for key, cue in list(self._pending.items()):
            target, trigger = cue.target, cue.trigger
            offset_pct = (progress - trigger + .5) % 1.0 - .5
            offset = offset_pct * length
            remaining = cue.metres_to_target - offset
            if remaining <= 0 or not 0 < cue.metres_to_target < length:
                self._used.add(key)
                del self._pending[key]
                continue
            previous_target = self._previous_targets.get(trigger)
            if previous_target is not None:
                previous_offset = ((previous_target - trigger + .5) % 1.0 - .5) * length
                if (-rules.trigger_tolerance_m <= previous_offset < cue.metres_to_target
                        and offset < previous_offset):
                    continue
            steering = getattr(sample, "steering", None)
            steering_available = isinstance(steering, (float, int)) and math.isfinite(steering)
            preferred = (not steering_available
                         or (sample.brake < rules.preferred_brake_max
                             and abs(steering) <= rules.preferred_steering_rad))
            latest = remaining <= rules.latest_announcement_distance_m
            if not preferred and not latest:
                continue

            message = rules.prepare_message
            if self._beginner:
                message = rules.beginner_message
            elif cue.initial_measured_m is not None:
                distance_to_minimum = rules.preview_distance_m + cue.initial_measured_m - cue.metres_to_target
                metres = math.floor(distance_to_minimum + 0.5 + _EPSILON)
                if metres > 0:
                    message = rules.distance_message.replace("{metres}", str(metres))

            generation = self._generation

            def still_current(target=target, entered_at=remaining) -> bool:
                current = self._frame
                if (current is None or current[0] != lap
                        or self._generation != generation):
                    return False
                distance = (target - current[1]) % 1.0 * length
                return 0 < distance <= entered_at + _EPSILON

            if announce(message, still_current):
                self._used.add(key)
                del self._pending[key]
                return
            if latest:
                self._used.add(key)
                del self._pending[key]
