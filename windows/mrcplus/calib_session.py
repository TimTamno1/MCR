"""Snapshot-based calibration from tracked controller poses and manually aligned outlines."""
import queue
import threading
import time

import cv2
import numpy as np

from . import calibration as cal
from .common import log

CAPTURE_DISTANCES = {"near": 1.5, "far": 3.0, "extra": 2.0}
CAPTURE_LABELS = {"near": "Near · about 1.5 m", "far": "Far · about 3 m", "extra": "Extra pose"}
CONTROLLER_LANDMARKS = np.array([
    [0.0, 0.047, 0.0],
    [-0.042, 0.015, 0.0],
    [0.042, 0.015, 0.0],
    [0.0, 0.0, 0.0],
    [-0.004, -0.108, 0.0],
], dtype=np.float64)
MAX_ACCEPTABLE_ERROR = 25.0
GOOD_ERROR = 12.0  # px RMS (at the camera's resolution) the point calibration aims for

# Crosshair targets: (x, y) as a fraction of the camera picture, and how far from the camera to stand.
# Far and near points spread over the picture pin down position, angle and lens width.
TARGETS = [
    (0.50, 0.50, "far"), (0.20, 0.25, "far"), (0.80, 0.25, "far"), (0.80, 0.75, "far"), (0.20, 0.75, "far"),
    (0.50, 0.30, "near"), (0.30, 0.62, "near"), (0.70, 0.62, "near"), (0.50, 0.80, "near"), (0.50, 0.50, "near"),
]
TARGET_DISTANCE = {"far": "Stand about 2.5 m (8 ft) from the camera.",
                   "near": "Come close: about 1 m (3 ft) from the camera."}
MIN_POINTS = 6

# auto calibration (continuous arm tracking) finishes when all of these are met
AUTO_MIN_POINTS = 40
AUTO_MIN_CELLS = 4           # of the 3x3 grid over the picture
AUTO_MIN_DEPTH_RATIO = 1.15  # furthest / nearest point
AUTO_GOOD_ERROR = 18.0       # px RMS at 1280 wide (best 90%; wrist detection is noisier than a crosshair)
AUTO_TRACK_S = 8.0           # track this long, then solve once and show the result
AUTO_MAX_FRAMES = 600        # tracked frames used
AUTO_MAX_POINTS = 300        # points in the full solve (evenly thinned)
AUTO_DELAYS = np.arange(-0.1, 0.41, 0.025)  # camera-vs-controller delays tried (s)


