"""MRC+ for Windows: core state + a small local web server for the UI (shown in an Edge app window).
The composited picture for OBS is shown in a separate OpenCV window, "MRC+ Output"."""
import json
import logging
import os
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import cv2
import numpy as np

from . import compositor
from .calib_session import CalibrationSession
from .headset import HeadsetManager
from .phone import PhoneReceiver
from .quest import MRCPlusStreamReceiver
from .segment import Segmenter, available_devices
from .audio import GameAudio, output_devices
from .webcam import WebcamReceiver, list_cameras
from .updater import Updater
from .settings import DIR, Settings

OUTPUT_WINDOW = "MRC+ Output"
PORT = 28750
WEB = os.path.join(os.path.dirname(__file__), "web")
log = logging.getLogger("mrcplus")


class Renderer(threading.Thread):
    """Composites the latest frames and shows them in the output window (captured by OBS)."""

    def __init__(self, core):
        super().__init__(name="Renderer", daemon=True)
        self.core = core
        self.running = True
        self.fps = 0.0
        self.error = ""
        self.last = None
        self._last_key = None

    def run(self):
        cv2.namedWindow(OUTPUT_WINDOW, cv2.WINDOW_NORMAL)
        cv2.resizeWindow(OUTPUT_WINDOW, 960, 540)
        frames, t0 = 0, time.monotonic()
        while self.running:
            s = self.core.settings
            try:
                quest, phone = self.core.quest, self.core.phone
                delay = s.delay_ms / 1000.0
                game = quest.buffer.get(max(0.0, -delay)) if quest else None
                cam = phone.buffer.get(max(0.0, delay)) if phone and s.cam_visible else None
                if cam is not None and cam[1] is None:  # plain video from the phone
                    seg_mask = self.core.segmenter.masks.get(max(0.0, delay))  # same delay as the camera
                    if s.bg_mode == "pc" and seg_mask is not None and not self.core.calibrating:
                        cam = (cam[0], seg_mask)
                if quest:
                    quest.buffer.max_age = max(0.0, -delay) + 0.3
                if phone:
                    phone.buffer.max_age = max(0.0, delay) + 0.3
                key = (id(game), id(cam[0]) if cam is not None else None, id(cam[1]) if cam is not None else None, s.cam_zoom, s.cam_x, s.cam_y, s.cam_mirror, s.game_flip, s.cam_visible, s.out_size)
                if key != self._last_key:
                    self._last_key = key
                    img = compositor.fit_cover(compositor.compose(game, cam, s), s.out_wh)
                    cv2.imshow(OUTPUT_WINDOW, img)
                    self.last = img
                    frames += 1
                self.error = ""
            except Exception as e:  # noqa: BLE001
                if self.error != str(e):
                    log.exception("render")
                self.error = str(e)
            cv2.waitKey(1)
            now = time.monotonic()
            if now - t0 >= 1:
                self.fps, frames, t0 = frames / (now - t0), 0, now
            time.sleep(0.002)
        cv2.destroyAllWindows()


