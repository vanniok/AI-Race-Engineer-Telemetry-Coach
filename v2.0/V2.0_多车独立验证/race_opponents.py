"""Customer-owned race review data, including player laps kept outside personal bests."""

from contextlib import closing
from itertools import pairwise
import json
import math
from pathlib import Path
import re
import sqlite3
import zlib


SIGNALS = ("speed", "throttle", "brake", "steering")
FIELDS = ("distance_pct", "elapsed_time", *SIGNALS)
OPPONENTS_VERSION = 4
OUTSIDE_WHEELS_THRESHOLD = 3


def _number(value):
    return type(value) in (int, float) and math.isfinite(value)


def _control(value):
    return value if _number(value) and 0 <= value <= 1 else None


def _pit_state(car):
    pit, lane = car.get("in_pit"), car.get("in_pit_lane")
    if pit is True or lane is True:
        return True
    if pit is False and lane is False:
        return False
    return None


class LapConditions:
    def __init__(self, car, session, probe_version, previous_pit=None):
        self.pit = previous_pit
        self.model_name = car.get("car_display_name") or ""
        self.probe_version = probe_version
        self.entered_pits = False
        self.left_pits = False
        timer = session.get("to_start_ms")
        ms, pos = car.get("lap_ms"), car.get("spline")
        early = _number(ms) and 0 <= ms <= 1000
        self.grid_start = (car.get("lap_count") == 0 and early and _number(timer)
                           and -1000 <= timer <= 0 and _pit_state(car) is False)
        self.continuous = early and (self.grid_start or (_number(pos) and 0 <= pos <= 0.02))
        self.previous = None
        self.max_wheels_out = None
        self.complete_wheel_samples = True
        self.complete_pit_samples = True

    def observe(self, car):
        self.model_name = self.model_name or car.get("car_display_name") or ""
        pit = _pit_state(car)
        self.entered_pits |= self.pit is False and pit is True
        self.left_pits |= self.pit is True and pit is False
        self.complete_pit_samples &= pit is not None
        self.pit = pit
        wheels = car.get("wheels_out")
        if pit is False and type(wheels) is int and 0 <= wheels <= 4:
            self.max_wheels_out = max(self.max_wheels_out or 0, wheels)
        elif pit is not True:
            self.complete_wheel_samples = False
        ms, pos = car.get("lap_ms"), car.get("spline")
        if not (_number(ms) and _number(pos) and 0 <= pos <= 1):
            self.continuous = False
            return
        if self.previous is not None:
            previous_ms, previous_pos = self.previous
            if previous_pos >= 0.98 and pos <= 0.02 and 0 <= ms-previous_ms <= 1000:
                return
            self.continuous &= 0 <= ms-previous_ms <= 1000 and -0.002 <= pos-previous_pos <= 0.02
        self.previous = ms, pos

    def details(self, crossing):
        pos, ms = crossing.get("spline"), crossing.get("last_lap_ms")
        covered = (self.continuous and self.previous is not None and self.previous[1] >= 0.98
                   and _number(pos) and 0 <= pos <= 0.02 and _number(ms) and 0 <= ms-self.previous[0] <= 1000)
        if self.left_pits:
            kind = "out"
        elif self.entered_pits:
            kind = "in"
        elif self.grid_start:
            kind = "grid"
        elif covered and self.complete_pit_samples and self.pit is False:
            kind = "normal"
        else:
            kind = "unknown"
        outside = None
        if self.max_wheels_out is not None and self.max_wheels_out >= OUTSIDE_WHEELS_THRESHOLD:
            outside = True
        elif covered and self.complete_wheel_samples and self.max_wheels_out is not None:
            outside = False
        cuts = crossing.get("last_lap_cuts")
        return dict(lap_kind=kind, off_track=outside, max_wheels_out=self.max_wheels_out,
                    last_lap_cuts=cuts if type(cuts) is int and cuts >= 0 else None,
                    car_display_name=self.model_name, probe_version=self.probe_version)


