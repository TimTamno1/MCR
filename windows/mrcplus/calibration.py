"""Built-in MRC camera calibration (replaces Meta's Mixed Reality Capture Tools).

Talks to the Quest calibration app (SoapyMan's MrcCameraCalibration, TCP 25671, OVRNetwork framing):
it streams head/controller poses and trigger presses, and accepts a finished mrc.xml.

Coordinate conventions (matching Meta's tool and Reality Mixer):
  * poses are OVR tracking space: right-handed, +Y up, metres, floor level
  * camera rotation columns = camera right, up, back (camera looks down -Z)
  * raw_translation/raw_rotation = the app's tracking-transform raw pose at calibration time
"""
import math
import os
import queue
import shutil
import socket
import struct
import subprocess
import threading
import time

import cv2
import numpy as np

from .common import log

PORT = 25671
MAGIC = 0x5283A76B
POSE_UPDATE, PRIMARY_BUTTON, SECONDARY_BUTTON = 33, 34, 35
CALIBRATION_DATA, OPERATION_COMPLETE, STATE_PAUSE = 36, 38, 39
CAL_APP = "com.insbyte.MrcCameraCalibration"
BEAT_SABER_MRC = "/sdcard/Android/data/com.beatgames.beatsaber/files/mrc.xml"

_FIELDS = {"frame": 1, "time": 1, "head_pos": 3, "head_rot": 4, "left_hand_pos": 3, "left_hand_rot": 4,
           "right_hand_pos": 3, "right_hand_rot": 4, "raw_pos": 3, "raw_rot": 4,
           "lht": 1, "lhv": 1, "rht": 1, "rhv": 1}


def parse_pose_update(text):
    tokens = text.replace(",", " ").split()
    out, i = {}, 0
    while i < len(tokens):
        key = tokens[i]
        n = _FIELDS.get(key)
        if n is None:
            i += 1
            continue
        vals = [float(v) for v in tokens[i + 1:i + 1 + n]]
        out[key] = np.array(vals) if n > 1 else vals[0]
        i += 1 + n
    out["right_ok"] = bool(out.get("rht")) and bool(out.get("rhv"))
    out["left_ok"] = bool(out.get("lht")) and bool(out.get("lhv"))
    return out


class QuestCalibrationClient(threading.Thread):
    """Connection to the calibration app on the headset. Events go to `events` (a Queue)."""

    def __init__(self, ip):
        super().__init__(name="Calibration", daemon=True)
        self.ip = ip
        self.events = queue.Queue()
        self.pose = None
        self.status = "Connecting..."
        self.connected = False
        self._sock = None
        self._halt = threading.Event()
        self._send_lock = threading.Lock()

    def stop(self):
        self._halt.set()
        if self._sock:
            try:
                self._sock.close()
            except OSError:
                pass

    def run(self):
        while not self._halt.is_set():
            try:
                self.status = f"Connecting to the calibration app on {self.ip}..."
                sock = socket.create_connection((self.ip, PORT), timeout=4)
                sock.settimeout(5)
                self._sock = sock
                self.connected = True
                self.status = "Connected to the calibration app"
                log.info("calibration app connected")
                buf = bytearray()
                while not self._halt.is_set():
                    data = sock.recv(65536)
                    if not data:
                        raise ConnectionError("the calibration app closed the connection")
                    buf += data
                    while len(buf) >= 12:
                        magic, ptype, plen = struct.unpack_from("<Iii", buf, 0)
                        if magic != MAGIC:
                            raise ValueError("unexpected data from the calibration app")
                        if len(buf) < 12 + plen:
                            break
                        payload = bytes(buf[12:12 + plen])
                        del buf[:12 + plen]
                        self._handle(ptype, payload)
            except Exception as e:  # noqa: BLE001
                if self._halt.is_set():
                    break
                self.status = f"Calibration app not reachable: {e}"
            finally:
                self.connected = False
                if self._sock:
                    try:
                        self._sock.close()
                    except OSError:
                        pass
                    self._sock = None
            self._halt.wait(2)

    def _handle(self, ptype, payload):
        if ptype == POSE_UPDATE:
            try:
                self.pose = parse_pose_update(payload.decode("utf-8", "replace"))
                self.pose["received"] = time.monotonic()
            except (ValueError, IndexError):
                pass
        elif ptype == PRIMARY_BUTTON:
            self.events.put(("trigger", self.pose))
        elif ptype == SECONDARY_BUTTON:
            self.events.put(("undo", None))
        elif ptype == OPERATION_COMPLETE:
            self.events.put(("saved", payload.decode("utf-8", "replace")))
        elif ptype == STATE_PAUSE:
            self.events.put(("paused", None))

    def send_calibration(self, xml_text):
        data = xml_text.encode("utf-8")
        with self._send_lock:
            if not self._sock:
                raise ConnectionError("not connected to the calibration app")
            self._sock.sendall(struct.pack("<Iii", MAGIC, CALIBRATION_DATA, len(data)) + data)


