# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
"""Installed-voice selection uses injected COM and speakers; never emits audio."""
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
import weakref

from coach_engine import CoachEngine, SpeechTicket, _SpeechWorker, run_voice_test
import speech_backend
from speech_backend import WindowsSapiSpeech, list_local_voices


class Token:
    def __init__(self, token_id, name, language, gender="Female"):
        self.Id = token_id
        self.name = name
        self.language = language
        self.gender = gender

    def GetDescription(self):
        return self.name

    def GetAttribute(self, attribute):
        return {"Language": self.language, "Gender": self.gender}[attribute]


def installed_tokens():
    return [Token("local-zira", "Zira", "409"),
            Token("local-tracy", "Tracy", "C04"),
            Token("local-huihui", "Huihui", "804"),
            Token("local-male", "Male Chinese", "804", "Male")]


class Voice:
    def __init__(self, tokens=None):
        self.tokens = installed_tokens() if tokens is None else tokens
        self.Voice = self.tokens[0]
        self.spoken = []

    def GetVoices(self):
        return SimpleNamespace(Count=len(self.tokens), Item=self.tokens.__getitem__)

    def Speak(self, text, flags):
        self.spoken.append((text, flags, self.Voice.Id))

    def WaitUntilDone(self, timeout):
        return True


class Com:
    def __init__(self):
        self.events = []

    def initialize(self):
        self.events.append(("initialize", threading.get_ident()))

    def uninitialize(self):
        self.events.append(("uninitialize", threading.get_ident()))


class EnumerationTests(unittest.TestCase):
    def test_only_female_scalar_records_sorted_with_mainland_chinese_default(self):
        voice = Voice()
        com = Com()
        records = list_local_voices(voice_factory=lambda: voice, com_api=com)
        self.assertEqual([item["name"] for item in records], ["Huihui", "Tracy", "Zira"])
        self.assertEqual([item["language"] for item in records], ["804", "C04", "409"])
        self.assertEqual([item["default"] for item in records], [True, False, False])
        self.assertTrue(all(isinstance(value, (str, bool))
                            for record in records for value in record.values()))
        self.assertEqual(voice.spoken, [])
        self.assertEqual([kind for kind, _ in com.events], ["initialize", "uninitialize"])
        self.assertTrue(all(owner == threading.get_ident() for _, owner in com.events))

    def test_all_com_objects_are_released_before_enumeration_uninitializes(self):
        references = []

        def factory():
            voice = Voice()
            references.extend(weakref.ref(item) for item in (voice, *voice.tokens))
            return voice

        class ReleasingCom(Com):
            def uninitialize(inner):
                self.assertTrue(all(reference() is None for reference in references))
                super().uninitialize()

        records = list_local_voices(voice_factory=factory, com_api=ReleasingCom())
        self.assertEqual(len(records), 3)

    def test_enumeration_uses_current_background_thread_and_returns_no_proxies(self):
        com = Com()
        result = []
        thread = threading.Thread(target=lambda: result.extend(list_local_voices(
            voice_factory=Voice, com_api=com)))
        thread.start()
        thread.join(1)
        self.assertFalse(thread.is_alive())
        self.assertEqual(len(result), 3)
        self.assertEqual(len({owner for _, owner in com.events}), 1)
        self.assertNotEqual(com.events[0][1], threading.get_ident())

    def test_failing_enumeration_also_releases_proxies_before_uninitializing(self):
        references = []

        class FailingTokens:
            Count = 2

            def __init__(self):
                self.token = Token("local-huihui", "Huihui", "804")
                references.extend(weakref.ref(item) for item in (self, self.token))

            def Item(self, index):
                if index:
                    raise RuntimeError("token enumeration failed")
                return self.token

        class FailingVoice:
            Voice = None

            def __init__(self):
                references.append(weakref.ref(self))

            def GetVoices(self):
                return FailingTokens()

        class ReleasingCom(Com):
            def uninitialize(inner):
                self.assertTrue(all(reference() is None for reference in references))
                super().uninitialize()

        with self.assertRaisesRegex(RuntimeError, "token enumeration failed"):
            list_local_voices(voice_factory=FailingVoice, com_api=ReleasingCom())

    def test_factory_error_balances_com_without_playing(self):
        com = Com()
        with self.assertRaisesRegex(RuntimeError, "factory failed"):
            list_local_voices(voice_factory=Mock(side_effect=RuntimeError("factory failed")),
                              com_api=com)
        self.assertEqual([kind for kind, _ in com.events], ["initialize", "uninitialize"])

    def test_unowned_initialization_failure_does_not_uninitialize(self):
        com = Com()
        com.initialize = Mock(side_effect=RuntimeError("COM failed"))
        factory = Mock()
        with self.assertRaisesRegex(RuntimeError, "COM failed"):
            list_local_voices(voice_factory=factory, com_api=com)
        factory.assert_not_called()
        self.assertEqual(com.events, [])

    def test_no_real_windows_library_is_loaded_on_other_platforms(self):
        with patch.object(speech_backend.sys, "platform", "linux"), \
                patch.object(speech_backend, "_load_comtypes_client") as load:
            self.assertEqual(list_local_voices(), [])
        load.assert_not_called()


