# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
"""Gain settings only: synthetic profiles, fake Tk widgets, and silent previews."""
from collections import deque
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from app_controller import SessionController
from customer_profiles import CustomerProfileStore
import desktop_app as ui
from runtime_paths import app_root


VOICES = [{"id": "synthetic-zh", "name": "Microsoft Huihui", "language": "804", "gender": "Female"},
          {"id": "synthetic-en", "name": "Microsoft Zira", "language": "409", "gender": "Female"}]


class GainFixture:
    def setUp(self):
        work = app_root() / "work" / "pit_gain_audit" / "settings_tests"
        work.mkdir(parents=True, exist_ok=True)
        temporary = tempfile.TemporaryDirectory(dir=work)
        self.addCleanup(temporary.cleanup)
        self.folder = Path(temporary.name)
        self.path = self.folder / "synthetic_customers.json"

    def legacy_document(self):
        profile = {"id": "a" * 32, "nickname": "合成昵称", "address": "测试称呼", "legacy": True,
                   "voice_enabled": True, "voice_style": "friendly", "voice_id": None}
        return {"version": 1, "selected_id": profile["id"], "customers": [profile]}

    def write_document(self, data):
        self.path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        return self.path.read_bytes()


class GainProfileTests(GainFixture, unittest.TestCase):
    def test_legacy_version_one_defaults_in_memory_without_writing_or_renaming(self):
        document = self.legacy_document()
        original = self.write_document(document)
        store = CustomerProfileStore(self.path)
        self.assertEqual(store.current_customer(), {**document["customers"][0], "voice_gain_db": 18})
        self.assertEqual(store.list_customers()[0]["voice_gain_db"], 18)
        self.assertEqual(self.path.read_bytes(), original)
        self.assertEqual(list(self.folder.iterdir()), [self.path])
        store.update_voice(gain_db=21)
        saved = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(saved["version"], 1)
        self.assertEqual(saved["customers"][0], {**document["customers"][0], "voice_gain_db": 21})

    def test_optional_gain_keeps_original_fields_strict_and_rejects_invalid_gain(self):
        invalid = []
        for key in self.legacy_document()["customers"][0]:
            document = self.legacy_document()
            del document["customers"][0][key]
            invalid.append(document)
        document = self.legacy_document()
        document["customers"][0]["unexpected"] = 18
        invalid.append(document)
        for gain in (0, 17, 20, 25, True, 18.0, "18", None):
            document = self.legacy_document()
            document["customers"][0]["voice_gain_db"] = gain
            invalid.append(document)
        for document in invalid:
            with self.subTest(document=document):
                original = self.write_document(document)
                with self.assertRaisesRegex(ValueError, "原文件已保留"):
                    CustomerProfileStore(self.path)
                self.assertEqual(self.path.read_bytes(), original)

    def test_gain_choices_and_customer_memory_persist_on_explicit_saves(self):
        store = CustomerProfileStore(self.path)
        first = store.current_customer()
        self.assertEqual(first["voice_gain_db"], 18)
        self.assertFalse(self.path.exists())
        store.update_voice(gain_db=24)
        second = store.create_customer("合成乙", "乙")
        self.assertEqual(second["voice_gain_db"], 18)
        store.update_voice(gain_db=21)
        resumed = CustomerProfileStore(self.path)
        self.assertEqual(resumed.current_customer()["voice_gain_db"], 21)
        resumed.select_customer(first["id"])
        self.assertEqual(resumed.current_customer()["voice_gain_db"], 24)
        for gain in (18, 21, 24):
            resumed.update_voice(gain_db=gain)
            self.assertEqual(CustomerProfileStore(self.path).current_customer()["voice_gain_db"], gain)

    def test_invalid_gain_update_never_mutates_memory_or_disk(self):
        store = CustomerProfileStore(self.path)
        store.update_voice(gain_db=21)
        original, customer = self.path.read_bytes(), store.current_customer()
        for gain in (0, 19, True, 21.0, "24", None):
            with self.subTest(gain=gain), self.assertRaises(ValueError):
                store.update_voice(style="engineer", gain_db=gain)
            self.assertEqual(store.current_customer(), customer)
            self.assertEqual(self.path.read_bytes(), original)


