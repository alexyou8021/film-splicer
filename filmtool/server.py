"""Web app: upload game videos and watch them.

Uploads are streamed straight to disk, one file per request, into
data/uploads/<upload id>/<index>/<original name>. A single background worker
then runs the same ingestion as the command line, one game at a time.
"""
from __future__ import annotations

import os
import queue
import re
import shutil
import threading
import time
import uuid
from pathlib import Path
from typing import Literal, Optional

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import db
from .ingest import DuplicateError, IngestError, ingest

STATIC = Path(__file__).parent / "static"
UPLOAD_ID = re.compile(r"^[0-9a-f]{32}$")
MAX_FILES = 50
STALE_UPLOAD_SECONDS = 24 * 3600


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


def clear_stale_uploads(max_age: float = STALE_UPLOAD_SECONDS) -> None:
    now = time.time()
    for d in uploads_dir().iterdir():
        if d.is_dir() and now - d.stat().st_mtime > max_age:
            shutil.rmtree(d, ignore_errors=True)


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

    def submit(self, upload_id: str, req: IngestRequest) -> dict:
        job = {"id": uuid.uuid4().hex, "upload_id": upload_id, "status": "queued",
               "progress": 0.0, "result": None, "error": None, "duplicate_of": None}
        with self.lock:
            self.jobs[job["id"]] = job
        self.queue.put((job, req))
        return dict(job)

    def get(self, job_id: str) -> Optional[dict]:
        with self.lock:
            j = self.jobs.get(job_id)
            return dict(j) if j else None

    def active_for(self, upload_id: str) -> bool:
        with self.lock:
            return any(j["upload_id"] == upload_id and j["status"] in ("queued", "running")
                       for j in self.jobs.values())

    def _set(self, job: dict, **kw) -> None:
        with self.lock:
            job.update(kw)

    def _work(self) -> None:
        while True:
            job, req = self.queue.get()
            self._set(job, status="running")
            upload = uploads_dir() / job["upload_id"]
            conn = db.connect()
            try:
                paths, names = staged_files(upload)
                r = ingest(conn, paths, name=req.name or None, order=req.order,
                           allow_duplicate=req.allow_duplicate, source_names=names,
                           progress=lambda f: self._set(job, progress=round(f, 3)))
                m = r.meta
                result = {
                    "game_id": r.game_id, "method": r.method, "reasons": r.reasons,
                    "warnings": r.warnings, "order_reason": r.order_reason,
                    "files": [{"name": n, "duration": s["duration"],
                               "recorded": s["creation_time"].isoformat() if s["creation_time"] else None}
                              for n, s in zip(r.source_names, r.sources)],
                    "duration": m["duration"], "width": m["display_width"],
                    "height": m["display_height"], "size": m["size"],
                }
                shutil.rmtree(upload, ignore_errors=True)  # the merged copy is all we keep
                self._set(job, status="done", progress=1.0, result=result)
            except DuplicateError as e:
                self._set(job, status="failed", error=str(e), duplicate_of=e.game["id"])
            except IngestError as e:
                self._set(job, status="failed", error=str(e))
            except Exception as e:  # keep the worker alive whatever happens
                self._set(job, status="failed", error=f"Unexpected error: {e}")
            finally:
                conn.close()


def create_app() -> FastAPI:
    app = FastAPI(title="filmtool")
    conn = db.connect()
    jobs = Jobs()
    clear_stale_uploads()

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

    @app.get("/api/jobs/{job_id}")
    def job(job_id: str):
        j = jobs.get(job_id)
        if not j:
            raise HTTPException(404, "Job not found")
        return j

    @app.get("/api/games")
    def games():
        return db.list_games(conn)

    @app.get("/api/games/{game_id}/video")
    def video(game_id: int):
        g = db.get_game(conn, game_id)
        if not g or g["status"] != "ready" or not os.path.isfile(g["path"]):
            raise HTTPException(404, "Video not found")
        return FileResponse(g["path"], media_type="video/mp4")  # handles Range for seeking

    @app.get("/")
    def index():
        return FileResponse(STATIC / "index.html")

    app.mount("/static", StaticFiles(directory=STATIC), name="static")
    return app
