"""P1-4（TEST_DSH_93，2026-11-03）：审批门铃 —— user_pings 台账 + 超时回执事实位。

病灶（报告 §P1-4）：两次审批超时（各 120s）全程 user_pings 0 行 —— 用户
待办面板对「有 agent 在等审批」全盲；超时回执也无法区分「ping 过没人来」
与「根本没 ping」。

修法三件：
1. 挂起即写行（_insert_approval_ping，best-effort）；
2. resolve/超时/启动清扫同步 status（approved|rejected→answered+read_at，
   timeout→timed_out）；
3. PermissionTimeout.pinged 上浮 ⇒ 三个超时回执消费方
   （executor ask 路径 / command_guard / pipeline 注册路径）拼
   「已 ping / 无人在线」事实位；ping 写失败 ⇒ 回执不声称已 ping
   （文案与事实不符 = 错误事实）。

阳性对照口径：测试 ④ 把 ping 写入模拟成失败（= 写方被摘除的等价形态）
⇒ pinged/fact-line 断言必须转红。
"""
from __future__ import annotations

import asyncio
import tempfile
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from hiveweave.services import approval as appr
from hiveweave.services.approval import (
    ApprovalService,
    PermissionTimeout,
    approval_ping_fact_line,
)
from hiveweave.services.command_guard import GuardVerdict, resolve_ask_with_approval


class _FakeProjectDB:
    """记录 SQL + 参数的假 project_db（approval 模块内名字）。"""

    def __init__(self) -> None:
        self.calls: list[tuple[str, list | None]] = []

    async def execute(self, agent_id: str, sql: str, params: list | None = None):
        self.calls.append((sql, params))
        return None

    def sqls(self, keyword: str) -> list[str]:
        return [s for s, _ in self.calls if keyword in s]


@pytest.fixture
def fake_db():
    return _FakeProjectDB()


@pytest.mark.asyncio
async def test_1_pending_ping_row_written_and_timed_out(fake_db):
    """正：挂起 ⇒ INSERT user_pings(pending)；超时 ⇒ status=timed_out +
    PermissionTimeout.pinged=True + 事实位非空。"""
    svc = ApprovalService()
    with (
        patch.object(appr, "project_db", fake_db),
        patch.object(
            appr.meta_db, "get_agent_project_id", AsyncMock(return_value="proj-1")
        ),
        patch.object(appr, "APPROVAL_TIMEOUT_S", 0.05),
    ):
        with pytest.raises(PermissionTimeout) as ei:
            await svc.request_permission(
                agent_id="a1", tool_name="pwsh",
                tool_args={"command": "Remove-Item -Recurse ./x"},
                description="needs approval",
            )
    inserts = fake_db.sqls("INSERT INTO user_pings")
    assert inserts, "P1-4：审批挂起必须写 user_pings 门铃行（报告：0 行病灶）"
    assert "'pending'" in inserts[0], "落行即 pending（等审批）"
    params = next(p for s, p in fake_db.calls if "INSERT INTO user_pings" in s)
    assert params and isinstance(params[-1], str) and params[-1], (
        "approval_request_id 必须落值（后续 status 同步按它 UPDATE）"
    )
    # 超时同步（status 值是绑定参数，不是 SQL 字面量）
    ups = [(s, p) for s, p in fake_db.calls if "UPDATE user_pings" in s]
    assert any(p and p[0] == "timed_out" for _s, p in ups), (
        "超时 ⇒ ping 行收口 timed_out"
    )
    # 事实位链路
    assert ei.value.pinged is True
    line = approval_ping_fact_line(ei.value)
    assert "门铃已 ping" in line and "[doorbell]" in line


