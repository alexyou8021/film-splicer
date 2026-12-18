import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest
from fastapi.testclient import TestClient

from filmtool import db
from filmtool import ultianalytics as ua
from filmtool.cli import main

APPLE = ua.APPLE_EPOCH
CAMERA_START = 1_763_700_000.0     # Unix time at video second 0
SKEW = 47.0                        # stats clock runs 47 s ahead of the camera
VIDEO_POINTS = [(30, 80), (150, 210), (260, 330)]   # where the points really are in the video


def raw_game(points=VIDEO_POINTS, skew=SKEW):
    pts, ours, theirs = [], 0, 0
    for i, (a, b) in enumerate(points):
        start = CAMERA_START + skew + a - APPLE
        end = CAMERA_START + skew + b - APPLE
        if i == 2:
            theirs += 1
        else:
            ours += 1
        pts.append({"startSeconds": start, "endSeconds": end,
                    "summary": {"lineType": "D" if i == 0 else "O", "score": {"ours": ours, "theirs": theirs},
                                "elapsedTime": b - a},
                    "events": [{"type": "Defense", "action": "Pull", "defender": "Ann", "timestamp": start,
                                "details": {"hangtime": 5200}},
                               {"type": "Offense", "action": "Goal", "passer": "Bo", "receiver": "Cy",
                                "timestamp": end}]})
    # a point the stat keeper never closed: ignored
    pts.append({"startSeconds": 0, "endSeconds": 0, "summary": {"score": {"ours": ours, "theirs": theirs}},
                "events": []})
    return {"gameId": "g1", "opponentName": "Rival", "tournamentName": "Regionals",
            "ours": 2, "theirs": 1, "msSinceEpoch": int(CAMERA_START * 1000), "pointsJson": json.dumps(pts)}


# ---------- a fake UltiAnalytics ----------

class FakeUA(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, body=None, headers=()):
        self.send_response(code)
        for k, v in headers:
            self.send_header(k, v)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        if body is not None:
            self.wfile.write(json.dumps(body).encode())

    def do_POST(self):
        if self.path == "/rest/view/team/42/authenticate/s3cret%2F1":
            self._send(200, {}, [("iultimateauth", "KEY")])
        else:
            self._send(401)

    def do_GET(self):
        if self.path.startswith("/rest/view/team/42/") and self.headers.get("iultimateauth") != "KEY":
            return self._send(401)
        if self.path in ("/rest/view/team/42/games", "/rest/view/team/7/games"):
            g = raw_game()
            return self._send(200, [{k: v for k, v in g.items() if k != "pointsJson"}])
        if self.path in ("/rest/view/team/42/game/g1", "/rest/view/team/7/game/g1"):
            return self._send(200, raw_game())
        self._send(404)


@pytest.fixture(scope="module")
def fake_ua():
    srv = HTTPServer(("127.0.0.1", 0), FakeUA)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_port}/rest/view"
    srv.shutdown()


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("FILMTOOL_DATA", str(tmp_path / "data"))
    monkeypatch.delenv("FILMTOOL_TOKEN", raising=False)
    conn = db.connect()
    gid = db.start_game(conn, "Rival", ["game.mp4"], "fp")
    meta = {"duration": 400.0, "fps": 30, "display_width": 1280, "display_height": 720, "size": 1,
            "video_codec": "h264", "audio_codec": "aac"}
    db.finish_game(conn, gid, str(tmp_path / "game.mp4"), meta, "remux", [], None)
    return conn, gid


def add_points(conn, gid, pts):
    for a, b in pts:
        conn.execute("INSERT INTO points (game_id, start, end, source) VALUES (?,?,?,'auto')", (gid, a, b))
    conn.commit()


# ---------- parsing ----------

def test_parse_converts_times_and_reads_score_and_line():
    g = ua.parse_game(raw_game())
    assert len(g["points"]) == 3                      # the unclosed point is dropped
    p = g["points"][0]
    assert p["start"] == pytest.approx(CAMERA_START + SKEW + 30)
    assert (p["line"], p["scorer"], p["ours"], p["theirs"]) == ("D", "us", 1, 0)
    assert g["points"][2]["scorer"] == "them"
    assert p["plays"][0]["action"] == "Pull" and p["plays"][0]["hangtime"] == 5200
    assert (g["opponent"], g["ours"], g["theirs"]) == ("Rival", 2, 1)


def test_game_without_points_is_an_error():
    with pytest.raises(ua.StatsError):
        ua.parse_game({"gameId": "x", "pointsJson": "[]"})


# ---------- lining up ----------

def _game_points(n=12, seed=3):
    import random
    r, t, pts = random.Random(seed), 40.0, []
    for _ in range(n):
        length = r.uniform(35, 240)
        pts.append((round(t), round(t + length)))
        t += length + r.uniform(60, 130)
    return pts


def test_align_finds_the_clock_difference_from_rough_detected_points():
    import random
    truth = _game_points()
    stats = ua.parse_game(raw_game(truth, skew=-1800))["points"]   # stats clock 30 min behind
    r = random.Random(1)
    detected = [(a + r.uniform(-5, 5), b + r.uniform(-5, 5)) for a, b in truth]
    del detected[4]                                   # one point missed
    a, b = detected[7]
    detected[7:8] = [(a, a + 30), (a + 45, b)]        # one point split in two
    al = ua.align(stats, detected, truth[-1][1] + 60)
    assert al["offset"] == pytest.approx(CAMERA_START - 1800, abs=3)
    assert al["overlap"] > 0.7 and al["margin"] > 0.2


