# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
"""Add a separate demo customer to the F14 candidate for offline chart checks."""
import math

from app_controller import SessionController


DEMO_CUSTOMER = "F14 曲线演示"
TRACK = "演示赛道 / 完整布局"
CAR = "演示 GT3"


def demo_points(duration, offset):
    for index in range(401):
        progress = index / 400
        phase = math.tau * (progress * 3 + offset)
        lift = (1 + math.cos(phase)) / 2
        yield dict(distance_pct=progress, elapsed_time=progress * duration,
                   speed=124 + 103 * lift, throttle=lift ** 2,
                   brake=max(0.0, 1 - 2.5 * lift), steering=1.7 * math.sin(phase))


def main():
    controller = SessionController(process_probe=lambda _: False)
    try:
        demo = next((item for item in controller.list_customers() if item["nickname"] == DEMO_CUSTOMER), None)
        if demo:
            controller.select_customer(demo["id"])
        else:
            controller.create_customer(DEMO_CUSTOMER, "车手")
        for game in ("ac", "iracing"):
            controller.select_game(game)
            storage = controller._record_storage()
            existing = {lap["lap_number"] for lap in storage.list_laps() if lap["session_id"] == "f14-demo"}
            for number, (duration, wetness, offset) in enumerate(
                    ((91.0, 1, 0.08), (89.2, 1, 0.0), (98.0, 2, 0.11), (95.7, 2, 0.04)), start=1):
                if number in existing:
                    continue
                storage.save_lap(session_id="f14-demo", track_name=TRACK, car_model=CAR, lap_number=number,
                                 lap_time=duration, track_temp=23.0, air_temp=20.0,
                                 points=demo_points(duration, offset), track_wetness=wetness)
    finally:
        controller.close()


if __name__ == "__main__":
    main()
