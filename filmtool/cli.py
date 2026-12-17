"""Command line: python -m filmtool <command> ..."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import db
from .activity import combined_signal, compute_activity
from .clips import export_playlist, to_hls, cut
from .points import detect_points, evaluate, read_truth_csv
from .stats import compute_stats, filter_events
from .video import probe


def _game(conn, game_id):
    g = db.get_game(conn, game_id)
    if not g:
        sys.exit(f"No game with id {game_id}")
    return g


def _progress(frac):
    print(f"\r  analyzing... {frac*100:5.1f}%", end="", file=sys.stderr, flush=True)


def cmd_add(args):
    conn = db.connect()
    meta = probe(args.video)
    gid = db.add_game(conn, args.name or Path(args.video).stem, args.video, meta)
    print(f"Added game {gid}: {meta['duration']/60:.1f} min, {meta['width']}x{meta['height']} @ {meta['fps']:.1f} fps")


def cmd_analyze(args):
    conn = db.connect()
    g = _game(conn, args.game)
    act = db.load_activity(g["id"]) if not args.recompute else None
    if act is None:
        act = compute_activity(g["path"], sample_fps=args.sample_fps, progress=_progress)
        print(file=sys.stderr)
        db.save_activity(g["id"], act)
    segs = detect_points(
        combined_signal(act, args.pan_weight),
        min_gap=args.min_gap, min_point=args.min_point,
    )
    db.replace_auto_points(conn, g["id"], segs)
    print(f"Detected {len(segs)} points (manual points kept).")
    for i, (s, e) in enumerate(segs, 1):
        print(f"  {i:>2}. {_clock(s)} - {_clock(e)}  ({e - s:.0f}s)")


def cmd_eval(args):
    conn = db.connect()
    _game(conn, args.game)
    detected = [(p["start"], p["end"]) for p in db.get_points(conn, args.game)]
    print(json.dumps(evaluate(detected, read_truth_csv(args.truth), tol=args.tol), indent=2))


def cmd_stats(args):
    conn = db.connect()
    _game(conn, args.game)
    s = compute_stats(db.get_points(conn, args.game), db.get_events(conn, args.game))
    t = s["team"]
    print(f"Score {t['score_us']}-{t['score_them']}  holds {t['holds']}/{t['o_points']}  "
          f"breaks {t['breaks']}/{t['d_points']}  turnovers {t['turnovers_us']}  blocks {t['blocks_us']}")
    print(f"{'#':>4} {'G':>3} {'A':>3} {'D':>3} {'TA':>3} {'Drp':>3} {'St':>3} {'+/-':>4}")
    for r in s["players"]:
        print(f"{r['player']:>4} {r['goals']:>3} {r['assists']:>3} {r['blocks']:>3} "
              f"{r['throwaways']:>3} {r['drops']:>3} {r['stalls']:>3} {r['plus_minus']:>4}")


def cmd_export_points(args):
    conn = db.connect()
    g = _game(conn, args.game)
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    for i, p in enumerate(db.get_points(conn, g["id"]), 1):
        f = out / f"point_{i:02d}.mp4"
        cut(g["path"], p["start"], p["end"], str(f))
        print(f"  {f}")


def cmd_export_playlist(args):
    conn = db.connect()
    g = _game(conn, args.game)
    evs = filter_events(db.get_events(conn, g["id"]), args.type, args.team, args.player)
    ranges = [(e["t"] - args.before, e["t"] + args.after) for e in evs]
    export_playlist(g["path"], ranges, args.out)
    print(f"Wrote {len(ranges)} clips to {args.out}")


def cmd_hls(args):
    conn = db.connect()
    g = _game(conn, args.game)
    out = args.out or str(db.data_dir() / "hls" / str(g["id"]))
    master = to_hls(g["path"], out, has_audio=probe(g["path"])["has_audio"])
    print(f"HLS master playlist: {master}")


def cmd_serve(args):
    import uvicorn
    from .server import create_app
    print(f"Open http://{args.host}:{args.port}")
    uvicorn.run(create_app(), host=args.host, port=args.port, log_level="warning")


def _clock(s: float) -> str:
    s = int(s)
    return f"{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}" if s >= 3600 else f"{s // 60}:{s % 60:02d}"


def main(argv=None):
    p = argparse.ArgumentParser(prog="filmtool", description="Ultimate game film: points, tags, stats, clips")
    sub = p.add_subparsers(dest="cmd", required=True)

    a = sub.add_parser("add", help="register a game video")
    a.add_argument("video")
    a.add_argument("--name")
    a.set_defaults(func=cmd_add)

    a = sub.add_parser("analyze", help="compute activity and auto-detect points")
    a.add_argument("game", type=int)
    a.add_argument("--sample-fps", type=float, default=5.0)
    a.add_argument("--pan-weight", type=float, default=0.3)
    a.add_argument("--min-gap", type=int, default=12, help="shortest lull (s) that separates points")
    a.add_argument("--min-point", type=int, default=15, help="shortest point (s) to keep")
    a.add_argument("--recompute", action="store_true", help="ignore cached activity")
    a.set_defaults(func=cmd_analyze)

    a = sub.add_parser("eval", help="compare points with a hand-labeled CSV (start,end)")
    a.add_argument("game", type=int)
    a.add_argument("truth")
    a.add_argument("--tol", type=float, default=10.0)
    a.set_defaults(func=cmd_eval)

    a = sub.add_parser("stats", help="print team and player stats")
    a.add_argument("game", type=int)
    a.set_defaults(func=cmd_stats)

    a = sub.add_parser("export-points", help="cut one MP4 per point")
    a.add_argument("game", type=int)
    a.add_argument("--out", default="exports/points")
    a.set_defaults(func=cmd_export_points)

    a = sub.add_parser("export-playlist", help="join event clips into one MP4")
    a.add_argument("game", type=int)
    a.add_argument("--type", help="goal, throwaway, drop, stall, block, or turnover")
    a.add_argument("--team", choices=["us", "them"])
    a.add_argument("--player")
    a.add_argument("--before", type=float, default=6.0)
    a.add_argument("--after", type=float, default=3.0)
    a.add_argument("--out", default="exports/playlist.mp4")
    a.set_defaults(func=cmd_export_playlist)

    a = sub.add_parser("hls", help="convert to HLS for streaming")
    a.add_argument("game", type=int)
    a.add_argument("--out")
    a.set_defaults(func=cmd_hls)

    a = sub.add_parser("serve", help="run the tagging web app")
    a.add_argument("--host", default="127.0.0.1")
    a.add_argument("--port", type=int, default=8000)
    a.set_defaults(func=cmd_serve)

    args = p.parse_args(argv)
    args.func(args)


if __name__ == "__main__":
    main()
