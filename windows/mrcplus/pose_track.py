"""Body and hand tracking from the camera picture with Google MediaPipe (BlazePose full + hand landmarker).

detect() returns 17 COCO-order keypoints (x_px, y_px, score) like MoveNet did, except that the two wrist slots
hold the centre of the PALM (where the controller is held): from the hand landmarker when it finds that hand,
otherwise from the body model's wrist + knuckle points (it still places them when the controller hides the
hand, from the arm). The palm centre moves rigidly with the controller, which is what calibration needs.
"""
import os
import threading

import cv2
import numpy as np

from .common import log

MODELS = os.path.join(os.path.dirname(__file__), "assets", "models")
# COCO keypoint indices (the person's own left/right)
L_SHOULDER, R_SHOULDER, L_ELBOW, R_ELBOW, L_WRIST, R_WRIST = 5, 6, 7, 8, 9, 10
ARM_LINKS = [(L_SHOULDER, L_ELBOW), (L_ELBOW, L_WRIST), (R_SHOULDER, R_ELBOW), (R_ELBOW, R_WRIST),
             (L_SHOULDER, R_SHOULDER)]
# BlazePose landmark for each COCO keypoint
_COCO_FROM_BLAZE = [0, 2, 5, 7, 8, 11, 12, 13, 14, 15, 16, 23, 24, 25, 26, 27, 28]
# BlazePose (wrist, pinky knuckle, index knuckle) per side
_BLAZE_HAND = {L_WRIST: (15, 17, 19), R_WRIST: (16, 18, 20)}
_PALM = (0, 5, 9, 13, 17)  # hand landmarker: wrist + the four finger base knuckles


class PoseTracker:
    def __init__(self):
        self._pose = self._hands = None
        self._lock = threading.Lock()
        self._last_ms = 0

    def _models(self):
        if self._pose is None:
            from mediapipe.tasks.python import BaseOptions, vision
            # VIDEO mode follows the person from frame to frame instead of searching the whole picture each time
            self._pose = vision.PoseLandmarker.create_from_options(vision.PoseLandmarkerOptions(
                base_options=BaseOptions(model_asset_path=os.path.join(MODELS, "pose_landmarker_full.task")),
                running_mode=vision.RunningMode.VIDEO, num_poses=1,
                min_pose_detection_confidence=0.4, min_pose_presence_confidence=0.4, min_tracking_confidence=0.4))
            self._hands = vision.HandLandmarker.create_from_options(vision.HandLandmarkerOptions(
                base_options=BaseOptions(model_asset_path=os.path.join(MODELS, "hand_landmarker.task")),
                running_mode=vision.RunningMode.VIDEO, num_hands=2,
                min_hand_detection_confidence=0.4, min_hand_presence_confidence=0.4, min_tracking_confidence=0.4))
            log.info("pose tracker ready (MediaPipe BlazePose full + hands, video mode)")
        return self._pose, self._hands

    def detect(self, frame_bgr):
        """-> (17, 3) array of (x_px, y_px, score) in the frame's pixel coordinates; wrists = palm centres."""
        import time

        import mediapipe as mp
        h, w = frame_bgr.shape[:2]
        img = mp.Image(image_format=mp.ImageFormat.SRGB, data=np.ascontiguousarray(cv2.cvtColor(frame_bgr, cv2.COLOR_BGR2RGB)))
        with self._lock:
            pose, hands = self._models()
            ms = max(int(time.monotonic() * 1000), self._last_ms + 1)  # video mode needs increasing timestamps
            self._last_ms = ms
            pr = pose.detect_for_video(img, ms)
            hr = hands.detect_for_video(img, ms)
        res = np.zeros((17, 3))
        if not pr.pose_landmarks:
            return res
        lm = pr.pose_landmarks[0]

        def px(i):
            return np.array([lm[i].x * w, lm[i].y * h])

        for c, b in enumerate(_COCO_FROM_BLAZE):
            res[c] = (*px(b), lm[b].visibility)
        # palm centre from the body model (wrist + knuckles), then the hand model where it found the hand
        palms = [np.array([[l.x * w, l.y * h] for l in hl])[list(_PALM)].mean(axis=0) for hl in hr.hand_landmarks]
        used = set()
        for slot, (wi, pi, ii) in _BLAZE_HAND.items():
            body_palm = (px(wi) + px(pi) + px(ii)) / 3.0
            score = min(lm[wi].visibility, max(lm[pi].visibility, lm[ii].visibility))
            reach = max(25.0, 0.6 * float(np.linalg.norm(px(wi) - px(_COCO_FROM_BLAZE[slot - 2]))))  # ~ forearm
            best, bi = None, None
            for k, p in enumerate(palms):
                d = float(np.linalg.norm(p - body_palm))
                if k not in used and d < reach and (best is None or d < best):
                    best, bi = d, k
            if bi is not None:  # the hand model saw this hand: more exact
                used.add(bi)
                res[slot] = (*palms[bi], max(score, 0.9))
            else:
                res[slot] = (*body_palm, score)
        return res
