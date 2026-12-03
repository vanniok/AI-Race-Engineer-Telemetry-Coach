# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
"""Additional checks for opponent lap metadata. The original 47 tests run separately."""

import json
from pathlib import Path
import tempfile
import unittest

from lupa import LuaRuntime

from race_opponents import OpponentCollector, _match_result_models
from race_opponents import get_opponent_lap, list_opponent_laps, save_opponent_laps


class LapMetadataTests(unittest.TestCase):
    def car(self, position, time_ms, count=0, **overrides):
        return dict({"id": 1, "ai": True, "active": True, "connected": True, "lap_count": count,
                     "car_model": "opponent", "car_display_name": "Opponent Cup",
                     "lap_ms": time_ms, "spline": position, "speed_kmh": 120,
                     "in_pit": False, "in_pit_lane": False, "last_lap_ms": 90000,
                     "last_lap_valid": True, "physics": True, "lap_valid": True}, **overrides)

    def collected_lap(self, *, wheels=None, pit_until=0, grid=False, valid=True, missing_at=None):
        collector = OpponentCollector()
        for tick in range(100):
            sample = self.car((tick / 100) if not grid else 0.05 + tick * .00955, tick * 900,
                              in_pit_lane=tick < pit_until)
            if wheels is not None and tick != missing_at:
                sample["wheels_out"] = wheels if tick == 50 else 0
            collector.observe([sample], "monza", "start", {"to_start_ms": -50 if grid else -5000}, "0.5")
        lap, = collector.observe([self.car(0, 0, 1, wheels_out=0, last_lap_valid=valid, last_lap_cuts=1)],
                                 "monza", "finish")
        return lap

    def test_three_wheel_rule_and_game_validity_are_independent(self):
        for wheels in range(5):
            with self.subTest(wheels=wheels):
                lap = self.collected_lap(wheels=wheels)
                self.assertEqual(lap["details"]["off_track"], wheels >= 3)
                self.assertEqual(lap["details"]["max_wheels_out"], wheels)
                self.assertEqual(lap["details"]["last_lap_cuts"], 1)
                self.assertEqual(lap["validity"], "valid")
        invalid = self.collected_lap(wheels=0, valid=False)
        self.assertEqual(invalid["validity"], "invalid")
        self.assertFalse(invalid["details"]["off_track"])

    def test_missing_wheels_never_mean_zero_and_positive_evidence_survives_missing_frame(self):
        unknown = self.collected_lap()
        self.assertIsNone(unknown["details"]["off_track"])
        self.assertIsNone(unknown["details"]["max_wheels_out"])
        self.assertIsNone(self.collected_lap(wheels=2, missing_at=3)["details"]["off_track"])
        self.assertTrue(self.collected_lap(wheels=3, missing_at=3)["details"]["off_track"])

    def test_grid_pit_exit_and_normal_lap(self):
        grid = self.collected_lap(grid=True)
        self.assertEqual(grid["details"]["lap_kind"], "grid")
        self.assertEqual(grid["channels"], [])
        self.assertEqual(self.collected_lap(pit_until=12)["details"]["lap_kind"], "out")
        self.assertEqual(self.collected_lap()["details"]["lap_kind"], "normal")

    def test_round_trip_keeps_conditions_and_game_validity(self):
        with tempfile.TemporaryDirectory() as temp:
            project = Path(temp)
            owner = "a" * 32
            session = "20000103_160000"
            archive = project / "data" / "customers" / owner / "ac_races"
            archive.mkdir(parents=True)
            (archive / (session + ".json")).write_text(json.dumps(
                dict(version=1, customer_id=owner, session_id=session, races=[dict(number=1, track_id="monza")])),
                encoding="utf-8")
            row = self.collected_lap(wheels=4)
            save_opponent_laps(project, owner, session, 1, [row])
            saved, = list_opponent_laps(project, owner, session, 1)
            self.assertEqual(saved["details"], row["details"])
            self.assertEqual(saved["validity"], "valid")
            detail = get_opponent_lap(project, owner, session, 1, 1, 1)
            self.assertEqual(detail["details"], saved["details"])

    def test_old_models_require_matching_track_and_laps_for_every_car(self):
        race = dict(finished=True, track_id="monza", laps=3, lap_times=[dict(lap=1, ms=90000), dict(lap=2, ms=88000)])
        ai = [dict(car_id=1, lap_number=1, lap_time=91.123), dict(car_id=1, lap_number=2, lap_time=87.0)]
        rows = [dict(car=0, lap=0, time=90000), dict(car=0, lap=1, time=88000),
                dict(car=1, lap=0, time=91123), dict(car=1, lap=1, time=87000)]
        outcome = dict(track="monza", players=[dict(car="carA"), dict(car="carB")],
                       sessions=[dict(type=3, lapsCount=3, laps=rows)])
        self.assertEqual(_match_result_models(outcome, race, ai), {0: "carA", 1: "carB"})
        self.assertEqual(_match_result_models(dict(outcome, track="other"), race, ai), {})
        rows[-1]["time"] += 1
        self.assertEqual(_match_result_models(outcome, race, ai), {})


class ProbeMetadataTests(unittest.TestCase):
    def test_ai_packet_exposes_wheel_count_and_name_without_changing_player_fields(self):
        lua = LuaRuntime()
        lua.execute("""
            script = {}
            ac = {
              getPatchVersion=function() return 'test' end,
              getSim=function() return {carsCount=2, isOnlineRace=false} end,
              getCar=function(i)
                return {isConnected=true,isActive=true,isAIControlled=i==1,wheelsOutside=i+2,
                        lastLapCutsCount=1,isLastLapValid=true,physicsAvailable=true}
              end,
              getCarID=function(i) return 'car'..i end,
              getCarName=function(i) return 'Car '..i end
            }
            JSON = {stringify=function(value) packet=value; return 'body' end}
            web = {post=function(...) end}
        """)
        path = Path(__file__).with_name("V2LuaProbe") / "V2LuaProbe.lua"
        lua.execute(path.read_text(encoding="utf-8"))
        lua.execute("""
            script.update(0.1)
            assert(packet.probe.version=='0.5')
            assert(packet.cars[1].wheels_out==2 and packet.cars[1].car_model=='car0')
            local ai=packet.cars[2]
            assert(ai.wheels_out==3 and ai.last_lap_cuts==1 and ai.last_lap_valid==true)
            assert(ai.car_display_name=='Car 1' and ai.car_model=='car1')
        """)


if __name__ == "__main__":
    unittest.main(verbosity=2)