# ---------------- solving ----------------

def camera_matrix(width, height, focal):
    return np.array([[focal, 0, width / 2], [0, focal, height / 2], [0, 0, 1]], np.float64)


def focal_from_hfov(width, hfov_deg):
    return (width / 2) / math.tan(math.radians(hfov_deg) / 2)


def _solve_fixed(p3, p2, K):
    ok, rvec, tvec = cv2.solvePnP(p3, p2, K, None, flags=cv2.SOLVEPNP_SQPNP)
    if not ok:
        return None
    rvec, tvec = cv2.solvePnPRefineLM(p3, p2, K, None, rvec, tvec)
    proj, _ = cv2.projectPoints(p3, rvec, tvec, K, None)
    err = float(np.sqrt(np.mean(np.sum((proj.reshape(-1, 2) - p2) ** 2, axis=1))))
    R, _ = cv2.Rodrigues(rvec)
    depth = (R @ p3.T + tvec).T[:, 2]
    if np.any(depth <= 0):  # points must be in front of the camera
        err = float("inf")
    return {"rvec": rvec, "tvec": tvec, "err": err, "K": K}


def solve(points3d, points2d, width, height, hfov_deg=None):
    """Camera pose (and focal length, with 6+ points) from controller positions and where they appear."""
    p3 = np.asarray(points3d, np.float64).reshape(-1, 3)
    p2 = np.asarray(points2d, np.float64).reshape(-1, 2)
    if len(p3) < 4:
        return None
    f0 = focal_from_hfov(width, hfov_deg if hfov_deg and hfov_deg > 10 else 68.0)
    if len(p3) < 6:
        focals = [f0]
    else:
        focals = list(np.geomspace(f0 * 0.6, f0 * 1.6, 41))
    best = None
    for f in focals:
        r = _solve_fixed(p3, p2, camera_matrix(width, height, f))
        if r and (best is None or r["err"] < best["err"]):
            best = r
            best["focal"] = f
    if best and len(p3) >= 6:  # fine search around the best focal length
        for f in np.linspace(best["focal"] * 0.97, best["focal"] * 1.03, 25):
            r = _solve_fixed(p3, p2, camera_matrix(width, height, f))
            if r and r["err"] < best["err"]:
                best = r
                best["focal"] = f
    if best is None or not math.isfinite(best["err"]):
        return None
    best["width"], best["height"] = width, height
    best["hfov"] = math.degrees(2 * math.atan((width / 2) / best["focal"]))
    best["residuals"] = _residuals(p3, p2, best)
    return best


def _residuals(p3, p2, sol):
    proj, _ = cv2.projectPoints(p3, sol["rvec"], sol["tvec"], sol["K"], None)
    return np.linalg.norm(proj.reshape(-1, 2) - p2, axis=1)


def project(sol, point3d):
    proj, _ = cv2.projectPoints(np.asarray(point3d, np.float64).reshape(1, 3), sol["rvec"], sol["tvec"], sol["K"], None)
    R, _ = cv2.Rodrigues(sol["rvec"])
    depth = float((R @ np.asarray(point3d, np.float64).reshape(3, 1) + sol["tvec"])[2, 0])
    return proj.reshape(2), depth


def _quat_from_matrix(m):
    t = np.trace(m)
    if t > 0:
        s = math.sqrt(t + 1.0) * 2
        w, x, y, z = 0.25 * s, (m[2, 1] - m[1, 2]) / s, (m[0, 2] - m[2, 0]) / s, (m[1, 0] - m[0, 1]) / s
    elif m[0, 0] > m[1, 1] and m[0, 0] > m[2, 2]:
        s = math.sqrt(1.0 + m[0, 0] - m[1, 1] - m[2, 2]) * 2
        w, x, y, z = (m[2, 1] - m[1, 2]) / s, 0.25 * s, (m[0, 1] + m[1, 0]) / s, (m[0, 2] + m[2, 0]) / s
    elif m[1, 1] > m[2, 2]:
        s = math.sqrt(1.0 + m[1, 1] - m[0, 0] - m[2, 2]) * 2
        w, x, y, z = (m[0, 2] - m[2, 0]) / s, (m[0, 1] + m[1, 0]) / s, 0.25 * s, (m[1, 2] + m[2, 1]) / s
    else:
        s = math.sqrt(1.0 + m[2, 2] - m[0, 0] - m[1, 1]) * 2
        w, x, y, z = (m[1, 0] - m[0, 1]) / s, (m[0, 2] + m[2, 0]) / s, (m[1, 2] + m[2, 1]) / s, 0.25 * s
    q = np.array([x, y, z, w])
    return q / np.linalg.norm(q)


