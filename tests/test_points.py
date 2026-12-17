import numpy as np

from filmtool.points import detect_points


def _score(spans, n, quiet=0.02, busy=0.6):
    x = np.full(n, quiet)
    for a, b in spans:
        x[a:b] = busy
    return x


def test_lone_burst_before_lineup_is_not_the_start():
    # camera moved at 40-46, lineup quiet 46-58, pull at 58, play to 110, then a lull
    x = _score([(40, 46), (58, 110)], 160)
    pts = detect_points(x).points
    assert len(pts) == 1
    assert abs(pts[0][0] - 58) <= 2 and abs(pts[0][1] - 110) <= 2


def test_short_lull_inside_a_point_is_kept():
    # a 5 s stall (foul) mid-point stays inside the point
    x = _score([(30, 70), (75, 120)], 170)
    pts = detect_points(x).points
    assert len(pts) == 1 and pts[0][0] <= 32 and pts[0][1] >= 118


def test_point_cut_off_by_video_end_keeps_its_end():
    # play starts at 60 and is still going when the video ends at 70
    x = _score([(0, 3), (60, 70)], 70)
    x[64:] = 0.3  # the camera settles, play continues
    pts = detect_points(x).points
    assert pts and pts[-1][1] == 70 and abs(pts[-1][0] - 60) <= 2


def test_play_already_going_at_video_start():
    x = _score([(0, 35), (80, 130)], 170)
    pts = detect_points(x).points
    assert pts[0][0] == 0
