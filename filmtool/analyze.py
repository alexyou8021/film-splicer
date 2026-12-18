"""Analysis after ingestion: motion signals, points, and suggestions."""
from __future__ import annotations

import json
import os
from typing import Callable, Optional

from . import db, storage
from .activity import VERSION, activity_score, compute_activity
from .points import detect_points
from .suggest import suggest

DEFAULTS = {"sensitivity": 0.5, "min_gap": 25, "min_point": 15}


def _cache(game_id: int):
    return db.analysis_dir() / f"{game_id}.json"


def load_activity(game_id: int) -> Optional[dict]:
    p = _cache(game_id)
    return json.loads(p.read_text()) if storage.ensure_local(p) else None


def analyze_game(conn, game_id: int, recompute: bool = False,
                 progress: Optional[Callable[[float], None]] = None, **settings) -> dict:
    """Measure motion (unless already measured), then find points and suggestions.

    settings: sensitivity (0..1), min_gap, min_point. Missing ones keep the
    game's last settings, or the defaults.
    """
    g = db.get_game(conn, game_id)
    if not g or g["status"] != "ready":
        raise ValueError(f"Game {game_id} isn't ready")
    activity = None if recompute else load_activity(game_id)
    if activity is not None and activity.get("version") != VERSION:
        activity = None  # measured by an older version: measure again
    if activity is None:
        video = storage.local_video(g)
        if not video:
            raise ValueError(f"Game {game_id}'s video file is missing")
        activity = compute_activity(video, progress=progress)
    return detect_and_save(conn, game_id, activity, **settings)


def detect_and_save(conn, game_id: int, activity: dict, **settings) -> dict:
    g = db.get_game(conn, game_id)
    used = {**DEFAULTS, **activity.get("settings", {}),
            **{k: v for k, v in settings.items() if v is not None}}
    score, weights = activity_score(activity)
    splits = sorted(set(activity.get("cuts", [])) | set(json.loads(g.get("chunk_starts") or "[]")))
    det = detect_points(score, sensitivity=used["sensitivity"], min_gap=int(used["min_gap"]),
                        min_point=int(used["min_point"]), splits=splits)
    suggestions, notes = suggest(activity, det.points)
    db.save_analysis(conn, game_id, det.points, suggestions)
    if not det.points:
        notes = ["No clear pattern of quiet and busy stretches was found. "
                 "Try a higher sensitivity, or mark points by hand."] + notes
    activity.update(
        settings=used, score=[round(float(v), 4) for v in score],
        smoothed=[round(float(v), 4) for v in det.smoothed], weights=weights, splits=splits,
        levels={"quiet": det.quiet, "active": det.active, "enter": det.enter, "exit": det.exit},
        auto_points=det.points,
    )
    _cache(game_id).write_text(json.dumps(activity))
    storage.saved(_cache(game_id))
    counts = {t: sum(1 for s in suggestions if s.type == t) for t in ("pull", "turnover", "goal")}
    return {"points": len(det.points), "suggestions": counts, "notes": notes, "settings": used}


def players_enabled() -> bool:
    """People detection runs as part of Analyze unless FILMTOOL_PLAYERS=0."""
    return os.environ.get("FILMTOOL_PLAYERS", "1") not in ("0", "false", "no", "off")


def find_players(conn, game_id: int, recompute: bool = False,
                 progress: Optional[Callable[[float], None]] = None) -> dict:
    """Detect and count players (the slow part of Analyze: about 2 CPU-seconds per second of
    video). A result from the current version is kept unless recompute."""
    from . import players
    old = None if recompute else players.load(game_id)
    if old is not None and old.get("version") == players.VERSION:
        return {"reused": True}
    g = db.get_game(conn, game_id)
    video = storage.local_video(g)
    if not video:
        raise ValueError(f"Game {game_id}'s video file is missing")
    r = players.analyze_players(video, progress=progress)
    players.save(game_id, r)
    return {"reused": False, "samples": len(r["samples"])}


def redetect(conn, game_id: int, **settings) -> dict:
    """Find points again with new settings, reusing the measured motion (fast)."""
    activity = load_activity(game_id)
    if activity is None or activity.get("version") != VERSION:
        raise LookupError("This game hasn't been analyzed yet")
    return detect_and_save(conn, game_id, activity, **settings)


def activity_at(activity: dict, t0: float, t1: Optional[float] = None) -> dict:
    """Activity around a time, or averaged over a range [t0, t1].

    score is 0 for this video's typical quiet level and about 1 for its busy
    level; the label says how it compares with the point thresholds.
    """
    score = activity.get("smoothed") or activity.get("score") or []
    n = len(score)
    if not n:
        return {}
    a = max(0, min(n - 1, int(t0)))
    b = a + 1 if t1 is None else max(a + 1, min(n, int(t1) + 1))
    lv = activity.get("levels", {})
    span = (lv.get("active", 1) - lv.get("quiet", 0)) or 1

    def mean(key):
        xs = activity.get(key) or []
        return round(sum(xs[a:b]) / max(1, len(xs[a:b])), 4) if xs else None

    raw = mean("smoothed") if activity.get("smoothed") else mean("score")
    level = (raw - lv.get("quiet", 0)) / span if raw is not None else None
    if raw is None or not lv:
        label = "unknown"
    elif raw >= lv["enter"]:
        label = "busy"
    elif raw >= lv["exit"]:
        label = "in between"
    else:
        label = "quiet"
    in_point = any(s <= t0 < e for s, e in activity.get("auto_points", []))
    return {
        "from": a, "to": b, "level": round(level, 3) if level is not None else None, "label": label,
        "in_detected_point": in_point,
        "signals": {k: mean(k) for k in ("motion", "pan", "area_1", "area_2", "area_4", "area_8")},
        "weights": activity.get("weights", {}),
    }
