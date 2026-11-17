# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
"""Authorized Garage 61 downloads, explicit channel mapping, and local reference import."""
from __future__ import annotations

import csv
from datetime import datetime, timezone
import io
import json
import math
from pathlib import Path
import re
from typing import Any

from game_profiles import local_path
from reference_library import ExternalReferenceLibrary

CHANNELS = ("elapsed_time", "distance_pct", "speed", "throttle", "brake", "steering")
CANONICAL_UNITS = dict(zip(CHANNELS, ("s", "fraction", "km/h", "fraction", "fraction", "rad")))
MAX_BYTES = 32 * 1024 * 1024
MAX_ROWS = 60000


def _finite(value: Any, name: str, optional: bool = False) -> float | None:
    if value is None and optional:
        return None
    if isinstance(value, bool):
        raise ValueError(f"{name} 必须为有限数值。")
    try:
        result = float(value)
    except (ValueError, TypeError, OverflowError) as exc:
        raise ValueError(f"{name} 必须为有限数值。") from exc
    if not math.isfinite(result):
        raise ValueError(f"{name} 必须为有限数值。")
    return result


def _read_file(path: Path, maximum: int) -> bytes:
    path = local_path(path)
    if path.stat().st_size > maximum:
        raise ValueError("Garage 61 缓存文件超过允许大小。")
    with path.open("rb") as handle:
        value = handle.read(maximum + 1)
    if len(value) > maximum:
        raise ValueError("Garage 61 缓存文件超过允许大小。")
    return value


def _validate_source(source: dict[str, Any], lap_id: str) -> None:
    if not isinstance(source, dict) or str(source.get("id")) != lap_id:
        raise ValueError("Garage 61 返回的圈 ID 与请求不一致。")
    car, track = source.get("car"), source.get("track")
    if (not isinstance(car, dict) or not isinstance(track, dict)
            or car.get("platform") != "iracing" or track.get("platform") != "iracing"):
        raise ValueError("Garage 61 圈数据不属于 iRacing。")
    if source.get("clean") is not True:
        raise ValueError("该 Garage 61 圈未标记为干净有效圈，不能作为参考。")
    for flag in ("incomplete", "missing", "discontinuity", "offtrack", "pitlane", "pitIn", "pitOut"):
        value = source.get(flag)
        if value is not None and not isinstance(value, bool):
            raise ValueError("Garage 61 圈有效性字段格式异常。")
        if value is True:
            raise ValueError(f"Garage 61 圈包含 {flag} 标记，不能作为参考。")
    if _finite(source.get("lapTime"), "lapTime") < 10:
        raise ValueError("Garage 61 圈速异常。")
    if not isinstance(source.get("startTime"), str):
        raise ValueError("Garage 61 未提供原圈日期，无法导入可追溯参考。")


def _csv_rows(content: bytes) -> tuple[list[str], list[dict[str, str]]]:
    try:
        text = content.decode("utf-8-sig")
    except UnicodeError as exc:
        raise ValueError("Garage 61 CSV 不是可读取的 UTF-8 文本。") from exc
    lines = text.splitlines()
    while lines and (not lines[0].strip() or lines[0].lstrip().startswith(("#", "//"))):
        lines.pop(0)
    if not lines:
        raise ValueError("Garage 61 返回了空 CSV。")
    header_line = lines[0]
    delimiter = max((",", ";", "\t"), key=header_line.count)
    try:
        reader = csv.DictReader(io.StringIO("\n".join(lines)), delimiter=delimiter)
        headers = reader.fieldnames
        if (not headers or len(headers) > 256 or len(set(headers)) != len(headers)
                or any(not name or len(name) > 200 for name in headers)):
            raise ValueError("Garage 61 CSV 列名为空、重复或过多。")
        rows = []
        for index, row in enumerate(reader):
            if index >= MAX_ROWS:
                raise ValueError("Garage 61 CSV 超过 60000 个采样点。")
            if None in row or any(value is None for value in row.values()):
                raise ValueError("Garage 61 CSV 行列数不一致。")
            rows.append(row)
    except csv.Error as exc:
        raise ValueError("Garage 61 CSV 格式不正确。") from exc
    if len(rows) < 200:
        raise ValueError("Garage 61 CSV 至少需要 200 个采样点。")
    return list(headers), rows


