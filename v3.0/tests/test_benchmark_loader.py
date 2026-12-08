# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
"""Reference-loader concurrency tests use in-memory fakes, never SDK or SQLite."""
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import main
from main import BenchmarkLoader, demo_samples, run_live


def sample(temperature=30.0):
    return SimpleNamespace(track_name="Test Circuit", car_model="Test Car", track_temp_c=temperature)


def benchmark(identifier=1, temperature=30.0):
    return {
        "id": identifier, "track_name": "Test Circuit", "car_model": "Test Car",
        "track_temp": temperature, "lap_time": 90.0,
        "points": [{"distance_pct": distance, "speed": 150.0, "throttle": .8,
                    "brake": 0.0, "steering": 0.0} for distance in (0, .5, 1)],
    }


class FakeStorage:
    def __init__(self, finder=None):
        self.queries = []
        self.thread_ids = []
        self.finder = finder or (lambda *_: benchmark())

    def find_benchmark(self, *context):
        self.queries.append(context)
        self.thread_ids.append(threading.get_ident())
        return self.finder(*context)


def wait_result(loader, timeout=2.0):
    deadline = time.perf_counter() + timeout
    while time.perf_counter() < deadline:
        available, result = loader.poll()
        if available:
            return result
        threading.Event().wait(.001)
    raise AssertionError("Reference loader did not publish a result")


class BenchmarkLoaderTests(unittest.TestCase):
    def make_loader(self, storage):
        loader = BenchmarkLoader(storage)
        self.addCleanup(loader.close)
        return loader

    def test_blocked_database_read_does_not_block_request_or_poll(self):
        entered = threading.Event()
        release = threading.Event()

        def finder(*_):
            entered.set()
            if not release.wait(2):
                raise TimeoutError("test did not release fake database read")
            return benchmark()

        storage = FakeStorage(finder)
        loader = self.make_loader(storage)
        try:
            started = time.perf_counter()
            self.assertTrue(loader.request(sample(), revision=0))
            self.assertLess(time.perf_counter() - started, .2)
            self.assertTrue(entered.wait(1))
            started = time.perf_counter()
            self.assertEqual(loader.poll(), (False, None))
            self.assertLess(time.perf_counter() - started, .2)
            self.assertNotEqual(storage.thread_ids[0], threading.get_ident())
        finally:
            release.set()
        loaded = wait_result(loader)
        self.assertEqual(loaded["id"], 1)
        self.assertEqual(len(loaded["profile"]), 1000)
        self.assertNotIn("points", loaded)

    def test_cache_avoids_same_bucket_queries_and_refreshes_on_change(self):
        storage = FakeStorage()
        loader = self.make_loader(storage)
        with patch("main.time.monotonic", return_value=100.0):
            self.assertTrue(loader.request(sample(), revision=0))
            wait_result(loader)
            self.assertFalse(loader.request(sample(30.1), revision=0))
            self.assertEqual(len(storage.queries), 1)
            self.assertTrue(loader.request(sample(30.1), revision=1))
            wait_result(loader)
            self.assertEqual(storage.queries[-1], ("Test Circuit", "Test Car", 30.1))
            self.assertTrue(loader.request(sample(30.3), revision=1))
            wait_result(loader)
            loader.invalidate()
            self.assertTrue(loader.request(sample(30.3), revision=1))
            wait_result(loader)
        self.assertEqual(len(storage.queries), 4)

    def test_outdated_generation_is_never_applied(self):
        first_entered = threading.Event()
        first_release = threading.Event()
        second_entered = threading.Event()
        second_release = threading.Event()
        count = 0

        def finder(*_):
            nonlocal count
            count += 1
            if count == 1:
                first_entered.set()
                if not first_release.wait(2):
                    raise TimeoutError("first request was not released")
                return benchmark(1)
            second_entered.set()
            if not second_release.wait(2):
                raise TimeoutError("second request was not released")
            return benchmark(2)

        loader = self.make_loader(FakeStorage(finder))
        try:
            loader.request(sample(), revision=0)
            self.assertTrue(first_entered.wait(1))
            loader.invalidate()
            loader.request(sample(), revision=0)
            first_release.set()
            # Request 2 cannot enter until request 1 has published its stale result.
            self.assertTrue(second_entered.wait(1))
            self.assertEqual(loader.poll(), (False, None))
            second_release.set()
            self.assertEqual(wait_result(loader)["id"], 2)
        finally:
            first_release.set()
            second_release.set()

    def test_missing_reference_rechecked_after_fifteen_seconds(self):
        storage = FakeStorage(lambda *_: None)
        loader = self.make_loader(storage)
        with patch("main.time.monotonic", return_value=100.0) as clock:
            self.assertTrue(loader.request(sample(), revision=0))
            self.assertIsNone(wait_result(loader))
            clock.return_value = 114.999
            self.assertFalse(loader.request(sample(30.1), revision=0))
            clock.return_value = 115.0
            self.assertTrue(loader.request(sample(30.1), revision=0))
            self.assertIsNone(wait_result(loader))
        self.assertEqual(len(storage.queries), 2)

    def test_idle_close_unblocks_worker_and_is_idempotent(self):
        loader = self.make_loader(FakeStorage())
        self.assertTrue(loader.close(timeout=.5))
        self.assertTrue(loader.close(timeout=.5))


class LiveReferenceTemperatureTests(unittest.TestCase):
    def test_temperature_change_does_not_clear_same_surface_reference(self):
        base = next(demo_samples())
        samples = iter([
            replace(base, track_name="Test Circuit", car_model="Test Car", track_temp_c=30.0, track_wetness=1),
            replace(base, track_name="Test Circuit", car_model="Test Car", track_temp_c=42.0, track_wetness=1,
                    monotonic_time=base.monotonic_time + .1, session_time=base.session_time + .1,
                    frame_tick=base.frame_tick + 1),
        ])
        loader = Mock()
        old_reference = benchmark(temperature=28.0)
        old_reference["surface"] = "dry"
        old_reference["profile"] = old_reference.pop("points")
        loader.poll.side_effect = [(True, deepcopy(old_reference)), (False, None)]
        loader.close.return_value = True
        reader = Mock()
        reader.is_connected = True

        def read_sample():
            try:
                return next(samples)
            except StopIteration:
                raise KeyboardInterrupt

        reader.read_sample.side_effect = read_sample
        coach = Mock()
        coach.close.return_value = True
        writer = Mock(revision=0, saved_count=0, failed_count=0)
        writer.close.return_value = True
        fake_clock = Mock(return_value=0.0)
        with (patch("main.TelemetryStorage"), patch("main.AsyncLapWriter", return_value=writer),
              patch("ac_reader.ACTelemetryReader", return_value=reader),
              patch("main.CoachEngine", return_value=coach),
              patch("main.BenchmarkLoader", return_value=loader),
              patch("main.time.monotonic", fake_clock), patch("main.time.sleep")):
            result = run_live(Path(main.PROJECT_DIR / "work" / "unused_fake.db"),
                              hz=60, coach_hz=10, voice_enabled=False)
        self.assertEqual(result, 0)
        self.assertEqual(loader.invalidate.call_count, 1)
        self.assertEqual(coach.clear_benchmark.call_count, 1)
        coach.set_benchmark.assert_called_once()
        self.assertEqual(loader.request.call_count, 2)
        self.assertEqual(loader.request.call_args.args[0].track_temp_c, 42.0)
        reader.shutdown.assert_called_once()


if __name__ == "__main__":
    unittest.main()
