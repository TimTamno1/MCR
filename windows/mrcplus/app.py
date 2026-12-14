import logging
import os
import threading
import time
import tkinter as tk
from tkinter import ttk

import cv2

from . import compositor
from .calib_ui import CalibrationWindow
from .phone import PhoneReceiver
from .quest import QuestReceiver
from .settings import DIR, Settings

OUTPUT_WINDOW = "MRC+ Output"
log = logging.getLogger("mrcplus")


class Renderer(threading.Thread):
    """Composites the latest frames and shows them in the output window (captured by OBS)."""

    def __init__(self, app):
        super().__init__(name="Renderer", daemon=True)
        self.app = app
        self.running = True
        self.fps = 0.0
        self.error = ""
        self._last_key = None

    def run(self):
        cv2.namedWindow(OUTPUT_WINDOW, cv2.WINDOW_NORMAL)
        cv2.resizeWindow(OUTPUT_WINDOW, 960, 540)
        frames, t0 = 0, time.monotonic()
        while self.running:
            start = time.monotonic()
            s = self.app.settings
            try:
                quest, phone = self.app.quest, self.app.phone
                delay = s.delay_ms / 1000.0
                game = quest.buffer.get(max(0.0, -delay)) if quest else None
                cam = phone.buffer.get(max(0.0, delay)) if phone else None
                if quest:
                    quest.buffer.max_age = max(0.0, -delay) + 0.3
                if phone:
                    phone.buffer.max_age = max(0.0, delay) + 0.3
                key = (id(game), id(cam), s.cam_zoom, s.cam_x, s.cam_y, s.cam_mirror, s.out_size)
                if key != self._last_key:  # only redraw when something changed
                    self._last_key = key
                    img = compositor.compose(game, cam, s)
                    img = compositor.fit_cover(img, s.out_wh)
                    cv2.imshow(OUTPUT_WINDOW, img)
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
            time.sleep(0.002)  # new frames are picked up within ~2 ms
        cv2.destroyAllWindows()


