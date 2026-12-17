"""Video metadata via ffprobe."""
from __future__ import annotations

import json
import subprocess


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
