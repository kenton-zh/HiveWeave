"""mattermost-clone_03 平台缺陷修复回归测试（P0-3 / P0-4 / P1-2 / P1-3）。

覆盖 4 项修复契约：
1. P0-3 (`tool_loop.py`): 发散工具失败（换参/换工具试错）不得在 2 轮误杀；
   同签名连续失败仍 2 轮收口；发散连续失败达 DIVERGENT_TOOL_FAIL_STALL_LIMIT (6)
   兜底收口；[发散错误, blocked] 交替序列仍可触顶不逃逸。
2. P0-4 (`services/verifier.py` + `tools/misc_tools.py`): 曾发起 module_visual
   或存在视觉门禁任务（ui_browser_e2e / code_audit_visual）的项目，禁止以
   unit（或无浏览器凭证的 auto）PASS 绕过交付闸门；无关任务 waiver 不豁免；
   合法 module_visual PASS / 同提交 visual PASS / 带绿灯 browse_e2e 的 auto /
   显式视觉 waiver / 纯后端 unit 项目均正常放行。
3. P1-2 (`tools/verifier_tools.py` + `skills/platform-issue-research/regression_check.py`):
   Verifier 逐轮增量落账（中途 CancelledError 不丢已跑轮次、正常多批零双计），
   且 R11 扩展覆盖 >10s 零 verifier 账的 verifier_sessions（同时兼容无该表的老库）。
4. P1-3 (`services/verifier.py` + `services/wait_contract.py` + `tools/wait_tools.py`):
   finalize_session 任一终态均向 fact_bus 发布 verifier.completed 唤醒非调用方；
   wait_on(kind="fact") 与 replace_waits 拒绝裸 UUID 并给处方；支持并规范化
   verifier:<session_id> / verifier.completed:<session_id>；已终态会话立即短路唤醒。
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import sqlite3
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from hiveweave.db import meta as meta_db
from hiveweave.db import project as project_db
from hiveweave.llm.streamer.core import Streamer
from hiveweave.llm.streamer.tool_loop import DIVERGENT_TOOL_FAIL_STALL_LIMIT
from hiveweave.services import fact_bus
from hiveweave.services import verifier as verifier_svc
from hiveweave.services.agent_router import AgentRoute, agent_router
from hiveweave.services.attestation import attestation_service
from hiveweave.services.offturn import OFFTURN_STATE
from hiveweave.services.turn_result import WaitingOnItem
from hiveweave.services.wait_contract import (
    _fact_ref_matches,
    validate_fact_wait_ref,
    wait_contract_service,
    wake_fact_waiters,
)
from hiveweave.tools.misc_tools import (
    MarkDeliveryCompleteParams,
    mark_delivery_complete_tool,
)
from hiveweave.tools.verifier_tools import _run_verifier_loop
from hiveweave.tools.wait_tools import WaitOnParams, wait_on_tool

PROJECT_ID = "proj-m03-ver-loop"
CEO_ID = "m03-ceo-0001"
COORD_ID = "m03-coord-0001"
LEAF_ID = "m03-leaf-0001"


# ── Tool-loop test helpers ──────────────────────────────────────────────────


class _FakeProvider:
    provider_type = "fake"
    model_name = "fake-model"
    fallback = None
    max_output_tokens = 4096
    supports_thinking = False
    context_window = 128_000


def _make_streamer() -> Streamer:
    provider_factory = MagicMock()
    provider_factory.create.return_value = _FakeProvider()
    breaker = MagicMock()
    breaker.register = AsyncMock()
    breaker.check = AsyncMock(return_value=MagicMock(allowed=True, fallback=None))
    breaker.report_failure = AsyncMock()
    breaker.report_success = AsyncMock()
    streamer = Streamer(
        provider_factory_inst=provider_factory,
        circuit_breaker_inst=breaker,
        retry_handler=MagicMock(),
    )
    streamer._trim_context_if_needed = lambda messages, provider: messages  # type: ignore[method-assign]

    async def _ident_pressure(messages, provider, **kwargs):
        return messages

    streamer._pressure_compact_if_needed = _ident_pressure  # type: ignore[method-assign]
    streamer._maybe_inject_mid_round_reminder = (  # type: ignore[method-assign]
        lambda messages, round_num, cap: messages
    )
    return streamer


def _tool_round(tools: list[dict]) -> dict:
    return {
        "status": "ok",
        "text": "",
        "thinking": "",
        "tool_calls": tools,
        "finish_reason": "tool_calls",
        "usage": None,
    }


def _text_round(text: str) -> dict:
    return {
        "status": "ok",
        "text": text,
        "thinking": "",
        "tool_calls": [],
        "finish_reason": "stop",
        "usage": None,
    }


# ── Project DB fixture ──────────────────────────────────────────────────────


@pytest.fixture
async def m03_env(tmp_path, monkeypatch):
    """隔离 Meta DB + per-project SQLite DB + agent_router。"""
    fact_bus.reset_for_tests()
    monkeypatch.setattr(
        meta_db.app_settings,
        "meta_db_path",
        str(tmp_path / "meta" / "hiveweave.db"),
    )
    await meta_db.close_meta_db()
    await meta_db.init_meta_db()

    main_ws = str((tmp_path / "ws").resolve())
    Path(main_ws).mkdir(parents=True, exist_ok=True)
    (Path(main_ws) / "instruction.md").write_text("# Spec\n", encoding="utf-8")

    now_ms = int(time.time() * 1000)
    await meta_db.execute(
        "INSERT INTO projects (id, name, workspace_path, created_at) "
        "VALUES (?, ?, ?, ?)",
        [PROJECT_ID, "m03-test", main_ws, now_ms],
    )

    conn = await project_db.ensure_project_db(main_ws)
    for row in (
        (CEO_ID, PROJECT_ID, "归零", "A001", "ceo", "coordinator", "readonly", "active", None, main_ws),
        (COORD_ID, PROJECT_ID, "青鸾", "A002", "前端负责人", "coordinator", "readwrite", "active", CEO_ID, main_ws),
        (LEAF_ID, PROJECT_ID, "白鹭", "A003", "工程师", "executor", "readwrite", "active", COORD_ID, main_ws),
    ):
        await conn.execute(
            "INSERT INTO agents (id, project_id, name, short_id, role, "
            "permission_type, permission_mode, status, parent_id, workspace_path, "
            "created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            [*row, now_ms, now_ms],
        )
    await conn.commit()

    agent_router.reset_for_tests()
    for aid, sid, name, role in (
        (CEO_ID, "A001", "归零", "ceo"),
        (COORD_ID, "A002", "青鸾", "前端负责人"),
        (LEAF_ID, "A003", "白鹭", "工程师"),
    ):
        agent_router.register(
            AgentRoute(
                agent_id=aid,
                project_id=PROJECT_ID,
                workspace_path=main_ws,
                short_id=sid,
                name=name,
                role=role,
                status="active",
            )
        )
        project_db._agent_cache[aid] = main_ws

    yield {"project_id": PROJECT_ID, "main_ws": main_ws, "conn": conn}

    fact_bus.reset_for_tests()
    for aid in (CEO_ID, COORD_ID, LEAF_ID):
        agent_router.unregister(aid)
        project_db._agent_cache.pop(aid, None)
    async with project_db._ensure_lock:
        cached = project_db._cache.pop(main_ws, None)
    if cached is not None:
        try:
            await cached.close()
        except Exception:
            pass
    await meta_db.close_meta_db()


# ═══════════════════════════════════════════════════════════════════════════
# 1. P0-3: tool_loop divergent vs convergent tool failures
# ═══════════════════════════════════════════════════════════════════════════


@pytest.mark.asyncio
async def test_p0_3_two_divergent_tool_failures_do_not_stall_break():
    """连续 2 轮不同参数/工具失败 = 发散排错，不得在第 2 轮被 stall_break 掐死。"""
    streamer = _make_streamer()
    stream_calls = 0

    async def fake_stream(*, messages, **kwargs):
        nonlocal stream_calls
        stream_calls += 1
        if stream_calls == 1:
            return _tool_round([{"id": "t1", "name": "pwsh_main", "arguments": '{"command": "pytest a.py"}'}])
        if stream_calls == 2:
            return _tool_round([{"id": "t2", "name": "pwsh_main", "arguments": '{"command": "pytest b.py"}'}])
        if stream_calls == 3:
            return _tool_round([{"id": "t3", "name": "pwsh_main", "arguments": '{"command": "pytest c.py"}'}])
        return _text_round("recovered and passed")

    streamer._stream_with_empty_retry = fake_stream  # type: ignore[method-assign]
    streamer._make_max_rounds_summary = AsyncMock(return_value="summary")  # type: ignore[method-assign]

    async def fake_execute(*, tool_calls, **kwargs):
        tc = tool_calls[0]
        if tc["id"] in ("t1", "t2"):
            return (
                [{"role": "tool", "content": "exit 1", "tool_call_id": tc["id"]}],
                {tc["id"]},
                set(),
                set(),
                False,
            )
        return (
            [{"role": "tool", "content": "ok", "tool_call_id": tc["id"]}],
            set(),
            set(),
            set(),
            False,
        )

    streamer._execute_tools = fake_execute  # type: ignore[method-assign]

    result = await streamer._run_tool_loop(
        agent_id="a1",
        provider=_FakeProvider(),
        provider_name="fake",
        messages=[{"role": "user", "content": "verify"}],
        tools=None,
        on_delta=None,
        on_tool_call=AsyncMock(),
        max_tool_rounds=12,
    )
    assert stream_calls == 4
    assert result["status"] == "ok"
    assert result.get("stall_break") is not True
    assert "recovered and passed" in result["content"]


@pytest.mark.asyncio
async def test_p0_3_five_divergent_failures_then_progress_resets_cap():
    """5 轮发散失败后一次成功推进清零计数，后续再次发散试错不被历史连坐。"""
    streamer = _make_streamer()
    stream_calls = 0

    async def fake_stream(*, messages, **kwargs):
        nonlocal stream_calls
        stream_calls += 1
        if stream_calls <= 9:
            return _tool_round([
                {
                    "id": f"t{stream_calls}",
                    "name": "pwsh_main",
                    "arguments": json.dumps({"command": f"step_{stream_calls}"}),
                }
            ])
        return _text_round("finished after reset")

    streamer._stream_with_empty_retry = fake_stream  # type: ignore[method-assign]
    streamer._make_max_rounds_summary = AsyncMock(return_value="summary")  # type: ignore[method-assign]

    async def fake_execute(*, tool_calls, **kwargs):
        tc = tool_calls[0]
        # 第 6 轮成功推进（前 5 轮发散失败、后 3 轮发散失败）
        if tc["id"] == "t6":
            return (
                [{"role": "tool", "content": "ok", "tool_call_id": tc["id"]}],
                set(),
                set(),
                set(),
                False,
            )
        return (
            [{"role": "tool", "content": "exit 1", "tool_call_id": tc["id"]}],
            {tc["id"]},
            set(),
            set(),
            False,
        )

    streamer._execute_tools = fake_execute  # type: ignore[method-assign]

    result = await streamer._run_tool_loop(
        agent_id="a1",
        provider=_FakeProvider(),
        provider_name="fake",
        messages=[{"role": "user", "content": "verify"}],
        tools=None,
        on_delta=None,
        on_tool_call=AsyncMock(),
        max_tool_rounds=15,
    )
    assert stream_calls == 10
    assert result.get("stall_break") is not True
    assert "finished after reset" in result["content"]


@pytest.mark.asyncio
async def test_p0_3_six_consecutive_divergent_failures_hit_upper_cap():
    """连续 6 轮发散工具失败触顶 DIVERGENT_TOOL_FAIL_STALL_LIMIT 安全帽并如实报 6 轮。"""
    streamer = _make_streamer()
    stream_calls = 0
    summary_messages: list[dict] = []

    async def fake_stream(*, messages, **kwargs):
        nonlocal stream_calls
        stream_calls += 1
        return _tool_round([
            {
                "id": f"d{stream_calls}",
                "name": "pwsh_main",
                "arguments": json.dumps({"command": f"attempt_{stream_calls}"}),
            }
        ])

    streamer._stream_with_empty_retry = fake_stream  # type: ignore[method-assign]

    async def fake_summary(*args, **kwargs):
        summary_messages.extend(args[2])
        return "divergent cap summary"

    streamer._make_max_rounds_summary = fake_summary  # type: ignore[method-assign]

    async def fake_execute(*, tool_calls, **kwargs):
        tc = tool_calls[0]
        return (
            [{"role": "tool", "content": "exit 1", "tool_call_id": tc["id"]}],
            {tc["id"]},
            set(),
            set(),
            False,
        )

    streamer._execute_tools = fake_execute  # type: ignore[method-assign]

    result = await streamer._run_tool_loop(
        agent_id="a1",
        provider=_FakeProvider(),
        provider_name="fake",
        messages=[{"role": "user", "content": "verify"}],
        tools=None,
        on_delta=None,
        on_tool_call=AsyncMock(),
        max_tool_rounds=15,
    )
    assert stream_calls == DIVERGENT_TOOL_FAIL_STALL_LIMIT == 6
    assert result["stall_break"] is True
    assert result["stall_reason"] == "tool_failed"
    sys_msg = next(
        m["content"]
        for m in summary_messages
        if m.get("role") == "system" and "[STALL BREAK]" in (m.get("content") or "")
    )
    assert "连续 6 轮工具调用失败（非模型空转）" in sys_msg


@pytest.mark.asyncio
async def test_p0_3_same_signature_still_breaks_in_two_rounds():
    """同工具同参连撞 2 轮仍保持 2 轮快收口。"""
    streamer = _make_streamer()
    stream_calls = 0

    async def fake_stream(*, messages, **kwargs):
        nonlocal stream_calls
        stream_calls += 1
        return _tool_round([
            {
                "id": f"s{stream_calls}",
                "name": "pwsh_main",
                "arguments": '{"command": "pytest identical.py"}',
            }
        ])

    streamer._stream_with_empty_retry = fake_stream  # type: ignore[method-assign]
    streamer._make_max_rounds_summary = AsyncMock(return_value="same-sig summary")  # type: ignore[method-assign]

    async def fake_execute(*, tool_calls, **kwargs):
        tc = tool_calls[0]
        return (
            [{"role": "tool", "content": "exit 1", "tool_call_id": tc["id"]}],
            {tc["id"]},
            set(),
            set(),
            False,
        )

    streamer._execute_tools = fake_execute  # type: ignore[method-assign]

    result = await streamer._run_tool_loop(
        agent_id="a1",
        provider=_FakeProvider(),
        provider_name="fake",
        messages=[{"role": "user", "content": "verify"}],
        tools=None,
        on_delta=None,
        on_tool_call=AsyncMock(),
        max_tool_rounds=10,
    )
    assert stream_calls == 2
    assert result["stall_break"] is True
    assert result["stall_reason"] == "tool_failed"


@pytest.mark.asyncio
async def test_p0_3_alternating_divergent_error_and_blocked_still_breaks():
    """[发散错误, blocked] 交替轮不得永不触顶 —— 第 6 轮触顶 blocked_stall_count=3。"""
    streamer = _make_streamer()
    stream_calls = 0

    async def fake_stream(*, messages, **kwargs):
        nonlocal stream_calls
        stream_calls += 1
        if stream_calls % 2 == 1:
            return _tool_round([
                {"id": f"e{stream_calls}", "name": "write_file", "arguments": f'{{"path": "f{stream_calls}.txt"}}'}
            ])
        return _tool_round([
            {"id": f"b{stream_calls}", "name": "bash", "arguments": f'{{"command": "echo {stream_calls}"}}'}
        ])

    streamer._stream_with_empty_retry = fake_stream  # type: ignore[method-assign]
    streamer._make_max_rounds_summary = AsyncMock(return_value="alt summary")  # type: ignore[method-assign]

    async def fake_execute(*, tool_calls, **kwargs):
        tc = tool_calls[0]
        if tc["name"] == "bash":
            return (
                [{"role": "tool", "content": "Error: Command blocked", "tool_call_id": tc["id"]}],
                {tc["id"]},
                {tc["id"]},
                set(),
                False,
            )
        return (
            [{"role": "tool", "content": "Error: boom", "tool_call_id": tc["id"]}],
            {tc["id"]},
            set(),
            set(),
            False,
        )

    streamer._execute_tools = fake_execute  # type: ignore[method-assign]

    result = await streamer._run_tool_loop(
        agent_id="a1",
        provider=_FakeProvider(),
        provider_name="fake",
        messages=[{"role": "user", "content": "hi"}],
        tools=None,
        on_delta=None,
        on_tool_call=AsyncMock(),
        max_tool_rounds=12,
    )
    assert stream_calls == 6
    assert result["stall_break"] is True


# ═══════════════════════════════════════════════════════════════════════════
# 2. P0-4: Prevent module_visual -> unit downgrade bypass in delivery gate
# ═══════════════════════════════════════════════════════════════════════════


@pytest.mark.asyncio
async def test_p0_4_prior_module_visual_fail_blocks_unit_downgrade_even_with_unrelated_waiver(m03_env):
    """复现 m03 绕过：module_visual 失败后降档 unit PASS + 无关后端任务 waiver → 必须拦截。"""
    conn = m03_env["conn"]
    await conn.execute(
        "INSERT INTO tasks (id, project_id, title, description, creator_id, "
        "status, policy_id, created_at, updated_at, evidence, is_archived) "
        "VALUES ('t-be', ?, 'backend', '', ?, 'closed', 'generic_tests', 1, 1, '{}', 0)",
        [PROJECT_ID, COORD_ID],
    )
    await conn.commit()

    # 无关后端任务 t-be 签发 waiver（模拟 m03 的 bff61fef）—— 不得放行视觉降档！
    await attestation_service.create(
        PROJECT_ID,
        agent_id=CEO_ID,
        kind="waiver",
        task_id="t-be",
        command_or_url="waive_attestation: backend QA workaround",
    )

    # 先跑一轮 module_visual 失败
    s_vis, _ = await verifier_svc.create_session(
        project_id=PROJECT_ID, caller_id=CEO_ID, scope="Full UI", gate_kind="module_visual"
    )
    assert s_vis is not None
    await verifier_svc.finalize_session(
        PROJECT_ID, s_vis["id"], status="failed", verdict="FAIL", summary="aborted"
    )

    # 降档为 unit PASS（无浏览器凭证）
    s_unit, _ = await verifier_svc.create_session(
        project_id=PROJECT_ID, caller_id=CEO_ID, scope="Downgraded unit", gate_kind="unit"
    )
    assert s_unit is not None
    await verifier_svc.finalize_session(
        PROJECT_ID,
        s_unit["id"],
        status="passed",
        verdict="PASS",
        summary="pytest ok",
        verified_commit_sha="sha-main-001",
    )

    blockers = await verifier_svc.delivery_verifier_blockers(PROJECT_ID)
    assert any(b["code"] == verifier_svc.POLICY_VERIFIER_GATE_DOWNGRADE for b in blockers)

    res = await mark_delivery_complete_tool(
        MarkDeliveryCompleteParams(), agent_id=CEO_ID, workspace=m03_env["main_ws"]
    )
    assert res.success is False
    assert "module_visual" in (res.error or "")


@pytest.mark.asyncio
async def test_p0_4_visual_policy_task_blocks_unit_and_auto_without_browser_att(m03_env):
    """项目有 ui_browser_e2e 任务但从未跑 module_visual，直接跑 unit / 无浏览器 auto PASS → 必须拦截。"""
    conn = m03_env["conn"]
    await conn.execute(
        "INSERT INTO tasks (id, project_id, title, description, creator_id, "
        "status, policy_id, created_at, updated_at, evidence, is_archived) "
        "VALUES ('t-ui', ?, 'console', '', ?, 'closed', 'ui_browser_e2e', 1, 1, '{}', 0)",
        [PROJECT_ID, COORD_ID],
    )
    await conn.commit()

    # 1) unit PASS → 拦截
    s_unit, _ = await verifier_svc.create_session(
        project_id=PROJECT_ID, caller_id=CEO_ID, scope="Unit only", gate_kind="unit"
    )
    assert s_unit is not None
    await verifier_svc.finalize_session(
        PROJECT_ID, s_unit["id"], status="passed", verdict="PASS", summary="unit ok"
    )
    blockers = await verifier_svc.delivery_verifier_blockers(PROJECT_ID)
    assert any(b["code"] == verifier_svc.POLICY_VERIFIER_GATE_DOWNGRADE for b in blockers)

    # 2) auto PASS 但只有 test_run 凭证（0 条 browse_e2e）→ 同样拦截
    s_auto, _ = await verifier_svc.create_session(
        project_id=PROJECT_ID, caller_id=CEO_ID, scope="Auto no browser", gate_kind="auto"
    )
    assert s_auto is not None
    vid = verifier_svc.make_verifier_agent_id(s_auto["id"])
    test_att = await attestation_service.create(
        PROJECT_ID,
        agent_id=vid,
        kind="test_run",
        command_or_url="pytest",
        exit_code=0,
        workspace=m03_env["main_ws"],
    )
    await verifier_svc.finalize_session(
        PROJECT_ID,
        s_auto["id"],
        status="passed",
        verdict="PASS",
        summary="auto unit only",
        attestation_ids=[test_att],
    )
    blockers2 = await verifier_svc.delivery_verifier_blockers(PROJECT_ID)
    assert any(b["code"] == verifier_svc.POLICY_VERIFIER_GATE_DOWNGRADE for b in blockers2)

    # 3) auto PASS 携带绿灯 browse_e2e 凭证 → 放行
    s_auto_ok, _ = await verifier_svc.create_session(
        project_id=PROJECT_ID, caller_id=CEO_ID, scope="Auto with browse", gate_kind="auto"
    )
    assert s_auto_ok is not None
    vid2 = verifier_svc.make_verifier_agent_id(s_auto_ok["id"])
    browse_att = await attestation_service.create(
        PROJECT_ID,
        agent_id=vid2,
        kind="browse_e2e",
        command_or_url="http://127.0.0.1:8000",
        exit_code=0,
        workspace=m03_env["main_ws"],
        console_errors=0,
    )
    await verifier_svc.finalize_session(
        PROJECT_ID,
        s_auto_ok["id"],
        status="passed",
        verdict="PASS",
        summary="auto browser ok",
        attestation_ids=[browse_att],
    )
    assert await verifier_svc.delivery_verifier_blockers(PROJECT_ID) == []


@pytest.mark.asyncio
async def test_p0_4_same_commit_module_visual_pass_and_explicit_waiver_unblock(m03_env):
    """同提交 module_visual PASS 后补跑 unit PASS 放行；提交漂移则拦截；显式项目级 waiver 放行。"""
    s_vis, _ = await verifier_svc.create_session(
        project_id=PROJECT_ID, caller_id=CEO_ID, scope="Visual", gate_kind="module_visual"
    )
    assert s_vis is not None
    await verifier_svc.finalize_session(
        PROJECT_ID,
        s_vis["id"],
        status="passed",
        verdict="PASS",
        summary="visual green",
        verified_commit_sha="aaa111222333",
    )

    # 同提交补跑 unit PASS → 放行
    s_unit_same, _ = await verifier_svc.create_session(
        project_id=PROJECT_ID, caller_id=CEO_ID, scope="Unit same sha", gate_kind="unit"
    )
    assert s_unit_same is not None
    await verifier_svc.finalize_session(
        PROJECT_ID,
        s_unit_same["id"],
        status="passed",
        verdict="PASS",
        summary="unit green",
        verified_commit_sha="aaa111222333",
    )
    assert await verifier_svc.delivery_verifier_blockers(PROJECT_ID) == []

    # 新提交 bbb444 只跑 unit PASS（旧 visual 在 aaa111）→ 拦截
    s_unit_new, _ = await verifier_svc.create_session(
        project_id=PROJECT_ID, caller_id=CEO_ID, scope="Unit new sha", gate_kind="unit"
    )
    assert s_unit_new is not None
    await verifier_svc.finalize_session(
        PROJECT_ID,
        s_unit_new["id"],
        status="passed",
        verdict="PASS",
        summary="unit green on new head",
        verified_commit_sha="bbb444555666",
    )
    blockers = await verifier_svc.delivery_verifier_blockers(PROJECT_ID)
    assert any(b["code"] == verifier_svc.POLICY_VERIFIER_GATE_DOWNGRADE for b in blockers)

    # 显式项目级 waiver（task_id=None）→ 放行
    await attestation_service.create(
        PROJECT_ID,
        agent_id=CEO_ID,
        kind="waiver",
        task_id=None,
        command_or_url="waive_attestation: explicit visual gate waiver",
    )
    assert await verifier_svc.delivery_verifier_blockers(PROJECT_ID) == []


@pytest.mark.asyncio
async def test_p0_4_pure_backend_unit_project_unblocked(m03_env):
    """纯后端 unit 项目无历史 module_visual 且无视觉任务 → unit PASS 正常放行。"""
    conn = m03_env["conn"]
    await conn.execute(
        "INSERT INTO tasks (id, project_id, title, description, creator_id, "
        "status, policy_id, created_at, updated_at, evidence, is_archived) "
        "VALUES ('t-api', ?, 'api', '', ?, 'closed', 'generic_tests', 1, 1, '{}', 0)",
        [PROJECT_ID, COORD_ID],
    )
    await conn.commit()

    s_u, _ = await verifier_svc.create_session(
        project_id=PROJECT_ID, caller_id=CEO_ID, scope="Backend unit", gate_kind="unit"
    )
    assert s_u is not None
    await verifier_svc.finalize_session(
        PROJECT_ID, s_u["id"], status="passed", verdict="PASS", summary="green"
    )
    assert await verifier_svc.delivery_verifier_blockers(PROJECT_ID) == []
    res = await mark_delivery_complete_tool(
        MarkDeliveryCompleteParams(), agent_id=CEO_ID, workspace=m03_env["main_ws"]
    )
    assert res.success is True, res.error


# ═══════════════════════════════════════════════════════════════════════════
# 3. P1-2: Verifier incremental usage flush & R11 verifier_sessions check
# ═══════════════════════════════════════════════════════════════════════════


@pytest.mark.asyncio
async def test_p1_2_verifier_incremental_usage_flush_survives_cancel(m03_env):
    """Verifier 中途被 CancelledError 打断时，已跑轮次必须全部增量落库且零双计。"""
    session, err = await verifier_svc.create_session(
        project_id=PROJECT_ID,
        caller_id=CEO_ID,
        scope="Cancel mid-stream usage test",
        gate_kind="unit",
    )
    assert err is None and session is not None
    sid = session["id"]

    async def fake_stream(self, *, usage_sink=None, **kw):
        assert usage_sink is not None
        now = int(time.time() * 1000)
        usage_sink({"input": 1000, "output": 100, "cache_read": 0, "cache_creation": 0, "total": 1100, "ts": now})
        await asyncio.sleep(0.02)
        usage_sink({"input": 500, "output": 80, "cache_read": 900, "cache_creation": 0, "total": 580, "ts": now + 10})
        await asyncio.sleep(0.02)
        usage_sink({"input": 300, "output": 60, "cache_read": 1200, "cache_creation": 0, "total": 360, "ts": now + 20})
        # 模拟重启/停止中途取消，不等待返回
        raise asyncio.CancelledError()

    qa_model = {"id": "m-qa", "model_id": "deepseek-v4.1-flash", "provider_type": "openai"}
    with (
        patch("hiveweave.services.verifier.get_main_head_sha", AsyncMock(return_value="sha123")),
        patch("hiveweave.tools.verifier_tools._resolve_verifier_model_config", AsyncMock(return_value=qa_model)),
        patch("hiveweave.llm.streamer.Streamer.stream", fake_stream),
    ):
        with pytest.raises(asyncio.CancelledError):
            await _run_verifier_loop(
                project_id=PROJECT_ID,
                session_id=sid,
                caller_id=CEO_ID,
                main_ws=m03_env["main_ws"],
                tool_executor=MagicMock(),
            )

    rows = await project_db.query_by_project(
        PROJECT_ID,
        "SELECT agent_id, request_type, input_tokens, output_tokens, cache_read_tokens, cold_start "
        "FROM llm_usage WHERE request_type = 'verifier' ORDER BY created_at ASC",
        [],
    )
    assert len(rows) == 3
    assert all(r["agent_id"] == CEO_ID for r in rows)
    assert [r["input_tokens"] for r in rows] == [1000, 500, 300]
    assert [r["cold_start"] for r in rows] == [1, 0, 0]


@pytest.mark.asyncio
async def test_p1_2_verifier_multi_batch_flushes_without_double_counting(m03_env):
    """Verifier 跨恢复续跑多批 stream 时每轮仅落库 1 次，零双计。"""
    session, err = await verifier_svc.create_session(
        project_id=PROJECT_ID,
        caller_id=CEO_ID,
        scope="Multi-batch usage test",
        gate_kind="unit",
        baseline_commit_sha="aaa111222333",
    )
    assert err is None and session is not None
    sid = session["id"]
    vid = verifier_svc.make_verifier_agent_id(sid)
    good_att = await attestation_service.create(
        PROJECT_ID,
        agent_id=vid,
        kind="test_run",
        command_or_url="pytest",
        exit_code=0,
        workspace=m03_env["main_ws"],
        commit_hash="aaa111222333",
        stdout="2 passed in 0.1s",
    )

    batch_no = {"n": 0}

    async def fake_stream(self, *, on_tool_call, usage_sink=None, **kw):
        assert usage_sink is not None
        batch_no["n"] += 1
        base_ts = int(time.time() * 1000) + batch_no["n"] * 100
        usage_sink({"input": 200 * batch_no["n"], "output": 20, "cache_read": 0 if batch_no["n"] == 1 else 100, "cache_creation": 0, "total": 220, "ts": base_ts})
        usage_sink({"input": 100, "output": 10, "cache_read": 200, "cache_creation": 0, "total": 110, "ts": base_ts + 5})
        if batch_no["n"] == 1:
            return {"status": "ok", "content": "plain text", "tool_turn_messages": []}
        res = await on_tool_call(
            "verifier_finish",
            json.dumps({"verdict": "PASS", "summary": "all green", "attestationIds": [good_att]}),
            "tc-ok",
        )
        assert res["success"] and res["end_turn"]
        return {"status": "ok", "content": "done"}

    qa_model = {"id": "m-qa", "model_id": "qa-model", "provider_type": "openai"}
    with (
        patch("hiveweave.services.verifier.get_main_head_sha", AsyncMock(return_value="aaa111222333")),
        patch("hiveweave.tools.verifier_tools._resolve_verifier_model_config", AsyncMock(return_value=qa_model)),
        patch("hiveweave.llm.streamer.Streamer.stream", fake_stream),
    ):
        ok, _, state = await _run_verifier_loop(
            project_id=PROJECT_ID,
            session_id=sid,
            caller_id=CEO_ID,
            main_ws=m03_env["main_ws"],
            tool_executor=MagicMock(),
        )

    assert ok is True and state is OFFTURN_STATE.VERIFIER_PASS
    rows = await project_db.query_by_project(
        PROJECT_ID,
        "SELECT input_tokens, cold_start FROM llm_usage WHERE request_type = 'verifier' ORDER BY created_at ASC",
        [],
    )
    assert len(rows) == 4
    assert [r["cold_start"] for r in rows] == [1, 0, 0, 0]


def _load_regression_check_module():
    script_path = (
        Path(__file__).resolve().parents[3]
        / "skills"
        / "platform-issue-research"
        / "regression_check.py"
    )
    spec = importlib.util.spec_from_file_location("regression_check_mod", script_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _seed_minimal_regression_db(db_path: Path, *, with_verifier_table: bool) -> None:
    con = sqlite3.connect(str(db_path))
    try:
        con.executescript(
            """
            CREATE TABLE agents (id TEXT PRIMARY KEY, name TEXT);
            CREATE TABLE agent_runs (
                id TEXT PRIMARY KEY, agent_id TEXT, status TEXT,
                actual_llm_calls INTEGER DEFAULT 0, error_reason TEXT,
                started_at INTEGER, ended_at INTEGER,
                empty_stream INTEGER DEFAULT 0, cache_verdict TEXT
            );
            CREATE TABLE run_steps (
                id TEXT PRIMARY KEY, run_id TEXT, tool_name TEXT,
                status TEXT, error TEXT
            );
            CREATE TABLE llm_usage (
                id TEXT PRIMARY KEY, agent_id TEXT, run_id TEXT,
                request_type TEXT, input_tokens INTEGER DEFAULT 0,
                output_tokens INTEGER DEFAULT 0, cache_read_tokens INTEGER DEFAULT 0,
                cache_creation_tokens INTEGER DEFAULT 0,
                creation_unreported INTEGER DEFAULT 0, created_at INTEGER
            );
            CREATE TABLE memories (
                id TEXT PRIMARY KEY, type TEXT, content TEXT, metadata TEXT
            );
            """
        )
        if with_verifier_table:
            con.execute(
                """
                CREATE TABLE verifier_sessions (
                    id TEXT PRIMARY KEY, project_id TEXT, caller_id TEXT,
                    status TEXT, gate_kind TEXT, created_at INTEGER,
                    updated_at INTEGER, completed_at INTEGER
                )
                """
            )
        con.commit()
    finally:
        con.close()


def test_p1_2_regression_check_r11_catches_zero_usage_verifier_and_stays_legacy_safe():
    """R11 捕获 >10s 零 verifier 账的 verifier_sessions（不被 compaction 掩护），且兼容无表老库。"""
    mod = _load_regression_check_module()
    with tempfile.TemporaryDirectory() as tmpdir:
        # 1) 有 verifier_sessions 表：1 条正常、1 条 93s 零 verifier 账（窗内混入 compaction 行）
        db_new = Path(tmpdir) / "new.db"
        _seed_minimal_regression_db(db_new, with_verifier_table=True)
        con = sqlite3.connect(str(db_new))
        try:
            t0 = 1_700_000_000_000
            con.execute(
                "INSERT INTO verifier_sessions VALUES ('aaaa1111-0000', 'p1', 'c1', 'passed', 'unit', ?, ?, ?)",
                (t0, t0 + 50_000, t0 + 50_000),
            )
            con.execute(
                "INSERT INTO llm_usage (id, agent_id, run_id, request_type, input_tokens, created_at) "
                "VALUES ('u1', 'c1', NULL, 'verifier', 100, ?)",
                (t0 + 5_000,),
            )
            con.execute(
                "INSERT INTO verifier_sessions VALUES ('e69764c9-0000', 'p1', 'c1', 'failed', 'unit', ?, ?, ?)",
                (t0 + 100_000, t0 + 193_000, t0 + 193_000),
            )
            # 同一时间窗内的 compaction_memory 不得掩盖 verifier 零账
            con.execute(
                "INSERT INTO llm_usage (id, agent_id, run_id, request_type, input_tokens, created_at) "
                "VALUES ('u2', 'c1', NULL, 'compaction_memory', 500, ?)",
                (t0 + 120_000,),
            )
            # 瞬时失败（<=10s）不误报
            con.execute(
                "INSERT INTO verifier_sessions VALUES ('short111-0000', 'p1', 'c1', 'failed', 'unit', ?, ?, ?)",
                (t0 + 300_000, t0 + 302_000, t0 + 302_000),
            )
            con.commit()
        finally:
            con.close()

        results = {chk["id"]: (val, ok, note) for chk, val, ok, _expr, note in mod.run_checks(str(db_new))}
        val, ok, note = results["R11"]
        assert val == 1 and ok is False
        assert "e69764c9(failed)" in note
        assert "1/2" in note

        # 2) 无 verifier_sessions 表的历史库 → 不报错且 R11=0 PASS
        db_old = Path(tmpdir) / "legacy.db"
        _seed_minimal_regression_db(db_old, with_verifier_table=False)
        results_old = {chk["id"]: (val, ok, note) for chk, val, ok, _expr, note in mod.run_checks(str(db_old))}
        val_old, ok_old, _note_old = results_old["R11"]
        assert val_old == 0 and ok_old is True


# ═══════════════════════════════════════════════════════════════════════════
# 4. P1-3: Verifier fact_bus broadcast + wait_on(kind="fact") bare UUID guard
# ═══════════════════════════════════════════════════════════════════════════


def test_p1_3_validate_fact_wait_ref_and_matching():
    """纯函数校验：拒裸 UUID / 裸 '*' / 空前缀；规范化 verifier:<id> 并支持匹配。"""
    bare_uuid = "c93ade8f-bd4a-40fd-bdaf-7facf34155cc"
    bare_hex = "c93ade8fbd4a40fdbdaf7facf34155cc"

    err1, ref1 = validate_fact_wait_ref(bare_uuid)
    assert err1 is not None and ref1 == ""
    assert f"verifier.completed:{bare_uuid}" in err1
    assert "kind='task'" in err1

    err2, ref2 = validate_fact_wait_ref(bare_hex)
    assert err2 is not None and ref2 == ""

    err3, _ = validate_fact_wait_ref("*")
    assert err3 is not None

    err4, _ = validate_fact_wait_ref(":abc")
    assert err4 is not None

    ok_err, norm = validate_fact_wait_ref(f"verifier:{bare_uuid}")
    assert ok_err is None
    assert norm == f"verifier.completed:{bare_uuid}"

    ok_err2, norm2 = validate_fact_wait_ref(f"verifier.completed:{bare_uuid}")
    assert ok_err2 is None
    assert norm2 == f"verifier.completed:{bare_uuid}"

    assert _fact_ref_matches(bare_uuid, "verifier.completed", bare_uuid) is False
    assert _fact_ref_matches(f"verifier:{bare_uuid}", "verifier.completed", bare_uuid) is True
    assert _fact_ref_matches(f"verifier.completed:{bare_uuid[:8]}", "verifier.completed", bare_uuid) is True
    assert _fact_ref_matches("verifier.completed", "verifier.completed", bare_uuid) is True


@pytest.mark.asyncio
async def test_p1_3_wait_on_rejects_bare_uuid_and_accepts_verifier_prefix(m03_env, monkeypatch):
    """wait_on(kind="fact") 入口拒绝裸 UUID 并给处方；verifier:<id> 规范化落库。"""
    monkeypatch.setenv("HIVEWEAVE_TURN_EXIT_MODE", "auto")
    ctx = SimpleNamespace(project_id=PROJECT_ID)
    bare_uuid = "c93ade8f-bd4a-40fd-bdaf-7facf34155cc"

    r_bad = await wait_on_tool(
        WaitOnParams(refs=[{"kind": "fact", "ref": bare_uuid}]),
        COORD_ID,
        m03_env["main_ws"],
        ctx=ctx,
    )
    assert r_bad.success is False
    assert r_bad.fact == "bad_args"
    assert f"verifier.completed:{bare_uuid}" in (r_bad.error or "")
    assert r_bad.extra.get("remedy")
    assert await wait_contract_service.list_active(PROJECT_ID, COORD_ID) == []

    # 直接调用 replace_waits 也不允许持久化裸 UUID
    created_bad = await wait_contract_service.replace_waits(
        PROJECT_ID,
        COORD_ID,
        [WaitingOnItem(kind="fact", ref=bare_uuid)],
        phase="waiting",
    )
    assert created_bad == []

    # 使用 verifier:<uuid> 注册合法等待 → 自动规范化为 verifier.completed:<uuid>
    r_ok = await wait_on_tool(
        WaitOnParams(refs=[{"kind": "fact", "ref": f"verifier:{bare_uuid}"}]),
        COORD_ID,
        m03_env["main_ws"],
        ctx=ctx,
    )
    assert r_ok.success is True, r_ok.error
    waits = await wait_contract_service.list_active(PROJECT_ID, COORD_ID)
    assert len(waits) == 1
    assert waits[0]["kind"] == "fact"
    assert waits[0]["ref"] == f"verifier.completed:{bare_uuid}"


@pytest.mark.asyncio
async def test_p1_3_finalize_session_publishes_fact_and_wakes_non_caller(m03_env, monkeypatch):
    """finalize_session 广播 verifier.completed 到 fact_bus，立即唤醒非调用方等待者。"""
    monkeypatch.setenv("HIVEWEAVE_TURN_EXIT_MODE", "auto")
    session, err = await verifier_svc.create_session(
        project_id=PROJECT_ID,
        caller_id=CEO_ID,
        scope="Main visual check",
        gate_kind="module_visual",
    )
    assert err is None and session is not None
    sid = session["id"]

    # 非调用方（青鸾）挂起等待 verifier:<sid>
    r_wait = await wait_on_tool(
        WaitOnParams(refs=[{"kind": "fact", "ref": f"verifier:{sid}"}]),
        COORD_ID,
        m03_env["main_ws"],
        ctx=SimpleNamespace(project_id=PROJECT_ID),
    )
    assert r_wait.success is True

    # 订阅 fact_bus 转发到 wake_fact_waiters（与 game_time.ensure_fact_wake_subscription 同链路）
    wake_tasks: list[asyncio.Task] = []

    def _sub(fact: fact_bus.Fact) -> None:
        if fact.project_id:
            wake_tasks.append(
                asyncio.get_running_loop().create_task(
                    wake_fact_waiters(
                        fact.project_id,
                        fact.kind,
                        fact.subject,
                        value=str((fact.payload or {}).get("value") or ""),
                        verified_by=fact.source,
                        verified_at=fact.verified_at,
                    )
                )
            )

    fact_bus.subscribe(_sub)

    await verifier_svc.finalize_session(
        PROJECT_ID,
        sid,
        status="passed",
        verdict="PASS",
        summary="all browser checks green",
        verified_commit_sha="deadbeef1234",
    )
    if wake_tasks:
        await asyncio.gather(*wake_tasks)

    # 1) fact_bus 收到结构化事件
    facts = fact_bus.recent_facts(verifier_svc.VERIFIER_COMPLETED_FACT_KIND)
    assert len(facts) == 1
    ev = facts[0]
    assert ev.subject == sid
    assert ev.project_id == PROJECT_ID
    assert ev.payload["session_id"] == sid
    assert ev.payload["status"] == "passed"
    assert ev.payload["verdict"] == "PASS"

    # 2) 非调用方等待已被清除且收到 [FACT_OBSERVED] 唤醒信
    assert await wait_contract_service.list_active(PROJECT_ID, COORD_ID) == []
    from hiveweave.services.inbox import InboxService

    msgs = await InboxService().get_pending_messages(COORD_ID)
    assert any(
        "[FACT_OBSERVED]" in str(m.get("message") or m.get("content") or "")
        and sid in str(m.get("message") or m.get("content") or "")
        for m in msgs
    )


@pytest.mark.asyncio
async def test_p1_3_all_terminal_verifier_statuses_emit_fact_and_short_circuit(m03_env, monkeypatch):
    """全部 4 种终态均发 fact_bus；对已终态会话后置挂 wait_on 立即短路唤醒。"""
    monkeypatch.setenv("HIVEWEAVE_TURN_EXIT_MODE", "auto")
    for status, verdict in (
        ("passed", "PASS"),
        ("failed", "FAIL"),
        ("escalated", "FAIL"),
        ("cancelled", None),
    ):
        s, err = await verifier_svc.create_session(
            project_id=PROJECT_ID, caller_id=CEO_ID, scope=f"Case {status}"
        )
        assert err is None and s is not None
        await verifier_svc.finalize_session(
            PROJECT_ID, s["id"], status=status, verdict=verdict, summary=status
        )
        last = fact_bus.recent_facts(verifier_svc.VERIFIER_COMPLETED_FACT_KIND)[-1]
        assert last.subject == s["id"]
        assert last.payload["status"] == status
        assert last.payload["verdict"] == verdict

    # 对最后一个已终态会话后置挂 wait_on → 立即短路清等待并投递 [FACT_OBSERVED]
    finished_sid = fact_bus.recent_facts(verifier_svc.VERIFIER_COMPLETED_FACT_KIND)[-1].subject
    with patch("hiveweave.agents.trigger.trigger_subordinate", AsyncMock()) as mock_trig:
        r_late = await wait_on_tool(
            WaitOnParams(refs=[{"kind": "fact", "ref": f"verifier.completed:{finished_sid}"}]),
            COORD_ID,
            m03_env["main_ws"],
            ctx=SimpleNamespace(project_id=PROJECT_ID),
        )
        assert r_late.success is True
        mock_trig.assert_awaited_once_with(COORD_ID)
    assert await wait_contract_service.list_active(PROJECT_ID, COORD_ID) == []
