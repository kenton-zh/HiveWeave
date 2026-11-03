"""Agent communications + user ping endpoints (contract 19, group 11 + 12).

契约 19: Communications + UserPings
- GET  /api/communications?projectId=...     列出 agent 间通信
- POST /api/communications                   发送 agent 间消息
- GET  /api/user-pings?projectId=...         列出用户 ping 通知
- POST /api/user-pings/{id}/read             标记用户 ping 已读
"""

from __future__ import annotations

import time

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel

import structlog

from hiveweave.db import meta as meta_db
from hiveweave.db import project as project_db
from hiveweave.services.inbox import InboxService

log = structlog.get_logger(__name__)

router = APIRouter(tags=["communications"])

_inbox = InboxService()


class CommunicationCreate(BaseModel):
    fromAgentId: str
    toAgentId: str
    content: str
    type: str | None = "normal"
    subject: str | None = None
    priority: str | None = "normal"
    metadata: dict | None = None


@router.get("/api/communications")
async def list_communications(
    projectId: str | None = Query(default=None),
    agentId: str | None = Query(default=None),
    limit: int = Query(default=100, le=500),
) -> dict:
    """列出 agent 间通信（per-project inbox 表）。"""
    if not projectId and not agentId:
        return {"communications": []}
    try:
        if agentId:
            rows = await project_db.query(
                agentId,
                "SELECT * FROM inbox WHERE to_agent_id = ? OR from_agent_id = ? "
                "ORDER BY created_at DESC LIMIT ?",
                [agentId, agentId, limit],
            )
        else:
            assert projectId is not None  # 上面已确认 projectId or agentId
            workspace = await meta_db.get_project_workspace(projectId)
            if not workspace:
                return {"communications": []}
            from hiveweave.db.project import ensure_project_db

            conn = await ensure_project_db(workspace)
            cursor = await conn.execute(
                "SELECT * FROM inbox ORDER BY created_at DESC LIMIT ?",
                [limit],
            )
            rows = await cursor.fetchall()
            await cursor.close()
        return {"communications": [dict(r) for r in rows]}
    except Exception as e:
        log.warning("list_communications_failed", error=str(e))
        return {"communications": []}


@router.post("/api/communications")
async def create_communication(body: CommunicationCreate) -> dict:
    """发送 agent 间消息（写 inbox 表）。

    Security: not trusted for human identity — send_message raises ValueError
    for from="用户"/"user"/type=user_message without trusted_platform=True.
    type=offturn_completion is platform-only (same trusted_platform gate).
    Real human speech must go through the phoenix WebSocket. The ValueError
    → 400 here is the anti-spoofing gate.
    """
    try:
        msg = await _inbox.send_message(
            from_agent_id=body.fromAgentId,
            to_agent_id=body.toAgentId,
            message=body.content,
            message_type=body.type or "normal",
            priority=body.priority or "normal",
        )
    except ValueError as e:
        log.warning(
            "create_communication_rejected",
            error=str(e),
            from_agent_id=body.fromAgentId,
            message_type=body.type,
        )
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        log.error("create_communication_failed", error=str(e))
        raise HTTPException(status_code=500, detail="Failed to create communication")
    return {"ok": True, "communication": msg}


# ── User pings ───────────────────────────────────────────────
# I14（fixplan 批 5）：本模块**不再自建表** —— user_pings 的 DDL 已收进
# db/schema.py::PROJECT_DB_TABLES，建表永远只有一条路径
# （db/project.py::ensure_project_db）。读接口此前自己 CREATE TABLE 的
# `_ensure_user_pings_table` 已删除。


def _ping_row_to_dto(row) -> dict:
    """user_pings 裸行 → FE 契约 DTO（camelCase）。

    FE 契约 = ``apps/web/src/api/rest.ts::UserPing``（camelCase 声明）；
    此前接口直接回 snake_case 裸行 ⇒ model.ts 读不到 content/timestamp/
    agentId，ping 行在待办面板渲染成兜底文案（批 4 审计 P2-1，P1-12
    question ping 同病）。映射在此单点收口，裸列不再外泄。
    ``type`` 由关联键判别（question / approval / ping）；``status`` 透传
    （接口未声明，多余键运行时无害，供面板后续区分 pending/answered）。
    """
    r = dict(row)
    return {
        "id": r.get("id"),
        "agentId": r.get("from_agent_id"),
        "content": r.get("message"),
        "timestamp": r.get("created_at"),
        "read": bool(r.get("is_read")),
        "type": (
            "question" if r.get("question_id")
            else "approval" if r.get("approval_request_id")
            else "ping"
        ),
        "status": r.get("status"),
    }


