"""Publish the current single-driver subtitle to the AC Lua HUD."""
import ctypes
from ctypes import wintypes
import mmap
from struct import Struct
import time

from ac_reader import ReadOnlyACMapping


_PAGE = "MilyunACSubtitle1"
_DRAWN_PAGE = "MilyunACSubtitleDrawn1"
_SEQUENCE = Struct("<I")
_TEXT = Struct("<III1024s")


class CspSubtitles:
    def __enter__(self):
        self._api = ctypes.WinDLL("kernel32", use_last_error=True)
        self._api.CreateMutexW.argtypes = (ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR)
        self._api.CreateMutexW.restype = wintypes.HANDLE
        self._api.CloseHandle.argtypes = (wintypes.HANDLE,)
        self._api.CloseHandle.restype = wintypes.BOOL
        ctypes.set_last_error(0)
        self._mutex = self._api.CreateMutexW(None, False, _PAGE + "Writer")
        error = ctypes.get_last_error()
        if not self._mutex:
            raise ctypes.WinError(error)
        try:
            if error == 183:  # ERROR_ALREADY_EXISTS
                raise OSError("另一个教练程序正在使用 AC 游戏内字幕。")
            self._page = mmap.mmap(-1, _SEQUENCE.size + _TEXT.size, tagname=_PAGE)
        except BaseException:
            self._api.CloseHandle(self._mutex)
            raise
        self._sequence = _SEQUENCE.unpack_from(self._page)[0] & ~1
        self._caption = None
        self._payload = b""
        self._next_publish = self._next_open = 0.0
        self._drawn = None
        self._publish(0, b"", False)
        return self

    def _publish(self, caption, payload, keep_menu_clear):
        # Odd while updating, even when the Lua reader can take a complete snapshot.
        _SEQUENCE.pack_into(self._page, 0, (self._sequence + 1) & 0xffffffff)
        _TEXT.pack_into(self._page, _SEQUENCE.size, caption, len(payload), keep_menu_clear, payload)
        self._sequence = (self._sequence + 2) & 0xffffffff
        _SEQUENCE.pack_into(self._page, 0, self._sequence)

    def refresh(self, caption, text, keep_menu_clear):
        now = time.monotonic()
        if caption != self._caption:
            self._caption = caption
            self._payload = text.encode("utf-8")[:1024].decode("utf-8", errors="ignore").encode("utf-8")
            self._next_publish = 0.0
        if now >= self._next_publish:
            self._publish(caption, self._payload, keep_menu_clear)
            self._next_publish = now + 0.2 if caption else float("inf")
        if not caption:
            return False
        if self._drawn is None and now >= self._next_open:
            self._next_open = now + 0.25
            try:
                self._drawn = ReadOnlyACMapping(_DRAWN_PAGE, _SEQUENCE.size)
            except OSError:
                return False
        return self._drawn is not None and _SEQUENCE.unpack(self._drawn.read())[0] == caption

    def __exit__(self, *_):
        try:
            self._publish(0, b"", False)
            if self._drawn is not None:
                self._drawn.close()
        finally:
            self._page.close()
            self._api.CloseHandle(self._mutex)
