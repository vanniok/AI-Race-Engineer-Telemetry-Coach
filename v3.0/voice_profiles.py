# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
"""Small offline delivery profiles shared by speech, tests and coaching text.

These tune installed voices; they do not install or synthesize a new speaker.
SAPI supports pitch, rate and volume. Other local engines support only rate
and volume consistently, so their timbre remains the installed voice's own.
"""
from __future__ import annotations

from collections.abc import Iterator, Mapping
from dataclasses import dataclass

from voice_packs import STYLES, get_pack, preview_phrases


@dataclass(frozen=True, slots=True)
class VoiceProfile:
    style: str
    sapi_rate: int
    volume: int
    pitch: int
    fallback_rate: int
    test_phrases: tuple[str, str, str]


class _Profiles(Mapping[str, VoiceProfile]):
    """Read-only compatibility view, initialized lazily like the pack registry."""

    __slots__ = ()

    def __getitem__(self, style: str) -> VoiceProfile:
        if not isinstance(style, str) or style not in STYLES:
            raise KeyError(style)
        pack = get_pack(style)
        return VoiceProfile(style, **pack.delivery, test_phrases=preview_phrases(style))

    def __iter__(self) -> Iterator[str]:
        return iter(STYLES)

    def __len__(self) -> int:
        return len(STYLES)


VOICE_PROFILES: Mapping[str, VoiceProfile] = _Profiles()


def get_voice_profile(style: str) -> VoiceProfile:
    try:
        return VOICE_PROFILES[style]
    except (KeyError, TypeError):
        raise ValueError("语音风格必须为 friendly 或 engineer。") from None


def validate_voice_id(voice_id: str | None) -> str | None:
    """Keep only an optional installed-voice identifier, never a COM object."""
    if voice_id is None:
        return None
    if not isinstance(voice_id, str) or not voice_id.strip():
        raise ValueError("声音必须为本地声线标识，或 None（自动中文）。")
    return voice_id