@router.get("/api/user-pings")
async def list_user_pings(
    projectId: str | None = Query(default=None),
    agentId: str | None = Query(default=None),
    unreadOnly: bool = Query(default=False),
) -> dict:
    """列出用户 ping 通知（camelCase DTO，FE UserPing 契约）。"""
    if not projectId and not agentId:
        return {"pings": []}
    try:
        if projectId:
            workspace = await meta_db.get_project_workspace(projectId)
            if not workspace:
                return {"pings": []}
            from hiveweave.db.project import ensure_project_db

            conn = await ensure_project_db(workspace)
            sql = "SELECT * FROM user_pings WHERE project_id = ?"
            params: list = [projectId]
            if unreadOnly:
                sql += " AND is_read = 0"
            sql += " ORDER BY created_at DESC LIMIT 100"
            cursor = await conn.execute(sql, params)
            rows = await cursor.fetchall()
            await cursor.close()
        else:
            assert agentId is not None  # 上面已确认 projectId or agentId
            sql = "SELECT * FROM user_pings WHERE from_agent_id = ?"
            params = [agentId]
            if unreadOnly:
                sql += " AND is_read = 0"
            sql += " ORDER BY created_at DESC LIMIT 100"
            rows = await project_db.query(agentId, sql, params)
        return {"pings": [_ping_row_to_dto(r) for r in rows]}
    except Exception as e:
        log.warning("list_user_pings_failed", error=str(e))
        return {"pings": []}


@router.post("/api/user-pings/{ping_id}/read")
async def mark_ping_read(
    ping_id: str,
    agentId: str | None = Query(default=None),
    projectId: str | None = Query(default=None),
) -> dict:
    """标记用户 ping 已读。

    定位 per-project DB 的锚点二选一：``agentId``（旧路径）或 ``projectId``
    （FE 侧拿得到的就是 projectId —— 此前 FE ``markPingRead(id)`` 两种都
    不传 ⇒ 恒 422，标记已读从未可用）。
    """
    try:
        # 批24 修复5：read_at 走 COALESCE 回填语义 —— 首读时刻为准，重复
        # mark-read / 作答侧已回填过的值不被覆盖（幂等）。
        if agentId:
            await project_db.execute(
                agentId,
                "UPDATE user_pings SET is_read = 1, "
                "read_at = COALESCE(read_at, ?) WHERE id = ?",
                [int(time.time() * 1000), ping_id],
            )
        elif projectId:
            # 审计 P1-1：projectId 分支也必须走正典写 helper（per-workspace
            # 写锁 + rollback/re-raise）—— 裸 execute/commit 会与锁内事务
            # 互相击穿（db/project.py 共享连接纪律）。workspace 缺失 ⇒
            # ProjectDbError ⇒ 404。
            from hiveweave.db.project import ProjectDbError

            try:
                await project_db.execute_by_project(
                    projectId,
                    "UPDATE user_pings SET is_read = 1, "
                    "read_at = COALESCE(read_at, ?) WHERE id = ?",
                    [int(time.time() * 1000), ping_id],
                )
            except ProjectDbError:
                raise HTTPException(
                    status_code=404, detail=f"project {projectId} not found"
                )
        else:
            raise HTTPException(
                status_code=422,
                detail="agentId or projectId query param required "
                "to locate project DB",
            )
    except HTTPException:
        raise
    except Exception as e:
        log.error("mark_ping_read_failed", error=str(e))
        raise HTTPException(status_code=500, detail="Failed to mark ping read")
    return {"ok": True}


# ── 前端 RESTful 路径参数兼容路由 ─────────────────────────────
# 前端期望 /api/communications/{agentId}/inbox 风格；保留现有 query 风格路由，
# 额外提供 path 参数变体。
# COMPAT: 前端 api.ts 期望的 RESTful 路径


@router.get("/api/communications/{agent_id}/inbox")
async def list_communications_inbox_path(
    agent_id: str, limit: int = Query(default=100, le=500)
) -> dict:
    """agent 收件箱（path: agentId）— 前端 RESTful 兼容路由。

    R11: COMPAT 兼容路由。
    """
    return await list_communications(agentId=agent_id, limit=limit)
