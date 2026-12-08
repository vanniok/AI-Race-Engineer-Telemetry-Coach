# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
# Modified for the AC-only V2.0 release.
"""Read-only Assetto Corsa (original PC game) shared-memory adapter.

The adapter reads three AC SDK pages and optionally a CSP road-surface page. Fixed-width fields and
UTF-16 code units reproduce the SDK's 4-byte-packed Windows ABI even when
offline tests run with a different Python pointer/wchar size. This module
does not use AC/ACC/EVO installation files and never creates a mapping.
"""
from __future__ import annotations

import ctypes
import logging
import math
import os
import re
from struct import Struct
import time
from typing import Any, Callable
import uuid

from dataclasses import dataclass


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
    game_id: str = "ac"
    lap_valid: bool = True
    current_lap_time: float | None = None
    x: float | None = None
    y: float | None = None
    z: float | None = None
    heading: float | None = None
    tyres_out: int | None = None
    auto_shifter: bool | None = None
    max_rpm: float | None = None
    collision_sequence: int | None = None

logger = logging.getLogger(__name__)
I32 = ctypes.c_int32
F32 = ctypes.c_float
W15 = ctypes.c_uint16 * 15
W33 = ctypes.c_uint16 * 33
F3 = F32 * 3
F4 = F32 * 4


class ACPhysics(ctypes.LittleEndianStructure):
    _pack_ = 4
    _fields_ = [
        ("packetId", I32), ("gas", F32), ("brake", F32), ("fuel", F32),
        ("gear", I32), ("rpms", I32), ("steerAngle", F32), ("speedKmh", F32),
        ("velocity", F3), ("accG", F3), ("wheelSlip", F4), ("wheelLoad", F4),
        ("wheelsPressure", F4), ("wheelAngularSpeed", F4), ("tyreWear", F4),
        ("tyreDirtyLevel", F4), ("tyreCoreTemperature", F4), ("camberRAD", F4),
        ("suspensionTravel", F4), ("drs", F32), ("tc", F32), ("heading", F32),
        ("pitch", F32), ("roll", F32), ("cgHeight", F32), ("carDamage", F32 * 5),
        ("numberOfTyresOut", I32), ("pitLimiterOn", I32), ("abs", F32),
        ("kersCharge", F32), ("kersInput", F32), ("autoShifterOn", I32),
        ("rideHeight", F32 * 2), ("turboBoost", F32), ("ballast", F32),
        ("airDensity", F32), ("airTemp", F32), ("roadTemp", F32),
        ("localAngularVel", F3), ("finalFF", F32), ("performanceMeter", F32),
        ("engineBrake", I32), ("ersRecoveryLevel", I32), ("ersPowerLevel", I32),
        ("ersHeatCharging", I32), ("ersIsCharging", I32), ("kersCurrentKJ", F32),
        ("drsAvailable", I32), ("drsEnabled", I32), ("brakeTemp", F4),
        ("clutch", F32), ("tyreTempI", F4), ("tyreTempM", F4), ("tyreTempO", F4),
        ("isAIControlled", I32), ("tyreContactPoint", F3 * 4),
        ("tyreContactNormal", F3 * 4), ("tyreContactHeading", F3 * 4),
        ("brakeBias", F32), ("localVelocity", F3),
    ]


class ACGraphics(ctypes.LittleEndianStructure):
    _pack_ = 4
    _fields_ = [
        ("packetId", I32), ("status", I32), ("session", I32),
        ("currentTime", W15), ("lastTime", W15), ("bestTime", W15), ("split", W15),
        ("completedLaps", I32), ("position", I32), ("iCurrentTime", I32),
        ("iLastTime", I32), ("iBestTime", I32), ("sessionTimeLeft", F32),
        ("distanceTraveled", F32), ("isInPit", I32), ("currentSectorIndex", I32),
        ("lastSectorTime", I32), ("numberOfLaps", I32), ("tyreCompound", W33),
        ("replayTimeMultiplier", F32), ("normalizedCarPosition", F32),
        ("carCoordinates", F3), ("penaltyTime", F32), ("flag", I32),
        ("idealLineOn", I32), ("isInPitLane", I32), ("surfaceGrip", F32),
        ("mandatoryPitDone", I32),
    ]