class GainControllerTests(GainFixture, unittest.TestCase):
    def controller(self):
        def runner(*args, **options):
            options["stop_event"].wait(3)
            return 0

        controller = SessionController(customer_store=CustomerProfileStore(self.path), runner=runner,
                                       reader_factories={"iracing": Mock(), "ac": Mock()},
                                       database_factory=lambda game: self.folder / game / "synthetic.db")
        controller._voices = VOICES
        self.addCleanup(controller.close)
        return controller

    def test_atomic_apply_remembers_gain_for_customers_games_and_restart(self):
        controller = self.controller()
        first = controller.current_customer()
        with patch.object(controller._customer_store, "_write", wraps=controller._customer_store._write) as write:
            controller.apply_voice("engineer", "synthetic-en", gain_db=24)
            self.assertEqual(write.call_count, 1)
        self.assertEqual(controller.snapshot()["voice_gain_db"], 24)
        self.assertEqual(controller._voice_settings()["gain_db"], 24)
        controller.apply_voice("friendly", "synthetic-zh")  # Existing two-argument callers retain gain.
        self.assertEqual(controller.snapshot()["voice_gain_db"], 24)
        controller.select_game("ac")
        self.assertEqual(controller.snapshot()["voice_gain_db"], 24)
        controller.create_customer("合成车手", "独立称呼")
        self.assertEqual(controller.snapshot()["voice_gain_db"], 18)
        self.assertEqual(controller._voice_settings()["customer_name"], "合成车手")
        self.assertEqual(controller._voice_settings()["address"], "独立称呼")
        controller.apply_voice("engineer", None, gain_db=21)
        resumed = self.controller()
        self.assertEqual(resumed.snapshot()["voice_gain_db"], 21)
        resumed.select_customer(first["id"])
        self.assertEqual(resumed.snapshot()["voice_gain_db"], 24)

    def test_draft_preview_uses_gain_without_saving_and_omitted_gain_uses_active(self):
        controller = self.controller()
        controller.apply_voice("friendly", "synthetic-zh", gain_db=24)
        original, customer = self.path.read_bytes(), controller.current_customer()
        with patch("coach_engine.run_voice_test", return_value=0) as play:
            self.assertEqual(controller.test_voice("engineer", "synthetic-en", gain_db=21), 0)
            self.assertEqual(play.call_args.kwargs["gain_db"], 21)
            self.assertEqual(play.call_args.kwargs["voice_id"], "synthetic-en")
            controller.test_voice()
            self.assertEqual(play.call_args.kwargs["gain_db"], 24)
            for gain in (0, 20, True, 18.0, None):
                with self.subTest(gain=gain), self.assertRaises(ValueError):
                    controller.test_voice(gain_db=gain)
        self.assertEqual(controller.current_customer(), customer)
        self.assertEqual(controller.snapshot()["voice_gain_db"], 24)
        self.assertEqual(self.path.read_bytes(), original)

    def test_invalid_apply_and_failed_save_preserve_all_three_preferences(self):
        controller = self.controller()
        controller.apply_voice("friendly", "synthetic-zh", gain_db=21)
        original, customer = self.path.read_bytes(), controller.current_customer()
        for gain in (0, 20, True, 18.0, "24"):
            with self.subTest(gain=gain), self.assertRaises(ValueError):
                controller.apply_voice("engineer", "synthetic-en", gain_db=gain)
        with patch("customer_profiles.os.replace", side_effect=OSError("synthetic disk failure")):
            with self.assertRaises(OSError):
                controller.apply_voice("engineer", "synthetic-en", gain_db=24)
        self.assertEqual(controller.current_customer(), customer)
        self.assertEqual((controller.snapshot()["voice_style"], controller.snapshot()["voice_id"],
                          controller.snapshot()["voice_gain_db"]), ("friendly", "synthetic-zh", 21))
        self.assertEqual(self.path.read_bytes(), original)

    def test_running_rejects_gain_apply_and_preview_while_mute_is_immediate(self):
        controller = self.controller()
        controller.apply_voice("friendly", "synthetic-zh", gain_db=21)
        controller.start()
        self.assertTrue(controller.is_running)
        with patch("coach_engine.run_voice_test") as play:
            for action in (lambda: controller.apply_voice("engineer", "synthetic-en", gain_db=24),
                           lambda: controller.test_voice(gain_db=24),
                           lambda: controller.set_voice_style("engineer"),
                           lambda: controller.set_voice_id("synthetic-en")):
                with self.assertRaises(ValueError):
                    action()
            play.assert_not_called()
        controller.set_voice_enabled(False)
        self.assertFalse(controller._voice_settings()["enabled"])
        self.assertEqual(controller.snapshot()["voice_gain_db"], 21)
        controller.stop()


