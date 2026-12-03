# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
"""Identify externally installed SAPI voices; no bundled models or installers."""
from pathlib import Path
from runtime_paths import app_root

MODEL_ROOT = app_root() / "external_voice_models"
VOICE_DOWNLOADS = "https://support.microsoft.com/windows/use-a-screen-reader-with-narrator"

def is_natural_voice(identifier: str) -> bool:
    token = identifier.casefold()
    return "naturalvoiceenumerator" in token and "microsoftwindows.voice." in token

def import_voice_pack(source: Path, model_root: Path = MODEL_ROOT) -> str:
    raise ValueError("开源版不安装或分发第三方声线模型，请在 Windows 中配置有权使用的系统声音。")
