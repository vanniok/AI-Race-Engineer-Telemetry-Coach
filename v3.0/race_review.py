# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
"""Desktop bridge for customer-owned AC race laps and the shared review tools."""

from functools import cached_property
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
import math
import re

from storage import TelemetryStorage
from runtime_paths import app_root


RACE_ID = r"([0-9]{8}_[0-9]{6})/([1-9][0-9]*)"
OPPONENT_ID = rf"ai:{RACE_ID}:([1-9][0-9]*):([1-9][0-9]*)"
PLAYER_ID = rf"own:{RACE_ID}:([1-9][0-9]*)"


def _review_validity(lap):
    wheels_out = lap.get("details", {}).get("max_wheels_out")
    if wheels_out == 4:
        return "invalid"
    return lap.get("validity", "unknown")


class RaceReview:
    def __init__(self, project, customer_id, nickname):
        if not isinstance(customer_id, str) or not re.fullmatch(r"[0-9a-f]{32}", customer_id):
            raise ValueError("客户编号无效。")
        self.customer_id = customer_id
        self.nickname = nickname
        self.project = project
        self._model_names = {}
        self.path = project / "data" / "customers" / customer_id / "ac_races" / "ac" / "race_laps.db"
        if self.path.resolve() != self.path.absolute():
            raise ValueError("客户比赛数据库不能通过链接访问。")

    @cached_property
    def storage(self):
        storage = TelemetryStorage(self.path, game_id="ac")
        storage._customer_id = self.customer_id
        return storage

    def save(self, lap):
        self.storage.save_lap(**lap)

    @cached_property
    def records(self):
        from lap_records import LapRecordService
        return LapRecordService(self.storage, self.customer_id)

    def _check(self, expected_customer_id, expected_game_id):
        if (expected_customer_id, expected_game_id) != (self.customer_id, "ac"):
            raise ValueError("客户或游戏已切换，请重新打开比赛历史。")

    def get_history(self, **expected):
        self._check(**expected)
        if self.path.is_file():
            history = self.records.history()
        else:
            history = dict(customer_id=self.customer_id, game_id="ac", customer_nickname=self.nickname,
                           data_directory=str(self.path.parent), laps=[], bests=[], reports=[])
        saved = {(lap["session_id"], lap["lap_number"]): lap for lap in history["laps"]}
        for lap in history["laps"]:
            lap.update(channels=("speed", "throttle", "brake", "steering"), validity="valid", has_curve=True)
        folder = self.path.parent.parent
        for path in sorted(folder.glob("*.json")):
            if not re.fullmatch(r"[0-9]{8}_[0-9]{6}", path.stem):
                continue
            doc = self._opponents._read_summary(path, self.customer_id, path.stem)
            for race in (doc or {}).get("races", []):
                if not race.get("lap_times") and not race.get("laps"):
                    continue
                for lap in self._player_rows(path.stem, race):
                    key = (lap["session_id"], lap["lap_number"])
                    if key in saved:
                        stored = saved[key]
                        stored["details"] = lap["details"]
                        if lap["validity"] == "invalid":
                            stored["validity"] = "invalid"
                    else:
                        history["laps"].append(lap)
        for lap in history["laps"]:
            lap["validity"] = _review_validity(lap)
        for lap in history["bests"]:
            lap["details"] = saved[lap["session_id"], lap["lap_number"]].get("details", {})
        def race_order(lap):
            stamp, _, number = lap["session_id"].partition("/")
            return stamp, int(number) if number.isdecimal() else 0, lap["lap_number"]
        history["laps"].sort(key=race_order)
        return dict(history, customer_nickname=self.nickname)

    def _player_rows(self, stamp, race, *, selected=None):
        number = race["number"]
        race_id = f"{stamp}/{number}"
        if selected is None:
            observed = self._opponents.list_player_laps(self.project, self.customer_id, stamp, number)
        else:
            row = self._opponents.get_player_lap(self.project, self.customer_id, stamp, number, selected)
            observed = [row] if row else []
        by_number = {row["lap_number"]: row for row in observed}
        timings = {row["lap"]: row for row in race.get("lap_times", [])}
        for lap_number in sorted(timings.keys() | by_number.keys()):
            if selected is not None and lap_number != selected:
                continue
            timing = timings.get(lap_number, {})
            row = by_number.get(lap_number, {})
            duration = timing.get("ms")
            if type(duration) in (int, float) and math.isfinite(duration) and duration > 0:
                if row.get("lap_time") is not None and round(row["lap_time"] * 1000) != round(duration):
                    row = {}  # An inconsistent trace cannot describe this official time.
                seconds = duration / 1000
            else:
                seconds = row.get("lap_time")
            yield dict(row, id=f"own:{race_id}:{lap_number}", session_id=race_id,
                       track_name=race.get("track_id") or "", car_model=row.get("car_model") or race.get("car_model") or "",
                       lap_number=lap_number, lap_time=seconds, created_at=row.get("created_at", ""),
                       channels=row.get("channels", ()), has_curve="speed" in row.get("channels", ()),
                       details={**(timing.get("details") or {}), **row.get("details", {})},
                       validity=row.get("validity", "unknown"), surface="unknown")

    def _load_v2_module(self, name):
        path = app_root() / "V2.0_多车独立验证" / (name + ".py")
        spec = spec_from_file_location(name, path)
        module = module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    @cached_property
    def _opponents(self):
        return self._load_v2_module("race_opponents")

    @cached_property
    def _ac_root(self):
        try:
            locations = self._load_v2_module("probe_setup").game_locations()
            return next((path for path in locations if (path / "acs.exe").is_file()), None)
        except OSError:
            return None

    def model_name(self, model, supplied="", *, display_name=None):
        alias = display_name(model) if model and display_name else None
        if alias and alias != model:
            return alias
        if supplied:
            return supplied
        if not model:
            return "车型未采集"
        if model not in self._model_names:
            label = model
            if re.fullmatch(r"[A-Za-z0-9_-]+", model) and self._ac_root is not None:
                import json
                file = self._ac_root / "content" / "cars" / model / "ui" / "ui_car.json"
                try:
                    name = json.loads(file.read_text(encoding="utf-8-sig"), strict=False).get("name")
                    if isinstance(name, str) and name.strip():
                        label = name.strip()
                except (OSError, ValueError, AttributeError):
                    pass
            self._model_names[model] = label
        return self._model_names[model]

    def get_opponent_history(self, race_id, **expected):
        """Read one owned race on demand. Player records and personal bests stay separate."""
        self._check(**expected)
        match = re.fullmatch(RACE_ID, race_id) if isinstance(race_id, str) else None
        if not match:
            raise ValueError("请先选择一场 AI 比赛。")
        session, number = match.groups()
        laps = self._opponents.list_opponent_laps(self.project, self.customer_id, session, int(number))
        return [dict(lap, id=f"ai:{race_id}:{lap['car_id']}:{lap['lap_number']}",
                     driver_id=lap["car_id"], has_curve="speed" in lap["channels"],
                     validity=_review_validity(lap)) for lap in laps]

    def export_lap(self, number, **expected):
        self._check(**expected)
        return self.records.export_lap(number)

    def classify_lap_surface(self, number, surface, **expected):
        self._check(**expected)
        return self.storage.classify_lap_surface(number, surface)

    def get_lap_curves(self, group=None, reference_id=None, *, selected_lap_ids=None, **expected):
        from telemetry_curves import load_lap_curves, load_selected_lap_curves
        self._check(**expected)
        if selected_lap_ids is not None:
            selected_lap_ids = tuple(selected_lap_ids)
            if any(isinstance(number, str) for number in selected_lap_ids):
                return self._compare_race_drivers(selected_lap_ids)
            return load_selected_lap_curves(self.storage, self.customer_id, selected_lap_ids)
        return load_lap_curves(self.storage, self.customer_id, group, reference_id)

    def _compare_race_drivers(self, ids):
        import numpy as np
        from telemetry_curves import CHANNEL_LABELS, _curve

        if len(ids) != 2 or ids[0] == ids[1]:
            raise ValueError("请选择两个不同的比赛圈。")
        laps = []
        for identifier in ids:
            if type(identifier) is int and identifier > 0:
                lap = self.storage.get_lap(identifier) if self.path.is_file() else None
            elif match := re.fullmatch(PLAYER_ID, str(identifier)):
                stamp, race, lap_no = match.groups()
                folder = self.path.parent.parent
                doc = self._opponents._read_summary(folder / (stamp + ".json"), self.customer_id, stamp)
                entry = next((r for r in (doc or {}).get("races", []) if r["number"] == int(race)), None)
                lap = next(self._player_rows(stamp, entry, selected=int(lap_no)), None) if entry else None
            else:
                match = re.fullmatch(OPPONENT_ID, str(identifier))
                if not match:
                    raise ValueError("比赛圈编号无效。")
                session, race, driver, lap_no = match.groups()
                lap = self._opponents.get_opponent_lap(self.project, self.customer_id, session,
                                                       int(race), int(driver), int(lap_no))
            if not lap:
                raise ValueError("此圈不在当前客户的比赛记录中，请刷新后重新选择。")
            laps.append(lap)
        left, right = laps
        if left["track_name"] != right["track_name"]:
            raise ValueError("请选择同一赛道布局的两个圈。")
        if any(lap.get("car_id", 0) > 0 for lap in laps) and left["session_id"] != right["session_id"]:
            raise ValueError("与对手对比时，请选择同一场比赛、同一赛道布局的两个圈。")

        curves, notes, drivers, models = [], [], [], []
        titles, display_models = [], []
        for lap in laps:
            opponent = lap.get("car_id", 0) > 0
            driver = lap["driver_name"] if opponent else "自己"
            if opponent and driver != f"AI #{lap['car_id']}":
                driver = f"{driver}（AI #{lap['car_id']}）"
            display_model = self.model_name(lap["car_model"], lap.get("details", {}).get("car_display_name"))
            display_models.append(display_model)
            title = f"{driver} · {display_model} · 第 {lap['lap_number']} 圈"
            titles.append(title)
            drivers.append(driver)
            models.append(lap.get("car_model") or "")
        delta = ""
        if all(lap["lap_time"] is not None for lap in laps):
            difference = round(left["lap_time"] * 1000) - round(right["lap_time"] * 1000)
            delta = (f"圈 {'A' if difference < 0 else 'B'} 快 {abs(difference) / 1000:.3f} 秒。"
                     if difference else "两圈用时相同。")
        missing_speed = [letter for letter, lap in zip("AB", laps) if "channels" in lap and "speed" not in lap["channels"]]
        if missing_speed:
            lines = [f"圈 {letter}　{title}　{_format_race_time(lap['lap_time'])}"
                     for letter, title, lap in zip("AB", titles, laps)]
            lines += [delta or "缺少官方圈时，无法计算圈时差。",
                      "以下记录缺少整圈速度曲线：" + "、".join(missing_speed)]
            return dict(timing_only=True, summary="\n".join(lines))
        for lap, title, driver, model_name in zip(laps, titles, drivers, display_models):
            if "channels" in lap:
                curves.append(_sampled_race_curve(lap, title, driver))
                if lap["validity"] == "unknown":
                    notes.append(f"{title}的有效性未获游戏确认。")
                elif lap["validity"] == "invalid":
                    notes.append(f"{title}为无效圈。")
                missing = [label for name, (label, _) in CHANNEL_LABELS.items() if name not in lap["channels"]]
                if missing:
                    notes.append(f"{title}缺少{'、'.join(missing)}曲线。")
            else:
                curves.append(_curve(self.records, lap, title))
            curves[-1].update(driver=driver, lap_number=lap["lap_number"],
                              car_model=lap["car_model"], car_display_name=model_name)
        if len(set(models)) > 1 and all(models):
            notes.append("两圈使用的车型不同。")
        common = [label for name, (label, _) in CHANNEL_LABELS.items()
                  if np.any(np.isfinite(curves[0]["values"][name]) & np.isfinite(curves[1]["values"][name]))]
        notes.insert(0, "双方共有曲线：" + ("、".join(common) if common else "无重叠采样"))
        if delta:
            notes.append(delta)
        return dict(track=left["track_name"], car=left["car_model"], car_models=tuple(dict.fromkeys(models)),
                    current=curves[0], reference=curves[1], driver_titles=drivers, notes=notes)


