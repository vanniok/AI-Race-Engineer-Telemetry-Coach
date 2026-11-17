# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
"""Synthetic-only tests for the independent WAV gain experiment."""
from array import array
import json
import math
from pathlib import Path
import struct
import sys
import tempfile
import unittest
import wave

from tools.voice_gain_audio import (
    LIMITER_CEILING, WavGainError, analyze_wav, process_wav,
)


PROJECT = Path(__file__).resolve().parents[1]


class VoiceGainAudioTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="voice_gain_dsp_", dir=PROJECT / "work")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def wav(self, name, samples, *, channels=1, rate=22050, width=2):
        path = self.root / name
        payload = array("h", samples)
        if sys.byteorder != "little":
            payload.byteswap()
        with wave.open(str(path), "wb") as output:
            output.setnchannels(channels)
            output.setsampwidth(width)
            output.setframerate(rate)
            output.writeframes(payload.tobytes())
        return path

    def samples(self, path):
        with wave.open(str(path), "rb") as source:
            result = array("h")
            result.frombytes(source.readframes(source.getnframes()))
        if sys.byteorder != "little":
            result.byteswap()
        return result.tolist()

    def test_low_level_gain_is_requested_multiplier_without_normalization(self):
        values = [-1000, -500, 0, 500, 1000]
        source = self.wav("source.wav", values)
        target = self.root / "gain.wav"
        report = process_wav(source, target)
        multiplier = math.pow(10.0, 6 / 20)
        self.assertEqual(self.samples(target), [round(value * multiplier) for value in values])
        self.assertAlmostEqual(report["output_metrics"]["rms_dbfs"] -
                               report["input_metrics"]["rms_dbfs"], 6.0, delta=0.01)
        self.assertEqual(report["limited_sample_ratio"], 0.0)

    def test_positive_and_negative_full_scale_are_symmetric_and_below_ceiling(self):
        source = self.wav("peaks.wav", [-32768, -32767, -20000, 0, 20000, 32767])
        target = self.root / "gain.wav"
        report = process_wav(source, target, 12)
        values = self.samples(target)
        self.assertLessEqual(max(abs(value) for value in values), math.floor(0.98 * 32767))
        self.assertLess(values[0], 0)
        self.assertGreater(values[-1], 0)
        self.assertEqual(values[1], -values[-1])
        self.assertEqual(report["limited_samples"], 5)
        self.assertAlmostEqual(report["limited_sample_ratio"], 5 / 6)

    def test_loud_transient_does_not_turn_down_low_level_samples(self):
        source = self.wav("transient.wav", [300, 32767, 300])
        target = self.root / "gain.wav"
        process_wav(source, target, 6)
        self.assertEqual(self.samples(target)[::2], [599, 599])

    def test_soft_knee_keeps_an_increasing_peak_curve_below_ceiling(self):
        source = self.wav("knee.wav", [13000, 14000, 15000, 16000, 18000])
        target = self.root / "gain.wav"
        report = process_wav(source, target, 6)
        values = self.samples(target)
        self.assertEqual(values, sorted(set(values)))
        self.assertLess(values[-1], LIMITER_CEILING)
        self.assertGreater(report["limited_sample_ratio"], 0)

    def test_silence_and_empty_wav_have_json_safe_metrics(self):
        for name, values in (("silence", [0] * 100), ("empty", [])):
            with self.subTest(name=name):
                source = self.wav(name + ".wav", values)
                target = self.root / (name + "_gain.wav")
                report = process_wav(source, target)
                self.assertEqual(self.samples(target), values)
                self.assertEqual(report["output_metrics"]["rms"], 0.0)
                self.assertIsNone(report["output_metrics"]["rms_dbfs"])
                self.assertIsNone(report["output_metrics"]["peak_dbfs"])
                json.dumps(report, allow_nan=False)

    def test_stereo_rate_frames_and_channel_order_are_preserved(self):
        source = self.wav("stereo.wav", [100, -200, 300, -400] * 31, channels=2, rate=48000)
        target = self.root / "gain.wav"
        report = process_wav(source, target, 6)
        self.assertEqual((report["sample_rate"], report["channels"], report["frames"]),
                         (48000, 2, 62))
        with wave.open(str(target), "rb") as result:
            self.assertEqual((result.getframerate(), result.getnchannels(), result.getnframes()),
                             (48000, 2, 62))
        self.assertEqual(self.samples(target)[:4], [200, -399, 599, -798])

    def test_zero_db_preserves_entire_file_and_full_scale_samples(self):
        source = self.wav("original.wav", [-32768, 0, 32767])
        original = bytearray(source.read_bytes())
        original.extend(b"JUNK" + struct.pack("<I", 4) + b"test")
        struct.pack_into("<I", original, 4, len(original) - 8)
        source.write_bytes(original)
        target = self.root / "copy.wav"
        report = process_wav(source, target, 0)
        self.assertEqual(target.read_bytes(), source.read_bytes())
        self.assertFalse(report["limiter_active"])
        self.assertEqual(report["limited_sample_ratio"], 0.0)

    def test_analysis_uses_sample_rms_and_peak(self):
        source = self.wav("measurement.wav", [16384, -16384])
        metrics = analyze_wav(source)["metrics"]
        self.assertEqual(metrics["rms"], 0.5)
        self.assertEqual(metrics["peak"], 0.5)
        self.assertAlmostEqual(metrics["rms_dbfs"], -6.020599913)

    def test_invalid_wav_and_unsupported_sample_width_channels_are_rejected(self):
        invalid = self.root / "invalid.wav"
        invalid.write_bytes(b"not a WAV")
        eight_bit = self.wav("8bit.wav", [100, 200], width=1)
        multichannel = self.wav("3channel.wav", [100, 200, 300], channels=3)
        for source in (invalid, eight_bit, multichannel, self.root / "missing.wav"):
            with self.subTest(source=source.name), self.assertRaises(WavGainError):
                process_wav(source, self.root / (source.stem + "_out.wav"))
            self.assertFalse((self.root / (source.stem + "_out.wav")).exists())

    def test_truncated_data_and_incomplete_stereo_frame_are_rejected(self):
        source = self.wav("truncated.wav", [100, 200, 300, 400], channels=2)
        original = source.read_bytes()
        source.write_bytes(original[:-1])
        with self.assertRaises(WavGainError):
            process_wav(source, self.root / "truncated_out.wav")
        malformed = bytearray(original)
        struct.pack_into("<I", malformed, 40, 6)
        del malformed[-2:]
        struct.pack_into("<I", malformed, 4, len(malformed) - 8)
        source.write_bytes(malformed)
        with self.assertRaises(WavGainError):
            process_wav(source, self.root / "incomplete_out.wav")

    def test_invalid_gain_and_existing_or_same_destination_are_rejected(self):
        source = self.wav("source.wav", [10, -10])
        for gain in (float("nan"), float("inf"), float("-inf"), "bad", True, 100000):
            with self.subTest(gain=gain), self.assertRaises(WavGainError):
                process_wav(source, self.root / "badgain.wav", gain)
        original = source.read_bytes()
        with self.assertRaises(WavGainError):
            process_wav(source, source)
        self.assertEqual(source.read_bytes(), original)
        target = self.root / "existing.wav"
        target.write_bytes(b"keep me")
        with self.assertRaises(WavGainError):
            process_wav(source, target)
        self.assertEqual(target.read_bytes(), b"keep me")


if __name__ == "__main__":
    unittest.main()
