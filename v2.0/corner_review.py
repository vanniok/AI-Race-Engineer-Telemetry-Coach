# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
"""Offline corner comparisons on original samples, without a whole-lap grid.

Distances and distance deltas are fractions of a lap (0..1), speeds are km/h,
controls are 0..1, steering is radians, and elapsed times are seconds. The
automatic windows are heuristic braking/turning sections, not official turns.
All work belongs on a completed-lap background worker, never the polling path.
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
import math
from typing import Any

import numpy as np

MAX_POINTS = 60000
MIN_POINTS = 10
BRAKE_THRESHOLD = 0.05
THROTTLE_THRESHOLD = 0.90
BRAKE_HOLD_S = 0.15
RELEASE_HOLD_S = 0.15
THROTTLE_HOLD_S = 0.20
EPSILON = 1e-9
_COLUMNS = ("distance_pct", "elapsed_time", "speed", "throttle", "brake", "steering")


@dataclass(frozen=True, slots=True)
class _Lap:
    distance: np.ndarray
    time: np.ndarray
    speed: np.ndarray
    throttle: np.ndarray
    brake: np.ndarray
    steering: np.ndarray

    @property
    def closed(self) -> bool:
        return self.distance[0] <= EPSILON and self.distance[-1] >= 1 - EPSILON

    @property
    def duration(self) -> float:
        return float(self.time[-1] - self.time[0])


def _number(value: Any, name: str) -> float:
    if isinstance(value, bool):
        raise ValueError(f"{name} 必须是有限数值")
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"{name} 必须是有限数值") from exc
    if not math.isfinite(result):
        raise ValueError(f"{name} 必须是有限数值")
    return result


def _read_lap(points: Iterable[Mapping[str, Any]], label: str) -> _Lap:
    # DataFrames are accepted without making pandas a dependency of this module.
    if hasattr(points, "to_dict"):
        points = points.to_dict("records")
    rows: list[list[float]] = []
    for index, point in enumerate(points):
        if index >= MAX_POINTS:
            raise ValueError(f"{label}超过 {MAX_POINTS} 个采样点")
        if not isinstance(point, Mapping):
            raise ValueError(f"{label}采样点必须是字段映射")
        if any(key not in point or point[key] is None for key in _COLUMNS):
            raise ValueError(f"{label}缺少距离、时间或完整输入通道；不能推算缺失时间")
        row = [_number(point[key], f"{label}.{key}") for key in _COLUMNS]
        if not 0 <= row[0] <= 1 or row[1] < 0 or row[2] < 0:
            raise ValueError(f"{label}距离须为 0..1，时间和速度须非负")
        if not 0 <= row[3] <= 1 or not 0 <= row[4] <= 1:
            raise ValueError(f"{label}油门和刹车须为 0..1")
        if rows:
            previous = rows[-1]
            if row[0] < previous[0] or row[1] < previous[1]:
                raise ValueError(f"{label}距离或时间回退，可能包含多圈或异常移动")
            if row[0] == previous[0]:
                if row[1] != previous[1]:
                    raise ValueError(f"{label}同一距离的时间推进，不能可靠定位停车损失")
                # An exactly repeated location/time is one observation. Keep
                # the last signals rather than inventing another time sample.
                rows[-1] = row
                continue
            if row[1] == previous[1]:
                raise ValueError(f"{label}时间重复但距离变化，不能可靠比较区段耗时")
        rows.append(row)
    if len(rows) < MIN_POINTS:
        raise ValueError(f"{label}至少需要 {MIN_POINTS} 个不同位置和时间的采样点")
    values = np.asarray(rows, dtype=float)
    distance, elapsed, speed, throttle, brake, steering = values.T
    if distance[0] > .02 or distance[-1] < .98:
        raise ValueError(f"{label}是不完整圈：必须覆盖起点和终点附近")
    if np.max(np.diff(distance)) > .02 + EPSILON or np.max(np.diff(elapsed)) > .5 + EPSILON:
        raise ValueError(f"{label}采样缺口过大，不能可靠复盘制动和加速时机")
    return _Lap(distance, elapsed - elapsed[0], speed, throttle, brake, steering)


def _runs(mask: np.ndarray) -> list[tuple[int, int]]:
    padded = np.concatenate(([False], mask, [False])).astype(np.int8)
    change = np.diff(padded)
    return list(zip(np.flatnonzero(change == 1).tolist(),
                    (np.flatnonzero(change == -1) - 1).tolist()))


def _sustained_mask(time: np.ndarray, mask: np.ndarray, duration: float) -> np.ndarray:
    result = np.zeros(len(mask), dtype=bool)
    for first, last in _runs(mask):
        if time[last] - time[first] >= duration - EPSILON:
            result[first:last + 1] = True
    return result


def _merge_intervals(intervals: Sequence[tuple[float, float]], gap: float = 0.0
                     ) -> list[tuple[float, float]]:
    result: list[tuple[float, float]] = []
    for start, end in sorted(intervals):
        if result and start <= result[-1][1] + gap + EPSILON:
            result[-1] = (result[-1][0], max(result[-1][1], end))
        else:
            result.append((start, end))
    return result


def _auto_corners(lap: _Lap) -> tuple[list[dict[str, Any]], list[str]]:
    """Find sustained activity, grouping nearby actions into one composite.

    One second before and two seconds after activity retain brake onset and
    exit acceleration. Overlapping windows are merged, not double-counted.
    No fixed spatial sampling grid is introduced.
    """
    warnings: list[str] = []
    steering_threshold = max(.04, float(np.percentile(np.abs(lap.steering), 95)) * .15)
    if lap.closed:
        # Exclude duplicate finish/start observations in the periodic copies.
        time = np.concatenate((lap.time[:-1] - lap.duration,
                               lap.time[:-1], lap.time + lap.duration))
        distance = np.concatenate((lap.distance[:-1] - 1,
                                   lap.distance[:-1], lap.distance + 1))
        brake = np.concatenate((lap.brake[:-1], lap.brake[:-1], lap.brake))
        steering = np.concatenate((lap.steering[:-1], lap.steering[:-1], lap.steering))
    else:
        time, distance, brake, steering = lap.time, lap.distance, lap.brake, lap.steering
        warnings.append("参考圈未覆盖精确起终点，自动识别不跨起终点。")
    active = (_sustained_mask(time, brake >= BRAKE_THRESHOLD, BRAKE_HOLD_S)
              | _sustained_mask(time, np.abs(steering) >= steering_threshold, .20))
    intervals = _merge_intervals([(float(time[first] - 1.0), float(time[last] + 2.0))
                                 for first, last in _runs(active)])
    found: list[dict[str, Any]] = []
    seen: set[tuple[float, float]] = set()
    for start, end in intervals:
        if lap.closed:
            middle = (start + end) / 2
            if not 0 <= middle < lap.duration:
                continue
            if end - start >= .8 * lap.duration:
                warnings.append("转向或制动持续覆盖大半圈，无法可靠拆分自动弯段；请指定手工弯段。")
                continue
        else:
            start, end = max(start, time[0]), min(end, time[-1])
        start_distance, end_distance = np.interp([start, end], time, distance).tolist()
        if lap.closed:
            offset = math.floor(start_distance)
            start_distance -= offset
            end_distance -= offset
        if end_distance - start_distance < .002:
            continue
        key = (round(start_distance % 1, 8), round(end_distance % 1, 8))
        if key in seen:
            continue
        seen.add(key)
        found.append({"name": "", "start_pct": start_distance,
                      "end_pct": end_distance})
    found.sort(key=lambda corner: corner["start_pct"])
    for index, corner in enumerate(found, 1):
        corner["name"] = f"自动弯段 {index}"
    if not found:
        warnings.append("没有识别到足够持续的制动或转向弯段；可提供手工弯段范围。")
    return found, warnings


def _manual_corners(corners: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    if isinstance(corners, (str, bytes)) or not isinstance(corners, Sequence):
        raise ValueError("corners 必须是弯段列表")
    if len(corners) > 100:
        raise ValueError("最多支持 100 个弯段")
    result: list[dict[str, Any]] = []
    occupied: list[tuple[float, float]] = []
    names: set[str] = set()
    for index, corner in enumerate(corners, 1):
        if not isinstance(corner, Mapping):
            raise ValueError("每个弯段必须有 name/start_pct/end_pct")
        name = corner.get("name", f"手工弯段 {index}")
        if not isinstance(name, str) or not name.strip() or len(name.strip()) > 80:
            raise ValueError("弯段名称必须是 1..80 个字符")
        name = name.strip()
        if name in names:
            raise ValueError("弯段名称不能重复")
        names.add(name)
        start = _number(corner.get("start_pct"), "start_pct")
        end = _number(corner.get("end_pct"), "end_pct")
        if not 0 <= start < 1 or not 0 <= end <= 1 or abs(start - end) < EPSILON:
            raise ValueError("弯段边界须在 0..1 且起终点不同；跨线时 end_pct 小于 start_pct")
        if end < start:
            end += 1
        if end - start >= 1 - EPSILON:
            raise ValueError("单个弯段不能覆盖整圈")
        pieces = [(start, min(end, 1))]
        if end > 1:
            pieces.append((0, end - 1))
        for left, right in pieces:
            if any(min(right, old_right) - max(left, old_left) > EPSILON
                   for old_left, old_right in occupied):
                raise ValueError("弯段范围重叠，会重复计算损失时间")
        occupied.extend(pieces)
        result.append({"name": name, "start_pct": start, "end_pct": end})
    return sorted(result, key=lambda corner: corner["start_pct"])


def validate_corners(corners: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Validate imported/manual windows with exactly the review contract."""
    checked = _manual_corners(corners)
    original_ends = {str(corner.get("name", f"手工弯段 {index}")).strip():
                     _number(corner.get("end_pct"), "end_pct")
                     for index, corner in enumerate(corners, 1)}
    return [{**corner, "end_pct": original_ends[corner["name"]]} for corner in checked]


