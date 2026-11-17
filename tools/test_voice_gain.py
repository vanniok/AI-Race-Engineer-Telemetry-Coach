# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
"""Independent SAPI/WAV loudness audition; never start the racing coach."""
from __future__ import annotations

import argparse
from datetime import datetime
import json
import math
import os
from pathlib import Path
import sys
import time
import uuid

PROJECT = Path(__file__).resolve().parents[1]
if str(PROJECT) not in sys.path:
    sys.path.insert(0, str(PROJECT))

from tools.voice_gain_audio import process_wav

DEFAULT_TEXT = "哥哥，这圈比上圈更快啦，好棒！下一圈一起留意刹车释放。"
DEFAULT_GAINS = (0.0, 3.0, 6.0, 9.0, 12.0)
SAPI_PCM_22KHZ_16BIT_MONO = 22


def gain_value(raw: str) -> float:
    try:
        value = float(raw)
    except (TypeError, ValueError) as exc:
        raise argparse.ArgumentTypeError("增益必须是 0～18 之间的 dB 数值。") from exc
    if not math.isfinite(value) or not 0 <= value <= 18:
        raise argparse.ArgumentTypeError("增益必须是 0～18 之间的有限 dB 数值。")
    return value


def project_work_path(relative: str) -> Path:
    path = (PROJECT / "work" / relative).resolve()
    if not path.is_relative_to(PROJECT / "work"):
        raise ValueError("测试文件必须保存在本项目 work 内。")
    return path


def prepare_cache() -> None:
    # Keep this standalone process's temporary COM files in the project too.
    cache = project_work_path("voice_gain_test_cache")
    cache.mkdir(parents=True, exist_ok=True)
    os.environ["TEMP"] = os.environ["TMP"] = str(cache)
    import tempfile
    tempfile.tempdir = str(cache)


def select_voice(records: list[dict], choice: str) -> str | None:
    choice = choice.strip()
    if not choice:
        raise ValueError("声音名称不能为空；自动中文请使用 --voice auto。")
    if choice.casefold() in ("auto", "自动", "自动中文"):
        return None
    exact = [record for record in records if record.get("id") == choice]
    matches = exact or [record for record in records
                        if choice.casefold() in str(record.get("name", "")).casefold()]
    if len(matches) != 1:
        raise ValueError("未找到唯一匹配的声音。请先用 --list-voices 查看，再用 --voice 指定名称。")
    return matches[0]["id"]


