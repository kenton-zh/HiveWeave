"""MAIN 临时 Verifier + 点对点打回闭环综合测试。

覆盖 7 个核心契约：
1. 正向一次通过（tier=qa 模型路由、无绿灯 MAIN 凭证硬拒 PASS、合法凭证放行、零常驻节点）
2. 点对点打回闭环（verifier_bounce 不唤醒统筹者 → 作者 reply_verifier 内联自动合入 MAIN → 唤醒 Verifier 复测 PASS）
3. 合并冲突自愈（reply_verifier 冲突时不唤醒统筹者、保持 waiting_author 并指导 git_worktree_sync）
4. 轮次上限熔断（达 max_fix_rounds 自动转 escalated 并附 baseline/merged commits）
5. 作者 cannotFixReason 逃生、超时收割（reap_expired_verifier_bounces）与重启恢复（recover_verifier_sessions）
6. MAIN 单实例串行锁与 mark_delivery_complete 交付阻断（IN_FLIGHT / UNRESOLVED_FAIL / REQUIRED / docs 豁免 / PASS 放行）
7. 瞬态 Verifier 权限与能力硬隔离（禁 write/edit/merge/hire/waive，允许只读与 MAIN 测试/浏览）
"""

from __future__ import annotations

import asyncio
import json
import tempfile
import time
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from hiveweave.db import project as project_db
from hiveweave.services import verifier as verifier_svc
from hiveweave.services.agent_router import agent_router
from hiveweave.services.attestation import attestation_service
from hiveweave.services.offturn import OFFTURN_STATE
from hiveweave.services.permission import permission_service
from hiveweave.services.policy import Capability, has_capability, policy_service
from hiveweave.tools.misc_tools import (
    MarkDeliveryCompleteParams,
    mark_delivery_complete_tool,
)
from hiveweave.tools.result import ToolResult
from hiveweave.tools.verifier_tools import (
    ReplyVerifierParams,
    RunVerifierParams,
    _run_verifier_loop,
    reply_verifier_tool,
    run_verifier_tool,
)

PROJECT_ID = "proj-ephemeral-verifier"
CEO_ID = "ver-test-ceo-0001"
COORD_ID = "ver-test-coord-0001"
AUTHOR_ID = "ver-test-author-0001"
AUTHOR_SHORT = "A101"


@pytest.fixture
async def v_env():
    """真实 tmp 工作区 + 真 per-project SQLite DB，隔离全局缓存。"""
    with tempfile.TemporaryDirectory() as tmpdir:
        main_ws = str(Path(tmpdir).resolve())
        author_wt = str((Path(tmpdir) / ".hiveweave" / "worktrees" / AUTHOR_SHORT).resolve())
        Path(author_wt).mkdir(parents=True, exist_ok=True)
        (Path(main_ws) / "instruction.md").write_text(
            "# Spec\n- GET /health must return {\"status\": \"OK\"}\n",
            encoding="utf-8",
        )

        async def fake_get_project_workspace(pid: str):
            return main_ws if pid == PROJECT_ID else None

        async def fake_get_agent_project_id(aid: str):
            if aid in (CEO_ID, COORD_ID, AUTHOR_ID):
                return PROJECT_ID
            return agent_router.get_project_id(aid)

        from hiveweave.services.agent_router import AgentRoute

        # 注册正式路由，便于 get_agent_by_id / OrgService 走真实 per-project DB
        agent_router.register(AgentRoute(
            agent_id=CEO_ID, project_id=PROJECT_ID, workspace_path=main_ws,
            short_id="A001", name="归零", role="ceo", status="active",
        ))
        agent_router.register(AgentRoute(
            agent_id=COORD_ID, project_id=PROJECT_ID, workspace_path=main_ws,
            short_id="A002", name="铆钉", role="技术负责人", status="active",
        ))
        agent_router.register(AgentRoute(
            agent_id=AUTHOR_ID, project_id=PROJECT_ID, workspace_path=author_wt,
            short_id=AUTHOR_SHORT, name="北仓", role="对象API工程师", status="active",
        ))

        with (
            patch("hiveweave.db.meta.get_project_workspace", fake_get_project_workspace),
        ):
            conn = await project_db.ensure_project_db(main_ws)
            now_ms = int(time.time() * 1000)
            for row in (
                (CEO_ID, PROJECT_ID, "归零", "A001", "ceo", "coordinator", "readonly", "active", None, main_ws),
                (COORD_ID, PROJECT_ID, "铆钉", "A002", "技术负责人", "coordinator", "readwrite", "active", CEO_ID, main_ws),
                (AUTHOR_ID, PROJECT_ID, "北仓", AUTHOR_SHORT, "对象API工程师", "executor", "readwrite", "active", COORD_ID, author_wt),
            ):
                await conn.execute(
                    "INSERT INTO agents (id, project_id, name, short_id, role, "
                    "permission_type, permission_mode, status, parent_id, workspace_path, "
                    "created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    [*row, now_ms, now_ms],
                )
            await conn.commit()

            yield {
                "project_id": PROJECT_ID,
                "main_ws": main_ws,
                "author_wt": author_wt,
                "conn": conn,
            }

        # 清理正式路由与 DB 连接（Windows 安全关闭）
        for aid in (CEO_ID, COORD_ID, AUTHOR_ID):
            agent_router.unregister(aid)
            project_db._agent_cache.pop(aid, None)
        async with project_db._ensure_lock:
            cached = project_db._cache.pop(main_ws, None)
        if cached is not None:
            try:
                await cached.close()
            except Exception:
                pass


