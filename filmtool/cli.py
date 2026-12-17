"""Command line: python -m filmtool <command> ..."""
from __future__ import annotations

import argparse
import json
import os
import sys

from . import db
from .ingest import DuplicateError, IngestError, ingest


def cmd_init(args):
    db.connect()
    print(f"Database ready at {db.data_dir() / 'film.db'}")


def _progress(frac: float) -> None:
    print(f"\r  processing... {frac * 100:5.1f}%", end="", file=sys.stderr, flush=True)


def cmd_add(args):
    conn = db.connect()
    print(f"Adding {len(args.videos)} file{'s' if len(args.videos) > 1 else ''}...", file=sys.stderr)
    try:
        r = ingest(conn, args.videos, name=args.name, max_height=args.max_height,
                   allow_duplicate=args.allow_duplicate, crf=args.crf, preset=args.preset,
                   order=args.order, progress=_progress)
    except DuplicateError as e:
        print(file=sys.stderr)
        sys.exit(f"Error: {e} Use --allow-duplicate to add it again.")
    except IngestError as e:
        print(file=sys.stderr)
        sys.exit(f"Error: {e}")
    print(file=sys.stderr)
    how = {
        "remux": "rewrapped without re-encoding",
        "concat": f"joined {len(args.videos)} files without re-encoding",
        "transcode": "re-encoded to H.264 (" + "; ".join(r.reasons) + ")",
    }[r.method]
    m = r.meta
    print(f"Added game {r.game_id}: {m['duration'] / 60:.1f} min, "
          f"{m['display_width']}x{m['display_height']} @ {m['fps']:.1f} fps, "
          f"{m['size'] / 1e6:.0f} MB, {how}")
    if len(r.paths) > 1:
        print(f"  Order ({r.order_reason}):")
        for i, (p, m) in enumerate(zip(r.paths, r.sources), 1):
            when = m["creation_time"].strftime("%Y-%m-%d %H:%M:%S UTC") if m["creation_time"] else "no recording time"
            print(f"    {i}. {os.path.basename(p)}  {m['duration'] / 60:.1f} min  ({when})")
    for w in r.warnings:
        print(f"  Warning: {w}")


def cmd_list(args):
    games = db.list_games(db.connect())
    if not games:
        print("No games yet. Add one with: python -m filmtool add game.mp4")
        return
    for g in games:
        status = "" if g["status"] == "ready" else f"  [{g['status']}]"
        print(f"{g['id']:>3}  {g['name']}  ({(g['duration'] or 0) / 60:.1f} min){status}  {g['path']}")


def cmd_show(args):
    conn = db.connect()
    g = db.get_game(conn, args.game)
    if not g:
        sys.exit(f"No game with id {args.game}")
    print(f"{g['name']} ({(g['duration'] or 0) / 60:.1f} min, {g['width']}x{g['height']}, "
          f"{g['ingest_method'] or 'added'})  {g['path']}")
    if g["source_paths"]:
        for src in json.loads(g["source_paths"]):
            print(f"  source: {src}")
    open_sugs = sum(1 for x in db.get_suggestions(conn, g["id"]) if x["status"] == "open")
    print(f"  points: {len(db.get_points(conn, g['id']))}  tags: {len(db.get_events(conn, g['id']))}  open suggestions: {open_sugs}")


def cmd_analyze(args):
    from .analyze import analyze_game
    conn = db.connect()
    try:
        r = analyze_game(conn, args.game, recompute=args.recompute,
                         progress=lambda f: print(f"\r  analyzing... {f * 100:5.1f}%", end="", file=sys.stderr, flush=True),
                         sensitivity=args.sensitivity, min_gap=args.min_gap, min_point=args.min_point)
    except ValueError as e:
        sys.exit(f"Error: {e}")
    print(file=sys.stderr)
    s = r["suggestions"]
    print(f"Found {r['points']} points. Suggestions: {s['goal']} goals, {s['turnover']} turnovers, {s['pull']} pull adjustments.")
    for n in r["notes"]:
        print(f"  Note: {n}")
    for i, p in enumerate(db.get_points(conn, args.game), 1):
        print(f"  {i:>2}. {_clock(p['start'])} - {_clock(p['end'])}")


def _parse_time(s: str) -> float:
    from .points import parse_time
    try:
        return parse_time(s)
    except ValueError:
        sys.exit(f"Not a time: {s} (use seconds or m:ss)")


