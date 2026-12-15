"""Auto-update for the packaged MRC+.exe from GitHub releases (TimTamno1/MCR).

On start: check the latest release; if newer, download the zip in the background and offer "Update now".
Updating runs a small batch file that waits for MRC+ to close, copies the new files over and restarts it.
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

VERSION = "1.0.0"
REPO = "TimTamno1/MCR"
API = f"https://api.github.com/repos/{REPO}/releases/latest"


def _ver(s):
    return tuple(int(p) for p in s.lstrip("vV").split(".") if p.isdigit())


class Updater:
    def __init__(self):
        self.status = ""          # shown in the app
        self.latest = None
        self.ready_dir = None     # extracted new version, waiting to be applied
        self.frozen = getattr(sys, "frozen", False)
        if self.frozen:
            threading.Thread(target=self._check, name="Updater", daemon=True).start()

    def state(self):
        return {"version": VERSION, "latest": self.latest, "ready": self.ready_dir is not None, "status": self.status}

    def _check(self):
        try:
            req = urllib.request.Request(API, headers={"User-Agent": "MRCPlus-updater", "Accept": "application/vnd.github+json"})
            rel = json.loads(urllib.request.urlopen(req, timeout=15).read())
            tag = rel.get("tag_name", "")
            if not tag or _ver(tag) <= _ver(VERSION):
                log.info("updater: up to date (%s, latest %s)", VERSION, tag)
                return
            asset = next((a for a in rel.get("assets", []) if a["name"].lower().endswith(".zip")), None)
            if not asset:
                return
            self.latest = tag.lstrip("vV")
            self.status = f"Downloading update {self.latest}..."
            log.info("updater: downloading %s", asset["browser_download_url"])
            work = tempfile.mkdtemp(prefix="mrcplus-update-")
            zpath = os.path.join(work, "update.zip")
            req = urllib.request.Request(asset["browser_download_url"], headers={"User-Agent": "MRCPlus-updater"})
            with urllib.request.urlopen(req, timeout=60) as r, open(zpath, "wb") as f:
                while True:
                    chunk = r.read(1 << 20)
                    if not chunk:
                        break
                    f.write(chunk)
            out = os.path.join(work, "new")
            with zipfile.ZipFile(zpath) as z:
                z.extractall(out)
            os.remove(zpath)
            # the zip holds an "MRC+" folder (or the files directly)
            src = next((os.path.join(out, d) for d in os.listdir(out)
                        if os.path.isfile(os.path.join(out, d, "MRC+.exe"))), out)
            if not os.path.isfile(os.path.join(src, "MRC+.exe")):
                raise RuntimeError("the update has no MRC+.exe")
            self.ready_dir = src
            self.status = f"Version {self.latest} is ready"
            log.info("updater: ready %s", src)
        except Exception as e:  # noqa: BLE001
            log.exception("updater")
            self.status = ""

    def apply(self):
        """Start the copy-and-restart script, then the caller exits."""
        if not self.ready_dir:
            raise ValueError("No update downloaded yet")
        app_dir = os.path.dirname(sys.executable)
        bat = os.path.join(tempfile.gettempdir(), "mrcplus-update.bat")
        with open(bat, "w", encoding="mbcs") as f:
            f.write(f"""@echo off
title Updating MRC+
:wait
tasklist /fi "PID eq {os.getpid()}" | find "{os.getpid()}" >nul && (timeout /t 1 /nobreak >nul & goto wait)
robocopy "{self.ready_dir}" "{app_dir}" /E /R:5 /W:1 /NFL /NDL /NJH /NJS >nul
start "" "{os.path.join(app_dir, 'MRC+.exe')}"
""")
        subprocess.Popen(["cmd", "/c", bat], creationflags=0x08000000)  # no window
        log.info("updater: applying %s", self.latest)
