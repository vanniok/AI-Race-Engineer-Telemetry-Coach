# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
"""No real COM or sound: all speech objects and apartments are injected."""
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import speech_backend
from speech_backend import WindowsSapiSpeech, create_speech_engine


class FakeCom:
    def __init__(self):
        self.events = []

    def initialize(self):
        self.events.append(("initialize", threading.get_ident()))

    def uninitialize(self):
        self.events.append(("uninitialize", threading.get_ident()))


class Token:
    def __init__(self, name, language):
        self.name = name
        self.language = language
        self.Id = name

    def GetDescription(self):
        return self.name

    def GetAttribute(self, name):
        return self.language


class Tokens:
    def __init__(self, values):
        self.values = values
        self.Count = len(values)

    def Item(self, index):
        return self.values[index]


class FakeVoice:
    def __init__(self, tokens=None):
        self.tokens = tokens or [Token("English", "409"), Token("Mandarin", "804")]
        self.Voice = self.tokens[0]
        self.spoken = []
        self.done = True

    def GetVoices(self):
        return Tokens(self.tokens)

    def Speak(self, text, flags):
        if text == "" and flags != 3:
            raise RuntimeError("fake SAPI rejects synchronous empty-text purge")
        self.spoken.append((text, flags, threading.get_ident()))
        return len(self.spoken)

    def WaitUntilDone(self, timeout):
        assert timeout == 0
        return self.done