class FakeVar:
    def __init__(self, *args, value="", **kwargs):
        self.value = value

    def get(self):
        return self.value

    def set(self, value):
        self.value = value


class FakeWidget:
    def __init__(self, *args, **kwargs):
        self.options, self.bindings = kwargs, {}

    def configure(self, *args, **kwargs):
        self.options.update(kwargs)

    def bind(self, event, callback):
        self.bindings[event] = callback

    def winfo_children(self):
        return []

    def winfo_exists(self):
        return True

    def winfo_reqwidth(self):
        return 100

    def winfo_reqheight(self):
        return 28

    def theme_names(self):
        return []

    def __getattr__(self, name):
        return lambda *args, **kwargs: None


class ManualTask:
    def __init__(self):
        self.busy, self.pending, self.admitted = False, None, 0
        self.results = deque()

    def submit(self, name, action, callback=None):
        if self.busy:
            return False
        self.busy, self.pending = True, (name, action, callback)
        self.admitted += 1
        return True

    def complete(self, error=None):
        name, action, callback = self.pending
        self.pending = None
        try:
            if error:
                raise error
            result = ui.TaskResult(name, callback, value=action())
        except Exception as exc:
            result = ui.TaskResult(name, callback, error=exc)
        self.results.append(result)

    def poll(self):
        if not self.results:
            return None
        self.busy = False
        return self.results.popleft()


class FakeController:
    def __init__(self):
        self.state = {"customer_id": "synthetic-a", "game_id": "iracing", "connected": False,
                      "phase": "idle", "running": False, "voice_enabled": True,
                      "voice_style": "friendly", "voice_id": "synthetic-zh", "voice_gain_db": 18}
        self.previews, self.applied, self.starts = [], [], []

    def snapshot(self):
        return dict(self.state)

    def list_voices(self):
        return VOICES

    def test_voice(self, *, style, voice_id, gain_db, preview_control=None):
        self.previews.append((style, voice_id, gain_db))
        return 0

    def apply_voice(self, style, voice_id, gain_db=None):
        self.applied.append((style, voice_id, gain_db))
        self.state.update(voice_style=style, voice_id=voice_id, voice_gain_db=gain_db)

    def set_voice_enabled(self, enabled):
        self.state["voice_enabled"] = enabled

    def set_brake_cues_enabled(self, enabled):
        self.state.update(brake_cues_enabled=enabled, beginner_brake_cues=False)

    def start(self):
        self.starts.append((self.state["voice_style"], self.state["voice_id"], self.state["voice_gain_db"]))
        self.state["running"] = True


