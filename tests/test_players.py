import numpy as np

from filmtool import players


def test_two_jersey_colors_are_separated():
    rng = np.random.default_rng(0)
    white = rng.normal([220, 128, 128], 6, (30, 3))
    red = rng.normal([120, 170, 150], 6, (25, 3))
    centers, distinct = players.two_teams(np.vstack([white, red]))
    assert distinct > 50
    assert sorted(round(c[0], -1) for c in centers) == [120, 220]


def test_on_field_rules():
    top = np.full(1280, 300)                   # grass starts at row 300
    assert players.on_field((100, 400, 140, 500), 720, top) == (True, "")
    assert players.on_field((100, 300, 300, 700), 720, top)[1] == "beside the camera"
    assert players.on_field((100, 280, 108, 305), 720, top)[1] == "far edge"


def test_jersey_color_ignores_grass():
    frame = np.zeros((200, 100, 3), np.uint8)
    frame[:] = (40, 160, 120)                  # grass (BGR)
    frame[40:100, 30:70] = (30, 30, 200)       # red shirt
    lab = players.jersey_color(frame, (20, 10, 80, 190))
    assert lab is not None and lab[1] > 150    # strongly red in Lab "a"


def _steps(people_at, n=60, fps=2.0, size=(720, 1280)):
    """Fake scan output: people_at(i) -> list of boxes at sample i; camera still."""
    out = []
    for i in range(n):
        boxes = np.array(people_at(i), float).reshape(-1, 4)
        out.append({"t": i / fps, "cam": np.zeros(2), "boxes": boxes, "why": [""] * len(boxes),
                    "colors": [None] * len(boxes), "lines": np.zeros((0, 4)), "size": size})
    return out


def test_someone_standing_still_for_long_is_a_bystander():
    def people(i):
        x = 100 + 15 * i                       # a runner crossing the frame
        return [(600, 400, 630, 480),          # stands on one spot the whole time
                (x, 300, x + 30, 380)]
    steps = _steps(people, n=100)
    still = players.stillness(steps)
    mid = still[50]
    assert mid[0] >= players.STILL_SHARE
    assert mid[1] < 0.3