class Core:
    def __init__(self):
        self.settings = Settings.load()
        self.quest = None
        self.phone = None
        self.calibrating = False
        self.devices = available_devices()
        self.headset = HeadsetManager(self.settings)
        self.updater = Updater()
        self.audio = GameAudio(self.settings)
        self.audio_devices = output_devices()
        self.cameras = {}
        threading.Thread(target=self._refresh_cameras, daemon=True).start()
        self.segmenter = Segmenter(self)
        self.segmenter.start()
        self.calib = CalibrationSession(self)
        self.renderer = Renderer(self)
        self.renderer.start()

    # ----- connections -----
    def connect_quest(self):
        self.disconnect_quest()
        ip = self.headset.ip or self.settings.quest_ip
        if not ip:
            raise ValueError("Headset not found yet. Do Headset setup first.")
        self.settings.quest_ip = ip
        self.settings.save()
        stream_ip = ip
        try:
            serial = self.headset.target_serial()
            if serial:
                self.headset.run("forward", "tcp:28800", "tcp:28800")
                stream_ip = "127.0.0.1"
        except Exception as e:  # noqa: BLE001
            log.info("MRC+ adb forward unavailable, using headset IP: %s", e)
        self.quest = MRCPlusStreamReceiver(stream_ip, port=28800, audio=self.audio,
                                           delay_fn=lambda: self.settings.delay_ms,
                                           activation_ip=ip)
        self.quest.start()
        quest = self.quest

        def send_initial_adjust():
            for _ in range(20):
                if quest.connected:
                    try:
                        self.push_mrc_adjust()
                    except Exception:  # noqa: BLE001
                        pass
                    return
                time.sleep(0.25)

        threading.Thread(target=send_initial_adjust, name="MRCAdjust", daemon=True).start()

    def disconnect_quest(self):
        if self.quest:
            self.quest.stop()
            self.quest = None
        self.audio.stop()

    def connect_phone(self, mode, ip=""):
        self.disconnect_phone()
        self.settings.phone_mode, self.settings.phone_ip = mode, ip.strip()
        self.settings.save()
        if mode == "webcam":
            self.settings.webcam_index = str(ip or self.settings.webcam_index or "0")
            self.settings.phone_ip = ""
            self.settings.save()
            self.phone = WebcamReceiver(self.settings.webcam_index, self.settings)
            self.phone.start()
            return
        self.phone = PhoneReceiver(mode, self.settings.phone_ip, self.phone_settings)
        self.phone.start()

    def disconnect_phone(self):
        if self.phone:
            self.phone.stop()
            self.phone = None

    def _refresh_cameras(self):
        log.info("looking for cameras (opencv %s)", __import__("cv2").__version__)
        try:
            busy = self.phone.index if isinstance(self.phone, WebcamReceiver) else None
            found = list_cameras()
            if busy is not None:
                found = {k: v for k, v in found.items() if "not detected" not in v} or found
                found[str(busy)] = f"Camera {busy + 1}"
            self.cameras = dict(sorted(found.items()))
        except Exception:  # noqa: BLE001
            log.exception("list cameras")

    def phone_settings(self):
        s = self.settings
        return {"removeOnPhone": s.bg_mode == "phone" and not self.calibrating, "quality": s.phone_quality,
                "resolution": s.cam_resolution, "fps": int(s.cam_fps), "bitrateMbps": float(s.cam_bitrate),
                "flip": bool(s.cam_flip), "lens": s.cam_lens}

    def push_phone_settings(self):
        if self.phone:
            self.phone.send_settings(self.phone_settings())

    def push_mrc_adjust(self):
        if self.quest and hasattr(self.quest, "send_adjust"):
            s = self.settings
            self.quest.send_adjust(s.mrc_x, s.mrc_y, s.mrc_z, s.mrc_yaw, s.mrc_pitch,
                                   s.mrc_roll, s.mrc_fov, s.mrc_model)

    def set_calibrating(self, on):
        """Background removal (phone and PC) is paused while calibrating."""
        if self.calibrating != on:
            self.calibrating = on
            self.push_phone_settings()

    def camera_frame(self):
        cam = self.phone.buffer.get(0) if self.phone else None
        return cam[0] if cam is not None else None

    def phone_info(self):
        return dict(self.phone.info) if self.phone else {}

    # ----- UI state / actions -----
    def state(self):
        def rx(r):
            if not r:
                return {"on": False, "status": "Not connected", "ok": False, "connected": False}
            return {"on": True, "status": r.status, "ok": bool(r.connected and r.buffer.get(0) is not None), "connected": r.connected}  # ok = sending pictures
        s = self.settings
        return {
            "quest": rx(self.quest), "phone": rx(self.phone),
            "settings": {"quest_ip": self.headset.ip or s.quest_ip, "phone_mode": s.phone_mode, "phone_ip": s.phone_ip,
                         "delay_ms": s.delay_ms, "cam_zoom": s.cam_zoom, "cam_x": s.cam_x, "cam_y": s.cam_y,
                         "mrc_x": s.mrc_x, "mrc_y": s.mrc_y, "mrc_z": s.mrc_z,
                         "mrc_yaw": s.mrc_yaw, "mrc_pitch": s.mrc_pitch, "mrc_roll": s.mrc_roll,
                         "mrc_fov": s.mrc_fov, "mrc_model": s.mrc_model,
                         "cam_mirror": s.cam_mirror, "out_size": s.out_size, "game_flip": s.game_flip,
                         "webcam_index": s.webcam_index, "cameras": self.cameras},
            "update": self.updater.state(),
            "audio": {"on": s.game_audio, "device": s.audio_device, "volume": s.audio_volume,
                      "devices": self.audio_devices, "status": self.audio.status if s.game_audio else "Off",
                      "underruns": self.audio.underruns, "buffer_ms": self.audio.target_ms},
            "render": {"fps": round(self.renderer.fps), "error": self.renderer.error},
            "camera": {"cam_resolution": s.cam_resolution, "cam_fps": s.cam_fps, "cam_bitrate": s.cam_bitrate,
                       "cam_flip": s.cam_flip, "cam_lens": s.cam_lens, "cam_visible": s.cam_visible, "bg_mode": s.bg_mode, "phone_quality": s.phone_quality,
                       "pc_model": s.pc_model, "pc_device": s.pc_device, "devices": self.devices,
                       "pc_status": self.segmenter.status, "calibrating": self.calibrating,
                       "stream": self.phone_info()},
            "headset": dict(self.headset.state(), connected=self.headset.target_serial() is not None),
            "calib": self.calib.state(),
            "logs_status": getattr(self, "logs_status", ""),
        }

    def _export_logs(self):
        from . import diagnostics
        try:
            path = diagnostics.export(self)
            self.logs_status = f"Saved to your Desktop: {os.path.basename(path)}. Send that zip file."
        except Exception as e:  # noqa: BLE001
            log.exception("saving support logs")
            self.logs_status = f"Couldn't save the logs: {e}"

    def action(self, name, a):
        s = self.settings
        if name == "export_logs":
            if not getattr(self, "logs_status", "").startswith("Saving"):
                self.logs_status = "Saving logs... (this takes up to a minute)"
                threading.Thread(target=self._export_logs, name="ExportLogs", daemon=True).start()
        elif name == "quest_connect":
            self.connect_quest()
        elif name == "quest_disconnect":
            self.disconnect_quest()
        elif name == "phone_connect":
            self.connect_phone(a.get("mode", "usb"), a.get("ip", ""))
        elif name == "phone_disconnect":
            self.disconnect_phone()
        elif name == "set":
            key, value = a["key"], a["value"]
            if key == "delay_ms":
                value = int(float(value))
            elif key in ("cam_zoom", "cam_x", "cam_y"):
                value = float(value)
            elif key in ("mrc_x", "mrc_y", "mrc_z"):
                value = max(-0.5, min(0.5, float(value)))
            elif key in ("mrc_yaw", "mrc_pitch", "mrc_roll"):
                value = max(-90.0, min(90.0, float(value)))
            elif key == "mrc_fov":
                value = max(0.3, min(2.5, float(value)))
            elif key == "mrc_model":
                value = bool(value)
            elif key in ("cam_mirror", "cam_flip", "game_flip", "cam_visible", "game_audio"):
                value = bool(value)
            elif key == "cam_fps":
                value = 60 if int(value) == 60 else 30
            elif key == "cam_bitrate":
                value = max(2.0, min(60.0, float(value)))
            elif key == "audio_volume":
                value = max(0.0, min(2.0, float(value)))
            elif key == "audio_device":
                value = str(value) if str(value) in self.audio_devices else ""
            elif key == "cam_lens":
                value = "0.5x" if value == "0.5x" else "1x"
            elif key == "cam_resolution":
                value = "1080p" if value == "1080p" else "720p"
            elif key == "bg_mode":
                value = value if value in ("phone", "pc", "off") else "phone"
            elif key == "phone_quality":
                value = "Fast" if value == "Fast" else "Balanced"
            elif key == "pc_model":
                value = "selfie" if value == "selfie" else "rvm"
            elif key == "pc_device":
                if value not in self.devices:
                    raise ValueError("that device isn't available on this PC")
            elif key not in ("out_size", "mrc_x", "mrc_y", "mrc_z", "mrc_yaw",
                             "mrc_pitch", "mrc_roll", "mrc_fov", "mrc_model"):
                raise ValueError(f"unknown setting {key}")
            setattr(s, key, value)
            s.save()
            if key in ("cam_resolution", "cam_fps", "cam_bitrate", "cam_flip", "cam_lens", "bg_mode", "phone_quality"):
                self.push_phone_settings()
            if key.startswith("mrc_"):
                self.push_mrc_adjust()
        elif name == "reset_camera":
            s.cam_zoom, s.cam_x, s.cam_y = 1.0, 0.0, 0.0
            s.save()
        elif name == "reset_mrc_camera":
            s.mrc_x, s.mrc_y, s.mrc_z = 0.0, 0.0, 0.0
            s.mrc_yaw, s.mrc_pitch, s.mrc_roll = 0.0, 0.0, 0.0
            s.mrc_fov, s.mrc_model = 1.0, True
            s.save()
            self.push_mrc_adjust()
        elif name == "save_mrc_calibration":
            if self.quest and hasattr(self.quest, "send_save_calibration"):
                self.quest.send_save_calibration()
        elif name == "headset_select":
            self.headset.select(a["serial"])
        elif name == "headset_recheck":
            self.headset.recheck()
        elif name == "headset_pause_for_mbf":
            self.headset.pause_for_mbf()
            webbrowser.open("https://mbf.bsquest.xyz")
        elif name == "headset_resume":
            self.headset.resume()
        elif name == "update_check":
            threading.Thread(target=self.updater.check, daemon=True).start()
        elif name == "update_install":
            self.updater.install()
        elif name == "list_cameras":
            threading.Thread(target=self._refresh_cameras, daemon=True).start()
        elif name == "calib_start":
            if self.camera_frame() is None:
                raise ValueError("Connect the phone camera first (Home)")
            if self.quest is None or not self.quest.is_alive():
                self.connect_quest()
            threading.Thread(target=self.calib.start, args=(a.get("mode", "manual"),), daemon=True).start()
        elif name == "calib_stop":
            self.calib.stop()
        elif name == "test_headset_overlay":  # support/testing: welcome, then "Calibration Complete" 4 s later
            def run():
                c = self.calib
                c._headset_overlay(self.quest, "begin", ("welcome",))
                time.sleep(4)
                c._headset_overlay(self.quest, "complete", ("done", "complete"))
            threading.Thread(target=run, name="OverlayTest", daemon=True).start()
        elif name == "calib_undo":
            self.calib.undo()
        elif name == "calib_restart":
            self.calib.restart_points()
        elif name == "calib_capture":
            self.calib.capture(a.get("slot"))
        elif name == "calib_align":
            self.calib.set_alignment(a.get("index"), a.get("center"), a.get("scale"))
        elif name == "calib_solve":
            self.calib.solve_and_save()
        elif name == "calib_save":
            threading.Thread(target=self.calib.save, daemon=True).start()
        elif name == "launch_beat_saber":
            self.calib.stop()
            self.headset.restart_beat_saber()
        else:
            raise ValueError(f"unknown action {name}")

    def shutdown(self):
        self.settings.save()
        self.calib.stop()
        for r in (self.quest, self.phone):
            if r:
                r.stop()
        self.renderer.running = False


