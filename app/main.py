"""乒乓球免打核查服务（FastAPI + SQLite）。

启动：uvicorn app.main:app --host 0.0.0.0 --port 8000
文档：http://localhost:8000/docs （交互式 Swagger）
演示页：http://localhost:8000/demo
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Depends, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import db, services

BASE_DIR = Path(__file__).resolve().parent.parent
STATIC_DIR = BASE_DIR / "static"


@asynccontextmanager
async def lifespan(_app: FastAPI):
    db.init_db()
    conn = db.connect()
    try:
        # 首次启动自动播种可走通完整剧情的 6 人演示小组
        services.ensure_demo_seeded(conn)
    finally:
        conn.close()
    yield


app = FastAPI(
    title="乒乓球小组赛 · 免打核查 API",
    description=(
        "单循环（最多 6 人）胜负与免打决定核查服务。\n\n"
        "**核心规则**\n"
        "- 排名：总胜场 → 同胜场球员彼此间（同胜场集团内）胜场 → 赛前种子顺序。\n"
        "- 核查未赛场：固定所有已赛场次，枚举其余未决定场次的两种胜负；"
        "若存在一组赛果使目标场换赢家后前两人名单改变，返回该组赛果与两份名单。\n"
        "- 只有所有组合都不影响晋级人选，才允许登记免打；免打场仍按两种胜负参与推算。\n"
        "- 已赛结果更正后自动重查全部免打场，一旦重新可左右出线，自动改列「待补赛」。\n"
        "- 支持同组多场赛果**批量原子录入/更正**（`POST /api/groups/{id}/results/batch`）："
        "批内场次互异、整批只重查一轮、失败整批退回；单场入口照常使用。\n\n"
        "启动时自动播种一个可走通完整剧情的 6 人演示小组；`POST /api/demo/reset` 可随时重置。"
    ),
    version="1.0.0",
    lifespan=lifespan,
)

# 方便 /docs、/demo 之外的任意前端或自动化脚本跨源调用
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


# ---------------------------------------------------------------------------
# 依赖与异常
# ---------------------------------------------------------------------------

def get_conn():
    conn = db.connect()
    try:
        yield conn
    finally:
        conn.close()


@app.exception_handler(services.BusinessError)
async def business_error_handler(_request, exc: services.BusinessError):
    from fastapi.responses import JSONResponse

    content: dict[str, Any] = {"code": exc.code, "message": exc.message}
    content.update(exc.payload)
    return JSONResponse(status_code=exc.status_code, content={"detail": content})


# ---------------------------------------------------------------------------
# 请求模型
# ---------------------------------------------------------------------------

class PlayerIn(BaseModel):
    name: str = Field(..., min_length=1, max_length=40, description="球员姓名")
    seed: int | None = Field(None, ge=1, le=99, description="赛前种子顺序，省略则按录入顺序 1..n")


class GroupCreateIn(BaseModel):
    name: str = Field(..., min_length=1, max_length=120, description="小组名称")
    players: list[PlayerIn] = Field(..., min_length=2, max_length=6, description="2–6 名球员")


class SkipIn(BaseModel):
    reason: str | None = Field(None, max_length=500, description="免打理由（可选）")


class ResultIn(BaseModel):
    winner_id: int = Field(..., description="胜方球员 id（必须是本场双方之一）")
    score_a: int | None = Field(None, ge=0, le=99, description="canonical A 方局分（可选）")
    score_b: int | None = Field(None, ge=0, le=99, description="canonical B 方局分（可选）")


class BatchResultItemIn(BaseModel):
    match_id: int = Field(..., description="场次 id；同一批内不得重复")
    winner_id: int = Field(..., description="胜方球员 id（必须是该场双方之一）")
    score_a: int | None = Field(None, ge=0, le=99, description="canonical A 方局分（可选）")
    score_b: int | None = Field(None, ge=0, le=99, description="canonical B 方局分（可选）")


class BatchResultsIn(BaseModel):
    items: list[BatchResultItemIn] = Field(
        ...,
        min_length=1,
        max_length=15,
        description="同组多场赛果（1–15 场）；批内场次须互异，整笔原子提交、整笔退回",
    )


# ---------------------------------------------------------------------------
# 基础路由
# ---------------------------------------------------------------------------

@app.get("/", include_in_schema=False)
def root():
    return RedirectResponse(url="/docs")


@app.get("/demo", include_in_schema=False)
def demo_page():
    page = STATIC_DIR / "demo.html"
    if page.exists():
        return FileResponse(str(page))
    raise HTTPException(status_code=404, detail="演示页不存在")


@app.get("/api/health", tags=["系统"], summary="健康检查")
def health(conn=Depends(get_conn)):
    row = conn.execute("SELECT COUNT(*) AS c FROM groups").fetchone()
    return {"status": "ok", "service": "tabletennis-skip-check", "groups": row["c"],
            "db": str(db.db_path())}


@app.get("/api/audit", tags=["审计"], summary="查询审计事件（免打登记/更正/待补赛联动）")
def audit(group_id: int | None = Query(None, description="按小组过滤"),
          limit: int = Query(100, ge=1, le=500), conn=Depends(get_conn)):
    return {"events": services.audit_log(conn, group_id, limit)}


# ---------------------------------------------------------------------------
# 小组与球员
# ---------------------------------------------------------------------------

@app.get("/api/groups", tags=["小组"], summary="列出全部小组")
def list_groups(conn=Depends(get_conn)):
    return {"groups": services.list_groups(conn)}


@app.post("/api/groups", tags=["小组"], summary="创建 2–6 人单循环小组（自动生成全部对阵）", status_code=200)
def create_group(body: GroupCreateIn, conn=Depends(get_conn)):
    return services.create_group(conn, body.name, [p.model_dump() for p in body.players])


@app.get("/api/groups/{group_id}", tags=["小组"], summary="小组详情：球员、全部场次与状态、已赛胜场表")
def get_group(group_id: int, conn=Depends(get_conn)):
    return services.group_detail(conn, group_id)


@app.get("/api/groups/{group_id}/standings", tags=["排名"],
         summary="排名：全部赛果齐备时返回总胜场→相互胜场→种子的正式前两名")
def get_standings(group_id: int, conn=Depends(get_conn)):
    return services.standings(conn, group_id)


@app.get("/api/groups/{group_id}/skip-audit", tags=["免打核查"],
         summary="免打/待补赛清单及每场当前核查结论")
def skip_audit(group_id: int, conn=Depends(get_conn)):
    return services.skip_audit(conn, group_id)


@app.post("/api/demo/reset", tags=["演示"], summary="重置为内置剧情演示小组（清空现有数据）")
def reset_demo(conn=Depends(get_conn)):
    detail = services.reset_demo(conn)
    return {"reset": True, "group": detail}


# ---------------------------------------------------------------------------
# 场次：核查 / 免打 / 赛果
# ---------------------------------------------------------------------------

@app.get("/api/matches/{match_id}", tags=["场次"], summary="单场详情")
def get_match(match_id: int, conn=Depends(get_conn)):
    row = services.get_match_row(conn, match_id)
    return services.match_serialized(conn, row)


@app.get(
    "/api/matches/{match_id}/check",
    tags=["免打核查"],
    summary="免打核查：枚举其余场全部胜负，返回可换出线的一组赛果与两份名单",
)
@app.post(
    "/api/matches/{match_id}/check",
    tags=["免打核查"],
    summary="免打核查（POST 别名，行为与 GET 相同）",
)
def check_match(match_id: int, conn=Depends(get_conn)):
    """
    核查逻辑：

    1. 固定所有 **已赛** 场次的录入（含更正后）胜方；
    2. 目标场分别假设 A 胜 / B 胜；
    3. 其余所有未决定场次（未赛、已免打、待补赛）逐场枚举两种胜负；
    4. 排名规则：总胜场 → 同胜场集团内相互胜场 → 赛前种子；
    5. 只要某个枚举组合下两份前两名名单的 **人选集合** 不同，
       `swing=true`，并在 `witness` 中给出该组其余场赛果与两份完整名单；
    6. 全部组合都不变时 `swing=false, skip_eligible=true`，可登记免打。
    """
    return services.check_endpoint_payload(conn, match_id)


@app.post("/api/matches/{match_id}/skip", tags=["免打核查"],
          summary="登记免打（仅当核查证明无论其余场怎么打都不影响晋级）")
def register_skip(match_id: int, body: SkipIn | None = None, conn=Depends(get_conn)):
    reason = body.reason if body is not None else None
    return services.register_skip(conn, match_id, reason)


@app.post("/api/matches/{match_id}/result", tags=["赛果"],
          summary="录入赛果；对已赛场次调用即“更正”，并自动重查免打场、改列待补赛")
def record_result(match_id: int, body: ResultIn, conn=Depends(get_conn)):
    return services.record_result(
        conn, match_id, body.winner_id, body.score_a, body.score_b
    )


@app.post(
    "/api/groups/{group_id}/results/batch",
    tags=["赛果"],
    status_code=200,
    summary="一笔原子录入/更正同组多场赛果：整批只重查一轮免打，失败整批退回",
)
def record_results_batch(group_id: int, body: BatchResultsIn, conn=Depends(get_conn)):
    """
    批量录分语义：

    1. `items` 中的场次必须 **互异** 且全部属于路径所指小组，每场胜方必须是该场双方之一；
    2. 全部赛果先整批校验、再整批写入；发现无效赛果或写入失败时 **整批退回**，
       本批的赛果、免打/待补赛状态变更与审计记录一并撤回（SQLite 事务回滚）；
    3. 整批赛果落库后，免打按 **整批录完后的赛况** 只重查一轮，
       响应中的 `reopened_matches` 即这批实际改列「待补赛」的场次——
       录到一半时才影响出线、整批完成后又恢复安全的场次不会出现在其中；
    4. 与单场入口（`POST /api/matches/{id}/result`）交错提交时，写事务串行化：
       后提交的一笔按当时已生效的赛果加上本次改动重查，同场以最后一次成功提交为准；
    5. 单场入口照常可用，内部走同一套单元素批处理。
    """
    return services.record_results_batch(
        conn, group_id, [it.model_dump() for it in body.items]
    )
