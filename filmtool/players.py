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

from . import db
from .activity import camera_shift
from .video import iter_frames_bgr, probe

MODEL_URL = "https://github.com/Megvii-BaseDetection/YOLOX/releases/download/0.1.1rc0/yolox_s.onnx"
SIZE = 640
MIN_SCORE = 0.35
TOO_CLOSE = 0.30        # box taller than this share of the frame: beside the camera, on the sideline
FAR_EDGE = 10           # px: feet this close to where the grass ends: beyond the field
SAMPLE_FPS = 2.0
VERSION = 1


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

def analyze_players(path: str, sample_fps: float = SAMPLE_FPS, detector: Optional[Detector] = None,
                    progress: Optional[Callable[[float], None]] = None, keep_frames: tuple = ()) -> dict:
    duration = probe(path)["duration"]
    det = detector or Detector()
    tracks: list[Track] = []
    samples = []      # (step, time, [(track id, box, on_field, why)])
    frames = {}
    prev_small = None
    next_id = 0
    for step, (t, frame) in enumerate(iter_frames_bgr(path, sample_fps)):
        small = cv2.cvtColor(cv2.resize(frame, (320, 180)), cv2.COLOR_BGR2GRAY)
        shift = (0.0, 0.0)
        if prev_small is not None:
            sx, sy = camera_shift(prev_small, small, np.zeros((180, 320, 2), np.float32))
            shift = (sx * frame.shape[1] / 320, sy * frame.shape[0] / 180)
        prev_small = small
        boxes, _ = det.people(frame)
        top = grass_top(frame)
        live = [tr for tr in tracks if step - tr.last <= 3]
        matched = _match(live, boxes, shift, step)
        seen = []
        for bi, b in enumerate(boxes):
            if bi in matched:
                tr = live[matched[bi]]
            else:
                tr = Track(next_id, b, step)
                next_id += 1
                tracks.append(tr)
            tr.box, tr.last = b, step
            ok, why = on_field(b, frame.shape[0], top)
            tr.on_field.append(ok)
            c = jersey_color(frame, b) if ok else None
            if c is not None:
                tr.colors.append(c)
            seen.append((tr.id, b.round(1).tolist(), ok, why))
        samples.append((step, round(t, 2), seen))
        if any(abs(t - k) < 0.5 / sample_fps for k in keep_frames):
            frames[round(t, 2)] = frame.copy()
        if progress and duration:
            progress(min(1.0, t / duration))

    # teams: cluster the tracks' typical jersey colors (one vote per track, not per frame)
    by_id = {tr.id: tr for tr in tracks}
    track_colors = {tr.id: np.median(tr.colors, 0) for tr in tracks if len(tr.colors) >= 2}
    teams, distinct = {}, 0.0
    centers = None
    if len(track_colors) >= 4:
        ids = list(track_colors)
        centers, distinct = two_teams(np.array([track_colors[i] for i in ids]))
        for i in ids:
            d = np.linalg.norm(centers - track_colors[i], axis=1)
            # too far from both colors, or right between them: don't guess
            teams[i] = int(np.argmin(d)) if d.min() < 0.6 * distinct and d.max() > 1.3 * d.min() else None
        # name the teams "A" (more players seen) and "B"
        counts = [sum(1 for v in teams.values() if v == k) for k in (0, 1)]
        order = [0, 1] if counts[0] >= counts[1] else [1, 0]
        teams = {i: (None if v is None else "AB"[order.index(v)]) for i, v in teams.items()}
        centers = centers[order]

    n_sec = int(np.ceil(duration)) or 1
    per_sec = {k: [[] for _ in range(n_sec)] for k in ("A", "B", "unknown", "off")}
    for step, t, seen in samples:
        c = {"A": 0, "B": 0, "unknown": 0, "off": 0}
        for tid, _, ok, _ in seen:
            c["off" if not ok else (teams.get(tid) or "unknown")] += 1
        s = min(int(t), n_sec - 1)
        for k in c:
            per_sec[k][s].append(c[k])
    counts = {k: [round(float(np.mean(v)), 1) if v else None for v in vals] for k, vals in per_sec.items()}

    def lab_to_rgb(lab):
        px = np.uint8([[np.clip(lab, 0, 255)]])
        return cv2.cvtColor(px, cv2.COLOR_LAB2RGB)[0, 0].tolist()

    return {
        "version": VERSION, "sample_fps": sample_fps,
        "teams": {"A": lab_to_rgb(centers[0]) if centers is not None else None,
                  "B": lab_to_rgb(centers[1]) if centers is not None else None,
                  "distinct": round(distinct, 1)},
        "counts": counts,
        "samples": [{"t": t, "people": [{"track": tid, "box": b, "on_field": ok, "why": why,
                                          "team": teams.get(tid) if ok else None}
                                         for tid, b, ok, why in seen]} for _, t, seen in samples],
        "_frames": frames,
    }


def save(game_id: int, result: dict) -> Path:
    d = db.data_dir() / "players"
    d.mkdir(parents=True, exist_ok=True)
    p = d / f"{game_id}.json"
    p.write_text(json.dumps({k: v for k, v in result.items() if not k.startswith("_")}))
    return p


def load(game_id: int) -> Optional[dict]:
    p = db.data_dir() / "players" / f"{game_id}.json"
    return json.loads(p.read_text()) if p.exists() else None


def draw(frame: np.ndarray, sample: dict, team_rgb: dict) -> np.ndarray:
    """Boxes colored by team (gray: not on the field, white: team unsure)."""
    out = frame.copy()
    for p in sample["people"]:
        x1, y1, x2, y2 = [int(v) for v in p["box"]]
        if not p["on_field"]:
            col, label = (140, 140, 140), "off"
        elif p["team"] == "A":
            col, label = (255, 200, 0), "A"         # cyan-blue
        elif p["team"] == "B":
            col, label = (255, 0, 255), "B"         # magenta
        else:
            col, label = (0, 220, 255), "?"         # yellow
        cv2.rectangle(out, (x1, y1), (x2, y2), (0, 0, 0), 4)
        cv2.rectangle(out, (x1, y1), (x2, y2), col, 2)
        cv2.putText(out, label, (x1, max(12, y1 - 4)), cv2.FONT_HERSHEY_SIMPLEX, 0.5, (0, 0, 0), 3)
        cv2.putText(out, label, (x1, max(12, y1 - 4)), cv2.FONT_HERSHEY_SIMPLEX, 0.5, (255, 255, 255), 1)
    a = sum(1 for p in sample["people"] if p["on_field"] and p["team"] == "A")
    b = sum(1 for p in sample["people"] if p["on_field"] and p["team"] == "B")
    cv2.putText(out, f"t={sample['t']:.1f}s  on field: A {a}  B {b}", (10, 30),
                cv2.FONT_HERSHEY_SIMPLEX, 0.9, (0, 0, 0), 5)
    cv2.putText(out, f"t={sample['t']:.1f}s  on field: A {a}  B {b}", (10, 30),
                cv2.FONT_HERSHEY_SIMPLEX, 0.9, (255, 255, 255), 2)
    for i, k in enumerate("AB"):  # jersey color of each team
        if team_rgb.get(k):
            r, g, bl = team_rgb[k]
            cv2.rectangle(out, (10 + 70 * i, 42), (40 + 70 * i, 64), (int(bl), int(g), int(r)), -1)
            cv2.putText(out, k, (45 + 70 * i, 62), cv2.FONT_HERSHEY_SIMPLEX, 0.7, (255, 255, 255), 2)
    return out
