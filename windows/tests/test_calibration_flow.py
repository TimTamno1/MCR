import threading
import time
import unittest
from unittest import mock

import cv2
import numpy as np

from mrcplus import calibration as cal
from mrcplus.calib_session import TARGETS, CalibrationSession

W, H, F = 1280, 720, cal.focal_from_hfov(1280, 70.0)
# a right-handed (OVR) camera at (0.3, 1.4, 2.0) looking down -Z, i.e. +Z... no: towards the player at -Z
R_CAM = np.diag([1.0, -1.0, -1.0])
C_CAM = np.array([0.3, 1.4, 2.0])
T_CAM = -R_CAM @ C_CAM


def pose_for_target(index, tip_unity=cal.TIP_PRIOR_UNITY, pixel_noise=(0.0, 0.0), rng=None, mirrored=False):
    """Unity controller pose whose aim point lands on the given crosshair target (in a mirrored picture,
    the real camera sees it at the opposite side)."""
    x, y, dist = TARGETS[index]
    d = 2.5 if dist == "far" else 1.0
    u, v = x * W + pixel_noise[0], y * H + pixel_noise[1]
    if mirrored:
        u = W - u
    ray = np.array([(u - W / 2) / F, (v - H / 2) / F, 1.0]) * d
    tip_world = R_CAM.T @ (ray - T_CAM)
    rng = rng or np.random.default_rng(index)
    q = np.array([*rng.normal(0, 0.3, 3), 1.0]); q /= np.linalg.norm(q)
    M = np.diag(cal.UNITY_FLIP)
    pos_rh = tip_world - (M @ cal.quat_to_matrix(q) @ M) @ (np.asarray(tip_unity) * cal.UNITY_FLIP)
    return {"right_ok": True, "right_hand_pos": pos_rh * cal.UNITY_FLIP, "right_hand_rot": q,
            "raw_pos": np.zeros(3), "raw_rot": np.array([0.0, 0.0, 0.0, 1.0]), "received": time.monotonic()}


class CalibrationFlowTests(unittest.TestCase):
    def _session(self):
        core = mock.Mock()
        core.camera_frame.return_value = np.zeros((H, W, 3), dtype=np.uint8)
        core.phone_info.return_value = {"hfov": 70.0}
        session = CalibrationSession.__new__(CalibrationSession)
        session.core = core
        session.client = mock.Mock(connected=True, pose=pose_for_target(0))
        session.lock = threading.Lock()
        session.capture_lock = threading.Lock()
        session._reset()
        session.active = True
        return session

    def _shoot(self, session, **kw):
        t = session.queue[0]
        session._capture_on_trigger(pose_for_target(t, **kw))
        return t

    def test_trigger_captures_points_and_solves_a_known_camera(self):
        session = self._session()
        with mock.patch("mrcplus.calib_session.threading.Thread") as thread:
            for _ in TARGETS:
                self._shoot(session)
        self.assertEqual(session.phase, "done", session.message)
        sol = session.solution
        self.assertLess(sol["err"], 1.0)
        R, _ = cv2.Rodrigues(sol["rvec"])
        np.testing.assert_allclose((-R.T @ sol["tvec"]).ravel(), C_CAM, atol=0.02)
        np.testing.assert_allclose(sol["hfov"], 70.0, atol=0.5)
        thread.return_value.start.assert_called_once_with()

    def test_mirrored_camera_picture_is_detected(self):
        session = self._session()
        with mock.patch("mrcplus.calib_session.threading.Thread"):
            for _ in TARGETS:
                self._shoot(session, mirrored=True)
        self.assertEqual(session.phase, "done", session.message)
        sol = session.solution
        self.assertTrue(sol["mirrored"])
        R, _ = cv2.Rodrigues(sol["rvec"])
        np.testing.assert_allclose((-R.T @ sol["tvec"]).ravel(), C_CAM, atol=0.02)
        np.testing.assert_allclose(R, R_CAM, atol=0.01)

    def test_normal_camera_is_not_reported_mirrored(self):
        session = self._session()
        with mock.patch("mrcplus.calib_session.threading.Thread"):
            for _ in TARGETS:
                self._shoot(session)
        self.assertFalse(session.solution["mirrored"])

    def test_a_point_that_disagrees_is_asked_for_again(self):
        session = self._session()
        for _ in range(8):
            self._shoot(session)
        bad = session.queue[0]
        session._capture_on_trigger(pose_for_target(bad, pixel_noise=(150.0, -120.0)))
        self.assertEqual(session.queue[0], bad)
        self.assertIn("back in the list", session.message)

    def test_undo_puts_the_target_back(self):
        session = self._session()
        first = self._shoot(session)
        self.assertEqual(len(session.points), 1)
        session.undo()
        self.assertEqual(session.points, [])
        self.assertEqual(session.queue[0], first)

    def test_untracked_controller_is_rejected(self):
        session = self._session()
        session.client.pose = dict(session.client.pose, right_ok=False)
        with self.assertRaises(ValueError):
            session.capture("point")
        self.assertEqual(session.points, [])

    def test_poor_fit_cannot_be_saved_by_retry(self):
        session = self._session()
        session.solution = {"err": 25.0}
        session.raw = (np.zeros(3), np.array([0.0, 0.0, 0.0, 1.0]))

        session.save()

        session.client.save_calibration.assert_not_called()
        self.assertFalse(session.saved["ok"])


if __name__ == "__main__":
    unittest.main()
