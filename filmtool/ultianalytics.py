"""Import game stats from UltiAnalytics and line them up with a game's video.

UltiAnalytics has no documented public API; this uses the same REST endpoints its
own web app uses (see github.com/ultianalytics/UltiAnalyticsWebApp):

    GET  /rest/view/team/{team}/games                    games list
    GET  /rest/view/team/{team}/game/{game}              one game, points in "pointsJson"
    POST /rest/view/team/{team}/authenticate/{password}  only for password-protected teams;
                                                         returns a key in the "iultimateauth" header

Times are whole seconds since 2001-01-01 UTC (Apple's reference date), recorded when
the stat keeper taps, so they trail the play by a few seconds. A point's start is the
tap of its first event (the pull; if the first event is a catch, the app subtracts
5 s to stand in for the pull) and its end is the last tap (normally the goal).

The stats clock and the camera clock never agree exactly, so after importing, the
stats are shifted to fit the video: by the time of one point the user gives, or
by sliding them until they overlap the game's points (or uploaded files) best.
"""
from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import numpy as np

from . import db, storage

BASE = "https://www.ultianalytics.com/rest/view"
APPLE_EPOCH = 978307200  # 2001-01-01 UTC in Unix seconds
TIMEOUT = 30
MAX_POINT = 30 * 60      # longer "points" are stat-keeping slips (the app forgot to end one)


class StatsError(Exception):
    pass


# ---------- fetching ----------

def _request(url: str, method: str = "GET", auth: Optional[str] = None):
    req = urllib.request.Request(url, method=method, headers={"Accept": "application/json",
                                                              "User-Agent": "filmtool"})
    if auth:
        req.add_header("iultimateauth", auth)
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            return r.headers, r.read()
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            raise StatsError("This team's stats need a password (or the password is wrong)") from e
        if e.code == 404:
            raise StatsError("UltiAnalytics doesn't know that team or game") from e
        raise StatsError(f"UltiAnalytics answered with error {e.code}") from e
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise StatsError(f"Can't reach UltiAnalytics: {getattr(e, 'reason', e)}") from e


def _q(s) -> str:
    return urllib.parse.quote(str(s), safe="")


def authenticate(team_id: str, password: str, base: str = BASE) -> str:
    headers, _ = _request(f"{base}/team/{_q(team_id)}/authenticate/{_q(password)}", method="POST")
    key = headers.get("iultimateauth")
    if not key:
        raise StatsError("UltiAnalytics didn't accept the password")
    return key


def _get_json(url: str, auth: Optional[str]):
    _, body = _request(url, auth=auth)
    try:
        return json.loads(body)
    except ValueError as e:
        raise StatsError("UltiAnalytics sent something that isn't game data") from e


def list_games(team_id: str, password: Optional[str] = None, base: str = BASE) -> list[dict]:
    auth = authenticate(team_id, password, base) if password else None
    games = _get_json(f"{base}/team/{_q(team_id)}/games", auth)
    out = [summarize(g) for g in games]
    return sorted(out, key=lambda g: g["date"] or "", reverse=True)


def fetch_game(team_id: str, game_id: str, password: Optional[str] = None, base: str = BASE) -> dict:
    auth = authenticate(team_id, password, base) if password else None
    return _get_json(f"{base}/team/{_q(team_id)}/game/{_q(game_id)}", auth)


# ---------- parsing ----------

def _unix(apple_seconds) -> Optional[float]:
    try:
        v = float(apple_seconds)
    except (TypeError, ValueError):
        return None
    return v + APPLE_EPOCH if v > 0 else None


def _iso(unix: Optional[float]) -> Optional[str]:
    return datetime.fromtimestamp(unix, timezone.utc).isoformat() if unix else None


def summarize(g: dict) -> dict:
    ms = g.get("msSinceEpoch")
    return {
        "id": str(g.get("gameId", "")),
        "opponent": g.get("opponentName") or "",
        "tournament": g.get("tournamentName") or "",
        "ours": g.get("ours"), "theirs": g.get("theirs"),
        "date": _iso(ms / 1000) if isinstance(ms, (int, float)) and ms > 0 else (g.get("timestamp") or None),
    }


