# 乒乓球小组赛 · 免打核查服务（FastAPI + SQLite + Docker Compose）

小组赛时间紧张时，赛务希望**只省掉“无论如何都不影响出线”的场次**。本服务用
FastAPI 提供核查 API，SQLite 记录最多 6 人的单循环胜负与免打决定，并实现：

- 排名规则：**总胜场 → 同胜场球员彼此间（同胜场集团内部）胜场 → 赛前种子顺序**。
- 核查一场未赛场时：**固定所有已赛场次的赛果**，把其余所有未决定场次（未赛 /
  免打 / 待补赛）逐场按两种胜负枚举；若存在一组其余场赛果，使目标场换一个赢家后
  **前两名人选集合改变**，返回这组赛果（`witness.other_results`）和**两份名单**
  （`qualifiers_if_a_wins` / `qualifiers_if_b_wins`，含完整排名）。
- 只有**枚举全部组合都不改变晋级人选**（“无论其余场怎么打都不影响出线”），才允许
  登记免打；否则 `POST /skip` 返回 `409 MATCH_SWING` 并带回证据。
- 免打场在推算中**仍按 A 胜 / B 胜两种情形参与枚举**。
- 已赛结果**更正**后，自动重查全部已登记免打场；一旦某免打场重新变得可左右出线，
  自动把它改列 **`replay`（待补赛）** 并写审计事件；录入补赛结果后恢复为已赛。
- **批量录分**：`POST /api/groups/{id}/results/batch` 允许一笔录入/更正同组多场赛果
  （批内场次互异）。整批先校验后写入、单事务原子提交：免打按**整批录完后的赛况**
  只重查一轮，响应返回这批实际改列待补赛的场次；无效赛果或写入失败时**整批退回**，
  赛果、场次状态变更与审计记录一并回滚。单场入口照常使用，两种入口交错时由
  `BEGIN IMMEDIATE` 写事务串行化，后提交者按当时已生效赛果重查，同场以最后一次
  成功提交为准。

## 快速开始（Docker Compose，推荐）

```bash
docker compose up --build -d
# 或前台运行：docker compose up --build
```

- 交互式 API 文档（主演示面）：<http://localhost:8000/docs>
- ReDoc：<http://localhost:8000/redoc>
- 中文演示控制台：<http://localhost:8000/demo>
- 健康检查：<http://localhost:8000/api/health>

首次启动会在命名卷 `tt-data`（容器内 `/data/tabletennis.db`）中自动播种一个
可走通完整剧情的 6 人演示小组。重置演示数据：

```bash
curl -X POST http://localhost:8000/api/demo/reset
```

停止并保留数据：`docker compose down`；停止并删除数据卷：`docker compose down -v`。

> 镜像基于 `python:3.12-slim`，启动命令与本地自测一致：
> `uvicorn app.main:app --host 0.0.0.0 --port 8000`。

## 本地直接运行（无 Docker 时）

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
APP_DB_PATH=./data/tabletennis.db .venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8000
```

测试与端到端自测：

```bash
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m pytest tests/ -q          # 25 个单元/API 用例
.venv/bin/python scripts/selfcheck_http.py    # 对正在运行的服务跑 81 项剧情断言
```

`scripts/selfcheck_http.py` 只依赖标准库，也可指向 Compose 服务：
`python3 scripts/selfcheck_http.py http://localhost:8000`（会先调用
`/api/demo/reset` 重置数据）。

## API 一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/health` | 健康检查 |
| GET | `/api/groups` | 小组列表（含各状态场计数） |
| POST | `/api/groups` | 建 2–6 人单循环组，自动生成 C(n,2) 场对阵 |
| GET | `/api/groups/{id}` | 小组详情：球员、全部场次、已赛胜场表 |
| GET | `/api/groups/{id}/standings` | 15 场齐备时返回正式排名与前两名；否则返回已赛胜场表 |
| GET | `/api/groups/{id}/skip-audit` | 免打/待补赛清单及每场当前核查结论 |
| GET/POST | `/api/matches/{id}/check` | **免打核查**：枚举 + 见证赛果 + 两份名单 |
| POST | `/api/matches/{id}/skip` | 登记免打（不安全返回 409 + 核查证据） |
| POST | `/api/matches/{id}/result` | 录入赛果；对已赛场次调用即**更正**，并联动重查免打场 |
| POST | `/api/groups/{id}/results/batch` | **批量原子录分**：同组多场一笔提交，整批一轮重查，失败整批退回 |
| POST | `/api/demo/reset` | 清空并重置剧情演示数据 |
| GET | `/api/audit?group_id=` | 审计事件（建组/播种/录入/更正/免打/撤销→待补赛） |

