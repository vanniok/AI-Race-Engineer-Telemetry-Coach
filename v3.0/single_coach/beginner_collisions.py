"""Two beginner prompts after a confirmed wall collision."""
from collections import deque
from dataclasses import dataclass
import logging
from uuid import uuid4

from .model import Durations


logger = logging.getLogger(__name__)
_RECOVERY_TIMEOUT = 30


@dataclass
class Contact:
    id: str
    deadline: float
    baseline_speed: float
    drop: float = 0


def log_collision_voice(collision_id, window, status, detail=""):
    if collision_id is not None:
        logger.info("初级撞车 [%s] %s %s%s", collision_id, window, status,
                    f"：{detail}" if detail else "")


class BeginnerCollisions:
    def __init__(self, settings, phrases):
        self.settings = settings
        self.phrases = phrases
        self.count = 0
        self._feed_available = None
        self._candidate = None
        self.impact_at = None
        self.suspend()

    def suspend(self, reason="采集已暂停"):
        self.log_end(reason)
        self._sequence = None
        self._speeds = deque()
        self._candidate = None
        self._last_contact = float("-inf")
        self._clear()

    def _clear(self):
        self.impact_at = None
        self._impact_id = None
        self._announced = False
        self._reverse_guided = False
        self._queued = None
        self._timers = Durations()

    @property
    def active(self):
        return self.impact_at is not None

    def _log_decision(self, confirmed, reason):
        contact = self._candidate
        logger.info("初级撞车 [%s] 判定%s：窗口内最大降速 %.1f km/h，门槛 8 km/h，%s。",
                    contact.id, "确认" if confirmed else "未确认", contact.drop, reason)

    def _log_recovery_end(self, reason):
        if self.active and not self._reverse_guided:
            stage = "collision_reverse" if self._announced else "collision_notice"
            log_collision_voice(self._impact_id, stage, "结束且未开播", reason)

    def log_end(self, reason):
        if self._candidate is not None:
            self._log_decision(False, reason)
        self._log_recovery_end(reason)

    def observe(self, frame, emit):
        self._speeds.append((frame.time, frame.speed))
        while self._speeds[0][0] < frame.time - 0.3:
            self._speeds.popleft()
        previous, self._sequence = self._sequence, frame.collision_sequence
        available = self._sequence is not None
        if available != self._feed_available:
            self._feed_available = available
            logger.info("初级撞车 CSP 接触计数%s，当前值 %s。",
                        "可读" if available else "不可读", self._sequence)
        elif available and previous is None:
            logger.info("初级撞车 CSP 接触计数重新建立基线，当前值 %d。", self._sequence)
        if previous is not None and self._sequence is not None and previous != self._sequence:
            contact_id = uuid4().hex[:12]
            logger.info("初级撞车 [%s] 收到 CSP 接触：计数 %d→%d，遥测时间 %.3f，赛道进度 %.1f%%，"
                        "车速 %.1f km/h。", contact_id, previous, self._sequence,
                        frame.time, frame.progress * 100, frame.speed)
            if frame.time - self._last_contact >= 0.8:
                if self._candidate is not None:
                    self._log_decision(False, "0.3 秒窗口已结束")
                self._candidate = Contact(contact_id, frame.time + 0.3,
                                          max(speed for _, speed in self._speeds))
            else:
                logger.info("初级撞车 [%s] 判定跳过：距上次接触 %.3f 秒，小于 0.8 秒去重间隔。",
                            contact_id, frame.time - self._last_contact)
            self._last_contact = frame.time
        if self._candidate is not None and frame.time > self._candidate.deadline:
            self._log_decision(False, "0.3 秒窗口已结束")
            self._candidate = None
        if self._candidate is not None:
            contact = self._candidate
            drop = contact.baseline_speed - frame.speed
            contact.drop = max(contact.drop, drop)
            if drop >= 8:
                self._log_decision(True, f"撞车第 {self.count + 1} 次")
                self._candidate = None
                self._log_recovery_end("被新确认的撞车替换")
                self._clear()
                self.impact_at = frame.time
                self._impact_id = contact.id
                self.count += 1
                log_collision_voice(contact.id, "collision_notice", "等待停稳",
                                    f"当前车速 {frame.speed:.1f} km/h")
        if not self.active:
            return False

        cfg = self.settings
        if (frame.time - self.impact_at >= _RECOVERY_TIMEOUT
                or self._timers.held("recovered", frame.tyres_out == 0 and frame.gear > 0
                                     and frame.speed >= cfg.moving_speed and frame.brake <= cfg.brake_threshold
                                     and abs(frame.steering) <= cfg.straight_steering
                                     and (self._announced or max(speed for _, speed in self._speeds)
                                          - frame.speed <= 0.5),
                                     frame.time, cfg.recovered_s)):
            reason = "恢复等待超时" if frame.time - self.impact_at >= _RECOVERY_TIMEOUT else "已恢复正常行驶"
            self._log_recovery_end(reason)
            self._clear()
            return True

        stopped = self._timers.held("stopped", frame.speed <= cfg.stationary_speed, frame.time, cfg.out_s)
        choice = None
        if stopped and self.can_play(frame, "collision_notice"):
            choice = "collision_notice", self._notice_text(frame.gear)
        elif self.can_play(frame, "collision_reverse"):
            choice = "collision_reverse", self.phrases["collision_reverse"]
        if choice != self._queued:
            self._queued = choice
            if choice is not None:
                window, text = choice
                emit("初10撞车", text, window=window, priority=110, ttl=_RECOVERY_TIMEOUT,
                     collision_id=self._impact_id)
        return True

    def _notice_text(self, gear):
        reassurance = "collision_first" if self.count == 1 else "collision_repeat"
        text = self.phrases[reassurance]
        if gear < 0:
            return text
        shift = "collision_shift" if gear == 1 else "collision_shift_any"
        return f"{text} {self.phrases[shift]}"

    def can_play(self, frame, window, message=None):
        if not self.active or frame.in_pit:
            return False
        if window == "collision_notice":
            return (not self._announced and frame.speed <= self.settings.stationary_speed
                    and (message is None or message == self._notice_text(frame.gear)))
        return (window == "collision_reverse" and self._announced
                and not self._reverse_guided and frame.gear < 0)

    def started(self, event):
        if not self.active or event.created < self.impact_at:
            return
        if event.window == "collision_notice":
            self._announced = True
            log_collision_voice(event.collision_id, "collision_reverse", "等待挂 R 挡")
        elif event.window == "collision_reverse":
            self._reverse_guided = True