def parse_game(raw: dict) -> dict:
    """Points with Unix start/end times, line, score after the point, and plays."""
    try:
        points_raw = raw["pointsJson"]
        points_raw = json.loads(points_raw) if isinstance(points_raw, str) else points_raw
    except (KeyError, ValueError) as e:
        raise StatsError("This game has no point data") from e
    points, prev = [], (0, 0)
    for p in points_raw:
        start, end = _unix(p.get("startSeconds")), _unix(p.get("endSeconds"))
        summary = p.get("summary") or {}
        score = summary.get("score") or {}
        ours, theirs = score.get("ours", prev[0]), score.get("theirs", prev[1])
        scorer = "us" if ours > prev[0] else "them" if theirs > prev[1] else None
        prev = (ours, theirs)
        plays = []
        for e in p.get("events") or []:
            plays.append({
                "t": _unix(e.get("timestamp")),
                "type": e.get("type"),          # Offense / Defense
                "action": e.get("action"),      # Pull, Catch, Drop, Throwaway, D, Goal, ...
                "passer": e.get("passer"), "receiver": e.get("receiver"), "defender": e.get("defender"),
                "hangtime": (e.get("details") or {}).get("hangtime"),
            })
        if start is None or end is None or end < start or end - start > MAX_POINT:
            continue  # no usable times
        points.append({"start": start, "end": end, "line": summary.get("lineType"),
                       "ours": ours, "theirs": theirs, "scorer": scorer, "plays": plays})
    if not points:
        raise StatsError("This game has no points with times")
    return {**summarize(raw), "points": points}


# ---------- lining up with the video ----------

def _mask(intervals, length: int) -> np.ndarray:
    m = np.zeros(length, bool)
    for a, b in intervals:
        a, b = max(0, int(round(a))), min(length, int(round(b)))
        if b > a:
            m[a:b] = True
    return m


def align(stats_points: list[dict], reference: list[tuple[float, float]], duration: float,
          guess: Optional[float] = None) -> dict:
    """Find the Unix time of video second 0 that best overlaps stats points with `reference`.

    reference: video-time intervals believed to be points (detected or corrected points,
    or the uploaded files when each file is a point). Returns offset, how well they
    overlap (0-1, intersection over union) and how clearly this offset beats the
    next best one more than 30 s away.
    """
    first = min(p["start"] for p in stats_points)
    span = int(np.ceil(max(p["end"] for p in stats_points) - first)) + 1
    n = int(np.ceil(duration)) + 1
    ref = _mask(reference, n).astype(float)
    sts = _mask([(p["start"] - first, p["end"] - first) for p in stats_points], span).astype(float)
    if ref.sum() == 0:
        raise StatsError("Nothing to line the stats up with: analyze the game or mark a point first")
    # overlap[k] = how many seconds overlap when stats second 0 sits at video second k - (span - 1)
    overlap = np.correlate(np.pad(ref, (span - 1, span - 1)), sts, mode="valid")
    shifts = np.arange(len(overlap)) - (span - 1)
    # Intersection over union against all of the stats' points. Counting only the stats
    # inside the video would reward pushing awkward points off the ends of the video.
    iou = overlap / (ref.sum() + sts.sum() - overlap + 1e-9)
    if guess is not None:  # prefer offsets near the camera clock when scores tie
        near = np.abs((first - shifts) - guess)
        iou = iou - 1e-9 * near
    k = int(np.argmax(iou))
    far = np.abs(shifts - shifts[k]) > 30
    runner_up = float(iou[far].max()) if far.any() else 0.0
    return {"offset": float(first - shifts[k]), "overlap": round(float(iou[k]), 3),
            "margin": round(float(iou[k]) - runner_up, 3), "method": "overlap"}


def to_video(stats_points: list[dict], offset: float, duration: float) -> list[tuple[float, float]]:
    """Stats points in video seconds, keeping those that are (partly) in the video."""
    out = []
    for p in stats_points:
        a, b = p["start"] - offset, p["end"] - offset
        if b > 0 and a < duration:
            out.append((round(max(0.0, a), 1), round(min(duration, b), 1)))
    return out


# ---------- saving ----------