# ---------------- web server ----------------

def _placeholder(text, size=(960, 540)):
    img = np.full((size[1], size[0], 3), (28, 22, 20), np.uint8)
    (tw, th), _ = cv2.getTextSize(text, cv2.FONT_HERSHEY_SIMPLEX, 0.9, 2)
    cv2.putText(img, text, ((size[0] - tw) // 2, (size[1] + th) // 2), cv2.FONT_HERSHEY_SIMPLEX, 0.9, (150, 150, 160), 2, cv2.LINE_AA)
    return img


CTYPES = {".html": "text/html; charset=utf-8", ".css": "text/css; charset=utf-8",
          ".js": "application/javascript; charset=utf-8", ".svg": "image/svg+xml", ".png": "image/png"}


def make_handler(core, heartbeat):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, code, body, ctype):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            path = self.path.split("?")[0]
            if path == "/api/state":
                heartbeat[0] = time.monotonic()
                self._send(200, json.dumps(core.state()).encode(), "application/json")
            elif path == "/api/ping":
                self._send(200, b"mrcplus", "text/plain")
            elif path.startswith("/api/calibration-snapshot/"):
                try:
                    index = int(path.rsplit("/", 1)[1])
                except ValueError:
                    index = -1
                snapshot = core.calib.snapshot(index)
                self._send(200 if snapshot else 404, snapshot or b"not found",
                           "image/jpeg" if snapshot else "text/plain")
            elif path.startswith("/stream/"):
                self._mjpeg(path.rsplit("/", 1)[1])
            else:
                name = "index.html" if path == "/" else path.lstrip("/")
                full = os.path.normpath(os.path.join(WEB, name))
                if not full.startswith(os.path.normpath(WEB)) or not os.path.isfile(full):
                    self._send(404, b"not found", "text/plain")
                    return
                with open(full, "rb") as f:
                    self._send(200, f.read(), CTYPES.get(os.path.splitext(full)[1], "application/octet-stream"))

        def do_POST(self):
            name = self.path.split("?")[0].rsplit("/", 1)[1]
            length = int(self.headers.get("Content-Length") or 0)
            args = json.loads(self.rfile.read(length) or b"{}")
            try:
                core.action(name, args)
                self._send(200, b'{"ok":true}', "application/json")
            except Exception as e:  # noqa: BLE001
                log.exception("action %s", name)
                self._send(400, json.dumps({"ok": False, "error": str(e)}).encode(), "application/json")

        def _mjpeg(self, which):
            self.send_response(200)
            self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            try:
                while True:
                    t = time.monotonic()
                    if which == "camera":
                        img = core.camera_frame()
                        img = core.calib.overlay(img.copy()) if img is not None else _placeholder("No camera yet. Connect the phone on the Home page.")
                        width = 1280
                    else:
                        img = core.renderer.last
                        img = img if img is not None else _placeholder("Waiting for video")
                        width = 960
                    h, w = img.shape[:2]
                    if w > width:
                        img = cv2.resize(img, (width, int(h * width / w)), interpolation=cv2.INTER_AREA)
                    _ok, jpg = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 80])
                    data = jpg.tobytes()
                    self.wfile.write(b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: "
                                     + str(len(data)).encode() + b"\r\n\r\n" + data + b"\r\n")
                    time.sleep(max(0.0, 1 / 24 - (time.monotonic() - t)))
            except OSError:
                pass
    return Handler


