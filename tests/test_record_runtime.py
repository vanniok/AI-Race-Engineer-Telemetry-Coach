# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
"""Only new persistence receipts/export requests; no SDK, speaker or real data."""
from pathlib import Path
from dataclasses import asdict, replace
import json
import queue
from types import SimpleNamespace
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from game_profiles import PROJECT_DIR
from main import (LapDetector, _PartialLapBuffer, _RecordExportWorker, _cancel_record_requests,
                  _finish_record_request, _fragment_snapshot, _poll_record_requests)
from storage import AsyncLapWriter, TelemetryStorage
from telemetry_reader import TelemetrySample


def record():
    return {"session_id": "synthetic", "track_name": "Synthetic / layout",
            "car_model": "Synthetic Car", "lap_number": 1, "lap_time": 90,
            "track_temp": 25, "air_temp": 20,
            "points": [{"distance_pct": p, "speed": 100, "throttle": .8,
                        "brake": .1, "steering": .05, "elapsed_time": 90 * p}
                       for p in (0, 1)]}


def request(**fields):
    return {"kind": "fragment", "done": threading.Event(),
            "result": None, "error": None, **fields}


def detector():
    value = LapDetector()
    value._points = [dict(p) for p in record()["points"]]
    value._previous = SimpleNamespace(game_id="ac", session_id="session-ac",
                                     track_name="Synthetic / layout", car_model="Synthetic Car",
                                     lap=2, current_lap_time=12, track_temp_c=25,
                                     air_temp_c=20, track_length_m=2000)
    value._lap_wetness = None
    return value


