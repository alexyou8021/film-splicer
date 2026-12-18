"""Video ingestion: validate, de-duplicate, join chunks and normalize to a browser-friendly MP4.

Every game ends up as one managed file, data/videos/<game_id>.mp4, encoded as
H.264 video (yuv420p) with AAC audio or no audio, with its index at the front
(faststart) so browsers can seek right away. Files that already use those codecs
are rewrapped without re-encoding; everything else is re-encoded.
"""
from __future__ import annotations

import hashlib
import os
import re
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

from . import db, storage
from .video import ProbeError, probe

BROWSER_PIX_FMTS = {"yuv420p", "yuvj420p"}
FINGERPRINT_CHUNK = 4 * 1024 * 1024
MAX_FPS = 60


class IngestError(Exception):
    pass


class DuplicateError(IngestError):
    def __init__(self, game: dict):
        self.game = game
        super().__init__(f"This video was already added as game {game['id']} ({game['name']}).")


@dataclass
class IngestResult:
    game_id: int
    method: str                      # remux, transcode, concat
    reasons: list[str]               # why it was re-encoded, if it was
    warnings: list[str]
    meta: dict
    sources: list[dict] = field(default_factory=list)   # probe results, in final order
    paths: list[str] = field(default_factory=list)      # files, in final order
    order_reason: str = ""
    source_names: list[str] = field(default_factory=list)  # what was recorded, in final order


def fingerprint(paths: list[str]) -> str:
    """Fast content fingerprint: size plus the first and last 4 MB of each file, in order.

    Reading whole multi-GB files would take minutes; this is enough to catch
    the same file being uploaded twice.
    """
    h = hashlib.sha256()
    for p in paths:
        size = os.path.getsize(p)
        h.update(str(size).encode())
        with open(p, "rb") as f:
            h.update(f.read(FINGERPRINT_CHUNK))
            if size > FINGERPRINT_CHUNK:
                f.seek(max(FINGERPRINT_CHUNK, size - FINGERPRINT_CHUNK))
                h.update(f.read(FINGERPRINT_CHUNK))
    return h.hexdigest()


def _natural_key(path: str):
    """Sort 'clip2' before 'clip10', and GoPro chapters GX010123 < GX020123."""
    name = os.path.basename(path).lower()
    return [int(t) if t.isdigit() else t for t in re.split(r"(\d+)", name)]


def order_files(paths: list[str], metas: list[dict], mode: str = "auto") -> tuple[list[int], str]:
    """Decide the playback order of chunks. Returns (indexes in order, explanation).

    auto: by recording time if every file has a distinct one, otherwise by filename.
    time: by recording time (fails if any file lacks it).
    name: by filename, numbers compared as numbers.
    given: as listed.
    """
    idx = list(range(len(paths)))
    if len(paths) == 1 or mode == "given":
        return idx, "in the order given"
    times = [m.get("creation_time") for m in metas]
    has_times = all(times) and len(set(times)) == len(times)
    if mode == "time" or (mode == "auto" and has_times):
        if not all(times):
            missing = [os.path.basename(paths[i]) for i, t in enumerate(times) if not t]
            raise IngestError("No recording time in: " + ", ".join(missing) + ". Use --order name or --order given.")
        return sorted(idx, key=lambda i: (times[i], _natural_key(paths[i]))), "by recording time"
    if mode not in ("auto", "name"):
        raise IngestError(f"Unknown order: {mode}")
    why = "by filename" if mode == "name" else "by filename (not every file has its own recording time)"
    return sorted(idx, key=lambda i: _natural_key(paths[i])), why


def timing_warnings(paths: list[str], metas: list[dict]) -> list[str]:
    """Compare each chunk's end with the next chunk's start, using recording times.

    Cameras differ in what creation_time means (some write the start, some the
    end, some the time the file was copied), so these are hints, not errors.
    """
    w = []
    for (pa, a), (pb, b) in zip(zip(paths, metas), zip(paths[1:], metas[1:])):
        ta, tb = a.get("creation_time"), b.get("creation_time")
        if not ta or not tb:
            continue
        gap = (tb - ta).total_seconds() - a["duration"]
        na, nb = os.path.basename(pa), os.path.basename(pb)
        if gap > 60:
            w.append(f"{gap / 60:.0f} min gap between {na} and {nb}. Footage may be missing (or this is a different game).")
        elif gap < -30:
            w.append(f"{na} and {nb} overlap by {-gap / 60:.1f} min. Are they from two cameras? Two angles shouldn't be joined.")
    return w


