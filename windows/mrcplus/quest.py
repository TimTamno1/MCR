"""Receives the game's mixed reality stream (Oculus MRC protocol, TCP 28734)."""
import collections
import socket
import struct
import threading

import av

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
            codec.thread_type = "AUTO"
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