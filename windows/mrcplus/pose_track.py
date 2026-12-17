"""Body pose (arms) from the camera picture with MoveNet Thunder on OpenVINO.

MoveNet is a whole-body model: when a hand is hidden behind a controller it still places the wrist from the
arm and shoulder, which is exactly what auto calibration needs (the wrist is rigidly tied to the controller).
"""
import os
import threading

import cv2
import numpy as np

from .common import log

MODEL = os.path.join(os.path.dirname(__file__), "assets", "models", "movenet_thunder.tflite")
SIZE = 256
# MoveNet keypoint indices (the person's own left/right)
L_SHOULDER, R_SHOULDER, L_ELBOW, R_ELBOW, L_WRIST, R_WRIST = 5, 6, 7, 8, 9, 10
ARM_LINKS = [(L_SHOULDER, L_ELBOW), (L_ELBOW, L_WRIST), (R_SHOULDER, R_ELBOW), (R_ELBOW, R_WRIST),
             (L_SHOULDER, R_SHOULDER)]


class PoseTracker:
    def __init__(self):
        self._compiled = None
        self._lock = threading.Lock()

    def _model(self):
        if self._compiled is None:
            import openvino as ov
            core = ov.Core()
            dev = "GPU" if "GPU" in core.available_devices else "CPU"
            try:
                self._compiled = core.compile_model(MODEL, dev, {"PERFORMANCE_HINT": "LATENCY"})
            except Exception:  # noqa: BLE001
                log.exception("pose model on %s failed, using CPU", dev)
                self._compiled = core.compile_model(MODEL, "CPU", {"PERFORMANCE_HINT": "LATENCY"})
            log.info("pose tracker ready (MoveNet Thunder)")
        return self._compiled

    def detect(self, frame_bgr):
        """-> (17, 3) array of (x_px, y_px, score) in the frame's pixel coordinates."""
        h, w = frame_bgr.shape[:2]
        side = max(h, w)
        pad = np.zeros((side, side, 3), np.uint8)  # letterbox to a square so proportions are kept
        ox, oy = (side - w) // 2, (side - h) // 2
        pad[oy:oy + h, ox:ox + w] = frame_bgr
        img = cv2.cvtColor(cv2.resize(pad, (SIZE, SIZE), interpolation=cv2.INTER_AREA), cv2.COLOR_BGR2RGB)
        with self._lock:
            out = self._model()([img[None]])
        kp = np.asarray(next(iter(out.values()))).reshape(17, 3)  # (y, x, score), normalised to the square
        res = np.empty((17, 3))
        res[:, 0] = kp[:, 1] * side - ox
        res[:, 1] = kp[:, 0] * side - oy
        res[:, 2] = kp[:, 2]
        return res
