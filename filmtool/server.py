"""Web app for reviewing points and tagging events."""
from __future__ import annotations

import csv
import io
import os
from pathlib import Path
from typing import Literal, Optional

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import db
from .stats import compute_stats

STATIC = Path(__file__).parent / "static"


class PointIn(BaseModel):
    start: float
    end: float
    line: Optional[Literal["O", "D"]] = None


class PointPatch(BaseModel):
    start: Optional[float] = None
    end: Optional[float] = None
    line: Optional[Literal["O", "D", ""]] = None


class EventIn(BaseModel):
    t: float
    type: Literal["goal", "throwaway", "drop", "stall", "block"]
    team: Literal["us", "them"] = "us"
    player: Optional[str] = None
    player2: Optional[str] = None
    note: Optional[str] = None


class EventPatch(BaseModel):
    t: Optional[float] = None
    type: Optional[Literal["goal", "throwaway", "drop", "stall", "block"]] = None
    team: Optional[Literal["us", "them"]] = None
    player: Optional[str] = None
    player2: Optional[str] = None
    note: Optional[str] = None


class GamePatch(BaseModel):
    name: Optional[str] = None
    us: Optional[str] = None
    them: Optional[str] = None


def create_app(db_path: str | None = None) -> FastAPI:
    conn = db.connect(db_path)
    app = FastAPI(title="filmtool")

    def game_or_404(game_id: int) -> dict:
        g = db.get_game(conn, game_id)
        if not g:
            raise HTTPException(404, "game not found")
        return g

    def update(table: str, row_id: int, fields: dict):
        fields = {k: (None if v == "" else v) for k, v in fields.items()}
        if not fields:
            return
        sets = ", ".join(f"{k}=?" for k in fields)
        cur = conn.execute(f"UPDATE {table} SET {sets} WHERE id=?", (*fields.values(), row_id))
        conn.commit()
        if cur.rowcount == 0:
            raise HTTPException(404, f"{table[:-1]} not found")

    @app.get("/api/games")
    def games():
        return db.list_games(conn)

    @app.get("/api/games/{game_id}")
    def game(game_id: int):
        g = game_or_404(game_id)
        points = db.get_points(conn, game_id)
        events = db.get_events(conn, game_id)
        stats = compute_stats(points, events)
        return {"game": g, "points": stats.pop("points"), "events": events, "stats": stats}

    @app.patch("/api/games/{game_id}")
    def patch_game(game_id: int, body: GamePatch):
        game_or_404(game_id)
        update("games", game_id, body.model_dump(exclude_unset=True))
        return {"ok": True}

    @app.get("/api/games/{game_id}/video")
    def video(game_id: int):
        g = game_or_404(game_id)
        if not os.path.exists(g["path"]):
            raise HTTPException(404, "video file missing")
        return FileResponse(g["path"])  # supports HTTP Range for seeking

    @app.get("/api/games/{game_id}/activity")
    def activity(game_id: int):
        game_or_404(game_id)
        return db.load_activity(game_id) or {"motion": [], "pan": []}

    @app.post("/api/games/{game_id}/points")
    def add_point(game_id: int, body: PointIn):
        game_or_404(game_id)
        if body.end <= body.start:
            raise HTTPException(400, "end must be after start")
        cur = conn.execute(
            "INSERT INTO points (game_id, start, end, line, source) VALUES (?,?,?,?, 'manual')",
            (game_id, body.start, body.end, body.line),
        )
        conn.commit()
        return {"id": cur.lastrowid}

    @app.patch("/api/points/{point_id}")
    def patch_point(point_id: int, body: PointPatch):
        update("points", point_id, body.model_dump(exclude_unset=True))
        return {"ok": True}

    @app.delete("/api/points/{point_id}")
    def delete_point(point_id: int):
        conn.execute("DELETE FROM points WHERE id=?", (point_id,))
        conn.commit()
        return {"ok": True}

    @app.post("/api/points/{point_id}/merge-next")
    def merge_next(point_id: int):
        p = conn.execute("SELECT * FROM points WHERE id=?", (point_id,)).fetchone()
        if not p:
            raise HTTPException(404, "point not found")
        nxt = conn.execute(
            "SELECT * FROM points WHERE game_id=? AND start>? ORDER BY start LIMIT 1",
            (p["game_id"], p["start"]),
        ).fetchone()
        if not nxt:
            raise HTTPException(400, "no next point")
        conn.execute("UPDATE points SET end=? WHERE id=?", (max(p["end"], nxt["end"]), point_id))
        conn.execute("DELETE FROM points WHERE id=?", (nxt["id"],))
        conn.commit()
        return {"ok": True}

    @app.post("/api/games/{game_id}/events")
    def add_event(game_id: int, body: EventIn):
        game_or_404(game_id)
        cur = conn.execute(
            "INSERT INTO events (game_id, t, type, team, player, player2, note) VALUES (?,?,?,?,?,?,?)",
            (game_id, body.t, body.type, body.team, body.player or None, body.player2 or None, body.note),
        )
        conn.commit()
        return {"id": cur.lastrowid}

    @app.patch("/api/events/{event_id}")
    def patch_event(event_id: int, body: EventPatch):
        update("events", event_id, body.model_dump(exclude_unset=True))
        return {"ok": True}

    @app.delete("/api/events/{event_id}")
    def delete_event(event_id: int):
        conn.execute("DELETE FROM events WHERE id=?", (event_id,))
        conn.commit()
        return {"ok": True}

    def to_csv(rows_: list[dict]) -> str:
        buf = io.StringIO()
        if rows_:
            w = csv.DictWriter(buf, fieldnames=list(rows_[0].keys()))
            w.writeheader()
            w.writerows(rows_)
        return buf.getvalue()

    @app.get("/api/games/{game_id}/players.csv", response_class=PlainTextResponse)
    def players_csv(game_id: int):
        game_or_404(game_id)
        s = compute_stats(db.get_points(conn, game_id), db.get_events(conn, game_id))
        return to_csv(s["players"])

    @app.get("/api/games/{game_id}/events.csv", response_class=PlainTextResponse)
    def events_csv(game_id: int):
        game_or_404(game_id)
        return to_csv(db.get_events(conn, game_id))

    @app.get("/")
    def index():
        return FileResponse(STATIC / "index.html")

    app.mount("/static", StaticFiles(directory=STATIC), name="static")
    return app
