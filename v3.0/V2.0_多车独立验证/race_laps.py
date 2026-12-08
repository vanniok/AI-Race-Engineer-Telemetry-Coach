"""Collect the player's controls between AC timing boundaries. Steering input is degrees."""

import math


def finite(value):
    return type(value) in (int, float) and math.isfinite(value)


class PlayerLap:
    def __init__(self):
        self.key = None
        self.points = []
        self.valid = False

    def reset(self):
        self.key = None
        self.points = []
        self.valid = False

    def observe(self, session_id, track, car, session):
        count, model = car.get("lap_count"), car.get("car_model")
        if (type(count) is not int or count < 0 or not isinstance(track, str) or not track.strip()
                or not isinstance(model, str) or not model.strip()):
            self.reset()
            return None
        key = (session_id, track, model, count)
        completed = None
        position, ms = car.get("spline"), car.get("lap_ms")
        if key != self.key:
            duration = car.get("last_lap_ms")
            if (self.key == (*key[:3], count - 1) and self.valid and self.points
                    and self.points[-1]["distance_pct"] >= 0.98 and finite(position) and 0 <= position <= 0.02
                    and car.get("last_lap_valid") is True and finite(duration) and duration > 0
                    and 0 <= duration / 1000 - self.points[-1]["elapsed_time"] <= 1):
                length = session.get("track_m")
                completed = dict(session_id=session_id, track_name=track, car_model=model,
                                 lap_number=count, lap_time=duration / 1000, lap_time_source="official",
                                 track_temp=None, air_temp=None, track_length_m=length if finite(length) and length > 0 else None,
                                 points=self.points)
            self.points = []
            self.key = key
            self.valid = finite(position) and 0 <= position <= 0.02 and finite(ms) and 0 <= ms <= 1000
        speed, throttle, brake, steer = (car.get(k) for k in ("speed_kmh", "throttle", "brake", "steer_deg"))
        if (not all(finite(v) for v in (position, ms, speed, throttle, brake, steer))
                or not 0 <= position <= 1 or ms < 0 or speed < 0 or not 0 <= throttle <= 1 or not 0 <= brake <= 1
                or car.get("lap_valid") is not True or car.get("physics") is not True
                or car.get("in_pit") is not False or car.get("in_pit_lane") is not False):
            self.valid = False
        if self.valid and self.points:
            prev = self.points[-1]
            self.valid = (0 <= position - prev["distance_pct"] <= 0.02
                          and 0 <= ms / 1000 - prev["elapsed_time"] <= 1 and len(self.points) < 60000)
        if self.valid:
            self.points.append(dict(distance_pct=position, elapsed_time=ms / 1000, speed=speed,
                                    throttle=throttle, brake=brake, steering=math.radians(steer)))
        return completed
