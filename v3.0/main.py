# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
# Modified for the AC-only V2.0 release.
"""Low-overhead local Assetto Corsa recorder; run --demo without the simulator."""
from __future__ import annotations

import argparse
from collections import deque
from dataclasses import dataclass, replace
import logging
import math
import os
from pathlib import Path
import queue
import threading
import time
from typing import Any, Iterator

for _thread_option in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS", "NUMEXPR_NUM_THREADS"):
    os.environ.setdefault(_thread_option, "1")

from coach_engine import CoachEngine, run_voice_test
from storage import AsyncLapWriter, TelemetryStorage
from ac_reader import TelemetrySample
from review_service import ReviewWorker
from game_profiles import GAME_LABELS, game_database, prepare_game_database, validate_game_id
from lap_feedback import LapFeedback
from pit_welcome import PitWelcomeObserver
from coaching_rules import get_rules
from surface_policy import (
    KNOWN_SURFACES, effective_surface, same_known_surface, surface_for_reference,
    surface_from_wetness, wetness_for_surface,
)

from runtime_paths import app_root

logger = logging.getLogger(__name__)

PROJECT_DIR = app_root()
MIN_LAP_POINTS = 200
MIN_LAP_DISTANCE_SPAN = 0.85
_RULE_DEFAULT = object()


def project_path(value: str | Path) -> Path:
    """Keep application-generated files inside this project, including junctions."""
    candidate = Path(value)
    lexical = Path(os.path.abspath(candidate if candidate.is_absolute() else PROJECT_DIR / candidate))
    if not lexical.is_relative_to(PROJECT_DIR):
        raise ValueError("数据路径必须位于项目目录内。")
    result = lexical.resolve()
    if not result.is_relative_to(PROJECT_DIR):
        raise ValueError("数据路径必须位于项目目录内。")
    return result


def is_lap_transition(previous: TelemetrySample, current: TelemetrySample) -> bool:
    """Distance wrap is authoritative; a delayed Lap increment is not a new lap."""
    return (
        previous.session_id == current.session_id
        and not previous.on_pit_road and not current.on_pit_road
        and previous.is_on_track and current.is_on_track
        and not previous.is_replay and not current.is_replay
        and previous.lap_dist_pct > 0.80 and current.lap_dist_pct < 0.20
        and 0 <= current.lap - previous.lap <= 1
    )


@dataclass(slots=True)
class CompletedLap:
    session_id: str
    track_name: str
    car_model: str
    lap_number: int
    lap_time: float
    track_temp: float | None
    air_temp: float | None
    points: list[dict[str, float]]
    lap_time_source: str = "measured"
    track_length_m: float | None = None
    track_wetness: int | None = None
    recording_token: int | None = None
    game_id: str = "ac"

    def to_record(self) -> dict[str, Any]:
        # Writer.submit() takes its own snapshot; don't recursively copy twice.
        return {name: getattr(self, name) for name in self.__dataclass_fields__
                if name != "recording_token"}


@dataclass(slots=True)
class _PendingLap:
    lap: CompletedLap
    deadline: float
    previous_official: float
    previous_completed: int