def _path(game_id: int) -> Path:
    d = db.data_dir() / "stats"
    d.mkdir(parents=True, exist_ok=True)
    return d / f"{game_id}.json"


def load(game_id: int) -> Optional[dict]:
    p = _path(game_id)
    return json.loads(p.read_text()) if storage.ensure_local(p) else None


def save(game_id: int, data: dict) -> None:
    _path(game_id).write_text(json.dumps(data))
    storage.saved(_path(game_id))


def delete(game_id: int) -> None:
    storage.removed(_path(game_id))


def reference_points(conn, game: dict) -> tuple[list[tuple[float, float]], str]:
    """What to line stats up against: the game's points, else its uploaded files."""
    pts = [(p["start"], p["end"]) for p in db.get_points(conn, game["id"])]
    if pts:
        return pts, "points"
    starts = json.loads(game.get("chunk_starts") or "[]")
    if starts:
        edges = [0.0, *starts, float(game["duration"])]
        return list(zip(edges[:-1], edges[1:])), "files"
    return [], "none"


def import_game(conn, game_id: int, parsed: dict, team_id: str = "",
                sync: Optional[tuple[int, float]] = None, offset: Optional[float] = None) -> dict:
    """Attach parsed stats to a game and line them up with its video.

    sync=(n, t): stats point n (1-based) starts at video second t.
    offset: Unix time of video second 0, if already known.
    """
    game = db.get_game(conn, game_id)
    if not game:
        raise StatsError("Game not found")
    duration = float(game["duration"] or 0)
    pts = parsed["points"]
    if offset is not None:
        al = {"offset": float(offset), "overlap": None, "margin": None, "method": "given"}
    elif sync is not None:
        n, t = sync
        if not 1 <= n <= len(pts):
            raise StatsError(f"The stats have points 1 to {len(pts)}")
        al = {"offset": pts[n - 1]["start"] - t, "overlap": None, "margin": None,
              "method": f"point {n} starts at {t:.0f} s"}
    else:
        ref, kind = reference_points(conn, game)
        guess = _guess_offset(game)
        al = align(pts, ref, duration, guess)
        al["method"] = f"overlap with {kind}"
    data = {"team_id": team_id, "game": parsed, "alignment": al,
            "imported": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    save(game_id, data)
    return summary(conn, game_id)


def _guess_offset(game: dict) -> Optional[float]:
    rec = game.get("recorded_at")
    if not rec:
        return None
    try:
        return datetime.fromisoformat(rec).timestamp()
    except ValueError:
        return None


def summary(conn, game_id: int) -> Optional[dict]:
    """The imported stats in video time, and how the game's points compare with them."""
    from .points import evaluate
    data = load(game_id)
    if not data:
        return None
    game = db.get_game(conn, game_id)
    duration = float(game["duration"] or 0)
    off = data["alignment"]["offset"]
    g = data["game"]
    in_video = []
    for i, p in enumerate(g["points"], 1):
        a, b = p["start"] - off, p["end"] - off
        if b > 0 and a < duration:
            in_video.append({"n": i, "start": round(max(0.0, a), 1), "end": round(min(duration, b), 1),
                             "line": p["line"], "scorer": p["scorer"], "ours": p["ours"], "theirs": p["theirs"],
                             "goals": [round(e["t"] - off, 1) for e in p["plays"]
                                       if e["action"] in ("Goal", "Callahan") and e["t"]]})
    current = [(p["start"], p["end"]) for p in db.get_points(conn, game_id)]
    truth = [(p["start"], p["end"]) for p in in_video]
    return {
        "game": {k: g[k] for k in ("id", "opponent", "tournament", "ours", "theirs", "date")},
        "alignment": data["alignment"], "imported": data["imported"],
        "points_in_stats": len(g["points"]), "points": in_video,
        "compare": evaluate(current, truth, tol=15) if current and truth else None,
    }


def labels_csv(conn, game_id: int) -> str:
    """The stats' points in video time, as a start,end labels file for `filmtool eval`."""
    s = summary(conn, game_id)
    if not s:
        raise StatsError("No stats imported for this game")
    rows = ["start,end"] + [f"{p['start']:.1f},{p['end']:.1f}" for p in s["points"]]
    return "\n".join(rows) + "\n"