def cmd_activity(args):
    from .analyze import activity_at, load_activity
    a = load_activity(args.game)
    if not a or "smoothed" not in a:
        sys.exit(f"Game {args.game} hasn't been analyzed. Run: python -m filmtool analyze {args.game}")
    t0 = _parse_time(args.at)
    t1 = _parse_time(args.to) if args.to else None
    if args.each and t1 is not None:
        for t in range(int(t0), int(t1) + 1):
            r = activity_at(a, t)
            bar = "#" * int(max(0, min(1.5, r["level"])) * 30)
            print(f"{_clock(t):>7}  {r['level']:5.2f}  {r['label']:<10} {bar}")
        return
    r = activity_at(a, t0, t1)
    when = _clock(t0) + (f" to {_clock(t1)}" if t1 is not None else "")
    print(f"{when}: activity {r['level']:.2f} ({r['label']}), "
          f"{'inside' if r['in_detected_point'] else 'outside'} a detected point")
    print("  0 = this video's typical quiet level, 1 = its typical busy level")
    for k, v in r["signals"].items():
        if v is not None:
            print(f"  {k:<7} {v:10.4f}   weight {r['weights'].get(k, 0):.2f}")


def cmd_eval(args):
    from .points import evaluate, read_truth_csv
    conn = db.connect()
    detected = [(p["start"], p["end"]) for p in db.get_points(conn, args.game)]
    print(json.dumps(evaluate(detected, read_truth_csv(args.truth), tol=args.tol), indent=2))


def _clock(s: float) -> str:
    s = int(s)
    return f"{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}" if s >= 3600 else f"{s // 60}:{s % 60:02d}"


def cmd_serve(args):
    import uvicorn
    from .server import create_app, settings
    local = args.host in ("127.0.0.1", "localhost", "::1")
    if not local and not settings()["token"] and not args.no_auth:
        sys.exit("Refusing to serve on a public address without an access token. "
                 "Set FILMTOOL_TOKEN (or pass --no-auth if you really mean it).")
    print(f"Open http://{'127.0.0.1' if args.host == '0.0.0.0' else args.host}:{args.port}")
    uvicorn.run(create_app(), host=args.host, port=args.port, log_level="warning")


def main(argv=None):
    p = argparse.ArgumentParser(prog="filmtool", description="Ultimate game film: points, tags, stats, clips")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("init", help="create the database").set_defaults(func=cmd_init)

    a = sub.add_parser("add", help="add a game from a video, or several chunks of one recording in order")
    a.add_argument("videos", nargs="+", metavar="VIDEO")
    a.add_argument("--name")
    a.add_argument("--max-height", type=int, default=1080, help="re-encode anything taller (default 1080)")
    a.add_argument("--order", choices=["auto", "time", "name", "given"], default="auto",
                   help="chunk order: auto (recording time, else filename), time, name, or given (as listed)")
    a.add_argument("--allow-duplicate", action="store_true", help="add even if this video was added before")
    a.add_argument("--crf", type=int, default=23, help="H.264 quality when re-encoding, lower is better (default 23)")
    a.add_argument("--preset", default="veryfast", help="x264 speed preset when re-encoding (default veryfast)")
    a.set_defaults(func=cmd_add)

    sub.add_parser("list", help="list games").set_defaults(func=cmd_list)

    a = sub.add_parser("show", help="show one game")
    a.add_argument("game", type=int)
    a.set_defaults(func=cmd_show)

    a = sub.add_parser("analyze", help="find points and suggest goals, turnovers and pulls")
    a.add_argument("game", type=int)
    a.add_argument("--recompute", action="store_true", help="measure motion again instead of using the saved result")
    a.add_argument("--sensitivity", type=float, help="0 to 1, higher finds quieter play (default 0.5)")
    a.add_argument("--min-gap", type=int, help="lulls this long or shorter (s) stay inside a point (default 25)")
    a.add_argument("--min-point", type=int, help="shortest point (s) to keep (default 15)")
    a.set_defaults(func=cmd_analyze)

    a = sub.add_parser("activity", help="how much activity there was at a time, or over a range")
    a.add_argument("game", type=int)
    a.add_argument("--at", required=True, help="time, in seconds or m:ss")
    a.add_argument("--to", help="end of a range (average over it)")
    a.add_argument("--each", action="store_true", help="with --to: one line per second, with a bar")
    a.set_defaults(func=cmd_activity)

    a = sub.add_parser("eval", help="compare found points with a hand-labeled CSV of start,end times")
    a.add_argument("game", type=int)
    a.add_argument("truth")
    a.add_argument("--tol", type=float, default=10.0)
    a.set_defaults(func=cmd_eval)

    a = sub.add_parser("serve", help="run the upload website")
    a.add_argument("--host", default="127.0.0.1")
    a.add_argument("--port", type=int, default=int(os.environ.get("PORT", 8000)))
    a.add_argument("--no-auth", action="store_true", help="allow a public address without FILMTOOL_TOKEN")
    a.set_defaults(func=cmd_serve)

    args = p.parse_args(argv)
    args.func(args)


if __name__ == "__main__":
    main()
