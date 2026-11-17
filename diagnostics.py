# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
"""Bounded, project-local device identity and redacted diagnostic logging.

Telemetry and UI threads only format an event and enqueue it. A daemon writer
owns the rotating log; exports use a queue barrier and copy fixed local files.
No telemetry database, credentials, host name or machine identifier is exported.
"""
from __future__ import annotations

from collections import deque
from datetime import datetime, timedelta, timezone
import hashlib
import json
import logging
from logging.handlers import RotatingFileHandler
import math
import os
from pathlib import Path
import platform
import queue
import re
import secrets
import socket
import sys
import tempfile
import threading
import time
import traceback
import uuid
import zipfile

from runtime_paths import app_root

PROJECT_DIR = app_root()
APP_VERSION = "2026.11.08-local.2"
BEIJING = timezone(timedelta(hours=8))
MAX_LOG_BYTES = 1024 * 1024
LOG_BACKUPS = 4
QUEUE_SIZE = 1024
RING_SIZE = 400
MAX_RECORD_CHARS = 8192
_REDACTED = "[REDACTED]"
_DEVICE_ID = re.compile(r"SIM-[0-9A-F]{12}\Z")
_SECRET_KEY = re.compile(
    r"(?i)(?:authorization|(?:access[_ -]?|refresh[_ -]?|auth[_ -]?)?token|"
    r"password|passwd|pwd|secret|api[_ -]?key|credential|username|user_name|"
    r"account(?:[_ -]?name)?|email|host(?:name|[_ -]?fingerprint|[_ -]?key))"
)
_NEXT_ASSIGNMENT = r"(?<!\s)\s+[\"']?[A-Za-z_][A-Za-z0-9_-]*(?:[ -][A-Za-z_][A-Za-z0-9_-]*){0,2}[\"']?\s*[:=]"
_QUOTED_VALUE = (r"\"(?:\\.|[^\"\\\r\n])*(?:\"|(?=\r|\n|$))"
                 r"|'(?:\\.|[^'\\\r\n])*(?:'|(?=\r|\n|$))")
# An escaped opening quote is an encoded string embedded in another message.
# Conservatively hide the rest of that line instead of guessing its nesting.
_ENCODED_VALUE = r"\\[\"'][^\r\n]*"
_TEXT_VALUE = ("(" + _ENCODED_VALUE + "|" + _QUOTED_VALUE + r"|\[REDACTED\]|(?:(?!"
               + _NEXT_ASSIGNMENT + r")[^,;&}\]\"'\r\n])+)" )
_KEY_VALUE = re.compile(
    r"(?i)((?<![A-Za-z0-9_-])[\"']?[A-Za-z0-9_-]*(?:authorization|token|"
    r"password|passwd|pwd|secret|api[_ -]?key|credential|username|user_name|"
    r"account(?:[_ -]?name)?|email|host(?:name|[_ -]?fingerprint|[_ -]?key))"
    r"[A-Za-z0-9_-]*\\?[\"']?\s*[:=]\s*)" + _TEXT_VALUE
)
_AUTH_VALUE = re.compile(
    r"(?i)([\"']?\bauthorization\\?[\"']?\s*[:=]\s*)"
    + "(" + _ENCODED_VALUE + "|" + _QUOTED_VALUE
    + r"|(?:Basic|Bearer)\s+[^\s\"',;}\]]+|\[REDACTED\]|[^\s\"',;}\]]+)"
)
_BEARER = re.compile(r"(?i)\bBearer\s+(?:\[REDACTED\]|[^\s\"',;}\]]+)")
_JWT = re.compile(r"\beyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\b")
_USER_PATH = re.compile(r"(?i)(\b[A-Z]:[\\/]+Users[\\/]+)[^\\/\r\n\"'<>:]+")
_LOGGER_LOCK = threading.RLock()
_ATTACHED: set[object] = set()
_ORIGINAL_ROOT_LEVEL: int | None = None

# Values are scalar UI state only. In particular, voice registry paths, report
# paths, remote account metadata, configuration and arbitrary nested data stay out.
SNAPSHOT_FIELDS = frozenset({
    "game_id", "game_label", "status", "phase", "status_details", "connected",
    "track_name", "car_model", "lap", "current_lap_time", "last_lap_time",
    "personal_best", "reference_time", "reference_source", "voice_enabled",
    "voice_style", "voice_name", "available_voice_names", "last_message", "error", "garage61_status", "track_length_m",
    "session_id", "iracing_car_id", "iracing_track_id", "recording", "timer_source",
    "ac_dry_confirmed", "ac_dry_reference_available", "surface_mode", "surface", "surface_source", "running",
    "saved_laps", "pending_laps", "failed_laps", "save_status", "save_error",
    "last_saved_lap_id", "history_lap_count", "history_best_count", "export_error",
    "on_pit_road", "speed_kmh", "welcome_trigger",
})


