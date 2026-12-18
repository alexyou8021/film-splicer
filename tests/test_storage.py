"""Cloud storage (R2 / S3-compatible), against a local fake S3 server (moto)."""
import json
import shutil
import socket
import urllib.request

import boto3
import pytest
from fastapi.testclient import TestClient

from filmtool import db, storage, ultianalytics as ua
from filmtool.cli import main
from filmtool.server import create_app
from tests.test_ingest import make
from tests.test_server import upload, wait

BUCKET = "film-test"


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="module")
def s3_server():
    from moto.server import ThreadedMotoServer
    port = free_port()
    srv = ThreadedMotoServer(ip_address="127.0.0.1", port=port, verbose=False)
    srv.start()
    yield f"http://127.0.0.1:{port}"
    srv.stop()


@pytest.fixture()
def cloud(s3_server, tmp_path, monkeypatch):
    """Cloud storage set up with an empty bucket. Yields (s3 client, tmp_path)."""
    for k in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("FILMTOOL_DATA", str(tmp_path / "data"))
    monkeypatch.setenv("FILMTOOL_R2_ENDPOINT", s3_server)
    monkeypatch.setenv("FILMTOOL_R2_BUCKET", BUCKET)
    monkeypatch.delenv("FILMTOOL_R2_MAX_GB", raising=False)
    s3 = boto3.client("s3", endpoint_url=s3_server, region_name="us-east-1")
    s3.create_bucket(Bucket=BUCKET)
    yield s3, tmp_path
    storage.stop_backups()
    for o in s3.list_objects_v2(Bucket=BUCKET).get("Contents", []):
        s3.delete_object(Bucket=BUCKET, Key=o["Key"])
    s3.delete_bucket(Bucket=BUCKET)


def keys(s3):
    return sorted(o["Key"] for o in s3.list_objects_v2(Bucket=BUCKET).get("Contents", []))


def lose_local_disk(tmp_path):
    """What a restart on Render's free plan does."""
    shutil.rmtree(tmp_path / "data")


def test_off_without_configuration(tmp_path, monkeypatch):
    monkeypatch.delenv("FILMTOOL_R2_ENDPOINT", raising=False)
    monkeypatch.delenv("FILMTOOL_R2_BUCKET", raising=False)
    assert storage.bucket() is None
    monkeypatch.setenv("FILMTOOL_R2_BUCKET", "x")
    with pytest.raises(storage.StorageError, match="both"):
        storage.bucket()


def test_cli_add_survives_losing_the_disk(cloud, capsys):
    s3, tmp = cloud
    video = make(tmp / "a.mp4")
    main(["add", video, "--name", "Finals"])
    ua.save(1, {"game": {}, "team_id": "1"})
    assert keys(s3) == ["film.db", "stats/1.json", "videos/1.mp4"]

    lose_local_disk(tmp)
    capsys.readouterr()
    main(["list"])                                   # the database comes back from the bucket
    assert "Finals" in capsys.readouterr().out
    g = db.get_game(db.connect(), 1)
    path = storage.local_video(g)                    # so does the video, when needed
    assert path and open(path, "rb").read() == s3.get_object(Bucket=BUCKET, Key="videos/1.mp4")["Body"].read()
    assert ua.load(1)["team_id"] == "1"


def test_limit_refuses_a_video_that_would_not_fit(cloud, monkeypatch):
    s3, tmp = cloud
    video = make(tmp / "a.mp4")
    monkeypatch.setenv("FILMTOOL_R2_MAX_GB", str(1000 / 1e9))   # 1000 bytes
    with pytest.raises(SystemExit, match="Storage limit reached"):
        main(["add", video])
    assert db.list_games(db.connect()) == []
    assert not any(k.startswith("videos/") for k in keys(s3))
    assert not list((tmp / "data" / "videos").iterdir())


def test_check_room_counts_what_is_there(cloud, monkeypatch):
    s3, _ = cloud
    s3.put_object(Bucket=BUCKET, Key="videos/9.mp4", Body=b"x" * 600)
    monkeypatch.setenv("FILMTOOL_R2_MAX_GB", str(1000 / 1e9))
    b = storage.bucket()
    assert b.used() == 600
    b.check_room(400)
    with pytest.raises(storage.StorageFull, match="Delete a game"):
        b.check_room(401)
    with pytest.raises(storage.StorageFull, match="being uploaded"):
        b.check_room(100, reserved=301)


