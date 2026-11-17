# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
"""Read and align saved laps for the desktop charts."""
from pathlib import Path

import numpy as np

from alignment import SIGNALS, _normalise_points
from lap_records import LapRecordService
from local_telemetry_csv import CHANNELS, decode_local_csv
from reference_library import ExternalReferenceLibrary, _parse_points
from surface_policy import KNOWN_SURFACES, surface_for_lap, surface_for_reference


SURFACE_LABELS = {"dry": "干地", "wet": "湿地", "unknown": "未知路面"}
CHANNEL_LABELS = {
    "speed": ("速度", "km/h"),
    "throttle": ("油门", "%"),
    "brake": ("刹车", "%"),
    "steering": ("方向盘转角", "°"),
}
GRID = np.linspace(0.0, 1.0, 1001)


def _group(lap):
    return lap["track_name"], lap["car_model"], surface_for_lap(lap)


def _csv_points(service, lap):
    try:
        best = service._existing_best({**lap, "surface": surface_for_lap(lap)})
    except (OSError, ValueError):
        best = None
    try:
        folder = service._path("exports/laps")
        candidates = sorted(folder.glob(f"lap_{lap['id']}_*.csv"))
    except (OSError, ValueError):
        candidates = []
    if best:
        candidates.insert(0, Path(best["csv"]))
    for path in candidates:
        try:
            content, _ = service._read_complete_export(path)
            body, record = decode_local_csv(content)
            if (record.get("customer_id") != service.customer_id
                    or record.get("game_id") != service.game_id
                    or record.get("source_lap_id") != lap["id"]
                    or record["lap_time"] != lap["lap_time"]
                    or (record["track_name"], record["car_model"],
                        record["conditions"]["surface"]) != _group(lap)):
                continue
            return _parse_points(body, {**record, "delimiter": ",",
                                        "columns": {name: name for name in CHANNELS}})
        except (OSError, ValueError):
            continue  # A missing or unusable export leaves the original record available.
    return None


def _curve(service, lap, title):
    title = f"{title} · #{lap['id']}"
    if lap.get("source_kind") == "external":
        points = lap.get("review_points", lap.get("points"))
        origin = "导入参考库"
    else:
        points = _csv_points(service, lap)
        origin = "完整遥测 CSV"
        if points is None:
            saved = lap if "points" in lap else service.storage.get_lap(lap["id"])
            points = saved and saved["points"]
            origin = "历史库原始采样"
    try:
        if not points:
            raise ValueError("没有原始采样")
        frame = _normalise_points(points)
        position = frame["distance_pct"].to_numpy()
        values = {name: np.interp(GRID, position, frame[name], left=np.nan, right=np.nan)
                  for name in SIGNALS}
        for gap in np.flatnonzero(np.diff(position) > 0.02 + 1e-8):
            first = np.searchsorted(GRID, position[gap], side="right")
            last = np.searchsorted(GRID, position[gap + 1])
            for series in values.values():
                series[first:last] = np.nan
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{title} 缺少可绘制的完整遥测。请选择另一圈或重新记录。") from exc
    values["throttle"] *= 100
    values["brake"] *= 100
    values["steering"] = np.rad2deg(values["steering"])
    return {"title": title, "origin": origin, "lap_time": lap["lap_time"],
            "surface": surface_for_reference(lap), "values": values}


def _compare_laps(service, current, reference, *, selected=False):
    track, car, surface = _group(current)
    if (current.get("game_id") != service.game_id
            or (reference.get("game_id"), reference["track_name"], reference["car_model"])
            != (service.game_id, track, car)):
        raise ValueError("对比曲线要求游戏、车型和完整赛道布局一致。")
    current_title = "圈 A" if selected else "个人最佳圈"
    reference_title = "圈 B" if selected else reference.get("source_name", "个人参考圈")
    current_curve = _curve(service, current, current_title)
    reference_curve = _curve(service, reference, reference_title)
    notes = []
    if surface not in KNOWN_SURFACES or reference_curve["surface"] != surface:
        notes.append("两圈的路面不同或未知，仅供本次复盘。" if selected
                     else "手动参考的路面与个人最佳不同或未知。")
    if reference.get("status") == "review_only":
        notes.append("此导入圈仅用于离线复盘。")
    return {"track": track, "car": car, "current": current_curve, "reference": reference_curve,
            "notes": notes}


def load_selected_lap_curves(storage, customer_id, lap_ids):
    """Compare the two selected personal records in the supplied display order."""
    first, second = lap_ids
    if first == second:
        raise ValueError("请选择两个不同的历史圈。")
    service = LapRecordService(storage, customer_id)
    laps = {lap["id"]: lap for lap in storage.list_laps() if lap["id"] in lap_ids}
    if first not in laps or second not in laps:
        raise ValueError("选中的历史圈已不可用，请刷新历史后重新选择。")
    return _compare_laps(service, laps[first], laps[second], selected=True)


def load_lap_curves(storage, customer_id, group, reference_id=None):
    """Use the same automatic reference selection as offline reviews."""
    track, car, surface = group
    if surface not in KNOWN_SURFACES:
        raise ValueError("请选择已标记为干地或湿地的一组个人成绩。")
    service = LapRecordService(storage, customer_id)
    choices = (lap for lap in storage.list_laps() if _group(lap) == group)
    current = min(choices, key=lambda lap: (lap["lap_time"], lap["id"]), default=None)
    if current is None:
        raise ValueError("当前客户在此车型、赛道布局及路面下没有已保存的完整圈。")
    if reference_id is None:
        reference = storage.find_surface_coaching_reference(track, car, surface, exclude_lap_id=current["id"])
    elif isinstance(reference_id, str) and reference_id.startswith("external:"):
        reference = ExternalReferenceLibrary(storage.db_path, game_id=storage.game_id).get_reference(reference_id)
    else:
        try:
            number = int(reference_id)
        except (TypeError, ValueError) as exc:
            raise ValueError("参考圈 ID 应为个人圈正整数或 external:N。") from exc
        if number < 1:
            raise ValueError("参考圈 ID 应为个人圈正整数或 external:N。")
        if number == current["id"]:
            raise ValueError("请选择另一圈作为参考，不能与个人最佳圈自身比较。")
        reference = storage.get_lap(number)
    if reference is None:
        raise ValueError("没有另一圈匹配的完整参考。请再跑一圈，或手动填写已保存的参考圈 ID。")
    return _compare_laps(service, current, reference)
