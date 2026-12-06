"""端到端 API 测试：建组校验 + 演示剧情（核查→拒免打→准免打→更正→待补赛→补赛→终榜）。"""


def _group(client):
    r = client.get("/api/groups")
    assert r.status_code == 200
    return r.json()["groups"][0]


def _detail(client, gid):
    r = client.get(f"/api/groups/{gid}")
    assert r.status_code == 200
    return r.json()


def _match_by_seed_pair(detail, s1, s2):
    for m in detail["matches"]:
        seeds = sorted([m["player_a"]["seed"], m["player_b"]["seed"]])
        if seeds == sorted([s1, s2]):
            return m
    raise AssertionError(f"未找到种子对阵 {s1}-{s2}")


def _player_by_seed(detail, seed):
    return next(p for p in detail["players"] if p["seed"] == seed)


def test_health_and_docs(client):
    r = client.get("/api/health")
    assert r.status_code == 200 and r.json()["status"] == "ok"
    assert client.get("/docs").status_code == 200
    assert client.get("/", follow_redirects=False).status_code == 307
    assert client.get("/demo").status_code == 200


def test_create_group_validation_and_round_robin(client):
    # 人数越界
    r = client.post("/api/groups", json={"name": "too many", "players": [
        {"name": f"P{i}", "seed": i + 1} for i in range(7)
    ]})
    assert r.status_code == 422

    # 重名
    r = client.post("/api/groups", json={"name": "dup", "players": [
        {"name": "甲"}, {"name": "甲"}
    ]})
    assert r.status_code == 422

    # 正常 4 人 -> 6 场
    r = client.post("/api/groups", json={"name": "测试四人组", "players": [
        {"name": "A", "seed": 1}, {"name": "B", "seed": 2},
        {"name": "C", "seed": 3}, {"name": "D", "seed": 4},
    ]})
    assert r.status_code == 200, r.text
    g = r.json()
    assert len(g["players"]) == 4 and len(g["matches"]) == 6
    assert all(m["status"] == "unplayed" for m in g["matches"])

    gid = g["id"]
    # 录入一场非法胜方 -> 422
    m1 = g["matches"][0]
    other_player = g["players"][3]["id"]
    r = client.post(f"/api/matches/{m1['id']}/result", json={"winner_id": other_player})
    assert r.status_code == 422

    # 正常录入
    winner = m1["player_a"]["player_id"]
    r = client.post(f"/api/matches/{m1['id']}/result", json={"winner_id": winner, "score_a": 3, "score_b": 1})
    assert r.status_code == 200, r.text
    assert r.json()["match"]["status"] == "played"


