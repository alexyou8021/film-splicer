import json
import sqlite3
import subprocess

import pytest

from filmtool import db
from filmtool.cli import main
from filmtool.ingest import DuplicateError, IngestError, ingest, order_files
from filmtool.video import probe


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("FILMTOOL_DATA", str(tmp_path / "data"))
    return tmp_path, db.connect()


def make(path, color="red", size="160x90", dur=3, vcodec="libx264", audio=True, created=None, extra=()):
    w, h = size.split("x")
    cmd = ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", f"color=c={color}:s={size}:r=10:d={dur}"]
    if audio:
        cmd += ["-f", "lavfi", "-i", f"sine=frequency=440:duration={dur}", "-c:a", "aac"]
    cmd += ["-c:v", vcodec, "-pix_fmt", "yuv420p", *extra]
    if created:
        cmd += ["-metadata", f"creation_time={created}"]
    subprocess.run(cmd + [str(path)], check=True)
    return str(path)


def frame_color(path, t):
    """Average RGB of the frame at time t."""
    raw = subprocess.run(["ffmpeg", "-v", "error", "-ss", str(t), "-i", path, "-frames:v", "1",
                          "-vf", "scale=8:8", "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1"],
                         check=True, capture_output=True).stdout
    n = len(raw) // 3
    return tuple(sum(raw[i::3]) / n for i in range(3))


def dominant(rgb):
    return "rgb"[max(range(3), key=lambda i: rgb[i])]


def videos(tmp):
    d = tmp / "data" / "videos"
    return sorted(p.name for p in d.iterdir()) if d.exists() else []


def test_browser_ready_file_is_rewrapped(env):
    tmp, conn = env
    r = ingest(conn, [make(tmp / "a.mp4")])
    assert r.method == "remux" and r.reasons == []
    g = db.get_game(conn, r.game_id)
    assert g["status"] == "ready" and g["video_codec"] == "h264" and g["audio_codec"] == "aac"
    assert g["path"].endswith(f"videos/{r.game_id}.mp4") and abs(g["duration"] - 3) < 0.2
    assert json.loads(g["source_paths"]) == [str(tmp / "a.mp4")]


def test_other_codecs_are_reencoded(env):
    tmp, conn = env
    r = ingest(conn, [make(tmp / "a.avi", vcodec="mpeg4", audio=False)])
    assert r.method == "transcode" and "not H.264" in r.reasons[0]
    assert probe(db.get_game(conn, r.game_id)["path"])["video_codec"] == "h264"


def test_tall_video_is_scaled_down(env):
    tmp, conn = env
    r = ingest(conn, [make(tmp / "a.mp4")], max_height=60)
    assert r.method == "transcode" and r.meta["display_height"] == 60


def test_chunks_are_ordered_by_recording_time_and_joined(env):
    tmp, conn = env
    first = make(tmp / "zzz.mp4", color="red", created="2026-06-01T15:00:00Z")
    second = make(tmp / "aaa.mp4", color="blue", created="2026-06-01T15:00:03Z")
    r = ingest(conn, [second, first])  # listed out of order, and names sort the wrong way
    assert r.order_reason == "by recording time" and r.paths == [first, second]
    assert r.method == "concat" and abs(r.meta["duration"] - 6) < 0.3
    out = db.get_game(conn, r.game_id)["path"]
    assert dominant(frame_color(out, 1)) == "r" and dominant(frame_color(out, 4.5)) == "b"
    assert not any("gap" in w or "overlap" in w for w in r.warnings)


def test_chunks_without_times_use_natural_filename_order(env):
    tmp, conn = env
    c10 = make(tmp / "clip10.mp4", color="blue")
    c2 = make(tmp / "clip2.mp4", color="red")
    r = ingest(conn, [c10, c2])
    assert r.paths == [c2, c10] and r.order_reason.startswith("by filename")
    out = db.get_game(conn, r.game_id)["path"]
    assert dominant(frame_color(out, 1)) == "r" and dominant(frame_color(out, 4.5)) == "b"


def test_given_order_is_respected(env):
    tmp, conn = env
    a = make(tmp / "a.mp4", created="2026-06-01T15:00:00Z")
    b = make(tmp / "b.mp4", created="2026-06-01T15:00:03Z")
    assert ingest(conn, [b, a], order="given").paths == [b, a]


def test_order_by_time_requires_times(env):
    tmp, _ = env
    paths = [make(tmp / "a.mp4"), make(tmp / "b.mp4")]
    with pytest.raises(IngestError, match="No recording time"):
        order_files(paths, [probe(p) for p in paths], "time")


def test_mismatched_chunks_are_reencoded_and_joined(env):
    tmp, conn = env
    a = make(tmp / "p1.mp4", color="red", size="160x90")
    b = make(tmp / "p2.mp4", color="blue", size="320x180", audio=False)
    r = ingest(conn, [a, b])
    assert r.method == "transcode" and abs(r.meta["duration"] - 6) < 0.4
    assert r.meta["display_height"] == 90 and not r.meta["has_audio"]
    assert any("audio was dropped" in w for w in r.warnings)


