# filmtool

Turn ultimate frisbee game film into points, tags, stats and clips.

So far it has an upload website, a command-line tool, a SQLite database, video
ingestion, and analysis that finds points and suggests pulls, turnovers, goals
and who scored, for you to accept or dismiss. Tagging by hand, stats and clip
export come next.

## Setup

Requires Python 3.10+ and ffmpeg.

```bash
python3 -m venv .venv
```

```bash
.venv/bin/pip install -r requirements-dev.txt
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
retry without uploading again; leftover uploads are cleared after a day.

## Finding points and suggestions

After a game is merged, the server analyzes it (also `filmtool analyze GAME`):

1. **Motion signals, per second.** Distinctive points (field markings, cones,
   grass texture, players) are tracked between frames sampled 5 times a second,
   and RANSAC fits the camera's movement while ignoring the players. That gives
   how fast and which way the camera pans. Subtracting the camera's movement
   from dense optical flow gives how much the players move.
2. **Points.** The smoothed signal is rescaled to each video (its 20th
   percentile is "between points", its 80th "during play"). A point starts
   above 0.55 and ends below 0.35; lulls of 12 seconds or less stay inside the
   point (fouls, stoppages), and bursts under 15 seconds are dropped.
3. **Suggestions**, from the direction the camera follows play:
   - **Pull:** the first fast camera move near a point's start.
   - **Turnover:** a sustained flip in direction (at least 5 seconds each way),
     since the other team now attacks the other way. Quick swings are ignored.
   - **Goal, hold or break:** if play ends heading the way offense first
     attacked, offense scored (hold); otherwise defense did (break).
   - **Who:** set our line for point 1 on the game page. Each later point's line
     follows from who scored before (the scoring team pulls next), so every
     goal and turnover gets a team. A tagged or accepted goal overrides the
     suggestion.

On the game page (**Open** next to a game), accept or dismiss each suggestion.
Accepting a goal or turnover creates a tag; accepting a pull moves the point's
start. **Undo** reverses either. Running the analysis again keeps what you
accepted or dismissed.

Limits: a fixed camera that never pans gets points but no direction-based
suggestions (the page says so). Heavy zooming, camera cuts, and long stoppages
will cause mistakes, so these are suggestions, not stats. It has been checked
on synthetic games only so far; on real footage, label one game's point times
and run `filmtool eval GAME truth.csv`.

## UltiAnalytics stats

If your team keeps stats with UltiAnalytics, they can be attached to a game: every
point's start and end, line, score and plays. They serve as an answer key for the
points found in the video, and as labels for measuring the detector.

```bash
python -m filmtool stats games TEAM_ID              # the number in ultianalytics.com/team/TEAM_ID/main
python -m filmtool stats import GAME --team TEAM_ID --ua-game UA_GAME_ID
python -m filmtool stats show GAME                  # stats in video time, compared with the game's points
python -m filmtool stats labels GAME -o labels.csv  # start,end labels for `filmtool eval`
```

For a password-protected team, set `FILMTOOL_UA_PASSWORD` (or pass `--password`). The
password is used for that request only and never saved.

The stats device's clock and the camera's never agree, so the stats are shifted to fit
the video: they're slid along until they overlap the game's points best (analyze the
game first), or, before analysis, the uploaded files when each file is one point. If
the result says "unsure" (few points, or detection missed some), line them up by hand:
`--sync 3@12:40` means stats point 3 starts at 12:40 in the video.

This uses the same endpoints as UltiAnalytics' own web app; they aren't a documented
public API and could change. Server endpoints: `POST /api/stats/games`,
`GET|POST|DELETE /api/games/{id}/stats`, `POST /api/games/{id}/stats/sync`.

## Players, teams and field lines (experimental)

```bash
filmtool players GAME --frames 0:05,1:20      # also writes check images for those moments
```

The **Analyze** button runs this too, after finding the points (the points show up first);
`python -m filmtool analyze GAME --players` does the same from the command line. It's the
slow part: about 2 CPU-seconds per second of video, so roughly 15 minutes for a 25-minute
game on a 4-core machine, about 40 s for a 1-minute clip, and hours for a full game on
Render's free plan. Set `FILMTOOL_PLAYERS=0` on a server to leave it out of Analyze. A
result from the current version is reused on "Analyze again".

On the game page, **Player boxes** draws everyone found over the video as it plays (team A
blue, team B orange, thicker when moving; off the field dashed gray with the reason:
near, far, still, side, 8+; `?` is on the field with the team unsure). Boxes glide between
the twice-a-second samples by following each person's track. They aren't shown in the
browser's full-screen mode.

About twice a second it finds people (YOLOX, an off-the-shelf detector; the model is
downloaded on first use), follows them, sorts them into two teams by jersey color, and
counts how many of each team are on the field in view. Someone counts as off the field if:

- they're so big they must be right next to the camera (`near`), or stand where the grass
  ends at the far side (`far`);
- they stay on the same spot of ground for most of 40 seconds (`still`): spectators,
  sideline players, other fields. A stack holds still too, but rarely that long;
- they stand in a **sideline group** (`side`): 5 or more people in a row, each within 3 body
  heights of the next, mostly in one team's jerseys (or none known), and in such a row for
  at least half of the 30 seconds around. A team's bench and spectators line up like that;
  a stack lines up too, but it's both teams mixed and breaks up within seconds;
- their team already has 7 on the field: the extras with the least movement, then the
  farthest away, are dropped (`8+`).

Field lines are found from paint color (red/orange paint), joined across worn patches, and
kept only if they stay in the same place on the ground over several seconds. Lines far
from the camera are too thin to see at 720p, so mostly the nearer lines are found. They're
drawn on the check images but not used for anything yet.

**Motion**: each person's speed over the ground (camera movement taken out), in body
heights per second (about 1.7 m/s each). Per second it reports how many on-field players
are moving and how fast the three fastest are. Only people at least ~30 px tall count, as
the boxes of tiny far-away people wobble too much.

For each team it counts the players on the field in view who are **moving** (faster than a
brisk walk, 0.6 body heights per second), **not moving**, or too far away to tell. On the
check images, moving players get a thick box and their speed, players not moving get only
the box's corners, and those too far to tell get a thin box.

**Ratings**, shown by `python -m filmtool activity GAME --at ...` next to the activity
rating once `players` has run (and at `/api/games/{id}/activity/at` and `/ratings`):

- **team A / team B in motion**: the share of that team's on-field players who are moving,
  0 to 1, out of those near enough to tell (so mostly the near half of the field).
- **player count**: each team's players on the field in view who covered at least 2 body
  heights of ground within 5 seconds either side (people standing at the field's edge don't
  count, and neither does the wobble of a far-away detection box), with no cap at 7. More
  than 7 of a team for a few seconds is shaded as a hint that play might be stopped (a crowd
  walking on after a score). Taking sideline groups out roughly halved how often it fires
  during play on the test footage (Parts 3-5: 161/129/166 s of about 305 down to 74/84/98),
  but it still does: people standing loosely near the camera, or walking along with the
  play, aren't in a tidy row. It sometimes takes out a real player near the far sideline
  (Part 3's typical on-field count dropped by about one a team).
- **far players' speed**: the three fastest of the far players (1-8% of the frame height),
  body heights per second, as a 5 s median. Over 0.7 means play is on. Near the camera stand
  subs and the sideline; far away is the field. On one test clip this told active from
  stopped play best of everything tried (86% / 88% of seconds right), better than activity.

It also lists **hints** that a point just ended or is about to start:

- **nobody running**: the three fastest players stay under 0.6 body heights per second for
  3+ seconds. In a point someone nearly always runs; lineups and walking back don't. On the
  test footage this never fired during play and did fire on lineups.
- **influx / exodus**: the number of people in view jumping or dropping by a lot.
- **more than 7 a side**: clearly more "players" than usual for this video, for a few seconds.

These are hints, not answers: the crowd ones still go off during play now and then.

## Hosting: page on GitHub Pages, server on Render

GitHub Pages can only host static files, so the page lives there and the server
(Python + ffmpeg + database + videos) runs on a host. Render is set up here; any
host that runs Docker with a persistent disk works.

**1. Deploy the server on Render.** In the Render dashboard choose
**New > Blueprint** and pick this repo. `render.yaml` creates a free Docker web
service with a generated `FILMTOOL_TOKEN` and CORS allowed for
`https://alexyou8021.github.io`.

