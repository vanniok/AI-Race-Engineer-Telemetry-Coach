# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
import io
import threading
import unittest
import wave
from unittest.mock import Mock, patch

from voice_preview import VoicePreview


class VoicePreviewTests(unittest.TestCase):
    def test_pause_resumes_same_buffer_and_cancel_releases_device(self):
        wav = io.BytesIO()
        with wave.open(wav, "wb") as output:
            output.setparams((1, 2, 22050, 0, "NONE", "not compressed"))
            output.writeframes(bytes(44100))
        audio = Mock()
        written, paused, resumed = threading.Event(), threading.Event(), threading.Event()
        for operation, event in (("waveOutWrite", written), ("waveOutPause", paused),
                                 ("waveOutRestart", resumed)):
            getattr(audio, operation).side_effect = lambda *args, event=event: (event.set(), 0)[1]
        for operation in ("waveOutOpen", "waveOutPrepareHeader", "waveOutReset",
                          "waveOutUnprepareHeader", "waveOutClose"):
            getattr(audio, operation).return_value = 0
        preview = VoicePreview()
        errors = []

        def playback():
            try:
                preview.play_wav(wav.getvalue())
            except Exception as error:
                errors.append(error)

        with patch("voice_preview.ctypes.WinDLL", return_value=audio):
            worker = threading.Thread(target=playback, daemon=True)
            worker.start()
            try:
                self.assertTrue(written.wait(2))
                preview.toggle_pause()
                self.assertTrue(paused.wait(2))
                audio.waveOutRestart.assert_not_called()
                preview.toggle_pause()
                self.assertTrue(resumed.wait(2))
                audio.waveOutWrite.assert_called_once()
                paused.clear()
                preview.toggle_pause()
                self.assertTrue(paused.wait(2))
            finally:
                preview.cancel()
                worker.join(2)
        self.assertFalse(worker.is_alive())
        self.assertEqual(errors, [])
        audio.waveOutRestart.assert_called_once()
        audio.waveOutReset.assert_called_once()
        audio.waveOutUnprepareHeader.assert_called_once()
        audio.waveOutClose.assert_called_once()