def test_few_points_with_a_miss_is_reported_as_unsure():
    # 3 points, the last missed: matching points 1-2 or 2-3 fit about equally well
    stats = ua.parse_game(raw_game())["points"]
    al = ua.align(stats, [(33, 77), (148, 215)], 400)
    assert al["margin"] < 0.1


def test_import_lines_up_and_compares(env):
    conn, gid = env
    add_points(conn, gid, [(31, 79), (151, 212), (262, 328)])
    s = ua.import_game(conn, gid, ua.parse_game(raw_game()), team_id="42")
    starts = [p["start"] for p in s["points"]]
    assert starts == pytest.approx([30, 150, 260], abs=2)
    assert s["compare"]["matched"] == 3 and s["compare"]["recall"] == 1.0
    assert s["points"][0]["goals"] == [pytest.approx(80, abs=2)]
    csv = ua.labels_csv(conn, gid)
    assert csv.splitlines()[0] == "start,end" and len(csv.splitlines()) == 4


def test_files_line_up_when_there_are_no_points(env):
    conn, gid = env
    conn.execute("UPDATE games SET chunk_starts=? WHERE id=?", (json.dumps([100.0, 230.0]), gid))
    conn.commit()
    # one file per point: 0-100, 100-230, 230-400
    s = ua.import_game(conn, gid, ua.parse_game(raw_game()))
    assert s["alignment"]["method"] == "overlap with files"
    assert len(s["points"]) == 3


def test_sync_by_hand(env):
    conn, gid = env
    s = ua.import_game(conn, gid, ua.parse_game(raw_game()), sync=(2, 150.0))
    assert [p["start"] for p in s["points"]] == pytest.approx([30, 150, 260])
    with pytest.raises(ua.StatsError, match="points 1 to 3"):
        ua.import_game(conn, gid, ua.parse_game(raw_game()), sync=(9, 10.0))


def test_nothing_to_line_up_with(env):
    conn, gid = env
    with pytest.raises(ua.StatsError, match="analyze the game"):
        ua.import_game(conn, gid, ua.parse_game(raw_game()))


# ---------- talking to UltiAnalytics ----------

def test_password_protected_team(fake_ua):
    with pytest.raises(ua.StatsError, match="password"):
        ua.list_games("42", None, fake_ua)
    with pytest.raises(ua.StatsError, match="password"):
        ua.list_games("42", "wrong", fake_ua)
    games = ua.list_games("42", "s3cret/1", fake_ua)
    assert games[0]["id"] == "g1" and games[0]["opponent"] == "Rival"
    assert len(ua.parse_game(ua.fetch_game("42", "g1", "s3cret/1", fake_ua))["points"]) == 3


def test_open_team_and_unknown_game(fake_ua):
    assert ua.list_games("7", None, fake_ua)[0]["ours"] == 2
    with pytest.raises(ua.StatsError, match="doesn't know"):
        ua.fetch_game("7", "nope", None, fake_ua)


def test_unreachable():
    with pytest.raises(ua.StatsError, match="reach"):
        ua.list_games("7", None, "http://127.0.0.1:9/rest/view")


# ---------- website API and CLI ----------

def test_api(env, fake_ua, monkeypatch):
    conn, gid = env
    monkeypatch.setenv("FILMTOOL_UA_BASE", fake_ua)
    add_points(conn, gid, [(31, 79), (151, 212), (262, 328)])
    from filmtool.server import create_app
    with TestClient(create_app()) as c:
        assert c.get(f"/api/games/{gid}/stats").status_code == 404
        r = c.post("/api/stats/games", json={"team": "42", "password": "s3cret/1"})
        assert r.status_code == 200 and r.json()[0]["id"] == "g1"
        assert c.post("/api/stats/games", json={"team": "42"}).status_code == 502
        r = c.post(f"/api/games/{gid}/stats", json={"team": "42", "password": "s3cret/1", "ua_game": "g1"})
        assert r.status_code == 200, r.text
        assert r.json()["compare"]["matched"] == 3
        r = c.post(f"/api/games/{gid}/stats/sync", json={"sync_point": 1, "sync_time": 40})
        assert r.json()["points"][0]["start"] == pytest.approx(40)
        assert c.get(f"/api/games/{gid}/stats").json()["alignment"]["method"] == "point 1 starts at 40 s"
        stored = json.dumps(ua.load(gid))
        assert "s3cret" not in stored                 # the password is never saved
        assert c.delete(f"/api/games/{gid}/stats").status_code == 200
        assert c.get(f"/api/games/{gid}/stats").status_code == 404


def test_cli(env, tmp_path, capsys):
    conn, gid = env
    add_points(conn, gid, [(31, 79), (151, 212), (262, 328)])
    f = tmp_path / "g.json"
    f.write_text(json.dumps(raw_game()))
    main(["stats", "import", str(gid), "--file", str(f)])
    out = capsys.readouterr().out
    assert "2-1 vs Rival" in out and "3 of 3 matched" in out and "clear" in out
    labels = tmp_path / "labels.csv"
    main(["stats", "labels", str(gid), "-o", str(labels)])
    main(["eval", str(gid), str(labels)])
    assert '"recall": 1.0' in capsys.readouterr().out


def test_video_covering_only_the_second_half():
    truth = _game_points()
    stats = ua.parse_game(raw_game(truth, skew=600))["points"]
    cut = truth[6][0] - 20                            # filming started before point 7
    detected = [(a - cut, b - cut) for a, b in truth[6:]]
    al = ua.align(stats, detected, truth[-1][1] - cut + 30)
    assert al["offset"] == pytest.approx(CAMERA_START + 600 + cut, abs=2)
