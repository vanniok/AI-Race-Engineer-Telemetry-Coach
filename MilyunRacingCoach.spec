# -*- mode: python ; coding: utf-8 -*-
import os
from pathlib import Path
from PyInstaller.utils.hooks import collect_submodules, copy_metadata

root = Path(SPECPATH)
runtime = ("numpy", "pandas", "pyirsdk", "PyYAML", "comtypes", "python-dateutil", "six", "tzdata")
metadata = []
for distribution in runtime:
    metadata += copy_metadata(distribution)
metadata += [(str(root / "packaging/default_voice_packs"), "builtin_voice_packs")]
metadata += [(str(root / "packaging/default_coaching_rules.json"), ".")]
metadata += [(str(root / "brake_cue_rules.json"), ".")]
com_modules = collect_submodules("comtypes", filter=lambda name: ".test" not in name)

a = Analysis(
    [str(root / "portable_entry.py")], pathex=[str(root)],
    binaries=[], datas=metadata,
    hiddenimports=com_modules + ["irsdk", "yaml._yaml", "comtypes.client.dynamic", "comtypes.client.lazybind"],
    hookspath=[], hooksconfig={},
    runtime_hooks=[str(root / "packaging/portable_runtime_hook.py")],
    excludes=["turtle", "pyttsx3", "win32com", "pythoncom", "pywintypes",
              "matplotlib", "scipy", "IPython", "jupyter", "pytest", "PyQt5", "PyQt6", "PySide6",
              "notebook", "numba", "bokeh", "PIL", "sympy", "statsmodels", "Cython"]
             + ["sherpa_onnx", "kokoro", "onnxruntime"],
    noarchive=False, optimize=0,
)
pyz = PYZ(a.pure)
exe = EXE(pyz, a.scripts, [], exclude_binaries=True, name="MilyunRacingCoach",
          debug=False, bootloader_ignore_signals=False, strip=False, upx=False, console=False,
          version=str(root / "packaging/windows_version.txt"))
coll = COLLECT(exe, a.binaries, a.datas, strip=False, upx=False, name="MilyunRacingCoach")
