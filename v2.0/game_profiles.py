# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
# Modified for the AC-only V2.0 release.
"""AC game identity, project-local paths, and historical database ownership."""
from __future__ import annotations

import os
from pathlib import Path
import sqlite3

from runtime_paths import app_root

PROJECT_DIR = app_root()
GAME_LABELS = {"ac": "Assetto Corsa"}


def validate_game_id(game_id: str) -> str:
    if not isinstance(game_id, str) or game_id not in GAME_LABELS:
        raise ValueError("游戏必须为 ac。")
    return game_id


def local_path(value: str | Path) -> Path:
    candidate = Path(value)
    lexical = Path(os.path.abspath(candidate if candidate.is_absolute() else PROJECT_DIR / candidate))
    if not lexical.is_relative_to(PROJECT_DIR):
        raise ValueError("文件路径必须位于本项目文件夹内。")
    resolved = lexical.resolve()
    if not resolved.is_relative_to(PROJECT_DIR):
        raise ValueError("不允许通过链接访问项目外的文件。")
    return resolved


def game_database(game_id: str) -> Path:
    return local_path(PROJECT_DIR / "data" / validate_game_id(game_id) / "telemetry.db")


def bind_database_game(connection: sqlite3.Connection, game_id: str) -> None:
    """A database belongs to exactly one game, including existing historical data."""
    validate_game_id(game_id)
    connection.execute("CREATE TABLE IF NOT EXISTS app_metadata (key TEXT PRIMARY KEY,value TEXT NOT NULL)")
    row = connection.execute("SELECT value FROM app_metadata WHERE key='game_id'").fetchone()
    if row is not None:
        if row[0] != game_id:
            raise ValueError(f"数据库属于 {row[0]}，不能用于 {game_id}。")
        return
    # Only iRacing existed before game binding was introduced. Never silently
    # relabel populated legacy telemetry as AC, even when names happen to match.
    tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    populated = any(connection.execute(f"SELECT 1 FROM {name} LIMIT 1").fetchone() is not None
                    for name in ("laps", "external_references") if name in tables)
    if populated:
        raise ValueError("此旧数据库包含 iRacing 数据，不能绑定为 AC。")
    connection.execute("INSERT INTO app_metadata(key,value) VALUES('game_id',?)", (game_id,))


def prepare_game_database(game_id: str, *, target: str | Path | None = None) -> Path:
    validate_game_id(game_id)
    return local_path(target) if target is not None else game_database(game_id)
