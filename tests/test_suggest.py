import numpy as np
import pytest

from filmtool import db
from filmtool.analyze import analyze_game
from filmtool.ingest import ingest
from filmtool.suggest import direction_runs, resolve_teams, suggest

from . import synth


# ---------- signal-level rules ----------

def test_direction_runs_ignore_short_swings_and_merge():
    sign = np.array([1] * 8 + [-1] * 2 + [1] * 6 + [0] * 3 + [-1] * 9)
    assert direction_runs(sign, 100) == [(1, 100, 116), (-1, 119, 128)]


def fake_activity(n, segments):
    """pan_x follows the given (start, end, direction) segments; pan is its size."""
    pan_x = np.zeros(n)
    for s, e, d in segments:
        pan_x[s:e] = 40 * d
    return {"pan_x": pan_x.tolist(), "pan": np.abs(pan_x).tolist(), "motion": np.abs(pan_x).tolist()}


def test_hold_and_break_from_directions():
    # point 1: pull right, attack left, then right (turnover), then left (turnover): hold
    # point 2: pull left, attack right, then left (turnover): break
    act = fake_activity(200, [(10, 14, 1), (14, 30, -1), (30, 42, 1), (42, 54, -1),
                              (110, 114, -1), (114, 130, 1), (130, 146, -1)])
    sugs, notes = suggest(act, [(10, 56), (110, 148)])
    assert notes == []
    goals = [s for s in sugs if s.type == "goal"]
    assert [g.detail["outcome"] for g in goals] == ["hold", "break"]
    turns = [s for s in sugs if s.type == "turnover"]
    assert [round(s.t) for s in turns] == [30, 42, 130]


def test_still_camera_gives_a_note_not_guesses():
    act = {"pan_x": [0.1] * 100, "pan": [0.1] * 100, "motion": [5.0] * 100}
    sugs, notes = suggest(act, [(10, 60)])
    assert sugs == [] and "hardly pans" in notes[0]


def test_resolve_teams_chains_lines_and_scorers():
    points = [{"id": 1, "start": 0, "end": 50, "line": "O"},
              {"id": 2, "start": 60, "end": 110, "line": None},
              {"id": 3, "start": 120, "end": 170, "line": None}]
    sugs = [
        {"id": 10, "point_id": 1, "type": "turnover", "t": 20, "status": "open", "detail": {}},
        {"id": 11, "point_id": 1, "type": "turnover", "t": 30, "status": "open", "detail": {}},
        {"id": 12, "point_id": 1, "type": "goal", "t": 48, "status": "open", "detail": {"outcome": "hold"}},
        {"id": 13, "point_id": 2, "type": "goal", "t": 108, "status": "open", "detail": {"outcome": "break"}},
        {"id": 14, "point_id": 3, "type": "goal", "t": 168, "status": "open", "detail": {"outcome": "hold"}},
    ]
    r = resolve_teams(points, sugs, [])
    # we were on O and held; then on D and broke; then on D and they held
    assert r["suggestions"] == {10: "us", 11: "them", 12: "us", 13: "us", 14: "them"}
    assert [r["points"][i]["line"] for i in (1, 2, 3)] == ["O", "D", "D"]
    # a tagged goal overrides the suggestion and changes what follows
    r = resolve_teams(points, sugs, [{"type": "goal", "team": "them", "t": 100}])
    assert r["points"][2]["scorer"] == "them" and r["points"][3]["line"] == "O"


def test_unknown_first_line_leaves_teams_blank():
    points = [{"id": 1, "start": 0, "end": 50, "line": None}]
    sugs = [{"id": 1, "point_id": 1, "type": "goal", "t": 48, "status": "open", "detail": {"outcome": "hold"}}]
    assert resolve_teams(points, sugs, [])["suggestions"] == {1: None}


# ---------- end to end on a synthetic game ----------

@pytest.fixture(scope="module")
def analyzed(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("synth")
    mp = pytest.MonkeyPatch()
    mp.setenv("FILMTOOL_DATA", str(tmp / "data"))
    video = tmp / "game.mp4"
    truth = synth.render(synth.SCRIPT, video)
    conn = db.connect()
    gid = ingest(conn, [str(video)]).game_id
    summary = analyze_game(conn, gid)
    yield conn, gid, truth, summary
    mp.undo()


def test_synthetic_points_found(analyzed):
    conn, gid, truth, summary = analyzed
    pts = db.get_points(conn, gid)
    assert len(pts) == len(truth) == 3
    for p, tr in zip(pts, truth):
        assert abs(p["start"] - tr["start"]) <= 4 and abs(p["end"] - tr["end"]) <= 5


def test_synthetic_turnovers_and_outcomes(analyzed):
    conn, gid, truth, _ = analyzed
    sugs = db.get_suggestions(conn, gid)
    goals = [s for s in sugs if s["type"] == "goal"]
    assert [g["detail"]["outcome"] for g in goals] == [tr["outcome"] for tr in truth]
    found = sorted(s["t"] for s in sugs if s["type"] == "turnover")
    expected = sorted(t for tr in truth for t in tr["turnovers"])
    assert len(found) == len(expected)
    assert all(abs(f - e) <= 4 for f, e in zip(found, expected))


def test_synthetic_scorers_after_setting_first_line(analyzed):
    conn, gid, _, _ = analyzed
    pts = db.get_points(conn, gid)
    pts[0]["line"] = "O"
    r = resolve_teams(pts, db.get_suggestions(conn, gid), [])
    assert [r["points"][p["id"]]["scorer"] for p in pts] == ["us", "us", "them"]


def test_reanalysis_keeps_decisions(analyzed):
    conn, gid, _, _ = analyzed
    first = next(s for s in db.get_suggestions(conn, gid) if s["type"] == "turnover")
    conn.execute("UPDATE suggestions SET status='dismissed' WHERE id=?", (first["id"],))
    conn.commit()
    analyze_game(conn, gid)
    sugs = db.get_suggestions(conn, gid)
    near = [s for s in sugs if s["type"] == "turnover" and abs(s["t"] - first["t"]) < 3]
    assert len(near) == 1 and near[0]["status"] == "dismissed"
