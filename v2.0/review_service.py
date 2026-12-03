# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
# Modified for the AC-only V2.0 release.
"""Whole-lap reviews on a bounded worker; no SDK, network, or audio dependency."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import logging
import os
from pathlib import Path
import queue
import threading
from typing import Any
import uuid

from storage import TelemetryStorage
from surface_policy import KNOWN_SURFACES, same_known_surface, surface_for_lap, surface_for_reference

from runtime_paths import app_root

logger = logging.getLogger(__name__)

PROJECT_DIR = app_root()
_SURFACE_LABELS = {"dry": "干地", "wet": "湿地", "unknown": "未知"}


def _project_path(value: str | Path) -> Path:
    value = Path(value)
    lexical = Path(os.path.abspath(value if value.is_absolute() else PROJECT_DIR / value))
    if not lexical.is_relative_to(PROJECT_DIR):
        raise ValueError("复盘路径必须位于项目目录内。")
    resolved = lexical.resolve()
    if not resolved.is_relative_to(PROJECT_DIR):
        raise ValueError("复盘路径必须位于项目目录内。")
    return resolved


def make_review(current: dict[str, Any], reference: dict[str, Any]) -> dict[str, Any]:
    """Compare a completed lap with the exact raw reference pinned for that lap."""
    from corner_review import review_lap
    if current.get("game_id", "ac") != reference.get("game_id", "ac"):
        raise ValueError("复盘需要完全相同的游戏，不能跨游戏比较。")
    if (current["track_name"], current["car_model"]) != (reference["track_name"], reference["car_model"]):
        raise ValueError("复盘需要完全相同的赛道配置和车型。")
    points = reference.get("review_points", reference.get("points"))
    if not points:
        raise ValueError("参考圈缺少原始完整遥测，无法按弯道复盘。")
    report = review_lap(current["points"], points, corners=reference.get("corners") or None,
                        track_length_m=current.get("track_length_m") or reference.get("track_length_m"))
    report["created_at"] = datetime.now(timezone.utc).isoformat()
    report["current"] = {key: value for key, value in current.items()
                         if key not in ("points", "profile", "review_points")}
    report["current"]["lap_id"] = current.get("id")
    report["current"].setdefault("game_id", "ac")
    current_surface = report["current"]["surface"] = surface_for_lap(current)
    report["reference"] = {key: value for key, value in reference.items()
                           if key not in ("points", "profile", "review_points")}
    report["reference"].setdefault("source_kind", "personal")
    report["reference"].setdefault("game_id", "ac")
    report["reference"].setdefault("source_name", "个人参考圈")
    reference_surface = report["reference"]["surface"] = surface_for_reference(reference)
    report["comparison"] = {"lap_delta_s": current["lap_time"] - reference["lap_time"],
                            "delta_sign": "当前圈减参考圈；正数表示当前圈更慢"}
    warnings = report.setdefault("warnings", [])
    if not same_known_surface(current_surface, reference_surface):
        warnings.append("双方干湿条件未确认一致，区段差异可能受到路面影响。")
    a, b = current.get("track_temp"), reference.get("track_temp")
    if a is None or b is None or abs(a - b) > 2:
        warnings.append("赛道温度未知或相差超过 2°C，比较置信度降低。")
    warnings.append("未自动核对燃油、轮胎、设置、风和物理版本；差异是相关性，不能直接认定驾驶原因。")
    if current.get("track_length_m") is None and reference.get("track_length_m") is None:
        warnings.append("赛道长度未知，位置差以全圈百分比表示，不换算米数。")
    return report


def review_saved_lap(storage: TelemetryStorage, lap_id: int,
                     reference_id: str | int | None = None) -> dict[str, Any]:
    current = storage.get_lap(lap_id)
    if current is None:
        raise ValueError(f"未找到个人圈 {lap_id}。")
    if reference_id is not None:
        try:
            number = int(reference_id)
        except (TypeError, ValueError) as exc:
            raise ValueError("参考圈 ID 应为个人圈整数。") from exc
        if number == lap_id:
            raise ValueError("不能将当前圈与它自身比较；请选择另一圈。")
        reference = storage.get_lap(number)
    else:
        surface = surface_for_lap(current)
        if surface not in KNOWN_SURFACES:
            raise ValueError("当前圈路面未知，请指定参考圈 ID 进行手动复盘。")
        reference = storage.find_surface_coaching_reference(
            current["track_name"], current["car_model"], surface, exclude_lap_id=lap_id)
    if reference is None:
        raise ValueError("没有另一圈匹配的完整个人圈，请再完成一圈或指定个人圈 ID。")
    return make_review(current, reference)


def _format_number(value: Any, suffix: str = "", *, signed: bool = False, precision: int = 3) -> str:
    if value is None:
        return "未识别"
    return (f"{value:+.{precision}f}" if signed else f"{value:.{precision}f}") + suffix


def _local_date(value: Any) -> str:
    if not value:
        return "未知"
    try:
        moment = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if moment.tzinfo is None:
            return str(value)
        return moment.astimezone(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S（北京时间）")
    except (ValueError, TypeError):
        return str(value)


def render_markdown(report: dict[str, Any]) -> str:
    current, reference = report["current"], report["reference"]
    # Escape user-supplied labels so imported names remain plain report text.
    def label(value: Any) -> str:
        return str(value).replace("|", "\\|").replace("\n", " ").replace("\r", " ")
    game = {"ac": "Assetto Corsa"}.get(current.get("game_id", "ac"), current.get("game_id"))
    current_surface = _SURFACE_LABELS[surface_for_lap(current)]
    reference_surface = _SURFACE_LABELS[surface_for_reference(reference)]
    lines = ["# 弯道复盘", "", f"游戏：{label(game)}  ", f"赛道：{label(current['track_name'])}  ",
             f"车型：{label(current['car_model'])}  ",
             f"本圈：{current['lap_time']:.3f} 秒（个人圈 ID {label(current.get('id', '本次'))}）  ",
             f"参考：{reference['lap_time']:.3f} 秒，{label(reference['source_name'])}，ID {label(reference.get('id'))}  ",
             f"参考日期：{label(_local_date(reference.get('recorded_at') or reference.get('created_at')))}  ",
             f"路面：本圈 {current_surface}，参考 {reference_surface}  ",
             f"赛道温度：本圈 {_format_number(current.get('track_temp'), '°C', precision=1)}，"
             f"参考 {_format_number(reference.get('track_temp'), '°C', precision=1)}  ",
             "参考状态：个人圈  ",
             f"全圈时差：{report['comparison']['lap_delta_s']:+.3f} 秒（当前减参考）", "",
             "## 按弯段比较", "", "自动弯段是遥测分段，并非赛道官方弯号。各段不一定覆盖全圈。", "",
             "| 弯段 | 范围 | 区段时差 | 最低速差 |", "| --- | --- | ---: | ---: |"]
    for corner in report["corners"]:
        metric = corner.get("metrics", {}).get("min_speed", {})
        lines.append(f"| {label(corner['name'])} | {corner['start_pct'] * 100:.2f}% → "
                     f"{corner['end_pct'] * 100:.2f}% | "
                     f"{_format_number(corner.get('loss_s'), ' s', signed=True)} | "
                     f"{_format_number(metric.get('delta_kmh'), ' km/h', signed=True, precision=1)} |")
    for corner in report["corners"]:
        lines.extend(["", f"### {label(corner['name'])}", ""])
        lines.extend(["| 指标 | 本圈 | 参考圈 | 差值 |", "| --- | ---: | ---: | ---: |"])
        for key, title in (("brake_start", "制动起点"), ("brake_release", "释放刹车"),
                           ("min_speed", "最低速度"), ("throttle_recovery", "持续恢复油门")):
            metric = corner.get("metrics", {}).get(key, {})
            if key == "min_speed":
                values = [_format_number((metric.get(which) or {}).get("speed_kmh"), " km/h", precision=1)
                          for which in ("current", "reference")]
                difference = _format_number(metric.get("delta_kmh"), " km/h", signed=True, precision=1)
                lines.append(f"| {title} | {values[0]} | {values[1]} | {difference} |")
                continue
            delta = metric.get("delta_m")
            difference = (_format_number(delta, " 米", signed=True, precision=1) if delta is not None else
                          _format_number(None if metric.get("delta_pct") is None else metric["delta_pct"] * 100,
                                         "% 全圈", signed=True))
            values = [_format_number(None if metric.get(which) is None else
                                     metric[which]["distance_pct"] * 100, "% 全圈")
                      for which in ("current", "reference")]
            lines.append(f"| {title} | {values[0]} | {values[1]} | {difference} |")
        lines.extend(["", "位置差正数表示本圈事件位置更靠后。"])
        for metric in corner.get("metrics", {}).values():
            if metric.get("note"):
                lines.append(f"- {label(metric['note'])}")
    lines.extend(["", "## 下一阶段关注", ""])
    if report.get("focus"):
        lines.extend(f"- {label(item['message'])}" for item in report["focus"])
    else:
        lines.append("没有达到阈值且可以明确描述的训练目标，继续记录完整圈。")
    lines.extend(["", "## 比较条件与限制", ""])
    lines.extend(f"- {label(item)}" for item in report.get("warnings", []))
    lines.extend(["", "来源、条件和各指标完整值见同名 JSON。", ""])
    return "\n".join(lines)


def write_review(report: dict[str, Any], output_dir: str | Path) -> tuple[Path, Path]:
    folder = _project_path(output_dir)
    folder.mkdir(parents=True, exist_ok=True)
    raw_id = report["current"].get("id")
    identifier = str(raw_id) if isinstance(raw_id, int) else "live"
    name = f"lap_{identifier}_{datetime.now(timezone.utc):%Y%m%dT%H%M%S%f}_{uuid.uuid4().hex[:6]}"
    json_path, markdown_path = folder / f"{name}.json", folder / f"{name}.md"
    payload = json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False)
    markdown = render_markdown(report)
    # Serialize before opening either file, so bad data cannot leave a partial report.
    json_path.write_text(payload + "\n", encoding="utf-8")
    markdown_path.write_text(markdown, encoding="utf-8")
    return json_path, markdown_path


class ReviewWorker:
    """At most two waiting whole laps; result queue holds only the newest report."""

    def __init__(self, output_dir: str | Path):
        self.output_dir = _project_path(output_dir)
        self._jobs: queue.Queue[Any] = queue.Queue(maxsize=2)
        self._results: queue.Queue[dict[str, Any]] = queue.Queue(maxsize=1)
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._accepting = True
        self.failed_count = 0
        self.dropped_count = 0
        self.completed_count = 0
        self._thread = threading.Thread(target=self._run, name="corner-review", daemon=True)
        self._thread.start()

    def submit(self, current: dict[str, Any], reference: dict[str, Any] | None) -> bool:
        # Ownership: completed lap and loaded reference snapshots are immutable
        # after admission. Do not copy up to 60k dictionaries on the polling thread.
        if reference is None or not reference.get("review_points", reference.get("points")):
            return False
        if not same_known_surface(surface_for_lap(current), surface_for_reference(reference)):
            return False
        with self._lock:
            if not self._accepting:
                return False
            try:
                self._jobs.put_nowait((current, reference))
            except queue.Full:
                self.dropped_count += 1
                logger.warning("复盘队列已满，跳过本圈复盘；原始圈记录继续。")
                return False
        return True

    def poll(self) -> dict[str, Any] | None:
        try:
            return self._results.get_nowait()
        except queue.Empty:
            return None

    def _run(self) -> None:
        while True:
            job = self._jobs.get()
            if job is None:
                self._jobs.task_done()
                return
            try:
                current, reference = job
                report = make_review(current, reference)
                paths = write_review(report, self.output_dir)
                report["files"] = [str(path) for path in paths]
                self.completed_count += 1
                logger.info("弯道复盘完成：Lap %s，参考 %s，%s 个弯段；报告 %s",
                            current.get("lap_number"), reference.get("id"), len(report["corners"]), paths[1])
                try:
                    self._results.get_nowait()
                except queue.Empty:
                    pass
                self._results.put_nowait(report)
            except Exception:
                self.failed_count += 1
                logger.exception("本圈复盘失败，遥测记录继续。")
            finally:
                self._jobs.task_done()
            if self._stop.is_set() and self._jobs.empty():
                return

    def close(self, timeout: float = 6.0) -> bool:
        with self._lock:
            self._accepting = False
            self._stop.set()
            try:
                self._jobs.put_nowait(None)
            except queue.Full:
                pass
        self._thread.join(timeout)
        return not self._thread.is_alive()


def _choose_lap(storage: TelemetryStorage, value: int | None) -> int:
    if value is not None:
        if value <= 0:
            raise ValueError("个人圈 ID 必须为正整数。")
        return value
    laps = storage.list_laps()
    if not laps:
        raise ValueError("还没有保存个人完整圈，暂时无法复盘。")
    print("最近保存的个人圈：")
    for lap in laps[-10:]:
        print(f"  ID {lap['id']}：Lap {lap['lap_number']}，{lap['lap_time']:.3f} 秒，"
              f"{lap['track_name']} / {lap['car_model']}")
    answer = input(f"要复盘的个人圈 ID（回车选择最新 {laps[-1]['id']}）：").strip()
    if not answer:
        return int(laps[-1]["id"])
    if not answer.isdecimal() or int(answer) <= 0:
        raise ValueError("个人圈 ID 必须为正整数。")
    return int(answer)


def main(argv=None):
    import argparse
    from customer_profiles import CustomerProfileStore
    from game_profiles import game_database, local_path

    parser = argparse.ArgumentParser(description="复盘客户自己的 AC 历史圈")
    def positive_id(value):
        number = int(value)
        if number < 1:
            raise argparse.ArgumentTypeError("圈 ID 必须为正整数")
        return number

    parser.add_argument("lap_id", nargs="?", type=positive_id)
    parser.add_argument("--reference", type=positive_id)
    parser.add_argument("--db", type=local_path)
    parser.add_argument("--output-dir", type=local_path)
    args = parser.parse_args(argv)
    try:
        database = args.db
        if database is None:
            customer = CustomerProfileStore().current_customer()
            database = (game_database("ac") if customer["legacy"] else
                        local_path(Path("data/customers") / customer["id"] / "ac/telemetry.db"))
        storage = TelemetryStorage(database, game_id="ac")
        report = review_saved_lap(storage, _choose_lap(storage, args.lap_id), args.reference)
        for path in write_review(report, args.output_dir or database.parent / "reviews"):
            print(path)
    except (ValueError, OSError, EOFError, KeyboardInterrupt) as exc:
        print(f"复盘未完成：{exc}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
