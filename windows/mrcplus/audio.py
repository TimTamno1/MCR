"""Plays the game's audio from the mixed reality stream on a PC sound device (OBS picks it up as desktop audio
or via an Application/Audio Output capture).

The Oculus MRC stream carries AUDIO_SAMPLERATE (12, u32) and AUDIO_DATA (13) packets:
    u64 timestamp, i32 channels, i32 data_length, then interleaved float32 samples.
"""
import collections
import threading

import numpy as np

from .common import log

TARGET_MS = 60  # playback buffer; kept small for low latency


def output_devices():
    """{index: name} of sound outputs (WASAPI preferred so names match Windows)."""
    try:
        import sounddevice as sd
        apis = sd.query_hostapis()
        wasapi = next((i for i, a in enumerate(apis) if "WASAPI" in a["name"]), None)
        out = {}
        for i, d in enumerate(sd.query_devices()):
            if d["max_output_channels"] > 0 and (wasapi is None or d["hostapi"] == wasapi):
                out[str(i)] = d["name"]
        return out
    except Exception:  # noqa: BLE001
        log.exception("audio devices")
        return {}


class GameAudio:
    def __init__(self, settings):
        self.settings = settings
        self.rate = 48000
        self.channels = 2
        self.lock = threading.Lock()
        self.queue = collections.deque()
        self.queued = 0  # frames
        self.stream = None
        self.stream_key = None
        self.status = "No game audio yet"
        self.packets = 0
        self.level = 0.0

    # called from the Quest receiver thread
    def set_rate(self, rate):
        if 8000 <= rate <= 192000 and rate != self.rate:
            self.rate = rate
            self._close()

    def push(self, payload, delay_ms):
        import struct
        if len(payload) < 16:
            return
        _ts, channels, n = struct.unpack_from("<Qii", payload, 0)
        if channels <= 0 or channels > 8 or n <= 0:
            return
        samples = np.frombuffer(payload, np.float32, count=min(n, len(payload) - 16) // 4, offset=16)
        frames = samples.size // channels
        if frames == 0:
            return
        samples = samples[: frames * channels].reshape(frames, channels)
        if channels == 1:
            samples = np.repeat(samples, 2, axis=1)
        elif channels > 2:
            samples = samples[:, :2]
        self.packets += 1
        self.level = float(np.abs(samples).max())
        s = self.settings
        if not s.game_audio:
            self._close()
            self.status = "Off"
            return
        self._ensure_stream()
        if self.stream is None:
            return
        target = int(self.rate * (TARGET_MS + max(0, -delay_ms)) / 1000)  # "negative delay" delays the game, audio too
        vol = float(s.audio_volume)
        with self.lock:
            if self.queued == 0 and target > frames:  # (re)start: pre-fill so playback lines up with the delay
                pad = np.zeros((target - frames, 2), np.float32)
                self.queue.append(pad)
                self.queued += len(pad)
            self.queue.append(samples * vol if vol != 1.0 else samples.copy())
            self.queued += frames
            while self.queued > target + self.rate // 10 and len(self.queue) > 1:  # too far behind: drop
                self.queued -= len(self.queue.popleft())
        self.status = f"Playing ({self.rate // 1000} kHz)"

    def _ensure_stream(self):
        key = (self.settings.audio_device, self.rate)
        if self.stream is not None and self.stream_key == key:
            return
        self._close()
        try:
            import sounddevice as sd
            dev = int(key[0]) if key[0] not in ("", None) else None
            self.stream = sd.OutputStream(samplerate=self.rate, channels=2, dtype="float32", device=dev,
                                          latency="low", callback=self._callback)
            self.stream.start()
            self.stream_key = key
        except Exception as e:  # noqa: BLE001
            log.exception("audio open")
            self.stream = None
            self.status = f"Can't play audio: {str(e).splitlines()[0][:100]}"

    def _callback(self, out, frames, _time, _status):
        filled = 0
        with self.lock:
            while filled < frames and self.queue:
                chunk = self.queue[0]
                take = min(frames - filled, len(chunk))
                out[filled:filled + take] = chunk[:take]
                filled += take
                if take == len(chunk):
                    self.queue.popleft()
                else:
                    self.queue[0] = chunk[take:]
                self.queued -= take
        if filled < frames:
            out[filled:] = 0

    def _close(self):
        st, self.stream = self.stream, None
        with self.lock:
            self.queue.clear()
            self.queued = 0
        if st is not None:
            try:
                st.stop(); st.close()
            except Exception:  # noqa: BLE001
                pass

    def stop(self):
        self._close()
        self.status = "No game audio yet"
