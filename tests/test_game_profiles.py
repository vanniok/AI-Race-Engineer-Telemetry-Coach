# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
"""Game-bound database identity and safe legacy snapshots, project-local only."""
from contextlib import closing
import hashlib
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from game_profiles import (PROJECT_DIR, bind_database_game, game_database,
                           local_path, prepare_game_database, validate_game_id)


class GameProfileTests(unittest.TestCase):
    def setUp(self):
        directory = PROJECT_DIR / "work" / "game-profile-tests"
        directory.mkdir(parents=True, exist_ok=True)
        self.temporary = tempfile.TemporaryDirectory(dir=directory)
        self.addCleanup(self.temporary.cleanup)
        self.folder = Path(self.temporary.name)

    def legacy(self, name="legacy.db", *, game_id=None, table="laps", populated=True):
        path = self.folder / name
        with closing(sqlite3.connect(path)) as connection:
            connection.execute(f"CREATE TABLE {table} (id INTEGER PRIMARY KEY, marker TEXT)")
            if populated:
                connection.execute(f"INSERT INTO {table} VALUES(1,'original personal telemetry')")
            if game_id:
                bind_database_game(connection, game_id)
            connection.commit()
        return path

    def metadata(self, path):
        with closing(sqlite3.connect(path)) as connection:
            return dict(connection.execute("SELECT key,value FROM app_metadata"))

    def digest(self, path):
        return hashlib.sha256(path.read_bytes()).hexdigest()

    def test_only_supported_game_ids_and_distinct_database_paths(self):
        self.assertEqual(validate_game_id("iracing"), "iracing")
        self.assertEqual(validate_game_id("ac"), "ac")
        for invalid in ("acc", "AC", "../ac", "", None, True):
            with self.assertRaises(ValueError):
                validate_game_id(invalid)
        self.assertEqual(game_database("iracing"), PROJECT_DIR / "data" / "iracing" / "telemetry.db")
        self.assertEqual(game_database("ac"), PROJECT_DIR / "data" / "ac" / "telemetry.db")
        self.assertNotEqual(game_database("iracing"), game_database("ac"))

    def test_path_lexical_escape_is_rejected_without_resolving_external_path(self):
        for value in ("../outside.db", PROJECT_DIR.parent / "outside.db"):
            with patch("game_profiles.Path.resolve", side_effect=AssertionError("must not resolve outside")):
                with self.assertRaises(ValueError):
                    local_path(value)
        self.assertEqual(local_path("work/example.db"), PROJECT_DIR / "work" / "example.db")

    def test_resolved_link_escape_is_rejected(self):
        with patch("game_profiles.Path.resolve", return_value=PROJECT_DIR.parent / "outside.db"):
            with self.assertRaisesRegex(ValueError, "链接"):
                local_path("work/link.db")

    def test_empty_database_can_bind_once_and_cannot_change_game(self):
        with closing(sqlite3.connect(":memory:")) as connection:
            bind_database_game(connection, "ac")
            bind_database_game(connection, "ac")
            self.assertEqual(connection.execute("SELECT value FROM app_metadata WHERE key='game_id'").fetchone()[0], "ac")
            with self.assertRaisesRegex(ValueError, "不能用于 iracing"):
                bind_database_game(connection, "iracing")

    def test_populated_unbound_legacy_is_iracing_not_ac(self):
        path = self.legacy()
        with closing(sqlite3.connect(path)) as connection:
            with self.assertRaisesRegex(ValueError, "旧数据库包含 iRacing"):
                bind_database_game(connection, "ac")
            bind_database_game(connection, "iracing")
            connection.commit()
        self.assertEqual(self.metadata(path)["game_id"], "iracing")

    def test_populated_external_legacy_also_cannot_bind_ac(self):
        path = self.legacy(table="external_references")
        with closing(sqlite3.connect(path)) as connection:
            with self.assertRaises(ValueError):
                bind_database_game(connection, "ac")

    def test_empty_legacy_schema_can_bind_ac_without_relabelling_any_rows(self):
        path = self.legacy(populated=False)
        with closing(sqlite3.connect(path)) as connection:
            bind_database_game(connection, "ac")
            connection.commit()
        self.assertEqual(self.metadata(path)["game_id"], "ac")

    def test_legacy_backup_copies_data_binds_copy_and_keeps_source_bytes_unchanged(self):
        old = self.legacy()
        before = self.digest(old)
        target = self.folder / "iracing" / "telemetry.db"
        result = prepare_game_database("iracing", target=target, legacy=old)
        self.assertEqual(result, target)
        self.assertEqual(self.digest(old), before)
        self.assertEqual(self.metadata(target)["game_id"], "iracing")
        with closing(sqlite3.connect(target)) as connection:
            self.assertEqual(connection.execute("SELECT marker FROM laps").fetchone()[0], "original personal telemetry")
        with closing(sqlite3.connect(old)) as connection:
            self.assertIsNone(connection.execute("SELECT 1 FROM sqlite_master WHERE name='app_metadata'").fetchone())
        self.assertEqual(list(target.parent.glob("migration_*.db")), [])

    def test_backup_includes_committed_wal_rows(self):
        old = self.legacy()
        with closing(sqlite3.connect(old)) as source:
            source.execute("PRAGMA journal_mode=WAL")
            source.execute("INSERT INTO laps VALUES(2,'committed in WAL')")
            source.commit()
            before_main = self.digest(old)
            wal = Path(str(old) + "-wal")
            before_wal = self.digest(wal)
            target = self.folder / "snapshot.db"
            prepare_game_database("iracing", target=target, legacy=old)
            self.assertEqual(self.digest(old), before_main)
            self.assertEqual(self.digest(wal), before_wal)
            with closing(sqlite3.connect(target)) as copied:
                self.assertEqual(copied.execute("SELECT COUNT(*) FROM laps").fetchone()[0], 2)

    def test_existing_destination_is_never_overwritten_by_later_legacy_data(self):
        old = self.legacy()
        target = self.folder / "snapshot.db"
        prepare_game_database("iracing", target=target, legacy=old)
        before = self.digest(target)
        with closing(sqlite3.connect(old)) as connection:
            connection.execute("INSERT INTO laps VALUES(2,'newer legacy row')")
            connection.commit()
        self.assertEqual(prepare_game_database("iracing", target=target, legacy=old), target)
        self.assertEqual(self.digest(target), before)
        with closing(sqlite3.connect(target)) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM laps").fetchone()[0], 1)

    def test_ac_never_copies_legacy_and_missing_legacy_does_not_create_database(self):
        old = self.legacy()
        before = self.digest(old)
        ac = self.folder / "ac" / "telemetry.db"
        self.assertEqual(prepare_game_database("ac", target=ac, legacy=old), ac)
        self.assertFalse(ac.exists())
        self.assertEqual(self.digest(old), before)
        empty = self.folder / "empty" / "telemetry.db"
        prepare_game_database("iracing", target=empty, legacy=self.folder / "absent.db")
        self.assertFalse(empty.exists())

    def test_failed_cross_game_migration_leaves_no_destination_or_partial_copy(self):
        old = self.legacy(populated=False, game_id="ac")
        before = self.digest(old)
        target = self.folder / "failed" / "telemetry.db"
        with self.assertRaisesRegex(ValueError, "数据库属于 ac"):
            prepare_game_database("iracing", target=target, legacy=old)
        self.assertFalse(target.exists())
        self.assertEqual(self.digest(old), before)
        self.assertEqual(list(target.parent.glob("migration_*.db")), [])

    def test_same_source_destination_does_not_change_legacy(self):
        old = self.legacy()
        before = self.digest(old)
        self.assertEqual(prepare_game_database("iracing", target=old, legacy=old), old)
        self.assertEqual(self.digest(old), before)

    def test_migration_paths_cannot_escape_project(self):
        with self.assertRaises(ValueError):
            prepare_game_database("iracing", target="../outside.db", legacy=self.folder / "absent.db")
        with self.assertRaises(ValueError):
            prepare_game_database("iracing", target=self.folder / "inside.db", legacy="../outside.db")


if __name__ == "__main__":
    unittest.main()