### 剧情演示数据（启动自动播种，`/demo` 可点按）

6 名球员按种子：1 林致远、2 陈骁、3 王磊、4 赵琪、5 孙悦、6 周航。
13 场已赛，其中：

- **M6（种子 2 陈骁 vs 3 王磊）未赛** —— 核查焦点。固定其余赛果
  （见证组把另一未赛场 M15 取为孙悦胜）后：
  - 陈骁胜 → 前两名 `[林致远(4? 当时3胜), 陈骁]`（三人同 3 胜形成循环、按种子）；
  - 王磊胜 → 前两名 `[林致远, 王磊]`。
  - 因此 `swing=true`，登记免打会被拒绝。
- **M15（种子 5 孙悦 vs 6 周航）未赛** —— 免打候选。枚举 M6 的两种结果后，
  M15 无论谁胜，前两人集合都不变 → `swing=false`，可登记免打。
- **M1（1 林致远 vs 2 陈骁）原记陈骁胜**。把它**更正为林致远胜**后，
  M15 的核查立即变为可左右出线：
  - 孙悦胜 M15 → 前两名 `[林致远(4胜), 孙悦]`；
  - 周航胜 M15 → 前两名 `[林致远, 周航]`。
  - 服务自动把 M15 改为 `replay`（待补赛），响应 `reopened_matches` 与
    `/api/groups/{id}/skip-audit`、审计日志均可查到触发证据。
- 随后录入 M15 补赛（孙悦胜）与 M6（陈骁胜），15 场齐备，正式排名前两名
  为 **林致远、孙悦**。

可直接复制的命令流：

```bash
B=http://localhost:8000
curl -X POST $B/api/demo/reset
GID=$(curl -s $B/api/groups | python3 -c 'import sys,json;print(json.load(sys.stdin)["groups"][0]["id"])')
curl -s $B/api/groups/$GID | python3 -m json.tool        # 找到 M6 / M15 / M1 的 id（重置后通常为 6/15/1）
curl -s $B/api/matches/6/check | python3 -m json.tool   # swing=true + 两份名单 + witness
curl -s -X POST $B/api/matches/6/skip -H 'Content-Type: application/json' -d '{"reason":"想省"}'  # 409
curl -s -X POST $B/api/matches/15/skip -H 'Content-Type: application/json' -d '{"reason":"不影响出线"}'
curl -s -X POST $B/api/matches/1/result -H 'Content-Type: application/json' -d '{"winner_id":1}'  # 更正→M15待补赛
curl -s -X POST $B/api/matches/15/result -H 'Content-Type: application/json' -d '{"winner_id":5}' # 补赛
curl -s -X POST $B/api/matches/6/result  -H 'Content-Type: application/json' -d '{"winner_id":2}'
curl -s $B/api/groups/$GID/standings | python3 -m json.tool
```

### 批量录分示例（整批原子、整批一轮重查）

```bash
# 一笔提交同组两场更正；批内 match_id 互异，任一场非法则整批退回
curl -s -X POST $B/api/groups/$GID/results/batch \
  -H 'Content-Type: application/json' \
  -d '{"items":[{"match_id":1,"winner_id":1,"score_a":3,"score_b":2},
                 {"match_id":2,"winner_id":3}]}' | python3 -m json.tool
# 响应字段：
#   batch_size / reevaluate_rounds(恒为 1) / results(各场最新状态)
#   changes(每场 previous_* 与 corrected、审计类型)
#   reopened_matches(本批实际改列「待补赛」的场次，含核查证据)
```

错误码：`BATCH_EMPTY`（空批，请求体层 422）、`BATCH_TOO_LARGE`（>15 场）、
`BATCH_DUPLICATE_MATCH`（批内场次重复）、`MATCH_NOT_IN_GROUP`（跨组）、
`WINNER_NOT_IN_MATCH` / `VALIDATION_ERROR`（单场赛果非法）、
`MATCH_NOT_FOUND` / `GROUP_NOT_FOUND`（404）、`DB_WRITE_FAILED`（写入失败，已回滚，500）。

## 实现要点

- 核心算法在 `app/tournament.py`，为无 IO 的纯函数，便于单测：
  - `rank_players`：排序键 `(-总胜场, -同胜场集团内相互胜场, seed, id)`；
    相互胜场按“与该球员总胜场相同的集团”内部小循环统计，天然处理三人循环。
  - `check_match`：已赛场次固定；自由场最多 `6 人组的 14 场`，枚举上限
    `2^14 = 16384` 组其余赋值，每组计算两次目标场排名（最多 32768 次排名），
    6 人规模下为毫秒–百毫秒级；找到首个改变前两人**集合**的见证即返回。
