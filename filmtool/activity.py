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
"""
from __future__ import annotations

from typing import Callable, Optional

import cv2
import numpy as np

from .video import iter_frames, probe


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
    sums = {k: np.zeros(n_sec) for k in ("motion", "pan", "pan_x")}
    counts = np.zeros(n_sec)

    prev = None
    for t, gray in iter_frames(path, sample_fps, width):
        gray = cv2.GaussianBlur(gray, (5, 5), 0)
        if prev is not None:
            flow = cv2.calcOpticalFlowFarneback(prev, gray, None, 0.5, 3, 15, 3, 5, 1.2, 0)
            fx, fy = flow[..., 0], flow[..., 1]
            mx, my = camera_shift(prev, gray, flow)
            residual = np.hypot(fx - mx, fy - my)
            s = min(int(t), n_sec - 1)
            sums["motion"][s] += float(np.percentile(residual, 98)) * sample_fps
            sums["pan"][s] += float(np.hypot(mx, my)) * sample_fps
            # The background slides left when the camera turns right.
            sums["pan_x"][s] += -mx * sample_fps
            counts[s] += 1
        prev = gray
        if progress and duration:
            progress(min(1.0, t / duration))

    counts[counts == 0] = 1
    out = {"sample_fps": sample_fps, "width": width}
    for k, v in sums.items():
        out[k] = (v / counts).round(4).tolist()
    return out


def combined_signal(activity: dict, pan_weight: float = 0.3) -> np.ndarray:
    """Normalize motion and pan to comparable scales and blend them."""
    def norm(x):
        x = np.asarray(x, float)
        lo, hi = np.percentile(x, 10), np.percentile(x, 90)
        return (x - lo) / (hi - lo) if hi > lo else np.zeros_like(x)
    return norm(activity["motion"]) + pan_weight * norm(activity["pan"])
