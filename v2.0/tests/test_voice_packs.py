# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
"""Offline voice-pack fixtures; no audio, games, personal data, or network."""
from dataclasses import FrozenInstanceError
import json
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch

import voice_packs
from voice_profiles import VOICE_PROFILES, get_voice_profile


PROJECT = Path(__file__).resolve().parents[1]
DEFAULTS = PROJECT / "packaging" / "default_voice_packs"


class VoicePackTests(unittest.TestCase):
    def setUp(self):
        work = PROJECT / "work" / "voice-pack-tests"
        work.mkdir(parents=True, exist_ok=True)
        temporary = tempfile.TemporaryDirectory(dir=work)
        self.addCleanup(temporary.cleanup)
        self.folder = Path(temporary.name).resolve()
        self.root = self.folder / "application"
        self.external = self.root / "voice_packs"
        self.bundled = self.root / "packaging" / "default_voice_packs"
        shutil.copytree(DEFAULTS, self.bundled)
        shutil.copytree(DEFAULTS, self.external)
        self.enterContext(patch.object(voice_packs, "app_root", return_value=self.root))
        self.enterContext(patch.object(voice_packs, "_CACHE", None))
        self.enterContext(patch.object(sys, "frozen", False, create=True))

    def document(self, style="friendly"):
        return json.loads((DEFAULTS / f"{style}.json").read_text(encoding="utf-8"))

    def write(self, document, style="friendly"):
        (self.external / f"{style}.json").write_text(
            json.dumps(document, ensure_ascii=False), encoding="utf-8")

    def test_external_pack_replaces_wording_delivery_labels_and_preview_together(self):
        document = self.document()
        document["delivery"]["pitch"] = 4
        document["messages"]["lap_first"] = ["{address}外部圈速反馈。"]
        document["messages"]["advice_speed"] = ["{address}速度差 {deficit:.0f}。"]
        document["messages"]["test"][0] = "{address}外部预览。"
        document["messages"]["focus_reminder"] = ["{address}{corner}检查{topic}：{message}"]
        document["labels"]["metric"]["brake_release"] = "释放踏板"
        document["labels"]["corner_default"] = "测试弯段"
        self.write(document)
        self.assertEqual(voice_packs.render_event("lap_first", address=" 阿杰 "), "阿杰，外部圈速反馈。")
        self.assertEqual(voice_packs.render_event("advice_speed", address="", deficit=15.4), "速度差 15。")
        self.assertEqual(voice_packs.render_event("focus_reminder", address="", corner="T1",
                         topic="释放", message="目标"), "T1检查释放：目标")
        self.assertEqual(get_voice_profile("friendly").pitch, 4)
        self.assertEqual(get_voice_profile("friendly").test_phrases[0], "哥哥，外部预览。")
        self.assertEqual(voice_packs.preview_phrases("friendly", address="")[0], "外部预览。")
        self.assertEqual(voice_packs.metric_label("brake_release"), "释放踏板")
        self.assertEqual(voice_packs.metric_label("corner_default"), "测试弯段")
        self.assertEqual(voice_packs.corner_label(), "测试弯段")
        self.assertEqual(voice_packs.metric_label("unknown"), "驾驶节奏")
        self.assertEqual(voice_packs.config_warnings(), ())

    def test_cached_data_is_immutable_and_rendering_never_rereads_disk(self):
        pack = voice_packs.get_pack("friendly")
        expected = voice_packs.preview_phrases("friendly")
        document = self.document()
        document["messages"]["test"][0] = "重启后才生效。"
        self.write(document)
        with patch.object(voice_packs, "_read_pack", side_effect=AssertionError("unexpected disk read")):
            self.assertIs(voice_packs.get_pack("friendly"), pack)
            self.assertEqual(voice_packs.preview_phrases("friendly"), expected)
            self.assertEqual(voice_packs.config_warnings(), ())
            self.assertEqual(voice_packs.render_event("lap_first", address=""), "第一圈有效成绩记下来啦，我们继续。")
        with self.assertRaises(FrozenInstanceError):
            pack.id = "other"
        for mapping, key in ((pack.delivery, "pitch"), (pack.messages, "test"),
                             (pack.labels, "corner_default"), (pack.labels["metric"], "default"),
                             (VOICE_PROFILES, "friendly")):
            with self.assertRaises(TypeError):
                mapping[key] = None

    def test_invalid_external_configuration_falls_back_as_whole_without_overwriting(self):
        for failure in ("invalid_json", "duplicate_key", "unknown_field", "attribute", "index",
                        "conversion", "nested_format", "missing_event", "out_of_range", "oversized"):
            with self.subTest(failure=failure):
                voice_packs._CACHE = None
                document = self.document()
                document["delivery"]["pitch"] = 4
                document["messages"]["lap_first"] = ["错误配置不应部分生效。"]
                if failure == "unknown_field":
                    document["messages"]["test"][0] = "{unknown}"
                elif failure in {"attribute", "index", "conversion", "nested_format"}:
                    document["messages"]["test"][0] = {
                        "attribute": "{address.__class__}", "index": "{address[0]}",
                        "conversion": "{address!r}", "nested_format": "{address:{address}}",
                    }[failure]
                elif failure == "missing_event":
                    document["messages"].pop("lap_slower")
                elif failure == "out_of_range":
                    document["delivery"]["volume"] = 101
                self.write(document)
                path = self.external / "friendly.json"
                if failure == "invalid_json":
                    path.write_text("{broken", encoding="utf-8")
                elif failure == "duplicate_key":
                    path.write_text(path.read_text(encoding="utf-8").replace(
                        '"schema_version": 1', '"schema_version": 1, "schema_version": 1'), encoding="utf-8")
                elif failure == "oversized":
                    path.write_bytes(b" " * (voice_packs.MAX_PACK_BYTES + 1))
                before = path.read_bytes()
                with self.assertLogs("voice_packs", level="WARNING") as logs:
                    warnings = voice_packs.config_warnings()
                    for _ in range(3):
                        self.assertEqual(voice_packs.config_warnings(), warnings)
                        self.assertEqual(voice_packs.get_pack("friendly").delivery["pitch"], 2)
                self.assertEqual(len(logs.output), 1)
                self.assertEqual(len(warnings), 1)
                self.assertIn("friendly", warnings[0])
                self.assertEqual(voice_packs.render_event("lap_first"), "第一圈有效成绩记下来啦，哥哥，我们继续。")
                self.assertEqual(path.read_bytes(), before)
                self.assertEqual(voice_packs.get_pack("engineer").delivery["volume"], 100)

    def test_all_delivery_bounds_and_boolean_values_are_validated(self):
        for key, low, high in (("sapi_rate", -10, 10), ("pitch", -10, 10),
                               ("volume", 0, 100), ("fallback_rate", 80, 400)):
            for value, accepted in ((low, True), (high, True), (low - 1, False),
                                    (high + 1, False), (True, False), (float(low), False)):
                with self.subTest(key=key, value=value):
                    document = self.document()
                    document["delivery"][key] = value
                    if accepted:
                        self.assertEqual(voice_packs._validate(document, "friendly").delivery[key], value)
                    else:
                        with self.assertRaises(ValueError):
                            voice_packs._validate(document, "friendly")

    def test_missing_external_uses_source_bundled_directory(self):
        (self.external / "friendly.json").unlink()
        document = self.document()
        document["messages"]["lap_first"] = ["源码内置模板。"]
        (self.bundled / "friendly.json").write_text(json.dumps(document), encoding="utf-8")
        with self.assertLogs("voice_packs", level="WARNING"):
            self.assertEqual(voice_packs.render_event("lap_first"), "源码内置模板。")
        self.assertFalse((self.external / "friendly.json").exists())

    def test_frozen_fallback_uses_meipass_and_external_remains_preferred(self):
        internal = self.root / "_internal"
        shutil.copytree(DEFAULTS, internal / "builtin_voice_packs")
        document = self.document()
        document["messages"]["lap_first"] = ["冻结内置模板。"]
        (internal / "builtin_voice_packs" / "friendly.json").write_text(json.dumps(document), encoding="utf-8")
        (self.external / "friendly.json").unlink()
        engineer = self.document("engineer")
        engineer["messages"]["lap_first"] = ["冻结外部模板。"]
        self.write(engineer, "engineer")
        with patch.object(sys, "frozen", True), patch.object(sys, "_MEIPASS", str(internal), create=True):
            with self.assertLogs("voice_packs", level="WARNING"):
                self.assertEqual(voice_packs.render_event("lap_first"), "冻结内置模板。")
            self.assertEqual(voice_packs.render_event("lap_first", style="engineer"), "冻结外部模板。")

    def test_link_escape_is_rejected_before_reading_target(self):
        outside = self.folder / "outside.json"
        document = self.document()
        document["messages"]["lap_first"] = ["应用目录外的文件不应读取。"]
        outside.write_text(json.dumps(document), encoding="utf-8")
        link = self.external / "friendly.json"
        link.unlink()
        try:
            link.symlink_to(outside)
        except OSError:
            # Some Windows installations disable unprivileged symlinks. The
            # exact same resolved-path check can still be exercised offline.
            with self.assertRaisesRegex(ValueError, "配置路径超出应用目录"):
                voice_packs._read_pack(outside, root=self.root, style="friendly")
        else:
            with self.assertLogs("voice_packs", level="WARNING"):
                self.assertEqual(voice_packs.render_event("lap_first"), "第一圈有效成绩记下来啦，哥哥，我们继续。")
            self.assertEqual(outside.read_text(encoding="utf-8"), json.dumps(document))

    def test_both_preview_languages_and_default_engineer_address_behavior(self):
        self.assertEqual(voice_packs.preview_phrases("friendly", address=None)[0],
                         "我会陪你练车。先放松，我们慢慢找到节奏。")
        self.assertEqual(voice_packs.preview_phrases("friendly", language="en")[0],
                         "Local voice test, first message. Nice driving!")
        self.assertEqual(voice_packs.preview_phrases("engineer", language="en")[2],
                         "Voice check complete, third message.")
        self.assertEqual(voice_packs.render_event("lap_first", style="engineer", address="阿杰"), "首个有效圈已记录。")
        self.assertEqual(voice_packs.event_templates("diagnostic", "engineer"),
                         ("语音测试，第一句。", "语音测试，第二句。", "语音测试，第三句。"))
        with self.assertRaises(ValueError):
            voice_packs.get_pack("other")
        for value in (float("nan"), float("inf"), "15", True):
            with self.subTest(value=value), self.assertRaises(ValueError):
                voice_packs.render_event("advice_speed", deficit=value)


if __name__ == "__main__":
    unittest.main()
