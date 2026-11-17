# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
"""Project-local CSV reference management and offline corner-review commands."""
from __future__ import annotations

import argparse
import csv
from datetime import datetime, timezone
import json
import logging
import math
import os
from pathlib import Path
import sqlite3
from typing import Any
import uuid

from reference_library import ExternalReferenceLibrary
from storage import TelemetryStorage
from surface_policy import wetness_for_surface
from game_profiles import prepare_game_database
from customer_profiles import CustomerProfileStore

from runtime_paths import app_root

PROJECT_DIR = app_root()
logger = logging.getLogger(__name__)
CHANNELS = ("elapsed_time", "distance_pct", "speed", "throttle", "brake", "steering")
CANONICAL_UNITS = {
    "elapsed_time": "s", "distance_pct": "fraction", "speed": "km/h",
    "throttle": "fraction", "brake": "fraction", "steering": "rad",
}


def project_path(value: str | Path) -> Path:
    """Reject both lexical escapes and symlink/junction escapes before use."""
    candidate = Path(value)
    lexical = Path(os.path.abspath(candidate if candidate.is_absolute() else PROJECT_DIR / candidate))
    if not lexical.is_relative_to(PROJECT_DIR):
        raise ValueError("路径必须位于本项目目录内；请先把文件复制到项目的 imports 文件夹。")
    resolved = lexical.resolve()
    if not resolved.is_relative_to(PROJECT_DIR):
        raise ValueError("路径必须位于本项目目录内；不允许通过链接访问其他目录。")
    return resolved


def _input_path(value: str | None, prompt: str) -> Path:
    if value is None:
        print("请选择本软件导出的完整遥测圈 CSV；只需一个文件，可先复制到项目的 imports 文件夹。")
        value = input(prompt).strip()
    value = value.strip().strip('"')
    if not value:
        raise ValueError("未提供文件路径。")
    path = project_path(value)
    if not path.is_file():
        raise ValueError(f"文件不存在：{path}")
    return path


def _default_database(game_id: str) -> Path:
    """Default commands follow the desktop's selected customer and game."""
    customer = CustomerProfileStore(project_path("data/customer_profiles.json")).current_customer()
    if customer["legacy"]:
        return prepare_game_database(game_id)
    return project_path(Path("data/customers") / customer["id"] / game_id / "telemetry.db")


def _reference_id(value: str | None) -> int | str | None:
    if value is None:
        return None
    if value.startswith("external:"):
        identifier = value.removeprefix("external:")
        if identifier.isdecimal() and int(identifier) > 0:
            return f"external:{int(identifier)}"
    elif value.isdecimal() and int(value) > 0:
        return int(value)
    raise ValueError("参考圈 ID 必须是正整数（个人圈）或 external:N（外部圈）。")


def _print_laps(storage: TelemetryStorage, library: ExternalReferenceLibrary) -> None:
    personal = storage.list_laps()
    external = library.list_references()
    print("个人完整圈：")
    if not personal:
        print("  暂无。")
    for lap in personal:
        print(f"  {lap['id']} | {lap['lap_time']:.3f} 秒 | {lap['track_name']} | "
              f"{lap['car_model']} | 温度 {lap['track_temp']}°C | {lap['created_at']}")
    print("外部参考圈：")
    if not external:
        print("  暂无；双击 Import_Reference.cmd 导入本软件导出的完整遥测圈 CSV。")
    for lap in external:
        print(f"  {lap['id']} | {lap['lap_time']:.3f} 秒 | {lap['track_name']} | "
              f"{lap['car_model']} | {lap['status']} | 来源 {lap['source_name']} | "
              f"采集 {lap['recorded_at']}")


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


