"""Command line: python -m filmtool <command> ..."""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

from . import db
from .video import probe


def cmd_init(args):
    db.connect()
    print(f"Database ready at {db.data_dir() / 'film.db'}")


def cmd_add(args):
    conn = db.connect()
    meta = probe(args.video)
    gid = db.add_game(conn, args.name or Path(args.video).stem, args.video, meta)
    print(f"Added game {gid}: {meta['duration'] / 60:.1f} min, "
          f"{meta['width']}x{meta['height']} @ {meta['fps']:.1f} fps")


def cmd_list(args):
    games = db.list_games(db.connect())
    if not games:
        print("No games yet. Add one with: python -m filmtool add game.mp4")
        return
    for g in games:
        print(f"{g['id']:>3}  {g['name']}  ({(g['duration'] or 0) / 60:.1f} min)  {g['path']}")


def cmd_show(args):
    conn = db.connect()
    g = db.get_game(conn, args.game)
    if not g:
        sys.exit(f"No game with id {args.game}")
    print(f"{g['name']} ({g['duration'] / 60:.1f} min)  {g['path']}")
    print(f"  points: {len(db.get_points(conn, g['id']))}  tags: {len(db.get_events(conn, g['id']))}")


def main(argv=None):
    p = argparse.ArgumentParser(prog="filmtool", description="Ultimate game film: points, tags, stats, clips")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("init", help="create the database").set_defaults(func=cmd_init)

    a = sub.add_parser("add", help="register a game video")
    a.add_argument("video")
    a.add_argument("--name")
    a.set_defaults(func=cmd_add)

    sub.add_parser("list", help="list games").set_defaults(func=cmd_list)

    a = sub.add_parser("show", help="show one game")
    a.add_argument("game", type=int)
    a.set_defaults(func=cmd_show)

    args = p.parse_args(argv)
    args.func(args)


if __name__ == "__main__":
    main()
