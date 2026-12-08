"""Cancellable playback for the 3.0 beginner rules, using the host's SAPI voices."""
from concurrent.futures import Future
import logging
from pathlib import Path
import tempfile
from threading import Thread

from single_coach.coach import SHIFT_WINDOWS
from single_coach.beginner_collisions import log_collision_voice

logger = logging.getLogger(__name__)
WELCOME_WINDOWS = ("pit_welcome", "fallback_welcome", "pit_start")
TEACHING_WINDOWS = ("pedal", "gear", "drive", "neutral", "stationary")


def render_clip(path, text, voice):
    from speech_gain import WindowsGainSpeech

    engine = WindowsGainSpeech()
    try:
        engine.set_voice(voice.get("voice_id"))
        engine.set_style(voice.get("style", "friendly"))
        engine.set_gain_db(voice.get("gain_db", 18))
        return engine.render_wav(text, path)
    finally:
        engine.close()


class BeginnerPlayback:
    def __init__(self, notify=None, *, render=render_clip, sound=None):
        self._notify = notify
        self._render = render
        self._sound = sound
        self._directory = None
        self._task = None
        self._current = None
        self._finish_at = None
        self._collision_shift = False
        self._gear = None
        self._downshift_cache = None

    @property
    def busy(self):
        return self._task is not None or self._current is not None

    @staticmethod
    def _voice_key(text, voice):
        return (text, voice.get("voice_id"), voice.get("style", "friendly"),
                voice.get("gain_db", 18))

    def _start_render(self, path, text, voice):
        result = Future()
        voice = dict(voice)

        def synthesize():
            try:
                result.set_result(self._render(path, text, voice))
            except Exception as error:
                result.set_exception(error)

        Thread(target=synthesize, name="beginner-voice-render", daemon=True).start()
        return result, path

    def prepare_downshift(self, text, voice):
        if self._downshift_cache is None:
            directory = tempfile.TemporaryDirectory(
                prefix="milyun-downshift-", ignore_cleanup_errors=True)
            path = Path(directory.name) / "downshift.wav"
            task = self._start_render(path, text, voice)
            self._downshift_cache = self._voice_key(text, voice), task, directory

    def submit(self, event, text, generation, voice):
        self._current = (event, text, generation)
        if event.window == "downshift" and self._downshift_cache is not None:
            key, task, _ = self._downshift_cache
            result, _ = task
            if key == self._voice_key(text, voice) and (not result.done() or result.exception() is None):
                self._task = task
                return

        if self._directory is None:
            self._directory = tempfile.TemporaryDirectory(
                prefix="milyun-beginner-", ignore_cleanup_errors=True)
        path = Path(self._directory.name) / "lesson.wav"
        self._task = self._start_render(path, text, voice)

    def update(self, now, coach):
        if self._finish_at is not None:
            event, _, generation = self._current
            if event.window.startswith("collision_"):
                if (now >= self._finish_at or coach.suspended or coach._muted
                        or (coach.last is not None and coach.last.in_pit)):
                    if now >= self._finish_at:
                        self.cancel("播放完成", finished=True)
                    else:
                        reason = ("采集已暂停" if coach.suspended else
                                  "语音已关闭" if coach._muted else "回到维修区")
                        self.cancel(reason)
                return None
            started_driving = (event.window == "pit_start" and not coach.suspended
                               and coach.last is not None
                               and (coach.beginner.pit_controls_ready or not coach.last.in_pit
                                    or coach.last.speed > coach.settings.stationary_speed))
            if (event.window in TEACHING_WINDOWS and coach.suspended
                    and coach.suspension_reason == "stale" and not coach._muted
                    and now < self._finish_at):
                self._current = (event, self._current[1], coach.generation)
                return None
            shifting = event.window in SHIFT_WINDOWS
            gear = self._gear if shifting else None
            self._collision_shift |= shifting and coach.beginner.collisions.active
            if (now >= self._finish_at or started_driving or coach.shift_preempts(event, now)
                    or coach.collision_preempts(event)
                    or (event.window not in WELCOME_WINDOWS and (
                        coach.suspended or coach.generation != generation
                        or (not self._collision_shift and (event.window in (*TEACHING_WINDOWS, *SHIFT_WINDOWS)
                             or event.window.startswith(("off_", "collision_")))
                            and not coach.is_playable(event, playback_gear=gear))))):
                self.cancel()
            return None
        if self._task is None or not self._task[0].done():
            return None
        result, path = self._task
        current = self._current
        self._task = self._current = None
        try:
            duration = result.result()
            if current is None:
                return None
            event, text, generation = current
            reason = self._skip_reason(now, coach, event, generation)
            if reason:
                log_collision_voice(event.collision_id, event.window, "合成后跳过", reason)
                return None
            if self._sound is None:
                import winsound
                self._sound = winsound
            sound = self._sound
            sound.PlaySound(str(path), sound.SND_FILENAME | sound.SND_ASYNC | sound.SND_NODEFAULT)
        except Exception:
            if current is not None:
                event = current[0]
                log_collision_voice(event.collision_id, event.window, "未开播", "语音合成或播放调用失败")
            logger.exception("初级提示语音播放失败，采集继续。")
            return None
        self._current = current
        self._finish_at = now + duration
        self._gear = coach.last.gear
        if event.window in ("pit_welcome", "pit_start"):
            keep_menu_clear = event.window == "pit_start" or coach.beginner.awaiting_start(coach.last)
            self._caption("start", text, keep_menu_clear=keep_menu_clear, diagnostic_rule=event.rule)
        else:
            self._caption("start", text)
        return event, text

    @staticmethod
    def _skip_reason(now, coach, event, generation):
        if coach.suspended:
            return "采集已暂停"
        if coach.generation != generation:
            return "播放会话状态已变化"
        if now >= event.expires:
            return "提示已过期"
        if coach.shift_preempts(event, now):
            return "已有优先级更高的换挡提示"
        if not coach.is_playable(event):
            return "当前车况或撞车状态不再符合条件"
        return None

    def _caption(self, action, text, **options):
        if self._notify is not None:
            try:
                self._notify(action, text, **options)
            except Exception:
                logger.warning("初级顶部字幕更新失败。", exc_info=True)

    def cancel(self, reason="切换会话或关闭语音", *, finished=False):
        if self._current is not None:
            event = self._current[0]
            status = "播完" if finished else ("中断" if self._finish_at is not None else "开播前取消")
            log_collision_voice(event.collision_id, event.window, status, "" if finished else reason)
        if self._finish_at is not None:
            try:
                self._sound.PlaySound(None, 0)
            except (OSError, RuntimeError):
                logger.warning("无法停止初级语音播放。", exc_info=True)
            self._caption("end", self._current[1])
        self._current = self._finish_at = None
        self._collision_shift = False

    def close(self):
        self.cancel("关闭初级教练")
        directory = self._directory
        if directory is not None:
            if self._task is not None:
                self._task[0].add_done_callback(lambda _: directory.cleanup())
            else:
                directory.cleanup()
        self._directory = self._task = None

        if self._downshift_cache is not None:
            _, task, cache_directory = self._downshift_cache
            task[0].add_done_callback(lambda _: cache_directory.cleanup())
            self._downshift_cache = None
