# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
"""Immutable local coaching parameters and common wording, loaded once.

This module supplies configuration only. Driving, lap and pit state machines
remain in their original modules. External files never overwrite themselves;
invalid configuration falls back as a whole to its bundled default.
"""
from __future__ import annotations

from dataclasses import dataclass, fields
import json
import logging
import math
from pathlib import Path
import string
import sys
import threading
from typing import Any, Callable

from runtime_paths import app_root


logger = logging.getLogger(__name__)
MAX_CONFIG_BYTES = 64 * 1024
_FORMATTER = string.Formatter()


@dataclass(frozen=True, slots=True)
class DrivingRules:
    speed_loss_threshold_kmh: float
    brake_delta_threshold: float
    throttle_delta_threshold: float
    cooldown_s: float
    spatial_points: int
    speech_max_age_s: float
    min_coaching_speed_kmh: float
    max_speed_deficit_kmh: float
    segment_count: int
    throttle_brake_max: float


@dataclass(frozen=True, slots=True)
class FocusRules:
    max_targets: int
    lap_count: int
    max_message_chars: int
    max_corner_chars: int
    steering_max: float
    brake_max: float
    throttle_min: float
    min_speed_kmh: float
    straight_stable_s: float
    after_corner_min: float
    after_corner_max: float


@dataclass(frozen=True, slots=True)
class LapFeedbackRules:
    delta_s: float
    pending_s: float
    brake_max: float
    steering_max: float


@dataclass(frozen=True, slots=True)
class WelcomeRules:
    entry_stable_s: float
    exit_stable_s: float
    max_speed_kmh: float
    max_sample_gap_s: float
    reconnect_grace_s: float
    fallback_stable_s: float
    fallback_speed_max: float
    fallback_throttle_max: float
    departure_speed_min: float


@dataclass(frozen=True, slots=True)
class CoachingRules:
    driving: DrivingRules
    focus: FocusRules
    lap_feedback: LapFeedbackRules
    welcome: WelcomeRules


@dataclass(frozen=True, slots=True)
class CommonMessages:
    welcome: str
    default_customer_name: str


@dataclass(frozen=True, slots=True)
class _Registry:
    rules: CoachingRules
    messages: CommonMessages
    warnings: tuple[str, ...]


class _ConfigError(ValueError):
    pass


_CACHE: _Registry | None = None
_CACHE_LOCK = threading.Lock()


def _object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    document: dict[str, Any] = {}
    for key, value in pairs:
        if key in document:
            raise _ConfigError("JSON 包含重复字段")
        document[key] = value
    return document


def _reject_constant(value: str) -> None:
    raise _ConfigError("配置不支持非有限数值")


def _keys(value: Any, expected: set[str], label: str) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != expected:
        raise _ConfigError(f"{label} 字段不完整或包含未知字段")
    return value


def _version(data: dict[str, Any]) -> None:
    if type(data["schema_version"]) is not int or data["schema_version"] != 1:
        raise _ConfigError("schema_version 必须为整数 1")


def _number(data: dict[str, Any], key: str, label: str, *, minimum: float = 0,
            maximum: float | None = None, positive: bool = False) -> None:
    value = data[key]
    try:
        finite = type(value) in (int, float) and math.isfinite(value)
    except OverflowError:
        finite = False
    if (not finite or value < minimum or positive and value <= minimum
            or maximum is not None and value > maximum):
        raise _ConfigError(f"{label}.{key} 必须为范围内的有限数值")


def _integer(data: dict[str, Any], key: str, label: str, *, minimum: int = 1,
             maximum: int = 60000) -> None:
    if type(data[key]) is not int or not minimum <= data[key] <= maximum:
        raise _ConfigError(f"{label}.{key} 必须为 {minimum} 至 {maximum} 的整数")


def _section(document: Any, cls: type, label: str) -> dict[str, Any]:
    return _keys(document, {field.name for field in fields(cls)}, label)


def _validate_rules(document: Any) -> CoachingRules:
    data = _keys(document, {"schema_version", "driving", "focus", "lap_feedback", "welcome"}, "语音规则")
    _version(data)
    driving = _section(data["driving"], DrivingRules, "driving")
    for key in ("speed_loss_threshold_kmh", "speech_max_age_s", "max_speed_deficit_kmh"):
        _number(driving, key, "driving", positive=True)
    for key in ("brake_delta_threshold", "throttle_delta_threshold"):
        _number(driving, key, "driving", maximum=1, positive=True)
    for key in ("cooldown_s", "min_coaching_speed_kmh"):
        _number(driving, key, "driving")
    _number(driving, "throttle_brake_max", "driving", maximum=1, positive=True)
    _integer(driving, "spatial_points", "driving", minimum=2)
    _integer(driving, "segment_count", "driving", maximum=1000)
    if driving["max_speed_deficit_kmh"] <= driving["speed_loss_threshold_kmh"]:
        raise _ConfigError("driving.max_speed_deficit_kmh 必须大于速度差阈值")

    focus = _section(data["focus"], FocusRules, "focus")
    _integer(focus, "max_targets", "focus", maximum=32)
    _integer(focus, "lap_count", "focus", maximum=100)
    for key in ("max_message_chars", "max_corner_chars"):
        _integer(focus, key, "focus", maximum=4096)
    for key in ("steering_max", "min_speed_kmh", "straight_stable_s"):
        _number(focus, key, "focus")
    for key in ("brake_max", "throttle_min", "after_corner_min", "after_corner_max"):
        _number(focus, key, "focus", maximum=1)
    if focus["after_corner_min"] > focus["after_corner_max"]:
        raise _ConfigError("focus 弯后提醒窗口起点不能大于终点")

    feedback = _section(data["lap_feedback"], LapFeedbackRules, "lap_feedback")
    for key in ("delta_s", "pending_s", "steering_max"):
        _number(feedback, key, "lap_feedback")
    _number(feedback, "brake_max", "lap_feedback", maximum=1)

    welcome = _section(data["welcome"], WelcomeRules, "welcome")
    for key in welcome:
        _number(welcome, key, "welcome", maximum=1 if key == "fallback_throttle_max" else None)
    if welcome["max_sample_gap_s"] <= 0:
        raise _ConfigError("welcome.max_sample_gap_s 必须大于 0")
    if welcome["reconnect_grace_s"] < welcome["max_sample_gap_s"]:
        raise _ConfigError("welcome.reconnect_grace_s 不能小于最大采样间隔")
    if welcome["departure_speed_min"] <= welcome["fallback_speed_max"]:
        raise _ConfigError("welcome 离开确认速度必须大于停车兜底速度")

    return CoachingRules(DrivingRules(**driving), FocusRules(**focus),
                         LapFeedbackRules(**feedback), WelcomeRules(**welcome))


