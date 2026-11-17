# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
"""Interface state contracts through local session workers and synthetic samples."""
from contextlib import closing
import csv
from dataclasses import replace
import json
from pathlib import Path
import sqlite3
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from app_controller import SessionController
from customer_profiles import CustomerProfileStore
from game_profiles import PROJECT_DIR
import main
from main import BenchmarkLoader, demo_samples, run_live
from reference_library import ExternalReferenceLibrary
from storage import TelemetryStorage


REAL_SLEEP = time.sleep


def points(duration=90):
    return [{"elapsed_time": duration * index / 400, "distance_pct": index / 400,
             "speed": 150, "throttle": .8, "brake": 0, "steering": 0}
            for index in range(401)]


class SyntheticReader:
    """Advance a virtual polling clock without shared memory or real game time."""

    def __init__(self, samples, clock, frame_yield_s=0):
        self.samples = iter(samples)
        self.clock = clock
        self.frame_yield_s = frame_yield_s
        self.is_connected = True
        self.closed = False

    def read_sample(self):
        try:
            sample = next(self.samples)
        except StopIteration:
            raise KeyboardInterrupt
        self.clock[0] = sample.monotonic_time
        if self.frame_yield_s:
            REAL_SLEEP(self.frame_yield_s)
        return sample

    def shutdown(self):
        self.closed = True


