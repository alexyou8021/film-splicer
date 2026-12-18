import cv2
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
        # 9 white and 7 red people, each running back and forth in their own lane
        dx = 30 * np.sin(0.8 * i)
        return [(40 + 75 * k + dx, 300 + 20 * k % 200, 70 + 75 * k + dx, 360 + 20 * k % 200) for k in range(16)]
    steps = _steps(at, n=40)
    for st in steps:
        st["colors"] = [np.array(white if k < 9 else red) + rng.normal(0, 3, 3) for k in range(16)]
    r = players.summarize(steps, duration=20.0)
    for s in r["samples"]:
        for team in "AB":
            assert sum(1 for p in s["people"] if p["on_field"] and p["team"] == team) <= 7
    assert max(v for v in r["counts"]["extra"] if v is not None) == 2


def test_speed_is_in_body_heights_per_second():
    def at(i):
        x = 100 + 40 * i                                  # 40 px per sample at 2 fps = 80 px/s
        return [(x, 300, x + 40, 380)]                    # 80 px tall: 1 body height per second
    steps = _steps(at, n=10)
    v = players.speeds(steps, [[0]] * 10)
    assert abs(v[5][0] - 1.0) < 0.05


def test_sideways_velocity_has_a_sign():
    def at(i):
        x = 600 - 40 * i                                  # running left at 1 body height/s
        return [(x, 300, x + 40, 380)]
    v = players.motion(_steps(at, n=10), [[0]] * 10)
    assert abs(v[5][0, 1] + 1.0) < 0.05 and abs(v[5][0, 0] - 1.0) < 0.05


def test_cut_detection():
    a = np.zeros((180, 320), np.uint8)
    a[:60] = 200                                           # sky
    a[60:] = 90                                            # grass
    for x in range(0, 320, 64):
        a[40:70, x:x + 20] = 40                            # trees on the horizon
    panned = np.roll(a, 20, axis=1)
    other = np.full_like(a, 90)
    other[120:] = 220                                      # somewhere else entirely
    assert not players.is_cut(a, panned)
    assert players.is_cut(a, other)


def test_summary_has_flow():
    def at(i):
        dx = 30 * np.sin(0.8 * i)
        return [(100 + 80 * k + dx, 300, 130 + 80 * k + dx, 360) for k in range(8)]
    r = players.summarize(_steps(at, n=60), duration=30.0)
    assert set(r["flow"]["signals"]) >= {"pace", "crowd", "heading"}
    assert len(r["flow"]["strength"]) == 30