class LapPersistenceReceiptTests(unittest.TestCase):
    def setUp(self):
        folder = PROJECT_DIR / "work"
        folder.mkdir(exist_ok=True)
        self.temporary = tempfile.TemporaryDirectory(dir=folder)
        self.addCleanup(self.temporary.cleanup)
        self.storage = TelemetryStorage(Path(self.temporary.name) / "synthetic.db")

    def test_receipt_follows_commit_and_callback_runs_without_writer_lock(self):
        outcomes = []
        observed = threading.Event()
        writer = None

        def receive(outcome):
            # Both calls would expose premature acknowledgement/deadlock.
            self.assertEqual(self.storage.get_lap(outcome["lap_id"])["lap_time"], 90)
            self.assertEqual(writer.saved_count, 1)
            outcomes.append(outcome)
            observed.set()

        writer = AsyncLapWriter(self.storage, on_result=receive)
        self.addCleanup(writer.close)
        self.assertTrue(writer.submit(record()))
        self.assertTrue(observed.wait(3))
        self.assertTrue(writer.close())
        self.assertEqual(outcomes[0]["status"], "saved")
        self.assertEqual(outcomes[0]["pending_count"], 0)
        self.assertEqual(writer.revision, 1)

    def test_storage_failure_is_acknowledged_without_false_saved_id(self):
        failed = threading.Event()
        outcomes = []
        storage = Mock()
        storage.save_lap.side_effect = OSError("synthetic disk failure")
        writer = AsyncLapWriter(storage, on_result=lambda result: (outcomes.append(result), failed.set()))
        self.addCleanup(writer.close)
        with self.assertLogs("storage", level="ERROR"):
            self.assertTrue(writer.submit(record()))
            self.assertTrue(failed.wait(3))
        self.assertEqual(outcomes[0]["status"], "failed")
        self.assertNotIn("lap_id", outcomes[0])
        self.assertIn("synthetic disk failure", outcomes[0]["error"])
        self.assertEqual((writer.saved_count, writer.failed_count, writer.revision), (0, 1, 0))

    def test_notification_exception_does_not_reclassify_commit_or_kill_writer(self):
        notified = threading.Event()
        calls = []

        def receive(outcome):
            calls.append(outcome)
            if len(calls) == 1:
                raise RuntimeError("synthetic UI failure")
            notified.set()

        writer = AsyncLapWriter(self.storage, on_result=receive)
        self.addCleanup(writer.close)
        with self.assertLogs("storage", level="ERROR"):
            self.assertTrue(writer.submit(record()))
            self.assertTrue(writer.submit(record()))
            self.assertTrue(notified.wait(3))
        self.assertEqual((writer.saved_count, writer.failed_count), (2, 0))
        self.assertEqual(len(self.storage.list_laps()), 2)

    def test_slow_or_failed_csv_export_does_not_block_database_writer(self):
        started, release, second_saved = threading.Event(), threading.Event(), threading.Event()
        service = Mock()

        def slow_export(identifier):
            started.set()
            release.wait(3)
            raise OSError("synthetic CSV failure")

        service.ensure_best.side_effect = slow_export
        events = []
        exports = _RecordExportWorker(service, lambda kind, **fields: events.append((kind, fields)))
        self.addCleanup(release.set)
        self.addCleanup(exports.close)

        def receive(outcome):
            exports.submit_best(outcome["lap_id"])
            if outcome["saved_count"] == 2:
                second_saved.set()

        writer = AsyncLapWriter(self.storage, on_result=receive)
        self.addCleanup(writer.close)
        self.assertTrue(writer.submit(record()))
        self.assertTrue(started.wait(3))
        self.assertTrue(writer.submit(record()))
        self.assertTrue(second_saved.wait(3), "CSV work must not occupy the DB writer")
        self.assertFalse(release.is_set())
        self.assertEqual((writer.saved_count, writer.failed_count), (2, 0))
        with self.assertLogs("main", level="ERROR"):
            release.set()
            self.assertTrue(exports.close())
        self.assertTrue(any("export_error" in value for _, value in events))

    def test_live_sampling_publishes_commit_receipt_and_schedules_best_export(self):
        import main
        samples = iter(main.demo_samples(laps=1))
        clock = [1000.0]
        reader = Mock(is_connected=True, connection_details={"phase": "live"})

        def read():
            try:
                value = next(samples)
            except StopIteration:
                raise KeyboardInterrupt
            clock[0] = value.monotonic_time
            return value

        reader.read_sample.side_effect = read
        coach = Mock()
        coach.analyze.return_value = None
        coach.close.return_value = True
        loader = Mock()
        loader.best_for.return_value = None
        loader.poll.return_value = (False, None)
        loader.close.return_value = True
        reviewer = Mock(completed_count=0, failed_count=0, dropped_count=0)
        reviewer.poll.return_value = None
        reviewer.close.return_value = True
        service = Mock()
        service.ensure_best.return_value = {"csv": "synthetic-best.csv", "complete": True}
        events = []
        path = Path(self.temporary.name) / "live.db"
        with (patch("main.CoachEngine", return_value=coach),
              patch("main.BenchmarkLoader", return_value=loader),
              patch("main.ReviewWorker", return_value=reviewer),
              patch("garage61_catalog.read_iracing_content_ids", return_value={}),
              patch("lap_records.LapRecordService", return_value=service),
              patch("main.time.monotonic", side_effect=lambda: clock[0]),
              patch("main.time.sleep")):
            result = main.run_live(path, 30, 5, False, reader_factory=lambda: reader,
                                   event_sink=events.append, customer_id="a" * 32)
        self.assertEqual(result, 0)
        saved = TelemetryStorage(path).list_laps()
        self.assertEqual(len(saved), 1)
        confirmed = [event for event in events if event["kind"] == "save_status"
                     and event["save_status"] == "saved"]
        self.assertEqual(confirmed[-1]["last_saved_lap_id"], saved[0]["id"])
        self.assertEqual(confirmed[-1]["pending_laps"], 0)
        service.ensure_best.assert_called_once_with(saved[0]["id"])
        self.assertTrue(any(event["kind"] == "record_export" and event.get("best_export")
                            for event in events))


