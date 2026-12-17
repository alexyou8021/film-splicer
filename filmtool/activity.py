"""Per-second motion signals for a game video.

Camera motion comes from tracking distinctive points (field markings, cones,
grass texture, players) between sampled frames and fitting one shared
movement with RANSAC, which ignores the minority that move on their own
(the players). Plain grass has too little texture for a whole-frame average.
Dense optical flow minus that camera movement then gives player motion:

  motion  player movement: flow left over after removing the camera's
          motion, taking the fast tail (98th percentile) of the frame
  pan     how fast the camera is moving (operators pan a lot during play)
  pan_x   which way the camera follows play, left/right: positive means the
          camera is turning right, i.e. play is heading right on screen
  area_N  share of the frame moving faster than N pixels per sampled frame
          (N = 1, 2, 4, 8) once the camera's movement is removed: roughly how
          many players are running, and how hard, rather than how fast the
          single fastest thing moves
  cuts    times (seconds) where the picture jumps: an edit, or recording
          stopped and started
"""
from __future__ import annotations

from typing import Callable, Optional

import cv2
import numpy as np

from .video import iter_frames, probe

VERSION = 2
AREA_THRESHOLDS = (1, 2, 4, 8)


def is_cut(prev: np.ndarray, gray: np.ndarray) -> bool:
    """A hard change of picture between two samples, not camera movement."""
    h1 = cv2.calcHist([prev], [0], None, [32], [0, 256])
    h2 = cv2.calcHist([gray], [0], None, [32], [0, 256])
    corr = cv2.compareHist(h1, h2, cv2.HISTCMP_CORREL)
    diff = float(np.mean(cv2.absdiff(prev, gray)))
    return corr < 0.6 and diff > 25


def camera_shift(prev: np.ndarray, gray: np.ndarray, flow: np.ndarray) -> tuple[float, float]:
    """Camera movement between two frames, in pixels (dx, dy) of image content."""
    pts = cv2.goodFeaturesToTrack(prev, maxCorners=400, qualityLevel=0.01, minDistance=6)
    if pts is not None and len(pts) >= 12:
        nxt, status, _ = cv2.calcOpticalFlowPyrLK(prev, gray, pts, None, winSize=(21, 21), maxLevel=3)
        good = status.ravel() == 1
        if good.sum() >= 12:
            m, inliers = cv2.estimateAffinePartial2D(pts[good], nxt[good], method=cv2.RANSAC,
                                                     ransacReprojThreshold=1.5)
            if m is not None and inliers is not None and inliers.sum() >= 8:
                return float(m[0, 2]), float(m[1, 2])
    # Too little texture to track: fall back to the median dense flow.
    return float(np.median(flow[..., 0])), float(np.median(flow[..., 1]))


def compute_activity(
    path: str,
    sample_fps: float = 5.0,
    width: int = 320,
    progress: Optional[Callable[[float], None]] = None,
) -> dict:
    duration = probe(path)["duration"]
    n_sec = int(np.ceil(duration)) or 1
    keys = ["motion", "pan", "pan_x"] + [f"area_{n}" for n in AREA_THRESHOLDS]
    sums = {k: np.zeros(n_sec) for k in keys}
    counts = np.zeros(n_sec)
    cuts: list[float] = []

    prev = None
    for t, gray in iter_frames(path, sample_fps, width):
        gray = cv2.GaussianBlur(gray, (5, 5), 0)
        if prev is not None and is_cut(prev, gray):
            cuts.append(round(t, 1))  # flow across a cut is meaningless: skip this pair
        elif prev is not None:
            flow = cv2.calcOpticalFlowFarneback(prev, gray, None, 0.5, 3, 15, 3, 5, 1.2, 0)
            fx, fy = flow[..., 0], flow[..., 1]
            mx, my = camera_shift(prev, gray, flow)
            residual = np.hypot(fx - mx, fy - my)
            s = min(int(t), n_sec - 1)
            sums["motion"][s] += float(np.percentile(residual, 98)) * sample_fps
            sums["pan"][s] += float(np.hypot(mx, my)) * sample_fps
            # The background slides left when the camera turns right.
            sums["pan_x"][s] += -mx * sample_fps
            for n in AREA_THRESHOLDS:
                sums[f"area_{n}"][s] += float(np.mean(residual > n))
            counts[s] += 1
        prev = gray
        if progress and duration:
            progress(min(1.0, t / duration))

    counts[counts == 0] = 1
    out = {"version": VERSION, "sample_fps": sample_fps, "width": width, "cuts": cuts}
    for k, v in sums.items():
        out[k] = (v / counts).round(4).tolist()
    return out


SIGNALS = ["motion", "pan"] + [f"area_{n}" for n in AREA_THRESHOLDS]


def _norm(x: np.ndarray) -> np.ndarray:
    lo, hi = np.percentile(x, 5), np.percentile(x, 95)
    return np.clip((x - lo) / (hi - lo), 0, 1.5) if hi > lo else np.zeros_like(x)


def _smooth(x: np.ndarray, k: int) -> np.ndarray:
    if k <= 1 or len(x) < 2:
        return x
    return np.convolve(np.pad(x, (k // 2, k - 1 - k // 2), mode="edge"), np.ones(k) / k, mode="valid")


def separability(x: np.ndarray) -> tuple[float, float]:
    """How cleanly x splits into a quiet group and a busy group (Otsu's method).

    Returns (score 0..1, threshold). The score is the between-group share of
    the variance: near 1 when the video alternates between two clear levels.
    """
    x = np.asarray(x, float)
    if len(x) < 4 or np.ptp(x) == 0:
        return 0.0, float(x.mean()) if len(x) else 0.0
    hist, edges = np.histogram(x, bins=64)
    p = hist / hist.sum()
    mids = (edges[:-1] + edges[1:]) / 2
    w = np.cumsum(p)
    mu = np.cumsum(p * mids)
    total = mu[-1]
    between = (total * w - mu) ** 2 / np.maximum(w * (1 - w), 1e-12)
    k = int(np.argmax(between[:-1]))
    return float(between[k] / x.var()), float(edges[k + 1])


def activity_score(activity: dict, smooth: int = 5) -> tuple[np.ndarray, dict]:
    """One activity value per second, roughly 0 (quiet) to 1 (busy).

    Each signal is rescaled to the video's own range, and the signals that
    best separate quiet stretches from busy ones in this video get the most
    weight (weight = separability squared). Returns (score, weights).
    """
    weights, parts = {}, []
    for key in SIGNALS:
        if key not in activity:
            continue
        x = _norm(np.asarray(activity[key], float))
        sep, _ = separability(_smooth(x, smooth))
        weights[key] = round(sep ** 2, 4)
        parts.append((weights[key], x))
    total = sum(w for w, _ in parts)
    if not parts or total == 0:
        n = len(activity.get("motion", []))
        return np.zeros(n), weights
    return sum(w * x for w, x in parts) / total, weights