class _Lap:
    def __init__(self, car, session, probe_version, previous_pit):
        self.number = car["lap_count"]
        self.model = car.get("car_model") or ""
        self.driver = car.get("driver_name") or ""
        self.spoiled = False
        p, ms = car.get("spline"), car.get("lap_ms")
        self.full = _number(p) and 0 <= p <= 0.02 and _number(ms) and 0 <= ms <= 1000
        self.points = []
        self.finished = False
        self.awaiting_finish_count = False
        self.last_position = None
        self.conditions = LapConditions(car, session, probe_version, previous_pit)

    def append(self, car):
        self.driver = self.driver or car.get("driver_name") or ""
        self.model = self.model or car.get("car_model") or ""
        self.conditions.observe(car)
        if car.get("physics") is True and car.get("lap_valid") is False:
            self.spoiled = True
        if not self.full:
            return
        p, ms, speed = car.get("spline"), car.get("lap_ms"), car.get("speed_kmh")
        if (not all(_number(val) for val in (p, ms, speed)) or not 0 <= p <= 1 or ms < 0
                or speed < 0 or car.get("in_pit") is not False or car.get("in_pit_lane") is not False):
            self.full = False
            self.points.clear()
            return
        t = ms / 1000
        if self.points:
            last_p, last_t = self.points[-1][:2]
            if last_p >= 0.98 and p <= 0.02 and 0 <= t - last_t <= 1:
                # Some AC frames wrap spline one physics update before the lap counter.
                return
            if not (0 <= p-last_p <= 0.02000001 and 0 <= t-last_t <= 1 and len(self.points) < 60000):
                self.full = False
                self.points.clear()
                return
        throttle = brake = steering = None
        if car.get("physics") is True:
            throttle = _control(car.get("throttle"))
            brake = _control(car.get("brake"))
            angle = car.get("steer_deg")
            steering = math.radians(angle) if _number(angle) else None
        self.points.append((p, t, speed, throttle, brake, steering))

    def result(self, car, track, recorded_at):
        ms = car.get("last_lap_ms")
        valid = car.get("last_lap_valid")
        invalid = valid is False or self.spoiled
        duration = ms / 1000 if _number(ms) and ms > 0 else None
        if duration is None and not invalid:
            return None
        p = car.get("spline")
        complete = (self.full and self.points and self.points[-1][0] >= 0.98 and _number(p)
                    and 0 <= p <= 0.02 and (duration is None or 0 <= duration-self.points[-1][1] <= 1))
        points = self.points if complete else []
        # Persist measured segments and keep the gaps null for the chart renderer.
        channels = [name for i, name in enumerate(SIGNALS, 2)
                    if any(a[i] is not None and b[i] is not None and a[0] < b[0]
                           for a, b in pairwise(points))]
        validity = "invalid" if invalid else "valid" if valid is True else "unknown"
        driver = "自己" if car["id"] == 0 else self.driver or f"AI #{car['id']}"
        return dict(car_id=car["id"], lap_number=car["lap_count"], driver_name=driver,
                    track_name=track, car_model=self.model, lap_time=duration, created_at=recorded_at,
                    validity=validity, channels=channels, points=points, details=self.conditions.details(car))


class OpponentCollector:
    def __init__(self, *, include_player=False):
        self.include_player = include_player
        self.cars = {}

    def reset(self):
        self.cars.clear()

    def observe(self, cars, track, received_at, session=None, probe_version=None):
        present = {}
        results = []
        for car in cars:
            slot, count = car.get("id"), car.get("lap_count")
            if (type(slot) is not int or slot < 0 or type(count) is not int or count < 0
                    or not (self.include_player if slot == 0 else car.get("ai") is True)
                    or car.get("active") is not True
                    or car.get("connected") is not True or slot in present):
                continue
            old = self.cars.get(slot)
            if old is not None and (
                (old.driver and car.get("driver_name") and old.driver != car["driver_name"])
                or (old.model and car.get("car_model") and old.model != car["car_model"])
            ):
                old = None
            if old and old.finished:
                present[slot] = old
                continue
            advanced = old is not None and count == old.number + 1
            pos = car.get("spline")
            at_start = _number(pos) and 0 <= pos <= 0.02
            at_end = _number(pos) and 0.98 <= pos <= 1
            if advanced and (not old.awaiting_finish_count or at_start):
                result = old.result(car, track, received_at)
                if result is not None:
                    results.append(result)
            if old and old.awaiting_finish_count:
                # The finish flag can arrive one game update before AC commits the lap.
                # Keep only this crossing; later cool-down laps do not belong to the race.
                if count != old.number or not (at_end or at_start):
                    old.finished = True
                    old.points.clear()
                present[slot] = old
                continue
            if old is None or old.number != count:
                previous_pit = old.conditions.pit if advanced else None
                old = _Lap(car, session or {}, probe_version, previous_pit)
            old.append(car)
            if car.get("race_finished") is True:
                previous_at_end = _number(old.last_position) and old.last_position >= 0.98
                old.awaiting_finish_count = not advanced and (at_end or (previous_at_end and at_start))
                old.finished = not old.awaiting_finish_count
                if old.finished:
                    old.points.clear()
            old.last_position = pos
            present[slot] = old
        self.cars = present
        return results


