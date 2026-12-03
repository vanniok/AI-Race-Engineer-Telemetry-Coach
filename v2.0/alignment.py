# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
"""Distance-based telemetry interpolation; input and output speeds are km/h."""
from __future__ import annotations

from collections.abc import Iterable, Mapping
import math

import numpy as np
import pandas as pd

SIGNALS = ("speed", "throttle", "brake", "steering")
REQUIRED_COLUMNS = ("distance_pct", *SIGNALS)


def _normalise_points(
    points: pd.DataFrame | Iterable[Mapping[str, float]],
) -> pd.DataFrame:
    """Validate one lap, sort by distance, and average stationary duplicates.

    A recorded lap may miss at most 2% at either boundary because the finish
    crossing falls between SDK frames. Larger missing sections are rejected
    instead of being silently filled by constant extrapolation.
    """
    frame = points.copy() if isinstance(points, pd.DataFrame) else pd.DataFrame(list(points))
    missing = set(REQUIRED_COLUMNS).difference(frame.columns)
    if missing:
        raise ValueError(f"Telemetry data is missing columns: {sorted(missing)}")
    frame = frame.loc[:, list(REQUIRED_COLUMNS)].apply(pd.to_numeric, errors="coerce")
    if len(frame) < 2 or not np.isfinite(frame.to_numpy(dtype=float)).all():
        raise ValueError("A lap needs at least two finite telemetry samples")
    if not frame["distance_pct"].between(0.0, 1.0).all():
        raise ValueError("distance_pct must be between 0 and 1")
    if (frame["speed"] < 0.0).any():
        raise ValueError("speed must be non-negative km/h")
    for signal in ("throttle", "brake"):
        if not frame[signal].between(0.0, 1.0).all():
            raise ValueError(f"{signal} must be between 0 and 1")
    frame = frame.groupby("distance_pct", as_index=False, sort=True).mean()
    if len(frame) < 2:
        raise ValueError("A lap needs at least two distinct distances")
    if frame["distance_pct"].iloc[0] > 0.02 or frame["distance_pct"].iloc[-1] < 0.98:
        raise ValueError("Incomplete lap: telemetry must cover the start and finish")
    return frame


def align_lap(
    points: pd.DataFrame | Iterable[Mapping[str, float]], n_points: int = 1000,
) -> pd.DataFrame:
    """Return a lap sampled at a uniform spatial grid, including both ends."""
    if isinstance(n_points, bool) or not isinstance(n_points, int) or n_points < 2:
        raise ValueError("n_points must be an integer of at least 2")
    frame = _normalise_points(points)
    grid = np.linspace(0.0, 1.0, n_points)
    distance = frame["distance_pct"].to_numpy(dtype=float)
    return pd.DataFrame({
        "distance_pct": grid,
        **{signal: np.interp(grid, distance, frame[signal]) for signal in SIGNALS},
    })


def compute_spatial_deltas(
    current: pd.DataFrame | Iterable[Mapping[str, float]],
    benchmark: pd.DataFrame | Iterable[Mapping[str, float]],
    n_points: int = 1000,
) -> pd.DataFrame:
    """Compare at the same distance; every delta means current - benchmark."""
    current_aligned = align_lap(current, n_points)
    benchmark_aligned = align_lap(benchmark, n_points)
    result = pd.DataFrame({"distance_pct": current_aligned["distance_pct"]})
    for signal in SIGNALS:
        result[f"current_{signal}"] = current_aligned[signal]
        result[f"benchmark_{signal}"] = benchmark_aligned[signal]
        result[f"{signal}_delta"] = current_aligned[signal] - benchmark_aligned[signal]
    return result


def interpolate_profile_at(profile: pd.DataFrame, distance_pct: float) -> dict[str, float]:
    """Read an already aligned profile at one distance without time alignment."""
    try:
        distance_pct = float(distance_pct)
    except (TypeError, ValueError) as exc:
        raise ValueError("distance_pct must be a finite number between 0 and 1") from exc
    if not math.isfinite(distance_pct) or not 0.0 <= distance_pct <= 1.0:
        raise ValueError("distance_pct must be a finite number between 0 and 1")
    if not isinstance(profile, pd.DataFrame) or set(REQUIRED_COLUMNS).difference(profile.columns):
        raise ValueError("profile must be an aligned telemetry DataFrame")
    distance = profile["distance_pct"].to_numpy(dtype=float)
    if len(distance) < 2 or not np.isfinite(distance).all() or np.any(np.diff(distance) <= 0):
        raise ValueError("profile distances must be finite and strictly increasing")
    if distance[0] > distance_pct or distance[-1] < distance_pct:
        raise ValueError("Requested distance is outside the profile")
    result = {}
    for signal in SIGNALS:
        values = profile[signal].to_numpy(dtype=float)
        if not np.isfinite(values).all():
            raise ValueError(f"profile contains invalid {signal}")
        result[signal] = float(np.interp(distance_pct, distance, values))
    return result
