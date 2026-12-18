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
