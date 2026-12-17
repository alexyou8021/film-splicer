"""Video probing and frame sampling via ffmpeg."""
from __future__ import annotations

import json
import subprocess
from typing import Iterator

import numpy as np


def probe(path: str) -> dict:
    """Return duration, fps, width, height and whether the file has audio."""
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-print_format", "json",
         "-show_streams", "-show_format", path],
        check=True, capture_output=True, text=True,
    ).stdout
    info = json.loads(out)
    video = next((s for s in info["streams"] if s.get("codec_type") == "video"), None)
    if video is None:
        raise ValueError(f"No video stream in {path}")
    num, den = (video.get("avg_frame_rate") or "0/1").split("/")
    fps = float(num) / float(den) if float(den) else 0.0
    duration = float(info["format"].get("duration") or video.get("duration") or 0)
    return {
        "duration": duration,
        "fps": fps,
        "width": int(video["width"]),
        "height": int(video["height"]),
        "has_audio": any(s.get("codec_type") == "audio" for s in info["streams"]),
    }


def iter_frames(path: str, sample_fps: float = 5.0, width: int = 320) -> Iterator[tuple[float, np.ndarray]]:
    """Yield (time_seconds, grayscale frame) sampled at sample_fps, scaled to `width`."""
    meta = probe(path)
    height = max(2, int(round(width * meta["height"] / meta["width"] / 2)) * 2)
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