def _scope(project, customer, stamp, number):
    if not isinstance(customer, str) or not re.fullmatch("[0-9a-f]{32}", customer):
        raise ValueError("无效的客户编号。")
    if not isinstance(stamp, str) or not re.fullmatch("[0-9]{8}_[0-9]{6}", stamp):
        raise ValueError("无效的电台编号。")
    if type(number) is not int or number < 1:
        raise ValueError("无效的场次编号。")
    folder = Path(project).resolve() / "data" / "customers" / customer / "ac_races"
    db = folder / "ac" / "opponent_laps.db"
    if db.resolve() != db:
        raise ValueError("对手比赛数据库不能使用重定向的路径。")
    return folder, db


def _open(db):
    db.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(db, timeout=5)
    try:
        con.executescript("""
            CREATE TABLE IF NOT EXISTS opponents(
                stamp TEXT, race INTEGER, car_id INTEGER, lap_number INTEGER,
                driver_name TEXT, car_model TEXT, track_name TEXT, lap_time REAL,
                created_at TEXT, validity TEXT, channels TEXT, points BLOB,
                PRIMARY KEY(stamp, race, car_id, lap_number));
            CREATE TABLE IF NOT EXISTS sources(
                stamp TEXT, race INTEGER, fingerprint TEXT, PRIMARY KEY(stamp, race));
            CREATE TABLE IF NOT EXISTS live_opponents(
                stamp TEXT, race INTEGER, car_id INTEGER, lap_number INTEGER,
                PRIMARY KEY(stamp, race, car_id, lap_number));
            CREATE TABLE IF NOT EXISTS opponent_details(
                stamp TEXT, race INTEGER, car_id INTEGER, lap_number INTEGER, details TEXT,
                PRIMARY KEY(stamp, race, car_id, lap_number));
            CREATE TABLE IF NOT EXISTS race_car_models(
                stamp TEXT, race INTEGER, car_id INTEGER, model TEXT NOT NULL,
                PRIMARY KEY(stamp, race, car_id));
            CREATE TABLE IF NOT EXISTS player_review(
                stamp TEXT, race INTEGER, lap_number INTEGER, car_model TEXT, track_name TEXT,
                lap_time REAL, created_at TEXT, validity TEXT, channels TEXT, points BLOB,
                details TEXT, live INTEGER NOT NULL, PRIMARY KEY(stamp, race, lap_number));
        """)
        return con
    except BaseException:
        con.close()
        raise


def _pack(stamp, number, lap):
    points = lap["points"]
    blob = zlib.compress(json.dumps(points, separators=(",", ":"), allow_nan=False).encode(), 1) if points else b""
    return (stamp, number, lap["car_id"], lap["lap_number"], lap["driver_name"], lap["car_model"],
            lap["track_name"], lap["lap_time"], lap["created_at"], lap["validity"],
            ",".join(lap["channels"]), blob, json.dumps(lap.get("details", {}), ensure_ascii=False))


def _insert(con, packed):
    for row in packed:
        if row[2] == 0:
            _store_player(con, row, live=False)
            continue
        con.execute("INSERT OR IGNORE INTO opponents VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", row[:-1])
        con.execute("""INSERT OR IGNORE INTO opponent_details
                       SELECT stamp,race,car_id,lap_number,? FROM opponents
                       WHERE stamp=? AND race=? AND car_id=? AND lap_number=? AND lap_time IS ?""",
                    (row[-1], *row[:4], row[7]))


