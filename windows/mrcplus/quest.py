"""Receives the game's mixed reality stream (Oculus MRC protocol, TCP 28734)."""
import socket
import struct

import av

from .common import Receiver, log

MAGIC = 0x2877AF94
VIDEO_DIMENSION = 10
VIDEO_DATA = 11


class QuestReceiver(Receiver):
    def __init__(self, ip, port=28734):
        super().__init__("Quest")
        self.ip = ip
        self.port = port
        self.size = None

    def session(self):
        self.status = f"Connecting to {self.ip}..."
        sock = socket.create_connection((self.ip, self.port), timeout=4)
        self._sock = sock
        sock.settimeout(10)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 8 * 1024 * 1024)
        self.connected = True
        self.status = "Connected, waiting for video (is Beat Saber open?)"
        log.info("Quest connected %s:%d", self.ip, self.port)

        codec = av.CodecContext.create("h264", "r")
        try:
            codec.thread_type = "SLICE"
        except Exception:  # noqa: BLE001
            pass
        buf = bytearray()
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
                if ptype == VIDEO_DIMENSION and len(payload) >= 8:
                    self.size = struct.unpack_from("<ii", payload, 0)
                elif ptype == VIDEO_DATA:
                    try:
                        frames = codec.decode(av.Packet(payload))
                    except av.error.FFmpegError as e:
                        log.debug("quest decode: %s", e)
                        continue
                    for frame in frames:
                        self.buffer.push(frame.to_ndarray(format="bgr24"))
                        self.fps.tick()
                        self.status = f"Receiving {frame.width}x{frame.height}  {self.fps.value:.0f} fps"
