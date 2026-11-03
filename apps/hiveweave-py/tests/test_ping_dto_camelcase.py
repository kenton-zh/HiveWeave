"""user_pings 读接口 DTO 契约 —— camelCase 映射冻结（批 4 审计 P2-1 收口）。

病灶：``GET /api/user-pings`` 此前直接回 snake_case 裸行，而 FE 契约
（``apps/web/src/api/rest.ts::UserPing``）声明 camelCase ⇒ model.ts 读不到
content/timestamp/agentId，ping 行在待办面板渲染成兜底文案「成员向你发来
了提醒」（P1-12 question ping 与 P1-4 审批门铃同病）。

权威侧取舍（与审批族 FE-08 先例不同、各自冻结）：审批待办走「后端
snake_case + FE 归一层」（approvals.test.ts）；user_pings 走**后端映射**
—— UserPing 接口自 I14 起就是 camelCase 契约（从未被交付过），且
type/read 是派生语义（关联键判别 / bool 化），归一放服务端。本文件写死
DTO 字段清单：后端改列名或映射漂移 ⇒ 红；前端 UserPing 漂移 ⇒ 前端
PendingPanel.test 红。契约不可能被任何一边静默改掉。

顺带收口：``POST /api/user-pings/{id}/read`` 增加 projectId 锚点 ——
FE ``markPingRead(id)`` 两种锚点都不传 ⇒ 恒 422，标记已读从未可用。
"""
from __future__ import annotations

import time
import uuid
from pathlib import Path

import pytest

from hiveweave.api.communications import list_user_pings, mark_ping_read
from hiveweave.db import meta as meta_db
from hiveweave.db.project import ensure_project_db

# 冻结契约：DTO 字段清单（与 FE UserPing 接口对齐；status 为透传附加键）。
PING_DTO_FIELDS = frozenset(
    {"id", "agentId", "content", "timestamp", "read", "type", "status"}
)


async def _seed_project(tmp_path: Path) -> tuple[str, str, str]:
    """临时项目 + 三类 ping 行（question / approval / 普通）。"""
    project_id = f"pingdto-{uuid.uuid4().hex[:12]}"
    ws = tmp_path / project_id
    ws.mkdir(parents=True, exist_ok=True)
    await meta_db.init_meta_db()
    await meta_db.execute(
        "INSERT INTO projects (id, name, workspace_path, created_at) "
        "VALUES (?, ?, ?, ?)",
        [project_id, "Ping DTO Contract", str(ws), int(time.time() * 1000)],
    )
    agent_id = f"agent-{uuid.uuid4().hex[:8]}"
    conn = await ensure_project_db(str(ws))
    now = int(time.time() * 1000)
    await conn.execute(
        """INSERT INTO user_pings
           (id, project_id, from_agent_id, message, is_read, created_at,
            status, question_id, approval_request_id)
           VALUES (?, ?, ?, ?, 0, ?, 'pending', ?, NULL),
                  (?, ?, ?, ?, 0, ?, 'pending', NULL, ?),
                  (?, ?, ?, ?, 0, ?, NULL, NULL, NULL)""",
        [
            "ping-q", project_id, agent_id, "选 A 还是 B？", now, "qid-1",
            "ping-a", project_id, agent_id, "[审批请求] pwsh: 需审批",
            now - 10, "req-1",
            "ping-p", project_id, agent_id, "普通提醒", now - 20,
        ],
    )
    await conn.commit()
    return project_id, str(ws), agent_id


@pytest.mark.asyncio
async def test_1_list_maps_rows_to_camelcase_dto(tmp_path: Path):
    """正：三行裸行 → camelCase DTO；type 按关联键判别；无 snake_case 外泄。"""
    project_id, _ws, agent_id = await _seed_project(tmp_path)

    out = await list_user_pings(
        projectId=project_id, agentId=None, unreadOnly=False
    )

    pings = out["pings"]
    assert len(pings) == 3
    by_id = {p["id"]: p for p in pings}
    for p in pings:
        assert set(p.keys()) == PING_DTO_FIELDS, (
            f"DTO 形状漂移：{sorted(p.keys())} ≠ {sorted(PING_DTO_FIELDS)}"
        )
    assert by_id["ping-q"]["type"] == "question"
    assert by_id["ping-q"]["agentId"] == agent_id
    assert "选 A 还是 B" in by_id["ping-q"]["content"]
    assert by_id["ping-q"]["read"] is False  # is_read 整数 → 布尔
    assert by_id["ping-a"]["type"] == "approval"
    assert by_id["ping-p"]["type"] == "ping"
    # 排序：created_at DESC（最新在前）
    assert [p["id"] for p in pings] == ["ping-q", "ping-a", "ping-p"]


@pytest.mark.asyncio
async def test_2_unread_only_filter(tmp_path: Path):
    """正：unreadOnly 只回未读。"""
    project_id, ws, _agent = await _seed_project(tmp_path)
    conn = await ensure_project_db(ws)
    await conn.execute(
        "UPDATE user_pings SET is_read = 1 WHERE id = 'ping-q'"
    )
    await conn.commit()

    out = await list_user_pings(
        projectId=project_id, agentId=None, unreadOnly=True
    )
    assert {p["id"] for p in out["pings"]} == {"ping-a", "ping-p"}
    # 已读行再查全量 ⇒ read=True（布尔化路径有正样本）
    full = await list_user_pings(
        projectId=project_id, agentId=None, unreadOnly=False
    )
    by_id = {p["id"]: p for p in full["pings"]}
    assert by_id["ping-q"]["read"] is True


@pytest.mark.asyncio
async def test_3_mark_read_via_project_id_anchor(tmp_path: Path):
    """正：FE 只拿得到 projectId ⇒ read 端点接受 projectId 锚点（此前恒 422）。"""
    project_id, ws, _agent = await _seed_project(tmp_path)

    res = await mark_ping_read(
        "ping-q", agentId=None, projectId=project_id
    )

    assert res == {"ok": True}
    conn = await ensure_project_db(ws)
    cur = await conn.execute(
        "SELECT is_read, read_at FROM user_pings WHERE id = 'ping-q'"
    )
    row = dict(await cur.fetchone())
    await cur.close()
    assert row["is_read"] == 1 and row["read_at"], "标记已读必须落 is_read+read_at"


@pytest.mark.asyncio
async def test_4_mark_read_without_any_anchor_is_422(tmp_path: Path):
    """反（契约钉）：两种锚点都不传 ⇒ 422（不许静默全库扫描）。"""
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as ei:
        await mark_ping_read("ping-q", agentId=None, projectId=None)
    assert ei.value.status_code == 422


@pytest.mark.asyncio
async def test_5_mark_read_unknown_project_is_404(tmp_path: Path):
    """反（审计 P2-2）：projectId 锚点指向不存在的项目 ⇒ 404（经正典
    execute_by_project 的 ProjectDbError 映射，不走裸写）。"""
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as ei:
        await mark_ping_read(
            "ping-q", agentId=None, projectId="no-such-project"
        )
    assert ei.value.status_code == 404