class ACStatic(ctypes.LittleEndianStructure):
    _pack_ = 4
    _fields_ = [
        ("smVersion", W15), ("acVersion", W15), ("numberOfSessions", I32),
        ("numCars", I32), ("carModel", W33), ("track", W33), ("playerName", W33),
        ("playerSurname", W33), ("playerNick", W33), ("sectorCount", I32),
        ("maxTorque", F32), ("maxPower", F32), ("maxRpm", I32), ("maxFuel", F32),
        ("suspensionMaxTravel", F4), ("tyreRadius", F4), ("maxTurboBoost", F32),
        ("airTemp", F32), ("roadTemp", F32), ("penaltiesEnabled", I32),
        ("aidFuelRate", F32), ("aidTireRate", F32), ("aidMechanicalDamage", F32),
        ("aidAllowTyreBlankets", I32), ("aidStability", F32), ("aidAutoClutch", I32),
        ("aidAutoBlip", I32), ("hasDRS", I32), ("hasERS", I32), ("hasKERS", I32),
        ("kersMaxJ", F32), ("engineBrakeSettingsCount", I32),
        ("ersPowerControllerCount", I32), ("trackSPlineLength", F32),
        ("trackConfiguration", W33), ("ersMaxJ", F32), ("isTimedRace", I32),
        ("hasExtraLap", I32), ("carSkin", W33), ("reversedGridPositions", I32),
        ("PitWindowStart", I32), ("PitWindowEnd", I32),
    ]


PAGES = {"physics": ("acpmf_physics", ACPhysics),
         "graphics": ("acpmf_graphics", ACGraphics),
         "static": ("acpmf_static", ACStatic)}
AC_OFF, AC_REPLAY, AC_LIVE, AC_PAUSE = 0, 1, 2, 3
# Match the recorder's maximum accepted sampling gap. AC can publish the
# position wrap before its lap timer; this evidence expires and is used once.
_FINISH_TIMER_GRACE_S = 0.5
_FINISH_TIMER_MAX_MS = 500


def _utf16(value: Any) -> str:
    raw = bytes(value)
    terminator = next((index for index in range(0, len(raw), 2)
                       if raw[index:index + 2] == b"\0\0"), len(raw))
    return raw[:terminator].decode("utf-16-le", errors="strict").strip()


class ReadOnlyACMapping:
    """Open an existing Windows file-mapping object with FILE_MAP_READ only."""

    def __init__(self, name: str, size: int):
        if os.name != "nt":
            raise OSError("AC shared memory is only available on Windows")
        from ctypes import wintypes
        self._api = ctypes.WinDLL("kernel32", use_last_error=True)
        self._api.OpenFileMappingW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
        self._api.OpenFileMappingW.restype = wintypes.HANDLE
        self._api.MapViewOfFile.argtypes = [wintypes.HANDLE, wintypes.DWORD,
                                           wintypes.DWORD, wintypes.DWORD, ctypes.c_size_t]
        self._api.MapViewOfFile.restype = ctypes.c_void_p
        self._api.UnmapViewOfFile.argtypes = [ctypes.c_void_p]
        self._api.UnmapViewOfFile.restype = wintypes.BOOL
        self._api.CloseHandle.argtypes = [wintypes.HANDLE]
        self._api.CloseHandle.restype = wintypes.BOOL
        self._handle = None
        self._address = None
        self.size = size
        self._handle = self._api.OpenFileMappingW(0x0004, False, name)
        if not self._handle:
            raise OSError(ctypes.get_last_error(), f"AC mapping not available: {name}")
        self._address = self._api.MapViewOfFile(self._handle, 0x0004, 0, 0, size)
        if not self._address:
            error = ctypes.get_last_error()
            self.close()
            raise OSError(error, f"Could not map AC shared memory: {name}")

    def read(self) -> bytes:
        if not self._address:
            raise OSError("AC mapping is closed")
        return ctypes.string_at(self._address, self.size)

    def close(self) -> None:
        if self._address:
            self._api.UnmapViewOfFile(self._address)
            self._address = None
        if self._handle:
            self._api.CloseHandle(self._handle)
            self._handle = None


_CSP_SURFACE_PAGE = "MilyunACSurface1"
_CSP_SURFACE_LAYOUT = Struct("<Iff")
_CSP_WET_THRESHOLD = 0.01
_CSP_COLLISION_PAGE = "MilyunACWallCollision1"
_CSP_COLLISION_LAYOUT = Struct("<I")


