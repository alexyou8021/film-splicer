"""Downloads by URL and the splicertestdata test videos, against a local web server."""
import functools
import hashlib
import json
import os
import threading
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

import pytest

from filmtool import db, remote
from filmtool.cli import main
from tests.test_ingest import make


class QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, *a):
        pass


@pytest.fixture()
def site(tmp_path, monkeypatch):
    """A folder served over HTTP, with no proxy in the way. Yields (folder, base URL)."""
    for k in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.setenv("FILMTOOL_DATA", str(tmp_path / "data"))
    root = tmp_path / "site"
    root.mkdir()
    srv = ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(QuietHandler, directory=str(root)))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield root, f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()


def entry(path, base, name, **extra):
    data = path.read_bytes()
    return {"name": name, "file": path.name, "url": f"{base}/{path.name}", "size": len(data),
            "sha256": hashlib.sha256(data).hexdigest(), "duration": 3.0, **extra}


@pytest.fixture()
def testdata(site, monkeypatch):
    """A manifest with a two-part game and a sample, served by the local site."""
    root, base = site
    p1 = root / "game-part1.mp4"
    p2 = root / "game-part2.mp4"
    make(p1, color="red", created="2024-05-01T10:00:00Z")
    make(p2, color="blue", created="2024-05-01T10:00:03Z")
    sample = root / "sample.mp4"
    make(sample, color="green", dur=2)
    m = {"version": 1,
         "games": [{"id": "g1", "name": "Test Game", "parts": ["g1-part1", "g1-part2"]}],
         "videos": [entry(sample, base, "sample", description="a sample"),
                    entry(p1, base, "g1-part1", game="g1", part=1),
                    entry(p2, base, "g1-part2", game="g1", part=2)]}
    (root / "manifest.json").write_text(json.dumps(m))
    monkeypatch.setenv("FILMTOOL_TESTDATA_MANIFEST", f"{base}/manifest.json")
    return root, base, m


def test_download_checks_hash_and_leaves_nothing_behind(site, tmp_path):
    root, base = site
    (root / "a.bin").write_bytes(b"hello")
    dest = tmp_path / "out" / "a.bin"
    remote.download(f"{base}/a.bin", dest, sha256=hashlib.sha256(b"hello").hexdigest(), size=5)
    assert dest.read_bytes() == b"hello"

    bad = tmp_path / "out" / "b.bin"
    with pytest.raises(remote.FetchError, match="SHA-256"):
        remote.download(f"{base}/a.bin", bad, sha256="0" * 64)
    with pytest.raises(remote.FetchError, match="expected 6"):
        remote.download(f"{base}/a.bin", bad, size=6)
    with pytest.raises(remote.FetchError, match="404"):
        remote.download(f"{base}/missing.bin", bad)
    assert sorted(os.listdir(tmp_path / "out")) == ["a.bin"]


def test_resolve_games_and_videos(testdata):
    _, _, m = testdata
    names = [v["name"] for v in remote.resolve(m, ["g1", "sample", "g1-part2"])]
    assert names == ["g1-part1", "g1-part2", "sample"]
    with pytest.raises(remote.FetchError, match="nope"):
        remote.resolve(m, ["nope"])


def test_manifest_from_a_file(tmp_path):
    f = tmp_path / "m.json"
    f.write_text(json.dumps({"version": 1, "videos": []}))
    assert remote.load_manifest(str(f))["videos"] == []
    f.write_text("{}")
    with pytest.raises(remote.FetchError, match="version 1"):
        remote.load_manifest(str(f))


def test_testdata_list_and_fetch(testdata, capsys):
    main(["testdata", "list"])
    out = capsys.readouterr().out
    assert "game g1: Test Game (2 parts" in out and "sample" in out and "[downloaded]" not in out

    main(["testdata", "fetch", "sample"])
    path = capsys.readouterr().out.strip()
    assert path == str(db.data_dir() / "testdata" / "sample.mp4") and os.path.getsize(path) > 0

    (testdata[0] / "sample.mp4").unlink()      # cached: no second download needed
    main(["testdata", "fetch", "sample"])
    assert capsys.readouterr().out.strip() == path
    main(["testdata", "list"])
    assert "[downloaded]" in capsys.readouterr().out


def test_testdata_add_joins_game_parts(testdata, capsys):
    main(["testdata", "add", "g1"])
    out = capsys.readouterr().out
    assert "Added game 1" in out and "joined 2 files" in out
    g = db.get_game(db.connect(), 1)
    assert g["name"] == "Test Game"
    base = testdata[1]
    assert json.loads(g["source_paths"]) == [f"{base}/game-part1.mp4", f"{base}/game-part2.mp4"]


def test_add_accepts_urls(testdata, capsys):
    base = testdata[1]
    main(["add", f"{base}/sample.mp4", "--name", "From URL"])
    assert "Added game 1" in capsys.readouterr().out
    g = db.get_game(db.connect(), 1)
    assert json.loads(g["source_paths"]) == [f"{base}/sample.mp4"]


def test_add_bad_url_exits_cleanly(site):
    _, base = site
    with pytest.raises(SystemExit, match="404"):
        main(["add", f"{base}/missing.mp4"])
