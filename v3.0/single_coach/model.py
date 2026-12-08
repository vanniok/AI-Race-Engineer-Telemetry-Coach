"""Host-neutral inputs and outputs for the single-driver coach."""
from dataclasses import dataclass
from math import isfinite


@dataclass(frozen=True, slots=True)
class Context:
    customer: str
    session: str
    car: str
    track: str
    mode: str
    surface: str = "unknown"

    @property
    def reference_key(self):
        return self.customer, self.car, self.track, self.surface

    @property
    def session_key(self):
        return self.customer, self.session, self.car, self.track, self.mode


@dataclass(frozen=True, slots=True)
class Frame:
    time: float
    tick: int
    progress: float
    speed: float
    throttle: float
    brake: float
    steering: float
    gear: int
    completed_laps: int
    track_length: float | None
    driving: bool = True
    in_pit: bool = False
    tyres_out: int | None = None
    auto_shift: bool | None = None
    lap_valid: bool = False
    rpm: float | None = None
    max_rpm: float | None = None
    max_gear: int | None = None
    collision_sequence: int | None = None


@dataclass(frozen=True, slots=True)
class Point:
    progress: float
    time: float
    speed: float
    throttle: float
    brake: float
    steering: float


@dataclass(frozen=True, slots=True)
class Corner:
    start: float
    finish: float
    brake_point: float


@dataclass(frozen=True, slots=True)
class Reference:
    key: tuple[str, str, str, str]
    version: str
    length: float
    points: tuple[Point, ...]
    corners: tuple[Corner, ...] = ()

    def matches(self, context: Context, length: float | None) -> bool:
        return (context.surface in ("dry", "wet") and self.key == context.reference_key
                and length is not None and isfinite(length) and length > 0
                and isfinite(self.length) and abs(self.length - length) <= 2)


@dataclass(frozen=True, slots=True)
class Lap:
    number: int
    points: tuple[Point, ...]
    valid: bool

    @property
    def time(self) -> float:
        return self.points[-1].time - self.points[0].time


@dataclass(frozen=True, slots=True)
class Event:
    rule: str
    message: str
    lap: int
    created: float
    expires: float
    priority: int
    window: str = "steady"
    corner: int | None = None
    remaining: float | None = None
    engineering_message: str | None = None
    collision_id: str | None = None

    def text(self, style: str) -> str:
        return self.engineering_message if style == "engineer" and self.engineering_message else self.message


@dataclass(frozen=True, slots=True)
class Settings:
    gap: float = 0.5
    pit_stationary_s: float = 1.0
    stationary_speed: float = 1.0
    pedal_confirmation_s: float = 0.20
    pedal_confirmation: float = 0.15
    pedal_low: float = 0.05
    retry_s: float = 8.0
    moving_speed: float = 5.0
    moving_s: float = 1.0
    pit_exit_s: float = 1.0
    steady_s: float = 0.5
    turn_steering: float = 0.15
    straight_steering: float = 0.10
    turn_s: float = 0.25
    turn_approach_s: float = 3.0
    speed_drop: float = 5.0
    out_s: float = 0.20
    recovered_s: float = 1.0
    praise_gap: float = 20.0
    praise_limit: int = 2
    brake_threshold: float = 0.05
    brake_hold: float = 0.15
    preview_m: float = 200.0
    latest_m: float = 120.0
    tolerance_m: float = 5.0
    low_throttle: float = 0.10
    first_throttle: float = 0.20
    upshift_rpm_ratio: float = 0.90
    upshift_rearm_ratio: float = 0.85
    upshift_hold_s: float = 0.15
    upshift_prediction_s: float = 0.7
    upshift_limit_ratio: float = 0.98
    upshift_limit_release_ratio: float = 0.96
    upshift_limit_s: float = 0.35
    upshift_retry_s: float = 2.0
    pit_merge_upshift_steering: float = 0.30
    downshift_after_brake_s: float = 3.0
    downshift_max_brake: float = 0.25
    downshift_current_ratio: float = 0.48
    downshift_min_target_ratio: float = 0.43
    downshift_max_target_ratio: float = 0.75


def reached(actual: float, minimum: float) -> bool:
    return actual + 1e-8 >= minimum


class Durations:
    def __init__(self):
        self.since: dict[str, float] = {}

    def held(self, name: str, condition: bool, now: float, seconds: float) -> bool:
        if not condition:
            self.since.pop(name, None)
            return False
        return reached(now - self.since.setdefault(name, now), seconds)
