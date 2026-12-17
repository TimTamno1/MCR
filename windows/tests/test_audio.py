import unittest
from unittest import mock

import numpy as np

from mrcplus.audio import GameAudio, TARGET_GROW_MS, TARGET_MS


class GameAudioTests(unittest.TestCase):
    def _audio(self):
        settings = mock.Mock(game_audio=True, audio_volume=1.0, audio_device="")
        audio = GameAudio(settings)
        audio.stream = object()
        audio.stream_key = ("", audio.rate)
        return audio

    def test_waits_for_real_audio_to_fill_jitter_buffer(self):
        audio = self._audio()
        packet = np.full(960, 16384, np.int16).tobytes()  # 10 ms of stereo at 48 kHz
        with mock.patch.object(audio, "_ensure_stream"):
            audio.push_s16(packet, 0)

        self.assertEqual(audio.queued, 480)
        self.assertFalse(audio.primed)
        np.testing.assert_array_equal(np.concatenate(audio.queue), np.full((480, 2), 0.5, np.float32))

        out = np.empty((240, 2), np.float32)
        audio._callback(out, len(out), None, None)
        self.assertTrue(np.all(out == 0))

        with mock.patch.object(audio, "_ensure_stream"):
            for _ in range(TARGET_MS // 10 - 1):
                audio.push_s16(packet, 0)

        self.assertTrue(audio.primed)
        audio._callback(out, len(out), None, None)  # first block fades in (no click)
        self.assertLess(out[0, 0], 0.01)
        audio._callback(out, len(out), None, None)
        np.testing.assert_allclose(out, 0.5, atol=1e-5)

    def test_underrun_rebuffers_without_queuing_synthetic_silence(self):
        audio = self._audio()
        packet = np.full(960, 16384, np.int16).tobytes()
        with mock.patch.object(audio, "_ensure_stream"):
            for _ in range(TARGET_MS // 10):
                audio.push_s16(packet, 0)

        self.assertTrue(audio.primed)
        out = np.empty((audio.queued + 1, 2), np.float32)
        audio._callback(out, len(out), None, None)

        self.assertFalse(audio.primed)
        self.assertEqual(audio.underruns, 1)
        self.assertEqual(audio.target_ms, TARGET_MS + TARGET_GROW_MS)
        with mock.patch.object(audio, "_ensure_stream"):
            audio.push_s16(packet, 0)

        self.assertEqual(audio.queued, 480)
        self.assertFalse(audio.primed)
        np.testing.assert_array_equal(np.concatenate(audio.queue), np.full((480, 2), 0.5, np.float32))

    def test_default_output_uses_wasapi_default_device(self):
        audio = GameAudio(mock.Mock(game_audio=True, audio_volume=1.0, audio_device=""))
        stream = mock.Mock()
        sounddevice = mock.Mock(
            query_hostapis=lambda: [
                {"name": "MME", "default_output_device": 13},
                {"name": "Windows WASAPI", "default_output_device": 54},
            ],
            OutputStream=mock.Mock(return_value=stream),
        )
        with mock.patch.dict("sys.modules", {"sounddevice": sounddevice}):
            audio._ensure_stream()

        self.assertIs(audio.stream, stream)
        sounddevice.OutputStream.assert_called_once_with(
            samplerate=48000,
            channels=2,
            dtype="float32",
            device=54,
            latency="high",
            callback=audio._callback,
        )
