# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
"""Local speech adapters; create and use each adapter on one worker thread.

Windows speaks synchronously through SAPI on its owning worker thread. Importing this module never initializes COM or audio.
"""
from __future__ import annotations

import importlib
import logging
import re
import sys
import threading
from typing import Any, Callable
from xml.sax.saxutils import escape

from local_voice_pack import is_natural_voice
from voice_profiles import VoiceProfile, get_voice_profile, validate_voice_id

logger = logging.getLogger(__name__)
_COMTYPES_CLIENT: Any = None
_COMTYPES_IMPORT_LOCK = threading.Lock()
_PLAIN_TEXT = 16  # SVSFIsNotXML; deliberately no SVSFlagsAsync bit.
_XML_TEXT = 8  # SVSFIsXML; synchronous, using only XML generated below.
_PURGE_ASYNC = 3  # SVSFlagsAsync | SVSFPurgeBeforeSpeak; SAPI's standard purge.
_CJK_TEXT = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\U00020000-\U0002fa1f]")


class _Ole32ComApi:
    """Own exactly one successful explicit COM initialization per scope."""

    def __init__(self) -> None:
        import ctypes
        from ctypes import wintypes

        self._ctypes = ctypes
        self._ole = ctypes.WinDLL("ole32", use_last_error=True)
        self._ole.CoInitializeEx.argtypes = [ctypes.c_void_p, wintypes.DWORD]
        self._ole.CoInitializeEx.restype = ctypes.c_long
        self._ole.CoUninitialize.argtypes = []
        self._ole.CoUninitialize.restype = None
        self._ole.CoGetApartmentType.argtypes = [
            ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_int)
        ]
        self._ole.CoGetApartmentType.restype = ctypes.c_long

    def is_initialized(self) -> bool:
        apartment = self._ctypes.c_int()
        qualifier = self._ctypes.c_int()
        result = self._ole.CoGetApartmentType(
            self._ctypes.byref(apartment), self._ctypes.byref(qualifier))
        if result == 0:
            return True
        if result == -2147221008:  # CO_E_NOTINITIALIZED
            return False
        raise OSError(f"Could not inspect this thread's COM apartment: 0x{result & 0xffffffff:08X}")

    def initialize(self) -> None:
        result = self._ole.CoInitializeEx(None, 2)  # COINIT_APARTMENTTHREADED
        if result not in (0, 1):  # S_OK and S_FALSE both require CoUninitialize.
            raise OSError(f"Could not initialize speech COM apartment: 0x{result & 0xffffffff:08X}")

    def uninitialize(self) -> None:
        self._ole.CoUninitialize()


def _load_comtypes_client() -> Any:
    """Balance comtypes' automatic first-import COM initialization safely.

    comtypes initializes whichever thread first imports it. A fresh bootstrap
    thread can detect its own before/after apartment state without guessing
    whether another library imported comtypes concurrently. Only module objects
    leave this thread; actual SAPI objects are created later on the speech worker.
    """
    global _COMTYPES_CLIENT
    with _COMTYPES_IMPORT_LOCK:
        if _COMTYPES_CLIENT is not None:
            return _COMTYPES_CLIENT
        result: list[Any] = []
        errors: list[BaseException] = []

        def load() -> None:
            api = None
            initialized_before = True
            try:
                api = _Ole32ComApi()
                initialized_before = api.is_initialized()
                result.append(importlib.import_module("comtypes.client"))
            except BaseException as exc:
                errors.append(exc)
            finally:
                if api is not None and not initialized_before:
                    try:
                        if api.is_initialized():
                            api.uninitialize()
                    except BaseException as exc:
                        errors.append(exc)

        loader = threading.Thread(target=load, name="speech-com-import", daemon=True)
        loader.start()
        loader.join(timeout=15.0)
        if loader.is_alive():
            raise TimeoutError("Importing the local Windows speech library timed out")
        if errors:
            raise RuntimeError("Could not load the local Windows speech library") from errors[0]
        if not result:
            raise RuntimeError("Windows speech library import returned no module")
        if getattr(sys, "frozen", False):
            from runtime_paths import app_root
            from pathlib import Path
            import comtypes.gen
            cache = app_root() / "data" / "comtypes_cache"
            cache.mkdir(parents=True, exist_ok=True)
            result[0].gen_dir = str(cache)
            if str(cache) not in comtypes.gen.__path__:
                comtypes.gen.__path__.append(str(cache))
        _COMTYPES_CLIENT = result[0]
        return _COMTYPES_CLIENT


