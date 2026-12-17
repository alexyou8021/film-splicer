"""Suggest pulls, turnovers, goals and who scored, from the camera's pan direction.

The camera operator follows the disc, so the sideways direction the camera
turns (pan_x) shows which way play is heading. Within a point:

  pull       the burst when the pull goes up; may refine the point's start
  turnover   a sustained flip in direction (the other team now attacks the
             other way). Short swings, like a dump pass, are ignored.
  goal       at the end of the point. Comparing the direction offense
             attacked first with the direction at the end tells hold
             (offense scored) from break (defense scored): each turnover
             flips the direction, so no score bookkeeping is needed.

Which team that is (us or them) is worked out later, from our line in the
first point (see resolve_teams). These are suggestions for a person to accept
or dismiss, never final answers.
"""
from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np

PULL_SEARCH = 15      # look this many seconds into a point for the pull
PULL_FLIGHT = 6       # seconds after the pull before offense's direction counts
MIN_RUN = 5           # a direction must hold this long to count
SMOOTH = 3            # seconds of smoothing on the direction signal
END_SKIP = 2          # point ends are padded by this much (see points.detect_points)


@dataclass
class Suggestion:
    type: str             # pull, turnover, goal
    t: float              # seconds into the video
    point_index: int      # index into the points list
    confidence: float     # 0..1
    detail: dict = field(default_factory=dict)


def _smooth(x: np.ndarray, k: int) -> np.ndarray:
    if k <= 1 or len(x) == 0:
        return x
    kernel = np.ones(k) / k
    return np.convolve(np.pad(x, (k // 2, k - 1 - k // 2), mode="edge"), kernel, mode="valid")


def direction_runs(sign: np.ndarray, offset: int, min_run: int = MIN_RUN) -> list[tuple[int, int, int]]:
    """Sustained stretches of one direction: [(direction, start_sec, end_sec)].

    Stretches shorter than min_run are dropped (a dump pass, a swing), and
    neighbors that end up with the same direction are merged.
    """
    runs = []
    i, n = 0, len(sign)
    while i < n:
        if sign[i] == 0:
            i += 1
            continue
        j = i
        while j < n and sign[j] == sign[i]:
            j += 1
        if j - i >= min_run:
            if runs and runs[-1][0] == sign[i]:
                runs[-1] = (runs[-1][0], runs[-1][1], offset + j)
            else:
                runs.append((int(sign[i]), offset + i, offset + j))
        i = j
    return runs


def suggest(activity: dict, points: list[tuple[float, float]]) -> tuple[list[Suggestion], list[str]]:
    """Return (suggestions, notes). Notes explain when nothing could be suggested."""
    pan_x = np.asarray(activity.get("pan_x") or [], float)
    pan = np.asarray(activity.get("pan") or [], float)
    if not len(pan_x) or not points:
        return [], ["No camera direction data. Run the analysis again."] if points else []

    in_play = np.zeros(len(pan_x), bool)
    for s, e in points:
        in_play[int(s):int(e)] = True
    if not in_play.any():
        return [], []
    d = _smooth(pan_x, SMOOTH)
    scale = float(np.percentile(np.abs(d[in_play]), 80))
    if scale < 2.0:  # px/s at analysis width: the camera barely moves
        return [], ["The camera hardly pans, so direction-based suggestions (turnovers, who scored) are off."]
    thresh = 0.25 * scale
    sign = np.where(d > thresh, 1, np.where(d < -thresh, -1, 0))
    pan_thresh = 0.5 * float(np.percentile(pan[in_play], 50)) if len(pan) else 0

    out: list[Suggestion] = []
    for pi, (s, e) in enumerate(points):
        s, e = int(s), int(min(e, len(sign)))
        # Pull: the first moment the camera starts moving fast near the start.
        pull_t = None
        for t in range(s, min(e, s + PULL_SEARCH)):
            if pan[t] > pan_thresh * 2:
                pull_t = t
                break
        if pull_t is not None and abs(pull_t - s) >= 2:
            out.append(Suggestion("pull", float(pull_t), pi, 0.5, {"from": s}))

        play_from = (pull_t if pull_t is not None else s) + PULL_FLIGHT
        end = max(play_from, e - END_SKIP)
        runs = direction_runs(sign[play_from:end], play_from)
        if not runs:
            continue
        for k in range(1, len(runs)):
            prev, nxt = runs[k - 1], runs[k]
            t = (prev[2] + nxt[1]) / 2
            conf = min(1.0, min(prev[2] - prev[1], nxt[2] - nxt[1]) / 12)
            out.append(Suggestion("turnover", float(t), pi, round(conf, 2), {"flip": k}))
        opening, final = runs[0][0], runs[-1][0]
        last_len = runs[-1][2] - runs[-1][1]
        out.append(Suggestion(
            "goal", float(max(s, e - END_SKIP - 1)), pi, round(min(1.0, last_len / 10), 2),
            {"outcome": "hold" if final == opening else "break",
             "end_direction": "right" if final > 0 else "left",
             "turnovers": len(runs) - 1},
        ))
    return out, []


def resolve_teams(points: list[dict], suggestions: list[dict], events: list[dict]) -> dict:
    """Work out who was on offense and who scored, point by point.

    points: dicts with id, start, end, line ('O', 'D' or None: our line).
    suggestions: dicts with id, point_id, type, t, status, detail (dict).
    events: tagged events (a tagged goal overrides a suggestion).

    A point's line is known if it was set, or from the previous point: the
    team that scored pulls next, so it plays defense. Returns
    {"points": {point_id: {line, line_inferred, scorer}},
     "suggestions": {suggestion_id: team or None}}.
    """
    by_point: dict = {}
    for sg in suggestions:
        by_point.setdefault(sg["point_id"], []).append(sg)
    out_points, out_sugg = {}, {}
    prev_scorer = None
    for p in sorted(points, key=lambda p: p["start"]):
        line, inferred = p.get("line"), False
        if line is None and prev_scorer:
            line, inferred = ("D" if prev_scorer == "us" else "O"), True
        offense = None if line is None else ("us" if line == "O" else "them")
        other = {"us": "them", "them": "us"}

        sugs = sorted(by_point.get(p["id"], []), key=lambda s: s["t"])
        flips = 0
        for sg in sugs:
            team = None
            if sg["type"] == "turnover" and sg["status"] != "dismissed":
                # Team that had the disc just before this flip turned it over.
                if offense:
                    team = offense if flips % 2 == 0 else other[offense]
                flips += 1
            elif sg["type"] == "goal" and offense:
                hold = sg["detail"].get("outcome") == "hold"
                team = offense if hold else other[offense]
            out_sugg[sg["id"]] = team

        tagged = next((ev for ev in events if ev["type"] == "goal" and p["start"] <= ev["t"] <= p["end"]), None)
        goal_sug = next((sg for sg in sugs if sg["type"] == "goal" and sg["status"] != "dismissed"), None)
        scorer = tagged["team"] if tagged else (out_sugg.get(goal_sug["id"]) if goal_sug else None)
        out_points[p["id"]] = {"line": line, "line_inferred": inferred, "scorer": scorer}
        prev_scorer = scorer
    return {"points": out_points, "suggestions": out_sugg}