class LapDetector:
    """Discard partial/interrupted laps and wait for a trustworthy finish crossing.

    A completed lap waits briefly for an official time linked by LapCompleted.
    If that association is ambiguous, use interpolated SessionTime crossings.
    The initial partial lap and all discontinuities are deliberately discarded.
    """

    def __init__(self, *, min_points: int = MIN_LAP_POINTS,
                 min_span: float = MIN_LAP_DISTANCE_SPAN,
                 max_gap_s: float = 0.5, max_points: int = 60000,
                 min_lap_time_s: float = 10.0, official_wait_s: float = 1.0,
                 record_geometry: bool = False):
        self.min_points = min_points
        self.min_span = min_span
        self.max_gap_s = max_gap_s
        self.max_points = max_points
        self.min_lap_time_s = min_lap_time_s
        self.official_wait_s = official_wait_s
        self.record_geometry = record_geometry
        self.lap_token = 0
        self.last_reset_reason = "等待首次有效过线"
        self._previous: TelemetrySample | None = None
        self._points: list[dict[str, float]] | None = None
        self._pending: list[_PendingLap] = []
        self._start_clock = 0.0
        self._temp_sums = [0.0, 0.0]
        self._temp_counts = [0, 0]
        self._lap_wetness: int | None = None

    @property
    def recording(self) -> bool:
        return self._points is not None

    def reset(self, reason: str = "遥测中断") -> None:
        self._previous = None
        self._points = None
        self._pending.clear()
        self.lap_token += 1
        self.last_reset_reason = reason

    def disconnect(self) -> None:
        self.reset("连接中断，等待重新过线")

    @staticmethod
    def _clock(sample: TelemetrySample) -> float:
        return sample.session_time if sample.session_time is not None else sample.monotonic_time

    @staticmethod
    def _valid(sample: TelemetrySample) -> bool:
        numbers = (sample.monotonic_time, sample.lap_dist_pct, sample.speed_kmh,
                   sample.throttle, sample.brake, sample.steering)
        return (all(math.isfinite(v) for v in numbers)
                and 0 <= sample.lap_dist_pct <= 1 and sample.speed_kmh >= 0
                and 0 <= sample.throttle <= 1 and 0 <= sample.brake <= 1
                and (sample.session_time is None or math.isfinite(sample.session_time))
                and sample.is_on_track and not sample.on_pit_road and not sample.is_replay
                and sample.lap_valid)

    def _point(self, sample: TelemetrySample, distance: float | None = None) -> dict[str, float]:
        point = {"distance_pct": sample.lap_dist_pct if distance is None else distance,
                 "speed": sample.speed_kmh, "throttle": sample.throttle,
                 "brake": sample.brake, "steering": sample.steering,
                 "elapsed_time": max(0.0, self._clock(sample) - self._start_clock)}
        if self.record_geometry:
            for field in ("x", "y", "z", "heading"):
                value = getattr(sample, field, None)
                if value is not None and math.isfinite(value):
                    point[field] = value
        return point

    @staticmethod
    def _boundary_geometry(previous, sample, fraction):
        result = {}
        for field in ("x", "y", "z", "heading"):
            a, b = getattr(previous, field), getattr(sample, field)
            if a is None or b is None:
                result[field] = None
            else:
                delta = math.remainder(b - a, math.tau) if field == "heading" else b - a
                result[field] = a + fraction * delta
        return result

    def _temperature(self, sample: TelemetrySample) -> None:
        for index, value in enumerate((sample.track_temp_c, sample.air_temp_c)):
            if value is not None and math.isfinite(value):
                self._temp_sums[index] += value
                self._temp_counts[index] += 1

    def _resolve_pending(self, sample: TelemetrySample) -> list[CompletedLap]:
        ready = []
        retained = []
        for pending in self._pending:
            lap = pending.lap
            official = sample.last_lap_time
            # Unchanged official values may still belong to the previous lap.
            # Equal-time consecutive laps safely fall back to measured timing.
            official_matches = (
                sample.lap_completed == lap.lap_number
                and sample.lap_completed > pending.previous_completed
                and math.isfinite(official) and official > 0
                and not math.isclose(official, pending.previous_official, abs_tol=1e-6)
                and abs(official - lap.lap_time) <= 0.5
            )
            if official_matches:
                lap.lap_time = official
                lap.lap_time_source = "official"
                ready.append(lap)
            elif sample.monotonic_time >= pending.deadline:
                ready.append(lap)
            else:
                retained.append(pending)
        self._pending = retained
        return ready

    def _restart_at(self, sample: TelemetrySample, reason: str) -> list[CompletedLap]:
        self.reset(reason)
        self._previous = sample
        return []

    def feed(self, sample: TelemetrySample, *, next_lap_wetness: Any = _RULE_DEFAULT) -> list[CompletedLap]:
        if not self._valid(sample):
            if self._previous is not None or self.recording:
                self.reset("进站、回放、无效圈或车辆离开驾驶状态")
            return []
        previous = self._previous
        if previous is None:
            self._previous = sample
            return []
        if (sample.game_id, sample.session_id, sample.track_name, sample.car_model) != (
                previous.game_id, previous.session_id, previous.track_name, previous.car_model):
            return self._restart_at(sample, "会话、赛道或车型变化")
        if ((sample.frame_tick is not None and sample.frame_tick == previous.frame_tick)
                or (sample.session_time is not None and sample.session_time == previous.session_time)):
            return []
        real_dt = sample.monotonic_time - previous.monotonic_time
        sim_dt = self._clock(sample) - self._clock(previous)
        lap_step = sample.lap - previous.lap
        if real_dt <= 0 or sim_dt <= 0 or max(real_dt, sim_dt) > self.max_gap_s:
            return self._restart_at(sample, "采样缺口、暂停或时间倒退")
        if lap_step < 0 or lap_step > 1:
            return self._restart_at(sample, "圈数重置或异常跳变")
        if (sample.incident_count is not None and previous.incident_count is not None
                and sample.incident_count > previous.incident_count):
            return self._restart_at(sample, "本圈发生事故或越界计数变化")
        wrapped = is_lap_transition(previous, sample)
        distance_step = sample.lap_dist_pct - previous.lap_dist_pct + int(wrapped)
        max_step = 0.10
        if sample.track_length_m is not None and sample.track_length_m > 0:
            expected = max(sample.speed_kmh, previous.speed_kmh) / 3.6 * sim_dt / sample.track_length_m
            max_step = min(0.10, max(0.005, expected * 3 + 0.002))
        if distance_step < -0.002 or distance_step > max_step:
            return self._restart_at(sample, "倒车或位置瞬移")
        ready = self._resolve_pending(sample)
        self._previous = sample
        if wrapped:
            # An SDK frame may land exactly on 1.0 followed by 0.0: both
            # describe the finish line and must not divide by zero.
            fraction = (1.0 - previous.lap_dist_pct) / distance_step if distance_step > 1e-12 else 0.0
            boundary_clock = self._clock(previous) + fraction * sim_dt
            geometry = self._boundary_geometry(previous, sample, fraction) if self.record_geometry else {}
            boundary = replace(
                previous,
                monotonic_time=previous.monotonic_time + fraction * real_dt,
                session_time=boundary_clock if previous.session_time is not None else None,
                lap_dist_pct=1.0,
                speed_kmh=previous.speed_kmh + fraction * (sample.speed_kmh - previous.speed_kmh),
                throttle=previous.throttle + fraction * (sample.throttle - previous.throttle),
                brake=previous.brake + fraction * (sample.brake - previous.brake),
                steering=previous.steering + fraction * (sample.steering - previous.steering),
                **geometry,
            )
            if self._points is not None:
                points = self._points
                points.append(self._point(boundary, 1.0))
                duration = boundary_clock - self._start_clock
                if (len(points) >= self.min_points and self.min_lap_time_s <= duration <= 3600
                        and points[-1]["distance_pct"] - points[0]["distance_pct"] >= self.min_span):
                    temperatures = [total / count if count else None
                                    for total, count in zip(self._temp_sums, self._temp_counts)]
                    lap = CompletedLap(previous.session_id, previous.track_name, previous.car_model,
                                       max(0, previous.lap), duration, *temperatures, points,
                                       track_length_m=previous.track_length_m,
                                       track_wetness=self._lap_wetness,
                                       recording_token=self.lap_token, game_id=previous.game_id)
                    self._pending.append(_PendingLap(lap, sample.monotonic_time + self.official_wait_s,
                                                     previous.last_lap_time, previous.lap_completed))
                    ready.extend(self._resolve_pending(sample))
            self.lap_token += 1
            self._start_clock = boundary_clock
            self._points = [self._point(boundary, 0.0)]
            self._temp_sums = [0.0, 0.0]
            self._temp_counts = [0, 0]
            if next_lap_wetness is not _RULE_DEFAULT:
                sample = replace(sample, track_wetness=next_lap_wetness)
            self._lap_wetness = sample.track_wetness
            self.last_reset_reason = "正在记录完整圈"
        if self._points is not None:
            if len(self._points) >= self.max_points:
                self.reset("单圈采样超出内存上限")
                return ready
            if sample.lap_dist_pct >= self._points[-1]["distance_pct"]:
                self._points.append(self._point(sample))
                self._temperature(sample)
                if (self._lap_wetness != sample.track_wetness
                        and surface_from_wetness(self._lap_wetness) != surface_from_wetness(sample.track_wetness)):
                    self._lap_wetness = None
        return ready

    def finish(self) -> list[CompletedLap]:
        """Flush only already-completed laps; never save the current partial lap."""
        ready = [pending.lap for pending in self._pending]
        self._pending.clear()
        self._points = None
        return ready


class BenchmarkLoader:
    """Read SQLite and align profiles away from the polling thread, on change only."""

    def __init__(self, storage: TelemetryStorage):
        self.storage = storage
        self.allow_unknown_surface = False
        self._requests: queue.Queue[Any] = queue.Queue(maxsize=1)
        self._results: queue.Queue[tuple[int, Any]] = queue.Queue(maxsize=1)
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="benchmark-loader", daemon=True)
        self._thread.start()
        self._generation = 0
        self._key: Any = None
        self._next_refresh_at = 0.0
        self._best: tuple[Any, float | None] = (None, None)
        self._surface_matching = callable(getattr(storage, "find_surface_coaching_reference", None))

    def best_for(self, track_name: str, car_model: str, surface: str | None = None) -> float | None:
        context, value = self._best
        key = (track_name, car_model, surface) if self._surface_matching else (track_name, car_model)
        return value if context == key else None

    def request(self, sample: TelemetrySample, revision: int) -> bool:
        if self._surface_matching:
            context = (sample.track_name, sample.car_model, surface_from_wetness(sample.track_wetness))
            key = (context, revision)
        else:
            context = (sample.track_name, sample.car_model, sample.track_temp_c)
            # Keep the temperature-based API for existing storage implementations.
            temp_bucket = round(context[2] * 2) if context[2] is not None else None
            key = (context[:2], temp_bucket, revision)
        now = time.monotonic()
        if key == self._key and now < self._next_refresh_at:
            return False
        self._key = key
        self._next_refresh_at = now + 15.0
        self._generation += 1
        try:
            self._requests.get_nowait()
        except queue.Empty:
            pass
        self._requests.put_nowait((self._generation, context))
        return True

    def poll(self) -> tuple[bool, Any]:
        try:
            generation, result = self._results.get_nowait()
        except queue.Empty:
            return False, None
        return (True, result) if generation == self._generation else (False, None)

    def invalidate(self) -> None:
        self._generation += 1
        self._key = None

    def _run(self) -> None:
        while not self._stop.is_set():
            request = self._requests.get()
            if request is None:
                return
            generation, context = request
            try:
                best_finder = getattr(self.storage, "get_personal_best", None)
                if self._surface_matching:
                    if callable(best_finder):
                        self._best = (context, best_finder(*context[:2], surface=context[2]))
                    if self.allow_unknown_surface and context[2] == "unknown":
                        reference = self.storage.find_surface_benchmark(*context, allow_unknown=True)
                    else:
                        reference = self.storage.find_surface_coaching_reference(*context)
                else:
                    if callable(best_finder):
                        self._best = (context[:2], best_finder(*context[:2]))
                    reference = self.storage.find_benchmark(*context)
                if reference is not None:
                    from alignment import align_lap
                    raw_points = reference.pop("points")
                    reference["profile"] = align_lap(raw_points)
                    reference["review_points"] = raw_points
            except Exception:
                logger.exception("参考圈读取失败，本次不进行比较")
                reference = None
            try:
                self._results.get_nowait()
            except queue.Empty:
                pass
            self._results.put_nowait((generation, reference))

    def close(self, timeout: float = 6.0) -> bool:
        self._stop.set()
        try:
            self._requests.put_nowait(None)
        except queue.Full:
            pass
        self._thread.join(timeout)
        return not self._thread.is_alive()


