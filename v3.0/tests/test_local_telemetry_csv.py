# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
"""Self-contained local CSVs use synthetic points and project-local temp files."""
import csv
import hashlib
import io
import json
from pathlib import Path
import unittest
from unittest.mock import patch

import local_telemetry_csv as codec


PROJECT = Path(__file__).resolve().parents[1]
UNITS = {"elapsed_time": "s", "distance_pct": "fraction", "speed": "km/h",
         "throttle": "fraction", "brake": "fraction", "steering": "rad"}


def metadata(**changes):
    values = {"game_id": "ac", "source_name": "本机个人遥测记录", "recorded_at": "2026-10-30T10:00:00+08:00",
              "track_name": "Synthetic Track / layout GP", "car_model": "Synthetic Car",
              "lap_time": 90., "track_temp": 30., "air_temp": None, "track_length_m": None,
              "complete": True, "valid": True, "record_type": "completed_lap", "status": "review_only",
              "units": dict(UNITS), "conditions": {"surface": "unknown", "comparable": False},
              "customer_id": "a" * 32, "source_lap_id": 7,
              "provenance": {"session_id": "synthetic", "lap_number": 3}}
    values.update(changes)
    return values


def payload(count=301, **column_changes):
    stream = io.StringIO(newline="")
    writer = csv.DictWriter(stream, fieldnames=codec.CHANNELS, lineterminator="\n")
    writer.writeheader()
    for index in range(count):
        row = {"elapsed_time": index * 90 / (count - 1), "distance_pct": index / (count - 1),
               "speed": 140., "throttle": .8, "brake": .1, "steering": .2}
        row.update({key: value(index) if callable(value) else value for key, value in column_changes.items()})
        writer.writerow(row)
    return stream.getvalue().encode("utf-8-sig")


def envelope(content, change):
    text = content.decode("utf-8-sig")
    first, second, body = text.split("\n", 2)
    record = json.loads(codec._metadata_field(second))
    change(record)
    stream = io.StringIO(newline="")
    writer = csv.writer(stream, lineterminator="\n")
    writer.writerow((codec.MAGIC, 1))
    writer.writerow(("#metadata", json.dumps(record, ensure_ascii=False, separators=(",", ":"))))
    return stream.getvalue().encode("utf-8-sig") + body.encode("utf-8")