def transcode_reasons(meta: dict, max_height: int) -> list[str]:
    """Why this file can't just be rewrapped. Empty list means a lossless remux is enough."""
    reasons = []
    if meta["video_codec"] != "h264":
        reasons.append(f"video codec {meta['video_codec']} is not H.264")
    elif meta["pix_fmt"] not in BROWSER_PIX_FMTS:
        reasons.append(f"pixel format {meta['pix_fmt']} does not play in browsers")
    if meta["has_audio"] and meta["audio_codec"] != "aac":
        reasons.append(f"audio codec {meta['audio_codec']} is not AAC")
    if meta["display_height"] > max_height:
        reasons.append(f"{meta['display_height']}p is above the {max_height}p cap")
    return reasons


def check_warnings(metas: list[dict]) -> list[str]:
    """Problems worth telling the user about that don't stop ingestion."""
    w = []
    total = sum(m["duration"] for m in metas)
    for i, m in enumerate(metas, 1):
        label = f"file {i}: " if len(metas) > 1 else ""
        if m["display_width"] < m["display_height"]:
            w.append(f"{label}vertical video. Film sideways so the whole field fits.")
        if m["display_height"] < 720:
            w.append(f"{label}low resolution ({m['display_height']}p). Players and numbers may be hard to see; 720p or higher is best.")
        if 0 < m["fps"] < 24:
            w.append(f"{label}low frame rate ({m['fps']:.0f} fps). Fast throws may blur or skip.")
    if total < 300:
        w.append(f"only {total / 60:.1f} minutes long. Is this the whole game?")
    if len(metas) > 1 and len({m["has_audio"] for m in metas}) > 1:
        w.append("some files have audio and some don't, so audio was dropped.")
    return w


def _same_stream_params(metas: list[dict]) -> bool:
    """Can these chunks be joined without re-encoding?

    Joining copies the streams as they are, so everything a player relies on
    must match: frame size, frame rate (phones switch to 60 fps or slow motion),
    and the audio sample rate and channels (44.1 vs 48 kHz plays at the wrong speed).
    """
    keys = ("width", "height", "rotation", "video_codec", "pix_fmt", "has_audio", "audio_codec",
            "audio_rate", "audio_channels")
    if len({tuple(m.get(k) for k in keys) for m in metas}) != 1:
        return False
    rates = [m["fps"] or 0 for m in metas]
    return max(rates) - min(rates) < 0.5


