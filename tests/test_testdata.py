import hashlib
import json

import pytest

from filmtool import db, testdata
from filmtool.cli import main
from tests.test_ingest import make


@pytest.fixture()
def remote(tmp_path, monkeypatch):
    """Two chunks of a recording 'published' as file:// URLs, with a manifest listing them."""
    monkeypatch.setenv("FILMTOOL_DATA", str(tmp_path / "data"))
    pub = tmp_path / "release"
    pub.mkdir()
    files = [make(pub / "g-part1.mp4", "red"), make(pub / "g-part2.mp4", "blue")]
    videos = []
    for i, f in enumerate(files, 1):
        data = open(f, "rb").read()
        videos.append({"file": f"g-part{i}.mp4", "url": (pub / f"g-part{i}.mp4").as_uri(), "size": len(data),
                       "sha256": hashlib.sha256(data).hexdigest(), "duration": 3.0,
                       "name": f"g-part{i}", "game": "g", "part": i})
    m = {"version": 1, "games": [{"id": "g", "name": "Test game", "parts": ["g-part1", "g-part2"]}],
         "videos": videos}
    p = tmp_path / "manifest.json"
    p.write_text(json.dumps(m))
    monkeypatch.setenv("FILMTOOL_TESTDATA_MANIFEST", str(p))
    return m


def test_a_game_means_its_parts_in_order(remote):
    m = testdata.manifest()
    assert [v["name"] for v in testdata.find(m, "g")] == ["g-part1", "g-part2"]
    assert [v["name"] for v in testdata.find(m, "g-part2")] == ["g-part2"]
    with pytest.raises(testdata.TestDataError):
        testdata.find(m, "nope")


def test_fetch_downloads_once_and_checks_the_hash(remote):
    v = remote["videos"][0]
    p = testdata.fetch(v)
    assert p == db.data_dir() / "testdata" / "g-part1.mp4" and p.stat().st_size == v["size"]
    assert testdata.fetch(dict(v, url="file:///nowhere")) == p      # cached: not downloaded again
    bad = dict(remote["videos"][1], sha256="0" * 64)
    with pytest.raises(testdata.TestDataError, match="doesn't match"):
        testdata.fetch(bad)
    assert not (db.data_dir() / "testdata" / "g-part2.mp4").exists()


def test_missing_download_says_so(remote):
    v = dict(remote["videos"][0], file="gone.mp4", url=(db.data_dir() / "gone.mp4").as_uri())
    with pytest.raises(testdata.TestDataError, match="Couldn't download"):
        testdata.fetch(v)


def test_add_joins_a_test_game(remote, capsys):
    main(["testdata", "add", "g"])
    out = capsys.readouterr().out
    assert "Added game 1" in out and "joined 2 files" in out
    game = db.connect().execute("SELECT name FROM games WHERE id = 1").fetchone()
    assert game[0] == "Test game"
    main(["testdata", "list"])
    assert "cached" in capsys.readouterr().out


def test_server_imports_a_test_game(remote, tmp_path, monkeypatch):
    import time
    from fastapi.testclient import TestClient
    from filmtool.server import create_app
    monkeypatch.delenv("FILMTOOL_TOKEN", raising=False)
    with TestClient(create_app()) as c:
        items = c.get("/api/testdata").json()["items"]
        assert items[0]["id"] == "g" and items[0]["parts"] == 2
        assert c.post("/api/testdata/nope/import").status_code == 404

        def run(**body):
            j = c.post("/api/testdata/g/import", json=body or None).json()
            stages = set()
            for _ in range(300):
                j = c.get(f"/api/jobs/{j['id']}").json()
                stages.add(j["stage"])
                if j["status"] in ("done", "failed"):
                    return j, stages
                time.sleep(0.05)
        j, stages = run()
        assert j["status"] == "done" and stages <= {"downloading", "merging", None}, j
        assert j["result"]["name"] == "Test game" and len(j["result"]["files"]) == 2
        assert c.get(f"/api/games/{j['result']['game_id']}").json()["game"]["name"] == "Test game"
        assert not list((db.data_dir() / "testdata").glob("*.mp4"))    # downloads cleaned up
        again, _ = run()
        assert again["status"] == "failed" and again["duplicate_of"] == j["result"]["game_id"]
        anyway, _ = run(allow_duplicate=True)
        assert anyway["status"] == "done"


def test_server_imports_listed_test_videos_on_start(remote, monkeypatch):
    import time
    from fastapi.testclient import TestClient
    from filmtool.server import create_app
    monkeypatch.delenv("FILMTOOL_TOKEN", raising=False)
    monkeypatch.setenv("FILMTOOL_TESTDATA_AUTO", "g-part1, g")

    def wait(c, n):
        for _ in range(300):
            games = c.get("/api/games").json()
            if len([g for g in games if g["status"] == "ready"]) >= n:
                return games
            time.sleep(0.05)
        return c.get("/api/games").json()
    with TestClient(create_app()) as c:
        games = wait(c, 2)
        assert sorted(g["name"] for g in games) == ["Test game", "g-part1"]
    time.sleep(0.3)
    with TestClient(create_app()) as c:          # a restart with them already there adds nothing
        time.sleep(0.5)
        assert len(c.get("/api/games").json()) == 2