def ovr_camera_pose(sol):
    """OpenCV world->camera (x right, y down, z forward) -> OVR camera pose in tracking space."""
    R, _ = cv2.Rodrigues(sol["rvec"])
    position = (-R.T @ sol["tvec"]).reshape(3)
    rotation = (np.diag([1.0, -1.0, -1.0]) @ R).T  # columns: right, up, back
    return position, _quat_from_matrix(rotation)


def _e(v):
    return f"{float(v):.9e}"


def build_xml(sol, raw_pos, raw_rot, name="MRC+ Phone Camera"):
    pos, rot = ovr_camera_pose(sol)
    K = sol["K"]
    k = " ".join(_e(v) for v in K.reshape(-1))
    return f"""<?xml version="1.0"?>
<opencv_storage>
    <camera_id>1</camera_id>
    <camera_name>{name}</camera_name>
    <image_width>{int(sol['width'])}</image_width>
    <image_height>{int(sol['height'])}</image_height>
    <camera_matrix type_id="opencv-matrix">
        <rows>3</rows>
        <cols>3</cols>
        <dt>d</dt>
        <data>{k}</data>
    </camera_matrix>
    <distortion_coefficients type_id="opencv-matrix">
        <rows>8</rows>
        <cols>1</cols>
        <dt>d</dt>
        <data>0. 0. 0. 0. 0. 0. 0. 0.</data>
    </distortion_coefficients>
    <translation type_id="opencv-matrix">
        <rows>3</rows>
        <cols>1</cols>
        <dt>d</dt>
        <data>{_e(pos[0])} {_e(pos[1])} {_e(pos[2])}</data>
    </translation>
    <rotation type_id="opencv-matrix">
        <rows>4</rows>
        <cols>1</cols>
        <dt>d</dt>
        <data>{_e(rot[0])} {_e(rot[1])} {_e(rot[2])} {_e(rot[3])}</data>
    </rotation>
    <attachedDevice>3</attachedDevice>
    <camDelayMs>0</camDelayMs>
    <chromaKeyColorRed>0</chromaKeyColorRed>
    <chromaKeyColorGreen>255</chromaKeyColorGreen>
    <chromaKeyColorBlue>0</chromaKeyColorBlue>
    <chromaKeySimilarity>6.0000002384185791e-01</chromaKeySimilarity>
    <chromaKeySmoothRange>2.9999999329447746e-02</chromaKeySmoothRange>
    <chromaKeySpillRange>5.9999998658895493e-02</chromaKeySpillRange>
    <raw_translation type_id="opencv-matrix">
        <rows>3</rows>
        <cols>1</cols>
        <dt>d</dt>
        <data>{_e(raw_pos[0])} {_e(raw_pos[1])} {_e(raw_pos[2])}</data>
    </raw_translation>
    <raw_rotation type_id="opencv-matrix">
        <rows>4</rows>
        <cols>1</cols>
        <dt>d</dt>
        <data>{_e(raw_rot[0])} {_e(raw_rot[1])} {_e(raw_rot[2])} {_e(raw_rot[3])}</data>
    </raw_rotation>
</opencv_storage>
"""


# ---------------- adb helpers (optional: open the app, copy the file into Beat Saber) ----------------

def find_adb():
    candidates = [
        os.path.join(os.environ.get("LOCALAPPDATA", ""), "BeatSaberMRCSetup", "platform-tools", "adb.exe"),
        os.path.join(os.path.dirname(__file__), "..", "..", "..", "tools", "platform-tools", "adb.exe"),
    ]
    for c in candidates:
        if os.path.isfile(c):
            return os.path.abspath(c)
    return shutil.which("adb")


def adb(ip, *args, timeout=20):
    exe = find_adb()
    if not exe:
        raise RuntimeError("adb not found")
    flags = 0x08000000 if os.name == "nt" else 0  # CREATE_NO_WINDOW
    subprocess.run([exe, "connect", f"{ip}:5555"], capture_output=True, timeout=timeout, creationflags=flags)
    r = subprocess.run([exe, "-s", f"{ip}:5555", *args], capture_output=True, text=True, timeout=timeout, creationflags=flags)
    if r.returncode != 0:
        raise RuntimeError((r.stderr or r.stdout).strip() or "adb failed")
    return r.stdout


def open_calibration_app(ip):
    adb(ip, "shell", "appops", "set", CAL_APP, "MANAGE_EXTERNAL_STORAGE", "allow")
    adb(ip, "shell", "am", "force-stop", "com.beatgames.beatsaber")
    adb(ip, "shell", "monkey", "-p", CAL_APP, "-c", "android.intent.category.LAUNCHER", "1")


def push_to_beat_saber(ip, xml_text, path):
    with open(path, "w", encoding="utf-8") as f:
        f.write(xml_text)
    adb(ip, "push", path, BEAT_SABER_MRC)