def _voice_description(token: Any) -> str:
    try:
        return str(token.GetDescription())
    except Exception:
        try:
            return str(token.Id)
        except Exception:
            return "Unknown installed voice"


def _voice_attribute(token: Any, name: str) -> str:
    try:
        return str(token.GetAttribute(name))
    except Exception:
        return ""


def _voice_id(token: Any) -> str:
    try:
        return str(token.Id)
    except Exception:
        return ""


def _is_female_voice(token: Any) -> bool:
    return _voice_attribute(token, "Gender").strip().casefold() == "female"


def _sapi_supports_chinese(language: str) -> bool | None:
    """Read SAPI's hexadecimal LCIDs; absent/invalid metadata remains unknown."""
    try:
        codes = {int(part, 16) for part in re.split(r"[;,\s]+", language.strip()) if part}
    except ValueError:
        return None
    return any(code & 0x3FF == 0x04 for code in codes) if codes else None


def _chinese_voice_rank(token: Any) -> int:
    try:
        language = str(token.GetAttribute("Language"))
        codes = {int(part, 16) for part in re.split(r"[;,\s]+", language.strip()) if part}
    except (AttributeError, TypeError, ValueError):
        codes = set()
    except Exception:
        codes = set()
    if is_natural_voice(_voice_id(token)):
        return 2 if any(code & 0x3FF == 0x04 for code in codes) else 3
    if 0x804 in codes:  # Mandarin / China.
        return 0
    if any(code & 0x3FF == 0x04 for code in codes):
        return 1
    description = _voice_description(token).lower()
    if any(tag in description for tag in ("zh-cn", "zh_cn", "chinese", "huihui", "xiaoxiao")):
        return 2
    return 3


def list_local_voices(*, voice_factory: Callable[[], Any] | None = None,
                      com_api: Any = None) -> list[dict[str, Any]]:
    """Enumerate installed SAPI female voices without playing any audio.

    COM lives only in this calling thread. Returned records contain scalar
    values and can safely cross to the UI thread. No token or voice is cached.
    The injectable dependencies let tests run without real COM or speakers.
    """
    if voice_factory is None:
        if sys.platform != "win32":
            return []
        client = _load_comtypes_client()
        voice_factory = lambda: client.CreateObject("SAPI.SpVoice", dynamic=True)
    api = com_api if com_api is not None else _Ole32ComApi()
    initialized = False
    voice = voices = token = None
    records: list[dict[str, Any]] = []
    ranked: list[tuple[tuple[int, int], str]] = []
    failure: BaseException | None = None
    try:
        api.initialize()
        initialized = True
        voice = voice_factory()
        default_id = _voice_id(voice.Voice)
        voices = voice.GetVoices()
        for index in range(int(voices.Count)):
            token = voices.Item(index)
            token_id = _voice_id(token)
            rank = (_chinese_voice_rank(token), 0 if _is_female_voice(token) else 1)
            ranked.append((rank, token_id))
            if token_id and (_is_female_voice(token) or is_natural_voice(token_id)):
                records.append({"id": token_id, "name": _voice_description(token),
                                "language": _voice_attribute(token, "Language"),
                                "gender": _voice_attribute(token, "Gender"),
                                "default": False})
        chinese = [entry for entry in ranked if entry[0][0] < 3]
        if chinese:
            default_id = min(chinese, key=lambda entry: entry[0])[1]
        ranks = {token_id: rank for rank, token_id in ranked}
        for record in records:
            record["default"] = record["id"] == default_id
        records.sort(key=lambda record: (ranks[record["id"]], record["name"].casefold()))
    except BaseException as exc:
        # A failed COM method's traceback can retain its proxy as ``self``.
        # Drop those frames while this apartment is still initialized too.
        failure = exc.with_traceback(None)
    finally:
        # Even exceptional paths must drop all COM proxies before uninitializing.
        token = voices = voice = None
        if initialized:
            api.uninitialize()
    if failure is not None:
        raise failure
    return records