# ── 1. 权限与策略硬隔离测试 ──────────────────────────────────

@pytest.mark.asyncio
async def test_verifier_transient_identity_capabilities_and_isolation(v_env):
    vid = verifier_svc.make_verifier_agent_id("12345678-abcd-ef00-0000-000000000000")
    agent_router.register_transient(vid, PROJECT_ID)
    try:
        from hiveweave.db import meta as meta_db

        virtual = await meta_db.get_agent_by_id(vid)
        assert virtual is not None
        assert virtual["role_family"] == "verifier"
        assert has_capability(virtual, Capability.SOURCE_READ)
        assert has_capability(virtual, Capability.TEST_RUN)
        assert has_capability(virtual, Capability.BROWSER_ACCEPTANCE)
        assert not has_capability(virtual, Capability.SOURCE_WRITE)
        assert not has_capability(virtual, Capability.MERGE)
        assert not has_capability(virtual, Capability.DISPATCH)
        assert not has_capability(virtual, Capability.STAFFING)

        # 严禁改码/合并/招人/豁免/普通消息
        for forbidden in (
            "write_file",
            "edit_file",
            "apply_patch",
            "git_worktree_merge",
            "hire_agent",
            "waive_attestation",
            "send_message",
            "run_verifier",
            "reply_verifier",
        ):
            decision, _ = await permission_service.evaluate_detailed(vid, forbidden, {})
            assert decision == "deny", f"Verifier 不应被允许调用 {forbidden}"

        # 允许只读与 MAIN 验收工具
        for allowed in ("read_file", "grep", "run_tests", "browse_main"):
            decision, reason = await permission_service.evaluate_detailed(vid, allowed, {})
            assert decision == "allow", f"Verifier 应允许 {allowed}, got {decision}: {reason}"

        # 普通 agent 严禁直接调用 Verifier 内部协议工具
        ceo_row = await meta_db.get_agent_by_id(CEO_ID)
        assert policy_service.hard_check(ceo_row, "verifier_bounce", {}) is not None
        assert policy_service.hard_check(ceo_row, "verifier_finish", {}) is not None
        # CEO 可调 run_verifier，executor 不可调 run_verifier，executor 可调 reply_verifier
        assert policy_service.hard_check(ceo_row, "run_verifier", {}) is None
        author_row = await meta_db.get_agent_by_id(AUTHOR_ID)
        assert policy_service.hard_check(author_row, "run_verifier", {}) is not None
        assert policy_service.hard_check(author_row, "reply_verifier", {}) is None
    finally:
        agent_router.unregister_transient(vid)


# ── 2. 正向一次通过 + PASS 凭证硬门（无凭证/错人/旧提交拒收）──