@pytest.mark.asyncio
async def test_2_resolve_marks_answered_and_read(fake_db):
    """正：用户应答 ⇒ ping 行 status='answered' + read_at 回填。"""
    svc = ApprovalService()
    with (
        patch.object(appr, "project_db", fake_db),
        patch.object(
            appr.meta_db, "get_agent_project_id",
            AsyncMock(return_value="proj-1"),
        ),
    ):
        task = asyncio.create_task(
            svc.request_permission(
                agent_id="a1", tool_name="pwsh", tool_args={"command": "x"},
                description="d",
            )
        )
        await asyncio.sleep(0.05)
        req_id = next(
            p[0]
            for s, p in fake_db.calls
            if "INSERT INTO permission_requests" in s
        )
        assert fake_db.sqls("INSERT INTO user_pings"), "等待中已有门铃行"
        assert (
            await svc.resolve_request(req_id, approved=True) == "resolved"
        )
        await asyncio.wait_for(task, timeout=2)
    ups = [(s, p) for s, p in fake_db.calls if "UPDATE user_pings" in s]
    answered = [(s, p) for s, p in ups if p and p[0] == "answered"]
    assert answered, "应答 ⇒ ping 行收口 answered（status 为绑定参数）"
    assert "read_at = COALESCE(read_at, ?)" in answered[0][0], (
        "应答 ⇒ 回填 read_at"
    )


@pytest.mark.asyncio
async def test_3_command_guard_receipt_carries_doorbell_fact():
    """正：command_guard 超时回执拼「已 ping」事实位（pinged=False 时不拼）。"""
    ask = GuardVerdict(True, "ask", "needs approval", "rule-1")
    with patch(
        "hiveweave.services.approval.approval_service.request_permission",
        new=AsyncMock(side_effect=PermissionTimeout("t/o", pinged=True)),
    ):
        v = await resolve_ask_with_approval(
            ask, agent_id="a1", tool_name="pwsh"
        )
    assert v.action == "deny"
    assert "[doorbell] 门铃已 ping" in v.reason
    # 反：ping 写失败（pinged=False）⇒ 回执不得声称已 ping
    with patch(
        "hiveweave.services.approval.approval_service.request_permission",
        new=AsyncMock(side_effect=PermissionTimeout("t/o", pinged=False)),
    ):
        v2 = await resolve_ask_with_approval(
            ask, agent_id="a1", tool_name="pwsh"
        )
    assert v2.action == "deny"
    assert "门铃已 ping" not in v2.reason, (
        "ping 未落账却声称已 ping = 给模型错误事实（UNATTENDED_DENY_HINT 同判据）"
    )


@pytest.mark.asyncio
async def test_3b_pipeline_receipt_carries_doorbell_fact():
    """正（P1-4 第三消费方）：注册工具路径（execute_registered_tool）超时
    回执同样拼事实位 —— 同 test_blocked_producers_h3 harness。"""
    from hiveweave.tools.pipeline import execute_registered_tool

    class _Ask:
        async def evaluate_detailed(self, agent_id, tool_name, args):
            return ("ask", None)

    class _ApprovalPinged:
        async def request_permission(self, **kwargs):
            raise PermissionTimeout("away", pinged=True)

    class _ApprovalSilent:
        async def request_permission(self, **kwargs):
            raise PermissionTimeout("away", pinged=False)

    with tempfile.TemporaryDirectory() as tmp:
        ws = str(Path(tmp) / "ws")
        Path(ws).mkdir()
        hit = await execute_registered_tool(
            "bash", {"command": "ls"}, "agent-1", ws, _Ask(), _ApprovalPinged()
        )
        miss = await execute_registered_tool(
            "bash", {"command": "ls"}, "agent-1", ws, _Ask(), _ApprovalSilent()
        )
    assert hit["success"] is False and hit.get("blocked") is True
    assert "[doorbell] 门铃已 ping" in hit["error"]
    assert miss["success"] is False
    assert "门铃已 ping" not in miss["error"]