- 持久化在 `app/db.py`（sqlite3 标准库）：`groups / players / matches /
  audit_events` 四表；对阵按球员 id 规范化存储并有 `(group_id, a, b)` 唯一约束；
  场次状态机 `unplayed → played`、`unplayed → skipped`、
  `skipped → replay`（更正联动）、`replay → played`。
- 录分（单场与批量）统一走 `services.record_results_batch`：
  - `write_transaction()` 以 **`BEGIN IMMEDIATE`** 开启写事务，同库写操作在锁层
    串行化；交错提交时后提交者读取到的必是前一笔已提交的赛果，再叠加本次改动
    重查，同场天然“最后一次成功提交为准”；
  - 批内先做全部结构/业务校验（互异、同组、胜方合法、局分成对非负），再统一
    写入；任何异常（含底层 `sqlite3.Error`）都由上下文管理器 `rollback`，
    本批赛果、`skipped → replay` 联动与审计事件同生共死；
  - 全部赛果落库后只调用一次 `reevaluate_skips`（即一轮全枚举重查），因此
    “录到一半时才 swing、整批完成后恢复安全”的免打场不会被误列待补赛；
  - 单场 `POST /api/matches/{id}/result` 是单元素批的薄封装，响应契约保持不变；
    批量另写 `results_batch_recorded` 审计事件，明细含批内场次、更正场与待补赛场。
- 所有免打登记与更正联动都写 `audit_events`（JSON 明细），可追溯。
- 前端 `static/demo.html` 为零依赖原生 JS 控制台（核查面板、两份名单、见证赛果、
  免打清单、审计流、录入/更正弹窗、**批量录分弹窗**）；主演示面仍是 FastAPI
  自动生成的 `/docs`。

## 目录

```
app/
  main.py          # FastAPI 路由、lifespan 播种、业务异常→JSON（含批量录分路由）
  db.py            # SQLite schema/连接/审计写入
  services.py      # 建组、播种剧情、核查、免打、单场/批量录入更正、联动待补赛
  tournament.py    # 排名与全枚举核查（纯逻辑）
static/demo.html   # /demo 控制台（含批量录分弹窗）
tests/             # pytest：25 个用例（核心规则 + 完整 HTTP 剧情 + 批量原子/回滚/交错）
scripts/selfcheck_http.py  # 对运行服务的 81 项端到端断言
Dockerfile
docker-compose.yml
requirements.txt / requirements-dev.txt
```

## 自测记录

- `pytest tests/ -q`：**25 passed**——原 12 个用例保持通过（单场入口契约不变），
  新增 13 个批量用例覆盖：多场一笔录入、整批仅一轮重查（`run_check` 调用计数）、
  中途 swing 终态安全不误列待补赛、批量更正仍可触发待补赛、批内重复/空批/跨组/
  非法胜方的 422、无效赛果与模拟写入失败的整批回滚（赛果+状态+审计全部撤回）、
  单场与批量双向交错的“最后提交为准”、双连接并发写事务串行化、404 等。
- 真实 `uvicorn app.main:app` 启动后运行 `scripts/selfcheck_http.py`：
  **81 项断言全部通过**，在原剧情（核查→拒免打→准免打→更正→待补赛→补赛→终榜）
  之外新增三个批量章节：整批一轮重查与中途 swing 不误伤、三类非法输入整批退回、
  批量更正真实触发待补赛。

## 本沙箱环境的限制（如实说明）

- 该工作环境没有 Docker 守护进程（无 `/var/run/docker.sock`、无 docker CLI、
  当前用户无 root/sudo），因此**未能在本机实际执行 `docker compose up`**。
  Compose 文件已通过 YAML 解析与字段级核对（服务、端口映射、命名卷、健康检查、
  `APP_DB_PATH` 均与应用读取方式一致），Dockerfile 使用的依赖版本
  （fastapi 0.165.1 / uvicorn 0.55.0）已在本机 Python 3.11 虚拟环境中从 PyPI
  成功安装并运行；容器内为 Python 3.12，代码使用 `from __future__ import annotations`
  与 Pydantic v2，兼容 3.12。在具备 Docker 的环境中按上述命令即可启动，
  启动后 `/docs` 中可见 `POST /api/groups/{id}/results/batch`，可直接在
  Swagger UI 里演示批量录分。
- 若你的环境也无法用 Docker，可按“本地直接运行”一节用 uvicorn 获得完全相同的服务；
  本次改动即在该模式下完成全部 25 个 pytest 用例与 81 项 HTTP 端到端断言。
