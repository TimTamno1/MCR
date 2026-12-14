import json
import os
from dataclasses import asdict, dataclass

DIR = os.path.join(os.environ.get("APPDATA", os.path.expanduser("~")), "MRCPlus")
PATH = os.path.join(DIR, "settings.json")


@dataclass
class Settings:
    quest_ip: str = "192.168.0.46"
    phone_mode: str = "usb"  # "usb" or "wifi"
    phone_ip: str = ""
    delay_ms: int = 0  # > 0 delays the camera, < 0 delays the game
    cam_zoom: float = 1.0
    cam_x: float = 0.0  # offset, fraction of the frame width
    cam_y: float = 0.0  # offset, fraction of the frame height
    cam_mirror: bool = False
    out_size: str = "1920x1080"

    def save(self):
        os.makedirs(DIR, exist_ok=True)
        with open(PATH, "w", encoding="utf-8") as f:
            json.dump(asdict(self), f, indent=2)

    @classmethod
    def load(cls):
        s = cls()
        try:
            with open(PATH, encoding="utf-8") as f:
                for k, v in json.load(f).items():
                    if hasattr(s, k):
                        setattr(s, k, v)
        except (OSError, ValueError):
            pass
        return s

    @property
    def out_wh(self):
        w, h = self.out_size.split("x")
        return int(w), int(h)