class App:
    def __init__(self):
        self.settings = Settings.load()
        self.quest = None
        self.phone = None
        self.calib_window = None

        self.root = tk.Tk()
        self.root.title("MRC+")
        self.root.resizable(False, False)
        self.root.protocol("WM_DELETE_WINDOW", self.close)
        self._build()

        self.renderer = Renderer(self)
        self.renderer.start()
        self.root.after(300, self._poll)

    # ---------- UI ----------
    def _build(self):
        s = self.settings
        pad = {"padx": 8, "pady": 4}
        main = ttk.Frame(self.root, padding=10)
        main.grid(sticky="nsew")

        q = ttk.LabelFrame(main, text="Quest (game)", padding=8)
        q.grid(row=0, column=0, sticky="ew", **pad)
        ttk.Label(q, text="Headset IP").grid(row=0, column=0, sticky="w")
        self.quest_ip = tk.StringVar(value=s.quest_ip)
        ttk.Entry(q, textvariable=self.quest_ip, width=18).grid(row=0, column=1, sticky="w", padx=6)
        self.quest_btn = ttk.Button(q, text="Connect", command=self.toggle_quest)
        self.quest_btn.grid(row=0, column=2)
        self.quest_status = ttk.Label(q, text="Not connected", width=60, foreground="#888")
        self.quest_status.grid(row=1, column=0, columnspan=3, sticky="w", pady=(6, 0))

        p = ttk.LabelFrame(main, text="Phone (camera)", padding=8)
        p.grid(row=1, column=0, sticky="ew", **pad)
        self.phone_mode = tk.StringVar(value=s.phone_mode)
        ttk.Radiobutton(p, text="USB cable", value="usb", variable=self.phone_mode).grid(row=0, column=0, sticky="w")
        ttk.Radiobutton(p, text="Wi-Fi  IP:", value="wifi", variable=self.phone_mode).grid(row=0, column=1, sticky="w")
        self.phone_ip = tk.StringVar(value=s.phone_ip)
        ttk.Entry(p, textvariable=self.phone_ip, width=16).grid(row=0, column=2, sticky="w", padx=6)
        self.phone_btn = ttk.Button(p, text="Connect", command=self.toggle_phone)
        self.phone_btn.grid(row=0, column=3)
        self.phone_status = ttk.Label(p, text="Not connected", width=60, foreground="#888")
        self.phone_status.grid(row=1, column=0, columnspan=4, sticky="w", pady=(6, 0))

        c = ttk.LabelFrame(main, text="Camera", padding=8)
        c.grid(row=2, column=0, sticky="ew", **pad)
        self.vars = {}
        self._slider(c, 0, "Delay (ms)", "delay_ms", -500, 1000, 10,
                     "+ = delay the camera, - = delay the game")
        self._slider(c, 1, "Zoom", "cam_zoom", 0.5, 2.5, 0.01)
        self._slider(c, 2, "Move left/right", "cam_x", -0.5, 0.5, 0.005)
        self._slider(c, 3, "Move up/down", "cam_y", -0.5, 0.5, 0.005)
        self.mirror = tk.BooleanVar(value=s.cam_mirror)
        ttk.Checkbutton(c, text="Mirror camera", variable=self.mirror, command=self._changed).grid(row=4, column=0, sticky="w")
        ttk.Button(c, text="Reset position", command=self._reset_cam).grid(row=4, column=2, sticky="e")
        ttk.Button(c, text="Calibrate camera...", command=self.open_calibration).grid(row=5, column=0, columnspan=4, sticky="ew", pady=(8, 0))

        o = ttk.LabelFrame(main, text="Output", padding=8)
        o.grid(row=3, column=0, sticky="ew", **pad)
        ttk.Label(o, text="Size").grid(row=0, column=0, sticky="w")
        self.out_size = tk.StringVar(value=s.out_size)
        box = ttk.Combobox(o, textvariable=self.out_size, values=["1920x1080", "1280x720", "2560x1440"], width=12, state="readonly")
        box.grid(row=0, column=1, sticky="w", padx=6)
        box.bind("<<ComboboxSelected>>", lambda _e: self._changed())
        self.render_status = ttk.Label(o, text="", foreground="#888")
        self.render_status.grid(row=0, column=2, sticky="w", padx=10)
        ttk.Label(o, foreground="#666", justify="left", text=(
            'In OBS: Sources > + > Window Capture > window "[python] MRC+ Output".\n'
            "Make the output window big (or full screen) for the best quality.")).grid(row=1, column=0, columnspan=3, sticky="w", pady=(6, 0))

    def _slider(self, parent, row, label, key, lo, hi, step, hint=None):
        ttk.Label(parent, text=label).grid(row=row, column=0, sticky="w")
        var = tk.DoubleVar(value=getattr(self.settings, key))
        value_label = ttk.Label(parent, width=7)
        value_label.grid(row=row, column=2, sticky="e")

        def on_move(_v=None):
            v = round(round(var.get() / step) * step, 4)
            if key == "delay_ms":
                v = int(v)
            value_label.config(text=str(v))
            setattr(self.settings, key, v)
            self._save_soon()

        ttk.Scale(parent, from_=lo, to=hi, variable=var, length=300, command=on_move).grid(row=row, column=1, padx=6, pady=2)
        on_move()
        self.vars[key] = var
        if hint:
            ttk.Label(parent, text=hint, foreground="#666").grid(row=row, column=3, sticky="w")

    def _reset_cam(self):
        for key, v in (("cam_zoom", 1.0), ("cam_x", 0.0), ("cam_y", 0.0)):
            self.vars[key].set(v)
            setattr(self.settings, key, v)
        self._save_soon()

    def refresh_camera_controls(self):
        for key in ("cam_zoom", "cam_x", "cam_y"):
            self.vars[key].set(getattr(self.settings, key))
        self.mirror.set(self.settings.cam_mirror)

    def open_calibration(self):
        if self.calib_window:
            self.calib_window.lift()
            return
        if self.quest:  # the game and the calibration app can't both be open on the headset
            self.toggle_quest()
        self.calib_window = CalibrationWindow(self)

    def _changed(self):
        self.settings.cam_mirror = bool(self.mirror.get())
        self.settings.out_size = self.out_size.get()
        self._save_soon()

    _save_job = None

    def _save_soon(self):
        if self._save_job:
            self.root.after_cancel(self._save_job)
        self._save_job = self.root.after(500, self.settings.save)

    # ---------- connections ----------
    def toggle_quest(self):
        if self.quest:
            self.quest.stop()
            self.quest = None
            self.quest_btn.config(text="Connect")
            return
        self.settings.quest_ip = self.quest_ip.get().strip()
        self.settings.save()
        self.quest = QuestReceiver(self.settings.quest_ip)
        self.quest.start()
        self.quest_btn.config(text="Disconnect")

    def toggle_phone(self):
        if self.phone:
            self.phone.stop()
            self.phone = None
            self.phone_btn.config(text="Connect")
            return
        self.settings.phone_mode = self.phone_mode.get()
        self.settings.phone_ip = self.phone_ip.get().strip()
        self.settings.save()
        self.phone = PhoneReceiver(self.settings.phone_mode, self.settings.phone_ip)
        self.phone.start()
        self.phone_btn.config(text="Disconnect")

    def _poll(self):
        for rx, label in ((self.quest, self.quest_status), (self.phone, self.phone_status)):
            if rx is None:
                label.config(text="Not connected", foreground="#888")
            else:
                ok = rx.status.startswith("Receiving")
                label.config(text=rx.status, foreground="#2a2" if ok else ("#c80" if rx.connected else "#c33"))
        r = self.renderer
        self.render_status.config(text=f"output {r.fps:.0f} fps" + (f"  ERROR: {r.error}" if r.error else ""))
        self.root.after(500, self._poll)

    def close(self):
        self.settings.save()
        for rx in (self.quest, self.phone):
            if rx:
                rx.stop()
        self.renderer.running = False
        self.renderer.join(timeout=2)
        self.root.destroy()

    def run(self):
        self.root.mainloop()


def main():
    os.makedirs(DIR, exist_ok=True)
    try:  # 1 ms timer resolution so short sleeps/waits are not rounded up to ~15 ms
        import ctypes
        ctypes.windll.winmm.timeBeginPeriod(1)
    except Exception:  # noqa: BLE001
        pass
    logging.basicConfig(filename=os.path.join(DIR, "log.txt"), level=logging.INFO,
                        format="%(asctime)s %(threadName)s %(levelname)s %(message)s")
    log.info("MRC+ starting")
    App().run()
