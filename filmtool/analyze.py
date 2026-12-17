"""Analysis after ingestion: motion signals, points, and suggestions."""
from __future__ import annotations

import json
from typing import Callable, Optional

from . import db
from .activity import combined_signal, compute_activity
from .points import detect_points
from .suggest import suggest


def analyze_game(conn, game_id: int, recompute: bool = False,
                 progress: Optional[Callable[[float], None]] = None,
                 min_gap: int = 12, min_point: int = 15) -> dict:
    g = db.get_game(conn, game_id)
    if not g or g["status"] != "ready":
        raise ValueError(f"Game {game_id} isn't ready")
    cache = db.analysis_dir() / f"{game_id}.json"
    activity = None
    if cache.exists() and not recompute:
        activity = json.loads(cache.read_text())
        if "pan_x" not in activity:
            activity = None  # older cache without direction data
    if activity is None:
        activity = compute_activity(g["path"], progress=progress)
        cache.write_text(json.dumps(activity))
    segments = detect_points(combined_signal(activity), min_gap=min_gap, min_point=min_point)
    suggestions, notes = suggest(activity, segments)
    db.save_analysis(conn, game_id, segments, suggestions)
    counts = {t: sum(1 for s in suggestions if s.type == t) for t in ("pull", "turnover", "goal")}
    return {"points": len(segments), "suggestions": counts, "notes": notes}


def load_activity(game_id: int) -> Optional[dict]:
    p = db.analysis_dir() / f"{game_id}.json"
    return json.loads(p.read_text()) if p.exists() else None