def _store_player(con, row, *, live):
    # Only live evidence may supersede a cached raw-log reconstruction.
    values = (*row[:2], row[3], *row[5:], int(live))
    if live:
        con.execute("DELETE FROM player_review WHERE stamp=? AND race=? AND lap_number=? AND live=0", values[:3])
    con.execute("INSERT OR IGNORE INTO player_review VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", values)


def save_opponent_laps(project, customer_id, stamp, race_number, laps):
    _, db = _scope(project, customer_id, stamp, race_number)
    with closing(_open(db)) as con, con:
        for lap in laps:
            row = _pack(stamp, race_number, lap)
            if lap["car_id"] == 0:
                _store_player(con, row, live=True)
                continue
            claimed = con.execute("INSERT OR IGNORE INTO live_opponents VALUES(?,?,?,?)", row[:4])
            if claimed.rowcount:
                con.execute("INSERT OR REPLACE INTO opponents VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", row[:-1])
                con.execute("INSERT OR REPLACE INTO opponent_details VALUES(?,?,?,?,?)", (*row[:4], row[-1]))


def _read_summary(path, customer, stamp):
    if path.resolve() != path or not path.is_file():
        return None
    doc = json.loads(path.read_text(encoding="utf-8"))
    if doc.get("version") != 1 or doc.get("customer_id") != customer or doc.get("session_id") != stamp:
        raise ValueError("比赛摘要与当前客户或电台不匹配。")
    return doc


def _raw_source(project, doc, race):
    stamp = doc["session_id"]
    filename = f"csp_{stamp}.jsonl"
    raw = project / doc.get("logs", {}).get("csp", "")
    if (raw.name == filename and raw.parent.name == "测试结果" and raw.is_relative_to(project)
            and raw.resolve() == raw and raw.is_file()):
        return raw
    exports = project / "logs" / "AI多车竞赛"
    for folder in sorted(exports.glob(stamp + "_*"), reverse=True):
        raw = folder / filename
        if raw.resolve() != raw or not raw.is_file():
            continue
        path = folder / "比赛摘要.json"
        try:
            proof = _read_summary(path, doc["customer_id"], stamp)
        except (OSError, ValueError):
            continue
        if proof and any(r["number"] == race["number"] and r.get("started_at") == race["started_at"]
                         and r.get("track_id") == race["track_id"] for r in proof["races"]):
            return raw
    return None


def _read_raw(raw, race, races, stamp):
    """Match the archival start exactly; end at session/restart, after every finisher."""
    start = race["started_at"]
    other_starts = {r["started_at"] for r in races if r["number"] != race["number"]}
    collector = OpponentCollector(include_player=True)
    active = False
    index = last_sequence = last_clock = None
    with raw.open("rb") as stream:
        for line in stream:
            if not line.endswith(b"\n"):
                continue
            try:
                frame = json.loads(line)
            except (UnicodeError, ValueError):
                collector.reset()
                continue
            if not isinstance(frame, dict):
                continue
            at = frame.get("received_at")
            session = frame.get("session") or {}
            if not active:
                if at != start:
                    continue
                active, index = True, session.get("index")
            elif at in other_starts:
                break
            if session.get("replay") is True or session.get("menu"):
                collector.reset()
                continue
            if session.get("paused"):
                continue
            seq, clock = frame.get("sequence"), frame.get("sim_ms")
            if (frame.get("source") != "csp" or frame.get("schema_version") != 3
                    or session.get("online") is not False or session.get("replay") is not False
                    or session.get("track_id") != race["track_id"] or session.get("index") != index
                    or session.get("started") is not True or session.get("type") != 3
                    or (_number(seq) and _number(last_sequence) and seq < last_sequence)
                    or (_number(clock) and _number(last_clock) and clock < last_clock)):
                break
            last_sequence, last_clock = seq, clock
            for lap in collector.observe(frame["cars"], race["track_id"], at, session,
                                         (frame.get("probe") or {}).get("version")):
                yield _pack(stamp, race["number"], lap)