@pytest.mark.asyncio
async def test_verifier_pass_gate_and_single_round_pass(v_env):
    session, err = await verifier_svc.create_session(
        project_id=PROJECT_ID,
        caller_id=CEO_ID,
        scope="Milestone 1: health endpoint",
        gate_kind="unit",
        baseline_commit_sha="aaa111222333",
        max_fix_rounds=2,
    )
    assert err is None and session is not None
    sid = session["id"]
    vid = verifier_svc.make_verifier_agent_id(sid)

    # 造两条凭证：一条归属作者（不能冒充独立验收），一条归属 Verifier 在旧 commit，一条合法最新 MAIN
    author_att = await attestation_service.create(
        PROJECT_ID,
        agent_id=AUTHOR_ID,
        kind="test_run",
        command_or_url="pytest",
        exit_code=0,
        workspace=v_env["author_wt"],
        commit_hash="aaa111222333",
        stdout="1 passed in 0.1s",
    )
    stale_att = await attestation_service.create(
        PROJECT_ID,
        agent_id=vid,
        kind="test_run",
        command_or_url="pytest",
        exit_code=0,
        workspace=v_env["main_ws"],
        commit_hash="old000000000",
        stdout="1 passed in 0.1s",
    )
    good_att = await attestation_service.create(
        PROJECT_ID,
        agent_id=vid,
        kind="test_run",
        command_or_url="pytest tests/smoke",
        exit_code=0,
        workspace=v_env["main_ws"],
        commit_hash="aaa111222333",
        stdout="3 passed in 0.2s",
    )

    call_log: list[dict] = []

    async def fake_stream(self, *, agent_id, messages, model_config, tools, on_tool_call, **kw):
        # 1) 空凭证 PASS → 硬拒
        r1 = await on_tool_call("verifier_finish", json.dumps({"verdict": "PASS", "summary": "ok"}), "tc1")
        call_log.append(r1)
        assert not r1["success"] and not r1["end_turn"]
        # 2) 用实现者凭证冒充 → 硬拒
        r2 = await on_tool_call("verifier_finish", json.dumps({"verdict": "PASS", "summary": "ok", "attestationIds": [author_att]}), "tc2")
        call_log.append(r2)
        assert not r2["success"] and "归属" in r2["content"]
        # 3) 用旧 commit 凭证 → 硬拒
        r3 = await on_tool_call("verifier_finish", json.dumps({"verdict": "PASS", "summary": "ok", "attestationIds": [stale_att]}), "tc3")
        call_log.append(r3)
        assert not r3["success"] and "旧提交" in r3["content"]
        # 4) 用最新 MAIN HEAD 绿灯凭证 → 通过
        r4 = await on_tool_call("verifier_finish", json.dumps({"verdict": "PASS", "summary": "All green", "attestationIds": [good_att]}), "tc4")
        call_log.append(r4)
        assert r4["success"] and r4["end_turn"]
        return {"status": "ok", "content": "done"}

    qa_model = {"id": "m-qa", "model_id": "qa-model", "provider_type": "openai"}
    with (
        patch("hiveweave.services.verifier.get_main_head_sha", AsyncMock(return_value="aaa111222333")),
        patch("hiveweave.tools.verifier_tools._resolve_verifier_model_config", AsyncMock(return_value=qa_model)),
        patch("hiveweave.llm.streamer.Streamer.stream", fake_stream),
    ):
        ok, payload, state = await _run_verifier_loop(
            project_id=PROJECT_ID,
            session_id=sid,
            caller_id=CEO_ID,
            main_ws=v_env["main_ws"],
            tool_executor=MagicMock(),
        )

    assert ok is True
    assert state is OFFTURN_STATE.VERIFIER_PASS
    assert good_att in payload
    final = await verifier_svc.get_session(PROJECT_ID, sid)
    assert final is not None and final["status"] == "passed" and final["verdict"] == "PASS"

    # 组织树零新增常驻角色（仍是 3 人）
    agents = await project_db.query_by_project(PROJECT_ID, "SELECT id FROM agents", [])
    assert len(agents) == 3


# ── 3. 点对点打回闭环 + 自动合并 + 零中层打扰 ──────────────────

