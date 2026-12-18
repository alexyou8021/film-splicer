"""Find players, follow them, and sort them into the two teams by jersey color.

1. Detect people about twice a second with YOLOX (an off-the-shelf detector, Apache 2.0),
   on the whole frame for nearby people plus full-resolution tiles across the upper
   part of the frame, where far players are only 15-30 px tall.
2. Ignore people who aren't on the field: anyone so large they must be next to the
   camera (it stands on a sideline), and anyone standing at the far grass edge
   (spectators, neighbouring fields).
3. Follow each person between samples (allowing for the camera moving), so their team
   is decided by a vote over their whole track rather than one blurry crop.
4. Group the jersey colors of everyone on the field into two teams.

The result is, for each second, how many players of each team are on the field in view.
"""
from __future__ import annotations

import json
import os
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

import cv2
import numpy as np

from . import db, storage
from .activity import camera_shift
from .video import iter_frames_bgr, probe

MODEL_URL = "https://github.com/Megvii-BaseDetection/YOLOX/releases/download/0.1.1rc0/yolox_s.onnx"
SIZE = 640
MIN_SCORE = 0.35
TOO_CLOSE = 0.30        # box taller than this share of the frame: beside the camera, on the sideline
FAR_EDGE = 10           # px: feet this close to where the grass ends: beyond the field
SAMPLE_FPS = 2.0
STILL_WINDOW = 20.0     # s each side: a stack can hold for 20-30 s; spectators stay for minutes
STILL_RADIUS = 0.4      # body heights: "the same spot"
STILL_SHARE = 0.85      # share of that time spent on the spot
MOVING = 0.6            # body heights per second: faster than this is moving (a brisk walk and up)
TRAVEL = 2.0            # body heights covered within +-TRAVEL_WINDOW s: counts towards the player count
TRAVEL_WINDOW = 5.0     # (box wobble stays well under a body height; players cover ground)
SPEED_MIN_H = 30 / 720  # share of frame height: smaller people's speeds are mostly box jitter
CALM = 0.6              # the 3 fastest averaging under this (body heights/s) for 5 s: nobody is running
FAR_H = (8 / 720, 60 / 720)  # far players: this share of the frame height. Near the camera stand
                             # the sideline and the subs; far away is the field, where the play is
FAR_ACTIVE = 0.7        # far players' speed (5 s median) above this: play is on
PER_TEAM = 7
SIDELINE = True         # take people standing in sideline groups out of the player count
SIDE_GROUP = 5          # people in a row to make a sideline group
SIDE_SLOPE = 1.5        # any slant short of upright: the camera can look along a sideline
SIDE_OFF = 0.35         # body heights off the line still count as in the row
SIDE_GAP = 3.0          # body heights between neighbours: more and the row is split
SIDE_PURE = 0.75        # share of the known jerseys that are one team (a stack is both teams)
SIDE_HOLD = 15.0        # s each side: a bench row lasts; a stack breaks up
SIDE_SHARE = 0.5        # share of that time spent in a row
SIDE_MIN_SEEN = 6
VERSION = 7


# ---------- detector ----------

def model_path() -> Path:
    p = Path(os.environ.get("FILMTOOL_MODELS", db.data_dir() / "models")) / "yolox_s.onnx"
    if not p.exists():
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".part")
        urllib.request.urlretrieve(MODEL_URL, tmp)
        tmp.replace(p)
    return p


