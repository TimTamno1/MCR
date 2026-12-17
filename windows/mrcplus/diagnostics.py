"""'Save logs for support': one zip with everything needed to diagnose a problem, from the PC and the Quest."""
import json
import os
import platform
import subprocess
import time
import zipfile

from .common import log
from .settings import DIR


def _desktop():
    try:  # the real Desktop (it may live in OneDrive)
        import ctypes
        from ctypes import wintypes
        buf = ctypes.create_unicode_buffer(wintypes.MAX_PATH)
        if ctypes.windll.shell32.SHGetFolderPathW(None, 0x0010, None, 0, buf) == 0 and os.path.isdir(buf.value):
            return buf.value
    except Exception:  # noqa: BLE001
        pass
    d = os.path.join(os.path.expanduser("~"), "Desktop")
    return d if os.path.isdir(d) else DIR


def _tail(path, max_bytes=8 * 1024 * 1024):
    with open(path, "rb") as f:
        f.seek(0, 2)
        size = f.tell()
        f.seek(max(0, size - max_bytes))
        return f.read()


def export(core):
    """Write 'MRC+ logs <time>.zip' to the Desktop and return its path."""
    from . import headset as hs
    from .updater import VERSION
    path = os.path.join(_desktop(), time.strftime("MRC+ logs %Y-%m-%d %H-%M-%S.zip"))
    info = [f"MRC+ {VERSION}", f"Windows {platform.platform()}", f"Python {platform.python_version()}",
            f"time {time.strftime('%Y-%m-%d %H:%M:%S')}"]
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        # ---- PC ----
        for name in ("log.txt", "settings.json"):
            p = os.path.join(DIR, name)
            if os.path.isfile(p):
                try:
                    z.writestr(f"pc/{name}", _tail(p))
                except OSError as e:
                    info.append(f"couldn't read {name}: {e}")
        try:
            z.writestr("pc/state.json", json.dumps(core.state(), indent=2, default=str))
        except Exception as e:  # noqa: BLE001
            info.append(f"couldn't read the app state: {e}")
        try:
            info.append(f"bundled mod md5 {hs.bundled_mod_md5()}")
        except OSError as e:
            info.append(f"bundled mod: {e}")

        # ---- Quest (over adb) ----
        serial = None
        try:
            serial = core.headset.target_serial()
        except Exception:  # noqa: BLE001
            pass
        code, out = hs.adb("devices", "-l")
        info.append("adb devices:\n" + out.strip())
        if serial:
            info.append(f"headset {serial}")

            def grab(name, *args, timeout=60):
                try:
                    c, o = hs.adb(*args, serial=serial, timeout=timeout)
                    z.writestr(f"quest/{name}", o)
                    return o
                except Exception as e:  # noqa: BLE001
                    z.writestr(f"quest/{name}", f"failed: {e}")
                    return ""

            info.append(f"headset mod md5 {hs.headset_mod_md5(serial)}")
            grab("beatsaber_version.txt", "shell", "dumpsys", "package", hs.BS, "|", "grep", "versionName")
            pid = grab("beatsaber_pid.txt", "shell", "pidof", hs.BS).strip()
            info.append(f"Beat Saber running: {'yes (pid ' + pid + ')' if pid.isdigit() else 'no'}")
            grab("mrcfix_log.txt", "shell", "logcat", "-d", "-s", "MRCFix")
            # the mod's own log file: the whole session from game start (logcat rolls over)
            logs2 = "/sdcard/ModData/com.beatgames.beatsaber/logs2"
            grab("MRCFix.log", "shell", "cat", f"{logs2}/MRCFix.log", timeout=120)
            grab("MRCFix.1.log", "shell", "cat", f"{logs2}/MRCFix.1.log", timeout=120)
            grab("logcat.txt", "shell", "logcat", "-d", "-t", "40000", timeout=120)
            grab("crashes.txt", "shell", "logcat", "-d", "-b", "crash")
            grab("mods.txt", "shell", "ls", "-la", f"{hs.MODLOADER}/mods", f"{hs.MODLOADER}/libs")
            grab("calibration.txt", "shell", "cat", f"{hs.MODLOADER}/mrcplus_calibration.txt")
            grab("device.txt", "shell", "getprop", "ro.product.model", ";", "getprop", "ro.build.display.id")
        else:
            info.append("no headset connected over adb: only PC logs included")
        z.writestr("summary.txt", "\n".join(info) + "\n")
    log.info("support logs saved to %s", path)
    try:
        subprocess.Popen(["explorer", "/select,", path])
    except OSError:
        pass
    return path