@pytest.mark.asyncio
async def test_peer_bounce_auto_merge_and_reverify_without_waking_coordinator(v_env):
    manifest = await verifier_svc.build_author_manifest(PROJECT_ID)
    session, err = await verifier_svc.create_session(
        project_id=PROJECT_ID,
        caller_id=COORD_ID,
        scope="Milestone 1: S3 API",
        gate_kind="unit",
        author_manifest=manifest,
        baseline_commit_sha="base11111111",
        max_fix_rounds=2,
    )
    assert err is None and session is not None
    sid = session["id"]
    vid = verifier_svc.make_verifier_agent_id(sid)

    head_state = {"sha": "base11111111"}
    inbox_sent: list[dict] = []
    round_counter = {"n": 0}

    async def fake_head(_ws):
        return head_state["sha"]

    async def fake_inbox_send(self, **kwargs):
        inbox_sent.append(kwargs)
        return {"id": "msg-1"}

    async def fake_stream(self, *, agent_id, messages, model_config, tools, on_tool_call, **kw):
        round_counter["n"] += 1
        if round_counter["n"] == 1:
            # 第 1 轮：发现缺陷，点对点打回给北仓
            res = await on_tool_call(
                "verifier_bounce",
                json.dumps({
                    "author": "北仓",
                    "symptoms": "GET /health returns 500",
                    "reproCmd": "pytest tests/test_health.py",
                    "expected": "200 OK {\"status\":\"OK\"}",
                    "actual": "500 KeyError",
                }),
                "tc-bounce",
            )
            assert res["success"] and res["end_turn"]
            return {"status": "ok", "content": "bounced"}
        # 第 2 轮（作者修复自动合入后）：在新 MAIN HEAD 复测并 PASS
        assert any("Author Fix Landed on MAIN" in str(m.get("content", "")) for m in messages)
        green_att = await attestation_service.create(
            PROJECT_ID,
            agent_id=vid,
            kind="test_run",
            command_or_url="pytest tests/test_health.py",
            exit_code=0,
            workspace=v_env["main_ws"],
            commit_hash=head_state["sha"],
            stdout="2 passed in 0.15s",
        )
        res = await on_tool_call(
            "verifier_finish",
            json.dumps({
                "verdict": "PASS",
                "summary": "Re-verified after peer fix; all green.",
                "attestationIds": [green_att],
            }),
            "tc-pass",
        )
        assert res["success"] and res["end_turn"]
        return {"status": "ok", "content": "passed"}

    async def fake_author_fix_when_bounced():
        # 等待 Verifier 进入 waiting_author
        for _ in range(50):
            cur = await verifier_svc.get_session(PROJECT_ID, sid)
            if cur and cur["status"] == "waiting_author":
                break
            await asyncio.sleep(0.02)

        # 确认只给作者发了消息，COORD_ID 收到 0 条消息！
        assert len(inbox_sent) == 1
        assert inbox_sent[0]["to_agent_id"] == AUTHOR_ID
        assert "[VERIFIER BOUNCE · round 1/2]" in inbox_sent[0]["message"]

        # 作者在自己 worktree 跑单测拿绿灯凭证
        author_att = await attestation_service.create(
            PROJECT_ID,
            agent_id=AUTHOR_ID,
            kind="test_run",
            command_or_url="pytest tests/test_health.py",
            exit_code=0,
            workspace=v_env["author_wt"],
            commit_hash="fixcommit222",
            stdout="1 passed in 0.08s",
        )

        # 模拟先撞一次合并冲突 → 确认不唤醒统筹者且留在 waiting_author
        with (
            patch("hiveweave.services.git_worktree.git_cmd._git", AsyncMock(return_value=(True, ""))),
            patch("hiveweave.services.worktree_review.worktree_commits_ahead", AsyncMock(return_value=1)),
            patch("hiveweave.tools.misc_tools.git_worktree_merge_tool", AsyncMock(return_value=ToolResult.err("CONFLICT in app.py"))),
        ):
            conflict_res = await reply_verifier_tool(
                ReplyVerifierParams(
                    sessionId=sid,
                    summary="fix health handler",
                    testAttestationId=author_att,
                ),
                agent_id=AUTHOR_ID,
                workspace=v_env["author_wt"],
            )
            assert not conflict_res.success
            assert "git_worktree_sync" in (conflict_res.error or "")
            still = await verifier_svc.get_session(PROJECT_ID, sid)
            assert still is not None and still["status"] == "waiting_author"
            assert len(inbox_sent) == 1  # 仍未唤醒统筹者

        # 解决冲突后再次 reply_verifier → 自动合入 MAIN 并唤醒 Verifier
        async def fake_clean_merge(params, *, agent_id, workspace, ctx=None):
            assert agent_id == COORD_ID  # 以统筹者授权上下文合并
            assert params.branch_name == AUTHOR_SHORT
            head_state["sha"] = "merged333333"
            return ToolResult.ok("Merged cleanly.")

        with (
            patch("hiveweave.services.git_worktree.git_cmd._git", AsyncMock(return_value=(True, ""))),
            patch("hiveweave.services.worktree_review.worktree_commits_ahead", AsyncMock(return_value=1)),
            patch("hiveweave.tools.misc_tools.git_worktree_merge_tool", fake_clean_merge),
            patch("hiveweave.services.verifier.get_commit_diff_stat", AsyncMock(return_value=" app.py | 2 +-")),
        ):
            ok_res = await reply_verifier_tool(
                ReplyVerifierParams(
                    sessionId=sid,
                    summary="resolved conflict & fixed /health",
                    testAttestationId=author_att,
                ),
                agent_id=AUTHOR_ID,
                workspace=v_env["author_wt"],
            )
            assert ok_res.success
            assert "merged333333" in ok_res.output

    qa_model = {"id": "m-qa", "model_id": "qa-model", "provider_type": "openai"}
    with (
        patch("hiveweave.services.verifier.get_main_head_sha", fake_head),
        patch("hiveweave.tools.verifier_tools._resolve_verifier_model_config", AsyncMock(return_value=qa_model)),
        patch("hiveweave.llm.streamer.Streamer.stream", fake_stream),
        patch("hiveweave.services.inbox.InboxService.send_message", fake_inbox_send),
    ):
        ver_task = asyncio.create_task(
            _run_verifier_loop(
                project_id=PROJECT_ID,
                session_id=sid,
                caller_id=COORD_ID,
                main_ws=v_env["main_ws"],
                tool_executor=MagicMock(),
            )
        )
        await fake_author_fix_when_bounced()
        ok, payload, state = await ver_task

    assert ok is True
    assert state is OFFTURN_STATE.VERIFIER_PASS
    assert round_counter["n"] == 2
    assert "merged333333" in payload
    assert "Peer fix rounds: 1/2" in payload
    # 全过程统筹者未收到任何中间唤醒
    assert all(m["to_agent_id"] != COORD_ID for m in inbox_sent)