class Detector:
    def __init__(self, path: Optional[Path] = None):
        import onnxruntime as ort
        self.sess = ort.InferenceSession(str(path or model_path()), providers=["CPUExecutionProvider"])
        g, st = [], []
        for s in (8, 16, 32):
            n = SIZE // s
            yv, xv = np.meshgrid(np.arange(n), np.arange(n), indexing="ij")
            g.append(np.stack((xv, yv), 2).reshape(-1, 2))
            st.append(np.full((n * n, 1), s))
        self.grid, self.stride = np.concatenate(g), np.concatenate(st)

    def _run(self, img: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        h, w = img.shape[:2]
        r = min(SIZE / h, SIZE / w)
        pad = np.full((SIZE, SIZE, 3), 114, np.uint8)
        pad[:int(h * r), :int(w * r)] = cv2.resize(img, (int(w * r), int(h * r)))
        out = self.sess.run(None, {"images": pad.transpose(2, 0, 1)[None].astype(np.float32)})[0][0]
        xy = (out[:, :2] + self.grid) * self.stride
        wh = np.exp(out[:, 2:4]) * self.stride
        score = out[:, 4] * out[:, 5]                   # objectness x "person"
        keep = score > MIN_SCORE
        boxes = np.concatenate([xy - wh / 2, xy + wh / 2], 1)[keep] / r
        return boxes, score[keep]

    def people(self, frame: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        """Person boxes (x1, y1, x2, y2) and scores for a BGR frame."""
        H, W = frame.shape[:2]
        found = [self._run(frame)]
        if W > SIZE:  # full-resolution tiles across the top, where people are small
            th = min(H, SIZE)
            for x0 in np.linspace(0, W - SIZE, int(np.ceil(W / SIZE)) + 1).astype(int):
                b, s = self._run(frame[:th, x0:x0 + SIZE])
                cut = b[:, 3] < th - 2                  # drop people cut off by the tile's bottom edge
                found.append((b[cut] + [x0, 0, x0, 0], s[cut]))
        boxes = np.concatenate([b for b, _ in found])
        scores = np.concatenate([s for _, s in found])
        if not len(boxes):
            return boxes, scores
        idx = cv2.dnn.NMSBoxes([[float(b[0]), float(b[1]), float(b[2] - b[0]), float(b[3] - b[1])] for b in boxes],
                               scores.tolist(), MIN_SCORE, 0.45)
        idx = np.array(idx, int).ravel()
        boxes, scores = boxes[idx], scores[idx]
        # a box inside a bigger one is the same person seen in a tile and the whole frame
        keep = []
        for i, b in enumerate(boxes):
            area = (b[2] - b[0]) * (b[3] - b[1])
            inside = any(j != i and _overlap(b, boxes[j]) > 0.7 * area and
                         (boxes[j][2] - boxes[j][0]) * (boxes[j][3] - boxes[j][1]) > area
                         for j in range(len(boxes)))
            if not inside:
                keep.append(i)
        return boxes[keep], scores[keep]


def _overlap(a, b) -> float:
    w = min(a[2], b[2]) - max(a[0], b[0])
    h = min(a[3], b[3]) - max(a[1], b[1])
    return max(0.0, w) * max(0.0, h)


# ---------- field and jerseys ----------

def grass_top(frame: np.ndarray) -> np.ndarray:
    """For each column, the first row (from the top) where the grass starts."""
    hsv = cv2.cvtColor(cv2.resize(frame, (frame.shape[1] // 4, frame.shape[0] // 4)), cv2.COLOR_BGR2HSV)
    grass = (hsv[..., 0] >= 15) & (hsv[..., 0] <= 50) & (hsv[..., 1] > 50)
    grass = cv2.morphologyEx(grass.astype(np.uint8), cv2.MORPH_OPEN, np.ones((3, 3), np.uint8))
    h = grass.shape[0]
    rows = np.where(grass.any(0), grass.argmax(0), h // 2)
    # the grass edge is a smooth line: ignore columns broken up by people and tents
    if h < 256:
        rows = cv2.medianBlur(rows.astype(np.uint8).reshape(1, -1), 9).ravel()
    return np.repeat(rows.astype(int) * 4, 4)[: frame.shape[1]]


def on_field(box, frame_h: int, top: np.ndarray) -> tuple[bool, str]:
    x1, y1, x2, y2 = box
    if (y2 - y1) > TOO_CLOSE * frame_h:
        return False, "beside the camera"
    cx = int(np.clip((x1 + x2) / 2, 0, len(top) - 1))
    if y2 < top[cx] + FAR_EDGE:
        return False, "far edge"
    return True, ""


def jersey_color(frame: np.ndarray, box) -> Optional[np.ndarray]:
    """Median Lab color of the torso, leaving out grass and skin-dark shadows."""
    x1, y1, x2, y2 = [int(v) for v in box]
    h, w = y2 - y1, x2 - x1
    crop = frame[max(0, y1 + int(0.18 * h)):max(0, y1 + int(0.5 * h)),
                 max(0, x1 + int(0.2 * w)):max(0, x2 - int(0.2 * w))]
    if crop.size < 12:
        return None
    hsv = cv2.cvtColor(crop, cv2.COLOR_BGR2HSV).reshape(-1, 3)
    lab = cv2.cvtColor(crop, cv2.COLOR_BGR2LAB).reshape(-1, 3).astype(float)
    grass = (hsv[:, 0] >= 15) & (hsv[:, 0] <= 50) & (hsv[:, 1] > 60)
    keep = ~grass & (hsv[:, 2] > 40)
    if keep.sum() < 4:
        return None
    return np.median(lab[keep], 0)


def two_teams(colors: np.ndarray) -> tuple[np.ndarray, float]:
    """k-means into two jersey colors; returns the centers and how distinct they are (Lab units)."""
    data = colors.astype(np.float32)
    crit = (cv2.TERM_CRITERIA_EPS + cv2.TERM_CRITERIA_MAX_ITER, 50, 0.5)
    _, _, centers = cv2.kmeans(data, 2, None, crit, 5, cv2.KMEANS_PP_CENTERS)
    return centers, float(np.linalg.norm(centers[0] - centers[1]))


# ---------- tracking ----------

@dataclass
class Track:
    id: int
    box: np.ndarray
    last: int
    colors: list = field(default_factory=list)
    on_field: list = field(default_factory=list)


def _match(tracks: list[Track], boxes: np.ndarray, shift: tuple[float, float], step: int) -> dict[int, int]:
    """Greedy matching of tracks to new boxes by distance, in units of body height."""
    pairs = []
    for ti, t in enumerate(tracks):
        tb = t.box + [shift[0], shift[1], shift[0], shift[1]]
        tc, th = (tb[:2] + tb[2:]) / 2, tb[3] - tb[1]
        for bi, b in enumerate(boxes):
            bc, bh = (b[:2] + b[2:]) / 2, b[3] - b[1]
            size = max(th, bh, 1)
            if not 0.5 < bh / max(th, 1) < 2:
                continue
            d = np.linalg.norm(tc - bc) / size
            # tiny far-away people: allow for camera-motion error of a few pixels
            if np.linalg.norm(tc - bc) < max(1.2 * size, 25) * (step - t.last):
                pairs.append((d, ti, bi))
    used_t, used_b, out = set(), set(), {}
    for d, ti, bi in sorted(pairs):
        if ti not in used_t and bi not in used_b:
            out[bi] = ti
            used_t.add(ti)
            used_b.add(bi)
    return out


# ---------- the whole pass ----------

def scan(path: str, sample_fps: float = SAMPLE_FPS, detector: Optional[Detector] = None,
         progress: Optional[Callable[[float], None]] = None, keep_frames: tuple = ()) -> tuple[list[dict], dict]:
    """The slow part: people, jersey colors, field lines and camera position at each sample."""
    from . import field as fieldlines
    duration = probe(path)["duration"]
    det = detector or Detector()
    steps, frames = [], {}
    prev_small, cam = None, np.zeros(2)
    for t, frame in iter_frames_bgr(path, sample_fps):
        small = cv2.cvtColor(cv2.resize(frame, (320, 180)), cv2.COLOR_BGR2GRAY)
        if prev_small is not None:
            sx, sy = camera_shift(prev_small, small, np.zeros((180, 320, 2), np.float32))
            cam = cam + (sx * frame.shape[1] / 320, sy * frame.shape[0] / 180)
        prev_small = small
        boxes, _ = det.people(frame)
        top = grass_top(frame)
        why = [on_field(b, frame.shape[0], top)[1] for b in boxes]
        colors = [jersey_color(frame, b) if not w else None for b, w in zip(boxes, why)]
        steps.append({"t": round(t, 2), "cam": cam.copy(), "boxes": boxes, "why": why, "colors": colors,
                      "lines": fieldlines.paint_segments(frame, boxes, top), "size": frame.shape[:2]})
        if any(abs(t - k) < 0.5 / sample_fps for k in keep_frames):
            frames[round(t, 2)] = frame.copy()
        if progress and duration:
            progress(min(1.0, t / duration))
    return steps, frames


def _track(steps: list[dict]) -> list[list[int]]:
    """Track id of every detection, step by step."""
    tracks: list[Track] = []
    ids, next_id = [], 0
    prev_cam = None
    for step, st in enumerate(steps):
        shift = (0.0, 0.0) if prev_cam is None else tuple(st["cam"] - prev_cam)
        prev_cam = st["cam"]
        live = [tr for tr in tracks if step - tr.last <= 3]
        matched = _match(live, st["boxes"], shift, step)
        row = []
        for bi, b in enumerate(st["boxes"]):
            if bi in matched:
                tr = live[matched[bi]]
            else:
                tr = Track(next_id, b, step)
                next_id += 1
                tracks.append(tr)
            tr.box, tr.last = b, step
            row.append(tr.id)
        ids.append(row)
    return ids


def stillness(steps: list[dict], window: float = STILL_WINDOW) -> list[np.ndarray]:
    """For each detection, the share of samples within +-window seconds in which someone of the
    same size stands on the same spot of the ground (allowing for the camera moving).

    Spectators, sideline players and people on other fields stay put for many seconds; players
    in a point keep moving (even a stack only holds still for a few seconds), so they score low.
    Works from detections, not tracks, so it doesn't care when the tracker swaps identities."""
    feet = []
    for st in steps:
        b = st["boxes"].reshape(-1, 4)
        feet.append(np.stack([(b[:, 0] + b[:, 2]) / 2 - st["cam"][0], b[:, 3] - st["cam"][1],
                              b[:, 3] - b[:, 1]], 1) if len(b) else np.zeros((0, 3)))
    ts = np.array([st["t"] for st in steps])
    out = []
    for i, f in enumerate(feet):
        if not len(f):
            out.append(np.zeros(0))
            continue
        near = [j for j in np.where(np.abs(ts - ts[i]) <= window)[0] if j != i]
        if len(near) < 4 or ts[near].max() - ts[near].min() < window:   # too close to an end of the video
            out.append(np.full(len(f), np.nan))
            continue
        hits = np.zeros(len(f))
        for j in near:
            g = feet[j]
            if not len(g):
                continue
            d = np.linalg.norm(f[:, None, :2] - g[None, :, :2], axis=2)
            ratio = g[None, :, 2] / np.maximum(f[:, None, 2], 1)
            same = (d < STILL_RADIUS * np.maximum(f[:, None, 2], 12)) & (ratio > 0.7) & (ratio < 1.4)
            hits += same.any(1)
        out.append(hits / len(near))
    return out


def speeds(steps: list[dict], ids: list[list[int]], span: float = 1.0) -> list[np.ndarray]:
    """How fast each detected person moves over the ground, in body heights per second
    (1 is about 1.7 m/s: a jog; walking is about 0.8), with the camera's movement taken out.
    Measured on their track over about +-span seconds; NaN when the track is too short."""
    pos: dict[int, list] = {}
    for st, row in zip(steps, ids):
        for tid, b in zip(row, st["boxes"]):
            pos.setdefault(tid, []).append((st["t"], (b[0] + b[2]) / 2 - st["cam"][0], b[3] - st["cam"][1],
                                            b[3] - b[1]))
    out = []
    for st, row in zip(steps, ids):
        v = np.full(len(row), np.nan)
        for k, tid in enumerate(row):
            tr = np.array(pos[tid])
            near = tr[np.abs(tr[:, 0] - st["t"]) <= span + 1e-6]
            if len(near) < 2 or near[-1, 0] - near[0, 0] < span:
                continue
            dist = np.hypot(np.diff(near[:, 1]), np.diff(near[:, 2])).sum()
            v[k] = dist / np.median(near[:, 3]) / (near[-1, 0] - near[0, 0])
        out.append(v)
    return out


def travels(steps: list[dict], ids: list[list[int]], window: float = TRAVEL_WINDOW) -> list[np.ndarray]:
    """How much ground each person covers within +-window seconds, in body heights: the size of
    the area their feet move over (camera movement taken out). Box wobble stays well under a
    body height however long it goes on; a player cutting, marking or chasing covers several."""
    pos: dict[int, list] = {}
    for st, row in zip(steps, ids):
        for tid, b in zip(row, st["boxes"]):
            pos.setdefault(tid, []).append((st["t"], (b[0] + b[2]) / 2 - st["cam"][0], b[3] - st["cam"][1],
                                            b[3] - b[1]))
    pos = {k: np.array(v) for k, v in pos.items()}
    out = []
    for st, row in zip(steps, ids):
        v = np.zeros(len(row))
        for k, tid in enumerate(row):
            tr = pos[tid]
            near = tr[np.abs(tr[:, 0] - st["t"]) <= window + 1e-6]
            if len(near) >= 2:
                v[k] = np.hypot(np.ptp(near[:, 1]), np.ptp(near[:, 2])) / np.median(near[:, 3])
        out.append(v)
    return out


def sideline_groups(steps: list[dict], ids: list[list[int]], why: list[list[str]], teams: dict,
                    min_group: int = SIDE_GROUP, hold: float = SIDE_HOLD) -> list[np.ndarray]:
    """Who stands in a sideline group: a row of people shoulder to shoulder along a roughly level
    line (a team's bench, spectators), mostly one team or none, and staying in such a row for most
    of the +-hold seconds around. A stack also lines up, but it is both teams mixed and breaks up
    within seconds."""
    rng = np.random.default_rng(0)
    member = []
    for st, row, ws in zip(steps, ids, why):
        flag = np.zeros(len(row), bool)
        use = [k for k, w in enumerate(ws) if w != "beside the camera"]
        if len(use) >= min_group:
            b = np.asarray(st["boxes"])[use]
            x, y, h = (b[:, 0] + b[:, 2]) / 2, b[:, 3], np.maximum(b[:, 3] - b[:, 1], 1.0)
            free = np.ones(len(use), bool)
            for _ in range(4):  # a few rows per frame at most
                best = None
                idx = np.flatnonzero(free)
                if len(idx) < min_group:
                    break
                for _ in range(150):
                    i, j = rng.choice(idx, 2, replace=False)
                    dx, dy = x[j] - x[i], y[j] - y[i]
                    hh = (h[i] + h[j]) / 2
                    if abs(dx) < 1e-6 or abs(dy / dx) > SIDE_SLOPE or abs(dx) > 4 * hh:
                        continue
                    n = np.hypot(dx, dy)
                    d = np.abs(dy * (x[idx] - x[i]) - dx * (y[idx] - y[i])) / n
                    inl = idx[d < SIDE_OFF * h[idx]]
                    # along the line, split where neighbours are far apart
                    order = inl[np.argsort(x[inl])]
                    runs, cur = [], [order[0]]
                    for a, c in zip(order[:-1], order[1:]):
                        if np.hypot(x[c] - x[a], y[c] - y[a]) > SIDE_GAP * (h[a] + h[c]) / 2:
                            runs.append(cur)
                            cur = []
                        cur.append(c)
                    runs.append(cur)
                    run = max(runs, key=len)
                    if len(run) >= min_group and (best is None or len(run) > len(best)):
                        best = run
                if best is None:
                    break
                free[best] = False
                tm = [teams.get(row[use[k]]) for k in best]
                known = [t for t in tm if t]
                pure = not known or max(known.count("A"), known.count("B")) >= SIDE_PURE * len(known)
                if pure:
                    flag[[use[k] for k in best]] = True
        member.append(flag)
    # persistence: in a row for most of the time around
    hist: dict[int, list] = {}
    for st, row, f in zip(steps, ids, member):
        for tid, v in zip(row, f):
            hist.setdefault(tid, []).append((st["t"], v))
    hist = {k: np.array(v, float) for k, v in hist.items()}
    out = []
    for st, row in zip(steps, ids):
        v = np.zeros(len(row), bool)
        for k, tid in enumerate(row):
            hv = hist[tid]
            near = hv[np.abs(hv[:, 0] - st["t"]) <= hold]
            v[k] = len(near) >= SIDE_MIN_SEEN and near[:, 1].mean() >= SIDE_SHARE
        out.append(v)
    return out


def motion_state(person: dict, min_h: float) -> Optional[str]:
    """"moving" (faster than a brisk walk), "still", or None when we can't tell: the person is
    too small for their speed to be measured (box wobble), or wasn't followed long enough."""
    if person.get("speed") is None or person["box"][3] - person["box"][1] < min_h:
        return None
    return "moving" if person["speed"] > MOVING else "still"


def analyze_players(path: str, sample_fps: float = SAMPLE_FPS, detector: Optional[Detector] = None,
                    progress: Optional[Callable[[float], None]] = None, keep_frames: tuple = ()) -> dict:
    steps, frames = scan(path, sample_fps, detector, progress, keep_frames)
    r = summarize(steps, probe(path)["duration"], sample_fps)
    r["_frames"] = frames
    return r


def summarize(steps: list[dict], duration: float, sample_fps: float = SAMPLE_FPS) -> dict:
    from . import field as fieldlines
    ids = _track(steps)
    still = stillness(steps)
    lines = fieldlines.field_lines(steps)
    speed = speeds(steps, ids)
    travel = travels(steps, ids)

    def in_motion(k_step, k_person):
        return travel[k_step][k_person] >= TRAVEL

    # who is off the field: beside the camera, at the far edge, or standing still for a long time.
    # (Letting people at the far edge back in when they cover ground was tried: it found the far
    # players the grass edge cut off, but also let in people walking on the next field, so
    # stoppages read as play.)
    why = []
    for st, s_ in zip(steps, still):
        why.append([w or ("standing still" if v >= STILL_SHARE else "") for w, v in zip(st["why"], s_)])

    # teams: cluster the tracks' typical jersey colors (one vote per track, not per frame),
    # using only people on the field
    colors: dict[int, list] = {}
    for st, row, ws in zip(steps, ids, why):
        for tid, c, w in zip(row, st["colors"], ws):
            if c is not None and not w:
                colors.setdefault(tid, []).append(c)
    track_colors = {i: np.median(c, 0) for i, c in colors.items() if len(c) >= 2}
    teams, distinct, centers = {}, 0.0, None
    if len(track_colors) >= 4:
        tids = list(track_colors)
        centers, distinct = two_teams(np.array([track_colors[i] for i in tids]))
        for i in tids:
            d = np.linalg.norm(centers - track_colors[i], axis=1)
            # too far from both colors, or right between them: don't guess
            teams[i] = int(np.argmin(d)) if d.min() < 0.6 * distinct and d.max() > 1.3 * d.min() else None
        # name the teams "A" (more players seen) and "B"
        counts = [sum(1 for v in teams.values() if v == k) for k in (0, 1)]
        order = [0, 1] if counts[0] >= counts[1] else [1, 0]
        teams = {i: (None if v is None else "AB"[order.index(v)]) for i, v in teams.items()}
        centers = centers[order]

    # sideline groups: people standing in a row along the sideline are not playing
    if SIDELINE:
        side = sideline_groups(steps, ids, why, teams)
        why = [[w or ("sideline" if f else "") for w, f in zip(ws, fs)] for ws, fs in zip(why, side)]

    # 7 on 7: a team can't have more than 7 on the field, so the extras with the least
    # movement are bystanders. How many extras there were is kept: a crowd walking on or
    # off is a sign that a point just ended or is about to start.
    samples, extra = [], []
    for k_step, (st, row, ws, s, sp) in enumerate(zip(steps, ids, why, still, speed)):
        people = [{"_j": j, "track": tid, "box": b.round(1).tolist(), "on_field": not w, "why": w,
                   "team": teams.get(tid) if not w else None,
                   "still": None if np.isnan(v) else round(float(v), 2),
                   "speed": None if np.isnan(q) else round(float(q), 2)}
                  for j, (tid, b, w, v, q) in enumerate(zip(row, st["boxes"], ws, s, sp))]
        over, all_ = 0, {}
        for k in "AB":
            mine = [p for p in people if p["on_field"] and p["team"] == k]
            # before the cap, and only players in motion: more than 7 hints at a crowd, not play
            all_[k] = sum(1 for p in mine if in_motion(k_step, p["_j"]))
            if len(mine) > PER_TEAM:
                over += len(mine) - PER_TEAM
                # the stillest go first, then the smallest (farthest: other fields, the crowd)
                mine.sort(key=lambda p: (-(p["still"] or 0), p["box"][3] - p["box"][1]))
                for p in mine[:len(mine) - PER_TEAM]:
                    p.update(on_field=False, why="over 7", team=None)
        extra.append((over, all_))
        for p in people:
            p.pop("_j")
        samples.append({"t": st["t"], "people": people})

    n_sec = int(np.ceil(duration)) or 1
    keys = ("A", "B", "unknown", "off", "people", "extra", "moving", "speed", "fastest",
            "A_moving", "A_still", "A_unsure", "B_moving", "B_still", "B_unsure", "far_speed",
            "A_all", "B_all")
    per_sec = {k: [[] for _ in range(n_sec)] for k in keys}
    size_h = steps[0].get("size", (720, 1280))[0] if steps else 720
    for smp, over in zip(samples, extra):
        c = dict.fromkeys(keys, 0)
        for p in smp["people"]:
            c["off" if not p["on_field"] else (p["team"] or "unknown")] += 1
            # each on-field player of a team: moving, not moving, or too small/briefly seen to say
            p["motion"] = motion_state(p, SPEED_MIN_H * size_h) if p["on_field"] else None
            if p["on_field"] and p["team"] in ("A", "B"):
                c[f"{p['team']}_{p['motion'] or 'unsure'}"] += 1
        c["people"], c["extra"] = len(smp["people"]), over[0]
        c["A_all"], c["B_all"] = over[1]["A"], over[1]["B"]
        # motion of the people on the field: how many are moving, their typical speed, and
        # the three fastest (cutters, the mark, someone chasing the disc)
        min_h = SPEED_MIN_H * size_h
        v = sorted((p["speed"] for p in smp["people"] if p["on_field"] and p["speed"] is not None
                    and p["box"][3] - p["box"][1] >= min_h), reverse=True)
        c["moving"] = sum(1 for x in v if x > MOVING)
        c["speed"] = float(np.median(v)) if v else 0.0
        c["fastest"] = float(np.mean(v[:3])) if v else 0.0
        # the three fastest of the far players (of any size, however small): on the far side of
        # the field is where the play is, and nobody there is sitting on the sideline
        lo, hi = FAR_H[0] * size_h, FAR_H[1] * size_h
        far = sorted((p["speed"] for p in smp["people"] if p["on_field"] and p["speed"] is not None
                      and lo <= p["box"][3] - p["box"][1] < hi), reverse=True)
        c["far_speed"] = float(np.mean(far[:3])) if far else None
        sec = min(int(smp["t"]), n_sec - 1)
        for k in keys:
            if c[k] is not None:
                per_sec[k][sec].append(c[k])
    counts = {k: [round(float(np.mean(v)), 2 if k in ("speed", "fastest", "far_speed") else 1) if v else None
                  for v in vals] for k, vals in per_sec.items()}
    counts.update(ratings(counts))

    def lab_to_rgb(lab):
        px = np.uint8([[np.clip(lab, 0, 255)]])
        return cv2.cvtColor(px, cv2.COLOR_LAB2RGB)[0, 0].tolist()

    return {
        "version": VERSION, "sample_fps": sample_fps,
        "size": list(steps[0].get("size", (720, 1280))) if steps else None,   # frame (h, w) the boxes are in
        "teams": {"A": lab_to_rgb(centers[0]) if centers is not None else None,
                  "B": lab_to_rgb(centers[1]) if centers is not None else None,
                  "distinct": round(distinct, 1)},
        "counts": counts,
        "changes": crowd_changes(counts),
        "lines": lines,
        "samples": samples,
    }


def _median_5s(xs: list) -> list:
    out = []
    for i in range(len(xs)):
        w = [x for x in xs[max(0, i - 2):i + 3] if x is not None]
        out.append(round(float(np.median(w)), 2) if w else None)
    return out


def ratings(counts: dict) -> dict:
    """Per-second ratings from the counts:
    A_motion, B_motion: share of the team's players on the field (of those near enough to
      tell) who are moving, 0 to 1;
    far_speed_5s: the far players' speed (3 fastest, body heights/s) as a 5 s median, the
      steadier version of far_speed; above FAR_ACTIVE means play is on;
    crowd: 1 where a team has more than 7 on the field (5 s median), a hint that play might
      be stopped."""
    out = {}
    for k in "AB":
        out[f"{k}_motion"] = [None if m is None or (m + s_) == 0 else round(m / (m + s_), 2)
                              for m, s_ in zip(counts[f"{k}_moving"], counts[f"{k}_still"])]
    out["far_speed_5s"] = _median_5s(counts["far_speed"])
    # more than 7 of a team on the field (5 s median): people walking on after a score,
    # a crowd, a huddle. A hint that play might be stopped, not an answer.
    most = [None if a is None and b is None else max(a or 0, b or 0)
            for a, b in zip(counts.get("A_all", []), counts.get("B_all", []))]
    out["crowd"] = [None if v is None else int(v > PER_TEAM) for v in _median_5s(most)]
    return out


def ratings_at(result: dict, t0: float, t1: Optional[float] = None) -> dict:
    """The motion ratings at second t0, or averaged from t0 to t1."""
    c = result.get("counts", {})
    n = len(c.get("A", []))
    if not n or "far_speed_5s" not in c:
        return {}
    a = max(0, min(n - 1, int(t0)))
    b = a + 1 if t1 is None else max(a + 1, min(n, int(t1) + 1))

    def mean(key):
        xs = [x for x in c[key][a:b] if x is not None]
        return round(float(np.mean(xs)), 2) if xs else None
    out = {k: mean(k) for k in ("A_motion", "B_motion", "A_moving", "A_still", "B_moving", "B_still",
                                "far_speed", "far_speed_5s")}
    far = out["far_speed_5s"]
    out["far_label"] = "unknown" if far is None else ("play on" if far > FAR_ACTIVE else "calm")
    return out


def accuracy(counts: dict, points: list, edge: float = 3.0) -> dict:
    """How well far players' speed agrees with the game's points (pull to score = play on).

    Seconds inside a point should read "play on", seconds outside it "calm". Seconds within
    `edge` of a point's start or end are left out (the exact moment is hard to pin down), and
    so are seconds where no far player could be measured."""
    far = counts.get("far_speed_5s") or []
    inside = [False] * len(far)
    near_edge = [False] * len(far)
    for s, e in points:
        for t in range(max(0, int(s)), min(len(far), int(np.ceil(e)))):
            inside[t] = True
        for b in (s, e):
            for t in range(max(0, int(b - edge)), min(len(far), int(b + edge) + 1)):
                near_edge[t] = True
    res = {"in_points": [0, 0], "outside": [0, 0], "unmeasured": 0, "seconds": 0}
    for t, v in enumerate(far):
        if near_edge[t]:
            continue
        res["seconds"] += 1
        if v is None:
            res["unmeasured"] += 1
            continue
        key = "in_points" if inside[t] else "outside"
        right = (v > FAR_ACTIVE) == inside[t]
        res[key][0] += right
        res[key][1] += 1
    pct = lambda r: round(100 * r[0] / r[1]) if r[1] else None
    crowd = counts.get("crowd") or []
    flagged = [t for t, v in enumerate(crowd) if v and t < len(far) and not near_edge[t]]
    res_crowd = [sum(1 for t in flagged if not inside[t]), len(flagged)]
    return {"crowd_seconds": len(flagged), "crowd_outside": pct(res_crowd),"in_points_right": pct(res["in_points"]), "in_points_seconds": res["in_points"][1],
            "outside_right": pct(res["outside"]), "outside_seconds": res["outside"][1],
            "unmeasured": round(100 * res["unmeasured"] / res["seconds"]) if res["seconds"] else None,
            "points": len(points)}


def crowd_changes(counts: dict, window: int = 8) -> list[dict]:
    """Moments where the number of people in view jumps or drops a lot within a few seconds,
    more than 7 a side seem to be on the field (crowds walking on or off), or nobody on the
    field is running: a point probably just ended or is about to start. Hints, not answers.
    For "nobody running", `change` is how many seconds it lasted."""
    people = np.array([np.nan if v is None else v for v in counts["people"]], float)
    extra = np.array([np.nan if v is None else v for v in counts["extra"]], float)
    out = []
    n = len(people)
    for s in range(window, n - window):
        before, after = np.nanmean(people[s - window:s]), np.nanmean(people[s:s + window])
        if np.isnan(before) or np.isnan(after):
            continue
        jump = after - before
        if abs(jump) >= max(4, 0.35 * max(before, after)):
            out.append({"t": s, "kind": "influx" if jump > 0 else "exodus", "change": round(float(jump), 1)})
    # the crowd at the far edge and neighbouring fields always add a few "extras"; what counts
    # is clearly more than usual for this video, for a few seconds
    if np.isfinite(extra).any():
        usual = np.nanmedian(extra)
        ok = np.where(np.isnan(extra), usual, extra)
        smooth = np.convolve(ok, np.ones(3) / 3, mode="same")
        for s in range(n):
            if smooth[s] - usual >= 4:
                out.append({"t": s, "kind": "more than 7 a side", "change": round(float(smooth[s] - usual), 1)})
    # nobody running: in a point someone nearly always is (a cutter, the mark, a chase);
    # lineups, walking back after a score and timeouts are calm
    if "fastest" in counts:
        fast = np.array([np.nan if v is None else v for v in counts["fastest"]], float)
        if np.isfinite(fast).any():
            ok = np.where(np.isnan(fast), np.nanmedian(fast), fast)
            smooth = np.convolve(ok, np.ones(5) / 5, mode="same")
            calm = smooth < CALM
            s = 0
            while s < n:
                if calm[s]:
                    e = s
                    while e + 1 < n and calm[e + 1]:
                        e += 1
                    if e - s + 1 >= 3:
                        out.append({"t": s, "kind": "nobody running", "change": float(e - s + 1)})
                    s = e + 1
                else:
                    s += 1
    # one entry per burst: keep the strongest within 10 s
    out.sort(key=lambda e: -abs(e["change"]))
    kept = []
    for e in out:
        if all(abs(e["t"] - k["t"]) > 10 or e["kind"] != k["kind"] for k in kept):
            kept.append(e)
    return sorted(kept, key=lambda e: e["t"])


def boxes(result: dict, frame_hw: tuple[int, int]) -> dict:
    """The boxes of every sample, compactly, as shares of the frame (0-1), for drawing over the
    video: [t, [[x1, y1, x2, y2, team or None, why, track, moving], ...]] per sample."""
    h, w = result.get("size") or frame_hw
    out = []
    for smp in result.get("samples", []):
        people = []
        for p in smp["people"]:
            x1, y1, x2, y2 = p["box"]
            people.append([round(x1 / w, 4), round(y1 / h, 4), round(x2 / w, 4), round(y2 / h, 4),
                           p.get("team") if p.get("on_field") else None, p.get("why") or "",
                           p.get("track"), 1 if p.get("motion") == "moving" else 0])
        out.append([smp["t"], people])
    return {"sample_fps": result.get("sample_fps"), "teams": result.get("teams", {}), "samples": out}


def save(game_id: int, result: dict) -> Path:
    d = db.data_dir() / "players"
    d.mkdir(parents=True, exist_ok=True)
    p = d / f"{game_id}.json"
    p.write_text(json.dumps({k: v for k, v in result.items() if not k.startswith("_")}))
    storage.saved(p)
    return p


def load(game_id: int) -> Optional[dict]:
    p = db.data_dir() / "players" / f"{game_id}.json"
    return json.loads(p.read_text()) if storage.ensure_local(p) else None


OFF_LABEL = {"beside the camera": "near", "far edge": "far", "standing still": "still", "over 7": "8+",
             "sideline": "side"}


def draw(frame: np.ndarray, sample: dict, team_rgb: dict, lines: list = ()) -> np.ndarray:
    """Boxes colored by team (gray: not on the field, with why; yellow: team unsure).
    Moving players get a thick box and their speed; players not moving get only the box's
    corners; players too small to tell get a thin box."""
    out = frame.copy()
    for x1, y1, x2, y2 in lines:
        cv2.line(out, (int(x1), int(y1)), (int(x2), int(y2)), (0, 255, 0), 1)
    tally = {k: {"moving": 0, "still": 0, None: 0} for k in "AB"}
    for p in sample["people"]:
        x1, y1, x2, y2 = [int(v) for v in p["box"]]
        motion = p.get("motion")
        if not p["on_field"]:
            col, label = (140, 140, 140), OFF_LABEL.get(p.get("why"), "off")
        elif p["team"] == "A":
            col, label = (255, 200, 0), "A"         # cyan-blue
        elif p["team"] == "B":
            col, label = (255, 0, 255), "B"         # magenta
        else:
            col, label = (0, 220, 255), "?"         # yellow
        if p["on_field"] and p["team"] in tally:
            tally[p["team"]][motion] += 1
        if p["on_field"] and motion == "moving":
            label += f" {p['speed']:.1f}"
            cv2.rectangle(out, (x1, y1), (x2, y2), (0, 0, 0), 6)
            cv2.rectangle(out, (x1, y1), (x2, y2), col, 3)
        elif p["on_field"] and motion == "still":
            k = max(4, min(x2 - x1, y2 - y1) // 3)
            for cx, cy, dx, dy in ((x1, y1, 1, 1), (x2, y1, -1, 1), (x1, y2, 1, -1), (x2, y2, -1, -1)):
                for c, t in (((0, 0, 0), 4), (col, 2)):
                    cv2.line(out, (cx, cy), (cx + dx * k, cy), c, t)
                    cv2.line(out, (cx, cy), (cx, cy + dy * k), c, t)
        else:
            cv2.rectangle(out, (x1, y1), (x2, y2), (0, 0, 0), 3)
            cv2.rectangle(out, (x1, y1), (x2, y2), col, 1)
        cv2.putText(out, label, (x1, max(12, y1 - 4)), cv2.FONT_HERSHEY_SIMPLEX, 0.5, (0, 0, 0), 3)
        cv2.putText(out, label, (x1, max(12, y1 - 4)), cv2.FONT_HERSHEY_SIMPLEX, 0.5, (255, 255, 255), 1)
    head = [f"t={sample['t']:.1f}s"]
    for k in "AB":
        n = tally[k]
        head.append(f"{k}: {n['moving']} moving, {n['still']} not" + (f", {n[None]} far" if n[None] else ""))
    text = "   ".join(head)
    cv2.putText(out, text, (10, 30), cv2.FONT_HERSHEY_SIMPLEX, 0.8, (0, 0, 0), 5)
    cv2.putText(out, text, (10, 30), cv2.FONT_HERSHEY_SIMPLEX, 0.8, (255, 255, 255), 2)
    for i, k in enumerate("AB"):  # jersey color of each team
        if team_rgb.get(k):
            r, g, bl = team_rgb[k]
            cv2.rectangle(out, (10 + 70 * i, 42), (40 + 70 * i, 64), (int(bl), int(g), int(r)), -1)
            cv2.putText(out, k, (45 + 70 * i, 62), cv2.FONT_HERSHEY_SIMPLEX, 0.7, (255, 255, 255), 2)
    return out
