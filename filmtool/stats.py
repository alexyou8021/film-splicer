"""Team and player stats from points and tagged events.

Event conventions (team = who did it):
  goal       player = scorer, player2 = assist
  throwaway  player = thrower
  drop       player = receiver, player2 = thrower
  stall      player = thrower
  block      player = defender
"""
from __future__ import annotations

from collections import defaultdict

TURNOVERS = ("throwaway", "drop", "stall")


def assign_events(points: list[dict], events: list[dict]) -> dict[int | None, list[dict]]:
    """Map each event to the point whose [start, end] contains it (None if outside every point)."""
    out: dict[int | None, list[dict]] = defaultdict(list)
    for ev in events:
        pid = next((p["id"] for p in points if p["start"] <= ev["t"] <= p["end"]), None)
        out[pid].append(ev)
    return out


def annotate_points(points: list[dict], events: list[dict]) -> list[dict]:
    """Add scorer, effective line (inferred from who scored last), result, and running score."""
    by_point = assign_events(points, events)
    us = them = 0
    prev_scorer = None
    result = []
    for p in points:
        evs = by_point.get(p["id"], [])
        goal = next((e for e in evs if e["type"] == "goal"), None)
        scorer = goal["team"] if goal else None
        line = p.get("line")
        inferred = False
        if line is None and prev_scorer is not None:
            # The team that scored pulls next, so it plays defense.
            line = "D" if prev_scorer == "us" else "O"
            inferred = True
        if scorer == "us":
            us += 1
        elif scorer == "them":
            them += 1
        outcome = None
        if scorer and line:
            if line == "O":
                outcome = "hold" if scorer == "us" else "broken"
            else:
                outcome = "break" if scorer == "us" else "held"
        q = dict(p)
        q.update(
            scorer=scorer, effective_line=line, line_inferred=inferred, outcome=outcome,
            score_us=us, score_them=them,
            turnovers_us=sum(1 for e in evs if e["team"] == "us" and e["type"] in TURNOVERS),
            turnovers_them=sum(1 for e in evs if e["team"] == "them" and e["type"] in TURNOVERS),
        )
        result.append(q)
        prev_scorer = scorer  # only the immediately previous point tells us who pulls
    return result


def compute_stats(points: list[dict], events: list[dict]) -> dict:
    pts = annotate_points(points, events)
    team = {
        "score_us": pts[-1]["score_us"] if pts else 0,
        "score_them": pts[-1]["score_them"] if pts else 0,
        "points": len(pts),
        # denominators only count points with a known line and a tagged goal
        "o_points": sum(1 for p in pts if p["effective_line"] == "O" and p["scorer"]),
        "holds": sum(1 for p in pts if p["outcome"] == "hold"),
        "d_points": sum(1 for p in pts if p["effective_line"] == "D" and p["scorer"]),
        "breaks": sum(1 for p in pts if p["outcome"] == "break"),
        "turnovers_us": sum(1 for e in events if e["team"] == "us" and e["type"] in TURNOVERS),
        "turnovers_them": sum(1 for e in events if e["team"] == "them" and e["type"] in TURNOVERS),
        "blocks_us": sum(1 for e in events if e["team"] == "us" and e["type"] == "block"),
    }
    team["hold_pct"] = round(team["holds"] / team["o_points"], 3) if team["o_points"] else None
    team["break_pct"] = round(team["breaks"] / team["d_points"], 3) if team["d_points"] else None

    players: dict[str, dict] = defaultdict(lambda: defaultdict(int))

    def bump(num, key):
        if num:
            players[str(num)][key] += 1

    for e in events:
        if e["team"] != "us":
            continue
        t = e["type"]
        if t == "goal":
            bump(e["player"], "goals")
            bump(e["player2"], "assists")
        elif t == "throwaway":
            bump(e["player"], "throwaways")
        elif t == "drop":
            bump(e["player"], "drops")
        elif t == "stall":
            bump(e["player"], "stalls")
        elif t == "block":
            bump(e["player"], "blocks")

    keys = ("goals", "assists", "blocks", "throwaways", "drops", "stalls")
    table = []
    for num, s in players.items():
        row = {"player": num, **{k: s.get(k, 0) for k in keys}}
        row["plus_minus"] = row["goals"] + row["assists"] + row["blocks"] - row["throwaways"] - row["drops"] - row["stalls"]
        table.append(row)
    table.sort(key=lambda r: (-r["plus_minus"], _num_key(r["player"])))
    return {"team": team, "players": table, "points": pts}


def _num_key(s: str):
    return (0, int(s)) if s.isdigit() else (1, s)


def filter_events(events, type_=None, team=None, player=None):
    """Filter for playlists. type_ 'turnover' matches throwaway/drop/stall.
    player matches either player or player2 (e.g. assists, throwers on drops)."""
    out = []
    for e in events:
        if type_ and not (e["type"] == type_ or (type_ == "turnover" and e["type"] in TURNOVERS)):
            continue
        if team and e["team"] != team:
            continue
        if player and str(player) not in (str(e["player"] or ""), str(e["player2"] or "")):
            continue
        out.append(e)
    return out
