# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
# Modified for the AC-only V2.0 release.
"""One-file local telemetry interchange; the marker identifies a format, not authorship.

Only the first two CSV records form the envelope. The following bytes are the
ordinary six-channel telemetry table, protected against accidental alteration
by its SHA256. No extra metadata file or temporary file is required.
"""
from __future__ import annotations

import csv
from datetime import datetime
import hashlib
import io
import json
import math
import re
from typing import Any


FORMAT_ID = "milyun-racing-coach-telemetry"
FORMAT_VERSION = 1
MAGIC = "#MILYUN_RACING_COACH_TELEMETRY_CSV"
MAX_CSV_BYTES = 32 * 1024 * 1024
MAX_METADATA_BYTES = 1024 * 1024
CHANNELS = ("elapsed_time", "distance_pct", "speed", "throttle", "brake", "steering")
_UNITS = {
    "elapsed_time": {"s", "ms"}, "distance_pct": {"fraction", "percent"},
    "speed": {"km/h", "m/s"}, "throttle": {"fraction", "percent"},
    "brake": {"fraction", "percent"}, "steering": {"rad", "deg"},
}


def _finite(value: Any, label: str, *, optional: bool = False) -> float | None:
    if optional and value is None:
        return None
    if type(value) not in (int, float):
        raise ValueError(f"本地CSV的{label}必须为明确的有限数值。")
    try:
        number = float(value)
    except (ValueError, OverflowError) as exc:
        raise ValueError(f"本地CSV的{label}不是有效数值。") from exc
    if not math.isfinite(number):
        raise ValueError(f"本地CSV的{label}必须为有限数值。")
    return number


def _record(metadata: Any, *, require_complete: bool) -> dict[str, Any]:
    if not isinstance(metadata, dict):
        raise ValueError("本地CSV缺少有效的记录信息。")
    record = dict(metadata)
    if record.get("game_id") != "ac":
        raise ValueError("本地CSV必须明确标记游戏为 ac。")
    for key in ("source_name", "track_name", "car_model"):
        value = record.get(key)
        if not isinstance(value, str) or not value.strip() or len(value) > 500:
            raise ValueError(f"本地CSV缺少有效的{key}，不能根据当前游戏猜测。")
    timestamp = record.get("recorded_at")
    try:
        if not isinstance(timestamp, str) or len(timestamp) > 100:
            raise ValueError
        moment = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
        if moment.tzinfo is None or moment.utcoffset() is None:
            raise ValueError
    except ValueError as exc:
        raise ValueError("本地CSV的采集时间必须包含时区。") from exc
    if _finite(record.get("lap_time"), "圈时") <= 0:
        raise ValueError("本地CSV的圈时必须大于零。")
    if "track_temp" not in record:
        raise ValueError("本地CSV必须明确保存赛道温度，未知时应为 null。")
    for key in ("track_temp", "air_temp", "track_length_m"):
        value = _finite(record.get(key), key, optional=True)
        if key == "track_length_m" and value is not None and value <= 0:
            raise ValueError("本地CSV的赛道长度必须大于零。")
    units = record.get("units")
    if not isinstance(units, dict) or set(units) != set(CHANNELS):
        raise ValueError("本地CSV必须保存六个遥测通道的明确单位。")
    for key, allowed in _UNITS.items():
        if not isinstance(units[key], str) or units[key] not in allowed:
            raise ValueError(f"本地CSV的{key}单位不受支持。")
    conditions = record.get("conditions")
    if (not isinstance(conditions, dict)
            or conditions.get("surface") not in ("dry", "wet", "unknown")
            or type(conditions.get("comparable")) is not bool):
        raise ValueError("本地CSV必须明确保存路面及可比条件，未知条件不能推定。")
    if record.get("complete") is True:
        if record.get("valid") is not True or record.get("record_type") != "completed_lap":
            raise ValueError("本地CSV不是已确认有效的完整遥测圈。")
        if record.get("status") != "review_only":
            raise ValueError("本地完整圈导入必须先为仅复盘，不能直接获得实时参考资格。")
    elif record.get("complete") is False:
        if (record.get("valid") is not False or record.get("record_type") != "practice_fragment"
                or record.get("status") != "incomplete"):
            raise ValueError("本地CSV的未完成片段标记不一致。")
        if require_complete:
            raise ValueError("这是未完成练习片段，缺少完整圈遥测。")
    else:
        raise ValueError("本地CSV缺少明确的完整圈标记。")
    return record


def _no_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("本地CSV记录信息包含重复字段。")
        result[key] = value
    return result


def _reject_constant(value: str) -> None:
    raise ValueError("本地CSV记录信息不能包含非有限数值。")


def _json_float(value: str) -> float:
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("本地CSV记录信息不能包含溢出的数值。")
    return number


