"""Built-in MRC camera calibration (replaces Meta's Mixed Reality Capture Tools).

Talks to the Quest calibration app (SoapyMan's MrcCameraCalibration, TCP 25671, OVRNetwork framing):
it streams head/controller poses and trigger presses, and accepts a finished mrc.xml.

Coordinate conventions (matching Meta's tool and Reality Mixer):
  * poses are OVR tracking space: right-handed, +Y up, metres, floor level
  * camera rotation columns = camera right, up, back (camera looks down -Z)
  * raw_translation/raw_rotation = the app's tracking-transform raw pose at calibration time
"""
import math
import queue
import socket
import struct
import threading
import time

import cv2
import numpy as np

from .common import log

PORT = 25671
MAGIC = 0x5283A76B
POSE_UPDATE, PRIMARY_BUTTON, SECONDARY_BUTTON = 33, 34, 35
CALIBRATION_DATA, OPERATION_COMPLETE, STATE_PAUSE = 36, 38, 39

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


CONTROLLER_HEIGHT_M = 0.155  # outline height; turns an outline-size mismatch into pixels
ROLL_WEIGHT = 200.0          # px per unit of camera roll: weak "phone held level" prior
FOCAL_PRIOR_WEIGHT = 5.0     # px per 100% focal change: weak prior towards the phone's reported FOV


def _kabsch(a, b):
    """Rotation R, translation t with R @ a + t ~= b (rows are points)."""
    ca, cb = a.mean(0), b.mean(0)
    u, _, vt = np.linalg.svd((a - ca).T @ (b - cb))
    d = np.sign(np.linalg.det(vt.T @ u.T))
    R = vt.T @ np.diag([1.0, 1.0, d]) @ u.T
    return R, cb - R @ ca


def solve_centers(points3d, centers2d, scales, width, height, hfov_deg=None):
    """Camera pose + focal length from where each controller appears (outline centre, px) and how big
    (outline scale, px per metre = focal / depth). points3d are right-handed tracking-space positions.
    Controller rotation is not used: the outline can't be rotated, so it can't encode it."""
    P = np.asarray(points3d, np.float64).reshape(-1, 3)
    uv = np.asarray(centers2d, np.float64).reshape(-1, 2)
    sc = np.asarray(scales, np.float64).reshape(-1)
    if len(P) < 2:
        return None
    cx, cy = width / 2, height / 2
    f0 = focal_from_hfov(width, hfov_deg if hfov_deg and hfov_deg > 10 else 68.0)

    def residuals(x):
        R, _ = cv2.Rodrigues(x[:3])
        f = f0 * math.exp(x[6])
        c = (R @ P.T).T + x[3:6]
        z = np.maximum(c[:, 2], 1e-3)
        r_uv = np.column_stack([cx + f * c[:, 0] / z - uv[:, 0], cy + f * c[:, 1] / z - uv[:, 1]]).ravel()
        r_size = (f / z - sc) * CONTROLLER_HEIGHT_M
        roll = R[0, 1]  # world up's component along the camera's right axis (OpenCV world->camera R, row 0)
        prior = [ROLL_WEIGHT * roll, FOCAL_PRIOR_WEIGHT * x[6] * (1 if hfov_deg else 0.2)]
        behind = np.minimum(c[:, 2] - 0.1, 0) * 1000
        return np.concatenate([r_uv, r_size, prior, behind]), r_uv, r_size

    best = None
    for f in np.geomspace(f0 * 0.6, f0 * 1.6, 9):
        # initial guess: back-project each centre at depth f/scale, plus a "world up = camera up" point
        d = f / sc
        cam = np.column_stack([(uv[:, 0] - cx) / f * d, (uv[:, 1] - cy) / f * d, d])
        a = np.vstack([P, P[0] + [0, 0.5, 0]])
        b = np.vstack([cam, cam[0] + [0, -0.5, 0]])
        R, t = _kabsch(a, b)
        x = np.concatenate([cv2.Rodrigues(R)[0].ravel(), t, [math.log(f / f0)]])
        lam = 1e-2
        r = residuals(x)[0]
        cost = r @ r
        for _ in range(100):  # Levenberg-Marquardt, numeric Jacobian
            J = np.empty((len(r), 7))
            for k in range(7):
                dx = np.zeros(7); dx[k] = 1e-6
                J[:, k] = (residuals(x + dx)[0] - r) / 1e-6
            A, g = J.T @ J, J.T @ r
            step = np.linalg.solve(A + lam * np.diag(np.diag(A) + 1e-9), -g)
            r2 = residuals(x + step)[0]
            if r2 @ r2 < cost:
                x, r, cost, lam = x + step, r2, r2 @ r2, lam * 0.3
                if np.abs(step).max() < 1e-9:
                    break
            else:
                lam *= 10
                if lam > 1e8:
                    break
        if best is None or cost < best[0]:
            best = (cost, x)
    x = best[1]
    _, r_uv, r_size = residuals(x)
    R, _ = cv2.Rodrigues(x[:3])
    depth = (R @ P.T).T[:, 2] + x[5]
    f = f0 * math.exp(x[6])
    per_sample = np.sqrt((r_uv.reshape(-1, 2) ** 2).sum(1) + r_size ** 2)
    err = float(np.sqrt(np.mean(per_sample ** 2)))
    if np.any(depth <= 0):
        err = float("inf")
    return {"rvec": x[:3].reshape(3, 1).copy(), "tvec": x[3:6].reshape(3, 1).copy(), "err": err,
            "K": camera_matrix(width, height, f), "focal": f, "width": width, "height": height,
            "hfov": math.degrees(2 * math.atan((width / 2) / f)), "residuals": per_sample}