The free plan has no persistent disk, so **every redeploy or restart deletes
everything on the server** unless you set up cloud storage (below). Free
instances also sleep after a while without visits (the next visit waits about a
minute) and have little memory, so re-encoding long videos can be slow or fail;
files that only need rewrapping are fine.

**Cloud storage (Cloudflare R2), so nothing is lost on restarts.** Set the
`FILMTOOL_R2_*` variables and the R2 token's keys in the Render service's
Environment tab (see the table below). Then:

- videos, and the analysis, players and stats files, are uploaded to the bucket
  when they're saved, and downloaded again when they're needed after a restart;
- the database (`film.db`) stays on the server and is backed up to the bucket
  about 10 seconds after each change, and on shutdown. A server that starts with
  no database restores the backup;
- videos play straight from the bucket, through links that expire after 6 hours;
- uploads that would take the bucket over `FILMTOOL_R2_MAX_GB` (default 9, under
  R2's 10 GB free tier) are refused. **Delete** on the games list removes a
  game's files from the bucket, and the list shows how much is used.

Use one bucket per server: two servers (or your laptop and the server) sharing a
bucket would overwrite each other's database backups. A change made in the
seconds before a crash can be lost; a normal restart or redeploy backs up first.
Cloudflare can't cap R2 spending, so also set a budget alert (**Manage Account >
Billing > Billable Usage**) to be emailed if anything becomes billable.

