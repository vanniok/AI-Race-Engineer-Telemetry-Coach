# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
"""Debounced pit-entry greetings, independent of lap recording and references."""
from __future__ import annotations

import math
from typing import Any

from coaching_rules import get_rules, render_welcome


_RULE_DEFAULT = object()


def welcome_message(customer_name: Any) -> str:
    """Use the active profile nickname literally, never the coaching address."""
    return render_welcome(customer_name)


class PitWelcomeObserver:
    """One welcome per confirmed stop; only a sustained live exit rearms it.

    Disconnects, invalid driving states and speed changes cannot rearm a stop.
    Reader connection epochs are ignored only across a short interrupted stream;
    reliable session identifiers and continuous epoch changes still reset it.
    """

    def __init__(self, *, entry_stable_s: float = _RULE_DEFAULT, exit_stable_s: float = _RULE_DEFAULT,
                 max_speed_kmh: float = _RULE_DEFAULT, max_sample_gap_s: float = _RULE_DEFAULT,
                 reconnect_grace_s: float = _RULE_DEFAULT, fallback_stable_s: float = _RULE_DEFAULT) -> None:
        self._rules = get_rules().welcome
        if entry_stable_s is _RULE_DEFAULT:
            entry_stable_s = self._rules.entry_stable_s
        if exit_stable_s is _RULE_DEFAULT:
            exit_stable_s = self._rules.exit_stable_s
        if max_speed_kmh is _RULE_DEFAULT:
            max_speed_kmh = self._rules.max_speed_kmh
        if max_sample_gap_s is _RULE_DEFAULT:
            max_sample_gap_s = self._rules.max_sample_gap_s
        if reconnect_grace_s is _RULE_DEFAULT:
            reconnect_grace_s = self._rules.reconnect_grace_s
        if fallback_stable_s is _RULE_DEFAULT:
            fallback_stable_s = self._rules.fallback_stable_s
        self.entry_stable_s = entry_stable_s
        self.exit_stable_s = exit_stable_s
        self.max_speed_kmh = max_speed_kmh
        self.max_sample_gap_s = max_sample_gap_s
        self.reconnect_grace_s = reconnect_grace_s
        self.fallback_stable_s = fallback_stable_s
        self._context: Any = None
        self._session_id: str | None = None
        self._previous: Any = None
        self._last_time: float | None = None
        self._interrupted = False
        self._suspended = False
        self._entry_since: float | None = None
        self._exit_since: float | None = None
        self._armed = True
        self._pending = False
        self._last_evidence_time: float | None = None
        self._fallback_since: float | None = None
        self._session_welcomed = False
        self._fallback_await_departure = False
        self.last_trigger: str | None = None

    @staticmethod
    def _session_identity(sample: Any) -> tuple[str, bool]:
        session_id = str(getattr(sample, "session_id", ""))
        parts = session_id.split(":")
        game_id = getattr(sample, "game_id", "iracing")
        if game_id == "iracing" and len(parts) == 4:
            return ":".join(parts[1:]), True
        if game_id == "ac" and len(parts) == 3 and parts[0] == "ac":
            return parts[2], True
        return session_id, False

    @staticmethod
    def _rolled_back(previous: Any, current: Any, epoch_changed: bool) -> bool:
        if previous is None:
            return False
        old_lap, new_lap = getattr(previous, "lap", None), getattr(current, "lap", None)
        if isinstance(old_lap, int) and isinstance(new_lap, int) and new_lap < old_lap:
            return True
        old_clock = getattr(previous, "session_time", None)
        new_clock = getattr(current, "session_time", None)
        if (isinstance(old_clock, (int, float)) and isinstance(new_clock, (int, float))
                and new_clock < old_clock - .5):
            return True
        # AC epochs also change for a restarted lap/session. A normal lap wrap
        # advances the lap number and must not be treated as a session reset.
        if epoch_changed and old_lap == new_lap:
            old_clock = getattr(previous, "current_lap_time", None)
            new_clock = getattr(current, "current_lap_time", None)
            if (isinstance(old_clock, (int, float)) and isinstance(new_clock, (int, float))
                    and new_clock < old_clock - .5):
                return True
        return False

    def observe(self, sample: Any, *, voice_enabled: bool, customer_name: Any = None,
                phase: str | None = None) -> str | None:
        if sample is None:
            # A poll can legitimately see the same SDK frame. The next *fresh*
            # sample decides whether this was a short gap or a stale stream.
            self._interrupted = True
            return None
        now = getattr(sample, "monotonic_time", None)
        if not isinstance(now, (int, float)) or not math.isfinite(now):
            self._entry_since = self._exit_since = None
            self._fallback_since = None
            self._interrupted = True
            return None

        # Replay seeks can change the adapter epoch. They are not evidence that
        # the driver left this pit visit or entered a new live session.
        suspended = (getattr(sample, "is_replay", False)
                     or getattr(sample, "is_paused", False)
                     or getattr(sample, "is_ai_controlled", False)
                     or phase in ("paused", "replay")
                     or not getattr(sample, "is_on_track", False)
                     and phase not in ("waiting_game", "waiting_session", "unsupported", "stopped"))
        if suspended:
            self._entry_since = self._exit_since = None
            self._fallback_since = None
            self._interrupted = self._suspended = True
            return None

        session, epoch_format = self._session_identity(sample)
        context = (getattr(sample, "game_id", "iracing"), session,
                   getattr(sample, "track_name", ""), getattr(sample, "car_model", ""))
        session_id = str(getattr(sample, "session_id", ""))
        elapsed = now - self._last_time if self._last_time is not None else None
        epoch_changed = self._session_id is not None and session_id != self._session_id
        reconnect = (epoch_format and (self._suspended
                     or elapsed is not None and 0 < elapsed <= self.reconnect_grace_s
                     and (self._interrupted or elapsed > self.max_sample_gap_s)))
        changed = (context != self._context or epoch_changed and not reconnect
                   or (getattr(sample, "is_on_track", False)
                       and not getattr(sample, "is_replay", False)
                       and getattr(self._previous, "is_on_track", False)
                       and not getattr(self._previous, "is_replay", False)
                       and self._rolled_back(self._previous, sample, epoch_changed)))
        if changed:
            self._armed = True
            self._pending = False
            self._entry_since = self._exit_since = None
            self._fallback_since = None
            self._session_welcomed = False
            self._fallback_await_departure = False
            self.last_trigger = None
            self._last_evidence_time = None
        elif (elapsed is None or elapsed <= 0 or elapsed > self.max_sample_gap_s
              or self._last_evidence_time is not None
              and now - self._last_evidence_time > self.max_sample_gap_s):
            self._entry_since = self._exit_since = None
            self._fallback_since = None
        self._context, self._session_id = context, session_id
        previous = self._previous
        self._previous, self._last_time = sample, now
        self._interrupted = False
        self._suspended = False

        # Frozen duplicate frames provide no evidence of a stable live state.
        if not changed and previous is not None:
            tick, old_tick = getattr(sample, "frame_tick", None), getattr(previous, "frame_tick", None)
            clock, old_clock = getattr(sample, "session_time", None), getattr(previous, "session_time", None)
            if ((tick is not None and tick == old_tick)
                    or (clock is not None and clock == old_clock) or elapsed is not None and elapsed <= 0):
                return None
        self._last_evidence_time = now
        live = (all(context) and context[0] in ("iracing", "ac")
                and getattr(sample, "is_on_track", False)
                and not getattr(sample, "is_replay", False)
                and not getattr(sample, "is_paused", False)
                and not getattr(sample, "is_ai_controlled", False)
                and phase not in ("paused", "replay", "waiting_game", "waiting_session", "unsupported", "stopped"))
        if not live:
            self._entry_since = self._exit_since = None
            self._fallback_since = None
            return None

        if not getattr(sample, "on_pit_road", False):
            self._entry_since = None
            # A pending long sentence must never follow the driver out of pit.
            self._pending = False
            if self._fallback_await_departure:
                speed = getattr(sample, "speed_kmh", None)
                if (not isinstance(speed, (int, float)) or not math.isfinite(speed)
                        or speed < self._rules.departure_speed_min):
                    self._exit_since = None
                    return None
            if self._exit_since is None:
                self._exit_since = now
            if now - self._exit_since + 1e-9 >= self.exit_stable_s:
                self._armed = True
                self._fallback_await_departure = False
            # Some AC track/car content never asserts the SDK pit flags. This
            # is a one-time session welcome, never an inferred pit or valid lap.
            speed = getattr(sample, "speed_kmh", None)
            throttle = getattr(sample, "throttle", None)
            stationary = (context[0] == "ac" and not self._session_welcomed
                          and isinstance(speed, (int, float)) and math.isfinite(speed)
                          and 0 <= speed <= self._rules.fallback_speed_max
                          and isinstance(throttle, (int, float)) and math.isfinite(throttle)
                          and 0 <= throttle <= self._rules.fallback_throttle_max)
            if not stationary:
                self._fallback_since = None
            elif self._fallback_since is None:
                self._fallback_since = now
            elif now - self._fallback_since + 1e-9 >= self.fallback_stable_s:
                self._session_welcomed = True
                self._fallback_await_departure = True
                self._armed = False
                self._exit_since = None
                self.last_trigger = "session_stop"
                return welcome_message(customer_name) if voice_enabled else None
            return None

        self._fallback_since = None
        self._exit_since = None
        if self._entry_since is None:
            self._entry_since = now
        if self._armed and now - self._entry_since + 1e-9 >= self.entry_stable_s:
            self._armed = False
            self._pending = True
            self._session_welcomed = True
        if not voice_enabled:
            self._pending = False
            return None
        speed = getattr(sample, "speed_kmh", None)
        if (self._pending and isinstance(speed, (int, float)) and math.isfinite(speed)
                and 0 <= speed < self.max_speed_kmh):
            self._pending = False
            self.last_trigger = "pit"
            return welcome_message(customer_name)
        return None
