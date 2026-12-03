# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
"""Exercise the real Tk callbacks with fake widgets, game controller and audio."""
from collections import deque
import unittest
from unittest.mock import Mock, patch

import desktop_app as ui


VOICES = [
    {"id": "huihui", "name": "Microsoft Huihui", "language": "804", "gender": "Female"},
    {"id": "tracy", "name": "Microsoft Tracy", "language": "c04", "gender": "Female"},
    {"id": "zira", "name": "Microsoft Zira", "language": "409", "gender": "Female"},
]


class FakeVar:
    def __init__(self, *args, value="", **kwargs):
        self.value = value

    def get(self):
        return self.value

    def set(self, value):
        self.value = value


class FakeWidget:
    def __init__(self, *args, **kwargs):
        self.options = kwargs
        self.bindings = {}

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
    """Admission and callback polling are real; completion is controlled by the test."""
    def __init__(self):
        self.busy = False
        self.pending = None
        self.results = deque()
        self.admitted = 0

    def submit(self, name, action, callback=None):
        if self.busy:
            return False
        self.busy = True
        self.admitted += 1
        self.pending = (name, action, callback)
        return True

    def complete(self, error=None):
        name, action, callback = self.pending
        self.pending = None
        try:
            if error is not None:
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
    def __init__(self, **changes):
        self.state = {"customer_id": "customer-a", "game_id": "ac", "connected": False,
                      "phase": "idle", "running": False, "voice_enabled": True,
                      "voice_style": "friendly", "voice_id": "huihui", **changes}
        self.previews, self.applied, self.starts = [], [], []
        self.apply_error = None
        self.set_voice_id = Mock(side_effect=AssertionError("selection must stay a draft"))
        self.set_voice_style = Mock(side_effect=AssertionError("selection must stay a draft"))

    def snapshot(self):
        return dict(self.state)

    def list_voices(self):
        return VOICES

    def test_voice(self, *, style, voice_id, gain_db=None, preview_control=None):
        self.previews.append((style, voice_id))
        return 0

    def apply_voice(self, style, voice_id, gain_db=None):
        if self.apply_error is not None:
            raise self.apply_error
        self.applied.append((style, voice_id))
        self.state.update(voice_style=style, voice_id=voice_id)

    def set_beginner_brake_cues(self, enabled):
        self.state.update(beginner_brake_cues=enabled, brake_cues_enabled=enabled)

    def start(self):
        self.starts.append((self.state["voice_style"], self.state["voice_id"]))
        self.state["running"] = True

    def set_voice_enabled(self, enabled):
        self.state["voice_enabled"] = enabled


