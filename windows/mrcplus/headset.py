"""Quest headset setup over adb: find it, get it authorised, switch on wireless adb,
check Beat Saber, install the MRC mod and the calibration app, copy the calibration in."""
import io
import json
import os
import re
import subprocess
import threading
import time
import urllib.request
import zipfile

from .common import log
from .settings import DIR

PT_DIR = os.path.join(DIR, "platform-tools")
ADB = os.path.join(PT_DIR, "adb.exe")
ASSETS = os.path.join(os.path.dirname(__file__), "assets")

BS = "com.beatgames.beatsaber"
BS_VERSION = "1.40.8_7379"
BS_FILES = f"/sdcard/Android/data/{BS}/files"
MODLOADER = f"/sdcard/ModData/{BS}/Modloader"
CAL_APP = "com.insbyte.MrcCameraCalibration"
CAL_APP_RELEASES = "https://api.github.com/repos/SoapyMan/MRCCameraCalibrationApp/releases/latest"
DEPS = [
    ("libbeatsaber-hook.so", "https://github.com/QuestPackageManager/beatsaber-hook/releases/download/v6.4.2/libbeatsaber-hook.so"),
    ("libpaper2_scotland2.so", "https://github.com/Fernthedev/paperlog/releases/download/v4.8.0/libpaper2_scotland2.so"),
]
NO_WINDOW = 0x08000000 if os.name == "nt" else 0