def _window(lap: _Lap, start: float, end: float) -> _Lap | None:
    if end > 1 + EPSILON:
        if not lap.closed:
            return None
        distance = np.concatenate((lap.distance[:-1], lap.distance + 1))
        elapsed = np.concatenate((lap.time[:-1], lap.time + lap.duration))
        signals = [np.concatenate((getattr(lap, name)[:-1], getattr(lap, name)))
                   for name in ("speed", "throttle", "brake", "steering")]
    else:
        distance, elapsed = lap.distance, lap.time
        signals = [lap.speed, lap.throttle, lap.brake, lap.steering]
    if start < distance[0] - EPSILON or end > distance[-1] + EPSILON:
        return None
    inside = (distance > start + EPSILON) & (distance < end - EPSILON)
    window_distance = np.concatenate(([start], distance[inside], [end]))
    # Only add the two exact shared distance boundaries. Interior samples stay
    # original; this is not the 1000-point alignment used by real-time advice.
    return _Lap(window_distance, np.interp(window_distance, distance, elapsed),
                *(np.interp(window_distance, distance, signal) for signal in signals))


def _crossing(lap: _Lap, values: np.ndarray, threshold: float,
              left: int, right: int) -> float:
    difference = values[right] - values[left]
    fraction = (threshold - values[left]) / difference if difference else 0.0
    return float(lap.time[left] + fraction * (lap.time[right] - lap.time[left]))


