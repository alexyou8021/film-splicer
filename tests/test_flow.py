import numpy as np

from filmtool import flow


def _sig(n=80, seed=0, **parts):
    """Steady play: every signal wobbles around its level, like real per-second numbers."""
    rng = np.random.default_rng(seed)
    base = {k: (1.0 + 0.3 * rng.standard_normal(n)).tolist() for k in flow.SIGNALS}
    for k, level in parts.items():
        base[k] = (np.array(level) + 0.3 * rng.standard_normal(n)).tolist()
    return base


def test_finds_a_change_in_pace():
    r = flow.shifts(_sig(pace=[1.8] * 40 + [0.3] * 40))
    found = [s for s in r["shifts"] if s["kind"] == "flow"]
    assert len(found) == 1 and abs(found[0]["t"] - 40) <= 2
    assert found[0]["changed"]["pace"] < 0
    assert flow.describe(found[0]).startswith("slower")


def test_steady_play_has_no_clear_shifts():
    r = flow.shifts(_sig(n=120, seed=3))
    assert len([s for s in r["shifts"] if s["kind"] == "flow"]) <= 2   # wobble only; nothing stands out much


def test_play_changing_direction():
    r = flow.shifts(_sig(n=90, heading=[1.0] * 30 + [-1.0] * 30 + [1.0] * 30,
                         pan=[0.5] * 30 + [-0.5] * 30 + [0.5] * 30))
    ts = [s["t"] for s in r["shifts"] if s["kind"] == "flow"]
    assert any(abs(t - 30) <= 2 for t in ts) and any(abs(t - 60) <= 2 for t in ts)


def test_no_comparing_across_a_cut():
    r = flow.shifts(_sig(crowd=[10.0] * 40 + [25.0] * 40), cuts=[40.0])
    assert (40, "cut") in [(s["t"], s["kind"]) for s in r["shifts"]]
    assert not any(s["kind"] == "flow" and abs(s["t"] - 40) <= 3 for s in r["shifts"])
