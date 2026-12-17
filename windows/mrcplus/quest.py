"""Receives the game's mixed reality stream (Oculus MRC protocol, TCP 28734)."""
import collections
import socket
import struct
import threading

import av
import json
import queue
import time

from .common import Receiver, log

MAGIC = 0x2877AF94
VIDEO_DIMENSION = 10
VIDEO_DATA = 11
AUDIO_SAMPLERATE = 12
AUDIO_DATA = 13


class QuestReceiver(Receiver):
    def __init__(self, ip, port=28734, audio=None, delay_fn=None):
        super().__init__("Quest")
        self.audio = audio          # GameAudio or None
        self.delay_fn = delay_fn or (lambda: 0)
        self.ip = ip
        self.port = port
        self.size = None

    def session(self):
        self.status = f"Connecting to {self.ip}..."
        sock = socket.create_connection((self.ip, self.port), timeout=4)
        self._sock = sock
        sock.settimeout(120)  # the game can go quiet (loading screens); reconnecting makes it re-init MRC and stall
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 8 * 1024 * 1024)
        self.connected = True
        self.status = "Connected, waiting for video (is Beat Saber open?)"
        log.info("Quest connected %s:%d", self.ip, self.port)

        # Read the socket on its own thread so the headset never waits on us (that froze the game);
        # decode on this thread from a queue.
        packets = collections.deque()
        got = threading.Event()
        failure = []

        def reader():
            buf = bytearray()
            try:
                while not self.stopped:
                    data = sock.recv(1 << 20)
                    if not data:
                        raise ConnectionError("the headset closed the connection")
                    buf += data
                    while len(buf) >= 16:
                        magic, total, ptype, plen = struct.unpack_from("<IIII", buf, 0)
                        if magic != MAGIC:
                            raise ValueError("unexpected data from the headset")
                        need = 4 + total
                        if len(buf) < need:
                            break
                        payload = bytes(buf[16:16 + plen])
                        del buf[:need]
                        if ptype == AUDIO_DATA:
                            if self.audio:
                                try:
                                    self.audio.push(payload, self.delay_fn())
                                except Exception:  # noqa: BLE001
                                    log.exception("game audio")
                        elif ptype == AUDIO_SAMPLERATE and len(payload) >= 4:
                            if self.audio:
                                self.audio.set_rate(struct.unpack_from("<I", payload, 0)[0])
                        elif ptype == VIDEO_DIMENSION and len(payload) >= 8:
                            self.size = struct.unpack_from("<ii", payload, 0)
                        elif ptype == VIDEO_DATA:
                            packets.append(payload)
                            got.set()
            except Exception as e:  # noqa: BLE001
                failure.append(e)
                got.set()

        threading.Thread(target=reader, name="QuestReader", daemon=True).start()
        codec = av.CodecContext.create("h264", "r")
        try:
            # frame threading holds (threads - 1) frames before output: use slice threading + low-delay
            codec.thread_type = "SLICE"
            codec.flags |= av.codec.context.Flags.low_delay
        except Exception:  # noqa: BLE001
            pass
        shown = None
        while not self.stopped:
            got.wait(1.0)
            got.clear()
            if failure:
                raise failure[0]
            while packets:
                payload = packets.popleft()
                try:
                    frames = codec.decode(av.Packet(payload))
                except av.error.FFmpegError as e:
                    log.debug("quest decode: %s", e)
                    continue
                for frame in frames:
                    self.fps.tick()
                    if packets:  # behind: decode everything, but only convert the newest picture
                        continue
                    if shown != (frame.width, frame.height):
                        shown = (frame.width, frame.height)
                        log.info("game frame %dx%d", frame.width, frame.height)
                    self.buffer.push(frame.to_ndarray(format="bgr24"))
                    self.status = f"Receiving {frame.width}x{frame.height}  {self.fps.value:.0f} fps"


