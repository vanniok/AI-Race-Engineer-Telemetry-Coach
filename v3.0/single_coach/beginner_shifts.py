"""Beginner shift prompts using the recorded speed, engine RPM and gear."""

from collections import deque
from math import isfinite
from statistics import median

from .model import Durations, Frame, Settings, reached
from .voice_lines import DEFAULT_PHRASES


class BeginnerShifts:
    def __init__(self, settings: Settings, phrases=DEFAULT_PHRASES):
        self.settings = settings
        self.phrases = phrases
        self.gear = None
        self.rpm_per_kmh: dict[int, float] = {}
        self.pull: deque[Frame] = deque()
        self.timers = Durations()
        self.early_at = None
        self.limit_announced = False
        self.interrupt()

    def interrupt(self):
        self.pull.clear()
        self._ratio_break = float("-inf")
        self.timers.since.clear()
        self._clear_braking()

    def _clear_braking(self):
        self.braking = False
        self.brake_entry_speed = 0
        self.brake_gear = None
        self.brake_until = None
        self.downshift_announced = False

    def observe(self, frame: Frame, emit, *, allow_pit_upshift: bool = False, merging_from_pit: bool = False):
        if not self._usable(frame, allow_pit_upshift=allow_pit_upshift):
            self.interrupt()
            return
        rpm_ratio = frame.rpm / frame.max_rpm
        if frame.gear != self.gear or rpm_ratio < self.settings.upshift_rearm_ratio:
            self.early_at = None
            self.limit_announced = False
        if frame.gear != self.gear:
            self.gear = frame.gear
            self.pull.clear()
            self.timers.held("near_limit", False, frame.time, 0)

        cfg = self.settings
        steering_limit = (cfg.pit_merge_upshift_steering if merging_from_pit and frame.gear == 1
                          else cfg.straight_steering)
        within_ratio_steering = abs(frame.steering) <= steering_limit
        if not within_ratio_steering:
            # Do not let the expanded upshift history feed downshift ratio learning.
            self._ratio_break = frame.time
        regular_track_driving = not frame.in_pit and abs(frame.steering) <= cfg.straight_steering
        if frame.in_pit:
            self._clear_braking()
        else:
            self._observe_braking(frame)
            if self._downshift_window(frame) and not self.downshift_announced:
                self.downshift_announced = True
                emit("初3降挡", self.phrases["downshift"], window="downshift", priority=62, ttl=3)

        if frame.gear <= 0 or frame.throttle < self.settings.first_throttle or self.braking:
            self.pull.clear()
            self.timers.held("near_limit", False, frame.time, 0)
            return
        self.pull.append(frame)
        while frame.time - self.pull[0].time > .65:
            self.pull.popleft()
        if regular_track_driving and within_ratio_steering:
            self._learn_ratio(frame, rpm_ratio)
        self._observe_upshift(frame, rpm_ratio, emit)

    def _usable(self, frame: Frame, *, min_speed: float | None = None, allow_pit_upshift: bool = False) -> bool:
        cfg = self.settings
        if min_speed is None:
            min_speed = cfg.moving_speed
        return ((not frame.in_pit or (allow_pit_upshift and frame.gear == 1))
                and frame.auto_shift is False and frame.tyres_out == 0
                and frame.speed >= min_speed
                and frame.rpm is not None and isfinite(frame.rpm) and frame.rpm > 0
                and frame.max_rpm is not None and isfinite(frame.max_rpm) and frame.max_rpm > 0)

    def can_finish(self, frame: Frame, gear: int, window: str, *, allow_pit_upshift: bool = False) -> bool:
        return frame.gear == gear and self._usable(frame, min_speed=0, allow_pit_upshift=allow_pit_upshift)

    def _can_upshift(self, frame: Frame) -> bool:
        return (frame.max_gear is not None and 0 < frame.gear < frame.max_gear
                and frame.throttle >= self.settings.first_throttle
                and frame.brake < self.settings.brake_threshold)

    def _observe_upshift(self, frame, rpm_ratio, emit):
        cfg = self.settings
        near_limit_floor = cfg.upshift_limit_ratio
        if "near_limit" in self.timers.since:
            near_limit_floor = cfg.upshift_limit_release_ratio
        can_shift = self._can_upshift(frame)
        near_limit = self.timers.held("near_limit", can_shift and rpm_ratio >= near_limit_floor,
                                      frame.time, cfg.upshift_limit_s)
        if not can_shift or self.limit_announced:
            return
        if near_limit and (self.early_at is None or reached(frame.time - self.early_at, cfg.upshift_retry_s)):
            self.limit_announced = True
            emit("初3升挡", self.phrases["upshift_limit"], window="upshift_limit", priority=65, ttl=3)
        elif self.early_at is None and rpm_ratio >= cfg.upshift_rpm_ratio and not near_limit:
            anchor = next(sample for sample in self.pull if frame.time - sample.time <= .35)
            elapsed = frame.time - anchor.time
            if (reached(elapsed, cfg.upshift_hold_s) and frame.speed > anchor.speed
                    and frame.rpm > anchor.rpm):
                projected = frame.rpm + (frame.rpm - anchor.rpm) / elapsed * cfg.upshift_prediction_s
                if projected >= frame.max_rpm * cfg.upshift_limit_ratio:
                    self.early_at = frame.time
                    emit("初3升挡", self.phrases["upshift"], window="upshift", priority=65, ttl=3)

    def _learn_ratio(self, frame, rpm_ratio):
        samples = [sample for sample in self.pull if sample.time > self._ratio_break]
        start = samples[0]
        if (start.speed < 20 or frame.speed - start.speed < 3 or frame.time - start.time < .35
                or rpm_ratio >= self.settings.upshift_rpm_ratio):
            return
        ratios = [sample.rpm / sample.speed for sample in samples]
        estimate = median(ratios)
        if max(ratios) - min(ratios) <= estimate * .04:
            old = self.rpm_per_kmh.get(frame.gear)
            if old is None or abs(estimate - old) <= old * .08:
                self.rpm_per_kmh[frame.gear] = estimate

    def _observe_braking(self, frame):
        cfg = self.settings
        if frame.throttle >= cfg.first_throttle:
            self.braking = False
            self.brake_gear = self.brake_until = None
            return
        braking = frame.brake >= cfg.brake_threshold
        if braking and not self.braking and (self.brake_until is None or frame.time >= self.brake_until):
            self.brake_entry_speed = frame.speed
            self.brake_gear = frame.gear
            self.downshift_announced = False
        if self.brake_gear is not None and frame.gear != self.brake_gear:
            self.brake_gear = frame.gear
            if frame.gear > 0:
                self.downshift_announced = False
        if braking and self.brake_gear is not None and self.brake_entry_speed - frame.speed >= cfg.speed_drop:
            self.brake_until = frame.time + cfg.downshift_after_brake_s
        self.braking = braking

    def _downshift_window(self, frame):
        cfg = self.settings
        if (frame.gear < 2 or frame.gear != self.brake_gear or self.brake_until is None
                or frame.time >= self.brake_until or frame.throttle >= cfg.first_throttle
                or frame.speed < 20
                or frame.rpm > frame.max_rpm * cfg.downshift_current_ratio):
            return False
        current = self.rpm_per_kmh.get(frame.gear)
        lower = self.rpm_per_kmh.get(frame.gear - 1)
        if current is not None and lower is not None and 1.08 * current <= lower <= 2.5 * current:
            expected = frame.speed * current
            predicted = frame.speed * lower / frame.max_rpm
            return (abs(frame.rpm - expected) <= .10 * expected
                    and predicted <= cfg.downshift_max_target_ratio)
        return True

    def is_playable(self, frame: Frame, window: str, *, allow_pit_upshift: bool = False) -> bool:
        if not self._usable(frame, allow_pit_upshift=allow_pit_upshift):
            return False
        if frame.gear != self.gear:
            return False
        if window == "downshift":
            return self.downshift_announced and self._downshift_window(frame)
        if not self._can_upshift(frame):
            return False
        if window == "upshift_limit":
            return self.limit_announced and frame.rpm >= frame.max_rpm * self.settings.upshift_limit_release_ratio
        return self.early_at is not None and frame.rpm >= frame.max_rpm * self.settings.upshift_rpm_ratio
