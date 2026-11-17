# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
"""Game identity, project-local data paths, and non-destructive legacy migration."""
from __future__ import annotations

from contextlib import closing
import os
from pathlib import Path
import sqlite3
import threading
from urllib.parse import quote
import uuid

from runtime_paths import app_root

PROJECT_DIR = app_root()
GAME_LABELS = {"iracing": "iRacing", "ac": "Assetto Corsa"}
_migration_lock = threading.Lock()


def validate_game_id(game_id: str) -> str:
    if not isinstance(game_id, str) or game_id not in GAME_LABELS:
        raise ValueError("游戏必须为 iracing 或 ac。")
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
    """A database belongs to exactly one game, including external references."""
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
    if populated and game_id != "iracing":
        raise ValueError("此旧数据库包含 iRacing 数据，不能绑定为 AC。")
    connection.execute("INSERT INTO app_metadata(key,value) VALUES('game_id',?)", (game_id,))


def prepare_game_database(game_id: str, *, target: str | Path | None = None,
                          legacy: str | Path | None = None) -> Path:
    """Copy a consistent SQLite snapshot once; leave the original database intact."""
    validate_game_id(game_id)
    destination = local_path(target) if target is not None else game_database(game_id)
    old = local_path(legacy) if legacy is not None else local_path("data/sim_telemetry.db")
    with _migration_lock:
        if destination.exists() or game_id != "iracing" or not old.exists() or old == destination:
            return destination
        destination.parent.mkdir(parents=True, exist_ok=True)
        temporary = local_path(destination.parent / f"migration_{uuid.uuid4().hex}.db")
        try:
            source_uri = "file:" + quote(old.as_posix(), safe="/:") + "?mode=ro"
            with closing(sqlite3.connect(source_uri, uri=True)) as source:
                with closing(sqlite3.connect(str(temporary))) as copied:
                    source.backup(copied)
                    with copied:
                        bind_database_game(copied, game_id)
            os.replace(temporary, destination)
        finally:
            if temporary.exists():
                temporary.unlink()
    return destination