class NativeSpeechTests(unittest.TestCase):
    def make_engine(self, voice=None, **kwargs):
        voice = voice or FakeVoice()
        com = FakeCom()
        engine = WindowsSapiSpeech(voice_factory=lambda: voice, com_api=com, **kwargs)
        self.addCleanup(engine.close)
        return engine, voice, com

    def test_three_consecutive_utterances_are_synchronous_plain_text(self):
        engine, voice, _ = self.make_engine()
        for text in ("第一句", "第二句", "第三句"):
            engine.say(text)
            engine.runAndWait()
        self.assertEqual([(t, f) for t, f, _ in voice.spoken],
                         [("第一句", 16), ("第二句", 16), ("第三句", 16)])
        self.assertEqual(voice.SynchronousSpeakTimeout, 15000)
        self.assertEqual(engine.voice_name, "Mandarin")
        self.assertIn("SAPI", engine.backend_name)

    def test_mainland_chinese_preferred_over_other_chinese(self):
        voice = FakeVoice([Token("English", "409"), Token("Taiwan", "404"),
                           Token("Mainland", "804;409")])
        engine, voice, _ = self.make_engine(voice)
        self.assertEqual(engine.voice_name, "Mainland")

    def test_other_chinese_used_when_mainland_unavailable(self):
        engine, _, _ = self.make_engine(FakeVoice([Token("English", "409"), Token("Taiwan", "404")]))
        self.assertEqual(engine.voice_name, "Taiwan")

    def test_system_default_retained_without_chinese_voice(self):
        engine, _, _ = self.make_engine(FakeVoice([Token("English", "409")]))
        self.assertEqual(engine.voice_name, "English")

    def test_synchronous_timeout_purges_and_is_reported(self):
        engine, voice, _ = self.make_engine()
        voice.done = False
        engine.say("timeout")
        with self.assertRaises(TimeoutError):
            engine.runAndWait()
        self.assertEqual([(t, f) for t, f, _ in voice.spoken], [("timeout", 16), ("", 3)])
        voice.done = True
        engine.say("recovered")
        engine.runAndWait()
        self.assertEqual(voice.spoken[-1][:2], ("recovered", 16))

    def test_speak_error_is_not_silently_swallowed(self):
        engine, voice, _ = self.make_engine()
        original = voice.Speak

        def broken(text, flags):
            if text:
                raise RuntimeError("fake device failure")
            return original(text, flags)

        voice.Speak = broken
        engine.say("test")
        with self.assertRaisesRegex(RuntimeError, "device failure"):
            engine.runAndWait()
        self.assertEqual(voice.spoken[-1][:2], ("", 3))

    def test_stop_drops_pending_text_and_close_balances_com_once(self):
        engine, voice, com = self.make_engine()
        engine.say("discard")
        engine.stop()
        engine.runAndWait()
        engine.close()
        engine.close()
        self.assertNotIn("discard", [entry[0] for entry in voice.spoken])
        self.assertEqual([event[0] for event in com.events], ["initialize", "uninitialize"])
        self.assertTrue(all(event[1] == threading.get_ident() for event in com.events))
        self.assertIsNone(engine._voice)
        with self.assertRaises(RuntimeError):
            engine.say("closed")

    def test_factory_failure_uninitializes_com(self):
        com = FakeCom()
        with self.assertRaisesRegex(RuntimeError, "factory failed"):
            WindowsSapiSpeech(voice_factory=Mock(side_effect=RuntimeError("factory failed")), com_api=com)
        self.assertEqual([event[0] for event in com.events], ["initialize", "uninitialize"])

    def test_close_releases_com_even_if_purging_fails(self):
        engine, voice, com = self.make_engine()
        voice.done = False
        voice.Speak = Mock(side_effect=RuntimeError("purge failed"))
        with self.assertRaisesRegex(RuntimeError, "purge failed"):
            engine.close()
        self.assertIsNone(engine._voice)
        self.assertEqual([event[0] for event in com.events], ["initialize", "uninitialize"])
        engine.close()

    def test_idle_close_and_pending_text_stop_do_not_invoke_sapi_speak(self):
        engine, voice, com = self.make_engine()
        engine.say("never started")
        engine.stop()
        engine.close()
        self.assertEqual(voice.spoken, [])
        self.assertEqual([event[0] for event in com.events], ["initialize", "uninitialize"])

    def test_active_stop_uses_only_standard_async_purge(self):
        engine, voice, _ = self.make_engine()
        voice.done = False
        engine.stop()
        self.assertEqual([(text, flags) for text, flags, _ in voice.spoken], [("", 3)])
        voice.done = True

    def test_fake_reproduces_synchronous_empty_purge_incompatibility(self):
        voice = FakeVoice()
        with self.assertRaisesRegex(RuntimeError, "synchronous empty-text"):
            voice.Speak("", 18)
        voice.Speak("", 3)
        self.assertEqual([(text, flags) for text, flags, _ in voice.spoken], [("", 3)])

    def test_voice_configuration_failure_releases_com(self):
        com = FakeCom()
        voice = FakeVoice()
        voice.GetVoices = Mock(side_effect=RuntimeError("enumeration failed"))
        with self.assertRaisesRegex(RuntimeError, "enumeration failed"):
            WindowsSapiSpeech(voice_factory=lambda: voice, com_api=com)
        self.assertEqual([event[0] for event in com.events], ["initialize", "uninitialize"])

    def test_failed_com_initialization_does_not_uninitialize_unowned_scope(self):
        com = FakeCom()
        com.initialize = Mock(side_effect=RuntimeError("COM failed"))
        voice_factory = Mock()
        with self.assertRaises(RuntimeError):
            WindowsSapiSpeech(voice_factory=voice_factory, com_api=com)
        voice_factory.assert_not_called()
        self.assertEqual(com.events, [])

    def test_calls_on_other_threads_are_rejected(self):
        engine, _, com = self.make_engine()
        errors = []

        def wrong_thread():
            for operation in (lambda: engine.say("wrong"), engine.runAndWait, engine.stop, engine.close):
                try:
                    operation()
                except RuntimeError as error:
                    errors.append(error)

        thread = threading.Thread(target=wrong_thread)
        thread.start()
        thread.join(1)
        self.assertEqual(len(errors), 4)
        self.assertEqual(len(com.events), 1)

    def test_invalid_timeout_and_empty_text_are_rejected(self):
        for timeout in (0, -1, True, 1.5):
            with self.assertRaises(ValueError):
                WindowsSapiSpeech(voice_factory=FakeVoice, com_api=FakeCom(), timeout_ms=timeout)
        engine, _, _ = self.make_engine()
        for text in (None, "", "   "):
            with self.assertRaises(ValueError):
                engine.say(text)

    def test_profiles_change_native_rate_volume_and_synchronous_pitch(self):
        engine, voice, _ = self.make_engine()
        delivered = []
        original = voice.Speak

        def record(text, flags):
            delivered.append((voice.Rate, voice.Volume, text, flags))
            return original(text, flags)

        voice.Speak = record
        for style in ("friendly", "engineer", "friendly"):
            engine.set_style(style)
            engine.say("同一句话，用不同语气。")
            engine.runAndWait()
        self.assertEqual(delivered, [
            (-1, 85, '<pitch middle="2">同一句话，用不同语气。</pitch>', 8),
            (1, 100, '<pitch middle="0">同一句话，用不同语气。</pitch>', 8),
            (-1, 85, '<pitch middle="2">同一句话，用不同语气。</pitch>', 8),
        ])
        self.assertTrue(all(flags & 1 == 0 for *_, flags in delivered))

    def test_profile_xml_cannot_interpret_input_as_sapi_markup(self):
        engine, voice, _ = self.make_engine()
        engine.set_style("friendly")
        engine.say('<voice required="Gender=Male">A & B</voice>')
        engine.runAndWait()
        self.assertEqual(voice.spoken[0][:2],
                         ('<pitch middle="2">&lt;voice required="Gender=Male"&gt;'
                          'A &amp; B&lt;/voice&gt;</pitch>', 8))

    def test_invalid_profile_does_not_replace_previous_delivery(self):
        engine, voice, _ = self.make_engine()
        engine.set_style("friendly")
        with self.assertRaises(ValueError):
            engine.set_style("<pitch middle='10'>")
        self.assertEqual((voice.Rate, voice.Volume), (-1, 85))
        engine.say("still friendly")
        engine.runAndWait()
        self.assertIn('middle="2"', voice.spoken[0][0])