class NativeSelectionTests(unittest.TestCase):
    def engine(self, voice=None):
        voice = Voice() if voice is None else voice
        engine = WindowsSapiSpeech(voice_factory=lambda: voice, com_api=Com())
        self.addCleanup(engine.close)
        return engine, voice

    def test_explicit_voice_is_independent_of_style_and_none_restores_chinese(self):
        engine, voice = self.engine()
        self.assertEqual(engine.voice_id, "local-huihui")
        self.assertTrue(engine.set_voice("local-tracy"))
        engine.set_style("engineer")
        engine.say("工程师")
        engine.runAndWait()
        self.assertEqual(voice.spoken[-1], ('<pitch middle="0">工程师</pitch>', 8, "local-tracy"))
        self.assertTrue(engine.set_voice("local-zira"))
        engine.set_style("friendly")
        engine.say("Friendly voice test.")
        engine.runAndWait()
        self.assertEqual(voice.spoken[-1],
                         ('<pitch middle="2">Friendly voice test.</pitch>', 8, "local-zira"))
        self.assertTrue(engine.set_voice(None))
        self.assertEqual(engine.voice_id, "local-huihui")
        self.assertEqual(engine.voice_name, "Huihui")

    def test_english_voice_cjk_falls_back_with_same_style_and_only_one_warning(self):
        engine, voice = self.engine()
        with self.assertLogs("speech_backend", level="WARNING") as captured:
            for text in ("中文驾驶播报", "下一条中文播报"):
                engine.set_voice("local-zira")
                self.assertEqual(engine.voice_language, "409")
                engine.set_style("friendly")
                engine.say(text)
                engine.runAndWait()
                self.assertEqual(engine.voice_language, "804")
                self.assertEqual(voice.spoken[-1],
                                 (f'<pitch middle="2">{text}</pitch>', 8, "local-huihui"))
                self.assertEqual((voice.Rate, voice.Volume), (-1, 85))
        self.assertEqual(len(captured.output), 1)
        self.assertIn("不支持中文", captured.output[0])
        engine.set_voice("local-zira")
        engine.say("English voice preview.")
        engine.runAndWait()
        self.assertEqual(voice.spoken[-1][2], "local-zira")

    def test_english_only_installation_rejects_cjk_before_sapi_speak(self):
        engine, voice = self.engine(Voice([Token("local-zira", "Zira", "409")]))
        engine.set_voice("local-zira")
        with self.assertRaisesRegex(RuntimeError, "未找到可用中文声线"):
            engine.say("中文不能静默假完成")
        engine.runAndWait()
        self.assertEqual(voice.spoken, [])
        engine.say("English still works.")
        engine.runAndWait()
        self.assertEqual(voice.spoken[-1], ("English still works.", 16, "local-zira"))

    def test_multilingual_voice_containing_chinese_does_not_fall_back(self):
        voice = Voice([Token("multi", "Multilingual", "409;804")])
        engine, _ = self.engine(voice)
        engine.say("多语声音保留中文")
        engine.runAndWait()
        self.assertEqual(voice.spoken[-1][2], "multi")

    def test_unknown_language_metadata_retains_existing_delivery_behavior(self):
        voice = Voice([Token("unknown", "System default", "")])
        engine, _ = self.engine(voice)
        engine.say("语言元数据未知")
        engine.runAndWait()
        self.assertEqual(voice.spoken[-1][2], "unknown")

    def test_missing_and_removed_voice_warn_and_fall_back_to_chinese(self):
        engine, voice = self.engine()
        engine.set_voice("local-tracy")
        voice.tokens = [token for token in voice.tokens if token.Id != "local-tracy"]
        with self.assertLogs("speech_backend", level="WARNING") as captured:
            self.assertFalse(engine.set_voice("local-tracy"))
        self.assertEqual(engine.voice_id, "local-huihui")
        self.assertIn("回退自动中文", "\n".join(captured.output))
        engine.say("仍可播放")
        engine.runAndWait()
        self.assertEqual(voice.spoken[-1], ("仍可播放", 16, "local-huihui"))

    def test_enumeration_error_during_selection_keeps_speech_available(self):
        engine, voice = self.engine()
        voice.GetVoices = Mock(side_effect=RuntimeError("enumeration unavailable"))
        with self.assertLogs("speech_backend", level="WARNING"):
            self.assertFalse(engine.set_voice("local-tracy"))
        engine.say("继续")
        engine.runAndWait()
        self.assertEqual(voice.spoken[-1][2], "local-huihui")

    def test_automatic_selection_prefers_female_when_chinese_rank_is_equal(self):
        tokens = [Token("male", "Male", "804", "Male"),
                  Token("female", "Female", "804")]
        engine, _ = self.engine(Voice(tokens))
        self.assertEqual(engine.voice_id, "female")

    def test_no_chinese_fallback_restores_initial_system_voice(self):
        engine, _ = self.engine(Voice([Token("first", "Default", "409"),
                                      Token("second", "Other", "809")]))
        engine.set_voice("second")
        engine.set_voice(None)
        self.assertEqual(engine.voice_id, "first")

    def test_cross_thread_voice_changes_are_rejected(self):
        engine, voice = self.engine()
        errors = []

        def other_thread():
            try:
                engine.set_voice("local-tracy")
            except RuntimeError as error:
                errors.append(error)

        thread = threading.Thread(target=other_thread)
        thread.start()
        thread.join(1)
        self.assertEqual(len(errors), 1)
        self.assertEqual(voice.Voice.Id, "local-huihui")


