import json
import os
from dataclasses import asdict, dataclass

DIR = os.path.join(os.environ.get("APPDATA", os.path.expanduser("~")), "MRCPlus")
PATH = os.path.join(DIR, "settings.json")


@dataclass
class Settings:
    quest_ip: str = ""  # found by Headset setup
    phone_mode: str = "usb"  # "usb" or "wifi"
    phone_ip: str = ""
    webcam_index: str = "0"
    webcam_hfov: float = 70.0       # rough lens width; calibration refines it
    delay_ms: int = 0  # > 0 delays the camera, < 0 delays the game
    cam_zoom: float = 1.0
    cam_x: float = 0.0  # offset, fraction of the frame width
    cam_y: float = 0.0  # offset, fraction of the frame height
    cam_mirror: bool = False
    mrc_x: float = 0.0
    mrc_y: float = 0.0
    mrc_z: float = 0.0
    mrc_yaw: float = 0.0
    mrc_pitch: float = 0.0
    mrc_roll: float = 0.0
    mrc_fov: float = 1.0
    mrc_model: bool = True
    game_audio: bool = True         # play the game sound on this PC
    audio_device: str = ""          # "" = Windows default output
    audio_volume: float = 1.0
    game_flip: bool = True  # flip the game picture upright
    out_size: str = "1920x1080"
    # camera stream (sent to the phone)
    cam_resolution: str = "720p"     # 720p | 1080p
    cam_fps: int = 30                # 30 | 60
    cam_bitrate: float = 16.0        # Mbps
    cam_flip: bool = False
    cam_lens: str = "1x"             # 1x | 0.5x (ultra wide)
    cam_visible: bool = True         # off = game only (camera still used for calibration)
    # background removal
    bg_mode: str = "phone"           # phone | pc | off
    phone_quality: str = "Balanced"  # Balanced | Fast
    pc_model: str = "rvm"            # rvm | selfie
    pc_device: str = "openvino:CPU"  # engine:device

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