def _event(lap: _Lap, event_time: float) -> dict[str, float]:
    distance = float(np.interp(event_time, lap.time, lap.distance))
    return {"distance_pct": distance % 1 if distance > 1 - EPSILON else distance,
            "unwrapped_distance_pct": distance,
            "elapsed_time_s": float(event_time),
            "speed_kmh": float(np.interp(event_time, lap.time, lap.speed))}


def _metrics(lap: _Lap) -> tuple[dict[str, Any], dict[str, str]]:
    result: dict[str, Any] = {}
    notes: dict[str, str] = {}
    minimum_index = int(np.argmin(lap.speed))
    apex_time = float(lap.time[minimum_index])
    result["min_speed"] = _event(lap, apex_time)
    if minimum_index in (0, len(lap.speed) - 1):
        notes["min_speed"] = "最低速度位于弯段边界，弯段范围可能需要调整。"

    brake_episodes: list[tuple[int, int, float, float]] = []
    for first, last in _runs(lap.brake >= BRAKE_THRESHOLD):
        onset = (float(lap.time[first]) if first == 0 else
                 _crossing(lap, lap.brake, BRAKE_THRESHOLD, first - 1, first))
        release = (float(lap.time[last]) if last == len(lap.time) - 1 else
                   _crossing(lap, lap.brake, BRAKE_THRESHOLD, last, last + 1))
        if lap.time[last] - lap.time[first] >= BRAKE_HOLD_S - EPSILON:
            brake_episodes.append((first, last, onset, release))
    result["brake_start"] = None
    result["brake_release"] = None
    if brake_episodes:
        first, _, onset, _ = brake_episodes[0]
        if first > 0:
            result["brake_start"] = _event(lap, onset)
        else:
            notes["brake_start"] = "弯段起点已在制动，未观察到制动起点。"
        _, last, _, release = brake_episodes[-1]
        if last < len(lap.time) - 1:
            # A short release followed immediately by another pulse does not
            # qualify as sustained release, including at the window boundary.
            later_runs = _runs(lap.brake[last + 1:] < BRAKE_THRESHOLD)
            if later_runs and later_runs[0][0] == 0:
                low_last = last + 1 + later_runs[0][1]
                if lap.time[low_last] - release >= RELEASE_HOLD_S - EPSILON:
                    result["brake_release"] = _event(lap, release)
        if result["brake_release"] is None:
            notes["brake_release"] = "弯段内未观察到持续刹车释放。"
        if len(brake_episodes) > 1:
            notes["brake_start"] = (notes.get("brake_start", "")
                                    + "组合段内多次制动；记录首次持续制动。")
            notes["brake_release"] = (notes.get("brake_release", "")
                                      + "组合段内多次制动；记录末次持续释放。")
    else:
        notes["brake_start"] = "弯段内没有持续至少 0.15 秒的制动。"
        notes["brake_release"] = "弯段内没有可比较的持续制动释放。"

    result["throttle_recovery"] = None
    for first, last in _runs(lap.throttle >= THROTTLE_THRESHOLD):
        onset = (float(lap.time[first]) if first == 0 else
                 _crossing(lap, lap.throttle, THROTTLE_THRESHOLD, first - 1, first))
        end = (float(lap.time[last]) if last == len(lap.time) - 1 else
               _crossing(lap, lap.throttle, THROTTLE_THRESHOLD, last, last + 1))
        if end < apex_time or lap.time[last] - lap.time[first] < THROTTLE_HOLD_S - EPSILON:
            continue
        if first > 0:
            result["throttle_recovery"] = _event(lap, onset)
            break
    if result["throttle_recovery"] is None:
        notes["throttle_recovery"] = "最低速度附近至段末，未观察到从低油门恢复至持续 0.2 秒的 90% 油门。"
    return result, notes


