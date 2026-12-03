# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
"""Replay small offline race fixtures through the opponent archive and its read API."""
from datetime import datetime, timedelta
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from race_archive import RaceArchive
from race_opponents import get_opponent_lap, list_opponent_laps


class OpponentReviewTests(unittest.TestCase):
    session = "20000103_132803"
    customer = "a" * 32
    start = datetime(2000, 1, 3, 13, 35)

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.project = Path(temp.name)
        self.logs = self.project / "V2.0_多车独立验证" / "测试结果"
        self.logs.mkdir(parents=True)
        self.source = self.logs / f"csp_{self.session}.jsonl"
        self.owner_dir = self.project / "data" / "customers" / self.customer / "ac_races"

    def frame(self, tick, *, race=1, legacy=False, rival_valid=True):
        index = tick % 100
        car = {"id": 1, "active": True, "connected": True, "ai": True,
               "lap_count": tick // 100, "lap_ms": index * 500, "spline": index / 100,
               "speed_kmh": 120 + index, "race_finished": tick >= 100,
               "race_position": 2, "last_lap_ms": 50000 if tick >= 100 else 0,
               "best_lap_ms": 0, "in_pit": False, "in_pit_lane": False}
        if not legacy:
            car.update(driver_name=f"Driver {race}", car_model="model", physics=True,
                       lap_valid=True, last_lap_valid=rival_valid, throttle=0.45, brake=0, steer_deg=-30)
        player = {**car, "id": 0, "ai": False, "race_position": 1,
                  "race_finished": tick >= 80, "lap_count": int(tick >= 80)}
        stamp = self.start + timedelta(minutes=2 * (race - 1), milliseconds=500 * tick)
        return {"source": "csp", "schema_version": 3, "received_at": stamp.isoformat(timespec="milliseconds"),
                "sim_ms": tick * 500, "sequence": tick + 1, "car_count": 2, "cars": [player, car],
                "session": {"started": True, "type": 3, "index": 0, "track_id": "monza", "track_m": 4200,
                            "online": False, "replay": False, "menu": False, "paused": False}}

    def legacy_summary(self, *race_numbers):
        self.owner_dir.mkdir(parents=True, exist_ok=True)
        races = [{"number": number, "track_id": "monza", "started_at": self.frame(0, race=number)["received_at"],
                  "finished_at": self.frame(80, race=number)["received_at"], "laps": 1, "finished": True,
                  "finish_position": 1} for number in race_numbers]
        data = {"version": 1, "customer_id": self.customer, "session_id": self.session,
                "nickname_at_entry": "test", "races": races,
                "logs": {key: (self.logs / f"{key}_{self.session}.jsonl").relative_to(self.project).as_posix()
                         for key in ("radio", "csp")}}
        path = self.owner_dir / (self.session + ".json")
        path.write_text(json.dumps(data), encoding="utf-8")
        return path

    def write_log(self, frames):
        with self.source.open("w", encoding="utf-8") as output:
            for frame in frames:
                output.write(json.dumps(frame) + "\n")

    def rows(self, race=1):
        return list_opponent_laps(self.project, self.customer, self.session, race)

    def lap(self, race=1):
        return get_opponent_lap(self.project, self.customer, self.session, race, 1, 1)

    def test_live_rival_finishes_later_with_own_four_channels(self):
        archive = RaceArchive(self.project, self.customer, "test", self.session, self.logs, lambda _lap: None)
        for tick in range(101):
            archive.observe(self.frame(tick))
        archive.flush()
        self.assertFalse(archive.error)
        row, = self.rows()
        self.assertEqual((row["car_id"], row["driver_name"], row["car_model"]), (1, "Driver 1", "model"))
        self.assertEqual((row["lap_number"], row["lap_time"], row["validity"]), (1, 50.0, "valid"))
        self.assertEqual(set(row["channels"]), {"speed", "throttle", "brake", "steering"})
        point = next(p for p in self.lap()["points"] if p["distance_pct"] == 0.5)
        self.assertEqual((point["speed"], point["throttle"], point["brake"]), (170, 0.45, 0))
        self.assertAlmostEqual(point["steering"], -0.5235987756)

    def test_same_race_ai_continues_when_player_finish_flag_drops_or_player_disconnects(self):
        for player_state in ("finish_flag_dropped", "disconnected_before_finish"):
            with self.subTest(player_state=player_state), tempfile.TemporaryDirectory() as temp:
                project = Path(temp)
                archive = RaceArchive(project, self.customer, "test", self.session,
                                      project / "V2" / "测试结果", lambda _: None)
                for tick in range(101):
                    frame = self.frame(tick)
                    if player_state == "finish_flag_dropped" and tick > 80:
                        frame["cars"][0]["race_finished"] = False
                    if player_state == "disconnected_before_finish" and tick >= 75:
                        frame["cars"] = frame["cars"][1:]
                    archive.observe(frame)
                archive.flush()
                row, = list_opponent_laps(project, self.customer, self.session, 1)
                self.assertEqual((row["car_id"], row["lap_number"], row["lap_time"]), (1, 1, 50.0))
                self.assertEqual(archive.active["finished"], player_state == "finish_flag_dropped")

    def test_finish_flag_before_lap_counter_saves_the_last_crossing_once(self):
        archive = RaceArchive(self.project, self.customer, "test", self.session, self.logs, lambda _: None)
        for tick in range(201):
            frame = self.frame(tick)
            frame["cars"][1]["race_finished"] = tick >= 99
            archive.observe(frame)
        archive.flush()
        row, = self.rows()
        self.assertEqual((row["lap_number"], row["lap_time"], row["validity"]), (1, 50.0, "valid"))
        self.assertIn("speed", row["channels"])

    def test_official_validity_survives_unavailable_physics_without_placeholder_inputs(self):
        archive = RaceArchive(self.project, self.customer, "test", self.session, self.logs, lambda _: None)
        for tick in range(101):
            frame = self.frame(tick)
            frame["cars"][1].update(physics=False, lap_valid=False, throttle=0, brake=0, steer_deg=0)
            archive.observe(frame)
        row, = self.rows()
        self.assertEqual((row["validity"], row["channels"]), ("valid", ("speed",)))
        self.assertTrue(all("brake" not in point and "steering" not in point for point in self.lap()["points"]))

    def test_missing_ai_control_preserves_measured_segments_and_marks_the_gap(self):
        archive = RaceArchive(self.project, self.customer, "test", self.session, self.logs, lambda _: None)
        for tick in range(101):
            frame = self.frame(tick)
            rival = frame["cars"][1]
            if 30 <= tick <= 40:
                rival.pop("steer_deg")
            if tick != 60:
                rival.pop("brake")  # A single point cannot produce a brake curve.
            archive.observe(frame)
        lap = self.lap()
        self.assertEqual(set(lap["channels"]), {"speed", "throttle", "steering"})
        self.assertIsNone(lap["points"][35]["steering"])
        self.assertAlmostEqual(lap["points"][29]["steering"], -0.5235987756)
        self.assertAlmostEqual(lap["points"][41]["steering"], -0.5235987756)

    def test_invalid_rival_lap_is_retained_with_its_validity(self):
        archive = RaceArchive(self.project, self.customer, "test", self.session, self.logs, lambda _: None)
        for tick in range(101):
            archive.observe(self.frame(tick, rival_valid=False))
        archive.flush()
        row, = self.rows()
        self.assertEqual((row["validity"], row["lap_time"]), ("invalid", 50.0))
        self.assertIn("speed", self.lap()["channels"])

    def test_invalid_rival_lap_without_official_time_keeps_its_measured_curve(self):
        archive = RaceArchive(self.project, self.customer, "test", self.session, self.logs, lambda _: None)
        for tick in range(101):
            frame = self.frame(tick, rival_valid=False)
            frame["cars"][1]["last_lap_ms"] = 0
            archive.observe(frame)
        row, = self.rows()
        self.assertEqual(row["validity"], "invalid")
        self.assertIsNone(row["lap_time"])
        self.assertIn("speed", self.lap()["channels"])

    def test_old_log_keeps_speed_and_official_time_without_inventing_controls_or_validity(self):
        self.legacy_summary(1)
        self.write_log(self.frame(t, legacy=True) for t in range(101))
        first = self.rows()
        self.assertEqual(self.rows(), first)
        row, = first
        self.assertEqual((row["validity"], row["lap_time"], set(row["channels"])), ("unknown", 50, {"speed"}))
        self.assertFalse(row["car_model"])
        points = self.lap()["points"]
        self.assertGreaterEqual(len(points), 98)
        self.assertTrue(all(p.get("throttle") is None and p.get("steering") is None
                            and p.get("brake") is None for p in points))

    def test_two_starts_kept_apart_and_replay_not_counted(self):
        self.legacy_summary(1, 2)
        frames = []
        for race in (1, 2):
            frames.extend(self.frame(t, race=race, legacy=True) for t in range(101))
        for tick in range(101):
            frame = self.frame(tick, race=3)
            frame["session"]["replay"] = True
            frames.append(frame)
        self.write_log(frames)
        for number in (1, 2):
            row, = self.rows(number)
            self.assertEqual(row["session_id"], self.session + "/" + str(number))
            self.assertEqual((row["lap_number"], row["validity"]), (1, "unknown"))

    def test_interrupted_old_speed_trace_retains_official_timing(self):
        self.legacy_summary(1)
        self.write_log(self.frame(t, legacy=True) for t in range(101) if t < 20 or t > 80)
        row, = self.rows()
        self.assertEqual((row["lap_time"], row["validity"]), (50, "unknown"))
        self.assertFalse(row["channels"])

    def test_export_ownership_and_an_appended_finish_are_checked_before_reuse(self):
        summary = self.legacy_summary(1)
        self.write_log(self.frame(t, legacy=True) for t in range(50))
        exported = self.project / "logs" / "AI多车竞赛" / (self.session + "_20000103_135000_000000")
        exported.mkdir(parents=True)
        log = self.source.rename(exported / self.source.name)
        proof = exported / "比赛摘要.json"
        data = json.loads(summary.read_text(encoding="utf-8"))
        proof.write_text(json.dumps({**data, "customer_id": "b" * 32}), encoding="utf-8")
        self.assertFalse(self.rows())
        proof.write_bytes(summary.read_bytes())
        self.assertFalse(self.rows())
        with log.open("a", encoding="utf-8") as handle:
            for tick in range(50, 101):
                handle.write(json.dumps(self.frame(tick, legacy=True)) + "\n")
        self.assertEqual(len(self.rows()), 1)
        self.assertEqual(len(self.rows()), 1)

    def test_corrected_archive_replaces_legacy_row_then_marks_invalid_only_in_selected_race(self):
        self.legacy_summary(1, 2)
        self.write_log(self.frame(t, race=r, legacy=True) for r in (1, 2) for t in range(101))
        self.assertEqual(self.rows()[0]["channels"], ("speed",))
        self.assertEqual(self.rows(2)[0]["validity"], "unknown")

        self.write_log(self.frame(t) for t in range(101))
        row, = self.rows()
        self.assertEqual((row["driver_name"], row["validity"]), ("Driver 1", "valid"))
        self.assertEqual(set(row["channels"]), {"speed", "brake", "throttle", "steering"})
        self.write_log(self.frame(t, rival_valid=False) for t in range(101))
        invalid, = self.rows()
        self.assertEqual(invalid["validity"], "invalid")
        self.assertEqual(self.rows(), [invalid])
        with closing(sqlite3.connect(self.owner_dir / "ac" / "opponent_laps.db")) as con:
            stored = con.execute("SELECT race, car_id, validity FROM opponents ORDER BY race").fetchall()
        self.assertEqual(stored, [(1, 1, "invalid"), (2, 1, "unknown")])

    def test_live_lap_committed_while_history_is_parsed_wins_over_legacy_cache(self):
        import race_opponents
        self.legacy_summary(1)
        self.write_log(self.frame(t, legacy=True) for t in range(101))
        self.assertEqual(self.rows()[0]["validity"], "unknown")
        self.write_log(self.frame(t, rival_valid=False) for t in range(101))
        read_raw = race_opponents._read_raw
        def interleaved(*args):
            yield from read_raw(*args)
            lap = dict(car_id=1, lap_number=1, driver_name="Live result", car_model="actual model",
                       track_name="monza", lap_time=51, created_at="2000-01-03T13:35:51.000",
                       validity="valid", channels=[], points=[])
            race_opponents.save_opponent_laps(self.project, self.customer, self.session, 1, [lap])
        with patch.object(race_opponents, "_read_raw", side_effect=interleaved):
            row, = self.rows()
        self.assertEqual((row["driver_name"], row["lap_time"], row["validity"]), ("Live result", 51, "valid"))
        self.assertEqual(self.rows(), [row])

    def test_same_session_id_cannot_reveal_another_customers_opponents(self):
        self.legacy_summary(1)
        self.write_log(self.frame(t, legacy=True) for t in range(101))
        self.assertEqual(len(self.rows()), 1)
        try:
            rows = list_opponent_laps(self.project, "b" * 32, self.session, 1)
        except (FileNotFoundError, ValueError):
            rows = []
        self.assertFalse(rows)


if __name__ == "__main__":
    unittest.main(verbosity=2)
