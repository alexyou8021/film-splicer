import numpy as np

from filmtool.points import detect_points, evaluate, parse_time


def synthetic_signal(rng, segments, n):
    x = rng.normal(0.2, 0.05, n)
    for s, e in segments:
        x[s:e] = rng.normal(1.0, 0.15, e - s)
    return x


def test_detects_points_and_ignores_short_lulls():
    rng = np.random.default_rng(0)
    truth = [(20, 80), (120, 200), (240, 300)]
    x = synthetic_signal(rng, truth, 340)
    x[150:158] = 0.2  # 8 s stoppage inside the second point
    det = detect_points(x)
    r = evaluate(det, truth, tol=5)
    assert r["recall"] == 1.0 and r["precision"] == 1.0


def test_drops_blips_shorter_than_min_point():
    rng = np.random.default_rng(1)
    x = synthetic_signal(rng, [(50, 56), (100, 170)], 220)
    det = detect_points(x, min_point=15)
    assert len(det) == 1 and abs(det[0][0] - 100) <= 4


def test_flat_signal_has_no_points():
    assert detect_points(np.ones(100)) == []
    assert detect_points([]) == []


def test_evaluate_counts_misses():
    r = evaluate([(0, 50)], [(0, 50), (100, 150)], tol=5)
    assert r["recall"] == 0.5 and r["precision"] == 1.0


def test_parse_time():
    assert parse_time("75") == 75
    assert parse_time("1:15") == 75
    assert parse_time("1:00:05") == 3605
