"""Receives the MRC+ phone app's camera stream (docs/protocol.md)."""
import json
import socket
import struct
import threading
import time

import av

from . import usbmux
from .common import Receiver, log

PORT = 28740
HEADER = struct.Struct("<4sBBBBQI")  # magic, version, type, flags, reserved, timestamp_us, length


class PhoneReceiver(Receiver):
    def __init__(self, mode, ip, settings_fn=None):
        super().__init__("Phone")
        self.mode = mode
        self.ip = ip
        self.info = {}
        self.settings_fn = settings_fn  # -> dict of settings for the phone app
        self._send_lock = threading.Lock()

    def send_settings(self, settings):
        """Tell the phone app which resolution/fps/bitrate/cut-out to use."""
        sock = self._sock
        if sock is None or not self.connected:
            return
        data = json.dumps(settings).encode("utf-8")
        try:
            with self._send_lock:
                sock.sendall(b"S" + struct.pack("<I", len(data)) + data)
        except OSError:
            pass

    def _connect(self):
        if self.mode == "usb":
            self.status = "Looking for the iPhone on USB..."
            return usbmux.connect(PORT), "USB"
        if not self.ip:
            raise ConnectionError("enter the phone's Wi-Fi IP (shown in the MRC+ app)")
        self.status = f"Connecting to {self.ip}..."
        return socket.create_connection((self.ip, PORT), timeout=4), "Wi-Fi"

    def session(self):
        sock, how = self._connect()
        self._sock = sock
        sock.settimeout(2)
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self.connected = True
        self.status = f"Connected over {how}, waiting for video"
        log.info("phone connected over %s", how)
        if self.settings_fn:
            self.send_settings(self.settings_fn())

        codec = av.CodecContext.create("h264", "r")
        buf = bytearray()
        last_video = time.monotonic()
        while not self.stopped:
            try:
                data = sock.recv(1 << 20)
            except socket.timeout:
                # no video for a while: ask for a keyframe, give up after 10 s
                if time.monotonic() - last_video > 10:
                    raise ConnectionError("no video from the phone. Close and reopen the MRC+ app on the iPhone") from None
                self.status = f"Connected over {how}, no video yet (asking the phone again...)"
                with self._send_lock:
                    sock.sendall(b"K")
                continue
            if not data:
                raise ConnectionError("the phone closed the connection (app in background?)")
            buf += data
            while len(buf) >= HEADER.size:
                magic, _ver, ptype, flags, _res, _ts, length = HEADER.unpack_from(buf, 0)
                if magic != b"MRCP":
                    raise ValueError("unexpected data from the phone")
                if len(buf) < HEADER.size + length:
                    break
                payload = bytes(buf[HEADER.size:HEADER.size + length])
                del buf[:HEADER.size + length]
                if ptype == 1:
                    self.info = json.loads(payload.decode("utf-8"))
                    codec = av.CodecContext.create("h264", "r")
                    log.info("phone stream info %s", self.info)
                elif ptype == 2:
                    last_video = time.monotonic()
                    try:
                        frames = codec.decode(av.Packet(payload))
                    except av.error.FFmpegError as e:
                        log.debug("phone decode: %s", e)
                        with self._send_lock:
                            sock.sendall(b"K")
                        continue
                    for frame in frames:
                        img = frame.to_ndarray(format="bgr24")
                        if self.info.get("packed"):
                            half = img.shape[1] // 2
                            item = (img[:, :half], img[:, half:half * 2, 1])
                        else:
                            item = (img, None)
                        self.buffer.push(item)
                        self.fps.tick()
                        where = "phone" if self.info.get("packed") else "off"
                        self.status = (f"Receiving over {how}  {item[0].shape[1]}x{item[0].shape[0]}  "
                                       f"{self.fps.value:.0f} fps  (cut-out: {where})")