def import_garage61_lap(storage: Any, gateway: Any, lap_id: str, *, car_model: str,
                        track_name: str, columns: dict | None = None, units: dict | None = None,
                        track_length_m: float | None = None) -> dict[str, Any]:
    if storage.game_id != "iracing":
        raise ValueError("Garage 61 圈只能导入 iRacing 参考库。")
    if not isinstance(lap_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,200}", lap_id):
        raise ValueError("Garage 61 圈 ID 格式不正确。")
    if any(not isinstance(value, str) or not value.strip() for value in (car_model, track_name)):
        raise ValueError("需要本地准确的车型代号与赛道布局。")
    car_model, track_name = car_model.strip(), track_name.strip()
    folder = local_path(storage.db_path.parent / "garage61_cache" / lap_id)
    raw_path, source_path = folder / "telemetry.raw.csv", folder / "source.json"
    if raw_path.exists() and source_path.exists():
        try:
            source = json.loads(_read_file(source_path, 1024 * 1024).decode("utf-8"))
        except (ValueError, UnicodeError) as exc:
            raise ValueError("Garage 61 来源缓存损坏，请删除该圈缓存后重新下载。") from exc
        _validate_source(source, lap_id)
        content = _read_file(raw_path, MAX_BYTES)
    else:
        original = gateway.get_lap(lap_id)
        _validate_source(original, lap_id)
        # Persist only source identity and driving conditions, not driver names,
        # customer IDs, authentication data, or unrelated account information.
        source = {key: original.get(key) for key in (
            "id", "car", "track", "startTime", "lapTime", "clean", "incomplete", "missing",
            "discontinuity", "offtrack", "pitlane", "pitIn", "pitOut", "trackTemp", "airTemp", "trackWetness")}
        source["cached_at"] = datetime.now(timezone.utc).isoformat()
        content = gateway.download_lap(lap_id)
        if not isinstance(content, bytes) or not content or len(content) > MAX_BYTES:
            raise ValueError("Garage 61 遥测为空或超过允许大小。")
        folder.mkdir(parents=True, exist_ok=True)
        raw_path.write_bytes(content)
        source_path.write_text(json.dumps(source, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")
    headers, rows = _csv_rows(content)
    if columns is None or units is None:
        return {"requires_mapping": True, "lap_id": lap_id, "csv_path": str(raw_path),
                "headers": headers, "preview": rows[:3], "source": source,
                "message": "遥测已下载并缓存，请确认六个通道的列名和单位；尚未导入参考库。"}
    if (not isinstance(columns, dict) or not isinstance(units, dict)
            or set(CHANNELS).difference(columns) or set(CHANNELS).difference(units)
            or len({columns[key] for key in CHANNELS}) != len(CHANNELS)
            or any(columns[key] not in headers for key in CHANNELS)):
        raise ValueError("请为六个通道选择不同且存在的 CSV 列。")
    factors = {"elapsed_time": {"s": 1, "ms": .001}, "distance_pct": {"fraction": 1, "percent": .01},
               "speed": {"km/h": 1, "m/s": 3.6}, "throttle": {"fraction": 1, "percent": .01},
               "brake": {"fraction": 1, "percent": .01}, "steering": {"rad": 1, "deg": math.pi / 180}}
    if units["distance_pct"] == "m":
        length = _finite(track_length_m, "赛道长度")
        if length <= 0:
            raise ValueError("距离为米时，必须提供可靠的正数赛道长度。")
        factors["distance_pct"]["m"] = 1 / length
    else:
        length = _finite(track_length_m, "赛道长度", optional=True)
        if length is not None and length <= 0:
            raise ValueError("赛道长度必须为正数。")
    if any(units[key] not in factors[key] for key in CHANNELS):
        raise ValueError("Garage 61 通道单位不支持；请明确选择单位，程序不猜测数值含义。")
    canonical = []
    origin = None
    for row in rows:
        point = {key: _finite(row[columns[key]], key) * factors[key][units[key]] for key in CHANNELS}
        if origin is None:
            origin = point["elapsed_time"]
        point["elapsed_time"] -= origin
        canonical.append(point)
    temperature = _finite(source.get("trackTemp"), "trackTemp", optional=True)
    wetness = _finite(source.get("trackWetness"), "trackWetness", optional=True)
    surface = "unknown" if wetness is None else "dry" if wetness == 0 else "wet"
    metadata = {"game_id": "iracing", "source_name": f"Garage 61 / 圈 {lap_id}",
                "source_url": f"https://garage61.net/api/v1/laps/{lap_id}",
                "source_lap_id": lap_id, "recorded_at": source["startTime"],
                "car_model": car_model, "track_name": track_name, "lap_time": source["lapTime"],
                "track_temp": temperature, "air_temp": source.get("airTemp"), "track_length_m": length,
                "status": "review_only", "conditions": {"surface": surface, "comparable": False},
                "units": CANONICAL_UNITS, "source_car": source["car"], "source_track": source["track"],
                "identity_mapping": {"local_car_model": car_model, "local_track_name": track_name,
                                     "confirmed_by": "user_import_selection"},
                "original_columns": columns, "original_units": units}
    normalized_path, metadata_path = folder / "reference.csv", folder / "reference.json"
    with normalized_path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=CHANNELS)
        writer.writeheader()
        writer.writerows(canonical)
    metadata_path.write_text(json.dumps(metadata, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")
    result = ExternalReferenceLibrary(storage.db_path, game_id="iracing").import_csv(normalized_path, metadata_path)
    return {**result, "requires_mapping": False, "lap_id": lap_id,
            "message": "参考已导入，默认仅复盘；确认可比条件后可显式启用实时参考。"}
