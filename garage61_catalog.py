# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
"""Public content catalogs and exact native-ID matching, outside telemetry sampling."""
from __future__ import annotations

from copy import deepcopy
import json
from pathlib import Path
import re
import threading
import time
from typing import Any

from game_profiles import local_path


def positive_id(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        return None
    text = str(value).strip()
    return int(text) if re.fullmatch(r"[0-9]{1,10}", text) and 0 < int(text) <= 2147483647 else None


def read_iracing_content_ids(reader: Any, sample: Any) -> dict[str, int | None]:
    """Read session metadata only. Never freeze, change, or create game memory."""
    empty = {"iracing_car_id": None, "iracing_track_id": None}
    if getattr(sample, "game_id", "iracing") != "iracing":
        return empty
    try:
        sdk = getattr(reader, "ir", None)
        if sdk is None:
            return empty
        version = getattr(sdk, "session_info_update", None)
        weekend, drivers = sdk["WeekendInfo"], sdk["DriverInfo"]
        if not isinstance(weekend, dict) or not isinstance(drivers, dict):
            return empty
        track = str(weekend.get("TrackName") or "").strip()
        layout = str(weekend.get("TrackConfigName") or "").strip()
        full_track = f"{track} / {layout}" if track and layout else track
        track_id = positive_id(weekend.get("TrackID")) if full_track == sample.track_name else None
        player = drivers.get("DriverCarIdx")
        if isinstance(player, bool) or not isinstance(player, int) or player < 0:
            player = None
        car_id = None
        entries = drivers.get("Drivers")
        if isinstance(entries, (list, tuple)) and player is not None:
            for entry in entries:
                if not isinstance(entry, dict) or isinstance(entry.get("CarIdx"), bool) or entry.get("CarIdx") != player:
                    continue
                model = str(entry.get("CarPath") or entry.get("CarScreenName") or "").strip()
                if model == sample.car_model:
                    car_id = positive_id(entry.get("CarID"))
                break
        if version != getattr(sdk, "session_info_update", None):
            return empty
        return {"iracing_car_id": car_id, "iracing_track_id": track_id}
    except Exception:
        # Missing or changing optional metadata must never interrupt live capture.
        return empty


def catalog_label(item: dict[str, Any]) -> str:
    return f"{item.get('id')} | {item.get('name') or item.get('display_name') or item.get('model') or item.get('id')}" + (
        " / " + str(item["variant"]) if item.get("variant") else "")


def match_catalog(catalog: dict[str, Any], identity: dict[str, Any]) -> dict[str, Any]:
    """Map each platform_id exactly; duplicate IDs and approximate names stay unselected."""
    car = positive_id(identity.get("iracing_car_id"))
    track = positive_id(identity.get("iracing_track_id"))
    # Verified native identifiers for existing offline records that predate ID events.
    # These are iRacing IDs, not Garage 61 IDs; catalog lookup is still required.
    if car is None and identity.get("car_model") == "porsche9922cup":
        car = 208
    if track is None and identity.get("track_name") == "brandshatch indy / Indy":
        track = 146
    result: dict[str, Any] = {}
    notes = []
    for singular, plural, native_id, title in (("car", "cars", car, "车型"), ("track", "tracks", track, "赛道布局")):
        candidates = [item for item in catalog.get(plural, [])
                      if str(item.get("platform", "")).casefold() == "iracing"
                      and native_id is not None and positive_id(item.get("platform_id")) == native_id
                      and positive_id(item.get("id")) is not None]
        distinct = {positive_id(item["id"]) for item in candidates}
        selected = candidates[0] if len(distinct) == 1 else None
        result[singular + "_id"] = positive_id(selected["id"]) if selected else None
        result[singular + "_label"] = catalog_label(selected) if selected else ""
        notes.append(title + ("已自动对应" if selected else "存在多个对应，请手选" if len(distinct) > 1 else "暂无法精确对应，请从下拉目录选择"))
    result["message"] = "；".join(notes) + "。"
    return result


class Garage61Catalog:
    """Cache only public vehicle/layout descriptors, never account data or credentials."""
    def __init__(self, gateway: Any, *, cache_path: Path | None = None, ttl: float = 300) -> None:
        self.gateway = gateway
        self.cache_path = local_path(cache_path) if cache_path is not None else None
        self.ttl = ttl
        self._lock = threading.Lock()
        self._cached: dict[str, Any] | None = None

    @staticmethod
    def _records(records: Any) -> list[dict[str, Any]]:
        if not isinstance(records, list):
            raise ValueError("Garage 61 返回的目录格式无效。")
        result = []
        for item in records:
            if not isinstance(item, dict) or str(item.get("platform", "")).casefold() != "iracing":
                continue
            identifier = positive_id(item.get("id"))
            if identifier is None:
                continue
            result.append({"id": identifier, "platform": "iracing", "name": str(item.get("name") or identifier)[:300],
                           "variant": str(item.get("variant") or "")[:300],
                           "platform_id": positive_id(item.get("platform_id"))})
        return result

    def _load(self) -> dict[str, Any] | None:
        if self.cache_path is None:
            return None
        try:
            path = local_path(self.cache_path)
            if path.stat().st_size > 2 * 1024 * 1024:
                return None
            value = json.loads(path.read_text(encoding="utf-8"))
            saved = value["saved_at"]
            cars, tracks = self._records(value["cars"]), self._records(value["tracks"])
            if isinstance(saved, bool) or not isinstance(saved, (int, float)) or not 0 <= saved <= time.time() + 60 or not cars or not tracks:
                return None
            return {"cars": cars, "tracks": tracks, "saved_at": saved}
        except (OSError, ValueError, TypeError, KeyError):
            return None

    def _save(self, value: dict[str, Any]) -> None:
        if self.cache_path is None:
            return
        try:
            path = local_path(self.cache_path)
            path.parent.mkdir(parents=True, exist_ok=True)
            temporary = local_path(path.with_suffix(".tmp"))
            temporary.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
            temporary.replace(path)
        except (OSError, ValueError):
            pass  # Directory display still works if this optional cache is unwritable.

    def get(self, *, refresh: bool = False) -> dict[str, Any]:
        with self._lock:
            cached = self._cached or self._load()
            source, note = "cache", "使用本地车型与布局目录缓存。"
            if refresh or cached is None or time.time() - cached["saved_at"] >= self.ttl:
                try:
                    cars = self._records(self.gateway.find_cars())
                    tracks = self._records(self.gateway.find_tracks())
                    if not cars or not tracks:
                        raise ValueError("Garage 61 未返回可用的 iRacing 车型或赛道目录；请重新读取，或检查接口返回。")
                    cached = {"cars": cars, "tracks": tracks, "saved_at": time.time()}
                    source, note = "api", "Garage 61 车型与布局目录已读取。"
                    self._save(cached)
                except Exception:
                    if cached is None:
                        raise
                    note = "远端目录读取失败，使用已有本地目录；圈数据访问仍需连接与权限。"
            self._cached = cached
            return {**deepcopy(cached), "catalog_source": source, "message": note}
