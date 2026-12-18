"""Web app: upload game videos and watch them.

Uploads are streamed straight to disk, one file per request, into
data/uploads/<upload id>/<index>/<original name>. A single background worker
then runs the same ingestion as the command line, one game at a time.
"""
from __future__ import annotations

import hashlib
import hmac
import os
import queue
import re
import shutil
import threading
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal, Optional

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

import json

from . import db, storage
from .analyze import activity_at, analyze_game, find_players, load_activity, players_enabled, redetect
from .players import FAR_ACTIVE, accuracy as players_accuracy, boxes as player_boxes, load as load_players, ratings_at
from .points import evaluate
from . import ultianalytics as ua
from .ingest import DuplicateError, IngestError, ingest
from .suggest import resolve_teams
from . import testdata

STATIC = Path(__file__).parent / "static"
UPLOAD_ID = re.compile(r"^[0-9a-f]{32}$")
MAX_FILES = 50
STALE_UPLOAD_SECONDS = 24 * 3600
VIDEO_LINK_SECONDS = 6 * 3600
OPEN_PATHS = {"/api/health"}  # reachable without the access token


def settings() -> dict:
    """Read configuration from the environment.

    FILMTOOL_TOKEN         access token; when set, every API call needs it
    FILMTOOL_TESTDATA_AUTO comma-separated test videos or games (from splicertestdata) to
                           import when the server starts, unless a game of that name exists
    FILMTOOL_CORS_ORIGINS  comma-separated sites allowed to call the API from a
                           browser, e.g. https://alexyou8021.github.io
    """
    origins = [o.strip().rstrip("/") for o in os.environ.get("FILMTOOL_CORS_ORIGINS", "").split(",") if o.strip()]
    return {"token": os.environ.get("FILMTOOL_TOKEN") or None, "origins": origins}


def sign_video(secret: str, game_id: int, expires: int) -> str:
    return hmac.new(secret.encode(), f"video:{game_id}:{expires}".encode(), hashlib.sha256).hexdigest()


def video_link(secret: Optional[str], game_id: int, now: Optional[float] = None) -> str:
    """Path for playing a game's video. A <video> tag can't send the token,
    so when a token is set the link carries an expiring signature instead."""
    path = f"/api/games/{game_id}/video"
    if not secret:
        return path
    expires = int((now or time.time()) + VIDEO_LINK_SECONDS)
    return f"{path}?expires={expires}&sig={sign_video(secret, game_id, expires)}"


def uploads_dir() -> Path:
    d = db.data_dir() / "uploads"
    d.mkdir(parents=True, exist_ok=True)
    return d


def safe_name(name: str) -> str:
    """Keep only a plain filename: no folders, no odd characters."""
    base = os.path.basename((name or "").replace("\\", "/"))
    base = re.sub(r"[^A-Za-z0-9._ ()-]", "_", base).strip(" .")
    return base[:120] or "video"


def staged_files(upload: Path) -> tuple[list[str], list[str]]:
    """(paths, original names) in the order the files were added."""
    paths, names = [], []
    slots = sorted((p for p in upload.iterdir() if p.is_dir() and p.name.isdigit()), key=lambda p: int(p.name))
    for slot in slots:
        files = [f for f in slot.iterdir() if f.is_file() and not f.name.endswith(".part")]
        if files:
            paths.append(str(files[0]))
            names.append(files[0].name)
    return paths, names


def staged_bytes() -> int:
    """Bytes of uploads waiting on this server (they'll go to cloud storage once merged)."""
    return sum(f.stat().st_size for f in uploads_dir().rglob("*") if f.is_file())


def clear_stale_uploads(max_age: float = STALE_UPLOAD_SECONDS) -> None:
    now = time.time()
    for d in uploads_dir().iterdir():
        if d.is_dir() and now - d.stat().st_mtime > max_age:
            shutil.rmtree(d, ignore_errors=True)


class PointPatch(BaseModel):
    line: Optional[Literal["O", "D", ""]] = None
    start: Optional[float] = Field(None, ge=0)
    end: Optional[float] = Field(None, ge=0)