def _header_row(text: str) -> list[str]:
    try:
        rows = list(csv.reader(io.StringIO(text), strict=True))
    except csv.Error as exc:
        raise ValueError("本地CSV文件头格式损坏，请从历史记录重新导出。") from exc
    if len(rows) != 1:
        raise ValueError("本地CSV文件头必须为一个完整记录。")
    return rows[0]


def _metadata_field(text: str) -> str:
    # This field can be larger than csv.field_size_limit(). Decode this one
    # strictly quoted field locally rather than changing a process-global limit.
    prefix = '#metadata,"'
    if not text.startswith(prefix) or not text.endswith('"'):
        raise ValueError("本地CSV缺少配套记录信息，请从历史记录重新导出。")
    source = text[len(prefix):-1]
    result = []
    index = 0
    while index < len(source):
        char = source[index]
        if char == '"':
            if index + 1 >= len(source) or source[index + 1] != '"':
                raise ValueError("本地CSV记录信息的引号格式损坏。")
            index += 1
        result.append(char)
        index += 1
    return "".join(result)


def _unsupported_header(first: str) -> None:
    fields = {field.strip().upper() for field in first.replace(";", ",").split(",")}
    if {"LAP", "LAPTIME"}.issubset(fields):
        raise ValueError("这是圈速成绩表，缺少逐点时间、位置、速度、油门、刹车和方向，不能作为遥测参考圈。")
    if set(CHANNELS).issubset({field.strip().lower() for field in first.split(",")}):
        raise ValueError("这是旧版或缺少本程序格式信息的遥测CSV，请从历史记录重新导出完整圈。")
    raise ValueError("只支持本程序在本地采集并导出的完整遥测CSV；其他工具的普通CSV不能直接导入。")


def encode_local_csv(points_csv: bytes, metadata: dict[str, Any]) -> bytes:
    """Wrap one already-exported six-channel CSV without writing another file."""
    if not isinstance(points_csv, bytes) or not 0 < len(points_csv) <= MAX_CSV_BYTES:
        raise ValueError("本地遥测CSV内容为空或超过32 MiB。")
    record = _record(metadata, require_complete=False)
    try:
        body = points_csv.decode("utf-8-sig").encode("utf-8")
        envelope = json.dumps({"format_id": FORMAT_ID, "format_version": FORMAT_VERSION,
                               "telemetry_sha256": hashlib.sha256(body).hexdigest(), "record": record},
                              ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except (UnicodeError, ValueError, TypeError, RecursionError) as exc:
        raise ValueError("本地CSV的编码或记录信息不正确。") from exc
    if len(envelope.encode("utf-8")) > MAX_METADATA_BYTES:
        raise ValueError("本地CSV记录信息超过1 MiB。")
    header = io.StringIO(newline="")
    writer = csv.writer(header, lineterminator="\n")
    writer.writerow((MAGIC, FORMAT_VERSION))
    writer.writerow(("#metadata", envelope))
    content = header.getvalue().encode("utf-8-sig") + body
    if len(content) > MAX_CSV_BYTES:
        raise ValueError("本地遥测CSV超过32 MiB。")
    return content


def decode_local_csv(content: bytes, *, require_complete: bool = True) -> tuple[bytes, dict[str, Any]]:
    """Validate a bounded envelope; full telemetry checks remain in the library."""
    if not isinstance(content, bytes) or not 0 < len(content) <= MAX_CSV_BYTES:
        raise ValueError("本地遥测CSV内容为空或超过32 MiB。")
    try:
        text = content.decode("utf-8-sig")
    except UnicodeError as exc:
        raise ValueError("本地遥测CSV必须为UTF-8编码。") from exc
    first, separator, remainder = text.partition("\n")
    if not first.rstrip("\r").startswith(MAGIC):
        _unsupported_header(first)
    if not separator or _header_row(first.rstrip("\r")) != [MAGIC, str(FORMAT_VERSION)]:
        raise ValueError("本地CSV格式版本不受支持，请使用当前程序重新导出。")
    second, separator, body_text = remainder.partition("\n")
    # A quoted JSON record can at most double its quotes in the CSV envelope.
    if not separator or len(second.encode("utf-8")) > MAX_METADATA_BYTES * 2 + 32:
        raise ValueError("本地CSV缺少记录信息或记录信息过大。")
    encoded_metadata = _metadata_field(second.rstrip("\r"))
    if len(encoded_metadata.encode("utf-8")) > MAX_METADATA_BYTES:
        raise ValueError("本地CSV缺少配套记录信息，请从历史记录重新导出。")
    try:
        envelope = json.loads(encoded_metadata, object_pairs_hook=_no_duplicate_keys,
                              parse_constant=_reject_constant, parse_float=_json_float)
    except (ValueError, RecursionError) as exc:
        raise ValueError("本地CSV记录信息损坏，请从历史记录重新导出。") from exc
    if not isinstance(envelope, dict) or set(envelope) != {
            "format_id", "format_version", "telemetry_sha256", "record"}:
        raise ValueError("本地CSV封装字段不完整或包含未知字段。")
    if (envelope["format_id"] != FORMAT_ID or type(envelope["format_version"]) is not int
            or envelope["format_version"] != FORMAT_VERSION):
        raise ValueError("本地CSV格式版本不受支持。")
    digest = envelope["telemetry_sha256"]
    if not isinstance(digest, str) or re.fullmatch(r"[0-9a-f]{64}", digest) is None:
        raise ValueError("本地CSV缺少有效的遥测内容校验值。")
    body = body_text.encode("utf-8")
    if not body or hashlib.sha256(body).hexdigest() != digest:
        raise ValueError("本地CSV遥测内容校验失败，文件可能已修改或损坏，请重新导出。")
    record = _record(envelope["record"], require_complete=require_complete)
    return body, record


MAX_POINTS = 60000
MIN_POINTS = 200
MAX_TIME_GAP_S = 0.5
MAX_DISTANCE_GAP = 0.02


def _number(value: Any, field: str, *, optional: bool = False) -> float | None:
    if optional and value is None:
        return None
    if isinstance(value, bool):
        raise ValueError(f"{field} 必须是有限数值。")
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"{field} 必须是有限数值。") from exc
    if not math.isfinite(result):
        raise ValueError(f"{field} 必须是有限数值。")
    return result


