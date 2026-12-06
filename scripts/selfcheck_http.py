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
