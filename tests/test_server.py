import subprocess

import pytest
from fastapi.testclient import TestClient

from filmtool import db
from filmtool.server import create_app
from filmtool.video import probe


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("FILMTOOL_DATA", str(tmp_path))
    video = tmp_path / "v.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=size=160x90:rate=10:duration=4",
                    "-pix_fmt", "yuv420p", str(video)], check=True)
    conn = db.connect(tmp_path / "film.db")
    gid = db.add_game(conn, "test", str(video), probe(str(video)))
    return TestClient(create_app(str(tmp_path / "film.db"))), gid


def test_points_events_and_stats(client):
    c, gid = client
    pid = c.post(f"/api/games/{gid}/points", json={"start": 0, "end": 3, "line": "O"}).json()["id"]
    c.post(f"/api/games/{gid}/events", json={"t": 2, "type": "goal", "team": "us", "player": "7", "player2": "12"})
    data = c.get(f"/api/games/{gid}").json()
    assert data["stats"]["team"]["score_us"] == 1
    assert data["points"][0]["outcome"] == "hold"
    assert "7" in c.get(f"/api/games/{gid}/players.csv").text

    assert c.patch(f"/api/points/{pid}", json={"line": "D"}).status_code == 200
    assert c.get(f"/api/games/{gid}").json()["points"][0]["outcome"] == "break"
    assert c.post(f"/api/games/{gid}/points", json={"start": 3, "end": 1}).status_code == 400
    assert c.post(f"/api/games/{gid}/events", json={"t": 1, "type": "dunk"}).status_code == 422


def test_merge_next(client):
    c, gid = client
    a = c.post(f"/api/games/{gid}/points", json={"start": 0, "end": 1}).json()["id"]
    c.post(f"/api/games/{gid}/points", json={"start": 2, "end": 3.5})
    assert c.post(f"/api/points/{a}/merge-next").status_code == 200
    pts = c.get(f"/api/games/{gid}").json()["points"]
    assert len(pts) == 1 and pts[0]["end"] == 3.5


def test_video_supports_range_requests(client):
    c, gid = client
    r = c.get(f"/api/games/{gid}/video", headers={"Range": "bytes=0-99"})
    assert r.status_code == 206 and len(r.content) == 100


def test_index_served(client):
    c, _ = client
    assert "filmtool" in c.get("/").text
    assert c.get("/static/app.js").status_code == 200