class FragmentRequestTests(unittest.TestCase):
    def test_snapshot_is_detached_and_does_not_finish_or_reset_lap(self):
        original = detector()
        points, previous, token = original._points, original._previous, original.lap_token
        snapshot = _fragment_snapshot(original, "ac", "customer-a", request())
        self.assertIs(original._points, points)
        self.assertIs(original._previous, previous)
        self.assertEqual(original.lap_token, token)
        self.assertTrue(original.recording)
        self.assertFalse(snapshot["complete"])
        self.assertFalse(snapshot["valid_reference"])
        snapshot["points"][0]["speed"] = 999
        self.assertEqual(points[0]["speed"], 100)

    def test_wrong_customer_game_session_and_explicit_unbound_session_are_rejected(self):
        for fields in ({"game_id": "iracing"}, {"customer_id": "customer-b"},
                       {"session_id": "old-session"}, {"session_id": None}):
            with self.subTest(fields=fields), self.assertRaisesRegex(ValueError, "会话已变化"):
                _fragment_snapshot(detector(), "ac", "customer-a", request(**fields))

    def test_initial_partial_lap_has_no_valid_detector_buffer(self):
        with self.assertRaisesRegex(ValueError, "尚无可保存"):
            _fragment_snapshot(LapDetector(), "ac", "customer-a", request())

    def test_poll_only_snapshots_and_defers_disk_work(self):
        requests = queue.Queue()
        wanted = request(session_id="session-ac", game_id="ac", customer_id="customer-a")
        requests.put(wanted)
        exports = Mock()
        exports.submit_fragment.return_value = True
        _poll_record_requests(requests, detector(), exports, "ac", "customer-a", live=True)
        self.assertFalse(wanted["done"].is_set())
        saved, actual = exports.submit_fragment.call_args.args
        self.assertIs(actual, wanted)
        self.assertFalse(saved["complete"])
        self.assertEqual(requests.unfinished_tasks, 0)

    def test_no_live_data_and_saturated_export_queue_finish_requests(self):
        for live in (False, True):
            with self.subTest(live=live):
                requests = queue.Queue()
                wanted = request()
                requests.put(wanted)
                exports = Mock()
                exports.submit_fragment.return_value = False
                _poll_record_requests(requests, detector(), exports, "ac", "customer-a", live=live)
                self.assertTrue(wanted["done"].is_set())
                self.assertIsNotNone(wanted["error"])
                if not live:
                    exports.submit_fragment.assert_not_called()

    def test_controller_timeout_cancels_before_export(self):
        requests = queue.Queue()
        wanted = request(cancelled=True)
        requests.put(wanted)
        exports = Mock()
        _poll_record_requests(requests, detector(), exports, "ac", "customer-a", live=True)
        exports.submit_fragment.assert_not_called()
        self.assertTrue(wanted["done"].is_set())

    def test_background_fragment_success_failure_and_response_once(self):
        for fail in (False, True):
            with self.subTest(fail=fail):
                service = Mock()
                service.write_fragment.return_value = {"csv": "synthetic.csv", "complete": False}
                if fail:
                    service.write_fragment.side_effect = OSError("synthetic export error")
                exports = _RecordExportWorker(service, lambda *args, **kwargs: None)
                wanted = request()
                if fail:
                    with self.assertLogs("main", level="ERROR"):
                        self.assertTrue(exports.submit_fragment({"complete": False}, wanted))
                        self.assertTrue(wanted["done"].wait(3))
                else:
                    self.assertTrue(exports.submit_fragment({"complete": False}, wanted))
                    self.assertTrue(wanted["done"].wait(3))
                self.assertTrue(exports.close())
                before = dict(wanted)
                _finish_record_request(wanted, result="late response")
                self.assertEqual(wanted, before)
                self.assertEqual(wanted["error"] is not None, fail)

    def test_shutdown_cancels_unhandled_queue_requests(self):
        requests = queue.Queue()
        wanted = request()
        requests.put(wanted)
        _cancel_record_requests(requests)
        self.assertTrue(wanted["done"].is_set())
        self.assertIn("采集已停止", wanted["error"])
        self.assertEqual(requests.unfinished_tasks, 0)

    def test_shutdown_cancels_queued_fragment_behind_slow_best_export(self):
        started, release = threading.Event(), threading.Event()
        service = Mock()
        service.ensure_best.side_effect = lambda _: (started.set(), release.wait(3), None)[-1]
        exports = _RecordExportWorker(service, lambda *args, **kwargs: None, max_queue_size=1)
        self.addCleanup(release.set)
        self.assertTrue(exports.submit_best(1))
        self.assertTrue(started.wait(3))
        wanted = request()
        self.assertTrue(exports.submit_fragment({"complete": False}, wanted))
        self.assertFalse(exports.close(timeout=.01))
        self.assertTrue(wanted["done"].is_set())
        release.set()
        self.assertTrue(exports.close())
        service.write_fragment.assert_not_called()