class MRCPlusStreamReceiver(Receiver):
    """Receives MRC+'s own H.264 stream on port 28800 and handles headset controls."""

    MRCF = 20

    def __init__(self, ip, port=28800, audio=None, delay_fn=None, activation_ip=None):
        super().__init__("Quest MRC+")
        self.ip = ip
        self.port = port
        self.activation_ip = activation_ip or ip
        self.audio = audio
        self.delay_fn = delay_fn or (lambda: 0)
        self.size = None
        self.info = {}
        self.events = queue.Queue()
        self._calibration_responses = queue.Queue()
        self.pose = None
        self._send_lock = threading.Lock()
        self._activation_lock = threading.Lock()
        self._activation_thread = None
        self._meta_sock = None
        self._activation_ready = threading.Event()

    def _activate_meta_mrc(self):
        """Keep Meta MRC activated until the native mod drives activation itself."""
        with self._activation_lock:
            if self.stopped or (self._activation_thread and self._activation_thread.is_alive()):
                return
            self._activation_thread = threading.Thread(
                target=self._keep_meta_mrc_active,
                name="MetaMRCActivation",
                daemon=True,
            )
            self._activation_thread.start()

    def _keep_meta_mrc_active(self):
        def keep_alive():
            while not self.stopped:
                sock = None
                try:
                    sock = socket.create_connection((self.activation_ip, 28734), timeout=4)
                    with self._activation_lock:
                        if self.stopped:
                            sock.close()
                            return
                        self._meta_sock = sock
                    sock.settimeout(1)
                    self._activation_ready.set()
                    log.info("Meta MRC activation connection opened")
                    while not self.stopped:
                        try:
                            if not sock.recv(1 << 20):
                                break
                        except socket.timeout:
                            continue
                except Exception as e:  # noqa: BLE001
                    if not self.stopped:
                        log.debug("Meta MRC activation unavailable: %s", e)
                finally:
                    with self._activation_lock:
                        if self._meta_sock is sock:
                            self._meta_sock = None
                    if sock is not None:
                        try:
                            sock.close()
                        except OSError:
                            pass
                self._halt.wait(2)

        keep_alive()

    def _send(self, payload):
        sock = self._sock
        if sock is None or not self.connected:
            raise ConnectionError("the MRC+ stream isn't connected")
        with self._send_lock:
            sock.sendall(payload)

    def send_adjust(self, x=0.0, y=0.0, z=0.0, yaw=0.0, pitch=0.0, roll=0.0,
                 fov=1.0, show_model=True):
        payload = struct.pack("<7fB", x, y, z, yaw, pitch, roll, fov, 1 if show_model else 0)
        self._send(b"MRCC" + payload)

    def send_calibration(self, pos, rot, hfov_deg):
        payload = struct.pack("<8f", pos[0], pos[1], pos[2], rot[0], rot[1], rot[2], rot[3], hfov_deg)
        self._send(b"MRCM" + struct.pack("<BBH", 2, 0, len(payload)) + payload)

    # in-headset calibration experience (black screen, text, camera build animation) and sounds
    _OVERLAY = {"begin": 5, "complete": 11, "end": 7}
    _sound_cache = {}

    def send_overlay(self, step):
        self._send(b"MRCM" + struct.pack("<BBH", self._OVERLAY[step], 0, 0))

    def send_overlay_text(self, title, subtitle=""):
        """Replace the calibration overlay's title and subtitle in the headset (prompt, countdown, result)."""
        data = f"{title}\n{subtitle}".encode("utf-8")[:2000]
        self._send(b"MRCM" + struct.pack("<BBH", 12, 0, len(data)) + data)

    def send_sound(self, name):
        """Play assets/sounds/<name>.wav (mono 16-bit) on the headset, even while the game is muted."""
        import os
        import wave
        if name not in self._sound_cache:
            path = os.path.join(os.path.dirname(__file__), "assets", "sounds", f"{name}.wav")
            with wave.open(path, "rb") as w:
                if w.getnchannels() != 1 or w.getsampwidth() != 2:
                    raise ValueError(f"{name}.wav must be mono 16-bit")
                self._sound_cache[name] = (w.getframerate(), w.readframes(w.getnframes()))
        rate, pcm = self._sound_cache[name]
        self._send(b"MRCM" + struct.pack("<BBHI", 8, 0, 4, rate))
        for i in range(0, len(pcm), 60000):  # MRCM payloads are at most 64 KB
            chunk = pcm[i:i + 60000]
            self._send(b"MRCM" + struct.pack("<BBH", 9, 0, len(chunk)) + chunk)
        self._send(b"MRCM" + struct.pack("<BBH", 10, 0, 0))

    def send_save_calibration(self):
        self._send(b"MRCM" + struct.pack("<BBH", 3, 0, 0))

    def send_reset_calibration(self):
        self._send(b"MRCM" + struct.pack("<BBH", 4, 0, 0))

    def save_calibration(self, pos, rot, hfov_deg, timeout=5):
        while True:
            try:
                self._calibration_responses.get_nowait()
            except queue.Empty:
                break
        self.send_calibration(pos, rot, hfov_deg)
        self.send_save_calibration()
        try:
            result = self._calibration_responses.get(timeout=timeout)
        except queue.Empty as e:
            raise TimeoutError("the MRC+ mod didn't confirm that calibration was saved") from e
        if result.get("ok") is not True:
            raise OSError("the MRC+ mod couldn't write the calibration file")

    def stop(self):
        super().stop()
        with self._activation_lock:
            sock = self._meta_sock
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
        thread = self._activation_thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=1)

    def session(self):
        self._activate_meta_mrc()
        self._activation_ready.wait(3)
        self.status = f"Connecting to MRC+ stream at {self.ip}:{self.port}..."
        sock = socket.create_connection((self.ip, self.port), timeout=4)
        sock.settimeout(120)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 8 * 1024 * 1024)
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self._sock = sock
        self.connected = True
        self.status = "Connected, waiting for video"
        log.info("MRC+ stream connected %s:%d", self.ip, self.port)

        packets = collections.deque()
        got = threading.Event()
        failure = []

        def reader():
            buf = bytearray()
            try:
                while not self.stopped:
                    data = sock.recv(1 << 20)
                    if not data:
                        raise ConnectionError("the headset closed the MRC+ stream")
                    buf += data
                    while len(buf) >= self.MRCF:
                        magic, typ, flags, reserved, ts, ln = struct.unpack_from("<4sBBHQI", buf)
                        if magic != b"MRCF":
                            raise ValueError("unexpected data from the MRC+ stream")
                        if len(buf) < self.MRCF + ln:
                            break
                        payload = bytes(buf[self.MRCF:self.MRCF + ln])
                        del buf[:self.MRCF + ln]
                        if typ == 1:
                            try:
                                self.info = json.loads(payload)
                                self.size = (int(self.info.get("width", 0)), int(self.info.get("height", 0)))
                            except (ValueError, TypeError):
                                pass
                        elif typ == 2:
                            packets.append(payload)
                            got.set()
                        elif typ == 3:
                            if self.audio:
                                try:
                                    if not (self.info or {}).get("audio_fixed"):
                                        # older mods read 2x the real audio: the second half is garbage
                                        payload = payload[: (len(payload) // 8) * 4]
                                    self.audio.push_s16(payload, self.delay_fn())
                                except Exception:  # noqa: BLE001
                                    log.exception("MRC+ game audio")
                        elif typ == 4:
                            try:
                                pose = json.loads(payload)
                                pose["received"] = time.monotonic()
                                self.pose = pose
                            except (ValueError, TypeError):
                                pass
                        elif typ == 5:
                            try:
                                event = json.loads(payload)
                                if event.get("event") == "trigger":
                                    event["received"] = time.monotonic()
                                    self.events.put(("trigger", event))
                                elif event.get("event") == "undo":
                                    self.events.put(("undo", None))
                            except (ValueError, TypeError):
                                pass
                        elif typ == 6:
                            try:
                                response = json.loads(payload)
                                if isinstance(response, dict) and response.get("event") == "calibration_saved":
                                    self._calibration_responses.put(response)
                            except (ValueError, TypeError):
                                pass
            except Exception as e:  # noqa: BLE001
                failure.append(e)
                got.set()

        threading.Thread(target=reader, name="MRCPlusReader", daemon=True).start()
        codec = av.CodecContext.create("h264", "r")
        try:
            # frame threading holds (threads - 1) frames before output: use slice threading + low-delay
            codec.thread_type = "SLICE"
            codec.flags |= av.codec.context.Flags.low_delay
        except Exception:  # noqa: BLE001
            pass
        shown = None
        while not self.stopped:
            got.wait(1.0)
            got.clear()
            if failure:
                raise failure[0]
            while packets:
                payload = packets.popleft()
                try:
                    frames = codec.decode(av.Packet(payload))
                except av.error.FFmpegError as e:
                    log.debug("MRC+ decode: %s", e)
                    continue
                for frame in frames:
                    self.fps.tick()
                    if packets:
                        continue
                    if shown != (frame.width, frame.height):
                        shown = (frame.width, frame.height)
                        log.info("MRC+ game frame %dx%d", frame.width, frame.height)
                    self.buffer.push(frame.to_ndarray(format="bgr24"))
                    self.status = f"Receiving {frame.width}x{frame.height}  {self.fps.value:.0f} fps"