def test_full_demo_storyline_skip_then_correction_triggers_replay(client):
    # 重置到内置剧情
    r = client.post("/api/demo/reset")
    assert r.status_code == 200, r.text
    gid = _group(client)["id"]
    d = _detail(client, gid)

    headline = _match_by_seed_pair(d, 2, 3)   # 陈骁 vs 王磊
    safe = _match_by_seed_pair(d, 5, 6)       # 孙悦 vs 周航
    correction = _match_by_seed_pair(d, 1, 2)  # 林致远 vs 陈骁
    assert headline["status"] == "unplayed"
    assert safe["status"] == "unplayed"
    assert correction["status"] == "played"
    assert correction["winner_id"] == _player_by_seed(d, 2)["id"]  # 原记陈骁胜

    lin = _player_by_seed(d, 1)
    chen = _player_by_seed(d, 2)
    wang = _player_by_seed(d, 3)
    sun = _player_by_seed(d, 5)

    # 1) 焦点场核查：swing，两份名单分别含 {林,陈} 与 {林,王}
    r = client.get(f"/api/matches/{headline['id']}/check")
    assert r.status_code == 200, r.text
    chk = r.json()
    assert chk["swing"] is True and chk["skip_eligible"] is False
    assert {p["player_id"] for p in chk["qualifiers_if_a_wins"]} == {lin["id"], chen["id"]}
    assert {p["player_id"] for p in chk["qualifiers_if_b_wins"]} == {lin["id"], wang["id"]}
    witness = chk["witness"]
    assert witness is not None and len(witness["other_results"]) == 14
    # 见证赛果覆盖除目标场外全部 14 场，且每场胜方属于对阵双方
    for wr in witness["other_results"]:
        assert wr["winner_id"] in (wr["player_a_id"], wr["player_b_id"])

    # 2) 焦点场申请免打 -> 409 MATCH_SWING，错误体带回核查证据
    r = client.post(f"/api/matches/{headline['id']}/skip", json={"reason": "想省掉"})
    assert r.status_code == 409
    body = r.json()["detail"]
    assert body["code"] == "MATCH_SWING"
    assert body["check"]["swing"] is True

    # 3) 安全场核查 -> 可免打
    r = client.get(f"/api/matches/{safe['id']}/check")
    safe_chk = r.json()
    assert safe_chk["swing"] is False and safe_chk["skip_eligible"] is True

    # 4) 登记免打成功
    r = client.post(f"/api/matches/{safe['id']}/skip", json={"reason": "不影响出线"})
    assert r.status_code == 200, r.text
    skip_resp = r.json()
    assert skip_resp["match"]["status"] == "skipped"
    assert skip_resp["decision"]["safety_check"]["swing"] is False

    # 重复登记 -> 409
    r = client.post(f"/api/matches/{safe['id']}/skip", json={})
    assert r.status_code == 409
    assert r.json()["detail"]["code"] == "MATCH_ALREADY_SKIPPED"

    # 免打场 S 仍按两种胜负参与其他场（焦点 T）的推算：
    # 此时除 T 外只有 S 未决（状态已是 skipped），枚举组数仍为 2，
    # 见证赛果中必须为该免打场给出一个假设胜方。
    r = client.get(f"/api/matches/{headline['id']}/check")
    chk_after_skip = r.json()
    assert chk_after_skip["other_assignment_count"] == 2
    skipped_in_witness = [
        w for w in chk_after_skip["witness"]["other_results"]
        if w["match_id"] == safe["id"]
    ]
    assert len(skipped_in_witness) == 1
    assert skipped_in_witness[0]["winner_id"] in (safe["player_a"]["player_id"], safe["player_b"]["player_id"])

    # 5) 更正 M(1,2)：胜方从陈骁改为林致远 -> 安全免打场被联动改列待补赛
    r = client.post(
        f"/api/matches/{correction['id']}/result",
        json={"winner_id": lin["id"], "score_a": 3, "score_b": 2},
    )
    assert r.status_code == 200, r.text
    corr = r.json()
    assert corr["corrected"] is True
    assert corr["previous_winner_id"] == chen["id"]
    reopened = corr["reopened_matches"]
    assert len(reopened) == 1 and reopened[0]["match_id"] == safe["id"]
    assert reopened[0]["status"] == "replay"
    assert reopened[0]["check"]["swing"] is True
    # 更正后的核查两份名单：孙悦胜 -> 林+孙；周航胜 -> 林+周
    rp = reopened[0]["check"]
    zhou = _player_by_seed(d, 6)
    assert {p["player_id"] for p in rp["qualifiers_if_a_wins"]} == {lin["id"], sun["id"]}
    assert {p["player_id"] for p in rp["qualifiers_if_b_wins"]} == {lin["id"], zhou["id"]}

    # 6) 小组详情 / skip-audit 均反映待补赛
    d2 = _detail(client, gid)
    safe_now = _match_by_seed_pair(d2, 5, 6)
    assert safe_now["status"] == "replay"
    r = client.get(f"/api/groups/{gid}/skip-audit")
    audit = r.json()["skip_matches"]
    assert len(audit) == 1
    assert audit[0]["id"] == safe["id"] and audit[0]["status"] == "replay"
    assert audit[0]["replay_trigger"]["trigger_match_id"] == correction["id"]

    # 待补赛场不能直接再登记免打
    r = client.post(f"/api/matches/{safe['id']}/skip", json={})
    assert r.status_code == 409 and r.json()["detail"]["code"] == "MATCH_PENDING_REPLAY"

    # 7) 录入补赛结果：孙悦(seed5) 胜
    r = client.post(f"/api/matches/{safe['id']}/result", json={"winner_id": sun["id"]})
    assert r.status_code == 200, r.text
    assert r.json()["match"]["status"] == "played"

    # 8) 录入焦点场结果：陈骁(seed2) 胜，全部 15 场齐备
    r = client.post(f"/api/matches/{headline['id']}/result", json={"winner_id": chen["id"]})
    assert r.status_code == 200, r.text

    # 9) 正式排名：更正后 + 补赛孙悦胜 + 焦点陈骁胜 => 前二 林致远、孙悦
    r = client.get(f"/api/groups/{gid}/standings")
    assert r.status_code == 200
    st = r.json()
    assert st["complete"] is True
    assert [p["name"] for p in st["qualifiers"]] == ["林致远", "孙悦"]
    top = st["rankings"][0]
    assert top["name"] == "林致远" and top["wins"] == 4

    # 10) 审计链包含关键事件
    r = client.get(f"/api/audit?group_id={gid}&limit=100")
    kinds = [e["kind"] for e in r.json()["events"]]
    assert "skip_registered" in kinds
    assert "result_corrected" in kinds
    assert "skip_revoked_pending_replay" in kinds
    assert "result_recorded" in kinds


def test_standings_incomplete_before_all_played(client):
    r = client.post("/api/demo/reset")
    assert r.status_code == 200
    gid = _group(client)["id"]
    r = client.get(f"/api/groups/{gid}/standings")
    st = r.json()
    assert st["complete"] is False
    assert len(st["undecided_matches"]) == 2  # (2,3) 与 (5,6)
    # 已赛胜场表中林致远已赛 5 场（含 M(1,2) 负于陈骁）胜 3
    lin_row = next(p for p in st["played_win_table"] if p["name"] == "林致远")
    assert lin_row["played"] == 5 and lin_row["wins"] == 3


def test_unknown_resources_404(client):
    assert client.get("/api/matches/9999").status_code == 404
    assert client.get("/api/groups/9999").status_code == 404
    assert client.post("/api/matches/9999/skip", json={}).status_code == 404