def demo_samples(laps: int = 3, points_per_lap: int = 1000) -> Iterator[TelemetrySample]:
    """Deterministic synthetic data, deliberately starting halfway through a lap."""
    elapsed = 0.0
    tick = 0
    previous_duration = 90.0
    for lap in range(laps + 1):
        duration = 90.0 if lap <= 1 else 94.0
        start = points_per_lap // 2 if lap == 0 else 0
        for index in range(start, points_per_lap):
            distance = index / points_per_lap
            speed = 155 + 45 * math.cos(4 * math.pi * distance)
            brake = max(0.0, math.sin(4 * math.pi * distance)) * 0.45
            throttle = max(0.0, 1.0 - brake * 1.8)
            if lap >= 2:
                speed -= 12
                brake = min(1.0, brake + 0.18)
                throttle = max(0.0, throttle - 0.25)
            yield TelemetrySample(
                monotonic_time=1000 + elapsed, session_id="OFFLINE-DEMO",
                track_name="DEMO Circuit", car_model="DEMO Car", speed_kmh=speed,
                rpm=6000, throttle=throttle, brake=brake, steering=0.2 * math.sin(4 * math.pi * distance),
                gear=4, lap=lap, lap_dist_pct=distance, track_temp_c=30, air_temp_c=24,
                session_time=elapsed, lap_completed=max(0, lap - 1),
                last_lap_time=previous_duration if lap else 0, frame_tick=tick,
            )
            tick += 1
            elapsed += duration / points_per_lap
        previous_duration = duration
    # A final crossing confirms the final lap; it is not saved as a new partial lap.
    yield TelemetrySample(
        monotonic_time=1000 + elapsed, session_id="OFFLINE-DEMO", track_name="DEMO Circuit",
        car_model="DEMO Car", speed_kmh=188, rpm=6000, throttle=.75, brake=.18,
        steering=0, gear=4, lap=laps + 1, lap_dist_pct=0, track_temp_c=30, air_temp_c=24,
        session_time=elapsed, lap_completed=laps, last_lap_time=previous_duration, frame_tick=tick,
    )


def run_demo(db_path: Path, laps: int = 3, *, min_coaching_speed_kmh: float = 20.0,
             max_speed_deficit_kmh: float = 80.0) -> int:
    storage = TelemetryStorage(db_path)
    writer = AsyncLapWriter(storage, max_queue_size=2)
    coach = CoachEngine(voice_enabled=False, cooldown_s=8, clock=lambda: demo_clock[0],
                        min_coaching_speed_kmh=min_coaching_speed_kmh,
                        max_speed_deficit_kmh=max_speed_deficit_kmh)
    detector = LapDetector()
    demo_clock = [0.0]
    advice_count = 0
    last_token = -1
    dry_wetness = wetness_for_surface("dry")
    try:
        for raw_sample in demo_samples(laps):
            sample = replace(raw_sample, track_wetness=dry_wetness)
            demo_clock[0] = sample.monotonic_time
            completed = detector.feed(sample)
            if detector.lap_token != last_token:
                coach.begin_lap(detector.lap_token)
                last_token = detector.lap_token
            if detector.recording and coach.analyze(sample):
                advice_count += 1
            for lap in completed:
                if not writer.submit(lap.to_record()):
                    raise RuntimeError("离线演示入库队列失败")
                # Demo may run faster than wall time: wait only in this offline mode.
                deadline = time.monotonic() + 10
                while writer.pending_count and time.monotonic() < deadline:
                    time.sleep(0.01)
                reference = storage.find_surface_benchmark(sample.track_name, sample.car_model, "dry")
                if reference:
                    coach.set_benchmark(reference["points"], reference["id"])
        for lap in detector.finish():
            writer.submit(lap.to_record())
    finally:
        writer_ok = writer.close()
        coach.close()
    logger.info("离线演示完成：本次保存 %s 圈，建议 %s 条，数据库 %s",
                writer.saved_count, advice_count, db_path)
    return 0 if writer_ok and writer.failed_count == 0 and writer.saved_count == laps else 1


_record_request_lock = threading.Lock()


class _PartialLapBuffer:
    """Bounded, export-only pre-crossing samples; never feed them into lap storage."""

    def __init__(self, max_points: int = 6000, max_gap_s: float = .5) -> None:
        if type(max_points) is not int or max_points < 2:
            raise ValueError("片段缓冲至少需要容纳两个采样点。")
        self._points: deque[dict[str, Any]] = deque(maxlen=max_points)
        self._previous: TelemetrySample | None = None
        self._start_clock = 0.0
        self.max_gap_s = max_gap_s

    def reset(self) -> None:
        self._points.clear()
        self._previous = None
        self._start_clock = 0.0

    def observe(self, sample: TelemetrySample | None, *, recording: bool,
                phase: str | None = None, now: float | None = None) -> None:
        if recording or phase in ("paused", "replay", "pit", "waiting_game", "waiting_session",
                                  "unsupported", "stopping", "stopped", "error"):
            self.reset()
            return
        if sample is None:
            if (self._previous is not None and now is not None
                    and now - self._previous.monotonic_time > self.max_gap_s):
                self.reset()
            return  # A repeated SDK packet alone must not erase a useful segment.
        if (not LapDetector._valid(sample) or getattr(sample, "is_paused", False)
                or getattr(sample, "is_ai_controlled", False)
                or not all((sample.game_id, sample.session_id, sample.track_name, sample.car_model))):
            self.reset()
            return
        previous = self._previous
        context = (sample.game_id, sample.session_id, sample.track_name, sample.car_model, sample.lap)
        prior_context = ((previous.game_id, previous.session_id, previous.track_name,
                          previous.car_model, previous.lap) if previous is not None else None)
        if previous is not None and context == prior_context:
            same_frame = (sample.frame_tick is not None and sample.frame_tick == previous.frame_tick)
            same_clock = (sample.session_time is not None and sample.session_time == previous.session_time)
            if same_frame or same_clock:
                if sample.monotonic_time - previous.monotonic_time > self.max_gap_s:
                    self.reset()
                return
        reset = previous is None or context != prior_context
        if previous is not None and not reset:
            real_dt = sample.monotonic_time - previous.monotonic_time
            sim_dt = LapDetector._clock(sample) - LapDetector._clock(previous)
            reset = (real_dt <= 0 or sim_dt <= 0 or max(real_dt, sim_dt) > self.max_gap_s
                     or sample.lap_dist_pct < previous.lap_dist_pct
                     or (sample.frame_tick is not None and previous.frame_tick is not None
                         and sample.frame_tick < previous.frame_tick)
                     or (sample.incident_count is not None and previous.incident_count is not None
                         and sample.incident_count > previous.incident_count))
        if reset:
            self.reset()
            self._start_clock = LapDetector._clock(sample)
        self._points.append({"distance_pct": sample.lap_dist_pct, "speed": sample.speed_kmh,
                             "throttle": sample.throttle, "brake": sample.brake,
                             "steering": sample.steering,
                             "elapsed_time": LapDetector._clock(sample) - self._start_clock,
                             "game_lap_time": sample.current_lap_time})
        self._previous = sample

    def snapshot(self, game_id: str, customer_id: str, request: dict[str, Any]) -> dict[str, Any]:
        previous = self._previous
        if (previous is None or len(self._points) < 2
                or self._points[-1]["distance_pct"] <= self._points[0]["distance_pct"]):
            raise ValueError("尚无可保存的当前片段；请在驾驶中采集至少两个不同位置后重试。")
        if (request.get("game_id", game_id) != game_id
                or request.get("customer_id", customer_id) != customer_id
                or request.get("session_id", previous.session_id) != previous.session_id
                or previous.game_id != game_id):
            raise ValueError("客户、游戏或驾驶会话已变化，请重新保存当前片段。")
        first, last = self._points[0], self._points[-1]
        elapsed = first["elapsed_time"]
        duration = last["elapsed_time"] - elapsed
        if duration <= 0:
            raise ValueError("当前片段尚无有效采集时长，请继续驾驶后重试。")
        points = [{key: value for key, value in point.items() if key != "game_lap_time"}
                  for point in self._points]
        for point in points:
            point["elapsed_time"] -= elapsed
        return {"game_id": game_id, "customer_id": customer_id, "session_id": previous.session_id,
                "track_name": previous.track_name, "car_model": previous.car_model,
                "lap_number": previous.lap, "current_lap_time": previous.current_lap_time,
                "lap_time": duration, "track_temp": previous.track_temp_c,
                "air_temp": previous.air_temp_c, "track_length_m": previous.track_length_m,
                "track_wetness": previous.track_wetness, "complete": False,
                "valid_reference": False, "points": points,
                "fragment_capture": {"source": "initial_or_partial",
                                     "start_pct": first["distance_pct"], "end_pct": last["distance_pct"],
                                     "start_elapsed_s": elapsed, "end_elapsed_s": last["elapsed_time"],
                                     "duration_s": duration, "point_count": len(points),
                                     "start_game_lap_time": first["game_lap_time"],
                                     "end_game_lap_time": last["game_lap_time"]}}


