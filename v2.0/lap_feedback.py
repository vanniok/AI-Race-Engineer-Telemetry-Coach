# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
# Modified for the AC-only V2.0 release.
"""Small deterministic Chinese feedback templates; no model or network required."""
from __future__ import annotations

import math
from typing import Any

from coaching_rules import get_rules
from voice_profiles import get_voice_profile
from voice_packs import render_event


class LapFeedback:
    def __init__(self) -> None:
        self._rules = get_rules().lap_feedback
        self._context: tuple[Any, ...] | None = None
        self._previous: float | None = None
        self._best: float | None = None
        self._counts: dict[tuple[str, str], int] = {}

    def observe_best(self, value: float | None) -> None:
        if value is not None and math.isfinite(value) and value > 0:
            self._best = min(value, self._best) if self._best is not None else value

    def reset(self) -> None:
        self._context = None
        self._previous = self._best = None

    def completed(self, lap: dict[str, Any], *, style: str = "friendly",
                  personal_best: float | None = None, address: str = "哥哥") -> dict[str, Any]:
        get_voice_profile(style)
        duration = float(lap["lap_time"])
        if not math.isfinite(duration) or duration <= 0:
            raise ValueError("圈速必须为正有限值。")
        context = (lap.get("game_id"), lap["track_name"], lap["car_model"], lap["session_id"])
        if context != self._context:
            self.reset()
            self._context = context
        self.observe_best(personal_best)
        previous = self._previous
        best = self._best
        if best is not None and duration < best - self._rules.delta_s:
            event = "best"
        elif previous is None:
            event = "first"
        elif duration < previous - self._rules.delta_s:
            event = "faster"
        elif duration > previous + self._rules.delta_s:
            event = "slower"
        else:
            event = "steady"
        self._previous = duration
        self.observe_best(duration)
        key = (style, event)
        count = self._counts.get(key, 0)
        self._counts[key] = count + 1
        message = render_event("lap_" + event, style=style, address=address, index=count)
        return {"event": event, "message": message,
                "lap_time": duration, "previous_lap_time": previous,
                "personal_best": self._best,
                "delta_previous": duration - previous if previous is not None else None}
