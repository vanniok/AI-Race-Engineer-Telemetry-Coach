# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
"""Windowed portable entry and an offline, explicitly requested package check."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import traceback

from runtime_paths import app_root


def voice_pack_check(report_name: str) -> int:
    """Read packaged configurations in a fresh process; never play audio."""
    report = (app_root() / report_name).resolve()
    if not report.is_relative_to(app_root()):
        raise ValueError("Voice check report must stay beside the executable")
    report.parent.mkdir(parents=True, exist_ok=True)
    try:
        from voice_packs import config_warnings, get_pack, preview_phrases, render_event
        outcome = {"ok": True, "speaker_playback": False,
                   "delivery": dict(get_pack("friendly").delivery),
                   "messages": {
                       "lap_best": render_event("lap_best", address="阿杰"),
                       "advice_brake": render_event("advice_brake", address="阿杰", deficit=12),
                       "focus_reminder": render_event("focus_reminder", address="阿杰", message="留意刹车释放。",
                                                      corner="测试弯", topic="刹车释放")},
                   "preview": preview_phrases("friendly", address="阿杰"),
                   "warnings": list(config_warnings())}
    except Exception:
        outcome = {"ok": False, "error": traceback.format_exc()}
    report.write_text(json.dumps(outcome, ensure_ascii=False, indent=2), encoding="utf-8")
    return 0 if outcome["ok"] else 1


def package_check(report_name: str) -> int:
    """Synthetic fixtures only: never connect a simulator, network or speaker."""
    root = app_root()
    report = (root / report_name).resolve()
    if not report.is_relative_to(root):
        raise ValueError("Package check report must stay beside the executable")
    report.parent.mkdir(parents=True, exist_ok=True)
    outcome = {"frozen": bool(getattr(sys, "frozen", False)), "application_root": str(root),
               "network": False, "game_connection": False, "speaker_playback": False}
    try:
        import importlib.metadata
        import irsdk
        import yaml
        import numpy
        import pandas
        from main import run_demo
        from storage import TelemetryStorage
        from review_service import review_saved_lap, write_review
        from credential_store import CredentialStore
        from diagnostics import DiagnosticsService
        from speech_backend import list_local_voices, WindowsSapiSpeech, _load_comtypes_client
        import wave

        fixture = report.parent / "package_check"
        fixture.mkdir(parents=True, exist_ok=True)
        outcome["versions"] = {name: importlib.metadata.version(name) for name in
                               ("numpy", "pandas", "pyirsdk", "PyYAML", "comtypes")}
        database = fixture / "iracing.db"
        assert run_demo(database, laps=2) == 0
        storage = TelemetryStorage(database, game_id="iracing")
        laps = storage.list_laps()
        assert len(laps) == 2
        review = review_saved_lap(storage, laps[-1]["id"])
        paths = write_review(review, fixture / "reviews")
        assert all(path.is_file() for path in paths)
        TelemetryStorage(fixture / "ac.db", game_id="ac")
        outcome["synthetic_laps"] = len(laps)
        outcome["corner_review"] = True
        from tools.f14_package_check import check_curve_window
        outcome["telemetry_curves"] = check_curve_window(fixture, database, laps)

        from customer_profiles import CustomerProfileStore
        from app_controller import SessionController
        profile_path = fixture / "customers.json"
        def profile_controller():
            return SessionController(customer_store=CustomerProfileStore(profile_path),
                                     garage61=object(), process_probe=lambda _: False)
        customer_controller = profile_controller()
        first_customer = customer_controller.create_customer("打包测试甲", "阿杰")
        customer_controller.set_voice_enabled(False)
        customer_controller.apply_voice("engineer", None)
        saved_profile = profile_path.read_bytes()
        saved_voice = customer_controller._voice_settings()
        import coach_engine
        original_preview = coach_engine.run_voice_test
        preview_calls = []
        def silent_preview(**options):
            preview_calls.append(options)
            return 0
        try:
            coach_engine.run_voice_test = silent_preview
            assert customer_controller.test_voice(style="friendly", voice_id=None) == 0
        finally:
            coach_engine.run_voice_test = original_preview
        assert preview_calls[0]["style"] == "friendly" and len(preview_calls[0]["test_phrases"]) == 3
        assert customer_controller._voice_settings() == saved_voice
        assert profile_path.read_bytes() == saved_profile
        try:
            customer_controller.apply_voice("invalid-style", None)
            raise AssertionError("Invalid voice configuration was accepted")
        except ValueError:
            pass
        assert customer_controller._voice_settings() == saved_voice
        assert profile_path.read_bytes() == saved_profile
        outcome["voice_apply"] = {"applied_pair_saved": True, "preview_isolated": True,
                                  "invalid_apply_preserved_configuration": True}
        first_db = customer_controller._storage().db_path
        customer_controller.create_customer("打包测试乙", "车手")
        second_db = customer_controller._storage().db_path
        assert first_db != second_db
        customer_controller.select_customer(first_customer["id"])
        customer_controller.close()
        resumed = profile_controller()
        assert resumed.snapshot()["customer_nickname"] == "打包测试甲"
        assert resumed.snapshot()["customer_address"] == "阿杰"
        assert resumed.snapshot()["voice_style"] == "engineer"
        assert resumed.snapshot()["voice_enabled"] is False
        resumed.close()
        outcome["customer_profiles"] = {"persistent_selection": True, "address_memory": True,
                                        "voice_preferences": True, "isolated_databases": True}

        store = CredentialStore(path=fixture / "synthetic.dpapi")
        synthetic = "SYNTHETIC_PACKAGE_CHECK_TOKEN_1234567890"
        store.save_token(synthetic)
        assert store.load_token() == synthetic
        store.delete_token()
        outcome["dpapi"] = True

        service = DiagnosticsService(root=fixture, host_key_provider=lambda: "package-check-host", attach_logging=False)
        original_home = Path.__dict__["home"]
        try:
            Path.home = classmethod(lambda cls: fixture / "synthetic_home")
            service.set_alias("Package check fixture")
            service.record_event("package_check", status="offline synthetic check")
            archive = service.export_bundle({"game_id": "iracing", "phase": "stopped"}, "Synthetic package check")
            assert archive.is_file() and archive.is_relative_to(fixture)
            outcome["diagnostics_export"] = True
        finally:
            Path.home = original_home
            service.close()

        voices = list_local_voices()
        outcome["voices"] = [record["name"] for record in voices]
        selected = None
        if os.environ.get("MILYUN_VERIFY_NATURAL") == "1":
            from local_voice_pack import is_natural_voice
            selected = next((record for record in voices
                             if is_natural_voice(record["id"]) and "xiaoxiao" in record["id"].casefold()), None)
            if selected is None:
                raise RuntimeError("Xiaoxiao could not be enumerated by the portable executable.")
        if voices:
            engine = WindowsSapiSpeech()
            stream = None
            output = fixture / "silent_speech.wav"
            try:
                stream = _load_comtypes_client().CreateObject("SAPI.SpFileStream", dynamic=True)
                stream.Open(str(output), 3, False)
                engine._voice.AudioOutputStream = stream
                engine.set_style("friendly")
                if selected is not None:
                    assert engine.set_voice(selected["id"])
                engine.say("本地打包检查，语音只写入文件。")
                engine.runAndWait()
                stream.Close()
                stream = None
                outcome["selected_voice"] = engine.voice_name
            finally:
                if stream is not None:
                    stream.Close()
                    stream = None
                engine.close()
            with wave.open(str(output), "rb") as audio:
                outcome["speech_frames"] = audio.getnframes()
            assert outcome["speech_frames"] > 0
        outcome["ok"] = True
    except Exception:
        outcome.update(ok=False, error=traceback.format_exc())
    report.write_text(json.dumps(outcome, ensure_ascii=False, indent=2), encoding="utf-8")
    return 0 if outcome["ok"] else 1


def main() -> int:
    if len(sys.argv) == 3 and sys.argv[1] == "--gain-welcome-self-check":
        from tools.gain_welcome_checks import check_new_features
        return check_new_features(app_root(), sys.argv[2])
    if len(sys.argv) == 3 and sys.argv[1] == "--voice-pack-self-check":
        return voice_pack_check(sys.argv[2])
    if len(sys.argv) == 3 and sys.argv[1] == "--package-self-check":
        return package_check(sys.argv[2])

    from desktop_app import main as desktop_main
    return desktop_main(sys.argv[1:])


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception:
        path = app_root() / "startup_error.txt"
        try:
            path.write_text(traceback.format_exc(), encoding="utf-8")
        except OSError:
            pass
        if "--smoke-test" in sys.argv:
            raise SystemExit(1)
        import ctypes
        ctypes.windll.user32.MessageBoxW(None, f"程序未能启动，请查看：\n{path}", "Milyun Racing Coach", 16)
        raise SystemExit(1)
