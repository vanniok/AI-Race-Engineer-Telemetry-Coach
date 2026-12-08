"""Tests for the 3.0 review window wired to the untouched 2.0 host services."""
from contextlib import closing
import csv
import ctypes
from dataclasses import replace
import math
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from time import monotonic, sleep
import tkinter as tk
from tkinter import ttk
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from ac_reader import ACGraphics, ACPhysics, ACStatic, ACTelemetryReader
from advanced_review.saved_laps import SavedLapReview
from advanced_review.csv_import import read_reference
from app_controller import SessionController
from customer_profiles import CustomerProfileStore
from desktop_app import DesktopApp
from main import BenchmarkLoader, LapDetector, demo_samples, run_live
from storage import TelemetryStorage

ROOT = Path(__file__).resolve().parents[1]


def points(slower=0., before_brake=False, geometry=True):
    result = []
    for index in range(301):
        p = index / 300
        angle = math.tau * p
        turning = .21 <= p < .27 or .61 <= p < .67
        second_brake = .48 <= p < .51 if before_brake else .61 <= p < .63
        point = dict(elapsed_time=30 * p + slower * min(1., max(0., (p - .21) / .06)),
                     distance_pct=p, speed=75 if turning else 110, throttle=.35 if turning else 1.,
                     brake=.7 if .21 <= p < .23 or second_brake else 0., steering=.2 if turning else .01)
        if geometry:
            point.update(x=(100 + slower) * math.sin(angle), y=1., z=100 * math.cos(angle), heading=angle)
        result.append(point)
    return result


