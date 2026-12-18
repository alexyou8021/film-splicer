import time

import pytest
from fastapi.testclient import TestClient

from filmtool.server import create_app

from . import synth


@pytest.fixture(scope="module")
def game(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("api")
    mp = pytest.MonkeyPatch()
    mp.setenv("FILMTOOL_DATA", str(tmp / "data"))
    mp.delenv("FILMTOOL_TOKEN", raising=False)
    mp.setenv("FILMTOOL_PLAYERS", "0")   # people detection has its own test below
    video = tmp / "game.mp4"
    synth.render(synth.SCRIPT, video)
    with TestClient(create_app()) as c:
        uid = c.post("/api/uploads").json()["upload_id"]
        c.put(f"/api/uploads/{uid}/files/0", params={"name": "game.mp4"}, content=video.read_bytes())
        job = c.post(f"/api/uploads/{uid}/ingest", json={"name": "Synth"}).json()
        stages = set()
        for _ in range(600):
            j = c.get(f"/api/jobs/{job['id']}").json()
            stages.add(j["stage"])
            if j["status"] in ("done", "failed"):
                break
            time.sleep(0.1)
        assert j["status"] == "done", j
        gid = j["result"]["game_id"]
        before = next(g for g in c.get("/api/games").json() if g["id"] == gid)
        # analysis is a separate step, started on its own
        a = c.post(f"/api/games/{gid}/analyze").json()
        during = next(g for g in c.get("/api/games").json() if g["id"] == gid)
        for _ in range(600):
            a = c.get(f"/api/jobs/{a['id']}").json()
            if a["status"] in ("done", "failed"):
                break
            time.sleep(0.1)
        assert a["status"] == "done", a
        j["analysis_job"], j["before"], j["during"] = a, before, during
        yield c, j, stages
    mp.undo()


def detail(c, gid):
    return c.get(f"/api/games/{gid}").json()


def test_upload_only_merges_and_analysis_is_separate(game):
    c, job, stages = game
    assert "analysis" not in job["result"] and "analyzing" not in stages
    assert job["before"]["analyzed"] is False and job["before"]["point_count"] == 0
    assert job["during"]["analysis"] is not None
    a = job["analysis_job"]["result"]["analysis"]
    assert a["points"] == 3 and a["suggestions"]["goal"] == 3 and a["suggestions"]["turnover"] == 3
    g = next(g for g in c.get("/api/games").json() if g["id"] == job["result"]["game_id"])
    assert g["analyzed"] is True and g["point_count"] == 3 and g["analysis"] is None
    assert len(c.get(f"/api/games/{job['result']['game_id']}/activity").json()["pan_x"]) > 100


def test_teams_unknown_until_first_line_set(game):
    c, job, _ = game
    gid = job["result"]["game_id"]
    d = detail(c, gid)
    assert all(s["team"] is None for s in d["suggestions"])
    goal = next(s for s in d["suggestions"] if s["type"] == "goal")
    assert c.post(f"/api/suggestions/{goal['id']}/accept", json={}).status_code == 400

    assert c.patch(f"/api/points/{d['points'][0]['id']}", json={"line": "O"}).status_code == 200
    d = detail(c, gid)
    assert [p["scorer"] for p in d["points"]] == ["us", "us", "them"]
    assert [p["line"] for p in d["points"]] == ["O", "D", "D"]
    assert (d["points"][-1]["score_us"], d["points"][-1]["score_them"]) == (2, 1)


def test_accept_dismiss_and_undo(game):
    c, job, _ = game
    gid = job["result"]["game_id"]
    d = detail(c, gid)
    turnover = next(s for s in d["suggestions"] if s["type"] == "turnover")
    goal = next(s for s in d["suggestions"] if s["type"] == "goal")

    assert c.post(f"/api/suggestions/{turnover['id']}/accept", json={"event_type": "drop"}).status_code == 200
    assert c.post(f"/api/suggestions/{goal['id']}/accept", json={}).status_code == 200
    d = detail(c, gid)
    types = sorted((e["type"], e["team"]) for e in d["events"])
    assert types == [("drop", turnover["team"] or "us"), ("goal", "us")]
    assert c.post(f"/api/suggestions/{goal['id']}/accept", json={}).status_code == 409

    # undo removes the tag again
    assert c.post(f"/api/suggestions/{goal['id']}/reopen").status_code == 200
    assert [e["type"] for e in detail(c, gid)["events"]] == ["drop"]

    # dismissing a goal: that point has no scorer, so the next line is unknown again
    assert c.post(f"/api/suggestions/{goal['id']}/dismiss").status_code == 200
    d = detail(c, gid)
    assert d["points"][0]["scorer"] is None and d["points"][1]["line"] is None


def test_reanalyze_and_errors(game):
    c, job, _ = game
    gid = job["result"]["game_id"]
    j = c.post(f"/api/games/{gid}/analyze").json()
    for _ in range(300):
        j = c.get(f"/api/jobs/{j['id']}").json()
        if j["status"] in ("done", "failed"):
            break
        time.sleep(0.1)
    assert j["status"] == "done"
    d = detail(c, gid)
    assert sum(1 for s in d["suggestions"] if s["status"] == "dismissed") == 1  # decision kept
    assert c.get("/api/games/999").status_code == 404
    assert c.post("/api/suggestions/999/accept", json={}).status_code == 404
    assert c.patch("/api/points/999", json={"line": "O"}).status_code == 404


def test_player_ratings(game):
    c, j, _ = game
    gid = j["result"]["game_id"]
    assert c.get(f"/api/games/{gid}/ratings").json()["far_speed_5s"] == []   # players not run yet
    from filmtool import players
    counts = {"A_motion": [0.5, None], "B_motion": [0.0, 1.0], "far_speed": [1.2, 0.1],
              "far_speed_5s": [1.2, 0.65], "A": [3, 3], "A_moving": [1, 0], "A_still": [1, 0],
              "B_moving": [0, 1], "B_still": [2, 0]}
    players.save(gid, {"teams": {"A": [250, 250, 250], "B": [200, 30, 30]}, "counts": counts})
    r = c.get(f"/api/games/{gid}/ratings").json()
    assert r["A_motion"] == [0.5, None] and r["teams"]["B"] == [200, 30, 30] and r["far_active"] == 0.7
    at = c.get(f"/api/games/{gid}/activity/at", params={"t": 1}).json()["players"]
    assert at["far_label"] == "calm" and at["B_motion"] == 1.0 and at["A_motion"] is None


def _analyze(c, gid):
    a = c.post(f"/api/games/{gid}/analyze").json()
    stages = set()
    for _ in range(600):
        a = c.get(f"/api/jobs/{a['id']}").json()
        stages.add(a["stage"])
        if a["status"] in ("done", "failed"):
            return a, stages
        time.sleep(0.05)
    raise AssertionError("analysis didn't finish")


def test_analyze_also_finds_players(tmp_path, monkeypatch):
    from filmtool import players
    monkeypatch.setenv("FILMTOOL_DATA", str(tmp_path / "data"))
    monkeypatch.delenv("FILMTOOL_TOKEN", raising=False)
    monkeypatch.delenv("FILMTOOL_PLAYERS", raising=False)
    calls = []

    def fake(path, progress=None, **kw):     # stands in for the detector (slow, downloads a model)
        calls.append(path)
        progress(0.5)
        time.sleep(0.3)
        return {"version": players.VERSION, "samples": [{"t": 0.0, "people": []}],
                "counts": {"far_speed_5s": [1.0, 0.2]}, "teams": {}, "_frames": {}}
    monkeypatch.setattr(players, "analyze_players", fake)
    video = tmp_path / "game.mp4"
    synth.render(synth.SCRIPT, video)
    with TestClient(create_app()) as c:
        uid = c.post("/api/uploads").json()["upload_id"]
        c.put(f"/api/uploads/{uid}/files/0", params={"name": "game.mp4"}, content=video.read_bytes())
        job = c.post(f"/api/uploads/{uid}/ingest", json={"name": "Synth"}).json()
        for _ in range(600):
            j = c.get(f"/api/jobs/{job['id']}").json()
            if j["status"] in ("done", "failed"):
                break
            time.sleep(0.1)
        gid = j["result"]["game_id"]
        a, stages = _analyze(c, gid)
        assert a["status"] == "done" and {"analyzing", "finding players"} <= stages
        assert a["result"]["analysis"]["points"] == 3 and a["result"]["analysis"]["players"]["reused"] is False
        assert players.load(gid)["counts"]["far_speed_5s"] == [1.0, 0.2] and len(calls) == 1
        a, _ = _analyze(c, gid)                              # same version: not run again
        assert a["result"]["analysis"]["players"]["reused"] is True and len(calls) == 1

        def broken(*a, **kw):
            raise RuntimeError("out of memory")
        monkeypatch.setattr(players, "analyze_players", broken)
        (tmp_path / "data" / "players" / f"{gid}.json").unlink()
        a, _ = _analyze(c, gid)
        assert a["status"] == "done"                          # points are still good
        assert "out of memory" in detail(c, gid)["players_error"]


def test_player_boxes_for_the_overlay(tmp_path, monkeypatch):
    from filmtool import players
    r = {"size": [720, 1280], "sample_fps": 2.0, "teams": {"A": [1, 2, 3]}, "samples": [
        {"t": 0.0, "people": [
            {"track": 4, "box": [640, 360, 704, 504], "on_field": True, "team": "A", "why": "", "motion": "moving"},
            {"track": 9, "box": [0, 0, 128, 72], "on_field": False, "team": None, "why": "sideline", "motion": None}]}]}
    b = players.boxes(r, (360, 640))
    assert b["samples"] == [[0.0, [[0.5, 0.5, 0.55, 0.7, "A", "", 4, 1], [0.0, 0.0, 0.1, 0.1, None, "sideline", 9, 0]]]]
    r.pop("size")                         # older results: the frame size the server works out
    assert players.boxes(r, (720, 1280))["samples"][0][1][0][:4] == [0.5, 0.5, 0.55, 0.7]