def _format_race_time(seconds):
    if seconds is None:
        return "无官方圈时"
    minutes, ms = divmod(round(seconds * 1000), 60000)
    return f"{minutes}:{ms / 1000:06.3f}"


def _sampled_race_curve(lap, title, driver):
    import numpy as np
    import pandas as pd
    from telemetry_curves import CHANNEL_LABELS, GRID

    points = lap.get("points") or []
    if len(points) < 2 or "speed" not in lap["channels"]:
        raise ValueError(f"{title}只有圈时，缺少可对比的连续速度采样。")
    frame = pd.DataFrame(points).groupby("distance_pct", sort=True).mean(numeric_only=True)
    position = frame.index.to_numpy(dtype=float)
    if len(position) < 2 or not np.isfinite(position).all() or position[0] < 0 or position[-1] > 1:
        raise ValueError(f"{title}缺少有效的位置采样。")
    values = {}
    available = []
    for signal, (label, _) in CHANNEL_LABELS.items():
        result = np.full_like(GRID, np.nan)
        if signal in lap["channels"] and signal in frame:
            samples = frame[signal].to_numpy(dtype=float)
            result = np.interp(GRID, position, samples, left=np.nan, right=np.nan)
            for gap in np.flatnonzero(np.diff(position) > 0.02 + 1e-8):
                result[(GRID > position[gap]) & (GRID < position[gap + 1])] = np.nan
            if signal in ("brake", "throttle"):
                result *= 100
            elif signal == "steering":
                result = np.rad2deg(result)
            if np.any(np.isfinite(result)):
                available.append(label)
        values[signal] = result
    if not np.isfinite(values["speed"]).any():
        raise ValueError(f"{title}缺少可绘制的速度采样。")
    return dict(title=title, origin=("自己实际采样 · " if driver == "自己" else "对手实际采样 · ") + "、".join(available),
                values=values, surface=lap.get("surface", "unknown"), lap_time=lap["lap_time"])
