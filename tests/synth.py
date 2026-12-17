"""Synthetic game video with a scripted camera, for testing analysis.

The field wraps around, so the camera can follow play in one direction as
long as the script says. Each phase moves the "center of play" (and so the
camera, which follows it) left (-1) or right (+1):

  ("lull", seconds)            players walk to the line, camera still
  ("pull", direction, seconds) fast pan as the pull flies
  ("attack", direction, seconds)  offense working the disc one way
"""
import subprocess

import cv2
import numpy as np

W, H = 6000, 420          # world (wraps horizontally)
VIEW = 960                # world pixels in view
OUT_W, OUT_H = 400, 176
FPS = 10
SPEED = {"lull": 0, "pull": 320, "attack": 110}


def make_field(rng):
    f = np.zeros((H, W, 3), np.uint8)
    f[:] = (60, 140, 60)
    for x in range(0, W, 80):
        if (x // 80) % 2:
            f[:, x:x + 80] = (55, 128, 55)
    # grass patches: coarse noise scaled up, so texture survives downscaling
    coarse = rng.integers(-28, 28, size=(H // 12 + 1, W // 12 + 1)).astype(np.float32)
    patches = cv2.resize(coarse, (W, H), interpolation=cv2.INTER_CUBIC)[..., None]
    fine = rng.integers(-12, 12, size=(H, W, 1))
    f = np.clip(f.astype(int) + patches.astype(int) + fine, 0, 255).astype(np.uint8)
    for x in range(0, W, 100):
        for y in (18, H - 18):
            cv2.circle(f, (x, y), 5, (0, 120, 255), -1)
    return f


def render(script, out_path, seed=0):
    """Write the video; return truth: list of points with start, end, turnovers, outcome."""
    rng = np.random.default_rng(seed)
    field = make_field(rng)
    center, cam = W / 2, W / 2
    offsets = np.column_stack([rng.uniform(-260, 260, 14), rng.uniform(40, H - 40, 14)])
    pos = np.column_stack([center + offsets[:, 0], offsets[:, 1]])
    team = np.array([0] * 7 + [1] * 7)

    ff = subprocess.Popen(["ffmpeg", "-y", "-v", "error", "-f", "rawvideo", "-pix_fmt", "bgr24",
                           "-s", f"{OUT_W}x{OUT_H}", "-r", str(FPS), "-i", "pipe:0",
                           "-c:v", "libx264", "-preset", "veryfast", "-crf", "24", "-pix_fmt", "yuv420p",
                           str(out_path)], stdin=subprocess.PIPE)
    truth, cur, t = [], None, 0.0
    for phase in script:
        kind = phase[0]
        direction = phase[1] if kind != "lull" else 0
        dur = phase[-1]
        if kind == "pull":
            cur = {"start": t, "turnovers": [], "dirs": []}
        elif kind == "lull" and cur:
            cur["end"] = t
            opening, final = cur["dirs"][0], cur["dirs"][-1]
            cur["outcome"] = "hold" if opening == final else "break"
            truth.append(cur)
            cur = None
        if kind == "attack":
            if cur["dirs"] and cur["dirs"][-1] != direction:
                cur["turnovers"].append(t)
            cur["dirs"].append(direction)
        for f in range(int(dur * FPS)):
            dt = 1 / FPS
            center += direction * SPEED[kind] * dt
            if kind != "lull" and f % 15 == 0:  # cuts and clears
                offsets[:, 0] = rng.uniform(-260, 260, 14)
                offsets[:, 1] = rng.uniform(40, H - 40, 14)
            target = np.column_stack([center + offsets[:, 0], offsets[:, 1]])
            speed = 25 if kind == "lull" else 260
            d = target - pos
            dist = np.linalg.norm(d, axis=1, keepdims=True) + 1e-6
            pos += d / dist * np.minimum(dist, speed * dt)
            cam += (center - cam) * 0.2
            x0 = int(cam - VIEW / 2 + rng.normal(0, 0.6))
            cols = np.arange(x0, x0 + VIEW) % W
            frame = field[:, cols].copy()
            for (px, py), tm in zip(pos, team):
                sx = int(px - x0)
                if -20 < sx < VIEW + 20:
                    cv2.circle(frame, (sx, int(py)), 10, (20, 20, 20), -1)
                    cv2.circle(frame, (sx, int(py)), 8, (40, 40, 220) if tm == 0 else (220, 120, 30), -1)
            ff.stdin.write(cv2.resize(frame, (OUT_W, OUT_H), interpolation=cv2.INTER_AREA).tobytes())
        t += dur
    ff.stdin.close()
    ff.wait()
    return truth


# Three points. Point 1 (we're on O): offense attacks left, two turnovers, offense
# scores = hold. Point 2: one turnover, the pulling team scores = break.
# Point 3: no turnovers, hold.
SCRIPT = [
    ("lull", 20),
    ("pull", +1, 4), ("attack", -1, 14), ("attack", +1, 12), ("attack", -1, 10),
    ("lull", 30),
    ("pull", -1, 4), ("attack", +1, 15), ("attack", -1, 14),
    ("lull", 30),
    ("pull", +1, 4), ("attack", -1, 20),
    ("lull", 20),
]
