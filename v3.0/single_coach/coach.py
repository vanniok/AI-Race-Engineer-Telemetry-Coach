"""Single-driver rules and a time-bound speech queue."""
from dataclasses import replace
from math import isfinite

from .reference import interpolate, reference_for
from .beginner import Beginner
from .beginner_collisions import log_collision_voice
from .model import Context, Durations, Event, Frame, Lap, Point, Reference, Settings, reached
from .voice_lines import DEFAULT_PHRASES


SHIFT_WINDOWS = ("upshift", "upshift_limit", "downshift")


class SingleCoach:
    def __init__(self, settings=Settings(), *, standalone_lap_feedback=False, phrases=DEFAULT_PHRASES):
        self.settings = settings
        self.standalone_lap_feedback = standalone_lap_feedback
        self.phrases = dict(phrases)
        self.generation = 0
        self.context: Context | None = None
        self.reset()

    def reset(self):
        if self.context is not None:
            self.log_collision_end("切换会话")
        self.generation += 1
        self.context = None
        self.beginner = Beginner(self.settings, self.phrases)
        self.reference: Reference | None = None
        self.lap = 0
        self.completed: Lap | None = None
        self.first_line = False
        self.welcome_armed = True
        self.welcomed = False
        self.has_moved = False
        self._reference_identity = None
        self.pending: list[Event] = []
        self.last: Frame | None = None
        self._muted = False
        self.suspended = True
        self.suspension_reason = None
        self._clear_lap()

    def _clear_lap(self):
        self._points: list[Point] = []
        self._valid_lap = False
        self._preview_used: set[tuple[int, int]] = set()
        self._brake_intervals: list[tuple[float, float]] = []
        self._brake_from: float | None = None
        self._upcoming = False
        self._timers = Durations()
        self._steady = False

    def suspend(self, reason=None):
        if self.suspended:
            if reason != "stale":
                self.suspension_reason = reason
            return
        self.generation += 1
        self.last = None
        self.suspended = True
        self.suspension_reason = reason
        detail = "遥测中断" if reason == "stale" else "采集已暂停"
        self._log_pending_collisions(detail)
        self.pending.clear()
        self.beginner.suspend(detail)
        self._clear_lap()

    def _log_pending_collisions(self, reason):
        for event in self.pending:
            log_collision_voice(event.collision_id, event.window, "排队后跳过", reason)

    def log_collision_end(self, reason):
        self._log_pending_collisions(reason)
        self.beginner.collisions.log_end(reason)

    def expire(self, now):
        if self.last is not None and now - self.last.time > self.settings.gap:
            self.suspend("stale")

    def observe(self, frame: Frame, context: Context, reference: Reference | None = None,
                *, muted: bool = False, official_feedback: str | None = None):
        """Advance on a fresh frame. Retrieve a playable event separately."""
        if self.context is None or self.context.session_key != context.session_key:
            self.reset()
        elif self.context.surface != context.surface:
            self.suspend()
        self.context = context
        self.completed = None
        if muted and not self._muted:
            self.generation += 1
        self._muted = muted
        if muted:
            self._log_pending_collisions("语音已关闭")
            self.pending.clear()
        if (context.mode != "beginner" or not frame.driving
                or not all(isfinite(x) for x in (frame.time, frame.progress, frame.speed,
                                                frame.throttle, frame.brake, frame.steering))
                or not 0 <= frame.progress <= 1 or not 0 <= frame.throttle <= 1
                or not 0 <= frame.brake <= 1 or frame.speed < 0):
            self.suspend()
            return

        previous = self.last
        if previous is not None:
            if frame.tick == previous.tick:
                self.expire(frame.time)
                return
            if not 0 < frame.time - previous.time <= self.settings.gap + 1e-8:
                self.suspend("stale")
                previous = None

        self.last = frame
        if previous is not None and frame.gear != previous.gear:
            self.pending = [event for event in self.pending if event.window != "downshift"]
        self.suspended = False
        self.suspension_reason = None
        compatible = reference if reference and reference.matches(context, frame.track_length) else None
        identity = (compatible.key, compatible.version) if compatible else None
        if identity != self._reference_identity:
            self.generation += 1
            self._reference_identity = identity
            self.reference = reference_for(compatible, self.settings) if compatible else None
            self._preview_used.clear()
            self.pending = [item for item in self.pending
                            if item.rule != "初6"]
        cfg = self.settings
        steady = (not frame.in_pit and frame.gear > 0 and frame.speed >= cfg.moving_speed
                  and frame.tyres_out == 0 and frame.brake < cfg.brake_threshold
                  and abs(frame.steering) <= cfg.straight_steering)
        self._steady = self._timers.held("steady", steady, frame.time, cfg.steady_s)

        self._welcome(frame)
        was_off = self.beginner.went_off
        self.beginner.observe(frame, self.lap, bool(self.reference), self._emit)
        if self.beginner.went_off and not was_off and not self.beginner.collisions.active:
            self.generation += 1
        if previous is not None:
            self._track(previous, frame, official_feedback)
        if not frame.in_pit and not self.beginner.went_off and not self.beginner.collisions.active:
            self._previews(previous, frame)
        self._prune_pending()

    def _emit(self, rule, message, *, window="steady", priority=30, ttl=4, corner=None,
              remaining=None, engineering=None, collision_id=None):
        if self._muted:
            log_collision_voice(collision_id, window, "未排队", "语音已关闭")
            return
        now = self.last.time
        event = Event(rule, message, self.lap, now, now + ttl, priority, window, corner,
                      remaining, engineering, collision_id)
        if rule == "初2":
            self.pending = [other for other in self.pending if other.rule != "初1"]
        if window == "upshift_limit":
            self.pending = [other for other in self.pending if other.window != "upshift"]
        # One message for each individual action, even when a retry becomes due.
        if collision_id is not None:
            for other in self.pending:
                if (other.rule, other.window, other.corner) == (rule, window, corner):
                    log_collision_voice(other.collision_id, other.window, "排队后跳过", "被新提示替换")
        self.pending = [other for other in self.pending
                        if (other.rule, other.window, other.corner) != (rule, window, corner)]
        self.pending.append(event)
        log_collision_voice(collision_id, window, "已排队")

    def _welcome(self, frame):
        self.has_moved |= frame.speed >= self.settings.moving_speed
        if frame.in_pit:
            self._timers.held("welcome_exit", False, frame.time, 0)
            self._timers.held("fallback_welcome", False, frame.time, 0)
            if self.welcome_armed and self._timers.held("welcome", frame.speed < 20, frame.time, .5):
                self.welcome_armed = False
                self.welcomed = True
                self._emit("欢迎", self.phrases["welcome"], window="pit_welcome", priority=90, ttl=5,
                           engineering=self.phrases["welcome_engineer"])
        else:
            self._timers.held("welcome", False, frame.time, 0)
            if self._timers.held("welcome_exit", frame.speed >= 5, frame.time, 2):
                self.welcome_armed = True
            if not self.welcomed and not self.has_moved and self._timers.held(
                    "fallback_welcome", frame.speed <= 1 and frame.throttle <= .05, frame.time, 2):
                self.welcomed = True
                self.welcome_armed = False
                self._emit("欢迎", self.phrases["welcome"], window="fallback_welcome", priority=90, ttl=5)

    def _track(self, before, after, official_feedback):
        delta = after.progress - before.progress
        count = after.completed_laps - before.completed_laps
        wrap = before.progress > .8 and after.progress < .2 and 0 <= count <= 1
        forward_delta = delta + int(wrap)
        dt = after.time - before.time
        length = after.track_length
        expected = (max(after.speed, before.speed) / 3.6 * dt / length
                    if length is not None and isfinite(length) and length > 0 else 0)
        if (before.in_pit or after.in_pit or after.gear < 0 or before.gear < 0
                or not 0 <= count <= 1 or forward_delta < -.002
                or forward_delta > min(.10, max(.005, expected * 3 + .002))):
            if self._points or self._brake_intervals:
                self._clear_lap()
                self.pending = [e for e in self.pending
                                if e.window not in ("preview", "steady", "accelerate", "lap_start")]
            return
        if wrap:
            if after.gear <= 0 or after.speed < self.settings.moving_speed:
                self._clear_lap()
                return
            self._cross(before, after, official_feedback)
        if not self._points:
            return
        self._valid_lap &= after.lap_valid
        if after.progress <= self._points[-1].progress:
            return
        self._points.append(self._point(after))

    @staticmethod
    def _point(frame):
        return Point(frame.progress, frame.time, frame.speed, frame.throttle, frame.brake, frame.steering)

    def _cross(self, before, after, official_feedback):
        # 1.0 and 0.0 may both be published as the exact finish position.
        left = self._point(before)
        right = replace(self._point(after), progress=after.progress + 1)
        boundary = interpolate(left, right, 1.0) if right.progress > left.progress else left
        boundary = replace(boundary, progress=1.0)
        if self._points:
            if self._points[-1].progress < 1:
                self._points.append(boundary)
            points = tuple(self._points)
            if len(points) >= 10 and points[-1].time - points[0].time >= 10:
                self.completed = Lap(self.lap, points, self._valid_lap and before.lap_valid)
        self.lap += 1
        self._log_pending_collisions("过线清理队列")
        self.pending = [e for e in self.pending if e.window in ("preview", "recovery_review")]
        if self.completed and self.completed.valid and not official_feedback and self.standalone_lap_feedback:
            minutes, seconds = divmod(self.completed.time, 60)
            official_feedback = self.phrases["lap_time"].format(minutes=int(minutes), seconds=seconds)
        if self.completed and not self.beginner.first_lap:
            self.beginner.first_lap = True
            timing = (official_feedback + " " if self.completed.valid and official_feedback else "")
            self._emit("初8", self.phrases["first_lap_finish"].format(lap_feedback=timing), ttl=9)
        elif not self.first_line and not self.completed:
            self.first_line = True
            self._emit("初8", self.phrases["timed_lap_start"], window="lap_start", ttl=6)
        elif self.completed:
            if not self.completed.valid:
                message = self.phrases["invalid_lap_finish"]
            else:
                prefix = official_feedback + " " if official_feedback else ""
                message = self.phrases["lap_finish"].format(lap_feedback=prefix)
            self._emit("初9", message, ttl=7)
        previews = {key for key in self._preview_used if key[0] == self.lap}
        brake_intervals = self._brake_intervals
        brake_from = self._brake_from
        brake_since = self._timers.since.get("brake")
        self._clear_lap()
        self._preview_used = previews
        if self.reference:
            cfg = self.settings
            window_start = self.lap * self.reference.length - cfg.preview_m - cfg.tolerance_m
            self._brake_intervals = [(start, end) for start, end in brake_intervals if end >= window_start]
            self._brake_from = brake_from
            if brake_since is not None:
                self._timers.since["brake"] = brake_since
        self._points.append(replace(boundary, progress=0.0))
        self._valid_lap = after.lap_valid

    def _previews(self, before, frame):
        was_upcoming = self._upcoming
        self._upcoming = False
        ref = self.reference
        if not ref or frame.gear <= 0 or before is None or before.in_pit:
            return
        cfg = self.settings
        forward = (frame.progress - before.progress) % 1
        if forward <= 0 or forward > .03 or frame.speed < cfg.moving_speed or frame.tyres_out != 0:
            return
        now = frame.progress * ref.length + self.lap * ref.length
        brake_sustained = self._timers.held("brake", frame.brake >= cfg.brake_threshold,
                                            frame.time, cfg.brake_hold)
        if frame.brake >= cfg.brake_threshold:
            start = now if self._brake_from is None else self._brake_from
            self._brake_from = start
            if brake_sustained:
                if self._brake_intervals and self._brake_intervals[-1][0] == start:
                    self._brake_intervals[-1] = start, now
                else:
                    self._brake_intervals.append((start, now))
        else:
            self._brake_from = None
        for index, corner in enumerate(ref.corners):
            remaining = (corner.brake_point - frame.progress) % 1 * ref.length
            if not 0 < remaining <= cfg.preview_m + cfg.tolerance_m:
                continue
            if not was_upcoming:
                self.pending = [event for event in self.pending if event.rule not in ("初5", "初7")]
                was_upcoming = True
            self._upcoming = True
            key = self.lap + int(corner.brake_point < frame.progress), index
            if self._braked_in_preview(now, remaining):
                self._preview_used.add(key)
                self.pending = [event for event in self.pending
                                if event.window != "preview" or event.corner != index]
                continue
            if key in self._preview_used:
                continue
            if frame.brake >= cfg.brake_threshold or abs(frame.steering) > cfg.turn_steering:
                if remaining <= cfg.latest_m:
                    self._preview_used.add(key)
                continue
            if remaining < cfg.latest_m:
                self._preview_used.add(key)
                continue
            self._preview_used.add(key)
            self._emit("初6", self.phrases["brake_preview"], priority=80,
                       window="preview", corner=index, remaining=remaining,
                       engineering=self.phrases["brake_preview_engineer"])
            return

    def _braked_in_preview(self, distance, remaining):
        window_start = distance + remaining - self.settings.preview_m - self.settings.tolerance_m
        return any(end >= window_start for _, end in self._brake_intervals)

    def _valid(self, event, *, playback_gear=None):
        frame = self.last
        if frame is None or self._muted or frame.time >= event.expires:
            return False
        collisions = self.beginner.collisions
        if event.window.startswith("collision_"):
            return not self.collision_preempts(event) and collisions.can_play(frame, event.window, event.message)
        if collisions.active:
            return False
        stationary = frame.in_pit and frame.speed <= self.settings.stationary_speed
        if event.window.startswith("off_"):
            return self.beginner.recovery_window(frame, event.window)
        if self.beginner.went_off:
            return False
        if event.window == "pit_start":
            return self.beginner.awaiting_start(frame)
        if event.window in ("pedal", "gear", "drive", "neutral"):
            return stationary and event.window == self.beginner.instruction
        if event.window == "stationary":
            return stationary
        if event.window == "pit_welcome":
            return frame.in_pit and frame.speed < 20
        if event.window == "fallback_welcome":
            return not frame.in_pit and frame.speed <= 1 and frame.throttle <= .05
        if event.window == "moving":
            return frame.speed >= self.settings.moving_speed and frame.gear > 0
        if event.window in SHIFT_WINDOWS:
            if self._upcoming:
                return False
            shifts = self.beginner.shifts
            is_upshift = event.window in ("upshift", "upshift_limit")
            allow_pit_upshift = is_upshift and self.beginner.departed
            return (shifts.is_playable(frame, event.window, allow_pit_upshift=allow_pit_upshift)
                    or (playback_gear is not None and event.window in ("upshift", "downshift")
                        and shifts.can_finish(frame, playback_gear, event.window,
                                              allow_pit_upshift=allow_pit_upshift)))
        if event.window == "recovery_review":
            return not frame.in_pit
        if event.window == "preview":
            ref = self.reference
            if not ref or frame.in_pit or event.lap not in (self.lap, self.lap - 1) or frame.tyres_out != 0:
                return False
            remaining = (ref.corners[event.corner].brake_point - frame.progress) % 1 * ref.length
            distance = (self.lap + frame.progress) * ref.length
            return (self.settings.latest_m <= remaining <= event.remaining + 1e-8
                    and not self._braked_in_preview(distance, remaining))
        return not frame.in_pit and event.lap == self.lap

    def _playable(self, event):
        if event.window == "lap_start":
            return self.last.gear > 0 and self.last.speed >= self.settings.moving_speed
        if event.window == "preview":
            return (self.last.brake < self.settings.brake_threshold
                    and abs(self.last.steering) <= self.settings.turn_steering)
        if event.window in ("steady", "accelerate", "recovery_review"):
            return (self._steady and not self._upcoming and
                    (event.window != "accelerate" or self.last.throttle < self.settings.first_throttle))
        return True

    def _prune_pending(self, now=None):
        kept = []
        for event in self.pending:
            expired = now is not None and not now < event.expires
            if not expired and self._valid(event):
                kept.append(event)
            else:
                log_collision_voice(event.collision_id, event.window, "排队后跳过",
                                    "提示已过期" if expired else "当前车况或撞车状态不再符合条件")
        self.pending = kept

    def pop_ready(self, now: float) -> Event | None:
        self.expire(now)
        self._prune_pending(now)
        ready = [e for e in self.pending if self._playable(e)]
        if not ready:
            return None
        event = max(ready, key=lambda item: item.priority)
        self.pending.remove(event)
        return event

    def is_playable(self, event: Event, *, playback_gear: int | None = None) -> bool:
        return self._valid(event, playback_gear=playback_gear) and self._playable(event)

    def collision_preempts(self, event: Event) -> bool:
        impact = self.beginner.collisions.impact_at
        return impact is not None and event.created < impact and event.window not in SHIFT_WINDOWS

    def shift_preempts(self, event: Event, now: float) -> bool:
        if event.window not in ("steady", "accelerate") or event.rule not in ("初4", "初4导航", "初5"):
            return False
        return any(pending.window in SHIFT_WINDOWS and pending.priority > event.priority
                   and now < pending.expires and self.is_playable(pending) for pending in self.pending)