class PointIn(BaseModel):
    start: float = Field(ge=0)
    end: float = Field(ge=0)


class UATeamIn(BaseModel):
    team: str = Field(min_length=1, max_length=40)
    password: Optional[str] = Field(None, max_length=200)   # used for this request only, never stored


class UAImportIn(UATeamIn):
    ua_game: str = Field(min_length=1, max_length=60)
    sync_point: Optional[int] = Field(None, ge=1)         # with sync_time: stats point N starts here
    sync_time: Optional[float] = Field(None, ge=0)


class UASyncIn(BaseModel):
    sync_point: int = Field(ge=1)
    sync_time: float = Field(ge=0)


class DetectIn(BaseModel):
    sensitivity: Optional[float] = Field(None, ge=0, le=1)
    min_gap: Optional[int] = Field(None, ge=0, le=600)
    min_point: Optional[int] = Field(None, ge=1, le=600)


class AcceptIn(BaseModel):
    team: Optional[Literal["us", "them"]] = None
    event_type: Literal["goal", "throwaway", "drop", "stall", "block"] = "throwaway"


class IngestRequest(BaseModel):
    name: Optional[str] = Field(None, max_length=200)
    order: Literal["auto", "time", "name", "given"] = "auto"
    allow_duplicate: bool = False


class Jobs:
    """In-memory job list with one worker thread, so games are processed one at a time."""

    def __init__(self):
        self.jobs: dict[str, dict] = {}
        self.lock = threading.Lock()
        self.queue: queue.Queue = queue.Queue()
        threading.Thread(target=self._work, daemon=True).start()

    def submit(self, upload_id: Optional[str], req: Optional[IngestRequest], game_id: Optional[int] = None,
               test_video: Optional[str] = None, only_if_missing: bool = False) -> dict:
        """Queue an upload to merge into a game, or with game_id, analyze a game, or with
        test_video, download a test video (or game) from splicertestdata and add it."""
        job = {"id": uuid.uuid4().hex, "upload_id": upload_id, "game_id": game_id, "test_video": test_video,
               "only_if_missing": only_if_missing, "status": "queued",
               "stage": None, "progress": 0.0, "result": None, "error": None, "duplicate_of": None}
        with self.lock:
            self.jobs[job["id"]] = job
        self.queue.put((job, req))
        return dict(job)

    def get(self, job_id: str) -> Optional[dict]:
        with self.lock:
            j = self.jobs.get(job_id)
            return dict(j) if j else None

    def active_for(self, upload_id: Optional[str] = None, game_id: Optional[int] = None,
                   test_video: Optional[str] = None) -> bool:
        with self.lock:
            return any(j["status"] in ("queued", "running")
                       and ((upload_id and j["upload_id"] == upload_id) or (game_id and j["game_id"] == game_id)
                            or (test_video and j["test_video"] == test_video))
                       for j in self.jobs.values())

    def analysis_for(self, game_id: int) -> Optional[dict]:
        """The queued or running analysis job for a game, if any."""
        with self.lock:
            for j in self.jobs.values():
                if j["upload_id"] is None and not j["test_video"] and j["game_id"] == game_id \
                        and j["status"] in ("queued", "running"):
                    return dict(j)
        return None

    def last_analysis(self, game_id: int) -> Optional[dict]:
        """The latest finished analysis job for a game (kept in memory until a restart)."""
        with self.lock:
            done = [j for j in self.jobs.values() if j["upload_id"] is None and not j["test_video"]
                    and j["game_id"] == game_id
                    and j["status"] in ("done", "failed")]
            return dict(done[-1]) if done else None

    def _set(self, job: dict, **kw) -> None:
        with self.lock:
            job.update(kw)

    def _analyze(self, conn, job: dict, game_id: int) -> dict:
        self._set(job, stage="analyzing", progress=0.0)
        try:
            analysis = analyze_game(conn, game_id, progress=lambda f: self._set(job, progress=round(f, 3)))
        except Exception as e:  # the game is still usable without analysis
            return {"error": f"Finding points failed: {e}"}
        if players_enabled():
            # the points are saved already, so the page can show them while this runs
            self._set(job, stage="finding players", progress=0.0)
            try:
                analysis["players"] = find_players(conn, game_id,
                                                   progress=lambda f: self._set(job, progress=round(f, 3)))
            except Exception as e:  # points and activity are still good
                analysis["players_error"] = f"Finding players failed: {e}"
        return analysis

    def _work(self) -> None:
        while True:
            job, req = self.queue.get()
            self._set(job, status="running")
            conn = db.connect()
            if job["test_video"]:
                try:
                    self._import_test_video(conn, job, req)
                finally:
                    conn.close()
                continue
            if job["upload_id"] is None:  # re-analysis of an existing game
                try:
                    analysis = self._analyze(conn, job, job["game_id"])
                    self._set(job, status="failed" if "error" in analysis else "done",
                              error=analysis.get("error"), result={"analysis": analysis}, progress=1.0)
                finally:
                    conn.close()
                    storage.db_changed()
                continue
            upload = uploads_dir() / job["upload_id"]
            try:
                self._set(job, stage="merging")
                paths, names = staged_files(upload)
                r = ingest(conn, paths, name=req.name or None, order=req.order,
                           allow_duplicate=req.allow_duplicate, source_names=names,
                           progress=lambda f: self._set(job, progress=round(f, 3)))
                result = ingest_result(r)
                shutil.rmtree(upload, ignore_errors=True)  # the merged copy is all we keep
                # Analysis is separate: started from the Analyze button (POST /api/games/{id}/analyze).
                self._set(job, game_id=r.game_id, status="done", progress=1.0, result=result)
            except DuplicateError as e:
                self._set(job, status="failed", error=str(e), duplicate_of=e.game["id"])
            except IngestError as e:
                self._set(job, status="failed", error=str(e))
            except Exception as e:  # keep the worker alive whatever happens
                self._set(job, status="failed", error=f"Unexpected error: {e}")
            finally:
                conn.close()
                storage.db_changed()


    def _import_test_video(self, conn, job: dict, req: Optional[IngestRequest]) -> None:
        videos: list[dict] = []
        try:
            m = testdata.manifest()
            videos = testdata.find(m, job["test_video"])
            total, done, paths = sum(v["size"] for v in videos), 0, []
            self._set(job, stage="downloading")
            for v in videos:
                paths.append(testdata.fetch(v, progress=lambda d, n, base=done: self._set(
                    job, progress=round((base + d) / total, 3))))
                done += v["size"]
            self._set(job, stage="merging", progress=0.0)
            name = testdata.game_name(m, job["test_video"])
            if job["only_if_missing"]:
                have = conn.execute("SELECT id FROM games WHERE name=? AND status='ready'", (name,)).fetchone()
                if have:
                    self._set(job, game_id=have[0], status="done", progress=1.0,
                              result={"skipped": True, "game_id": have[0], "name": name})
                    return
            r = ingest(conn, [str(p) for p in paths], name=name, order="given",
                       allow_duplicate=bool(req and req.allow_duplicate), source_names=[v["file"] for v in videos],
                       progress=lambda f: self._set(job, progress=round(f, 3)))
            self._set(job, game_id=r.game_id, status="done", progress=1.0, result={**ingest_result(r), "name": name})
        except DuplicateError as e:
            self._set(job, status="failed", error=str(e), duplicate_of=e.game["id"])
        except (testdata.TestDataError, IngestError) as e:
            self._set(job, status="failed", error=str(e))
        except Exception as e:
            self._set(job, status="failed", error=f"Unexpected error: {e}")
        finally:
            # the merged game has its own copy: don't keep the downloads on a small server's disk
            for v in videos:
                (testdata.cache_dir() / v["file"]).unlink(missing_ok=True)


