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
CREATE INDEX IF NOT EXISTS idx_points_game ON points(game_id, start);
CREATE INDEX IF NOT EXISTS idx_events_game ON events(game_id, t);
"""

EVENT_TYPES = ("goal", "throwaway", "drop", "stall", "block")


def data_dir() -> Path:
    d = Path(os.environ.get("FILMTOOL_DATA", "data"))
    d.mkdir(parents=True, exist_ok=True)
    return d


def connect(path: str | os.PathLike | None = None) -> sqlite3.Connection:
    conn = sqlite3.connect(path or data_dir() / "film.db", check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript(SCHEMA)
    return conn


def rows(cur) -> list[dict]:
    return [dict(r) for r in cur.fetchall()]


def add_game(conn, name: str, path: str, meta: dict) -> int:
    cur = conn.execute(
        "INSERT INTO games (name, path, duration, fps, width, height) VALUES (?,?,?,?,?,?)",
        (name, os.path.abspath(path), meta["duration"], meta["fps"], meta["width"], meta["height"]),
    )
    conn.commit()
    return cur.lastrowid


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


def activity_path(game_id: int) -> Path:
    return data_dir() / f"activity_{game_id}.json"


def save_activity(game_id: int, activity: dict) -> None:
    activity_path(game_id).write_text(json.dumps(activity))


def load_activity(game_id: int) -> dict | None:
    p = activity_path(game_id)
    return json.loads(p.read_text()) if p.exists() else None