def _synthetic_points(deficit: float, *, length_m: float = 3000.0) -> list[dict[str, float]]:
    """Two artificial bends with physically consistent speed and elapsed time."""
    points: list[dict[str, float]] = []
    elapsed = 0.0
    previous_speed = 0.0
    count = 2000
    for index in range(count + 1):
        distance = index / count
        first = math.exp(-((distance - .25) / .055) ** 2)
        second = math.exp(-((distance - .70) / .060) ** 2)
        speed = 190.0 - 85.0 * first - 70.0 * second - deficit * (first + second)
        if index:
            elapsed += (length_m / count) / ((previous_speed + speed) / 2 / 3.6)
        shift = deficit * .0003
        braking = max(math.exp(-((distance - .19 - shift) / .028) ** 2),
                      math.exp(-((distance - .64 - shift) / .030) ** 2))
        accelerating = max(math.exp(-((distance - .245 - shift) / .048) ** 2),
                          math.exp(-((distance - .695 - shift) / .050) ** 2))
        points.append({
            "elapsed_time": elapsed, "distance_pct": distance, "speed": speed,
            "throttle": max(0.0, 1.0 - .95 * accelerating),
            "brake": min(1.0, .75 * braking), "steering": .32 * first - .28 * second,
        })
        previous_speed = speed
    return points