def parse_lap_points(content: bytes, metadata: dict[str, Any]) -> list[dict[str, float]]:
    try:
        text = content.decode("utf-8-sig")
    except UnicodeError as exc:
        raise ValueError("CSV 请保存为 UTF-8 编码。") from exc
    factors = {
        "elapsed_time": .001 if metadata["units"]["elapsed_time"] == "ms" else 1.0,
        "distance_pct": .01 if metadata["units"]["distance_pct"] == "percent" else 1.0,
        "speed": 3.6 if metadata["units"]["speed"] == "m/s" else 1.0,
        "throttle": .01 if metadata["units"]["throttle"] == "percent" else 1.0,
        "brake": .01 if metadata["units"]["brake"] == "percent" else 1.0,
        "steering": math.pi / 180 if metadata["units"]["steering"] == "deg" else 1.0,
    }
    points = []
    try:
        reader = csv.DictReader(io.StringIO(text, newline=""), delimiter=",", strict=True)
        fields = reader.fieldnames
        if not fields or len(fields) != len(set(fields)):
            raise ValueError("CSV 必须有不重复的列名。")
        missing = set(CHANNELS).difference(fields)
        if missing:
            raise ValueError(f"CSV 缺少遥测列：{', '.join(sorted(missing))}；不会用零值补齐。")
        previous = None
        for row_number, row in enumerate(reader, start=2):
            if len(points) >= MAX_POINTS:
                raise ValueError(f"单圈最多允许 {MAX_POINTS} 个采样点。")
            if None in row or any(value is None for value in row.values()):
                raise ValueError(f"CSV 第 {row_number} 行列数不一致。")
            point = {field: _number(row[field], f"第{row_number}行 {field}")
                     * factors[field] for field in CHANNELS}
            if not 0 <= point["distance_pct"] <= 1:
                raise ValueError("distance_pct 需要在 0..1，检查距离单位；文件必须只包含一圈。")
            if point["elapsed_time"] < 0 or point["speed"] < 0:
                raise ValueError("时间和速度不能小于零。")
            if any(not 0 <= point[field] <= 1 for field in ("throttle", "brake")):
                raise ValueError("油门和刹车需要在 0..1，检查控制输入单位。")
            if previous is not None:
                time_gap = point["elapsed_time"] - previous["elapsed_time"]
                distance_gap = point["distance_pct"] - previous["distance_pct"]
                if time_gap <= 0:
                    raise ValueError("CSV 时间必须严格递增；不接受多圈或重复时间。")
                if distance_gap <= 0:
                    raise ValueError("CSV 距离必须严格递增；停车、回退或多圈无法可靠定位损失。")
                if time_gap > MAX_TIME_GAP_S + 1e-8 or distance_gap > MAX_DISTANCE_GAP + 1e-8:
                    raise ValueError("遥测采样缺口过大（超过 0.5 秒或 2% 圈距离）。")
            points.append(point)
            previous = point
    except csv.Error as exc:
        raise ValueError(f"CSV 格式错误：{exc}") from exc
    if len(points) < MIN_POINTS:
        raise ValueError(f"完整参考圈至少需要 {MIN_POINTS} 个遥测采样点。")
    if points[0]["distance_pct"] > .002 or points[-1]["distance_pct"] < .998:
        raise ValueError("残圈不能导入：遥测必须覆盖完整起终点（0..1）。")
    if abs(points[0]["elapsed_time"]) > 1e-6:
        raise ValueError("elapsed_time 必须从 0 秒开始，请在导出时选择单圈累计时间。")
    duration = points[-1]["elapsed_time"]
    if abs(duration - metadata["lap_time"]) > .5:
        raise ValueError("遥测结束时间与元数据 lap_time 相差超过 0.5 秒。")
    return points
