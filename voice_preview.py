# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
"""Pausable Windows playback for the customer center's voice audition."""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import io
import logging
import threading
import time
import wave

logger = logging.getLogger(__name__)
_WHDR_DONE = 1


class _WaveFormat(ctypes.Structure):
    _fields_ = [("format_tag", wintypes.WORD), ("channels", wintypes.WORD),
                ("samples_per_sec", wintypes.DWORD), ("bytes_per_sec", wintypes.DWORD),
                ("block_align", wintypes.WORD), ("bits_per_sample", wintypes.WORD),
                ("extra_size", wintypes.WORD)]


class _WaveHeader(ctypes.Structure):
    _fields_ = [("data", ctypes.c_void_p), ("length", wintypes.DWORD),
                ("bytes_recorded", wintypes.DWORD), ("user", ctypes.c_size_t),
                ("flags", wintypes.DWORD), ("loops", wintypes.DWORD),
                ("next", ctypes.c_void_p), ("reserved", ctypes.c_size_t)]


def _check(result: int) -> None:
    if result:
        raise RuntimeError(f"试听音频设备操作失败（WinMM {result}）。")


class VoicePreview:
    """The desktop sets playback intent and the audition thread owns the device."""

    def __init__(self) -> None:
        self._state = threading.Condition()
        self._paused = False
        self._cancelled = False

    @property
    def paused(self) -> bool:
        with self._state:
            return self._paused

    @property
    def cancelled(self) -> bool:
        with self._state:
            return self._cancelled

    def toggle_pause(self) -> None:
        with self._state:
            self._paused = not self._paused
            self._state.notify_all()

    def cancel(self) -> None:
        with self._state:
            self._cancelled = True
            self._state.notify_all()

    def wait_until_ready(self) -> bool:
        with self._state:
            self._state.wait_for(lambda: not self._paused or self._cancelled)
            return not self._cancelled

    def play_wav(self, data: bytes) -> None:
        with wave.open(io.BytesIO(data), "rb") as source:
            width = source.getsampwidth()
            channels = source.getnchannels()
            rate = source.getframerate()
            frames = source.getnframes()
            pcm = source.readframes(frames)
        block = width * channels
        if not pcm or len(pcm) != frames * block:
            raise ValueError("试听音频数据不完整。")
        format_info = _WaveFormat(1, channels, rate, rate * block, block, width * 8, 0)
        buffer = ctypes.create_string_buffer(pcm, len(pcm))
        header = _WaveHeader(ctypes.addressof(buffer), len(pcm))
        pointer = ctypes.byref(header)
        size = ctypes.sizeof(header)
        handle = wintypes.HANDLE()
        audio = ctypes.WinDLL("winmm")
        _check(audio.waveOutOpen(ctypes.byref(handle), wintypes.UINT(0xFFFFFFFF),
                                 ctypes.byref(format_info), 0, 0, 0))
        try:
            _check(audio.waveOutPrepareHeader(handle, pointer, size))
            try:
                self._play_buffer(audio, handle, header, pointer, size, frames / rate)
            finally:
                if not header.flags & _WHDR_DONE:
                    audio.waveOutReset(handle)
                audio.waveOutUnprepareHeader(handle, pointer, size)
        finally:
            audio.waveOutClose(handle)

    def _play_buffer(self, audio, handle, header, pointer, size: int, duration: float) -> None:
        with self._state:
            if not self.wait_until_ready():
                return
            _check(audio.waveOutWrite(handle, pointer, size))
            deadline = time.monotonic() + duration + 5
            while not self._cancelled and not header.flags & _WHDR_DONE:
                if self._paused:
                    _check(audio.waveOutPause(handle))
                    paused_at = time.monotonic()
                    if not self.wait_until_ready():
                        return
                    _check(audio.waveOutRestart(handle))
                    deadline += time.monotonic() - paused_at
                if time.monotonic() >= deadline:
                    raise TimeoutError("试听音频播放超时。")
                self._state.wait(0.02)


def play_voice_preview(control: VoicePreview, *, style: str, voice_id: str | None = None,
                       gain_db: int, test_phrases: tuple[str, ...]) -> int:
    from speech_gain import WindowsGainSpeech

    if not control.wait_until_ready():
        return 0
    engine = WindowsGainSpeech(player=control.play_wav)
    try:
        engine.set_voice(voice_id)
        engine.set_style(style)
        engine.set_gain_db(gain_db)
        logger.info("试听语音就绪：%s，增强=%s dB。", engine.voice_name, gain_db)
        for index, phrase in enumerate(test_phrases, start=1):
            if not control.wait_until_ready():
                break
            logger.info("试听语音开始 #%s：%s", index, phrase)
            engine.say(phrase)
            if not engine.speak_prepared(control.wait_until_ready) or control.cancelled:
                break
            logger.info("试听语音完成 #%s。", index)
    finally:
        engine.close()
    return 0
