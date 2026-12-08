# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
"""Configuration fixtures stay under project work; no games, customers or audio."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import FrozenInstanceError, asdict
import json
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch

import coaching_rules


PROJECT = Path(__file__).resolve().parents[1]
DEFAULT_RULES = PROJECT / "packaging" / "default_coaching_rules.json"
DEFAULT_COMMON = PROJECT / "packaging" / "default_voice_packs" / "common.json"


class CoachingRulesConfigurationTests(unittest.TestCase):
    def setUp(self):
        folder = PROJECT / "work" / "rules-config-tests"
        folder.mkdir(parents=True, exist_ok=True)
        temporary = tempfile.TemporaryDirectory(dir=folder)
        self.addCleanup(temporary.cleanup)
        self.folder = Path(temporary.name).resolve()
        self.root = self.folder / "application"
        (self.root / "voice_packs").mkdir(parents=True)
        (self.root / "packaging" / "default_voice_packs").mkdir(parents=True)
        self.rules_path = self.root / "coaching_rules.json"
        self.common_path = self.root / "voice_packs" / "common.json"
        shutil.copyfile(DEFAULT_RULES, self.rules_path)
        shutil.copyfile(DEFAULT_COMMON, self.common_path)
        shutil.copyfile(DEFAULT_RULES, self.root / "packaging" / "default_coaching_rules.json")
        shutil.copyfile(DEFAULT_COMMON, self.root / "packaging" / "default_voice_packs" / "common.json")
        self.enterContext(patch.object(coaching_rules, "app_root", return_value=self.root))
        self.enterContext(patch.object(coaching_rules, "_CACHE", None))
        self.enterContext(patch.object(sys, "frozen", False, create=True))

    def document(self, common=False):
        return json.loads((DEFAULT_COMMON if common else DEFAULT_RULES).read_text(encoding="utf-8"))

    def write(self, document, common=False):
        (self.common_path if common else self.rules_path).write_text(
            json.dumps(document, ensure_ascii=False), encoding="utf-8")

    def test_shipped_values_match_existing_coaching_behavior(self):
        result = coaching_rules.get_rules()
        self.assertEqual(asdict(result), {
            "driving": {"speed_loss_threshold_kmh": 5.0, "brake_delta_threshold": .12,
                        "throttle_delta_threshold": .20, "cooldown_s": 8.0,
                        "spatial_points": 1000, "speech_max_age_s": 4.0,
                        "min_coaching_speed_kmh": 20.0, "max_speed_deficit_kmh": 80.0,
                        "segment_count": 20, "throttle_brake_max": .05},
            "focus": {"max_targets": 2, "lap_count": 3, "max_message_chars": 38,
                      "max_corner_chars": 12, "steering_max": .12, "brake_max": .03,
                      "throttle_min": .35, "min_speed_kmh": 50.0,
                      "straight_stable_s": .5, "after_corner_min": .005, "after_corner_max": .08},
            "lap_feedback": {"delta_s": .05, "pending_s": 15.0,
                             "brake_max": .05, "steering_max": .15},
            "welcome": {"entry_stable_s": .5, "exit_stable_s": 2.0, "max_speed_kmh": 20.0,
                        "max_sample_gap_s": .75, "reconnect_grace_s": 5.0,
                        "fallback_stable_s": 2.0, "fallback_speed_max": 1.0,
                        "fallback_throttle_max": .05, "departure_speed_min": 5.0},
        })
        self.assertEqual(coaching_rules.config_warnings(), ())

    def test_external_overrides_all_sections_and_shared_wording(self):
        document = self.document()
        document["driving"]["cooldown_s"] = 11
        document["focus"]["max_targets"] = 1
        document["lap_feedback"]["delta_s"] = .2
        document["welcome"]["fallback_stable_s"] = 3
        self.write(document)
        common = self.document(common=True)
        common["welcome"] = "欢迎 {customer_name} 来练车。"
        common["default_customer_name"] = "车手"
        self.write(common, common=True)
        result = coaching_rules.get_rules()
        self.assertEqual(result.driving.cooldown_s, 11)
        self.assertEqual(result.focus.max_targets, 1)
        self.assertEqual(result.lap_feedback.delta_s, .2)
        self.assertEqual(result.welcome.fallback_stable_s, 3)
        self.assertEqual(coaching_rules.render_welcome("阿杰"), "欢迎 阿杰 来练车。")
        self.assertEqual(coaching_rules.render_welcome(None), "欢迎 车手 来练车。")

    def test_returned_objects_are_immutable(self):
        result = coaching_rules.get_rules()
        for target, field in ((result, "driving"), (result.driving, "cooldown_s"),
                              (result.focus, "max_targets"), (result.lap_feedback, "delta_s"),
                              (result.welcome, "entry_stable_s")):
            with self.subTest(field=field), self.assertRaises(FrozenInstanceError):
                setattr(target, field, 0)

    def test_cached_rules_and_messages_never_reread_files(self):
        result = coaching_rules.get_rules()
        expected = coaching_rules.render_welcome("阿杰")
        self.rules_path.write_text("{broken", encoding="utf-8")
        self.common_path.write_text("{broken", encoding="utf-8")
        with patch.object(coaching_rules, "_read_document", side_effect=AssertionError("unexpected read")):
            self.assertIs(coaching_rules.get_rules(), result)
            self.assertEqual(coaching_rules.render_welcome("阿杰"), expected)
            self.assertEqual(coaching_rules.config_warnings(), ())

    def test_concurrent_first_access_initializes_one_snapshot(self):
        original = coaching_rules._read_document
        with patch.object(coaching_rules, "_read_document", wraps=original) as read:
            with ThreadPoolExecutor(max_workers=4) as pool:
                results = list(pool.map(lambda _: coaching_rules.get_rules(), range(16)))
        self.assertTrue(all(result is results[0] for result in results))
        self.assertEqual(read.call_count, 2)

    def test_invalid_rule_file_falls_back_as_whole_without_rewriting(self):
        for case in ("bad_json", "duplicate_key", "missing", "unknown", "bad_version", "boolean",
                     "nan", "infinity", "huge_integer", "negative", "oversized", "relationship", "bad_type"):
            with self.subTest(case=case):
                coaching_rules._CACHE = None
                document = self.document()
                document["driving"]["cooldown_s"] = 19
                if case == "missing":
                    document["welcome"].pop("entry_stable_s")
                elif case == "unknown":
                    document["focus"]["typo"] = 1
                elif case == "bad_version":
                    document["schema_version"] = True
                elif case in ("boolean", "nan", "infinity", "huge_integer", "negative", "bad_type"):
                    document["driving"]["speed_loss_threshold_kmh"] = {
                        "boolean": True, "nan": float("nan"), "infinity": float("inf"),
                        "huge_integer": 10 ** 400, "negative": -1, "bad_type": "5",
                    }[case]
                elif case == "relationship":
                    document["focus"]["after_corner_min"] = .9
                self.write(document)
                if case == "bad_json":
                    self.rules_path.write_text("{broken", encoding="utf-8")
                elif case == "duplicate_key":
                    self.rules_path.write_text(self.rules_path.read_text(encoding="utf-8").replace(
                        '"schema_version": 1', '"schema_version": 1, "schema_version": 1'), encoding="utf-8")
                elif case == "oversized":
                    self.rules_path.write_bytes(b" " * (coaching_rules.MAX_CONFIG_BYTES + 1))
                original = self.rules_path.read_bytes()
                with self.assertLogs("coaching_rules", level="WARNING") as captured:
                    self.assertEqual(coaching_rules.get_rules().driving.cooldown_s, 8)
                    warnings = coaching_rules.config_warnings()
                    self.assertEqual(coaching_rules.config_warnings(), warnings)
                self.assertEqual(len(captured.output), 1)
                self.assertEqual(len(warnings), 1)
                self.assertIn("语音规则配置", warnings[0])
                self.assertEqual(self.rules_path.read_bytes(), original)

    def test_integer_fields_reject_floats_booleans_and_zero(self):
        for section, key in (("driving", "spatial_points"), ("driving", "segment_count"),
                             ("focus", "max_targets"), ("focus", "lap_count"),
                             ("focus", "max_message_chars"), ("focus", "max_corner_chars")):
            for invalid in (True, 2.0, 0, -1, 60001):
                with self.subTest(section=section, key=key, value=invalid):
                    document = self.document()
                    document[section][key] = invalid
                    with self.assertRaises(ValueError):
                        coaching_rules._validate_rules(document)

    def test_numeric_channels_reject_nonfinite_and_boolean_values(self):
        integers = {"spatial_points", "segment_count", "max_targets", "lap_count",
                    "max_message_chars", "max_corner_chars"}
        for section in ("driving", "focus", "lap_feedback", "welcome"):
            for key in self.document()[section]:
                if key in integers:
                    continue
                for invalid in (True, float("nan"), float("inf"), 10 ** 400, -1, "1"):
                    with self.subTest(section=section, key=key, value=invalid):
                        document = self.document()
                        document[section][key] = invalid
                        with self.assertRaises(ValueError):
                            coaching_rules._validate_rules(document)

    def test_probability_fields_and_consistency_are_checked(self):
        invalids = (("driving", "brake_delta_threshold", 1.1),
                    ("driving", "throttle_delta_threshold", 1.1),
                    ("driving", "throttle_brake_max", 1.1),
                    ("focus", "brake_max", 1.1), ("focus", "throttle_min", 1.1),
                    ("focus", "after_corner_min", 1.1), ("focus", "after_corner_max", 1.1),
                    ("lap_feedback", "brake_max", 1.1),
                    ("welcome", "fallback_throttle_max", 1.1),
                    ("driving", "max_speed_deficit_kmh", 5),
                    ("welcome", "max_sample_gap_s", 0),
                    ("welcome", "reconnect_grace_s", .5),
                    ("welcome", "departure_speed_min", 1))
        for section, key, value in invalids:
            with self.subTest(section=section, key=key):
                document = self.document()
                document[section][key] = value
                with self.assertRaises(ValueError):
                    coaching_rules._validate_rules(document)

    def test_missing_external_files_use_bundled_files_without_creating_them(self):
        self.rules_path.unlink()
        self.common_path.unlink()
        with self.assertLogs("coaching_rules", level="WARNING"):
            self.assertEqual(coaching_rules.get_rules().welcome.entry_stable_s, .5)
        self.assertEqual(len(coaching_rules.config_warnings()), 2)
        self.assertFalse(self.rules_path.exists())
        self.assertFalse(self.common_path.exists())

    def test_invalid_common_template_falls_back_without_partial_changes(self):
        for value in ("{missing}", "{customer_name.__class__}", "{customer_name[0]}",
                      "{customer_name!r}", "{customer_name:.2f}", "{customer_name:{customer_name}}",
                      "{", "", "x" * 4097):
            with self.subTest(value=value[:40]):
                coaching_rules._CACHE = None
                common = self.document(common=True)
                common["welcome"] = value
                common["default_customer_name"] = "错误文件不应部分生效"
                self.write(common, common=True)
                original = self.common_path.read_bytes()
                with self.assertLogs("coaching_rules", level="WARNING"):
                    self.assertEqual(coaching_rules.render_welcome(None),
                                     "车手，欢迎使用赛车教练，祝您练习顺利。")
                self.assertEqual(len(coaching_rules.config_warnings()), 1)
                self.assertEqual(self.common_path.read_bytes(), original)

    def test_common_schema_is_strict(self):
        for case in ("missing", "unknown", "bool_version", "empty_name", "long_name", "control"):
            with self.subTest(case=case):
                common = self.document(common=True)
                if case == "missing":
                    common.pop("welcome")
                elif case == "unknown":
                    common["other"] = "text"
                elif case == "bool_version":
                    common["schema_version"] = True
                else:
                    common["default_customer_name"] = {
                        "empty_name": " ", "long_name": "车" * 25, "control": "车\x00手"}[case]
                with self.assertRaises(ValueError):
                    coaching_rules._validate_messages(common)

    def test_nickname_is_inserted_literally_once(self):
        for name in ("阿杰", "{customer_name}", "{name.__class__}", "A%B", "中文"):
            self.assertEqual(coaching_rules.render_welcome(" " + name + " "),
                             name + "，欢迎使用赛车教练，祝您练习顺利。")
        for name in (None, "", " ", 123):
            self.assertEqual(coaching_rules.render_welcome(name),
                             "车手，欢迎使用赛车教练，祝您练习顺利。")

    def test_template_can_omit_nickname_or_escape_literal_braces(self):
        common = self.document(common=True)
        common["welcome"] = "欢迎来到门店。{{欢迎}}"
        self.write(common, common=True)
        self.assertEqual(coaching_rules.render_welcome("阿杰"), "欢迎来到门店。{欢迎}")

    def test_frozen_defaults_follow_meipass_and_external_remains_preferred(self):
        internal = self.root / "_internal"
        (internal / "builtin_voice_packs").mkdir(parents=True)
        document = self.document()
        document["driving"]["cooldown_s"] = 12
        (internal / "default_coaching_rules.json").write_text(json.dumps(document), encoding="utf-8")
        shutil.copyfile(DEFAULT_COMMON, internal / "builtin_voice_packs" / "common.json")
        self.rules_path.unlink()
        common = self.document(common=True)
        common["welcome"] = "外部：{customer_name}"
        self.write(common, common=True)
        with patch.object(sys, "frozen", True), patch.object(sys, "_MEIPASS", str(internal), create=True):
            with self.assertLogs("coaching_rules", level="WARNING"):
                self.assertEqual(coaching_rules.get_rules().driving.cooldown_s, 12)
            self.assertEqual(coaching_rules.render_welcome("阿杰"), "外部：阿杰")

    def test_broken_bundled_file_fails_clearly_when_needed(self):
        self.rules_path.unlink()
        (self.root / "packaging" / "default_coaching_rules.json").write_text("{broken", encoding="utf-8")
        with self.assertRaisesRegex(RuntimeError, "内置语音规则配置缺失或无效"):
            coaching_rules.get_rules()

    def test_external_success_does_not_read_bundled_file(self):
        (self.root / "packaging" / "default_coaching_rules.json").unlink()
        (self.root / "packaging" / "default_voice_packs" / "common.json").unlink()
        self.assertEqual(coaching_rules.config_warnings(), ())

    def test_resolved_path_escape_rejected_before_open(self):
        outside = self.folder / "outside.json"
        original_resolve = Path.resolve
        def resolve(path, *args, **kwargs):
            return outside if path == self.rules_path else original_resolve(path, *args, **kwargs)
        with patch.object(Path, "resolve", autospec=True, side_effect=resolve):
            with patch.object(Path, "open", side_effect=AssertionError("must not read escaped path")):
                with self.assertRaisesRegex(ValueError, "配置路径超出应用目录"):
                    coaching_rules._read_document(self.rules_path, root=self.root)

    def test_utf8_bom_is_accepted(self):
        self.rules_path.write_bytes(b"\xef\xbb\xbf" + self.rules_path.read_bytes())
        self.common_path.write_bytes(b"\xef\xbb\xbf" + self.common_path.read_bytes())
        self.assertEqual(coaching_rules.config_warnings(), ())

    def test_top_level_and_section_shapes_are_checked(self):
        for section in (None, "driving", "focus", "lap_feedback", "welcome"):
            with self.subTest(section=section):
                document = self.document()
                if section is None:
                    document = []
                else:
                    document[section] = []
                with self.assertRaises(ValueError):
                    coaching_rules._validate_rules(document)


if __name__ == "__main__":
    unittest.main()
