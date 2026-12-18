"""SQLite storage for games, points and tagged events."""
from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS games (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    path TEXT NOT NULL,
    duration REAL, fps REAL, width INTEGER, height INTEGER,
    us TEXT DEFAULT 'Us', them TEXT DEFAULT 'Them',
    created TEXT DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS points (
    id INTEGER PRIMARY KEY,
    game_id INTEGER NOT NULL REFERENCES games(id) ON DELETE CASCADE,
    start REAL NOT NULL,
    end REAL NOT NULL,
    line TEXT CHECK (line IN ('O','D')),
    source TEXT DEFAULT 'manual'
);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY,
    game_id INTEGER NOT NULL REFERENCES games(id) ON DELETE CASCADE,
    t REAL NOT NULL,
    type TEXT NOT NULL,
    team TEXT NOT NULL DEFAULT 'us' CHECK (team IN ('us','them')),
    player TEXT,
    player2 TEXT,
    note TEXT
);
CREATE TABLE IF NOT EXISTS suggestions (
    id INTEGER PRIMARY KEY,
    game_id INTEGER NOT NULL REFERENCES games(id) ON DELETE CASCADE,
    point_id INTEGER REFERENCES points(id) ON DELETE SET NULL,
    t REAL NOT NULL,
    type TEXT NOT NULL CHECK (type IN ('pull','turnover','goal')),
    confidence REAL,
    detail TEXT,                 -- JSON
    status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open','accepted','dismissed'))
);
CREATE INDEX IF NOT EXISTS idx_points_game ON points(game_id, start);
CREATE INDEX IF NOT EXISTS idx_suggestions_game ON suggestions(game_id, t);
CREATE INDEX IF NOT EXISTS idx_events_game ON events(game_id, t);
"""

EVENT_TYPES = ("goal", "throwaway", "drop", "stall", "block")

# Columns added after the first schema; connect() adds any that are missing,
# so databases created by older versions keep working.
GAME_COLUMNS = {
    "source_paths": "TEXT",          # JSON list of the original files, in order
    "fingerprint": "TEXT",           # duplicate detection, see ingest.fingerprint
    "size": "INTEGER",               # bytes, managed copy
    "video_codec": "TEXT",
    "audio_codec": "TEXT",
    "ingest_method": "TEXT",         # remux, transcode, concat
    "status": "TEXT DEFAULT 'ready'",  # ingesting, ready
    "chunk_starts": "TEXT",          # JSON: seconds where each uploaded file after the first begins
    "recorded_at": "TEXT",           # ISO time the first file was recorded, per the camera's clock
}


def data_dir() -> Path:
    d = Path(os.environ.get("FILMTOOL_DATA", "data"))
    d.mkdir(parents=True, exist_ok=True)
    return d


def connect(path: str | os.PathLike | None = None) -> sqlite3.Connection:
    conn = sqlite3.connect(path or data_dir() / "film.db", check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript(SCHEMA)
    _migrate(conn)
    return conn


def _migrate(conn: sqlite3.Connection) -> None:
    have = {r["name"] for r in conn.execute("PRAGMA table_info(games)")}
    for col, decl in GAME_COLUMNS.items():
        if col not in have:
            conn.execute(f"ALTER TABLE games ADD COLUMN {col} {decl}")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_games_fingerprint ON games(fingerprint)")
    conn.commit()


def rows(cur) -> list[dict]:
    return [dict(r) for r in cur.fetchall()]


def start_game(conn, name: str, sources: list[str], fingerprint: str) -> int:
    """Insert a placeholder row while the video is being ingested.

    sources describes the original files, in order: full paths for files added
    from the command line, original filenames for browser uploads.
    """
    cur = conn.execute(
        "INSERT INTO games (name, path, source_paths, fingerprint, status) VALUES (?, '', ?, ?, 'ingesting')",
        (name, json.dumps(sources), fingerprint),
    )
    conn.commit()
    return cur.lastrowid


def finish_game(conn, game_id: int, path: str, meta: dict, method: str,
                chunk_starts: list[float] | None = None, recorded_at: str | None = None) -> None:
    conn.execute(
        """UPDATE games SET path=?, duration=?, fps=?, width=?, height=?, size=?,
           video_codec=?, audio_codec=?, ingest_method=?, chunk_starts=?, recorded_at=?,
           status='ready' WHERE id=?""",
        (os.path.abspath(path), meta["duration"], meta["fps"], meta["display_width"],
         meta["display_height"], meta["size"], meta["video_codec"], meta["audio_codec"],
         method, json.dumps(chunk_starts or []), recorded_at, game_id),
    )
    conn.commit()


def delete_game(conn, game_id: int) -> None:
    conn.execute("DELETE FROM games WHERE id=?", (game_id,))
    conn.commit()


def find_by_fingerprint(conn, fingerprint: str) -> dict | None:
    r = conn.execute("SELECT * FROM games WHERE fingerprint=? AND status='ready'", (fingerprint,)).fetchone()
    return dict(r) if r else None


def get_suggestions(conn, game_id: int) -> list[dict]:
    out = rows(conn.execute("SELECT * FROM suggestions WHERE game_id=? ORDER BY t", (game_id,)))
    for r in out:
        r["detail"] = json.loads(r["detail"] or "{}")
    return out


def save_analysis(conn, game_id: int, segments, suggestions) -> None:
    """Replace automatic points and open suggestions; keep points a person
    added or corrected, and anything a person already accepted or dismissed.
    Detected points that overlap a kept point are skipped."""
    conn.execute("DELETE FROM suggestions WHERE game_id=? AND status='open'", (game_id,))
    conn.execute("DELETE FROM points WHERE game_id=? AND source='auto'", (game_id,))
    kept = rows(conn.execute("SELECT start, end FROM points WHERE game_id=?", (game_id,)))
    ids = []
    for s, e in segments:
        if any(s < k["end"] and e > k["start"] for k in kept):
            ids.append(None)
            continue
        cur = conn.execute("INSERT INTO points (game_id, start, end, source) VALUES (?,?,?, 'auto')",
                           (game_id, float(s), float(e)))
        ids.append(cur.lastrowid)
    decided = rows(conn.execute(
        "SELECT type, t FROM suggestions WHERE game_id=? AND status IN ('accepted','dismissed')", (game_id,)))
    for sg in suggestions:
        if any(d["type"] == sg.type and abs(d["t"] - sg.t) < 3 for d in decided):
            continue  # don't re-suggest something a person already decided
        if ids[sg.point_index] is None:
            continue  # its point overlaps one a person kept
        conn.execute(
            "INSERT INTO suggestions (game_id, point_id, t, type, confidence, detail) VALUES (?,?,?,?,?,?)",
            (game_id, ids[sg.point_index], sg.t, sg.type, sg.confidence, json.dumps(sg.detail)),
        )
    conn.commit()


def analysis_dir() -> Path:
    d = data_dir() / "analysis"
    d.mkdir(parents=True, exist_ok=True)
    return d


def videos_dir() -> Path:
    d = data_dir() / "videos"
    d.mkdir(parents=True, exist_ok=True)
    return d


def get_game(conn, game_id: int) -> dict | None:
    r = conn.execute("SELECT * FROM games WHERE id=?", (game_id,)).fetchone()
    return dict(r) if r else None


def list_games(conn) -> list[dict]:
    return rows(conn.execute("SELECT * FROM games ORDER BY id DESC"))


def get_points(conn, game_id: int) -> list[dict]:
    return rows(conn.execute("SELECT * FROM points WHERE game_id=? ORDER BY start", (game_id,)))


def get_events(conn, game_id: int) -> list[dict]:
    return rows(conn.execute("SELECT * FROM events WHERE game_id=? ORDER BY t", (game_id,)))


def replace_auto_points(conn, game_id: int, segments) -> None:
    conn.execute("DELETE FROM points WHERE game_id=? AND source='auto'", (game_id,))
    conn.executemany(
        "INSERT INTO points (game_id, start, end, source) VALUES (?,?,?, 'auto')",
        [(game_id, float(s), float(e)) for s, e in segments],
    )
    conn.commit()
