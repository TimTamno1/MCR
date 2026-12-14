"""Calibration window: point the right controller at spots around you, click it in the picture, save."""
import base64
import os
import queue
import threading
import time
import tkinter as tk
from tkinter import ttk

import cv2
import numpy as np

from . import calibration as cal
from .common import log
from .settings import DIR

VIEW_W, VIEW_H = 960, 540


class CalibrationWindow(tk.Toplevel):
    def __init__(self, app):
        super().__init__(app.root)
        self.app = app
        self.title("MRC+ Camera calibration")
        self.resizable(False, False)
        self.protocol("WM_DELETE_WINDOW", self.close)

        self.client = None
        self.points3d, self.points2d = [], []
        self.frozen = None          # (image, pose) waiting for a click
        self.solution = None
        self.last_raw = None
        self.frame_size = None      # (w, h) of the camera frames
        self._photo = None
        self._closing = False
        self._busy = queue.Queue()
        self._msg = ("", 0.0)  # temporary hint and when it expires

        self._build()
        self.after(50, self._tick)

    # ---------------- UI ----------------
    def _build(self):
        left = ttk.Frame(self, padding=8)
        left.grid(row=0, column=0, sticky="n")
        self.canvas = tk.Canvas(left, width=VIEW_W, height=VIEW_H, bg="#111", highlightthickness=0, cursor="crosshair")
        self.canvas.grid(row=0, column=0)
        self.canvas.bind("<Button-1>", self._on_click)
        self.hint = ttk.Label(left, text="", font=("Segoe UI", 12, "bold"), wraplength=VIEW_W)
        self.hint.grid(row=1, column=0, sticky="w", pady=(8, 0))

        right = ttk.Frame(self, padding=8)
        right.grid(row=0, column=1, sticky="n")

        step1 = ttk.LabelFrame(right, text="1. Headset", padding=8)
        step1.grid(row=0, column=0, sticky="ew", pady=4)
        ttk.Label(step1, wraplength=300, justify="left", text=(
            "Open the MrcCameraCalibration app on the headset (App Library > Unknown Sources), "
            "or let MRC+ open it over wireless adb.")).grid(row=0, column=0, columnspan=2, sticky="w")
        ttk.Button(step1, text="Open it on the headset", command=self._open_app).grid(row=1, column=0, sticky="w", pady=4)
        ttk.Button(step1, text="Connect", command=self._connect).grid(row=1, column=1, sticky="e", pady=4)
        self.conn_label = ttk.Label(step1, text="Not connected", foreground="#c33", wraplength=300)
        self.conn_label.grid(row=2, column=0, columnspan=2, sticky="w")

        step2 = ttk.LabelFrame(right, text="2. Add points (6-10)", padding=8)
        step2.grid(row=1, column=0, sticky="ew", pady=4)
        ttk.Label(step2, wraplength=300, justify="left", text=(
            "Put the headset on. Hold the RIGHT controller where the phone can see it and press the TRIGGER. "
            "Then click the front of the controller (by the trigger) in the frozen picture.\n\n"
            "Spread the points out: near and far, left and right, high and low. "
            "B button = undo last point.")).grid(row=0, column=0, columnspan=2, sticky="w")
        self.count_label = ttk.Label(step2, text="Points: 0")
        self.count_label.grid(row=1, column=0, sticky="w", pady=4)
        ttk.Button(step2, text="Undo last", command=self._undo).grid(row=1, column=1, sticky="e")
        ttk.Button(step2, text="Clear all", command=self._clear).grid(row=2, column=1, sticky="e")

        step3 = ttk.LabelFrame(right, text="3. Check and save", padding=8)
        step3.grid(row=2, column=0, sticky="ew", pady=4)
        self.result_label = ttk.Label(step3, text="Needs at least 6 points.", wraplength=300, justify="left")
        self.result_label.grid(row=0, column=0, columnspan=2, sticky="w")
        ttk.Label(step3, wraplength=300, justify="left", foreground="#666", text=(
            "When solved, yellow/cyan dots follow your controllers in the live picture. "
            "If they sit on the real controllers, it's good.")).grid(row=1, column=0, columnspan=2, sticky="w", pady=(4, 0))
        self.save_btn = ttk.Button(step3, text="Save to headset + Beat Saber", command=self._save, state="disabled")
        self.save_btn.grid(row=2, column=0, columnspan=2, sticky="ew", pady=(8, 0))
        self.save_label = ttk.Label(step3, text="", wraplength=300, justify="left")
        self.save_label.grid(row=3, column=0, columnspan=2, sticky="w", pady=(4, 0))

    # ---------------- headset ----------------
    def _open_app(self):
        ip = self.app.settings.quest_ip
        self.conn_label.config(text="Opening the calibration app on the headset...", foreground="#c80")

        def work():
            try:
                cal.open_calibration_app(ip)
                self._busy.put(("open_ok", None))
            except Exception as e:  # noqa: BLE001
                self._busy.put(("open_fail", str(e)))
        threading.Thread(target=work, daemon=True).start()

    def _connect(self):
        if self.client:
            self.client.stop()
        self.client = cal.QuestCalibrationClient(self.app.settings.quest_ip)
        self.client.start()

    # ---------------- points ----------------
    def _undo(self):
        if self.frozen:
            self.frozen = None
        elif self.points3d:
            self.points3d.pop()
            self.points2d.pop()
            self._resolve()

    def _clear(self):
        self.points3d.clear()
        self.points2d.clear()
        self.frozen = None
        self._resolve()

    def _on_trigger(self, pose):
        cam = self._current_camera()
        if cam is None:
            self._flash("No camera picture: connect the phone in the main MRC+ window first.")
            return
        if not pose or not pose.get("right_ok"):
            self._flash("The right controller isn't tracked. Keep it in view of the headset and try again.")
            return
        self.frozen = (cam.copy(), pose)

    def _on_click(self, event):
        if not self.frozen:
            return
        img, pose = self.frozen
        h, w = img.shape[:2]
        scale, ox, oy = self._view_transform(w, h)
        u, v = (event.x - ox) / scale, (event.y - oy) / scale
        if not (0 <= u < w and 0 <= v < h):
            return
        self.points3d.append(np.array(pose["right_hand_pos"]))
        self.points2d.append(np.array([u, v]))
        self.last_raw = (pose["raw_pos"], pose["raw_rot"])
        self.frame_size = (w, h)
        self.frozen = None
        self._resolve()

    def _resolve(self):
        self.count_label.config(text=f"Points: {len(self.points3d)}")
        self.solution = None
        if len(self.points3d) >= 6 and self.frame_size:
            hfov = (self.app.phone.info.get("hfov") if self.app.phone else None)
            self.solution = cal.solve(self.points3d, self.points2d, *self.frame_size, hfov_deg=hfov)
        if self.solution:
            s = self.solution
            pos, _ = cal.ovr_camera_pose(s)
            worst = int(np.argmax(s["residuals"])) + 1
            quality = "great" if s["err"] < 8 else "OK" if s["err"] < 20 else "poor: undo bad points or add more"
            self.result_label.config(text=(
                f"Solved. Error {s['err']:.1f} px ({quality}).\n"
                f"Camera at x {pos[0]:.2f}  y {pos[1]:.2f}  z {pos[2]:.2f} m, lens {s['hfov']:.1f}° wide.\n"
                f"Worst point: #{worst} ({s['residuals'].max():.0f} px)."))
            self.save_btn.config(state="normal")
        else:
            need = max(0, 6 - len(self.points3d))
            self.result_label.config(text=f"Needs {need} more point(s)." if need else "Could not solve. Add more spread-out points.")
            self.save_btn.config(state="disabled")

    # ---------------- save ----------------
    def _save(self):
        if not self.solution or not self.last_raw:
            return
        xml = cal.build_xml(self.solution, *self.last_raw)
        os.makedirs(DIR, exist_ok=True)
        path = os.path.join(DIR, "mrc.xml")
        with open(path, "w", encoding="utf-8") as f:
            f.write(xml)
        self.save_label.config(text="Saving...", foreground="#c80")
        ip = self.app.settings.quest_ip
        client = self.client

        def work():
            msgs = []
            try:
                if client and client.connected:
                    client.send_calibration(xml)
                    msgs.append("Sent to the calibration app.")
            except Exception as e:  # noqa: BLE001
                msgs.append(f"Calibration app: {e}")
            try:
                cal.push_to_beat_saber(ip, xml, path)
                msgs.append("Copied into Beat Saber.")
                ok = True
            except Exception as e:  # noqa: BLE001
                msgs.append(f"Couldn't copy into Beat Saber over adb ({e}). The calibration app copies it too.")
                ok = False
            self._busy.put(("saved", (ok, " ".join(msgs))))
        threading.Thread(target=work, daemon=True).start()

        # Calibrated camera maps 1:1 onto the game picture: reset manual adjustments.
        s = self.app.settings
        s.cam_zoom, s.cam_x, s.cam_y, s.cam_mirror = 1.0, 0.0, 0.0, False
        s.save()
        self.app.refresh_camera_controls()

    # ---------------- drawing ----------------
    def _flash(self, text, seconds=4.0):
        self._msg = (text, time.monotonic() + seconds)

    def _current_camera(self):
        phone = self.app.phone
        cam = phone.buffer.get(0) if phone else None
        return cam[0] if cam is not None else None

    def _view_transform(self, w, h):
        scale = min(VIEW_W / w, VIEW_H / h)
        return scale, (VIEW_W - w * scale) / 2, (VIEW_H - h * scale) / 2

    def _tick(self):
        if self._closing:
            return
        # events from the headset
        if self.client:
            try:
                while True:
                    kind, data = self.client.events.get_nowait()
                    if kind == "trigger":
                        self._on_trigger(data)
                    elif kind == "undo":
                        self._undo()
                    elif kind == "saved":
                        log.info("calibration app: operation complete %r", data)
            except queue.Empty:
                pass
            ok = self.client.connected
            pose = self.client.pose
            text = self.client.status
            if ok and pose:
                text += f"   (right controller {'tracked' if pose.get('right_ok') else 'NOT tracked'})"
            self.conn_label.config(text=text, foreground="#2a2" if ok else "#c33")
        try:
            while True:
                kind, data = self._busy.get_nowait()
                if kind == "open_ok":
                    self.conn_label.config(text="Calibration app opened. Connecting...", foreground="#c80")
                    self.after(3000, self._connect)
                elif kind == "open_fail":
                    self.conn_label.config(text=f"Couldn't open it over adb ({data}). Open it in the headset, then Connect.", foreground="#c33")
                elif kind == "saved":
                    ok, msg = data
                    self.save_label.config(text=msg + ("\nRestart Beat Saber to use it." if ok else ""),
                                           foreground="#2a2" if ok else "#c80")
        except queue.Empty:
            pass

        self._draw()
        self.after(66, self._tick)

    def _draw(self):
        if self.frozen:
            img = self.frozen[0].copy()
            self.hint.config(text="Click the front of the controller (by the trigger) in this picture.   (Undo = cancel)")
        else:
            img = self._current_camera()
            if img is None:
                self.canvas.delete("all")
                self.canvas.create_text(VIEW_W // 2, VIEW_H // 2, fill="#aaa", font=("Segoe UI", 14),
                                        text="No camera. Connect the phone in the main MRC+ window.")
                return
            img = img.copy()
            text, until = self._msg
            if time.monotonic() > until:
                text = ("Press the TRIGGER with the right controller in view." if self.client and self.client.connected
                        else "Connect to the calibration app (step 1).")
            self.hint.config(text=text)
        h, w = img.shape[:2]
        # stored points: green = where you clicked, red = where the solution puts them
        for i, p2 in enumerate(self.points2d):
            cv2.circle(img, (int(p2[0]), int(p2[1])), 9, (0, 220, 0), 2)
            cv2.putText(img, str(i + 1), (int(p2[0]) + 10, int(p2[1]) - 10), cv2.FONT_HERSHEY_SIMPLEX, 0.7, (0, 220, 0), 2)
            if self.solution:
                q, _ = cal.project(self.solution, self.points3d[i])
                cv2.line(img, (int(p2[0]), int(p2[1])), (int(q[0]), int(q[1])), (0, 0, 255), 2)
        # live check: project the current controllers
        if self.solution and not self.frozen and self.client and self.client.pose:
            pose = self.client.pose
            for key, ok, color in (("right_hand_pos", "right_ok", (0, 255, 255)), ("left_hand_pos", "left_ok", (255, 255, 0))):
                if pose.get(ok):
                    q, depth = cal.project(self.solution, pose[key])
                    if depth > 0:
                        cv2.circle(img, (int(q[0]), int(q[1])), 14, color, 3)
        scale, ox, oy = self._view_transform(w, h)
        view = cv2.resize(img, (int(w * scale), int(h * scale)), interpolation=cv2.INTER_AREA)
        ok, png = cv2.imencode(".png", view)
        if not ok:
            return
        self._photo = tk.PhotoImage(data=base64.b64encode(png.tobytes()))
        self.canvas.delete("all")
        self.canvas.create_image(int(ox), int(oy), anchor="nw", image=self._photo)

    def close(self):
        self._closing = True
        if self.client:
            self.client.stop()
        self.destroy()
        self.app.calib_window = None
