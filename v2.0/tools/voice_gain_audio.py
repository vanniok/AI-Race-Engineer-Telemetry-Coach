# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
"""Standalone PCM WAV gain helpers; no speech, device, or application integration.

Only 16-bit little-endian PCM mono/stereo WAV files are accepted. Low-level
samples receive the requested gain directly. Above the knee, a continuous
exponential curve approaches the ceiling instead of abruptly clipping peaks.
Metrics describe sample RMS/peak, not perceptual loudness or LUFS.
"""
from __future__ import annotations

from array import array
from io import BytesIO
import math
from pathlib import Path
import sys
import wave


FULL_SCALE = 32768.0
LIMITER_CEILING = math.floor(0.98 * 32767)
LIMITER_KNEE = 0.80 * 32767


class WavGainError(ValueError):
    """Invalid input, unsupported WAV format, or an unsuccessful output write."""


def _path(value: str | Path) -> Path:
    try:
        return Path(value)
    except (TypeError, ValueError) as exc:
        raise WavGainError("A WAV file path is required.") from exc


def _read_pcm16(path: Path) -> tuple[bytes, wave._wave_params, array]:
    try:
        original = path.read_bytes()
        with wave.open(BytesIO(original), "rb") as source:
            params = source.getparams()
            if params.comptype != "NONE" or params.sampwidth != 2:
                raise WavGainError("Only uncompressed 16-bit PCM WAV audio is supported.")
            if params.nchannels not in (1, 2):
                raise WavGainError("Only mono or stereo WAV audio is supported.")
            if params.framerate <= 0:
                raise WavGainError("WAV sample rate must be positive.")
            # Request one extra frame so incomplete final frames are detected.
            payload = source.readframes(params.nframes + 1)
            expected = params.nframes * params.nchannels * params.sampwidth
            if len(payload) != expected:
                raise WavGainError("WAV audio data is truncated or has an incomplete frame.")
    except WavGainError:
        raise
    except (OSError, EOFError, wave.Error, ValueError) as exc:
        raise WavGainError(f"Cannot read supported PCM WAV '{path}': {exc}") from exc

    samples = array("h")
    if samples.itemsize != 2:
        raise WavGainError("This Python platform does not provide 16-bit signed short samples.")
    samples.frombytes(payload)
    if sys.byteorder != "little":
        samples.byteswap()
    return original, params, samples


def _dbfs(ratio: float) -> float | None:
    return 20.0 * math.log10(ratio) if ratio > 0.0 else None


def _metrics(samples: array) -> dict:
    if not samples:
        rms = peak = 0.0
    else:
        rms = math.sqrt(sum(value * value for value in samples) / len(samples)) / FULL_SCALE
        peak = max(abs(value) for value in samples) / FULL_SCALE
    return {"rms": rms, "rms_dbfs": _dbfs(rms),
            "peak": peak, "peak_dbfs": _dbfs(peak)}


def _format(params: wave._wave_params) -> dict:
    return {"sample_rate": params.framerate, "channels": params.nchannels,
            "sample_width_bytes": params.sampwidth, "frames": params.nframes}


def analyze_wav(path: str | Path) -> dict:
    """Return format and sample metrics; silence has null/None dBFS values."""
    wav_path = _path(path)
    _, params, samples = _read_pcm16(wav_path)
    return {"path": str(wav_path), **_format(params),
            "total_samples": len(samples), "metrics": _metrics(samples)}


def _soft_limit(value: float) -> tuple[int, bool]:
    magnitude = abs(value)
    limited = magnitude > LIMITER_KNEE
    if limited:
        span = LIMITER_CEILING - LIMITER_KNEE
        magnitude = LIMITER_KNEE + span * -math.expm1(-(magnitude - LIMITER_KNEE) / span)
    quantized = min(LIMITER_CEILING, round(magnitude))
    return (-quantized if value < 0 else quantized), limited


def process_wav(input_path: str | Path, output_path: str | Path,
                gain_db: float = 6.0) -> dict:
    """Write a new WAV with gain and return before/after sample measurements.

    Existing destinations are rejected. 0 dB copies every input byte unchanged
    and bypasses the limiter. For other gains, ``limited_sample_ratio`` is the
    fraction of interleaved channel samples that entered the soft knee. The
    limiter is memoryless, so a loud transient never reduces the entire clip.
    This function accesses only the two explicit paths; callers own path policy.
    """
    source_path, destination_path = _path(input_path), _path(output_path)
    try:
        if isinstance(gain_db, bool):
            raise ValueError("a boolean is not a gain")
        gain_db = float(gain_db)
        linear_gain = math.pow(10.0, gain_db / 20.0)
        if not math.isfinite(gain_db) or not math.isfinite(linear_gain):
            raise ValueError("gain must be finite")
    except (TypeError, ValueError, OverflowError) as exc:
        raise WavGainError("Gain must be a finite dB number within numeric range.") from exc
    try:
        if source_path.resolve() == destination_path.resolve():
            raise WavGainError("Output must differ from the input WAV path.")
    except OSError as exc:
        raise WavGainError(f"Cannot resolve WAV paths: {exc}") from exc

    original, params, samples = _read_pcm16(source_path)
    output_samples = array("h")
    limited_samples = 0
    if gain_db == 0.0:
        output_samples = samples
    else:
        for sample in samples:
            processed, limited = _soft_limit(sample * linear_gain)
            output_samples.append(processed)
            limited_samples += limited

    created = False
    try:
        with destination_path.open("xb") as destination:
            created = True
            if gain_db == 0.0:
                destination.write(original)
            else:
                # array uses host endianness, while PCM WAV is little endian.
                serialized = array("h", output_samples)
                if sys.byteorder != "little":
                    serialized.byteswap()
                with wave.open(destination, "wb") as target:
                    target.setparams(params)
                    target.writeframes(serialized.tobytes())
    except (OSError, wave.Error, ValueError) as exc:
        if created:
            try:
                destination_path.unlink()
            except OSError:
                pass
        raise WavGainError(f"Cannot create new output WAV '{destination_path}': {exc}") from exc

    return {"input": str(source_path), "output": str(destination_path),
            **_format(params), "gain_db": gain_db, "linear_gain": linear_gain,
            "limiter_active": gain_db != 0.0,
            "limiter_ceiling_dbfs": _dbfs(LIMITER_CEILING / FULL_SCALE),
            "limiter_knee_dbfs": _dbfs(LIMITER_KNEE / FULL_SCALE),
            "input_metrics": _metrics(samples), "output_metrics": _metrics(output_samples),
            "limited_samples": limited_samples, "total_samples": len(samples),
            "limited_sample_ratio": limited_samples / len(samples) if samples else 0.0}
