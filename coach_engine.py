# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
"""Transparent live coaching rules and bounded, asynchronous offline speech."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
import logging
import math
import queue
import threading
import time
from typing import Any

import numpy as np

from alignment import SIGNALS, align_lap
from coaching_rules import get_rules
from voice_packs import corner_label, event_templates, metric_label, preview_phrases, render_event
from voice_profiles import get_voice_profile, validate_voice_id

logger = logging.getLogger(__name__)
_RULE_DEFAULT: Any = object()


@dataclass(slots=True)
class SpeechTicket:
    text: str
    sequence: int
    created_at: float
    generation: int
    done: threading.Event = field(default_factory=threading.Event)
    status: str = "queued"
    error: str | None = None
    # Scalar snapshots, never references to mutable application settings or COM.
    style: str | None = None
    voice_id: str | None = None
    gain_db: int = 0
    welcome: bool = False
    still_current: Callable[[], bool] | None = None


class _SpeechWorker:
    """The speech engine, including COM setup, belongs entirely to its thread."""

    def __init__(self, factory: Callable[[], Any] | None, clock: Callable[[], float], max_age_s: float):
        self._factory = factory
        self._clock = clock
        self._max_age_s = max_age_s
        self._queue: queue.Queue[SpeechTicket | None] = queue.Queue(maxsize=3)
        self._stop = threading.Event()
        self._state = threading.RLock()
        self._generation = 0
        self._welcome_generation = 0
        self._sequence = 0
        self._thread = threading.Thread(target=self._run, name="coach-speech", daemon=True)
        self._thread.start()

    @staticmethod
    def _finish(ticket: SpeechTicket, status: str, error: str | None = None) -> None:
        ticket.status = status
        ticket.error = error
        ticket.done.set()

    def submit(self, message: str, *, style: str | None = None,
               voice_id: str | None = None, gain_db: int = 0,
               welcome: bool = False,
               still_current: Callable[[], bool] | None = None) -> SpeechTicket | None:
        if style is not None:
            get_voice_profile(style)
        validate_voice_id(voice_id)
        if type(gain_db) is not int or gain_db not in (0, 18, 21, 24):
            raise ValueError("语音增强必须为 0、18、21 或 24 dB。")
        with self._state:
            if self._stop.is_set() or not self._thread.is_alive():
                return None
            if still_current is not None:
                # Counts both queued tickets and the one owned by the speech thread.
                with self._queue.all_tasks_done:
                    if self._queue.unfinished_tasks or not still_current():
                        return None
            self._sequence += 1
            generation = self._welcome_generation if welcome else self._generation
            ticket = SpeechTicket(message, self._sequence, self._clock(), generation,
                                  style=style, voice_id=voice_id, gain_db=gain_db, welcome=welcome,
                                  still_current=still_current)
            try:
                self._queue.put_nowait(ticket)
            except queue.Full:
                # Discard obsolete pending advice, without interrupting an active sentence.
                self.invalidate()
                ticket.generation = self._welcome_generation if welcome else self._generation
                try:
                    self._queue.put_nowait(ticket)
                except queue.Full:
                    self._finish(ticket, "dropped")
            return ticket

    def invalidate(self, *, preserve_welcome: bool = False) -> None:
        with self._state:
            self._generation += 1
            if not preserve_welcome:
                self._welcome_generation += 1
            retained = []
            while True:
                try:
                    ticket = self._queue.get_nowait()
                except queue.Empty:
                    for kept in retained:
                        self._queue.put_nowait(kept)
                    return
                else:
                    if ticket is not None and preserve_welcome and ticket.welcome:
                        retained.append(ticket)
                    elif ticket is not None:
                        self._finish(ticket, "dropped")
                        logger.debug("语音丢弃 #%s：排队建议已失效。", ticket.sequence)
                    self._queue.task_done()

    def _current(self, ticket: SpeechTicket) -> bool:
        generation = self._welcome_generation if ticket.welcome else self._generation
        return (not self._stop.is_set() and ticket.generation == generation
                and self._clock() - ticket.created_at <= self._max_age_s
                and (ticket.still_current is None or ticket.still_current()))

    def cancel_welcome(self) -> None:
        """Invalidate only pending/being-rendered pit greetings, never advice."""
        with self._state:
            self._welcome_generation += 1

    def _make_engine(self) -> Any:
        if self._factory is not None:
            return self._factory()
        from speech_gain import create_gain_speech_engine
        return create_gain_speech_engine()

    @staticmethod
    def _dispose_engine(engine: Any) -> None:
        if engine is None:
            return
        try:
            engine.stop()
        except Exception:
            logger.debug("Speech stop failed", exc_info=True)
        finally:
            close = getattr(engine, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:
                    logger.debug("Speech cleanup failed", exc_info=True)

    def _run(self) -> None:
        engine = None
        try:
            engine = self._make_engine()
            logger.info("语音就绪：%s，声音=%s。", getattr(engine, "backend_name", type(engine).__name__),
                        getattr(engine, "voice_name", "system default"))
            while not self._stop.is_set():
                ticket = self._queue.get()  # Block until speech or shutdown; no idle polling.
                try:
                    if ticket is None:
                        break
                    if not self._current(ticket):
                        self._finish(ticket, "dropped")
                        logger.debug("语音丢弃 #%s：建议已过时。", ticket.sequence)
                        continue
                    started = time.perf_counter()
                    try:
                        if engine is None:
                            engine = self._make_engine()
                        if not self._current(ticket):
                            self._finish(ticket, "dropped")
                            continue
                        ticket.status = "speaking"
                        logger.info("语音开始 #%s：%s", ticket.sequence, ticket.text)
                        set_voice = getattr(engine, "set_voice", None)
                        if callable(set_voice):
                            set_voice(ticket.voice_id)
                        set_style = getattr(engine, "set_style", None)
                        if ticket.style is not None and callable(set_style):
                            set_style(ticket.style)
                        set_gain = getattr(engine, "set_gain_db", None)
                        if callable(set_gain):
                            set_gain(ticket.gain_db)
                        engine.say(ticket.text)
                        prepared = getattr(engine, "speak_prepared", None)
                        if callable(prepared):
                            if not prepared(lambda: self._current(ticket)):
                                self._finish(ticket, "dropped")
                                logger.info("语音丢弃 #%s：合成后建议已过时。", ticket.sequence)
                                continue
                        else:
                            if ticket.still_current is not None and not self._current(ticket):
                                self._finish(ticket, "dropped")
                                continue
                            engine.runAndWait()
                    except Exception as exc:
                        self._finish(ticket, "failed", str(exc))
                        logger.exception("语音失败 #%s；保留控制台建议，下条语音重新初始化。", ticket.sequence)
                        self._dispose_engine(engine)
                        engine = None
                    else:
                        logger.info("语音完成 #%s：API 返回，耗时 %.2f 秒。", ticket.sequence,
                                    time.perf_counter() - started)
                        self._finish(ticket, "completed")
                finally:
                    self._queue.task_done()
        except Exception:
            logger.exception("Offline speech unavailable; console coaching remains active")
        finally:
            self._stop.set()
            self.invalidate()
            self._dispose_engine(engine)

    def close(self, timeout: float) -> bool:
        with self._state:
            self._stop.set()
            self.invalidate()
            if self._thread.is_alive():
                try:
                    self._queue.put_nowait(None)
                except queue.Full:
                    pass
        self._thread.join(timeout=max(0.0, timeout))
        if self._thread.is_alive():
            logger.warning("Speech worker did not stop within %.1f seconds", timeout)
            return False
        return True


def run_voice_test(*, style: str | None = None, voice_id: str | None = None,
                   gain_db: int = 0,
                   test_phrases: tuple[str, ...] | None = None,
                   speech_factory: Callable[[], Any] | None = None, timeout_s: float = 30.0) -> int:
    """Speak short test sentences without SDK or database access.

    Successful API completion must still be confirmed by the person listening.
    This test deliberately does not apply driving-state or per-lap filters.
    voice_id selects the installed speaker independently of the delivery style.
    An explicit style uses its actual delivery and sample phrases. Omitted
    style preserves the legacy three-ordinal system-voice diagnostic.
    test_phrases can override the samples for a selected speaker's language.
    """
    if style is not None:
        get_voice_profile(style)
    validate_voice_id(voice_id)
    if type(gain_db) is not int or gain_db not in (0, 18, 21, 24):
        raise ValueError("语音增强必须为 0、18、21 或 24 dB。")
    if (test_phrases is not None and (not isinstance(test_phrases, tuple) or not test_phrases
            or any(not isinstance(phrase, str) or not phrase.strip() for phrase in test_phrases))):
        raise ValueError("test_phrases must be a non-empty tuple of non-empty strings")
    phrases = test_phrases if test_phrases is not None else (
        preview_phrases(style) if style is not None else
        event_templates("diagnostic", "engineer"))
    if not math.isfinite(timeout_s) or timeout_s <= 0:
        raise ValueError("timeout_s must be positive and finite")
    worker = _SpeechWorker(speech_factory, time.monotonic, max_age_s=timeout_s)
    deadline = time.monotonic() + timeout_s
    succeeded = True
    try:
        for message in phrases:
            ticket = worker.submit(message, style=style, voice_id=voice_id, gain_db=gain_db)
            remaining = max(0.0, deadline - time.monotonic())
            if (ticket is None or not ticket.done.wait(remaining)
                    or ticket.status != "completed"):
                logger.error("语音测试未完成：%s，状态=%s。", message,
                             ticket.status if ticket is not None else "unavailable")
                succeeded = False
                break
    finally:
        if not worker.close(timeout=min(3.0, max(0.0, deadline - time.monotonic()))):
            succeeded = False
    if succeeded:
        logger.info("语音测试完成：风格=%s，声音=%s，%s 次播放 API 均返回，请确认实际听到了全部测试句。",
                    style or "系统默认", voice_id or "自动中文", len(phrases))
    return 0 if succeeded else 1


class CoachEngine:
    """Suggest checks based on correlations, without claiming physical causes.

    Call reset_lap() at an independently detected finish crossing: the SDK's
    Lap counter can update later than LapDistPct. The global cooldown persists
    across laps and benchmark changes.
    """

    def __init__(
        self, *, voice_enabled: bool = True,
        speed_loss_threshold_kmh: float = _RULE_DEFAULT,
        brake_delta_threshold: float = _RULE_DEFAULT,
        throttle_delta_threshold: float = _RULE_DEFAULT,
        cooldown_s: float = _RULE_DEFAULT,
        spatial_points: int = _RULE_DEFAULT,
        speech_factory: Callable[[], Any] | None = None,
        clock: Callable[[], float] = time.monotonic,
        speech_max_age_s: float = _RULE_DEFAULT,
        min_coaching_speed_kmh: float = _RULE_DEFAULT,
        max_speed_deficit_kmh: float = _RULE_DEFAULT,
        voice_address: str | None = "哥哥",
    ) -> None:
        # Snapshot once per instance. Explicit constructor arguments retain
        # priority; even None is explicit and reaches the existing validation.
        rules = get_rules()
        driving = rules.driving
        speed_loss_threshold_kmh = (driving.speed_loss_threshold_kmh
                                    if speed_loss_threshold_kmh is _RULE_DEFAULT else speed_loss_threshold_kmh)
        brake_delta_threshold = (driving.brake_delta_threshold
                                 if brake_delta_threshold is _RULE_DEFAULT else brake_delta_threshold)
        throttle_delta_threshold = (driving.throttle_delta_threshold
                                    if throttle_delta_threshold is _RULE_DEFAULT else throttle_delta_threshold)
        cooldown_s = driving.cooldown_s if cooldown_s is _RULE_DEFAULT else cooldown_s
        spatial_points = driving.spatial_points if spatial_points is _RULE_DEFAULT else spatial_points
        speech_max_age_s = (driving.speech_max_age_s
                            if speech_max_age_s is _RULE_DEFAULT else speech_max_age_s)
        min_coaching_speed_kmh = (driving.min_coaching_speed_kmh
                                  if min_coaching_speed_kmh is _RULE_DEFAULT else min_coaching_speed_kmh)
        max_speed_deficit_kmh = (driving.max_speed_deficit_kmh
                                if max_speed_deficit_kmh is _RULE_DEFAULT else max_speed_deficit_kmh)
        for name, value in (("speed_loss_threshold_kmh", speed_loss_threshold_kmh),
                            ("brake_delta_threshold", brake_delta_threshold),
                            ("throttle_delta_threshold", throttle_delta_threshold),
                            ("speech_max_age_s", speech_max_age_s)):
            if not math.isfinite(value) or value <= 0:
                raise ValueError(f"{name} must be positive and finite")
        if not math.isfinite(cooldown_s) or cooldown_s < 0:
            raise ValueError("cooldown_s must be non-negative and finite")
        if isinstance(spatial_points, bool) or not isinstance(spatial_points, int) or spatial_points < 2:
            raise ValueError("spatial_points must be an integer of at least 2")
        if not math.isfinite(min_coaching_speed_kmh) or min_coaching_speed_kmh < 0:
            raise ValueError("min_coaching_speed_kmh must be non-negative and finite")
        if (not math.isfinite(max_speed_deficit_kmh)
                or max_speed_deficit_kmh <= speed_loss_threshold_kmh):
            raise ValueError("max_speed_deficit_kmh must be finite and greater than the loss threshold")
        if voice_address is not None and not isinstance(voice_address, str):
            raise ValueError("voice_address must be text or None")
        self.speed_loss_threshold_kmh = speed_loss_threshold_kmh
        self.brake_delta_threshold = brake_delta_threshold
        self.throttle_delta_threshold = throttle_delta_threshold
        self.cooldown_s = cooldown_s
        self.spatial_points = spatial_points
        self.min_coaching_speed_kmh = min_coaching_speed_kmh
        self.max_speed_deficit_kmh = max_speed_deficit_kmh
        self._driving_rules = driving
        self._focus_rules = rules.focus
        self.benchmark_id: Any = None
        self._benchmark = None
        self._clock = clock
        self._last_advice_at = -math.inf
        self._announced_segments: set[int] = set()
        self._lap_key: Any = None
        self._closed = False
        self._advice_suspended = False
        self._focus_targets: list[dict[str, Any]] = []
        self._focus_reference: Any = None
        self._focus_laps_remaining = 0
        self._announced_focus: set[int] = set()
        self._straight_since: float | None = None
        self._speech = _SpeechWorker(speech_factory, clock, speech_max_age_s) if voice_enabled else None
        self.voice_enabled = bool(voice_enabled)
        self._speech_factory = speech_factory
        self._speech_max_age_s = speech_max_age_s
        self._voice_style = "friendly"
        self._voice_id: str | None = None
        self._voice_gain_db = 0
        self._voice_address = ""
        self.set_voice_address(voice_address)

    @property
    def voice_style(self) -> str:
        return self._voice_style

    def set_voice_style(self, style: str) -> None:
        """Change future wording and speech; an active/queued sentence keeps its profile."""
        get_voice_profile(style)
        if not self._closed:
            self._voice_style = style

    @property
    def voice_id(self) -> str | None:
        return self._voice_id

    def set_voice_id(self, voice_id: str | None) -> None:
        """Snapshot this scalar for future tickets; COM changes stay on the worker."""
        validate_voice_id(voice_id)
        if not self._closed:
            self._voice_id = voice_id

    def set_voice_gain_db(self, gain_db: int) -> None:
        if type(gain_db) is not int or gain_db not in (0, 18, 21, 24):
            raise ValueError("语音增强必须为 0、18、21 或 24 dB。")
        if not self._closed:
            self._voice_gain_db = gain_db

    @property
    def voice_address(self) -> str:
        return self._voice_address

    def set_voice_address(self, address: str | None) -> None:
        """Keep literal text for future wording; no speaker or backend setting."""
        if address is not None and not isinstance(address, str):
            raise ValueError("voice_address must be text or None")
        if not self._closed:
            self._voice_address = address.strip() if address is not None else ""

    def set_voice_enabled(self, enabled: bool) -> None:
        enabled = bool(enabled)
        if self._closed or enabled == self.voice_enabled:
            return
        self.voice_enabled = enabled
        if enabled and self._speech is None:
            self._speech = _SpeechWorker(self._speech_factory, self._clock, self._speech_max_age_s)
        elif not enabled and self._speech:
            self._speech.invalidate()

    def announce_feedback(self, message: str) -> bool:
        """Admit one lap result on a safe straight, sharing the normal cooldown."""
        if self._closed:
            return False
        if not self.voice_enabled:
            return True
        now = self._clock()
        if now - self._last_advice_at < self.cooldown_s:
            return False
        if (self._speech is not None and self._speech.submit(
                message, style=self._voice_style, voice_id=self._voice_id,
                gain_db=self._voice_gain_db) is not None):
            self._last_advice_at = now
            return True
        return False

    def announce_welcome(self, message: str) -> bool:
        """One independently debounced pit greeting, outside driving cooldown."""
        if self._closed or not self.voice_enabled or self._speech is None:
            return False
        return self._speech.submit(message, style=self._voice_style, voice_id=self._voice_id,
                                   gain_db=self._voice_gain_db, welcome=True) is not None

    def announce_brake_cue(self, message: str, still_current: Callable[[], bool]) -> bool:
        if self._closed or not self.voice_enabled or self._speech is None:
            return False
        return self._speech.submit(message, style=self._voice_style, voice_id=self._voice_id,
                                   gain_db=self._voice_gain_db, still_current=still_current) is not None

    def cancel_welcome(self) -> None:
        if self._speech is not None:
            self._speech.cancel_welcome()

    def set_benchmark(self, points: Any, benchmark_id: Any = None, *, invalidate_speech: bool = True) -> None:
        profile = align_lap(points, self.spatial_points)
        # Keep only small contiguous numeric buffers in the live path. DataFrame
        # validation and sorting happen once when the reference lap changes.
        self._benchmark = {
            signal: profile[signal].to_numpy(dtype=float, copy=True)
            for signal in ("distance_pct", *SIGNALS)
        }
        if benchmark_id != self.benchmark_id:
            self._clear_focus()
        self.benchmark_id = benchmark_id
        if self._speech and invalidate_speech:
            self._speech.invalidate(preserve_welcome=True)

    def clear_benchmark(self) -> None:
        self._benchmark = None
        self.benchmark_id = None
        self._clear_focus()
        if self._speech:
            self._speech.invalidate(preserve_welcome=True)

    def reset_lap(self) -> None:
        self._announced_segments.clear()
        self._announced_focus.clear()
        self._straight_since = None
        if self._speech:
            self._speech.invalidate(preserve_welcome=True)

    def begin_lap(self, lap_key: Any) -> None:
        if lap_key != self._lap_key:
            if self._lap_key is not None and self._focus_laps_remaining > 0:
                self._focus_laps_remaining -= 1
                if self._focus_laps_remaining == 0:
                    self._clear_focus()
            self._lap_key = lap_key
            self.reset_lap()

    def _clear_focus(self) -> None:
        self._focus_targets = []
        self._focus_reference = None
        self._focus_laps_remaining = 0
        self._announced_focus.clear()
        self._straight_since = None

    def clear_focus_targets(self) -> None:
        """Forget review goals when recording is interrupted."""
        self._clear_focus()

    def set_focus_targets(self, targets: list[dict[str, Any]], reference_id: Any) -> None:
        """Keep at most two review goals stable over the next three lap periods."""
        if reference_id != self.benchmark_id or self._closed:
            return
        if self._focus_reference == reference_id and self._focus_laps_remaining > 0:
            return
        style = self._voice_style
        valid = []
        for target in targets[:self._focus_rules.max_targets]:
            end = target.get("end_pct")
            message = target.get("message")
            if (isinstance(end, (int, float)) and math.isfinite(end) and 0 <= end <= 1
                    and isinstance(message, str) and message.strip()):
                message = message.strip()
                # Retain source wording so a later style change can re-render
                # a shortened spoken target without replacing the review goal.
                raw_message = message
                if len(message) > self._focus_rules.max_message_chars:
                    name = str(target.get("corner_name") or corner_label(style=style))
                    if len(name) > self._focus_rules.max_corner_chars:
                        name = corner_label(style=style)
                    topic = metric_label(str(target.get("metric") or ""), style=style)
                    message = render_event("focus_short", style=style, address="",
                                           corner=name, topic=topic)
                valid.append({**target, "message": message, "_raw_message": raw_message})
        self._focus_targets = valid
        self._focus_reference = reference_id
        self._focus_laps_remaining = self._focus_rules.lap_count if valid else 0
        self._announced_focus.clear()
        if valid:
            logger.info("训练目标已选定（最多两项，保持约三圈）：%s",
                        "；".join(item["message"] for item in valid))

    def suspend(self) -> None:
        """Discard queued advice once; keep cooldown and per-lap segment limits.

        This does not invalidate telemetry or classify a lap as an incident.
        A sentence already playing may still finish on the speech thread.
        """
        if not self._advice_suspended:
            self._advice_suspended = True
            self._straight_since = None
            if self._speech:
                self._speech.invalidate(preserve_welcome=True)

    def analyze(self, sample: Any) -> str | None:
        if self._closed or self._benchmark is None:
            return None
        if (getattr(sample, "on_pit_road", False) or
                not getattr(sample, "is_on_track", True) or getattr(sample, "is_replay", False)):
            self.suspend()
            return None
        try:
            distance = float(sample.lap_dist_pct)
            speed = float(sample.speed_kmh)
            throttle = float(sample.throttle)
            brake = float(sample.brake)
        except (AttributeError, TypeError, ValueError):
            self.suspend()
            return None
        if (not all(math.isfinite(v) for v in (distance, speed, throttle, brake))
                or not 0 <= distance <= 1 or speed < 0
                or not 0 <= throttle <= 1 or not 0 <= brake <= 1):
            self.suspend()
            return None
        # These guards express the scope of this simple coaching rule, not a
        # diagnosis of a spin or bad telemetry. Apply before cooldown/segment
        # early exits so entering a stopped state also clears pending speech.
        if speed < self.min_coaching_speed_kmh:
            if not self._advice_suspended:
                logger.info("教练暂缓建议：低速 %.1f km/h，赛道进度 %.2f%%。", speed, distance * 100)
            self.suspend()
            return None
        reference_speed = float(np.interp(
            distance, self._benchmark["distance_pct"], self._benchmark["speed"]))
        deficit = reference_speed - speed
        if deficit > self.max_speed_deficit_kmh:
            if not self._advice_suspended:
                logger.info("教练暂缓建议：速度差超出规则范围；reference_id=%s distance=%.2f%% "
                            "current=%.1f km/h reference=%.1f km/h。",
                            self.benchmark_id, distance * 100, speed, reference_speed)
            self.suspend()
            return None
        self._advice_suspended = False
        # Use one profile for both wording and the submitted speech ticket,
        # even if application settings change concurrently.
        style = self._voice_style
        voice_id = self._voice_id
        address = self._voice_address
        segment_count = self._driving_rules.segment_count
        segment = min(segment_count - 1, int(distance * segment_count))
        now = self._clock()
        # Post-corner reminders share the existing speech cooldown. Only a short
        # straight-like interval can trigger them; no braking/turning instruction
        # is delivered during the corner itself.
        steering = getattr(sample, "steering", math.inf)
        focus = self._focus_rules
        straight = (isinstance(steering, (float, int)) and math.isfinite(steering)
                    and abs(steering) < focus.steering_max and brake < focus.brake_max
                    and throttle > focus.throttle_min and speed >= focus.min_speed_kmh)
        if not straight:
            self._straight_since = None
        elif self._straight_since is None:
            self._straight_since = now
        if (straight and now - self._straight_since >= focus.straight_stable_s
                and now - self._last_advice_at >= self.cooldown_s):
            for index, target in enumerate(self._focus_targets):
                after_corner = (distance - target["end_pct"]) % 1.0
                if index not in self._announced_focus and focus.after_corner_min <= after_corner <= focus.after_corner_max:
                    corner = str(target.get("corner_name") or corner_label(style=style))
                    if len(corner) > focus.max_corner_chars:
                        corner = corner_label(style=style)
                    topic = metric_label(str(target.get("metric") or ""), style=style)
                    target_message = target["_raw_message"]
                    if len(target_message) > focus.max_message_chars:
                        target_message = render_event("focus_short", style=style, address="",
                                                      corner=corner, topic=topic)
                    message = render_event("focus_reminder", style=style, address=address,
                                           message=target_message, corner=corner, topic=topic)
                    self._announced_focus.add(index)
                    self._last_advice_at = now
                    logger.info("Focus: %s [reference_id=%s]", message, self.benchmark_id)
                    if self._speech and self.voice_enabled:
                        self._speech.submit(message, style=style, voice_id=voice_id,
                                            gain_db=self._voice_gain_db)
                    return message
        if self._focus_targets:
            return None
        if segment in self._announced_segments or now - self._last_advice_at < self.cooldown_s:
            return None
        if deficit <= self.speed_loss_threshold_kmh:
            return None
        reference = {
            signal: float(np.interp(distance, self._benchmark["distance_pct"], self._benchmark[signal]))
            for signal in ("throttle", "brake")
        }
        if brake - reference["brake"] > self.brake_delta_threshold:
            event = "advice_brake"
        elif brake < self._driving_rules.throttle_brake_max and reference["throttle"] - throttle > self.throttle_delta_threshold:
            event = "advice_throttle"
        else:
            event = "advice_speed"
        message = render_event(event, style=style, address=address, deficit=deficit)
        self._announced_segments.add(segment)
        self._last_advice_at = now
        logger.info("Coach: %s [reference_id=%s distance=%.2f%% current=%.1f km/h reference=%.1f km/h]",
                    message, self.benchmark_id, distance * 100, speed, reference_speed)
        if self._speech and self.voice_enabled:
            self._speech.submit(message, style=style, voice_id=voice_id,
                                gain_db=self._voice_gain_db)
        return message

    def close(self, timeout: float = 3.0) -> bool:
        self._closed = True
        return self._speech.close(timeout) if self._speech else True