class ACTelemetryReader:
    """Adapter for the original AC SDK, not ACC or AC EVO.

    ``memory_factory(name, size)`` may return a fake object with read()/close()
    for offline tests. Static metadata is checked every second, not every frame.
    Pages have independent publication counters; bounded double copies reduce
    torn snapshots but the SDK does not provide one atomic cross-page lock.
    """

    def __init__(self, memory_factory: Callable[[str, int], Any] | None = None,
                 clock: Callable[[], float] = time.monotonic,
                 reconnect_interval_s: float = 2.0, *,
                 surface_factory: Callable[[str, int], Any] | None = None,
                 collision_factory: Callable[[str, int], Any] | None = None):
        if (not math.isfinite(reconnect_interval_s) or reconnect_interval_s < 0):
            raise ValueError("reconnect_interval_s must be finite and non-negative")
        self._factory = memory_factory or ReadOnlyACMapping
        self._surface_factory = surface_factory or (ReadOnlyACMapping if memory_factory is None else None)
        self._collision_factory = collision_factory or (ReadOnlyACMapping if memory_factory is None else None)
        self._collision_enabled = False
        self._collision_page = None
        self._next_collision_connect = -math.inf
        self._clock = clock
        self.reconnect_interval_s = reconnect_interval_s
        self._pages: dict[str, Any] = {}
        self._surface_page = None
        self._surface_sequence: int | None = None
        self._surface_observed_at = -math.inf
        self._surface_live = False
        self._next_surface_connect = -math.inf
        self._next_connect_at = -math.inf
        self._next_metadata_at = -math.inf
        self._metadata: ACStatic | None = None
        self._identity: tuple[Any, ...] | None = None
        self._last_packets: tuple[int, int] | None = None
        self._last_completed: int | None = None
        self._last_session: int | None = None
        self._last_status: int | None = None
        self._last_current_time: int | None = None
        self._last_distance: float | None = None
        self._last_finish_eligible = False
        self._finish_crossed_at: float | None = None
        self._last_packet_at = -math.inf
        self._epoch = ""
        self._log_at: dict[str, float] = {}
        self._phase = "waiting_game"
        self._detail = "等待 AC 赛道遥测；仅打开启动器不会产生数据，请进入驾驶会话。"

    @property
    def connection_details(self) -> dict[str, Any]:
        return {"phase": self._phase, "detail": self._detail,
                "connected": self._phase in ("live", "pit", "paused", "replay")}

    def _connection_state(self, phase: str, detail: str) -> None:
        self._phase, self._detail = phase, detail

    @property
    def is_connected(self) -> bool:
        return len(self._pages) == len(PAGES)

    def _log(self, key: str, message: str, level: int = logging.WARNING) -> None:
        now = self._clock()
        if now - self._log_at.get(key, -math.inf) >= 10:
            logger.log(level, message)
            self._log_at[key] = now

    def startup(self) -> bool:
        if self.is_connected:
            return True
        now = self._clock()
        if now < self._next_connect_at:
            return False
        self._next_connect_at = now + self.reconnect_interval_s
        try:
            for key, (name, structure) in PAGES.items():
                self._pages[key] = self._factory(name, ctypes.sizeof(structure))
            self._epoch = uuid.uuid4().hex
            self._metadata = None
            self._identity = None
            self._last_packets = None
            self._last_completed = None
            self._last_session = None
            self._last_status = None
            self._last_current_time = None
            self._last_distance = None
            self._last_finish_eligible = False
            self._finish_crossed_at = None
            self._last_packet_at = now
            self._next_metadata_at = -math.inf
            self._connection_state("waiting_session", "已打开 AC 共享内存，正在等待有效赛道数据。")
            logger.info("Connected to Assetto Corsa shared memory.")
            return True
        except Exception as exc:
            self.shutdown()
            self._next_connect_at = now + self.reconnect_interval_s
            self._connection_state("waiting_game", "未找到 AC 赛道共享内存；请启动原版 AC 并进入驾驶会话。")
            self._log("waiting", f"Waiting for Assetto Corsa shared memory: {exc}", logging.INFO)
            return False

    def _close_surface_page(self) -> None:
        if self._surface_page is not None:
            self._surface_page.close()
            self._surface_page = None
        self._surface_sequence = None
        self._surface_live = False

    def _surface_wetness(self, now: float) -> int | None:
        if self._surface_page is None:
            if self._surface_factory is None or now < self._next_surface_connect:
                return None
            try:
                self._surface_page = self._surface_factory(_CSP_SURFACE_PAGE, _CSP_SURFACE_LAYOUT.size)
            except OSError:
                self._next_surface_connect = now + 1
                return None
            self._surface_observed_at = now
        try:
            first = self._surface_page.read()
            if first == self._surface_page.read() and len(first) == _CSP_SURFACE_LAYOUT.size:
                sequence, wetness, water = _CSP_SURFACE_LAYOUT.unpack(first)
                if sequence and sequence % 2 == 0:
                    if sequence != self._surface_sequence:
                        self._surface_live = self._surface_sequence is not None
                        self._surface_observed_at = now
                        self._surface_sequence = sequence
                    if (self._surface_live and now - self._surface_observed_at < 1.5
                            and 0 <= wetness <= 1 and 0 <= water <= 1):
                        return 2 if max(wetness, water) >= _CSP_WET_THRESHOLD else 1
        except OSError:
            self._close_surface_page()
            self._next_surface_connect = now + 1
            return None
        if now - self._surface_observed_at >= 1.5:
            self._close_surface_page()
            self._next_surface_connect = now + 1
        return None

    def enable_collision_feed(self) -> None:
        self._collision_enabled = True

    def _collision_sequence(self, now: float) -> int | None:
        if self._collision_factory is None or now < self._next_collision_connect:
            return None
        try:
            if self._collision_page is None:
                self._collision_page = self._collision_factory(_CSP_COLLISION_PAGE, _CSP_COLLISION_LAYOUT.size)
            data = self._collision_page.read()
            if len(data) == _CSP_COLLISION_LAYOUT.size:
                return _CSP_COLLISION_LAYOUT.unpack(data)[0]
            return None
        except OSError:
            if self._collision_page is not None:
                self._collision_page.close()
                self._collision_page = None
            self._next_collision_connect = now + 0.25
            return None

    def shutdown(self) -> None:
        self._close_surface_page()
        self._next_surface_connect = -math.inf
        if self._collision_page is not None:
            self._collision_page.close()
            self._collision_page = None
        self._next_collision_connect = -math.inf
        for page in self._pages.values():
            try:
                page.close()
            except Exception as exc:
                self._log("close", f"Could not close AC mapping: {exc}")
        self._pages.clear()
        self._metadata = None
        self._last_packets = None
        self._last_finish_eligible = False
        self._finish_crossed_at = None
        self._next_connect_at = -math.inf
        self._connection_state("stopped", "AC 共享内存连接已关闭。")

    def _read(self, key: str) -> Any | None:
        page = self._pages[key]
        structure = PAGES[key][1]
        size = ctypes.sizeof(structure)
        # Full double copies also catch an update with a counter already written.
        for _ in range(3):
            first, second = page.read(), page.read()
            if len(first) != size or len(second) != size:
                raise ValueError(f"AC {key} page size does not match supported SDK layout")
            if first == second:
                return structure.from_buffer_copy(second)
        return None

    def read_sample(self) -> TelemetrySample | None:
        if not self.is_connected and not self.startup():
            return None
        now = self._clock()
        try:
            graphics = self._read("graphics")
            physics = self._read("physics")
            if graphics is None or physics is None:
                self._connection_state("waiting_session", "AC 数据正在更新，等待一致遥测快照。")
                self._log("unstable", "Skipping unstable AC shared-memory snapshot.")
                return None
            packets = (int(graphics.packetId), int(physics.packetId))
            if self._last_packets is not None and packets[0] == self._last_packets[0]:
                # Keeping our own mapping handle alive can otherwise preserve a
                # dead game's final buffer forever. Release stale pages so a
                # later OpenFileMapping only attaches to a current producer.
                if now - self._last_packet_at > 2.0:
                    self.shutdown()
                    self._next_connect_at = now + self.reconnect_interval_s
                    self._connection_state("waiting_session", "AC 遥测已停止更新，可能暂停或已退出；正在等待恢复。")
                return None
            # Counter reset or a new graphics session warrants a fresh static
            # read immediately, even if the periodic metadata refresh is pending.
            reset = (self._last_packets is not None and (
                packets[0] < self._last_packets[0] or packets[1] < self._last_packets[1]))
            if (self._last_completed is not None and graphics.completedLaps < self._last_completed):
                reset = True
            if self._last_session is not None and graphics.session != self._last_session:
                reset = True
            if self._last_status == AC_OFF and graphics.status != AC_OFF:
                reset = True
            values = (physics.speedKmh, physics.gas, physics.brake,
                      physics.steerAngle, graphics.normalizedCarPosition)
            signals_valid = (all(math.isfinite(float(value)) for value in values)
                             and physics.speedKmh >= 0 and 0 <= physics.gas <= 1
                             and 0 <= physics.brake <= 1
                             and -.001 <= graphics.normalizedCarPosition <= 1.001
                             and graphics.completedLaps >= 0 and graphics.iCurrentTime >= 0)
            finish_eligible = (signals_valid and graphics.status == AC_LIVE
                               and not physics.isAIControlled
                               and not graphics.isInPit and not graphics.isInPitLane
                               and 0 <= physics.numberOfTyresOut <= 2
                               and math.isfinite(graphics.penaltyTime) and graphics.penaltyTime <= 0
                               and 0 <= graphics.normalizedCarPosition <= 1)
            finish_crossed_at = self._finish_crossed_at
            continuous_finish = (not reset and finish_eligible and self._last_finish_eligible
                                 and 0 < now - self._last_packet_at <= _FINISH_TIMER_GRACE_S
                                 and self._last_distance is not None
                                 and self._last_completed is not None
                                 and 0 <= graphics.completedLaps - self._last_completed <= 1)
            if (not continuous_finish or finish_crossed_at is not None
                    and not 0 <= now - finish_crossed_at <= _FINISH_TIMER_GRACE_S
                    or graphics.normalizedCarPosition >= .2
                    or self._last_distance is not None
                    and graphics.normalizedCarPosition < self._last_distance - .002):
                finish_crossed_at = None
            if (continuous_finish and self._last_distance > .8
                    and graphics.normalizedCarPosition < .2):
                # A completed-lap counter can lead or trail this wrap. Only
                # fresh, valid distance evidence can arm the timer exception.
                finish_crossed_at = now
            if (self._last_current_time is not None
                    and graphics.iCurrentTime + 500 < self._last_current_time):
                if (finish_crossed_at is None
                        or graphics.iCurrentTime > _FINISH_TIMER_MAX_MS):
                    reset = True
            if graphics.iCurrentTime <= _FINISH_TIMER_MAX_MS:
                # Seeing the new lap timer consumes the evidence, including
                # when the timer and position were published in the same frame.
                finish_crossed_at = None
            if self._metadata is None or now >= self._next_metadata_at or reset:
                metadata = self._read("static")
                if metadata is None:
                    return None
                self._metadata = metadata
                self._next_metadata_at = now + 1.0
            metadata = self._metadata
            car, track = _utf16(metadata.carModel), _utf16(metadata.track)
            layout = _utf16(metadata.trackConfiguration)
            version, shared_version = _utf16(metadata.acVersion), _utf16(metadata.smVersion)
            # A missing configuration is AC's base layout, scoped to the exact
            # track ID; it is never guessed from a displayed track name.
            track_name = f"{track} / {layout or '[base]'}"
            identity = (car, track, layout, version, shared_version)
            if self._identity is not None and identity != self._identity:
                reset = True
            if not car or not track or not version or not shared_version:
                self._connection_state("waiting_session", "AC 已打开共享内存，但车型、赛道或版本信息尚未准备好。")
                self._log("metadata", "Waiting for AC car, track and SDK version metadata.")
                return None
            # ACC reused the original mapping names and much of the prefix.
            # Guard both SDK and original-AC release family, not just names.
            original_release = re.fullmatch(r"1\.(?:14|15|16)(?:\.\d+)*", version) is not None
            if shared_version != "1.7" or not original_release:
                self._connection_state("unsupported", f"AC 版本暂不支持：游戏 {version}，共享内存 {shared_version}；支持原版 AC 1.14–1.16 / SDK 1.7。")
                self._log("version", f"Unsupported AC shared-memory version {shared_version!r}; "
                          f"game version {version!r}; expected original AC 1.14–1.16 / SDK 1.7.")
                return None
            if reset:
                self._epoch = uuid.uuid4().hex
            self._identity = identity
            self._last_packets = packets
            self._last_completed = int(graphics.completedLaps)
            self._last_session = int(graphics.session)
            self._last_status = int(graphics.status)
            self._last_current_time = int(graphics.iCurrentTime)
            self._last_distance = float(graphics.normalizedCarPosition)
            self._last_finish_eligible = finish_eligible
            self._finish_crossed_at = None if reset else finish_crossed_at
            self._last_packet_at = now
            if not signals_valid:
                self._log("invalid", "Skipping AC telemetry with invalid required signals.")
                self._connection_state("waiting_session", "AC 遥测存在异常字段，暂不记录；等待有效数据。")
                return None
            length = float(metadata.trackSPlineLength)
            air, road = float(physics.airTemp), float(physics.roadTemp)
            live = graphics.status == AC_LIVE and not physics.isAIControlled
            # Original AC does not expose a single official current-lap-valid
            # flag in these pages. Tyres-out and active penalties are conservative
            # rejection signals, not a promise of matching every server's rules.
            valid = (0 <= physics.numberOfTyresOut <= 2
                     and math.isfinite(graphics.penaltyTime) and graphics.penaltyTime <= 0)
            if graphics.status == AC_REPLAY:
                self._connection_state("replay", "已连接 AC，当前为回放；暂停采集有效圈。")
            elif graphics.status == AC_PAUSE:
                self._connection_state("paused", "已连接 AC，游戏已暂停。")
            elif graphics.status == AC_OFF:
                self._connection_state("waiting_session", "已找到 AC，但当前没有运行中的驾驶会话。")
            elif graphics.isInPit or graphics.isInPitLane:
                self._connection_state("pit", "已连接 AC，车辆在维修区。")
            elif physics.isAIControlled:
                self._connection_state("paused", "已连接 AC，当前由 AI 控制；暂停记录。")
            else:
                self._connection_state("live", "已收到 AC 实时遥测。" if valid else "已收到 AC 遥测，本圈存在越界或处罚，等待下一有效圈。")
            return TelemetrySample(
                monotonic_time=now, session_id=f"ac:{self._epoch}:{graphics.session}",
                track_name=track_name, car_model=car, speed_kmh=float(physics.speedKmh),
                rpm=max(0.0, float(physics.rpms)), throttle=float(physics.gas),
                brake=float(physics.brake), steering=float(physics.steerAngle),
                gear=int(physics.gear) - 1, lap=int(graphics.completedLaps) + 1,
                lap_dist_pct=min(1.0, max(0.0, float(graphics.normalizedCarPosition))),
                track_temp_c=road if math.isfinite(road) else None,
                air_temp_c=air if math.isfinite(air) else None,
                on_pit_road=bool(graphics.isInPit or graphics.isInPitLane),
                is_on_track=live, is_replay=graphics.status == AC_REPLAY,
                session_time=None, lap_completed=int(graphics.completedLaps),
                last_lap_time=graphics.iLastTime / 1000 if graphics.iLastTime > 0 else 0.0,
                frame_tick=int(graphics.packetId),
                track_length_m=length if math.isfinite(length) and length > 0 else None,
                incident_count=None, track_wetness=self._surface_wetness(now) if live else None,
                game_id="ac", lap_valid=valid,
                current_lap_time=graphics.iCurrentTime / 1000,
                x=float(graphics.carCoordinates[0]) if math.isfinite(graphics.carCoordinates[0]) else None,
                y=float(graphics.carCoordinates[1]) if math.isfinite(graphics.carCoordinates[1]) else None,
                z=float(graphics.carCoordinates[2]) if math.isfinite(graphics.carCoordinates[2]) else None,
                heading=float(physics.heading) if math.isfinite(physics.heading) else None,
                tyres_out=int(physics.numberOfTyresOut) if 0 <= physics.numberOfTyresOut <= 4 else None,
                auto_shifter=bool(physics.autoShifterOn) if physics.autoShifterOn in (0, 1) else None,
                max_rpm=float(metadata.maxRpm) if metadata.maxRpm > 0 else None,
                collision_sequence=self._collision_sequence(now) if self._collision_enabled and live else None,
            )
        except Exception as exc:
            self._log("read", f"AC telemetry unavailable: {exc}")
            self.shutdown()
            self._next_connect_at = now + self.reconnect_interval_s
            self._connection_state("waiting_game", "AC 遥测读取中断，正在重连；详情见终端。")
            return None
