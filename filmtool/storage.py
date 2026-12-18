"""Optional cloud storage (Cloudflare R2, or any S3-compatible service) for the data folder.

Without configuration nothing changes: everything stays in the data folder.
With it, the data folder becomes a local cache and the bucket holds the lasting copy:

- videos, analysis, players and stats files are uploaded when they're saved,
  and downloaded again when they're needed and missing locally (after a restart);
- the database is backed up to the bucket after changes and restored at
  startup when there's no local copy;
- new videos are refused once the bucket would go over FILMTOOL_R2_MAX_GB.

Configuration (environment):
  FILMTOOL_R2_ENDPOINT   https://<ACCOUNT_ID>.r2.cloudflarestorage.com
  FILMTOOL_R2_BUCKET     bucket name
  AWS_ACCESS_KEY_ID, AWS_SECRET_ACCESS_KEY   the R2 API token's keys
  FILMTOOL_R2_MAX_GB     storage limit, default 9 (R2's free tier is 10 GB)

Use one bucket per server: two copies of filmtool sharing a bucket would
overwrite each other's database backups.
"""
from __future__ import annotations

import os
import sqlite3
import tempfile
import threading
from pathlib import Path
from typing import Optional

from . import db

DEFAULT_MAX_GB = 9.0
DB_KEY = "film.db"
SYNCED = ("videos", "analysis", "players", "stats")   # top-level folders kept in the bucket


class StorageError(Exception):
    pass


class StorageFull(StorageError):
    pass


def gb(n: float) -> str:
    return f"{n / 1e9:.1f} GB"


class Bucket:
    """An S3-compatible bucket holding a copy of the data folder."""

    def __init__(self, endpoint: str, bucket: str, max_bytes: int, client=None):
        if client is None:
            import boto3
            from botocore.config import Config
            client = boto3.client("s3", endpoint_url=endpoint, region_name="auto",
                                  config=Config(retries={"max_attempts": 5, "mode": "standard"}))
        self.s3 = client
        self.bucket = bucket
        self.max_bytes = max_bytes

    # --- objects ---
    def upload(self, local: Path, key: str) -> None:
        extra = {"ContentType": "video/mp4"} if key.endswith(".mp4") else {}
        try:
            self.s3.upload_file(str(local), self.bucket, key, ExtraArgs=extra)
        except Exception as e:
            raise StorageError(f"Couldn't upload {key} to cloud storage: {e}") from e

    def download(self, key: str, local: Path) -> bool:
        """Download key to local. False if the bucket doesn't have it."""
        from botocore.exceptions import ClientError
        local.parent.mkdir(parents=True, exist_ok=True)
        part = local.with_name(local.name + ".download")
        try:
            self.s3.download_file(self.bucket, key, str(part))
        except ClientError as e:
            part.unlink(missing_ok=True)
            if e.response.get("Error", {}).get("Code") in ("404", "NoSuchKey", "NotFound"):
                return False
            raise StorageError(f"Couldn't download {key} from cloud storage: {e}") from e
        except Exception as e:
            part.unlink(missing_ok=True)
            raise StorageError(f"Couldn't download {key} from cloud storage: {e}") from e
        os.replace(part, local)
        return True

    def delete(self, key: str) -> None:
        try:
            self.s3.delete_object(Bucket=self.bucket, Key=key)
        except Exception as e:
            raise StorageError(f"Couldn't delete {key} from cloud storage: {e}") from e

    def exists(self, key: str) -> bool:
        from botocore.exceptions import ClientError
        try:
            self.s3.head_object(Bucket=self.bucket, Key=key)
            return True
        except ClientError:
            return False

    def link(self, key: str, seconds: int) -> str:
        """A temporary link anyone can use to download (or stream) key."""
        return self.s3.generate_presigned_url("get_object", Params={"Bucket": self.bucket, "Key": key},
                                              ExpiresIn=seconds)

    # --- the limit ---
    def used(self) -> int:
        total = 0
        try:
            for page in self.s3.get_paginator("list_objects_v2").paginate(Bucket=self.bucket):
                total += sum(o["Size"] for o in page.get("Contents", []))
        except Exception as e:
            raise StorageError(f"Couldn't check cloud storage usage: {e}") from e
        return total

    def check_room(self, extra: int, reserved: int = 0) -> None:
        """Raise StorageFull if adding extra bytes (plus reserved, e.g. uploads in progress)
        would take the bucket over its limit."""
        used = self.used()
        if used + reserved + extra > self.max_bytes:
            raise StorageFull(
                f"Storage limit reached: {gb(used)} of {gb(self.max_bytes)} used"
                + (f", {gb(reserved)} more being uploaded" if reserved else "")
                + f", and this needs {gb(extra)}. Delete a game to make room.")


_bucket: Optional[Bucket] = None
_bucket_env: Optional[tuple] = None


