"""Generate a fake game video with known point boundaries, for testing the pipeline.

Two teams of 7 move on a textured field; during points they sprint around, and
between points they walk back to their end zones. The camera follows the
players (so the pipeline must ignore camera pan), and one point has a short
stoppage to check that lulls inside a point don't split it.

usage: python scripts/make_synthetic_game.py out.mp4 truth.csv [--points 7] [--seed 1]
"""
import argparse
import subprocess

import cv2
import numpy as np

W_WORLD, H_WORLD = 1600, 420
VIEW_W, VIEW_H = 960, 420
OUT_W, OUT_H = 640, 280
FPS = 15


def make_field(rng):
    field = np.zeros((H_WORLD, W_WORLD, 3), np.uint8)
    field[:] = (60, 140, 60)
    for x in range(0, W_WORLD, 80):  # mowing stripes
        if (x // 80) % 2:
            field[:, x:x + 80] = (55, 128, 55)
    noise = rng.integers(-18, 18, size=(H_WORLD, W_WORLD, 1))
    field = np.clip(field.astype(int) + noise, 0, 255).astype(np.uint8)
    for x in (200, W_WORLD - 200):  # goal lines
        cv2.line(field, (x, 20), (x, H_WORLD - 20), (230, 230, 230), 2)
    for x in range(0, W_WORLD, 100):  # cones along sidelines
        for y in (18, H_WORLD - 18):
            cv2.circle(field, (x, y), 5, (0, 120, 255), -1)
    return field


def schedule(rng, n_points):
    """List of (kind, duration_s); kind in {'gap','point','stoppage'}."""
    plan = [("gap", 20)]
    stop_at = n_points // 2
    for i in range(n_points):
        dur = int(rng.integers(40, 90))
        if i == stop_at:
            a = dur // 2
            plan += [("point", a), ("stoppage", 7), ("point", dur - a)]
        else:
            plan.append(("point", dur))
        plan.append(("gap", int(rng.integers(30, 50))))
    return plan


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("out")
    ap.add_argument("truth")
    ap.add_argument("--points", type=int, default=7)
    ap.add_argument("--seed", type=int, default=1)
    args = ap.parse_args()
    rng = np.random.default_rng(args.seed)

    field = make_field(rng)
    plan = schedule(rng, args.points)
    total = sum(d for _, d in plan)

    team = np.array([0] * 7 + [1] * 7)
    pos = np.column_stack([np.where(team == 0, 230.0, W_WORLD - 230.0), rng.uniform(60, H_WORLD - 60, 14)])
    target = pos.copy()
    cam_x = W_WORLD / 2

    ff = subprocess.Popen([
        "ffmpeg", "-y", "-v", "error", "-f", "rawvideo", "-pix_fmt", "bgr24",
        "-s", f"{OUT_W}x{OUT_H}", "-r", str(FPS), "-i", "pipe:0",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "26", "-pix_fmt", "yuv420p",
        "-movflags", "+faststart", args.out,
    ], stdin=subprocess.PIPE)

    truth = []
    t = 0.0
    point_start = None
    attack_left = True
    for idx, (kind, dur) in enumerate(plan):
        if kind == "point" and point_start is None:
            point_start = t
        nxt = plan[idx + 1][0] if idx + 1 < len(plan) else "gap"
        if kind == "point" and nxt == "gap":
            truth.append((point_start, t + dur))
            point_start = None
        if kind == "gap":
            attack_left = not attack_left
            lineup_x = np.where(team == 0, 230.0, W_WORLD - 230.0)
            if attack_left:
                lineup_x = W_WORLD - lineup_x
            target = np.column_stack([lineup_x, np.linspace(60, H_WORLD - 60, 14)])

        for _ in range(int(dur * FPS)):
            dt = 1 / FPS
            if kind == "point":
                done = np.linalg.norm(target - pos, axis=1) < 15
                n = int(done.sum())
                if n:
                    target[done] = np.column_stack([rng.uniform(150, W_WORLD - 150, n), rng.uniform(40, H_WORLD - 40, n)])
                speed = 150.0
            elif kind == "stoppage":
                target = pos.copy()
                speed = 0.0
            else:
                speed = 25.0
            d = target - pos
            dist = np.linalg.norm(d, axis=1, keepdims=True) + 1e-6
            pos += d / dist * np.minimum(dist, speed * dt) + rng.normal(0, 0.3, pos.shape)
            pos[:, 1] = np.clip(pos[:, 1], 30, H_WORLD - 30)

            # camera follows the mean player position, smoothly, with a little shake
            cam_x += (pos[:, 0].mean() - cam_x) * 0.05
            cam_x = float(np.clip(cam_x, VIEW_W / 2, W_WORLD - VIEW_W / 2))
            x0 = int(cam_x - VIEW_W / 2 + rng.normal(0, 0.7))
            x0 = int(np.clip(x0, 0, W_WORLD - VIEW_W))
            frame = field[:, x0:x0 + VIEW_W].copy()
            for (px, py), tm in zip(pos, team):
                c = (40, 40, 220) if tm == 0 else (220, 120, 30)
                cv2.circle(frame, (int(px) - x0, int(py)), 9, (20, 20, 20), -1)
                cv2.circle(frame, (int(px) - x0, int(py)), 7, c, -1)
            frame = cv2.resize(frame, (OUT_W, OUT_H), interpolation=cv2.INTER_AREA)
            ff.stdin.write(frame.tobytes())
            t += dt

    ff.stdin.close()
    ff.wait()
    with open(args.truth, "w") as f:
        f.write("start,end\n")
        for s, e in truth:
            f.write(f"{s:.1f},{e:.1f}\n")
    print(f"Wrote {args.out} ({total/60:.1f} min) and {len(truth)} true points to {args.truth}")


if __name__ == "__main__":
    main()