# ── 4. 轮次上限熔断 + cannotFixReason 逃生 + 超时/重启恢复 ────

@pytest.mark.asyncio
async def test_round_cap_escalation_and_cannot_fix_and_timeout_recovery(v_env):
    manifest = await verifier_svc.build_author_manifest(PROJECT_ID)

    # 4a. max_fix_rounds=0 → 首次 bounce 直接熔断升级
    s0, _ = await verifier_svc.create_session(
        project_id=PROJECT_ID,
        caller_id=COORD_ID,
        scope="Zero-round check",
        author_manifest=manifest,
        max_fix_rounds=0,
    )
    assert s0 is not None

    async def fake_stream_bounce(self, *, on_tool_call, **kw):
        r = await on_tool_call(
            "verifier_bounce",
            json.dumps({
                "author": AUTHOR_SHORT,
                "symptoms": "broken",
                "reproCmd": "pytest",
                "expected": "pass",
                "actual": "fail",
            }),
            "tc-b0",
        )
        assert r["end_turn"]
        return {"status": "ok", "content": "escalated"}

    qa_model = {"id": "m-qa", "model_id": "qa-model", "provider_type": "openai"}
    with (
        patch("hiveweave.services.verifier.get_main_head_sha", AsyncMock(return_value="sha000")),
        patch("hiveweave.tools.verifier_tools._resolve_verifier_model_config", AsyncMock(return_value=qa_model)),
        patch("hiveweave.llm.streamer.Streamer.stream", fake_stream_bounce),
    ):
        ok, payload, state = await _run_verifier_loop(
            project_id=PROJECT_ID,
            session_id=s0["id"],
            caller_id=COORD_ID,
            main_ws=v_env["main_ws"],
            tool_executor=MagicMock(),
        )
    assert ok is False and state is OFFTURN_STATE.VERIFIER_ESCALATED
    assert "上限" in payload

    # 4b. 作者 cannotFixReason 立即升级
    s1, _ = await verifier_svc.create_session(
        project_id=PROJECT_ID,
        caller_id=COORD_ID,
        scope="Cannot-fix escape",
        author_manifest=manifest,
        max_fix_rounds=2,
    )
    assert s1 is not None
    await verifier_svc.record_bounce(
        PROJECT_ID,
        s1["id"],
        author_id=AUTHOR_ID,
        author_name="北仓",
        bounce_packet={"symptoms": "spec conflict"},
        bounce_deadline_at=int(time.time() * 1000) + 60_000,
    )
    esc_notified: list[str] = []

    async def fake_deliver(agent_id, job_id, body, **kw):
        esc_notified.append(f"{agent_id}:{body}")

    with patch("hiveweave.services.offturn.deliver", fake_deliver):
        cf_res = await reply_verifier_tool(
            ReplyVerifierParams(
                sessionId=s1["id"][:10],  # 前缀匹配
                cannotFixReason="instruction.md 与 design.md 协议冲突，需架构师裁决",
            ),
            agent_id=AUTHOR_ID,
            workspace=v_env["author_wt"],
        )
    assert cf_res.success
    s1_after = await verifier_svc.get_session(PROJECT_ID, s1["id"])
    assert s1_after is not None and s1_after["status"] == "escalated"
    assert len(esc_notified) == 1 and COORD_ID in esc_notified[0]

    # 4c. 超时收割（reap_expired_verifier_bounces）
    s2, _ = await verifier_svc.create_session(
        project_id=PROJECT_ID,
        caller_id=COORD_ID,
        scope="Timeout test",
        max_fix_rounds=2,
    )
    assert s2 is not None
    await verifier_svc.record_bounce(
        PROJECT_ID,
        s2["id"],
        author_id=AUTHOR_ID,
        author_name="北仓",
        bounce_packet={"symptoms": "hang"},
        bounce_deadline_at=int(time.time() * 1000) - 1000,  # 已过期
    )
    esc_notified.clear()
    with patch("hiveweave.services.offturn.deliver", fake_deliver):
        reaped = await verifier_svc.reap_expired_verifier_bounces(PROJECT_ID)
    assert reaped == 1
    s2_after = await verifier_svc.get_session(PROJECT_ID, s2["id"])
    assert s2_after is not None and s2_after["status"] == "escalated"
    assert len(esc_notified) == 1

    # 4d. 重启恢复（中断的 verifying 会话安全收口）
    s3, _ = await verifier_svc.create_session(
        project_id=PROJECT_ID,
        caller_id=COORD_ID,
        scope="Restart recovery test",
    )
    assert s3 is not None
    esc_notified.clear()
    with patch("hiveweave.services.offturn.deliver", fake_deliver):
        rec = await verifier_svc.recover_verifier_sessions(PROJECT_ID)
    assert rec == 1
    s3_after = await verifier_svc.get_session(PROJECT_ID, s3["id"])
    assert s3_after is not None and s3_after["status"] == "failed"
    assert len(esc_notified) == 1


