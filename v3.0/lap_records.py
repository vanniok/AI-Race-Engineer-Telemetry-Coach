# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
# Modified for the AC-only V2.0 release.
"""Customer-local history and explicit CSV exports; SQLite remains authoritative.

Best exports follow the fastest stored lap for each layout, car and known surface.
"""
from __future__ import annotations

import csv
from datetime import datetime, timezone
import hashlib
import io
import json
import math
import os
from pathlib import Path
import re
import threading
from typing import Any
import uuid
import weakref

from game_profiles import local_path, validate_game_id
from local_telemetry_csv import FORMAT_VERSION, decode_local_csv, encode_local_csv
from surface_policy import KNOWN_SURFACES, surface_for_lap


CHANNELS = ("elapsed_time", "distance_pct", "speed", "throttle", "brake", "steering")
UNITS = {"elapsed_time": "s", "distance_pct": "fraction", "speed": "km/h",
         "throttle": "fraction", "brake": "fraction", "steering": "rad"}
MAX_JSON_BYTES = 2 * 1024 * 1024
MAX_CSV_BYTES = 32 * 1024 * 1024
MAX_POINTS = 60000
_LOCK_GUARD = threading.Lock()
_ROOT_LOCKS: weakref.WeakValueDictionary[str, Any] = weakref.WeakValueDictionary()


class _RootLock:
    def __init__(self) -> None:
        self.lock = threading.RLock()


def _root_lock(root: Path) -> _RootLock:
    with _LOCK_GUARD:
        key = os.path.normcase(str(root))
        shared = _ROOT_LOCKS.get(key)
        if shared is None:
            shared = _RootLock()
            _ROOT_LOCKS[key] = shared
        return shared


def _text(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > 2048:
        raise ValueError(f"{field}不能为空且必须为有效文字。")
    return value.strip()


def _number(value: Any, field: str) -> float:
    if isinstance(value, bool):
        raise ValueError(f"{field}必须为有限数值。")
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"{field}必须为有限数值。") from exc
    if not math.isfinite(result):
        raise ValueError(f"{field}必须为有限数值。")
    return result


def _timestamp(value: Any) -> str:
    if value is None:
        return datetime.now(timezone.utc).isoformat()
    moment = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if moment.tzinfo is None or moment.utcoffset() is None:
        raise ValueError("记录时间必须包含时区。")
    return moment.astimezone(timezone.utc).isoformat()


def _best_key(lap: dict[str, Any]) -> tuple[str, str, str]:
    return lap["track_name"], lap["car_model"], surface_for_lap(lap)


