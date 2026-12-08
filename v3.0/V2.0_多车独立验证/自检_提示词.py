# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
"""Verify phrase editing data safeguards without touching store files."""
import json
import tempfile
import unittest
from pathlib import Path

import race_phrase_editor as editor


class PhraseEditorChecks(unittest.TestCase):
    def test_shipped_files_and_random_candidates_keep_required_fields(self):
        baseline = editor._decode(editor.DEFAULT.read_bytes())
        current = editor._decode(editor.CURRENT.read_bytes())
        editor._validate(baseline, baseline)
        editor._validate(current, baseline)
        value = current['phrases']['pit.welcome']
        option = value[0] if isinstance(value, list) else value
        current['phrases']['pit.welcome'] = [option, option]
        editor._validate(current, baseline)
        current['phrases']['pit.welcome'] = ['欢迎']
        with self.assertRaises(ValueError):
            editor._validate(current, baseline)

    def test_rejects_duplicates_empty_options_and_missing_events(self):
        with self.assertRaises(ValueError):
            editor._decode(b'{"schema_version":1,"schema_version":1}')
        baseline = editor._decode(editor.DEFAULT.read_bytes())
        changed = json.loads(json.dumps(baseline, ensure_ascii=False))
        changed['phrases']['spotter.left'] = ['', '左侧有车']
        with self.assertRaises(ValueError):
            editor._validate(changed, baseline)
        del changed['phrases']['spotter.left']
        with self.assertRaises(ValueError):
            editor._validate(changed, baseline)

    def test_atomic_save_and_reset_default_on_temporary_copy(self):
        original = editor.DEFAULT.read_bytes()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'phrases.json'
            editor._write_bytes_atomically(path, b'changed')
            self.assertEqual(path.read_bytes(), b'changed')
            editor._write_bytes_atomically(path, original)
            self.assertEqual(path.read_bytes(), original)


if __name__ == '__main__':
    unittest.main()
