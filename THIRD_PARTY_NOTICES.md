# Third-party dependencies

Project-owned source: Apache-2.0, copyright 2026 vanniok. The following dependencies are referenced, not relicensed as project-owned code. No third-party Python package source or runtime DLL is vendored in this source repository.

| Dependency | License | Upstream |
|---|---|---|
| numpy | BSD-3-Clause and bundled notices | https://github.com/numpy/numpy |
| pandas | BSD-3-Clause and bundled notices | https://github.com/pandas-dev/pandas |
| pyirsdk | MIT | https://github.com/kutu/pyirsdk |
| PyYAML | MIT | https://github.com/yaml/pyyaml |
| comtypes | MIT | https://github.com/enthought/comtypes |
| python-dateutil | BSD/Apache-2.0; see upstream text | https://github.com/dateutil/dateutil |
| six | MIT | https://github.com/benjaminp/six |
| tzdata | Apache-2.0 plus timezone-data notices | https://github.com/python/tzdata |

Build tool PyInstaller is GPL-2.0-or-later with the Bootloader Exception; standard hooks have GPL terms and runtime hooks have Apache-2.0 terms. Its exception permits distribution of combined applications under other licenses, subject to the other dependencies' licenses. https://pyinstaller.org/en/stable/license.html

NumPy's Windows wheel identifies OpenBLAS/LAPACK notices and GCC runtime code under GPL-3.0-or-later WITH GCC-exception-3.1. The exception permits eligible combinations with independent modules; it does not relicense the runtime itself. Preserve complete wheel notices and applicable source/exception obligations when redistributing binaries. Do not assume all embedded components share NumPy's top-level BSD license.

CPython, Tcl/Tk, OpenSSL and libffi have their own license/copyright texts. Supplemental unmodified texts are under packaging/licenses for binary-build notice collection. These texts do not indicate those binaries are included here.

This project references operating-system APIs and game telemetry APIs. No game software/assets are included. The license does not grant rights to game content, remote service accounts, trade names, patented techniques or external voice assets. Observe applicable service/API terms separately.

Excluded from this source edition: pyttsx3, Kokoro/Sherpa-ONNX, NaturalVoiceSAPIAdapter binaries, Microsoft Speech SDK/ONNX Runtime binaries, Microsoft voice models, virtual environments, existing EXEs and user data. Historical internal artifacts are not part of this repository.
