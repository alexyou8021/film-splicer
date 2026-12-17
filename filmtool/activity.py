"""Per-second activity signal: how much the players (not the camera) are moving.

Dense optical flow between sampled frames; the median flow vector approximates
camera pan, so subtracting it leaves player motion. Pan speed is kept as a
second signal, since a camera that follows the disc pans more during play.
"""
from __future__ import annotations

from typing import Callable, Optional

import cv2
import numpy as np

from .video import iter_frames, probe


def compute_activity(
    path: str,
    sample_fps: float = 5.0,
    width: int = 320,
    progress: Optional[Callable[[float], None]] = None,
) -> dict:
    duration = probe(path)["duration"]
    n_sec = int(np.ceil(duration)) or 1
    motion_sum = np.zeros(n_sec)
    pan_sum = np.zeros(n_sec)
    counts = np.zeros(n_sec)

    prev = None
    for t, gray in iter_frames(path, sample_fps, width):
        gray = cv2.GaussianBlur(gray, (5, 5), 0)
        if prev is not None:
            flow = cv2.calcOpticalFlowFarneback(prev, gray, None, 0.5, 3, 15, 3, 5, 1.2, 0)
            fx, fy = flow[..., 0], flow[..., 1]
            mx, my = float(np.median(fx)), float(np.median(fy))
            residual = np.hypot(fx - mx, fy - my)
            # Players cover a small part of a wide shot: use the top tail.
            motion = float(np.percentile(residual, 98)) * sample_fps
            pan = float(np.hypot(mx, my)) * sample_fps
            s = min(int(t), n_sec - 1)
            motion_sum[s] += motion
            pan_sum[s] += pan
            counts[s] += 1
        prev = gray
        if progress and duration:
            progress(min(1.0, t / duration))

    counts[counts == 0] = 1
    return {
        "sample_fps": sample_fps,
        "motion": (motion_sum / counts).round(4).tolist(),
        "pan": (pan_sum / counts).round(4).tolist(),
    }


def combined_signal(activity: dict, pan_weight: float = 0.3) -> np.ndarray:
    """Normalize motion and pan to comparable scales and blend them."""
    def norm(x):
        x = np.asarray(x, float)
        lo, hi = np.percentile(x, 10), np.percentile(x, 90)
        return (x - lo) / (hi - lo) if hi > lo else np.zeros_like(x)
    return norm(activity["motion"]) + pan_weight * norm(activity["pan"])
