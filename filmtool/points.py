"""Split a game into points from the per-second activity signal."""
from __future__ import annotations

import numpy as np


def detect_points(
    signal,
    smooth: int = 5,
    enter: float = 0.55,
    exit: float = 0.35,
    min_gap: int = 12,
    min_point: int = 15,
    pad: int = 2,
) -> list[tuple[int, int]]:
    """Return [(start_sec, end_sec)] for stretches of play.

    The signal is smoothed and rescaled so that its 20th percentile is 0 and
    80th is 1, which adapts thresholds to each video. Hysteresis (enter/exit)
    avoids flicker; lulls shorter than min_gap seconds are merged into the
    surrounding point, and points shorter than min_point are dropped.
    """
    x = np.asarray(signal, float)
    n = len(x)
    if n == 0:
        return []
    if smooth > 1:
        k = np.ones(smooth) / smooth
        x = np.convolve(np.pad(x, (smooth // 2, smooth - 1 - smooth // 2), mode="edge"), k, mode="valid")
    lo, hi = np.percentile(x, 20), np.percentile(x, 80)
    if hi <= lo:
        return []
    z = (x - lo) / (hi - lo)

    segments: list[list[int]] = []
    active = False
    for i, v in enumerate(z):
        if not active and v > enter:
            active = True
            segments.append([i, i])
        elif active:
            if v < exit:
                active = False
            else:
                segments[-1][1] = i
    # merge short lulls
    merged: list[list[int]] = []
    for s in segments:
        if merged and s[0] - merged[-1][1] <= min_gap:
            merged[-1][1] = s[1]
        else:
            merged.append(s)
    out = []
    for s, e in merged:
        if e - s + 1 >= min_point:
            out.append((max(0, s - pad), min(n, e + 1 + pad)))
    return out


def evaluate(detected, truth, tol: float = 10.0) -> dict:
    """Match detected points to ground truth when both start and end are within tol seconds."""
    used = set()
    matches = []
    for ts, te in truth:
        best, best_err = None, None
        for j, (ds, de) in enumerate(detected):
            if j in used:
                continue
            if abs(ds - ts) <= tol and abs(de - te) <= tol:
                err = abs(ds - ts) + abs(de - te)
                if best_err is None or err < best_err:
                    best, best_err = j, err
        if best is not None:
            used.add(best)
            matches.append((ts - detected[best][0], te - detected[best][1]))
    tp = len(matches)
    precision = tp / len(detected) if detected else 0.0
    recall = tp / len(truth) if truth else 0.0
    return {
        "detected": len(detected),
        "truth": len(truth),
        "matched": tp,
        "precision": round(precision, 3),
        "recall": round(recall, 3),
        "mean_start_error_s": round(float(np.mean([abs(a) for a, _ in matches])), 2) if matches else None,
        "mean_end_error_s": round(float(np.mean([abs(b) for _, b in matches])), 2) if matches else None,
    }


def parse_time(s: str) -> float:
    """Accept seconds ('754.5') or clock time ('12:34', '1:02:03')."""
    s = s.strip()
    if ":" not in s:
        return float(s)
    total = 0.0
    for part in s.split(":"):
        total = total * 60 + float(part)
    return total


def read_truth_csv(path: str) -> list[tuple[float, float]]:
    """CSV with start,end per row (header optional)."""
    rows = []
    with open(path) as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            a, b = [c.strip() for c in line.split(",")[:2]]
            try:
                rows.append((parse_time(a), parse_time(b)))
            except ValueError:
                continue  # header
    return rows
