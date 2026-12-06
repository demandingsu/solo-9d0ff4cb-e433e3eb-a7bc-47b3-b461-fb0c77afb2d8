"""业务服务：建组、排名核查、免打登记、赛果录入/更正与待补赛联动。"""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from typing import Any, Iterator, Sequence

from . import db
from .tournament import (
    MAX_PLAYERS,
    MIN_PLAYERS,
    CheckResult,
    Match as CoreMatch,
    Player as CorePlayer,
    STATUS_PLAYED,
    STATUS_REPLAY,
    STATUS_SKIPPED,
    STATUS_UNPLAYED,
    build_round_robin_pairs,
    check_match,
    rank_players,
    summarize_played_wins,
)


class BusinessError(Exception):
    def __init__(self, code: str, message: str, status_code: int = 409, payload: dict | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code
        self.payload = payload or {}


# 单批录分允许的最大场次数（6 人单循环至多 15 场）。
BATCH_MAX_ITEMS = 15


@contextmanager
def write_transaction(conn) -> Iterator[None]:
    """以 BEGIN IMMEDIATE 开启写事务。

    立即获取 RESERVED 锁，使同组（乃至全库）的多笔录分在写入层串行化：
    后提交者拿到锁时，前一笔的赛果与待补赛联动已经提交，重查必然基于
    “当时已生效的赛果 + 本次改动”。任何异常都整体回滚，保证一笔批处理
    的赛果、场次状态变更与审计记录同生共死。
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def _as_business_error(exc: sqlite3.Error) -> BusinessError:
    """把底层 SQLite 写入失败翻译为业务错误（调用方随后回滚整批）。"""
    return BusinessError(
        "DB_WRITE_FAILED",
        f"数据库写入失败，整批赛果已退回：{exc}",
        status_code=500,
    )


# ---------------------------------------------------------------------------
# 演示数据集（ curated ，剧情见 README）
# ---------------------------------------------------------------------------

DEMO_GROUP_NAME = "2026 乒乓球小组赛 · A 组（演示）"
DEMO_PLAYERS: list[tuple[str, int]] = [
    ("林致远", 1),
    ("陈骁", 2),
    ("王磊", 3),
    ("赵琪", 4),
    ("孙悦", 5),
    ("周航", 6),
]

# 已赛结果，键为规范对阵 (seed 小者, seed 大者)，值为胜方 seed。
# (2,3) 与 (5,6) 故意留空：前者是“可左右出线”的核查焦点，
# 后者是“无论其余场怎么打都不影响出线”的免打候选。
DEMO_RESULTS: dict[tuple[int, int], int] = {
    (1, 2): 2,   # 剧情更正场：初始记陈骁(seed2)胜，稍后更正为林致远(seed1)胜
    (1, 3): 1,
    (1, 4): 4,
    (1, 5): 1,
    (1, 6): 1,
    (2, 4): 2,
    (2, 5): 5,
    (2, 6): 6,
    (3, 4): 4,
    (3, 5): 3,
    (3, 6): 3,
    (4, 5): 5,
    (4, 6): 6,
}

# 展示用局分（胜方局数在前的语义按 canonical a/b 存）。
DEMO_SCORES: dict[tuple[int, int], tuple[int, int]] = {
    (1, 2): (1, 3),
    (1, 3): (3, 2),
    (1, 4): (2, 3),
    (1, 5): (3, 0),
    (1, 6): (3, 1),
    (2, 4): (3, 1),
    (2, 5): (2, 3),
    (2, 6): (1, 3),
    (3, 4): (2, 3),
    (3, 5): (3, 2),
    (3, 6): (3, 0),
    (4, 5): (1, 3),
    (4, 6): (2, 3),
}


# ---------------------------------------------------------------------------
# 基础查询与转换
# ---------------------------------------------------------------------------

def list_groups(conn) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT g.*, "
        "(SELECT COUNT(*) FROM players p WHERE p.group_id=g.id) AS player_count, "
        "(SELECT COUNT(*) FROM matches m WHERE m.group_id=g.id) AS match_count, "
        "(SELECT COUNT(*) FROM matches m WHERE m.group_id=g.id AND m.status='played') AS played_count, "
        "(SELECT COUNT(*) FROM matches m WHERE m.group_id=g.id AND m.status='skipped') AS skipped_count, "
        "(SELECT COUNT(*) FROM matches m WHERE m.group_id=g.id AND m.status='replay') AS replay_count "
        "FROM groups g ORDER BY g.id"
    ).fetchall()
    return [dict(r) for r in rows]


def get_group_row(conn, group_id: int):
    row = conn.execute("SELECT * FROM groups WHERE id=?", (group_id,)).fetchone()
    if row is None:
        raise BusinessError("GROUP_NOT_FOUND", f"小组 {group_id} 不存在", status_code=404)
    return row


def get_player_rows(conn, group_id: int) -> list:
    return conn.execute(
        "SELECT * FROM players WHERE group_id=? ORDER BY seed, id", (group_id,)
    ).fetchall()


def get_match_rows(conn, group_id: int) -> list:
    return conn.execute(
        "SELECT * FROM matches WHERE group_id=? ORDER BY id", (group_id,)
    ).fetchall()


def get_match_row(conn, match_id: int):
    row = conn.execute("SELECT * FROM matches WHERE id=?", (match_id,)).fetchone()
    if row is None:
        raise BusinessError("MATCH_NOT_FOUND", f"场次 {match_id} 不存在", status_code=404)
    return row


def core_players(player_rows: Sequence) -> list[CorePlayer]:
    return [CorePlayer(id=r["id"], name=r["name"], seed=r["seed"]) for r in player_rows]


def core_matches(match_rows: Sequence) -> list[CoreMatch]:
    return [
        CoreMatch(
            id=r["id"],
            group_id=r["group_id"],
            a_id=r["player_a_id"],
            b_id=r["player_b_id"],
            status=r["status"],
            winner_id=r["winner_id"],
        )
        for r in match_rows
    ]


def match_serialized(conn, row) -> dict[str, Any]:
    d = db.row_to_match(row)
    pa = conn.execute("SELECT name, seed FROM players WHERE id=?", (row["player_a_id"],)).fetchone()
    pb = conn.execute("SELECT name, seed FROM players WHERE id=?", (row["player_b_id"],)).fetchone()
    d["player_a"] = {"player_id": row["player_a_id"], "name": pa["name"], "seed": pa["seed"]} if pa else None
    d["player_b"] = {"player_id": row["player_b_id"], "name": pb["name"], "seed": pb["seed"]} if pb else None
    if row["winner_id"] is not None:
        w = conn.execute("SELECT name FROM players WHERE id=?", (row["winner_id"],)).fetchone()
        d["winner_name"] = w["name"] if w else None
    else:
        d["winner_name"] = None
    if d.get("skip_check_json"):
        try:
            d["skip_check"] = json.loads(d["skip_check_json"])
        except json.JSONDecodeError:
            d["skip_check"] = None
    return d


def group_detail(conn, group_id: int) -> dict[str, Any]:
    g = get_group_row(conn, group_id)
    players = get_player_rows(conn, group_id)
    matches = get_match_rows(conn, group_id)
    return {
        "id": g["id"],
        "name": g["name"],
        "created_at": g["created_at"],
        "players": [db.row_to_player(p) for p in players],
        "matches": [match_serialized(conn, m) for m in matches],
        "played_win_table": summarize_played_wins(
            core_players(players), core_matches(matches)
        ),
    }


def standings(conn, group_id: int) -> dict[str, Any]:
    """全部场次都有胜方时给出正式排名；否则只给已赛胜场表。"""
    get_group_row(conn, group_id)
    players = get_player_rows(conn, group_id)
    matches = get_match_rows(conn, group_id)
    core_p = core_players(players)
    core_m = core_matches(matches)
    undecided = [m for m in core_m if m.status != STATUS_PLAYED or m.winner_id is None]
    if not undecided:
        outcomes = {m.id: m.winner_id for m in core_m}  # type: ignore[arg-type]
        entries = rank_players(core_p, core_m, outcomes)
        return {
            "group_id": group_id,
            "complete": True,
            "basis": "全部单循环赛果（含更正后结果）",
            "rankings": [e.to_dict() for e in entries],
            "qualifiers": [e.to_dict() for e in entries[:2]],
        }
    return {
        "group_id": group_id,
        "complete": False,
        "basis": "尚有未赛/免打/待补赛场次；下表仅统计已赛场次胜场，出线核查请用 /api/matches/{id}/check",
        "played_win_table": summarize_played_wins(core_p, core_m),
        "undecided_matches": [
            {"match_id": m.id, "player_a_id": m.a_id, "player_b_id": m.b_id, "status": m.status}
            for m in undecided
        ],
    }


# ---------------------------------------------------------------------------
# 建组
# ---------------------------------------------------------------------------

def create_group(conn, name: str, roster: Sequence[dict[str, Any]]) -> dict[str, Any]:
    name = (name or "").strip()
    if not name:
        raise BusinessError("VALIDATION_ERROR", "小组名称不能为空", status_code=422)
    if not (MIN_PLAYERS <= len(roster) <= MAX_PLAYERS):
        raise BusinessError(
            "PLAYER_COUNT_INVALID",
            f"单循环小组球员数必须在 {MIN_PLAYERS}–{MAX_PLAYERS} 人之间，当前 {len(roster)} 人",
            status_code=422,
        )

    names = [str(p.get("name", "")).strip() for p in roster]
    if any(not n for n in names):
        raise BusinessError("VALIDATION_ERROR", "球员姓名不能为空", status_code=422)
    if len(set(names)) != len(names):
        raise BusinessError("DUPLICATE_PLAYER", "球员姓名不能重复", status_code=422)

    seeds: list[int] = []
    for i, p in enumerate(roster):
        seed = p.get("seed")
        if seed is None:
            seed = i + 1
        if not isinstance(seed, int) or isinstance(seed, bool) or seed < 1:
            raise BusinessError("VALIDATION_ERROR", f"种子顺序必须是 ≥1 的整数（球员 {names[i]}）", status_code=422)
        seeds.append(seed)
    if len(set(seeds)) != len(seeds):
        raise BusinessError("DUPLICATE_SEED", "赛前种子顺序不能重复", status_code=422)

    cur = conn.execute("INSERT INTO groups(name) VALUES (?)", (name,))
    gid = int(cur.lastrowid)
    seed_to_pid: dict[int, int] = {}
    for pname, seed in zip(names, seeds):
        pc = conn.execute(
            "INSERT INTO players(group_id,name,seed) VALUES (?,?,?)", (gid, pname, seed)
        )
        seed_to_pid[seed] = int(pc.lastrowid)

    pid_list = [seed_to_pid[s] for s in sorted(seeds)]
    for a_id, b_id in build_round_robin_pairs(pid_list):
        conn.execute(
            "INSERT INTO matches(group_id,player_a_id,player_b_id,status) VALUES (?,?,?,?)",
            (gid, a_id, b_id, STATUS_UNPLAYED),
        )
    db.add_audit(conn, "group_created", group_id=gid, detail={"name": name, "players": names, "seeds": seeds})
    conn.commit()
    return group_detail(conn, gid)


# ---------------------------------------------------------------------------
# 演示数据
# ---------------------------------------------------------------------------

def seed_demo_group(conn) -> int:
    """插入精选演示小组（假设库中为空或调用方已清空）。返回 group_id。"""
    cur = conn.execute("INSERT INTO groups(name) VALUES (?)", (DEMO_GROUP_NAME,))
    gid = int(cur.lastrowid)
    seed_to_pid: dict[int, int] = {}
    for pname, seed in DEMO_PLAYERS:
        pc = conn.execute(
            "INSERT INTO players(group_id,name,seed) VALUES (?,?,?)", (gid, pname, seed)
        )
        seed_to_pid[seed] = int(pc.lastrowid)

    pair_to_match_id: dict[tuple[int, int], int] = {}
    pid_list = [seed_to_pid[s] for _, s in DEMO_PLAYERS]
    for a_id, b_id in build_round_robin_pairs(pid_list):
        # 反查 seed 对
        sa = next(s for s, pid in seed_to_pid.items() if pid == a_id)
        sb = next(s for s, pid in seed_to_pid.items() if pid == b_id)
        pair = (min(sa, sb), max(sa, sb))
        mc = conn.execute(
            "INSERT INTO matches(group_id,player_a_id,player_b_id,status) VALUES (?,?,?,?)",
            (gid, a_id, b_id, STATUS_UNPLAYED),
        )
        pair_to_match_id[pair] = int(mc.lastrowid)

    for pair, winner_seed in DEMO_RESULTS.items():
        mid = pair_to_match_id[pair]
        a_seed, b_seed = pair
        a_id = seed_to_pid[a_seed]
        b_id = seed_to_pid[b_seed]
        winner_id = seed_to_pid[winner_seed]
        sa, sb = DEMO_SCORES.get(pair, (None, None))
        conn.execute(
            "UPDATE matches SET status=?, winner_id=?, score_a=?, score_b=?, played_at=? WHERE id=?",
            (STATUS_PLAYED, winner_id, sa, sb, db.now_iso(), mid),
        )

    db.add_audit(
        conn,
        "demo_seeded",
        group_id=gid,
        detail={
            "story": "M(2,3)=陈骁vs王磊为可左右出线的未赛焦点场；"
            "M(5,6)=孙悦vs周航为绝对安全的免打候选；"
            "更正 M(1,2)=林致远vs陈骁 的胜方后，免打候选场将变为待补赛。",
            "headline_match_pair": [2, 3],
            "skip_candidate_pair": [5, 6],
            "correction_pair": [1, 2],
        },
    )
    conn.commit()
    return gid


def reset_demo(conn) -> dict[str, Any]:
    """清空全部数据并重新播种演示小组。"""
    conn.execute("DELETE FROM audit_events")
    conn.execute("DELETE FROM matches")
    conn.execute("DELETE FROM players")
    conn.execute("DELETE FROM groups")
    conn.execute("DELETE FROM sqlite_sequence")
    conn.commit()
    gid = seed_demo_group(conn)
    return group_detail(conn, gid)


def ensure_demo_seeded(conn) -> None:
    count = conn.execute("SELECT COUNT(*) AS c FROM groups").fetchone()["c"]
    if count == 0:
        seed_demo_group(conn)


# ---------------------------------------------------------------------------
# 核查
# ---------------------------------------------------------------------------

def run_check(conn, match_id: int) -> tuple[dict, CheckResult, dict]:
    row = get_match_row(conn, match_id)
    gid = row["group_id"]
    players = core_players(get_player_rows(conn, gid))
    matches = core_matches(get_match_rows(conn, gid))
    target = next(m for m in matches if m.id == match_id)
    result = check_match(target, players, matches)
    payload = result.to_dict(players, target)
    return db.row_to_match(row), result, payload


def check_endpoint_payload(conn, match_id: int) -> dict[str, Any]:
    _, _, payload = run_check(conn, match_id)
    return payload


# ---------------------------------------------------------------------------
# 免打登记
# ---------------------------------------------------------------------------

def register_skip(conn, match_id: int, reason: str | None) -> dict[str, Any]:
    row = get_match_row(conn, match_id)
    if row["status"] == STATUS_PLAYED:
        raise BusinessError("MATCH_ALREADY_PLAYED", "该场已赛，不能登记免打", status_code=409)
    if row["status"] == STATUS_SKIPPED:
        raise BusinessError("MATCH_ALREADY_SKIPPED", "该场已登记免打，无需重复登记", status_code=409)
    if row["status"] == STATUS_REPLAY:
        raise BusinessError(
            "MATCH_PENDING_REPLAY",
            "该场已因赛果更正改列待补赛，须录入补赛结果，不能重新登记免打",
            status_code=409,
        )

    _, check, payload = run_check(conn, match_id)
    if check.swing:
        raise BusinessError(
            "MATCH_SWING",
            "核查发现：存在一组其余场赛果，使本场换赢家后晋级人选发生变化，"
            "不满足“无论其余场怎么打都不影响出线”，不准登记免打。",
            status_code=409,
            payload={"check": payload},
        )

    ts = db.now_iso()
    summary = {
        "swing": False,
        "order_only_swap": check.order_only_swap,
        "other_assignment_count": check.other_assignment_count,
        "evaluated_rankings": check.other_assignment_count * 2,
        "checked_at": ts,
    }
    conn.execute(
        "UPDATE matches SET status=?, skip_reason=?, skip_registered_at=?, "
        "skip_check_json=?, skip_revoked_at=NULL, replay_reason=NULL WHERE id=?",
        (STATUS_SKIPPED, (reason or "").strip() or None, ts,
         json.dumps(summary, ensure_ascii=False), match_id),
    )
    db.add_audit(
        conn,
        "skip_registered",
        group_id=row["group_id"],
        match_id=match_id,
        detail={"reason": reason, "check": summary},
    )
    conn.commit()
    updated = get_match_row(conn, match_id)
    return {
        "match": match_serialized(conn, updated),
        "decision": {
            "match_id": match_id,
            "status": STATUS_SKIPPED,
            "reason": reason,
            "registered_at": ts,
            "safety_check": summary,
        },
        "check": payload,
    }


# ---------------------------------------------------------------------------
# 赛果录入 / 更正 + 免打场联动（单场与批量共用同一核心）
# ---------------------------------------------------------------------------

def _validate_result_item(conn, row, winner_id: int, score_a, score_b) -> None:
    """对单场赛果做写入前校验；不通过抛 BusinessError（调用方负责回滚整批）。"""
    if winner_id not in (row["player_a_id"], row["player_b_id"]):
        raise BusinessError(
            "WINNER_NOT_IN_MATCH",
            f"场次 {row['id']} 的胜方必须是本场球员"
            f"（id {row['player_a_id']} 或 {row['player_b_id']}）",
            status_code=422,
            payload={"match_id": row["id"], "winner_id": winner_id},
        )
    if score_a is not None and (score_b is None or score_b < 0) or (
        score_b is not None and score_a is None
    ):
        raise BusinessError(
            "VALIDATION_ERROR",
            f"场次 {row['id']} 的局分必须为非负整数且双方同时提供",
            status_code=422,
            payload={"match_id": row["id"]},
        )


def _apply_one_result(
    conn,
    row,
    winner_id: int,
    score_a: int | None,
    score_b: int | None,
    ts: str,
) -> dict[str, Any]:
    """在当前事务内写入一场赛果并追加该场审计事件，返回该场的变更摘要。

    调用前必须已通过 _validate_result_item。对已赛场次即为“更正”。
    """
    match_id = row["id"]
    gid = row["group_id"]
    was_played = row["status"] == STATUS_PLAYED and row["winner_id"] is not None
    old_winner = row["winner_id"]
    old_status = row["status"]
    corrected = was_played and old_winner != winner_id

    conn.execute(
        "UPDATE matches SET status=?, winner_id=?, score_a=COALESCE(?, score_a), "
        "score_b=COALESCE(?, score_b), played_at=? WHERE id=?",
        (STATUS_PLAYED, winner_id, score_a, score_b, ts, match_id),
    )

    if was_played:
        kind = "result_corrected" if corrected else "result_reaffirmed"
        db.add_audit(
            conn,
            kind,
            group_id=gid,
            match_id=match_id,
            detail={
                "old_winner_id": old_winner,
                "new_winner_id": winner_id,
                "score_a": score_a if score_a is not None else row["score_a"],
                "score_b": score_b if score_b is not None else row["score_b"],
                "corrected": corrected,
            },
        )
    else:
        kind = "result_recorded"
        db.add_audit(
            conn,
            "result_recorded",
            group_id=gid,
            match_id=match_id,
            detail={"winner_id": winner_id, "score_a": score_a, "score_b": score_b},
        )

    return {
        "match_id": match_id,
        "previous_status": old_status,
        "previous_winner_id": old_winner if was_played else None,
        "winner_id": winner_id,
        "corrected": corrected,
        "audit_kind": kind,
    }


def record_results_batch(
    conn,
    group_id: int,
    items: Sequence[dict[str, Any]],
) -> dict[str, Any]:
    """一笔录入/更正同组多场赛果（原子批处理）。

    * 批内场次必须互异，且全部属于同一小组；
    * 全部校验通过后才写入；任一场无效或写入失败，整批回滚——
      本批的赛果、待补赛联动与审计记录一并撤回；
    * 所有赛果落库后只对免打场做 **一轮** 重查，按整批录完后的赛况决定
      哪些场次实际改列待补赛；
    * BEGIN IMMEDIATE 保证与其他录分（单场/批量）交错时，后提交者基于
      当时已生效的赛果重查，同场以最后一次成功提交为准。
    """
    # 结构校验在事务外即可拒绝（不触碰库状态）。
    if not items:
        raise BusinessError("BATCH_EMPTY", "批量录分至少包含一场赛果", status_code=422)
    if len(items) > BATCH_MAX_ITEMS:
        raise BusinessError(
            "BATCH_TOO_LARGE",
            f"单批最多 {BATCH_MAX_ITEMS} 场（6 人单循环总场数），当前 {len(items)} 场",
            status_code=422,
        )
    match_ids = [int(it["match_id"]) for it in items]
    dupes = sorted({mid for mid in match_ids if match_ids.count(mid) > 1})
    if dupes:
        raise BusinessError(
            "BATCH_DUPLICATE_MATCH",
            f"批内场次必须互异，重复场次 id：{dupes}",
            status_code=422,
            payload={"duplicate_match_ids": dupes},
        )

    ts = db.now_iso()
    try:
        with write_transaction(conn):
            # 锁内读取：小组、场次与球员均为“当时已生效”的已提交快照。
            get_group_row(conn, group_id)
            group_player_ids = {r["id"] for r in get_player_rows(conn, group_id)}
            rows_by_id: dict[int, Any] = {}
            for mid in match_ids:
                row = get_match_row(conn, mid)  # 不存在 -> 404 MATCH_NOT_FOUND
                if row["group_id"] != group_id:
                    raise BusinessError(
                        "MATCH_NOT_IN_GROUP",
                        f"场次 {mid} 不属于小组 {group_id}，批量录分仅限同组场次",
                        status_code=422,
                        payload={"match_id": mid, "group_id": group_id},
                    )
                rows_by_id[mid] = row

            # 先整批校验，再整批写入：任何无效赛果都不会留下半成品。
            for it in items:
                row = rows_by_id[int(it["match_id"])]
                if row["player_a_id"] not in group_player_ids:
                    # 理论上被外键约束挡住，这里给出明确业务错误。
                    raise BusinessError(
                        "WINNER_NOT_IN_MATCH",
                        f"场次 {row['id']} 的参赛球员不属于小组 {group_id}",
                        status_code=422,
                        payload={"match_id": row["id"]},
                    )
                _validate_result_item(
                    conn, row, int(it["winner_id"]), it.get("score_a"), it.get("score_b")
                )

            applied: list[dict[str, Any]] = []
            for it in items:
                applied.append(
                    _apply_one_result(
                        conn,
                        rows_by_id[int(it["match_id"])],
                        int(it["winner_id"]),
                        it.get("score_a"),
                        it.get("score_b"),
                        ts,
                    )
                )

            # 整批赛果已全部生效，免打只按最终赛况重查这一轮。
            # 单元素批（即单场入口）保留触发场 id，多场批触发源为整批，记 None。
            trigger_match_id = match_ids[0] if len(match_ids) == 1 else None
            reopened = reevaluate_skips(conn, group_id, trigger_match_id=trigger_match_id)

            db.add_audit(
                conn,
                "results_batch_recorded",
                group_id=group_id,
                detail={
                    "batch_size": len(items),
                    "match_ids": match_ids,
                    "corrected_match_ids": [a["match_id"] for a in applied if a["corrected"]],
                    "reopened_match_ids": [r["match_id"] for r in reopened],
                    "submitted_at": ts,
                },
            )
    except sqlite3.Error as exc:
        # with write_transaction 已执行 rollback；转换为业务错误返回给上层。
        raise _as_business_error(exc) from exc

    matches = [match_serialized(conn, get_match_row(conn, mid)) for mid in match_ids]
    return {
        "group_id": group_id,
        "batch_size": len(items),
        "submitted_at": ts,
        "reevaluate_rounds": 1,
        "results": matches,
        "changes": applied,
        "reopened_matches": reopened,
    }


def record_result(
    conn,
    match_id: int,
    winner_id: int,
    score_a: int | None = None,
    score_b: int | None = None,
) -> dict[str, Any]:
    """单场录入/更正入口：走与批量完全相同的原子批处理（单元素批）。"""
    row = get_match_row(conn, match_id)
    batch = record_results_batch(
        conn,
        row["group_id"],
        [
            {
                "match_id": match_id,
                "winner_id": winner_id,
                "score_a": score_a,
                "score_b": score_b,
            }
        ],
    )
    change = batch["changes"][0]
    return {
        "match": batch["results"][0],
        "corrected": change["corrected"],
        "previous_winner_id": change["previous_winner_id"],
        "reopened_matches": batch["reopened_matches"],
    }


def reevaluate_skips(conn, group_id: int, trigger_match_id: int | None = None) -> list[dict[str, Any]]:
    """对所有已登记免打场重新做稳健核查；若赛果变动使其可左右出线，改列待补赛。"""
    skipped_rows = conn.execute(
        "SELECT * FROM matches WHERE group_id=? AND status=?",
        (group_id, STATUS_SKIPPED),
    ).fetchall()
    reopened: list[dict[str, Any]] = []
    for row in skipped_rows:
        _, check, payload = run_check(conn, row["id"])
        if not check.swing:
            continue
        ts = db.now_iso()
        witness = payload.get("witness") or {}
        reason = (
            "已赛结果更正/录入后重新核查：存在其余场赛果使本场换赢家即改变晋级人选，"
            "免打决定失效，改列待补赛。"
        )
        conn.execute(
            "UPDATE matches SET status=?, skip_revoked_at=?, replay_reason=? WHERE id=?",
            (STATUS_REPLAY, ts, reason, row["id"]),
        )
        db.add_audit(
            conn,
            "skip_revoked_pending_replay",
            group_id=group_id,
            match_id=row["id"],
            detail={
                "trigger_match_id": trigger_match_id,
                "revoked_at": ts,
                "swing": True,
                "qualifiers_if_a_wins": payload.get("qualifiers_if_a_wins"),
                "qualifiers_if_b_wins": payload.get("qualifiers_if_b_wins"),
                "witness_other_results": witness.get("other_results"),
                "witness_assignment_index": witness.get("assignment_index"),
            },
        )
        reopened.append(
            {
                "match_id": row["id"],
                "status": STATUS_REPLAY,
                "reason": reason,
                "revoked_at": ts,
                "check": payload,
            }
        )
    return reopened


def skip_audit(conn, group_id: int) -> dict[str, Any]:
    """列出免打/待补赛场次及其当前核查结论。"""
    get_group_row(conn, group_id)
    rows = conn.execute(
        "SELECT * FROM matches WHERE group_id=? AND status IN (?,?) ORDER BY id",
        (group_id, STATUS_SKIPPED, STATUS_REPLAY),
    ).fetchall()
    items: list[dict[str, Any]] = []
    for row in rows:
        item = match_serialized(conn, row)
        if row["status"] == STATUS_SKIPPED:
            payload = check_endpoint_payload(conn, row["id"])
            item["current_check"] = {
                "swing": payload["swing"],
                "skip_eligible": payload["skip_eligible"],
                "other_assignment_count": payload["other_assignment_count"],
                "qualifiers_if_a_wins": payload["qualifiers_if_a_wins"],
                "qualifiers_if_b_wins": payload["qualifiers_if_b_wins"],
            }
        else:
            event = conn.execute(
                "SELECT detail_json, created_at FROM audit_events "
                "WHERE match_id=? AND kind='skip_revoked_pending_replay' "
                "ORDER BY id DESC LIMIT 1",
                (row["id"],),
            ).fetchone()
            item["replay_trigger"] = (
                json.loads(event["detail_json"]) if event else None
            )
            item["replay_event_at"] = event["created_at"] if event else None
        items.append(item)
    return {"group_id": group_id, "skip_matches": items}


def audit_log(conn, group_id: int | None = None, limit: int = 100) -> list[dict[str, Any]]:
    if group_id is None:
        rows = conn.execute(
            "SELECT * FROM audit_events ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM audit_events WHERE group_id=? ORDER BY id DESC LIMIT ?",
            (group_id, limit),
        ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        try:
            d["detail"] = json.loads(d.pop("detail_json") or "{}")
        except json.JSONDecodeError:
            d["detail"] = {}
        out.append(d)
    return out