def _finish_record_request(request: dict[str, Any], *, result: Any = None,
                           error: str | None = None) -> None:
    """Publish once, before waking the controller that is waiting for this job."""
    with _record_request_lock:
        done = request.get("done")
        if done is None or done.is_set():
            return
        request["result"], request["error"] = result, error
        done.set()


def _fragment_snapshot(detector: LapDetector, game_id: str,
                       customer_id: str, request: dict[str, Any],
                       fragment_source: _PartialLapBuffer | None = None) -> dict[str, Any]:
    """Copy on the sampling thread; do not finish, reset or modify its lap."""
    if not detector.recording and fragment_source is not None:
        return fragment_source.snapshot(game_id, customer_id, request)
    previous = detector._previous
    points = detector._points
    if (not detector.recording or previous is None or points is None or len(points) < 2
            or points[-1]["distance_pct"] <= points[0]["distance_pct"]):
        raise ValueError("尚无可保存的当前圈片段；请继续驾驶采集不同位置后重试。")
    if (request.get("game_id", game_id) != game_id
            or request.get("customer_id", customer_id) != customer_id
            or request.get("session_id", previous.session_id) != previous.session_id
            or previous.game_id != game_id):
        raise ValueError("客户、游戏或驾驶会话已变化，请重新保存当前片段。")
    return {"game_id": game_id, "customer_id": customer_id,
            "session_id": previous.session_id, "track_name": previous.track_name,
            "car_model": previous.car_model, "lap_number": previous.lap,
            "current_lap_time": previous.current_lap_time,
            "lap_time": points[-1].get("elapsed_time", 0),
            "track_temp": previous.track_temp_c, "air_temp": previous.air_temp_c,
            "track_length_m": previous.track_length_m,
            "track_wetness": detector._lap_wetness,
            "complete": False, "valid_reference": False,
            "fragment_capture": {"source": "detector_current",
                                 "start_pct": points[0]["distance_pct"], "end_pct": points[-1]["distance_pct"],
                                 "start_elapsed_s": points[0].get("elapsed_time", 0),
                                 "end_elapsed_s": points[-1].get("elapsed_time", 0),
                                 "duration_s": points[-1].get("elapsed_time", 0) - points[0].get("elapsed_time", 0),
                                 "point_count": len(points)},
            "points": [dict(point) for point in points]}


class _RecordExportWorker:
    """One idle-blocking, bounded worker; CSV I/O never runs in the sampler."""

    def __init__(self, service: Any, emit: Any, *, max_queue_size: int = 2) -> None:
        self.service, self._emit = service, emit
        self._queue: queue.Queue[Any] = queue.Queue(maxsize=max_queue_size)
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._accepting = True
        self._requests: dict[int, dict[str, Any]] = {}
        self._active_request: int | None = None
        self._thread = threading.Thread(target=self._run, name="lap-record-export", daemon=True)
        self._thread.start()

    def submit_best(self, lap_id: int) -> bool:
        return self._submit(("best", lap_id, None))

    def submit_fragment(self, record: dict[str, Any], request: dict[str, Any]) -> bool:
        return self._submit(("fragment", record, request))

    def _submit(self, job: Any) -> bool:
        with self._lock:
            if not self._accepting:
                return False
            try:
                self._queue.put_nowait(job)
            except queue.Full:
                return False
            if job[2] is not None:
                self._requests[id(job[2])] = job[2]
        return True

    def _run(self) -> None:
        while True:
            job = self._queue.get()
            if job is None:
                self._queue.task_done()
                return
            kind, payload, request = job
            with self._lock:
                self._active_request = id(request) if request is not None else None
            try:
                if request is not None and (request["done"].is_set()
                                            or request.get("cancelled") or self._stop.is_set()):
                    _finish_record_request(request, error="片段保存请求已取消。")
                elif kind == "best":
                    result = self.service.ensure_best(payload)
                    if result:
                        self._emit("record_export", best_export=result, export_error=None)
                else:
                    import inspect
                    arguments = {}
                    if "is_current" in inspect.signature(self.service.write_fragment).parameters:
                        arguments["is_current"] = lambda: (not request.get("cancelled")
                            and not request["done"].is_set() and not self._stop.is_set())
                    result = self.service.write_fragment(payload, **arguments)
                    _finish_record_request(request, result=result)
                    self._emit("record_export", fragment_export=result, export_error=None)
            except Exception as exc:
                logger.exception("圈记录导出失败；已保存的完整圈保持不变")
                if request is not None:
                    _finish_record_request(request, error=str(exc))
                self._emit("record_export", export_error=str(exc))
            finally:
                with self._lock:
                    self._active_request = None
                    if request is not None:
                        self._requests.pop(id(request), None)
                    drained = self._stop.is_set() and self._queue.empty()
                self._queue.task_done()
            if drained:
                return

    def close(self, timeout: float = 10.0) -> bool:
        with self._lock:
            self._accepting = False
            self._stop.set()
            pending = [request for identifier, request in self._requests.items()
                       if identifier != self._active_request]
            try:
                self._queue.put_nowait(None)
            except queue.Full:
                pass
        for request in pending:
            _finish_record_request(request, error="采集正在停止，待保存片段已取消。")
        self._thread.join(timeout)
        finished = not self._thread.is_alive()
        if not finished:
            with self._lock:
                remaining = list(self._requests.values())
            for request in remaining:
                _finish_record_request(request, error="片段保存尚未完成，请查看日志及片段目录。")
        return finished


