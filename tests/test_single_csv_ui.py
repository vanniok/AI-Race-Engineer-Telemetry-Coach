# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
"""Single-file import admission and UI wiring with synthetic state only."""
from pathlib import Path
from types import SimpleNamespace
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from app_controller import SessionController
import desktop_app as ui
import desktop_win32 as native
from tests.test_records_ui import Var, Widget
import tests.test_records_ui as record_fixtures


PROJECT = Path(__file__).resolve().parents[1]


class SingleCsvImportUiTests(unittest.TestCase):
    def setUp(self):
        work = PROJECT / "work"
        work.mkdir(exist_ok=True)
        self.temporary = tempfile.TemporaryDirectory(dir=work, prefix="single-csv-ui-")
        self.addCleanup(self.temporary.cleanup)
        self.folder = Path(self.temporary.name)
        self.csv = self.folder / "lap.csv"
        self.state = {"customer_id": "a" * 32, "game_id": "ac", "running": False}
        self.controller = Mock()
        self.controller.snapshot.side_effect = lambda: dict(self.state)
        self.controller.import_reference.return_value = {
            "id": "external:7", "status": "review_only", "source_name": "本机个人遥测记录"}
        self.app = object.__new__(ui.DesktopApp)
        self.app._closing = False
        self.app.root = Mock()
        self.app.controller = self.controller
        self.app.tasks = SimpleNamespace(busy=False)
        self.app._vars = {"task": Var()}
        self.app._show_error = Mock()
        self.jobs = []
        self.app._task = lambda name, action, callback=None: self.jobs.append((action, callback))
        self.path_patch = patch.object(ui, "local_path", side_effect=lambda value:
                                       self.folder / "imports" if value == "imports" else Path(value))
        self.path_patch.start()
        self.addCleanup(self.path_patch.stop)
        self.dialog = self.enterContext(patch.object(ui.filedialog, "askopenfilename", return_value=str(self.csv)))
        self.info = self.enterContext(patch.object(ui.messagebox, "showinfo"))

    def run_job(self):
        action, callback = self.jobs.pop()
        value = action()
        if callback:
            callback(value)

    def test_one_file_dialog_and_one_csv_argument_with_frozen_owner(self):
        self.app._import_reference()
        self.dialog.assert_called_once()
        self.assertIn("单文件", self.dialog.call_args.kwargs["title"])
        self.run_job()
        self.controller.import_reference.assert_called_once_with(
            self.csv, expected_customer_id="a" * 32, expected_game_id="ac")
        self.assertIn("external:7", self.app._vars["task"].get())
        self.assertIn("review_only", self.app._vars["task"].get())
        self.info.assert_called_once()

    def test_cancel_file_picker_does_not_submit_import(self):
        self.dialog.return_value = ""
        self.app._import_reference()
        self.assertEqual(self.jobs, [])
        self.controller.import_reference.assert_not_called()

    def test_switch_while_file_picker_open_is_rejected(self):
        def switched(**options):
            self.state["customer_id"] = "b" * 32
            return str(self.csv)
        self.dialog.side_effect = switched
        self.app._import_reference()
        self.assertEqual(self.jobs, [])
        self.app._show_error.assert_called_once()
        self.controller.import_reference.assert_not_called()

    def test_queued_old_customer_or_game_is_rejected_before_import(self):
        for key, value in (("customer_id", "b" * 32), ("game_id", "iracing")):
            with self.subTest(key=key):
                self.state.update(customer_id="a" * 32, game_id="ac")
                self.app._import_reference()
                self.state[key] = value
                with self.assertRaises(ValueError):
                    self.run_job()
        self.controller.import_reference.assert_not_called()

    def test_stale_completion_does_not_show_success_under_another_customer(self):
        self.app._import_reference()
        action, callback = self.jobs.pop()
        result = action()
        self.state["customer_id"] = "b" * 32
        with self.assertRaises(ValueError):
            callback(result)
        self.info.assert_not_called()

    def test_busy_or_closing_does_not_open_dialog(self):
        self.app.tasks.busy = True
        self.app._import_reference()
        self.app.tasks.busy = False
        self.app._closing = True
        self.app._import_reference()
        self.dialog.assert_not_called()

    def test_shared_hint_describes_only_local_single_csv(self):
        self.assertIn("本软件", ui.CSV_IMPORT_HINT)
        self.assertIn("完整遥测", ui.CSV_IMPORT_HINT)
        self.assertNotIn("JSON", ui.CSV_IMPORT_HINT)
        self.assertNotIn("CSV +", ui.CSV_IMPORT_HINT)