class GainUiTests(unittest.TestCase):
    def setUp(self):
        self.controller = FakeController()
        patchers = [patch.object(ui, "BackgroundTask", ManualTask),
                    patch.multiple(ui.tk, StringVar=FakeVar, BooleanVar=FakeVar, Text=FakeWidget, Toplevel=FakeWidget),
                    patch.multiple(ui.ttk, Style=FakeWidget, Frame=FakeWidget, Label=FakeWidget,
                                   LabelFrame=FakeWidget, Button=FakeWidget, Checkbutton=FakeWidget,
                                   Combobox=FakeWidget, Scrollbar=FakeWidget, Notebook=FakeWidget),
                    patch("voice_packs.config_warnings", return_value=[]),
                    patch.object(ui.messagebox, "showerror")]
        for patcher in patchers:
            patcher.start()
            self.addCleanup(patcher.stop)
        self.app = ui.DesktopApp(FakeWidget(), self.controller)
        self.app._voice_tasks.complete()
        self.app._refresh()

    def gain(self, value):
        self.app.voice_gain.set(f"{value} dB")
        self.app._voice_gain_box.bindings["<<ComboboxSelected>>"](None)

    def draft(self, gain=24):
        self.gain(gain)
        self.app.voice_style.set("简洁工程师")
        self.app._style_changed()
        self.app.voice_choice.set(next(label for label, identifier in self.app._voice_choices if identifier == "synthetic-en"))
        self.app._voice_selection_changed()

    def finish(self, error=None):
        self.app.tasks.complete(error=error)
        self.app._refresh()

    def assert_locked(self):
        for control in (self.app._voice_gain_box, self.app._voice_style_box, self.app._voice_choice_box,
                        self.app._voice_button, self.app._voice_apply_button):
            self.assertEqual(control.options["state"], "disabled")

    def test_gain_only_draft_is_pending_and_refresh_preserves_it(self):
        self.assertEqual(self.app._voice_gain_box.options["values"], ["18 dB", "21 dB", "24 dB"])
        self.assertEqual(self.app.voice_gain.get(), "18 dB")
        self.gain(21)
        self.app._refresh()
        self.assertEqual(self.app._voice_draft, ("friendly", "synthetic-zh", 21))
        self.assertEqual(self.app._voice_active, ("friendly", "synthetic-zh", 18))
        self.assertIn("增强 18 dB", self.app._vars["voice_apply_status"].get())
        self.assertIn("待应用", self.app._vars["voice_apply_status"].get())
        self.assertEqual(self.controller.applied, [])
        self.assertEqual(self.app._voice_apply_button.options["state"], "normal")

    def test_preview_freezes_all_three_draft_fields_without_applying(self):
        self.draft(24)
        self.app._test_voice()
        self.assert_locked()
        self.gain(21)
        self.app._apply_voice()
        self.app._test_voice()
        self.assertEqual(self.app.tasks.admitted, 1)
        self.finish()
        self.assertEqual(self.controller.previews, [("engineer", "synthetic-en", 24)])
        self.assertEqual(self.controller.applied, [])
        self.assertEqual(self.controller.state["voice_gain_db"], 18)
        self.assertEqual(self.app._voice_draft[2], 24)

    def test_apply_commits_frozen_triple_and_failed_apply_keeps_draft(self):
        self.draft(21)
        self.app._apply_voice()
        self.assert_locked()
        self.gain(24)
        self.finish()
        self.assertEqual(self.controller.applied, [("engineer", "synthetic-en", 21)])
        self.assertEqual(self.app._voice_active, self.app._voice_draft)
        self.assertIn("增强 21 dB", self.app._vars["voice_apply_status"].get())
        self.gain(24)
        self.app._apply_voice()
        with self.assertLogs(ui.LOGGER, level="ERROR"):
            self.finish(ValueError("synthetic save failure"))
        self.assertEqual(self.app._voice_active[2], 21)
        self.assertEqual(self.app._voice_draft[2], 24)
        self.assertIn("待应用", self.app._vars["voice_apply_status"].get())

    def test_runtime_and_stopping_lock_gain_voice_style_preview_apply_but_allow_mute(self):
        for phase in ("live", "stopping"):
            with self.subTest(phase=phase):
                self.controller.state.update(running=True, phase=phase)
                self.app._refresh()
                self.assert_locked()
                self.draft(24)
                self.app._test_voice()
                self.app._apply_voice()
                self.assertEqual(self.app._voice_draft, ("friendly", "synthetic-zh", 18))
                self.assertEqual(self.app.tasks.admitted, 0)
                self.assertEqual(self.app._voice_enabled_checkbox.options["state"], "normal")
                self.app.voice_enabled.set(False)
                self.app._voice_changed()
                self.assertFalse(self.controller.state["voice_enabled"])

    def test_start_uses_applied_gain_and_retains_pending_gain(self):
        self.gain(24)
        self.app.brake_cues_enabled.set(True)
        self.app._brake_cues_checkbox.options["command"]()
        self.finish()
        self.assertEqual(self.controller.starts, [("friendly", "synthetic-zh", 18)])
        self.assertEqual(self.app._voice_draft[2], 24)
        self.assertIn("未应用的选择仍保留", self.app._vars["task"].get())
        self.assert_locked()

    def test_customer_switch_discards_old_gain_draft_and_restores_active_gain(self):
        self.gain(24)
        self.controller.state.update(customer_id="synthetic-b", voice_style="engineer",
                                     voice_id="synthetic-en", voice_gain_db=21)
        self.gain(24)  # A selection queued before refresh cannot edit the newly selected customer.
        self.app._refresh()
        self.assertEqual(self.app._voice_draft, ("engineer", "synthetic-en", 21))
        self.assertEqual(self.app.voice_gain.get(), "21 dB")
        self.assertIn("增强 21 dB", self.app._vars["voice_apply_status"].get())

    def test_smoke_controller_accepts_gain_without_audio(self):
        smoke = ui._SmokeController()
        self.assertEqual(smoke.snapshot()["voice_gain_db"], 18)
        smoke.test_voice(style="engineer", voice_id=None, gain_db=24)
        self.assertEqual(smoke.snapshot()["voice_gain_db"], 18)
        smoke.apply_voice("engineer", None, gain_db=21)
        smoke.apply_voice("friendly", None)
        self.assertEqual(smoke.snapshot()["voice_gain_db"], 21)


if __name__ == "__main__":
    unittest.main()