def _prepare(project, customer, stamp, number):
    folder, db = _scope(project, customer, stamp, number)
    doc = _read_summary(folder / (stamp + ".json"), customer, stamp)
    race = next((r for r in doc["races"] if r["number"] == number), None) if doc else None
    if race is None:
        raise ValueError("当前客户没有这场比赛。")
    project = Path(project).resolve()
    # The live receiver already saved these laps. Legacy archives are indexed on first access.
    if race.get("opponents_version") == OPPONENTS_VERSION and db.is_file():
        with closing(_open(db)) as con:
            saved = con.execute("""SELECT 1 FROM opponents WHERE stamp=? AND race=?
                                   UNION ALL SELECT 1 FROM player_review WHERE stamp=? AND race=? LIMIT 1""",
                                (stamp, number, stamp, number)).fetchone()
            if saved:
                return db
    raw = _raw_source(project, doc, race)
    if raw is None:
        return db
    info = raw.stat()
    fingerprint = json.dumps([5, str(raw.relative_to(project)), info.st_size, info.st_mtime_ns, race["started_at"]])
    with closing(_open(db)) as con:
        existing = con.execute("SELECT fingerprint FROM sources WHERE stamp=? AND race=?",
                               (stamp, number)).fetchone()
        if existing == (fingerprint,):
            return db
        # Complete parsing outside the write transaction so a live race can keep saving.
        packed = list(_read_raw(raw, race, doc["races"], stamp))
        with con:
            con.execute("BEGIN IMMEDIATE")
            latest = raw.stat()
            if (latest.st_size, latest.st_mtime_ns) != (info.st_size, info.st_mtime_ns):
                return db
            # A corrected source can retract a lap or replace speed-only samples with controls.
            # Keep any live laps committed before/during parsing and every other race.
            con.execute("""DELETE FROM opponents WHERE stamp=? AND race=?
                           AND (car_id, lap_number) NOT IN
                               (SELECT car_id, lap_number FROM live_opponents WHERE stamp=? AND race=?)""",
                        (stamp, number, stamp, number))
            con.execute("""DELETE FROM opponent_details WHERE stamp=? AND race=?
                           AND (car_id, lap_number) NOT IN
                               (SELECT car_id, lap_number FROM live_opponents WHERE stamp=? AND race=?)""",
                        (stamp, number, stamp, number))
            con.execute("DELETE FROM player_review WHERE stamp=? AND race=? AND live=0", (stamp, number))
            _insert(con, packed)
            con.execute("INSERT OR REPLACE INTO sources VALUES(?,?,?)", (stamp, number, fingerprint))
    return db


def _select(project, customer, stamp, number, driver=None, lap=None):
    db = _prepare(project, customer, stamp, number)
    if not db.is_file():
        return []
    columns = "car_id,lap_number,driver_name,car_model,track_name,lap_time,created_at,validity,channels"
    where, args = "stamp=? AND race=?", [stamp, number]
    if driver is not None:
        columns += ",points"
        where += " AND car_id=? AND lap_number=?"
        args.extend([driver, lap])
    with closing(_open(db)) as con:
        con.row_factory = sqlite3.Row
        rows = con.execute(f"SELECT {columns} FROM opponents WHERE {where} ORDER BY car_id,lap_number", args)
        details = {(slot, lap_no): json.loads(payload) for slot, lap_no, payload in con.execute(
            f"SELECT car_id,lap_number,details FROM opponent_details WHERE {where}", args)}
        models = dict(con.execute("SELECT car_id,model FROM race_car_models WHERE stamp=? AND race=?", (stamp, number)))
        result = []
        for item in rows:
            row = dict(item)
            row.update(session_id=f"{stamp}/{number}", surface="unknown",
                       channels=tuple(filter(None, row["channels"].split(","))),
                       details=details.get((row["car_id"], row["lap_number"]), {}))
            if not row["car_model"]:
                row["car_model"] = models.get(row["car_id"], "")
                if row["car_model"]:
                    row["car_model_source"] = "race_out"
            if "points" in row:
                row["points"] = _unpack_points(row["points"], row["channels"])
            result.append(row)
    return result


def _unpack_points(blob, channels):
    samples = json.loads(zlib.decompress(blob)) if blob else []
    keep = [i for i, key in enumerate(FIELDS) if i < 2 or key in channels]
    return [{FIELDS[i]: sample[i] for i in keep} for sample in samples]


