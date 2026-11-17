# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
"""Normalize road surface for both saved laps and live reference selection."""
from collections.abc import Mapping
from typing import Any


KNOWN_SURFACES = ("dry", "wet")
_WETNESS_FOR_SURFACE = {"dry": 1, "wet": 2}


def surface_from_wetness(wetness: Any) -> str:
    if type(wetness) is int:
        if wetness == 1:
            return "dry"
        if 2 <= wetness <= 7:
            return "wet"
    return "unknown"


def wetness_for_surface(surface: str) -> int | None:
    return _WETNESS_FOR_SURFACE.get(surface)


def surface_for_lap(record: Mapping[str, Any]) -> str:
    surface = record.get("surface")
    if surface in KNOWN_SURFACES or surface == "unknown":
        return surface
    return surface_from_wetness(record.get("track_wetness"))


def surface_from_conditions(conditions: Any) -> str:
    surface = conditions.get("surface") if isinstance(conditions, Mapping) else None
    return surface if surface in KNOWN_SURFACES else "unknown"


def surface_for_reference(reference: Mapping[str, Any]) -> str:
    if reference.get("source_kind") == "external":
        return surface_from_conditions(reference.get("conditions"))
    return surface_for_lap(reference)


def same_known_surface(first: str, second: str) -> bool:
    return first in KNOWN_SURFACES and first == second


def effective_surface(wetness: Any, mode: str) -> tuple[str, str]:
    surface = surface_from_wetness(wetness)
    if surface in KNOWN_SURFACES:
        return surface, "game"
    if mode in KNOWN_SURFACES:
        return mode, "manual"
    return "unknown", "unknown"
