# filmtool

Turn ultimate frisbee game film into points, tags, stats and clips.

So far it has an upload website, a command-line tool, a SQLite database for
games, points and tagged events, and video ingestion. Point detection, the tagging web app, stats
and clip export come next. A working prototype of all of those is on
the `full-starter` branch.

## Setup

Requires Python 3.10+ and ffmpeg.

```bash
python3 -m venv .venv
```

```bash
.venv/bin/pip install -r requirements.txt
```

## Upload website

```bash
.venv/bin/python -m filmtool serve
```

Open http://127.0.0.1:8000, drop in one or more video files for a game, name it
and press **Upload and process**. The page shows upload and processing progress,
the order the files were merged in, any warnings, and your games, which you can
watch in the browser.

Uploads stream to `data/uploads/<upload id>/` and are deleted once the game is
merged. If processing fails (a duplicate, say), the upload is kept so you can
retry without uploading again; leftover uploads are cleared after a day. The
site runs on your computer and has no login, so don't expose it to the internet
as is.

## Command line

```bash
.venv/bin/python -m filmtool init
```

```bash
.venv/bin/python -m filmtool add path/to/game.mp4 --name "vs. Rival, Regionals R2"
```

Several files from one recording (a camera that splits long videos, or two
halves) are joined into one game:

```bash
.venv/bin/python -m filmtool add GX010123.MP4 GX020123.MP4 GX030123.MP4 --name "Finals"
```

```bash
.venv/bin/python -m filmtool list
```

| Command | What it does |
|---|---|
| `init` | Create the database |
| `add VIDEO... [--name] [--order] [--max-height] [--allow-duplicate]` | Add a game from one video, or several chunks of one recording |
| `list` | List games |
| `show GAME` | Show one game with its point and tag counts |
| `serve [--host] [--port]` | Run the upload website |

The database is `./data/film.db`, or `$FILMTOOL_DATA/film.db` if that variable is set.

## Video ingestion

`add` does the following:

1. **Checks each file.** Unreadable files, files with no video and zero-length
   files are rejected. Vertical video, resolution under 720p, frame rates under
   24 fps and videos under 5 minutes get a warning.
2. **Orders chunks.** With `--order auto` (the default), chunks are sorted by the
   recording time the camera stored in each file. If any file has no recording
   time, or two share one, they are sorted by filename instead, with numbers
   compared as numbers (`clip2` before `clip10`, GoPro `GX01…` before `GX02…`).
   Use `--order time`, `--order name` or `--order given` (as listed) to choose.
   The chosen order is printed so you can check it.
3. **Checks timing between chunks.** A gap of more than a minute, or an overlap
   of more than 30 seconds, gets a warning. An overlap usually means two cameras,
   which shouldn't be joined. Cameras disagree on what the stored time means, so
   these are hints.
4. **Refuses duplicates.** A fingerprint of each file (its size plus its first and
   last 4 MB) catches the same video being added twice. `--allow-duplicate` skips
   the check.
5. **Writes one browser-ready MP4.** H.264 video and AAC audio, with the index at
   the start so browsers can seek right away. Files that already use these codecs
   are rewrapped or joined without re-encoding, which is fast and loses no
   quality. Anything else, anything taller than `--max-height` (default 1080), and
   chunks that don't match each other are re-encoded.

If anything fails, including Ctrl+C, the game and any partial file are removed.

### Where files are stored

| What | Where |
|---|---|
| Your original files | Left where they are, never changed or moved. Their paths are recorded in the game's `source_paths`. |
| The joined, browser-ready video | `data/videos/<game id>.mp4`, one file per game. Everything else uses this copy, so you can delete or move the originals afterward. |
| Work in progress | `data/videos/<game id>.part.mp4` while processing, renamed when done |
| Database | `data/film.db` |

`data` is `$FILMTOOL_DATA` if that variable is set.

## Database

| Table | Columns |
|---|---|
| `games` | name, managed video path, original file paths, fingerprint, duration, fps, width, height, size, codecs, how it was ingested, status, team names |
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
  db.py      SQLite schema, queries and upgrades for older databases
  ingest.py  validation, chunk ordering, duplicate check, joining and normalizing
  video.py   video metadata via ffprobe
  server.py  upload website API (FastAPI)
  static/    upload page
tests/
```
