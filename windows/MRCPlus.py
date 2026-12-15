import os
os.environ.setdefault("OPENCV_VIDEOIO_MSMF_ENABLE_HW_TRANSFORMS", "0")  # fast webcam open on Media Foundation
import os, sys
if os.environ.get("MRCPLUS_SELFTEST"):
    out = open(os.environ["MRCPLUS_SELFTEST"], "w")
    try:
        import numpy as np, av, cv2
        import mrcplus.app, mrcplus.calib_session
        from mrcplus import segment, audio, headset
        out.write("devices %s\n" % segment.available_devices())
        img = np.zeros((720, 1280, 3), np.uint8)
        for m in ("rvm", "selfie"):
            out.write("%s mask %s\n" % (m, segment._Model(m, "openvino:CPU").run(img).shape))
        out.write("audio outputs %d\n" % len(audio.output_devices()))
        out.write("web %s\n" % os.path.isfile(os.path.join(os.path.dirname(mrcplus.app.__file__), "web", "index.html")))
        out.write("assets %s\n" % sorted(os.listdir(headset.ASSETS)))
        out.write("h264 %s\n" % av.CodecContext.create("h264", "r").name)
        out.write("OK\n")
    except Exception as e:
        import traceback; out.write(traceback.format_exc())
    out.close(); sys.exit(0)
import mrcplus.app
mrcplus.app.main()