def test_gap_and_overlap_warnings(env):
    tmp, conn = env
    a = make(tmp / "a.mp4", created="2026-06-01T15:00:00Z")
    b = make(tmp / "b.mp4", created="2026-06-01T15:10:00Z")
    assert any("gap" in w for w in ingest(conn, [a, b]).warnings)
    c = make(tmp / "c.mp4", size="64x36", dur=40, audio=False, created="2026-06-01T16:00:00Z")
    d = make(tmp / "d.mp4", size="64x36", dur=40, audio=False, created="2026-06-01T16:00:05Z")
    assert any("overlap" in w for w in ingest(conn, [c, d]).warnings)


def test_duplicates_are_refused_unless_allowed(env):
    tmp, conn = env
    a = make(tmp / "a.mp4")
    first = ingest(conn, [a])
    with pytest.raises(DuplicateError, match=f"game {first.game_id}"):
        ingest(conn, [a])
    assert ingest(conn, [a], allow_duplicate=True).game_id != first.game_id


def test_bad_inputs_leave_nothing_behind(env):
    tmp, conn = env
    junk = tmp / "junk.mp4"
    junk.write_bytes(b"not a video" * 100)
    with pytest.raises(IngestError, match="Not a readable video"):
        ingest(conn, [str(junk)])
    with pytest.raises(IngestError, match="File not found"):
        ingest(conn, [str(tmp / "missing.mp4")])
    a = make(tmp / "a.mp4")
    with pytest.raises(IngestError, match="more than once"):
        ingest(conn, [a, a])
    assert db.list_games(conn) == [] and videos(tmp) == []


def test_failed_encode_is_rolled_back(env, monkeypatch):
    tmp, conn = env
    from filmtool import ingest as mod
    monkeypatch.setattr(mod, "_encode_args", lambda *a: ["-c:v", "no_such_encoder"])
    with pytest.raises(IngestError, match="ffmpeg failed"):
        ingest(conn, [make(tmp / "a.avi", vcodec="mpeg4", audio=False)])
    assert db.list_games(conn) == [] and videos(tmp) == []


def test_quality_warnings(env):
    tmp, conn = env
    r = ingest(conn, [make(tmp / "v.mp4", size="90x160")])
    text = " ".join(r.warnings)
    assert "vertical" in text and "low resolution" in text and "whole game" in text


def test_old_databases_are_upgraded(tmp_path):
    path = tmp_path / "old.db"
    old = sqlite3.connect(path)
    old.execute("CREATE TABLE games (id INTEGER PRIMARY KEY, name TEXT NOT NULL, path TEXT NOT NULL, "
                "duration REAL, fps REAL, width INTEGER, height INTEGER)")
    old.execute("INSERT INTO games (name, path) VALUES ('old game', '/x.mp4')")
    old.commit()
    old.close()
    conn = db.connect(path)
    g = db.get_game(conn, 1)
    assert g["status"] == "ready" and "fingerprint" in g


def test_cli_add_prints_order(env, capsys):
    tmp, _ = env
    a = make(tmp / "half1.mp4", color="red", created="2026-06-01T15:00:00Z")
    b = make(tmp / "half2.mp4", color="blue", created="2026-06-01T15:00:03Z")
    main(["add", b, a, "--name", "Finals"])
    out = capsys.readouterr().out
    assert "Added game 1" in out and "by recording time" in out
    assert out.index("half1.mp4") < out.index("half2.mp4")
    with pytest.raises(SystemExit, match="already added"):
        main(["add", b, a])


def test_portrait_and_landscape_chunks_are_joined(env):
    tmp, conn = env
    a = make(tmp / "p1.mp4", color="red", size="320x180", dur=4)
    b = make(tmp / "p2.mp4", color="blue", size="180x320", dur=2)   # phone turned upright
    r = ingest(conn, [a, b], order="given")
    assert r.method == "transcode"
    assert (r.meta["display_width"], r.meta["display_height"]) == (320, 180)
    assert abs(r.meta["duration"] - 6) < 0.4
    out = str(db.videos_dir() / f"{r.game_id}.mp4")
    assert dominant(frame_color(out, 1)) == "r" and dominant(frame_color(out, 5)) == "b"


def test_different_frame_rates_are_not_copied(env):
    tmp, conn = env
    a = make(tmp / "p1.mp4", size="160x90")
    b = make(tmp / "p2.mp4", size="160x90", extra=("-r", "30"))
    r = ingest(conn, [a, b], order="given")
    assert r.method == "transcode"


def test_different_audio_rates_are_not_copied(env):
    tmp, conn = env
    a = make(tmp / "p1.mp4", size="160x90", extra=("-ar", "48000"))
    b = make(tmp / "p2.mp4", size="160x90", extra=("-ar", "44100"))
    r = ingest(conn, [a, b], order="given")
    assert r.method == "transcode" and r.meta["has_audio"]
    out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries",
                          "stream=duration", "-of", "csv=p=0", str(db.videos_dir() / f"{r.game_id}.mp4")],
                         capture_output=True, text=True).stdout
    assert abs(float(out) - 6) < 0.3