class VoiceApplyUiTests(unittest.TestCase):
    def setUp(self):
        self.controller = FakeController()
        self.patches = [
            patch.object(ui, "BackgroundTask", ManualTask),
            patch.multiple(ui.tk, StringVar=FakeVar, BooleanVar=FakeVar, Text=FakeWidget, Toplevel=FakeWidget),
            patch.multiple(ui.ttk, Style=FakeWidget, Frame=FakeWidget, Label=FakeWidget,
                           LabelFrame=FakeWidget, Button=FakeWidget, Checkbutton=FakeWidget,
                           Combobox=FakeWidget, Scrollbar=FakeWidget, Notebook=FakeWidget),
            patch("voice_packs.config_warnings", return_value=[]),
            patch.object(ui.messagebox, "showerror"),
        ]
        for patcher in self.patches:
            patcher.start()
            self.addCleanup(patcher.stop)

    def app(self, *, loaded=True):
        app = ui.DesktopApp(FakeWidget(), self.controller)
        if loaded:
            app._voice_tasks.complete()
            app._refresh()
        return app

    def choose_voice(self, app, identifier):
        app.voice_choice.set(next(label for label, voice_id in app._voice_choices if voice_id == identifier))
        app._voice_choice_box.bindings["<<ComboboxSelected>>"](None)

    def choose_style(self, app, label="简洁工程师"):
        app.voice_style.set(label)
        app._voice_style_box.bindings["<<ComboboxSelected>>"](None)

    def finish(self, app):
        app.tasks.complete()
        app._refresh()

    def assert_voice_controls(self, app, *, enabled):
        expected = "readonly" if enabled else "disabled"
        self.assertEqual(app._voice_style_box.options["state"], expected)
        self.assertEqual(app._voice_choice_box.options["state"], expected)
        self.assertEqual(app._voice_button.options["state"], "normal" if enabled else "disabled")

    def test_loading_preserves_saved_active_and_locks_voice_controls(self):
        self.controller.state.update(voice_style="engineer", voice_id="tracy")
        app = self.app(loaded=False)
        self.assertEqual(app._voice_draft, ("engineer", "tracy", 18))
        self.assertIn("正在读取", app.voice_choice.get())
        self.assert_voice_controls(app, enabled=False)
        app._voice_tasks.complete()
        app._refresh()
        self.assertIn("Tracy", app.voice_choice.get())
        self.assertEqual(app._vars["voice_apply_status"].get(), "已应用：Tracy（粤语） · 简洁工程师 · 增强 18 dB")
        self.assert_voice_controls(app, enabled=True)

    def test_selection_callbacks_create_only_draft_and_refresh_preserves_it(self):
        app = self.app()
        self.choose_voice(app, "tracy")
        self.choose_style(app)
        for _ in range(3):
            app._refresh()
        self.assertEqual(app._voice_draft, ("engineer", "tracy", 18))
        self.assertEqual(app._vars["voice_apply_status"].get(),
                         "待应用；当前教练：慧慧 Huihui（普通话） · 亲切鼓励 · 增强 18 dB（试听不会应用）")
        self.assertEqual(app._voice_apply_button.options["state"], "normal")
        self.assertEqual(self.controller.state["voice_id"], "huihui")
        self.controller.set_voice_id.assert_not_called()
        self.controller.set_voice_style.assert_not_called()
        self.assertEqual(self.controller.applied, [])

    def test_preview_freezes_draft_parameters_without_applying(self):
        app = self.app()
        self.choose_voice(app, "tracy")
        self.choose_style(app)
        app._voice_button.options["command"]()
        app._test_voice()
        self.assertEqual(app.tasks.admitted, 1)
        self.assert_voice_controls(app, enabled=False)
        self.finish(app)
        self.assertEqual(self.controller.previews, [("engineer", "tracy")])
        self.assertEqual(self.controller.applied, [])
        self.assertEqual(app._voice_active, ("friendly", "huihui", 18))
        self.assertIn("待应用", app._vars["voice_apply_status"].get())

    def test_auto_chinese_preview_passes_explicit_none(self):
        app = self.app()
        self.choose_voice(app, None)
        app._test_voice()
        self.finish(app)
        self.assertEqual(self.controller.previews, [("friendly", None)])
        self.assertEqual(self.controller.state["voice_id"], "huihui")

    def test_apply_commits_both_draft_fields_in_one_action(self):
        app = self.app()
        self.choose_voice(app, "tracy")
        self.choose_style(app)
        app._voice_apply_button.options["command"]()
        app._apply_voice()
        self.assertEqual(app.tasks.admitted, 1)
        self.assertEqual(app._voice_apply_button.options["state"], "disabled")
        self.assertEqual(app._voice_active, ("friendly", "huihui", 18))
        self.finish(app)
        self.assertEqual(self.controller.applied, [("engineer", "tracy")])
        self.assertEqual(app._voice_active, app._voice_draft)
        self.assertEqual(app._vars["voice_apply_status"].get(), "已应用：Tracy（粤语） · 简洁工程师 · 增强 18 dB")
        self.assertEqual(app._voice_apply_button.options["state"], "disabled")
        self.controller.set_voice_id.assert_not_called()
        self.controller.set_voice_style.assert_not_called()

    def test_apply_failure_keeps_active_and_pending_draft(self):
        app = self.app()
        self.choose_voice(app, "tracy")
        self.controller.apply_error = ValueError("synthetic save failure")
        app._apply_voice()
        self.finish(app)
        self.assertEqual(app._voice_active, ("friendly", "huihui", 18))
        self.assertEqual(app._voice_draft, ("friendly", "tracy", 18))
        self.assertIn("待应用", app._vars["voice_apply_status"].get())
        self.assertIn("synthetic save failure", app._vars["error"].get())
        self.assertEqual(self.controller.applied, [])

    def test_runtime_locks_all_voice_edits_and_preview_but_mute_stays_live(self):
        app = self.app()
        self.controller.state["running"] = True
        app._refresh()
        self.assert_voice_controls(app, enabled=False)
        self.assertEqual(app._voice_apply_button.options["state"], "disabled")
        self.choose_voice(app, "tracy")
        self.choose_style(app)
        app._apply_voice()
        app._test_voice()
        self.assertEqual(app._voice_draft, ("friendly", "huihui", 18))
        self.assertEqual(app.tasks.admitted, 0)
        self.assertEqual(app._voice_enabled_checkbox.options["state"], "normal")
        app.voice_enabled.set(False)
        app._voice_enabled_checkbox.options["command"]()
        self.assertFalse(self.controller.state["voice_enabled"])

    def test_busy_task_rejects_draft_edits_and_duplicate_apply(self):
        app = self.app()
        self.choose_voice(app, "tracy")
        app._apply_voice()
        self.choose_voice(app, "zira")
        self.choose_style(app)
        app._apply_voice()
        app._test_voice()
        self.assertEqual(app._voice_draft, ("friendly", "tracy", 18))
        self.assertEqual(app.tasks.admitted, 1)
        self.assertEqual(app._voice_enabled_checkbox.options["state"], "normal")
        self.finish(app)
        self.assertEqual(self.controller.applied, [("friendly", "tracy")])

    def test_start_uses_active_and_retains_unapplied_draft_with_notice(self):
        app = self.app()
        self.choose_voice(app, "tracy")
        self.choose_style(app)
        app.beginner_brake_cues.set(True)
        app._beginner_brake_checkbox.options["command"]()
        self.assertIn("使用已应用", app._vars["task"].get())
        self.finish(app)
        self.assertEqual(self.controller.starts, [("friendly", "huihui")])
        self.assertEqual(self.controller.applied, [])
        self.assertEqual(app._voice_draft, ("engineer", "tracy", 18))
        self.assertIn("未应用的选择仍保留", app._vars["task"].get())
        self.assert_voice_controls(app, enabled=False)
        self.controller.state["running"] = False
        app._refresh()
        self.assertEqual(app._voice_apply_button.options["state"], "normal")

    def test_customer_switch_drops_old_draft_and_restores_each_active(self):
        app = self.app()
        self.choose_voice(app, "tracy")
        self.controller.state.update(customer_id="customer-b", voice_style="engineer", voice_id="zira")
        app._refresh()
        self.assertEqual(app._voice_draft, ("engineer", "zira", 18))
        self.assertEqual(app._vars["voice_apply_status"].get(), "已应用：Zira（英语，用于英语播报） · 简洁工程师 · 增强 18 dB")
        self.choose_voice(app, None)
        self.controller.state.update(customer_id="customer-a", voice_style="friendly", voice_id="huihui")
        app._refresh()
        self.assertEqual(app._voice_draft, ("friendly", "huihui", 18))

    def test_stale_selection_after_customer_switch_cannot_modify_new_customer(self):
        app = self.app()
        self.controller.state.update(customer_id="customer-b", voice_style="engineer", voice_id="zira")
        self.choose_voice(app, "tracy")
        self.assertEqual(app._voice_draft, ("engineer", "zira", 18))
        self.assertEqual(self.controller.applied, [])

    def test_missing_active_is_preserved_and_english_fallback_hint_remains(self):
        self.controller.state["voice_id"] = "removed-local-voice"
        app = self.app()
        self.assertEqual(app._voice_draft[1], "removed-local-voice")
        self.assertIn("本机未找到", app.voice_choice.get())
        self.assertIn("中文提示自动回退", app._vars["voice_hint"].get())
        self.assertEqual(app._vars["voice_apply_status"].get(), "已应用：已保存声线（本机未找到） · 亲切鼓励 · 增强 18 dB")
        self.choose_voice(app, "zira")
        app._refresh()
        self.assertEqual(app._vars["voice_hint"].get(), "Zira 英语；中文提示自动回退")

    def test_enumeration_failure_restores_controls_and_auto_chinese_can_apply(self):
        app = self.app(loaded=False)
        app._voice_tasks.complete(error=ValueError("synthetic enumeration failure"))
        app._refresh()
        self.assertIn("读取声线失败", app._vars["error"].get())
        self.assert_voice_controls(app, enabled=True)
        self.choose_voice(app, None)
        app._apply_voice()
        self.finish(app)
        self.assertEqual(self.controller.applied, [("friendly", None)])

    def test_new_window_restores_only_active_after_prior_window_had_draft(self):
        app = self.app()
        self.choose_voice(app, "tracy")
        self.choose_style(app)
        app._apply_voice()
        self.finish(app)
        self.choose_voice(app, "zira")
        resumed = self.app()
        self.assertEqual(resumed._voice_draft, ("engineer", "tracy", 18))
        self.assertEqual(resumed._vars["voice_apply_status"].get(), "已应用：Tracy（粤语） · 简洁工程师 · 增强 18 dB")


if __name__ == "__main__":
    unittest.main()
