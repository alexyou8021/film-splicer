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


def _download_progress(label: str):
    def show(done: int, total):
        of = f" of {total / 1e6:.0f}" if total else ""
        print(f"\r  downloading {label}... {done / 1e6:.0f}{of} MB", end="", file=sys.stderr, flush=True)
    return show


def _fetch_urls(videos: list[str]) -> tuple[list[str], list[str] | None]:
    """Download any URLs among videos. Returns (local paths, names to record or None)."""
    from .remote import FetchError, fetch_url, is_url
    if not any(is_url(v) for v in videos):
        return videos, None
    paths = []
    for v in videos:
        if not is_url(v):
            paths.append(v)
            continue
        try:
            paths.append(str(fetch_url(v, progress=_download_progress(os.path.basename(v)))))
        except FetchError as e:
            print(file=sys.stderr)
            sys.exit(f"Error: {e}")
        print(file=sys.stderr)
    return paths, [v if is_url(v) else os.path.abspath(v) for v in videos]


def cmd_add(args):
    paths, names = _fetch_urls(args.videos)
    _add(paths, args, source_names=names)


def _add(paths: list[str], args, source_names=None):
    conn = db.connect()
    print(f"Adding {len(paths)} file{'s' if len(paths) > 1 else ''}...", file=sys.stderr)
    try:
        r = ingest(conn, paths, name=args.name, max_height=args.max_height,
                   allow_duplicate=args.allow_duplicate, crf=args.crf, preset=args.preset,
                   order=args.order, source_names=source_names, progress=_progress)
    except DuplicateError as e:
        print(file=sys.stderr)
        sys.exit(f"Error: {e} Use --allow-duplicate to add it again.")
    except IngestError as e:
        print(file=sys.stderr)
        sys.exit(f"Error: {e}")
    print(file=sys.stderr)
    how = {
        "remux": "rewrapped without re-encoding",
        "concat": f"joined {len(paths)} files without re-encoding",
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


def cmd_delete(args):
    from . import storage
    conn = db.connect()
    g = db.get_game(conn, args.game)
    if not g:
        sys.exit(f"No game with id {args.game}")
    if not args.yes:
        answer = input(f"Delete game {g['id']} ({g['name']}), its video and analysis? [y/N] ")
        if answer.strip().lower() not in ("y", "yes"):
            sys.exit("Not deleted.")
    storage.delete_game(conn, g["id"])
    print(f"Deleted game {g['id']} ({g['name']}).")


def cmd_storage(args):
    from . import storage
    b = storage.bucket()
    if not b:
        print("Cloud storage isn't set up: everything is in", db.data_dir())
        return
    used = b.used()
    print(f"Cloud storage: {storage.gb(used)} of {storage.gb(b.max_bytes)} used "
          f"({used / b.max_bytes * 100:.0f}%) in bucket {b.bucket}")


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
    from .players import FAR_ACTIVE, load as load_players, ratings_at
    pl = load_players(args.game)
    has_pl = bool(pl and ratings_at(pl, 0))

    def num(v, fmt="4.2f"):
        return format(v, fmt) if v is not None else " " * len(format(0, fmt))
    if args.each and t1 is not None:
        if has_pl:
            print("   time  activity            A moving  B moving  far speed")
        for t in range(int(t0), int(t1) + 1):
            r = activity_at(a, t)
            bar = "#" * int(max(0, min(1.5, r["level"])) * 20)
            extra = ""
            if has_pl:
                m = ratings_at(pl, t)
                extra = (f"    {num(m['A_motion'])}      {num(m['B_motion'])}      "
                         f"{num(m['far_speed_5s'])} {m['far_label']:<8}")
            print(f"{_clock(t):>7}  {r['level']:5.2f} {r['label']:<10}{extra}  {bar}")
        if not has_pl:
            print(f"(For player ratings too, run: python -m filmtool players {args.game})")
        return
    r = activity_at(a, t0, t1)
    when = _clock(t0) + (f" to {_clock(t1)}" if t1 is not None else "")
    print(f"{when}: activity {r['level']:.2f} ({r['label']}), "
          f"{'inside' if r['in_detected_point'] else 'outside'} a detected point")
    print("  0 = this video's typical quiet level, 1 = its typical busy level")
    if has_pl:
        m = ratings_at(pl, t0, t1)
        for k in "AB":
            print(f"  team {k} in motion: {num(m[k + '_motion'], '.2f').strip() or 'unknown'}"
                  f"  ({num(m[k + '_moving'], '.1f').strip() or '?'} moving, "
                  f"{num(m[k + '_still'], '.1f').strip() or '?'} not; share of those near enough to tell)")
        print(f"  far players' speed: {num(m['far_speed_5s'], '.2f').strip() or 'unknown'} body heights/s"
              f" ({m['far_label']}; over {FAR_ACTIVE:.1f} means play is on)")
    else:
        print(f"  (For player ratings too, run: python -m filmtool players {args.game})")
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


def _ua_password(args) -> str | None:
    # prefer the environment, so the password stays out of shell history
    return args.password or os.environ.get("FILMTOOL_UA_PASSWORD") or None


def _ua_base() -> str:
    from .ultianalytics import BASE
    return os.environ.get("FILMTOOL_UA_BASE", BASE)


def cmd_stats_games(args):
    from .ultianalytics import StatsError, list_games
    try:
        games = list_games(args.team, _ua_password(args), _ua_base())
    except StatsError as e:
        sys.exit(str(e))
    if not games:
        print("No games found for this team.")
    for g in games:
        when = (g["date"] or "")[:10]
        print(f"  {g['id']:<20} {when:<10}  {g['ours']}-{g['theirs']}  vs {g['opponent']}"
              + (f"  ({g['tournament']})" if g["tournament"] else ""))


def _parse_sync(s: str) -> tuple[int, float]:
    try:
        n, t = s.split("@", 1)
        return int(n), _parse_time(t)
    except ValueError:
        sys.exit(f"--sync wants POINT@TIME, e.g. 3@12:40 (point 3 starts at 12:40 in the video), not {s}")


def cmd_stats_import(args):
    from .ultianalytics import StatsError, fetch_game, import_game, parse_game
    conn = db.connect()
    try:
        if args.file:
            raw = json.loads(open(args.file).read())
        else:
            if not (args.team and args.ua_game):
                sys.exit("Give --team and --ua-game (see: filmtool stats games TEAM), or --file")
            raw = fetch_game(args.team, args.ua_game, _ua_password(args), _ua_base())
        parsed = parse_game(raw)
        s = import_game(conn, args.game, parsed, team_id=args.team or "",
                        sync=_parse_sync(args.sync) if args.sync else None, offset=args.offset)
    except StatsError as e:
        sys.exit(str(e))
    except (OSError, ValueError) as e:
        sys.exit(f"Can't read {args.file}: {e}")
    _print_stats(s)


def _print_stats(s):
    g, al = s["game"], s["alignment"]
    print(f"Stats: {g['ours']}-{g['theirs']} vs {g['opponent']}"
          + (f" ({g['tournament']})" if g["tournament"] else "") + f", {s['points_in_stats']} points")
    how = al["method"]
    if al.get("overlap") is not None:
        sure = "clear" if al["margin"] >= 0.1 else "unsure: check a point by eye, then use --sync"
        how += f", overlap {al['overlap']:.2f}, {sure}"
    print(f"Lined up by {how}.")
    print(f"{len(s['points'])} of them fall in the video:")
    for p in s["points"]:
        who = {"us": "we scored", "them": "they scored"}.get(p["scorer"], "no score")
        print(f"  {p['n']:>3}. {_clock(p['start'])} - {_clock(p['end'])}  line {p['line'] or '?'}  "
              f"{who}, {p['ours']}-{p['theirs']}")
    c = s["compare"]
    if c:
        print(f"Game's points vs stats: {c['matched']} of {c['truth']} matched "
              f"(precision {c['precision']:.2f}, recall {c['recall']:.2f}; "
              f"start error {c['mean_start_error_s']} s, end error {c['mean_end_error_s']} s)")


def cmd_stats_show(args):
    from .ultianalytics import summary
    s = summary(db.connect(), args.game)
    if not s:
        sys.exit(f"No stats imported for game {args.game}. Run: python -m filmtool stats import {args.game} ...")
    _print_stats(s)


def cmd_stats_labels(args):
    from .ultianalytics import StatsError, labels_csv
    try:
        text = labels_csv(db.connect(), args.game)
    except StatsError as e:
        sys.exit(str(e))
    if args.output:
        open(args.output, "w").write(text)
        print(f"Wrote {args.output}")
    else:
        print(text, end="")


def cmd_players(args):
    from pathlib import Path
    import cv2
    from . import players
    conn = db.connect()
    g = db.get_game(conn, args.game)
    if not g or g["status"] != "ready":
        sys.exit(f"No ready game {args.game}")
    keep = tuple(_parse_time(t) for t in args.frames.split(",")) if args.frames else ()
    from . import storage
    video = storage.local_video(g)
    if not video:
        sys.exit(f"Game {args.game}'s video file is missing")
    r = players.analyze_players(video, sample_fps=args.fps, keep_frames=keep,
                                progress=lambda f: print(f"\r  finding players... {f * 100:5.1f}%", end="",
                                                         file=sys.stderr, flush=True))
    print(file=sys.stderr)
    players.save(args.game, r)
    t = r["teams"]
    print(f"Team colors: A {t['A']}, B {t['B']} (RGB; {t['distinct']:.0f} apart, under ~25 is hard to tell apart)")
    if keep:
        out = Path(args.out or db.data_dir() / "players" / f"{args.game}_frames")
        out.mkdir(parents=True, exist_ok=True)
        by_t = {s["t"]: s for s in r["samples"]}
        lines = {x["t"]: x["lines"] for x in r["lines"]}
        for ft, frame in r["_frames"].items():
            f = out / f"{_clock(ft).replace(':', '-')}.jpg"
            cv2.imwrite(str(f), players.draw(frame, by_t[ft], {k: t[k] for k in "AB"}, lines.get(ft, ())))
        print(f"Check images: {out}")
    c = r["counts"]
    print("Players of each team on the field in view: moving / not moving / too far to tell"
          " (at most 7 a side), and team unsure:")
    for s in range(0, len(c["A"]), args.every):
        if c["A"][s] is not None:
            print(f"  {_clock(s):>7}  A {c['A_moving'][s]:3.1f} / {c['A_still'][s]:3.1f} / {c['A_unsure'][s]:3.1f}"
                  f"   B {c['B_moving'][s]:3.1f} / {c['B_still'][s]:3.1f} / {c['B_unsure'][s]:3.1f}"
                  f"   ? {c['unknown'][s]:3.1f}")
    print(f"Field lines found in {len(r['lines'])} of {len(r['samples'])} samples.")
    if r["changes"]:
        print("Crowd changes (a point may have ended or be about to start; hints, not answers):")
        for ch in r["changes"]:
            what = f"for {ch['change']:.0f} s" if ch["kind"] == "nobody running" else f"{ch['change']:+.1f} people"
            print(f"  {_clock(ch['t']):>7}  {ch['kind']} ({what})")


def _manifest():
    from .remote import FetchError, load_manifest
    try:
        return load_manifest()
    except FetchError as e:
        sys.exit(f"Error: {e}")


def _resolve(m, names):
    from .remote import FetchError, resolve
    try:
        return resolve(m, names)
    except FetchError as e:
        sys.exit(f"Error: {e}")


def _fetch_all(videos) -> list[str]:
    from .remote import FetchError, fetch_video, is_cached
    paths = []
    for v in videos:
        cached = is_cached(v)
        try:
            p = fetch_video(v, progress=_download_progress(v["name"]))
        except FetchError as e:
            print(file=sys.stderr)
            sys.exit(f"Error: {e}")
        if not cached:
            print(file=sys.stderr)
        paths.append(str(p))
    return paths


def cmd_testdata_list(args):
    from .remote import is_cached, manifest_source
    m = _manifest()
    print(f"Test videos from {manifest_source()}")
    for g in m.get("games", []):
        parts = _resolve(m, [g["id"]])
        total = sum(v["duration"] for v in parts)
        print(f"  game {g['id']}: {g['name']} ({len(parts)} parts, {total / 60:.1f} min)")
    for v in m["videos"]:
        what = v.get("description") or (f"part {v['part']} of {v['game']}" if v.get("game") else "")
        mark = "  [downloaded]" if is_cached(v) else ""
        print(f"  {v['name']:<28} {v['duration'] / 60:4.1f} min  {v['size'] / 1e6:4.0f} MB  {what}{mark}")


def cmd_testdata_fetch(args):
    m = _manifest()
    videos = _resolve(m, args.names or [v["name"] for v in m["videos"]])
    for p in _fetch_all(videos):
        print(p)


def cmd_testdata_add(args):
    m = _manifest()
    videos = _resolve(m, [args.name_or_game])
    games = {g["id"]: g for g in m.get("games", [])}
    if args.name is None:
        g = games.get(args.name_or_game)
        args.name = g["name"] if g else args.name_or_game
    paths = _fetch_all(videos)
    _add(paths, args, source_names=[v["url"] for v in videos])


def main(argv=None):
    p = argparse.ArgumentParser(prog="filmtool", description="Ultimate game film: points, tags, stats, clips")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("init", help="create the database").set_defaults(func=cmd_init)

    a = sub.add_parser("add", help="add a game from a video, or several chunks of one recording in order")
    a.add_argument("videos", nargs="+", metavar="VIDEO", help="video files or http(s) URLs")
    a.add_argument("--name")
    a.add_argument("--max-height", type=int, default=1080, help="re-encode anything taller (default 1080)")
    a.add_argument("--order", choices=["auto", "time", "name", "given"], default="auto",
                   help="chunk order: auto (recording time, else filename), time, name, or given (as listed)")
    a.add_argument("--allow-duplicate", action="store_true", help="add even if this video was added before")
    a.add_argument("--crf", type=int, default=23, help="H.264 quality when re-encoding, lower is better (default 23)")
    a.add_argument("--preset", default="veryfast", help="x264 speed preset when re-encoding (default veryfast)")
    a.set_defaults(func=cmd_add)

    td = sub.add_parser("testdata", help="shared test videos from the splicertestdata repo")
    ts = td.add_subparsers(dest="testdata_cmd", required=True)
    ts.add_parser("list", help="list the test videos and games").set_defaults(func=cmd_testdata_list)
    a = ts.add_parser("fetch", help="download test videos (or every part of a game) into data/testdata")
    a.add_argument("names", nargs="*", metavar="NAME", help="video names or game ids (default: all)")
    a.set_defaults(func=cmd_testdata_fetch)
    a = ts.add_parser("add", help="download a test video or game and add it as one game")
    a.add_argument("name_or_game", metavar="NAME")
    a.add_argument("--name", help="game name (default: the manifest's)")
    a.add_argument("--max-height", type=int, default=1080)
    a.add_argument("--allow-duplicate", action="store_true")
    a.add_argument("--crf", type=int, default=23)
    a.add_argument("--preset", default="veryfast")
    a.set_defaults(func=cmd_testdata_add, order="given")

    sub.add_parser("list", help="list games").set_defaults(func=cmd_list)

    a = sub.add_parser("delete", help="delete a game, its video and analysis (also from cloud storage)")
    a.add_argument("game", type=int)
    a.add_argument("-y", "--yes", action="store_true", help="don't ask first")
    a.set_defaults(func=cmd_delete)

    sub.add_parser("storage", help="how much cloud storage is used").set_defaults(func=cmd_storage)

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

    a = sub.add_parser("players", help="(experimental) find players, sort them into teams, count them")
    a.add_argument("game", type=int)
    a.add_argument("--fps", type=float, default=2.0, help="samples per second (default 2)")
    a.add_argument("--frames", help="times to save check images for, e.g. 0:05,1:20")
    a.add_argument("--out", help="folder for check images")
    a.add_argument("--every", type=int, default=5, help="print counts every N seconds (default 5)")
    a.set_defaults(func=cmd_players)

    st = sub.add_parser("stats", help="import UltiAnalytics stats and compare them with a game")
    ss = st.add_subparsers(dest="stats_cmd", required=True)
    a = ss.add_parser("games", help="list a team's games on UltiAnalytics")
    a.add_argument("team", help="team ID, the number in ultianalytics.com/team/ID/main")
    a.add_argument("--password", help="team password, if any (or set FILMTOOL_UA_PASSWORD)")
    a.set_defaults(func=cmd_stats_games)
    a = ss.add_parser("import", help="attach a game's stats and line them up with the video")
    a.add_argument("game", type=int)
    a.add_argument("--team", help="UltiAnalytics team ID")
    a.add_argument("--ua-game", help="UltiAnalytics game ID (see: stats games)")
    a.add_argument("--password", help="team password, if any (or set FILMTOOL_UA_PASSWORD)")
    a.add_argument("--file", help="a saved game JSON instead of downloading")
    a.add_argument("--sync", help="POINT@TIME: stats point POINT starts at TIME in the video, e.g. 3@12:40")
    a.add_argument("--offset", type=float, help=argparse.SUPPRESS)
    a.set_defaults(func=cmd_stats_import)
    a = ss.add_parser("show", help="the imported stats in video time, compared with the game's points")
    a.add_argument("game", type=int)
    a.set_defaults(func=cmd_stats_show)
    a = ss.add_parser("labels", help="write the stats' points as a start,end labels CSV (for eval)")
    a.add_argument("game", type=int)
    a.add_argument("-o", "--output")
    a.set_defaults(func=cmd_stats_labels)

    a = sub.add_parser("serve", help="run the upload website")
    a.add_argument("--host", default="127.0.0.1")
    a.add_argument("--port", type=int, default=int(os.environ.get("PORT", 8000)))
    a.add_argument("--no-auth", action="store_true", help="allow a public address without FILMTOOL_TOKEN")
    a.set_defaults(func=cmd_serve)

    args = p.parse_args(argv)
    if args.cmd == "serve":   # the server restores and backs up the database itself
        args.func(args)
        return
    from . import storage
    try:
        storage.restore_db()
    except storage.StorageError as e:
        sys.exit(f"Error: {e}")
    before = _db_stamp()
    try:
        args.func(args)
    finally:
        if storage.enabled() and _db_stamp() != before:
            try:
                storage.backup_db()
            except storage.StorageError as e:
                print(f"Warning: the database backup failed: {e}", file=sys.stderr)


def _db_stamp():
    p = db.data_dir() / "film.db"
    return (p.stat().st_mtime_ns, p.stat().st_size) if p.exists() else None


if __name__ == "__main__":
    main()
