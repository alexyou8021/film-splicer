"""Video metadata via ffprobe."""
from __future__ import annotations

import json
import os
import subprocess
from datetime import datetime, timezone
from typing import Iterator

import numpy as np


class ProbeError(ValueError):
    """The file is missing, unreadable, or has no usable video."""


def _rate(s: str | None) -> float:
    try:
        num, den = (s or "0/1").split("/")
        return float(num) / float(den) if float(den) else 0.0
    except ValueError:
        return 0.0


def _rotation(stream: dict) -> int:
    """Rotation in degrees (0, 90, 180, 270) from side data or the legacy 'rotate' tag."""
    for sd in stream.get("side_data_list") or []:
        if "rotation" in sd:
            return int(round(float(sd["rotation"]))) % 360
    tag = (stream.get("tags") or {}).get("rotate")
    return int(tag) % 360 if tag else 0


def _creation_time(fmt: dict, video: dict) -> datetime | None:
    """Recording start time from container or stream tags, if the camera wrote one."""
    for tags in ((fmt.get("tags") or {}), (video.get("tags") or {})):
        for key in ("creation_time", "com.apple.quicktime.creationdate"):
            raw = tags.get(key)
            if not raw:
                continue
            try:
                t = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            except ValueError:
                continue
            if t.year < 1980:  # unset clocks write 1904/1970
                continue
            return t if t.tzinfo else t.replace(tzinfo=timezone.utc)
    return None


def probe(path: str) -> dict:
    """Return what ingestion needs to know about a video file.

    width/height are the stored frame size; display_width/display_height
    account for rotation metadata (how the video actually appears).
    """
    if not os.path.isfile(path):
        raise ProbeError(f"File not found: {path}")
    r = subprocess.run(
        ["ffprobe", "-v", "error", "-print_format", "json",
         "-show_streams", "-show_format", path],
        capture_output=True, text=True,
    )
    if r.returncode != 0:
        raise ProbeError(f"Not a readable video: {path} ({r.stderr.strip()[-200:]})")
    info = json.loads(r.stdout or "{}")
    streams = info.get("streams") or []
    video = next((s for s in streams if s.get("codec_type") == "video"
                  and not (s.get("disposition") or {}).get("attached_pic")), None)
    if video is None:
        raise ProbeError(f"No video stream in {path}")
    audio = next((s for s in streams if s.get("codec_type") == "audio"), None)
    fmt = info.get("format") or {}

    fps = _rate(video.get("avg_frame_rate")) or _rate(video.get("r_frame_rate"))
    duration = float(fmt.get("duration") or video.get("duration") or 0)
    width, height = int(video.get("width") or 0), int(video.get("height") or 0)
    rotation = _rotation(video)
    dw, dh = (height, width) if rotation in (90, 270) else (width, height)
    return {
        "duration": duration,
        "fps": fps,
        "width": width,
        "height": height,
        "display_width": dw,
        "display_height": dh,
        "rotation": rotation,
        "video_codec": video.get("codec_name"),
        "pix_fmt": video.get("pix_fmt"),
        "has_audio": audio is not None,
        "audio_codec": audio.get("codec_name") if audio else None,
        "audio_rate": int(audio.get("sample_rate") or 0) if audio else None,
        "audio_channels": int(audio.get("channels") or 0) if audio else None,
        "format_name": fmt.get("format_name", ""),
        "size": int(fmt.get("size") or os.path.getsize(path)),
        "creation_time": _creation_time(fmt, video),
    }


def iter_frames(path: str, sample_fps: float = 5.0, width: int = 320) -> Iterator[tuple[float, np.ndarray]]:
    """Yield (time_seconds, grayscale frame) sampled at sample_fps, scaled to `width`."""
    meta = probe(path)
    # ffmpeg applies rotation metadata when decoding, so use the displayed size.
    height = max(2, int(round(width * meta["display_height"] / meta["display_width"] / 2)) * 2)
    cmd = [
        "ffmpeg", "-v", "error", "-i", path,
        "-vf", f"fps={sample_fps},scale={width}:{height},format=gray",
        "-f", "rawvideo", "pipe:1",
    ]
    frame_bytes = width * height
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE)
    try:
        i = 0
        while True:
            buf = proc.stdout.read(frame_bytes)
            if len(buf) < frame_bytes:
                break
            yield i / sample_fps, np.frombuffer(buf, np.uint8).reshape(height, width)
            i += 1
    finally:
        proc.stdout.close()
        proc.wait()


def iter_frames_bgr(path: str, sample_fps: float = 2.0, max_width: int = 1280) -> Iterator[tuple[float, np.ndarray]]:
    """Yield (time_seconds, color BGR frame) sampled at sample_fps, at most `max_width` wide."""
    meta = probe(path)
    width = min(max_width, meta["display_width"]) // 2 * 2
    height = max(2, int(round(width * meta["display_height"] / meta["display_width"] / 2)) * 2)
    cmd = [
        "ffmpeg", "-v", "error", "-i", path,
        # round=up: frame i is the one shown at i / sample_fps (the default picks one about
        # 0.2 s later, which puts boxes drawn over the video behind the players in a pan)
        "-vf", f"fps={sample_fps}:round=up,scale={width}:{height}",
        "-f", "rawvideo", "-pix_fmt", "bgr24", "pipe:1",
    ]
    frame_bytes = width * height * 3
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE)
    try:
        i = 0
        while True:
            buf = proc.stdout.read(frame_bytes)
            if len(buf) < frame_bytes:
                break
            yield i / sample_fps, np.frombuffer(buf, np.uint8).reshape(height, width, 3)
            i += 1
    finally:
        proc.stdout.close()
        proc.wait()