def _edge():
    for p in (os.path.expandvars(r"%ProgramFiles(x86)%\Microsoft\Edge\Application\msedge.exe"),
              os.path.expandvars(r"%ProgramFiles%\Microsoft\Edge\Application\msedge.exe")):
        if os.path.isfile(p):
            return p
    return shutil.which("msedge")


def open_ui(url):
    edge = _edge()
    if edge:
        subprocess.Popen([edge, f"--app={url}", f"--user-data-dir={os.path.join(DIR, 'ui-profile')}",
                          "--window-size=1320,880", "--no-first-run", "--no-default-browser-check"])
    else:
        webbrowser.open(url)


def main():
    os.makedirs(DIR, exist_ok=True)
    logging.basicConfig(filename=os.path.join(DIR, "log.txt"), level=logging.INFO,
                        format="%(asctime)s %(threadName)s %(levelname)s %(message)s")
    try:  # 1 ms timer resolution so short sleeps/waits are not rounded up to ~15 ms
        import ctypes
        ctypes.windll.winmm.timeBeginPeriod(1)
    except Exception:  # noqa: BLE001
        pass
    if sys.stderr:  # started with python.exe (console): also log there
        logging.getLogger().addHandler(logging.StreamHandler())
    # Windows (Hyper-V/WSL) can reserve port ranges that change on reboot, so fall back to other ports
    ports = [PORT, 18750, 38750, 48750, 8750]
    for p in ports:  # already running? just show its window
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{p}/api/ping", timeout=0.5) as r:
                if r.read() == b"mrcplus":
                    open_ui(f"http://127.0.0.1:{p}/")
                    return
        except OSError:
            pass

    log.info("MRC+ starting")
    core = Core()
    heartbeat = [time.monotonic() + 30]  # give the window time to open
    server = None
    for p in ports:
        try:
            server = ThreadingHTTPServer(("127.0.0.1", p), make_handler(core, heartbeat))
            break
        except OSError as e:
            log.warning("UI port %d unavailable (%s)", p, e)
    if server is None:
        raise SystemExit("MRC+: no usable UI port")
    url = f"http://127.0.0.1:{server.server_address[1]}/"
    log.info("UI at %s", url)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, name="Web", daemon=True).start()
    open_ui(url)
    while time.monotonic() - heartbeat[0] < 15:  # quit once the UI window has been closed for a while
        time.sleep(1)
    log.info("UI closed, shutting down")
    core.shutdown()
    server.shutdown()
    time.sleep(0.5)
    os._exit(0)
