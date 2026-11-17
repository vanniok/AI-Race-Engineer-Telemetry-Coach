# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
"""F14 tests using saved telemetry, with an opt-in real Tk navigation check."""
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import Mock

import numpy as np

from app_controller import SessionController
from customer_profiles import CustomerProfileStore
from lap_records import LapRecordService
from reference_library import ExternalReferenceLibrary
from runtime_paths import app_root
from telemetry_curves import CHANNEL_LABELS, GRID
from tools.seed_f14_demo import CAR, TRACK, demo_points


class CurveTests(unittest.TestCase):
    def setUp(self):
        work = app_root() / "work"
        work.mkdir(exist_ok=True)
        temp = tempfile.TemporaryDirectory(dir=work, prefix="chart_")
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        customers = CustomerProfileStore(root / "customers.json")
        self.controller = SessionController(
            customer_store=customers,
            database_factory=lambda game: root / customers.current_customer()["id"] / game / "laps.db",
            garage61=object(), process_probe=lambda _: False,
        )
        self.controller.select_game("iracing")
        self.addCleanup(self.controller.close)
        self.storage = self.controller._record_storage()
        self.service = LapRecordService(self.storage, self.storage._customer_id)
        self.slow = self.save(91, offset=0.08)
        self.fast = self.save(89.2)

    def save(self, duration, *, wetness=1, offset=0, track=TRACK, points=None):
        return self.storage.save_lap(
            session_id="test-f14", track_name=track, car_model=CAR, lap_number=1,
            lap_time=duration, track_temp=23.0, air_temp=20.0, track_wetness=wetness,
            points=demo_points(duration, offset) if points is None else points)

    def curves(self, reference=None, surface="dry", context=None):
        state = context or self.controller.snapshot()
        return self.controller.get_lap_curves(
            (TRACK, CAR, surface), reference, expected_customer_id=state["customer_id"],
            expected_game_id=state["game_id"])

    def selected_curves(self, first, second, context=None):
        state = context or self.controller.snapshot()
        return self.controller.get_lap_curves(
            selected_lap_ids=(first, second), expected_customer_id=state["customer_id"],
            expected_game_id=state["game_id"])

    def test_four_channels_same_progress_and_units(self):
        result = self.curves()
        self.assertEqual(result["current"]["lap_time"], 89.2)
        self.assertEqual(result["reference"]["lap_time"], 91)
        for key, duration, offset in (("current", 89.2, 0), ("reference", 91, 0.08)):
            values = result[key]["values"]
            point = list(demo_points(duration, offset))[150]
            self.assertEqual(set(values), set(CHANNEL_LABELS))
            self.assertEqual(GRID[375], point["distance_pct"])
            for name, scale in (("speed", 1), ("throttle", 100), ("brake", 100), ("steering", 180 / np.pi)):
                self.assertAlmostEqual(values[name][375], point[name] * scale)
        self.assertTrue((result["current"]["values"]["steering"] < 0).any())

    def test_valid_csv_preferred_and_broken_csv_falls_back(self):
        best = Path(self.service.ensure_best(self.fast)["csv"])
        self.service.export_lap(self.slow)
        result = self.curves()
        for key in ("current", "reference"):
            self.assertEqual(result[key]["origin"], "完整遥测 CSV")
        best.write_bytes(b"invalid")
        self.assertEqual(self.curves()["current"]["origin"], "历史库原始采样")

    def test_automatic_surface_and_manual_external_reference(self):
        wet = self.save(85, wetness=2, offset=0.12)
        wet_slower = self.save(88, wetness=2)
        self.assertEqual(self.curves(surface="wet")["reference"]["lap_time"], 88)
        path = self.service.export_lap(wet)["csv"]
        library = ExternalReferenceLibrary(self.storage.db_path)
        imported = library.import_local_csv(path)
        result = self.curves(imported["id"])
        self.assertEqual(result["reference"]["origin"], "导入参考库")
        self.assertEqual(result["reference"]["surface"], "wet")
        self.assertEqual(len(result["notes"]), 2)
        self.assertEqual(self.curves(wet_slower)["reference"]["lap_time"], 88)
        self.assertEqual(self.curves()["reference"]["lap_time"], 91)

    def test_rejects_same_lap_other_layout_and_incomplete_telemetry(self):
        with self.assertRaisesRegex(ValueError, "自身比较"):
            self.curves(self.fast)
        wrong = self.save(90, track="另一个布局")
        with self.assertRaisesRegex(ValueError, "布局一致"):
            self.curves(wrong)
        sparse = self.save(90, points=list(demo_points(90, 0))[100:200])
        with self.assertRaisesRegex(ValueError, "缺少可绘制"):
            self.curves(sparse)
        gapped = self.save(95, points=[point for point in demo_points(95, 0)
                                     if not .4 < point["distance_pct"] < .5])
        self.assertTrue(np.isnan(self.curves(gapped)["reference"]["values"]["speed"][450]))

    def test_selected_pair_uses_exact_records_including_non_best_and_mixed_surfaces(self):
        wet = self.save(96, wetness=2, offset=0.11)
        self.save(95, wetness=2)
        result = self.selected_curves(wet, self.slow)
        for key, label, lap_id, time_s, surface, offset in (
                ("current", "圈 A", wet, 96, "wet", 0.11),
                ("reference", "圈 B", self.slow, 91, "dry", 0.08)):
            lap = result[key]
            self.assertEqual(lap["title"], f"{label} · #{lap_id}")
            self.assertEqual(lap["lap_time"], time_s)
            self.assertEqual(lap["surface"], surface)
            self.assertAlmostEqual(lap["values"]["speed"][375], list(demo_points(time_s, offset))[150]["speed"])
        self.assertIn("路面不同", result["notes"][0])
        same_surface = self.selected_curves(self.slow, self.fast)
        self.assertEqual(same_surface["notes"], [])

    def test_selected_pair_rejects_duplicate_missing_and_wrong_layout(self):
        wrong = self.save(92, track="另一个布局")
        with self.assertRaisesRegex(ValueError, "布局一致"):
            self.selected_curves(self.slow, wrong)
        with self.assertRaisesRegex(ValueError, "两个不同"):
            self.selected_curves(self.slow, self.slow)
        with self.assertRaisesRegex(ValueError, "刷新历史"):
            self.selected_curves(self.slow, 999)

    def test_customer_and_game_context_are_isolated(self):
        old = self.controller.snapshot()
        self.controller.create_customer("第二位测试客户", "车手")
        with self.assertRaisesRegex(ValueError, "已经切换"):
            self.curves(context=old)
        with self.assertRaisesRegex(ValueError, "已经切换"):
            self.selected_curves(self.fast, self.slow, context=old)
        with self.assertRaisesRegex(ValueError, "没有已保存"):
            self.curves()
        with self.assertRaisesRegex(ValueError, "刷新历史"):
            self.selected_curves(self.fast, self.slow)
        self.controller.select_customer(old["customer_id"])
        self.controller.select_game("ac")
        with self.assertRaisesRegex(ValueError, "已经切换"):
            self.curves(context=old)
        with self.assertRaisesRegex(ValueError, "已经切换"):
            self.selected_curves(self.fast, self.slow, context=old)
        with self.assertRaisesRegex(ValueError, "没有已保存"):
            self.curves()

    @unittest.skipUnless(os.environ.get("MILYUN_F14_TK_TEST") == "1", "requires Windows Tk")
    def test_real_tk_customer_history_button_and_hover(self):
        import tkinter as tk
        from tkinter import ttk
        from desktop_app import DesktopApp

        def find(widget, kind, *, label=None):
            for child in widget.winfo_children():
                if isinstance(child, kind) and (label is None or child.cget("text") == label):
                    return child
                found = find(child, kind, label=label)
                if found is not None:
                    return found
            return None

        wet = self.save(96, wetness=2, offset=0.11)
        root = tk.Tk()
        self.addCleanup(root.destroy)
        app = DesktopApp(root, self.controller)
        app._show_error = Mock()

        def wait_for(predicate):
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                root.update()
                result = predicate()
                if result:
                    return result
                time.sleep(0.015)
            self.fail("Timed out waiting for F14 UI")

        app._open_customer_center()
        notebook = app._center["notebook"]
        notebook.select(next(tab for tab in notebook.tabs() if notebook.tab(tab, "text") == "成绩与复盘"))
        button = wait_for(lambda: find(notebook, ttk.Button, label="对比曲线"))
        button.invoke()
        window = app._data_windows[-1]
        find(window, ttk.Button, label="绘制对比").invoke()
        canvas = find(window, tk.Canvas)
        wait_for(lambda: len(canvas.find_all()) > 25)
        labels = {canvas.itemcget(item, "text") for item in canvas.find_all() if canvas.type(item) == "text"}
        self.assertTrue({"速度（km/h）", "油门（%）", "刹车（%）", "方向盘转角（°）"} <= labels)
        canvas.event_generate("<Motion>", x=canvas.winfo_width() // 2, y=35)
        wait_for(lambda: canvas.find_withtag("cursor"))
        canvas.event_generate("<Leave>")
        root.update()
        self.assertFalse(canvas.find_withtag("cursor"))
        window.destroy()

        table = app._center["history_table"]

        def click_row(lap_id, *, control=False):
            x, y, _, height = table.bbox(str(lap_id), "#1")
            for event in ("<ButtonPress-1>", "<ButtonRelease-1>"):
                table.event_generate(event, x=x + 4, y=y + height // 2, state=0x0004 if control else 0)
            root.update()

        click_row(self.slow)
        click_row(wet, control=True)
        self.assertEqual(set(table.selection()), {str(wet), str(self.slow)})
        button.invoke()
        pair = wait_for(lambda: app._data_windows[-1] if app._data_windows[-1] is not window else None)
        pair_canvas = find(pair, tk.Canvas)
        wait_for(lambda: len(pair_canvas.find_all()) > 25)
        self.assertIsNone(find(pair, ttk.Combobox))
        self.assertIsNone(find(pair, ttk.Button, label="绘制对比"))
        legend = [widget.cget("text") for widget in pair.winfo_children()[0].winfo_children()
                  if isinstance(widget, tk.Label)]
        self.assertTrue(any(f"圈 A · #{wet}" in text and "1:36.000" in text and "湿地" in text for text in legend))
        self.assertTrue(any(f"圈 B · #{self.slow}" in text and "1:31.000" in text and "干地" in text for text in legend))
        app._show_error.assert_not_called()
        pair.destroy()

        find(notebook, ttk.Button, label="导出所选圈 CSV").invoke()
        self.assertIn("单选", str(app._show_error.call_args.args[0]))
        click_row(self.fast, control=True)
        button.invoke()
        self.assertIn("只选中", str(app._show_error.call_args.args[0]))
        self.assertIs(app._data_windows[-1], pair)
