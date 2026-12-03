# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
"""Local customer names and voice preferences, separate from device credentials.

Only random identifiers are suitable for customer database paths. A nickname or
spoken address is display text and must never become a directory name.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import threading
from typing import Any
import unicodedata
import uuid

from runtime_paths import app_root


_UNSET = object()
_ID_PATTERN = re.compile(r"[0-9a-f]{32}\Z")
_PROFILE_KEYS = {"id", "nickname", "address", "legacy", "voice_enabled", "voice_style", "voice_id"}
DEFAULT_VOICE_GAIN_DB = 18
VOICE_GAIN_DB_CHOICES = (18, 21, 24)


def validate_voice_gain_db(value: Any) -> int:
    if type(value) is not int or value not in VOICE_GAIN_DB_CHOICES:
        raise ValueError("语音增强必须为 18、21 或 24 dB。")
    return value


def validate_customer_text(value: str, *, address: bool = False) -> str:
    """Validate user-facing text independently of filesystem identifiers."""
    label, maximum = ("称呼", 12) if address else ("昵称", 24)
    if not isinstance(value, str):
        raise ValueError(f"{label}必须为文字。")
    if any(unicodedata.category(character).startswith("C") for character in value):
        raise ValueError(f"{label}不能包含控制字符。")
    value = value.strip()
    if (not address and not value) or len(value) > maximum:
        requirement = "最多" if address else "不能为空，且最多"
        raise ValueError(f"{label}{requirement}为 {maximum} 个字。")
    if "/" in value or "\\" in value or value in (".", ".."):
        raise ValueError(f"{label}不能包含路径分隔符或路径名称。")
    return value


def _validate_voice(enabled: Any, style: Any, voice_id: Any) -> None:
    if type(enabled) is not bool:
        raise ValueError("语音开关必须为布尔值。")
    if style not in ("friendly", "engineer"):
        raise ValueError("语音风格必须为 friendly 或 engineer。")
    if voice_id is not None and (
        not isinstance(voice_id, str) or not voice_id.strip() or len(voice_id) > 2048
        or any(unicodedata.category(character).startswith("C") for character in voice_id)
    ):
        raise ValueError("声音必须为本地声线标识，或 None（自动中文）。")


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("客户档案存在重复字段。")
        result[key] = value
    return result


class CustomerProfileStore:
    """Cache a validated JSON store and persist every successful edit atomically."""

    def __init__(self, path: Path | str | None = None) -> None:
        self.path = Path(path) if path is not None else app_root() / "data" / "customer_profiles.json"
        self._lock = threading.RLock()
        if self.path.exists():
            try:
                data = json.loads(self.path.read_text(encoding="utf-8"), object_pairs_hook=_unique_object)
                self._validate(data)
                # Version 1 profiles created before gain controls remain valid.
                # Supply the default only in memory; opening a store never writes.
                for profile in data["customers"]:
                    profile.setdefault("voice_gain_db", DEFAULT_VOICE_GAIN_DB)
            except (ValueError, TypeError, UnicodeError) as exc:
                raise ValueError("客户档案文件损坏或格式不受支持；原文件已保留，请检查后重新启动。") from exc
            self._data = data
        else:
            legacy = self._new_profile("原有用户", "哥哥", legacy=True)
            self._data = {"version": 1, "selected_id": legacy["id"], "customers": [legacy]}

    @staticmethod
    def _new_profile(nickname: str, address: str, *, legacy: bool = False) -> dict[str, Any]:
        return {"id": uuid.uuid4().hex, "nickname": validate_customer_text(nickname),
                "address": validate_customer_text(address, address=True), "legacy": legacy,
                "voice_enabled": True, "voice_style": "friendly", "voice_id": None,
                "voice_gain_db": DEFAULT_VOICE_GAIN_DB}

    @staticmethod
    def _validate(data: Any) -> None:
        if not isinstance(data, dict) or set(data) != {"version", "selected_id", "customers"}:
            raise ValueError("无效的客户档案结构。")
        if type(data["version"]) is not int or data["version"] != 1:
            raise ValueError("不支持此客户档案版本。")
        customers = data["customers"]
        if not isinstance(customers, list) or not customers:
            raise ValueError("客户档案列表不能为空。")
        identifiers: set[str] = set()
        legacy_count = 0
        for profile in customers:
            if not isinstance(profile, dict) or not (
                _PROFILE_KEYS <= profile.keys() <= (_PROFILE_KEYS | {"voice_gain_db", "surface_mode"})
            ):
                raise ValueError("无效的客户字段。")
            if profile.get("surface_mode", "auto") not in ("auto", "dry", "wet"):
                raise ValueError("客户路面设置无效。")
            identifier = profile["id"]
            if not isinstance(identifier, str) or _ID_PATTERN.fullmatch(identifier) is None or identifier in identifiers:
                raise ValueError("无效或重复的客户标识。")
            identifiers.add(identifier)
            if profile["nickname"] != validate_customer_text(profile["nickname"]):
                raise ValueError("客户昵称格式错误。")
            if profile["address"] != validate_customer_text(profile["address"], address=True):
                raise ValueError("客户称呼格式错误。")
            if type(profile["legacy"]) is not bool:
                raise ValueError("无效的原有用户标识。")
            legacy_count += int(profile["legacy"])
            _validate_voice(profile["voice_enabled"], profile["voice_style"], profile["voice_id"])
            if "voice_gain_db" in profile:
                validate_voice_gain_db(profile["voice_gain_db"])
        if legacy_count != 1 or not isinstance(data["selected_id"], str) or data["selected_id"] not in identifiers:
            raise ValueError("当前客户或原有用户归属不明确。")

    def _write(self, data: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_name(f".{self.path.name}.{uuid.uuid4().hex}.tmp")
        try:
            with temporary.open("x", encoding="utf-8", newline="\n") as stream:
                json.dump(data, stream, ensure_ascii=False, indent=2)
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.path)
        finally:
            if temporary.exists():
                temporary.unlink()

    def _copy_data(self) -> dict[str, Any]:
        return {**self._data, "customers": [dict(profile) for profile in self._data["customers"]]}

    def _commit(self, data: dict[str, Any]) -> dict[str, Any]:
        self._write(data)
        self._data = data
        return self.current_customer()

    def ensure_persisted(self) -> None:
        """Freeze the first default customer's ID without rewriting existing profiles."""
        with self._lock:
            if not self.path.exists():
                self._write(self._copy_data())

    def list_customers(self) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(profile) for profile in self._data["customers"]]

    def current_customer(self) -> dict[str, Any]:
        with self._lock:
            return dict(next(profile for profile in self._data["customers"]
                             if profile["id"] == self._data["selected_id"]))

    def create_customer(self, nickname: str, address: str) -> dict[str, Any]:
        profile = self._new_profile(nickname, address)
        with self._lock:
            data = self._copy_data()
            data["customers"].append(profile)
            data["selected_id"] = profile["id"]
            return self._commit(data)

    def update_customer(self, nickname: str, address: str) -> dict[str, Any]:
        nickname, address = validate_customer_text(nickname), validate_customer_text(address, address=True)
        with self._lock:
            data = self._copy_data()
            current = next(profile for profile in data["customers"] if profile["id"] == data["selected_id"])
            current.update(nickname=nickname, address=address)
            return self._commit(data)

    def select_customer(self, customer_id: str) -> dict[str, Any]:
        with self._lock:
            if not isinstance(customer_id, str) or not any(profile["id"] == customer_id for profile in self._data["customers"]):
                raise ValueError("请选择已存在的客户档案。")
            data = self._copy_data()
            data["selected_id"] = customer_id
            return self._commit(data)

    def delete_customer(self, customer_id: str) -> dict[str, Any]:
        """Remove one identity atomically; filesystem cleanup belongs to its service."""
        with self._lock:
            if not isinstance(customer_id, str) or _ID_PATTERN.fullmatch(customer_id) is None:
                raise ValueError("请选择已存在的客户档案。")
            data = self._copy_data()
            target = next((item for item in data["customers"] if item["id"] == customer_id), None)
            if target is None:
                raise ValueError("客户档案已不存在，请刷新列表。")
            data["customers"] = [item for item in data["customers"] if item["id"] != customer_id]
            if target["legacy"]:
                data["customers"].append(self._new_profile("原有用户", "哥哥", legacy=True))
            if data["selected_id"] == customer_id:
                data["selected_id"] = next(item["id"] for item in data["customers"] if item["legacy"])
            self._validate(data)
            return self._commit(data)

    def update_voice(self, *, enabled: Any = _UNSET, style: Any = _UNSET,
                     voice_id: Any = _UNSET, gain_db: Any = _UNSET) -> dict[str, Any]:
        with self._lock:
            data = self._copy_data()
            current = next(profile for profile in data["customers"] if profile["id"] == data["selected_id"])
            for key, value in (("voice_enabled", enabled), ("voice_style", style), ("voice_id", voice_id),
                               ("voice_gain_db", gain_db)):
                if value is not _UNSET:
                    current[key] = value
            _validate_voice(current["voice_enabled"], current["voice_style"], current["voice_id"])
            validate_voice_gain_db(current["voice_gain_db"])
            return self._commit(data)

    def update_surface_mode(self, mode: str) -> dict[str, Any]:
        if mode not in ("auto", "dry", "wet"):
            raise ValueError("客户路面设置无效。")
        with self._lock:
            data = self._copy_data()
            current = next(profile for profile in data["customers"] if profile["id"] == data["selected_id"])
            current["surface_mode"] = mode
            return self._commit(data)