# ── 5. MAIN 串行锁与 mark_delivery_complete 交付门禁 ──────────

@pytest.mark.asyncio
async def test_serial_lock_and_delivery_complete_gate(v_env):
    conn = v_env["conn"]

    # 仅存在 docs_only 任务 → 不强制要求 run_verifier，直接允许 mark_delivery_complete
    await conn.execute(
        "INSERT INTO tasks (id, project_id, title, description, creator_id, "
        "status, policy_id, created_at, updated_at, evidence, is_archived) "
        "VALUES ('t-doc', ?, 'docs', '', ?, 'closed', 'docs_only', 1, 1, '{}', 0)",
        [PROJECT_ID, CEO_ID],
    )
    await conn.commit()
    res_doc = await mark_delivery_complete_tool(
        MarkDeliveryCompleteParams(), agent_id=CEO_ID, workspace=v_env["main_ws"]
    )
    assert res_doc.success, f"纯文档项目不应被 VERIFIER_REQUIRED 拦截: {res_doc.error}"

    # 新增一条已闭环代码任务（policy_id='generic_tests'），未跑 Verifier → 阻断！
    await conn.execute(
        "INSERT INTO tasks (id, project_id, title, description, creator_id, "
        "status, policy_id, created_at, updated_at, evidence, is_archived) "
        "VALUES ('t-code', ?, 'api', '', ?, 'closed', 'generic_tests', 1, 1, '{}', 0)",
        [PROJECT_ID, COORD_ID],
    )
    await conn.commit()
    res_req = await mark_delivery_complete_tool(
        MarkDeliveryCompleteParams(), agent_id=CEO_ID, workspace=v_env["main_ws"]
    )
    assert not res_req.success
    assert "run_verifier" in (res_req.error or "")

    # 启动第一个活跃 Verifier → 第二个并发 run_verifier 被串行锁拒，且交付被 IN_FLIGHT 阻断
    s1, err1 = await verifier_svc.create_session(
        project_id=PROJECT_ID, caller_id=COORD_ID, scope="M1"
    )
    assert err1 is None and s1 is not None
    s2, err2 = await verifier_svc.create_session(
        project_id=PROJECT_ID, caller_id=CEO_ID, scope="M2"
    )
    assert s2 is None and err2 and "串行" in err2

    res_inflight = await mark_delivery_complete_tool(
        MarkDeliveryCompleteParams(), agent_id=CEO_ID, workspace=v_env["main_ws"]
    )
    assert not res_inflight.success and "进行中" in (res_inflight.error or "")

    # 收口为 failed → 仍阻断
    await verifier_svc.finalize_session(
        PROJECT_ID, s1["id"], status="failed", verdict="FAIL", summary="failed"
    )
    res_fail = await mark_delivery_complete_tool(
        MarkDeliveryCompleteParams(), agent_id=CEO_ID, workspace=v_env["main_ws"]
    )
    assert not res_fail.success and "未通过" in (res_fail.error or "")

    # 新建会话并收口为 passed → mark_delivery_complete 放行！
    s3, _ = await verifier_svc.create_session(
        project_id=PROJECT_ID, caller_id=COORD_ID, scope="M1 rerun"
    )
    assert s3 is not None
    await verifier_svc.finalize_session(
        PROJECT_ID, s3["id"], status="passed", verdict="PASS", summary="green"
    )
    res_pass = await mark_delivery_complete_tool(
        MarkDeliveryCompleteParams(), agent_id=CEO_ID, workspace=v_env["main_ws"]
    )
    assert res_pass.success, f"VERIFIER PASS 后交付应放行: {res_pass.error}"