def run_reference_demo(output_dir: str | Path = "work/reference_demo") -> dict[str, Any]:
    """Exercise CSV, both reference sources and reviews without SDK or audio."""
    from review_service import review_saved_lap, write_review

    base = project_path(output_dir)
    run_name = datetime.now(timezone.utc).strftime("run_%Y%m%d_%H%M%S_") + uuid.uuid4().hex[:6]
    folder = project_path(base / run_name)
    folder.mkdir(parents=True, exist_ok=False)
    database = folder / "demo.db"
    csv_path = folder / "synthetic_reference.csv"
    metadata_path = folder / "synthetic_reference.json"
    reference_points = _synthetic_points(0)
    personal_track_temp = 30.0
    metadata = {
        "source_name": "合成离线演示，非真实车手数据",
        "recorded_at": datetime.now(timezone.utc).isoformat(),
        "track_name": "SYNTHETIC Reference Circuit / Demo", "car_model": "SYNTHETIC Demo Car",
        "lap_time": reference_points[-1]["elapsed_time"], "track_temp": personal_track_temp - 4.0,
        "status": "active", "conditions": {"surface": "dry", "comparable": True},
        "units": dict(CANONICAL_UNITS), "track_length_m": 3000.0,
    }
    with csv_path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=CHANNELS)
        writer.writeheader()
        writer.writerows(reference_points)
    metadata_path.write_text(json.dumps(metadata, ensure_ascii=False, indent=2), encoding="utf-8")
    storage = TelemetryStorage(database)
    library = ExternalReferenceLibrary(database)
    imported = library.import_csv(csv_path, metadata_path)
    personal_ids = []
    for lap_number, (surface, deficit) in enumerate((("wet", 5.0), ("dry", 13.0)), start=1):
        points = _synthetic_points(deficit)
        personal_ids.append(storage.save_lap(
            session_id="OFFLINE-REFERENCE-DEMO", track_name=metadata["track_name"],
            car_model=metadata["car_model"], lap_number=lap_number,
            lap_time=points[-1]["elapsed_time"], track_temp=personal_track_temp, air_temp=24.0,
            points=points, lap_time_source="measured", track_length_m=3000.0,
            track_wetness=wetness_for_surface(surface),
        ))
    context = (metadata["track_name"], metadata["car_model"])
    dry = storage.find_surface_coaching_reference(*context, "dry")
    wet = storage.find_surface_coaching_reference(*context, "wet")
    if dry is None or dry["id"] != imported["id"]:
        raise RuntimeError("离线演示失败：相差 4°C 的更快干地外部参考未优先选中。")
    if wet is None or wet["id"] != personal_ids[0]:
        raise RuntimeError("离线演示失败：湿地未选中同路面的个人参考。")
    report = review_saved_lap(storage, personal_ids[-1], reference_id=imported["id"])
    if not report.get("corners"):
        raise RuntimeError("离线演示失败：合成弯道没有生成复盘。")
    json_path, markdown_path = write_review(report, folder / "reports")
    print("参考圈离线演示通过：CSV 导入、相差 4°C 的干地外部参考、湿地个人参考、弯道复盘。")
    print("以上全部是合成数据，不代表真实车手水平。")
    print(f"独立数据库：{database}")
    print(f"复盘 JSON：{json_path}")
    print(f"复盘报告：{markdown_path}")
    return {"db_path": database, "csv_path": csv_path, "metadata_path": metadata_path,
            "json_path": json_path, "markdown_path": markdown_path,
            "reference_id": imported["id"], "personal_lap_ids": personal_ids,
            "report": report}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="本地完整遥测圈 CSV 导入、圈列表和弯道复盘")
    parser.add_argument("--db", help="项目内数据库路径；省略时使用所选游戏的独立数据库")
    parser.add_argument("--game", choices=("iracing", "ac"), default="iracing", help="选择游戏")
    commands = parser.add_subparsers(dest="command", required=True)
    importer = commands.add_parser("import", help="导入本软件导出的单文件完整遥测圈 CSV")
    importer.add_argument("csv", nargs="?")
    commands.add_parser("list", help="显示个人圈及外部参考圈")
    disabler = commands.add_parser("disable", help="停用外部实时参考，保留离线复盘数据")
    disabler.add_argument("reference_id", help="要停用的 external:N")
    reviewer = commands.add_parser("review", help="复盘已保存的个人圈")
    reviewer.add_argument("lap_id", type=int, nargs="?")
    reviewer.add_argument("--reference", help="external:N 或个人圈 ID；省略时自动选择")
    reviewer.add_argument("--output-dir", help="项目内报告目录；默认所选数据库旁的 reviews")
    demo = commands.add_parser("demo", help="无游戏、无语音的完整参考圈演示")
    demo.add_argument("--output-dir", default="work/reference_demo", help="项目内演示目录")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        # Validate paths before opening any database or writing anything.
        if args.command == "demo":
            run_reference_demo(project_path(args.output_dir))
            return 0
        database = project_path(args.db) if args.db else None
        if args.command == "import":
            csv_path = _input_path(args.csv, "CSV 路径（例如 imports/reference.csv）：")
            database = database or _default_database(args.game)
            result = ExternalReferenceLibrary(database, game_id=args.game).import_local_csv(csv_path)
            print(f"导入完成：{result['id']}，{result['lap_time']:.3f} 秒，来源 {result['source_name']}。")
            print(f"状态：{result['status']}。review_only 仅用于复盘；active 仍需通过现场条件筛选。")
            return 0
        if args.command == "disable":
            reference_id = _reference_id(args.reference_id)
            if not isinstance(reference_id, str):
                raise ValueError("停用命令需要外部圈 ID，例如 external:1。")
            database = database or _default_database(args.game)
            if not ExternalReferenceLibrary(database, game_id=args.game).disable_reference(reference_id):
                raise ValueError(f"没有找到外部参考 {reference_id}。")
            print(f"已停用 {reference_id} 的实时参考资格，数据仍可用于明确指定后的离线复盘。")
            print("教练后台约每 15 秒刷新候选，刷新后在下一次有效过线应用；需要立即停止旧参考请重启教练。")
            return 0
        if args.command == "review":
            from review_service import review_saved_lap, write_review

            output = project_path(args.output_dir) if args.output_dir else None
            reference_id = _reference_id(args.reference)
            database = database or _default_database(args.game)
            output = output or project_path(database.parent / "reviews")
            storage = TelemetryStorage(database, game_id=args.game)
            lap_id = _choose_lap(storage, args.lap_id)
            report = review_saved_lap(storage, lap_id, reference_id=reference_id)
            json_path, markdown_path = write_review(report, output)
            print(f"弯道复盘已保存：{markdown_path}")
            print(f"完整指标 JSON：{json_path}")
            return 0
        database = database or _default_database(args.game)
        storage = TelemetryStorage(database, game_id=args.game)
        _print_laps(storage, ExternalReferenceLibrary(database, game_id=args.game))
        return 0
    except (ValueError, OSError, sqlite3.Error, RuntimeError) as exc:
        logger.error("操作未完成：%s", exc)
        return 1
    except (EOFError, KeyboardInterrupt):
        print("已取消。")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
