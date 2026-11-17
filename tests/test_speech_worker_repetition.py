# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
"""Speech lifecycle regression checks using fake speakers only; never emits audio."""
import threading
import time
import unittest

import coach_engine


class SpeechWorkerRepetitionTests(unittest.TestCase):
    def worker(self, factory, *, clock=time.monotonic, max_age_s=4.0):
        worker = coach_engine._SpeechWorker(factory, clock, max_age_s)
        self.addCleanup(worker.close, 1.0)
        return worker

    def completed(self, ticket, status="completed"):
        self.assertIsNotNone(ticket)
        self.assertTrue(ticket.done.wait(1.0), "Speech ticket never reached a terminal state")
        self.assertEqual(ticket.status, status)

    def test_three_messages_play_on_one_engine_and_one_background_thread(self):
        calls = []

        class FakeSpeech:
            backend_name = "fake"
            voice_name = "fake Chinese voice"

            def __init__(self):
                calls.append(("init", threading.get_ident(), None))

            def say(self, text):
                calls.append(("say", threading.get_ident(), text))

            def runAndWait(self):
                calls.append(("wait", threading.get_ident(), None))

            def stop(self):
                calls.append(("stop", threading.get_ident(), None))

            def close(self):
                calls.append(("close", threading.get_ident(), None))

        with self.assertLogs("coach_engine", level="INFO") as captured:
            worker = self.worker(FakeSpeech)
            for text in ("第一句", "第二句", "第三句"):
                self.completed(worker.submit(text))
            self.assertTrue(worker.close(1.0))
        self.assertEqual([item[2] for item in calls if item[0] == "say"],
                         ["第一句", "第二句", "第三句"])
        self.assertEqual(sum(item[0] == "init" for item in calls), 1)
        self.assertEqual(sum(item[0] == "wait" for item in calls), 3)
        self.assertEqual(sum(item[0] == "close" for item in calls), 1)
        threads = {item[1] for item in calls}
        self.assertEqual(len(threads), 1)
        self.assertNotIn(threading.get_ident(), threads)
        log = "\n".join(captured.output)
        for sequence in (1, 2, 3):
            self.assertIn(f"语音开始 #{sequence}", log)
            self.assertIn(f"语音完成 #{sequence}", log)

    def test_failed_second_message_isolated_and_third_recreates_engine(self):
        factories = []
        spoken = []

        class FakeSpeech:
            def __init__(self):
                self.text = ""
                factories.append(self)

            def say(self, text):
                self.text = text

            def runAndWait(self):
                if self.text == "第二句":
                    raise RuntimeError("fake second-message failure")
                spoken.append(self.text)

            def stop(self):
                pass

        with self.assertLogs("coach_engine", level="INFO") as captured:
            worker = self.worker(FakeSpeech)
            self.completed(worker.submit("第一句"))
            failed = worker.submit("第二句")
            self.completed(failed, "failed")
            self.assertIsNotNone(failed.error)
            self.completed(worker.submit("第三句"))
        self.assertEqual(spoken, ["第一句", "第三句"])
        self.assertEqual(len(factories), 2)
        self.assertIn("语音失败 #2", "\n".join(captured.output))

    def test_invalidation_finishes_queued_ticket_without_interrupting_current(self):
        entered = threading.Event()
        release = threading.Event()

        class FakeSpeech:
            def say(self, text):
                pass

            def runAndWait(self):
                entered.set()
                release.wait(1.0)

            def stop(self):
                pass

        worker = self.worker(FakeSpeech)
        try:
            current = worker.submit("正在播放")
            self.assertTrue(entered.wait(1.0))
            queued = worker.submit("排队的上一圈建议")
            worker.invalidate()
            self.completed(queued, "dropped")
            release.set()
            self.completed(current)
        finally:
            release.set()

    def test_expired_ticket_is_signalled_as_dropped(self):
        entered = threading.Event()
        release = threading.Event()
        clock = [0.0]
        spoken = []

        class FakeSpeech:
            def say(self, text):
                spoken.append(text)

            def runAndWait(self):
                entered.set()
                release.wait(1.0)

            def stop(self):
                pass

        worker = self.worker(FakeSpeech, clock=lambda: clock[0])
        try:
            current = worker.submit("当前建议")
            self.assertTrue(entered.wait(1.0))
            expired = worker.submit("过时建议")
            clock[0] = 10.0
            release.set()
            self.completed(current)
            self.completed(expired, "dropped")
            self.assertEqual(spoken, ["当前建议"])
        finally:
            release.set()

    def test_close_signals_dropped_tickets_and_reports_blocked_current(self):
        entered = threading.Event()
        release = threading.Event()

        class FakeSpeech:
            def say(self, text):
                pass

            def runAndWait(self):
                entered.set()
                release.wait(1.0)

            def stop(self):
                pass

        worker = self.worker(FakeSpeech)
        try:
            current = worker.submit("当前")
            self.assertTrue(entered.wait(1.0))
            queued = worker.submit("排队")
            with self.assertLogs("coach_engine", level="WARNING"):
                self.assertFalse(worker.close(.001))
            self.completed(queued, "dropped")
            release.set()
            self.completed(current)
            self.assertTrue(worker.close(1.0))
        finally:
            release.set()

    def test_initialization_failure_resolves_already_queued_ticket(self):
        initializing = threading.Event()
        fail_now = threading.Event()

        def broken_factory():
            initializing.set()
            fail_now.wait(1.0)
            raise RuntimeError("fake initialization failure")

        with self.assertLogs("coach_engine", level="ERROR"):
            worker = self.worker(broken_factory)
            try:
                self.assertTrue(initializing.wait(1.0))
                ticket = worker.submit("初始化期间排队")
                self.assertIsNotNone(ticket)
                fail_now.set()
                self.assertTrue(ticket.done.wait(1.0))
                self.assertIn(ticket.status, ("failed", "dropped"))
                self.assertTrue(worker.close(1.0))
            finally:
                fail_now.set()


