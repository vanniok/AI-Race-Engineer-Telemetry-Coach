# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
"""Transactional removal of one local customer, with recoverable cleanup.

Only explicitly owned customer/game paths move.  Profiles are committed after
staging succeeds; credentials, device configuration, logs and other customers
are never removal targets.  No shell commands or game/audio APIs are used.
"""
from __future__ import annotations

from contextlib import nullcontext
import json
import os
from pathlib import Path
import re
import shutil
import stat
import threading
from typing import Any
import uuid
import weakref

from game_profiles import PROJECT_DIR


_UUID = re.compile(r"[0-9a-f]{32}\Z")
_PENDING = ".customer_delete_pending"
_MANIFEST = "manifest.json"
_MAX_MANIFEST_BYTES = 32768
_REPARSE = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
_LOCK_GUARD = threading.Lock()
_LOCKS: weakref.WeakValueDictionary[str, Any] = weakref.WeakValueDictionary()


class _SharedLock:
    def __init__(self):
        self.lock = threading.RLock()


class CustomerDeletionError(RuntimeError):
    """Pre-commit failure; report whether staged data was fully restored."""

    def __init__(self, message: str, *, rollback_complete: bool,
                 pending_directory: str | None = None):
        super().__init__(message)
        self.rollback_complete = rollback_complete
        self.pending_directory = pending_directory


def _identifier(value: Any) -> str:
    if not isinstance(value, str) or _UUID.fullmatch(value) is None:
        raise ValueError("客户标识必须为完整的32位随机ID。")
    return value


def _absolute(path: Path) -> Path:
    return Path(os.path.abspath(path))


def _exists(path: Path) -> bool:
    try:
        path.lstat()
        return True
    except FileNotFoundError:
        return False


def _safe_path(path: Path, anchor: Path, *, equal: bool = False) -> Path:
    """Check lexical containment before touching any ancestor or resolving it."""
    path, anchor = _absolute(path), _absolute(anchor)
    if not path.is_relative_to(anchor) or (path == anchor and not equal):
        raise ValueError("删除目标超出明确授权的数据目录。")
    current = anchor
    for part in (None, *path.relative_to(anchor).parts):
        if part is not None:
            current = current / part
        try:
            info = current.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & _REPARSE:
            raise ValueError("删除目标及父目录不能包含链接或重解析点。")
    resolved = path.resolve()
    if not resolved.is_relative_to(anchor.resolve()) or (resolved == anchor.resolve() and not equal):
        raise ValueError("删除目标解析后超出授权目录。")
    return path


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("删除事务记录包含重复字段。")
        result[key] = value
    return result


