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
    # a path-traversal attempt is refused (404 or 405 depending on how the URL is normalized)
    assert c.put("/api/uploads/../../etc/files/0", params={"name": "x"}, content=b"x").status_code in (404, 405)
    assert c.put("/api/uploads/..%2F..%2Fetc/files/0", params={"name": "x"}, content=b"x").status_code in (404, 405)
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


@pytest.fixture()
def secured(tmp_path, monkeypatch):
    monkeypatch.setenv("FILMTOOL_DATA", str(tmp_path / "data"))
    monkeypatch.setenv("FILMTOOL_TOKEN", "s3cret")
    monkeypatch.setenv("FILMTOOL_CORS_ORIGINS", "https://alexyou8021.github.io")
    with TestClient(create_app()) as c:
        yield c, tmp_path


AUTH = {"Authorization": "Bearer s3cret"}


def test_token_is_required(secured):
    c, tmp = secured
    assert c.get("/api/health").json() == {"ok": True, "auth_required": True}
    assert c.get("/api/games").status_code == 401
    assert c.get("/api/games", headers={"Authorization": "Bearer nope"}).status_code == 401
    assert c.post("/api/uploads").status_code == 401
    assert c.get("/api/games", headers=AUTH).status_code == 200
    assert c.get("/").status_code == 200  # the page itself is public


def test_signed_video_links(secured):
    c, tmp = secured
    uid = c.post("/api/uploads", headers=AUTH).json()["upload_id"]
    c.put(f"/api/uploads/{uid}/files/0", params={"name": "a.mp4"}, content=make(tmp / "a.mp4"), headers=AUTH)
    job = c.post(f"/api/uploads/{uid}/ingest", json={}, headers=AUTH).json()
    for _ in range(100):
        j = c.get(f"/api/jobs/{job['id']}", headers=AUTH).json()
        if j["status"] == "done":
            break
        time.sleep(0.1)
    link = j["result"]["video_url"]
    assert "sig=" in link and c.get(link).status_code == 200
    g = c.get("/api/games", headers=AUTH).json()[0]
    assert "path" not in g and "fingerprint" not in g and "sig=" in g["video_url"]
    assert c.get("/api/games/1/video").status_code == 403                      # no signature
    assert c.get(link.replace("sig=", "sig=0")).status_code == 403            # tampered
    from filmtool.server import video_link
    old = video_link("s3cret", 1, now=time.time() - 7 * 3600)
    assert c.get(old).status_code == 403                                       # expired


def test_cors_only_for_allowed_site(secured):
    c, _ = secured
    pre = {"Access-Control-Request-Method": "PUT", "Access-Control-Request-Headers": "authorization"}
    ok = c.options("/api/uploads/x/files/0", headers={"Origin": "https://alexyou8021.github.io", **pre})
    assert ok.status_code == 200 and ok.headers["access-control-allow-origin"] == "https://alexyou8021.github.io"
    patch = c.options("/api/points/1", headers={"Origin": "https://alexyou8021.github.io",
                                                "Access-Control-Request-Method": "PATCH",
                                                "Access-Control-Request-Headers": "authorization, content-type"})
    assert patch.status_code == 200 and "PATCH" in patch.headers["access-control-allow-methods"]
    bad = c.options("/api/games", headers={"Origin": "https://evil.example", **pre})
    assert "access-control-allow-origin" not in bad.headers
    # a 401 still carries CORS headers, so the page can show "wrong token"
    r = c.get("/api/games", headers={"Origin": "https://alexyou8021.github.io"})
    assert r.status_code == 401 and r.headers["access-control-allow-origin"] == "https://alexyou8021.github.io"


def test_serve_refuses_public_address_without_token(monkeypatch):
    from filmtool.cli import main
    monkeypatch.delenv("FILMTOOL_TOKEN", raising=False)
    with pytest.raises(SystemExit, match="without an access token"):
        main(["serve", "--host", "0.0.0.0"])
