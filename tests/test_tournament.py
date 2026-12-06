"""核心排名与核查算法的纯单元测试。"""

from app import services
from app.tournament import (
    Match,
    Player,
    build_round_robin_pairs,
    check_match,
    rank_players,
)


def _players(spec):
    """spec: [(id, name, seed), ...]"""
    return [Player(id=i, name=n, seed=s) for i, n, s in spec]


def _matches(n):
    pairs = build_round_robin_pairs(list(range(1, n + 1)))
    return [
        Match(id=k + 1, group_id=1, a_id=a, b_id=b, status="played")
        for k, (a, b) in enumerate(pairs)
    ]


def _outcomes(matches, winner_map):
    return {m.id: winner_map[(m.a_id, m.b_id)] for m in matches}


def _demo_matches():
    """按精选演示数据构造核心对象（(2,3)/(5,6) 未赛）。"""
    players = [
        Player(id=i + 1, name=n, seed=s)
        for i, (n, s) in enumerate(services.DEMO_PLAYERS)
    ]
    pairs = build_round_robin_pairs(list(range(1, 7)))
    matches = []
    for k, (a, b) in enumerate(pairs):
        if (a, b) in services.DEMO_RESULTS:
            matches.append(
                Match(
                    id=k + 1, group_id=1, a_id=a, b_id=b,
                    status="played",
                    winner_id=services.DEMO_RESULTS[(a, b)],
                )
            )
        else:
            matches.append(
                Match(id=k + 1, group_id=1, a_id=a, b_id=b, status="unplayed")
            )
    return players, matches


def test_round_robin_pair_count_and_canonical_order():
    for n, expected in [(2, 1), (3, 3), (4, 6), (5, 10), (6, 15)]:
        pairs = build_round_robin_pairs(list(range(1, n + 1)))
        assert len(pairs) == expected
        assert all(a < b for a, b in pairs)
        assert len(set(pairs)) == expected


def test_ranking_by_total_wins():
    players = _players([(1, "A", 1), (2, "B", 2), (3, "C", 3)])
    matches = _matches(3)
    outcomes = _outcomes(matches, {(1, 2): 1, (1, 3): 1, (2, 3): 2})
    entries = rank_players(players, matches, outcomes)
    assert [e.player_id for e in entries] == [1, 2, 3]
    assert [e.wins for e in entries] == [2, 1, 0]


def test_three_way_cycle_falls_back_to_seed():
    # 三人循环相克，每人总胜场 1、同集团相互胜场也都是 1 -> 按种子
    players = _players([(1, "Seed1", 1), (2, "Seed2", 2), (3, "Seed3", 3)])
    matches = _matches(3)
    outcomes = _outcomes(matches, {(1, 2): 2, (2, 3): 3, (1, 3): 1})
    entries = rank_players(players, matches, outcomes)
    assert all(e.wins == 1 for e in entries)
    assert all(e.h2h_wins == 1 for e in entries)
    assert [e.player_id for e in entries] == [1, 2, 3]


def test_h2h_breaks_tie_before_seed():
    # P1(种子4) 与 P2(种子1) 总胜场同为 2，且 P2 直接击败 P1：
    # 相互胜场优先于种子，P2 必须排在 P1 前面。
    players = _players([(1, "P1", 4), (2, "P2", 1), (3, "P3", 2), (4, "P4", 3)])
    matches = _matches(4)
    outcomes = _outcomes(
        matches,
        {
            (1, 2): 2,
            (1, 3): 1,
            (1, 4): 1,
            (2, 3): 2,
            (2, 4): 4,
            (3, 4): 3,
        },
    )
    entries = rank_players(players, matches, outcomes)
    by_id = {e.player_id: e for e in entries}
    assert by_id[1].wins == 2 and by_id[2].wins == 2
    assert by_id[2].h2h_wins == 1
    assert by_id[1].h2h_wins == 0
    assert entries[0].player_id == 2
    assert entries[1].player_id == 1


def test_check_sharp_swing_with_all_others_fixed():
    # P3 固定击败 P1、P2（两胜稳出线）；目标场 (1,2) 的胜者拿走另一个名额。
    players = _players([(1, "A", 1), (2, "B", 2), (3, "C", 3)])
    matches = [
        Match(id=1, group_id=1, a_id=1, b_id=2, status="unplayed"),
        Match(id=2, group_id=1, a_id=1, b_id=3, status="played", winner_id=3),
        Match(id=3, group_id=1, a_id=2, b_id=3, status="played", winner_id=3),
    ]
    result = check_match(matches[0], players, matches)
    assert result.other_assignment_count == 1
    assert result.swing is True
    assert [e["player_id"] for e in result.qualifier_list("a")] == [3, 1]
    assert [e["player_id"] for e in result.qualifier_list("b")] == [3, 2]
    assert len(result.witness_other_results) == 2


def test_demo_skip_candidate_is_robust_safe():
    players, matches = _demo_matches()
    target = next(m for m in matches if (m.a_id, m.b_id) == (5, 6))
    result = check_match(target, players, matches)
    assert result.swing is False
    # 另一个未赛场 (2,3) 作为自由变量被枚举 -> 2 组其余场赋值
    assert result.other_assignment_count == 2


def test_demo_headline_is_swing_with_expected_two_lists():
    players, matches = _demo_matches()
    target = next(m for m in matches if (m.a_id, m.b_id) == (2, 3))
    result = check_match(target, players, matches)
    assert result.swing is True
    d = result.to_dict(players, target)
    assert [e["player_id"] for e in d["qualifiers_if_a_wins"]] == [1, 2]
    assert [e["player_id"] for e in d["qualifiers_if_b_wins"]] == [1, 3]
    assert d["witness"] is not None
    assert len(d["witness"]["other_results"]) == 14
    # 见证组里包含对自由场 (5,6) 的具体赋值
    free_result = [
        r for r in d["witness"]["other_results"] if (r["player_a_id"], r["player_b_id"]) == (5, 6)
    ][0]
    assert free_result["winner_id"] in (5, 6)