R2 setup: in the Cloudflare dashboard, **R2 Object Storage > Create bucket**
(keep it private), then **Manage R2 API Tokens > Create API token** with
**Object Read & Write** on that bucket only. The bucket needs a CORS policy only
if the page fetches videos with scripts; plain playback doesn't.

**2. Point the page at it.** In this repo on GitHub: **Settings > Secrets and
variables > Actions > Variables**, add `FILMTOOL_API_URL` with the Render URL
(for example `https://film-splicer.onrender.com`), then re-run the
**Deploy page to GitHub Pages** workflow.

**3. Open the page** at https://alexyou8021.github.io/film-splicer/ and enter the
access token (find `FILMTOOL_TOKEN` in the Render service's Environment tab)
under **Server settings**. It's saved in that browser. Share the token only with
people who should upload.

How it fits together:

| Setting | Where | What it does |
|---|---|---|
| `FILMTOOL_TOKEN` | server | Every API call needs `Authorization: Bearer <token>`. Video playback uses links signed with it that expire after 6 hours. |
| `FILMTOOL_CORS_ORIGINS` | server | Comma-separated sites allowed to call the API from a browser. |
| `FILMTOOL_DATA` | server | Where the database, videos and uploads live (`/data` in Docker). With cloud storage, a local cache. |
| `FILMTOOL_R2_ENDPOINT` | server | `https://<ACCOUNT_ID>.r2.cloudflarestorage.com`. With `FILMTOOL_R2_BUCKET`, turns cloud storage on. |
| `FILMTOOL_R2_BUCKET` | server | The bucket's name. |
| `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY` | server | The R2 API token's keys. Never commit them. |
| `FILMTOOL_R2_MAX_GB` | server | Storage limit in GB (default 9). |
| `FILMTOOL_API_URL` | GitHub repo variable | Written into the page's `config.js` when it deploys. |

`filmtool serve` refuses to listen on a public address unless `FILMTOOL_TOKEN`
is set. Uploads go through the server, which is fine for now; for very large
files, uploading straight to cloud storage (such as R2) is the next step.

## Command line

```bash
.venv/bin/python -m filmtool init
```

`filmtool delete GAME` removes a game with its video and analysis, and
`filmtool storage` shows cloud storage use. With the `FILMTOOL_R2_*` variables
set, commands use the bucket too: they restore the database if there's none
locally, and back it up after changing it.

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
| `analyze GAME [--recompute]` | Find points and suggest pulls, turnovers and goals |
| `eval GAME truth.csv` | Compare found points with hand-labeled `start,end` times |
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

## Test videos

Test footage lives in [splicertestdata](https://github.com/alexyou8021/splicertestdata):
the videos are in its Releases, and its `manifest.json` lists each with its download
link, size and SHA-256.

```bash
python -m filmtool testdata list
```

```bash
python -m filmtool testdata fetch fruit-bowl-2023-part3
```

```bash
python -m filmtool testdata add fruit-bowl-2023
```

On the upload site, **Test videos** (under "Add a game") lists the same videos with an
Import button: the server downloads them itself, checks them, adds them like an upload and
deletes the downloads (`GET /api/testdata`, `POST /api/testdata/{name}/import`).
`FILMTOOL_TESTDATA_AUTO` (e.g. `testclip1,testclip2`, as in `render.yaml`) imports those
when the server starts, skipping any already there by name, so a host whose disk is wiped
on each deploy has them again a few seconds after starting.

`fetch` takes video names or a game id (all its parts). Downloads go to `data/testdata/`,
are checked against the manifest, and aren't downloaded again. `add` joins a game's parts
in order and adds them as one game. `FILMTOOL_TESTDATA_MANIFEST` points it at another
manifest (a URL or a file).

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
  activity.py  per-second motion and camera direction
  points.py    point detection and evaluation
  suggest.py   pull, turnover and goal suggestions; who scored
  analyze.py   runs the three above and saves the results
  video.py   video metadata via ffprobe
  server.py  upload website API (FastAPI): token, CORS, signed video links
  static/    upload page and game page (also deployed to GitHub Pages)
.github/workflows/pages.yml   deploys the page to GitHub Pages
Dockerfile, render.yaml       server hosting
tests/       synth.py makes scripted synthetic games for the analysis tests
```
