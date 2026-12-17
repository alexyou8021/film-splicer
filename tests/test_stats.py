from filmtool.stats import annotate_points, compute_stats, filter_events

POINTS = [
    {"id": 1, "start": 0, "end": 60, "line": "O"},
    {"id": 2, "start": 100, "end": 160, "line": None},  # inferred D (we scored point 1)
    {"id": 3, "start": 200, "end": 260, "line": None},  # inferred D (we scored point 2)
]
EVENTS = [
    {"t": 20, "type": "throwaway", "team": "us", "player": "4", "player2": None},
    {"t": 30, "type": "block", "team": "us", "player": "9", "player2": None},
    {"t": 50, "type": "goal", "team": "us", "player": "7", "player2": "12"},
    {"t": 140, "type": "goal", "team": "us", "player": "12", "player2": "4"},
    {"t": 230, "type": "drop", "team": "us", "player": "7", "player2": "4"},
    {"t": 250, "type": "goal", "team": "them", "player": None, "player2": None},
]


def test_annotate_infers_lines_and_outcomes():
    pts = annotate_points(POINTS, EVENTS)
    assert [p["effective_line"] for p in pts] == ["O", "D", "D"]
    assert [p["outcome"] for p in pts] == ["hold", "break", "held"]
    assert (pts[-1]["score_us"], pts[-1]["score_them"]) == (2, 1)


def test_team_and_player_stats():
    s = compute_stats(POINTS, EVENTS)
    t = s["team"]
    assert t["holds"] == 1 and t["o_points"] == 1
    assert t["breaks"] == 1 and t["d_points"] == 2
    assert t["turnovers_us"] == 2 and t["blocks_us"] == 1
    p = {r["player"]: r for r in s["players"]}
    assert p["7"]["goals"] == 1 and p["7"]["drops"] == 1 and p["7"]["plus_minus"] == 0
    assert p["12"]["goals"] == 1 and p["12"]["assists"] == 1
    assert p["4"]["assists"] == 1 and p["4"]["throwaways"] == 1


def test_filter_events():
    assert len(filter_events(EVENTS, type_="turnover")) == 2
    assert len(filter_events(EVENTS, player="4")) == 3  # throwaway, assist, thrower on drop
    assert len(filter_events(EVENTS, type_="goal", team="them")) == 1


def test_untagged_points_do_not_count_toward_percentages():
    pts = POINTS + [{"id": 4, "start": 300, "end": 360, "line": None},
                    {"id": 5, "start": 400, "end": 460, "line": None}]
    s = compute_stats(pts, EVENTS)
    ann = s["points"]
    assert ann[3]["effective_line"] == "O"   # they scored point 3, so we receive
    assert ann[4]["effective_line"] is None  # point 4 has no goal tagged: unknown
    assert s["team"]["o_points"] == 1 and s["team"]["d_points"] == 2
