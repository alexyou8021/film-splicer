# filmtool

Turn ultimate frisbee game film into points, tags, stats and clips.

This is the project skeleton: a Python package, a command-line tool and a SQLite
database for games, points and tagged events. Point detection, the tagging web
app, stats and clip export come next. A working prototype of all of those is on
the `full-starter` branch.

## Setup

Requires Python 3.10+ and ffmpeg (for `ffprobe`).

```bash
python3 -m venv .venv
```

```bash
.venv/bin/pip install -r requirements.txt
```

## Usage

```bash
.venv/bin/python -m filmtool init
```

```bash
.venv/bin/python -m filmtool add path/to/game.mp4 --name "vs. Rival, Regionals R2"
```

```bash
.venv/bin/python -m filmtool list
```

| Command | What it does |
|---|---|
| `init` | Create the database |
| `add VIDEO [--name]` | Register a game video (reads duration, size and frame rate with ffprobe) |
| `list` | List games |
| `show GAME` | Show one game with its point and tag counts |

The database is `./data/film.db`, or `$FILMTOOL_DATA/film.db` if that variable is set.

## Database

| Table | Columns |
|---|---|
| `games` | name, video path, duration, fps, width, height, team names |
| `points` | game, start and end (seconds), our line (`O` or `D`), source (`auto` or `manual`) |
| `events` | game, time, type (`goal`, `throwaway`, `drop`, `stall`, `block`), team (`us` or `them`), player, second player, note |

For goals, `player` is the scorer and `player2` the assist. For drops, `player` is
the receiver and `player2` the thrower.

## Development

```bash
.venv/bin/python -m pytest -q
```

## Layout

```
filmtool/
  cli.py     command-line tool
  db.py      SQLite schema and queries
  video.py   video metadata via ffprobe
tests/
```
