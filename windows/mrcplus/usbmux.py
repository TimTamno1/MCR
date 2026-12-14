"""Minimal usbmux client: opens a TCP tunnel to a port on an iPhone over the USB cable.

Needs Apple Mobile Device Service (comes with the "Apple Devices" app from the
Microsoft Store, or iTunes), which listens on 127.0.0.1:27015.
"""
import plistlib
import socket
import struct

BASE = {"ClientVersionString": "mrcplus", "ProgName": "mrcplus", "kLibUSBMuxVersion": 3}


class UsbmuxError(Exception):
    pass


def _open():
    try:
        return socket.create_connection(("127.0.0.1", 27015), timeout=3)
    except OSError:
        raise UsbmuxError('Apple USB driver not found. Install "Apple Devices" from the Microsoft Store') from None


def _recv_exact(s, n):
    out = bytearray()
    while len(out) < n:
        chunk = s.recv(n - len(out))
        if not chunk:
            raise UsbmuxError("Apple USB service closed the connection")
        out += chunk
    return bytes(out)


def _send(s, msg, tag):
    body = plistlib.dumps(msg)
    s.sendall(struct.pack("<IIII", 16 + len(body), 1, 8, tag) + body)


def _recv(s):
    length, _version, _type, _tag = struct.unpack("<IIII", _recv_exact(s, 16))
    return plistlib.loads(_recv_exact(s, length - 16))


def list_devices():
    s = _open()
    try:
        _send(s, {**BASE, "MessageType": "ListDevices"}, 1)
        reply = _recv(s)
    finally:
        s.close()
    return [d.get("Properties", {}) for d in reply.get("DeviceList", [])]


def connect(port):
    devices = [d for d in list_devices() if d.get("ConnectionType") == "USB"]
    if not devices:
        raise UsbmuxError('no iPhone on USB. Plug it in, unlock it and tap "Trust"')
    s = _open()
    _send(s, {**BASE, "MessageType": "Connect", "DeviceID": devices[0]["DeviceID"],
              "PortNumber": socket.htons(port)}, 2)
    reply = _recv(s)
    if reply.get("Number", 1) != 0:
        s.close()
        raise UsbmuxError("iPhone found, but the MRC+ app is not open on it")
    s.settimeout(None)
    return s