# ── 6. run_verifier_tool 离轮即时返回契约 ────────────────────

@pytest.mark.asyncio
async def test_run_verifier_tool_returns_offturn_waiting_on(v_env):
    captured: dict = {}

    def fake_start_offturn_job(**kwargs):
        captured.update(kwargs)
        return "bg-ver-123456789abc"

    with (
        patch("hiveweave.services.offturn.start_offturn_job", fake_start_offturn_job),
        patch("hiveweave.services.verifier.get_main_head_sha", AsyncMock(return_value="head123456")),
    ):
        res = await run_verifier_tool(
            RunVerifierParams(
                scope="Milestone 1",
                acceptanceCriteria=["GET /health == 200"],
                gateKind="unit",
                maxFixRounds=2,
            ),
            agent_id=COORD_ID,
            workspace=v_env["main_ws"],
        )

    assert res.success, res.error
    assert captured["kind"] == "verifier"
    assert captured["agent_id"] == COORD_ID
    assert res.extra.get("job_id") == "bg-ver-123456789abc"
    assert res.extra.get("session_id")
    session = await verifier_svc.get_session(PROJECT_ID, res.extra["session_id"])
    assert session is not None and session["job_id"] == "bg-ver-123456789abc"


# ── 7. stall_break 恢复续跑 & 真实原因透传回归 ─────────────────