def ingest_result(r) -> dict:
    m = r.meta
    return {
        "game_id": r.game_id, "method": r.method, "reasons": r.reasons,
        "warnings": r.warnings, "order_reason": r.order_reason,
        "files": [{"name": n, "duration": s["duration"],
                   "recorded": s["creation_time"].isoformat() if s["creation_time"] else None}
                  for n, s in zip(r.source_names, r.sources)],
        "duration": m["duration"], "width": m["display_width"],
        "height": m["display_height"], "size": m["size"],
        "video_url": video_link(settings()["token"], r.game_id),
    }


def create_app() -> FastAPI:
    cfg = settings()
    token = cfg["token"]
    storage.restore_db()     # a fresh server (e.g. after a restart) gets the database back
    storage.start_backups()

    @asynccontextmanager
    async def lifespan(app):
        yield
        storage.stop_backups()   # last backup before shutting down

    app = FastAPI(title="filmtool", lifespan=lifespan)
    conn = db.connect()
    jobs = Jobs()
    # test videos to have on hand after every restart (a free host's disk starts empty)
    for name in filter(None, (n.strip() for n in os.environ.get("FILMTOOL_TESTDATA_AUTO", "").split(","))):
        jobs.submit(None, None, test_video=name, only_if_missing=True)
    clear_stale_uploads()

    @app.middleware("http")
    async def require_token(request: Request, call_next):
        path = request.url.path
        if (token and path.startswith("/api/") and path not in OPEN_PATHS
                and request.method != "OPTIONS" and not re.fullmatch(r"/api/games/\d+/video", path)):
            given = request.headers.get("authorization", "")
            if not hmac.compare_digest(given.encode(), f"Bearer {token}".encode()):
                return JSONResponse({"detail": "Access token missing or wrong"}, status_code=401)
        return await call_next(request)

    @app.middleware("http")
    async def note_changes(request: Request, call_next):
        response = await call_next(request)
        if request.method in ("POST", "PUT", "PATCH", "DELETE") and response.status_code < 400:
            storage.db_changed()   # back the database up soon
        return response

    if cfg["origins"]:
        # Added after the token check so it wraps it: error responses carry CORS headers too.
        app.add_middleware(
            CORSMiddleware, allow_origins=cfg["origins"],
            allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
            allow_headers=["Authorization", "Content-Type"],
        )

    @app.get("/api/health")
    def health():
        return {"ok": True, "auth_required": bool(token)}

    def upload_or_404(upload_id: str) -> Path:
        d = uploads_dir() / upload_id
        if not UPLOAD_ID.match(upload_id) or not d.is_dir():
            raise HTTPException(404, "Upload not found")
        return d

    @app.post("/api/uploads")
    def new_upload():
        upload_id = uuid.uuid4().hex
        (uploads_dir() / upload_id).mkdir()
        return {"upload_id": upload_id}

    @app.put("/api/uploads/{upload_id}/files/{index}")
    async def put_file(upload_id: str, index: int, name: str, request: Request):
        upload = upload_or_404(upload_id)
        if not 0 <= index < MAX_FILES:
            raise HTTPException(400, f"At most {MAX_FILES} files per game")
        if jobs.active_for(upload_id):
            raise HTTPException(409, "This upload is already being processed")
        b = storage.bucket()
        declared = int(request.headers.get("content-length") or 0)
        if b and declared:
            try:
                b.check_room(declared, reserved=staged_bytes())
            except storage.StorageFull as e:
                raise HTTPException(507, str(e))
            except storage.StorageError as e:
                raise HTTPException(502, str(e))
        slot = upload / str(index)
        if slot.exists():
            shutil.rmtree(slot)  # re-sending a file replaces it
        slot.mkdir()
        final = slot / safe_name(name)
        part = slot / (final.name + ".part")
        size = 0
        try:
            with open(part, "wb") as f:
                async for chunk in request.stream():
                    f.write(chunk)
                    size += len(chunk)
        except BaseException:
            shutil.rmtree(slot, ignore_errors=True)  # client went away mid-upload
            raise
        if size == 0:
            shutil.rmtree(slot, ignore_errors=True)
            raise HTTPException(400, "Empty file")
        os.replace(part, final)
        return {"name": final.name, "size": size}

    @app.delete("/api/uploads/{upload_id}")
    def cancel_upload(upload_id: str):
        upload = upload_or_404(upload_id)
        if jobs.active_for(upload_id):
            raise HTTPException(409, "This upload is being processed")
        shutil.rmtree(upload, ignore_errors=True)
        return {"ok": True}

    @app.post("/api/uploads/{upload_id}/ingest")
    def start_ingest(upload_id: str, req: IngestRequest):
        upload = upload_or_404(upload_id)
        if jobs.active_for(upload_id):
            raise HTTPException(409, "This upload is already being processed")
        if not staged_files(upload)[0]:
            raise HTTPException(400, "No files uploaded")
        return jobs.submit(upload_id, req)

    @app.get("/api/testdata")
    def test_videos():
        """The test games and videos in splicertestdata that can be imported."""
        try:
            m = testdata.manifest()
        except testdata.TestDataError as e:
            raise HTTPException(502, str(e))
        items = []
        for g in m.get("games", []):
            vs = testdata.find(m, g["id"])
            items.append({"id": g["id"], "name": g.get("name", g["id"]), "parts": len(vs),
                          "duration": sum(v.get("duration", 0) for v in vs), "size": sum(v["size"] for v in vs)})
        for v in m.get("videos", []):
            if not v.get("game"):
                items.append({"id": v["name"], "name": v["name"], "description": v.get("description"), "parts": 1,
                              "duration": v.get("duration", 0), "size": v["size"]})
        return {"items": items}

    @app.post("/api/testdata/{name}/import")
    def import_test_video(name: str, req: Optional[IngestRequest] = None):
        if jobs.active_for(test_video=name):
            raise HTTPException(409, "Already being imported")
        try:
            testdata.find(testdata.manifest(), name)
        except testdata.TestDataError as e:
            raise HTTPException(404, str(e))
        return jobs.submit(None, req, test_video=name)

    @app.get("/api/jobs/{job_id}")
    def job(job_id: str):
        j = jobs.get(job_id)
        if not j:
            raise HTTPException(404, "Job not found")
        return j

    @app.get("/api/games")
    def games():
        return [public_game(g) for g in db.list_games(conn)]

    @app.get("/api/games/{game_id}/video")
    def video(game_id: int, expires: int = 0, sig: str = ""):
        if token:
            good = hmac.compare_digest(sig, sign_video(token, game_id, expires))
            if not good or expires < time.time():
                raise HTTPException(403, "Video link expired or invalid. Reload the page.")
        g = db.get_game(conn, game_id)
        if not g or g["status"] != "ready":
            raise HTTPException(404, "Video not found")
        b = storage.bucket()
        if b:   # the browser streams it straight from cloud storage, with a temporary link
            return RedirectResponse(b.link(f"videos/{game_id}.mp4", VIDEO_LINK_SECONDS), status_code=307)
        path = storage.local_video(g)
        if not path:
            raise HTTPException(404, "Video not found")
        return FileResponse(path, media_type="video/mp4")  # handles Range for seeking

    @app.delete("/api/games/{game_id}")
    def delete_game(game_id: int):
        """Delete a game, its video and analysis, here and in cloud storage."""
        game_or_404(game_id)
        if jobs.active_for(game_id=game_id):
            raise HTTPException(409, "This game is being analyzed")
        try:
            storage.delete_game(conn, game_id)
        except storage.StorageError as e:
            raise HTTPException(502, str(e))
        return {"ok": True}

    @app.get("/api/storage")
    def storage_usage():
        b = storage.bucket()
        if not b:
            return {"cloud": False}
        try:
            return {"cloud": True, "used": b.used(), "limit": b.max_bytes}
        except storage.StorageError as e:
            raise HTTPException(502, str(e))

    def public_game(g: dict) -> dict:
        g = {k: v for k, v in g.items() if k not in ("path", "fingerprint")}  # no server paths
        g["video_url"] = video_link(token, g["id"]) if g["status"] == "ready" else None
        try:
            g["analyzed"] = storage.ensure_local(db.analysis_dir() / f"{g['id']}.json")
        except storage.StorageError:
            g["analyzed"] = False
        g["point_count"] = conn.execute("SELECT COUNT(*) FROM points WHERE game_id=?", (g["id"],)).fetchone()[0]
        job = jobs.analysis_for(g["id"])
        g["analysis"] = ({"status": job["status"], "stage": job["stage"], "progress": job["progress"]}
                         if job else None)
        return g

    def game_or_404(game_id: int) -> dict:
        g = db.get_game(conn, game_id)
        if not g:
            raise HTTPException(404, "Game not found")
        return g

    def suggestion_or_404(sid: int) -> dict:
        r = conn.execute("SELECT * FROM suggestions WHERE id=?", (sid,)).fetchone()
        if not r:
            raise HTTPException(404, "Suggestion not found")
        r = dict(r)
        r["detail"] = json.loads(r["detail"] or "{}")
        return r

    def resolved(game_id: int):
        points = db.get_points(conn, game_id)
        sugs = db.get_suggestions(conn, game_id)
        events = db.get_events(conn, game_id)
        return points, sugs, events, resolve_teams(points, sugs, events)

    @app.get("/api/games/{game_id}")
    def game_detail(game_id: int):
        g = game_or_404(game_id)
        points, sugs, events, teams = resolved(game_id)
        us = them = 0
        for p in points:
            info = teams["points"][p["id"]]
            p.update(info)
            us += info["scorer"] == "us"
            them += info["scorer"] == "them"
            p["score_us"], p["score_them"] = us, them
        for sg in sugs:
            sg["team"] = teams["suggestions"].get(sg["id"])
        pub = public_game(g)
        last = jobs.last_analysis(game_id)
        players_error = ((last.get("result") or {}).get("analysis") or {}).get("players_error") if last else None
        return {"game": pub, "points": points, "suggestions": sugs, "events": events,
                "analyzing": pub["analysis"] is not None, "analyzed": pub["analyzed"],
                "players_error": players_error}

    @app.get("/api/games/{game_id}/activity")
    def activity(game_id: int):
        game_or_404(game_id)
        a = load_activity(game_id) or {}
        keys = ("score", "smoothed", "motion", "pan", "pan_x", "area_1", "area_2", "area_4", "area_8", "splits")
        out = {k: a.get(k, []) for k in keys}
        out.update(levels=a.get("levels", {}), weights=a.get("weights", {}), settings=a.get("settings", {}))
        return out

    @app.get("/api/games/{game_id}/activity/at")
    def activity_point(game_id: int, t: float, to: Optional[float] = None):
        """How much activity there was at second t (or on average from t to `to`)."""
        game_or_404(game_id)
        a = load_activity(game_id)
        if not a or "smoothed" not in a:
            raise HTTPException(409, "This game hasn't been analyzed yet")
        out = activity_at(a, t, to)
        pl = load_players(game_id)
        out["players"] = ratings_at(pl, t, to) if pl else {}
        return out

    @app.get("/api/games/{game_id}/ratings")
    def player_ratings(game_id: int):
        """Per second: share of each team's players moving, and the far players' speed."""
        game_or_404(game_id)
        pl = load_players(game_id) or {}
        c = pl.get("counts", {})
        out = {k: c.get(k, []) for k in ("A_motion", "B_motion", "far_speed", "far_speed_5s", "A", "B",
                                         "A_all", "B_all", "crowd")}
        out.update(teams={k: (pl.get("teams") or {}).get(k) for k in "AB"}, far_active=FAR_ACTIVE)
        pts = [(p["start"], p["end"]) for p in db.get_points(conn, game_id)]
        out["accuracy"] = players_accuracy(c, pts) if c.get("far_speed_5s") else None
        return out

    @app.get("/api/games/{game_id}/players/boxes")
    def players_boxes(game_id: int):
        """Every person found, about twice a second, for drawing boxes over the video."""
        g = game_or_404(game_id)
        r = load_players(game_id)
        if r is None:
            raise HTTPException(404, "Players haven't been found for this game yet: press Analyze")
        # older results don't say what size the boxes are in: the scan's frames are at most
        # 1280 wide, in the video's shape
        fw = min(1280, g.get("width") or 1280) // 2 * 2
        fh = int(round(fw * (g.get("height") or 720) / (g.get("width") or 1280) / 2)) * 2
        return player_boxes(r, (fh, fw))

    @app.post("/api/games/{game_id}/detect")
    def detect(game_id: int, body: DetectIn):
        """Find points again with new settings, from the saved motion data (fast)."""
        game_or_404(game_id)
        if jobs.active_for(game_id=game_id):
            raise HTTPException(409, "This game is being analyzed")
        try:
            return redetect(conn, game_id, **body.model_dump())
        except LookupError as e:
            raise HTTPException(409, str(e))

    ua_base = os.environ.get("FILMTOOL_UA_BASE", ua.BASE)

    @app.post("/api/stats/games")
    def stats_games(body: UATeamIn):
        """A team's games on UltiAnalytics."""
        try:
            return ua.list_games(body.team, body.password or None, ua_base)
        except ua.StatsError as e:
            raise HTTPException(502, str(e))

    @app.get("/api/games/{game_id}/stats")
    def stats_get(game_id: int):
        game_or_404(game_id)
        s = ua.summary(conn, game_id)
        if not s:
            raise HTTPException(404, "No stats imported for this game")
        return s

    @app.post("/api/games/{game_id}/stats")
    def stats_import(game_id: int, body: UAImportIn):
        """Download a game's stats from UltiAnalytics and line them up with this video."""
        game_or_404(game_id)
        sync = (body.sync_point, body.sync_time) if body.sync_point and body.sync_time is not None else None
        try:
            parsed = ua.parse_game(ua.fetch_game(body.team, body.ua_game, body.password or None, ua_base))
            return ua.import_game(conn, game_id, parsed, team_id=body.team, sync=sync)
        except ua.StatsError as e:
            raise HTTPException(502 if "reach" in str(e) or "error" in str(e) else 400, str(e))

    @app.post("/api/games/{game_id}/stats/sync")
    def stats_sync(game_id: int, body: UASyncIn):
        """Line the stats up by hand: stats point N starts at this video time."""
        game_or_404(game_id)
        data = ua.load(game_id)
        if not data:
            raise HTTPException(404, "No stats imported for this game")
        try:
            return ua.import_game(conn, game_id, data["game"], team_id=data.get("team_id", ""),
                                  sync=(body.sync_point, body.sync_time))
        except ua.StatsError as e:
            raise HTTPException(400, str(e))

    @app.delete("/api/games/{game_id}/stats")
    def stats_delete(game_id: int):
        game_or_404(game_id)
        ua.delete(game_id)
        return {"ok": True}

    @app.get("/api/games/{game_id}/accuracy")
    def accuracy(game_id: int):
        """Detected points (as first found) compared with the points now, after corrections."""
        game_or_404(game_id)
        a = load_activity(game_id) or {}
        auto = [tuple(p) for p in a.get("auto_points", [])]
        current = db.get_points(conn, game_id)
        corrected = sum(1 for p in current if p["source"] == "manual")
        r = evaluate(auto, [(p["start"], p["end"]) for p in current], tol=15)
        r["corrected"] = corrected
        return r

    @app.post("/api/games/{game_id}/points")
    def add_point(game_id: int, body: PointIn):
        game_or_404(game_id)
        if body.end <= body.start:
            raise HTTPException(400, "A point must end after it starts")
        cur = conn.execute("INSERT INTO points (game_id, start, end, source) VALUES (?,?,?, 'manual')",
                           (game_id, body.start, body.end))
        conn.commit()
        return {"id": cur.lastrowid}

    @app.delete("/api/points/{point_id}")
    def delete_point(point_id: int):
        conn.execute("DELETE FROM points WHERE id=?", (point_id,))
        conn.commit()
        return {"ok": True}

    @app.post("/api/points/{point_id}/merge-next")
    def merge_next(point_id: int):
        p = conn.execute("SELECT * FROM points WHERE id=?", (point_id,)).fetchone()
        if not p:
            raise HTTPException(404, "Point not found")
        nxt = conn.execute("SELECT * FROM points WHERE game_id=? AND start>? ORDER BY start LIMIT 1",
                           (p["game_id"], p["start"])).fetchone()
        if not nxt:
            raise HTTPException(400, "There's no next point")
        conn.execute("UPDATE points SET end=?, source='manual' WHERE id=?", (max(p["end"], nxt["end"]), point_id))
        conn.execute("UPDATE suggestions SET point_id=? WHERE point_id=?", (point_id, nxt["id"]))
        conn.execute("DELETE FROM points WHERE id=?", (nxt["id"],))
        conn.commit()
        return {"ok": True}

    @app.post("/api/games/{game_id}/analyze")
    def reanalyze(game_id: int):
        g = game_or_404(game_id)
        if g["status"] != "ready":
            raise HTTPException(400, "Game isn't ready")
        if jobs.active_for(game_id=game_id):
            raise HTTPException(409, "This game is already being analyzed")
        return jobs.submit(None, None, game_id=game_id)

    @app.patch("/api/points/{point_id}")
    def patch_point(point_id: int, body: PointPatch):
        p = conn.execute("SELECT * FROM points WHERE id=?", (point_id,)).fetchone()
        if not p:
            raise HTTPException(404, "Point not found")
        fields = body.model_dump(exclude_unset=True)
        if "line" in fields:
            conn.execute("UPDATE points SET line=? WHERE id=?", (fields["line"] or None, point_id))
        if "start" in fields or "end" in fields:
            start = fields.get("start", p["start"])
            end = fields.get("end", p["end"])
            if end <= start:
                raise HTTPException(400, "A point must end after it starts")
            # a corrected point is kept when points are found again
            conn.execute("UPDATE points SET start=?, end=?, source='manual' WHERE id=?", (start, end, point_id))
        conn.commit()
        return {"ok": True}

    @app.post("/api/suggestions/{sid}/accept")
    def accept(sid: int, body: AcceptIn):
        sg = suggestion_or_404(sid)
        if sg["status"] != "open":
            raise HTTPException(409, f"Already {sg['status']}")
        detail = sg["detail"]
        if sg["type"] == "pull":
            p = conn.execute("SELECT * FROM points WHERE id=?", (sg["point_id"],)).fetchone()
            if not p:
                raise HTTPException(400, "Its point no longer exists")
            detail["previous_start"] = p["start"]
            conn.execute("UPDATE points SET start=? WHERE id=?", (sg["t"], p["id"]))
        else:
            team = body.team
            if team is None:
                _, _, _, teams = resolved(sg["game_id"])
                team = teams["suggestions"].get(sid)
            if team is None:
                raise HTTPException(400, "Choose which team, or set our line for the first point")
            etype = "goal" if sg["type"] == "goal" else body.event_type
            cur = conn.execute(
                "INSERT INTO events (game_id, t, type, team, note) VALUES (?,?,?,?, 'from suggestion')",
                (sg["game_id"], sg["t"], etype, team))
            detail["event_id"] = cur.lastrowid
        conn.execute("UPDATE suggestions SET status='accepted', detail=? WHERE id=?", (json.dumps(detail), sid))
        conn.commit()
        return {"ok": True}

    @app.post("/api/suggestions/{sid}/dismiss")
    def dismiss(sid: int):
        sg = suggestion_or_404(sid)
        if sg["status"] != "open":
            raise HTTPException(409, f"Already {sg['status']}")
        conn.execute("UPDATE suggestions SET status='dismissed' WHERE id=?", (sid,))
        conn.commit()
        return {"ok": True}

    @app.post("/api/suggestions/{sid}/reopen")
    def reopen(sid: int):
        """Undo an accept or dismiss."""
        sg = suggestion_or_404(sid)
        detail = sg["detail"]
        if "event_id" in detail:
            conn.execute("DELETE FROM events WHERE id=?", (detail.pop("event_id"),))
        if "previous_start" in detail:
            conn.execute("UPDATE points SET start=? WHERE id=?", (detail.pop("previous_start"), sg["point_id"]))
        conn.execute("UPDATE suggestions SET status='open', detail=? WHERE id=?", (json.dumps(detail), sid))
        conn.commit()
        return {"ok": True}

    # The page itself, for running everything from one address (on your computer).
    # On GitHub Pages the same files are served by GitHub instead.
    app.mount("/", StaticFiles(directory=STATIC, html=True), name="site")
    return app