class WorkerSelectionTests(unittest.TestCase):
    def test_language_fallback_keeps_ticket_and_coach_voice_preference(self):
        entered = threading.Event()
        release = threading.Event()
        voices = []

        class BlockingVoice(Voice):
            def __init__(self):
                super().__init__()
                voices.append(self)

            def Speak(self, text, flags):
                super().Speak(text, flags)
                if "Hold this sentence" in text:
                    entered.set()
                    release.wait(1)

        coach = CoachEngine(speech_factory=lambda: WindowsSapiSpeech(
            voice_factory=BlockingVoice, com_api=Com()), cooldown_s=0)
        try:
            coach.set_voice_id("local-zira")
            self.assertTrue(coach.announce_feedback("Hold this sentence."))
            self.assertTrue(entered.wait(1))
            self.assertTrue(coach.announce_feedback("中文驾驶播报"))
            queued = list(coach._speech._queue.queue)[0]
            self.assertEqual(queued.voice_id, "local-zira")
            with self.assertLogs("speech_backend", level="WARNING"):
                release.set()
                self.assertTrue(queued.done.wait(1))
                self.assertEqual(queued.status, "completed")
            self.assertEqual(queued.voice_id, "local-zira")
            self.assertEqual(coach.voice_id, "local-zira")
            self.assertTrue(coach.announce_feedback("English uses the chosen voice again."))
            coach._speech._queue.join()
            self.assertEqual([voice_id for _, _, voice_id in voices[0].spoken],
                             ["local-zira", "local-huihui", "local-zira"])
        finally:
            release.set()
            self.assertTrue(coach.close(1))

    def test_tickets_freeze_voice_and_style_until_next_sentence(self):
        entered = threading.Event()
        release = threading.Event()
        events = []

        class Speaker:
            def set_voice(self, voice_id):
                self.voice_id = voice_id
                events.append(("voice", voice_id, threading.get_ident()))

            def set_style(self, style):
                self.style = style

            def say(self, text):
                events.append((text, (self.voice_id, self.style), threading.get_ident()))

            def runAndWait(self):
                entered.set()
                release.wait(1)

            def stop(self):
                pass

        coach = CoachEngine(speech_factory=Speaker, cooldown_s=0)
        try:
            coach.set_voice_id("local-huihui")
            coach.set_voice_style("friendly")
            self.assertTrue(coach.announce_feedback("当前"))
            self.assertTrue(entered.wait(1))
            self.assertTrue(coach.announce_feedback("已排队"))
            queued = list(coach._speech._queue.queue)[0]
            coach.set_voice_id("local-tracy")
            coach.set_voice_style("engineer")
            self.assertEqual((queued.voice_id, queued.style), ("local-huihui", "friendly"))
            release.set()
            coach._speech._queue.join()
            self.assertTrue(coach.announce_feedback("后续"))
            coach._speech._queue.join()
            self.assertEqual([(kind, value) for kind, value, _ in events if kind != "voice"],
                             [("当前", ("local-huihui", "friendly")),
                              ("已排队", ("local-huihui", "friendly")),
                              ("后续", ("local-tracy", "engineer"))])
            self.assertTrue(all(owner != threading.get_ident() for _, _, owner in events))
        finally:
            release.set()
            self.assertTrue(coach.close(1))

    def test_voice_test_applies_selected_voice_for_all_three_phrases_on_worker(self):
        events = []

        class Speaker:
            def set_voice(self, voice_id):
                events.append(("voice", voice_id, threading.get_ident()))

            def set_style(self, style):
                events.append(("style", style, threading.get_ident()))

            def say(self, text):
                events.append(("say", text, threading.get_ident()))

            def runAndWait(self):
                pass

            def stop(self):
                pass

        self.assertEqual(run_voice_test(style="engineer", voice_id="local-tracy",
                                        speech_factory=Speaker, timeout_s=1), 0)
        self.assertEqual([(kind, value) for kind, value, _ in events if kind != "say"],
                         [("voice", "local-tracy"), ("style", "engineer")] * 3)
        self.assertTrue(all(owner != threading.get_ident() for _, _, owner in events))

    def test_engine_recreation_receives_voice_and_default_can_be_restored(self):
        events = []
        instances = []

        class Speaker:
            def __init__(self):
                self.number = len(instances)
                instances.append(self)

            def set_voice(self, voice_id):
                events.append((self.number, voice_id))

            def say(self, text):
                pass

            def runAndWait(self):
                if self.number == 0:
                    raise RuntimeError("fake first speaker failure")

            def stop(self):
                pass

        worker = _SpeechWorker(Speaker, time.monotonic, 4)
        try:
            with self.assertLogs("coach_engine", level="ERROR"):
                first = worker.submit("失败", voice_id="local-tracy")
                self.assertTrue(first.done.wait(1))
                self.assertEqual(first.status, "failed")
            second = worker.submit("恢复", voice_id="local-zira")
            self.assertTrue(second.done.wait(1))
            third = worker.submit("自动中文")
            self.assertTrue(third.done.wait(1))
            self.assertEqual(events, [(0, "local-tracy"), (1, "local-zira"), (1, None)])
        finally:
            self.assertTrue(worker.close(1))

    def test_invalid_ids_fail_before_constructing_voice_test_worker(self):
        factory = Mock()
        for voice_id in ("", "   ", 3, {}, object()):
            with self.subTest(voice_id=voice_id), self.assertRaises(ValueError):
                run_voice_test(voice_id=voice_id, speech_factory=factory)
        factory.assert_not_called()

    def test_custom_english_samples_keep_selected_voice_and_style(self):
        voices = []

        def factory():
            voice = Voice()
            voices.append(voice)
            return WindowsSapiSpeech(voice_factory=lambda: voice, com_api=Com())

        phrases = ("First voice preview.", "Second voice preview.", "Third voice preview.")
        self.assertEqual(run_voice_test(style="engineer", voice_id="local-zira",
                                        test_phrases=phrases, speech_factory=factory, timeout_s=1), 0)
        self.assertEqual(voices[0].spoken,
                         [(f'<pitch middle="0">{text}</pitch>', 8, "local-zira") for text in phrases])

    def test_invalid_custom_samples_fail_before_starting_worker(self):
        factory = Mock()
        for phrases in ((), [], "one", ("",), ("  ",), ("valid", None), (1,)):
            with self.subTest(phrases=phrases), self.assertRaises(ValueError):
                run_voice_test(test_phrases=phrases, speech_factory=factory)
        factory.assert_not_called()

    def test_cjk_without_chinese_voice_returns_failed_test_status(self):
        with self.assertLogs("coach_engine", level="ERROR"):
            self.assertEqual(run_voice_test(voice_id="local-zira", speech_factory=lambda:
                WindowsSapiSpeech(voice_factory=lambda: Voice([
                    Token("local-zira", "Zira", "409")]), com_api=Com()), timeout_s=1), 1)

    def test_legacy_ticket_constructor_and_muted_voice_selection_remain_safe(self):
        self.assertIsNone(SpeechTicket("旧接口", 1, 0, 0).voice_id)
        coach = CoachEngine(voice_enabled=False)
        coach.set_voice_id("local-tracy")
        self.assertEqual(coach.voice_id, "local-tracy")
        coach.close()
        coach.set_voice_id(None)
        self.assertEqual(coach.voice_id, "local-tracy")


if __name__ == "__main__":
    unittest.main()