class CalibrationSession:
    def __init__(self, core):
        self.core = core
        self.client = None
        self.lock = threading.Lock()
        self.capture_lock = threading.Lock()
        self.active = False
        self._reset()
        threading.Thread(target=self._events, name="CalibEvents", daemon=True).start()

    def _reset(self):
        self.samples = []
        self.phase = "capture"
        self.fallback_needed = False
        self.solution = None
        self.last_attempt = None
        self.raw = None
        self.frame_size = None
        self.message = ""
        self.saved = None
        self.points = []                         # {"target", "pose", "uv", "width", "height"}
        self.queue = list(range(len(TARGETS)))   # targets still to capture, next first
        self.preview = None                      # interim solution, for the live dot
        self.mode = getattr(self, "mode", "manual")
        self.snapshots = []                      # (old snapshot mode; kept empty)
        self.auto_frames = []                    # auto: (time, {"R"/"L": wrist pixel}) per tracked frame
        from collections import deque
        self.pose_hist = deque(maxlen=3000)      # auto: (time received, {ctrl: (pos, rot)}) from the headset
        self.auto_kp = None                      # auto: latest body keypoints, for the overlay
        self.auto_hyp = None                     # auto: (swap, mirror) once it's clear which fits
        self.auto_info = {}
        self._auto_triggered = None              # auto: time the trigger started the capture

    # ---------- actions ----------
    def start(self, mode="manual"):
        client = self.core.quest
        with self.lock:
            self._reset()
            self.active = True
            self.client = client
            self.mode = "auto" if mode == "auto" else "manual"
            if self.mode == "auto":
                self.queue = []  # no crosshair targets in auto mode
        if self.mode == "auto":
            self._start_auto_loop()
        if client:
            while True:
                try:
                    client.events.get_nowait()
                except queue.Empty:
                    break
        try:
            self.core.set_calibrating(True)  # no background removal while calibrating
        except Exception as e:  # noqa: BLE001
            log.exception("calibration: couldn't pause background removal")
            with self.lock:
                self.message = f"Couldn't pause background removal: {e}"
        hs = self.core.headset
        try:
            hs.keep_awake(True)
        except Exception as e:  # noqa: BLE001
            log.exception("calibration: couldn't keep the headset awake")
            with self.lock:
                self.message = f"Couldn't keep the headset awake ({e})."
        # (re)enter the in-headset calibration screen. The event loop only does this when the stream connects,
        # so a second run (Try again) after a finished calibration must send it here.
        if getattr(self, "_overlay_step", None) != "begin" and client is not None and client.connected:
            threading.Thread(target=self._show_camera_model, args=(client,), daemon=True).start()
        log.info("calibration start (%s): receiver=%s", self.mode, bool(client))

    def stop(self):
        with self.lock:
            self.active = False
            client, self.client = self.client, None
        if getattr(self, "_overlay_step", None) == "begin":  # cancelled mid-way: give the game back now
            self._headset_overlay(client, "end")
        self._overlay_step = None
        self.core.set_calibrating(False)
        try:
            self.core.headset.keep_awake(False)
        except Exception:  # noqa: BLE001
            pass

    def restart_points(self):
        """Start over / Try again: a full new start, so the headset goes back into the calibration screen,
        stays awake (it tracks the controllers) and background removal pauses again."""
        with self.lock:
            mode = self.mode
        self.start(mode)

    def _start_auto_loop(self):
        self._auto_gen = getattr(self, "_auto_gen", 0) + 1  # an older loop sees the change and stops
        threading.Thread(target=self._auto_loop, args=(self._auto_gen,), name="AutoCalib", daemon=True).start()

    def undo(self):
        with self.lock:
            if self.points and self.phase == "capture":
                p = self.points.pop()
                self.queue.insert(0, p["target"])
                self._resolve_locked(final=False)
                self.message = ""

    def _expected_capture_locked(self):
        if not self.active or self.phase != "capture" or not self.queue:
            return None
        return "point"

    def capture(self, slot, pose=None):
        with self.capture_lock:
            if slot == "point":
                self._capture_point(pose)
            else:
                self._capture(slot, pose)

    def _capture_point(self, pose):
        with self.lock:
            if not self.active or self.phase != "capture" or not self.queue:
                raise ValueError("No calibration point is expected right now.")
            client = self.client
        frame = self.core.camera_frame()
        if frame is None:
            raise ValueError("No camera picture. Connect the phone on the Home page.")
        pose = pose if pose is not None else client.pose if client else None
        if not pose or not pose.get("right_ok") or time.monotonic() - pose.get("received", 0) >= 0.5:
            raise ValueError("The right controller isn't tracked. Keep it visible to the headset.")
        height, width = frame.shape[:2]
        with self.lock:
            if self.points and (self.points[0]["width"], self.points[0]["height"]) != (width, height):
                self.message = "The camera resolution changed. Press Start over and keep the camera settings fixed."
                return
            t = self.queue.pop(0)
            x, y, _ = TARGETS[t]
            self.points.append({"target": t, "pose": dict(pose), "uv": (x * width, y * height),
                                "width": width, "height": height})
            self.message = ""
            self._resolve_locked(final=not self.queue)

    def _resolve_locked(self, final):
        """Solve with the points so far; re-queue points that disagree with the rest; finish when good."""
        self.preview = None
        if len(self.points) < MIN_POINTS:
            return
        width, height = self.points[0]["width"], self.points[0]["height"]
        hfov = (self.core.phone_info() or {}).get("hfov")
        poses = [(p["pose"]["right_hand_pos"], p["pose"]["right_hand_rot"]) for p in self.points]
        try:
            sol = cal.solve_points(poses, [p["uv"] for p in self.points], width, height, hfov_deg=hfov)
            # Some webcams / phone-webcam apps send a left-right mirrored picture. A real camera can't explain a
            # mirrored image, so solve both ways and keep whichever fits clearly better.
            mir = cal.solve_points(poses, [(width - p["uv"][0], p["uv"][1]) for p in self.points], width, height,
                                   hfov_deg=hfov)
        except (cv2.error, ValueError, np.linalg.LinAlgError) as e:
            log.exception("point calibration solve failed")
            self.message = f"Solve failed ({e}). Keep going or start over."
            return
        if not sol:
            return
        log.info("point calibration: normal err %.1f px, mirrored err %.1f px", sol["err"],
                 mir["err"] if mir else float("nan"))
        sol["mirrored"] = False
        if mir and mir["err"] < 0.7 * sol["err"]:
            sol = mir
            sol["mirrored"] = True
        res = sol["residuals"]
        log.info("point calibration: %d points, err %.1f px, hfov %.1f, residuals %s", len(self.points),
                 sol["err"], sol["hfov"], np.round(res, 1).tolist())
        self.preview = sol
        self.last_attempt = sol
        limit = max(2.5 * GOOD_ERROR, 3 * float(np.median(res)))
        bad = [i for i in np.argsort(-res) if res[i] > limit][:2] if len(self.points) >= 8 else []
        if bad:  # redo the worst ones (most likely the controller moved or the wrong part was aimed)
            for i in sorted(bad, reverse=True):
                self.queue.insert(0, self.points.pop(i)["target"])
            self.message = "That point didn't match the others, so it's back in the list. Aim the same part of the controller and hold still when you press the trigger."
            return
        if not final:
            return
        if sol["err"] >= MAX_ACCEPTABLE_ERROR:
            worst = list(np.argsort(-res)[:3])
            for i in sorted(worst, reverse=True):
                self.queue.insert(0, self.points.pop(i)["target"])
            self.message = f"Not accurate enough yet ({sol['err']:.0f} px). Redo the highlighted points."
            return
        self.solution = sol
        self.raw = (np.zeros(3), np.array([0.0, 0.0, 0.0, 1.0]))
        self.frame_size = (width, height)
        self.phase = "done"
        self.saved = {"ok": None, "message": "Applying calibration to Beat Saber..."}
        threading.Thread(target=self.save, daemon=True).start()

    # ---------- auto calibration (continuous arm tracking) ----------
    # The camera tracks the wrists on every frame while the headset streams controller poses; nothing needs to
    # hold still. The camera picture lags the controller data by an unknown delay, so the solve also searches
    # for that delay (and for left/right label swap and a mirrored picture), keeping whatever lines up best.
    def _auto_loop(self, gen=None):
        from .pose_track import L_ELBOW, L_WRIST, R_ELBOW, R_WRIST, PoseTracker
        if getattr(self.core, "pose_tracker", None) is None:
            self.core.pose_tracker = PoseTracker()
        tracker = self.core.pose_tracker
        threading.Thread(target=self._pose_recorder, args=(gen,), name="AutoCalibPoses", daemon=True).start()
        started = None
        shown = None  # what the headset currently shows, so it's only sent when it changes
        while True:
            t0 = time.monotonic()
            with self.lock:
                if not self.active or self.mode != "auto" or self.phase != "capture" \
                        or (gen is not None and gen != getattr(self, "_auto_gen", gen)):
                    return
            frame = self.core.camera_frame()
            t_frame = time.monotonic()
            if frame is None:
                time.sleep(0.1)
                continue
            try:
                kp = tracker.detect(frame)
            except Exception as e:  # noqa: BLE001
                log.exception("auto calibration: pose tracking failed")
                with self.lock:
                    self.message = f"Arm tracking failed: {e}"
                time.sleep(1.0)
                continue
            h, w = frame.shape[:2]
            wrists = {}
            for label, wi, ei in (("R", R_WRIST, R_ELBOW), ("L", L_WRIST, L_ELBOW)):
                if kp[wi][2] >= 0.3 and kp[ei][2] >= 0.2:  # the wrist and its arm are seen
                    wrists[label] = (float(kp[wi][0]), float(kp[wi][1]))
            with self.lock:
                self.auto_kp = kp
                if self.frame_size is None:
                    self.frame_size = (w, h)
                if started is None and getattr(self, "_auto_triggered", None) is not None:
                    started = t_frame  # trigger pressed: capture starts now
                if started is not None and wrists and (w, h) == self.frame_size:
                    self.auto_frames.append((t_frame, wrists))
                self.auto_info["seconds"] = round(t_frame - started, 1) if started else 0.0
                self.auto_info["waiting"] = started is None
            if started and t_frame - started >= AUTO_TRACK_S:  # tracked long enough: one solve, then show it
                with self.lock:
                    self.auto_info["message"] = "Got it. Working out where the camera is..."
                    self.auto_info["seconds"] = AUTO_TRACK_S
                self._headset_text("Working it out...", "")
                ok = self._auto_solve(w, h, final=True)
                if not ok:
                    with self.lock:
                        self.auto_info["message"] = (
                            "Couldn't match your hands to the controllers. Hold both controllers, keep both arms in "
                            "view and the headset awake, then press Try again.")
                        self.auto_info["failed"] = True
                    self._headset_text("Calibration failed", "Couldn't track the controllers. Try again on the computer")
                return
            if started is None:
                want = ("Auto Calibration", "Press the trigger to start capturing")
            else:
                want = (str(max(1, int(np.ceil(AUTO_TRACK_S - (t_frame - started))))), "Keep moving your hands around")
            if want != shown:
                shown = want
                self._headset_text(*want)
            with self.lock:
                self.auto_info["message"] = self._auto_guidance(kp, w, h)
            time.sleep(max(0.0, 0.05 - (time.monotonic() - t0)))

    def _pose_recorder(self, gen):
        """Record every controller pose the headset sends (20 per second), for interpolation by time."""
        last = None
        while True:
            with self.lock:
                if not self.active or self.mode != "auto" or self.phase != "capture" \
                        or (gen is not None and gen != getattr(self, "_auto_gen", gen)):
                    return
                client = self.client
            pose = client.pose if client else None
            if pose and pose.get("received") != last:
                last = pose.get("received")
                entry = (last, {c: (np.asarray(pose[f"{c}_hand_pos"], float), np.asarray(pose[f"{c}_hand_rot"], float))
                                for c in ("right", "left") if pose.get(f"{c}_ok")})
                with self.lock:
                    self.pose_hist.append(entry)
            time.sleep(0.005)

    @staticmethod
    def _pose_at(hist_t, hist, t, ctrl):
        """Controller pose at time t, linearly interpolated (None if there's no data close by)."""
        i = int(np.searchsorted(hist_t, t))
        if i <= 0 or i >= len(hist_t):
            return None
        t0, t1 = hist_t[i - 1], hist_t[i]
        if t1 - t0 > 0.2:
            return None
        a, b = hist[i - 1][1].get(ctrl), hist[i][1].get(ctrl)
        if a is None or b is None:
            return None
        k = (t - t0) / max(t1 - t0, 1e-6)
        q = a[1] * (1 - k) + (b[1] if np.dot(a[1], b[1]) >= 0 else -b[1]) * k
        return a[0] * (1 - k) + b[0] * k, q / np.linalg.norm(q)

    def _auto_build(self, frames, hist, swap, mirror, offset, width, max_points=None):
        hist_t = np.array([e[0] for e in hist])
        poses, pixels, groups = [], [], []
        for t, wrists in frames:
            for c, g in (("right", 0), ("left", 1)):
                label = ("R" if c == "right" else "L") if not swap else ("L" if c == "right" else "R")
                uv = wrists.get(label)
                if uv is None:
                    continue
                p = self._pose_at(hist_t, hist, t - offset, c)
                if p is None:
                    continue
                poses.append(p)
                pixels.append((width - uv[0], uv[1]) if mirror else uv)
                groups.append(g)
        if max_points and len(poses) > max_points:  # evenly thin out, keeps the whole time span
            idx = np.linspace(0, len(poses) - 1, max_points).astype(int)
            poses = [poses[i] for i in idx]; pixels = [pixels[i] for i in idx]; groups = [groups[i] for i in idx]
        return poses, pixels, groups

    def _quick_score(self, poses, pixels, groups, w, h, hfov):
        """Fast check of one (swap, mirror, delay) guess: robust PnP with the wrist offset fixed to its guess."""
        if len(poses) < 12:
            return float("inf")
        M = np.diag(cal.UNITY_FLIP)
        tip = cal.WRIST_PRIOR_UNITY * cal.UNITY_FLIP
        obj = np.array([cal.unity_to_rh(p) + (M @ cal.quat_to_matrix(q) @ M) @ (tip * [1 if g == 0 else -1, 1, 1])
                        for (p, q), g in zip(poses, groups)])
        img = np.asarray(pixels, np.float64)
        K = cal.camera_matrix(w, h, cal.focal_from_hfov(w, hfov or 68.0))
        ok, rvec, tvec, inl = cv2.solvePnPRansac(obj, img, K, None, iterationsCount=200,
                                                 reprojectionError=30.0 * w / 1280.0, flags=cv2.SOLVEPNP_SQPNP)
        if not ok or inl is None or len(inl) < 8:
            return float("inf")
        proj, _ = cv2.projectPoints(obj, rvec, tvec, K, None)
        return float(np.median(np.linalg.norm(proj.reshape(-1, 2) - img, axis=1)))

    def _auto_solve(self, w, h, final=False):
        """Solve from everything tracked so far. final=True saves and shows the result whatever its accuracy.
        Returns True if there was a result."""
        with self.lock:
            frames = list(self.auto_frames)[-AUTO_MAX_FRAMES:]
            hist = list(self.pose_hist)
            hyp = self.auto_hyp
        if len(hist) < 10 or len(frames) < 10:
            log.info("auto calibration: too little data (%d controller poses, %d tracked frames)", len(hist), len(frames))
            return False
        hfov = (self.core.phone_info() or {}).get("hfov")
        # 1) find left/right, mirror and the camera delay with a fast robust check
        best = None
        for swap, mirror in ([hyp[:2]] if hyp else [(False, False), (True, False), (False, True), (True, True)]):
            for off in (AUTO_DELAYS if not hyp else np.arange(hyp[2] - 0.06, hyp[2] + 0.061, 0.02)):
                pts = self._auto_build(frames, hist, swap, mirror, off, w, max_points=120)
                s = self._quick_score(*pts, w, h, hfov)
                if best is None or s < best[0]:
                    best = (s, swap, mirror, float(off))
        if best is None or not np.isfinite(best[0]):
            with self.lock:
                self.auto_info["status"] = "no_fit"
            log.info("auto calibration: nothing lined up")
            return False
        _, swap, mirror, off = best
        # 2) full solve (camera, lens, wrist offset per hand) with the winning guess
        poses, pixels, groups = self._auto_build(frames, hist, swap, mirror, off, w, max_points=AUTO_MAX_POINTS)
        try:
            sol = cal.solve_points(poses, pixels, w, h, hfov_deg=hfov, groups=groups,
                                   tip_prior_unity=cal.WRIST_PRIOR_UNITY, tip_sigma=cal.WRIST_PRIOR_SIGMA,
                                   huber=20.0 * w / 1280.0)
        except (cv2.error, ValueError, np.linalg.LinAlgError):
            log.exception("auto calibration solve failed")
            return False
        if not sol or not np.isfinite(sol["err"]):
            return False
        # drop detections far off from the rest (motion blur, the tracker jumping to the wrong arm) and re-fit
        res = sol["residuals"]
        keep = res < max(3.0 * float(np.median(res)), 15.0 * w / 1280.0)
        if keep.sum() >= 12 and not keep.all():
            poses = [p for p, k in zip(poses, keep) if k]
            pixels = [p for p, k in zip(pixels, keep) if k]
            groups = [g for g, k in zip(groups, keep) if k]
            try:
                sol2 = cal.solve_points(poses, pixels, w, h, hfov_deg=hfov, groups=groups,
                                        tip_prior_unity=cal.WRIST_PRIOR_UNITY, tip_sigma=cal.WRIST_PRIOR_SIGMA,
                                        huber=20.0 * w / 1280.0)
                if sol2 and np.isfinite(sol2["err"]):
                    sol = sol2
            except (cv2.error, ValueError, np.linalg.LinAlgError):
                log.exception("auto calibration re-fit failed")
        sol["inliers"] = float(keep.mean())
        # sanity (reported with the result): the controllers must really move, and no real lens is this odd
        pos = np.array([np.asarray(p[0], float) for p in poses])
        move = float(np.linalg.norm(np.ptp(pos, axis=0))) if len(pos) else 0.0
        warning = ""
        if move < 0.25:
            warning = "still_controllers"
        elif not 25.0 <= sol["hfov"] <= 130.0 or sol["inliers"] < 0.6:
            warning = "bad_lens"
        sol["mirrored"], sol["swap"], sol["delay"] = mirror, swap, off
        sol["uv"], sol["groups"] = np.asarray(pixels), np.asarray(groups)
        log.info("auto calibration: %d points, err %.1f px, delay %.0f ms, swap=%s mirror=%s, hfov %.1f, "
                 "controllers moved %.2f m, inliers %.0f%% %s",
                 len(pixels), sol["err"], off * 1000, swap, mirror, sol["hfov"], move, sol["inliers"] * 100, warning)
        with self.lock:
            self.auto_info["warning"] = warning
            if len(frames) >= 40:
                self.auto_hyp = (swap, mirror, off)  # settled: later solves only refine the delay
            self.preview = sol
            self.last_attempt = sol
            if final:
                self.auto_info["message"] = self._auto_result_message(sol, warning)
            self._auto_check_done_locked(sol, w, h, force=final)
        return True

    def _auto_coverage(self, sol, w, h):
        uv = sol["uv"]
        u = sol["width"] - uv[:, 0] if sol.get("mirrored") else uv[:, 0]  # back to the raw picture
        cells = {(min(2, int(3 * x / w)), min(2, int(3 * y / h))) for x, y in zip(u, uv[:, 1])
                 if 0 <= x < w and 0 <= y < h}
        d = sol["depths"]
        ratio = float(d.max() / max(d.min(), 1e-3)) if len(d) else 1.0
        return cells, ratio

    def _auto_check_done_locked(self, sol, w, h, force=False):
        cells, ratio = self._auto_coverage(sol, w, h)
        good = AUTO_GOOD_ERROR * w / 1280.0
        self.auto_info.update(points=int(len(sol["uv"])), coverage=len(cells), depth_ratio=round(ratio, 2),
                              cells=sorted(cells))
        if not force and (len(sol["uv"]) < AUTO_MIN_POINTS or len(cells) < AUTO_MIN_CELLS
                          or ratio < AUTO_MIN_DEPTH_RATIO or sol["err"] >= good):
            return
        self.solution = sol
        self.raw = (np.zeros(3), np.array([0.0, 0.0, 0.0, 1.0]))
        self.phase = "done"
        self.saved = {"ok": None, "message": "Applying calibration to Beat Saber..."}
        log.info("auto calibration done: err %.1f px, %d points, %d cells, depth ratio %.2f, hfov %.1f",
                 sol["err"], len(sol["uv"]), len(cells), ratio, sol["hfov"])
        threading.Thread(target=self.save, daemon=True).start()

    def _auto_guidance(self, kp, w, h):
        from .pose_track import L_SHOULDER, R_SHOULDER
        if kp[L_SHOULDER][2] < 0.3 and kp[R_SHOULDER][2] < 0.3:
            return "Stand where the camera can see your upper body and both arms."
        info = self.auto_info
        from .pose_track import L_WRIST, R_WRIST
        if kp[L_WRIST][2] < 0.3 and kp[R_WRIST][2] < 0.3:
            return "I can't see your wrists. Keep both arms in view of the camera (not behind your body)."
        if info.get("waiting", True):
            return "Hold both controllers where the camera can see you, then press the trigger to start capturing."
        secs = info.get("seconds", 0.0)
        return (f"Capturing... keep moving both hands around: up, down, side to side, and a step closer and back "
                f"({max(0, AUTO_TRACK_S - secs):.0f} s left).")

    @staticmethod
    def _auto_result_message(sol, warning):
        if warning == "still_controllers":
            return ("Done, but the controllers hardly moved in the headset's tracking, so this is probably off. "
                    "Hold both controllers with the headset awake and try again, or use Manual.")
        if warning == "bad_lens":
            return "Done, but it didn't line up well. Try again (whole upper body in view), or use Manual."
        if sol["err"] >= AUTO_GOOD_ERROR * sol["width"] / 1280.0:
            return (f"Done (accuracy {sol['err']:.0f} px, not great). Check the green circles on your hands; "
                    f"if they're off, try again or use Manual.")
        return f"Done (accuracy {sol['err']:.0f} px). The green circles should follow your hands."

    def _capture(self, slot, pose):
        with self.lock:
            expected = self._expected_capture_locked()
            if not self.active:
                raise ValueError("Start calibration before taking a capture.")
        frame = self.core.camera_frame()
        if frame is None:
            raise ValueError("No camera picture. Connect the phone on the Home page.")
        client = self.client
        pose = pose if pose is not None else client.pose if client else None
        if not pose or not pose.get("right_ok") or time.monotonic() - pose.get("received", 0) >= 0.5:
            raise ValueError("The right controller isn't tracked. Keep it visible to the headset.")
        if not isinstance(slot, str) or slot not in CAPTURE_DISTANCES:
            raise ValueError("Unknown calibration capture.")
        if slot != expected:
            if expected:
                raise ValueError(f"Capture the {expected} pose next.")
            raise ValueError("No calibration capture is expected right now.")

        encoded, jpeg = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 90])
        if not encoded:
            raise RuntimeError("Couldn't capture the camera frame.")
        height, width = frame.shape[:2]
        info = self.core.phone_info() or {}
        focal = self._focal(width, info.get("hfov"))
        sample = {
            "slot": slot,
            "label": CAPTURE_LABELS[slot],
            "pose": dict(pose),
            "jpeg": jpeg.tobytes(),
            "width": width,
            "height": height,
            "center": [width / 2.0, height / 2.0],
            "scale": focal / CAPTURE_DISTANCES[slot],
            "aligned": False,
        }
        with self.lock:
            if self._expected_capture_locked() != slot:
                raise ValueError("Calibration changed before the photo could be added. Try capturing again.")
            self.samples.append(sample)
            self.solution = None
            self.last_attempt = None
            self.saved = None
            self.message = ""
            if len(self.samples) >= 2:
                self.phase = "align"
                self.fallback_needed = False

    def set_alignment(self, index, center, scale):
        try:
            index = int(index)
            x, y = (float(v) for v in center)
            scale = float(scale)
        except (TypeError, ValueError) as e:
            raise ValueError("Invalid outline position or size.") from e
        if not np.isfinite([x, y, scale]).all() or scale <= 0:
            raise ValueError("Outline position and size must be finite and positive.")
        with self.lock:
            if self.phase != "align" or index < 0 or index >= len(self.samples):
                raise ValueError("That capture isn't ready to align.")
            sample = self.samples[index]
            if x < 0 or y < 0 or x >= sample["width"] or y >= sample["height"]:
                raise ValueError("Keep the outline inside the captured image.")
            if scale < 20 or scale > 5000:
                raise ValueError("Outline size is outside the supported range.")
            sample["center"] = [x, y]
            sample["scale"] = scale
            sample["aligned"] = True
            self.message = ""

    def snapshot(self, index):
        with self.lock:
            if index < 0 or index >= len(self.samples):
                return None
            return self.samples[index]["jpeg"]

    @staticmethod
    def _focal(width, hfov):
        try:
            hfov = float(hfov)
        except (TypeError, ValueError):
            hfov = 70.0
        if not 10.0 < hfov < 180.0:
            hfov = 70.0
        return (width / 2.0) / np.tan(np.radians(hfov) / 2.0)

    @staticmethod
    def _world_landmarks(pose):
        position = np.asarray(pose["right_hand_pos"], np.float64).reshape(3)
        q = np.asarray(pose["right_hand_rot"], np.float64).reshape(4)
        norm = np.linalg.norm(q)
        if not np.isfinite(position).all() or not np.isfinite(q).all() or norm < 1e-8:
            raise ValueError("The controller pose is invalid.")
        x, y, z, w = q / norm
        rotation = np.array([
            [1 - 2 * (y * y + z * z), 2 * (x * y - z * w), 2 * (x * z + y * w)],
            [2 * (x * y + z * w), 1 - 2 * (x * x + z * z), 2 * (y * z - x * w)],
            [2 * (x * z - y * w), 2 * (y * z + x * w), 1 - 2 * (x * x + y * y)],
        ])
        # pose is Unity (left-handed); the solver needs a right-handed world, so mirror z
        return ((rotation @ CONTROLLER_LANDMARKS.T).T + position) * cal.UNITY_FLIP

    def save(self):
        with self.lock:
            sol, raw = self.solution, self.raw
        if not sol or not raw:
            return
        if sol["err"] >= MAX_ACCEPTABLE_ERROR:
            with self.lock:
                self.saved = {
                    "ok": False,
                    "message": f"Fit is too poor ({sol['err']:.1f} px); it wasn't saved. Press Try again and recapture.",
                }
            self._headset_text("Calibration failed", "Not saved, it was too far off. Try again on the computer")
            return
        msgs, ok = [], True
        try:
            pos, rot = cal.mod_camera_pose(sol)
            if self.client and self.client.connected and hasattr(self.client, "save_calibration"):
                self.client.save_calibration(pos, rot, sol["hfov"])
                msgs.append("Calibration applied and confirmed saved by the MRC+ mod.")
                # headset: "Calibration Complete", the camera builds itself at its new spot, chime + voice
                self._headset_overlay(self.client, "complete", ("done", "complete"))
                good = sol["err"] < (AUTO_GOOD_ERROR if self.mode == "auto" else GOOD_ERROR) * sol["width"] / 1280.0
                self._headset_text("Calibration Complete",
                                   "Good calibration" if good else "Not a great fit. Try again or use Manual")
            else:
                raise ConnectionError("the MRC+ stream isn't connected")
        except Exception as e:  # noqa: BLE001
            ok = False
            msgs.append(f"Couldn't send it to the MRC+ mod: {e}")
        try:
            self.core.headset.keep_awake(False)
        except Exception:  # noqa: BLE001
            pass
        self.core.set_calibrating(False)  # background removal back on
        s = self.core.settings  # a calibrated camera lines up 1:1, so drop manual adjustments
        # a mirrored camera picture is flipped back in the compositor so it matches the solved (real) camera
        s.cam_zoom, s.cam_x, s.cam_y, s.cam_mirror = 1.0, 0.0, 0.0, bool(sol.get("mirrored", False))
        # old manual fine-tune offsets (e.g. a leftover yaw) would be applied on top of the new calibration
        s.mrc_x = s.mrc_y = s.mrc_z = s.mrc_yaw = s.mrc_pitch = s.mrc_roll = 0.0
        s.mrc_fov = 1.0
        s.save()
        try:
            if self.client and self.client.connected and hasattr(self.client, "send_adjust"):
                # keep the user's "show camera model" choice (sending False here hid it after calibrating)
                self.client.send_adjust(0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 1.0, bool(getattr(s, "mrc_model", True)))
        except Exception:  # noqa: BLE001
            log.exception("calibration: couldn't reset the fine-tune offsets on the mod")
        with self.lock:
            self.saved = {"ok": ok, "message": " ".join(msgs)}
            self.phase = "done"

    # ---------- events from the headset ----------
    def _events(self):
        active_client = None
        was_connected = False
        while True:
            with self.lock:
                client = self.client
                active = self.active
            if not client:
                time.sleep(0.1)
                active_client = None
                was_connected = False
                continue
            if client is not active_client:
                active_client = client
                was_connected = False
            connected = client.connected
            if active and connected and not was_connected:
                self._show_camera_model(client)
            was_connected = connected
            try:
                kind, data = client.events.get(timeout=0.1)
            except queue.Empty:
                continue
            if kind == "undo":
                self.undo()
            elif kind == "trigger":
                self._capture_on_trigger(data)

    def _capture_on_trigger(self, pose):
        with self.lock:
            if self.active and self.mode == "auto":  # auto: the trigger starts the 8 second capture
                if self.phase == "capture" and self._auto_triggered is None:
                    self._auto_triggered = time.monotonic()
                    log.info("auto calibration: trigger pressed, capturing")
                return
            slot = self._expected_capture_locked()
        if slot is None:
            return
        try:
            self.capture(slot, pose=pose)
        except Exception as e:  # noqa: BLE001
            log.exception("calibration: trigger capture failed")
            with self.lock:
                self.message = f"Trigger capture failed: {e}"

    def _headset_overlay(self, client, step, sounds=()):
        """In-headset experience: 'begin' blacks out the game with a welcome, 'complete' shows the camera
        building itself, 'end' brings the game back. Sounds play on the headset."""
        if not client or not hasattr(client, "send_overlay"):
            return
        try:
            client.send_overlay(step)
            for s in sounds:
                client.send_sound(s)
            self._overlay_step = step
        except Exception:  # noqa: BLE001
            log.exception("calibration: headset overlay %s failed", step)

    def _headset_text(self, title, subtitle=""):
        """Change the text on the in-headset calibration screen (never fails the calibration)."""
        client = self.client
        if not client or not hasattr(client, "send_overlay_text"):
            return
        try:
            client.send_overlay_text(title, subtitle)
        except Exception:  # noqa: BLE001
            log.info("calibration: couldn't update the headset text", exc_info=True)

    def _show_camera_model(self, client):
        if getattr(self, "_overlay_step", None) != "begin":
            self._headset_overlay(client, "begin", ("welcome",))
        if not hasattr(client, "send_adjust"):
            return
        try:
            s = self.core.settings
            client.send_adjust(s.mrc_x, s.mrc_y, s.mrc_z, s.mrc_yaw, s.mrc_pitch,
                               s.mrc_roll, s.mrc_fov, True)
            with self.lock:
                if self.message.startswith("Couldn't show the camera model"):
                    self.message = ""  # a later retry worked
        except ConnectionError:
            # the stream dropped for a moment; this runs again when it reconnects, so don't alarm the user
            log.info("calibration: stream not connected yet; will show the camera model on reconnect")
        except Exception as e:  # noqa: BLE001
            log.exception("calibration: couldn't show the camera model")
            with self.lock:
                self.message = f"Couldn't show the camera model: {e}"

    def solve_and_save(self):
        with self.lock:
            if self.phase != "align" or len(self.samples) < 2:
                self.message = "Capture and align the near and far poses first."
                return
            if not all(sample["aligned"] for sample in self.samples):
                self.message = "Drag the outline onto each captured controller first."
                return
            samples = list(self.samples)
            self.message = ""
        if any((sample["width"], sample["height"]) != (samples[0]["width"], samples[0]["height"])
               for sample in samples[1:]):
            with self.lock:
                self.message = "The camera resolution changed between photos. Start over and keep the camera settings fixed."
            return
        try:
            # each outline gives the controller's tracked point (centre) and its distance (size); the outline
            # is always drawn upright, so controller rotation is deliberately not used
            p3 = [self._world_landmarks(s["pose"])[3] for s in samples]  # landmark 3 = tracked origin
            p2 = [s["center"] for s in samples]
            scales = [s["scale"] for s in samples]
            hfov = (self.core.phone_info() or {}).get("hfov")
            width, height = samples[0]["width"], samples[0]["height"]
            solution = cal.solve_centers(p3, p2, scales, width, height, hfov_deg=hfov)
            if solution:
                log.info("calibration solve: err %.1f px, hfov %.1f, per sample %s", solution["err"],
                         solution["hfov"], np.round(solution["residuals"], 1).tolist())
        except (cv2.error, ValueError, np.linalg.LinAlgError) as e:
            log.exception("calibration solve failed")
            with self.lock:
                self.last_attempt = None
                if len(self.samples) == 2:
                    self.phase = "capture"
                    self.fallback_needed = True
                    self.message = f"Two-pose solve failed ({e}). Capture one extra pose from a different position."
                else:
                    self.message = f"Calibration solve failed ({e}). Adjust the outlines and try again."
            return

        with self.lock:
            self.last_attempt = solution
            # two photos fit exactly by construction, so they can't be checked: always ask for a third
            if not solution or solution["err"] >= MAX_ACCEPTABLE_ERROR or len(samples) < 3:
                self.solution = None
                self.saved = None
                if len(self.samples) == 2:
                    self.phase = "capture"
                    self.fallback_needed = True
                    self.message = "The two-pose fit isn't reliable yet. Capture one extra pose from a different position, then align its outline."
                else:
                    self.phase = "align"
                    self.message = "The fit is still poor. Adjust the outlines or start over; it wasn't saved."
                return
            self.solution = solution
            last_pose = samples[-1]["pose"]
            self.raw = (
                np.asarray(last_pose.get("raw_pos", [0.0, 0.0, 0.0]), np.float64),
                np.asarray(last_pose.get("raw_rot", [0.0, 0.0, 0.0, 1.0]), np.float64),
            )
            self.frame_size = (width, height)
            self.phase = "done"
            self.saved = {"ok": None, "message": "Applying calibration to Beat Saber..."}
        threading.Thread(target=self.save, daemon=True).start()

    # ---------- UI ----------
    def state(self):
        with self.lock:
            client = self.client
            pose = client.pose if client else None
            attempt = self.solution or self.last_attempt
            st = {
                "active": self.active,
                "connected": bool(client and client.connected),
                "client_status": client.status if client else ("MRC+ receiver not started" if self.active else ""),
                "right_tracked": bool(pose and time.monotonic() - pose.get("received", 0) < 0.5
                                      and pose.get("right_ok")),
                "phase": self.phase, "samples": [
                    {"label": s["label"], "aligned": s["aligned"], "center": s["center"], "scale": s["scale"]}
                    for s in self.samples
                ],
                "expected": self._expected_capture_locked(),
                "fallback_needed": self.fallback_needed,
                "message": self.message, "saved": self.saved, "solved": self.solution is not None,
                "controller": "Quest 2 controller" if self.core.headset.controller_kind() == "touch"
                              else "Quest 3 / 3S controller",
                "headset_model": self.core.headset.state().get("model"),
                "points": len(self.points), "points_total": len(TARGETS),
                "target_distance": TARGET_DISTANCE[TARGETS[self.queue[0]][2]] if self.queue else "",
                "previewing": self.preview is not None,
                "mode": self.mode,
                "auto": {"seconds": self.auto_info.get("seconds", 0.0), "points": self.auto_info.get("points", 0),
                         "points_needed": AUTO_MIN_POINTS, "coverage": self.auto_info.get("coverage", 0),
                         "coverage_needed": AUTO_MIN_CELLS, "message": self.auto_info.get("message", "")},
            }
            st["samples"] = [{"label": f"Point {i + 1}", "aligned": True, "center": list(p["uv"]), "scale": 0}
                             for i, p in enumerate(self.points)]
            if self.mode == "auto":
                st["samples"] = []
            if attempt:
                s = attempt
                st.update(err=round(s["err"], 1), hfov=round(s["hfov"], 1),
                          quality="great" if s["err"] < 10 else "OK" if s["err"] < MAX_ACCEPTABLE_ERROR else "poor",
                          )
                if self.solution:
                    pos, _ = cal.mod_camera_pose(self.solution)
                    st["camera"] = [round(float(v), 2) for v in pos]
            return st

    def _auto_overlay_locked(self, img, sol, pose):
        """Tracked arms (orange) and, once there's a fit, where each controller is predicted (green)."""
        from .pose_track import ARM_LINKS, L_WRIST, R_WRIST
        ih, iw = img.shape[:2]
        fw, fh = self.frame_size or (iw, ih)
        sx, sy = iw / fw, ih / fh
        kp = self.auto_kp
        if kp is not None:
            for a, b in ARM_LINKS:
                if kp[a][2] > 0.3 and kp[b][2] > 0.3:
                    cv2.line(img, (int(kp[a][0] * sx), int(kp[a][1] * sy)), (int(kp[b][0] * sx), int(kp[b][1] * sy)),
                             (0, 150, 255), 3, cv2.LINE_AA)
            for i in (L_WRIST, R_WRIST):
                if kp[i][2] > 0.3:
                    cv2.circle(img, (int(kp[i][0] * sx), int(kp[i][1] * sy)), 6, (0, 150, 255), -1, cv2.LINE_AA)
        if sol and pose:
            for c, g in (("right", 0), ("left", 1)):
                if not pose.get(f"{c}_ok"):
                    continue
                try:
                    q, depth = cal.project(sol, cal.controller_point(sol, pose[f"{c}_hand_pos"], pose[f"{c}_hand_rot"], g))
                except Exception:  # noqa: BLE001
                    continue
                if depth <= 0.1 or not np.isfinite(q).all():
                    continue
                u = sol["width"] - q[0] if sol.get("mirrored") else q[0]
                p = (int(u * iw / sol["width"]), int(q[1] * ih / sol["height"]))
                cv2.circle(img, p, 14, (0, 0, 0), 5, cv2.LINE_AA)
                cv2.circle(img, p, 14, (80, 255, 80), 3, cv2.LINE_AA)
        info = self.auto_info  # the 3x3 coverage grid: filled cells get a green corner mark
        for (cx, cy) in info.get("cells", []):
            x0, y0 = int(cx * iw / 3) + 8, int(cy * ih / 3) + 8
            cv2.rectangle(img, (x0, y0), (x0 + 18, y0 + 18), (80, 255, 80), -1)

    def overlay(self, img):
        """Draw the next crosshair target and, once solved, a live dot on the controller's aim point."""
        with self.lock:
            if not self.active:
                return img
            sol = self.solution or self.preview
            pose = self.client.pose if self.client else None
            if self.mode == "auto":
                self._auto_overlay_locked(img, sol, pose)
                return img
            if sol and pose and pose.get("right_ok"):  # live dot where the solver thinks the aim point is
                try:
                    q, depth = cal.project(sol, cal.controller_point(sol, pose["right_hand_pos"], pose["right_hand_rot"]))
                    if depth > 0.1 and np.isfinite(q).all():
                        if sol.get("mirrored"):  # solved in the un-mirrored picture; this one is raw
                            q = (img.shape[1] * (sol["width"] - q[0]) / sol["width"], q[1] * img.shape[0] / sol["height"])
                        else:
                            q = (q[0] * img.shape[1] / sol["width"], q[1] * img.shape[0] / sol["height"])
                        c = (int(q[0]), int(q[1]))
                        cv2.circle(img, c, 9, (0, 0, 0), 4, cv2.LINE_AA)
                        cv2.circle(img, c, 9, (80, 255, 80), 2, cv2.LINE_AA)
                except Exception:  # noqa: BLE001
                    pass
            if self.phase == "capture" and self.queue:
                h, w = img.shape[:2]
                x, y, dist = TARGETS[self.queue[0]]
                c = (int(x * w), int(y * h))
                for col, th in (((0, 0, 0), 6), ((0, 60, 255), 2)):
                    cv2.circle(img, c, 28, col, th, cv2.LINE_AA)
                    cv2.line(img, (c[0] - 45, c[1]), (c[0] - 8, c[1]), col, th, cv2.LINE_AA)
                    cv2.line(img, (c[0] + 8, c[1]), (c[0] + 45, c[1]), col, th, cv2.LINE_AA)
                    cv2.line(img, (c[0], c[1] - 45), (c[0], c[1] - 8), col, th, cv2.LINE_AA)
                    cv2.line(img, (c[0], c[1] + 8), (c[0], c[1] + 45), col, th, cv2.LINE_AA)
                label = f"{len(self.points) + 1}/{len(TARGETS)}  {'FAR' if dist == 'far' else 'NEAR'}"
                cv2.putText(img, label, (c[0] + 34, c[1] - 34), cv2.FONT_HERSHEY_SIMPLEX, 0.9, (0, 0, 0), 5, cv2.LINE_AA)
                cv2.putText(img, label, (c[0] + 34, c[1] - 34), cv2.FONT_HERSHEY_SIMPLEX, 0.9, (255, 255, 255), 2, cv2.LINE_AA)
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