def _even(n: float) -> int:
    return max(2, int(n) // 2 * 2)


def _encode_args(crf: int, preset: str, audio: bool) -> list[str]:
    args = ["-c:v", "libx264", "-preset", preset, "-crf", str(crf), "-pix_fmt", "yuv420p"]
    args += ["-c:a", "aac", "-b:a", "128k"] if audio else ["-an"]
    return args


def build_command(paths: list[str], metas: list[dict], out: str, max_height: int,
                  crf: int = 23, preset: str = "veryfast") -> tuple[list[str], str, list[str], Optional[str]]:
    """Return (ffmpeg command, method, reasons, concat list contents or None)."""
    reasons = sorted({r for m in metas for r in transcode_reasons(m, max_height)})
    tail = ["-movflags", "+faststart", "-f", "mp4", out]
    base = ["ffmpeg", "-y", "-v", "error", "-nostats", "-progress", "pipe:1"]

    if len(paths) == 1:
        if not reasons:
            return base + ["-i", paths[0], "-map", "0:v:0", "-map", "0:a:0?", "-c", "copy"] + tail, "remux", [], None
        m = metas[0]
        vf = ["format=yuv420p"]
        if m["display_height"] > max_height:
            vf.insert(0, f"scale=-2:{_even(max_height)}")
        cmd = base + ["-i", paths[0], "-map", "0:v:0", "-map", "0:a:0?", "-vf", ",".join(vf)]
        return cmd + _encode_args(crf, preset, m["has_audio"]) + tail, "transcode", reasons, None

    # Several chunks from one recording: join them.
    if not reasons and _same_stream_params(metas):
        listing = "".join("file '{}'\n".format(os.path.abspath(p).replace("'", "'\\''")) for p in paths)
        cmd = base + ["-f", "concat", "-safe", "0", "-i", "{listing}", "-map", "0:v:0", "-map", "0:a:0?", "-c", "copy"]
        return cmd + tail, "concat", [], listing

    # Chunks differ or need re-encoding: normalize each one and join with the concat filter,
    # which needs every part to have the same frame size. The frame takes the shape of the
    # longest chunk; others (a portrait phone clip, a 4:3 camera) are fitted inside it with bars.
    main = max(metas, key=lambda m: m["duration"])
    height = _even(min(max_height, main["display_height"]))
    width = _even(height * main["display_width"] / main["display_height"])
    fps = min(MAX_FPS, round(main["fps"] or 30))
    audio = all(m["has_audio"] for m in metas)
    parts, labels = [], []
    for i in range(len(paths)):
        parts.append(f"[{i}:v:0]scale={width}:{height}:force_original_aspect_ratio=decrease,"
                     f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,setsar=1,fps={fps},format=yuv420p[v{i}]")
        labels.append(f"[v{i}]")
        if audio:
            parts.append(f"[{i}:a:0]aresample=48000,aformat=channel_layouts=stereo[a{i}]")
            labels.append(f"[a{i}]")
    parts.append("".join(labels) + f"concat=n={len(paths)}:v=1:a={1 if audio else 0}[v]" + ("[a]" if audio else ""))
    cmd = base
    for p in paths:
        cmd = cmd + ["-i", p]
    cmd += ["-filter_complex", ";".join(parts), "-map", "[v]"] + (["-map", "[a]"] if audio else [])
    if not reasons:
        reasons = ["files have different sizes or formats"]
    return cmd + _encode_args(crf, preset, audio) + tail, "transcode", reasons, None


def _run_ffmpeg(cmd: list[str], total_seconds: float, progress: Optional[Callable[[float], None]]) -> None:
    with tempfile.TemporaryFile() as err:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=err, text=True)
        for line in proc.stdout:
            if progress and total_seconds > 0 and line.startswith("out_time_us="):
                try:
                    progress(min(1.0, int(line.split("=", 1)[1]) / 1e6 / total_seconds))
                except ValueError:
                    pass
        proc.wait()
        if proc.returncode != 0:
            err.seek(0)
            raise IngestError("ffmpeg failed: " + err.read().decode(errors="replace").strip()[-500:])


def ingest(conn, paths: list[str], name: Optional[str] = None, max_height: int = 1080,
           allow_duplicate: bool = False, crf: int = 23, preset: str = "veryfast",
           order: str = "auto", source_names: Optional[list[str]] = None,
           progress: Optional[Callable[[float], None]] = None) -> IngestResult:
    """Add a game from one video file, or several chunks of one recording.

    Chunks are put in order (see order_files) and joined into one video.
    source_names, if given, is what to record for each input instead of its
    full path (uploads use the original filenames).
    """
    if not paths:
        raise IngestError("No video files given")
    if len(set(map(os.path.abspath, paths))) != len(paths):
        raise IngestError("The same file is listed more than once")
    metas = []
    for p in paths:
        try:
            m = probe(p)
        except ProbeError as e:
            raise IngestError(str(e)) from e
        if m["duration"] <= 0:
            raise IngestError(f"Video has no length: {p}")
        metas.append(m)

    if source_names is not None and len(source_names) != len(paths):
        raise IngestError("source_names must match paths")
    labels = source_names if source_names is not None else [os.path.abspath(p) for p in paths]
    ordering, order_reason = order_files(paths, metas, order)
    paths = [paths[i] for i in ordering]
    metas = [metas[i] for i in ordering]
    labels = [labels[i] for i in ordering]

    fp = fingerprint(paths)
    if not allow_duplicate:
        dup = db.find_by_fingerprint(conn, fp)
        if dup:
            raise DuplicateError(dup)

    warnings = check_warnings(metas) + timing_warnings(paths, metas)
    game_id = db.start_game(conn, name or Path(labels[0]).stem, labels, fp)
    out = db.videos_dir() / f"{game_id}.mp4"
    tmp = out.with_name(f"{game_id}.part.mp4")
    try:
        cmd, method, reasons, listing = build_command(paths, metas, str(tmp), max_height, crf, preset)
        with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False) as lf:
            if listing:
                lf.write(listing)
        try:
            cmd = [lf.name if c == "{listing}" else c for c in cmd]
            _run_ffmpeg(cmd, sum(m["duration"] for m in metas), progress)
        finally:
            os.unlink(lf.name)
        os.replace(tmp, out)
        meta = probe(str(out))
        b = storage.bucket()
        if b:
            try:
                b.check_room(out.stat().st_size)
                storage.saved(out)
            except storage.StorageError as e:
                raise IngestError(str(e)) from e
        starts, t = [], 0.0
        for m in metas[:-1]:
            t += m["duration"]
            starts.append(round(t, 2))
        first_time = metas[0]["creation_time"]
        db.finish_game(conn, game_id, str(out), meta, method, starts,
                       first_time.isoformat() if first_time else None)
    except BaseException:
        # Leave nothing half-done behind, including on Ctrl+C.
        db.delete_game(conn, game_id)
        for f in (tmp, out):
            if f.exists():
                f.unlink()
        try:
            storage.removed(out)   # in case it was uploaded before the failure
        except storage.StorageError:
            pass
        raise
    return IngestResult(game_id, method, reasons, warnings, meta, metas, paths, order_reason, labels)
