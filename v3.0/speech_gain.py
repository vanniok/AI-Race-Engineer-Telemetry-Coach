# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
"""Optional, local PCM gain for the existing synchronous Windows speech engine.

SAPI still owns voice selection, language fallback and delivery style. At a
positive gain it synthesizes into an isolated temporary WAV, never a device;
the amplified WAV is played synchronously on the Windows default device only
after the worker confirms that this sentence is still current. Importing this
module does not initialize COM, create files, or access an audio device.
"""
from __future__ import annotations

from pathlib import Path
import logging
import sys
import tempfile
from typing import Any, Callable

from runtime_paths import app_root
from speech_backend import WindowsSapiSpeech, _load_comtypes_client, create_speech_engine
from tools.voice_gain_audio import process_wav


GAIN_DB_CHOICES = (0, 18, 21, 24)
_SAPI_PCM_22KHZ_16BIT_MONO = 22
_MAX_WAV_BYTES = 16 * 1024 * 1024
logger = logging.getLogger(__name__)


def _play_wav(data: bytes) -> None:
    import winsound

    winsound.PlaySound(data, winsound.SND_MEMORY | winsound.SND_SYNC | winsound.SND_NODEFAULT)


def _stop_playback() -> None:
    import winsound

    winsound.PlaySound(None, 0)


def _without_com_frames(error: BaseException) -> BaseException:
    # Failed automation calls can retain stream proxies in their traceback.
    # Release those frames before the worker closes this COM apartment.
    error = error.with_traceback(None)
    error.__cause__ = error.__context__ = None
    return error


