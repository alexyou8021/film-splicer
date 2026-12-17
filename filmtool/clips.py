"""Clip cutting, playlist export and HLS conversion with ffmpeg."""
from __future__ import annotations

import os
import subprocess
import tempfile
from pathlib import Path


def _run(cmd):
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(f"ffmpeg failed: {r.stderr.strip()[-500:]}")


def cut(src: str, start: float, end: float, out: str) -> str:
    """Re-encode [start, end] so cuts are frame-accurate."""
    start = max(0.0, start)
    Path(out).parent.mkdir(parents=True, exist_ok=True)
    _run([
        "ffmpeg", "-y", "-v", "error", "-ss", f"{start:.3f}", "-i", src,
        "-t", f"{max(0.1, end - start):.3f}",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-movflags", "+faststart", out,
    ])
    return out


def export_playlist(src: str, ranges: list[tuple[float, float]], out: str) -> str:
    """Cut each range and join them into one MP4."""
    if not ranges:
        raise ValueError("No clips to export")
    Path(out).parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        parts = []
        for i, (s, e) in enumerate(ranges):
            parts.append(cut(src, s, e, os.path.join(tmp, f"part{i:04d}.mp4")))
        listing = os.path.join(tmp, "list.txt")
        with open(listing, "w") as f:
            f.writelines(f"file '{p}'\n" for p in parts)
        _run(["ffmpeg", "-y", "-v", "error", "-f", "concat", "-safe", "0",
              "-i", listing, "-c", "copy", "-movflags", "+faststart", out])
    return out


def to_hls(src: str, out_dir: str, has_audio: bool = True) -> str:
    """Convert to adaptive HLS (360p + 720p) for streaming from cloud storage."""
    Path(out_dir).mkdir(parents=True, exist_ok=True)
    cmd = [
        "ffmpeg", "-y", "-v", "error", "-i", src,
        "-filter_complex", "[0:v]split=2[a][b];[a]scale=-2:360[v360];[b]scale=-2:720[v720]",
        "-map", "[v360]", "-map", "[v720]",
    ]
    if has_audio:
        cmd += ["-map", "0:a:0", "-map", "0:a:0", "-c:a", "aac", "-b:a", "96k"]
    cmd += [
        "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p",
        "-b:v:0", "800k", "-b:v:1", "2500k", "-g", "60", "-sc_threshold", "0",
        "-f", "hls", "-hls_time", "6", "-hls_playlist_type", "vod",
        "-hls_segment_filename", os.path.join(out_dir, "v%v_%04d.ts"),
        "-master_pl_name", "master.m3u8",
        "-var_stream_map", "v:0,a:0 v:1,a:1" if has_audio else "v:0 v:1",
        os.path.join(out_dir, "v%v.m3u8"),
    ]
    _run(cmd)
    return os.path.join(out_dir, "master.m3u8")