def _player_rows(project, customer_id, session_id, race_number, lap_number=None):
    db = _prepare(project, customer_id, session_id, race_number)
    if not db.is_file():
        return []
    columns = "lap_number,car_model,track_name,lap_time,created_at,validity,channels,details"
    where, args = "stamp=? AND race=?", [session_id, race_number]
    if lap_number is not None:
        columns += ",points"
        where += " AND lap_number=?"
        args.append(lap_number)
    with closing(_open(db)) as con:
        con.row_factory = sqlite3.Row
        rows = []
        for record in con.execute(f"SELECT {columns} FROM player_review WHERE {where} ORDER BY lap_number", args):
            row = dict(record)
            row.update(car_id=0, driver_name="自己", session_id=f"{session_id}/{race_number}", surface="unknown",
                       channels=tuple(filter(None, row["channels"].split(","))), details=json.loads(row["details"]))
            if "points" in row:
                row["points"] = _unpack_points(row["points"], row["channels"])
            rows.append(row)
    return rows


def list_player_laps(project, customer_id, session_id, race_number):
    return _player_rows(project, customer_id, session_id, race_number)


def get_player_lap(project, customer_id, session_id, race_number, lap_number):
    if type(lap_number) is not int or lap_number <= 0:
        raise ValueError("无效的比赛圈号。")
    return next(iter(_player_rows(project, customer_id, session_id, race_number, lap_number)), None)


def _match_result_models(outcome, race, laps):
    """Match a game result to this archive using each driver's recorded lap times."""
    if not race.get("finished") or outcome.get("track") != race["track_id"]:
        return {}
    players = outcome.get("players") or []
    models = {slot: player.get("car") for slot, player in enumerate(players)}
    if len(models) < 2 or any(not isinstance(name, str) or not name for name in models.values()):
        return {}
    times = {(0, lap["lap"]): lap["ms"] for lap in race.get("lap_times", [])}
    times.update(((lap["car_id"], lap["lap_number"]), round(lap["lap_time"] * 1000))
                 for lap in laps if lap["lap_time"] is not None)
    matches = []
    for session in outcome.get("sessions", []):
        if session.get("type") != 3 or session.get("lapsCount") != race.get("laps"):
            continue
        official = {(lap["car"], lap["lap"] + 1): lap["time"] for lap in session.get("laps", [])}
        if (len(official) < 2 * len(models)
                or any(sum(car_id == slot for car_id, _ in official) < 2 for slot in models)
                or {slot for slot, _ in official} != models.keys()
                or any(times.get(key) != value for key, value in official.items())):
            continue
        matches.append(models)
    return matches[0] if len(matches) == 1 else {}


def list_opponent_laps(project, customer_id, session_id, race_number):
    rows = _select(project, customer_id, session_id, race_number)
    if rows and any(not row["car_model"] for row in rows):
        folder, db = _scope(project, customer_id, session_id, race_number)
        path = Path.home() / "Documents" / "Assetto Corsa" / "out" / "race_out.json"
        try:
            doc = _read_summary(folder / (session_id + ".json"), customer_id, session_id)
            race = next(row for row in doc["races"] if row["number"] == race_number)
            outcome = json.loads(path.read_text(encoding="utf-8-sig"))
            models = _match_result_models(outcome, race, rows)
        except (OSError, ValueError, KeyError, TypeError, AttributeError, StopIteration):
            models = {}
        if models:
            with closing(_open(db)) as con, con:
                con.executemany("INSERT OR IGNORE INTO race_car_models VALUES(?,?,?,?)",
                                ((session_id, race_number, slot, model) for slot, model in models.items()))
            for row in rows:
                if not row["car_model"] and row["car_id"] in models:
                    row["car_model"] = models[row["car_id"]]
                    row["car_model_source"] = "race_out"
    return rows


def get_opponent_lap(project, customer_id, session_id, race_number, car_id, lap_number):
    if type(car_id) is not int or car_id <= 0 or type(lap_number) is not int or lap_number <= 0:
        raise ValueError("无效的对手或圈号。")
    return next(iter(_select(project, customer_id, session_id, race_number, car_id, lap_number)), None)
