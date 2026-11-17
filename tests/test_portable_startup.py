# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
"""Startup regressions: descriptive source paths, CMD encoding and EXE routing."""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import portable_entry

PROJECT = Path(__file__).resolve().parents[1]


class PortableStartupTests(unittest.TestCase):
    def test_default_game_is_ac(self):
        from app_controller import SessionController
        from customer_profiles import CustomerProfileStore
        from desktop_app import _SmokeController
        with tempfile.TemporaryDirectory(dir=PROJECT / 'work') as temp:
            root = Path(temp)
            controller = SessionController(customer_store=CustomerProfileStore(root / 'profiles.json'),
                                           database_factory=lambda game: root / game / 'telemetry.db',
                                           process_probe=lambda _: False)
            try:
                self.assertEqual(controller.snapshot()['game_id'], 'ac')
                self.assertEqual(_SmokeController().snapshot()['game_id'], 'ac')
            finally:
                controller.close()

    def test_cmd_uses_project_venv_and_never_registers_adapters(self):
        text=(PROJECT/'Start_Desktop.cmd').read_bytes().decode('ascii')
        self.assertIn('desktop_app.py',text)
        self.assertIn('.venv',text)
        self.assertNotIn('powershell',text.lower())
        self.assertNotIn('regsvr32',text.lower())

    def test_frozen_entry_calls_desktop_directly(self):
        with patch.object(portable_entry.sys,'frozen',True,create=True), \
             patch.object(portable_entry.sys,'argv',['RacingCoach.exe','--smoke-test']), \
             patch('desktop_app.main',return_value=0) as desktop, \
             patch.object(portable_entry.subprocess,'Popen') as spawn:
            self.assertEqual(portable_entry.main(),0)
        desktop.assert_called_once_with(['--smoke-test'])
        spawn.assert_not_called()

    def test_public_source_has_no_proprietary_voice_payload_or_installer(self):
        self.assertFalse((PROJECT/'NaturalVoiceSAPIAdapter').exists())
        from local_voice_pack import import_voice_pack
        with self.assertRaisesRegex(ValueError,'开源版'):
            import_voice_pack(Path('untrusted.msix'))


if __name__ == '__main__':
    unittest.main()
