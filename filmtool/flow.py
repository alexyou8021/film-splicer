"""Game flow shifts: moments where the overall state of play changes.

This doesn't decide what happened (a point ending, a turnover, a timeout); it only finds
where the game's "flow" before and after a moment differ clearly. Naming them comes later,
on top of these.

Per second it builds a few flow signals from the players found by `players`:

- pace:      how fast the 3 fastest on-field players move (body heights per second)
- moving:    how many on-field players are moving
- heading:   which way the on-field players move across the ground (average sideways
             velocity, body heights per second; + is to the right)
- pan:       which way the camera turns (share of frame width per second; + is to the
             right). A camera following play pans with it
- crowd:     how many people are in view
- spread:    how spread out the on-field players are across the frame

Each signal is put on a common scale (its own second-to-second noise), and at every
second the average of the 6 s before is compared with the 6 s after. Where that difference
peaks well above its usual level in this video, there is a shift. Each shift lists which signals changed and which way.

Video edits (cuts) are found separately and reported as their own kind of shift: across a
cut the signals jump for reasons that have nothing to do with the game.
"""
from __future__ import annotations

import numpy as np

SIGNALS = ("pace", "moving", "heading", "pan", "crowd", "spread")
WINDOW = 6          # seconds on each side of a moment
MIN_GAP = 8         # seconds between shifts
THRESHOLD = 1.4     # report peaks this many times the video's typical (median) strength
MIN_STRENGTH = 3.0  # and never below this (z units)


def signals(samples: list[dict], cams: list, times: list[float], cuts: list[float], frame_w: int,
            duration: float, min_h: float) -> dict[str, list]:
    """Per-second flow signals (None where nothing was seen)."""
    n = int(np.ceil(duration)) or 1
    acc = {k: [[] for _ in range(n)] for k in SIGNALS}
    cut_set = set(round(c, 2) for c in cuts)
    prev = None
    for smp, cam, t in zip(samples, cams, times):
        s = min(int(t), n - 1)
        on = [p for p in smp["people"] if p["on_field"] and p["box"][3] - p["box"][1] >= min_h]
        v = sorted((p["speed"] for p in on if p.get("speed") is not None), reverse=True)
        if v:
            acc["pace"][s].append(float(np.mean(v[:3])))
            acc["moving"][s].append(sum(1 for x in v if x > 0.6))
        vx = [p["vx"] for p in on if p.get("vx") is not None]
        if vx:
            acc["heading"][s].append(float(np.mean(vx)))
        if prev is not None and round(t, 2) not in cut_set:
            # the picture sliding left means the camera turned right
            acc["pan"][s].append(-(cam[0] - prev[0][0]) / frame_w / max(t - prev[1], 1e-6))
        prev = (cam, t)
        acc["crowd"][s].append(len(smp["people"]))
        xs = [(p["box"][0] + p["box"][2]) / 2 / frame_w for p in smp["people"] if p["on_field"]]
        if len(xs) >= 2:
            acc["spread"][s].append(float(np.std(xs)))
    return {k: [float(np.mean(v)) if v else None for v in vals] for k, vals in acc.items()}


def _z(x: np.ndarray) -> np.ndarray:
    """Center on the median, and scale by the signal's second-to-second noise (not its overall
    spread, which a big change in the game would itself inflate)."""
    ok = np.isfinite(x)
    if ok.sum() < 3:
        return np.zeros_like(x)
    med = np.median(x[ok])
    d = np.diff(x[ok])
    noise = np.median(np.abs(d - np.median(d))) * 1.4826 / np.sqrt(2)
    scale = max(noise, 0.05 * (np.percentile(x[ok], 90) - np.percentile(x[ok], 10)), 1e-6)
    z = (x - med) / scale
    return np.clip(np.where(ok, z, 0.0), -6, 6)


def shifts(sig: dict[str, list], cuts: list[float] = (), window: int = WINDOW, min_gap: int = MIN_GAP,
           threshold: float = THRESHOLD) -> dict:
    """Shift strength per second, and the shifts: {"t", "strength", "changed": {signal: +/-z}}."""
    keys = [k for k in SIGNALS if k in sig]
    n = len(sig[keys[0]]) if keys else 0
    Z = np.stack([_z(np.array([np.nan if v is None else v for v in sig[k]], float)) for k in keys]) \
        if keys else np.zeros((0, 0))
    strength = np.zeros(n)
    diffs = np.zeros((len(keys), n))
    cut_secs = [int(c) for c in cuts]
    for t in range(window, n - window + 1):
        # don't compare across a video edit
        lo = max([c for c in cut_secs if c <= t] + [t - window])
        hi = min([c for c in cut_secs if c > t] + [t + window])
        if t - lo < 3 or hi - t < 3:
            continue
        d = Z[:, t:hi].mean(1) - Z[:, lo:t].mean(1)
        diffs[:, t] = d
        strength[t] = float(np.sqrt((d ** 2).sum()))
    # signals drift a bit all the time, so "clearly" is relative to this video's usual level
    typical = float(np.median(strength[strength > 0])) if (strength > 0).any() else 0.0
    bar = max(MIN_STRENGTH, threshold * typical)
    found = []
    for t in np.argsort(-strength):
        if strength[t] < bar:
            break
        if all(abs(t - f) >= min_gap for f in found):
            found.append(int(t))
    out = []
    for t in sorted(found):
        changed = {k: round(float(diffs[i, t]), 1) for i, k in enumerate(keys) if abs(diffs[i, t]) >= 1.0}
        out.append({"t": t, "kind": "flow", "strength": round(float(strength[t]), 2), "changed": changed})
    for c in cuts:
        out.append({"t": int(c), "kind": "cut", "strength": None, "changed": {}})
    return {"strength": [round(float(v), 2) for v in strength], "typical": round(typical, 2), "bar": round(bar, 2),
            "shifts": sorted(out, key=lambda e: e["t"])}


def describe(shift: dict) -> str:
    if shift["kind"] == "cut":
        return "video cut (an edit)"
    words = {"pace": ("faster", "slower"), "moving": ("more moving", "fewer moving"),
             "heading": ("players head right", "players head left"),
             "pan": ("camera turns right", "camera turns left"), "crowd": ("more people", "fewer people"),
             "spread": ("spreading out", "bunching up")}
    parts = [words[k][0 if v > 0 else 1] for k, v in sorted(shift["changed"].items(), key=lambda kv: -abs(kv[1]))]
    return ", ".join(parts) or "a mix of small changes"
