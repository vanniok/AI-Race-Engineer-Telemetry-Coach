"""Per-customer summaries of offline AI races, independent of the V1 lap database."""

import json
import os
from pathlib import Path
from queue import SimpleQueue
import re
from tempfile import NamedTemporaryFile
from time import monotonic
import sqlite3
from threading import Thread


def customer_folder(project, customer_id):
    if not isinstance(customer_id, str) or not re.fullmatch(r"[0-9a-f]{32}", customer_id):
        raise ValueError("客户编号无效，请重新选择客户。")
    return project / "data" / "customers" / customer_id / "ac_races"


def summary_path(project, customer_id, session_id):
    if not isinstance(session_id, str) or not re.fullmatch(r"[0-9]{8}_[0-9]{6}", session_id):
        raise ValueError("电台编号无效。")
    return customer_folder(project, customer_id) / (session_id + ".json")


def read_summary(project, customer_id, session_id):
    path = summary_path(project, customer_id, session_id)
    data = json.loads(path.read_text(encoding="utf-8"))
    if data["customer_id"] != customer_id or data["session_id"] != session_id or data["version"] != 1:
        raise ValueError(f"比赛归档的客户或电台编号不符：{path.name}")
    return data


def list_races(project, customer_id):
    rows = []
    for path in sorted(customer_folder(project, customer_id).glob("*.json"), reverse=True):
        data = read_summary(project, customer_id, path.stem)
        rows.extend(dict(race, session_id=path.stem) for race in reversed(data["races"]))
    return rows


def race_columns(row):
    rank = row["finish_position"]
    if row["finished"]:
        result = f"完赛 · 第 {rank} 名" if rank else "完赛 · 名次未知"
    else:
        result = "未确认完赛"
    return (row["started_at"].replace("T", " ")[:19], row["track_id"] or "未知",
            row["laps"] if row["laps"] is not None else "—", result, row["session_id"])


class ArchiveWriter:
    """Process accepted packets in order, outside the real-time radio lock."""
    def __init__(self, archive):
        self.archive = archive
        self.frames = SimpleQueue()
        self.closed = False
        self.worker = Thread(target=self._run, name="race-archive", daemon=True)
        self.worker.start()

    @property
    def error(self):
        return self.archive.error

    def observe(self, frame):
        if not self.closed:
            self.frames.put(frame)

    def _run(self):
        while (frame := self.frames.get()) is not None:
            try:
                self.archive.observe(frame)
            except (KeyError, TypeError, ValueError, OSError, sqlite3.Error) as exc:
                self.archive.collector.reset()
                self.archive.opponents.reset()
                self.archive.error = f"比赛帧归档失败：{exc}"
        self.archive.flush()

    def close(self):
        self.closed = True
        self.frames.put(None)
        self.worker.join()


