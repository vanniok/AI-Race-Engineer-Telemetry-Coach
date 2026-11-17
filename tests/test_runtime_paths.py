# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
"""Offline portable-path checks; all fixtures stay under the project's work folder."""
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
import unittest
from unittest.mock import patch

import runtime_paths


PROJECT = Path(__file__).resolve().parents[1]


class RuntimePathTests(unittest.TestCase):
    def setUp(self):
        directory = PROJECT / "work" / "runtime-path-tests"
        directory.mkdir(parents=True, exist_ok=True)
        temporary = tempfile.TemporaryDirectory(dir=directory)
        self.addCleanup(temporary.cleanup)
        self.folder = Path(temporary.name).resolve()

    def test_source_root_uses_module_directory_instead_of_python_executable(self):
        source_file = self.folder / "source" / "runtime_paths.py"
        with patch.object(sys, "frozen", False, create=True), \
                patch.object(sys, "executable", str(self.folder / "python" / "python.exe")), \
                patch.object(runtime_paths, "__file__", str(source_file)):
            self.assertEqual(runtime_paths.app_root(), source_file.parent)

    def test_frozen_root_uses_executable_directory_instead_of_internal_assets(self):
        portable = self.folder / "portable"
        internal = portable / "_internal"
        with patch.object(sys, "frozen", True, create=True), \
                patch.object(sys, "executable", str(portable / "RaceEngineer.exe")), \
                patch.object(sys, "_MEIPASS", str(internal), create=True), \
                patch.object(runtime_paths, "__file__", str(internal / "runtime_paths.py")):
            self.assertEqual(runtime_paths.app_root(), portable)

    def test_frozen_modules_write_beside_executable_and_keep_desktop_export(self):
        # A fresh interpreter lets every import-time default observe the frozen
        # root without reloading modules used by other tests in this process.
        script = textwrap.dedent("""\
            import importlib
            import inspect
            from pathlib import Path
            import sys
            from types import SimpleNamespace
            from unittest.mock import patch

            portable = Path(sys.argv[1]).resolve()
            portable.mkdir()
            internal = portable / "_internal"
            sys.frozen = True
            sys.executable = str(portable / "RaceEngineer.exe")
            sys._MEIPASS = str(internal)
            import runtime_paths
            runtime_paths.__file__ = str(internal / "runtime_paths.py")

            names = ("game_profiles", "main", "desktop_app", "diagnostics",
                     "credential_store", "reference_cli", "reference_library",
                     "review_service", "storage")
            modules = {name: importlib.import_module(name) for name in names}
            for name, module in modules.items():
                assert module.PROJECT_DIR == portable, (name, module.PROJECT_DIR)

            functions = (
                modules["game_profiles"].local_path,
                modules["main"].project_path,
                modules["desktop_app"].local_path,
                modules["diagnostics"].local_path,
                modules["credential_store"].local_path,
                modules["reference_cli"].project_path,
                modules["reference_library"].local_path,
                modules["review_service"]._project_path,
            )
            for relative in ("data/fixture.txt", "logs/fixture.txt", "imports/fixture.txt"):
                expected = portable / relative
                for function in functions:
                    assert function(relative) == expected, (function, relative)
                expected.parent.mkdir(parents=True, exist_ok=True)
                expected.write_text("synthetic portable path fixture", encoding="utf-8")
                assert expected.read_text(encoding="utf-8") == "synthetic portable path fixture"

            errors = (ValueError, modules["credential_store"].CredentialStoreError)
            for function in functions:
                try:
                    function("../outside.txt")
                except errors:
                    pass
                else:
                    raise AssertionError((function, "accepted an escape"))

            assert modules["game_profiles"].game_database("iracing") == portable / "data/iracing/telemetry.db"
            assert modules["game_profiles"].game_database("ac") == portable / "data/ac/telemetry.db"
            assert modules["credential_store"].DEFAULT_CREDENTIAL_PATH == portable / "data/credentials/garage61.dpapi"
            default_db = inspect.signature(modules["storage"].TelemetryStorage).parameters["db_path"].default
            assert default_db == portable / "sim_telemetry.db"

            # Use a synthetic host and home; never access real identity,
            # credentials, telemetry databases, or the user's actual Desktop.
            diagnostics = modules["diagnostics"]
            with patch.object(Path, "home", return_value=portable / "synthetic-home"):
                service = diagnostics.DiagnosticsService(
                    host_key_provider=lambda: "synthetic-portable-path-host",
                    attach_logging=False,
                )
                try:
                    assert service.log_path.is_relative_to(portable / "logs")
                    bundle = service.export_bundle({}, "synthetic portable path check")
                    assert bundle.parent == portable
                    assert bundle.is_file()
                    controller = SimpleNamespace(export_diagnostics=lambda note: bundle)
                    assert modules["desktop_app"].export_diagnostics_local(controller, "fixture") == bundle
                finally:
                    assert service.close()
            assert (portable / "data/device_identity.json").is_file()
            assert not internal.exists(), "mutable files leaked into _internal"
            """)
        result = subprocess.run(
            [sys.executable, "-B", "-X", "utf8", "-c", script, str(self.folder / "portable")],
            cwd=PROJECT, capture_output=True, text=True, encoding="utf-8", timeout=60,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