def test_no_more_than_seven_a_side():
    rng = np.random.default_rng(1)
    white = [220, 128, 128]
    red = [120, 170, 150]

    def at(i):
        # 9 white and 7 red people, each running back and forth in their own lane (a brisk walk
        # to a jog), in two staggered rows so the lanes are far enough apart to follow everyone
        # (and nobody stands in a sideline row)
        dx = 70 * np.sin(0.8 * i)
        return [(40 + 140 * (k % 8) + dx, 250 + 150 * (k // 8) + 60 * (k % 2),
                 70 + 140 * (k % 8) + dx, 310 + 150 * (k // 8) + 60 * (k % 2)) for k in range(16)]
    steps = _steps(at, n=40)
    for st in steps:
        st["colors"] = [np.array(white if k < 9 else red) + rng.normal(0, 3, 3) for k in range(16)]
    r = players.summarize(steps, duration=20.0)
    for s in r["samples"]:
        for team in "AB":
            assert sum(1 for p in s["people"] if p["on_field"] and p["team"] == team) <= 7
    assert max(v for v in r["counts"]["extra"] if v is not None) == 2
    # the count before the cap (of players in motion) goes over 7: a hint that play might be stopped
    white_team = max("AB", key=lambda k: max(v for v in r["counts"][k + "_all"] if v is not None))
    assert max(v for v in r["counts"][white_team + "_all"] if v is not None) == 9
    assert 1 in r["counts"]["crowd"]
    a = players.accuracy(r["counts"], [])
    assert a["crowd_seconds"] > 0 and a["crowd_outside"] == 100   # no points: every flagged second is outside


def test_sideline_row_is_not_on_the_field():
    rng = np.random.default_rng(2)
    white, red = [220, 128, 128], [120, 170, 150]

    def at(i):
        # 7 white and 7 red players scattered over the field, running about, and a row of 6 white
        # shirts along the sideline, shuffling about (so not "standing still")
        play = [(100 + 160 * (k % 7) + 60 * np.sin(0.7 * i + k), 300 + 90 * (k // 7) + 45 * (k % 3) + 30 * np.cos(0.5 * i + k),
                 0, 0) for k in range(14)]
        play = [(x, y, x + 30, y + 60) for x, y, _, _ in play]
        bench = [(150 + 90 * k + 30 * np.sin(0.6 * i + k), 600, 180 + 90 * k + 30 * np.sin(0.6 * i + k), 660)
                 for k in range(6)]
        return play + bench
    steps = _steps(at, n=60)
    for st in steps:
        st["colors"] = [np.array(white if k < 7 or k >= 14 else red) + rng.normal(0, 3, 3) for k in range(20)]
    r = players.summarize(steps, duration=30.0)
    mid = r["samples"][30]["people"]
    bench = [p for p in mid if p["box"][1] > 580]
    assert len(bench) == 6 and all(p["why"] == "sideline" and not p["on_field"] for p in bench)
    assert not any(p["why"] == "sideline" for p in mid if p["box"][1] < 580)


def test_crowd_changes():
    people = [14.0] * 30 + [26.0] * 30
    counts = {"people": people, "extra": [0.0] * 60}
    ch = players.crowd_changes(counts)
    assert [c["kind"] for c in ch] == ["influx"] and abs(ch[0]["t"] - 30) <= 3


def test_nobody_running_is_a_hint():
    fastest = [1.5] * 20 + [0.3] * 10 + [1.4] * 20       # a lineup in the middle
    counts = {"people": [16.0] * 50, "extra": [0.0] * 50, "fastest": fastest}
    calm = [c for c in players.crowd_changes(counts) if c["kind"] == "nobody running"]
    assert len(calm) == 1 and 18 <= calm[0]["t"] <= 22 and calm[0]["change"] >= 6


def test_speed_is_in_body_heights_per_second():
    def at(i):
        x = 100 + 40 * i                                  # 40 px per sample at 2 fps = 80 px/s
        return [(x, 300, x + 40, 380)]                    # 80 px tall: 1 body height per second
    steps = _steps(at, n=10)
    v = players.speeds(steps, [[0]] * 10)
    assert abs(v[5][0] - 1.0) < 0.05


def test_motion_state_per_player():
    big, small = [0, 0, 40, 100], [0, 0, 8, 20]
    assert players.motion_state({"speed": 1.4, "box": big}, 30) == "moving"
    assert players.motion_state({"speed": 0.2, "box": big}, 30) == "still"
    assert players.motion_state({"speed": 1.4, "box": small}, 30) is None     # too small to measure
    assert players.motion_state({"speed": None, "box": big}, 30) is None      # not followed long enough


def test_counts_moving_and_not_per_team():
    rng = np.random.default_rng(2)

    def at(i):
        # white: 3 runners crossing the frame; red: 3 standing almost still (small sway)
        run = [(100 + 40 * i + 80 * k, 200 + 120 * k, 140 + 40 * i + 80 * k, 300 + 120 * k) for k in range(3)]
        stand = [(700 + 120 * k + 2 * np.sin(i), 200, 740 + 120 * k + 2 * np.sin(i), 300) for k in range(3)]
        return run + stand
    steps = _steps(at, n=16)
    for st in steps:
        st["colors"] = [np.array([220, 128, 128] if k < 3 else [120, 170, 150]) + rng.normal(0, 3, 3)
                        for k in range(6)]
    r = players.summarize(steps, duration=8.0)
    c = r["counts"]
    white = "A" if r["teams"]["A"][1] > 150 else "B"          # white has high green too; red doesn't
    red = "B" if white == "A" else "A"
    mid = 4
    assert c[f"{white}_moving"][mid] == 3 and c[f"{white}_still"][mid] == 0
    assert c[f"{red}_still"][mid] == 3 and c[f"{red}_moving"][mid] == 0
    frame = np.zeros((720, 1280, 3), np.uint8)
    assert players.draw(frame, r["samples"][8], r["teams"]).shape == frame.shape


def test_ratings_team_motion_and_far_speed():
    rng = np.random.default_rng(3)

    def at(i):
        # white: 3 far runners (30 px tall); red: 3 near players (100 px) standing still
        run = [(100 + 20 * i + 80 * k, 200 + 60 * k, 112 + 20 * i + 80 * k, 230 + 60 * k) for k in range(3)]
        stand = [(700 + 120 * k + 2 * np.sin(i), 300, 740 + 120 * k + 2 * np.sin(i), 400) for k in range(3)]
        return run + stand
    steps = _steps(at, n=16)
    for st in steps:
        st["colors"] = [np.array([220, 128, 128] if k < 3 else [120, 170, 150]) + rng.normal(0, 3, 3)
                        for k in range(6)]
    r = players.summarize(steps, duration=8.0)
    c = r["counts"]
    white = "A" if r["teams"]["A"][1] > 150 else "B"
    red = "B" if white == "A" else "A"
    assert c[f"{white}_motion"][4] == 1.0
    assert c[f"{red}_motion"][4] == 0.0
    assert c["far_speed_5s"][4] > players.FAR_ACTIVE      # the far runners, not the still near players
    m = players.ratings_at(r, 2, 6)
    assert m["far_label"] == "play on" and m[f"{red}_motion"] == 0.0


def test_accuracy_against_points():
    # play on 10-30 s (fast), calm elsewhere; one point 10-30 s
    far = [1.5 if 10 <= t < 30 else 0.2 for t in range(40)]
    far[20] = 0.3          # one wrong second inside the point
    far[35] = None         # one unmeasured second outside
    a = players.accuracy({"far_speed_5s": far}, [(10, 30)])
    assert a["points"] == 1
    assert a["in_points_seconds"] == 13 and a["in_points_right"] == round(100 * 12 / 13)   # 14..26 (edges left out)
    assert a["outside_right"] == 100 and a["unmeasured"] > 0


def test_only_players_in_motion_count_towards_over_seven():
    rng = np.random.default_rng(4)

    def at(i):
        # 9 white people standing at the field's edge (a sideline) and 3 red running
        stand = [(40 + 75 * k + np.sin(i), 300, 70 + 75 * k + np.sin(i), 360) for k in range(9)]
        run = [(800 + 60 * np.sin(0.8 * i) + 80 * k, 400, 830 + 60 * np.sin(0.8 * i) + 80 * k, 460) for k in range(3)]
        return stand + run
    steps = _steps(at, n=40)
    for st in steps:
        st["colors"] = [np.array([220, 128, 128] if k < 9 else [120, 170, 150]) + rng.normal(0, 3, 3) for k in range(12)]
    r = players.summarize(steps, duration=20.0)
    c = r["counts"]
    assert max(v for k in ("A_all", "B_all") for v in c[k] if v is not None) <= 3
    assert 1 not in c["crowd"]
