# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
"""New-feature-only checks shared by source and explicitly requested EXE QA."""
from __future__ import annotations

from array import array
from io import BytesIO
import json
import math
from pathlib import Path
import sys
from types import SimpleNamespace
import wave


def check_new_features(application_root: Path, report_name: str) -> int:
    root = application_root.resolve()
    report_path = (root / report_name).resolve()
    if not report_path.is_relative_to(root / "work"):
        raise ValueError("The added-feature report must stay inside application work")
    fixture = report_path.parent / "gain_welcome_fixture"
    fixture.mkdir(parents=True, exist_ok=True)
    outcome = {"ok": False, "frozen": bool(getattr(sys, "frozen", False)),
               "verification_scope": "new voice gain and pit welcome only",
               "network": False, "game_connection": False, "speaker_playback": False}
    try:
        import importlib.metadata
        outcome["versions"] = {name: importlib.metadata.version(name) for name in
                               ("numpy", "pandas", "pyirsdk", "PyYAML", "comtypes")}
        from app_controller import SessionController
        from customer_profiles import CustomerProfileStore
        from pit_welcome import PitWelcomeObserver, welcome_message
        from speech_gain import WindowsGainSpeech
        from speech_backend import list_local_voices
        import coach_engine

        profile_path = fixture / "synthetic_profiles.json"
        profile = {"id": "a" * 32, "nickname": "测试客户", "address": "测试称呼", "legacy": True,
                   "voice_enabled": True, "voice_style": "friendly", "voice_id": None}
        profile_path.write_text(json.dumps({"version": 1, "selected_id": profile["id"], "customers": [profile]},
                                          ensure_ascii=False), encoding="utf-8")
        before = profile_path.read_bytes()
        store = CustomerProfileStore(profile_path)
        assert store.current_customer()["voice_gain_db"] == 18 and profile_path.read_bytes() == before
        controller = SessionController(customer_store=store, garage61=object(), process_probe=lambda _: False)
        for gain in (18, 21, 24):
            controller.apply_voice("friendly", None, gain)
            assert controller.snapshot()["voice_gain_db"] == gain
            assert CustomerProfileStore(profile_path).current_customer()["voice_gain_db"] == gain
        frozen_bytes = profile_path.read_bytes()
        preview, original_test = [], coach_engine.run_voice_test
        try:
            def silent_preview(**options):
                preview.append(options)
                return 0
            coach_engine.run_voice_test = silent_preview
            controller.test_voice(style="friendly", voice_id=None, gain_db=18)
        finally:
            coach_engine.run_voice_test = original_test
        assert preview[0]["gain_db"] == 18 and controller.snapshot()["voice_gain_db"] == 24
        assert profile_path.read_bytes() == frozen_bytes
        assert controller._voice_settings()["customer_name"] == "测试客户"
        controller.close()
        outcome["customer_profiles"] = {"old_profile_read_without_write": True, "gain_roundtrip": [18, 21, 24],
                                        "preview_does_not_apply": True}

        observer, events = PitWelcomeObserver(), []
        def sample(now, pit=True):
            return SimpleNamespace(monotonic_time=now, game_id="ac", session_id="ac:fixture:0",
                track_name="Synthetic", car_model="Synthetic", frame_tick=round(now * 1000),
                session_time=None, current_lap_time=now, lap=1, on_pit_road=pit,
                is_on_track=True, is_replay=False, speed_kmh=0)
        for tick in range(21):
            message = observer.observe(sample(100 + tick * .1), voice_enabled=True, customer_name="测试客户")
            if message:
                events.append(message)
        assert events == [welcome_message("测试客户")]
        for tick in range(24):
            observer.observe(sample(103 + tick * .1, False), voice_enabled=True, customer_name="测试客户")
        for tick in range(8):
            message = observer.observe(sample(106 + tick * .1), voice_enabled=True, customer_name="测试客户")
            if message:
                events.append(message)
        assert len(events) == 2
        outcome["pit_welcome"] = {"customer_nickname": True, "once_per_stop": True,
                                  "reentry": True, "message": events[0]}

        voices = list_local_voices()
        chinese = [voice for voice in voices if any(name in voice["name"].casefold() for name in ("huihui", "tracy"))]
        if not chinese:
            chinese = [voice for voice in voices if voice.get("default")][:1]
        if not chinese:
            raise RuntimeError("No installed local voice is available for file-only gain validation")
        measurements = []
        def file_only_player(data):
            with wave.open(BytesIO(data), "rb") as audio:
                raw = audio.readframes(audio.getnframes())
                values = array("h", raw)
                if sys.byteorder != "little":
                    values.byteswap()
                assert audio.getsampwidth() == 2 and audio.getnchannels() == 1 and values
                peak = max(abs(value) for value in values)
                assert 0 < peak <= math.floor(.98 * 32767)
                measurements.append({"frames": audio.getnframes(), "peak": peak})
        engine = WindowsGainSpeech(player=file_only_player, stopper=lambda: None,
                                   runtime_root=fixture / "temporary_audio")
        try:
            engine.set_style("friendly")
            for voice in chinese:
                engine.set_voice(voice["id"])
                for gain in (18, 21, 24):
                    engine.set_gain_db(gain)
                    engine.say("本地声音增强检查。")
                    assert engine.speak_prepared(lambda: True)
                    assert not any((fixture / "temporary_audio").iterdir())
        finally:
            engine.close()
        assert len(measurements) == 3 * len(chinese)
        outcome["voice_gain"] = {"gains_db": [18, 21, 24], "same_engine_reused": True,
                                 "voices": [voice["name"] for voice in chinese],
                                 "temporary_files_cleaned": True, "measurements": measurements,
                                 "output_device_opened": False}
        outcome["ok"] = True
    except Exception as error:
        import traceback
        outcome["error"] = traceback.format_exc()
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(json.dumps(outcome, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(outcome, ensure_ascii=False))
    return 0 if outcome["ok"] else 1


if __name__ == "__main__":
    PROJECT = Path(__file__).resolve().parents[1]
    sys.path.insert(0, str(PROJECT))
    raise SystemExit(check_new_features(PROJECT, "work/pit_gain_audit/source_added_checks.json"))