def _poll_record_requests(requests: Any, detector: LapDetector, exports: Any,
                          game_id: str, customer_id: str | None, *, live: bool,
                          fragment_source: _PartialLapBuffer | None = None) -> None:
    if requests is None:
        return
    try:
        request = requests.get_nowait()
    except queue.Empty:
        return
    try:
        if not isinstance(request, dict) or request.get("done") is None:
            return
        if request["done"].is_set() or request.get("cancelled"):
            _finish_record_request(request, error="片段保存请求已取消。")
            return
        if request.get("kind") != "fragment":
            raise ValueError("不支持的圈记录保存请求。")
        if not live or exports is None or customer_id is None:
            raise ValueError("当前没有可保存的实时圈片段，请恢复驾驶后重试。")
        record = _fragment_snapshot(detector, game_id, customer_id, request, fragment_source)
        if not exports.submit_fragment(record, request):
            raise ValueError("圈记录导出正在处理其他请求，请稍后重试。")
    except Exception as exc:
        _finish_record_request(request, error=str(exc))
    finally:
        requests.task_done()


def _cancel_record_requests(requests: Any) -> None:
    if requests is None:
        return
    while True:
        try:
            request = requests.get_nowait()
        except queue.Empty:
            return
        try:
            if isinstance(request, dict):
                _finish_record_request(request, error="采集已停止，待保存片段已取消。")
        finally:
            requests.task_done()