class ImportAndFallbackTests(unittest.TestCase):
    def test_first_comtypes_import_is_balanced_on_importing_thread(self):
        local = threading.local()
        events = []
        fake_module = object()

        class ImportCom:
            def is_initialized(self):
                return getattr(local, "initialized", False)

            def uninitialize(self):
                events.append(("uninitialize", threading.get_ident()))
                local.initialized = False

        def import_client(name):
            self.assertEqual(name, "comtypes.client")
            local.initialized = True  # Simulate comtypes' first-import initialization.
            events.append(("import", threading.get_ident()))
            return fake_module

        with patch.object(speech_backend, "_COMTYPES_CLIENT", None), \
                patch.object(speech_backend, "_Ole32ComApi", ImportCom), \
                patch.object(speech_backend.importlib, "import_module", side_effect=import_client):
            self.assertIs(speech_backend._load_comtypes_client(), fake_module)
            self.assertIs(speech_backend._load_comtypes_client(), fake_module)
        self.assertEqual([event[0] for event in events], ["import", "uninitialize"])
        self.assertEqual(events[0][1], events[1][1])
        self.assertNotEqual(events[0][1], threading.get_ident())

    def test_already_imported_comtypes_does_not_uninitialize_another_threads_apartment(self):
        api = SimpleNamespace(is_initialized=lambda: False, uninitialize=Mock())
        with patch.object(speech_backend, "_COMTYPES_CLIENT", None), \
                patch.object(speech_backend, "_Ole32ComApi", return_value=api), \
                patch.object(speech_backend.importlib, "import_module", return_value=object()):
            speech_backend._load_comtypes_client()
        api.uninitialize.assert_not_called()

    def test_partial_import_failure_still_balances_automatic_com(self):
        local = threading.local()
        events = []

        class ImportCom:
            def is_initialized(self):
                return getattr(local, "initialized", False)

            def uninitialize(self):
                local.initialized = False
                events.append("uninitialize")

        def fail(_):
            local.initialized = True
            raise RuntimeError("partial import")

        with patch.object(speech_backend, "_COMTYPES_CLIENT", None), \
                patch.object(speech_backend, "_Ole32ComApi", ImportCom), \
                patch.object(speech_backend.importlib, "import_module", side_effect=fail):
            with self.assertRaisesRegex(RuntimeError, "Could not load"):
                speech_backend._load_comtypes_client()
        self.assertEqual(events, ["uninitialize"])

    def test_platform_factory_chooses_native_windows_adapter(self):
        with patch.object(speech_backend.sys, "platform", "win32"), \
                patch.object(speech_backend, "WindowsSapiSpeech", return_value="native") as native:
            self.assertEqual(create_speech_engine(), "native")
        native.assert_called_once_with()

    def test_nonwindows_voice_fails_clearly_without_loading_dependencies(self):
        with patch.object(speech_backend.sys, "platform", "linux"), \
                patch.object(speech_backend.importlib, "import_module") as loader:
            with self.assertRaisesRegex(RuntimeError, "Windows SAPI"):
                create_speech_engine()
        loader.assert_not_called()


if __name__ == "__main__":
    unittest.main()