@pytest.mark.asyncio
async def test_3c_resolved_during_timeout_window_not_flipped_to_timed_out(fake_db):
    """正（P2-2 审计）：超时分支的 await 窗口内 resolve 已落账 ⇒ 不把
    answered 的 ping 行翻成 timed_out（守卫：同步前复查内存 pending）。"""
    svc = ApprovalService()
    with (
        patch.object(appr, "project_db", fake_db),
        patch.object(
            appr.meta_db, "get_agent_project_id",
            AsyncMock(return_value="proj-1"),
        ),
        patch.object(appr, "APPROVAL_TIMEOUT_S", 0.05),
    ):
        task = asyncio.create_task(
            svc.request_permission(
                agent_id="a1", tool_name="pwsh", tool_args=None, description="d"
            )
        )
        await asyncio.sleep(0.01)
        req_id = next(
            p[0]
            for s, p in fake_db.calls
            if "INSERT INTO permission_requests" in s
        )
        # 模拟 resolve 恰在超时分支的 await 窗口内完成落账：
        # 真实 resolve_request 会写 answered + pop _pending —— 这里等价地
        # 先 pop（等 task 超时醒来时守卫应看到「已不在 pending」）。
        svc._pending.pop(req_id, None)
        with pytest.raises(PermissionTimeout):
            await asyncio.wait_for(task, timeout=2)  # 审批返回（超时路径）
    ups = [(s, p) for s, p in fake_db.calls if "UPDATE user_pings" in s]
    assert not any(p and p[0] == "timed_out" for _s, p in ups), (
        "已应答/已被 resolve 取走的请求不得再写 timed_out"
    )


@pytest.mark.asyncio
async def test_4_ping_write_failure_does_not_claim_pinged():
    """反（阳性对照）：台账写入失败 ⇒ pinged=False、事实位为空串、审批
    主流程不受旁支影响 —— 去掉「best-effort 吞错 + pinged 上浮」任一环，
    本用例转红。真实失败模式 = DB 写入抛错（在 _insert_approval_ping
    的 try 内被吞），不是替换函数。"""

    class _PingFailsDB(_FakeProjectDB):
        async def execute(self, agent_id, sql, params=None):
            if "INSERT INTO user_pings" in sql:
                raise RuntimeError("db down")
            return await super().execute(agent_id, sql, params)

    broken = _PingFailsDB()
    svc = ApprovalService()
    with (
        patch.object(appr, "project_db", broken),
        patch.object(
            appr.meta_db, "get_agent_project_id", AsyncMock(return_value="proj-1")
        ),
        patch.object(appr, "APPROVAL_TIMEOUT_S", 0.05),
    ):
        with pytest.raises(PermissionTimeout) as ei:
            await svc.request_permission(
                agent_id="a1", tool_name="pwsh", tool_args=None, description="d"
            )
    assert ei.value.pinged is False
    assert approval_ping_fact_line(ei.value) == ""
    # 审批主流程不受旁支影响：permission_requests 已建、超时已 UPDATE
    assert broken.sqls("INSERT INTO permission_requests")
    assert broken.sqls("UPDATE permission_requests SET status = 'timeout'")


@pytest.mark.asyncio
async def test_5_startup_cleanup_syncs_stale_pings(fake_db):
    """正：启动清扫把 timeout 审批的 pending ping 同步 timed_out。"""

    class _Cursor:
        rowcount = 0

        async def close(self):
            return None

        async def fetchall(self):
            return []

    class _Conn:
        async def execute(self, sql, params=None):
            fake_db.calls.append((sql, list(params) if params else None))
            return _Cursor()

        async def commit(self):
            return None

    svc = ApprovalService()
    with (
        patch.object(
            appr.meta_db, "query",
            AsyncMock(return_value=[{"id": "p1", "workspace_path": "ws1"}]),
        ),
        patch.object(appr.project_db, "ensure_project_db", AsyncMock(return_value=_Conn())),
    ):
        await svc.cleanup_orphaned_requests()
    syncs = fake_db.sqls("UPDATE user_pings")
    assert any("timed_out" in s and "approval_request_id IN" in s for s in syncs), (
        "启动清扫必须一并收口门铃行 —— 否则重启后待办面板挂着永远 pending 的审批 ping"
    )