def _lm(fn, x, iters=100):
    """Levenberg-Marquardt with a numeric Jacobian; fn(x) -> residual vector."""
    r = fn(x)
    cost, lam = r @ r, 1e-3
    for _ in range(iters):
        J = np.empty((len(r), len(x)))
        for k in range(len(x)):
            dx = np.zeros(len(x)); dx[k] = 1e-6
            J[:, k] = (fn(x + dx) - r) / 1e-6
        A, g = J.T @ J, J.T @ r
        step = np.linalg.solve(A + lam * np.diag(np.diag(A) + 1e-9), -g)
        r2 = fn(x + step)
        if r2 @ r2 < cost:
            x, r, cost, lam = x + step, r2, r2 @ r2, lam * 0.3
            if np.abs(step).max() < 1e-10:
                break
        else:
            lam *= 10
            if lam > 1e8:
                break
    return x, cost


def quat_to_matrix(q):
    x, y, z, w = np.asarray(q, np.float64) / np.linalg.norm(q)
    return np.array([
        [1 - 2 * (y * y + z * z), 2 * (x * y - z * w), 2 * (x * z + y * w)],
        [2 * (x * y + z * w), 1 - 2 * (x * x + z * z), 2 * (y * z - x * w)],
        [2 * (x * z - y * w), 2 * (y * z + x * w), 1 - 2 * (x * x + y * y)],
    ])


TIP_PRIOR_UNITY = np.array([0.0, 0.02, 0.0])  # rough guess of "the top of the controller" in its local frame (m)
TIP_PRIOR_SIGMA = 0.04                         # how far the real point may be from that guess (m)


# Auto calibration: the tracked point is the wrist, which sits a few cm behind/below the controller's origin
WRIST_PRIOR_UNITY = np.array([0.0, -0.02, -0.04])  # tracked point = palm centre, just behind/below the grip
WRIST_PRIOR_SIGMA = 0.10


def controller_point(sol, pos_unity, rot_unity, group=0):
    """Right-handed world position of the calibrated point (aim point, or wrist for auto calibration) on a
    controller pose given in Unity space. group: 0 = right controller, 1 = left (auto calibration)."""
    M = np.diag(UNITY_FLIP)
    R = M @ quat_to_matrix(rot_unity) @ M
    tips = sol.get("tips")
    tip = tips[min(group, len(tips) - 1)] if tips is not None else sol["tip"]
    return unity_to_rh(pos_unity) + R @ tip