class SingleCsvControllerTests(unittest.TestCase):
    def controller(self):
        controller = object.__new__(SessionController)
        controller._actions = threading.Lock()
        controller._lock = threading.RLock()
        controller._customer = {"id": "a" * 32}
        controller._deleting_customer = False
        controller.selected_game = "ac"
        controller._customer_database = Mock(return_value=PROJECT / "work" / "fake-single-csv.db")
        return controller

    def test_controller_routes_only_to_local_import_and_holds_action_lock(self):
        controller = self.controller()
        storage = SimpleNamespace(db_path=PROJECT / "work" / "fake-single-csv.db", game_id="ac")
        controller._record_storage = Mock(return_value=storage)
        with patch("reference_library.ExternalReferenceLibrary") as library:
            def imported(path):
                self.assertFalse(controller._actions.acquire(blocking=False))
                return {"id": "external:9", "status": "review_only"}
            library.return_value.import_local_csv.side_effect = imported
            result = controller.import_reference(PROJECT / "work" / "local.csv",
                                                  expected_customer_id="a" * 32, expected_game_id="ac")
        controller._record_storage.assert_called_once_with("a" * 32, "ac")
        library.assert_called_once_with(storage.db_path, game_id="ac")
        library.return_value.import_local_csv.assert_called_once_with(PROJECT / "work" / "local.csv")
        library.return_value.import_csv.assert_not_called()
        self.assertEqual(result["id"], "external:9")
        self.assertTrue(controller._actions.acquire(blocking=False))
        controller._actions.release()

    def test_actual_context_guard_rejects_old_owner_before_library_or_database(self):
        for options in ({"expected_customer_id": "b" * 32, "expected_game_id": "ac"},
                        {"expected_customer_id": "a" * 32, "expected_game_id": "iracing"}):
            with self.subTest(options=options):
                controller = self.controller()
                with patch("reference_library.ExternalReferenceLibrary") as library:
                    with self.assertRaisesRegex(ValueError, "客户或游戏"):
                        controller.import_reference(PROJECT / "work" / "local.csv", **options)
                    library.assert_not_called()
                controller._customer_database.assert_not_called()

    def test_outside_path_rejected_without_storage(self):
        controller = self.controller()
        controller._record_storage = Mock()
        with self.assertRaises(ValueError):
            controller.import_reference(PROJECT.parent / "outside.csv")
        controller._record_storage.assert_not_called()


class SingleCsvNativeTests(unittest.TestCase):
    def app(self):
        app = object.__new__(native.NativeDesktop)
        app.controller = Mock()
        state = {"customer_id": "a" * 32, "game_id": "ac"}
        app.controller.snapshot.side_effect = lambda: dict(state)
        app._text = Mock(return_value=str(PROJECT / "work" / "local.csv"))
        app._job = Mock()
        return app, state

    def test_native_import_never_reads_metadata_control(self):
        app, state = self.app()
        app._import_reference()
        self.assertEqual({call.args[0] for call in app._text.call_args_list}, {"csv"})
        action, callback = app._job.call_args.args[1:]
        app.controller.import_reference.return_value = {"id": "external:3", "status": "review_only"}
        callback(action())
        app.controller.import_reference.assert_called_once_with(
            PROJECT / "work" / "local.csv", expected_customer_id="a" * 32, expected_game_id="ac")
        self.assertIn("external:3", app.task_message)

    def test_native_old_queued_customer_is_rejected(self):
        app, state = self.app()
        app._import_reference()
        action = app._job.call_args.args[1]
        state["customer_id"] = "b" * 32
        with self.assertRaises(ValueError):
            action()
        app.controller.import_reference.assert_not_called()


class SingleCsvExportMessageTests(unittest.TestCase):
    def test_complete_export_message_omits_metadata_and_none(self):
        fixture = record_fixtures.RecordWindowTests(methodName="test_selected_lap_export_freezes_customer_and_game")
        fixture.setUp()
        try:
            fixture.app.controller.export_lap.return_value = {"csv": "synthetic/lap.csv", "metadata": None}
            fixture.app._review_window(fixture.app.controller.history)
            # The existing UI fixture retains actual callback/identity wiring.
            table = next(widget for widget in Widget.all if widget.rows)
            table.selected = ("2",)
            table.bindings["<<TreeviewSelect>>"]()
            fixture.button("导出所选圈 CSV").options["command"]()
            texts = [widget.options["textvariable"].get() for widget in Widget.all
                     if "textvariable" in widget.options]
            text = next(value for value in texts if "单个 CSV" in value)
            self.assertIn("单个 CSV", text)
            self.assertIn("synthetic/lap.csv", text)
            self.assertNotIn("None", text)
            self.assertNotIn("配套信息", text)
        finally:
            fixture.doCleanups()


if __name__ == "__main__":
    unittest.main()
