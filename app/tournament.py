"""乒乓球小组赛免打核查的核心纯逻辑。

规则（与任务说明一致）：

* 最多 6 名球员，单循环：每对球员恰好一场，最多 15 场。
* 排名：先按总胜场降序；总胜场相同的球员，比较他们在“同胜场集团”
  内部相互比赛的胜场（相互战绩小循环）；仍相同则按赛前种子顺序
  （seed 小者靠前）。
* 免打核查针对目标场 M=(A,B)：固定所有“已赛”场次的赛果，其余所有
  非目标场次（未赛 / 免打 / 待补赛）各自按两种胜负自由取值，枚举全部
  组合。若存在某一组“其余场赛果”，使 M 换一个赢家后前两名人选集合
  发生变化，则返回该组赛果与两份名单（swing=True）。
* 只有枚举全部组合都不改变晋级人选时，M 才满足“无论其余场怎么打都不
  影响出线”，才允许登记免打。
* 免打场本身在推算中同样按 A 胜 / B 胜两种情形参与。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from itertools import product
from typing import Any, Iterable, Sequence

# 场次状态
STATUS_UNPLAYED = "unplayed"   # 未赛
STATUS_PLAYED = "played"        # 已赛（有录入/更正后的胜方）
STATUS_SKIPPED = "skipped"      # 已登记免打
STATUS_REPLAY = "replay"        # 待补赛（免打被更正结果触发撤销）

UNDecided_STATUSES = {STATUS_UNPLAYED, STATUS_SKIPPED, STATUS_REPLAY}
ALL_STATUSES = {
    STATUS_UNPLAYED,
    STATUS_PLAYED,
    STATUS_SKIPPED,
    STATUS_REPLAY,
}

MAX_PLAYERS = 6
MIN_PLAYERS = 2


@dataclass(frozen=True)
class Player:
    id: int
    name: str
    seed: int


@dataclass(frozen=True)
class Match:
    id: int
    group_id: int
    a_id: int  # 规范存储：a_id < b_id（按球员 id）
    b_id: int
    status: str = STATUS_UNPLAYED
    winner_id: int | None = None


@dataclass
class StandingEntry:
    rank: int
    player_id: int
    name: str
    seed: int
    wins: int
    h2h_wins: int  # 同总胜场集团内的相互胜场

    def to_dict(self) -> dict[str, Any]:
        return {
            "rank": self.rank,
            "player_id": self.player_id,
            "name": self.name,
            "seed": self.seed,
            "wins": self.wins,
            "h2h_wins": self.h2h_wins,
        }


def canonical_pair(x: int, y: int) -> tuple[int, int]:
    """把一对球员 id 规范化为 (小, 大)。"""
    return (x, y) if x < y else (y, x)


def rank_players(
    players: Sequence[Player],
    matches: Sequence[Match],
    outcomes: dict[int, int],
    top_n: int = 2,
) -> list[StandingEntry]:
    """按给定的完整赛果赋值计算排名。

    outcomes: match_id -> 该场胜方 player_id，必须覆盖全部场次。
    排名键：(-总胜场, -同胜场集团内相互胜场, 赛前种子, player_id)。
    """
    player_ids = [p.id for p in players]
    by_id = {p.id: p for p in players}
    wins = {pid: 0 for pid in player_ids}

    for m in matches:
        if m.id not in outcomes:
            raise KeyError(f"match {m.id} 缺少赛果赋值")
        winner = outcomes[m.id]
        if winner not in (m.a_id, m.b_id):
            raise ValueError(
                f"match {m.id} 的胜方 {winner} 不是参赛球员 {m.a_id}/{m.b_id}"
            )
        wins[winner] += 1

    # 同总胜场集团内部的相互胜场数。
    h2h = {pid: 0 for pid in player_ids}
    for m in matches:
        winner = outcomes[m.id]
        loser = m.b_id if winner == m.a_id else m.a_id
        if wins[winner] == wins[loser]:
            h2h[winner] += 1

    ordered = sorted(
        players,
        key=lambda p: (-wins[p.id], -h2h[p.id], p.seed, p.id),
    )
    return [
        StandingEntry(
            rank=i + 1,
            player_id=p.id,
            name=p.name,
            seed=p.seed,
            wins=wins[p.id],
            h2h_wins=h2h[p.id],
        )
        for i, p in enumerate(ordered)
    ]


def qualifier_ids(entries: Sequence[StandingEntry], top_n: int = 2) -> list[int]:
    return [e.player_id for e in entries[:top_n]]


def _player_map(players: Sequence[Player]) -> dict[int, Player]:
    return {p.id: p for p in players}


def _result_brief(
    m: Match,
    winner_id: int,
    pmap: dict[int, Player],
) -> dict[str, Any]:
    return {
        "match_id": m.id,
        "player_a_id": m.a_id,
        "player_a_name": pmap[m.a_id].name,
        "player_b_id": m.b_id,
        "player_b_name": pmap[m.b_id].name,
        "winner_id": winner_id,
        "winner_name": pmap[winner_id].name,
    }


@dataclass
class CheckResult:
    target_match_id: int
    swing: bool
    other_assignment_count: int
    rankings_a_wins: list[StandingEntry] = field(default_factory=list)
    rankings_b_wins: list[StandingEntry] = field(default_factory=list)
    witness_other_results: list[dict[str, Any]] | None = None
    witness_assignment_index: int | None = None
    order_only_swap: bool = False

    def qualifier_list(self, side: str) -> list[dict[str, Any]]:
        entries = self.rankings_a_wins if side == "a" else self.rankings_b_wins
        return [e.to_dict() for e in entries[:2]]

    def to_dict(self, players: Sequence[Player], target: Match) -> dict[str, Any]:
        pmap = _player_map(players)
        ta = pmap[target.a_id]
        tb = pmap[target.b_id]
        qa = self.qualifier_list("a")
        qb = self.qualifier_list("b")
        set_a = {e["player_id"] for e in qa}
        set_b = {e["player_id"] for e in qb}
        return {
            "target_match": {
                "match_id": target.id,
                "player_a": {"player_id": ta.id, "name": ta.name, "seed": ta.seed},
                "player_b": {"player_id": tb.id, "name": tb.name, "seed": tb.seed},
                "status": target.status,
                "recorded_winner_id": target.winner_id,
            },
            "swing": self.swing,
            "order_only_swap": self.order_only_swap,
            "skip_eligible": not self.swing,
            "other_assignment_count": self.other_assignment_count,
            "evaluated_rankings": self.other_assignment_count * 2,
            "rule": (
                "固定所有已赛场次；其余未决定场次逐场枚举两种胜负。"
                "只要存在一组其余场赛果使目标场换赢家后前两人名单集合改变，"
                "即为可左右出线，禁止免打；全部组合均不变才允许免打。"
            ),
            "witness": (
                None
                if self.witness_other_results is None
                else {
                    "assignment_index": self.witness_assignment_index,
                    "other_results": self.witness_other_results,
                    "qualifiers_if_a_wins": qa,
                    "qualifiers_if_b_wins": qb,
                    "ranking_if_a_wins": [e.to_dict() for e in self.rankings_a_wins],
                    "ranking_if_b_wins": [e.to_dict() for e in self.rankings_b_wins],
                }
            ),
            # 便于直接读取的两份名单（安全时为基准枚举下的结果）。
            "qualifiers_if_a_wins": qa,
            "qualifiers_if_b_wins": qb,
            "ranking_if_a_wins": [e.to_dict() for e in self.rankings_a_wins],
            "ranking_if_b_wins": [e.to_dict() for e in self.rankings_b_wins],
        }


def check_match(
    target: Match,
    players: Sequence[Player],
    matches: Sequence[Match],
) -> CheckResult:
    """对目标场做全枚举免打核查。

    已赛场次（status=played 且有 winner_id）的赛果固定；目标场本身作为
    变量，分别假设 a 胜 / b 胜；其余所有场次（含其它免打场）逐场二值枚举。
    """
    pmap = _player_map(players)

    # 固定赛果：所有已赛且有胜方的场次。
    fixed: dict[int, int] = {}
    for m in matches:
        if m.status == STATUS_PLAYED and m.winner_id is not None:
            fixed[m.id] = m.winner_id

    others = [m for m in matches if m.id != target.id]
    free = [m for m in others if m.id not in fixed]
    # 枚举顺序按 match id 稳定排列。
    free.sort(key=lambda m: m.id)

    n_assign = 1 << len(free)
    canonical_a: list[StandingEntry] | None = None
    canonical_b: list[StandingEntry] | None = None

    for idx, bits in enumerate(product((0, 1), repeat=len(free))):
        base: dict[int, int] = dict(fixed)
        for m, bit in zip(free, bits):
            # bit=0 -> a（规范中的较小 id 一方）胜；bit=1 -> b 胜。
            base[m.id] = m.a_id if bit == 0 else m.b_id

        outcomes_a = dict(base)
        outcomes_a[target.id] = target.a_id
        outcomes_b = dict(base)
        outcomes_b[target.id] = target.b_id

        entries_a = rank_players(players, matches, outcomes_a)
        entries_b = rank_players(players, matches, outcomes_b)

        if idx == 0:
            canonical_a, canonical_b = entries_a, entries_b

        qual_a = qualifier_ids(entries_a)
        qual_b = qualifier_ids(entries_b)
        if set(qual_a) != set(qual_b):
            witness_results = [
                _result_brief(m, base[m.id], pmap) for m in others
            ]
            return CheckResult(
                target_match_id=target.id,
                swing=True,
                other_assignment_count=n_assign,
                rankings_a_wins=entries_a,
                rankings_b_wins=entries_b,
                witness_other_results=witness_results,
                witness_assignment_index=idx,
            )

    # 全部组合都不改变前两人集合。
    order_only = (
        canonical_a is not None
        and canonical_b is not None
        and qualifier_ids(canonical_a) != qualifier_ids(canonical_b)
    )
    return CheckResult(
        target_match_id=target.id,
        swing=False,
        other_assignment_count=n_assign,
        rankings_a_wins=canonical_a or [],
        rankings_b_wins=canonical_b or [],
        order_only_swap=bool(order_only),
    )


def build_round_robin_pairs(player_ids: Sequence[int]) -> list[tuple[int, int]]:
    """生成单循环全部无序对阵（规范化为小 id 在前）。"""
    pairs: list[tuple[int, int]] = []
    for i in range(len(player_ids)):
        for j in range(i + 1, len(player_ids)):
            pairs.append(canonical_pair(player_ids[i], player_ids[j]))
    return pairs


def summarize_played_wins(
    players: Sequence[Player], matches: Sequence[Match]
) -> list[dict[str, Any]]:
    """仅按已赛场次统计当前胜场（用于小组概况，不做未赛场假设）。"""
    wins = {p.id: 0 for p in players}
    played = {p.id: 0 for p in players}
    for m in matches:
        if m.status == STATUS_PLAYED and m.winner_id is not None:
            played[m.a_id] += 1
            played[m.b_id] += 1
            wins[m.winner_id] += 1
    pmap = _player_map(players)
    return [
        {
            "player_id": p.id,
            "name": p.name,
            "seed": p.seed,
            "played": played[p.id],
            "wins": wins[p.id],
        }
        for p in sorted(players, key=lambda p: (p.seed, p.id))
    ]