class DiagnosticsError(ValueError):
    """A sanitized, user-facing diagnostics operation failure."""


def _root_path(value: str | Path) -> Path:
    try:
        candidate = Path(value)
        lexical = Path(os.path.abspath(candidate if candidate.is_absolute() else PROJECT_DIR / candidate))
        work = PROJECT_DIR / "work"
        if lexical != PROJECT_DIR and not lexical.is_relative_to(work):
            raise ValueError
        resolved = lexical.resolve()
        if resolved != PROJECT_DIR and not resolved.is_relative_to(work):
            raise ValueError
        return resolved
    except (OSError, ValueError, TypeError, RuntimeError):
        raise DiagnosticsError("Diagnostic storage must stay in the project or its work folder.") from None


def local_path(value: str | Path, *, root: str | Path = PROJECT_DIR) -> Path:
    """Reject lexical escapes and resolved symlink/junction escapes before I/O."""
    try:
        base = _root_path(root)
        candidate = Path(value)
        lexical = Path(os.path.abspath(candidate if candidate.is_absolute() else base / candidate))
        if not lexical.is_relative_to(base):
            raise ValueError
        resolved = lexical.resolve()
        if (not resolved.is_relative_to(base) or not resolved.is_relative_to(PROJECT_DIR)
                or resolved != lexical):
            raise ValueError
        return resolved
    except (OSError, ValueError, TypeError, RuntimeError):
        raise DiagnosticsError("Diagnostic files must stay inside their project folder.") from None


def _host_key() -> str:
    """Read OS identity in memory only; never collect MACs or hardware serials."""
    machine_guid = ""
    if sys.platform == "win32":
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Cryptography",
                                0, winreg.KEY_READ | winreg.KEY_WOW64_64KEY) as key:
                machine_guid = str(winreg.QueryValueEx(key, "MachineGuid")[0])
        except (OSError, ImportError):
            pass
    return machine_guid + "|" + socket.gethostname()


class _CaptureHandler(logging.Handler):
    def __init__(self, service: "DiagnosticsService"):
        super().__init__(logging.INFO)
        self.service = service

    def emit(self, record: logging.LogRecord) -> None:
        try:
            message = record.getMessage()
            if record.exc_info:
                message += "\n" + "".join(traceback.format_exception(*record.exc_info))
            if record.stack_info:
                message += "\n" + record.stack_info
            self.service._record(record.levelname, record.name, record.threadName,
                                 message, timestamp=record.created)
        except Exception:
            # Diagnostics must never break a caller or leak a raw LogRecord via
            # logging.handleError's stderr fallback.
            self.service._count_disk_error()


class _RotatingHandler(RotatingFileHandler):
    def handleError(self, record: logging.LogRecord) -> None:
        raise OSError("Diagnostic log write failed.") from None