def _download(url, timeout=120):
    req = urllib.request.Request(url, headers={"User-Agent": "mrcplus"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def bundled_mod_md5():
    import hashlib
    with open(os.path.join(ASSETS, "libmrcfix.so"), "rb") as f:
        return hashlib.md5(f.read()).hexdigest()


def headset_mod_md5(serial):
    code, out = adb("shell", "md5sum", f"{MODLOADER}/mods/libmrcfix.so", serial=serial)
    parts = out.split()
    return parts[0].lower() if code == 0 and parts and len(parts[0]) == 32 else None


def adb(*args, serial=None, timeout=60):
    cmd = [ADB] + (["-s", serial] if serial else []) + list(args)
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, creationflags=NO_WINDOW,
                           encoding="utf-8", errors="replace")
    except subprocess.TimeoutExpired:
        return 1, "timed out"
    return r.returncode, (r.stdout or "") + (r.stderr or "")


class HeadsetManager:
    """Runs in the background; the UI reads `state()` and calls the action methods."""

    def __init__(self, settings):
        self.settings = settings
        self.lock = threading.Lock()
        self.phase = "starting"     # starting | no_adb | waiting | authorize | preparing | ready | paused
        self.devices = []           # [{serial, state, model, wifi}]
        self.selected = None        # USB serial the user picked
        self.ip = settings.quest_ip or None
        self.checks = []            # [{key, label, status: ok|warn|fail|run, detail}]
        self.prepared_also = None   # the wireless serial of the headset that was prepared over USB
        self.message = ""
        self.prepared_for = None
        self.paused = False
        self._wake = threading.Event()
        self._last_connect = 0.0
        threading.Thread(target=self._loop, name="Headset", daemon=True).start()

    # ---------- state for the UI ----------
    def state(self):
        with self.lock:
            sel = next((d for d in self.devices if d["serial"] in (self.selected, self.wireless_serial())), None)
            return {"phase": self.phase, "devices": list(self.devices), "selected": self.selected,
                    "model": sel["model"] if sel else None,
                    "ip": self.ip, "checks": [dict(c) for c in self.checks], "message": self.message,
                    "wireless": self.wireless_serial() is not None}

    def controller_kind(self):
        """Which controllers the connected headset uses: "touch" (Quest 2, with ring) or "touchplus" (3, 3S, Pro)."""
        serial = self.target_serial()
        d = next((d for d in self.devices if d["serial"] == serial), None)
        if not d:
            return None
        name = (d.get("model", "") + " " + d.get("product", "")).lower()
        if "quest 2" in name or "hollywood" in name:
            return "touch"
        return "touchplus"

    def wireless_serial(self):
        for d in self.devices:
            if d["wifi"] and d["state"] == "device":
                return d["serial"]
        return None

    def target_serial(self):
        """Best serial to talk to: the picked USB device if it's there, else wireless."""
        for d in self.devices:
            if d["serial"] == self.selected and d["state"] == "device":
                return d["serial"]
        return self.wireless_serial()

    # ---------- actions ----------
    def select(self, serial):
        with self.lock:
            self.selected = serial
            self.prepared_for = None
        self._wake.set()

    def recheck(self):
        with self.lock:
            self.prepared_for = None
            self.checks = []
        self._wake.set()

    def pause_for_mbf(self):
        """ModsBeforeFriday (in the browser) can't reach the headset while adb runs here."""
        with self.lock:
            self.paused = True
            self.phase = "paused"
        adb("kill-server", timeout=15)

    def resume(self):
        with self.lock:
            self.paused = False
            self.prepared_for = None
        self._wake.set()

    # ---------- background loop ----------
    def _set_check(self, key, label, status, detail=""):
        with self.lock:
            for c in self.checks:
                if c["key"] == key:
                    c.update(label=label, status=status, detail=detail)
                    return
            self.checks.append({"key": key, "label": label, "status": status, "detail": detail})

    def _loop(self):
        while True:
            try:
                self._step()
            except Exception as e:  # noqa: BLE001
                log.exception("headset loop")
                with self.lock:
                    self.message = f"Error: {e}"
            self._wake.wait(1.0)
            self._wake.clear()

    def _ensure_adb(self):
        if os.path.isfile(ADB):
            return True
        with self.lock:
            self.phase = "no_adb"
            self.message = "Downloading Android tools (adb) from Google..."
        data = _download("https://dl.google.com/android/repository/platform-tools-latest-windows.zip")
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            for name in z.namelist():
                if name.startswith("platform-tools/"):
                    z.extract(name, DIR)
        return os.path.isfile(ADB)

    def _list_devices(self):
        code, out = adb("devices", "-l", timeout=15)
        found = []
        for line in out.splitlines()[1:]:
            parts = line.split()
            if len(parts) < 2 or parts[0].startswith("*"):
                continue
            serial, state = parts[0], parts[1]
            model = next((p.split(":", 1)[1] for p in parts[2:] if p.startswith("model:")), "")
            product = next((p.split(":", 1)[1] for p in parts[2:] if p.startswith("product:")), "")
            found.append({"serial": serial, "state": state, "model": model.replace("_", " ") or "Quest", "product": product,
                          "wifi": bool(re.match(r"^\d+\.\d+\.\d+\.\d+:\d+$", serial))})
        return found

    def _step(self):
        if self.paused:
            return
        if not self._ensure_adb():
            return
        devices = self._list_devices()
        # keep the wireless link alive once we know the IP (not too often: it blocks when the headset is off)
        if (self.ip and not any(d["wifi"] and d["state"] == "device" for d in devices)
                and time.monotonic() - self._last_connect > 8):
            self._last_connect = time.monotonic()
            adb("connect", f"{self.ip}:5555", timeout=4)
            devices = self._list_devices()
        usb = [d for d in devices if not d["wifi"]]
        with self.lock:
            self.message = ""
            self.devices = devices
            if self.selected is None and len(usb) == 1:
                self.selected = usb[0]["serial"]
            sel = next((d for d in devices if d["serial"] == self.selected), None)
            wireless_ok = self.wireless_serial() is not None
            if sel is None or sel["state"] != "device" and wireless_ok:
                if not wireless_ok:
                    self.phase = "waiting"
                    return
                # no cable, but reachable over Wi-Fi: run (or re-run) the checks over Wi-Fi
                wserial = self.wireless_serial()
                if self.prepared_for is not None and wserial in (self.prepared_for, self.prepared_also):
                    self.phase = "ready"
                    return
                self.phase = "preparing"
                self.checks = []
                target = wserial
            else:
                target = None
        if target:
            self._prepare(target)
            return
        with self.lock:
            if sel["state"] == "unauthorized":
                self.phase = "authorize"
                return
            if sel["state"] != "device":
                self.phase = "waiting"
                return
            if self.prepared_for == self.selected:
                self.phase = "ready"
                return
            self.phase = "preparing"
            self.checks = []
        self._prepare(self.selected)

    def _prepare(self, serial):
        S = self._set_check
        if re.match(r"^\d+\.\d+\.\d+\.\d+:\d+$", serial):  # already wireless
            with self.lock:
                self.ip = serial.split(":")[0]
            S("wifi", "Wireless connection", "ok", self.ip)
            self._prepare_rest(serial)
            return
        # wireless adb
        S("wifi", "Wireless connection", "run")
        code, out = adb("shell", "ip", "-f", "inet", "addr", "show", "wlan0", serial=serial)
        m = re.search(r"inet (\d+\.\d+\.\d+\.\d+)", out)
        if not m:
            S("wifi", "Wireless connection", "fail", "The headset isn't on Wi-Fi. Connect it to the same Wi-Fi as this PC.")
            return
        ip = m.group(1)
        adb("tcpip", "5555", serial=serial)
        time.sleep(2)
        ok = False
        for _ in range(8):
            code, out = adb("connect", f"{ip}:5555", timeout=8)
            if "connected" in out:
                ok = True
                break
            time.sleep(1.5)
        with self.lock:
            self.ip = ip
        self.settings.quest_ip = ip
        self.settings.save()
        S("wifi", "Wireless connection", "ok" if ok else "warn",
          f"{ip} - keep the cable in until every check is done" if ok else f"{ip} - wireless didn't connect yet, keep the cable in")
        self._prepare_rest(serial)

    def _prepare_rest(self, serial):
        S = self._set_check

        # Beat Saber
        S("bs", "Beat Saber", "run")
        code, out = adb("shell", "dumpsys", "package", BS, serial=serial)
        m = re.search(r"versionName=(\S+)", out)
        if not m:
            S("bs", "Beat Saber", "fail", "Beat Saber isn't installed on this headset.")
            self._finish(serial)
            return
        version = m.group(1)
        if version != BS_VERSION:
            S("bs", "Beat Saber", "fail", f"Version {version}. The MRC mod needs {BS_VERSION}.")
            self._finish(serial)
            return
        S("bs", "Beat Saber", "ok", f"Version {version}")

        # modded + MRC workaround
        S("patch", "Game patched for mixed reality", "run")
        code, out = adb("shell", f"ls -d {MODLOADER}/libs", serial=serial)
        modded = "libs" in out and "No such" not in out
        patched = modded and self._has_mrc_workaround(serial)
        if not patched:
            S("patch", "Game patched for mixed reality", "fail",
              "Patch Beat Saber with ModsBeforeFriday and tick \"MRC workaround\" in Permissions "
              "(use the \"Patch with ModsBeforeFriday\" button below).")
        else:
            S("patch", "Game patched for mixed reality", "ok", "Modded, MRC workaround on")

        # the MRC mod
        if patched:
            S("mod", "MRC mod", "run")
            try:
                S("mod", "MRC mod", "ok", self._install_mod(serial))
            except Exception as e:  # noqa: BLE001
                S("mod", "MRC mod", "fail", str(e))

        if any(c["key"] == "wifi" and c["status"] == "ok" for c in self.checks):
            S("wifi", "Wireless connection", "ok", f"{self.ip} - all done, you can unplug the cable")
        self._finish(serial)

    def _finish(self, serial):
        with self.lock:
            self.prepared_for = serial
            self.prepared_also = self.wireless_serial()
            self.phase = "ready"

    def _has_mrc_workaround(self, serial):
        code, out = adb("shell", "pm", "path", BS, serial=serial)
        path = next((l.split(":", 1)[1].strip() for l in out.splitlines() if "base.apk" in l), None)
        if not path:
            return False
        local = os.path.join(DIR, "base.apk")
        try:
            adb("pull", path, local, serial=serial, timeout=300)
            with zipfile.ZipFile(local) as z:
                manifest = z.read("AndroidManifest.xml")
        except (OSError, KeyError, zipfile.BadZipFile):
            return False
        finally:
            try:
                os.remove(local)
            except OSError:
                pass
        name = "libOVRMrcLib.oculus.so"
        return name.encode() in manifest or name.encode("utf-16-le") in manifest

    def _install_mod(self, serial):
        code, libs = adb("shell", f"ls {MODLOADER}/libs", serial=serial)
        for name, url in DEPS:
            if name not in libs:
                path = os.path.join(DIR, name)
                with open(path, "wb") as f:
                    f.write(_download(url))
                adb("push", path, f"{MODLOADER}/libs/{name}", serial=serial)
        adb("shell", f"mkdir -p {MODLOADER}/mods", serial=serial)
        bundled = bundled_mod_md5()
        if headset_mod_md5(serial) == bundled:
            return "Up to date"
        code, out = adb("push", os.path.join(ASSETS, "libmrcfix.so"), f"{MODLOADER}/mods/libmrcfix.so", serial=serial)
        if code != 0:
            raise RuntimeError(out.strip()[-200:])
        if headset_mod_md5(serial) != bundled:
            raise RuntimeError("the mod didn't copy over correctly; try Check again")
        log.info("MRC mod updated on the headset (%s)", bundled)
        # a running game keeps the old mod loaded until it restarts (old mods = glitchy audio, no video)
        code, pid = adb("shell", "pidof", BS, serial=serial)
        if code == 0 and pid.strip().isdigit():
            try:
                adb("shell", "am", "force-stop", BS, serial=serial)
                time.sleep(2)
                code, out = adb("shell", "cmd", "package", "resolve-activity", "--brief", BS, serial=serial)
                act = out.strip().splitlines()[-1].strip() if out.strip() else ""
                if "/" in act:
                    adb("shell", "am", "start", "-n", act, serial=serial)
                return "Updated; Beat Saber was restarted to load it"
            except Exception:  # noqa: BLE001
                log.exception("restarting Beat Saber after the mod update")
                return "Updated. Restart Beat Saber to load it"
        return "Updated"

    # ---------- used by calibration ----------
    def run(self, *args, timeout=60):
        serial = self.target_serial()
        if not serial:
            raise RuntimeError("the headset isn't connected (set it up in Headset setup)")
        code, out = adb(*args, serial=serial, timeout=timeout)
        if code != 0:
            raise RuntimeError(out.strip()[-200:] or "adb failed")
        return out

    def keep_awake(self, on):
        """Stop the headset sleeping when it's off your head (proximity sensor), for calibration."""
        self.run("shell", "am", "broadcast", "-a",
                 "com.oculus.vrpowermanager.prox_close" if on else "com.oculus.vrpowermanager.automation_disable")

    def open_app(self, package):
        # "monkey" silently does nothing on the Quest; start the app's launcher activity directly
        out = self.run("shell", "cmd", "package", "resolve-activity", "--brief", package)
        activity = out.strip().splitlines()[-1].strip() if out.strip() else ""
        if "/" in activity:
            self.run("shell", "am", "start", "-n", activity)
        else:
            self.run("shell", "monkey", "-p", package, "-c", "android.intent.category.LAUNCHER", "1")

    def install_calibration(self, xml_text):
        path = os.path.join(DIR, "mrc.xml")
        with open(path, "w", encoding="utf-8") as f:
            f.write(xml_text)
        self.run("shell", f"mkdir -p {BS_FILES}")
        self.run("push", path, f"{BS_FILES}/mrc.xml")
        self.run("shell", f"mkdir -p /sdcard/Android/data/{CAL_APP}/files")
        try:
            self.run("push", path, f"/sdcard/Android/data/{CAL_APP}/files/mrc.xml")
        except RuntimeError:
            pass

    def restart_beat_saber(self):
        self.run("shell", "am", "force-stop", BS)
        self.open_app(BS)
