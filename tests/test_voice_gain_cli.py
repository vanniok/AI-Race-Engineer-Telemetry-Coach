# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
"""Standalone gain CLI checks: synthetic WAV and injected devices only."""
from array import array
from contextlib import redirect_stdout, redirect_stderr
import io
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
import wave

from tools import test_voice_gain as cli


VOICES = [{"id": "fake-tracy", "name": "Synthetic Tracy"}]


def write_wav(path):
    samples = array("h", [0, 1000, -1000, 2500, -2500] * 100)
    if sys.byteorder != "little":
        samples.byteswap()
    with wave.open(str(path), "wb") as output:
        output.setparams((1, 2, 22050, 0, "NONE", "not compressed"))
        output.writeframes(samples.tobytes())


class VoiceGainCliTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="voice_gain_cli_", dir=cli.PROJECT / "work")
        self.addCleanup(self.temp.cleanup)
        self.folder = Path(self.temp.name)
        self.run = self.folder / "run"

    def fake_render(self, path, voice_id, style, text):
        write_wav(path)
        return {"actual_voice": "Synthetic Tracy", "actual_voice_id": voice_id,
                "style": style, "source_volume": 85, "duration_s": 500 / 22050,
                "synthesis_s": 0}

    def main_patches(self):
        return (patch.object(cli, "prepare_cache"),
                patch.object(cli, "project_work_path", return_value=self.run),
                patch("speech_backend.list_local_voices", return_value=VOICES),
                patch.object(cli, "render_sapi_wav", side_effect=self.fake_render))

    def test_no_play_renders_once_same_source_and_all_five_gains_without_audio(self):
        cache, paths, voices, render = self.main_patches()
        with cache, paths, voices, render as synth, \
                patch.object(cli, "audition") as play, patch.object(cli, "play_wave") as wave_player, \
                patch.object(cli, "stop_playback") as stopper, patch("builtins.input") as prompt, \
                redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(["--no-play", "--voice", "Tracy"]), 0)
        synth.assert_called_once()
        self.assertEqual(synth.call_args.args[1], "fake-tracy")
        for method in (play, wave_player, stopper, prompt):
            method.assert_not_called()
        report = json.loads((self.run / "report.json").read_text(encoding="utf-8"))
        self.assertFalse(report["speaker_playback"])
        self.assertEqual([item["gain_db"] for item in report["variants"]], [0, 3, 6, 9, 12])
        self.assertTrue(all(Path(item["input"]) == self.run / "source.wav" for item in report["variants"]))
        self.assertEqual((self.run / "source.wav").read_bytes(), (self.run / "00_original.wav").read_bytes())

    def test_invalid_gain_stops_before_cache_or_com(self):
        for raw in ("nan", "inf", "-1", "19"):
            with self.subTest(raw=raw), patch.object(cli, "prepare_cache") as cache, \
                    patch("speech_backend.list_local_voices") as voices, redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit):
                    cli.main(["--gain-db", raw, "--no-play"])
                cache.assert_not_called()
                voices.assert_not_called()

    def test_list_only_never_creates_a_run_or_plays(self):
        with patch.object(cli, "prepare_cache"), \
                patch("speech_backend.list_local_voices", return_value=VOICES), \
                patch.object(cli, "project_work_path") as path, \
                patch.object(cli, "render_sapi_wav") as render, \
                patch.object(cli, "audition") as player, redirect_stdout(io.StringIO()) as text:
            self.assertEqual(cli.main(["--list-voices"]), 0)
        self.assertIn("Synthetic Tracy", text.getvalue())
        for method in (path, render, player):
            method.assert_not_called()

    def test_voice_name_requires_unique_match_and_explicit_auto(self):
        self.assertIsNone(cli.select_voice(VOICES, "auto"))
        self.assertEqual(cli.select_voice(VOICES, "tracy"), "fake-tracy")
        for choice in ("", "Missing"):
            with self.assertRaises(ValueError):
                cli.select_voice(VOICES, choice)
        with self.assertRaises(ValueError):
            cli.select_voice(VOICES * 2, "Tracy")

    def test_audition_order_and_early_quit(self):
        variants = [{"gain_db": gain, "output": str(self.folder / f"{gain}.wav")} for gain in (0, 6, 12)]
        player, stopper = Mock(), Mock()
        with redirect_stdout(io.StringIO()):
            self.assertEqual(cli.audition(variants, prompt=Mock(side_effect=["", "", "q"]),
                                          player=player, stopper=stopper), [0, 6])
        self.assertEqual([call.args[0].name for call in player.call_args_list], ["0.wav", "6.wav"])
        stopper.assert_called_once()
        player.reset_mock()
        stopper.reset_mock()
        with redirect_stdout(io.StringIO()):
            self.assertEqual(cli.audition(variants, prompt=lambda _: "q", player=player, stopper=stopper), [])
        player.assert_not_called()
        stopper.assert_not_called()

    def test_interrupted_play_keeps_attempted_and_completed_gains(self):
        variants = [{"gain_db": gain, "output": str(self.folder / f"{gain}.wav")} for gain in (0, 6)]
        playback = {"attempted": [], "completed": []}
        stopper = Mock()
        with self.assertRaises(KeyboardInterrupt), redirect_stdout(io.StringIO()):
            cli.audition(variants, prompt=lambda _: "", player=Mock(side_effect=[None, KeyboardInterrupt()]),
                         stopper=stopper, playback=playback)
        self.assertEqual(playback, {"attempted": [0, 6], "completed": [0]})
        stopper.assert_called_once()

    def test_main_writes_partial_play_report_on_interrupt(self):
        def interrupt(variants, *, playback):
            playback["attempted"].extend([0, 6])
            playback["completed"].append(0)
            raise KeyboardInterrupt
        cache, paths, voices, render = self.main_patches()
        with cache, paths, voices, render, patch.object(cli, "audition", side_effect=interrupt), \
                redirect_stdout(io.StringIO()), self.assertRaises(KeyboardInterrupt):
            cli.main(["--gain-db", "6"])
        report = json.loads((self.run / "report.json").read_text(encoding="utf-8"))
        self.assertTrue(report["speaker_playback"])
        self.assertEqual(report["attempted_gains_db"], [0, 6])
        self.assertEqual(report["played_gains_db"], [0])
        self.assertEqual(report["playback_status"], "interrupted_or_failed")

    def test_render_stream_format_output_and_release_order(self):
        events = []
        class Stream:
            Format = SimpleNamespace(Type=None)
            def Open(inner, path, mode, events_enabled):
                self.assertEqual((inner.Format.Type, mode, events_enabled), (22, 3, False))
                inner.path = Path(path)
            def Close(inner):
                events.append("stream-close")
        class Engine:
            def __init__(inner):
                inner._voice = SimpleNamespace()
                inner.voice_name, inner.voice_id = "Synthetic", "synthetic"
            def set_voice(inner, voice_id):
                events.append(("voice", voice_id))
            def set_style(inner, style):
                events.append(("style", style))
            def say(inner, text):
                self.assertFalse(inner._voice.AllowAudioOutputFormatChangesOnNextSet)
                self.assertIs(inner._voice.AudioOutputStream, stream)
            def runAndWait(inner):
                write_wav(stream.path)
            def close(inner):
                events.append("engine-close")
        stream = Stream()
        result = cli.render_sapi_wav(self.folder / "render.wav", "fake-tracy", "friendly", "测试。",
                                     engine_factory=Engine,
                                     client_loader=lambda: SimpleNamespace(CreateObject=lambda *a, **k: stream))
        self.assertEqual(result["actual_voice"], "Synthetic")
        self.assertEqual(events[-2:], ["stream-close", "engine-close"])

    def test_synthesis_failure_is_detached_before_engine_teardown(self):
        class Stream:
            Format = SimpleNamespace(Type=None)
            def Open(inner, *args):
                pass
            def Close(inner):
                pass
        engine = Mock()
        engine._voice = SimpleNamespace()
        engine.say.side_effect = ValueError("synthetic synthesis failure")
        def close():
            self.assertIsNone(sys.exc_info()[0])
        engine.close.side_effect = close
        with self.assertRaisesRegex(ValueError, "synthetic synthesis failure"):
            cli.render_sapi_wav(self.folder / "failed.wav", None, "friendly", "测试。",
                                engine_factory=lambda: engine,
                                client_loader=lambda: SimpleNamespace(CreateObject=lambda *a, **k: Stream()))
        engine.close.assert_called_once()


if __name__ == "__main__":
    unittest.main()
