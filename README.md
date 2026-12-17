# filmtool

Turn ultimate frisbee game film into points, tags, stats and clips.

Upload a full game video, and filmtool cuts it into points automatically. You tag
goals, turnovers and blocks with hotkeys, and get team and player stats plus clip
playlists ("every turnover by #4") for film sessions.

## Setup

Requires Python 3.10+ and ffmpeg.

```bash
python3 -m venv .venv
```

```bash
.venv/bin/pip install -r requirements.txt
```

## Usage

```bash
.venv/bin/python -m filmtool add path/to/game.mp4 --name "vs. Rival, Regionals R2"
```

```bash
.venv/bin/python -m filmtool analyze 1
```

```bash
.venv/bin/python -m filmtool serve
```

Then open http://127.0.0.1:8000 to review points and tag events.

| Command | What it does |
|---|---|
| `add VIDEO [--name]` | Register a game video; prints its game id |
| `analyze GAME` | Measure activity and auto-detect points (manual points are kept) |
| `eval GAME truth.csv` | Compare detected points with hand-labeled `start,end` rows |
| `stats GAME` | Print team and player stats |
| `export-points GAME --out DIR` | One MP4 per point |
| `export-playlist GAME --type turnover --player 4 --out f.mp4` | Join matching event clips into one MP4 |
| `hls GAME` | Convert to HLS (360p + 720p) for streaming |
| `serve` | Run the tagging web app |

Data (the SQLite database, cached activity, HLS output) goes in `./data`, or in
`$FILMTOOL_DATA` if set.

## Tagging hotkeys

- Type a player number, then: **G** goal, **T** throwaway, **R** drop, **S** stall, **B** block. **Z** undoes the last tag.
- Two players: put `/` between them. Goal: `scorer/assist`. Drop: `receiver/thrower`.
- **Tab** switches between us and them.
- **[** / **]** set the nearest point's start or end, **N** starts a new point, **Shift+O** / **Shift+D** sets our line.
- **Space** play or pause, **←/→** ±5s (Shift for ±1s), **↑/↓** previous or next point.

The line for a point is inferred from who scored the point before (the scoring
team pulls next), so you usually only set it for the first point.

## How point detection works

Frames are sampled at 5 per second. Dense optical flow measures movement, and the
median flow (the camera panning) is subtracted so a camera following the disc
doesn't look like play. Sustained activity is a point, and a lull of 12 seconds or
more separates points. Shorter stoppages stay inside the point. Use `--min-gap` and
`--min-point` to tune.

It has only been tested on a synthetic video so far. To measure it on real
footage, label the point start and end times for one game and run `eval`.

## Development

```bash
.venv/bin/python -m pytest -q
```

```bash
.venv/bin/python scripts/make_synthetic_game.py demo/game.mp4 demo/truth.csv
```

The second command generates a fake game video with known point times, for
testing without real footage.

## Layout

```
filmtool/
  cli.py       command-line tool
  db.py        SQLite schema and queries
  video.py     ffprobe and frame sampling
  activity.py  motion signal with camera-pan compensation
  points.py    point detection and evaluation
  stats.py     holds, breaks, player stats, playlist filters
  clips.py     clip cutting, playlist export, HLS
  server.py    FastAPI app
  static/      tagging web app
scripts/       synthetic test video generator
tests/
```
