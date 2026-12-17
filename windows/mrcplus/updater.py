"""Updates from GitHub releases (TimTamno1/MCR), driven by the Updates page:
Check for updates -> Install (download with progress) -> MRC+ closes, the new version is copied in, MRC+ reopens.
"""
import json
import os
import subprocess
import sys
import tempfile
import threading
import urllib.request
import zipfile

from .common import log

VERSION = "1.2.2"
REPO = "TimTamno1/MCR"
API = f"https://api.github.com/repos/{REPO}/releases/latest"
UA = {"User-Agent": "MRCPlus-updater", "Accept": "application/vnd.github+json"}


def _ver(s):
    return tuple(int(p) for p in s.lstrip("vV").split(".") if p.isdigit())


class Updater:
    def __init__(self):
        self.phase = "idle"       # idle | checking | latest | available | downloading | installing | error
        self.message = ""
        self.latest = None
        self.notes = ""
        self.progress = 0.0       # 0..1 while downloading
        self.asset = None
        self.frozen = getattr(sys, "frozen", False)
        self._lock = threading.Lock()
        threading.Thread(target=self.check, daemon=True).start()  # quiet check on start

    def state(self):
        return {"version": VERSION, "latest": self.latest, "phase": self.phase, "message": self.message,
                "progress": round(self.progress, 3), "notes": self.notes, "can_install": self.frozen}

    def check(self):
        if not self._lock.acquire(blocking=False):
            return
        try:
            self.phase, self.message = "checking", "Checking for updates..."
            req = urllib.request.Request(API, headers=UA)
            rel = json.loads(urllib.request.urlopen(req, timeout=15).read())
            tag = rel.get("tag_name", "")
            self.latest = tag.lstrip("vV") or None
            self.notes = (rel.get("body") or "")[:600]
            self.asset = next((a for a in rel.get("assets", []) if a["name"].lower().endswith(".zip")), None)
            if tag and _ver(tag) > _ver(VERSION) and self.asset:
                self.phase, self.message = "available", f"Version {self.latest} is available."
            else:
                self.phase, self.message = "latest", "You have the latest version."
        except Exception as e:  # noqa: BLE001
            log.exception("update check")
            self.phase, self.message = "error", f"Couldn't check: {str(e)[:120]}"
        finally:
            self._lock.release()

    def install(self):
        if self.phase != "available" or not self.asset:
            raise ValueError("No update to install. Press Check for updates first.")
        if not self.frozen:
            raise ValueError("Updates install into the installed app only (this is a developer copy).")
        threading.Thread(target=self._install, name="Updater", daemon=True).start()

    def _install(self):
        try:
            self.phase, self.progress, self.message = "downloading", 0.0, "Downloading..."
            work = tempfile.mkdtemp(prefix="mrcplus-update-")
            zpath = os.path.join(work, "update.zip")
            req = urllib.request.Request(self.asset["browser_download_url"], headers={"User-Agent": UA["User-Agent"]})
            with urllib.request.urlopen(req, timeout=60) as r, open(zpath, "wb") as f:
                total = int(r.headers.get("Content-Length") or self.asset.get("size") or 0)
                done = 0
                while True:
                    chunk = r.read(1 << 20)
                    if not chunk:
                        break
                    f.write(chunk)
                    done += len(chunk)
                    if total:
                        self.progress = done / total
                        self.message = f"Downloading... {done / 1048576:.0f} / {total / 1048576:.0f} MB"
            self.phase, self.message = "installing", "Installing... MRC+ will restart by itself."
            out = os.path.join(work, "new")
            with zipfile.ZipFile(zpath) as z:
                z.extractall(out)
            os.remove(zpath)
            src = next((os.path.join(out, d) for d in os.listdir(out)
                        if os.path.isfile(os.path.join(out, d, "MRC+.exe"))), out)
            if not os.path.isfile(os.path.join(src, "MRC+.exe")):
                raise RuntimeError("the download has no MRC+.exe")
            self._apply(src)
        except Exception as e:  # noqa: BLE001
            log.exception("update install")
            self.phase, self.message = "error", f"Update failed: {str(e)[:150]}"

    def _apply(self, src):
        app_dir = os.path.dirname(sys.executable)
        pid = os.getpid()
        bat = os.path.join(tempfile.gettempdir(), "mrcplus-update.bat")
        with open(bat, "w", encoding="mbcs") as f:
            f.write(f"""@echo off
:wait
tasklist /fi "PID eq {pid}" | find "{pid}" >nul && (timeout /t 1 /nobreak >nul & goto wait)
robocopy "{src}" "{app_dir}" /E /R:5 /W:1 /NFL /NDL /NJH /NJS >nul
start "" "{os.path.join(app_dir, 'MRC+.exe')}"
""")
        subprocess.Popen(["cmd", "/c", bat], creationflags=0x08000000)
        log.info("updater: applying %s, restarting", self.latest)
        threading.Timer(1.5, lambda: os._exit(0)).start()  # let the page show "restarting"
