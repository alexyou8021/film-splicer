"""Test videos from the splicertestdata repository.

The videos live in that repo's GitHub Releases; its manifest.json lists each one with its
download link, size and SHA-256. Downloads are cached in data/testdata/ and checked against
the manifest, so a game's footage is fetched once and is the same everywhere.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import urllib.request
from pathlib import Path
from typing import Callable, Optional

from . import db

MANIFEST_URL = "https://raw.githubusercontent.com/alexyou8021/splicertestdata/main/manifest.json"


class TestDataError(Exception):
    pass


def manifest(source: Optional[str] = None) -> dict:
    """The manifest, from FILMTOOL_TESTDATA_MANIFEST (a URL or a file path) or the repo."""
    src = source or os.environ.get("FILMTOOL_TESTDATA_MANIFEST") or MANIFEST_URL
    try:
        if "://" in src:
            with urllib.request.urlopen(src, timeout=30) as r:
                return json.load(r)
        return json.loads(Path(src).read_text())
    except (OSError, ValueError) as e:
        raise TestDataError(f"Couldn't read the test data manifest at {src}: {e}") from e


def cache_dir() -> Path:
    d = db.data_dir() / "testdata"
    d.mkdir(parents=True, exist_ok=True)
    return d


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def find(m: dict, name: str) -> list[dict]:
    """The videos a name means: one video by name or file, or every part of a game, in order."""
    videos = m.get("videos", [])
    for g in m.get("games", []):
        if name == g["id"]:
            by_name = {v["name"]: v for v in videos}
            missing = [p for p in g["parts"] if p not in by_name]
            if missing:
                raise TestDataError(f"Game {name} lists parts the manifest doesn't have: {', '.join(missing)}")
            return [by_name[p] for p in g["parts"]]
    hit = [v for v in videos if name in (v["name"], v["file"])]
    if not hit:
        known = [g["id"] for g in m.get("games", [])] + [v["name"] for v in videos]
        raise TestDataError(f"No test video or game called {name}. Known: {', '.join(known)}")
    return hit


def cached(video: dict) -> Optional[Path]:
    """The cached copy, if it's there and the right size (the hash is checked on download)."""
    p = cache_dir() / video["file"]
    return p if p.exists() and p.stat().st_size == video["size"] else None


def fetch(video: dict, progress: Optional[Callable[[int, int], None]] = None) -> Path:
    """Download one video into the cache (unless it's there), checking its size and SHA-256."""
    p = cached(video)
    if p:
        return p
    dest = cache_dir() / video["file"]
    tmp = dest.with_suffix(dest.suffix + ".part")
    try:
        with urllib.request.urlopen(video["url"], timeout=60) as r, open(tmp, "wb") as f:
            done = 0
            while chunk := r.read(1 << 20):
                f.write(chunk)
                done += len(chunk)
                if progress:
                    progress(done, video["size"])
    except OSError as e:
        tmp.unlink(missing_ok=True)
        hint = " (is it uploaded to the repo's release?)" if "404" in str(e) else ""
        raise TestDataError(f"Couldn't download {video['file']} from {video['url']}: {e}{hint}") from e
    if tmp.stat().st_size != video["size"] or sha256(tmp) != video["sha256"]:
        tmp.unlink(missing_ok=True)
        raise TestDataError(f"{video['file']} doesn't match the manifest (size or SHA-256): not kept")
    shutil.move(tmp, dest)
    return dest


def game_name(m: dict, name: str) -> str:
    for g in m.get("games", []):
        if g["id"] == name:
            return g.get("name", name)
    return next((v.get("description") or v["name"] for v in m.get("videos", []) if v["name"] == name), name)
