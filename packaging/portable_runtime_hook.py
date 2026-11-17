# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
"""Process-local writable cache paths for the Windows portable executable."""
import os
from pathlib import Path
import sys

sys.dont_write_bytecode = True
if getattr(sys, "frozen", False):
    try:
        temporary = Path(sys.executable).resolve().parent / "data" / "runtime_temp"
        temporary.mkdir(parents=True, exist_ok=True)
        os.environ["TEMP"] = os.environ["TMP"] = str(temporary)
    except OSError:
        pass  # The desktop can still report an unwritable extraction folder.
for option in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS", "NUMEXPR_NUM_THREADS"):
    os.environ.setdefault(option, "1")