def bucket() -> Optional[Bucket]:
    """The configured bucket, or None when cloud storage isn't set up."""
    global _bucket, _bucket_env
    env = (os.environ.get("FILMTOOL_R2_ENDPOINT"), os.environ.get("FILMTOOL_R2_BUCKET"),
           os.environ.get("FILMTOOL_R2_MAX_GB"))
    if env != _bucket_env:
        endpoint, name, max_gb = env
        if bool(endpoint) != bool(name):
            raise StorageError("Set both FILMTOOL_R2_ENDPOINT and FILMTOOL_R2_BUCKET, or neither")
        try:
            limit = float(max_gb) if max_gb else DEFAULT_MAX_GB
        except ValueError:
            raise StorageError(f"FILMTOOL_R2_MAX_GB must be a number of GB, not {max_gb!r}")
        _bucket = Bucket(endpoint, name, int(limit * 1e9)) if endpoint else None
        _bucket_env = env
    return _bucket


def enabled() -> bool:
    return bucket() is not None


# --- files in the data folder ----------------------------------------------

def key_for(path: Path) -> Optional[str]:
    """The bucket key for a file in the data folder, or None if it isn't kept in the bucket."""
    try:
        rel = Path(path).resolve().relative_to(db.data_dir().resolve())
    except ValueError:
        return None
    return rel.as_posix() if rel.parts and rel.parts[0] in SYNCED else None


def saved(path: Path) -> None:
    """Call after writing a file in the data folder: copies it to the bucket."""
    b, key = bucket(), key_for(path)
    if b and key:
        b.upload(Path(path), key)


def ensure_local(path: Path) -> bool:
    """Make sure a data-folder file is on local disk, downloading it if needed.
    Returns whether it exists."""
    path = Path(path)
    if path.exists():
        return True
    b, key = bucket(), key_for(path)
    return bool(b and key and b.download(key, path))


def removed(path: Path) -> None:
    """Delete a data-folder file locally and from the bucket."""
    path = Path(path)
    path.unlink(missing_ok=True)
    b, key = bucket(), key_for(path)
    if b and key:
        b.delete(key)


def video_path(game_id: int) -> Path:
    return db.videos_dir() / f"{game_id}.mp4"


def local_video(game: dict) -> Optional[str]:
    """A local path to a game's video, downloading it from the bucket if needed."""
    if game.get("path") and os.path.isfile(game["path"]):
        return game["path"]
    p = video_path(game["id"])
    return str(p) if ensure_local(p) else None


def game_files(game_id: int) -> list[Path]:
    d = db.data_dir()
    return [video_path(game_id), d / "analysis" / f"{game_id}.json",
            d / "players" / f"{game_id}.json", d / "stats" / f"{game_id}.json"]


def delete_game(conn, game_id: int) -> None:
    """Delete a game: its database rows, and its files locally and in the bucket."""
    db.delete_game(conn, game_id)
    for f in game_files(game_id):
        removed(f)
    db_changed()


# --- the database ----------------------------------------------------------

def db_path() -> Path:
    return db.data_dir() / "film.db"


def restore_db() -> bool:
    """At startup: if there's no local database, fetch the backup from the bucket."""
    b = bucket()
    if not b or db_path().exists():
        return False
    return b.download(DB_KEY, db_path())


def backup_db() -> None:
    """Upload a consistent copy of the database (safe while it's in use)."""
    b = bucket()
    if not b or not db_path().exists():
        return
    fd, tmp = tempfile.mkstemp(suffix=".db", dir=db.data_dir())
    os.close(fd)
    try:
        src = sqlite3.connect(db_path())
        dst = sqlite3.connect(tmp)
        try:
            src.backup(dst)
        finally:
            dst.close()
            src.close()
        b.upload(Path(tmp), DB_KEY)
    finally:
        os.unlink(tmp)


class DbBackups:
    """Backs the database up shortly after it changes, at most every `delay` seconds."""

    def __init__(self, delay: float = 10.0):
        self.delay = delay
        self.dirty = threading.Event()
        self.lock = threading.Lock()
        self.stopped = False
        self.error: Optional[str] = None
        threading.Thread(target=self._loop, daemon=True).start()

    def changed(self) -> None:
        self.dirty.set()

    def flush(self) -> None:
        with self.lock:
            if self.dirty.is_set():
                self.dirty.clear()
                try:
                    backup_db()
                    self.error = None
                except StorageError as e:
                    self.dirty.set()   # try again next time
                    self.error = str(e)

    def stop(self) -> None:
        self.stopped = True
        self.flush()

    def _loop(self) -> None:
        while not self.stopped:
            self.dirty.wait()
            if self.stopped:
                return
            threading.Event().wait(self.delay)   # gather changes made close together
            self.flush()


_backups: Optional[DbBackups] = None


def start_backups(delay: float = 10.0) -> Optional[DbBackups]:
    """In the server: back the database up in the background after changes."""
    global _backups
    if enabled() and _backups is None:
        _backups = DbBackups(delay)
    return _backups


def stop_backups() -> None:
    global _backups
    if _backups:
        _backups.stop()
        _backups = None


def db_changed() -> None:
    """Note that the database changed, so the server backs it up soon.
    (The command line backs it up once when a command finishes; see cli.main.)"""
    if _backups:
        _backups.changed()