def solve_points(poses, pixels, width, height, hfov_deg=None, groups=None,
                 tip_prior_unity=TIP_PRIOR_UNITY, tip_sigma=TIP_PRIOR_SIGMA, huber=10.0):
    """Camera pose + focal length from N >= 6 pairs of (controller pose, pixel where one fixed point on that
    controller appears). poses: [(pos_unity, quat_unity)], pixels: [(u, v)]. The point's offset on the
    controller is solved too (one offset per group, e.g. per hand), so it needn't be known exactly."""
    n = len(poses)
    if n < 6:
        return None
    groups = np.zeros(n, int) if groups is None else np.asarray(groups, int)
    ng = int(groups.max()) + 1
    M = np.diag(UNITY_FLIP)
    P = np.array([unity_to_rh(p) for p, _ in poses])
    Rc = np.array([M @ quat_to_matrix(q) @ M for _, q in poses])
    uv = np.asarray(pixels, np.float64).reshape(-1, 2)
    cx, cy = width / 2, height / 2
    f0 = focal_from_hfov(width, hfov_deg if hfov_deg and hfov_deg > 10 else 68.0)
    tip0 = np.tile(np.asarray(tip_prior_unity, np.float64) * UNITY_FLIP, ng)

    def world(tips):
        t = tips.reshape(ng, 3)[groups]
        return P + np.einsum("nij,nj->ni", Rc, t)

    weights = np.ones(n)  # robust (Huber-style) weights so one bad point can't drag the solution

    def residuals(x):
        R, _ = cv2.Rodrigues(x[:3])
        f = f0 * math.exp(x[6])
        c = (R @ world(x[7:]).T).T + x[3:6]
        z = np.maximum(c[:, 2], 1e-3)
        r = (np.column_stack([cx + f * c[:, 0] / z - uv[:, 0], cy + f * c[:, 1] / z - uv[:, 1]])
             * weights[:, None]).ravel()
        prior = (x[7:] - tip0) / tip_sigma * 3.0  # weak: ~3 px per sigma
        fprior = [x[6] * (8.0 if hfov_deg else 1.0)]
        behind = np.minimum(c[:, 2] - 0.1, 0) * 1000
        return np.concatenate([r, prior, fprior, behind])

    best = None
    for f in np.geomspace(f0 * 0.6, f0 * 1.6, 7):
        K = camera_matrix(width, height, f)
        ok, rvec, tvec = cv2.solvePnP(world(tip0), uv, K, None, flags=cv2.SOLVEPNP_SQPNP)
        if not ok:
            continue
        x0 = np.concatenate([rvec.ravel(), tvec.ravel(), [math.log(f / f0)], tip0])
        x, cost = _lm(residuals, x0)
        if best is None or cost < best[1]:
            best = (x, cost)
    if best is None:
        return None
    x = best[0]
    for _ in range(4):  # iteratively reweight: points far off count less
        e = np.linalg.norm(residuals(x)[: 2 * n].reshape(-1, 2) / weights[:, None], axis=1)
        weights[:] = np.sqrt(np.minimum(1.0, huber / np.maximum(e, 1e-9)))
        x, _ = _lm(residuals, x)
    weights[:] = 1.0
    r_uv = residuals(x)[: 2 * n].reshape(-1, 2)
    per_point = np.linalg.norm(r_uv, axis=1)
    R, _ = cv2.Rodrigues(x[:3])
    depth = (R @ world(x[7:]).T).T[:, 2] + x[5]
    f = f0 * math.exp(x[6])
    err = float(np.sqrt(np.mean(per_point ** 2))) if np.all(depth > 0) else float("inf")
    tips = x[7:].reshape(ng, 3).copy()
    return {"rvec": x[:3].reshape(3, 1).copy(), "tvec": x[3:6].reshape(3, 1).copy(), "err": err,
            "K": camera_matrix(width, height, f), "focal": f, "width": width, "height": height,
            "hfov": math.degrees(2 * math.atan((width / 2) / f)), "residuals": per_point,
            "tip": tips[0], "tips": tips, "depths": depth}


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


UNITY_FLIP = np.array([1.0, 1.0, -1.0])  # Unity (left-handed) <-> OVR/OpenCV (right-handed): negate z


def unity_to_rh(point):
    """Unity world point (from OVRInput) -> right-handed tracking space the solver works in."""
    return np.asarray(point, np.float64).reshape(3) * UNITY_FLIP


def mod_camera_pose(sol):
    """Camera pose to send to the MRCFix mod, in Unity world space.

    The mod multiplies the received rotation by Euler(0, 180, 0) before using it, so the
    rotation is pre-compensated here: sent = M * R_ovr * diag(-1, 1, 1), which the mod turns
    into M * R_ovr * diag(1, 1, -1) = a Unity camera with columns (right, up, forward)."""
    R, _ = cv2.Rodrigues(sol["rvec"])
    pos_rh = (-R.T @ sol["tvec"]).reshape(3)
    r_ovr = (np.diag([1.0, -1.0, -1.0]) @ R).T  # columns: right, up, back (right-handed)
    M = np.diag(UNITY_FLIP)
    sent = M @ r_ovr @ np.diag([-1.0, 1.0, 1.0])
    return pos_rh * UNITY_FLIP, _quat_from_matrix(sent)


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