class CustomerDeletionService:
    def __init__(self, data_root: Path, profile_store: Any):
        project = _absolute(Path(PROJECT_DIR))
        candidate = Path(data_root)
        if not candidate.is_absolute():
            candidate = project / candidate
        self.root = _safe_path(candidate, project)
        if _exists(self.root) and not self.root.is_dir():
            raise ValueError("客户数据根目录必须为文件夹。")
        self.profile_store = profile_store
        profile_path = getattr(profile_store, "path", None)
        if profile_path is not None:
            profile_path = Path(profile_path)
            if not profile_path.is_absolute():
                profile_path = project / profile_path
            profile_path = _safe_path(profile_path, self.root)
            # The profile JSON must survive staging every permitted target.
            if profile_path.parent != self.root:
                raise ValueError("客户档案文件必须位于数据根目录，不能位于待删除记录内。")
        with _LOCK_GUARD:
            key = os.path.normcase(str(self.root))
            shared = _LOCKS.get(key)
            if shared is None:
                shared = _SharedLock()
                _LOCKS[key] = shared
            self._shared = shared
        self._lock = shared.lock

    def _profile_lock(self):
        return getattr(self.profile_store, "_lock", None) or nullcontext()

    def _path(self, relative: str | Path, *, equal: bool = False) -> Path:
        _safe_path(self.root, Path(PROJECT_DIR))
        return _safe_path(self.root / relative, self.root, equal=equal)

    @staticmethod
    def _allowed(customer_id: str, legacy: bool) -> dict[str, str]:
        allowed = {f"customers/{customer_id}": "directory"}
        if legacy:
            allowed = {"ac": "directory", "iracing": "directory",
                       "sim_telemetry.db": "file", "sim_telemetry.db-wal": "file",
                       "sim_telemetry.db-shm": "file", **allowed}
        return allowed

    def _scan_tree(self, path: Path, anchor: Path) -> str:
        path = _safe_path(path, anchor)
        todo = [path]
        first_kind = None
        visited = 0
        while todo:
            current = _safe_path(todo.pop(), anchor)
            info = current.lstat()
            if stat.S_ISDIR(info.st_mode):
                kind = "directory"
                with os.scandir(current) as entries:
                    todo.extend(Path(entry.path) for entry in entries)
            elif stat.S_ISREG(info.st_mode):
                kind = "file"
            else:
                raise ValueError("客户记录包含不支持的特殊文件。")
            if first_kind is None:
                first_kind = kind
            visited += 1
            if visited > 1000000:
                raise ValueError("客户记录文件数量超出安全处理上限。")
        return first_kind

    def _manifest_path(self, transaction: Path) -> Path:
        return self._path(transaction.relative_to(self.root) / _MANIFEST)

    def _write_manifest(self, transaction: Path, manifest: dict) -> None:
        target = self._manifest_path(transaction)
        content = (json.dumps(manifest, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode("utf-8")
        if len(content) > _MAX_MANIFEST_BYTES:
            raise ValueError("删除事务记录超出上限。")
        temporary = self._path(transaction.relative_to(self.root) / (".t" + uuid.uuid4().hex[:12]))
        try:
            with temporary.open("xb") as handle:
                handle.write(content)
                handle.flush()
                os.fsync(handle.fileno())
            _safe_path(target, transaction)
            _safe_path(temporary, transaction)
            os.replace(temporary, target)
        finally:
            if _exists(temporary):
                _safe_path(temporary, transaction)
                temporary.unlink()

    def _check_manifest(self, transaction: Path, manifest: Any) -> dict:
        if (not isinstance(manifest, dict)
                or set(manifest) != {"version", "transaction_id", "customer_id", "legacy", "root", "state", "targets", "moved"}
                or type(manifest["version"]) is not int or manifest["version"] != 1
                or manifest["transaction_id"] != transaction.name
                or _UUID.fullmatch(transaction.name) is None
                or manifest["root"] != str(self.root)
                or type(manifest["legacy"]) is not bool
                or manifest["state"] not in {"preparing", "staged", "committed", "rollback_needed"}):
            raise ValueError("无法信任该删除事务记录；保留目录供人工核对。")
        identifier = _identifier(manifest["customer_id"])
        targets, moved = manifest["targets"], manifest["moved"]
        if not isinstance(targets, list) or len(targets) > 6 or not isinstance(moved, list):
            raise ValueError("删除事务的目标列表无效。")
        allowed = self._allowed(identifier, manifest["legacy"])
        sources = set()
        for index, item in enumerate(targets):
            if (not isinstance(item, dict) or set(item) != {"source", "stage", "kind"}
                    or item["source"] not in allowed or item["source"] in sources
                    or item["kind"] != allowed[item["source"]] or item["stage"] != str(index)):
                raise ValueError("删除事务包含未经授权的路径。")
            sources.add(item["source"])
        stages = [item["stage"] for item in targets]
        if (moved != stages[:len(moved)] or len(moved) > len(stages)
                or manifest["state"] in {"staged", "committed"} and moved != stages):
            raise ValueError("删除事务阶段记录无效。")
        transaction = self._path(Path(_PENDING) / transaction.name)
        if not transaction.is_dir():
            raise ValueError("删除事务目录不存在。")
        permitted = {_MANIFEST, *stages}
        for child in transaction.iterdir():
            if child.name not in permitted:
                raise ValueError("删除事务目录包含未知文件；不会自动删除。")
            self._path(child.relative_to(self.root))
        return manifest

    def _read_manifest(self, transaction: Path) -> dict:
        path = self._manifest_path(transaction)
        if path.stat().st_size > _MAX_MANIFEST_BYTES:
            raise ValueError("删除事务记录过大。")
        with path.open("rb") as handle:
            content = handle.read(_MAX_MANIFEST_BYTES + 1)
        if len(content) > _MAX_MANIFEST_BYTES:
            raise ValueError("删除事务记录过大。")
        value = json.loads(content.decode("utf-8"), object_pairs_hook=_unique_object)
        return self._check_manifest(transaction, value)

    def _require_no_pending(self, customer_id: str) -> None:
        """Do not mistake an already-staged customer's missing source for no data."""
        pending = self._path(_PENDING)
        if not _exists(pending):
            return
        if not pending.is_dir():
            raise CustomerDeletionError(
                "未执行本次删除：待清理记录路径不是文件夹，请先核对：" + str(pending),
                rollback_complete=False, pending_directory=str(pending))
        for transaction in pending.iterdir():
            location = str(transaction)
            try:
                transaction = self._path(transaction.relative_to(self.root))
                if not transaction.is_dir() or _UUID.fullmatch(transaction.name) is None:
                    raise ValueError("未知暂存目录")
                manifest = self._read_manifest(transaction)
            except Exception as exc:
                # Unknown ownership could belong to the selected customer. Do
                # not delete a new empty tree and claim the earlier data is gone.
                raise CustomerDeletionError(
                    "未执行本次删除：发现无法核对归属的删除暂存记录，请先处理："
                    + location + "。原因：" + str(exc),
                    rollback_complete=False, pending_directory=location) from exc
            if manifest["customer_id"] == customer_id:
                raise CustomerDeletionError(
                    "未执行本次删除：该客户存在尚未恢复或清理的历史删除事务，请先处理：" + location,
                    rollback_complete=False, pending_directory=location)

    def _move(self, source: Path, destination: Path, expected_kind: str) -> None:
        source = self._path(source.relative_to(self.root))
        destination = self._path(destination.relative_to(self.root))
        if _exists(destination):
            raise FileExistsError("删除事务目标已存在，拒绝覆盖。")
        if self._scan_tree(source, self.root) != expected_kind:
            raise ValueError("客户记录类型与删除计划不一致。")
        if source.stat().st_dev != destination.parent.stat().st_dev:
            raise ValueError("删除事务必须在同一磁盘内暂存。")
        os.replace(source, destination)

    def _remove_owned(self, path: Path, anchor: Path) -> None:
        if self._scan_tree(path, anchor) == "directory":
            _safe_path(path, anchor)
            shutil.rmtree(path)
        else:
            _safe_path(path, anchor)
            path.unlink()

    def _discard_empty(self, transaction: Path) -> None:
        transaction = self._path(transaction.relative_to(self.root))
        for child in transaction.iterdir():
            if child.name != _MANIFEST:
                raise ValueError("暂存目录仍有记录，不能作为空事务移除。")
        manifest_path = self._manifest_path(transaction)
        if _exists(manifest_path):
            _safe_path(manifest_path, transaction)
            manifest_path.unlink()
        _safe_path(transaction, self.root)
        transaction.rmdir()

    def _rollback(self, transaction: Path, manifest: dict) -> tuple[bool, str | None]:
        failures = []
        for stage in reversed(manifest["moved"]):
            item = manifest["targets"][int(stage)]
            staged = self._path(transaction.relative_to(self.root) / stage)
            original = self._path(item["source"])
            try:
                if _exists(original):
                    raise FileExistsError("原记录位置已存在内容，拒绝覆盖。")
                if not _exists(staged):
                    raise FileNotFoundError("需要恢复的暂存记录已不存在。")
                original.parent.mkdir(parents=True, exist_ok=True)
                self._move(staged, original, item["kind"])
            except Exception as exc:
                failures.append(str(exc))
        if failures:
            manifest["state"] = "rollback_needed"
            try:
                self._write_manifest(transaction, manifest)
            except Exception as exc:
                failures.append("事务记录更新失败：" + str(exc))
            return False, "；".join(failures)
        try:
            self._discard_empty(transaction)
        except Exception as exc:
            return True, "记录已恢复，临时事务信息清理失败：" + str(exc)
        return True, None

    def _purge(self, transaction: Path, manifest: dict) -> None:
        with self._profile_lock():
            self._check_manifest(transaction, manifest)
            if manifest["state"] != "committed":
                raise ValueError("客户档案尚未提交，不允许永久删除暂存记录。")
            # The durable receipt is written before the profile commit. Its
            # state alone can never authorize removal while the customer exists.
            if any(profile["id"] == manifest["customer_id"]
                   for profile in self.profile_store.list_customers()):
                raise ValueError("客户档案仍存在，不允许永久删除暂存记录。")
            for item in manifest["targets"]:
                staged = self._path(transaction.relative_to(self.root) / item["stage"])
                if _exists(staged):
                    if self._scan_tree(staged, transaction) != item["kind"]:
                        raise ValueError("暂存记录的类型发生变化。")
                    self._remove_owned(staged, transaction)
            try:
                self._discard_empty(transaction)
            except Exception:
                # Keep a committed receipt if removing the final directory failed.
                if _exists(transaction):
                    try:
                        self._write_manifest(transaction, manifest)
                    except Exception:
                        pass
                raise

    def delete(self, customer_id: str) -> dict[str, Any]:
        identifier = _identifier(customer_id)
        with self._lock:
            with self._profile_lock():
                profiles = self.profile_store.list_customers()
                profile = next((item for item in profiles if item.get("id") == identifier), None)
                if profile is None:
                    raise ValueError("该客户档案已不存在，请刷新列表。")
                if type(profile.get("legacy")) is not bool:
                    raise ValueError("客户档案归属信息无效。")
                self._require_no_pending(identifier)
                targets = []
                for relative, kind in self._allowed(identifier, profile["legacy"]).items():
                    path = self._path(relative)
                    if _exists(path):
                        if self._scan_tree(path, self.root) != kind:
                            raise ValueError("待删除客户记录的类型不正确。")
                        targets.append({"source": relative, "stage": str(len(targets)), "kind": kind})
                self.root.mkdir(parents=True, exist_ok=True)
                pending = self._path(_PENDING)
                pending.mkdir(exist_ok=True)
                transaction_id = uuid.uuid4().hex
                transaction = self._path(Path(_PENDING) / transaction_id)
                transaction.mkdir()
                manifest = {"version": 1, "transaction_id": transaction_id, "customer_id": identifier,
                            "legacy": profile["legacy"], "root": str(self.root), "state": "preparing",
                            "targets": targets, "moved": []}
                try:
                    self._write_manifest(transaction, manifest)
                    for item in targets:
                        self._move(self._path(item["source"]), transaction / item["stage"], item["kind"])
                        manifest["moved"].append(item["stage"])
                        self._write_manifest(transaction, manifest)
                    manifest["state"] = "staged"
                    self._write_manifest(transaction, manifest)
                    # Persist cleanup authorization before removing the profile.
                    # If this write fails, rollback still has the intact identity.
                    # If the process stops before the next line, _purge's active
                    # identity check prevents this receipt from deleting its data.
                    manifest["state"] = "committed"
                    self._write_manifest(transaction, manifest)
                    current = self.profile_store.delete_customer(identifier)
                except Exception as exc:
                    restored, recovery_error = self._rollback(transaction, manifest)
                    pending_directory = str(transaction) if _exists(transaction) else None
                    message = "删除未提交，客户记录已恢复。" if restored else "删除未提交，部分记录需要恢复；暂存目录已保留。"
                    if recovery_error:
                        message += " " + recovery_error
                    raise CustomerDeletionError(message + " 原因：" + str(exc), rollback_complete=restored,
                                                pending_directory=pending_directory) from exc
            # Metadata removal succeeded; all subsequent failures are cleanup warnings.
            try:
                self._purge(transaction, manifest)
            except Exception as exc:
                return {"deleted_customer_id": identifier, "current": current,
                        "cleanup_complete": False, "error": "客户档案已删除，但暂存记录尚未全部清理：" + str(exc),
                        "pending_directory": str(transaction)}
            return {"deleted_customer_id": identifier, "current": current,
                    "cleanup_complete": True, "error": None, "pending_directory": None}

    def cleanup_pending(self) -> dict[str, Any]:
        pending_directories, errors, cleaned = [], [], 0
        with self._lock, self._profile_lock():
            pending = self._path(_PENDING)
            if not _exists(pending):
                return {"cleanup_complete": True, "error": None, "pending_directories": [], "cleaned_count": 0}
            if not pending.is_dir():
                raise ValueError("待清理记录路径不是文件夹。")
            active = {item["id"] for item in self.profile_store.list_customers()}
            for transaction in pending.iterdir():
                try:
                    transaction = self._path(transaction.relative_to(self.root))
                    if not transaction.is_dir() or _UUID.fullmatch(transaction.name) is None:
                        raise ValueError("未知暂存目录，未自动清理。")
                    manifest = self._read_manifest(transaction)
                    if manifest["state"] != "committed" or manifest["customer_id"] in active:
                        raise ValueError("删除事务未提交或客户仍存在，未自动清理。")
                    self._purge(transaction, manifest)
                    cleaned += 1
                except Exception as exc:
                    pending_directories.append(str(transaction))
                    errors.append(str(exc))
        return {"cleanup_complete": not pending_directories,
                "error": "；".join(errors)[:4000] if errors else None,
                "pending_directories": pending_directories, "cleaned_count": cleaned}