def render_sapi_wav(output: Path, voice_id: str | None, style: str, text: str,
                    *, engine_factory=None, client_loader=None) -> dict:
    """Render once to a file, with no direct speaker output at any point."""
    from speech_backend import WindowsSapiSpeech, _load_comtypes_client
    from tools.voice_gain_audio import analyze_wav
    from voice_profiles import get_voice_profile

    output = output.resolve()
    if not output.is_relative_to(PROJECT / "work") or output.exists():
        raise ValueError("原始音频必须写入项目 work 中的新文件。")
    factory = engine_factory or WindowsSapiSpeech
    load_client = client_loader or _load_comtypes_client
    engine = factory()
    stream = None
    failure = None
    stage = "创建 SAPI 文件音频流"
    started = time.perf_counter()
    try:
        stream = load_client().CreateObject("SAPI.SpFileStream", dynamic=True)
        stage = "设置 PCM16 文件格式"
        stream.Format.Type = SAPI_PCM_22KHZ_16BIT_MONO
        stage = "打开 WAV 输出文件"
        stream.Open(str(output), 3, False)  # SSFMCreateForWrite, no events.
        stage = "固定 SAPI 输出格式"
        engine._voice.AllowAudioOutputFormatChangesOnNextSet = False
        stage = "将 SAPI 输出绑定到 WAV 文件"
        engine._voice.AudioOutputStream = stream
        stage = "选择本地声线"
        engine.set_voice(voice_id)
        stage = "设置现有表达风格"
        engine.set_style(style)
        stage = "准备测试句"
        engine.say(text)
        stage = "合成语音到 WAV 文件"
        engine.runAndWait()
        selected = {"actual_voice": engine.voice_name, "actual_voice_id": engine.voice_id}
    except BaseException as error:
        # COM wrapper traceback frames can retain stream/token proxies. Detach
        # them before releasing the owning COM apartment below.
        failure = error.with_traceback(None)
        failure.__context__ = failure.__cause__ = None
        failure.add_note("独立测试阶段：" + stage)
    finally:
        try:
            if stream is not None:
                stream.Close()
        except BaseException as error:
            if failure is None:
                failure = error.with_traceback(None)
                failure.__context__ = failure.__cause__ = None
        finally:
            stream = None
            # Releasing the engine also releases its stream before COM teardown.
            engine.close()
    if failure is not None:
        raise failure from None
    details = analyze_wav(output)
    if details["frames"] <= 0:
        raise ValueError("SAPI 没有生成有效音频，请检查本机中文语音。")
    if (details["sample_width_bytes"], details["channels"], details["sample_rate"]) != (2, 1, 22050):
        raise ValueError("SAPI 未保留请求的 22050 Hz / 16-bit / 单声道格式。")
    return {**selected, "requested_voice_id": voice_id, "style": style,
            "source_volume": get_voice_profile(style).volume,
            "duration_s": details["frames"] / details["sample_rate"],
            "synthesis_s": time.perf_counter() - started, "audio": details}


def make_variants(original: Path, folder: Path, gains: list[float]) -> list[dict]:
    results = []
    for index, gain in enumerate(gains):
        name = "original" if gain == 0 else "plus_" + format(gain, "g").replace(".", "p") + "dB"
        path = folder / f"{index:02d}_{name}.wav"
        started = time.perf_counter()
        result = process_wav(original, path, gain)
        before, after = result["input_metrics"]["rms_dbfs"], result["output_metrics"]["rms_dbfs"]
        result["actual_rms_change_db"] = None if before is None or after is None else after - before
        result["processing_s"] = time.perf_counter() - started
        results.append(result)
    return results


def play_wave(path: Path) -> None:
    import winsound
    winsound.PlaySound(str(path), winsound.SND_FILENAME | winsound.SND_NODEFAULT | winsound.SND_SYNC)


def stop_playback() -> None:
    import winsound
    winsound.PlaySound(None, 0)


