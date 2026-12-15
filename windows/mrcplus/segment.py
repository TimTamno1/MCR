"""Background removal on the PC, for when the phone sends plain video.

Runs beside the video (like the phone does): each camera frame uses the latest finished mask.
Models: Robust Video Matting (full body, best) or MediaPipe selfie segmentation (fast).
Engines: OpenVINO (CPU, GPU) or OpenCV DNN (CPU, OpenCL GPU).
"""
import os
import threading
import time

import cv2
import numpy as np

from .common import TimedBuffer, log

MODELS_DIR = os.path.join(os.path.dirname(__file__), "assets", "models")
MODELS = {"rvm": "rvm_mobilenetv3_fp32.onnx", "selfie": "selfie_segmentation.onnx"}
DEVICES = {  # value -> label shown in the app
    "openvino:CPU": "CPU (OpenVINO)",
    "openvino:GPU": "GPU (OpenVINO)",
    "opencv:CPU": "CPU (OpenCV)",
    "opencv:OPENCL": "GPU (OpenCL)",
}
RVM_WIDTH = 640  # RVM runs on a 640-wide copy of the frame


def available_devices():
    out = {"opencv:CPU": DEVICES["opencv:CPU"]}
    try:
        import openvino as ov
        for d in ov.Core().available_devices:
            key = f"openvino:{d.split('.')[0]}"
            if key in DEVICES:
                out[key] = DEVICES[key]
    except Exception:  # noqa: BLE001
        pass
    if cv2.ocl.haveOpenCL():
        out["opencv:OPENCL"] = DEVICES["opencv:OPENCL"]
    return dict(sorted(out.items(), key=lambda kv: list(DEVICES).index(kv[0])))


class _Model:
    """One loaded model on one device. `run(bgr) -> mask uint8 (any size)`."""

    def __init__(self, model, device):
        self.model, self.device = model, device
        engine, dev = device.split(":")
        path = os.path.join(MODELS_DIR, MODELS[model])
        self.state = None
        if engine == "openvino":
            import openvino as ov
            core = ov.Core()
            self.compiled = core.compile_model(path, dev, {"PERFORMANCE_HINT": "LATENCY"})
            self.req = self.compiled.create_infer_request()
            self.engine = "ov"
        else:
            self.net = cv2.dnn.readNetFromONNX(path)
            self.net.setPreferableBackend(cv2.dnn.DNN_BACKEND_OPENCV)
            self.net.setPreferableTarget(cv2.dnn.DNN_TARGET_OPENCL if dev == "OPENCL" else cv2.dnn.DNN_TARGET_CPU)
            self.engine = "cv"

    def run(self, bgr):
        if self.model == "rvm":
            h, w = bgr.shape[:2]
            small = cv2.resize(bgr, (RVM_WIDTH, int(h * RVM_WIDTH / w) // 2 * 2), interpolation=cv2.INTER_AREA)
            src = cv2.cvtColor(small, cv2.COLOR_BGR2RGB).astype(np.float32).transpose(2, 0, 1)[None] / 255.0
            if self.state is None or self.state[0].shape[0] != 1:
                self.state = [np.zeros((1, 1, 1, 1), np.float32)] * 4
            ratio = np.array([0.5], np.float32)
            if self.engine == "ov":
                r = self.req.infer({"src": src, "r1i": self.state[0], "r2i": self.state[1], "r3i": self.state[2],
                                    "r4i": self.state[3], "downsample_ratio": ratio})
                self.state = [r[self.compiled.output(n)] for n in ("r1o", "r2o", "r3o", "r4o")]
                pha = r[self.compiled.output("pha")]
            else:
                self.net.setInput(src, "src")
                for i, k in enumerate(("r1i", "r2i", "r3i", "r4i")):
                    self.net.setInput(self.state[i], k)
                self.net.setInput(ratio, "downsample_ratio")
                outs = self.net.forward(["pha", "r1o", "r2o", "r3o", "r4o"])
                pha, self.state = outs[0], list(outs[1:])
            return np.clip(pha[0, 0] * 255.0, 0, 255).astype(np.uint8)
        # selfie segmentation: 256x256 RGB NHWC, 0..1 in, 0..1 person probability out
        x = cv2.cvtColor(cv2.resize(bgr, (256, 256), interpolation=cv2.INTER_AREA), cv2.COLOR_BGR2RGB)
        x = x.astype(np.float32)[None] / 255.0
        if self.engine == "ov":
            out = self.req.infer({0: x})[self.compiled.output(0)]
        else:
            self.net.setInput(x)
            out = self.net.forward()
        m = out.reshape(256, 256)
        return np.clip(m * 255.0, 0, 255).astype(np.uint8)


class Segmenter(threading.Thread):
    def __init__(self, core):
        super().__init__(name="Segmenter", daemon=True)
        self.core = core
        self.mask = None          # latest mask, uint8
        self.masks = TimedBuffer()  # masks stamped with their camera frame's time, so a delayed camera gets the matching mask
        self.fps = 0.0
        self.ms = 0.0
        self.status = "Off"
        self._model = None
        self._last_id = None

    def active(self):
        s = self.core.settings
        return s.bg_mode == "pc" and not self.core.calibrating and self.core.phone is not None

    def run(self):
        count, t0 = 0, time.monotonic()
        while True:
            if not self.active():
                self.mask, self._last_id = None, None
                self.masks.clear()
                self.status, self.fps = "Off", 0.0
                time.sleep(0.1)
                continue
            s = self.core.settings
            want = (s.pc_model, s.pc_device)
            if self._model is None or (self._model.model, self._model.device) != want:
                self.status = "Loading the model..."
                try:
                    self._model = _Model(*want)
                    self.status = "Running"
                except Exception as e:  # noqa: BLE001
                    log.exception("segmenter load")
                    self.status = f"Can't use {DEVICES.get(s.pc_device, s.pc_device)}: {str(e).splitlines()[0][:120]}"
                    self._model = None
                    time.sleep(2)
                    continue
            newest = self.core.phone.buffer.latest() if self.core.phone else None
            stamp, cam = newest if newest else (None, None)
            if cam is None or cam[1] is not None or id(cam) == self._last_id:  # nothing new, or the phone cut it out
                time.sleep(0.003)
                continue
            self._last_id = id(cam)
            t = time.perf_counter()
            try:
                self.mask = self._model.run(cam[0])
                self.masks.max_age = self.core.phone.buffer.max_age if self.core.phone else 0.5
                self.masks.push(self.mask, t=stamp)
            except Exception as e:  # noqa: BLE001
                log.exception("segmenter run")
                self.status = f"Error: {str(e).splitlines()[0][:120]}"
                self._model = None
                time.sleep(1)
                continue
            self.ms = (time.perf_counter() - t) * 1000
            count += 1
            now = time.monotonic()
            if now - t0 >= 1:
                self.fps, count, t0 = count / (now - t0), 0, now
                self.status = f"Running: {self.fps:.0f} fps, {self.ms:.0f} ms per frame"
