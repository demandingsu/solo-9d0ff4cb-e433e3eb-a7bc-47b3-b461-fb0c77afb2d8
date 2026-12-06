"""批量录分 API 测试：原子批处理、整批一轮重查、整批退回、交错与并发。"""

from app import db as db_mod
from app import services
from app.tournament import STATUS_REPLAY, STATUS_SKIPPED, STATUS_UNPLAYED


def _group(client):
    r = client.get("/api/groups")
    assert r.status_code == 200
    return r.json()["groups"][0]


def _detail(client, gid):
    return client.get(f"/api/groups/{gid}").json()


def _match_by_seed_pair(detail, s1, s2):
    for m in detail["matches"]:
        seeds = sorted([m["player_a"]["seed"], m["player_b"]["seed"]])
        if seeds == sorted([s1, s2]):
            return m
    raise AssertionError(f"未找到种子对阵 {s1}-{s2}")


def _player_by_seed(detail, seed):
    return next(p for p in detail["players"] if p["seed"] == seed)


def _reset(client):
    r = client.post("/api/demo/reset")
    assert r.status_code == 200
    gid = _group(client)["id"]
    return gid, _detail(client, gid)


def test_batch_records_multiple_matches_in_one_call(client):
    gid, d = _reset(client)
    headline = _match_by_seed_pair(d, 2, 3)
    safe = _match_by_seed_pair(d, 5, 6)
    chen = _player_by_seed(d, 2)
    sun = _player_by_seed(d, 5)

    r = client.post(
        f"/api/groups/{gid}/results/batch",
        json={"items": [
            {"match_id": headline["id"], "winner_id": chen["id"]},
            {"match_id": safe["id"], "winner_id": sun["id"]},
        ]},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["group_id"] == gid
    assert body["batch_size"] == 2
    assert body["reevaluate_rounds"] == 1
    assert {m["id"] for m in body["results"]} == {headline["id"], safe["id"]}
    assert all(m["status"] == "played" for m in body["results"])
    assert {c["match_id"] for c in body["changes"]} == {headline["id"], safe["id"]}
    assert all(c["corrected"] is False for c in body["changes"])

    d2 = _detail(client, gid)
    assert _match_by_seed_pair(d2, 2, 3)["status"] == "played"
    assert _match_by_seed_pair(d2, 5, 6)["status"] == "played"

    ev = client.get(f"/api/audit?group_id={gid}&limit=100").json()["events"]
    batch_events = [e for e in ev if e["kind"] == "results_batch_recorded"]
    assert len(batch_events) == 1
    assert batch_events[0]["detail"]["batch_size"] == 2
    recorded = [e for e in ev if e["kind"] == "result_recorded"]
    assert len(recorded) == 2


def test_batch_reevaluates_skips_only_once_after_full_batch(client, monkeypatch):
    """整批只做一轮免打重查：对含 1 个免打场的小组，run_check 仅被调用一次。"""
    gid, d = _reset(client)
    safe = _match_by_seed_pair(d, 5, 6)
    r = client.post(f"/api/matches/{safe['id']}/skip", json={"reason": "批量重查计数"})
    assert r.status_code == 200

    calls = {"n": 0}
    original = services.run_check

    def counting_run_check(conn, match_id):
        calls["n"] += 1
        return original(conn, match_id)

    monkeypatch.setattr(services, "run_check", counting_run_check)

    m12 = _match_by_seed_pair(d, 1, 2)
    m13 = _match_by_seed_pair(d, 1, 3)
    lin = _player_by_seed(d, 1)
    wang = _player_by_seed(d, 3)
    r = client.post(
        f"/api/groups/{gid}/results/batch",
        json={"items": [
            {"match_id": m12["id"], "winner_id": lin["id"]},
            {"match_id": m13["id"], "winner_id": wang["id"]},
        ]},
    )
    assert r.status_code == 200, r.text
    assert calls["n"] == 1  # 一个免打场 × 一轮重查


def test_mid_batch_swing_does_not_reopen_when_final_state_safe(client):
    """录到一半时影响出线、整批录完后恢复安全的免打场，不得列入待补赛。"""
    gid, d = _reset(client)
    safe = _match_by_seed_pair(d, 5, 6)
    m12 = _match_by_seed_pair(d, 1, 2)
    m13 = _match_by_seed_pair(d, 1, 3)
    lin, wang = _player_by_seed(d, 1), _player_by_seed(d, 3)

    # 先登记免打（基线核查安全）
    r = client.post(f"/api/matches/{safe['id']}/skip", json={"reason": "中途 swing 验证"})
    assert r.status_code == 200

    # 旁证：只提交第一场更正（中途态）确实会把该免打场改列待补赛
    r = client.post(f"/api/matches/{m12['id']}/result", json={"winner_id": lin["id"]})
    assert [x["match_id"] for x in r.json()["reopened_matches"]] == [safe["id"]]

    # 重置，再把两场更正放进同一笔批量
    gid, d = _reset(client)
    safe = _match_by_seed_pair(d, 5, 6)
    m12 = _match_by_seed_pair(d, 1, 2)
    m13 = _match_by_seed_pair(d, 1, 3)
    client.post(f"/api/matches/{safe['id']}/skip", json={"reason": "中途 swing 验证"})

    r = client.post(
        f"/api/groups/{gid}/results/batch",
        json={"items": [
            {"match_id": m12["id"], "winner_id": lin["id"]},
            {"match_id": m13["id"], "winner_id": wang["id"]},
        ]},
    )
    assert r.status_code == 200, r.text
    assert r.json()["reopened_matches"] == []
    now = client.get(f"/api/matches/{safe['id']}").json()
    assert now["status"] == STATUS_SKIPPED
    # 终态复核确实安全
    chk = client.get(f"/api/matches/{safe['id']}/check").json()
    assert chk["swing"] is False


def test_batch_correction_can_still_reopen_skip(client):
    """整批终态确实可左右出线时，免打场仍应被改列待补赛（剧情更正批量化）。"""
    gid, d = _reset(client)
    safe = _match_by_seed_pair(d, 5, 6)
    m12 = _match_by_seed_pair(d, 1, 2)
    lin = _player_by_seed(d, 1)
    client.post(f"/api/matches/{safe['id']}/skip", json={"reason": "批量待补赛"})

    r = client.post(
        f"/api/groups/{gid}/results/batch",
        json={"items": [
            {"match_id": m12["id"], "winner_id": lin["id"], "score_a": 3, "score_b": 2},
        ]},
    )
    assert r.status_code == 200, r.text
    reopened = r.json()["reopened_matches"]
    assert len(reopened) == 1 and reopened[0]["match_id"] == safe["id"]
    assert reopened[0]["status"] == STATUS_REPLAY
    assert client.get(f"/api/matches/{safe['id']}").json()["status"] == STATUS_REPLAY


def test_batch_rejects_duplicate_match_ids(client):
    gid, d = _reset(client)
    headline = _match_by_seed_pair(d, 2, 3)
    chen, wang = _player_by_seed(d, 2), _player_by_seed(d, 3)
    r = client.post(
        f"/api/groups/{gid}/results/batch",
        json={"items": [
            {"match_id": headline["id"], "winner_id": chen["id"]},
            {"match_id": headline["id"], "winner_id": wang["id"]},
        ]},
    )
    assert r.status_code == 422
    assert r.json()["detail"]["code"] == "BATCH_DUPLICATE_MATCH"
    # 场次未被改动
    assert client.get(f"/api/matches/{headline['id']}").json()["status"] == STATUS_UNPLAYED


def test_batch_rejects_empty_batch_at_schema_layer(client):
    gid, _ = _reset(client)
    r = client.post(f"/api/groups/{gid}/results/batch", json={"items": []})
    assert r.status_code == 422


def test_batch_rejects_match_from_other_group(client):
    gid, d = _reset(client)
    headline = _match_by_seed_pair(d, 2, 3)
    chen = _player_by_seed(d, 2)
    g2 = client.post("/api/groups", json={"name": "隔壁组", "players": [
        {"name": "X", "seed": 1}, {"name": "Y", "seed": 2}]}).json()
    other_match = g2["matches"][0]
    r = client.post(
        f"/api/groups/{gid}/results/batch",
        json={"items": [
            {"match_id": headline["id"], "winner_id": chen["id"]},
            {"match_id": other_match["id"], "winner_id": g2["players"][0]["id"]},
        ]},
    )
    assert r.status_code == 422
    assert r.json()["detail"]["code"] == "MATCH_NOT_IN_GROUP"
    assert client.get(f"/api/matches/{headline['id']}").json()["status"] == STATUS_UNPLAYED


def test_batch_rolls_back_everything_on_invalid_winner(client):
    gid, d = _reset(client)
    headline = _match_by_seed_pair(d, 2, 3)
    m12 = _match_by_seed_pair(d, 1, 2)
    chen = _player_by_seed(d, 2)
    before_m12 = client.get(f"/api/matches/{m12['id']}").json()

    r = client.post(
        f"/api/groups/{gid}/results/batch",
        json={"items": [
            {"match_id": headline["id"], "winner_id": chen["id"]},
            {"match_id": m12["id"], "winner_id": 99999},
        ]},
    )
    assert r.status_code == 422
    body = r.json()["detail"]
    assert body["code"] == "WINNER_NOT_IN_MATCH"
    assert body["match_id"] == m12["id"]

    d2 = _detail(client, gid)
    assert _match_by_seed_pair(d2, 2, 3)["status"] == STATUS_UNPLAYED
    m12_after = next(m for m in d2["matches"] if m["id"] == m12["id"])
    assert m12_after["winner_id"] == before_m12["winner_id"]

    ev = client.get(f"/api/audit?group_id={gid}&limit=100").json()["events"]
    kinds = [e["kind"] for e in ev]
    assert "results_batch_recorded" not in kinds
    # 第一场的录入审计也随事务回滚，演示基线本就没有 result_recorded
    assert "result_recorded" not in kinds


def test_batch_rolls_back_on_write_failure(client, monkeypatch):
    """模拟写入失败：整批赛果、状态联动与审计全部撤回。"""
    import sqlite3

    gid, d = _reset(client)
    safe = _match_by_seed_pair(d, 5, 6)
    m12 = _match_by_seed_pair(d, 1, 2)
    lin = _player_by_seed(d, 1)
    client.post(f"/api/matches/{safe['id']}/skip", json={"reason": "回滚验证"})

    m13 = _match_by_seed_pair(d, 1, 3)
    wang = _player_by_seed(d, 3)
    update_calls = {"n": 0}
    real_connect = db_mod.connect

    class FailingConn:
        """连接代理：本批第二场 UPDATE matches 时抛出底层写入错误。"""

        def __init__(self, real):
            self._real = real

        def execute(self, sql, params=()):
            if isinstance(sql, str) and sql.lstrip().upper().startswith("UPDATE MATCHES"):
                update_calls["n"] += 1
                if update_calls["n"] == 2:
                    raise sqlite3.OperationalError("simulated disk I/O error")
            return self._real.execute(sql, params)

        def __getattr__(self, name):
            return getattr(self._real, name)

        def close(self):
            self._real.close()

    monkeypatch.setattr(
        db_mod, "connect", lambda *a, **kw: FailingConn(real_connect(*a, **kw))
    )

    r = client.post(
        f"/api/groups/{gid}/results/batch",
        json={"items": [
            {"match_id": m12["id"], "winner_id": lin["id"]},
            {"match_id": m13["id"], "winner_id": wang["id"]},
        ]},
    )
    assert r.status_code == 500
    assert r.json()["detail"]["code"] == "DB_WRITE_FAILED"

    d2 = _detail(client, gid)
    m12_after = next(m for m in d2["matches"] if m["id"] == m12["id"])
    m13_after = next(m for m in d2["matches"] if m["id"] == m13["id"])
    # 两场赛果均保持批前状态
    assert m12_after["winner_id"] == _player_by_seed(d, 2)["id"]
    assert m13_after["winner_id"] == _player_by_seed(d, 1)["id"]
    safe_after = next(m for m in d2["matches"] if m["id"] == safe["id"])
    assert safe_after["status"] == STATUS_SKIPPED  # 免打未被撤销
    ev = client.get(f"/api/audit?group_id={gid}&limit=100").json()["events"]
    assert "results_batch_recorded" not in [e["kind"] for e in ev]
    assert "skip_revoked_pending_replay" not in [e["kind"] for e in ev]


def test_single_endpoint_uses_same_batch_semantics(client):
    """单场入口行为不变，且返回结构与旧契约一致。"""
    gid, d = _reset(client)
    headline = _match_by_seed_pair(d, 2, 3)
    chen = _player_by_seed(d, 2)
    r = client.post(f"/api/matches/{headline['id']}/result",
                    json={"winner_id": chen["id"]})
    assert r.status_code == 200
    body = r.json()
    assert set(body.keys()) == {"match", "corrected", "previous_winner_id", "reopened_matches"}
    assert body["corrected"] is False and body["previous_winner_id"] is None
    assert body["match"]["status"] == "played"


def test_interleaving_single_and_batch_last_commit_wins(client):
    gid, d = _reset(client)
    headline = _match_by_seed_pair(d, 2, 3)
    chen, wang = _player_by_seed(d, 2), _player_by_seed(d, 3)

    client.post(f"/api/matches/{headline['id']}/result", json={"winner_id": chen["id"]})
    r = client.post(
        f"/api/groups/{gid}/results/batch",
        json={"items": [{"match_id": headline["id"], "winner_id": wang["id"]}]},
    )
    assert r.status_code == 200
    assert r.json()["changes"][0]["corrected"] is True
    assert client.get(f"/api/matches/{headline['id']}").json()["winner_id"] == wang["id"]

    # 反向顺序：批量先、单场后
    gid, d = _reset(client)
    headline = _match_by_seed_pair(d, 2, 3)
    client.post(
        f"/api/groups/{gid}/results/batch",
        json={"items": [{"match_id": headline["id"], "winner_id": chen["id"]}]},
    )
    client.post(f"/api/matches/{headline['id']}/result", json={"winner_id": wang["id"]})
    assert client.get(f"/api/matches/{headline['id']}").json()["winner_id"] == wang["id"]


def test_concurrent_writes_serialize_without_error(client):
    """两个独立连接并发写同一场：写事务串行化，两笔都成功，最终值为其中一个合法胜方。"""
    import threading
    from app import db as db_mod

    gid, d = _reset(client)
    headline = _match_by_seed_pair(d, 2, 3)
    chen, wang = _player_by_seed(d, 2), _player_by_seed(d, 3)
    barrier = threading.Barrier(2)
    errors: list[Exception] = []

    def worker(winner_id):
        conn = db_mod.connect()
        try:
            barrier.wait()
            services.record_result(conn, headline["id"], winner_id)
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)
        finally:
            conn.close()

    t1 = threading.Thread(target=worker, args=(chen["id"],))
    t2 = threading.Thread(target=worker, args=(wang["id"],))
    t1.start(); t2.start(); t1.join(); t2.join()

    assert errors == []
    final = client.get(f"/api/matches/{headline['id']}").json()
    assert final["winner_id"] in (chen["id"], wang["id"])
    ev = client.get(f"/api/audit?group_id={gid}&limit=20").json()["events"]
    kinds = [e["kind"] for e in ev if e["match_id"] == headline["id"]]
    assert sorted(kinds) == ["result_corrected", "result_recorded"]


def test_batch_unknown_group_and_match_404(client):
    gid, d = _reset(client)
    chen = _player_by_seed(d, 2)
    r = client.post(
        "/api/groups/9999/results/batch",
        json={"items": [{"match_id": 1, "winner_id": chen["id"]}]},
    )
    assert r.status_code == 404 and r.json()["detail"]["code"] == "GROUP_NOT_FOUND"

    r = client.post(
        f"/api/groups/{gid}/results/batch",
        json={"items": [{"match_id": 9999, "winner_id": chen["id"]}]},
    )
    assert r.status_code == 404 and r.json()["detail"]["code"] == "MATCH_NOT_FOUND"
