"""Guided calibration: show a target, user holds the controller on it and pulls the trigger, next target."""
import queue
import threading
import time

import cv2
import numpy as np

from . import calibration as cal
from .common import log
from .headset import CAL_APP

# (x, y) as a fraction of the picture, and how far from the phone to stand
TARGETS = [
    (0.50, 0.50, "near"), (0.25, 0.28, "near"), (0.75, 0.28, "near"), (0.75, 0.72, "near"), (0.25, 0.72, "near"),
    (0.50, 0.38, "far"), (0.33, 0.62, "far"), (0.67, 0.62, "far"), (0.50, 0.78, "far"),
]
DISTANCE = {"near": "Stand about 1.5 m (5 ft) from the phone",
            "far": "Step back to about 3 m (10 ft) from the phone"}


class CalibrationSession:
    def __init__(self, core):
        self.core = core
        self.client = None
        self.lock = threading.Lock()
        self.active = False
        self._reset()
        threading.Thread(target=self._events, name="CalibEvents", daemon=True).start()

    def _reset(self):
        self.idx = 0
        self.points3d, self.points2d = [], []
        self.solution = None
        self.raw = None
        self.captures = 0
        self.frame_size = None
        self.message = ""
        self.saved = None

    # ---------- actions ----------
    def start(self):
        with self.lock:
            self._reset()
            self.active = True
        self.core.disconnect_quest()  # the game and the calibration app can't both run
        self.core.set_calibrating(True)  # no background removal while calibrating
        hs = self.core.headset
        steps = []
        try:
            hs.keep_awake(True)
            steps.append("headset kept awake")
            hs.run("shell", "am", "force-stop", "com.beatgames.beatsaber")
            hs.open_app(CAL_APP)
            steps.append("calibration app opened")
        except Exception as e:  # noqa: BLE001
            self.message = (f"Couldn't control the headset over adb ({e}). Open MrcCameraCalibration on the "
                            "headset yourself (App Library > Unknown Sources).")
        log.info("calibration start: %s", ", ".join(steps))
        if self.client:
            self.client.stop()
        ip = hs.ip or self.core.settings.quest_ip
        self.client = cal.QuestCalibrationClient(ip)
        threading.Timer(2.5, self.client.start).start()

    def stop(self):
        with self.lock:
            self.active = False
        self.core.set_calibrating(False)
        if self.client:
            self.client.stop()
            self.client = None
        try:
            self.core.headset.keep_awake(False)
        except Exception:  # noqa: BLE001
            pass

    def restart_points(self):
        with self.lock:
            self._reset()

    def undo(self):
        with self.lock:
            if self.points3d:
                self.points3d.pop()
                self.points2d.pop()
                self.idx = len(self.points3d)
                self.solution = None
                self.saved = None

    def save(self):
        with self.lock:
            sol, raw = self.solution, self.raw
        if not sol or not raw:
            return
        xml = cal.build_xml(sol, *raw)
        msgs, ok = [], True
        try:
            if self.client and self.client.connected:
                self.client.send_calibration(xml)
        except Exception as e:  # noqa: BLE001
            log.info("send to calibration app failed: %s", e)
        try:
            self.core.headset.install_calibration(xml)
            msgs.append("Calibration complete. It's saved in Beat Saber.")
        except Exception as e:  # noqa: BLE001
            ok = False
            msgs.append(f"Couldn't copy it into Beat Saber: {e}")
        try:
            self.core.headset.keep_awake(False)
        except Exception:  # noqa: BLE001
            pass
        self.core.set_calibrating(False)  # background removal back on
        s = self.core.settings  # a calibrated camera lines up 1:1, so drop manual adjustments
        s.cam_zoom, s.cam_x, s.cam_y, s.cam_mirror = 1.0, 0.0, 0.0, False
        s.save()
        with self.lock:
            self.saved = {"ok": ok, "message": " ".join(msgs)}

    # ---------- events from the headset ----------
    def _events(self):
        while True:
            client = self.client
            if not client:
                time.sleep(0.1)
                continue
            try:
                kind, data = client.events.get(timeout=0.1)
            except queue.Empty:
                continue
            if kind == "trigger":
                self._capture(data)
            elif kind == "undo":
                self.undo()

    def _capture(self, pose):
        cam = self.core.camera_frame()
        with self.lock:
            if not self.active or self.idx >= len(TARGETS):
                return
            if cam is None:
                self.message = "No camera picture. Connect the phone on the Home page."
                return
            if not pose or not pose.get("right_ok"):
                self.message = "The right controller isn't tracked. Keep it where the headset can see it."
                return
            h, w = cam.shape[:2]
            tx, ty, _ = TARGETS[self.idx]
            self.points3d.append(np.array(pose["right_hand_pos"]))
            self.points2d.append(np.array([tx * w, ty * h]))
            self.raw = (pose["raw_pos"], pose["raw_rot"])
            self.frame_size = (w, h)
            self.idx += 1
            self.captures += 1
            self.message = ""
            if self.idx == len(TARGETS):
                hfov = self.core.phone_info().get("hfov")
                self.solution = cal.solve(self.points3d, self.points2d, w, h, hfov_deg=hfov)
                if not self.solution:
                    self.message = "Couldn't work it out. Press Start over and try again."
                else:  # done: copy it into Beat Saber straight away
                    self.saved = {"ok": None, "message": "Copying the calibration into Beat Saber..."}
                    threading.Thread(target=self.save, daemon=True).start()

    # ---------- UI ----------
    def state(self):
        with self.lock:
            client = self.client
            pose = client.pose if client else None
            st = {
                "active": self.active,
                "connected": bool(client and client.connected),
                "client_status": client.status if client else "",
                "right_tracked": bool(pose and pose.get("right_ok")),
                "idx": self.idx, "total": len(TARGETS), "captures": self.captures,
                "distance": DISTANCE[TARGETS[self.idx][2]] if self.idx < len(TARGETS) else "",
                "message": self.message, "saved": self.saved, "solved": self.solution is not None,
                "controller": "Quest 2 controller" if self.core.headset.controller_kind() == "touch"
                              else "Quest 3 / 3S controller",
                "headset_model": self.core.headset.state().get("model"),
            }
            if self.solution:
                s = self.solution
                pos, _ = cal.ovr_camera_pose(s)
                st.update(err=round(s["err"], 1), hfov=round(s["hfov"], 1),
                          quality="great" if s["err"] < 10 else "OK" if s["err"] < 25 else "poor",
                          camera=[round(float(v), 2) for v in pos])
            return st

    def _focal(self, w):
        if self.solution:
            return float(self.solution["K"][0, 0])
        info = self.core.phone_info() or {}
        hfov = float(info.get("hfov") or 70.0)
        return (w / 2) / np.tan(np.radians(hfov) / 2)

    def overlay(self, img):
        """Draw the controller outline to line up with (or, after solving, outlines that follow the controllers)."""
        h, w = img.shape[:2]
        kind = self.core.headset.controller_kind() or "touchplus"
        with self.lock:
            if not self.active:
                return img
            for p2 in self.points2d:
                cv2.circle(img, (int(p2[0]), int(p2[1])), 8, (90, 210, 90), -1, cv2.LINE_AA)
            f = self._focal(w)
            if self.idx < len(TARGETS):
                tx, ty, dist = TARGETS[self.idx]
                c = (tx * w, ty * h)
                depth = 1.5 if dist == "near" else 3.0
                pulse = 0.5 + 0.5 * np.sin(time.monotonic() * 5)
                glow = (int(160 + 95 * pulse), int(120 + 80 * pulse), 60)
                draw_controller(img, c, f / depth, kind, (255, 255, 255), 3, glow=glow)
                r = 7
                cv2.line(img, (int(c[0]) - r, int(c[1])), (int(c[0]) + r, int(c[1])), (60, 200, 255), 2, cv2.LINE_AA)
                cv2.line(img, (int(c[0]), int(c[1]) - r), (int(c[0]), int(c[1]) + r), (60, 200, 255), 2, cv2.LINE_AA)
                cv2.putText(img, str(self.idx + 1), (int(c[0] + f / depth * 0.07), int(c[1] - f / depth * 0.07)),
                            cv2.FONT_HERSHEY_SIMPLEX, 1.3, (255, 255, 255), 3, cv2.LINE_AA)
            elif self.solution and self.client and self.client.pose:
                pose = self.client.pose
                for key, ok, color, mirror in (("right_hand_pos", "right_ok", (60, 220, 255), False),
                                               ("left_hand_pos", "left_ok", (255, 160, 60), True)):
                    if pose.get(ok):
                        q, depth = cal.project(self.solution, pose[key])
                        if depth > 0.2:
                            draw_controller(img, (q[0], q[1]), f / depth, kind, color, 3, mirror=mirror)
        return img


