# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
"""Project-local, explicit-unit CSV imports and traceable external references.

Active references require a known surface and the user's declaration of comparable
conditions. The track temperature may be recorded as unknown.
"""
from __future__ import annotations

from contextlib import closing
import csv
from datetime import datetime, timezone
import hashlib
import io
import json
import math
import os
from pathlib import Path
import sqlite3
from typing import Any
from urllib.parse import urlsplit

from game_profiles import bind_database_game, validate_game_id
from runtime_paths import app_root
from surface_policy import KNOWN_SURFACES, surface_from_conditions

PROJECT_DIR = app_root()
CHANNELS = ("elapsed_time", "distance_pct", "speed", "throttle", "brake", "steering")
MAX_CSV_BYTES = 32 * 1024 * 1024
MAX_METADATA_BYTES = 1024 * 1024
MAX_POINTS = 60000
MIN_POINTS = 200
MAX_TIME_GAP_S = 0.5
MAX_DISTANCE_GAP = 0.02


def local_path(value: str | Path) -> Path:
    """Reject lexical escapes before resolving symlinks/junctions, then recheck."""
    candidate = Path(value)
    lexical = Path(os.path.abspath(candidate if candidate.is_absolute() else PROJECT_DIR / candidate))
    if not lexical.is_relative_to(PROJECT_DIR):
        raise ValueError("参考文件和数据库路径必须位于项目目录内。")
    resolved = lexical.resolve()
    if not resolved.is_relative_to(PROJECT_DIR):
        raise ValueError("参考文件和数据库路径必须位于项目目录内。")
    return resolved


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


def _text(value: Any, field: str, maximum: int = 500) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > maximum:
        raise ValueError(f"{field} 必须是长度不超过 {maximum} 的非空文字。")
    return value.strip()


def _read_bounded(path: Path, maximum: int) -> bytes:
    if not path.is_file():
        raise ValueError(f"找不到文件：{path.name}")
    if path.stat().st_size > maximum:
        raise ValueError(f"{path.name} 文件过大，上限 {maximum // (1024 * 1024)} MiB。")
    with path.open("rb") as stream:
        content = stream.read(maximum + 1)
    if len(content) > maximum:
        raise ValueError(f"{path.name} 文件超过允许大小。")
    return content


