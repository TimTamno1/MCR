"""Plays the game's audio from the mixed reality stream on a PC sound device (OBS picks it up as desktop audio
or via an Application/Audio Output capture).

The Oculus MRC stream carries AUDIO_SAMPLERATE (12, u32) and AUDIO_DATA (13) packets:
    u64 timestamp, i32 channels, i32 data_length, then interleaved float32 samples.
"""
import collections
import threading

import numpy as np

from .common import log

TARGET_MS = 120
MAX_TARGET_MS = 300
TARGET_GROW_MS = 30
HARD_TRIM_MS = 600   # buffer this far over target (after a stall) -> trim
SPEED_RANGE = 0.01   # playback speed may vary ±1% (inaudible) to track the buffer target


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
        self.primed = False
        self.underruns = 0
        self.target_ms = TARGET_MS
        self.target = self.rate * TARGET_MS // 1000
        self.speed = 1.0
        self.frac = 0.0
        self.fade_in = False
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

    def push_s16(self, payload, delay_ms):
        """Push stereo s16 interleaved audio from the MRC+ stream."""
        if len(payload) < 4:
            return
        samples = np.frombuffer(payload, np.int16).astype(np.float32) / 32768.0
        frames = samples.size // 2
        if frames == 0:
            return
        samples = samples[: frames * 2].reshape(frames, 2)
        self.packets += 1
        self.level = float(np.abs(samples).max())
        self._stats(frames)
        self._enqueue(samples, delay_ms)

    def _stats(self, frames):
        """Every 5 s log how much audio arrives (should be ~48000 frames/s) and how playback is coping."""
        import time
        now = time.monotonic()
        st = getattr(self, "_st", None)
        if st is None:
            st = self._st = {"t": now, "frames": 0, "pkts": 0, "gap": 0.0, "last": now, "under": self.underruns}
        st["frames"] += frames
        st["pkts"] += 1
        st["gap"] = max(st["gap"], now - st["last"])
        st["last"] = now
        if now - st["t"] >= 5:
            dt = now - st["t"]
            log.info("audio: %.0f frames/s in %.0f pkts/s (max gap %.0f ms), buffer %.0f ms / target %d ms, "
                     "underruns +%d, speed %.4f", st["frames"] / dt, st["pkts"] / dt, st["gap"] * 1000,
                     self.queued * 1000 / self.rate, self.target_ms, self.underruns - st["under"], self.speed)
            self._st = None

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
        self._enqueue(samples, delay_ms)

    def _enqueue(self, samples, delay_ms):
        s = self.settings
        if not s.game_audio:
            self._close()
            self.status = "Off"
            return
        self._ensure_stream()
        if self.stream is None:
            return
        target = int(self.rate * (self.target_ms + max(0, -delay_ms)) / 1000)
        vol = float(s.audio_volume)
        with self.lock:
            self.target = target
            self.queue.append(samples * vol if vol != 1.0 else samples.copy())
            self.queued += len(samples)
            # only after a long stall/burst: hard-trim back to the target (normal jitter and clock drift are
            # absorbed by the playback-speed adjustment in the callback, so nothing is dropped)
            if self.queued > target + self.rate * HARD_TRIM_MS // 1000:
                while self.queued > target and len(self.queue) > 1:
                    self.queued -= len(self.queue.popleft())
                self.fade_in = True
            if not self.primed and self.queued >= target:
                self.primed = True
                self.fade_in = True
        self.status = f"Playing ({self.rate // 1000} kHz)"

    def _ensure_stream(self):
        key = (self.settings.audio_device, self.rate)
        if self.stream is not None and self.stream_key == key:
            return
        self._close()
        try:
            import sounddevice as sd
            dev = int(key[0]) if key[0] not in ("", None) else None
            if dev is None:
                wasapi = next((api for api in sd.query_hostapis() if "WASAPI" in api["name"]), None)
                if wasapi and wasapi["default_output_device"] >= 0:
                    dev = wasapi["default_output_device"]
            self.stream = sd.OutputStream(samplerate=self.rate, channels=2, dtype="float32", device=dev,
                                          latency="high", callback=self._callback)  # Python callback: give it slack
            self.stream.start()
            self.stream_key = key
        except Exception as e:  # noqa: BLE001
            log.exception("audio open")
            self.stream = None
            self.status = f"Can't play audio: {str(e).splitlines()[0][:100]}"

    def _take(self, n):
        """Pop up to n frames from the queue (lock held)."""
        parts, got = [], 0
        while got < n and self.queue:
            chunk = self.queue[0]
            take = min(n - got, len(chunk))
            parts.append(chunk[:take])
            got += take
            if take == len(chunk):
                self.queue.popleft()
            else:
                self.queue[0] = chunk[take:]
        self.queued -= got
        return np.concatenate(parts) if len(parts) > 1 else parts[0] if parts else np.zeros((0, 2), np.float32)

    def _callback(self, out, frames, _time, _status):
        with self.lock:
            if not self.primed:
                out.fill(0)
                return
            # smooth playback-speed adjustment (max ±SPEED_RANGE) keeps the buffer near its target, absorbing
            # network jitter and the clock difference between the headset and this PC's sound card
            err = (self.queued - self.target) / max(1, self.target)
            want = 1.0 + max(-SPEED_RANGE, min(SPEED_RANGE, err * SPEED_RANGE * 2))
            self.speed += (want - self.speed) * 0.05
            # read positions frac + k*speed (relative to the queue head), linearly interpolated
            pos = self.frac + np.arange(frames) * self.speed
            need = int(pos[-1]) + 2
            src = self._take(need)
            filled = int(np.searchsorted(pos, len(src) - 1, side="right")) if len(src) >= 2 else 0
            if filled:
                p = pos[:filled]
                i0 = p.astype(np.int64)
                i1 = np.minimum(i0 + 1, len(src) - 1)
                t = (p - i0)[:, None].astype(np.float32)
                out[:filled] = src[i0] * (1 - t) + src[i1] * t
            end = self.frac + frames * self.speed  # where the next callback starts reading
            used = min(int(end), len(src))
            self.frac = end - int(end) if used == int(end) else 0.0
            if used < len(src):  # give back frames we fetched but haven't passed yet
                self.queue.appendleft(src[used:])
                self.queued += len(src) - used
            if self.fade_in and filled:
                n = min(filled, 480)
                out[:n] *= np.linspace(0, 1, n, dtype=np.float32)[:, None]
                self.fade_in = False
            if filled < frames:
                if filled:
                    n = min(filled, 240)  # fade out instead of clicking off
                    out[filled - n:filled] *= np.linspace(1, 0, n, dtype=np.float32)[:, None]
                out[filled:] = 0
                self.underruns += 1
                self.primed = False
                self.target_ms = min(MAX_TARGET_MS, self.target_ms + TARGET_GROW_MS)

    def _close(self):
        st, self.stream = self.stream, None
        with self.lock:
            self.queue.clear()
            self.queued = 0
            self.primed = False
            self.frac, self.speed = 0.0, 1.0
        if st is not None:
            try:
                st.stop(); st.close()
            except Exception:  # noqa: BLE001
                pass

    def stop(self):
        self._close()
        self.status = "No game audio yet"
