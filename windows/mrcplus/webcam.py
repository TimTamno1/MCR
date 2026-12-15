"""A normal PC camera (webcam / capture card) used instead of the phone. Same interface as PhoneReceiver."""
import time

import cv2

from .common import Receiver, log

SIZES = {"720p": (1280, 720), "1080p": (1920, 1080)}


BACKENDS = (cv2.CAP_MSMF, cv2.CAP_DSHOW)  # Media Foundation first: gets compressed (fast) formats; DirectShow as fallback


def _open(i):
    for api in BACKENDS:
        try:
            cap = cv2.VideoCapture(i, api)
            ok = cap.isOpened()
            log.info("camera %d via %s: %s", i, "MSMF" if api == cv2.CAP_MSMF else "DSHOW", "opened" if ok else "failed")
            if ok:
                return cap
            cap.release()
        except Exception:  # noqa: BLE001
            log.exception("camera %d open", i)
    return None


def list_cameras(max_index=6):
    found = {}
    for i in range(max_index):
        cap = _open(i)
        if cap is not None:
            found[str(i)] = f"Camera {i + 1}"
            cap.release()
    log.info("camera list: %s", found)
    if not found:  # none could be opened (often: another app such as OBS is using it) - still offer the slots
        found = {str(i): f"Camera {i + 1} (not detected - close OBS/other apps using it)" for i in range(3)}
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
        cap = _open(self.index)
        if cap is None:
            raise ConnectionError("can't open the camera. Close OBS or any other app using it, or pick another camera")
        try:
            w, h = SIZES.get(self.settings.cam_resolution, (1280, 720))
            msmf = cap.getBackendName() == "MSMF"
            log.info("camera %d backend %s, setting %dx%d", self.index, cap.getBackendName(), w, h)
            mjpg = cv2.VideoWriter_fourcc(*"MJPG")
            if not msmf:  # Media Foundation picks the compressed format itself; setting it there can hang
                cap.set(cv2.CAP_PROP_FOURCC, mjpg)
            cap.set(cv2.CAP_PROP_FRAME_WIDTH, w)
            cap.set(cv2.CAP_PROP_FRAME_HEIGHT, h)
            if not msmf:
                cap.set(cv2.CAP_PROP_FPS, int(self.settings.cam_fps))
                cap.set(cv2.CAP_PROP_FOURCC, mjpg)
            fcc = int(cap.get(cv2.CAP_PROP_FOURCC))
            log.info("camera %d settings: %sx%s fps=%s", self.index, cap.get(3), cap.get(4), cap.get(cv2.CAP_PROP_FPS))
            fmt = "".join(chr((fcc >> 8 * k) & 0xFF) for k in range(4)).strip("\x00 ") or ""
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
                v = self.fps.value
                hint = "  - slow: add more light, or pick 720p / 30 fps" if 0 < v < 20 else ""
                self.status = f"Camera {self.index + 1}  {frame.shape[1]}x{frame.shape[0]} {fmt}  {v:.0f} fps{hint}"
        finally:
            cap.release()
            log.info("webcam %d closed", self.index)