class InitialPartialFragmentTests(unittest.TestCase):
    @staticmethod
    def sample(at, distance, **changes):
        return replace(TelemetrySample(
            monotonic_time=1000 + at, session_time=at, session_id="session-ac", game_id="ac",
            track_name="Synthetic / layout", car_model="Synthetic Car", speed_kmh=100,
            rpm=1000, throttle=.5, brake=.1, steering=.1, gear=2, lap=1,
            lap_dist_pct=distance, track_temp_c=25, air_temp_c=20,
            frame_tick=round(at * 1000), current_lap_time=50 + at,
        ), **changes)

    def source(self, **options):
        source = _PartialLapBuffer(**options)
        for sample in (self.sample(0, .5), self.sample(.1, .501)):
            source.observe(sample, recording=False, phase="live")
        return source

    def test_initial_half_lap_snapshot_uses_collected_duration_and_never_starts_valid_lap(self):
        normal = LapDetector()
        source = _PartialLapBuffer()
        for sample in (self.sample(0, .5), self.sample(.1, .501), self.sample(.2, .502)):
            self.assertEqual(normal.feed(sample), [])
            source.observe(sample, recording=normal.recording, phase="live")
        before = (normal._previous, normal.lap_token, normal._points)
        snapshot = _fragment_snapshot(normal, "ac", "a" * 32, request(session_id="session-ac"), source)
        self.assertEqual((normal._previous, normal.lap_token, normal._points), before)
        self.assertFalse(normal.recording)
        self.assertFalse(snapshot["complete"])
        self.assertAlmostEqual(snapshot["lap_time"], .2)
        self.assertNotEqual(snapshot["lap_time"], snapshot["current_lap_time"])
        self.assertEqual(snapshot["points"][0]["elapsed_time"], 0)
        self.assertAlmostEqual(snapshot["points"][-1]["elapsed_time"], .2)
        self.assertEqual(snapshot["fragment_capture"]["start_pct"], .5)
        self.assertEqual(snapshot["fragment_capture"]["end_pct"], .502)
        self.assertEqual(snapshot["fragment_capture"]["source"], "initial_or_partial")

    def test_pre_crossing_poll_defers_detached_snapshot_to_worker(self):
        source = self.source()
        wanted = request(session_id="session-ac")
        requests = queue.Queue()
        requests.put(wanted)
        exports = Mock()
        exports.submit_fragment.return_value = True
        _poll_record_requests(requests, LapDetector(), exports, "ac", "a" * 32,
                              live=True, fragment_source=source)
        snapshot, received = exports.submit_fragment.call_args.args
        self.assertIs(received, wanted)
        source.reset()
        self.assertEqual(len(snapshot["points"]), 2)
        self.assertFalse(wanted["done"].is_set())

    def test_session_lap_position_and_clock_boundaries_discard_previous_segment(self):
        for changes in ({"session_id": "restarted"}, {"lap": 2}, {"lap_dist_pct": .01},
                        {"frame_tick": 1}, {"session_time": -.1}, {"monotonic_time": 1001.0}):
            with self.subTest(changes=changes):
                source = self.source()
                source.observe(self.sample(.2, .502, **changes), recording=False, phase="live")
                self.assertLessEqual(len(source._points), 1)
                with self.assertRaisesRegex(ValueError, "尚无可保存"):
                    source.snapshot("ac", "a" * 32, request())

    def test_pit_replay_pause_ai_and_invalid_driving_clear_the_buffer(self):
        for changes, phase in (({"on_pit_road": True}, "pit"), ({"is_replay": True}, "replay"),
                               ({}, "paused"), ({"is_on_track": False}, "live"),
                               ({"lap_valid": False}, "live"), ({"is_ai_controlled": True}, "live")):
            with self.subTest(changes=changes, phase=phase):
                source = self.source()
                data = asdict(self.sample(.2, .502))
                data.update(changes)
                source.observe(SimpleNamespace(**data), recording=False, phase=phase)
                self.assertEqual(len(source._points), 0)

    def test_short_missing_or_duplicate_frames_preserve_segment_but_long_gap_clears(self):
        source = self.source()
        source.observe(None, recording=False, phase="live", now=1000.15)
        source.observe(self.sample(.2, .502, frame_tick=100), recording=False, phase="live")
        self.assertEqual(len(source._points), 2)
        source.observe(None, recording=False, phase="live", now=1000.75)
        self.assertEqual(len(source._points), 0)

    def test_buffer_is_bounded_and_truncated_segment_time_starts_at_zero(self):
        source = _PartialLapBuffer(max_points=3)
        for n in range(6):
            source.observe(self.sample(n * .1, .5 + n * .001), recording=False, phase="live")
        self.assertEqual(len(source._points), 3)
        snapshot = source.snapshot("ac", "a" * 32, request())
        self.assertEqual(snapshot["points"][0]["elapsed_time"], 0)
        self.assertAlmostEqual(snapshot["lap_time"], .2)
        self.assertAlmostEqual(snapshot["fragment_capture"]["start_elapsed_s"], .3)

    def test_active_valid_lap_uses_original_buffer_without_duplicate_capture(self):
        source = self.source()
        normal = detector()
        source.observe(self.sample(.2, .502), recording=normal.recording, phase="live")
        self.assertEqual(len(source._points), 0)
        snapshot = _fragment_snapshot(normal, "ac", "a" * 32, request(), source)
        self.assertEqual(snapshot["fragment_capture"]["source"], "detector_current")
        self.assertEqual(snapshot["points"], normal._points)
        self.assertIsNot(snapshot["points"], normal._points)

    def test_initial_fragment_export_never_creates_a_valid_lap(self):
        from lap_records import LapRecordService
        with tempfile.TemporaryDirectory(dir=PROJECT_DIR / "work", prefix="initial-fragment-") as temporary:
            storage = TelemetryStorage(Path(temporary) / "synthetic.db", game_id="ac")
            snapshot = self.source().snapshot("ac", "a" * 32, request())
            result = LapRecordService(storage, "a" * 32).write_fragment(snapshot)
            metadata = json.loads(Path(result["metadata"]).read_text(encoding="utf-8"))
            self.assertFalse(metadata["complete"])
            self.assertEqual(metadata["status"], "incomplete")
            self.assertAlmostEqual(metadata["lap_time"], .1)
            capture = metadata["provenance"]["fragment_capture"]
            self.assertEqual(capture["source"], "initial_or_partial")
            self.assertIn("start_game_lap_time", capture)
            self.assertIn("end_game_lap_time", capture)
            self.assertEqual(capture["point_count"], 2)
            self.assertEqual(storage.list_laps(), [])

    def test_live_request_before_first_crossing_exports_fragment_only(self):
        import main
        with tempfile.TemporaryDirectory(dir=PROJECT_DIR / "work", prefix="live-fragment-") as temporary:
            path = Path(temporary) / "synthetic.db"
            wanted = request(game_id="ac", customer_id="a" * 32, session_id="session-ac")
            requests = queue.Queue()
            frames = [self.sample(n * .1, .5 + n * .001) for n in range(4)]
            position, clock = [0], [1000.0]
            reader = Mock(is_connected=True, connection_details={"phase": "live"})

            def read():
                index = position[0]
                if index == len(frames):
                    raise KeyboardInterrupt
                if index == 1:
                    requests.put_nowait(wanted)
                if index == 2:
                    self.assertTrue(wanted["done"].wait(3), "background fragment export did not finish")
                value = frames[index]
                position[0] += 1
                clock[0] = value.monotonic_time
                return value

            reader.read_sample.side_effect = read
            coach = Mock()
            coach.analyze.return_value = None
            coach.close.return_value = True
            loader = Mock()
            loader.best_for.return_value = None
            loader.poll.return_value = (False, None)
            loader.close.return_value = True
            reviewer = Mock(completed_count=0, failed_count=0, dropped_count=0)
            reviewer.poll.return_value = None
            reviewer.close.return_value = True
            events = []
            with (patch("main.CoachEngine", return_value=coach),
                  patch("main.BenchmarkLoader", return_value=loader),
                  patch("main.ReviewWorker", return_value=reviewer),
                  patch("main.time.monotonic", side_effect=lambda: clock[0]),
                  patch("main.time.sleep")):
                result = main.run_live(path, 30, 5, False, game_id="ac",
                                       reader_factory=lambda: reader, event_sink=events.append,
                                       record_requests=requests, customer_id="a" * 32)
            self.assertEqual(result, 0)
            self.assertIsNone(wanted["error"])
            metadata = json.loads(Path(wanted["result"]["metadata"]).read_text(encoding="utf-8"))
            self.assertEqual(metadata["status"], "incomplete")
            self.assertFalse(metadata["complete"])
            self.assertAlmostEqual(metadata["lap_time"], .1)
            self.assertTrue(Path(wanted["result"]["csv"]).is_file())
            self.assertEqual(TelemetryStorage(path, game_id="ac").list_laps(), [])
            self.assertFalse(any(event["kind"] == "lap_completed" for event in events))


if __name__ == "__main__":
    unittest.main()
