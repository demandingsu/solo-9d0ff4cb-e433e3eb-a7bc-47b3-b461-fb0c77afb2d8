#!/usr/bin/env python3
"""对已启动的服务执行端到端剧情自测（纯标准库）。

用法：
    python3 scripts/selfcheck_http.py [BASE_URL]
默认 BASE_URL=http://127.0.0.1:8000

脚本会调用 POST /api/demo/reset 把目标库重置为剧情演示数据，
然后完整走一遍：核查焦点场 -> 拒绝免打 -> 安全场登记免打 ->
更正赛果触发「待补赛」-> 录入补赛与焦点场结果 -> 核对最终排名。
"""

from __future__ import annotations

import json
import sys
import urllib.error
import urllib.request

BASE = sys.argv[1].rstrip("/") if len(sys.argv) > 1 else "http://127.0.0.1:8000"
FAILURES: list[str] = []
CHECKS = 0


def call(method: str, path: str, body: dict | None = None, expect: int | None = None):
    global CHECKS
    url = BASE + path
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            status = resp.status
            raw = resp.read().decode("utf-8")
    except urllib.error.HTTPError as e:
        status = e.code
        raw = e.read().decode("utf-8")
    try:
        payload = json.loads(raw) if raw else None
    except json.JSONDecodeError:
        payload = None
    CHECKS += 1
    if expect is not None and status != expect:
        FAILURES.append(f"{method} {path}: 期望 {expect}，实际 {status}；响应={raw[:500]}")
        print(f"  ✗ {method} {path} -> {status}（期望 {expect}）")
    else:
        print(f"  ✓ {method} {path} -> {status}")
    return status, payload


def must(cond: bool, msg: str):
    global CHECKS
    CHECKS += 1
    if cond:
        print(f"  ✓ {msg}")
    else:
        FAILURES.append(msg)
        print(f"  ✗ {msg}")


def find_match(detail: dict, seed_a: int, seed_b: int) -> dict:
    for m in detail["matches"]:
        seeds = sorted([m["player_a"]["seed"], m["player_b"]["seed"]])
        if seeds == sorted([seed_a, seed_b]):
            return m
    raise AssertionError(f"找不到种子对阵 {seed_a}-{seed_b}")


def player_id(detail: dict, seed: int) -> int:
    return next(p["id"] for p in detail["players"] if p["seed"] == seed)


