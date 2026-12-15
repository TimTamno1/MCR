import os
os.environ.setdefault("OPENCV_VIDEOIO_MSMF_ENABLE_HW_TRANSFORMS", "0")  # fast webcam open on Media Foundation
from .app import main

main()
