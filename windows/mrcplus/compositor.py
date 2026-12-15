"""Builds the final shot: game background -> you (camera with cut-out) -> game foreground."""
import cv2
import numpy as np


def split_mrc(frame):
    """Oculus MRC frame layout: [background | foreground colour | foreground alpha].
    The background is the left half; the right half holds foreground colour and alpha
    side by side at half width each."""
    h, w = frame.shape[:2]
    half, quarter = w // 2, w // 4
    bg = frame[:, :half]
    fg = cv2.resize(frame[:, half:half + quarter], (half, h), interpolation=cv2.INTER_LINEAR)
    fg_alpha = cv2.resize(frame[:, half + quarter:half * 2, 2], (half, h), interpolation=cv2.INTER_LINEAR)
    return bg, fg, fg_alpha


def place_camera(color, mask, size, zoom, ox, oy, mirror):
    """Scale the camera to cover the frame (plus zoom/offset). Returns colour and alpha."""
    W, H = size
    ch, cw = color.shape[:2]
    if mirror:
        color = cv2.flip(color, 1)
        if mask is not None:
            mask = cv2.flip(mask, 1)
    s = max(W / cw, H / ch) * zoom
    tx = (W - cw * s) / 2 + ox * W
    ty = (H - ch * s) / 2 + oy * H
    m = np.float32([[s, 0, tx], [0, s, ty]])
    out = cv2.warpAffine(color, m, (W, H), flags=cv2.INTER_LINEAR, borderMode=cv2.BORDER_CONSTANT)
    if mask is None:
        mask = np.full((ch, cw), 255, np.uint8)
    elif mask.shape[:2] != (ch, cw):
        mask = cv2.resize(mask, (cw, ch))
    alpha = cv2.warpAffine(mask, m, (W, H), flags=cv2.INTER_LINEAR, borderMode=cv2.BORDER_CONSTANT, borderValue=0)
    return out, alpha


def over(top, top_alpha_u8, bottom):
    w = top_alpha_u8.astype(np.float32) * (1.0 / 255.0)
    return cv2.blendLinear(top, bottom, w, 1.0 - w)


_checker = {}


def checkerboard(size):
    if size not in _checker:
        W, H = size
        yy, xx = np.mgrid[0:H, 0:W]
        tile = (((xx // 40) + (yy // 40)) % 2).astype(np.uint8)
        img = np.where(tile[..., None] == 1, 70, 45).astype(np.uint8)
        _checker[size] = np.repeat(img, 3, axis=2)
    return _checker[size]


def compose(game, cam, settings):
    """game: MRC frame or None. cam: (colour, mask) or None."""
    if game is not None:
        if getattr(settings, "game_flip", True):  # the headset sends the picture bottom-up
            game = cv2.flip(game, 0)
        bg, fg, fg_alpha = split_mrc(game)
        size = (bg.shape[1], bg.shape[0])
        if cam is not None:
            # the game renders exactly what the calibrated camera sees, so match the camera's shape
            # instead of cropping the camera to the game frame (that looked like a zoom)
            ch, cw = cam[0].shape[:2]
            want = (max(2, round(size[1] * cw / ch)), size[1])
            if abs(want[0] - size[0]) > 2:
                size = want
                bg = cv2.resize(bg, size, interpolation=cv2.INTER_LINEAR)
                fg = cv2.resize(fg, size, interpolation=cv2.INTER_LINEAR)
                fg_alpha = cv2.resize(fg_alpha, size, interpolation=cv2.INTER_LINEAR)
    else:
        size = (1280, 720)
        bg = checkerboard(size)
        fg = fg_alpha = None

    out = bg
    if cam is not None:
        color, mask = cam
        c, a = place_camera(color, mask, size, settings.cam_zoom, settings.cam_x, settings.cam_y, settings.cam_mirror)
        out = over(c, a, out)
    if fg is not None:
        out = over(fg, fg_alpha, out)
    return out


def fit_cover(img, size):
    """Scale to fill the output size, cropping the overflow (no black bars)."""
    W, H = size
    h, w = img.shape[:2]
    if (w, h) == (W, H):
        return img
    s = max(W / w, H / h)
    nw, nh = max(W, round(w * s)), max(H, round(h * s))
    img = cv2.resize(img, (nw, nh), interpolation=cv2.INTER_LINEAR)
    x, y = (nw - W) // 2, (nh - H) // 2
    return img[y:y + H, x:x + W]
