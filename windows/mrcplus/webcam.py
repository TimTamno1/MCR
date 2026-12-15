"""A normal PC camera (webcam / capture card) used instead of the phone. Same interface as PhoneReceiver."""
import time

import cv2

from .common import Receiver, log

SIZES = {"720p": (1280, 720), "1080p": (1920, 1080)}


def list_cameras(max_index=6):
    found = {}
    for i in range(max_index):
        cap = cv2.VideoCapture(i, cv2.CAP_DSHOW)
        if cap.isOpened():
            found[str(i)] = f"Camera {i + 1}"
        cap.release()
    return found


class WebcamReceiver(Receiver):
    def __init__(self, index, settings):
        super().__init__("Webcam")
        self.index = int(index)
        self.settings = settings
        self.info = {"hfov": float(settings.webcam_hfov or 70.0)}

    def send_settings(self, _settings):  # the phone-only settings don't apply
        pass

    def session(self):
        self.status = f"Opening camera {self.index + 1}..."
        cap = cv2.VideoCapture(self.index, cv2.CAP_DSHOW)
        if not cap.isOpened():
            raise ConnectionError("camera not found or in use by another app")
        try:
            w, h = SIZES.get(self.settings.cam_resolution, (1280, 720))
            cap.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*"MJPG"))
            cap.set(cv2.CAP_PROP_FRAME_WIDTH, w)
            cap.set(cv2.CAP_PROP_FRAME_HEIGHT, h)
            cap.set(cv2.CAP_PROP_FPS, int(self.settings.cam_fps))
            cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
            self.connected = True
            fails = 0
            while not self.stopped:
                ok, frame = cap.read()
                if not ok:
                    fails += 1
                    if fails > 50:
                        raise ConnectionError("the camera stopped sending pictures")
                    time.sleep(0.01)
                    continue
                fails = 0
                if self.settings.cam_flip:
                    frame = cv2.rotate(frame, cv2.ROTATE_180)
                self.info = {"width": frame.shape[1], "height": frame.shape[0], "packed": False,
                             "fps": int(self.settings.cam_fps), "hfov": float(self.settings.webcam_hfov or 70.0)}
                self.buffer.push((frame, None))
                self.fps.tick()
                self.status = f"Receiving from camera {self.index + 1}  {frame.shape[1]}x{frame.shape[0]}  {self.fps.value:.0f} fps"
        finally:
            cap.release()
            log.info("webcam %d closed", self.index)
