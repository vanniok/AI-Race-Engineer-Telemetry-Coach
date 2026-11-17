# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
"""Controller diagnostics integration, using fake hosts and project-local fixtures."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock
import zipfile

from app_controller import SessionController
from diagnostics import DiagnosticsService
from game_profiles import PROJECT_DIR


class DiagnosticControllerTests(unittest.TestCase):
    def setUp(self):
        (PROJECT_DIR / "work").mkdir(exist_ok=True)
        self.temporary = tempfile.TemporaryDirectory(dir=PROJECT_DIR / "work")
        self.addCleanup(self.temporary.cleanup)
        self.folder = Path(self.temporary.name)
        self.service = DiagnosticsService(root=self.folder, host_key_provider=lambda: "synthetic-host", attach_logging=False)
        self.addCleanup(self.service.close)
        self.gateway = Mock()
        self.gateway.status.return_value = {"configured": True, "state": "configured"}
        self.controller = SessionController(diagnostics=self.service, garage61=self.gateway, process_probe=lambda _: False,
                                            database_factory=lambda game: self.folder / game / "unused.db")
        self.controller.select_game("iracing")
        self.addCleanup(self.controller.close)

    def test_device_identity_is_separate_from_game_session_and_alias_round_trips(self):
        expected = self.service.identity()
        self.assertEqual(self.controller.snapshot()["device_id"], expected["device_id"])
        self.assertIsNone(self.controller.snapshot()["session_id"])
        info = self.controller.set_device_alias("门店A-01")
        self.assertEqual(info["device_alias"], "门店A-01")
        self.assertTrue(info["enabled"])
        self.assertEqual(self.controller.snapshot()["device_alias"], "门店A-01")
        self.controller._event({"game_id": "iracing", "kind": "telemetry", "session_id": "game-session-fixture"})
        self.assertEqual(self.controller.snapshot()["session_id"], "game-session-fixture")
        self.assertEqual(self.controller.diagnostics_info()["session_id"], expected["session_id"])

    def test_high_frequency_telemetry_does_not_create_high_frequency_state_logs(self):
        base = {"game_id": "iracing", "kind": "telemetry", "phase": "pit", "connected": True,
                "recording": False, "car_model": "fixture_car", "track_name": "fixture_track / GP"}
        for tick in range(120):
            self.controller._event({**base, "current_lap_time": tick / 30})
        self.assertEqual(self.service.recent_logs().count("coach_state_changed"), 1)
        self.controller._event({**base, "phase": "recording", "recording": True})
        self.assertEqual(self.service.recent_logs().count("coach_state_changed"), 2)
        self.assertFalse((self.folder / "iracing/unused.db").exists())

    def test_controller_registers_trimmed_credentials_and_export_is_redacted(self):
        synthetic = "SYNTHETIC_TOKEN_FOR_DIAGNOSTIC_TEST_123456"
        self.controller.configure_garage61("  " + synthetic + "  ")
        self.gateway.set_token.assert_called_once_with("  " + synthetic + "  ")
        self.service.record_event("synthetic_failure", message=synthetic)
        self.controller._event({"game_id": "iracing", "kind": "error", "error": synthetic,
                                "last_message": "synthetic error", "phase": "error", "connected": False})
        path = self.controller.export_diagnostics("发生时间：测试时间；现象：" + synthetic)
        self.assertIn(self.service.identity()["device_id"], path.name)
        with zipfile.ZipFile(path) as archive:
            content = "\n".join(archive.read(name).decode("utf-8") for name in archive.namelist())
            manifest = json.loads(archive.read("diagnostics.json"))
            self.assertTrue(all(not name.endswith((".db", ".csv", ".dpapi")) for name in archive.namelist()))
        self.assertNotIn(synthetic, content)
        self.assertIn("发生时间", content)
        self.assertEqual(manifest["device"]["device_id"], self.service.identity()["device_id"])

    def test_diagnostics_registration_failure_cannot_block_account_configuration(self):
        self.service.register_secret = Mock(side_effect=RuntimeError("synthetic registration failure"))
        self.controller.configure_garage61("SYNTHETIC_TOKEN_NOT_A_REAL_SECRET")
        self.gateway.set_token.assert_called_once()
        self.assertTrue(self.controller.diagnostics_info()["enabled"])

    def test_missing_diagnostics_has_clear_disabled_state_and_no_implicit_files(self):
        controller = SessionController(garage61=self.gateway, process_probe=lambda _: False)
        controller.select_game("iracing")
        self.addCleanup(controller.close)
        self.assertFalse(controller.diagnostics_info()["enabled"])
        with self.assertRaisesRegex(ValueError, "桌面主入口"):
            controller.export_diagnostics("synthetic issue")


if __name__ == "__main__":
    unittest.main()
