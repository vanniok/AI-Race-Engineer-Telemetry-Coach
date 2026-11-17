# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
"""Local SQLite lap storage and a bounded, fault-isolated write worker."""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from contextlib import closing
from copy import deepcopy
from datetime import datetime, timezone
import logging
import math
from pathlib import Path
import queue
import sqlite3
import threading
from typing import Any

from game_profiles import PROJECT_DIR, bind_database_game, validate_game_id, local_path
from surface_policy import KNOWN_SURFACES, surface_from_wetness

logger = logging.getLogger(__name__)
_LAP_SURFACE = "COALESCE(surface_override, surface_from_wetness(track_wetness))"


def _finite(value: Any, name: str, *, optional: bool = False) -> float | None:
    if optional and value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"{name} must be a finite number") from exc
    if not math.isfinite(number):
        raise ValueError(f"{name} must be a finite number")
    return number


def _text(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string")
    return value.strip()


class TelemetryStorage:
    """Persist validated laps atomically; each call owns and closes its connection.

    Speed is km/h, controls are 0..1, steering is radians and temperatures
    are Celsius. Surface-based benchmarks require a known surface.
    """

    def __init__(self, db_path: str | Path = PROJECT_DIR / "sim_telemetry.db",
                 game_id: str = "iracing") -> None:
        self.game_id = validate_game_id(game_id)
        self.db_path = local_path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(str(self.db_path), timeout=5.0)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA busy_timeout = 5000")
        connection.create_function("surface_from_wetness", 1, surface_from_wetness, deterministic=True)
        return connection

    def _initialize(self) -> None:
        with closing(self._connect()) as connection:
            bind_database_game(connection, self.game_id)
            connection.commit()
            connection.execute("PRAGMA journal_mode = WAL")
            connection.executescript("""
                CREATE TABLE IF NOT EXISTS laps (
                    id INTEGER PRIMARY KEY,
                    session_id TEXT NOT NULL,
                    track_name TEXT NOT NULL,
                    car_model TEXT NOT NULL,
                    lap_number INTEGER NOT NULL CHECK(lap_number >= 0),
                    lap_time REAL NOT NULL CHECK(lap_time > 0),
                    lap_time_source TEXT NOT NULL
                        CHECK(lap_time_source IN ('official', 'measured')),
                    track_temp REAL,
                    air_temp REAL,
                    point_count INTEGER NOT NULL CHECK(point_count >= 2),
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS benchmark_lookup
                    ON laps(track_name, car_model, track_temp, lap_time);
                CREATE TABLE IF NOT EXISTS telemetry_points (
                    lap_id INTEGER NOT NULL REFERENCES laps(id) ON DELETE CASCADE,
                    sample_index INTEGER NOT NULL,
                    distance_pct REAL NOT NULL CHECK(distance_pct BETWEEN 0 AND 1),
                    speed REAL NOT NULL CHECK(speed >= 0),
                    throttle REAL NOT NULL CHECK(throttle BETWEEN 0 AND 1),
                    brake REAL NOT NULL CHECK(brake BETWEEN 0 AND 1),
                    steering REAL NOT NULL,
                    elapsed_time REAL CHECK(elapsed_time >= 0),
                    PRIMARY KEY(lap_id, sample_index)
                );
            """)
            # Additive migration: preserve all existing personal telemetry.
            connection.execute("BEGIN IMMEDIATE")
            columns = {row[1] for row in connection.execute("PRAGMA table_info(laps)")}
            for name, kind in (("track_length_m", "REAL"), ("track_wetness", "INTEGER"),
                               ("surface_override", "TEXT CHECK(surface_override IN ('dry','wet'))")):
                if name not in columns:
                    connection.execute(f"ALTER TABLE laps ADD COLUMN {name} {kind}")
            connection.commit()

    def save_lap(
        self,
        *,
        session_id: str,
        track_name: str,
        car_model: str,
        lap_number: int,
        lap_time: float,
        track_temp: float | None,
        air_temp: float | None,
        points: Sequence[Mapping[str, Any]],
        lap_time_source: str = "measured",
        track_length_m: float | None = None,
        track_wetness: int | None = None,
        game_id: str | None = None,
    ) -> int:
        """Validate all points, then commit the lap and its points in one transaction."""
        session_id = _text(session_id, "session_id")
        if game_id is not None and validate_game_id(game_id) != self.game_id:
            raise ValueError("完成圈所属游戏与数据库不一致。")
        track_name = _text(track_name, "track_name")
        car_model = _text(car_model, "car_model")
        if isinstance(lap_number, bool) or not isinstance(lap_number, int) or lap_number < 0:
            raise ValueError("lap_number must be a non-negative integer")
        duration = _finite(lap_time, "lap_time")
        if duration <= 0:
            raise ValueError("lap_time must be positive")
        track_temperature = _finite(track_temp, "track_temp", optional=True)
        air_temperature = _finite(air_temp, "air_temp", optional=True)
        length = _finite(track_length_m, "track_length_m", optional=True)
        if length is not None and length <= 0:
            raise ValueError("track_length_m must be positive")
        if track_wetness is not None and (isinstance(track_wetness, bool)
                or not isinstance(track_wetness, int) or not 0 <= track_wetness <= 7):
            raise ValueError("track_wetness must be an SDK value from 0 to 7")
        if lap_time_source not in ("official", "measured"):
            raise ValueError("lap_time_source must be official or measured")
        normalized: list[tuple[float | None, ...]] = []
        previous_distance = -1.0
        previous_elapsed = -1.0
        for point in points:
            values = tuple(_finite(point.get(key), key) for key in (
                "distance_pct", "speed", "throttle", "brake", "steering"
            ))
            distance, speed, throttle, brake, _ = values
            if not 0.0 <= distance <= 1.0 or distance < previous_distance:
                raise ValueError("distance_pct must be ordered and within 0..1")
            if speed < 0 or not 0.0 <= throttle <= 1.0 or not 0.0 <= brake <= 1.0:
                raise ValueError("speed must be non-negative and controls within 0..1")
            elapsed = _finite(point.get("elapsed_time"), "elapsed_time", optional=True)
            if elapsed is not None:
                if elapsed < 0 or elapsed < previous_elapsed:
                    raise ValueError("elapsed_time must be non-negative and ordered")
                previous_elapsed = elapsed
            previous_distance = distance
            normalized.append((*values, elapsed))
        if len(normalized) < 2 or normalized[-1][0] <= normalized[0][0]:
            raise ValueError("a lap needs at least two points spanning distinct distances")
        with closing(self._connect()) as connection:
            with connection:
                cursor = connection.execute(
                    """INSERT INTO laps (
                        session_id, track_name, car_model, lap_number, lap_time,
                        lap_time_source, track_temp, air_temp, point_count, created_at,
                        track_length_m, track_wetness
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (session_id, track_name, car_model, lap_number, duration,
                     lap_time_source, track_temperature, air_temperature,
                     len(normalized), datetime.now(timezone.utc).isoformat(), length, track_wetness),
                )
                lap_id = int(cursor.lastrowid)
                connection.executemany(
                    """INSERT INTO telemetry_points (
                        lap_id, sample_index, distance_pct, speed, throttle, brake,
                        steering, elapsed_time
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                    ((lap_id, index, *point) for index, point in enumerate(normalized)),
                )
        logger.info("Saved lap %s: %.3f s (%s), %s samples", lap_number, duration,
                    lap_time_source, len(normalized))
        return lap_id

    def _lap_metadata(self, row: sqlite3.Row) -> dict[str, Any]:
        surface = row["surface_override"] or surface_from_wetness(row["track_wetness"])
        return {**dict(row), "game_id": self.game_id, "surface": surface}

    def _load_lap(self, connection: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
        result = self._lap_metadata(row)
        result["points"] = [dict(point) for point in connection.execute(
            """SELECT distance_pct, speed, throttle, brake, steering, elapsed_time
               FROM telemetry_points WHERE lap_id = ? ORDER BY sample_index""", (row["id"],))]
        return result

    def find_benchmark(
        self,
        track_name: str,
        car_model: str,
        track_temp: float | None,
        temp_tolerance: float = 2.0,
        *, exclude_lap_id: int | None = None,
    ) -> dict[str, Any] | None:
        """Return the fastest exact track/car match within the temperature window."""
        tolerance = _finite(temp_tolerance, "temp_tolerance")
        if tolerance < 0:
            raise ValueError("temp_tolerance must be non-negative")
        if track_temp is None:
            return None
        try:
            temperature = _finite(track_temp, "track_temp")
        except ValueError:
            return None
        with closing(self._connect()) as connection:
            row = connection.execute(
                """SELECT * FROM laps
                   WHERE track_name = ? AND car_model = ?
                     AND track_temp BETWEEN ? AND ?
                     AND (? IS NULL OR id != ?)
                   ORDER BY lap_time ASC, id ASC LIMIT 1""",
                (track_name, car_model, temperature - tolerance, temperature + tolerance,
                 exclude_lap_id, exclude_lap_id),
            ).fetchone()
            return self._load_lap(connection, row) if row is not None else None

    def find_surface_benchmark(
        self, track_name: str, car_model: str, surface: str,
        *, exclude_lap_id: int | None = None,
    ) -> dict[str, Any] | None:
        """Return the fastest personal lap for the exact layout, car and known surface."""
        if not isinstance(surface, str) or surface not in KNOWN_SURFACES:
            return None
        with closing(self._connect()) as connection:
            row = connection.execute(
                f"""SELECT * FROM laps
                    WHERE track_name = ? AND car_model = ? AND {_LAP_SURFACE} = ?
                      AND (? IS NULL OR id != ?)
                    ORDER BY lap_time, id LIMIT 1""",
                (track_name, car_model, surface, exclude_lap_id, exclude_lap_id),
            ).fetchone()
            if row is None:
                return None
            result = self._load_lap(connection, row)
            result.update(source_kind="personal", source_name="个人参考圈")
            return result

    def get_lap(self, lap_id: int) -> dict[str, Any] | None:
        """Load one complete stored lap for an explicitly requested offline review."""
        if isinstance(lap_id, bool) or not isinstance(lap_id, int) or lap_id < 1:
            raise ValueError("lap_id must be a positive integer")
        with closing(self._connect()) as connection:
            row = connection.execute("SELECT * FROM laps WHERE id = ?", (lap_id,)).fetchone()
            return self._load_lap(connection, row) if row is not None else None

    def classify_lap_surface(self, lap_id: int, surface: str) -> bool:
        """Explicitly classify an unknown personal lap and retain its recorded wetness."""
        if isinstance(lap_id, bool) or not isinstance(lap_id, int) or lap_id < 1:
            raise ValueError("lap_id must be a positive integer")
        if not isinstance(surface, str) or surface not in KNOWN_SURFACES:
            raise ValueError("请选择干地或湿地。")
        with closing(self._connect()) as connection, connection:
            updated = connection.execute(
                f"UPDATE laps SET surface_override = ? WHERE id = ? AND {_LAP_SURFACE} = 'unknown'",
                (surface, lap_id),
            )
            if updated.rowcount:
                return True
            if connection.execute("SELECT 1 FROM laps WHERE id = ?", (lap_id,)).fetchone():
                raise ValueError("该圈已有明确路面，不能重新标记。")
        return False

    def find_coaching_reference(self, track_name: str, car_model: str,
                                track_temp: float | None,
                                track_wetness: int | None = None) -> dict[str, Any] | None:
        """Prefer an explicitly enabled, faster external lap on a confirmed dry track."""
        personal = self.find_benchmark(track_name, car_model, track_temp)
        if personal is not None:
            personal.update(source_kind="personal", source_name="个人参考圈")
        if isinstance(track_wetness, bool) or track_wetness != 1:
            return personal
        return self._find_external_reference(track_name, car_model, personal, track_temp=track_temp)

    def find_surface_coaching_reference(
        self, track_name: str, car_model: str, surface: str,
        *, exclude_lap_id: int | None = None,
    ) -> dict[str, Any] | None:
        """Prefer a faster active external lap on the same known surface."""
        if not isinstance(surface, str) or surface not in KNOWN_SURFACES:
            return None
        personal = self.find_surface_benchmark(
            track_name, car_model, surface, exclude_lap_id=exclude_lap_id,
        )
        return self._find_external_reference(track_name, car_model, personal, surface=surface)

    def _find_external_reference(
        self, track_name: str, car_model: str, personal: dict[str, Any] | None,
        *, track_temp: float | None = None, surface: str | None = None,
    ) -> dict[str, Any] | None:
        from reference_library import ExternalReferenceLibrary
        # Lazy creation keeps local recording independent of optional imports.
        try:
            library = getattr(self, "_external_library", None)
            if library is None:
                library = self._external_library = ExternalReferenceLibrary(self.db_path, game_id=self.game_id)
            personal_lap_time = personal["lap_time"] if personal else None
            if surface is None:
                external = library.find_reference(
                    track_name, car_model, track_temp, personal_lap_time=personal_lap_time,
                )
            else:
                external = library.find_surface_reference(
                    track_name, car_model, surface, personal_lap_time=personal_lap_time,
                )
        except (ValueError, OSError, sqlite3.Error):
            logger.exception("外部参考库暂不可用，继续使用个人参考圈")
            return personal
        return external or personal

    def get_dry_reference_candidate(self, track_name: str, car_model: str,
                                    track_temp: float | None) -> dict[str, Any] | None:
        """Small read-only query for the optional AC dry-confirmation UI.

        Uses existing library tables to find a comparable dry import.
        """
        if self.game_id != "ac" or isinstance(track_temp, bool) or not isinstance(track_temp, (int, float)) or not math.isfinite(track_temp):
            return None
        with closing(self._connect()) as connection:
            if not connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='external_references'").fetchone():
                return None
            row = connection.execute("""
                SELECT id,track_name,car_model,track_temp,lap_time,'dry' AS surface FROM external_references
                WHERE track_name=? AND car_model=? AND status='active' AND track_temp BETWEEN ? AND ?
                  AND json_extract(metadata_json, '$.conditions.surface')='dry'
                  AND json_type(metadata_json, '$.conditions.comparable')='true'
                  AND lap_time < COALESCE((SELECT MIN(lap_time) FROM laps
                      WHERE track_name=? AND car_model=? AND track_temp BETWEEN ? AND ?),1e99)
                ORDER BY lap_time,id LIMIT 1
            """, (track_name, car_model, track_temp - 2, track_temp + 2,
                  track_name, car_model, track_temp - 2, track_temp + 2)).fetchone()
        return dict(row) if row is not None else None

    def list_laps(self) -> list[dict[str, Any]]:
        """Return independent metadata dictionaries, ordered by insertion."""
        with closing(self._connect()) as connection:
            return [self._lap_metadata(row) for row in connection.execute("SELECT * FROM laps ORDER BY id")]

    def get_personal_best(self, track_name: str, car_model: str, *, surface: str | None = None) -> float | None:
        """Return the fastest personal time, optionally restricted to a known surface."""
        if surface is not None and (not isinstance(surface, str) or surface not in KNOWN_SURFACES):
            return None
        with closing(self._connect()) as connection:
            row = connection.execute(
                f"""SELECT MIN(lap_time) FROM laps
                    WHERE track_name = ? AND car_model = ? AND (? IS NULL OR {_LAP_SURFACE} = ?)""",
                (track_name, car_model, surface, surface),
            ).fetchone()
            return row[0]


class AsyncLapWriter:
    """Bounded FIFO worker; failed/overflowed writes are logged, never raised to polling.

    pending_count includes the item currently being written. close() stops admission
    and drains queued laps; False means the timeout expired and work is still pending.
    """

    def __init__(self, storage: TelemetryStorage, max_queue_size: int = 16,
                 *, on_result: Any = None) -> None:
        if isinstance(max_queue_size, bool) or not isinstance(max_queue_size, int) or max_queue_size < 1:
            raise ValueError("max_queue_size must be a positive integer")
        self.storage = storage
        self._on_result = on_result
        self._queue: queue.Queue[dict[str, Any] | None] = queue.Queue(maxsize=max_queue_size)
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._accepting = True
        self._wake_queued = False
        self._saved_count = 0
        self._failed_count = 0
        self._pending_count = 0
        self._thread = threading.Thread(target=self._run, name="lap-database-writer", daemon=True)
        self._thread.start()

    @property
    def saved_count(self) -> int:
        with self._lock:
            return self._saved_count

    @property
    def failed_count(self) -> int:
        with self._lock:
            return self._failed_count

    @property
    def pending_count(self) -> int:
        with self._lock:
            return self._pending_count

    @property
    def revision(self) -> int:
        return self.saved_count

    def submit(self, lap: dict[str, Any]) -> bool:
        try:
            snapshot = deepcopy(lap)
        except Exception:
            logger.exception("Could not snapshot completed lap for the write queue")
            return False
        with self._lock:
            if not self._accepting:
                logger.warning("Lap writer is closed; completed lap was not queued")
                return False
            try:
                self._queue.put_nowait(snapshot)
            except queue.Full:
                logger.error("Lap write queue is full; completed lap was dropped")
                return False
            self._pending_count += 1
        return True

    def _run(self) -> None:
        while True:
            lap = self._queue.get()  # No polling or periodic wakeups while idle.
            if lap is None:
                self._queue.task_done()
                return
            outcome: dict[str, Any] = {"lap_number": lap.get("lap_number")}
            try:
                lap_id = self.storage.save_lap(**lap)
            except Exception as exc:
                with self._lock:
                    self._failed_count += 1
                outcome.update(status="failed", error=str(exc))
                logger.exception("Failed to save a completed lap; recording can continue")
            else:
                with self._lock:
                    self._saved_count += 1
                outcome.update(status="saved", lap_id=lap_id, error=None)
            finally:
                with self._lock:
                    self._pending_count -= 1
                    outcome.update(pending_count=self._pending_count,
                                   saved_count=self._saved_count, failed_count=self._failed_count)
                    # If close found a full queue, it could not enqueue a wake
                    # marker. Stop after the last real job has drained instead.
                    drained_on_close = self._stop.is_set() and self._queue.empty()
                self._queue.task_done()
            # The transaction is finished and no writer lock is held. Optional
            # UI/export notifications cannot turn a committed lap into a failure.
            if callable(self._on_result):
                try:
                    self._on_result(outcome)
                except Exception:
                    logger.exception("Completed-lap notification failed; database result is unchanged")
            if drained_on_close:
                return

    def close(self, timeout: float = 10.0) -> bool:
        timeout_value = _finite(timeout, "timeout")
        if timeout_value < 0:
            raise ValueError("timeout must be non-negative")
        with self._lock:
            self._accepting = False
            self._stop.set()
            if self._thread.is_alive() and not self._wake_queued:
                try:
                    self._queue.put_nowait(None)
                except queue.Full:
                    pass  # The worker will stop when these existing jobs drain.
                else:
                    self._wake_queued = True
        self._thread.join(timeout_value)
        finished = not self._thread.is_alive()
        if not finished:
            logger.error("Lap writer shutdown timed out with %s pending lap(s)", self.pending_count)
        return finished
