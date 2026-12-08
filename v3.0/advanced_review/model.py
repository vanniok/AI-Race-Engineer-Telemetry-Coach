"""Shared units and immutable telemetry types used by live capture and replay."""
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class Identity:
    track: str
    layout: str
    car: str

    def __post_init__(self):
        track = self.track.strip()
        layout = self.layout.strip()
        car = self.car.strip()
        if not track or not car:
            raise ValueError("需要明确的赛道和车型 ID。")
        object.__setattr__(self, "track", track)
        object.__setattr__(self, "layout", "" if layout == "[base]" else layout)
        object.__setattr__(self, "car", car)


def compatible(reference: Identity, current: Identity) -> bool:
    return reference == current


@dataclass(frozen=True, slots=True)
class Sample:
    """Lap seconds, 0..1 track position, km/h, 0..1 pedals, SDK steering radians.

    AC world coordinates are metres, with X/Z in the track plane. AC heading is
    radians. Missing optional channels remain absent through every calculation.
    """
    t: float
    p: float
    speed: float
    gas: float
    brake: float
    steer: float
    x: float | None = None
    y: float | None = None
    z: float | None = None
    heading: float | None = None
    pit: bool = False
    ac_time: float | None = None
    observed_at: float | None = None


@dataclass(frozen=True, slots=True)
class Corner:
    id: int
    start: float
    end: float
    action: float
    start_index: int | None = None
    end_index: int | None = None