class DiagnosticsService:
    def __init__(self, root: str | Path = PROJECT_DIR, host_key_provider=None,
                 attach_logging: bool = True):
        self.root = _root_path(root)
        self._lock = threading.RLock()
        self._identity_lock = threading.Lock()
        self._disk_lock = threading.Lock()
        self._ring: deque[str] = deque(maxlen=RING_SIZE)
        self._secrets: set[str] = set()
        self._queue: queue.Queue = queue.Queue(maxsize=QUEUE_SIZE)
        self._stop = threading.Event()
        self._closed = False
        self._dropped = 0
        self._disk_errors = 0
        self._handler: _CaptureHandler | None = None
        self._file_handler: _RotatingHandler | None = None
        self._session_id = "SES-" + uuid.uuid4().hex[:12].upper()
        try:
            key = (host_key_provider or _host_key)()
            raw_key = key if isinstance(key, bytes) else str(key).encode("utf-8")
            self._fingerprint = hashlib.sha256(raw_key).hexdigest()
        except Exception:
            # A failing OS identity provider must not silently merge all hosts.
            # This session still works; it cannot claim a persistent device ID.
            self._fingerprint = hashlib.sha256(secrets.token_bytes(32)).hexdigest()
        self._identity_path = self._path("data/device_identity.json")
        self._device_id, self._alias = self._load_identity()
        self.log_path = self._path(f"logs/{self._device_id}/diagnostics.log")
        try:
            self._save_identity()
        except DiagnosticsError:
            self._disk_errors += 1
        self._writer_thread = threading.Thread(target=self._writer, name="diagnostics-writer", daemon=True)
        self._writer_thread.start()
        if attach_logging:
            self._attach()
        self.record_event("diagnostics_started", app_version=APP_VERSION)

    def _path(self, value: str | Path) -> Path:
        return local_path(value, root=self.root)

    def _load_identity(self) -> tuple[str, str]:
        try:
            with self._path(self._identity_path).open("r", encoding="utf-8") as stream:
                payload = json.loads(stream.read(16385))
            if (isinstance(payload, dict) and payload.get("host_fingerprint") == self._fingerprint
                    and _DEVICE_ID.fullmatch(str(payload.get("device_id", "")))):
                alias = self._validate_alias(payload.get("device_alias", ""))
                return payload["device_id"], alias
        except (OSError, ValueError, TypeError, DiagnosticsError):
            pass
        return "SIM-" + secrets.token_hex(6).upper(), ""

    def _save_identity(self, *, alias: str | None = None) -> None:
        temporary: Path | None = None
        try:
            path = self._path(self._identity_path)
            path.parent.mkdir(parents=True, exist_ok=True)
            path = self._path(path)
            payload = {"schema_version": 1, "device_id": self._device_id,
                       "device_alias": self._alias if alias is None else alias,
                       "host_fingerprint": self._fingerprint}
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", prefix=".device-",
                                             suffix=".json", dir=path.parent, delete=False) as stream:
                temporary = Path(stream.name)
                json.dump(payload, stream, ensure_ascii=False, indent=2)
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(self._path(temporary), self._path(path))
        except (OSError, ValueError, TypeError):
            raise DiagnosticsError("Device identity could not be saved in the project folder.") from None
        finally:
            if temporary is not None:
                try:
                    self._path(temporary).unlink(missing_ok=True)
                except (OSError, DiagnosticsError):
                    pass

    @staticmethod
    def _validate_alias(alias: str) -> str:
        if (not isinstance(alias, str) or len(alias.strip()) > 40
                or any(ord(character) < 32 or ord(character) == 127 for character in alias)
                or any(character in alias for character in ("\u0085", "\u2028", "\u2029"))):
            raise DiagnosticsError("Device alias must be a single line of at most 40 characters.")
        return alias.strip()

    def identity(self) -> dict:
        with self._lock:
            return {"device_id": self._device_id, "device_alias": self._alias,
                    "app_version": APP_VERSION, "session_id": self._session_id,
                    "log_path": str(self.log_path), "dropped_log_count": self._dropped,
                    "disk_error_count": self._disk_errors}

    def set_alias(self, alias: str) -> dict:
        alias = self._redact(self._validate_alias(alias))[:40]
        # Serialize alias saves independently. A slow fsync must never hold the
        # event/ring lock or make close(timeout) wait for identity disk I/O.
        with self._identity_lock:
            with self._lock:
                if self._closed:
                    raise DiagnosticsError("Diagnostics has already closed.")
            self._save_identity(alias=alias)
            with self._lock:
                self._alias = alias
                return self.identity()

    def register_secret(self, secret: str) -> None:
        if isinstance(secret, str) and secret:
            with self._lock:
                self._secrets.add(secret)
                self._ring = deque((self._redact(line) for line in self._ring), maxlen=RING_SIZE)

    def _redact(self, value: str) -> str:
        def redact_value(match):
            quoted = match.group(2)
            replacement = quoted[0] + _REDACTED + quoted[0] if quoted[:1] in ("\"", "'") else _REDACTED
            return match.group(1) + replacement

        value = _AUTH_VALUE.sub(redact_value, value)
        value = _BEARER.sub("Bearer " + _REDACTED, value)
        value = _JWT.sub(_REDACTED, value)
        value = _KEY_VALUE.sub(redact_value, value)
        # Exact secrets can themselves be words such as "token" or "Bearer";
        # replace them after generic patterns so they cannot disable those rules.
        with self._lock:
            for secret in sorted(self._secrets, key=len, reverse=True):
                value = value.replace(secret, _REDACTED)
        return _USER_PATH.sub(lambda match: match.group(1) + "<user>", value)

    def _safe_value(self, value, *, depth: int = 0):
        if value is None or isinstance(value, (bool, int)):
            return value
        if isinstance(value, float):
            return value if math.isfinite(value) else None
        if isinstance(value, str):
            return self._redact(value)[:MAX_RECORD_CHARS]
        if depth < 2 and isinstance(value, dict):
            return {self._redact(str(key))[:80]: (_REDACTED if _SECRET_KEY.search(str(key))
                    else self._safe_value(item, depth=depth + 1))
                    for key, item in list(value.items())[:32]}
        if depth < 2 and isinstance(value, (tuple, list)):
            return [self._safe_value(item, depth=depth + 1) for item in value[:32]]
        return "<unsupported>"

    def record_event(self, name: str, **safe_fields) -> None:
        try:
            name = self._redact(str(name)).replace("\r", " ").replace("\n", " ")[:160]
            fields = self._safe_value(safe_fields)
            message = name + (" " + json.dumps(fields, ensure_ascii=False, allow_nan=False) if fields else "")
            self._record("INFO", "diagnostics", threading.current_thread().name, message)
        except Exception:
            self._count_disk_error()

    def _record(self, level: str, module: str, thread: str, message: str,
                *, timestamp: float | None = None) -> None:
        stamp = datetime.fromtimestamp(time.time() if timestamp is None else timestamp,
                                       tz=BEIJING).isoformat(timespec="milliseconds")
        clean_module = self._redact(str(module)).replace("\n", " ").replace("\r", " ")[:120]
        clean_thread = self._redact(str(thread)).replace("\n", " ").replace("\r", " ")[:80]
        clean_level = self._redact(str(level)).replace("\n", " ").replace("\r", " ")[:20]
        clean_message = self._redact(str(message))[:MAX_RECORD_CHARS]
        line = (f"{stamp} {clean_level} {clean_module} [{clean_thread}] "
                f"device={self._device_id} session={self._session_id} {clean_message}")
        with self._lock:
            if self._closed:
                return
            self._ring.append(line)
            try:
                self._queue.put_nowait(line)
            except queue.Full:
                self._dropped += 1

    def recent_logs(self, limit: int = 300) -> str:
        try:
            limit = max(0, min(RING_SIZE, int(limit)))
        except (TypeError, ValueError, OverflowError):
            limit = 300
        with self._lock:
            return "\n".join(self._redact(line) for line in list(self._ring)[-limit:]) if limit else ""

    def _count_disk_error(self) -> None:
        with self._lock:
            self._disk_errors += 1

    def _attach(self) -> None:
        global _ORIGINAL_ROOT_LEVEL
        with _LOGGER_LOCK:
            root_logger = logging.getLogger()
            if not _ATTACHED:
                _ORIGINAL_ROOT_LEVEL = root_logger.level
                if root_logger.level > logging.INFO:
                    root_logger.setLevel(logging.INFO)
            self._handler = _CaptureHandler(self)
            root_logger.addHandler(self._handler)
            _ATTACHED.add(self)

    def _detach(self) -> None:
        global _ORIGINAL_ROOT_LEVEL
        with _LOGGER_LOCK:
            if self._handler is not None:
                root_logger = logging.getLogger()
                root_logger.removeHandler(self._handler)
                self._handler.close()
                self._handler = None
                _ATTACHED.discard(self)
                if not _ATTACHED:
                    if (_ORIGINAL_ROOT_LEVEL is not None and _ORIGINAL_ROOT_LEVEL > logging.INFO
                            and root_logger.level == logging.INFO):
                        root_logger.setLevel(_ORIGINAL_ROOT_LEVEL)
                    _ORIGINAL_ROOT_LEVEL = None

    def _write_line(self, line: str) -> None:
        with self._disk_lock:
            try:
                path = self._path(self.log_path)
                path.parent.mkdir(parents=True, exist_ok=True)
                self._path(path)
                for index in range(1, LOG_BACKUPS + 1):
                    self._path(str(path) + f".{index}")
                if self._file_handler is None:
                    self._file_handler = _RotatingHandler(path, maxBytes=MAX_LOG_BYTES,
                                                          backupCount=LOG_BACKUPS, encoding="utf-8", delay=True)
                    self._file_handler.setFormatter(logging.Formatter("%(message)s"))
                record = logging.LogRecord("diagnostics", logging.INFO, "", 0,
                                           self._redact(line), (), None)
                self._file_handler.emit(record)
            except Exception:
                self._count_disk_error()
                if self._file_handler is not None:
                    try:
                        self._file_handler.close()
                    except Exception:
                        pass
                    self._file_handler = None

    def _writer(self) -> None:
        try:
            while not self._stop.is_set() or not self._queue.empty():
                try:
                    item = self._queue.get(timeout=0.25)
                except queue.Empty:
                    continue
                try:
                    if isinstance(item, threading.Event):
                        # FileHandler emits flush each line; the barrier means
                        # every earlier queued event reached its write attempt.
                        item.set()
                    else:
                        self._write_line(item)
                except Exception:
                    self._count_disk_error()
                finally:
                    self._queue.task_done()
        finally:
            with self._disk_lock:
                if self._file_handler is not None:
                    try:
                        self._file_handler.close()
                    except Exception:
                        self._count_disk_error()
                    self._file_handler = None

    def _flush(self, timeout: float = 3) -> None:
        deadline = time.monotonic() + timeout
        barrier = threading.Event()
        while True:
            with self._lock:
                closed = self._closed
                if not closed:
                    try:
                        self._queue.put_nowait(barrier)
                        break
                    except queue.Full:
                        pass
            if closed:
                self._writer_thread.join(max(0, deadline - time.monotonic()))
                if self._writer_thread.is_alive():
                    raise DiagnosticsError("Diagnostic logging is still finishing; try again shortly.")
                return
            if time.monotonic() >= deadline:
                raise DiagnosticsError("Diagnostic log queue is busy; try exporting again shortly.")
            self._stop.wait(0.01)
        if not barrier.wait(max(0, deadline - time.monotonic())):
            raise DiagnosticsError("Diagnostic logging is still finishing; try again shortly.")

    def export_bundle(self, snapshot: dict, issue_note: str = "") -> Path:
        """Export fixed local log files and scalar state, with a second redaction pass."""
        if not isinstance(snapshot, dict) or not isinstance(issue_note, str):
            raise DiagnosticsError("Diagnostic export requires application state and a text issue note.")
        self._flush()
        identity = self.identity()
        identity.pop("log_path", None)
        state = {key: self._safe_value(value) for key, value in snapshot.items()
                 if key in SNAPSHOT_FIELDS and (value is None or isinstance(value, (str, bool, int, float)))}
        payload = {"schema_version": 1, "exported_at": datetime.now(BEIJING).isoformat(timespec="seconds"),
                   "device": self._safe_value(identity), "snapshot": state,
                   "environment": {"python": platform.python_version(), "system": platform.system(),
                                   "windows_version": platform.version() if sys.platform == "win32" else "",
                                   "architecture": platform.machine()}}
        files: dict[str, str] = {
            # Redact values before JSON encoding: replacing text inside encoded
            # strings could otherwise remove an escape and corrupt the document.
            "diagnostics.json": json.dumps(self._safe_value(payload), ensure_ascii=False, indent=2, allow_nan=False),
            "issue.txt": self._redact(issue_note)[:MAX_RECORD_CHARS] + "\n",
        }
        # Read exactly the rotating files while the writer cannot rotate them.
        try:
            if not self._disk_lock.acquire(timeout=3):
                raise DiagnosticsError("Diagnostic log files are busy; try exporting again shortly.")
            try:
                for suffix in ("", ".1", ".2", ".3", ".4"):
                    path = self._path(str(self.log_path) + suffix)
                    if path.is_file():
                        with path.open("rb") as stream:
                            content = stream.read(MAX_LOG_BYTES + MAX_RECORD_CHARS * 4 + 1)
                        files["logs/diagnostics.log" + suffix] = self._redact(content.decode("utf-8", errors="replace"))
            finally:
                self._disk_lock.release()
            # Ring provides useful evidence even when the disk is unavailable or
            # the bounded disk queue overflowed; it is itself bounded and redacted.
            files["logs/recent.log"] = self.recent_logs(RING_SIZE) + "\n"
            directory = self.root
            directory.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now(BEIJING).strftime("%Y%m%d-%H%M%S")
            destination = directory / f"diagnostics-{self._device_id}-{stamp}-{uuid.uuid4().hex[:8]}.zip"
            with zipfile.ZipFile(destination, "x", compression=zipfile.ZIP_DEFLATED) as archive:
                for name, content in files.items():
                    archive.writestr(name, content if name == "diagnostics.json" else self._redact(content))
            return destination
        except (OSError, ValueError, RuntimeError, zipfile.BadZipFile):
            raise DiagnosticsError("The diagnostic bundle could not be saved in the project folder.") from None

    def close(self, timeout: float = 3) -> bool:
        """Stop accepting events, detach only our handler and drain without blocking forever."""
        self._detach()
        with self._lock:
            self._closed = True
            self._stop.set()
        if threading.current_thread() is self._writer_thread:
            return False
        try:
            timeout = max(0, float(timeout))
        except (TypeError, ValueError):
            timeout = 3
        self._writer_thread.join(timeout)
        return not self._writer_thread.is_alive()