def main() -> int:
    print(f"== 目标服务：{BASE} ==")

    status, health = call("GET", "/api/health", expect=200)
    if health:
        must(health.get("status") == "ok", "健康检查 status=ok")

    for path in ("/docs", "/demo"):
        try:
            with urllib.request.urlopen(BASE + path, timeout=15) as r:
                must(r.status == 200 and len(r.read()) > 500, f"{path} 可访问且有内容")
        except Exception as e:  # noqa: BLE001
            FAILURES.append(f"{path} 访问失败：{e}")
            print(f"  ✗ {path} 访问失败：{e}")

    print("\n== 重置剧情演示数据 ==")
    _, reset = call("POST", "/api/demo/reset", expect=200)
    gid = reset["group"]["id"]
    _, detail = call("GET", f"/api/groups/{gid}", expect=200)

    headline = find_match(detail, 2, 3)   # 陈骁 vs 王磊
    safe = find_match(detail, 5, 6)      # 孙悦 vs 周航
    correction = find_match(detail, 1, 2)  # 林致远 vs 陈骁
    lin, chen, wang, sun, zhou = (player_id(detail, s) for s in (1, 2, 3, 5, 6))

    print("\n== 1. 核查焦点场 M(陈骁,王磊) ==")
    _, chk = call("GET", f"/api/matches/{headline['id']}/check", expect=200)
    must(chk["swing"] is True, "焦点场 swing=true（换赢家可换出线）")
    must({p["player_id"] for p in chk["qualifiers_if_a_wins"]} == {lin, chen},
         "陈骁胜 -> 名单 {林致远, 陈骁}")
    must({p["player_id"] for p in chk["qualifiers_if_b_wins"]} == {lin, wang},
         "王磊胜 -> 名单 {林致远, 王磊}")
    must(chk["witness"] and len(chk["witness"]["other_results"]) == 14,
         "返回一组 14 场其余赛果作为见证")

    print("\n== 2. 焦点场登记免打应被拒绝 ==")
    status, denied = call("POST", f"/api/matches/{headline['id']}/skip",
                          {"reason": "时间不够想省"}, expect=409)
    must(denied["detail"]["code"] == "MATCH_SWING", "错误码 MATCH_SWING")
    must(denied["detail"]["check"]["swing"] is True, "拒绝响应带回核查两份名单")

    print("\n== 3. 安全场 M(孙悦,周航) 核查并登记免打 ==")
    _, safe_chk = call("GET", f"/api/matches/{safe['id']}/check", expect=200)
    must(safe_chk["swing"] is False, "安全场 swing=false（无论其余场怎么打都不影响）")
    _, skip_resp = call("POST", f"/api/matches/{safe['id']}/skip",
                        {"reason": "不影响出线"}, expect=200)
    must(skip_resp["match"]["status"] == "skipped", "安全场状态变为 skipped")

    print("\n== 4. 更正 M(林致远,陈骁)：陈骁胜 -> 林致远胜 ==")
    _, corr = call("POST", f"/api/matches/{correction['id']}/result",
                   {"winner_id": lin, "score_a": 3, "score_b": 2}, expect=200)
    must(corr["corrected"] is True, "识别为更正 corrected=true")
    must(corr["previous_winner_id"] == chen, "更正前胜方为陈骁")
    reopened = corr["reopened_matches"]
    must(len(reopened) == 1 and reopened[0]["match_id"] == safe["id"],
         "免打场 M(孙悦,周航) 被自动改列待补赛")
    must(reopened[0]["check"]["swing"] is True, "联动核查确认该场现已可左右出线")
    rp = reopened[0]["check"]
    must({p["player_id"] for p in rp["qualifiers_if_a_wins"]} == {lin, sun},
         "更正后孙悦胜 -> {林致远, 孙悦}")
    must({p["player_id"] for p in rp["qualifiers_if_b_wins"]} == {lin, zhou},
         "更正后周航胜 -> {林致远, 周航}")

    print("\n== 5. 清单与状态核对 ==")
    _, audit = call("GET", f"/api/groups/{gid}/skip-audit", expect=200)
    items = audit["skip_matches"]
    must(len(items) == 1 and items[0]["status"] == "replay",
         "skip-audit 显示 1 场待补赛")
    _, detail2 = call("GET", f"/api/groups/{gid}", expect=200)
    must(find_match(detail2, 5, 6)["status"] == "replay", "小组详情中该场为 replay")

    print("\n== 6. 录入补赛结果（孙悦胜）与焦点场结果（陈骁胜） ==")
    _, r1 = call("POST", f"/api/matches/{safe['id']}/result",
                 {"winner_id": sun}, expect=200)
    must(r1["match"]["status"] == "played", "补赛场已赛")
    _, r2 = call("POST", f"/api/matches/{headline['id']}/result",
                 {"winner_id": chen}, expect=200)
    must(r2["match"]["status"] == "played", "焦点场已赛")

    print("\n== 7. 最终排名核对 ==")
    _, st = call("GET", f"/api/groups/{gid}/standings", expect=200)
    must(st["complete"] is True, "15 场全部齐备，排名 complete=true")
    names = [p["name"] for p in st["qualifiers"]]
    must(names == ["林致远", "孙悦"], f"前两名为 [林致远, 孙悦]，实际 {names}")
    must(st["rankings"][0]["wins"] == 4, "第一名林致远总胜场 4")

    print("\n== 8. 审计链 ==")
    _, ev = call("GET", f"/api/audit?group_id={gid}&limit=100", expect=200)
    kinds = {e["kind"] for e in ev["events"]}
    for k in ("skip_registered", "result_corrected",
              "skip_revoked_pending_replay", "result_recorded"):
        must(k in kinds, f"审计事件包含 {k}")

    print("\n== 9. 批量录分：整批一轮重查、中途 swing 不误列待补赛 ==")
    # 重置并登记安全场 M(5,6) 免打
    call("POST", "/api/demo/reset", expect=200)
    _, detail = call("GET", f"/api/groups/{gid}", expect=200)
    safe = find_match(detail, 5, 6)
    m12 = find_match(detail, 1, 2)
    m13 = find_match(detail, 1, 3)
    lin, wang = player_id(detail, 1), player_id(detail, 3)
    call("POST", f"/api/matches/{safe['id']}/skip", {"reason": "批量自测"}, expect=200)

    # 旁证：单场只更正 M(1,2)（中途态）确实会把免打场改列待补赛
    _, single = call("POST", f"/api/matches/{m12['id']}/result",
                     {"winner_id": lin}, expect=200)
    must([r["match_id"] for r in single["reopened_matches"]] == [safe["id"]],
         "中途态（单场更正 M(1,2)）免打场改列待补赛")

    # 重置后把 M(1,2) 与 M(1,3) 两场更正放进同一笔批量：终态安全，无待补赛
    call("POST", "/api/demo/reset", expect=200)
    _, detail = call("GET", f"/api/groups/{gid}", expect=200)
    safe = find_match(detail, 5, 6)
    m12 = find_match(detail, 1, 2)
    m13 = find_match(detail, 1, 3)
    call("POST", f"/api/matches/{safe['id']}/skip", {"reason": "批量自测2"}, expect=200)
    _, batch = call("POST", f"/api/groups/{gid}/results/batch",
                    {"items": [
                        {"match_id": m12["id"], "winner_id": lin},
                        {"match_id": m13["id"], "winner_id": wang},
                    ]}, expect=200)
    must(batch["batch_size"] == 2, "批量响应 batch_size=2")
    must(batch["reevaluate_rounds"] == 1, "整批免打只重查一轮 reevaluate_rounds=1")
    must(batch["reopened_matches"] == [], "中途一度 swing、整批后安全 => 不列入待补赛")
    _, safe_now = call("GET", f"/api/matches/{safe['id']}", expect=200)
    must(safe_now["status"] == "skipped", "免打场终态保持 skipped")
    _, chk = call("GET", f"/api/matches/{safe['id']}/check", expect=200)
    must(chk["swing"] is False, "终态复核 swing=false")
    _, ev2 = call("GET", f"/api/audit?group_id={gid}&limit=100", expect=200)
    must(any(e["kind"] == "results_batch_recorded" for e in ev2["events"]),
         "审计包含 results_batch_recorded 批量事件")

    print("\n== 10. 批量录分：无效赛果 / 重复场次 / 跨组 => 整批退回 ==")
    call("POST", "/api/demo/reset", expect=200)
    _, detail = call("GET", f"/api/groups/{gid}", expect=200)
    headline = find_match(detail, 2, 3)
    chen = player_id(detail, 2)
    before_m12 = find_match(detail, 1, 2)

    status_bad, bad = call("POST", f"/api/groups/{gid}/results/batch",
                           {"items": [
                               {"match_id": headline["id"], "winner_id": chen},
                               {"match_id": m12["id"], "winner_id": 99999},
                           ]}, expect=422)
    must(bad["detail"]["code"] == "WINNER_NOT_IN_MATCH", "非法胜方 422 WINNER_NOT_IN_MATCH")
    _, detail3 = call("GET", f"/api/groups/{gid}", expect=200)
    must(find_match(detail3, 2, 3)["status"] == "unplayed", "回滚：第一场保持未赛")
    must(find_match(detail3, 1, 2)["winner_id"] == before_m12["winner_id"],
         "回滚：已赛场胜方未被改动")

    _, dup = call("POST", f"/api/groups/{gid}/results/batch",
                  {"items": [
                      {"match_id": headline["id"], "winner_id": chen},
                      {"match_id": headline["id"], "winner_id": wang},
                  ]}, expect=422)
    must(dup["detail"]["code"] == "BATCH_DUPLICATE_MATCH", "批内重复场次 422")

    _, g2 = call("POST", "/api/groups",
                 {"name": "隔壁组", "players": [{"name": "X"}, {"name": "Y"}]}, expect=200)
    other_mid = g2["matches"][0]["id"]
    _, cross = call("POST", f"/api/groups/{gid}/results/batch",
                    {"items": [
                        {"match_id": headline["id"], "winner_id": chen},
                        {"match_id": other_mid, "winner_id": g2["players"][0]["id"]},
                    ]}, expect=422)
    must(cross["detail"]["code"] == "MATCH_NOT_IN_GROUP", "跨组场次 422")

    _, ev3 = call("GET", f"/api/audit?group_id={gid}&limit=100", expect=200)
    must(not any(e["kind"] == "results_batch_recorded" for e in ev3["events"]),
         "失败批不残留批量审计事件")

    print("\n== 11. 批量更正真实触发待补赛（剧情更正批量化） ==")
    call("POST", "/api/demo/reset", expect=200)
    _, detail = call("GET", f"/api/groups/{gid}", expect=200)
    safe = find_match(detail, 5, 6)
    m12 = find_match(detail, 1, 2)
    call("POST", f"/api/matches/{safe['id']}/skip", {"reason": "待补赛批量验证"}, expect=200)
    _, reopen_batch = call("POST", f"/api/groups/{gid}/results/batch",
                           {"items": [{"match_id": m12["id"], "winner_id": lin,
                                       "score_a": 3, "score_b": 2}]}, expect=200)
    must([r["match_id"] for r in reopen_batch["reopened_matches"]] == [safe["id"]],
         "批量更正后免打场改列待补赛")
    _, safe_replay = call("GET", f"/api/matches/{safe['id']}", expect=200)
    must(safe_replay["status"] == "replay", "该场状态为 replay")

    print(f"\n共执行 {CHECKS} 项断言。")
    if FAILURES:
        print(f"\n❌ {len(FAILURES)} 项失败：")
        for f in FAILURES:
            print(" -", f)
        return 1
    print("\n🎉 全部自测通过：免打核查、拒绝条件、更正后自动改待补赛、补赛与终榜均符合预期。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
