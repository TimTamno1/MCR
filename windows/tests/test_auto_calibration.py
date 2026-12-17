import threading
import unittest
from collections import deque
from unittest import mock

import cv2
import numpy as np

from mrcplus import calibration as cal
from mrcplus.calib_session import CalibrationSession

W, H = 1280, 720
F = cal.focal_from_hfov(W, 70.0)
R_CAM = np.diag([1.0, -1.0, -1.0])  # right-handed camera looking down world -Z
C_CAM = np.array([0.2, 1.3, 2.2])
T_CAM = -R_CAM @ C_CAM
M = np.diag(cal.UNITY_FLIP)
WRIST = {"right": np.array([0.01, -0.035, -0.09]), "left": np.array([-0.01, -0.03, -0.085])}  # true, Unity local


def hand_path(c, t):
    """Smooth hand motion (right-handed world): sweeping around in front of the body, moving in depth too."""
    s = 1 if c == "right" else -1
    return np.array([s * 0.35 + 0.35 * np.sin(1.3 * t + (0 if s > 0 else 1.0)),
                     1.25 + 0.35 * np.sin(0.9 * t + s),
                     -0.2 + 0.45 * np.sin(0.5 * t + 0.3 * s)])


def rot_path(c, t):
    q = np.array([0.3 * np.sin(0.7 * t), 0.4 * np.sin(0.5 * t + (c == "left")), 0.2 * np.cos(0.6 * t), 1.0])
    return q / np.linalg.norm(q)


def controller_pose(c, t):
    q = rot_path(c, t)
    wrist_w = hand_path(c, t)
    pos_rh = wrist_w - (M @ cal.quat_to_matrix(q) @ M) @ (WRIST[c] * cal.UNITY_FLIP)
    return pos_rh * cal.UNITY_FLIP, q


def simulate(seconds=8.0, delay=0.15, mirror=False, swap_labels=False, noise=5.0, outliers=0.1, seed=0):
    rng = np.random.default_rng(seed)
    hist = deque()
    for t in np.arange(0, seconds, 0.05):  # headset: 20 poses per second
        hist.append((t, {c: controller_pose(c, t) for c in ("right", "left")}))
    frames = []
    for t in np.arange(0.5, seconds, 0.125):  # camera: 8 tracked frames per second, showing the past
        wrists = {}
        for c in ("right", "left"):
            p = hand_path(c, t - delay)
            cam = R_CAM @ p + T_CAM
            u, v = W / 2 + F * cam[0] / cam[2], H / 2 + F * cam[1] / cam[2]
            u, v = u + rng.normal(0, noise), v + rng.normal(0, noise)
            if rng.random() < outliers:
                u, v = u + rng.uniform(-150, 150), v + rng.uniform(-150, 150)
            if mirror:
                u = W - u
            label = "R" if c == "right" else "L"
            if swap_labels:
                label = "L" if label == "R" else "R"
            wrists[label] = (u, v)
        frames.append((t, wrists))
    return frames, hist


class AutoCalibrationTests(unittest.TestCase):
    def _session(self):
        core = mock.Mock()
        core.phone_info.return_value = {"hfov": 70.0}
        session = CalibrationSession.__new__(CalibrationSession)
        session.core = core
        session.client = mock.Mock(connected=True)
        session.lock = threading.Lock()
        session.capture_lock = threading.Lock()
        session._reset()
        session.active = True
        session.mode = "auto"
        session.queue = []
        session.frame_size = (W, H)
        return session

    def _check_camera(self, sol):
        R, _ = cv2.Rodrigues(sol["rvec"])
        np.testing.assert_allclose((-R.T @ sol["tvec"]).ravel(), C_CAM, atol=0.08)
        ang = np.degrees(np.arccos(np.clip((np.trace(R @ R_CAM.T) - 1) / 2, -1, 1)))
        self.assertLess(ang, 1.5)

    def test_continuous_tracking_finds_camera_and_delay(self):
        session = self._session()
        session.auto_frames, session.pose_hist = simulate()
        with mock.patch("mrcplus.calib_session.threading.Thread") as thread:
            session._auto_solve(W, H)
        sol = session.solution or session.preview
        self.assertIsNotNone(sol)
        self.assertFalse(sol["mirrored"])
        self.assertFalse(sol["swap"])
        self.assertAlmostEqual(sol["delay"], 0.15, delta=0.05)
        self.assertLess(sol["err"], 12.0)
        self._check_camera(sol)
        self.assertEqual(session.phase, "done", session.auto_info)
        thread.return_value.start.assert_called_once_with()

    def test_mirrored_picture_with_swapped_labels_is_worked_out(self):
        session = self._session()
        session.auto_frames, session.pose_hist = simulate(mirror=True, swap_labels=True, seed=1)
        with mock.patch("mrcplus.calib_session.threading.Thread"):
            session._auto_solve(W, H)
        sol = session.solution or session.preview
        self.assertTrue(sol["mirrored"])
        self.assertTrue(sol["swap"])
        self._check_camera(sol)

    def test_pose_interpolation(self):
        hist = [(0.0, {"right": (np.zeros(3), np.array([0, 0, 0, 1.0]))}),
                (0.1, {"right": (np.ones(3), np.array([0, 0, 0, 1.0]))})]
        ht = np.array([0.0, 0.1])
        p, _ = CalibrationSession._pose_at(ht, hist, 0.05, "right")
        np.testing.assert_allclose(p, 0.5)
        self.assertIsNone(CalibrationSession._pose_at(ht, hist, 0.2, "right"))  # no data after the end

    def test_pose_tracker_runs_on_a_frame(self):
        from mrcplus.pose_track import PoseTracker
        kp = PoseTracker().detect(np.zeros((H, W, 3), np.uint8))
        self.assertEqual(kp.shape, (17, 3))


if __name__ == "__main__":
    unittest.main()