def _comparison(current: dict[str, Any] | None, reference: dict[str, Any] | None,
                current_note: str, reference_note: str,
                length: float | None, *, speed: bool = False) -> dict[str, Any]:
    delta = (current["unwrapped_distance_pct"] - reference["unwrapped_distance_pct"]
             if current is not None and reference is not None else None)
    notes = []
    if current_note:
        notes.append(f"本圈：{current_note}")
    if reference_note:
        notes.append(f"参考：{reference_note}")
    result = {"current": current, "reference": reference, "delta_pct": delta,
              "delta_m": delta * length if delta is not None and length is not None else None,
              "note": " ".join(notes)}
    if speed:
        result["delta_kmh"] = (current["speed_kmh"] - reference["speed_kmh"]
                               if current is not None and reference is not None else None)
    return result


def _focus(corners: list[dict[str, Any]]) -> list[dict[str, Any]]:
    result = []
    for corner in sorted(corners, key=lambda item: item["loss_s"], reverse=True):
        if corner["loss_s"] < .15 - EPSILON:
            continue
        metrics = corner["metrics"]
        topic, label = "pace", "入弯到出弯的节奏"
        if (metrics["throttle_recovery"]["delta_pct"] or 0) > .001:
            topic, label = "throttle_recovery", "出弯油门衔接"
        elif abs(metrics["brake_release"]["delta_pct"] or 0) > .001:
            topic, label = "brake_release", "刹车释放"
        elif abs(metrics["brake_start"]["delta_pct"] or 0) > .001:
            topic, label = "brake_start", "制动起点"
        elif (metrics["min_speed"].get("delta_kmh") or 0) < -3:
            topic, label = "min_speed", "最低速度"
        result.append({"corner_name": corner["name"], "start_pct": corner["start_pct"],
                       "end_pct": corner["end_pct"], "loss_s": corner["loss_s"],
                       "metric": topic,
                       "message": f"下圈留意{corner['name']}的{label}，先观察这一项。"})
        if len(result) == 2:
            break
    return result