class WindowsSapiSpeech:
    """One-thread SAPI adapter with no asynchronous driver event loop.

    voice_factory and com_api are injectable so tests never create real audio
    objects or initialize the operating system's COM apartment.
    """

    backend_name = "Windows SAPI synchronous"

    def __init__(self, *, voice_factory: Callable[[], Any] | None = None,
                 com_api: Any = None, timeout_ms: int = 15000) -> None:
        if (isinstance(timeout_ms, bool) or not isinstance(timeout_ms, int)
                or timeout_ms <= 0):
            raise ValueError("timeout_ms must be a positive integer")
        self._owner = threading.get_ident()
        self._closed = False
        self._initialized = False
        self._voice = None
        self._pending: str | None = None
        self._profile: VoiceProfile | None = None
        self.voice_name = "Unknown installed voice"
        self.voice_id: str | None = None
        self.voice_language = ""
        self._warned_language_fallbacks: set[str | None] = set()
        self._system_default_id = ""
        if voice_factory is None:
            client = _load_comtypes_client()
            voice_factory = lambda: client.CreateObject("SAPI.SpVoice", dynamic=True)
        self._com_api = com_api if com_api is not None else _Ole32ComApi()
        try:
            self._com_api.initialize()
            self._initialized = True
            self._voice = voice_factory()
            self._voice.SynchronousSpeakTimeout = timeout_ms
            self._system_default_id = _voice_id(self._voice.Voice)
            self._apply_voice_choice(None)
        except BaseException:
            # Enumeration tokens are COM proxies too; release local references
            # before closing this thread's apartment on partial initialization.
            self._release()
            raise

    def _check_owner(self) -> None:
        if threading.get_ident() != self._owner:
            raise RuntimeError("Speech COM objects must stay on their owning thread")

    def _check_open(self) -> None:
        self._check_owner()
        if self._closed or self._voice is None:
            raise RuntimeError("Speech engine is closed")

    def say(self, text: str) -> None:
        self._check_open()
        if not isinstance(text, str) or not text.strip():
            raise ValueError("Speech text must be a non-empty string")
        self._pending = None
        if _CJK_TEXT.search(text) and _sapi_supports_chinese(self.voice_language) is False:
            incompatible_id, incompatible_name = self.voice_id, self.voice_name
            try:
                self._apply_voice_choice(None)
            except Exception as exc:
                raise RuntimeError("无法切换到中文声线，中文语音未播放。") from exc
            if _sapi_supports_chinese(self.voice_language) is not True:
                raise RuntimeError("所选声音不支持中文，且未找到可用中文声线；中文语音未播放。")
            if self._profile is not None:
                self.set_style(self._profile.style)
            if incompatible_id not in self._warned_language_fallbacks:
                self._warned_language_fallbacks.add(incompatible_id)
                logger.warning("声音 %s 不支持中文；中文驾驶播报已自动回退 %s，英文试听保留所选声音。",
                               incompatible_name, self.voice_name)
        self._pending = text

    def _apply_voice_choice(self, voice_id: str | None) -> bool:
        """Select an enumerated token; all temporary proxies stay in this scope."""
        voices = token = best = selected = system_default = None
        best_rank = (3, 2)
        matched = voice_id is None
        try:
            voices = self._voice.GetVoices()
            for index in range(int(voices.Count)):
                token = voices.Item(index)
                token_id = _voice_id(token)
                if token_id == voice_id:
                    selected = token
                    matched = True
                if token_id == self._system_default_id:
                    system_default = token
                rank = (_chinese_voice_rank(token), 0 if _is_female_voice(token) else 1)
                if rank[0] < 3 and rank < best_rank:
                    best, best_rank = token, rank
            if selected is None:
                selected = best if best is not None else system_default
            if selected is not None:
                self._voice.Voice = selected
            self.voice_id = _voice_id(self._voice.Voice) or None
            self.voice_name = _voice_description(self._voice.Voice)
            self.voice_language = _voice_attribute(self._voice.Voice, "Language")
            return matched
        finally:
            voices = token = best = selected = system_default = None

    def set_voice(self, voice_id: str | None) -> bool:
        """Apply a voice on this owner thread; unavailable selections use Chinese.

        Re-enumeration also handles a voice removed after the UI built its list.
        Selection failures are reported and kept separate from telemetry/audio
        playback failures; the engine remains available for later sentences.
        """
        self._check_open()
        validate_voice_id(voice_id)
        try:
            matched = self._apply_voice_choice(voice_id)
        except Exception:
            logger.warning("无法使用所选本地声音 %s；正在回退自动中文。", voice_id, exc_info=True)
            try:
                self._apply_voice_choice(None)
            except Exception:
                logger.warning("自动中文声音选择失败；继续使用当前系统声音。", exc_info=True)
            return False
        if not matched:
            logger.warning("所选本地声音已不存在：%s；已回退自动中文（%s）。",
                           voice_id, self.voice_name)
        return matched

    def set_style(self, style: str) -> None:
        """Apply a delivery profile on this engine's owning speech thread.

        The selected installed voice remains the speaker. A modest higher
        pitch, slower rate and lower volume give friendly speech a softer
        delivery; engineer speech uses neutral pitch and a brisker rate.
        """
        self._check_open()
        profile = get_voice_profile(style)
        self._voice.Rate = profile.sapi_rate
        self._voice.Volume = profile.volume
        self._profile = profile

    def runAndWait(self) -> None:
        self._check_open()
        message = self._pending
        self._pending = None
        if message is None:
            return
        try:
            # No asynchronous flag, callbacks, event pump.
            if self._profile is None:
                self._voice.Speak(message, _PLAIN_TEXT)
            else:
                # Text is always escaped: track names or other input cannot
                # introduce SAPI tags, voices, files, or pronunciation rules.
                xml = f'<pitch middle="{self._profile.pitch}">{escape(message)}</pitch>'
                self._voice.Speak(xml, _XML_TEXT)
            if not self._voice.WaitUntilDone(0):
                raise TimeoutError("Windows speech did not finish within its synchronous timeout")
        except Exception:
            try:
                self._voice.Speak("", _PURGE_ASYNC)
            except Exception:
                logger.debug("Could not purge failed Windows speech", exc_info=True)
            raise

    def stop(self) -> None:
        self._check_owner()
        self._pending = None
        if (not self._closed and self._voice is not None
                and not self._voice.WaitUntilDone(0)):
            # Some installed SAPI engines reject synchronous empty-text Speak.
            # Do not issue any Speak call when idle; active audio uses the
            # documented asynchronous purge flags instead.
            self._voice.Speak("", _PURGE_ASYNC)

    def _release(self) -> None:
        self._pending = None
        # Release the COM proxy on its owning initialized apartment before closing.
        self._voice = None
        try:
            if self._initialized:
                self._initialized = False
                self._com_api.uninitialize()
        finally:
            self._closed = True

    def close(self) -> None:
        self._check_owner()
        if self._closed:
            return
        try:
            self.stop()
        finally:
            self._release()


def create_speech_engine() -> Any:
    """Call only on the speech worker; never at module import or on polling."""
    if sys.platform != "win32":
        raise RuntimeError("本地语音仅支持 Windows SAPI；其他平台请关闭本地语音。")
    return WindowsSapiSpeech()