def audition(variants: list[dict], *, prompt=None, player=None, stopper=None,
             playback: dict | None = None) -> list[float]:
    prompt = prompt or input
    player, stopper = player or play_wave, stopper or stop_playback
    playback = playback if playback is not None else {"attempted": [], "completed": []}
    played = playback["completed"]
    started = False
    try:
        for index, variant in enumerate(variants, 1):
            gain = variant["gain_db"]
            label = "原始，不放大" if gain == 0 else f"增强 ＋{gain:g} dB"
            print(f"\n[{index}/{len(variants)}] {label}", flush=True)
            try:
                response = prompt("按回车播放本档，输入 q 后回车结束：").strip().casefold()
            except EOFError:
                break
            if response in ("q", "quit", "exit"):
                break
            started = True
            playback["attempted"].append(gain)
            player(Path(variant["output"]))
            played.append(gain)
    finally:
        if started:
            stopper()
    return played


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="独立女声增益试听：不连接游戏，不读取圈库或客户档案。")
    parser.add_argument("--voice", default="auto", help="auto、Huihui、Tracy 或 --list-voices 中的名称")
    parser.add_argument("--style", choices=("friendly", "engineer"), default="friendly")
    parser.add_argument("--text", default=DEFAULT_TEXT, help="最多 200 字的短试听句")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--gains-db", nargs="+", type=gain_value, help="逐档增益，默认 0 3 6 9 12")
    group.add_argument("--gain-db", type=gain_value, help="仅比较原始和指定增益")
    parser.add_argument("--list-voices", action="store_true", help="仅列出本机 SAPI 女声，不播放")
    parser.add_argument("--no-play", action="store_true", help="只生成 WAV 和报告，不调用扬声器")
    args = parser.parse_args(argv)
    text = args.text.strip()
    if not text or len(text) > 200 or "\x00" in text:
        parser.error("请提供 1～200 字的短试听句。")
    gains = [0.0, args.gain_db] if args.gain_db is not None else args.gains_db or list(DEFAULT_GAINS)
    gains = list(dict.fromkeys([0.0, *gains]))
    if not args.list_voices and not any(gain > 0 for gain in gains):
        parser.error("请至少选择一个大于 0 的增益档。")
    if sys.platform != "win32":
        raise RuntimeError("此独立 SAPI 试听工具仅支持 Windows。")
    prepare_cache()
    from speech_backend import list_local_voices
    records = list_local_voices()
    if args.list_voices:
        for index, record in enumerate(records, 1):
            print(f"{index}. {record['name']}\n   ID: {record['id']}")
        if not records:
            print("未找到可用的本地 SAPI 女声。")
        return 0
    voice_id = select_voice(records, args.voice)
    folder = project_work_path("voice_gain_tests/" + datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:6])
    folder.mkdir(parents=True, exist_ok=False)
    print("独立音量对比：SAPI 合成一次，各增益档都从同一原始音频生成。", flush=True)
    print("本工具使用 Windows 默认音频输出，请先把音箱音量调低。", flush=True)
    print("不连接游戏、不读取遥测库或客户档案、不改现有教练配置。", flush=True)
    original = folder / "source.wav"
    rendered = render_sapi_wav(original, voice_id, args.style, text)
    variants = make_variants(original, folder, gains)
    print(f"实际声音：{rendered['actual_voice']}；风格：{args.style}；SAPI 原始音量：{rendered['source_volume']}")
    print(f"原始音频 {rendered['duration_s']:.2f} 秒；合成写入文件耗时 {rendered['synthesis_s']:.2f} 秒。")
    print("各档测量（RMS 不是听觉响度；高档触发限幅后实际提升可能小于设定值）：")
    for variant in variants:
        delta = variant["actual_rms_change_db"]
        change = "静音" if delta is None else f"{delta:+.2f} dB"
        print(f"  {variant['gain_db']:+g} dB：RMS 变化 {change}，进入软限幅 {variant['limited_sample_ratio']:.1%}")
    report = {"text": text, "render": rendered, "variants": variants,
              "game_connection": False, "customer_data_read": False,
              "speaker_playback": False, "attempted_gains_db": [], "played_gains_db": [],
              "playback_status": "not_started",
              "note": "离线合成后试听，只验证增益听感，不代表实时播报延迟。"}
    report_path = folder / "report.json"
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"音频和报告目录：{folder}", flush=True)
    if args.no_play:
        print("已完成文件生成；--no-play 未调用扬声器。")
        return 0
    print("每档按回车才播放；q 结束。Ctrl+C 可能在当前短句结束后响应。", flush=True)
    playback = {"attempted": report["attempted_gains_db"], "completed": report["played_gains_db"]}
    try:
        audition(variants, playback=playback)
        report["playback_status"] = "completed" if len(report["played_gains_db"]) == len(variants) else "stopped_by_user"
    except BaseException:
        report["playback_status"] = "interrupted_or_failed"
        raise
    finally:
        report["speaker_playback"] = bool(report["attempted_gains_db"])
        report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print("试听结束。请比较清晰度、是否刺耳或失真，再决定采用哪一档。")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        print("\n已结束独立试听。")
        raise SystemExit(130)
    except Exception as error:
        print(f"声音增益测试未完成：{error}", file=sys.stderr)
        for note in getattr(error, "__notes__", ()):
            print(note, file=sys.stderr)
        raise SystemExit(1)