def _text(value: Any, label: str, *, maximum: int = 4096) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > maximum:
        raise _ConfigError(f"{label} 必须为非空短文本")
    if any(ord(character) < 32 and character not in "\n\t" for character in value):
        raise _ConfigError(f"{label} 不能包含控制字符")
    return value


def _validate_messages(document: Any) -> CommonMessages:
    data = _keys(document, {"schema_version", "welcome", "default_customer_name"}, "公共文案")
    _version(data)
    template = _text(data["welcome"], "welcome")
    try:
        for _literal, field, spec, conversion in _FORMATTER.parse(template):
            if field is not None and (field != "customer_name" or spec or conversion is not None):
                raise _ConfigError("welcome 只支持 {customer_name} 占位符")
    except ValueError as exc:
        if isinstance(exc, _ConfigError):
            raise
        raise _ConfigError("welcome 占位符格式无效") from exc
    name = _text(data["default_customer_name"], "default_customer_name", maximum=24)
    return CommonMessages(template, name)


def _read_document(path: Path, *, root: Path) -> Any:
    resolved = path.resolve()
    if not resolved.is_relative_to(root.resolve()):
        raise _ConfigError("配置路径超出应用目录")
    with resolved.open("rb") as handle:
        raw = handle.read(MAX_CONFIG_BYTES + 1)
    if len(raw) > MAX_CONFIG_BYTES:
        raise _ConfigError("文件超过 64 KiB")
    return json.loads(raw.decode("utf-8-sig"), object_pairs_hook=_object, parse_constant=_reject_constant)


def _bundled_paths(root: Path) -> tuple[Path, Path, Path]:
    if getattr(sys, "frozen", False):
        anchor = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent)).resolve()
        return anchor / "default_coaching_rules.json", anchor / "builtin_voice_packs" / "common.json", anchor
    return root / "packaging" / "default_coaching_rules.json", root / "packaging" / "default_voice_packs" / "common.json", root


def _load(external: Path, bundled: Path, root: Path, bundled_root: Path,
          validate: Callable[[Any], Any], label: str, warnings: list[str]) -> Any:
    try:
        return validate(_read_document(external, root=root))
    except (OSError, UnicodeError, ValueError, RecursionError, OverflowError) as exc:
        reason = str(exc) if isinstance(exc, _ConfigError) else "文件缺失或 JSON 无效"
        warnings.append(f"{label}：{reason}，已使用内置默认；修正后重启生效。")
        try:
            return validate(_read_document(bundled, root=bundled_root))
        except (OSError, UnicodeError, ValueError, RecursionError, OverflowError) as fallback_error:
            raise RuntimeError(f"内置{label}缺失或无效，请恢复完整配置文件。") from fallback_error


def _registry() -> _Registry:
    global _CACHE
    if _CACHE is not None:
        return _CACHE
    with _CACHE_LOCK:
        if _CACHE is None:
            root = Path(app_root()).resolve()
            bundled_rules, bundled_messages, anchor = _bundled_paths(root)
            warnings: list[str] = []
            rules = _load(root / "coaching_rules.json", bundled_rules, root, anchor,
                          _validate_rules, "语音规则配置", warnings)
            messages = _load(root / "voice_packs" / "common.json", bundled_messages, root, anchor,
                             _validate_messages, "公共语音文案", warnings)
            _CACHE = _Registry(rules, messages, tuple(warnings))
            for warning in warnings:
                logger.warning(warning)
    return _CACHE


def get_rules() -> CoachingRules:
    """Return the same immutable parameter snapshot for this process."""
    return _registry().rules


def render_welcome(customer_name: Any) -> str:
    """Insert the profile nickname once, without interpreting its contents."""
    messages = _registry().messages
    name = customer_name.strip() if isinstance(customer_name, str) else ""
    return messages.welcome.format_map({"customer_name": name or messages.default_customer_name})


def config_warnings() -> tuple[str, ...]:
    """Initialize both files once and expose their persistent startup warnings."""
    return _registry().warnings
