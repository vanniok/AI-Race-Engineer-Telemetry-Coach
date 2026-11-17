# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
"""Validated, immutable offline wording and delivery loaded once per process.

Only the two existing styles are configurable. External JSON is preferred, and
an invalid external file falls back as a whole to the bundled default for that
style. Reading configuration never writes back to the customer's files.
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import json
import logging
import math
from pathlib import Path
import string
import sys
import threading
from types import MappingProxyType
from typing import Any

from runtime_paths import app_root


logger = logging.getLogger(__name__)
STYLES = ("friendly", "engineer")
MAX_PACK_BYTES = 64 * 1024
_FORMATTER = string.Formatter()
_EVENT_FIELDS = MappingProxyType({
    "lap_first": frozenset({"address"}),
    "lap_best": frozenset({"address"}),
    "lap_faster": frozenset({"address"}),
    "lap_steady": frozenset({"address"}),
    "lap_slower": frozenset({"address"}),
    "advice_brake": frozenset({"address", "deficit"}),
    "advice_throttle": frozenset({"address", "deficit"}),
    "advice_speed": frozenset({"address", "deficit"}),
    "focus_reminder": frozenset({"address", "message", "corner", "topic"}),
    "focus_short": frozenset({"address", "corner", "topic"}),
    "test": frozenset({"address"}),
    "test_english": frozenset({"address"}),
    "diagnostic": frozenset(),
})
_DELIVERY_RANGES = MappingProxyType({
    "sapi_rate": (-10, 10), "pitch": (-10, 10),
    "volume": (0, 100), "fallback_rate": (80, 400),
})
_METRIC_KEYS = frozenset({"brake_start", "brake_release", "throttle_recovery", "min_speed", "default"})


@dataclass(frozen=True, slots=True)
class VoicePack:
    id: str
    schema_version: int
    delivery: Mapping[str, int]
    messages: Mapping[str, tuple[str, ...]]
    labels: Mapping[str, Any]


@dataclass(frozen=True, slots=True)
class _Registry:
    packs: Mapping[str, VoicePack]
    warnings: tuple[str, ...]


class _PackError(ValueError):
    pass


_CACHE: _Registry | None = None
_CACHE_LOCK = threading.Lock()


def _style(style: str) -> str:
    if not isinstance(style, str) or style not in STYLES:
        raise ValueError("语音风格必须为 friendly 或 engineer。")
    return style


def _object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = {}
    for key, value in pairs:
        if key in result:
            raise _PackError("JSON 包含重复字段")
        result[key] = value
    return result


def _reject_constant(value: str) -> None:
    raise _PackError(f"不支持的数值：{value}")


def _keys(value: Any, expected: set[str] | frozenset[str], name: str) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != expected:
        raise _PackError(f"{name} 字段不完整或包含未知字段")
    return value


def _template(value: Any, fields: frozenset[str], name: str) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > 4096:
        raise _PackError(f"{name} 必须为非空短文本")
    try:
        for _literal, field, spec, conversion in _FORMATTER.parse(value):
            if field is None:
                continue
            if field not in fields or conversion is not None:
                raise _PackError(f"{name} 包含不支持的占位符")
            if spec and not (field == "deficit" and spec == ".0f"):
                raise _PackError(f"{name} 包含不支持的格式")
    except ValueError as exc:
        if isinstance(exc, _PackError):
            raise
        raise _PackError(f"{name} 占位符格式无效") from exc
    return value


def _validate(document: Any, style: str) -> VoicePack:
    data = _keys(document, {"id", "schema_version", "delivery", "messages", "labels"}, "语音包")
    if data["id"] != style or type(data["schema_version"]) is not int or data["schema_version"] != 1:
        raise _PackError("id 或 schema_version 无效")
    delivery = _keys(data["delivery"], set(_DELIVERY_RANGES), "delivery")
    for key, (low, high) in _DELIVERY_RANGES.items():
        if type(delivery[key]) is not int or not low <= delivery[key] <= high:
            raise _PackError(f"delivery.{key} 必须为 {low} 至 {high} 的整数")
    messages = _keys(data["messages"], set(_EVENT_FIELDS), "messages")
    frozen_messages = {}
    for event, fields in _EVENT_FIELDS.items():
        variants = messages[event]
        if not isinstance(variants, list) or not 1 <= len(variants) <= 32:
            raise _PackError(f"messages.{event} 必须为非空文本数组（最多 32 条）")
        if event in {"test", "test_english", "diagnostic"} and len(variants) != 3:
            raise _PackError(f"messages.{event} 必须包含三条测试句")
        frozen_messages[event] = tuple(_template(item, fields, f"messages.{event}") for item in variants)
    labels = _keys(data["labels"], {"metric", "corner_default"}, "labels")
    metric = _keys(labels["metric"], _METRIC_KEYS, "labels.metric")
    frozen_metric = MappingProxyType({
        key: _template(value, frozenset(), f"labels.metric.{key}") for key, value in metric.items()
    })
    frozen_labels = MappingProxyType({
        "metric": frozen_metric,
        "corner_default": _template(labels["corner_default"], frozenset(), "labels.corner_default"),
    })
    return VoicePack(style, 1, MappingProxyType(dict(delivery)),
                     MappingProxyType(frozen_messages), frozen_labels)


def _read_pack(path: Path, *, root: Path, style: str) -> VoicePack:
    # resolve() also catches a directory junction or a file symlink that would
    # otherwise let an apparently local configuration read outside its root.
    resolved = path.resolve()
    if not resolved.is_relative_to(root.resolve()):
        raise _PackError("配置路径超出应用目录")
    with resolved.open("rb") as stream:
        raw = stream.read(MAX_PACK_BYTES + 1)
    if len(raw) > MAX_PACK_BYTES:
        raise _PackError("文件超过 64 KiB")
    document = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=_object,
                          parse_constant=_reject_constant)
    return _validate(document, style)


def _bundled_directory(root: Path) -> tuple[Path, Path]:
    if getattr(sys, "frozen", False):
        resource_root = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent)).resolve()
        return resource_root / "builtin_voice_packs", resource_root
    return root / "packaging" / "default_voice_packs", root


def _registry() -> _Registry:
    global _CACHE
    if _CACHE is not None:
        return _CACHE
    with _CACHE_LOCK:
        if _CACHE is not None:
            return _CACHE
        root = Path(app_root()).resolve()
        bundled, resource_root = _bundled_directory(root)
        packs = {}
        warnings = []
        for style in STYLES:
            try:
                pack = _read_pack(root / "voice_packs" / f"{style}.json", root=root, style=style)
            except (OSError, UnicodeError, ValueError, RecursionError) as exc:
                # Reasons describe the schema or missing file without including
                # arbitrary content from an untrusted JSON file in the UI.
                reason = str(exc) if isinstance(exc, _PackError) else "文件缺失或 JSON 无效"
                warnings.append(f"语音包 {style}：{reason}，已使用内置默认；修正后重启生效。")
                try:
                    pack = _read_pack(bundled / f"{style}.json", root=resource_root, style=style)
                except (OSError, UnicodeError, ValueError, RecursionError) as builtin_error:
                    raise RuntimeError(f"内置语音包 {style} 缺失或无效，请重新安装完整程序。") from builtin_error
            packs[style] = pack
        _CACHE = _Registry(MappingProxyType(packs), tuple(warnings))
        for warning in warnings:
            logger.warning(warning)
        return _CACHE


def get_pack(style: str) -> VoicePack:
    """Return the cached immutable pack for an existing style."""
    style = _style(style)
    return _registry().packs[style]


def event_templates(event: str, style: str = "friendly") -> tuple[str, ...]:
    """Read validated template variants without touching the filesystem again."""
    pack = get_pack(style)
    try:
        return pack.messages[event]
    except (KeyError, TypeError):
        raise ValueError(f"未知语音事件：{event}") from None


def render_event(event: str, *, style: str = "friendly", address: str = "哥哥",
                 index: int = 0, **values: Any) -> str:
    """Render only approved simple fields; address includes its own comma."""
    templates = event_templates(event, style)
    if type(index) is not int:
        raise ValueError("语音模板序号必须为整数。")
    name = str(address or "").strip()
    fields = {"address": f"{name}，" if name else ""}
    for key, value in values.items():
        if key not in _EVENT_FIELDS[event]:
            raise ValueError(f"语音事件 {event} 不支持参数 {key}。")
        if key == "deficit":
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
                raise ValueError("速度差必须为有限数值。")
        elif not isinstance(value, str):
            raise ValueError(f"语音参数 {key} 必须为文本。")
        fields[key] = value
    try:
        return templates[index % len(templates)].format_map(fields)
    except KeyError as exc:
        raise ValueError(f"语音事件 {event} 缺少参数 {exc.args[0]}。") from None


def preview_phrases(style: str, *, address: str = "哥哥", language: str = "zh") -> tuple[str, str, str]:
    if language not in {"zh", "en"}:
        raise ValueError("语音预览语言必须为 zh 或 en。")
    event = "test_english" if language == "en" else "test"
    return tuple(render_event(event, style=style, address=address, index=index) for index in range(3))


def metric_label(metric: str, *, style: str = "friendly") -> str:
    labels = get_pack(style).labels
    if metric == "corner_default":
        return labels["corner_default"]
    return labels["metric"].get(metric, labels["metric"]["default"])


def corner_label(*, style: str = "friendly") -> str:
    return get_pack(style).labels["corner_default"]


def config_warnings() -> tuple[str, ...]:
    """Initialize both styles once and expose one persistent startup warning each."""
    return _registry().warnings