def run_live(db_path: Path, hz: float, coach_hz: float, voice_enabled: bool,
             duration: float = 0.0, *, min_coaching_speed_kmh: float = _RULE_DEFAULT,
             max_speed_deficit_kmh: float = _RULE_DEFAULT, game_id: str = "ac",
             reader_factory: Any = None, stop_event: threading.Event | None = None,
             event_sink: Any = None, voice_settings: Any = None,
             record_requests: Any = None, customer_id: str | None = None,
             speech_factory: Any = None, manual_surface_only: bool = False, keep_surface_mode: bool = False,
             brake_cues_enabled: bool = False, beginner_brake_cues: bool = False,
             beginner_subtitles: Any = None, beginner_playback_factory: Any = None) -> int:
    validate_game_id(game_id)
    rules = get_rules()
    if min_coaching_speed_kmh is _RULE_DEFAULT:
        min_coaching_speed_kmh = rules.driving.min_coaching_speed_kmh
    if max_speed_deficit_kmh is _RULE_DEFAULT:
        max_speed_deficit_kmh = rules.driving.max_speed_deficit_kmh
    storage = TelemetryStorage(db_path, game_id=game_id)
    from ac_reader import ACTelemetryReader
    reader = (reader_factory or ACTelemetryReader)()
    speech_options = {} if speech_factory is None else {"speech_factory": speech_factory}
    coach = CoachEngine(voice_enabled=voice_enabled and not beginner_brake_cues,
                        min_coaching_speed_kmh=min_coaching_speed_kmh,
                        max_speed_deficit_kmh=max_speed_deficit_kmh, **speech_options)
    beginner = None
    if beginner_brake_cues:
        from beginner_integration import BeginnerSession
        if isinstance(reader, ACTelemetryReader):
            reader.enable_collision_feed()
        playback_options = ({} if beginner_playback_factory is None
                            else {"playback_factory": beginner_playback_factory})
        beginner = BeginnerSession(customer_id or "default", beginner_subtitles,
                                   voice_enabled=voice_enabled, **playback_options)
    allow_unknown_surface = brake_cues_enabled and not beginner_brake_cues
    loader = BenchmarkLoader(storage)
    loader.allow_unknown_surface = allow_unknown_surface
    reviewer = ReviewWorker(db_path.parent / "reviews")
    detector = LapDetector(record_geometry=brake_cues_enabled and not beginner_brake_cues)
    if brake_cues_enabled and beginner is None:
        from brake_cues import BrakeCueTracker
        brake_cues = BrakeCueTracker()
    else:
        brake_cues = None
    partial_fragments = _PartialLapBuffer(max_gap_s=detector.max_gap_s) if record_requests is not None else None
    interval = 1 / hz
    deadline = time.monotonic()
    started = deadline
    next_coach = deadline
    last_data_at = deadline
    reference: Any = None
    candidate: Any = None
    candidate_known = False
    reference_selected_in_session = False
    pinned_references: dict[int, Any] = {}
    reference_context: Any = None
    no_reference_reported = False
    last_token = -1
    gap_reported = False
    next_status = deadline + 10
    dropped_laps = 0
    feedback = {surface: LapFeedback() for surface in KNOWN_SURFACES}
    pit_welcome = PitWelcomeObserver()
    welcome_context: Any = None
    welcome_live_pit = False
    welcome_trigger: str | None = None
    pending_feedback: tuple[str, float] | None = None
    personal_bests: dict[str, float] = {}
    lap_surface_mode = "auto"
    active_surface = "unknown"
    last_valid_time: float | None = None
    next_ui = deadline
    last_adapter_state: Any = None

    def emit(kind: str, **payload: Any) -> None:
        if event_sink is not None:
            try:
                event_sink({"kind": kind, "game_id": game_id, **payload})
            except Exception:
                logger.exception("状态界面更新失败，采集继续")

    def announce_brake_cue(message: str, still_current: Any) -> bool:
        if coach.announce_brake_cue(message, still_current):
            emit("advice", last_message=message)
            return True
        return False

    exports = None
    if customer_id is not None:
        try:
            from lap_records import LapRecordService
            exports = _RecordExportWorker(LapRecordService(storage, customer_id), emit)
        except Exception as exc:
            logger.exception("圈记录导出暂不可用；完整圈数据库采集继续")
            emit("record_export", export_error=str(exc))

    def saved_result(outcome: dict[str, Any]) -> None:
        payload = {"save_status": outcome["status"],
                   "saved_laps": outcome["saved_count"],
                   "pending_laps": outcome["pending_count"],
                   "failed_laps": outcome["failed_count"] + dropped_laps,
                   "save_error": outcome.get("error")}
        if outcome["status"] == "saved":
            payload["last_saved_lap_id"] = outcome["lap_id"]
        emit("save_status", **payload)
        if outcome["status"] == "saved" and exports is not None:
            if not exports.submit_best(outcome["lap_id"]):
                emit("record_export", export_error="最佳圈CSV导出队列暂满；完整圈已保存，可从历史记录重新导出。")

    writer = AsyncLapWriter(storage, max_queue_size=2, on_result=saved_result)

    def settings() -> dict[str, Any]:
        return voice_settings() if voice_settings is not None else {"enabled": voice_enabled, "style": "friendly"}

    def compatible(value: Any, sample: TelemetrySample, surface: str) -> bool:
        return (value is not None
                and (same_known_surface(surface, surface_for_reference(value))
                     or (allow_unknown_surface and surface == surface_for_reference(value) == "unknown"))
                and value["track_name"] == sample.track_name
                and value["car_model"] == sample.car_model
                and value.get("game_id", game_id) == game_id)

    def submit_completed(lap: CompletedLap) -> str:
        nonlocal dropped_laps, last_valid_time, pending_feedback
        record = lap.to_record()
        surface = surface_from_wetness(lap.track_wetness)
        if surface in KNOWN_SURFACES:
            best = personal_bests.get(surface)
            cached_best = loader.best_for(lap.track_name, lap.car_model, surface)
            if isinstance(cached_best, (int, float)):
                best = min(best, cached_best) if best is not None else cached_best
            voice = settings()
            result = feedback[surface].completed(record, style=voice.get("style", "friendly"),
                                                 personal_best=best, address=voice.get("address", "哥哥"))
            personal_bests[surface] = result["personal_best"]
        else:
            result = {"event": "surface_unknown", "message": "完整圈已完成，路面状态未确认。"}
        last_valid_time = lap.lap_time
        if beginner is None:
            pending_feedback = (result["message"], time.monotonic() + rules.lap_feedback.pending_s)
        logger.info("圈速反馈：%s", result["message"])
        emit("lap_completed", last_lap_time=last_valid_time, personal_best=personal_bests.get(active_surface),
             last_message=result["message"], feedback_event=result["event"])
        emit("save_status", save_status="saving", saved_laps=writer.saved_count,
             pending_laps=writer.pending_count + 1,
             failed_laps=writer.failed_count + dropped_laps, save_error=None)
        if not writer.submit(record):
            dropped_laps += 1
            emit("save_status", save_status="failed", saved_laps=writer.saved_count,
                 pending_laps=writer.pending_count,
                 failed_laps=writer.failed_count + dropped_laps,
                 save_error="完整圈未能进入保存队列，请查看日志。")
        pinned = pinned_references.pop(lap.recording_token, None)
        if pinned is not None and not same_known_surface(surface, surface_for_reference(pinned)):
            pinned = None
        reviewer.submit({**record, "recording_token": lap.recording_token}, pinned)
        return result["message"]

    logger.info("%s：采集 %.0f Hz，教练 %.0f Hz；未运行游戏时自动等待。Ctrl+C 退出。",
                GAME_LABELS[game_id], hz, coach_hz)
    logger.info("参考来源：同客户、车型、赛道布局及路面的个人历史圈；每圈固定参考，完整圈后台生成弯段复盘。")
    try:
        emit("status", status="等待游戏", phase="waiting_game", connected=False,
             status_details="采集任务已启动，等待游戏产生遥测；这不表示游戏已连接。",
             last_message="采集任务已启动，正在等待游戏遥测。")
        emit("save_status", save_status="idle", saved_laps=0, pending_laps=0,
             failed_laps=0, save_error=None)
        while (stop_event is None or not stop_event.is_set()) and (duration <= 0 or time.monotonic() - started < duration):
            now = time.monotonic()
            voice = settings()
            if voice_settings is not None and beginner is None:
                coach.set_voice_enabled(voice.get("enabled", False))
                if hasattr(coach, "set_voice_style"):
                    coach.set_voice_style(voice.get("style", "friendly"))
                if hasattr(coach, "set_voice_id"):
                    coach.set_voice_id(voice.get("voice_id"))
                if hasattr(coach, "set_voice_gain_db"):
                    coach.set_voice_gain_db(voice.get("gain_db", 18))
                if hasattr(coach, "set_voice_address"):
                    coach.set_voice_address(voice.get("address", "哥哥"))
            sample = reader.read_sample()
            completed_feedback = None
            if sample is None and beginner is None:
                pit_welcome.observe(None, voice_enabled=False)
            if sample is not None:
                if getattr(sample, "game_id", game_id) != game_id:
                    raise ValueError("适配器返回了其他游戏的数据，已停止采集。")
                last_data_at = now
                gap_reported = False
                context = (sample.session_id, sample.track_name, sample.car_model)
                context_changed = context != reference_context
                surface_mode = voice.get("surface_mode", "dry" if game_id == "ac" and voice.get("ac_dry_confirmed") else "auto")
                reset_surface_mode = (context_changed and reference_context is not None
                                      and not (manual_surface_only or keep_surface_mode))
                if reset_surface_mode:
                    surface_mode = "auto"
                if not detector.recording or context_changed:
                    lap_surface_mode = surface_mode
                # The saved choice is a fallback when game wetness is unavailable.
                reported_wetness = None if manual_surface_only else sample.track_wetness
                current_surface, surface_source = effective_surface(reported_wetness, lap_surface_mode)
                next_surface, next_source = (effective_surface(reported_wetness, surface_mode)
                                             if surface_mode != lap_surface_mode else (current_surface, surface_source))
                current_wetness = sample.track_wetness if surface_source == "game" else wetness_for_surface(current_surface)
                next_wetness = sample.track_wetness if next_source == "game" else wetness_for_surface(next_surface)
                if sample.track_wetness != current_wetness:
                    sample = replace(sample, track_wetness=current_wetness)
                previous_sample = detector._previous if brake_cues is not None else None
                laps = (detector.feed(sample) if next_wetness == current_wetness
                        else detector.feed(sample, next_lap_wetness=next_wetness))
                token_changed = last_token != detector.lap_token
                if token_changed or not detector.recording:
                    lap_surface_mode = surface_mode
                    current_surface, surface_source = next_surface, next_source
                    if current_wetness != next_wetness:
                        sample = replace(sample, track_wetness=next_wetness)
                surface_changed = active_surface != current_surface
                active_surface = current_surface
                for lap in laps:
                    completed_feedback = (lap.lap_number, submit_completed(lap))
                if token_changed:
                    coach.begin_lap(detector.lap_token)
                    last_token = detector.lap_token
                    logger.info(detector.last_reset_reason)
                if not detector.recording:
                    coach.suspend()
                    if token_changed:
                        coach.clear_focus_targets()
                        pending_feedback = None
                if context_changed:
                    emit("session", session_id=sample.session_id, track_name=sample.track_name,
                         car_model=sample.car_model, surface=active_surface, surface_source=surface_source,
                         reset_surface_mode=reset_surface_mode)
                    loader.invalidate()
                    reference_context = context
                    reference = None
                    reference_selected_in_session = False
                    candidate = None
                    candidate_known = False
                    pinned_references.clear()
                    for lap_feedback in feedback.values():
                        lap_feedback.reset()
                    personal_bests.clear()
                    last_valid_time = None
                    pending_feedback = None
                    coach.clear_benchmark()
                    no_reference_reported = False
                # A real surface change immediately suspends an incompatible lap.
                if not context_changed and (surface_changed or reference is not None
                                            and not compatible(reference, sample, active_surface)):
                    reference = None
                    candidate = None
                    candidate_known = False
                    coach.clear_benchmark()
                    loader.invalidate()
                    no_reference_reported = False
                    if detector.recording and not token_changed:
                        pinned_references.pop(detector.lap_token, None)
                loader.request(sample, writer.revision)
                best = loader.best_for(sample.track_name, sample.car_model, active_surface)
                if isinstance(best, (int, float)):
                    remembered = personal_bests.get(active_surface)
                    personal_bests[active_surface] = min(remembered, best) if remembered is not None else best
                available, loaded = loader.poll()
                if available:
                    candidate = loaded if compatible(loaded, sample, active_surface) else None
                    candidate_known = True
                    if loaded is not None and candidate is None:
                        loader.invalidate()
                # Beginner mode can use its first reference as soon as it loads.
                # Subsequent changes and normal-mode references still wait for a boundary.
                first_brake_reference = ((brake_cues is not None or beginner is not None)
                                         and not reference_selected_in_session
                                         and candidate is not None)
                if candidate_known and (token_changed or not detector.recording or first_brake_reference):
                    selected = candidate if compatible(candidate, sample, active_surface) else None
                    if selected is not None:
                        if reference is None or reference["id"] != selected["id"]:
                            # Already aligned in the worker; 1000-point validation
                            # happens once per changed reference, never per sample.
                            if first_brake_reference and detector.recording:
                                coach.set_benchmark(selected["profile"], selected["id"], invalidate_speech=False)
                            else:
                                coach.set_benchmark(selected["profile"], selected["id"])
                            saved_temperature = selected.get("track_temp")
                            current_temperature = sample.track_temp_c
                            saved_display = "未知" if saved_temperature is None else f"{saved_temperature:.1f}°C"
                            current_display = "未知" if current_temperature is None else f"{current_temperature:.1f}°C"
                            logger.info("参考圈 %s：%.3f 秒（历史 Lap %s，路面 %s，平均赛道温度 %s，当前 %s）",
                                        selected["id"], selected["lap_time"], selected.get("lap_number", "?"),
                                        active_surface, saved_display, current_display)
                            logger.info("参考来源：%s；记录日期 %s。",
                                        selected.get("source_name", "个人参考圈"),
                                        selected.get("recorded_at") or selected.get("created_at") or "未知")
                        reference = selected
                        reference_selected_in_session = True
                        if first_brake_reference and detector.recording:
                            pinned_references[detector.lap_token] = reference
                        no_reference_reported = False
                    else:
                        had_reference = reference is not None
                        reference = None
                        if had_reference:
                            coach.clear_benchmark()
                        if not no_reference_reported:
                            logger.info("暂无相同赛道、车型及路面的完整参考圈。")
                            no_reference_reported = True
                    candidate_known = False
                elif available and candidate is None and reference is None and not no_reference_reported:
                    logger.info("暂无相同赛道、车型及路面的完整参考圈。")
                    no_reference_reported = True
                if detector.recording:
                    pinned_references.setdefault(detector.lap_token, reference)
                # Keep only current and briefly pending completed-lap snapshots.
                for key in list(pinned_references):
                    if key < detector.lap_token - 3:
                        pinned_references.pop(key)
                review = reviewer.poll()
                if (review is not None and reference is not None and detector.recording
                        and review["current"]["session_id"] == sample.session_id
                        and review["current"].get("recording_token") == detector.lap_token - 1
                        and review["reference"]["id"] == reference["id"]):
                    coach.set_focus_targets(review["focus"], reference["id"])
                if review is not None:
                    emit("review", last_report=review.get("files", [None, None])[-1])
                if pending_feedback is not None:
                    message, expires = pending_feedback
                    if now > expires:
                        pending_feedback = None
                    elif (detector.recording and sample.speed_kmh >= min_coaching_speed_kmh
                          and getattr(sample, "brake", 1) < rules.lap_feedback.brake_max
                          and abs(getattr(sample, "steering", 10)) < rules.lap_feedback.steering_max
                          and coach.announce_feedback(message)):
                        pending_feedback = None
                if brake_cues is not None:
                    profile = reference["profile"] if reference is not None else None
                    brake_cues.set_reference(profile, (sample.track_name, sample.car_model, active_surface))
                    if detector.recording and detector._previous is not previous_sample:
                        brake_cues.observe(sample, detector.lap_token, announce_brake_cue)
                    elif not detector.recording:
                        brake_cues.suspend()
                if now >= next_coach:
                    if detector.recording and brake_cues is None and beginner is None:
                        advice = coach.analyze(sample) if pending_feedback is None else None
                        if isinstance(advice, str):
                            emit("advice", last_message=advice)
                    next_coach = now + 1 / coach_hz
                if beginner is None:
                    # Admit the independent pit event after this frame's lap/reference
                    # queue invalidations, even when no full lap or reference exists.
                    welcome_voice = settings()
                    welcome_details = getattr(reader, "connection_details", {})
                    welcome_details = welcome_details if isinstance(welcome_details, dict) else {}
                    live_pit = (getattr(sample, "on_pit_road", False)
                                and getattr(sample, "is_on_track", False)
                                and not getattr(sample, "is_replay", False)
                                and not getattr(sample, "is_paused", False)
                                and not getattr(sample, "is_ai_controlled", False)
                                and welcome_details.get("phase") not in (
                                    "paused", "replay", "waiting_game", "waiting_session", "unsupported", "stopped"))
                    fallback_stop = (game_id == "ac" and getattr(sample, "is_on_track", False)
                                     and not getattr(sample, "is_replay", False)
                                     and not getattr(sample, "is_paused", False)
                                     and not getattr(sample, "is_ai_controlled", False)
                                     and welcome_details.get("phase") not in (
                                         "paused", "replay", "waiting_game", "waiting_session", "unsupported", "stopped")
                                     and 0 <= sample.speed_kmh <= rules.welcome.fallback_speed_max
                                     and 0 <= sample.throttle <= rules.welcome.fallback_throttle_max)
                    welcome_location = fallback_stop if welcome_trigger == "session_stop" else live_pit
                    if ((welcome_context is not None and context != welcome_context)
                            or welcome_live_pit and not welcome_location):
                        cancel_welcome = getattr(coach, "cancel_welcome", None)
                        if callable(cancel_welcome):
                            cancel_welcome()
                        welcome_trigger = None
                    welcome_context, welcome_live_pit = context, welcome_location
                    welcome = pit_welcome.observe(
                        sample, voice_enabled=bool(welcome_voice.get("enabled", voice_enabled)),
                        customer_name=welcome_voice.get("customer_name"),
                        phase=welcome_details.get("phase"))
                    announce_welcome = getattr(coach, "announce_welcome", None)
                    if welcome is not None and callable(announce_welcome) and announce_welcome(welcome):
                        welcome_trigger = pit_welcome.last_trigger
                        welcome_live_pit = fallback_stop if welcome_trigger == "session_stop" else live_pit
                        logger.info("%s：%s", "会话停车欢迎" if welcome_trigger == "session_stop" else "维修区欢迎", welcome)
                        emit("welcome", last_message=welcome, welcome_trigger=welcome_trigger)
                if now >= next_ui:
                    current_time = getattr(sample, "current_lap_time", None)
                    timer_source = "game" if current_time is not None else "unavailable"
                    if (current_time is None and detector.recording
                            and isinstance(getattr(detector, "_start_clock", None), (int, float))):
                        current_time = max(0, detector._clock(sample) - detector._start_clock)
                        timer_source = "measured"
                    details = getattr(reader, "connection_details", {})
                    details = details if isinstance(details, dict) else {}
                    phase = ("recording" if detector.recording else details.get("phase") or
                             ("replay" if getattr(sample, "is_replay", False) else "pit"
                              if getattr(sample, "on_pit_road", False) else "paused"
                              if not getattr(sample, "is_on_track", True) else "waiting_line"))
                    label = {"recording": "记录完整圈", "live": "已连接，等待有效过线", "pit": "已连接，维修区",
                             "paused": "已连接，暂停驾驶", "replay": "已连接，回放中", "waiting_session": "等待驾驶会话"}.get(phase, "等待有效过线")
                    emit("telemetry", status=label, phase=phase,
                         status_details=details.get("detail", "已收到实时遥测。"),
                         connected=True, track_name=sample.track_name, car_model=sample.car_model,
                         recording=detector.recording, timer_source=timer_source,
                         surface=active_surface, surface_source=surface_source,
                         session_id=sample.session_id,
                         lap=sample.lap, current_lap_time=current_time, last_lap_time=last_valid_time,
                         track_length_m=getattr(sample, "track_length_m", None),
                         personal_best=personal_bests.get(active_surface), speed_kmh=sample.speed_kmh,
                         on_pit_road=bool(sample.on_pit_road), welcome_trigger=pit_welcome.last_trigger,
                         reference_time=reference["lap_time"] if reference else None,
                         reference_source=reference.get("source_name", "个人参考圈") if reference else "暂无有效参考")
                    next_ui = now + .5
                if now >= next_status:
                    logger.info("遥测：%.1f km/h，进度 %.1f%%，Lap %s，赛道 %s，车型 %s",
                                sample.speed_kmh, sample.lap_dist_pct * 100, sample.lap,
                                sample.track_name, sample.car_model)
                    next_status = now + 10
            elif now - last_data_at > detector.max_gap_s and not gap_reported:
                if brake_cues is not None:
                    brake_cues.suspend()
                detector.disconnect()
                coach.reset_lap()
                coach.clear_benchmark()
                reference = None
                candidate = None
                candidate_known = False
                pinned_references.clear()
                pending_feedback = None
                loader.invalidate()
                no_reference_reported = False
                gap_reported = True
                emit("status", status="数据暂停，等待恢复" if reader.is_connected else "等待游戏",
                     phase="waiting_session" if reader.is_connected else "waiting_game",
                     connected=False, reference_time=None, reference_source="暂无有效参考")
            if brake_cues is not None and sample is None and not reader.is_connected:
                brake_cues.suspend()
            if sample is None and now >= next_ui and (not reader.is_connected or now - last_data_at > detector.max_gap_s):
                details = getattr(reader, "connection_details", {})
                details = details if isinstance(details, dict) else {}
                phase = details.get("phase", "waiting_session" if reader.is_connected else "waiting_game")
                detail = details.get("detail", "等待新的游戏遥测；请进入驾驶会话。")
                if phase in ("live", "pit") and now - last_data_at > detector.max_gap_s:
                    phase = "waiting_session"
                    detail = "游戏连接仍打开，但实时遥测已暂停更新；正在等待恢复。"
                signature = (phase, detail)
                if signature != last_adapter_state:
                    emit("status", status={"waiting_game": "等待游戏", "waiting_session": "等待驾驶会话",
                                           "unsupported": "游戏版本不支持", "paused": "游戏暂停", "replay": "回放中"}.get(phase, "等待遥测"),
                         phase=phase, connected=False, status_details=detail, last_message=detail)
                    last_adapter_state = signature
                next_ui = now + .5
            if beginner is not None:
                played = beginner.update(time.monotonic(), sample, active_surface, reference,
                                         voice, completed_feedback)
                if played is not None:
                    event, text = played
                    logger.info("初级语音 %s：%s", event.rule, text)
                    emit("welcome" if event.rule == "欢迎" else "advice", last_message=text)
            if partial_fragments is not None:
                fragment_details = getattr(reader, "connection_details", {})
                fragment_phase = fragment_details.get("phase") if isinstance(fragment_details, dict) else None
                partial_fragments.observe(sample, recording=detector.recording, phase=fragment_phase, now=now)
            _poll_record_requests(record_requests, detector, exports, game_id, customer_id,
                                  live=reader.is_connected and now - last_data_at <= detector.max_gap_s
                                  and (stop_event is None or not stop_event.is_set()),
                                  fragment_source=partial_fragments)
            # Deadline-based sleep avoids spin waiting and burst catch-up after stalls.
            deadline += interval if reader.is_connected else max(interval, 0.25)
            delay = deadline - time.monotonic()
            if delay > 0:
                if stop_event is not None:
                    stop_event.wait(delay)
                else:
                    time.sleep(delay)
            else:
                deadline = time.monotonic()
    except KeyboardInterrupt:
        logger.info("正在退出，保存已经完成的圈。")
    finally:
        if beginner is not None:
            beginner.close()
        if brake_cues is not None:
            brake_cues.suspend()
        _cancel_record_requests(record_requests)
        if partial_fragments is not None:
            partial_fragments.reset()
        emit("status", status="正在停止并保存完整圈", phase="stopping", connected=False,
             status_details="正在关闭采集并保存完整圈；当前一句语音可能需要先结束。")
        for lap in detector.finish():
            submit_completed(lap)
        reader.shutdown()
        loader_ok = loader.close()
        writer_ok = writer.close()
        exports_ok = exports.close() if exports is not None else True
        review_ok = reviewer.close()
        voice_ok = coach.close(timeout=16.0)
        logger.info("退出：保存 %s 圈，写入失败 %s 圈，队列丢弃 %s 圈。",
                    writer.saved_count, writer.failed_count, dropped_laps)
        if not voice_ok:
            logger.warning("语音线程退出超时。")
        if not review_ok:
            logger.warning("复盘线程尚未完成，请查看报告目录。")
        logger.info("复盘：完成 %s 圈，失败 %s 圈，队列跳过 %s 圈。",
                    reviewer.completed_count, reviewer.failed_count, reviewer.dropped_count)
        shutdown_warning = not (loader_ok and writer_ok and review_ok and voice_ok and exports_ok)
        emit("stopped", status="已停止", phase="stopped", connected=False, reference_time=None,
             reference_source="未连接", saved_laps=writer.saved_count,
             pending_laps=writer.pending_count, failed_laps=writer.failed_count + dropped_laps,
             save_status="failed" if writer.failed_count or dropped_laps else "saved" if writer.saved_count else "idle",
             status_details="采集连接已关闭；部分后台任务关闭超时，请查看终端。" if shutdown_warning else "采集连接和后台处理已关闭。",
             shutdown_warning=shutdown_warning,
             last_message=f"停止完成：本次保存 {writer.saved_count} 圈，写入失败 {writer.failed_count} 圈。"
             + ("部分后台关闭超时，详情见终端。" if shutdown_warning else ""))
    return 0 if loader_ok and writer_ok and writer.failed_count == 0 and dropped_laps == 0 else 1