def _json_object(content: bytes) -> dict[str, Any]:
    def unique_object(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError(f"JSON 重复字段：{key}")
            result[key] = value
        return result

    try:
        result = json.loads(content.decode("utf-8-sig"), object_pairs_hook=unique_object)
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError("元数据必须是 UTF-8 JSON 对象。") from exc
    if not isinstance(result, dict):
        raise ValueError("元数据必须是 JSON 对象。")
    return result


def _validate_metadata(raw: dict[str, Any]) -> dict[str, Any]:
    reserved = {"id", "source_kind", "point_count", "sha256", "csv_sha256", "imported_at",
                "csv_filename", "metadata_json", "points", "review_points", "profile", "lap_time_source"}
    if reserved.intersection(raw):
        raise ValueError("元数据包含程序保留字段：" + ", ".join(sorted(reserved.intersection(raw))))
    metadata = dict(raw)
    metadata["game_id"] = validate_game_id(raw.get("game_id", "iracing"))
    for key in ("source_name", "track_name", "car_model"):
        metadata[key] = _text(raw.get(key), key)
    recorded_at = _text(raw.get("recorded_at"), "recorded_at", 100)
    try:
        parsed = datetime.fromisoformat(recorded_at.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError("recorded_at 必须是含时区的 ISO 8601 时间。") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("recorded_at 必须包含时区，例如 +08:00 或 Z。")
    metadata["recorded_at"] = parsed.isoformat()
    metadata["lap_time"] = _number(raw.get("lap_time"), "lap_time")
    if metadata["lap_time"] < 10:
        raise ValueError("lap_time 必须至少为 10 秒；成绩数字不能代替完整遥测。")
    if "track_temp" not in raw:
        raise ValueError("缺少 track_temp；温度未知请显式填写 null。")
    metadata["track_temp"] = _number(raw["track_temp"], "track_temp", optional=True)
    metadata["air_temp"] = _number(raw.get("air_temp"), "air_temp", optional=True)
    metadata["track_length_m"] = _number(raw.get("track_length_m"), "track_length_m", optional=True)
    if metadata["track_length_m"] is not None and metadata["track_length_m"] <= 0:
        raise ValueError("track_length_m 必须大于零。")
    source_url = raw.get("source_url")
    if source_url is not None:
        source_url = _text(source_url, "source_url", 2048)
        try:
            url = urlsplit(source_url)
        except ValueError as exc:
            raise ValueError("source_url 必须是 http 或 https 来源链接。") from exc
        if url.scheme not in ("http", "https") or not url.netloc:
            raise ValueError("source_url 必须是 http 或 https 来源链接。")
    metadata["source_url"] = source_url
    status = raw.get("status", "review_only")
    if status not in ("review_only", "active"):
        raise ValueError("status 必须是 review_only 或 active。")
    conditions = raw.get("conditions", {})
    if not isinstance(conditions, dict):
        raise ValueError("conditions 必须是 JSON 对象。")
    conditions = dict(conditions)
    surface = conditions.get("surface", "unknown")
    if surface not in (*KNOWN_SURFACES, "unknown"):
        raise ValueError("conditions.surface 必须是 dry、wet 或 unknown。")
    comparable = conditions.get("comparable", False)
    if not isinstance(comparable, bool):
        raise ValueError("conditions.comparable 必须为 true 或 false。")
    conditions.update(surface=surface, comparable=comparable)
    if status == "active" and (surface not in KNOWN_SURFACES or not comparable):
        raise ValueError("实时参考 active 需要明确干地或湿地，并设为 comparable=true。")
    metadata["status"] = status
    metadata["conditions"] = conditions
    units = raw.get("units")
    if not isinstance(units, dict) or set(CHANNELS).difference(units):
        raise ValueError("units 必须显式声明 elapsed_time、distance_pct、speed、throttle、brake、steering 的单位。")
    supported = {
        "elapsed_time": {"s": 1.0, "ms": .001},
        "distance_pct": {"fraction": 1.0, "percent": .01},
        "speed": {"km/h": 1.0, "m/s": 3.6},
        "throttle": {"fraction": 1.0, "percent": .01},
        "brake": {"fraction": 1.0, "percent": .01},
        "steering": {"rad": 1.0, "deg": math.pi / 180},
    }
    for field in CHANNELS:
        if not isinstance(units[field], str) or units[field] not in supported[field]:
            raise ValueError(f"units.{field} 不支持 {units[field]!r}，可用 {', '.join(supported[field])}。")
    metadata["units"] = {field: units[field] for field in CHANNELS}
    columns = raw.get("columns", {})
    if not isinstance(columns, dict) or set(columns).difference(CHANNELS):
        raise ValueError("columns 只能包含六个标准遥测通道名。")
    metadata["columns"] = {field: _text(columns.get(field, field), f"columns.{field}", 100)
                           for field in CHANNELS}
    if len(set(metadata["columns"].values())) != len(CHANNELS):
        raise ValueError("columns 不能把多个通道映射到同一 CSV 列。")
    delimiter = raw.get("delimiter", ",")
    if delimiter not in (",", ";", "\t"):
        raise ValueError("delimiter 只能是逗号、分号或制表符。")
    metadata["delimiter"] = delimiter
    corners = raw.get("corners", [])
    if not isinstance(corners, list) or len(corners) > 100:
        raise ValueError("corners 必须是最多 100 项的列表。")
    if corners:
        from corner_review import validate_corners
        metadata["corners"] = validate_corners(corners)
    else:
        metadata["corners"] = []
    # Canonical JSON also rejects non-finite values in any additional provenance.
    try:
        json.dumps(metadata, allow_nan=False)
    except (ValueError, TypeError) as exc:
        raise ValueError("元数据中包含不支持或非有限的值。") from exc
    return metadata


def _parse_points(content: bytes, metadata: dict[str, Any]) -> list[dict[str, float]]:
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
        reader = csv.DictReader(io.StringIO(text, newline=""), delimiter=metadata["delimiter"], strict=True)
        fields = reader.fieldnames
        if not fields or len(fields) != len(set(fields)):
            raise ValueError("CSV 必须有不重复的列名。")
        missing = set(metadata["columns"].values()).difference(fields)
        if missing:
            raise ValueError(f"CSV 缺少遥测列：{', '.join(sorted(missing))}；不会用零值补齐。")
        previous = None
        for row_number, row in enumerate(reader, start=2):
            if len(points) >= MAX_POINTS:
                raise ValueError(f"单圈最多允许 {MAX_POINTS} 个采样点。")
            if None in row or any(value is None for value in row.values()):
                raise ValueError(f"CSV 第 {row_number} 行列数不一致。")
            point = {field: _number(row[metadata["columns"][field]], f"第{row_number}行 {field}")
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


class ExternalReferenceLibrary:
    """Persist external imports separately from personal recorded laps.

    Import validates everything before beginning a write transaction. Identical
    CSV bytes and equivalent JSON metadata import once, even under a new name.
    """

    def __init__(self, db_path: str | Path, game_id: str = "iracing"):
        self.game_id = validate_game_id(game_id)
        self.db_path = local_path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as connection:
            bind_database_game(connection, self.game_id)
            connection.execute("PRAGMA journal_mode=WAL")
            connection.executescript("""
                CREATE TABLE IF NOT EXISTS external_references (
                    id INTEGER PRIMARY KEY,
                    source_name TEXT NOT NULL,
                    track_name TEXT NOT NULL,
                    car_model TEXT NOT NULL,
                    lap_time REAL NOT NULL CHECK(lap_time > 0),
                    track_temp REAL,
                    status TEXT NOT NULL CHECK(status IN ('active','review_only')),
                    point_count INTEGER NOT NULL,
                    sha256 TEXT NOT NULL UNIQUE,
                    csv_sha256 TEXT NOT NULL,
                    imported_at TEXT NOT NULL,
                    csv_filename TEXT NOT NULL,
                    metadata_json TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS external_reference_lookup ON
                    external_references(track_name, car_model, status, track_temp, lap_time);
                CREATE TABLE IF NOT EXISTS external_reference_points (
                    reference_id INTEGER NOT NULL REFERENCES external_references(id) ON DELETE CASCADE,
                    sample_index INTEGER NOT NULL,
                    elapsed_time REAL NOT NULL CHECK(elapsed_time >= 0),
                    distance_pct REAL NOT NULL CHECK(distance_pct BETWEEN 0 AND 1),
                    speed REAL NOT NULL CHECK(speed >= 0),
                    throttle REAL NOT NULL CHECK(throttle BETWEEN 0 AND 1),
                    brake REAL NOT NULL CHECK(brake BETWEEN 0 AND 1),
                    steering REAL NOT NULL,
                    PRIMARY KEY(reference_id, sample_index)
                );
            """)
            connection.commit()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(str(self.db_path), timeout=5)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("PRAGMA busy_timeout=5000")
        return connection

    def _decode(self, row: sqlite3.Row) -> dict[str, Any]:
        result = json.loads(row["metadata_json"])
        result["game_id"] = validate_game_id(result.get("game_id", "iracing"))
        if result["game_id"] != self.game_id:
            raise ValueError("参考记录所属游戏与数据库不一致，不能跨游戏读取。")
        result.update({key: row[key] for key in (
            "source_name", "track_name", "car_model", "lap_time", "track_temp", "status",
            "point_count", "sha256", "csv_sha256", "imported_at", "csv_filename")})
        result.update(id=f"external:{row['id']}", source_kind="external", lap_time_source="imported",
                      surface=surface_from_conditions(result.get("conditions")))
        return result

    def _load_reference(self, connection: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
        result = self._decode(row)
        result["points"] = [dict(point) for point in connection.execute("""
            SELECT elapsed_time,distance_pct,speed,throttle,brake,steering
            FROM external_reference_points WHERE reference_id=? ORDER BY sample_index
        """, (row["id"],))]
        return result

    def import_csv(self, csv_path: str | Path, metadata_path: str | Path) -> dict[str, Any]:
        csv_file = local_path(csv_path)
        metadata_file = local_path(metadata_path)
        content = _read_bounded(csv_file, MAX_CSV_BYTES)
        metadata = _validate_metadata(_json_object(_read_bounded(metadata_file, MAX_METADATA_BYTES)))
        return self._import_content(csv_file.name, content, metadata)

    def import_local_csv(self, csv_path: str | Path) -> dict[str, Any]:
        """Import the app's self-contained CSV; no sidecar is read or written."""
        from local_telemetry_csv import decode_local_csv
        csv_file = local_path(csv_path)
        content, raw = decode_local_csv(_read_bounded(csv_file, MAX_CSV_BYTES))
        metadata = _validate_metadata(raw)
        return self._import_content(csv_file.name, content, metadata)

    def _import_content(self, filename: str, content: bytes, metadata: dict[str, Any]) -> dict[str, Any]:
        """Shared validation/transaction for local files and authorized platform data."""
        if metadata["game_id"] != self.game_id:
            raise ValueError("CSV 元数据所属游戏与当前参考库不匹配；请切换到对应游戏。")
        points = _parse_points(content, metadata)
        metadata_json = json.dumps(metadata, sort_keys=True, ensure_ascii=False, allow_nan=False)
        csv_digest = hashlib.sha256(content).hexdigest()
        fingerprint = hashlib.sha256(content + b"\0" + metadata_json.encode("utf-8")).hexdigest()
        legacy_fingerprint = None
        if self.game_id == "iracing":
            legacy_metadata = {key: value for key, value in metadata.items() if key != "game_id"}
            legacy_json = json.dumps(legacy_metadata, sort_keys=True, ensure_ascii=False, allow_nan=False)
            legacy_fingerprint = hashlib.sha256(content + b"\0" + legacy_json.encode("utf-8")).hexdigest()
        with closing(self._connect()) as connection:
            with connection:
                legacy_row = connection.execute(
                    "SELECT id FROM external_references WHERE sha256=?", (legacy_fingerprint,)
                ).fetchone() if legacy_fingerprint else None
                if legacy_row is not None:
                    # Preserve prior ids and any explicit disabled state when an
                    # older iRacing import omitted the newly added game_id.
                    identifier = legacy_row["id"]
                    return self.get_reference(identifier)
                # A unique insert acquires the SQLite write lock before checking
                # identity, so concurrent imports of the same content are also
                # idempotent rather than racing a SELECT followed by INSERT.
                cursor = connection.execute("""
                    INSERT OR IGNORE INTO external_references
                        (source_name,track_name,car_model,lap_time,track_temp,status,point_count,
                         sha256,csv_sha256,imported_at,csv_filename,metadata_json)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
                """, (metadata["source_name"], metadata["track_name"], metadata["car_model"],
                      metadata["lap_time"], metadata["track_temp"], metadata["status"], len(points),
                      fingerprint, csv_digest, datetime.now(timezone.utc).isoformat(),
                      filename, metadata_json))
                inserted = cursor.rowcount == 1
                identifier = connection.execute("SELECT id FROM external_references WHERE sha256=?",
                                                (fingerprint,)).fetchone()["id"]
                if inserted:
                    connection.executemany("""
                        INSERT INTO external_reference_points
                            (reference_id,sample_index,elapsed_time,distance_pct,speed,throttle,brake,steering)
                        VALUES (?,?,?,?,?,?,?,?)
                    """, ((identifier, index, *(point[channel] for channel in CHANNELS))
                          for index, point in enumerate(points)))
        return self.get_reference(identifier)

    def list_references(self) -> list[dict[str, Any]]:
        with closing(self._connect()) as connection:
            return [self._decode(row) for row in connection.execute(
                "SELECT * FROM external_references ORDER BY id")]

    @staticmethod
    def _identifier(reference_id: str | int) -> int:
        if isinstance(reference_id, bool):
            raise ValueError("参考圈 ID 必须为 external:N。")
        if isinstance(reference_id, str):
            reference_id = reference_id.removeprefix("external:")
            if not reference_id.isdecimal():
                raise ValueError("参考圈 ID 必须为 external:N。")
            reference_id = int(reference_id)
        if not isinstance(reference_id, int) or reference_id < 1:
            raise ValueError("参考圈 ID 必须为 external:N。")
        return reference_id

    def get_reference(self, reference_id: str | int) -> dict[str, Any] | None:
        reference_id = self._identifier(reference_id)
        with closing(self._connect()) as connection:
            row = connection.execute("SELECT * FROM external_references WHERE id=?",
                                     (reference_id,)).fetchone()
            return self._load_reference(connection, row) if row is not None else None

    def disable_reference(self, reference_id: str | int) -> bool:
        """Keep an import for review while removing it from live selection.

        Its original import fingerprint remains unchanged. Re-importing the
        identical CSV and original metadata therefore finds this disabled row,
        rather than unexpectedly enabling it again. There is no implicit enable.
        """
        reference_id = self._identifier(reference_id)
        with closing(self._connect()) as connection:
            with connection:
                # Acquire the write lock before reading JSON so concurrent
                # disable/import operations observe an atomic status change.
                connection.execute("BEGIN IMMEDIATE")
                row = connection.execute("SELECT metadata_json FROM external_references WHERE id=?",
                                         (reference_id,)).fetchone()
                if row is None:
                    return False
                metadata = json.loads(row["metadata_json"])
                metadata["status"] = "review_only"
                connection.execute("""
                    UPDATE external_references SET status='review_only', metadata_json=? WHERE id=?
                """, (json.dumps(metadata, sort_keys=True, ensure_ascii=False, allow_nan=False), reference_id))
        return True

    def enable_reference(self, reference_id: str | int, *, confirm_comparable: bool = False,
                         surface: str | None = None) -> bool:
        """Explicitly confirm comparability, retaining all original source metadata."""
        if confirm_comparable is not True:
            raise ValueError("请先明确确认车型、布局及参考条件可比。")
        if surface is not None and (not isinstance(surface, str) or surface not in KNOWN_SURFACES):
            raise ValueError("请选择干地或湿地。")
        reference_id = self._identifier(reference_id)
        with closing(self._connect()) as connection:
            with connection:
                connection.execute("BEGIN IMMEDIATE")
                row = connection.execute("SELECT metadata_json FROM external_references WHERE id=?",
                                         (reference_id,)).fetchone()
                if row is None:
                    return False
                metadata = json.loads(row["metadata_json"])
                conditions = dict(metadata.get("conditions", {}))
                if surface is not None:
                    previous_surface = conditions.get("surface", "unknown")
                    if previous_surface == "unknown":
                        conditions.update(surface=surface, surface_source="user_enabled_reference")
                    elif surface != previous_surface:
                        raise ValueError("该参考圈已有明确路面，不能重新标记。")
                conditions["comparable"] = True
                conditions["comparability_confirmation"] = "user_enabled_reference"
                metadata.update(status="active", conditions=conditions)
                metadata = _validate_metadata(metadata)
                connection.execute("UPDATE external_references SET status='active',metadata_json=? WHERE id=?",
                                   (json.dumps(metadata, ensure_ascii=False, sort_keys=True, allow_nan=False), reference_id))
        return True

    def find_reference(self, track_name: str, car_model: str, track_temp: float | None,
                       personal_lap_time: float | None = None) -> dict[str, Any] | None:
        if track_temp is None:
            return None
        try:
            temperature = _number(track_temp, "track_temp")
        except ValueError:
            return None
        return self._select_reference(track_name, car_model, "dry", personal_lap_time, temperature)

    def find_surface_reference(self, track_name: str, car_model: str, surface: str,
                               personal_lap_time: float | None = None) -> dict[str, Any] | None:
        """Return the fastest eligible external lap on the same known surface."""
        if not isinstance(surface, str) or surface not in KNOWN_SURFACES:
            return None
        return self._select_reference(track_name, car_model, surface, personal_lap_time)

    def _select_reference(self, track_name: str, car_model: str, surface: str,
                          personal_lap_time: float | None,
                          temperature: float | None = None) -> dict[str, Any] | None:
        ceiling = _number(personal_lap_time, "personal_lap_time", optional=True)
        if ceiling is not None and ceiling <= 0:
            raise ValueError("personal_lap_time 必须为正数。")
        with closing(self._connect()) as connection:
            row = connection.execute("""
                SELECT * FROM external_references
                WHERE track_name=? AND car_model=? AND status='active'
                    AND json_extract(metadata_json, '$.conditions.surface')=?
                    AND json_type(metadata_json, '$.conditions.comparable')='true'
                    AND (? IS NULL OR track_temp BETWEEN ? - 2 AND ? + 2)
                    AND (? IS NULL OR lap_time < ?)
                ORDER BY lap_time, id LIMIT 1
            """, (track_name, car_model, surface, temperature, temperature, temperature,
                  ceiling, ceiling)).fetchone()
            return self._load_reference(connection, row) if row is not None else None
