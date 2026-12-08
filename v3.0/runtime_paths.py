# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
# Modified for the AC-only V2.0 release.
"""Writable application root for source runs and portable folder builds.

Bundled assets still belong to PyInstaller's internal resource directory; mutable
data, imports and logs belong beside the executable in a portable build.
"""
from __future__ import annotations

from pathlib import Path
import sys


def app_root() -> Path:
    """Return the source directory or the directory containing the frozen EXE."""
    if getattr(sys, "frozen", False):
        executable = Path(sys.executable).resolve()
        folder = executable.parent
        if executable.name.casefold() == "milyunraceradio.exe" and folder.name == "_internal":
            return folder.parent
        return folder
    return Path(__file__).resolve().parent