# Controller outlines, in metres, as seen from the front, origin = the point the headset tracks.
# Touch Plus (Quest 3 / 3S / Pro): no ring, rounded button head on a grip.
# Touch (Quest 2): the same with the tracking ring arching over the top.
def _ellipse(cx, cy, rx, ry, a0=0, a1=360, rot=0):
    pts = cv2.ellipse2Poly((0, 0), (1000, 1000), rot, a0, a1, 6).astype(np.float64) / 1000.0
    return np.column_stack([cx + pts[:, 0] * rx, cy - pts[:, 1] * ry])


def _shapes(kind):
    head = _ellipse(0.0, 0.015, 0.042, 0.032)
    grip = np.array([[-0.024, 0.0], [-0.020, -0.050], [-0.016, -0.095], [-0.004, -0.108], [0.010, -0.104],
                     [0.017, -0.090], [0.021, -0.045], [0.026, 0.0]])
    thumb = _ellipse(0.010, 0.022, 0.012, 0.012)
    buttons = [_ellipse(-0.016, 0.030, 0.007, 0.007), _ellipse(-0.012, 0.008, 0.007, 0.007)]
    closed = [head, grip, thumb] + buttons
    opened = []
    if kind == "touch":
        opened.append(_ellipse(0.0, 0.025, 0.068, 0.060, 118, 422))   # tracking ring (open at the bottom)
        opened.append(_ellipse(0.0, 0.025, 0.056, 0.048, 125, 415))
    return closed, opened


def draw_controller(img, center, px_per_m, kind, color, thick, glow=None, mirror=False):
    closed, opened = _shapes(kind)
    sx = -px_per_m if mirror else px_per_m

    def to_px(poly):
        return np.round(np.column_stack([center[0] + poly[:, 0] * sx, center[1] - poly[:, 1] * px_per_m])).astype(np.int32)

    polys_c = [to_px(p) for p in closed]
    polys_o = [to_px(p) for p in opened]
    if glow is not None:
        cv2.polylines(img, polys_c, True, glow, thick + 6, cv2.LINE_AA)
        cv2.polylines(img, polys_o, False, glow, thick + 6, cv2.LINE_AA)
    cv2.polylines(img, polys_c, True, color, thick, cv2.LINE_AA)
    cv2.polylines(img, polys_o, False, color, thick, cv2.LINE_AA)