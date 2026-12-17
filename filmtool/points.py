"""Find point starts and stops in the per-second activity score."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable

import numpy as np

from .activity import _smooth, separability


@dataclass
class Detection:
    points: list[tuple[int, int]]
    quiet: float          # typical activity between points
    active: float         # typical activity during play
    enter: float          # a point starts when activity rises above this
    exit: float           # ...and ends when it falls below this
    smoothed: np.ndarray


BURST = 10      # s (after smoothing): a lone burst shorter than this at a point's edge isn't play
BURST_GAP = 6   # s: ...if a lull at least this long separates it from the rest


def detect_points(
    score,
    sensitivity: float = 0.5,
    min_gap: int = 25,
    min_point: int = 15,
    smooth: int = 5,
    splits: Iterable[float] = (),
) -> Detection:
    """Find stretches of play in a per-second activity score.

    1. Smooth over `smooth` seconds and split the values into a quiet group and
       a busy group (Otsu's method), giving typical quiet and active levels.
       The split is done on a log scale, and if the busy group covers under
       20% of the video it's only spikes (the camera whipping after a pull or
       a huck), so the split is redone within the rest. Otherwise ordinary
       play would look quiet next to the spikes.
    2. With hysteresis, a point starts when activity rises past `enter` and
       ends when it falls below `exit`, both set between the two levels.
       Higher sensitivity lowers both, finding quieter play.
    3. Lulls of `min_gap` seconds or less stay inside the point (fouls,
       discussions), unless a split time falls in them. `splits` are times
       known to separate points: a cut, or the boundary between uploaded files.
    4. A short burst (under 10 s) at the very start or end of a point, cut off
       from the rest by a clear lull (6 s or more), is dropped: it's the camera
       being moved or people walking on before the lineup, not play. Bursts that
       touch the start or end of the video, or a split, are kept.
       Points shorter than `min_point` seconds are dropped, except ones cut off
       by the start or end of the video, which need only 5 s.
    5. Edges are refined on a lightly smoothed signal: the start moves back to
       where the rise begins (the pull), the end to where activity settles.
    """
    x = np.asarray(score, float)
    n = len(x)
    empty = Detection([], 0.0, 0.0, 0.0, 0.0, x)
    if n == 0:
        return empty
    xs = _smooth(x, smooth)
    eps = max(0.01, 0.05 * float(np.percentile(xs, 95)))
    ys = np.log(np.maximum(xs, 0) + eps)
    sep, cut = separability(ys)
    for _ in range(2):
        if np.mean(ys > cut) >= 0.2:
            break
        sep2, cut2 = separability(ys[ys <= cut])  # busy group was only spikes
        if sep2 < 0.3:
            break
        sep, cut = sep2, cut2
    low, high = ys[ys <= cut], ys[ys > cut]
    if sep < 0.3 or not len(low) or not len(high):
        return Detection([], 0.0, 0.0, 0.0, 0.0, xs)  # no clear quiet/busy pattern
    q, a = float(np.median(low)), float(np.median(high))
    s = float(np.clip(sensitivity, 0, 1))
    back = lambda y: float(np.exp(y) - eps)  # noqa: E731  log level -> activity value
    quiet, active = back(q), back(a)
    enter = back(q + (a - q) * (0.7 - 0.4 * s))
    exit_ = back(q + (a - q) * (0.5 - 0.4 * s))
    span = active - quiet
    split_secs = sorted(int(round(t)) for t in splits)

    segments: list[list[int]] = []
    active_now = False
    for i, v in enumerate(xs):
        if not active_now and v > enter:
            active_now = True
            segments.append([i, i + 1])
        elif active_now:
            if v < exit_:
                active_now = False
            else:
                segments[-1][1] = i + 1
    # forced splits inside a segment (a cut while play looks continuous)
    split_up: list[list[int]] = []
    for a, b in segments:
        for t in split_secs:
            if a < t < b:
                split_up.append([a, t])
                a = t
        split_up.append([a, b])
    # merge short lulls unless a split lies between
    groups: list[list[list[int]]] = []
    for seg in split_up:
        if groups and seg[0] - groups[-1][-1][1] <= min_gap and not any(
                groups[-1][-1][1] - 1 <= t <= seg[0] + 1 for t in split_secs):
            groups[-1].append(seg)
        else:
            groups.append([seg])
    edges = {0, n, *split_secs}
    merged: list[list[int]] = []
    for g in groups:
        while (len(g) > 1 and g[0][1] - g[0][0] < BURST and g[1][0] - g[0][1] >= BURST_GAP
               and not any(abs(g[0][0] - e) <= 1 for e in edges)):
            g = g[1:]
        while (len(g) > 1 and g[-1][1] - g[-1][0] < BURST and g[-1][0] - g[-2][1] >= BURST_GAP
               and not any(abs(g[-1][1] - e) <= 1 for e in edges)):
            g = g[:-1]
        merged.append([g[0][0], g[-1][1]])

    # refine edges on a lightly smoothed signal
    fine = _smooth(x, 2)
    settle = quiet + span * 0.2
    out = []
    for a, b in merged:
        at_start, at_end = a <= 1, b >= n - 1   # cut off by the video's edges
        need = min(min_point, 5) if (at_start or at_end) else min_point
        if b - a < need:
            continue
        lo_lim = max([0] + [t for t in split_secs if t <= a])
        hi_lim = min([n] + [t for t in split_secs if t >= b])
        while a > lo_lim and a > 0 and fine[a - 1] > settle and fine[a - 1] < fine[a] + 1e-9:
            a -= 1          # walk back down the rising edge
        while b < hi_lim and b < n and fine[b] > settle and fine[b] < fine[b - 1] + 1e-9:
            b += 1          # walk forward down the falling edge
        # within the current edge region, put boundaries where the steepest change is
        a = _steepest(fine, max(lo_lim, a - 3), min(n - 1, a + 6), rising=True)
        b = _steepest(fine, max(0, b - 6), min(hi_lim, b + 3), rising=False)
        if at_start:
            a = 0       # play was already going when the video starts
        if at_end:
            b = n       # ...or still going when it ends
        if b - a >= need:
            out.append((a, b))
    return Detection(out, quiet, active, enter, exit_, xs)


def _steepest(x: np.ndarray, lo: int, hi: int, rising: bool) -> int:
    """Index in [lo, hi] where x rises (or falls) most steeply."""
    if hi - lo < 2:
        return lo if rising else hi
    d = np.diff(x[lo:hi + 1])
    k = int(np.argmax(d) if rising else np.argmin(d))
    return lo + k + (0 if rising else 1)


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
