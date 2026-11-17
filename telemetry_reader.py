# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
from __future__ import annotations

import importlib
import logging
import math
import re
import time
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class TelemetrySample:
    """A single SDK snapshot. Speed is km/h; steering is radians; input is 0–1."""

    monotonic_time: float
    session_id: str
    track_name: str
    car_model: str
    speed_kmh: float
    rpm: float
    throttle: float
    brake: float
    steering: float
    gear: int
    lap: int
    lap_dist_pct: float
    track_temp_c: float | None
    air_temp_c: float | None
    on_pit_road: bool = False
    is_on_track: bool = True
    is_replay: bool = False
    session_time: float | None = None
    lap_completed: int = 0
    last_lap_time: float = 0.0
    frame_tick: int | None = None
    track_length_m: float | None = None
    incident_count: int | None = None
    track_wetness: int | None = None
    game_id: str = "iracing"
    lap_valid: bool = True
    current_lap_time: float | None = None


class TelemetryReader:
    """Read consistent SDK snapshots, reconnecting without blocking the polling loop.

    The SDK is imported only on startup so the module and fake-SDK tests also work
    without pyirsdk installed. A reconnect always changes the connection epoch,
    preventing the lap detector from joining samples across a connection loss.
    """

    def __init__(self, sdk: Any = None, reconnect_interval_s: float = 2.0) -> None:
        if not math.isfinite(reconnect_interval_s) or reconnect_interval_s < 0:
            raise ValueError("reconnect_interval_s must be finite and nonnegative")
        self.ir = sdk
        self.reconnect_interval_s = reconnect_interval_s
        self._connected = False
        self._next_connect_at = 0.0
        self._log_times: dict[str, float] = {}
        self._epoch = ""
        self._track_name = ""
        self._car_model = ""
        self._weekend_id = "unknown"
        self._subsession_id = "unknown"
        self._session_num: int | None = None
        self._track_length_m: float | None = None
        self._metadata_version: Any = None
        self._metadata_at = -math.inf
        self._last_frame_identity: tuple[Any, ...] | None = None

    @property
    def is_connected(self) -> bool:
        if not self._connected or self.ir is None:
            return False
        try:
            return bool(self.ir.is_initialized and self.ir.is_connected)
        except Exception:
            return False

    def startup(self) -> bool:
        if self.is_connected:
            return True
        now = time.monotonic()
        if now < self._next_connect_at:
            return False
        self._next_connect_at = now + self.reconnect_interval_s
        try:
            if self.ir is None:
                self.ir = importlib.import_module("irsdk").IRSDK()
            if not self.ir.startup():
                self._connected = False
                self._log("waiting", "Waiting for iRacing Shared Memory.", logging.INFO)
                return False
            self._connected = True
            if not self.is_connected:
                self._disconnect()
                return False
            self._epoch = uuid.uuid4().hex
            self._track_name = self._car_model = ""
            self._weekend_id = self._subsession_id = "unknown"
            self._session_num = None
            self._track_length_m = None
            self._metadata_version = None
            self._metadata_at = -math.inf
            self._last_frame_identity = None
            logger.info("Connected to iRacing Shared Memory.")
            return True
        except Exception as exc:
            self._disconnect()
            self._log("startup", f"iRacing connection unavailable: {exc}")
            return False

    def shutdown(self) -> None:
        self._disconnect()
        self._next_connect_at = 0.0

    def _disconnect(self) -> None:
        self._connected = False
        if self.ir is not None:
            try:
                self.ir.shutdown()
            except Exception as exc:
                self._log("shutdown", f"Could not close the iRacing SDK cleanly: {exc}")

    def read_sample(self) -> TelemetrySample | None:
        if self._connected and not self.is_connected:
            self._disconnect()
            self._next_connect_at = time.monotonic() + self.reconnect_interval_s
            self._log("disconnected", "iRacing disconnected; waiting to reconnect.")
            return None
        if not self._connected and not self.startup():
            return None

        frozen = False
        sample: TelemetrySample | None = None
        try:
            freeze = getattr(self.ir, "freeze_var_buffer_latest", None)
            if callable(freeze):
                # Mark first so an exception during freeze still attempts cleanup.
                frozen = True
                freeze()
            now = time.monotonic()
            session_time = self._finite(self._value("SessionTime"))
            session_num = self._integer(self._value("SessionNum"))
            metadata_version = self._get_metadata_version()
            if session_time is not None:
                identity = (session_num, session_time, metadata_version)
                if identity == self._last_frame_identity:
                    return None
                self._last_frame_identity = identity
            self._update_static_info(now, metadata_version)
            if not self._track_name or not self._car_model:
                self._log("metadata", "Waiting for track and player-car metadata.")
                return None

            values = {key: self._finite(self._value(key)) for key in (
                "Speed", "RPM", "Throttle", "Brake", "SteeringWheelAngle", "LapDistPct",
            )}
            gear = self._integer(self._value("Gear"))
            lap = self._integer(self._value("Lap"))
            if any(value is None for value in values.values()) or gear is None or lap is None:
                self._log("invalid", "Skipping telemetry with missing or non-finite required signals.")
                return None
            speed = values["Speed"]
            distance = values["LapDistPct"]
            assert speed is not None and distance is not None
            if speed < 0 or lap < 0 or not -0.001 <= distance <= 1.001:
                self._log("invalid", "Skipping telemetry with invalid speed, lap, or track distance.")
                return None

            if session_num is not None:
                self._session_num = session_num
            track_temp = self._finite(self._value("TrackTempCrew"))
            if track_temp is None:
                track_temp = self._finite(self._value("TrackTemp"))
            on_track = self._value("IsOnTrackCar")
            if on_track is None:
                on_track = self._value("IsOnTrack")
            completed = self._integer(self._value("LapCompleted"))
            last_time = self._finite(self._value("LapLastLapTime"))
            sample = TelemetrySample(
                monotonic_time=now,
                session_id=f"{self._epoch}:{self._weekend_id}:{self._subsession_id}:{self._session_num}",
                track_name=self._track_name,
                car_model=self._car_model,
                speed_kmh=speed * 3.6,
                rpm=max(0.0, values["RPM"]),
                throttle=min(1.0, max(0.0, values["Throttle"])),
                brake=min(1.0, max(0.0, values["Brake"])),
                steering=values["SteeringWheelAngle"],
                gear=gear,
                lap=lap,
                lap_dist_pct=min(1.0, max(0.0, distance)),
                track_temp_c=track_temp,
                air_temp_c=self._finite(self._value("AirTemp")),
                on_pit_road=self._flag(self._value("OnPitRoad"), default=False),
                is_on_track=self._flag(on_track, default=False),
                is_replay=self._flag(self._value("IsReplayPlaying"), default=False),
                session_time=session_time,
                lap_completed=max(0, completed) if completed is not None else 0,
                last_lap_time=last_time if last_time is not None and last_time > 0 else 0.0,
                # IRSDK has no public frozen-buffer tick accessor. SessionTime is
                # available for duplicate-frame detection without private internals.
                frame_tick=None,
                track_length_m=self._track_length_m,
                incident_count=self._integer(self._value("PlayerCarMyIncidentCount")),
                track_wetness=self._integer(self._value("TrackWetness")),
                current_lap_time=self._finite(self._value("LapCurrentLapTime")),
            )
        except Exception as exc:
            self._log("read", f"Could not read iRacing telemetry: {exc}")
            self._disconnect()
            self._next_connect_at = time.monotonic() + self.reconnect_interval_s
            return None
        finally:
            if frozen:
                try:
                    self.ir.unfreeze_var_buffer_latest()
                except Exception as exc:
                    self._log("unfreeze", f"Could not release the SDK snapshot: {exc}")
                    self._disconnect()
                    self._next_connect_at = time.monotonic() + self.reconnect_interval_s
                    sample = None
        return sample

    def _get_metadata_version(self) -> Any:
        try:
            return getattr(self.ir, "session_info_update", None)
        except Exception:
            return None

    def _update_static_info(self, now: float, version: Any) -> None:
        valid_cache = bool(self._track_name and self._car_model)
        if version == self._metadata_version:
            if valid_cache and version is not None:
                return
            retry_interval = 5.0 if valid_cache else 1.0
            if now - self._metadata_at < retry_interval:
                return
        self._metadata_at = now
        self._metadata_version = version
        weekend = self._value("WeekendInfo")
        driver = self._value("DriverInfo")
        if not isinstance(weekend, Mapping) or not isinstance(driver, Mapping):
            self._track_name = self._car_model = ""
            return
        track = self._text(weekend.get("TrackName"))
        config = self._text(weekend.get("TrackConfigName"))
        self._track_name = f"{track} / {config}" if track and config else track
        self._track_length_m = self._track_length(weekend.get("TrackLength"))
        self._weekend_id = self._text(weekend.get("SessionID")) or "unknown"
        self._subsession_id = self._text(weekend.get("SubSessionID")) or "unknown"

        # Player identity must come from DriverCarIdx, never the first driver.
        player_idx = self._integer(driver.get("DriverCarIdx"))
        self._car_model = ""
        drivers = driver.get("Drivers", [])
        if isinstance(drivers, (list, tuple)) and player_idx is not None:
            for item in drivers:
                if isinstance(item, Mapping) and self._integer(item.get("CarIdx")) == player_idx:
                    self._car_model = self._text(item.get("CarPath")) or self._text(item.get("CarScreenName"))
                    break
        if not self._car_model:
            self._car_model = self._text(driver.get("DriverCarPath")) or self._text(driver.get("DriverCarName"))

    def _value(self, key: str, default: Any = None) -> Any:
        # IRSDK is not a Mapping. `key in sdk` invokes integer __getitem__ calls
        # and does not perform a safe telemetry-variable existence check.
        try:
            result = self.ir[key]
        except (KeyError, IndexError, TypeError):
            return default
        return default if result is None else result

    def _log(self, key: str, message: str, level: int = logging.WARNING) -> None:
        now = time.monotonic()
        if now - self._log_times.get(key, -math.inf) >= 10.0:
            self._log_times[key] = now
            logger.log(level, message)

    @staticmethod
    def _finite(value: Any) -> float | None:
        if value is None or isinstance(value, bool):
            return None
        try:
            result = float(value)
        except (ValueError, TypeError, OverflowError):
            return None
        return result if math.isfinite(result) else None

    @classmethod
    def _integer(cls, value: Any) -> int | None:
        result = cls._finite(value)
        return int(result) if result is not None and result.is_integer() else None

    @staticmethod
    def _text(value: Any) -> str:
        return "" if value is None else str(value).strip()

    @classmethod
    def _flag(cls, value: Any, *, default: bool) -> bool:
        if isinstance(value, bool):
            return value
        number = cls._finite(value)
        return number != 0 if number is not None else default

    @classmethod
    def _track_length(cls, value: Any) -> float | None:
        if not isinstance(value, str):
            return None
        match = re.fullmatch(r"\s*([\d.]+)\s*(km|m)\s*", value, re.IGNORECASE)
        if not match:
            return None
        number = cls._finite(match.group(1))
        if number is None or number <= 0:
            return None
        return number * (1000 if match.group(2).lower() == "km" else 1)