class IntegratedReview(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory(dir=ROOT / "integration_tests")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        profiles = CustomerProfileStore(self.root / "profiles.json")
        self.controller = SessionController(customer_store=profiles)
        self.controller._database_factory = lambda _: self.root / (self.controller.current_customer()["id"] + ".db")
        self.controller.create_customer("回归客户", "车手")
        self.store = TelemetryStorage(self.controller._customer_database("ac", self.controller.current_customer()))
        self.id = self.controller.current_customer()["id"]

    def save(self, data, *, wetness=1, track="test / short", car="test_car", use=None):
        store = use or self.store
        return store.save_lap(session_id="test-session", track_name=track, car_model=car, lap_number=1,
                              lap_time=data[-1]["elapsed_time"], track_temp=26., air_temp=20.,
                              points=data, track_wetness=wetness)

    def test_recorded_world_coordinates_pass_through_existing_lap_detector_and_storage(self):
        detector = LapDetector(record_geometry=True)
        legacy_detector = LapDetector()
        laps, old_laps = [], []
        for s in demo_samples(laps=2):
            angle = math.tau * s.lap_dist_pct
            s = replace(s, x=100 * math.sin(angle), y=4., z=100 * math.cos(angle),
                        heading=math.remainder(angle + math.pi, math.tau))
            laps.extend(detector.feed(s))
            old_laps.extend(legacy_detector.feed(s))
        self.assertGreaterEqual(len(laps), 2)
        self.assertEqual([lap.lap_time for lap in laps], [lap.lap_time for lap in old_laps])
        self.assertNotIn("x", old_laps[0].points[12])
        captured = laps[0].points
        self.assertTrue(all(v in captured[12] for v in ("x", "y", "z", "heading")))
        self.assertAlmostEqual(captured[-1]["x"], 0., places=2)
        self.assertAlmostEqual(abs(captured[-1]["heading"]), math.pi, places=2)
        number = self.save(captured)
        self.assertNotIn("x", self.store.get_lap(number)["points"][12])
        reader = SavedLapReview(self.controller)
        with reader._read() as db:
            actual = reader._samples(db, number)
        self.assertAlmostEqual(actual[12].x, captured[12]["x"])
        self.assertAlmostEqual(actual[12].z, captured[12]["z"])
        self.assertAlmostEqual(actual[12].heading, captured[12]["heading"])

    def test_legacy_schema_read_is_non_mutating_and_migration_preserves_rows(self):
        number = self.save(points(geometry=False))
        with closing(sqlite3.connect(self.store.db_path)) as db, db:
            for field in ("x", "y", "z", "heading"):
                db.execute(f"ALTER TABLE telemetry_points DROP COLUMN {field}")
        before = self.store.db_path.read_bytes()
        reader = SavedLapReview(self.controller)
        self.assertEqual(reader.history()[0]["id"], number)
        overview = reader.overview(number)
        self.assertEqual(overview["track"], [])
        self.assertEqual(self.store.db_path.read_bytes(), before)
        migrated = TelemetryStorage(self.store.db_path)
        self.assertEqual(migrated.get_lap(number)["point_count"], 301)
        with reader._read() as db:
            self.assertIsNone(reader._samples(db, number)[12].x)

    def test_automatic_and_local_manual_reference_follow_host_scope(self):
        reference = self.save(points())
        wrong_layout = self.save(points(), track="test / long")
        wrong_car = self.save(points(), car="other")
        wet = self.save(points(), wetness=2)
        current = self.save(points(.6))
        unknown = self.save(points(.9), wetness=None)
        reader = SavedLapReview(self.controller)
        overview = reader.overview(current)
        self.assertEqual(overview["reference"]["id"], reference)
        self.assertAlmostEqual(overview["delta"], .6)
        self.assertTrue({wrong_layout, wrong_car}.isdisjoint(lap["id"] for lap in overview["candidates"]))
        reader.set_comparison(wet)
        self.assertIn("路面不同或未知", reader.overview(current)["note"])
        reader.set_comparison(wrong_layout)
        self.assertEqual(reader.overview(current)["reference"]["id"], reference)
        self.assertIsNone(reader.overview(unknown)["reference"])
        reader.set_comparison(reference)
        self.assertEqual(reader.overview(unknown)["reference"]["id"], reference)
        self.assertIn("路面不同或未知", reader.overview(unknown)["note"])

    def test_client_switch_disables_old_review_and_empty_client_creates_no_db(self):
        self.save(points())
        reader = SavedLapReview(self.controller)
        self.controller.create_customer("另一客户", "车手")
        self.assertFalse(reader.valid_context())
        with self.assertRaisesRegex(ValueError, "客户或游戏"):
            reader.history()
        empty = SavedLapReview(self.controller)
        self.assertEqual(empty.history(), [])
        self.assertFalse(empty.path.exists())

    def test_export_review_reference_includes_geometry_and_preserves_host_history(self):
        reference = self.save(points())
        current = self.save(points(.6))
        reader = SavedLapReview(self.controller)
        picked = reader.overview(current)["reference"]
        before = self.store.get_lap(reference)
        self.assertEqual(picked["id"], reference)
        destination = self.root / "导出基准圈.CSV"
        reader.export_reference(picked["id"], destination)
        with destination.open(encoding="utf-8-sig", newline="") as stream:
            data = list(csv.DictReader(stream))
        self.assertEqual(len(data), 301)
        self.assertEqual(data[100]["layout_id"], "short")
        self.assertAlmostEqual(float(data[100]["lap_time"]), 30.)
        expected = points()[100]
        for key in ("x", "z", "heading"):
            self.assertAlmostEqual(float(data[100][key]), expected[key])
        self.assertEqual(self.store.get_lap(reference), before)

    def test_fixed_history_reference_is_persistent_and_scoped_to_review(self):
        fixed = self.save(points(.6), wetness=None)
        other = self.save(points(.1), wetness=None)
        current = self.save(points(.9), wetness=None)
        different = self.save(points(), wetness=None, track="test / long")
        reader = SavedLapReview(self.controller)
        incomplete = self.save(points()[50:], wetness=None)
        with self.assertRaises(ValueError):
            reader.set_reference(incomplete)
        reader.set_reference(fixed)
        self.assertIsNone(reader.overview(fixed)["delta"])
        self.assertIn("请选择另一客户圈", reader.overview(fixed)["note"])
        self.assertFalse(reader.detail(fixed, 1)["comparable"])
        reopened = SavedLapReview(self.controller)
        self.assertEqual(reopened.overview(current)["reference"]["id"], fixed)
        self.assertAlmostEqual(reopened.overview(current)["delta"], .3)
        reopened.set_comparison(other)
        self.assertEqual(reopened.overview(current)["reference"]["id"], other)
        reopened.set_comparison("auto")
        self.assertIsNone(reopened.overview(current)["reference"])
        self.assertIsNone(reopened.overview(different)["reference"])
        self.assertEqual(SavedLapReview(self.controller).overview(current)["reference"]["id"], fixed)
        self.assertIsNone(self.store.find_surface_coaching_reference("test / short", "test_car", "unknown"))

    def test_faster_history_reference_requires_same_conditions_and_complete_geometry(self):
        fixed = self.save(points(.7), wetness=None)
        current = self.save(points(1.), wetness=None)
        self.save(points(), wetness=1)
        self.save(points(), wetness=2)
        self.save(points(), wetness=None, track="other / short")
        self.save(points(), wetness=None, track="test / long")
        self.save(points(), wetness=None, car="other_car")
        self.save(points(.05, geometry=False), wetness=None)
        self.save(points(.04)[40:], wetness=None)
        reader = SavedLapReview(self.controller)
        self.assertIsNone(reader.overview(current, promote_faster=True)["reference"])
        reader.set_reference(fixed)
        self.assertEqual(reader.overview(current, promote_faster=True)["reference"]["id"], fixed)

        self.save(points(.5), wetness=None)
        fastest = self.save(points(.2), wetness=None)
        self.save(points(.3), wetness=None)
        tie = self.save(points(.2), wetness=None)
        old_lap = self.store.get_lap(fixed)
        self.assertEqual(reader.overview(current)["reference"]["id"], fixed)
        promoted = reader.overview(fastest, promote_faster=True)
        self.assertEqual(promoted["reference"]["id"], fastest)
        self.assertIsNone(promoted["delta"])
        self.assertIn("当前圈已设为基准", promoted["note"])
        self.assertEqual(reader.overview(tie, promote_faster=True)["reference"]["id"], fastest)
        reopened = SavedLapReview(self.controller).overview(current)
        self.assertEqual(reopened["reference"]["id"], fastest)
        self.assertAlmostEqual(reopened["delta"], .8)
        self.assertEqual(self.store.get_lap(fixed), old_lap)

    def test_automatic_update_keeps_imported_csv_reference(self):
        fixed = self.save(points(.7), wetness=None)
        faster = self.save(points(.2), wetness=None)
        reader = SavedLapReview(self.controller)
        csv_path = self.root / "固定基准.csv"
        reader.export_reference(fixed, csv_path)
        reader.import_reference(csv_path)
        result = reader.overview(faster, promote_faster=True)
        self.assertEqual(result["reference"]["id"], "csv")
        self.assertAlmostEqual(result["delta"], -.5)
        self.assertEqual(SavedLapReview(self.controller).overview(faster)["reference"]["id"], "csv")

    def test_csv_reference_roundtrip_validation_persistence_and_client_isolation(self):
        reference = self.save(points(), wetness=None)
        current = self.save(points(.6), wetness=None)
        reader = SavedLapReview(self.controller)
        csv_path = self.root / "基准圈.CSV"
        reader.export_reference(reference, csv_path)
        csv_data = read_reference(csv_path)
        reader.import_reference(csv_path)
        bad = self.root / "broken.csv"
        bad.write_text("lap_time\n30\n", encoding="utf-8")
        with self.assertRaises(ValueError):
            reader.import_reference(bad)
        different = self.save(points(), wetness=None, track="test / long")
        second_csv = self.root / "long.csv"
        reader.export_reference(different, second_csv)
        reader.import_reference(second_csv)
        self.assertEqual(reader.overview(different)["reference"]["label"], "CSV · long.csv")
        csv_path.unlink()
        reopened = SavedLapReview(self.controller)
        result = reopened.overview(current)
        self.assertEqual(result["reference"]["label"], "CSV · 基准圈.CSV")
        self.assertAlmostEqual(result["delta"], .6)
        detail = reopened.detail(current, 1)
        self.assertTrue(detail["comparable"])
        self.assertEqual(detail["reference_clock"], "csv")
        self.assertIsNotNone(detail["reference"][0]["heading"])
        exported = self.root / "reexported.csv"
        reopened.export_reference("csv", exported)
        self.assertEqual(read_reference(exported).samples, csv_data.samples)
        self.controller.create_customer("另一客户", "车手")
        profile = self.controller.current_customer()
        other = TelemetryStorage(self.controller._customer_database("ac", profile))
        other_lap = self.save(points(.6), wetness=None, use=other)
        self.assertIsNone(SavedLapReview(self.controller).overview(other_lap)["reference"])

    def test_previous_brake_extends_both_measured_paths_and_old_laps_still_compare(self):
        self.save(points())
        current = self.save(points(.6, before_brake=True))
        reader = SavedLapReview(self.controller)
        self.assertTrue(reader.overview(current)["track"])
        self.assertIsNone(reader.detail(current, 1)["brake_history"])
        detail = reader.detail(current, 2)
        data = detail["brake_history"]
        self.assertAlmostEqual(data["markers"]["customer"]["p"], .48)
        for side in ("reference", "customer"):
            self.assertAlmostEqual(data["paths"][side][0]["p"], .48)
        older = self.save(points(.7, geometry=False))
        reader.overview(older)
        detail = reader.detail(older, 1)
        self.assertTrue(detail["comparable"])
        self.assertTrue(all(s["x"] is None for s in detail["customer"]))

    def test_unknown_surface_brake_voice_is_limited_to_single_player_advanced(self):
        class ReadyLoader(BenchmarkLoader):
            def poll(self):
                if not getattr(self, "waited_initial", False):
                    self.waited_initial = True
                    # Let the asynchronous loader publish before accelerated playback moves on.
                    deadline = monotonic() + 3
                    while self._results.empty() and monotonic() < deadline:
                        sleep(.001)
                return super().poll()

        for beginner in (False, True):
            with self.subTest(beginner=beginner):
                database = self.root / ("beginner.db" if beginner else "advanced.db")
                storage = TelemetryStorage(database)
                base = [dict(distance_pct=i / 1000, elapsed_time=i * .092, speed=120,
                             brake=.6 if 500 <= i < 600 else 0., throttle=.5, steering=0.)
                        for i in range(1001)]
                unknown = self.save(base, wetness=None, track="DEMO Circuit", car="DEMO Car", use=storage)
                dry = [dict(point, elapsed_time=point["elapsed_time"] * .95) for point in base]
                self.save(dry, wetness=1, track="DEMO Circuit", car="DEMO Car", use=storage)
                samples = iter(replace(sample, track_length_m=3000, track_wetness=None, brake=0.)
                               for sample in demo_samples(laps=2, points_per_lap=400))
                clock = [1000.]

                def read():
                    item = next(samples, None)
                    if item is None:
                        raise KeyboardInterrupt
                    clock[0] = item.monotonic_time
                    return item

                reader = Mock(is_connected=True, read_sample=read)
                coach = Mock()
                coach.announce_brake_cue.side_effect = lambda _message, current: current()
                simulated_time = SimpleNamespace(monotonic=lambda: clock[0], sleep=lambda _: None)
                events = []
                with (patch("main.time", simulated_time), patch("main.BenchmarkLoader", ReadyLoader),
                      patch("main.CoachEngine", return_value=coach)):
                    result = run_live(database, 30, 5, True, reader_factory=lambda: reader,
                                      event_sink=events.append, brake_cues_enabled=True,
                                      beginner_brake_cues=beginner, manual_surface_only=True,
                                      voice_settings=lambda: {"enabled": True, "surface_mode": "auto"})
                self.assertEqual(result, 0)
                self.assertTrue(any(e.get("feedback_event") == "surface_unknown" for e in events))
                advice = [event["last_message"] for event in events if event["kind"] == "advice"]
                if beginner:
                    self.assertEqual(advice, [])
                    coach.set_benchmark.assert_not_called()
                    coach.announce_brake_cue.assert_not_called()
                else:
                    self.assertTrue(advice)
                    self.assertEqual(coach.set_benchmark.call_args_list[0].args[1], unknown)
                    for message in advice:
                        self.assertRegex(message, r"^前方(?:刹车点\d+米|准备刹车)$")

    @unittest.skipUnless(os.environ.get("ADVANCED_TK_TEST") == "1", "启用原生 Tk 验证")
    def test_baseline_buttons_pin_current_lap_and_import_csv(self):
        reference = self.save(points(), wetness=None)
        current = self.save(points(.6), wetness=None)
        root = tk.Tk()
        root.withdraw()
        self.addCleanup(root.destroy)
        host = SimpleNamespace(root=root, controller=self.controller, _closing=False,
                               _race_active=lambda: False, _show_error=Mock())
        DesktopApp._open_advanced_review(host)
        desk = host._advanced_review
        self.addCleanup(desk.close)
        desk.root.attributes("-alpha", 0.0)
        desk.choose_lap(reference)
        desk.set_reference_button.invoke()
        self.assertIn("当前圈已设为基准", desk.note.get())
        desk.choose_lap(current)
        self.assertEqual(desk.overview["reference"]["id"], reference)
        csv_path = self.root / "按钮导入.csv"
        desk.app.export_reference(reference, csv_path)
        button, = [item for frame in desk.review.winfo_children() for item in frame.winfo_children()
                   if isinstance(item, ttk.Button) and item.cget("text") == "导入基准圈 CSV"]
        with patch("advanced_review.window.filedialog.askopenfilename", return_value=str(csv_path)):
            button.invoke()
        self.assertEqual(desk.overview["reference"]["id"], "csv")
        self.assertIn("CSV", desk.summary.get())
        host._show_error.assert_not_called()

    @unittest.skipUnless(os.environ.get("ADVANCED_TK_TEST") == "1", "启用原生 Tk 验证")
    def test_automatic_update_switch_refreshes_and_new_window_keeps_only_reference(self):
        fixed = self.save(points(.7), wetness=None)
        faster = self.save(points(.4), wetness=None)
        SavedLapReview(self.controller).set_reference(fixed)
        root = tk.Tk()
        root.withdraw()
        self.addCleanup(root.destroy)
        host = SimpleNamespace(root=root, controller=self.controller, _closing=False,
                               _race_active=lambda: False, _show_error=Mock())
        DesktopApp._open_advanced_review(host)
        desk = host._advanced_review
        self.addCleanup(lambda: desk.close() if desk.root.winfo_exists() else None)
        desk.root.attributes("-alpha", 0.0)
        self.assertFalse(desk.auto_promote.get())
        self.assertEqual(desk.overview["reference"]["id"], fixed)
        checkbox, = [widget for widget in desk.review.winfo_children()
                     if isinstance(widget, ttk.Checkbutton)
                     and widget.cget("text") == "更快有效圈自动更新基准"]
        refresh, = [widget for frame in desk.review.winfo_children() for widget in frame.winfo_children()
                    if isinstance(widget, ttk.Button) and widget.cget("text") == "刷新历史"]
        checkbox.invoke()
        self.assertTrue(desk.auto_promote.get())
        self.assertEqual(desk.overview["reference"]["id"], faster)
        self.assertIn("当前圈已设为基准", desk.note.get())

        fastest = self.save(points(.2), wetness=None)
        desk.lap_box.current(1)
        desk.lap_box.event_generate("<<ComboboxSelected>>")
        root.update()
        self.assertEqual(desk.overview["reference"]["id"], faster)
        refresh.invoke()
        self.assertEqual(desk.overview["reference"]["id"], fastest)
        self.assertEqual(desk.lap, fixed)

        other_group_fixed = self.save(points(.7), wetness=None, track="test / long")
        other_group_fastest = self.save(points(.1), wetness=None, track="test / long")
        desk.app.set_reference(other_group_fixed)
        refresh.invoke()
        original_group = desk.group_box.current()
        other_group = list(desk.group_box["values"]).index("test / long · test_car")
        desk.group_box.current(other_group)
        desk.group_box.event_generate("<<ComboboxSelected>>")
        root.update()
        self.assertEqual(desk.overview["reference"]["id"], other_group_fastest)
        desk.group_box.current(original_group)
        desk.group_box.event_generate("<<ComboboxSelected>>")
        root.update()
        self.assertEqual(desk.overview["reference"]["id"], fastest)

        checkbox.invoke()
        next_fastest = self.save(points(.1), wetness=None)
        refresh.invoke()
        self.assertEqual(desk.overview["reference"]["id"], fastest)
        desk.close()
        DesktopApp._open_advanced_review(host)
        reopened = host._advanced_review
        self.addCleanup(reopened.close)
        reopened.root.attributes("-alpha", 0.0)
        self.assertFalse(reopened.auto_promote.get())
        self.assertEqual(reopened.lap, next_fastest)
        self.assertEqual(reopened.overview["reference"]["id"], fastest)
        host._show_error.assert_not_called()

    @unittest.skipUnless(os.environ.get("ADVANCED_TK_TEST") == "1", "启用原生 Tk 验证")
    def test_review_groups_laps_by_full_layout_and_car_and_keeps_selection_on_refresh(self):
        first = self.save(points(), wetness=None, track="brands_hatch / indy", car="mazda")
        second = self.save(points(.6), wetness=None, track="brands_hatch / indy", car="mazda")
        other_car = self.save(points(), wetness=None, track="brands_hatch / indy", car="audi")
        other_layout = self.save(points(), wetness=None, track="brands_hatch / gp", car="mazda")
        newest = self.save(points(), wetness=None, track="brands_hatch / gp", car="audi")
        root = tk.Tk()
        root.withdraw()
        self.addCleanup(root.destroy)
        host = SimpleNamespace(root=root, controller=self.controller, _closing=False,
                               _race_active=lambda: False, _show_error=Mock())
        DesktopApp._open_advanced_review(host)
        desk = host._advanced_review
        self.addCleanup(desk.close)
        desk.root.attributes("-alpha", 0.0)
        root.update()
        self.assertEqual(desk.lap, newest)
        self.assertEqual(len(desk.lap_box["values"]), 1)

        for group, expected in (("brands_hatch / gp · mazda", [other_layout]),
                                ("brands_hatch / indy · audi", [other_car]),
                                ("brands_hatch / indy · mazda", [second, first])):
            desk.group_box.current(list(desk.group_box["values"]).index(group))
            desk.group_box.event_generate("<<ComboboxSelected>>")
            root.update()
            self.assertEqual([lap["id"] for lap in desk.laps], expected)
            self.assertEqual(len(desk.lap_box["values"]), len(expected))
            self.assertEqual(desk.lap, expected[0])

        desk.lap_box.current(1)
        desk.lap_box.event_generate("<<ComboboxSelected>>")
        root.update()
        new_lap = self.save(points(.2), wetness=None, track="brands_hatch / gp", car="audi")
        desk.refresh_history()
        self.assertEqual(desk.group_box.get(), "brands_hatch / indy · mazda")
        self.assertEqual(desk.lap, first)
        self.assertEqual([lap["id"] for lap in desk.laps], [second, first])
        desk.refresh_history(lap_id=new_lap)
        self.assertEqual(desk.group_box.get(), "brands_hatch / gp · audi")
        self.assertEqual(desk.lap, new_lap)
        self.assertEqual([lap["id"] for lap in desk.laps], [new_lap, newest])
        host._show_error.assert_not_called()

    @unittest.skipUnless(os.environ.get("ADVANCED_TK_TEST") == "1", "启用原生 Tk 验证")
    def test_home_advanced_review_button_and_customer_center_tabs_route(self):
        reference = self.save(points(), wetness=None)
        current = self.save(points(.6), wetness=None)
        root = tk.Tk()
        root.withdraw()
        self.addCleanup(root.destroy)
        with patch("desktop_app.BackgroundTask"), patch.object(DesktopApp, "_refresh"):
            host = DesktopApp(root, self.controller, race_viewer=Mock(running=False))
        host.tasks.busy = False
        host._task = Mock()
        center = host._center
        center["visible"] = True
        center["notebook"].select(center["pages"]["成绩与复盘"])
        modes = center["review_modes"]
        single, race = modes.tabs()
        self.assertEqual([modes.tab(tab, "text") for tab in modes.tabs()],
                         ["单车练习", "AI 多车竞赛"])
        button = host._advanced_review_button
        self.assertEqual(button.cget("text"), "进阶复盘")
        self.assertEqual(button.cget("style"), host._beginner_phrase_button.cget("style"))
        self.assertEqual(button.master.grid_info()["column"], host._brake_cues_checkbox.grid_info()["column"])
        self.assertGreater(button.master.grid_info()["row"], host._brake_cues_checkbox.grid_info()["row"])
        self.assertEqual(host._brake_cues_checkbox.cget("text"), "进阶提醒")
        for tab, expected in ((race, "读取AI 比赛归档"), (single, "读取成绩与复盘")):
            modes.select(tab)
            root.update()
            host._task.reset_mock()
            host._load_center_page(force=True)
            self.assertEqual(host._task.call_args.args[0], expected)
        host._single_options_checkbox.invoke()
        button.invoke()
        root.update()
        self.assertEqual(modes.select(), str(single))
        desk = host._advanced_review
        self.addCleanup(lambda: desk.close() if desk.root.winfo_exists() else None)
        desk.root.attributes("-alpha", 0.0)
        self.assertIs(desk.root.master, root)
        self.assertNotEqual(desk.root, center["window"])
        self.assertEqual(desk.lap, current)
        self.assertIsNone(desk.overview["reference"])
        desk.choose_lap(reference)
        desk.set_reference_button.invoke()
        desk.choose_lap(current)
        root.update()
        self.assertEqual(desk.overview["reference"]["id"], reference)
        self.assertIn("两圈路面不同或未知", desk.note.get())
        self.assertFalse(self.controller.is_running)
        desk.close()
        button.invoke()
        root.update()
        reopened = host._advanced_review
        self.assertIsNot(reopened, desk)
        self.addCleanup(reopened.close)
        self.assertTrue(reopened.root.winfo_exists())

    @unittest.skipUnless(os.environ.get("ADVANCED_TK_TEST") == "1", "启用原生 Tk 验证")
    def test_host_button_path_opens_review_without_starting_legacy_coach(self):
        self.save(points())
        current = self.save(points(.6, before_brake=True))
        root = tk.Tk()
        root.withdraw()
        self.addCleanup(root.destroy)
        host = SimpleNamespace(root=root, controller=self.controller, _closing=False,
                               _race_active=lambda: False, _show_error=Mock())
        DesktopApp._open_advanced_review(host)
        desk = host._advanced_review
        desk.root.attributes("-alpha", 0.0)
        root.update()
        self.assertEqual(desk.lap, current)
        self.assertFalse(self.controller.is_running)
        self.assertEqual(tuple(desk.rate["values"]), ("0.05×", "0.1×", "0.25×", "0.5×", "1×"))
        self.assertEqual(desk.rate.current(), 4)
        x, y = next((x, y) for i, x, y in desk.markers if i == 2)
        desk.map.event_generate("<Button-1>", x=round(x), y=round(y))
        root.update()
        self.assertEqual(desk.corner, 2)
        self.assertAlmostEqual(desk.replay.start, .48)
        self.assertAlmostEqual(desk.scene.cursor[0].p, desk.scene.cursor[1].p)
        desk.sync_mode.current(1)
        desk.change_mode(None)
        desk.seek_to("0.5")
        self.assertAlmostEqual(desk.replay.read("time", desk.replay.max_time)[2], 0.)
        desk.scene.zoom_by(1.25)
        self.assertEqual(desk.scene.zoom, 1.25)
        desk.scene.reset_view()
        desk._transparency("100")
        self.assertEqual(desk.scene.plot.itemcget(desk.scene.own_car.item, "state"), "hidden")
        desk._transparency("0")
        self.assertEqual(desk.scene.plot.itemcget(desk.scene.own_car.item, "state"), "normal")
        desk.toggle_play()
        root.update()
        self.assertIsNotNone(desk.animation)
        desk.pause()
        DesktopApp._open_advanced_review(host)
        self.assertIs(host._advanced_review, desk)
        host._race_active = lambda: True
        root.after(350, root.quit)
        root.mainloop()
        self.assertFalse(desk.root.winfo_exists())
        DesktopApp._open_advanced_review(host)
        self.assertIs(host._advanced_review, desk)
        host._show_error.assert_not_called()


class SharedMemoryFields(unittest.TestCase):
    def test_existing_reader_exposes_original_geometry_fields(self):
        graphics, physics, static = ACGraphics(), ACPhysics(), ACStatic()
        for key, text in dict(acVersion="1.16.4", smVersion="1.7", track="test",
                              trackConfiguration="short", carModel="car").items():
            for i, ch in enumerate(text):
                getattr(static, key)[i] = ord(ch)
        graphics.status, graphics.packetId = 2, 4
        graphics.carCoordinates[:] = (20., 2., -10.)
        physics.speedKmh, physics.heading = 80., 1.25
        buffers = dict(acpmf_graphics=graphics, acpmf_physics=physics, acpmf_static=static)

        class Page:
            def __init__(self, name, size):
                self.data = buffers[name]
                if ctypes.sizeof(self.data) != size:
                    raise AssertionError("page size")
            def read(self):
                return bytes(self.data)
            def close(self):
                pass

        reader = ACTelemetryReader(memory_factory=Page)
        self.addCleanup(reader.shutdown)
        sample = reader.read_sample()
        self.assertEqual((sample.x, sample.y, sample.z, sample.heading), (20., 2., -10., 1.25))