def test_cli_delete_removes_everything(cloud, capsys):
    s3, tmp = cloud
    main(["add", make(tmp / "a.mp4"), "--name", "Old"])
    ua.save(1, {"game": {}})
    main(["delete", "1", "--yes"])
    assert "Deleted game 1" in capsys.readouterr().out
    assert keys(s3) == ["film.db"]
    assert db.list_games(db.connect()) == []
    main(["storage"])
    assert "of 9.0 GB used" in capsys.readouterr().out


@pytest.fixture()
def client(cloud):
    s3, tmp = cloud
    with TestClient(create_app()) as c:
        yield c, s3, tmp


def test_server_upload_play_delete(client):
    c, s3, tmp = client
    uid = upload(c, [("game.mp4", open(make(tmp / "a.mp4"), "rb").read())])
    j = wait(c, c.post(f"/api/uploads/{uid}/ingest", json={"name": "Finals"}).json()["id"])
    assert j["status"] == "done", j
    assert "videos/1.mp4" in keys(s3)

    r = c.get("/api/games/1/video", follow_redirects=False)
    assert r.status_code == 307
    with urllib.request.urlopen(r.headers["location"]) as f:     # the temporary link works
        assert f.read() == s3.get_object(Bucket=BUCKET, Key="videos/1.mp4")["Body"].read()

    s = c.get("/api/storage").json()
    assert s["cloud"] and s["limit"] == 9e9 and s["used"] > 0

    assert c.delete("/api/games/1").status_code == 200
    assert not any(k.startswith("videos/") for k in keys(s3))
    assert c.get("/api/games").json() == []


def test_server_backs_up_and_restores_the_database(client):
    c, s3, tmp = client
    uid = upload(c, [("game.mp4", open(make(tmp / "a.mp4"), "rb").read())])
    wait(c, c.post(f"/api/uploads/{uid}/ingest", json={"name": "Semis"}).json()["id"])
    c.post("/api/games/1/points", json={"start": 5, "end": 9})
    storage.stop_backups()                    # what shutting down does: a last backup
    assert "film.db" in keys(s3)

    lose_local_disk(tmp)
    with TestClient(create_app()) as c2:      # a fresh server after a restart
        games = c2.get("/api/games").json()
        assert [g["name"] for g in games] == ["Semis"] and games[0]["point_count"] == 1


def test_server_refuses_uploads_over_the_limit(client, monkeypatch):
    c, s3, tmp = client
    s3.put_object(Bucket=BUCKET, Key="videos/9.mp4", Body=b"x" * 900)
    monkeypatch.setenv("FILMTOOL_R2_MAX_GB", str(1000 / 1e9))
    uid = c.post("/api/uploads").json()["upload_id"]
    r = c.put(f"/api/uploads/{uid}/files/0", params={"name": "big.mp4"}, content=b"y" * 200)
    assert r.status_code == 507 and "Storage limit reached" in r.json()["detail"]
    r = c.put(f"/api/uploads/{uid}/files/0", params={"name": "small.mp4"}, content=b"y" * 50)
    assert r.status_code == 200


def test_found_players_are_reused_after_losing_the_disk(cloud, monkeypatch):
    from filmtool import analyze, players
    s3, tmp = cloud
    main(["add", make(tmp / "a.mp4"), "--name", "Finals"])
    calls = []
    monkeypatch.setattr(players, "analyze_players", lambda path, progress=None: calls.append(path) or
                        {"version": players.VERSION, "samples": [{"t": 0}], "counts": {}})
    assert analyze.find_players(db.connect(), 1) == {"reused": False, "samples": 1}
    assert "players/1.json" in keys(s3)

    lose_local_disk(tmp)
    storage.restore_db()
    assert analyze.find_players(db.connect(), 1) == {"reused": True}   # from the bucket, not run again
    assert len(calls) == 1
    assert analyze.find_players(db.connect(), 1, recompute=True)["reused"] is False   # video from the bucket
    assert open(calls[-1], "rb").read() == s3.get_object(Bucket=BUCKET, Key="videos/1.mp4")["Body"].read()
