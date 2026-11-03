"""P1-8 / P1-6（TEST_DSH_93）：清退先停后裁 + ask 作废终态.

事故锚点：
- P1-8：dismiss 03:19:43 只改组织表；03:20:06 仍发 ask，03:22:36 仍在 MAIN
  提交 791375d，被裁后 7 分钟还在写文件。
- P1-6：ask 只有「有 reply_to 即关闭」这条终态；提问者被裁后收件人 8 次
  回复都被 Archived 拒绝，账挂 5 小时关不掉。
"""

from __future__ import annotations

import tempfile
import time
import uuid
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from hiveweave.db import project as project_db
from hiveweave.db.project import ensure_project_db
from hiveweave.services.inbox import InboxService
from hiveweave.services.org import OrgService

PROJECT_ID = "test-dismiss-project"
ASKER = "asker-agent"
RECIPIENT = "recipient-agent"


@pytest.fixture
async def env():
    with tempfile.TemporaryDirectory() as tmpdir:
        ws = str(Path(tmpdir).resolve())

        async def fake_ws(pid: str):
            return ws if pid == PROJECT_ID else None

        for aid in (ASKER, RECIPIENT):
            project_db._agent_cache[aid] = ws

        with patch("hiveweave.db.meta.get_project_workspace", fake_ws):
            conn = await ensure_project_db(ws)
            ts = int(time.time() * 1000)
            for aid, name in ((ASKER, "提问者"), (RECIPIENT, "收件人")):
                await conn.execute(
                    "INSERT INTO agents (id, project_id, name, role, parent_id, "
                    "status, permission_type, created_at, updated_at) "
                    "VALUES (?, ?, ?, 'executor', NULL, 'active', 'executor', ?, ?)",
                    [aid, PROJECT_ID, name, ts, ts],
                )
            await conn.commit()
            yield {"workspace_path": ws}

        async with project_db._ensure_lock:
            conn = project_db._cache.pop(ws, None)
            for aid in (ASKER, RECIPIENT):
                project_db._agent_cache.pop(aid, None)
        if conn is not None:
            try:
                await conn.close()
            except Exception:
                pass


async def _insert_ask(env, contract="c-0001", *, sender=ASKER,
                      recipient=RECIPIENT):
    conn = await ensure_project_db(env["workspace_path"])
    await conn.execute(
        "INSERT INTO inbox (id, from_agent_id, to_agent_id, message, "
        "message_type, priority, expect_report, read, reply_contract_id, "
        "created_at) VALUES (?, ?, ?, ?, 'normal', 'normal', 1, 0, ?, ?)",
        [str(uuid.uuid4()), sender, recipient, "请回答这个问题", contract,
         int(time.time() * 1000)],
    )
    await conn.commit()


# ── P1-6：ask 作废 ─────────────────────────────────────────


async def test_void_open_asks_closes_contract(env):
    """提问者离开 ⇒ 契约可关闭：收件人的 outstanding ask 归零，且幂等。"""
    await _insert_ask(env, "c-0001")
    svc = InboxService()

    # 阳性对照：作废前确实挂着
    assert await svc.get_outstanding_ask_senders(RECIPIENT) == {ASKER}

    voided = await svc.void_open_asks_from(ASKER, reason="asker dismissed")
    assert voided == 1
    assert await svc.get_outstanding_ask_senders(RECIPIENT) == set()

    # 幂等：再跑一次不重复写、计数为 0
    assert await svc.void_open_asks_from(ASKER, reason="again") == 0


async def test_void_open_asks_keeps_closed_and_skips_no_contract(env):
    """已关闭的契约不动；无 reply_contract_id 的 legacy ask 不伪造收口。"""
    await _insert_ask(env, "c-0002")
    conn = await ensure_project_db(env["workspace_path"])
    # 一条已关闭（有 reply_to）
    await conn.execute(
        "INSERT INTO inbox (id, from_agent_id, to_agent_id, message, "
        "message_type, priority, expect_report, read, reply_contract_id, "
        "reply_to, created_at) VALUES (?, ?, ?, 'closed', 'normal', 'normal', "
        "1, 1, 'c-0003', 'c-0003', ?)",
        [str(uuid.uuid4()), ASKER, RECIPIENT, int(time.time() * 1000)],
    )
    # 一条 legacy（无契约）
    await conn.execute(
        "INSERT INTO inbox (id, from_agent_id, to_agent_id, message, "
        "message_type, priority, expect_report, read, created_at) "
        "VALUES (?, ?, ?, 'legacy', 'normal', 'normal', 1, 0, ?)",
        [str(uuid.uuid4()), ASKER, RECIPIENT, int(time.time() * 1000)],
    )
    await conn.commit()

    voided = await InboxService().void_open_asks_from(ASKER)
    assert voided == 1  # 只作废 c-0002


async def test_void_inbound_asks_closes_recipient_side(env):
    """收件人离职方向（P1-6 镜像）：别人问他的 ask 也要能关。

    事故里他只作为提问者出现；但同构形态是「他收到的问题」—— 他已
    Archived，回复必被拒，提问者的账永远挂着。"""
    await _insert_ask(env, "c-1001", sender=RECIPIENT, recipient=ASKER)
    svc = InboxService()

    assert await svc.get_outstanding_ask_senders(ASKER) == {RECIPIENT}

    voided = await svc.void_inbound_asks_for(ASKER, reason="recipient dismissed")
    assert voided == 1
    assert await svc.get_outstanding_ask_senders(ASKER) == set()
    # 幂等
    assert await svc.void_inbound_asks_for(ASKER) == 0


# ── P1-8：先停后裁 ─────────────────────────────────────────


async def test_dismiss_stops_inflight_before_archive():
    """顺序钉子：stop_agent 必须在 archive 之前被调用；回执带 drained。"""
    org = OrgService()
    agent = {
        "id": "a1", "short_id": "A720", "name": "被测",
        "role": "dev", "project_id": "p1", "workspace_path": "",
    }
    order: list[tuple[str, str]] = []

    async def fake_stop(aid: str):
        order.append(("stop", aid))
        return True  # drained（cancel 完成）

    async def fake_update(aid: str, fields: dict):
        order.append(("archive", str(fields.get("status"))))
        return {**agent, **fields}

    with (
        patch.object(org, "get_subordinates", AsyncMock(return_value=[])),
        patch.object(org, "get_agent", AsyncMock(return_value=agent)),
        patch.object(org, "update_agent", AsyncMock(side_effect=fake_update)),
        patch.object(org, "touch_org_version"),
        patch(
            "hiveweave.services.org_guardrails.check_dismiss_quota",
            AsyncMock(return_value=None),
        ),
        patch(
            "hiveweave.services.org_guardrails.record_dismiss",
            AsyncMock(),
        ),
        patch(
            "hiveweave.agents.supervisor.agent_manager.stop_agent",
            side_effect=fake_stop,
        ),
        patch(
            "hiveweave.services.inbox.InboxService.void_open_asks_from",
            AsyncMock(return_value=2),
        ),
    ):
        result = await org.dismiss_agent("p1", "a1", dismissed_by="ceo")

    assert result["success"] is True
    assert result["drained"] is True
    assert result["voided_asks"] == 2
    # 先停后裁
    assert [k for k, _ in order][:2] == ["stop", "archive"]