class LapRecordService:
    """All output and report access stays beside this customer's game database."""

    def __init__(self, storage: Any, customer_id: str) -> None:
        if not isinstance(customer_id, str) or re.fullmatch(r"[0-9a-f]{32}", customer_id) is None:
            raise ValueError("客户档案标识无效。")
        if getattr(storage, "_customer_id", customer_id) != customer_id:
            raise ValueError("客户与圈记录数据库不匹配。")
        self.storage = storage
        self.customer_id = customer_id
        self.game_id = validate_game_id(storage.game_id)
        self.root = local_path(storage.db_path).parent
        # Production paths encode ownership; injected work fixtures need not.
        parts = self.root.parts
        if "customers" in parts:
            position = len(parts) - 1 - tuple(reversed(parts)).index("customers")
            scope = parts[position + 1:]
            race_scope = (self.game_id == "ac" and scope == (customer_id, "ac_races", "ac")
                          and storage.db_path.name == "race_laps.db")
            if scope != (customer_id, self.game_id) and not race_scope:
                raise ValueError("客户与游戏记录目录不匹配。")
        self._shared_lock = _root_lock(self.root)
        self._lock = self._shared_lock.lock

    def _path(self, relative: str | Path) -> Path:
        candidate = self.root / relative
        resolved = local_path(candidate)
        if not resolved.is_relative_to(self.root):
            raise ValueError("记录文件不能离开当前客户的游戏目录。")
        # Refuse aliases even when they point to another subfolder inside root.
        current = candidate
        while current != self.root:
            if current.is_symlink() or getattr(current, "is_junction", lambda: False)():
                raise ValueError("记录文件目录不能是链接。")
            current = current.parent
        return resolved

    def _read_json(self, path: Path) -> dict[str, Any]:
        path = self._path(path.relative_to(self.root))
        if not path.is_file() or path.stat().st_size > MAX_JSON_BYTES:
            raise ValueError("记录信息文件不存在或过大。")
        with path.open("rb") as handle:
            raw = handle.read(MAX_JSON_BYTES + 1)
        if len(raw) > MAX_JSON_BYTES:
            raise ValueError("记录信息文件过大。")
        result = json.loads(raw.decode("utf-8-sig"))
        if not isinstance(result, dict):
            raise ValueError("记录信息格式不正确。")
        return result

    def _combination(self, lap: dict[str, Any]) -> str:
        payload = json.dumps([self.game_id, *_best_key(lap)],
                             ensure_ascii=False, separators=(",", ":"))
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:24]

    def _bests(self, laps: list[dict[str, Any]]) -> list[dict[str, Any]]:
        choices: dict[tuple[str, str, str], dict[str, Any]] = {}
        for lap in laps:
            if lap.get("game_id", self.game_id) != self.game_id:
                raise ValueError("历史圈包含其他游戏的数据。")
            key = _best_key(lap)
            if key[2] not in KNOWN_SURFACES:
                continue
            previous = choices.get(key)
            if previous is None or (lap["lap_time"], lap["id"]) < (previous["lap_time"], previous["id"]):
                choices[key] = {**lap, "surface": key[2]}
        return [choices[key] for key in sorted(choices)]

    def history(self) -> dict[str, Any]:
        laps = [{**lap, "surface": surface_for_lap(lap)} for lap in self.storage.list_laps()]
        bests = self._bests(laps)
        errors = []
        for best in bests:
            try:
                best["export"] = self._existing_best(best)
            except (OSError, ValueError) as exc:
                best["export"] = None
                errors.append(f"圈 {best['id']} 最佳CSV读取失败：{exc}")
        try:
            reports = self._reports({lap["id"] for lap in laps})
        except (OSError, ValueError) as exc:
            reports = []
            errors.append(f"历史报告读取失败：{exc}")
        return {"customer_id": self.customer_id, "game_id": self.game_id,
                "data_directory": str(self.root), "laps": laps, "bests": bests, "reports": reports,
                "history_errors": errors}

    def _reports(self, lap_ids: set[int]) -> list[dict[str, Any]]:
        folder = self._path("reviews")
        if not folder.is_dir():
            return []
        reports = []
        for path in folder.glob("*.json"):
            try:
                raw = self._read_json(path)
                current = raw["current"]
                reference = raw["reference"]
                if not isinstance(current, dict) or not isinstance(reference, dict):
                    continue
                if current.get("game_id") != self.game_id or reference.get("game_id") != self.game_id:
                    continue
                identifier = current.get("id", current.get("lap_id"))
                if identifier is not None and (type(identifier) is not int or identifier not in lap_ids):
                    continue
                markdown = self._path(path.with_suffix(".md").relative_to(self.root))
                if not markdown.is_file():
                    continue
                created = _timestamp(raw["created_at"])
                lap_time = _number(current.get("lap_time"), "圈时")
                if lap_time <= 0:
                    continue
                reports.append({"path": str(markdown), "markdown": str(markdown),
                                "json": str(path), "created_at": created,
                                "game_id": self.game_id, "lap_id": identifier,
                                "reference_id": reference.get("id"),
                                "track_name": _text(current.get("track_name"), "赛道"),
                                "car_model": _text(current.get("car_model"), "车型"),
                                "lap_time": lap_time, "surface": surface_for_lap(current)})
            except (OSError, ValueError, TypeError, KeyError):
                continue  # An interrupted/old report cannot hide the valid records.
        return sorted(reports, key=lambda item: (item["created_at"], item["path"]), reverse=True)

    def _points_csv(self, raw: Any) -> bytes:
        if not isinstance(raw, (list, tuple)) or not 2 <= len(raw) <= MAX_POINTS:
            raise ValueError("至少需要两个遥测点；最多允许60000点。")
        output = io.StringIO(newline="")
        writer = csv.DictWriter(output, fieldnames=CHANNELS, lineterminator="\n")
        writer.writeheader()
        first_distance = previous_distance = previous_time = None
        for point in raw:
            if not isinstance(point, dict):
                raise ValueError("遥测点格式不正确。")
            if point.get("elapsed_time") is None:
                raise ValueError("该记录缺少圈内累计时间，不能伪造CSV时间轴。")
            values = {key: _number(point.get(key), key) for key in CHANNELS}
            distance, elapsed = values["distance_pct"], values["elapsed_time"]
            if not 0 <= distance <= 1 or elapsed < 0 or values["speed"] < 0:
                raise ValueError("遥测距离、时间或速度超出范围。")
            if any(not 0 <= values[key] <= 1 for key in ("throttle", "brake")):
                raise ValueError("遥测油门和刹车必须在0到1之间。")
            if previous_distance is not None and (distance < previous_distance or elapsed < previous_time):
                raise ValueError("遥测时间或位置发生倒退。")
            if first_distance is None:
                first_distance = distance
            previous_distance, previous_time = distance, elapsed
            writer.writerow(values)
        if previous_distance <= first_distance:
            raise ValueError("至少需要两个不同赛道位置的遥测点。")
        result = output.getvalue().encode("utf-8-sig")
        if len(result) > MAX_CSV_BYTES:
            raise ValueError("导出CSV过大。")
        return result

    def _metadata(self, record: dict[str, Any], *, complete: bool) -> dict[str, Any]:
        if record.get("game_id", self.game_id) != self.game_id:
            raise ValueError("记录与当前游戏不匹配。")
        duration = _number(record.get("lap_time"), "圈时")
        if duration <= 0:
            raise ValueError("圈时必须大于零。")
        return {"game_id": self.game_id, "source_name": "本机个人遥测记录" if complete else "本机未完成练习片段",
                "recorded_at": _timestamp(record.get("created_at")),
                "track_name": _text(record.get("track_name"), "赛道"),
                "car_model": _text(record.get("car_model"), "车型"),
                "lap_time": duration, "track_temp": record.get("track_temp"),
                "air_temp": record.get("air_temp"), "track_length_m": record.get("track_length_m"),
                "status": "review_only" if complete else "incomplete",
                "conditions": {"surface": surface_for_lap(record), "comparable": False},
                "units": dict(UNITS), "customer_id": self.customer_id,
                "source_lap_id": record.get("id") if complete else None,
                "complete": complete, **({"valid": True} if complete else {}),
                "record_type": "completed_lap" if complete else "practice_fragment",
                "provenance": {"session_id": record.get("session_id"),
                               "lap_number": record.get("lap_number"),
                               "time_source": record.get("lap_time_source"),
                               **({"fragment_capture": {key: value for key, value in record["fragment_capture"].items()
                                    if key in ("source", "start_pct", "end_pct", "start_elapsed_s", "end_elapsed_s",
                                               "duration_s", "point_count", "start_game_lap_time", "end_game_lap_time")}}
                                  if not complete and isinstance(record.get("fragment_capture"), dict) else {})}}

    def _atomic_json(self, destination: Path, value: dict[str, Any]) -> None:
        content = json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
        # Keep names short for portable copies on Windows without long paths.
        temporary = destination.with_name(".t" + uuid.uuid4().hex[:16] + ".tmp")
        try:
            with temporary.open("x", encoding="utf-8", newline="\n") as handle:
                handle.write(content)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, destination)
        finally:
            temporary.unlink(missing_ok=True)

    def _publish(self, folder: Path, record: dict[str, Any], *, complete: bool,
                 is_current: Any = None) -> dict[str, Any]:
        def check_current() -> None:
            if is_current is not None and not is_current():
                raise ValueError("片段请求已取消，未发布记录文件。")
        check_current()
        content = self._points_csv(record.get("points"))
        metadata = self._metadata(record, complete=complete)
        if complete:
            content = encode_local_csv(content, metadata)
        folder = self._path(folder.relative_to(self.root))
        folder.mkdir(parents=True, exist_ok=True)
        name = ("lap_" + str(record["id"]) if complete else "fragment") + "_" + uuid.uuid4().hex[:12]
        csv_path = folder / (name + ".csv")
        json_path = None if complete else folder / (name + ".json")
        if not complete:
            metadata["export_info"] = {"csv_filename": csv_path.name,
                                       "csv_sha256": hashlib.sha256(content).hexdigest()}
        temporary = folder / (".t" + uuid.uuid4().hex[:16] + ".tmp")
        try:
            with temporary.open("xb") as handle:
                handle.write(content)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, csv_path)
            if json_path is not None:
                self._atomic_json(json_path, metadata)  # Fragment metadata publishes last.
            check_current()
        except Exception:
            csv_path.unlink(missing_ok=True)
            if json_path is not None:
                json_path.unlink(missing_ok=True)
            raise
        finally:
            temporary.unlink(missing_ok=True)
        result = {"csv": str(csv_path), "metadata": str(json_path) if json_path is not None else None,
                  "lap_id": record.get("id"), "customer_id": self.customer_id,
                  "game_id": self.game_id, "complete": complete}
        if complete:
            result["format_version"] = FORMAT_VERSION
        return result

    def export_lap(self, lap_id: int) -> dict[str, Any]:
        with self._lock:
            record = self.storage.get_lap(lap_id)
            if record is None:
                raise ValueError("未找到当前客户的已保存圈。")
            return self._publish(self._path("exports/laps"), record, complete=True)

    def _existing_best(self, best: dict[str, Any]) -> dict[str, Any] | None:
        folder = self._path(Path("exports/best") / self._combination(best))
        index = folder / "best.json"
        try:
            raw = self._read_json(index)
            if (raw.get("customer_id") != self.customer_id or raw.get("game_id") != self.game_id
                    or raw.get("lap_id") != best["id"] or raw.get("complete") is not True
                    or raw.get("surface") != best["surface"]
                    or type(raw.get("format_version")) is not int
                    or raw.get("format_version") != FORMAT_VERSION):
                return None
            csv_path = self._path(Path(raw["csv_relative"]))
            if csv_path.parent != folder:
                return None
            content, metadata = self._read_complete_export(csv_path)
            if (metadata.get("customer_id") != self.customer_id or metadata.get("game_id") != self.game_id
                    or metadata.get("source_lap_id") != best["id"] or metadata.get("complete") is not True
                    or metadata.get("track_name") != best["track_name"] or metadata.get("car_model") != best["car_model"]
                    or metadata["conditions"]["surface"] != best["surface"]
                    or metadata.get("lap_time") != best["lap_time"]):
                return None
            if hashlib.sha256(content).hexdigest() != raw.get("csv_sha256"):
                return None
            return {"csv": str(csv_path), "metadata": None, "lap_id": best["id"],
                    "customer_id": self.customer_id, "game_id": self.game_id, "complete": True,
                    "format_version": FORMAT_VERSION, "surface": best["surface"]}
        except (OSError, ValueError, TypeError, KeyError):
            return None

    def _read_complete_export(self, path: Path) -> tuple[bytes, dict[str, Any]]:
        """Bound cache/prune reads, and accept only this app's new complete format."""
        path = self._path(path.relative_to(self.root))
        if not path.is_file() or not 0 < path.stat().st_size <= MAX_CSV_BYTES:
            raise ValueError("完整圈CSV不存在或过大。")
        with path.open("rb") as handle:
            content = handle.read(MAX_CSV_BYTES + 1)
        if len(content) > MAX_CSV_BYTES:
            raise ValueError("完整圈CSV过大。")
        _points, metadata = decode_local_csv(content)
        return content, metadata

    def ensure_best(self, lap_id: int) -> dict[str, Any] | None:
        with self._lock:
            best = next((lap for lap in self._bests(self.storage.list_laps()) if lap["id"] == lap_id), None)
            if best is None:
                return None
            existing = self._existing_best(best)
            if existing is not None:
                return existing
            record = self.storage.get_lap(lap_id)
            if record is None:
                raise ValueError("个人最佳记录已不存在。")
            key = _best_key(best)
            if _best_key(record) != key:
                return None
            folder = self._path(Path("exports/best") / self._combination(best))
            result = self._publish(folder, record, complete=True)
            result["surface"] = best["surface"]
            try:
                # The writer may have committed a faster lap during file output.
                latest = next((lap for lap in self._bests(self.storage.list_laps())
                               if _best_key(lap) == key), None)
                if latest is None or latest["id"] != lap_id:
                    Path(result["csv"]).unlink(missing_ok=True)
                    return None
                self._atomic_json(folder / "best.json", {
                    **{key: value for key, value in result.items() if key not in ("csv", "metadata")},
                    "csv_relative": str(Path(result["csv"]).relative_to(self.root)),
                    "csv_sha256": hashlib.sha256(self._read_complete_export(Path(result["csv"]))[0]).hexdigest()})
            except Exception:
                Path(result["csv"]).unlink(missing_ok=True)
                raise
            self._prune_best_pairs(folder, result, key)
            return result

    def _prune_best_pairs(self, folder: Path, keep: dict[str, Any], key: tuple[str, str, str]) -> None:
        # Prune only owned, valid exports in this exact surface group.
        for csv_path in folder.glob("lap_*.csv"):
            if csv_path == Path(keep["csv"]):
                continue
            try:
                _content, raw = self._read_complete_export(csv_path)
                if (raw.get("customer_id") != self.customer_id or raw.get("game_id") != self.game_id
                        or raw.get("complete") is not True
                        or type(raw.get("source_lap_id")) is not int
                        or csv_path.parent != folder
                        or (raw.get("track_name"), raw.get("car_model"), raw["conditions"]["surface"]) != key
                        or not csv_path.name.startswith("lap_" + str(raw["source_lap_id"]) + "_")):
                    continue
                csv_path.unlink(missing_ok=True)
            except (OSError, ValueError, TypeError):
                continue  # Cleanup failure cannot invalidate the published best.

    def ensure_bests(self) -> list[dict[str, Any]]:
        results = []
        errors = []
        for record in self._bests(self.storage.list_laps()):
            try:
                result = self.ensure_best(record["id"])
                if result is not None:
                    results.append(result)
            except (ValueError, OSError) as exc:
                errors.append(f"圈 {record['id']}：{exc}")
        if errors:
            raise ValueError("；".join(errors))
        return results

    def write_fragment(self, record: dict[str, Any], *, is_current: Any = None) -> dict[str, Any]:
        if not isinstance(record, dict):
            raise ValueError("练习片段格式不正确。")
        if record.get("customer_id", self.customer_id) != self.customer_id:
            raise ValueError("练习片段与当前客户不匹配。")
        with self._lock:
            return self._publish(self._path("fragments"), record, complete=False, is_current=is_current)