class InterfaceStateFlowTests(unittest.TestCase):
    def setUp(self):
        root = PROJECT_DIR / "work" / "interface-state-tests"
        root.mkdir(parents=True, exist_ok=True)
        self.temporary = tempfile.TemporaryDirectory(dir=root)
        self.addCleanup(self.temporary.cleanup)
        self.folder = Path(self.temporary.name)
        self.serial = 0

    def storage(self, game="ac", name="history.db"):
        return TelemetryStorage(self.folder / name, game_id=game)

    def personal(self, storage, duration=90, **changes):
        self.serial += 1
        record = dict(session_id="synthetic", track_name="Circuit / GP", car_model="GT3",
                      lap_number=self.serial, lap_time=duration, track_temp=30, air_temp=25,
                      points=points(duration), track_wetness=None)
        record.update(changes)
        return storage.save_lap(**record)

    def external(self, storage, duration=85, **changes):
        self.serial += 1
        metadata = {
            "game_id": storage.game_id, "source_name": f"Synthetic reference {self.serial}",
            "recorded_at": "2026-10-27T00:00:00Z", "track_name": "Circuit / GP",
            "car_model": "GT3", "lap_time": duration, "track_temp": 30, "status": "active",
            "conditions": {"surface": "dry", "comparable": True},
            "units": {"elapsed_time": "s", "distance_pct": "fraction", "speed": "km/h",
                      "throttle": "fraction", "brake": "fraction", "steering": "rad"},
        }
        metadata.update(changes)
        csv_path = self.folder / f"reference-{self.serial}.csv"
        metadata_path = csv_path.with_suffix(".json")
        rows = points(duration)
        with csv_path.open("w", encoding="utf-8", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=rows[0])
            writer.writeheader()
            writer.writerows(rows)
        metadata_path.write_text(json.dumps(metadata), encoding="utf-8")
        library = ExternalReferenceLibrary(storage.db_path, game_id=storage.game_id)
        return library.import_csv(csv_path, metadata_path)

    def live(self, samples, *, game_id="ac", voice_settings=None, event_sink=None, frame_yield_s=0,
             manual_surface_only=False):
        """Keep the recorder, SQLite writer, loader and shutdown pipeline real."""
        samples = list(samples)
        clock = [samples[0].monotonic_time]
        reader = SyntheticReader(samples, clock, frame_yield_s)
        events = []
        coach = Mock()
        coach.analyze.return_value = None
        coach.announce_feedback.return_value = False
        coach.close.return_value = True

        def emit(event):
            events.append(event)
            if event_sink is not None:
                event_sink(event)

        # Replacing main's time reference leaves other workers' real deadlines
        # intact. Yielding once per frame lets their SQLite queues make progress.
        polling_time = SimpleNamespace(monotonic=lambda: clock[0], sleep=lambda _: REAL_SLEEP(0))
        database = self.folder / "live.db"
        with patch("main.time", polling_time), patch("main.CoachEngine", return_value=coach):
            result = run_live(database, 30, 5, False, game_id=game_id,
                              reader_factory=lambda: reader, event_sink=emit,
                              voice_settings=voice_settings, manual_surface_only=manual_surface_only)
        self.assertEqual(result, 0)
        self.assertTrue(reader.closed)
        coach.close.assert_called_once()
        return events, self.storage(game_id, "live.db"), coach

    def test_pit_timer_keeps_game_time_but_interrupted_lap_is_never_saved(self):
        samples = [replace(sample, game_id="ac", track_wetness=None,
                           current_lap_time=sample.lap_dist_pct * 90,
                           on_pit_road=sample.lap == 1 and .3 <= sample.lap_dist_pct <= .6)
                   for sample in demo_samples(laps=1, points_per_lap=400)]
        events, storage, _ = self.live(samples)
        telemetry = [event for event in events if event["kind"] == "telemetry"]
        self.assertTrue(any(event["recording"] for event in telemetry))
        pit = [event for event in telemetry if event["phase"] == "pit"]
        self.assertGreater(len(pit), 2)
        self.assertTrue(all(event["connected"] and not event["recording"] for event in pit))
        self.assertTrue(all(event["timer_source"] == "game" for event in pit))
        timers = [event["current_lap_time"] for event in pit]
        self.assertEqual(timers, sorted(timers))
        self.assertGreater(timers[-1], timers[0])
        self.assertTrue(all(27 <= value <= 54 for value in timers))
        self.assertEqual(storage.list_laps(), [])
        self.assertFalse(any(event["kind"] == "lap_completed" for event in events))

    def test_missing_game_timer_is_measured_only_after_a_valid_finish_crossing(self):
        samples = [replace(sample, game_id="ac", track_wetness=None, current_lap_time=None)
                   for sample in demo_samples(laps=1, points_per_lap=400)]
        events, storage, _ = self.live(samples)
        telemetry = [event for event in events if event["kind"] == "telemetry"]
        waiting = [event for event in telemetry if not event["recording"]]
        recording = [event for event in telemetry if event["recording"]]
        self.assertTrue(waiting)
        self.assertTrue(all(event["timer_source"] == "unavailable"
                            and event["current_lap_time"] is None for event in waiting))
        self.assertTrue(recording)
        self.assertTrue(all(event["timer_source"] == "measured"
                            and event["current_lap_time"] >= 0 for event in recording))
        self.assertGreater(recording[-1]["current_lap_time"], recording[0]["current_lap_time"])
        self.assertEqual(len(storage.list_laps()), 1)
        self.assertAlmostEqual(storage.list_laps()[0]["lap_time"], 90)

    def test_ac_preselection_survives_first_connection_but_resets_for_new_context(self):
        base = replace(next(demo_samples()), game_id="ac", track_wetness=None)
        contexts = [base,
                    replace(base, monotonic_time=base.monotonic_time + 1,
                            session_time=base.session_time + 1, frame_tick=base.frame_tick + 1,
                            session_id="different-session"),
                    replace(base, monotonic_time=base.monotonic_time + 2,
                            session_time=base.session_time + 2, frame_tick=base.frame_tick + 2,
                            session_id="different-session", track_name="Different / Short")]
        settings = {"enabled": False, "style": "engineer", "voice_id": "synthetic-voice",
                    "surface_mode": "dry"}
        confirmations = []

        def sink(event):
            if event["kind"] == "session":
                confirmations.append((event["reset_surface_mode"], event["surface"], event["surface_source"]))
                if event["reset_surface_mode"]:
                    settings["surface_mode"] = "auto"

        events, _, coach = self.live(contexts, voice_settings=lambda: dict(settings), event_sink=sink)
        self.assertEqual(confirmations, [(False, "dry", "manual"), (True, "unknown", "unknown"),
                                         (True, "unknown", "unknown")])
        sessions = [event for event in events if event["kind"] == "session"]
        self.assertEqual([event["session_id"] for event in sessions],
                         [base.session_id, "different-session", "different-session"])
        self.assertGreaterEqual(coach.set_voice_id.call_count, len(contexts))
        self.assertTrue(all(call.args == ("synthetic-voice",)
                            for call in coach.set_voice_id.call_args_list))

    def test_manual_ac_surface_changes_at_boundary_and_game_values_take_precedence(self):
        samples = []
        for sample in demo_samples(laps=4, points_per_lap=400):
            # The third lap stays wet across two intensity codes. The fourth
            # crosses between dry and wet, so it must not compete for a PB.
            wetness = (2 if sample.lap_dist_pct < .5 else 7) if sample.lap == 3 else None
            if sample.lap == 4:
                wetness = 1 if sample.lap_dist_pct < .5 else 2
            samples.append(replace(sample, game_id="ac", track_wetness=wetness))
        settings = {"enabled": False, "surface_mode": "dry"}

        def sink(event):
            if (event["kind"] == "telemetry" and event["lap"] == 1
                    and event["current_lap_time"] is not None and event["current_lap_time"] > 40):
                settings["surface_mode"] = "wet"

        events, storage, _ = self.live(samples, voice_settings=lambda: dict(settings), event_sink=sink,
                                       frame_yield_s=.005)
        self.assertEqual(settings["surface_mode"], "wet")
        laps = storage.list_laps()
        self.assertEqual([lap["surface"] for lap in laps], ["dry", "wet", "wet", "unknown"])
        self.assertEqual([lap["track_wetness"] for lap in laps], [1, 2, 2, None])
        self.assertTrue(any(event.get("surface") == "wet" and event.get("surface_source") == "game" for event in events))

    def test_desktop_iracing_records_manual_surface_and_unselected_laps(self):
        samples = [replace(sample, track_wetness=2 if sample.lap == 1 else 1)
                   for sample in demo_samples(laps=3, points_per_lap=400)]
        settings = {"enabled": False, "surface_mode": "dry"}

        def sink(event):
            if (event["kind"] == "telemetry" and event["current_lap_time"] is not None
                    and event["current_lap_time"] > 40):
                settings["surface_mode"] = {1: "wet", 2: "auto"}.get(event["lap"], settings["surface_mode"])

        events, storage, _ = self.live(samples, game_id="iracing", manual_surface_only=True,
                                       voice_settings=lambda: dict(settings), event_sink=sink)
        self.assertEqual([lap["surface"] for lap in storage.list_laps()], ["dry", "wet", "unknown"])
        self.assertTrue(any(event.get("surface_source") == "manual" for event in events))
        self.assertFalse(any(event.get("surface_source") == "game" for event in events))

    def test_candidate_hint_is_read_only_and_does_not_create_optional_library_tables(self):
        storage = self.storage()
        with closing(sqlite3.connect(storage.db_path)) as connection:
            before = connection.execute("SELECT name,sql FROM sqlite_master ORDER BY name").fetchall()
        with patch("reference_library.ExternalReferenceLibrary") as library:
            self.assertIsNone(storage.get_dry_reference_candidate("Circuit / GP", "GT3", 30))
            library.assert_not_called()
        with closing(sqlite3.connect(storage.db_path)) as connection:
            after = connection.execute("SELECT name,sql FROM sqlite_master ORDER BY name").fetchall()
        self.assertEqual(before, after)
        self.assertFalse(any(name.startswith("external_") for name, _ in after))

    def test_candidate_filters_context_status_speed_and_exact_temperature_boundary(self):
        storage = self.storage()
        self.personal(storage)
        # Faster personal laps in another context must not suppress this hint.
        self.personal(storage, 70, car_model="GT4")
        self.personal(storage, 70, track_name="Circuit / Short")
        self.personal(storage, 70, track_temp=32.01)
        for changes in ({"track_name": "Circuit / Short"}, {"car_model": "GT4"},
                        {"track_temp": 32.01}, {"status": "review_only"}):
            self.external(storage, 60, **changes)
        self.external(storage, 91)
        self.external(storage, 90)
        valid = self.external(storage, 85, track_temp=28)
        candidate = storage.get_dry_reference_candidate("Circuit / GP", "GT3", 30)
        self.assertIsNotNone(candidate)
        self.assertEqual(candidate["id"], int(valid["id"].split(":")[1]))
        self.assertEqual(candidate["lap_time"], 85)
        self.assertTrue({"points", "review_points", "profile"}.isdisjoint(candidate))
        self.assertIsNone(storage.get_dry_reference_candidate("Circuit / GP", "GT3", 30.0001))
        self.personal(storage, 84)
        self.assertIsNone(storage.get_dry_reference_candidate("Circuit / GP", "GT3", 30))

    def test_candidate_requires_ac_and_finite_temperature_but_not_a_personal_lap(self):
        storage = self.storage()
        self.external(storage)
        self.assertIsNotNone(storage.get_dry_reference_candidate("Circuit / GP", "GT3", 30))
        for temperature in (None, True, False, "30", float("nan"), float("inf")):
            with self.subTest(temperature=temperature):
                self.assertIsNone(storage.get_dry_reference_candidate("Circuit / GP", "GT3", temperature))
        iracing = self.storage(game="iracing", name="iracing.db")
        self.external(iracing)
        self.assertIsNone(iracing.get_dry_reference_candidate("Circuit / GP", "GT3", 30))

    def test_reference_queries_run_in_worker_and_only_surface_changes_trigger_lookup(self):
        storage = self.storage()
        self.personal(storage, track_wetness=1)
        reference = self.external(storage, track_temp=None)
        sample = replace(next(demo_samples()), game_id="ac", track_name="Circuit / GP",
                         car_model="GT3", track_temp_c=30, track_wetness=1)
        query_threads = []
        finder = storage.find_surface_coaching_reference

        def observed_finder(*args):
            query_threads.append(threading.get_ident())
            return finder(*args)

        def wait_result(loader):
            deadline = time.perf_counter() + 3
            while time.perf_counter() < deadline:
                available, selected = loader.poll()
                if available:
                    return selected
                REAL_SLEEP(.001)
            self.fail("Background reference result did not arrive")

        with patch.object(storage, "find_surface_coaching_reference", side_effect=observed_finder) as query:
            loader = BenchmarkLoader(storage)
            self.addCleanup(loader.close)
            self.assertTrue(loader.request(sample, revision=0))
            self.assertEqual(wait_result(loader)["id"], reference["id"])
            self.assertEqual(loader.best_for("Circuit / GP", "GT3", "dry"), 90)
            self.assertTrue(query_threads)
            self.assertTrue(all(identifier != threading.get_ident() for identifier in query_threads))
            self.assertFalse(loader.request(replace(sample, track_temp_c=46), revision=0))
            self.assertEqual(query.call_count, 1)
            self.assertTrue(loader.request(replace(sample, track_wetness=7), revision=0))
            self.assertIsNone(wait_result(loader))
            self.assertIsNone(loader.best_for("Circuit / GP", "GT3", "wet"))
            self.assertEqual(query.call_count, 2)
            self.assertTrue(loader.close(3))

    def test_controller_voice_selection_reaches_runner_and_test_and_survives_game_switch(self):
        entered = threading.Event()
        captured = []

        def runner(*args, **kwargs):
            captured.append(kwargs["voice_settings"]())
            entered.set()
            kwargs["stop_event"].wait(3)
            return 0

        controller = SessionController(runner=runner, reader_factories={"ac": Mock(), "iracing": Mock()},
                                       process_probe=lambda _: False, garage61=Mock(),
                                       database_factory=lambda game: self.folder / game / "voice.db",
                                       customer_store=CustomerProfileStore(self.folder / "customers.json"))
        self.addCleanup(controller.close)
        self.assertIsNone(controller.snapshot()["voice_id"])
        voices = [{"id": "synthetic-zh", "name": "Synthetic Chinese voice"}]
        with patch("speech_backend.list_local_voices", return_value=voices) as enumeration:
            listed = controller.list_voices()
            enumeration.assert_called_once_with()
        listed[0]["id"] = "caller-mutated"
        voices[0]["id"] = "backend-mutated"
        controller.set_voice_id("synthetic-zh")
        with self.assertRaises(ValueError):
            controller.set_voice_id("missing-voice")
        self.assertEqual(controller.snapshot()["voice_id"], "synthetic-zh")
        controller.set_voice_style("engineer")
        controller.set_voice_enabled(False)
        controller.select_game("ac")
        controller.select_game("iracing")
        controller.select_game("ac")
        self.assertEqual(controller.snapshot()["voice_id"], "synthetic-zh")
        controller.start()
        self.assertTrue(entered.wait(1))
        self.assertEqual(captured[0]["voice_id"], "synthetic-zh")
        self.assertEqual(captured[0]["style"], "engineer")
        self.assertFalse(captured[0]["enabled"])
        self.assertTrue(controller.close(3))
        from voice_packs import preview_phrases
        expected_phrases = preview_phrases("engineer", address=controller.current_customer()["address"])
        with patch("coach_engine.run_voice_test", return_value=0) as voice_test:
            self.assertEqual(controller.test_voice(), 0)
            voice_test.assert_called_once_with(gain_db=18, style="engineer", voice_id="synthetic-zh", test_phrases=expected_phrases)
            voice_test.reset_mock()
            controller.set_voice_id(None)
            self.assertEqual(controller.test_voice(), 0)
            voice_test.assert_called_once_with(gain_db=18, style="engineer", test_phrases=expected_phrases)

    def test_english_voice_preview_uses_three_english_messages_without_changing_coach_style(self):
        controller = SessionController(process_probe=lambda _: False, garage61=Mock(),
                                       database_factory=lambda game: self.folder / game / "voice.db",
                                       customer_store=CustomerProfileStore(self.folder / "customers.json"))
        self.addCleanup(controller.close)
        with patch("speech_backend.list_local_voices", return_value=[
                {"id": "synthetic-en", "name": "English female", "language": "409", "gender": "Female"}]):
            controller.list_voices()
        controller.set_voice_id("synthetic-en")
        for style in ("friendly", "engineer"):
            with self.subTest(style=style), patch("coach_engine.run_voice_test", return_value=0) as voice_test:
                controller.set_voice_style(style)
                self.assertEqual(controller.test_voice(), 0)
                arguments = voice_test.call_args.kwargs
                self.assertEqual(arguments["voice_id"], "synthetic-en")
                self.assertEqual(arguments["style"], style)
                self.assertEqual(len(arguments["test_phrases"]), 3)
                self.assertTrue(all(phrase.isascii() for phrase in arguments["test_phrases"]))
                self.assertEqual(controller.snapshot()["voice_style"], style)

    def test_disconnect_and_stop_clear_recording_and_candidate_state(self):
        connected = threading.Event()
        disconnect = threading.Event()
        disconnected = threading.Event()

        def runner(*args, **kwargs):
            emit = kwargs["event_sink"]
            emit({"kind": "telemetry", "game_id": "ac", "connected": True, "phase": "recording",
                  "recording": True, "ac_dry_reference_available": True})
            connected.set()
            if not disconnect.wait(3):
                return 1
            emit({"kind": "status", "game_id": "ac", "connected": False, "phase": "waiting_game"})
            disconnected.set()
            kwargs["stop_event"].wait(3)
            return 0

        controller = SessionController(runner=runner, reader_factories={"ac": Mock()},
                                       process_probe=lambda _: False, garage61=Mock(),
                                       database_factory=lambda game: self.folder / game / "state.db",
                                       customer_store=CustomerProfileStore(self.folder / "customers.json"))
        self.addCleanup(controller.close)
        self.addCleanup(disconnect.set)
        controller.select_game("ac")
        controller.start()
        self.assertTrue(connected.wait(1))
        self.assertTrue(controller.snapshot()["recording"])
        self.assertTrue(controller.snapshot()["ac_dry_reference_available"])
        disconnect.set()
        self.assertTrue(disconnected.wait(1))
        self.assertFalse(controller.snapshot()["recording"])
        self.assertFalse(controller.snapshot()["ac_dry_reference_available"])
        controller.stop()
        self.assertTrue(controller.close(3))
        state = controller.snapshot()
        self.assertEqual(state["phase"], "stopped")
        self.assertFalse(state["recording"])
        self.assertFalse(state["ac_dry_reference_available"])


if __name__ == "__main__":
    unittest.main()