class LocalTelemetryCodecTests(unittest.TestCase):
    def test_roundtrip_returns_exact_payload_and_context_without_sidecar(self):
        raw, meta = payload(), metadata()
        content = codec.encode_local_csv(raw, meta)
        decoded, actual = codec.decode_local_csv(content)
        self.assertTrue(content.startswith(b"\xef\xbb\xbf"))
        self.assertEqual(decoded, raw.decode("utf-8-sig").encode("utf-8"))
        self.assertEqual(actual, meta)
        self.assertEqual(meta["source_lap_id"], 7)

    def test_encode_does_not_mutate_metadata(self):
        meta = metadata()
        before = json.dumps(meta, sort_keys=True)
        codec.encode_local_csv(payload(), meta)
        self.assertEqual(json.dumps(meta, sort_keys=True), before)

    def test_scores_table_and_legacy_csv_explain_the_different_problem(self):
        with self.assertRaisesRegex(ValueError, "圈速成绩表"):
            codec.decode_local_csv(b"LAP;TYRES;LAPTIME;VALIDITY;SPLIT1\n1;S;90;1;30\n")
        with self.assertRaisesRegex(ValueError, "重新导出"):
            codec.decode_local_csv(payload())
        with self.assertRaisesRegex(ValueError, "本程序"):
            codec.decode_local_csv(b"time,position\n1,2\n")

    def test_version_and_envelope_schema_are_explicit(self):
        content = codec.encode_local_csv(payload(), metadata())
        bad = (content.replace(b"CSV,1", b"CSV,2", 1),
               envelope(content, lambda e: e.update(format_version=True)),
               envelope(content, lambda e: e.update(format_id="another-app")),
               envelope(content, lambda e: e.update(extra="unexpected")))
        for value in bad:
            with self.subTest(value=value[:80]), self.assertRaises(ValueError):
                codec.decode_local_csv(value)

    def test_telemetry_tampering_and_truncation_are_rejected(self):
        content = codec.encode_local_csv(payload(), metadata())
        for value in (content[:-20], content + b"1,2,3\n", content.replace(b"140.0", b"141.0", 1)):
            with self.subTest(value=value[-50:]), self.assertRaisesRegex(ValueError, "校验"):
                codec.decode_local_csv(value)

    def test_fragments_are_explicit_and_cannot_be_imported_as_complete(self):
        content = codec.encode_local_csv(payload(), metadata(complete=False, valid=False,
                                         record_type="practice_fragment", status="incomplete"))
        with self.assertRaisesRegex(ValueError, "片段"):
            codec.decode_local_csv(content)
        _, actual = codec.decode_local_csv(content, require_complete=False)
        self.assertFalse(actual["complete"])

    def test_complete_invalid_and_mixed_flags_are_rejected(self):
        for changes in ({"valid": False}, {"complete": 1}, {"valid": 1}, {"record_type": "practice_fragment"},
                        {"status": "active"}, {"complete": False}, {"complete": None}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                codec.encode_local_csv(payload(), metadata(**changes))

    def test_missing_context_units_and_dates_are_not_guessed(self):
        for changes in ({"game_id": None}, {"game_id": "acc"}, {"track_name": ""}, {"car_model": ""},
                        {"recorded_at": "2026-10-30T10:00:00"}, {"recorded_at": None},
                        {"units": {}}, {"units": {**UNITS, "speed": "mph"}}, {"conditions": {}},
                        {"track_temp": float("nan")}, {"lap_time": True}, {"lap_time": 10 ** 400}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                codec.encode_local_csv(payload(), metadata(**changes))
        missing = metadata()
        missing.pop("track_temp")
        with self.assertRaisesRegex(ValueError, "温度"):
            codec.encode_local_csv(payload(), missing)

    def test_unknown_conditions_are_retained_without_becoming_active(self):
        _, actual = codec.decode_local_csv(codec.encode_local_csv(payload(), metadata(track_temp=None)))
        self.assertIsNone(actual["track_temp"])
        self.assertEqual(actual["conditions"], {"surface": "unknown", "comparable": False})
        self.assertEqual(actual["status"], "review_only")

    def test_quotes_newlines_and_unicode_context_roundtrip(self):
        meta = metadata(source_name='本机,"CSV"\n来源', track_name='中文赛道 / "布局"',
                        provenance={"note": "客户{昵称}\n不会作表达式"})
        _, actual = codec.decode_local_csv(codec.encode_local_csv(payload(), meta))
        self.assertEqual(actual, meta)

    def test_large_metadata_does_not_change_global_csv_field_limit(self):
        limit = csv.field_size_limit()
        meta = metadata(provenance={"note": "a" * (limit + 100)})
        content = codec.encode_local_csv(payload(), meta)
        self.assertEqual(codec.decode_local_csv(content)[1], meta)
        self.assertEqual(csv.field_size_limit(), limit)

    def test_bounded_size_and_encoding_checks(self):
        with patch.object(codec, "MAX_CSV_BYTES", 20):
            with self.assertRaisesRegex(ValueError, "32 MiB"):
                codec.decode_local_csv(b"x" * 21)
        with patch.object(codec, "MAX_METADATA_BYTES", 20):
            with self.assertRaisesRegex(ValueError, "1 MiB"):
                codec.encode_local_csv(payload(), metadata())
        with self.assertRaisesRegex(ValueError, "UTF-8"):
            codec.decode_local_csv(b"\xff\xfe")

    def test_duplicate_or_nonfinite_json_fields_are_rejected(self):
        content = codec.encode_local_csv(payload(), metadata())
        first, second, body = content.decode("utf-8-sig").split("\n", 2)
        raw = codec._metadata_field(second)
        for malformed in (raw.replace('"format_version":1', '"format_version":1,"format_version":1'),
                          raw.replace('"lap_time":90.0', '"lap_time":NaN'),
                          raw.replace('"source_lap_id":7', '"source_lap_id":1e999')):
            stream = io.StringIO(newline="")
            writer = csv.writer(stream, lineterminator="\n")
            writer.writerow((codec.MAGIC, 1))
            writer.writerow(("#metadata", malformed))
            with self.assertRaisesRegex(ValueError, "损坏"):
                codec.decode_local_csv(stream.getvalue().encode("utf-8-sig") + body.encode("utf-8"))


if __name__ == "__main__":
    unittest.main()
