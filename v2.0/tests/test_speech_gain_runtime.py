# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
"""Gain runtime checks use only injected COM, synthetic PCM and fake players."""
from array import array
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch
import wave

import speech_gain
from speech_gain import WindowsGainSpeech, create_gain_speech_engine


class FakeCom:
    def __init__(self, events):
        self.events = events

    def initialize(self):
        self.events.append("initialize")

    def uninitialize(self):
        self.events.append("uninitialize")


class FakeToken:
    Id = "synthetic-mandarin"

    def GetDescription(self):
        return "Synthetic Mandarin"

    def GetAttribute(self, name):
        return "804" if name == "Language" else "Female"


class FakeVoice:
    def __init__(self, events):
        self.events = events
        self.Voice = FakeToken()
        self.AudioOutputStream = None
        self.AllowAudioOutputFormatChangesOnNextSet = True
        self.spoken = []
        self.device_spoken = []
        self.samples = (100, -100, 1000, -1000, 30000, -30000)
        self.sample_rate = 22050
        self.done = True
        self.fail_synthesis = False

    def GetVoices(self):
        return SimpleNamespace(Count=1, Item=lambda index: self.Voice)

    def Speak(self, text, flags):
        self.spoken.append((text, flags))
        if not text:
            return
        self.events.append("synthesize" if self.AudioOutputStream is not None else "direct")
        if self.fail_synthesis:
            raise RuntimeError("injected synthesis failure")
        if self.AudioOutputStream is None:
            self.device_spoken.append((text, flags))
            return
        with wave.open(str(self.AudioOutputStream.path), "wb") as output:
            output.setparams((1, 2, self.sample_rate, 0, "NONE", "not compressed"))
            samples = array("h", self.samples)
            if speech_gain.sys.byteorder != "little":
                samples.byteswap()
            output.writeframes(samples.tobytes())

    def WaitUntilDone(self, timeout):
        return self.done


class FakeStream:
    def __init__(self, events, voice):
        self.events = events
        self.voice = voice
        self.Format = SimpleNamespace(Type=None)
        self.path = None
        self.fail_open = False
        self.fail_close = False

    def Open(self, path, mode, events):
        assert (mode, events) == (3, False)
        self.path = Path(path)
        self.path.touch(exist_ok=False)
        self.events.append("open")
        if self.fail_open:
            raise RuntimeError("injected stream open failure")

    def Close(self):
        assert self.voice.AudioOutputStream is None
        self.events.append("close")
        if self.fail_close:
            raise RuntimeError("injected stream close failure")


class SpeechGainRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="speech-gain-mock-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name) / "runtime_audio"
        self.events = []
        self.voice = FakeVoice(self.events)
        self.streams = []
        self.player = Mock(side_effect=lambda data: self.events.append("play"))
        self.stopper = Mock()

        def create_stream(name, dynamic):
            self.assertEqual((name, dynamic), ("SAPI.SpFileStream", True))
            stream = FakeStream(self.events, self.voice)
            self.streams.append(stream)
            return stream

        self.client = SimpleNamespace(CreateObject=Mock(side_effect=create_stream))
        self.loader = Mock(return_value=self.client)
        self.engine = WindowsGainSpeech(
            voice_factory=lambda: self.voice, com_api=FakeCom(self.events),
            client_loader=self.loader, player=self.player, stopper=self.stopper,
            runtime_root=self.root,
        )
        self.addCleanup(self.engine.close)

    def assert_no_sentence_files(self):
        self.assertFalse(self.root.exists() and any(self.root.iterdir()))

    def test_zero_gain_preserves_original_synchronous_device_path(self):
        self.engine.say("原始音量")
        current = Mock(return_value=True)
        self.assertTrue(self.engine.speak_prepared(current))
        self.assertEqual(self.voice.device_spoken, [("原始音量", 16)])
        current.assert_called_once_with()
        self.loader.assert_not_called()
        self.player.assert_not_called()
        self.assertFalse(self.root.exists())

    def test_all_gain_choices_amplify_pcm_without_direct_sapi_playback(self):
        for gain, expected_small_sample in ((18, 794), (21, 1122), (24, 1585)):
            with self.subTest(gain=gain):
                self.engine.set_gain_db(gain)
                self.engine.say("增益测试")
                self.engine.runAndWait()
                data = self.player.call_args.args[0]
                self.assertIsInstance(data, bytes)
                with wave.open(BytesIO(data), "rb") as audio:
                    self.assertEqual((audio.getnchannels(), audio.getsampwidth(), audio.getframerate()),
                                     (1, 2, 22050))
                    samples = array("h", audio.readframes(audio.getnframes()))
                    if speech_gain.sys.byteorder != "little":
                        samples.byteswap()
                self.assertEqual(samples[0], expected_small_sample)
                self.assertEqual(samples[0], -samples[1])
                self.assertLess(max(abs(value) for value in samples), 32767)
                self.assertEqual(self.streams[-1].Format.Type, 22)
                self.assertIsNone(self.voice.AudioOutputStream)
                self.assertTrue(self.voice.AllowAudioOutputFormatChangesOnNextSet)
                self.assert_no_sentence_files()
        self.assertEqual(self.voice.device_spoken, [])
        self.assertEqual(self.player.call_count, 3)

    def test_gain_validation_rejects_unoffered_and_noninteger_values(self):
        self.engine.set_gain_db(21)
        for invalid in (True, False, 18.0, "18", 6, -1, 25, None):
            with self.subTest(value=invalid), self.assertRaises(ValueError):
                self.engine.set_gain_db(invalid)
        self.assertEqual(self.engine.gain_db, 21)

    def test_gain_keeps_the_existing_voice_and_escaped_style_xml(self):
        self.engine.set_voice("synthetic-mandarin")
        self.engine.set_style("friendly")
        self.engine.set_gain_db(18)
        self.engine.say("A & <voice>中文</voice>")
        self.engine.runAndWait()
        self.assertEqual((self.voice.Rate, self.voice.Volume), (-1, 85))
        self.assertEqual(self.voice.spoken[0],
                         ('<pitch middle="2">A &amp; &lt;voice&gt;中文&lt;/voice&gt;</pitch>', 8))
        self.assertEqual(self.engine.voice_name, "Synthetic Mandarin")

    def test_already_stale_sentence_is_dropped_before_synthesis(self):
        self.engine.set_gain_db(18)
        self.engine.say("过期")
        self.assertFalse(self.engine.speak_prepared(lambda: False))
        self.loader.assert_not_called()
        self.player.assert_not_called()
        self.assertFalse(self.root.exists())
        self.assertIsNone(self.engine._pending)

    def test_expiry_is_rechecked_after_synthesis_and_dsp_before_playing(self):
        self.engine.set_gain_db(24)
        self.engine.say("合成期间过期")
        real_process = speech_gain.process_wav

        def process(*args):
            result = real_process(*args)
            self.events.append("dsp")
            return result

        def is_current():
            self.events.append("check")
            return "dsp" not in self.events

        with patch.object(speech_gain, "process_wav", side_effect=process):
            self.assertFalse(self.engine.speak_prepared(is_current))
        self.assertEqual(self.events, ["initialize", "check", "open", "synthesize", "close", "dsp", "check"])
        self.player.assert_not_called()
        self.assertEqual(self.voice.device_spoken, [])
        self.assert_no_sentence_files()
        self.assertIsNone(self.engine._pending)

    def test_zero_gain_stale_sentence_never_reaches_sapi_device(self):
        self.engine.say("原始音量也应丢弃")
        self.assertFalse(self.engine.speak_prepared(lambda: False))
        self.assertEqual(self.voice.spoken, [])

    def test_empty_pending_returns_dropped_and_does_not_consult_callback(self):
        current = Mock(return_value=True)
        self.assertFalse(self.engine.speak_prepared(current))
        current.assert_not_called()

    def test_switching_back_to_zero_gain_restores_original_output(self):
        self.engine.set_gain_db(18)
        self.engine.say("放大")
        self.engine.runAndWait()
        self.engine.set_gain_db(0)
        self.engine.say("原始")
        self.engine.runAndWait()
        self.assertEqual(self.voice.device_spoken, [("原始", 16)])
        self.assertEqual(self.loader.call_count, 1)
        self.assertEqual(self.player.call_count, 1)

    def test_stop_discards_pending_without_creating_files_or_touching_device(self):
        self.engine.set_gain_db(18)
        self.engine.say("取消")
        self.engine.stop()
        self.engine.runAndWait()
        self.player.assert_not_called()
        self.stopper.assert_not_called()
        self.assertEqual(self.voice.spoken, [])
        self.assertFalse(self.root.exists())

    def test_player_failure_cleans_files_and_does_not_repeat_sentence(self):
        self.engine.set_gain_db(18)
        self.engine.say("播放失败")
        self.player.side_effect = RuntimeError("injected player failure")
        with self.assertRaisesRegex(RuntimeError, "player failure"):
            self.engine.runAndWait()
        self.assertIsNone(self.voice.AudioOutputStream)
        self.assertFalse(self.engine._playing)
        self.assert_no_sentence_files()
        self.player.reset_mock()
        self.engine.runAndWait()
        self.player.assert_not_called()

    def test_synthesis_failure_restores_stream_cleans_files_and_requires_rebuild(self):
        self.engine.set_gain_db(18)
        self.engine.say("合成失败")
        self.voice.fail_synthesis = True
        with self.assertRaisesRegex(RuntimeError, "synthesis failure"):
            self.engine.runAndWait()
        self.assertIsNone(self.voice.AudioOutputStream)
        self.assertIn("close", self.events)
        self.player.assert_not_called()
        self.assert_no_sentence_files()
        with self.assertRaisesRegex(RuntimeError, "recreate"):
            self.engine.say("必须重建")
        self.engine.close()
        self.assertEqual(self.events[-1], "uninitialize")
        self.engine.close()
        self.assertEqual(self.events.count("uninitialize"), 1)

    def test_partial_open_failure_still_closes_stream_and_cleans_files(self):
        original = self.client.CreateObject.side_effect

        def fail_open(*args, **kwargs):
            stream = original(*args, **kwargs)
            stream.fail_open = True
            return stream

        self.client.CreateObject.side_effect = fail_open
        self.engine.set_gain_db(18)
        self.engine.say("打开失败")
        with self.assertRaisesRegex(RuntimeError, "stream open failure"):
            self.engine.runAndWait()
        self.assertIn("close", self.events)
        self.player.assert_not_called()
        self.assert_no_sentence_files()

    def test_stream_close_failure_never_plays_and_does_not_leak_temp_files(self):
        original = self.client.CreateObject.side_effect

        def fail_close(*args, **kwargs):
            stream = original(*args, **kwargs)
            stream.fail_close = True
            return stream

        self.client.CreateObject.side_effect = fail_close
        self.engine.set_gain_db(18)
        self.engine.say("关闭失败")
        with self.assertRaisesRegex(RuntimeError, "stream close failure"):
            self.engine.runAndWait()
        self.assertIsNone(self.voice.AudioOutputStream)
        self.player.assert_not_called()
        self.assert_no_sentence_files()

    def test_dsp_failure_cleans_files_without_calling_player(self):
        self.engine.set_gain_db(21)
        self.engine.say("处理失败")
        with patch.object(speech_gain, "process_wav", side_effect=ValueError("injected DSP failure")):
            with self.assertRaisesRegex(ValueError, "DSP failure"):
                self.engine.runAndWait()
        self.player.assert_not_called()
        self.assert_no_sentence_files()

    def test_unsupported_sapi_format_is_rejected_before_device_playback(self):
        self.voice.sample_rate = 16000
        self.engine.set_gain_db(21)
        self.engine.say("格式错误")
        with self.assertRaisesRegex(ValueError, "22050"):
            self.engine.runAndWait()
        self.player.assert_not_called()
        self.assert_no_sentence_files()

    def test_size_limit_rejects_source_before_loading_dsp(self):
        self.engine.set_gain_db(18)
        self.engine.say("大小限制")
        with patch.object(speech_gain, "_MAX_WAV_BYTES", 20), \
                patch.object(speech_gain, "process_wav") as process:
            with self.assertRaisesRegex(ValueError, "size limit"):
                self.engine.runAndWait()
        process.assert_not_called()
        self.player.assert_not_called()
        self.assert_no_sentence_files()

    def test_default_runtime_root_stays_within_application(self):
        application = Path(self.temporary.name) / "portable_app"
        application.mkdir()
        self.engine._runtime_root = None
        self.engine.set_gain_db(18)
        self.engine.say("便携路径")
        with patch.object(speech_gain, "app_root", return_value=application):
            self.engine.runAndWait()
        root = application / "data" / "runtime_audio"
        self.assertTrue(root.is_dir())
        self.assertEqual(list(root.iterdir()), [])

    def test_all_added_operations_reject_calls_on_other_threads(self):
        errors = []

        def wrong_thread():
            for operation in (lambda: self.engine.set_gain_db(18),
                              lambda: self.engine.speak_prepared(lambda: True),
                              self.engine.runAndWait, self.engine.stop, self.engine.close):
                try:
                    operation()
                except RuntimeError as error:
                    errors.append(str(error))

        thread = threading.Thread(target=wrong_thread)
        thread.start()
        thread.join(1)
        self.assertEqual(len(errors), 5)
        self.assertEqual(self.events, ["initialize"])

    def test_windows_factory_returns_gain_engine(self):
        with patch.object(speech_gain.sys, "platform", "win32"), \
                patch.object(speech_gain, "WindowsGainSpeech", return_value="gain-engine") as factory:
            self.assertEqual(create_gain_speech_engine(), "gain-engine")
        factory.assert_called_once_with()

    def test_other_platforms_keep_original_speech_factory(self):
        with patch.object(speech_gain.sys, "platform", "linux"), \
                patch.object(speech_gain, "create_speech_engine", return_value="fallback") as factory:
            self.assertEqual(create_gain_speech_engine(), "fallback")
        factory.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
