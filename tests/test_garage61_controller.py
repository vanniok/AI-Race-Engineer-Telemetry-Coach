# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
"""GUI/controller/provider integration uses fake identity and downloads."""
from dataclasses import dataclass
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from app_controller import SessionController
from game_profiles import PROJECT_DIR
from garage61_gateway import Garage61Error


@dataclass
class Status:
    state: str = "configured"
    configured: bool = True
    message: str = "test"


class GarageControllerTests(unittest.TestCase):
    def setUp(self):
        (PROJECT_DIR / "work").mkdir(exist_ok=True)
        self.folder = tempfile.TemporaryDirectory(dir=PROJECT_DIR / "work")
        self.addCleanup(self.folder.cleanup)
        self.gateway = Mock()
        self.gateway.status.return_value = Status()
        self.controller = SessionController(garage61=self.gateway, process_probe=lambda _: False,
                                             database_factory=lambda game: Path(self.folder.name) / game / "test.db")
        self.controller.select_game("iracing")
        self.addCleanup(self.controller.close)

    def test_status_save_clear_and_connected_permissions(self):
        self.assertTrue(self.controller.garage61_status()["configured"])
        self.controller.configure_garage61("synthetic-token")
        self.gateway.set_token.assert_called_once_with("synthetic-token")
        self.controller.clear_garage61()
        self.gateway.clear_token.assert_called_once_with()
        self.gateway.check_connection.return_value = {"api_permissions": ["driving_data"]}
        result = self.controller.check_garage61()
        self.assertIn("连接成功", result["message"])
        self.assertEqual(self.controller.snapshot()["garage61_status"], "connected")

    def test_catalog_filters_platform_and_query_keeps_permission_scope(self):
        self.gateway.find_cars.return_value = [{"id": 1, "platform": "iracing"}, {"id": 2, "platform": "ac"}]
        self.gateway.find_tracks.return_value = [{"id": 3, "platform": "iracing"}]
        result = self.controller.garage61_catalog()
        self.assertEqual([item["id"] for item in result["cars"]], [1])
        self.gateway.find_laps.return_value = []
        self.assertEqual(self.controller.garage61_find_laps(1, 3), [])
        self.gateway.find_laps.assert_called_once_with(game_id="iracing", car_id=1, track_id=3, limit=30)

    def test_error_is_localized_and_ac_is_rejected(self):
        self.gateway.check_connection.side_effect = Garage61Error("authentication_failed", "safe")
        with self.assertRaisesRegex(ValueError, "令牌"):
            self.controller.check_garage61()
        self.controller.select_game("ac")
        with self.assertRaises(ValueError):
            self.controller.garage61_find_laps(1, 3)
        with self.assertRaises(ValueError):
            self.controller.garage61_import_lap("test")

    def test_import_uses_current_exact_local_identity_and_length(self):
        self.controller._event({"game_id": "iracing", "kind": "telemetry", "car_model": "local_car",
                                "track_name": "local_track / Indy", "track_length_m": 2000})
        with patch("garage61_importer.import_garage61_lap", return_value={"requires_mapping": True}) as importer:
            result = self.controller.garage61_import_lap("test-lap")
        self.assertTrue(result["requires_mapping"])
        self.assertEqual(importer.call_args.kwargs["track_name"], "local_track / Indy")
        self.assertEqual(importer.call_args.kwargs["track_length_m"], 2000)

    def test_voice_preview_uses_selected_style(self):
        from voice_packs import preview_phrases
        self.controller.set_voice_style("engineer")
        with patch("coach_engine.run_voice_test", return_value=0) as speech:
            self.assertEqual(self.controller.test_voice(), 0)
        speech.assert_called_once_with(
            style="engineer", gain_db=18, test_phrases=preview_phrases("engineer", address=self.controller.current_customer()["address"]))


if __name__ == "__main__":
    unittest.main()