class VoiceTestCommandTests(unittest.TestCase):
    def test_voice_test_runs_three_ordinals_with_fake_speaker(self):
        spoken = []
        waits = []

        class FakeSpeech:
            def say(self, text):
                spoken.append(text)

            def runAndWait(self):
                waits.append(threading.get_ident())

            def stop(self):
                pass

        self.assertEqual(coach_engine.run_voice_test(speech_factory=FakeSpeech, timeout_s=1.0), 0)
        self.assertEqual(len(spoken), 3)
        for text, ordinal in zip(spoken, ("第一句", "第二句", "第三句")):
            self.assertIn(ordinal, text)
        self.assertEqual(len(waits), 3)
        self.assertEqual(len(set(waits)), 1)
        self.assertNotIn(threading.get_ident(), waits)

    def test_voice_test_failure_returns_error(self):
        class BrokenSpeech:
            def say(self, text):
                pass

            def runAndWait(self):
                raise RuntimeError("fake playback failure")

            def stop(self):
                pass

        with self.assertLogs("coach_engine", level="ERROR"):
            self.assertEqual(coach_engine.run_voice_test(
                speech_factory=BrokenSpeech, timeout_s=.2), 1)

    def test_voice_test_timeout_returns_error_without_hanging(self):
        release = threading.Event()
        timer = threading.Timer(.08, release.set)

        class BlockedSpeech:
            def say(self, text):
                pass

            def runAndWait(self):
                release.wait(.5)

            def stop(self):
                pass

        timer.start()
        try:
            with self.assertLogs("coach_engine", level="ERROR"):
                self.assertEqual(coach_engine.run_voice_test(
                    speech_factory=BlockedSpeech, timeout_s=.02), 1)
        finally:
            release.set()
            timer.join(1.0)


if __name__ == "__main__":
    unittest.main()