def review_lap(current_points: Iterable[Mapping[str, Any]],
               reference_points: Iterable[Mapping[str, Any]], *,
               corners: Sequence[Mapping[str, Any]] | None = None,
               track_length_m: float | None = None) -> dict[str, Any]:
    """Compare complete laps at shared distance boundaries.

    Manual windows use 0..1 fractions. ``end_pct < start_pct`` crosses the
    finish; distinct windows must not overlap. Positive ``loss_s`` means the
    current lap took longer. Position deltas are current minus reference,
    unwrapped within a finish-crossing window: positive means farther along
    the track. Missing events are explicitly ``None``, never a zero input.

    Elapsed time is mandatory. Sparse samples, time/distance rollback and
    stationary time at one distance are rejected rather than converted into
    precise-looking coaching. Close sample/time duplicates are not averaged.
    """
    length = None
    if track_length_m is not None:
        length = _number(track_length_m, "track_length_m")
        if length <= 0:
            raise ValueError("track_length_m 必须为正数")
    current = _read_lap(current_points, "本圈")
    reference = _read_lap(reference_points, "参考圈")
    warnings = ["弯段损失与输入差异仅表示相关性；没有横向位置数据，不能据此判断最佳走线或物理原因。"]
    if not current.closed or not reference.closed:
        warnings.append("至少一圈没有精确起终点；不补造边界时间，超出共同覆盖范围的弯段会跳过。")
    if corners is None:
        windows, auto_warnings = _auto_corners(reference)
        warnings.extend(auto_warnings)
        method = "automatic_activity_windows"
    else:
        windows = _manual_corners(corners)
        method = "manual_windows"
    results = []
    for corner in windows:
        start, end = corner["start_pct"], corner["end_pct"]
        current_window, reference_window = _window(current, start, end), _window(reference, start, end)
        if current_window is None or reference_window is None:
            warnings.append(f"{corner['name']}超出两圈共同覆盖范围，已跳过，未推算缺失时间。")
            continue
        current_metrics, current_notes = _metrics(current_window)
        reference_metrics, reference_notes = _metrics(reference_window)
        comparisons = {
            key: _comparison(current_metrics[key], reference_metrics[key],
                             current_notes.get(key, ""), reference_notes.get(key, ""),
                             length, speed=(key == "min_speed"))
            for key in ("brake_start", "brake_release", "min_speed", "throttle_recovery")
        }
        results.append({"name": corner["name"], "start_pct": start,
                        "end_pct": end - 1 if end > 1 else end,
                        "wraps_finish": end > 1,
                        "loss_s": current_window.duration - reference_window.duration,
                        "current_time_s": current_window.duration,
                        "reference_time_s": reference_window.duration,
                        "metrics": comparisons})
    return {"method": method, "corners": results, "focus": _focus(results),
            "warnings": list(dict.fromkeys(warnings)),
            "lap_time_delta_s": (current.duration - reference.duration
                                 if current.closed and reference.closed else None),
            "covered_loss_s": sum(corner["loss_s"] for corner in results),
            "track_length_m": length,
            "thresholds": {"brake": BRAKE_THRESHOLD, "brake_hold_s": BRAKE_HOLD_S,
                           "release_hold_s": RELEASE_HOLD_S,
                           "throttle": THROTTLE_THRESHOLD, "throttle_hold_s": THROTTLE_HOLD_S}}
