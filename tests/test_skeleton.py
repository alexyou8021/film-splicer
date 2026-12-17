import subprocess

from filmtool import db
from filmtool.cli import main


def make_video(path):
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=size=160x90:rate=10:duration=3",
                    "-pix_fmt", "yuv420p", str(path)], check=True)


def test_add_list_show(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("FILMTOOL_DATA", str(tmp_path / "data"))
    video = tmp_path / "game.mp4"
    make_video(video)

    main(["init"])
    main(["add", str(video), "--name", "Scrimmage"])
    main(["list"])
    main(["show", "1"])
    out = capsys.readouterr().out
    assert "Added game 1" in out and "Scrimmage" in out and "points: 0" in out and "remux" in out

    conn = db.connect(tmp_path / "data" / "film.db")
    g = db.get_game(conn, 1)
    assert g["width"] == 160 and abs(g["duration"] - 3) < 0.2


def test_schema_rejects_bad_values(tmp_path):
    import sqlite3
    import pytest
    conn = db.connect(tmp_path / "film.db")
    conn.execute("INSERT INTO games (name, path) VALUES ('g', 'x.mp4')")
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO points (game_id, start, end, line) VALUES (1, 0, 10, 'X')")
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO events (game_id, t, type, team) VALUES (1, 5, 'goal', 'nobody')")
