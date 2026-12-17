import subprocess
import time

import pytest
from fastapi.testclient import TestClient

from filmtool.server import create_app, safe_name


def make(path, color="red", created=None):
    cmd = ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", f"color=c={color}:s=160x90:r=10:d=3",
           "-c:v", "libx264", "-pix_fmt", "yuv420p"]
    if created:
        cmd += ["-metadata", f"creation_time={created}"]
    subprocess.run(cmd + [str(path)], check=True)
    return path.read_bytes()


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("FILMTOOL_DATA", str(tmp_path / "data"))
    with TestClient(create_app()) as c:
        yield c, tmp_path


def wait(c, job_id):
    for _ in range(100):
        j = c.get(f"/api/jobs/{job_id}").json()
        if j["status"] in ("done", "failed"):
            return j
        time.sleep(0.1)
    raise AssertionError("job did not finish")


def upload(c, files):
    uid = c.post("/api/uploads").json()["upload_id"]
    for i, (name, data) in enumerate(files):
        r = c.put(f"/api/uploads/{uid}/files/{i}", params={"name": name}, content=data)
        assert r.status_code == 200, r.text
    return uid


def test_upload_merge_and_watch(client):
    c, tmp = client
    second = make(tmp / "b.mp4", "blue", "2026-06-01T15:00:03Z")
    first = make(tmp / "a.mp4", "red", "2026-06-01T15:00:00Z")
    uid = upload(c, [("half2.mp4", second), ("half1.mp4", first)])
    j = wait(c, c.post(f"/api/uploads/{uid}/ingest", json={"name": "Finals"}).json()["id"])
    assert j["status"] == "done", j
    r = j["result"]
    assert [f["name"] for f in r["files"]] == ["half1.mp4", "half2.mp4"]
    assert r["order_reason"] == "by recording time" and abs(r["duration"] - 6) < 0.3
    assert not (tmp / "data" / "uploads" / uid).exists()  # staging cleaned up
    games = c.get("/api/games").json()
    assert games[0]["name"] == "Finals" and games[0]["source_paths"] == '["half1.mp4", "half2.mp4"]'
    v = c.get(f"/api/games/{r['game_id']}/video", headers={"Range": "bytes=0-99"})
    assert v.status_code == 206 and len(v.content) == 100


def test_duplicate_keeps_upload_for_retry(client):
    c, tmp = client
    data = make(tmp / "a.mp4")
    wait(c, c.post(f"/api/uploads/{upload(c, [('a.mp4', data)])}/ingest", json={}).json()["id"])
    uid = upload(c, [("a.mp4", data)])
    j = wait(c, c.post(f"/api/uploads/{uid}/ingest", json={}).json()["id"])
    assert j["status"] == "failed" and j["duplicate_of"] == 1
    j = wait(c, c.post(f"/api/uploads/{uid}/ingest", json={"allow_duplicate": True}).json()["id"])
    assert j["status"] == "done" and j["result"]["game_id"] == 2


def test_bad_requests(client):
    c, tmp = client
    assert c.put("/api/uploads/../../etc/files/0", params={"name": "x"}, content=b"x").status_code == 404
    assert c.put("/api/uploads/" + "0" * 32 + "/files/0", params={"name": "x"}, content=b"x").status_code == 404
    uid = c.post("/api/uploads").json()["upload_id"]
    assert c.put(f"/api/uploads/{uid}/files/99", params={"name": "x"}, content=b"x").status_code == 400
    assert c.put(f"/api/uploads/{uid}/files/0", params={"name": "x"}, content=b"").status_code == 400
    assert c.post(f"/api/uploads/{uid}/ingest", json={}).status_code == 400
    c.put(f"/api/uploads/{uid}/files/0", params={"name": "junk.mp4"}, content=b"junk" * 100)
    j = wait(c, c.post(f"/api/uploads/{uid}/ingest", json={}).json()["id"])
    assert j["status"] == "failed" and "Not a readable video" in j["error"]
    assert c.delete(f"/api/uploads/{uid}").status_code == 200
    assert c.get("/api/games/1/video").status_code == 404


def test_safe_name():
    assert safe_name("../../etc/passwd") == "passwd"
    assert safe_name("C:\\Users\\me\\GX010123.MP4") == "GX010123.MP4"
    assert safe_name("we;ird$name.mov") == "we_ird_name.mov"
    assert safe_name("") == "video"
