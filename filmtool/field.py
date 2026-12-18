"""Field lines painted on the grass.

Ultimate fields are usually marked with colored (often red or orange) paint, which is far
more saturated than grass, even dry grass. So:

1. Mark paint-colored pixels on the grass (not on people, whose jerseys can be the same red).
2. Find straight runs with a Hough transform and join the pieces that lie on one line
   (paint is often patchy, so one line comes out as several dashes).
3. One frame still gives some false lines (red patches, litter, a cone). Real lines stay put
   on the ground, so `field_lines` keeps only lines found again in the same place, once the
   camera's own movement is taken out, in many of the nearby samples.

Lines far from the camera are only a pixel or two wide at 720p and are usually lost; the
ones found are mostly the nearer sideline and the lines running away from the camera.
They're reported (and drawn on check images) but not yet used to decide who is on the field.
"""
from __future__ import annotations

import cv2
import numpy as np

HORIZON_BAND = 25       # px below the far edge of the grass where nothing is trusted
MIN_LINE = 0.12         # share of frame width a joined line must cover
PAINT_HUE = 15          # OpenCV hue (0-180): red-orange paint is at or below this (or >= 172)
PAINT_SAT = 110
PAINT_VAL = 90


def paint_mask(frame: np.ndarray, boxes: np.ndarray, top: np.ndarray) -> np.ndarray:
    H, W = frame.shape[:2]
    hsv = cv2.cvtColor(frame, cv2.COLOR_BGR2HSV)
    h, s, v = hsv[..., 0], hsv[..., 1], hsv[..., 2]
    m = (((h <= PAINT_HUE) | (h >= 172)) & (s >= PAINT_SAT) & (v >= PAINT_VAL)).astype(np.uint8)
    rows = np.arange(H)[:, None]
    m[rows < (top[None, :W] + HORIZON_BAND)] = 0
    for x1, y1, x2, y2 in np.asarray(boxes).reshape(-1, 4).astype(int):
        bh = y2 - y1
        m[max(0, y1 - 5):y2 + bh // 4, max(0, x1 - 5):x2 + 5] = 0
    return m


def _key(seg) -> tuple[float, float]:
    """Angle (deg, 0-180) and signed distance of the infinite line from the origin."""
    x1, y1, x2, y2 = seg[:4]
    a = np.arctan2(y2 - y1, x2 - x1) % np.pi
    rho = -x1 * np.sin(a) + y1 * np.cos(a)
    return float(np.degrees(a)), float(rho)


def _same(k1, k2, angle=3.0, dist=12.0) -> bool:
    da = abs(k1[0] - k2[0])
    if da > 90:  # angles wrap around at 180, and rho changes sign with them
        return 180 - da < angle and abs(k1[1] + k2[1]) < dist
    return da < angle and abs(k1[1] - k2[1]) < dist


def paint_segments(frame: np.ndarray, boxes: np.ndarray, top: np.ndarray) -> np.ndarray:
    """Painted lines in one BGR frame: (x1, y1, x2, y2) per line, pieces joined."""
    W = frame.shape[1]
    m = paint_mask(frame, boxes, top)
    segs = cv2.HoughLinesP(m, 1, np.pi / 180, threshold=60, minLineLength=int(0.05 * W), maxLineGap=30)
    if segs is None:
        return np.zeros((0, 4), np.float32)
    segs = segs.reshape(-1, 4).astype(np.float32)
    # join pieces on one line: longest first, others attach to the first line they fit
    order = np.argsort(-np.hypot(segs[:, 2] - segs[:, 0], segs[:, 3] - segs[:, 1]))
    groups: list[list] = []
    for i in order:
        k = _key(segs[i])
        for g in groups:
            if _same(k, g[0]):
                g[1].append(segs[i])
                break
        else:
            groups.append([k, [segs[i]]])
    out = []
    for k, members in groups:
        pts = np.array(members).reshape(-1, 2)
        a = np.radians(k[0])
        d = np.array([np.cos(a), np.sin(a)])
        proj = pts @ d
        if proj.max() - proj.min() < MIN_LINE * W:
            continue
        p0, p1 = pts[np.argmin(proj)], pts[np.argmax(proj)]
        out.append((*p0, *p1))
    return np.array(out, np.float32).reshape(-1, 4)


def field_lines(steps: list[dict], window: float = 5.0, min_share: float = 0.4) -> list[dict]:
    """Painted lines that stay in one place on the ground.

    A line found in one sample is kept if a line in the same place (after taking out the
    camera's movement) is found in at least `min_share` of the samples within +-window
    seconds. Returns, per sample that has any, {"t", "lines": [[x1, y1, x2, y2], ...]} in
    that sample's image coordinates."""
    ts = np.array([st["t"] for st in steps])
    world, keys = [], []
    for st in steps:
        s = np.asarray(st.get("lines", np.zeros((0, 4)))).reshape(-1, 4)
        w = s - np.tile(st["cam"], 2)
        world.append(w)
        keys.append([_key(x) for x in w])
    out = []
    for i, st in enumerate(steps):
        if not len(world[i]):
            continue
        near = [j for j in np.where(np.abs(ts - ts[i]) <= window)[0] if j != i]
        if len(near) < 3:
            continue
        good = []
        for seg, k in zip(world[i], keys[i]):
            hits = sum(1 for j in near if any(_same(k, k2, 4.0, 20.0) for k2 in keys[j]))
            if hits / len(near) >= min_share:
                good.append((seg + np.tile(st["cam"], 2)).round(1).tolist())
        if good:
            out.append({"t": st["t"], "lines": good})
    return out