@pytest.mark.asyncio
async def test_verifier_recovers_from_stall_break_and_passes(v_env):
    """stall_break 不再直接把 Verifier 判死：保留历史、剥离 round 字段并续跑至 PASS。"""
    session, err = await verifier_svc.create_session(
        project_id=PROJECT_ID,
        caller_id=CEO_ID,
        scope="Milestone recovery",
        gate_kind="unit",
        baseline_commit_sha="aaa111222333",
        max_fix_rounds=2,
    )
    assert err is None and session is not None
    sid = session["id"]
    vid = verifier_svc.make_verifier_agent_id(sid)

    good_att = await attestation_service.create(
        PROJECT_ID,
        agent_id=vid,
        kind="test_run",
        command_or_url="pytest tests/",
        exit_code=0,
        workspace=v_env["main_ws"],
        commit_hash="aaa111222333",
        stdout="10 passed",
    )

    seen_calls: list[list[dict]] = []

    async def fake_stream(self, *, agent_id, messages, model_config, tools, on_tool_call, **kw):
        seen_calls.append(list(messages))
        if len(seen_calls) == 1:
            return {
                "status": "ok",
                "content": "[STALL BREAK] 连续 1 轮工具调用失败",
                "stall_break": True,
                "stall_reason": "tool_failed",
                "tool_turn_messages": [
                    {"role": "assistant", "content": "checking", "round": 0},
                    {"role": "tool", "tool_call_id": "t1", "content": "exit 1", "round": 0},
                    {"role": "assistant", "content": "[STALL BREAK]", "round": 1},
                ],
            }
        # 第二轮续跑应看到保留的历史（无侧信道 round 字段）与 recovery 提示
        assert all("round" not in m for m in messages)
        assert "VERIFIER RECOVERY 1/3" in messages[-1]["content"]
        assert "stall_break (reason=tool_failed)" in messages[-1]["content"]
        r = await on_tool_call(
            "verifier_finish",
            json.dumps({"verdict": "PASS", "summary": "Recovered and green", "attestationIds": [good_att]}),
            "tc-pass",
        )
        assert r["success"] and r["end_turn"]
        return {"status": "ok", "content": "done"}

    qa_model = {"id": "m-qa", "model_id": "qa-model", "provider_type": "openai"}
    with (
        patch("hiveweave.services.verifier.get_main_head_sha", AsyncMock(return_value="aaa111222333")),
        patch("hiveweave.tools.verifier_tools._resolve_verifier_model_config", AsyncMock(return_value=qa_model)),
        patch("hiveweave.llm.streamer.Streamer.stream", fake_stream),
    ):
        ok, payload, state = await _run_verifier_loop(
            project_id=PROJECT_ID,
            session_id=sid,
            caller_id=CEO_ID,
            main_ws=v_env["main_ws"],
            tool_executor=MagicMock(),
        )

    assert ok is True
    assert state == OFFTURN_STATE.VERIFIER_PASS
    assert len(seen_calls) == 2
    assert "Recovered and green" in payload


@pytest.mark.asyncio
async def test_verifier_stall_break_exhaustion_reports_reason(v_env):
    """连续 stall_break 耗尽续跑次数后，verdict_summary 须保留 stall_break 真实原因。"""
    session, err = await verifier_svc.create_session(
        project_id=PROJECT_ID,
        caller_id=CEO_ID,
        scope="Milestone stall exhaust",
        gate_kind="unit",
        baseline_commit_sha="aaa111222333",
        max_fix_rounds=1,
    )
    assert err is None and session is not None
    sid = session["id"]
    calls = 0

    async def fake_stream(self, *, agent_id, messages, model_config, tools, on_tool_call, **kw):
        nonlocal calls
        calls += 1
        return {
            "status": "ok",
            "content": "[STALL BREAK]",
            "stall_break": True,
            "stall_reason": "blocked",
            "tool_turn_messages": [{"role": "assistant", "content": "[STALL BREAK]", "round": 0}],
        }

    qa_model = {"id": "m-qa", "model_id": "qa-model", "provider_type": "openai"}
    with (
        patch("hiveweave.services.verifier.get_main_head_sha", AsyncMock(return_value="aaa111222333")),
        patch("hiveweave.tools.verifier_tools._resolve_verifier_model_config", AsyncMock(return_value=qa_model)),
        patch("hiveweave.llm.streamer.Streamer.stream", fake_stream),
    ):
        ok, payload, state = await _run_verifier_loop(
            project_id=PROJECT_ID,
            session_id=sid,
            caller_id=CEO_ID,
            main_ws=v_env["main_ws"],
            tool_executor=MagicMock(),
        )

    assert ok is False
    assert state == OFFTURN_STATE.VERIFIER_FAIL
    assert calls == 4  # 1 initial + 3 recovery nudges
    assert "stall_break (reason=blocked)" in payload