class WindowsGainSpeech(WindowsSapiSpeech):
    """Thread-owned SAPI adapter with opt-in 18/21/24 dB soft-limited gain.

    Injected stream/player/root dependencies are test seams; production uses
    the same COM apartment and SAPI voice already owned by WindowsSapiSpeech.
    Only one pair of temporary WAVs exists during a sentence. Neither file is
    retained after playback, cancellation, synthesis failure or player failure.
    """

    backend_name = "Windows SAPI synchronous + PCM soft gain"

    def __init__(self, *, voice_factory: Callable[[], Any] | None = None,
                 com_api: Any = None, timeout_ms: int = 15000,
                 client_loader: Callable[[], Any] | None = None,
                 player: Callable[[bytes], None] | None = None,
                 stopper: Callable[[], None] | None = None,
                 runtime_root: str | Path | None = None,
                 playback_observer: Callable[[str, str], None] | None = None) -> None:
        self._gain_db = 0
        self._render_broken = False
        self._playing = False
        self._client_loader = client_loader or _load_comtypes_client
        self._player = player or _play_wav
        self._stopper = stopper or _stop_playback
        self._runtime_root = Path(runtime_root) if runtime_root is not None else None
        self._playback_observer = playback_observer
        super().__init__(voice_factory=voice_factory, com_api=com_api, timeout_ms=timeout_ms)

    @property
    def gain_db(self) -> int:
        return self._gain_db

    def _check_open(self) -> None:
        super()._check_open()
        if self._render_broken:
            raise RuntimeError("Speech rendering failed; recreate the speech engine")

    def set_gain_db(self, gain_db: int) -> None:
        self._check_open()
        if isinstance(gain_db, bool) or not isinstance(gain_db, int) or gain_db not in GAIN_DB_CHOICES:
            raise ValueError("Speech gain must be 0, 18, 21 or 24 dB")
        self._gain_db = gain_db

    def _audio_root(self) -> Path:
        if self._runtime_root is not None:
            root = self._runtime_root.resolve()
        else:
            application = app_root().resolve()
            root = (application / "data" / "runtime_audio").resolve()
            if not root.is_relative_to(application):
                raise ValueError("Runtime audio must stay inside the application directory")
        root.mkdir(parents=True, exist_ok=True)
        # Resolve again after mkdir to reject an existing data-directory link
        # that leads outside the portable application.
        if self._runtime_root is None and not root.resolve().is_relative_to(application):
            raise ValueError("Runtime audio must stay inside the application directory")
        return root

    def _render_to_file(self, output: Path) -> None:
        native = self._voice
        stream = original_stream = None
        original_format_changes = None
        have_original = False
        failure: BaseException | None = None
        try:
            original_stream = native.AudioOutputStream
            original_format_changes = native.AllowAudioOutputFormatChangesOnNextSet
            have_original = True
            stream = self._client_loader().CreateObject("SAPI.SpFileStream", dynamic=True)
            stream.Format.Type = _SAPI_PCM_22KHZ_16BIT_MONO
            stream.Open(str(output), 3, False)  # SSFMCreateForWrite; no events.
            native.AllowAudioOutputFormatChangesOnNextSet = False
            native.AudioOutputStream = stream
            super().runAndWait()
        except BaseException as error:
            failure = _without_com_frames(error)
        finally:
            # Detach the temporary stream before closing/releasing it. A 0 dB
            # sentence on this same engine must again use its original device.
            if have_original:
                try:
                    native.AudioOutputStream = original_stream
                    native.AllowAudioOutputFormatChangesOnNextSet = original_format_changes
                except BaseException as error:
                    if failure is None:
                        failure = _without_com_frames(error)
            if stream is not None:
                try:
                    stream.Close()
                except BaseException as error:
                    if failure is None:
                        failure = _without_com_frames(error)
            stream = original_stream = native = None
        if failure is not None:
            self._pending = None
            self._render_broken = True
            raise failure from None

    def render_wav(self, text: str, destination: Path) -> float:
        """Render a clip for the beginner player's cancellable device playback."""
        import wave

        self.say(text)
        source = destination.with_name("source.wav") if self._gain_db else destination
        try:
            destination.unlink(missing_ok=True)
            if source != destination:
                source.unlink(missing_ok=True)
            self._render_to_file(source)
            if source.stat().st_size > _MAX_WAV_BYTES:
                raise ValueError("Synthesized speech exceeds the runtime audio size limit")
            if self._gain_db:
                process_wav(source, destination, self._gain_db)
            with wave.open(str(destination), "rb") as audio:
                if not audio.getnframes():
                    raise ValueError("SAPI did not synthesize any audio")
                return audio.getnframes() / audio.getframerate()
        finally:
            if source != destination:
                source.unlink(missing_ok=True)

    def _notify_playback(self, event: str, text: str) -> None:
        if self._playback_observer is not None:
            try:
                self._playback_observer(event, text)
            except Exception:
                logger.debug("Subtitle observer failed during %s", event, exc_info=True)

    def speak_prepared(self, is_current: Callable[[], bool]) -> bool:
        """Consume pending speech; return False when the worker drops it.

        The callback runs again after synthesis and DSP, immediately before
        device playback. It can enforce generation, stop and maximum-age rules
        without requiring COM or the audio device on another thread.
        """
        self._check_open()
        if not callable(is_current):
            raise TypeError("is_current must be callable")
        text = self._pending
        if text is None:
            return False
        if not is_current():
            self._pending = None
            return False
        if self._gain_db == 0:
            self._notify_playback("start", text)
            try:
                super().runAndWait()
            finally:
                self._notify_playback("end", text)
            return True

        gain_db = self._gain_db
        try:
            root = self._audio_root()
            with tempfile.TemporaryDirectory(prefix="speech-", dir=str(root)) as folder:
                sentence_root = Path(folder).resolve()
                if not sentence_root.is_relative_to(root):
                    raise ValueError("Temporary speech files must stay inside runtime audio")
                source, enhanced = sentence_root / "source.wav", sentence_root / "enhanced.wav"
                self._render_to_file(source)
                if source.stat().st_size > _MAX_WAV_BYTES:
                    raise ValueError("Synthesized speech exceeds the runtime audio size limit")
                details = process_wav(source, enhanced, gain_db)
                if (details["sample_width_bytes"], details["channels"], details["sample_rate"]) != (2, 1, 22050):
                    raise ValueError("SAPI did not preserve 22050 Hz / 16-bit / mono PCM")
                if details["frames"] <= 0:
                    raise ValueError("SAPI did not synthesize any audio")
                if enhanced.stat().st_size > _MAX_WAV_BYTES:
                    raise ValueError("Processed speech exceeds the runtime audio size limit")
                audio = enhanced.read_bytes()
                if not is_current():
                    return False
                self._playing = True
                self._notify_playback("start", text)
                try:
                    self._player(audio)
                finally:
                    self._playing = False
                    self._notify_playback("end", text)
            return True
        finally:
            self._pending = None

    def runAndWait(self) -> None:
        self.speak_prepared(lambda: True)

    def stop(self) -> None:
        try:
            super().stop()
        finally:
            if self._playing:
                self._stopper()


def create_gain_speech_engine(*, voice_id: str | None = None,
                              playback_observer: Callable[[str, str], None] | None = None) -> Any:
    """Create on the speech worker; retain the existing non-Windows fallback."""
    if sys.platform == "win32":
        return WindowsGainSpeech(playback_observer=playback_observer) if playback_observer is not None else WindowsGainSpeech()
    return create_speech_engine()
