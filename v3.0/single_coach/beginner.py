"""Pit-to-first-lap instruction, independent of valid-lap recording."""
from collections import deque

from .beginner_collisions import BeginnerCollisions
from .beginner_shifts import BeginnerShifts
from .model import Durations, Frame, Settings
from .voice_lines import DEFAULT_PHRASES


class Beginner:
    def __init__(self, settings: Settings, phrases=DEFAULT_PHRASES):
        self.settings = settings
        self.phrases = phrases
        self.started_in_pit: bool | None = None
        self.welcomed = False
        self.departed = False
        self.pit_seen = False
        self.pit_controls_ready = False
        self.start_prompted = False
        self.pedal_confirmed = False
        self.pedal_stage = "brake"
        self.pedal_count = 0
        self.pedal_armed = False
        self.instruction = ""
        self.instructed_at = 0.0
        self.repeated = False
        self.first_turn = False
        self.plain_taught = False
        self.first_lap = False
        self.last_praise = float("-inf")
        self.praise_lap = -1
        self.praised = 0
        self.recovered_lap = -1
        self.completed_recoveries = 0
        self.shifts = BeginnerShifts(settings, phrases)
        self.collisions = BeginnerCollisions(settings, phrases)
        self.suspend()

    def suspend(self, reason="采集已暂停"):
        self.shifts.interrupt()
        self.collisions.suspend(reason)
        self.timers = Durations()
        self.brake_was_low = False
        self.pedal_armed = False
        self.brake_held_on_entry = None
        self.went_off = False
        self.used_reverse = False
        self.recovery_instructions: set[str] = set()
        self.approach_speeds = deque()
        self.turn_confirmed = False
        self.instruction = ""
        self.repeated = False

    def observe(self, frame: Frame, lap: int, has_reference: bool, emit):
        cfg = self.settings
        time = frame.time
        if self.started_in_pit is None:
            self.started_in_pit = frame.in_pit and frame.speed <= cfg.stationary_speed
        self.pit_seen |= frame.in_pit
        if frame.in_pit:
            self.collisions.suspend("回到维修区")
            self.timers.held("out_of_pit", False, time, 0)
            self._clear_recovery(time)
            self._clear_turn(time)
            if frame.speed > cfg.stationary_speed or self.departed:
                self.instruction = ""
            stopped = frame.speed <= cfg.stationary_speed
            stationary = self.timers.held("stopped", stopped, time, cfg.pit_stationary_s)
            if not stopped:
                self._reset_pedal_observation(time)
                self.timers.held("pit_controls", False, time, 0)
            if stopped and self.started_in_pit and not self.departed:
                self._observe_pit_controls(frame, stationary, emit)
            if (not self.departed and self.timers.held("moving", frame.gear > 0
                    and frame.speed >= cfg.moving_speed, time, cfg.moving_s)):
                self.departed = True
                self.instruction = ""
                emit("初4", self.phrases["moving"], window="moving",
                     priority=40, ttl=20)
            self.shifts.observe(frame, emit, allow_pit_upshift=self.departed,
                                merging_from_pit=self.merging_from_pit)
            return

        self.timers.held("stopped", False, time, 0)
        self.timers.held("moving", False, time, 0)
        self.timers.held("pit_controls", False, time, 0)
        if self.brake_held_on_entry is not None:
            self._reset_pedal_observation(time)
        if not self.welcomed and self.pit_seen and self.timers.held(
                "out_of_pit", frame.speed >= cfg.moving_speed and frame.gear > 0, time, cfg.pit_exit_s):
            self.departed = True
            self.instruction = ""
            self.welcomed = True
            emit("初4", self.phrases["pit_exit"], window="steady", priority=32, ttl=20,
                 engineering=self.phrases["pit_exit_engineer"])
            emit("初4导航", self.phrases["racing_line"],
                 window="steady", priority=31, ttl=30)

        collision_recovery = self.collisions.observe(frame, emit)
        if self._guide_recovery(frame, lap, emit, quiet=collision_recovery) or collision_recovery:
            self.shifts.interrupt()
            return
        self.shifts.observe(frame, emit, merging_from_pit=self.merging_from_pit)
        if not has_reference:
            self._guide_turn(frame, lap, emit)

    @property
    def merging_from_pit(self):
        return self.departed and self.pit_seen and not self.welcomed

    def awaiting_start(self, frame):
        # Original AC can report LIVE while its pit menu holds the brake down.
        cfg = self.settings
        return (not self.pit_controls_ready and frame.in_pit and frame.gear == 0
                and frame.speed <= cfg.stationary_speed and frame.brake >= .99
                and frame.throttle <= cfg.pedal_low and abs(frame.steering) <= .02)

    def _observe_pit_controls(self, frame, stationary, emit):
        if not self.pit_controls_ready:
            # AC may briefly publish reverse and zero brake while loading a pit session.
            if not stationary and not self.start_prompted:
                return
            self.pit_controls_ready = self.timers.held(
                "pit_controls", not self.awaiting_start(frame), frame.time,
                self.settings.pedal_confirmation_s)
        if not self.pit_controls_ready:
            if self.awaiting_start(frame) and not self.start_prompted:
                self.start_prompted = True
                emit("初0", self.phrases["pit_start"], window="pit_start",
                     priority=85, ttl=12)
            return
        cfg = self.settings
        if self.brake_held_on_entry is None:
            self.brake_held_on_entry = frame.brake >= cfg.pedal_confirmation
        self.brake_was_low |= frame.brake < cfg.pedal_low
        if stationary:
            self._teach_pit(frame, emit)

    def _guide_recovery(self, frame, lap, emit, *, quiet=False):
        cfg = self.settings
        time = frame.time
        if not self.went_off and self.timers.held("off", frame.tyres_out == 4, time, cfg.out_s):
            self.went_off = True
            self._clear_turn(time)
            if not quiet:
                self._recovery_instruction("off_notice", self.phrases["off_track"], emit, priority=95)
        if not self.went_off:
            return False
        self.used_reverse |= frame.gear < 0 and frame.tyres_out is not None and frame.tyres_out > 0
        if not quiet and self.timers.held("recovery_stop", self.recovery_window(frame, "off_shift"), time, cfg.out_s):
            self._recovery_instruction(
                "off_shift", self.phrases["off_track_shift"], emit)
        if not quiet and self.recovery_window(frame, "off_reverse"):
            self._recovery_instruction(
                "off_reverse", self.phrases["off_track_reverse"], emit)
        if not quiet and self.timers.held("recovery_return", frame.gear < 0
                            and self.recovery_window(frame, "off_return"), time, cfg.out_s):
            self._recovery_instruction(
                "off_return", self.phrases["back_on_track_reverse"], emit)
        if self.timers.held("back", frame.tyres_out == 0
                and frame.speed >= cfg.moving_speed and frame.gear > 0
                and abs(frame.steering) <= cfg.straight_steering, time, cfg.recovered_s):
            already_guided_back = "off_return" in self.recovery_instructions
            self._clear_recovery(time)
            self.completed_recoveries += 1
            if lap != self.recovered_lap:
                self.recovered_lap = lap
                if not quiet and not already_guided_back:
                    emit("初7", self.phrases["back_on_track"], priority=60, ttl=4)
            if self.completed_recoveries == 2:
                emit("初7复习", self.phrases["recovery_review"], window="recovery_review",
                     priority=50, ttl=20)
        return True

    def _clear_recovery(self, time):
        self.went_off = False
        self.used_reverse = False
        self.recovery_instructions.clear()
        for name in ("off", "back", "recovery_stop", "recovery_return"):
            self.timers.held(name, False, time, 0)

    def _recovery_instruction(self, window, message, emit, priority=90):
        if window not in self.recovery_instructions:
            self.recovery_instructions.add(window)
            emit("初7", message, window=window, priority=priority, ttl=6)

    def recovery_window(self, frame, window):
        if not self.went_off or frame.in_pit or frame.tyres_out is None:
            return False
        if window == "off_return":
            return frame.tyres_out == 0 and frame.gear <= 0
        if frame.tyres_out == 0:
            return False
        if window == "off_shift":
            return not self.used_reverse and frame.gear >= 0 and frame.speed <= self.settings.stationary_speed
        if window == "off_reverse":
            return (frame.gear < 0 and frame.speed <= self.settings.moving_speed
                    and frame.throttle <= self.settings.low_throttle)
        return window == "off_notice"

    def _reset_pedal_observation(self, time):
        self.brake_held_on_entry = None
        self.brake_was_low = False
        self.pedal_armed = False
        self.timers.held("pedal", False, time, 0)
        self.timers.held("neutral_rev", False, time, 0)

    def _teach_pit(self, frame, emit):
        cfg = self.settings
        if not self.pedal_confirmed and frame.gear == 0:
            brake = self.pedal_stage == "brake"
            value = frame.brake if brake else frame.throttle
            threshold = cfg.pedal_confirmation if brake else cfg.first_throttle
            message = self.phrases["brake_intro"] if brake else self.phrases["throttle_intro"]
            name = self.phrases["brake_name"] if brake else self.phrases["throttle_name"]
            retry = self.phrases["pedal_retry_second" if self.pedal_count else "pedal_retry_first"].format(pedal=name)
            self._instruction("pedal", "初1", message, retry, frame, emit)
            if value < cfg.pedal_low:
                self.pedal_armed = True
            if self.timers.held("pedal", self.pedal_armed and value >= threshold,
                                frame.time, cfg.pedal_confirmation_s):
                self.pedal_armed = False
                self.pedal_count += 1
                if self.pedal_count == 1:
                    emit("初2", self.phrases["pedal_confirmed_once"].format(pedal=name),
                         window="stationary", priority=55, ttl=8)
                elif brake:
                    self.pedal_stage = "throttle"
                    self.pedal_count = 0
                    self.instruction = ""
                    emit("初2", self.phrases["brake_complete"],
                         window="stationary", priority=55, ttl=8)
                else:
                    self.pedal_confirmed = True
                    self.instruction = ""
                    emit("初2", self.phrases["throttle_complete"],
                         window="stationary", priority=55, ttl=8)
                self.timers.held("pedal", False, frame.time, 0)
            return
        if not self.pedal_confirmed and frame.gear > 0:
            self.pedal_confirmed = True
        if not self.pedal_confirmed:
            self.instruction = ""
            return
        if frame.throttle >= cfg.first_throttle:
            self.instruction = ""
            return
        if frame.gear == 0 and frame.auto_shift is False:
            self._instruction("gear", "初3", self.phrases["shift_first"],
                              self.phrases["shift_retry"], frame, emit)
        elif frame.gear > 0 or (frame.gear == 0 and frame.auto_shift is True):
            message = self.phrases["drive_in_first"] if frame.gear == 1 else self.phrases["drive"]
            self._instruction("drive", "初3", message, self.phrases["drive_retry"], frame, emit)
        else:
            self.instruction = ""

    def _instruction(self, stage, rule, first, retry, frame, emit):
        if self.instruction != stage:
            self.instruction, self.instructed_at, self.repeated = stage, frame.time, False
            emit(rule, first, window=stage, ttl=self.settings.retry_s)
        elif not self.repeated and frame.time - self.instructed_at >= self.settings.retry_s:
            self.repeated = True
            emit(rule, retry, window=stage, ttl=4)

    def _clear_turn(self, time):
        self.approach_speeds.clear()
        self.turn_confirmed = False
        for name in ("plain", "turn", "turn_exit"):
            self.timers.held(name, False, time, 0)

    def _guide_turn(self, frame, lap, emit):
        cfg = self.settings
        if frame.gear <= 0 or frame.tyres_out != 0 or frame.speed < cfg.moving_speed:
            self._clear_turn(frame.time)
            return
        if self.timers.held("plain", abs(frame.steering) <= cfg.straight_steering
                and frame.brake < cfg.brake_threshold, frame.time, cfg.steady_s):
            if not self.plain_taught:
                self.plain_taught = True
                emit("初5", self.phrases["turn_intro"], ttl=6)
        if self.first_turn:
            return
        while self.approach_speeds and frame.time - self.approach_speeds[0][0] > cfg.turn_approach_s:
            self.approach_speeds.popleft()
        if not self.turn_confirmed and abs(frame.steering) <= cfg.straight_steering:
            self.approach_speeds.append((frame.time, frame.speed))
        turning = self.timers.held("turn", abs(frame.steering) >= cfg.turn_steering,
                                   frame.time, cfg.turn_s)
        if turning and any(speed - frame.speed >= cfg.speed_drop for _, speed in self.approach_speeds):
            self.turn_confirmed = True
        if self.timers.held("turn_exit", self.turn_confirmed and frame.brake < cfg.brake_threshold
                and abs(frame.steering) <= cfg.straight_steering, frame.time, cfg.steady_s):
            self.first_turn = True
            message = (self.phrases["turn_praise"] if frame.throttle >= cfg.first_throttle
                       else self.phrases["turn_accelerate"])
            self.praise("初5", message, frame, lap, emit, window="accelerate"
                        if frame.throttle < cfg.first_throttle else "steady")

    def praise(self, rule, message, frame, lap, emit, window="steady"):
        if lap != self.praise_lap:
            self.praise_lap, self.praised = lap, 0
        if self.praised < self.settings.praise_limit and frame.time - self.last_praise >= self.settings.praise_gap:
            self.last_praise = frame.time
            self.praised += 1
            emit(rule, message, ttl=4, window=window)