class RaceArchive:
    def __init__(self, project, customer_id, nickname, session_id, logs, save_lap=None):
        from race_laps import PlayerLap
        from race_opponents import OpponentCollector
        self.project = project
        self.path = summary_path(project, customer_id, session_id)
        self.data = {"version": 1, "customer_id": customer_id, "nickname_at_entry": nickname,
                     "session_id": session_id, "races": [], "logs": {
                         key: (logs / f"{key}_{session_id}.jsonl").relative_to(project).as_posix()
                         for key in ("radio", "csp")}}
        self.active = None
        self.key = self.seq = self.sim_ms = None
        self.dirty = False
        self.error = ""
        self.retry_at = 0
        self.collector = PlayerLap()
        self.opponents = OpponentCollector(include_player=True)
        self.pending_opponents = {}
        self.save_lap = save_lap
        self.pending_laps = []

    def observe(self, frame):
        session = frame.get("session") or {}
        if (frame.get("schema_version") != 3 or session.get("online") is not False
                or session.get("replay") is not False or session.get("menu") or session.get("paused")):
            if not session.get("paused") or session.get("replay") or session.get("menu") or session.get("online"):
                self.collector.reset()
                self.opponents.reset()
            return
        if session.get("type") is None:
            return
        if session.get("type") != 3 or session.get("started") is False:
            self.active = None
            self.opponents.reset()
            return
        if session.get("started") is not True:
            return
        cars = [car for car in frame["cars"] if car.get("connected") is True and car.get("active") is True]
        player = next((car for car in cars if car.get("id") == 0), None)
        key = (session.get("track_id"), session.get("index"))
        seq = frame.get("sequence") if type(frame.get("sequence")) is int else None
        sim_ms = frame.get("sim_ms") if type(frame.get("sim_ms")) in (int, float) else None
        if player is None:
            self.collector.reset()
            if (self.active and self.key == key
                    and (self.seq is None or seq is not None and seq >= self.seq)
                    and (self.sim_ms is None or sim_ms is not None and sim_ms >= self.sim_ms)):
                self.seq, self.sim_ms = seq, sim_ms
                self._observe_review_laps(cars, frame)
                if (self.dirty or self.pending_laps or self.pending_opponents) and monotonic() >= self.retry_at:
                    self.flush()
            else:
                self.opponents.reset()
            return
        laps = player.get("lap_count")
        finished = player.get("race_finished") is True
        restarted = (self.active is not None and type(laps) is int and laps >= 0
                     and self.active["laps"] is not None and laps < self.active["laps"] and not finished)
        if (key != self.key or restarted or (seq is not None and self.seq is not None and seq < self.seq)
                or (sim_ms is not None and self.sim_ms is not None and sim_ms < self.sim_ms)):
            self.active = None
        self.key, self.seq, self.sim_ms = key, seq, sim_ms
        if self.active is None:
            self.opponents.reset()
            if finished or not any(car.get("id") != 0 and car.get("ai") is True for car in cars):
                return
            self.active = {"number": len(self.data["races"]) + 1, "track_id": key[0],
                           "started_at": frame["received_at"], "finished_at": None,
                           "finished": False, "finish_position": None, "laps": None}
            self.data["races"].append(self.active)
            self.dirty = True
        row = self.active
        player_review = self._observe_review_laps(cars, frame)
        if row["finished"] and not finished:
            if (self.dirty or self.pending_laps or self.pending_opponents) and monotonic() >= self.retry_at:
                self.flush()
            return
        if self.save_lap and not row["finished"]:
            if player.get("car_model") and not row.get("car_model"):
                row["car_model"] = player["car_model"]
                self.dirty = True
            race_id = f'{self.data["session_id"]}/{row["number"]}'
            complete = self.collector.observe(race_id, key[0], player, session)
            if row["laps"] is not None and type(laps) is int and laps == row["laps"] + 1:
                duration = player.get("last_lap_ms")
                if type(duration) in (float, int) and duration > 0:
                    timing = {"lap": laps, "ms": duration, "full": False}
                    if player_review is not None:
                        timing["details"] = player_review["details"]
                    row.setdefault("lap_times", []).append(timing)
                    if complete:
                        self.pending_laps.append((timing, complete))
        if type(laps) is int and laps >= 0 and (row["laps"] is None or laps > row["laps"]):
            row["laps"] = laps
            self.dirty = True
        if finished:
            if not row["finished"]:
                row.update(finished=True, finished_at=frame["received_at"])
                self.dirty = True
            rank = player.get("race_position")
            if type(rank) is int and rank > 0 and rank != row["finish_position"]:
                row["finish_position"] = rank
                self.dirty = True
        if (self.dirty or self.pending_laps or self.pending_opponents) and monotonic() >= self.retry_at:
            self.flush()

    def _observe_review_laps(self, cars, frame):
        if self.save_lap:
            # AI timing continues after the human takes the chequered flag.
            crossed = self.opponents.observe(cars, self.active["track_id"], frame["received_at"],
                                             frame["session"], (frame.get("probe") or {}).get("version"))
            if crossed:
                self.pending_opponents.setdefault(self.active["number"], []).extend(crossed)
                return next((lap for lap in crossed if lap["car_id"] == 0), None)

    def flush(self):
        temp = None
        try:
            while self.pending_laps:
                timing, lap = self.pending_laps[0]
                self.save_lap(lap)
                timing["full"] = self.dirty = True
                self.pending_laps.pop(0)
            self.error = ""
        except (OSError, sqlite3.Error, ValueError) as exc:
            self.retry_at = monotonic() + 2
            self.error = f"比赛曲线写入失败：{exc}"
        if self.pending_opponents:
            from race_opponents import OPPONENTS_VERSION, save_opponent_laps
            for number in list(self.pending_opponents):
                race = self.data["races"][number - 1]
                try:
                    save_opponent_laps(self.project, self.data["customer_id"], self.data["session_id"],
                                       number, self.pending_opponents[number])
                except (OSError, sqlite3.Error, ValueError) as exc:
                    if race.pop("opponents_version", None):
                        self.dirty = True
                    self.retry_at = monotonic() + 2
                    self.error = (self.error + " " + f"比赛复盘圈写入失败：{exc}").strip()
                    break
                del self.pending_opponents[number]
                if race.get("opponents_version") != OPPONENTS_VERSION:
                    race["opponents_version"] = OPPONENTS_VERSION
                    self.dirty = True
        try:
            if not self.dirty:
                return
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with NamedTemporaryFile("w", encoding="utf-8", dir=self.path.parent,
                                    suffix=".tmp", delete=False) as output:
                temp = Path(output.name)
                json.dump(self.data, output, ensure_ascii=False, indent=2)
                output.flush()
                os.fsync(output.fileno())
            os.replace(temp, self.path)
            self.dirty = False
        except (OSError, sqlite3.Error, ValueError) as exc:
            self.retry_at = monotonic() + 2
            self.error = f"比赛摘要写入失败：{exc}"
        finally:
            if temp is not None:
                try:
                    temp.unlink(missing_ok=True)
                except OSError:
                    pass
