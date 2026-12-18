"""Videos from the web: download by URL, and the shared test videos in splicertestdata.

Test videos are attached to releases of github.com/alexyou8021/splicertestdata,
and its manifest.json lists each one's URL, size and SHA-256. Downloads are
cached under the data folder, so each file is fetched once.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Callable, Optional

from . import db

MANIFEST_URL = "https://raw.githubusercontent.com/alexyou8021/splicertestdata/main/manifest.json"
TIMEOUT = 60
CHUNK = 1024 * 1024


class FetchError(Exception):
    pass


def is_url(s: str) -> bool:
    return s.startswith(("http://", "https://"))


def _open(url: str):
    req = urllib.request.Request(url, headers={"User-Agent": "filmtool"})
    try:
        return urllib.request.urlopen(req, timeout=TIMEOUT)
    except urllib.error.HTTPError as e:
        raise FetchError(f"{url}: HTTP {e.code} {e.reason}") from e
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise FetchError(f"{url}: {getattr(e, 'reason', e)}") from e


def download(url: str, dest: Path, sha256: Optional[str] = None, size: Optional[int] = None,
             progress: Optional[Callable[[int, Optional[int]], None]] = None) -> Path:
    """Download url to dest, checking size and SHA-256 when given.

    Writes to dest.part first, so an interrupted download never looks complete.
    progress(bytes_done, bytes_total_or_None) is called as it goes.
    """
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + ".part")
    h = hashlib.sha256()
    done = 0
    try:
        with _open(url) as r, open(part, "wb") as f:
            total = size or (int(r.headers["Content-Length"]) if r.headers.get("Content-Length") else None)
            while True:
                buf = r.read(CHUNK)
                if not buf:
                    break
                f.write(buf)
                h.update(buf)
                done += len(buf)
                if progress:
                    progress(done, total)
    except FetchError:
        part.unlink(missing_ok=True)
        raise
    except (OSError, TimeoutError) as e:
        part.unlink(missing_ok=True)
        raise FetchError(f"{url}: download failed ({e})") from e
    if size is not None and done != size:
        part.unlink(missing_ok=True)
        raise FetchError(f"{url}: got {done} bytes, expected {size}")
    if sha256 and h.hexdigest() != sha256.lower():
        part.unlink(missing_ok=True)
        raise FetchError(f"{url}: SHA-256 doesn't match the manifest (got {h.hexdigest()})")
    os.replace(part, dest)
    return dest


def _safe_name(name: str) -> str:
    name = re.sub(r"[^A-Za-z0-9._-]+", "_", name).strip("._")
    return name or "video"


def fetch_url(url: str, progress=None) -> Path:
    """Download a video URL into data/downloads, reusing an earlier download of the same URL."""
    base = os.path.basename(urllib.parse.urlparse(url).path)
    key = hashlib.sha256(url.encode()).hexdigest()[:12]
    dest = db.data_dir() / "downloads" / f"{key}-{_safe_name(base)}"
    if dest.exists():
        return dest
    return download(url, dest, progress=progress)


# --- splicertestdata -------------------------------------------------------

def manifest_source() -> str:
    return os.environ.get("FILMTOOL_TESTDATA_MANIFEST", MANIFEST_URL)


def load_manifest(source: Optional[str] = None) -> dict:
    """The test-video manifest, from a URL or a local file path."""
    source = source or manifest_source()
    try:
        if is_url(source):
            with _open(source) as r:
                m = json.load(r)
        else:
            with open(source) as f:
                m = json.load(f)
    except (ValueError, OSError) as e:
        raise FetchError(f"Couldn't read the test-video manifest {source}: {e}") from e
    if m.get("version") != 1 or "videos" not in m:
        raise FetchError(f"{source} isn't a version 1 test-video manifest")
    return m


def resolve(manifest: dict, names: list[str]) -> list[dict]:
    """Turn video names and game ids into the list of videos, in order, without repeats."""
    videos = {v["name"]: v for v in manifest["videos"]}
    games = {g["id"]: g for g in manifest.get("games", [])}
    out, seen = [], set()
    for n in names:
        if n in games:
            picked = [videos[p] for p in games[n]["parts"]]
        elif n in videos:
            picked = [videos[n]]
        else:
            known = ", ".join(sorted([*games, *videos]))
            raise FetchError(f"No test video or game called {n!r}. Known: {known}")
        for v in picked:
            if v["name"] not in seen:
                seen.add(v["name"])
                out.append(v)
    return out


def testdata_dir() -> Path:
    return db.data_dir() / "testdata"


def cached_path(video: dict) -> Path:
    return testdata_dir() / _safe_name(video["file"])


def is_cached(video: dict) -> bool:
    p = cached_path(video)
    return p.exists() and p.stat().st_size == video["size"]


def fetch_video(video: dict, progress=None) -> Path:
    """Download one manifest video into data/testdata (checked against its SHA-256), unless it's there."""
    if is_cached(video):
        return cached_path(video)
    return download(video["url"], cached_path(video), sha256=video.get("sha256"),
                    size=video.get("size"), progress=progress)