def main(argv: list[str] | None = None) -> int:
    rules = get_rules()
    parser = argparse.ArgumentParser(description="本地 Assetto Corsa 遥测记录与规则教练")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--demo", action="store_true", help="运行无游戏、无语音的合成数据演示")
    mode.add_argument("--test-voice", action="store_true", help="依次播放三句测试语音，不读取游戏或数据库")
    parser.add_argument("--demo-laps", type=int, default=3)
    parser.add_argument("--db", help="数据库路径，必须位于项目目录内")
    parser.add_argument("--game", choices=("ac",), default="ac", help="实时采集游戏")
    parser.add_argument("--hz", type=float, default=60, help="采集频率，10–120 Hz，推荐 30 或 60")
    parser.add_argument("--coach-hz", type=float, default=10, help="教练分析频率，1–30 Hz")
    parser.add_argument("--no-voice", action="store_true")
    parser.add_argument("--min-coaching-speed", type=float, default=rules.driving.min_coaching_speed_kmh,
                        help="低于该速度暂停训练建议，km/h，默认读取语音规则配置")
    parser.add_argument("--max-speed-deficit", type=float, default=rules.driving.max_speed_deficit_kmh,
                        help="高于该速度差暂停训练建议，km/h，默认读取语音规则配置")
    parser.add_argument("--duration", type=float, default=0, help="运行秒数，0 表示直到 Ctrl+C")
    parser.add_argument("--debug", action="store_true")
    args = parser.parse_args(argv)
    if not math.isfinite(args.hz) or not 10 <= args.hz <= 120:
        parser.error("--hz 必须为 10–120")
    if not math.isfinite(args.coach_hz) or not 1 <= args.coach_hz <= 30:
        parser.error("--coach-hz 必须为 1–30")
    if not math.isfinite(args.duration) or args.duration < 0:
        parser.error("--duration 必须为非负有限数")
    if not math.isfinite(args.min_coaching_speed) or args.min_coaching_speed < 0:
        parser.error("--min-coaching-speed 必须为非负有限数")
    if (not math.isfinite(args.max_speed_deficit)
            or args.max_speed_deficit <= rules.driving.speed_loss_threshold_kmh):
        parser.error("--max-speed-deficit 必须为大于速度差触发阈值的有限数")
    if not 1 <= args.demo_laps <= 100:
        parser.error("--demo-laps 必须为 1–100")
    if args.test_voice and args.no_voice:
        parser.error("--test-voice 与 --no-voice 不能同时使用")
    logging.basicConfig(level=logging.DEBUG if args.debug else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    try:
        if args.test_voice:
            return run_voice_test()
        db_path = (project_path(args.db) if args.db else project_path("work/demo_telemetry.db")
                   if args.demo else prepare_game_database(args.game))
        if args.demo:
            return run_demo(db_path, args.demo_laps, min_coaching_speed_kmh=args.min_coaching_speed,
                            max_speed_deficit_kmh=args.max_speed_deficit)
        return run_live(db_path, args.hz, min(args.hz, args.coach_hz), not args.no_voice, args.duration,
                        min_coaching_speed_kmh=args.min_coaching_speed,
                        max_speed_deficit_kmh=args.max_speed_deficit, game_id=args.game)
    except (ValueError, OSError) as exc:
        logger.error("无法启动：%s", exc)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
