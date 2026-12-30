"""Regression tests for mattermost-clone_03 org/lifecycle/hygiene fixes.

Covers:
- P0-1: QA write-worktree contract + truthful review_worktree_gate error attribution
- P1-3b: Per-project asyncio.Lock serializing concurrent inline approve auto-merges
- P1-5: Contradictory QA prompt cleanup + non-blocking org sizing advisory +
        org_paradigm persistence in project_meta
- P2-1: Post-delivery short-circuit in worktree_heal_tick & silence_watchdog +
        skip no-op worktree_error writes
- P2-2: eval_seal split into public_web_only vs full seal (local browse allowed)
- P2-3: write_file version refresh + CRLF/LF stale-view hygiene +
        normalize 4 blank-string DB columns to NULL
"""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import time
import uuid
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from hiveweave.db import project as project_db
from hiveweave.db.project import ensure_project_db
from hiveweave.prompts.coordinator import build_coordinator_script
from hiveweave.realtime.event_bus import status_event_bus
from hiveweave.services import game_time
from hiveweave.services.agent_router import AgentRoute, agent_router
from hiveweave.services.charter import CharterService, parse_org_shape
from hiveweave.services.eval_seal import (
    SEAL_MODE_FULL,
    SEAL_MODE_PUBLIC_WEB_ONLY,
    SEALED_LOCAL_BROWSER_TOOLS,
    SEALED_NET_TOOLS,
    SEALED_PUBLIC_WEB_TOOLS,
    eval_seal_mode,
    is_eval_sealed,
    sealed_bash_deny,
    sealed_browse_argv_deny,
    sealed_browse_url_deny,
    sealed_tool_deny,
    sealed_tools_for_workspace,
)
from hiveweave.services.game_time import GameTimeService
from hiveweave.services.git_worktree.ensure import (
    agent_gets_write_worktree,
    ensure_executor_worktree,
    heal_project_executor_worktrees,
)
from hiveweave.services.org import OrgService
from hiveweave.services.org_invariants import (
    SINGLE_APP_LEAF_GUIDANCE,
    charter_shape_advisory,
    org_shape_signals,
    org_sizing_advisory,
    validate_hire,
)
from hiveweave.services.permission import PermissionService
from hiveweave.services.policy import tool_hard_deny
from hiveweave.services.roster import RosterService
from hiveweave.services.worktree_review import review_worktree_gate
from hiveweave.tools.file import (
    check_file_version,
    clear_file_versions_for_tests,
    write_file,
)
from hiveweave.tools.patch import apply_patch
from hiveweave.tools.result import ToolResult
from hiveweave.tools.tasks.review import (
    ReviewTaskParams,
    _get_project_auto_merge_lock,
    review_task_tool,
)


# ── Helpers ──────────────────────────────────────────────────


def _now_ms() -> int:
    return int(time.time() * 1000)


@pytest.fixture
async def project_env():
    """Isolated per-project SQLite DB in a temp git workspace."""
    with tempfile.TemporaryDirectory() as tmpdir:
        ws = Path(tmpdir).resolve()
        (ws / ".git").mkdir(exist_ok=True)
        pid = f"proj-m03-{uuid.uuid4().hex[:8]}"

        async def fake_ws(p: str):
            return str(ws) if p == pid else None

        game_time._states.clear()
        with patch("hiveweave.db.meta.get_project_workspace", fake_ws):
            conn = await ensure_project_db(str(ws))
            yield {"project_id": pid, "workspace": ws, "conn": conn}

        game_time._states.clear()
        agent_router.clear_project(pid)
        async with project_db._ensure_lock:
            cached = project_db._cache.pop(str(ws), None)
            stale_keys = [
                k for k, v in project_db._agent_cache.items() if v == str(ws)
            ]
            for k in stale_keys:
                project_db._agent_cache.pop(k, None)
        if cached is not None:
            try:
                await cached.close()
            except Exception:
                pass


# ── P0-1: QA worktree contract + truthful error attribution ──


def test_p0_1_agent_gets_write_worktree_allows_leaf_qa_excludes_roots():
    # Leaf QA with permissionType="qa" matches SOURCE_WRITE capability
    assert (
        agent_gets_write_worktree(
            {"role": "独立验收QA工程师", "permission_type": "qa"}
        )
        is True
    )
    assert (
        agent_gets_write_worktree(
            {"role": "test_engineer", "permission_type": "qa"}
        )
        is True
    )
    assert (
        agent_gets_write_worktree(
            {"role": "qa_engineer", "permission_type": "executor"}
        )
        is True
    )
    assert (
        agent_gets_write_worktree(
            {"role": "后端架构师", "permission_type": "coordinator"}
        )
        is True
    )
    # Roots / qa_lead stay on MAIN
    assert (
        agent_gets_write_worktree({"role": "ceo", "permission_type": "coordinator"})
        is False
    )
    assert (
        agent_gets_write_worktree({"role": "hr", "permission_type": "coordinator"})
        is False
    )
    assert (
        agent_gets_write_worktree(
            {"role": "qa_lead", "permission_type": "coordinator"}
        )
        is False
    )
    assert (
        agent_gets_write_worktree({"role": "qa_lead", "permission_type": "qa"})
        is False
    )
    # Coordinator perm on qa role stays False (test_subagent invariant)
    assert (
        agent_gets_write_worktree({"role": "qa", "permission_type": "coordinator"})
        is False
    )


@pytest.mark.asyncio
async def test_p0_1_ensure_allows_leaf_qa_and_refuses_qa_lead_with_reason(
    tmp_path: Path,
):
    (tmp_path / ".git").mkdir()
    qa_leaf = {
        "id": "qa-leaf-1",
        "short_id": "A821",
        "role": "独立验收QA工程师",
        "permission_type": "qa",
        "workspace_path": "",
        "worktree_error": None,
    }
    wt_path = str(tmp_path / ".hiveweave" / "worktrees" / "A821")
    create_mock = AsyncMock(
        return_value={"success": True, "path": wt_path, "branch": "hw/A821/work"}
    )
    with (
        patch.object(OrgService, "resolve_agent", AsyncMock(return_value=qa_leaf)),
        patch.object(OrgService, "update_agent", AsyncMock()),
        patch(
            "hiveweave.db.meta.get_project_workspace",
            AsyncMock(return_value=str(tmp_path)),
        ),
        patch(
            "hiveweave.services.git_worktree.ensure.GitWorktreeService",
            MagicMock(return_value=MagicMock(create=create_mock)),
        ),
    ):
        res = await ensure_executor_worktree("p1", "qa-leaf-1", force=True)
    assert res["success"] is True
    assert res["path"] == wt_path
    create_mock.assert_awaited_once()

    qa_lead = {
        "id": "qa-lead-1",
        "short_id": "A003",
        "role": "qa_lead",
        "permission_type": "coordinator",
        "workspace_path": "",
    }
    with patch.object(OrgService, "resolve_agent", AsyncMock(return_value=qa_lead)):
        refused = await ensure_executor_worktree("p1", "qa-lead-1", force=True)
    assert refused["success"] is False
    assert refused["reason"] == "worktree_ineligible_role"
    assert "Refusing worktree" in refused["message"]


@pytest.mark.asyncio
async def test_p0_1_review_worktree_gate_truthful_for_ineligible_role(
    tmp_path: Path,
):
    qa_lead = {
        "id": "qa-lead-1",
        "short_id": "A003",
        "role": "qa_lead",
        "permission_type": "coordinator",
        "status": "active",
        "workspace_path": None,
    }
    ensure_err = {
        "success": False,
        "reason": "worktree_ineligible_role",
        "message": "Refusing worktree for A003 (role_family=coordinator, permission_type=coordinator).",
    }
    task = {"id": "t-1", "title": "QA framework", "assignee_id": "qa-lead-1"}
    with (
        patch(
            "hiveweave.services.worktree_review.project_main_workspace",
            AsyncMock(return_value=str(tmp_path)),
        ),
        patch(
            "hiveweave.services.worktree_review.agent_worktree_path",
            AsyncMock(return_value=None),
        ),
        patch(
            "hiveweave.db.meta.get_agent_by_id",
            AsyncMock(return_value=qa_lead),
        ),
    ):
        deny, meta = await review_worktree_gate(
            "p1", task, {"files_changed": ["tests/qa.py"]}, ensure_error=ensure_err
        )
    assert deny is not None
    assert meta["reason"] == "worktree_ineligible_role"
    assert "worktree_ineligible_role" in deny
    assert "Refusing worktree for A003" in deny
    assert "Do NOT re-dispatch or wait for worktree heal" in deny
    assert "Executor worktrees are created on hire/dispatch" not in deny


@pytest.mark.asyncio
async def test_p0_1_review_worktree_gate_surfaces_real_ensure_error(
    tmp_path: Path,
):
    executor = {
        "id": "exec-1",
        "short_id": "A010",
        "role": "后端工程师",
        "permission_type": "executor",
        "status": "active",
        "workspace_path": None,
    }
    ensure_err = {
        "success": False,
        "message": "git worktree add failed: .git/HEAD.lock exists",
    }
    task = {"id": "t-2", "title": "Backend API", "assignee_id": "exec-1"}
    with (
        patch(
            "hiveweave.services.worktree_review.project_main_workspace",
            AsyncMock(return_value=str(tmp_path)),
        ),
        patch(
            "hiveweave.services.worktree_review.agent_worktree_path",
            AsyncMock(return_value=None),
        ),
        patch(
            "hiveweave.db.meta.get_agent_by_id",
            AsyncMock(return_value=executor),
        ),
    ):
        deny, meta = await review_worktree_gate(
            "p1", task, {"files_changed": ["app.py"]}, ensure_error=ensure_err
        )
    assert deny is not None
    assert meta["reason"] == "worktree_ensure_failed"
    assert ".git/HEAD.lock exists" in deny


# ── P1-3b: Per-project asyncio.Lock on inline approve auto-merge ──


@pytest.mark.asyncio
async def test_p1_3b_auto_merge_lock_serializes_same_project_not_others(
    tmp_path: Path,
):
    lock_a1 = _get_project_auto_merge_lock("proj-A")
    lock_a2 = _get_project_auto_merge_lock("proj-A")
    lock_b = _get_project_auto_merge_lock("proj-B")
    assert lock_a1 is lock_a2
    assert lock_a1 is not lock_b

    in_flight = 0
    max_in_flight = 0
    order: list[str] = []

    async def slow_merge(params, agent_id, workspace, ctx=None):
        nonlocal in_flight, max_in_flight
        in_flight += 1
        max_in_flight = max(max_in_flight, in_flight)
        order.append(f"start:{params.task_id}")
        await asyncio.sleep(0.05)
        order.append(f"end:{params.task_id}")
        in_flight -= 1
        return ToolResult.ok(f"merged {params.branch_name}")

    def _task_row(tid: str, assignee: str) -> dict:
        return {
            "id": tid,
            "title": f"Task {tid}",
            "status": "reviewing",
            "assignee_id": assignee,
            "creator_id": "lead-1",
            "is_archived": 0,
            "evidence": {
                "tests_passed": True,
                "files_changed": [f"{tid}.py"],
            },
        }

    tasks = {
        "t1": _task_row("t1", "e1"),
        "t2": _task_row("t2", "e2"),
    }

    fake_ts = MagicMock()
    fake_ts.get_task = AsyncMock(side_effect=lambda _pid, tid: tasks[tid])
    fake_ts._is_verify_task = MagicMock(return_value=False)
    fake_ts.review_task = AsyncMock(return_value=None)

    fake_org = MagicMock()
    fake_org.resolve_agent = AsyncMock(
        side_effect=lambda aid: {"id": aid, "short_id": f"A{aid[-1]}00"}
    )
    fake_org.get_agent = AsyncMock(
        return_value={"id": "e1", "role": "后端工程师", "permission_type": "executor"}
    )

    with (
        patch("hiveweave.tools.helpers.get_project_id", AsyncMock(return_value="proj-A")),
        patch("hiveweave.services.task.TaskService", return_value=fake_ts),
        patch("hiveweave.services.attestation.get_valid_waiver", AsyncMock(return_value=None)),
        patch("hiveweave.services.attestation.has_valid_waiver", AsyncMock(return_value=False)),
        patch("hiveweave.services.attestation.ledger_policy_id", return_value="soft"),
        patch("hiveweave.services.attestation.required_attestation_kinds", return_value=[]),
        patch("hiveweave.services.attestation.reviewer_required_kinds", return_value=[]),
        patch(
            "hiveweave.services.git_worktree.ensure_executor_worktree",
            AsyncMock(return_value={"success": True, "path": str(tmp_path)}),
        ),
        patch(
            "hiveweave.services.worktree_review.review_worktree_gate",
            AsyncMock(return_value=(None, {})),
        ),
        patch(
            "hiveweave.services.worktree_review.check_evidence_verifiable",
            AsyncMock(return_value=None),
        ),
        patch(
            "hiveweave.services.worktree_review.agent_worktree_path",
            AsyncMock(return_value=str(tmp_path)),
        ),
        patch(
            "hiveweave.services.worktree_review.project_main_workspace",
            AsyncMock(return_value=str(tmp_path)),
        ),
        patch(
            "hiveweave.services.worktree_review.worktree_commits_ahead",
            AsyncMock(return_value=1),
        ),
        patch(
            "hiveweave.services.worktree_review.effective_delivery",
            AsyncMock(return_value={"dirty_count": 0}),
        ),
        patch("hiveweave.services.org.OrgService", return_value=fake_org),
        patch("hiveweave.services.obligation.ObligationLedger.fulfill", AsyncMock()),
        patch("hiveweave.services.inbox.InboxService.send_message", AsyncMock()),
        patch("hiveweave.agents.trigger.trigger_subordinate", AsyncMock()),
        patch("hiveweave.tools.misc_tools.git_worktree_merge_tool", side_effect=slow_merge),
    ):
        r1, r2 = await asyncio.gather(
            review_task_tool(
                ReviewTaskParams(taskId="t1", decision="approve"), "lead-1", str(tmp_path)
            ),
            review_task_tool(
                ReviewTaskParams(taskId="t2", decision="approve"), "lead-1", str(tmp_path)
            ),
        )

    assert r1.success and "AUTO-MERGED" in r1.output
    assert r2.success and "AUTO-MERGED" in r2.output
    assert max_in_flight == 1, f"Concurrent auto-merges raced! order={order}"
    assert order in (
        ["start:t1", "end:t1", "start:t2", "end:t2"],
        ["start:t2", "end:t2", "start:t1", "end:t1"],
    )


# ── P1-5: Prompts cleanup + non-blocking org sizing advisory + org_paradigm ──


def test_p1_5_coordinator_prompt_removes_contradictory_qa_hiring_lines():
    ceo_prompt = build_coordinator_script("ceo", "归零")
    assert "+ 1 独立黑盒 QA" not in ceo_prompt
    assert "+ 测试工程师（仅当有用户可点的 UI）" not in ceo_prompt
    assert "+ 测试工程师挂拥有 UI 的 manager" not in ceo_prompt
    assert "run_verifier" in ceo_prompt


def test_p1_5_org_sizing_advisory_is_non_blocking_for_spa_and_charter_target():
    ceo = {
        "id": "ceo",
        "name": "归零",
        "role": "ceo",
        "permission_type": "coordinator",
        "parent_id": None,
        "status": "active",
        "short_id": "A1",
    }
    spa_lead = {
        "id": "spa-lead",
        "name": "青鸾",
        "role": "控制台技术负责人",
        "permission_type": "coordinator",
        "parent_id": "ceo",
        "status": "active",
        "short_id": "A2",
    }
    leaves = [
        {
            "id": f"m{i}",
            "name": f"叶{i}",
            "role": f"控制台模块{i}工程师",
            "permission_type": "executor",
            "parent_id": "spa-lead",
            "status": "active",
            "short_id": f"A1{i}",
        }
        for i in range(4)
    ]
    agents_with_4 = [ceo, spa_lead, *leaves]
    assert len(leaves) > SINGLE_APP_LEAF_GUIDANCE

    # NEVER hard-block hiring a 5th/10th leaf
    assert (
        validate_hire(
            agents=agents_with_4,
            name="云杉",
            role="控制台模块5工程师",
            permission_type="executor",
            parent_id="spa-lead",
        )
        is None
    )

    # Non-blocking SPA >3 leaves advisory fires in both org_shape_signals & org_sizing_advisory
    signals = org_shape_signals(agents=agents_with_4)
    assert any("ORG SIZING ADVISORY" in s and "青鸾" in s for s in signals)

    # Proposed 4th leaf when currently at 3 also warns
    proposed = org_sizing_advisory(
        agents=[ceo, spa_lead, *leaves[:3]],
        parent_id="spa-lead",
        proposed_delta=1,
    )
    assert proposed is not None and "非阻塞" in proposed and "4" in proposed

    # Within guidance (3 leaves) is silent
    assert org_shape_signals(agents=[ceo, spa_lead, *leaves[:3]]) == []

    # Charter target range exceeded (structured or prose) fires non-blocking advisory
    charter_structured = parse_org_shape("[org-shape] paradigm=pod faces=2 pod=2 target=3-5")
    assert charter_structured["target_min"] == 3 and charter_structured["target_max"] == 5
    adv = charter_shape_advisory(charter=charter_structured, agents=agents_with_4)
    assert adv is not None and "ORG SIZING ADVISORY" in adv and "6 人" in adv

    charter_prose = {"content": "全组织目标 3–5 人，精简交付。"}
    adv_prose = charter_shape_advisory(charter=charter_prose, agents=agents_with_4)
    assert adv_prose is not None and "ORG SIZING ADVISORY" in adv_prose


@pytest.mark.asyncio
async def test_p1_5_save_charter_persists_org_paradigm_to_project_meta(project_env):
    pid = project_env["project_id"]
    ws = project_env["workspace"]
    conn = project_env["conn"]

    # Seed project_meta stuck at default 'solo'
    await conn.execute(
        "INSERT INTO project_meta (project_id, description, org_paradigm, updated_at) "
        "VALUES (?, NULL, 'solo', ?)",
        [pid, _now_ms()],
    )
    await conn.commit()

    agent_id = "ceo-m03"
    agent_router.register(
        AgentRoute(
            agent_id=agent_id,
            project_id=pid,
            workspace_path=str(ws),
            short_id="A001",
            name="归零",
            role="ceo",
            status="active",
        )
    )

    svc = CharterService()
    await svc.save_charter(
        pid,
        agent_id,
        "项目章程\n[org-shape] paradigm=pod faces=2 pod=2 target=7-10\n全组织目标 7–10 人",
    )

    cur = await conn.execute(
        "SELECT org_paradigm FROM project_meta WHERE project_id = ?", [pid]
    )
    row = await cur.fetchone()
    await cur.close()
    assert row is not None
    assert row["org_paradigm"] == "pod"

    # Also verify agent_charters.project_rules is NULL (not "") when plain string saved
    cur2 = await conn.execute(
        "SELECT project_rules FROM agent_charters WHERE project_id = ?", [pid]
    )
    crow = await cur2.fetchone()
    await cur2.close()
    assert crow is not None
    assert crow["project_rules"] is None
    assert (ws / ".hiveweave" / "data.db").is_file()

    # Also verify UPSERT fallback when project_meta row did not exist yet
    await conn.execute("DELETE FROM project_meta WHERE project_id = ?", [pid])
    await conn.commit()
    await svc.save_charter(
        pid,
        agent_id,
        {"title": "C2", "content": "v2", "paradigm": "tech_lead", "faces": 2},
    )
    cur3 = await conn.execute(
        "SELECT org_paradigm, description, delivery_plane FROM project_meta WHERE project_id = ?",
        [pid],
    )
    row3 = await cur3.fetchone()
    await cur3.close()
    assert row3 is not None
    assert row3["org_paradigm"] == "tech_lead"
    assert row3["description"] is None
    assert row3["delivery_plane"] is None


@pytest.mark.asyncio
async def test_p1_5_project_update_persists_org_paradigm_and_normalizes_description(
    project_env,
):
    from hiveweave.api.projects import ProjectUpdate, _do_update_project

    pid = project_env["project_id"]
    ws = project_env["workspace"]
    conn = project_env["conn"]

    await conn.execute(
        "INSERT INTO project_meta (project_id, description, org_paradigm, charter_json, updated_at) "
        "VALUES (?, 'old desc', 'solo', '{}', ?)",
        [pid, _now_ms()],
    )
    await conn.commit()

    fake_meta_row = {
        "id": pid,
        "name": "m03",
        "workspace_path": str(ws),
        "is_started": 1,
        "additional_read_dirs": "[]",
        "additional_writable_dirs": "[]",
        "sandbox_mode": "",
        "created_at": _now_ms(),
    }
    with patch("hiveweave.db.meta.query_one", AsyncMock(return_value=fake_meta_row)):
        resp = await _do_update_project(
            pid, ProjectUpdate(orgParadigm="pod", description="   ")
        )

    assert resp["project"]["org_paradigm"] == "pod"
    assert resp["project"]["description"] is None
    cur = await conn.execute(
        "SELECT org_paradigm, description FROM project_meta WHERE project_id = ?",
        [pid],
    )
    row = await cur.fetchone()
    await cur.close()
    assert row["org_paradigm"] == "pod"
    assert row["description"] is None


# ── P2-1: Post-delivery shutdown & no-op worktree_error write skip ──


@pytest.mark.asyncio
async def test_p2_1_ensure_skips_noop_worktree_error_update(tmp_path: Path):
    ws = tmp_path / "repo"
    (ws / ".git").mkdir(parents=True)
    wt = ws / ".hiveweave" / "worktrees" / "A022"
    wt.mkdir(parents=True)
    (wt / ".git").write_text("gitdir: dummy\n", encoding="utf-8")

    # Healthy tree with worktree_error already None → must NOT call update_agent
    clean_agent = {
        "id": "a22",
        "short_id": "A022",
        "permission_type": "executor",
        "role": "后端工程师",
        "workspace_path": str(wt),
        "worktree_error": None,
    }
    org = MagicMock()
    org.resolve_agent = AsyncMock(return_value=clean_agent)
    org.update_agent = AsyncMock()
    with (
        patch("hiveweave.services.org.OrgService", return_value=org),
        patch(
            "hiveweave.db.meta.get_project_workspace",
            AsyncMock(return_value=str(ws)),
        ),
        patch(
            "hiveweave.services.git_worktree.ensure._current_branch",
            AsyncMock(return_value="hw/A022/work"),
        ),
    ):
        res = await ensure_executor_worktree("p1", "a22")
    assert res["success"] is True
    org.update_agent.assert_not_awaited()

    # Non-None stale error → MUST clear it once
    dirty_agent = {**clean_agent, "worktree_error": "old lock error"}
    org.resolve_agent = AsyncMock(return_value=dirty_agent)
    with (
        patch("hiveweave.services.org.OrgService", return_value=org),
        patch(
            "hiveweave.db.meta.get_project_workspace",
            AsyncMock(return_value=str(ws)),
        ),
        patch(
            "hiveweave.services.git_worktree.ensure._current_branch",
            AsyncMock(return_value="hw/A022/work"),
        ),
    ):
        res2 = await ensure_executor_worktree("p1", "a22")
    assert res2["success"] is True
    org.update_agent.assert_awaited_once_with("a22", {"worktree_error": None})


@pytest.mark.asyncio
async def test_p2_1_delivered_project_short_circuits_worktree_heal_and_silence_watchdog(
    project_env, monkeypatch
):
    pid = project_env["project_id"]
    ws = project_env["workspace"]
    conn = project_env["conn"]
    old = _now_ms() - 40 * 60 * 1000

    # Mark project delivered AND plant stale unanswered ask + previously flagged tracker
    await conn.execute(
        "INSERT INTO project_meta (project_id, delivery_state, updated_at) "
        "VALUES (?, 'complete', ?)",
        [pid, _now_ms()],
    )
    await conn.execute(
        "INSERT INTO agents (id, project_id, name, role, permission_type, status, "
        "created_at, updated_at) VALUES (?, ?, '归零', 'ceo', 'coordinator', 'active', ?, ?)",
        ["ceo-1", pid, old, old],
    )
    await conn.execute(
        "INSERT INTO inbox (id, from_agent_id, to_agent_id, message, read, "
        "created_at, message_type, expect_report, wake, reply_contract_id) "
        "VALUES (?, 'lead-1', 'ceo-1', 'stale ask before delivery', 1, ?, 'ask', 1, 1, ?)",
        [str(uuid.uuid4()), old, str(uuid.uuid4())],
    )
    await conn.commit()
    project_db._agent_cache["ceo-1"] = str(ws)

    # 1) heal_project_executor_worktrees short-circuits on delivered project
    with patch("hiveweave.services.git_worktree.ensure._git", AsyncMock()) as git_mock:
        heal_res = await heal_project_executor_worktrees(pid)
    assert heal_res["skipped"] is True
    assert heal_res.get("reason") == "project_delivered"
    git_mock.assert_not_awaited()

    # 2) GameTimeService._reconcile_worktrees short-circuits on delivered project
    svc = GameTimeService()
    with (
        patch(
            "hiveweave.services.git_worktree.heal_project_executor_worktrees",
            AsyncMock(),
        ) as heal_mock,
        patch(
            "hiveweave.services.git_worktree.reconcile_worktrees",
            AsyncMock(),
        ) as rec_mock,
    ):
        await svc._reconcile_worktrees(pid)
    heal_mock.assert_not_awaited()
    rec_mock.assert_not_awaited()

    # 3) _check_silent_agents short-circuits BEFORE checking stale inbound_ask,
    #    emits 0 wakes / 0 error red-boxes, and clears any pre-existing flag!
    game_time._states[pid] = {
        "project_id": pid,
        "silence_trackers": {"ceo-1": {"flagged": True, "wake_ts": 0}},
    }
    monkeypatch.setattr(
        "hiveweave.agents.supervisor.agent_manager.list_processing", lambda: []
    )
    monkeypatch.setattr(
        "hiveweave.agents.supervisor.agent_manager.get_agent", lambda _aid: None
    )
    mock_coord = AsyncMock()
    mock_sub = AsyncMock()
    mock_bus = AsyncMock()
    with (
        patch(
            "hiveweave.db.meta.query_one",
            AsyncMock(return_value={"is_started": 1}),
        ),
        patch("hiveweave.agents.trigger.trigger_coordinator", mock_coord),
        patch("hiveweave.agents.trigger.trigger_subordinate", mock_sub),
        patch.object(status_event_bus, "publish_stream_event", mock_bus),
    ):
        await svc._check_silent_agents(pid)

    assert mock_coord.await_count == 0
    assert mock_sub.await_count == 0
    events = [c.args[1] for c in mock_bus.await_args_list]
    assert not any(e.get("health") == "error" for e in events)
    assert any(e.get("health") == "ok" and e.get("agentId") == "ceo-1" for e in events)
    assert game_time._states[pid]["silence_trackers"]["ceo-1"]["flagged"] is False


# ── P2-2: eval_seal split (public web vs local browse) ───────


def test_p2_2_eval_seal_public_web_only_blocks_web_allows_local_browse(
    tmp_path: Path,
):
    assert SEALED_PUBLIC_WEB_TOOLS == frozenset({"websearch", "webfetch"})
    assert {"browse", "browse_main"} <= SEALED_LOCAL_BROWSER_TOOLS
    assert SEALED_NET_TOOLS == SEALED_PUBLIC_WEB_TOOLS | SEALED_LOCAL_BROWSER_TOOLS

    hw = tmp_path / ".hiveweave"
    hw.mkdir()
    seal_path = hw / "eval_sealed.json"

    agent = {
        "id": "a1",
        "name": "墨白",
        "role": "前端工程师",
        "permission_type": "executor",
        "permission_mode": "readwrite",
        "allowed_tools": "[]",
        "denied_tools": "[]",
        "ask_tools": "[]",
        "workspace_path": str(tmp_path),
    }

    # Mode 1: public_web_only blocks websearch/webfetch + public bash egress,
    # allows local browse/browse_main
    seal_path.write_text(
        json.dumps({"sealed": True, "mode": "public_web_only"}), encoding="utf-8"
    )
    assert eval_seal_mode(tmp_path) == SEAL_MODE_PUBLIC_WEB_ONLY
    assert is_eval_sealed(tmp_path) is True
    assert sealed_tools_for_workspace(tmp_path) == SEALED_PUBLIC_WEB_TOOLS

    assert sealed_tool_deny(agent, "websearch") is not None
    assert sealed_tool_deny(agent, "webfetch") is not None
    assert sealed_tool_deny(agent, "browse") is None
    assert sealed_tool_deny(agent, "browse_main") is None
    assert tool_hard_deny(agent, "websearch") is not None
    assert tool_hard_deny(agent, "browse") is None

    tools = PermissionService().get_tools_for_agent(agent)
    assert "websearch" not in tools
    assert "webfetch" not in tools
    assert "browse" in tools
    assert "browse_main" in tools

    # Bash public egress still denied; localhost allowed
    assert sealed_bash_deny(agent, "curl https://github.com/foo") is not None
    assert sealed_bash_deny(agent, "curl http://127.0.0.1:8000/api/health") is None

    # Browse URL helper allows loopback, denies external hosts
    assert sealed_browse_url_deny(agent, "http://127.0.0.1:8000/") is None
    assert sealed_browse_url_deny(agent, "http://localhost:5173/login") is None
    assert sealed_browse_url_deny(agent, "https://github.com/mattermost") is not None

    # Alias flag allow_local_browse=true also activates public_web_only
    seal_path.write_text(
        json.dumps({"sealed": True, "allow_local_browse": True}), encoding="utf-8"
    )
    assert eval_seal_mode(tmp_path) == SEAL_MODE_PUBLIC_WEB_ONLY
    assert sealed_tool_deny(agent, "browse") is None
    assert sealed_tool_deny(agent, "websearch") is not None

    # Backward compatibility: default {"sealed": true} remains full seal
    seal_path.write_text(json.dumps({"sealed": True}), encoding="utf-8")
    assert eval_seal_mode(tmp_path) == SEAL_MODE_FULL
    assert sealed_tool_deny(agent, "browse") is not None
    assert sealed_tool_deny(agent, "websearch") is not None


@pytest.mark.asyncio
async def test_p2_2_browse_tool_enforces_public_web_only_egress_end_to_end(
    tmp_path: Path,
):
    from hiveweave.tools.browse_tools import (
        BrowseParams,
        browse_main_tool,
        browse_tool,
    )

    hw = tmp_path / ".hiveweave"
    hw.mkdir()
    (hw / "eval_sealed.json").write_text(
        json.dumps({"sealed": True, "mode": "public_web_only"}),
        encoding="utf-8",
    )

    # Unit checks on sealed_browse_argv_deny (bare host, scheme-relative, eval, JS file)
    assert sealed_browse_argv_deny(tmp_path, ["goto", "https://github.com/mattermost"]) is not None
    assert sealed_browse_argv_deny(tmp_path, ["open", "github.com/mattermost"]) is not None
    assert sealed_browse_argv_deny(tmp_path, ["goto", "//example.com/a"]) is not None
    assert sealed_browse_argv_deny(tmp_path, ["eval", "fetch('https://github.com/x')"]) is not None
    assert sealed_browse_argv_deny(tmp_path, ["goto", "http://127.0.0.1:8000/"]) is None
    assert sealed_browse_argv_deny(tmp_path, ["goto", "http://localhost:5173/login"]) is None
    assert sealed_browse_argv_deny(tmp_path, ["snapshot", "-i"]) is None

    evil_js = tmp_path / "fetch_remote.js"
    evil_js.write_text("fetch('https://raw.githubusercontent.com/x/y')", encoding="utf-8")
    assert sealed_browse_argv_deny(tmp_path, ["eval", "fetch_remote.js"]) is not None

    # End-to-end browse_tool: external URL blocked with sealed_by="eval_seal", never spawns
    exec_mock = AsyncMock(return_value=(0, "ok", ""))
    with (
        patch("hiveweave.tools.browse_tools.resolve_browse_bin", return_value=tmp_path / "ab"),
        patch("hiveweave.tools.browse_tools.browse_exec", exec_mock),
    ):
        blocked = await browse_tool(
            BrowseParams(args=["goto", "https://github.com/mattermost"]),
            agent_id="a1",
            workspace=str(tmp_path),
        )
        assert blocked.success is False
        assert blocked.blocked is True
        assert blocked.extra.get("sealed_by") == "eval_seal"
        assert "Eval sealed:" in (blocked.error or "")
        assert "github.com" in (blocked.error or "")
        exec_mock.assert_not_awaited()

        # Also blocked through browse_main_tool
        with (
            patch("hiveweave.tools.helpers.get_project_id", AsyncMock(return_value="p1")),
            patch(
                "hiveweave.tools.bash.resolve_project_main_cwd",
                AsyncMock(return_value=(str(tmp_path), "")),
            ),
        ):
            blocked_main = await browse_main_tool(
                BrowseParams(command="goto https://example.com/secret"),
                agent_id="a1",
                workspace=str(tmp_path),
            )
        assert blocked_main.success is False
        assert blocked_main.blocked is True
        assert blocked_main.extra.get("sealed_by") == "eval_seal"
        exec_mock.assert_not_awaited()

        # Localhost goto IS allowed through browse_tool under public_web_only
        with (
            patch(
                "hiveweave.tools.browse_tools._apply_default_viewport",
                AsyncMock(return_value=(True, "viewport reset")),
            ),
            patch(
                "hiveweave.tools.browse_tools.agent_is_look_only_browser",
                AsyncMock(return_value=True),
            ),
        ):
            allowed = await browse_tool(
                BrowseParams(args=["goto", "http://127.0.0.1:8000/"]),
                agent_id="a1",
                workspace=str(tmp_path),
            )
        assert allowed.success is True
        exec_mock.assert_awaited_once()


# ── P2-3: write_file version refresh + 4 blank-string columns → NULL ──


@pytest.mark.asyncio
async def test_p2_3_write_file_refreshes_version_and_handles_crlf_rewrite(
    tmp_path: Path,
):
    clear_file_versions_for_tests()
    try:
        res = await write_file("static/m3.css", ".a {\n  color: red;\n}\n", str(tmp_path))
        assert res["success"] is True

        # Immediate apply_patch after write_file must NOT false-alarm stale view
        p1 = await apply_patch(
            [
                {
                    "op": "update",
                    "filePath": "static/m3.css",
                    "oldString": "color: red;",
                    "newString": "color: blue;",
                }
            ],
            str(tmp_path),
        )
        assert p1["success"] is True, p1

        # Simulate Windows git checkout --ours rewriting identical text as CRLF
        target = tmp_path / "static" / "m3.css"
        target.write_bytes(b".a {\r\n  color: blue;\r\n}\r\n")
        st = os.stat(target)
        os.utime(target, ns=(st.st_atime_ns, st.st_mtime_ns + 50_000_000))
        assert check_file_version(target) is None

        p2 = await apply_patch(
            [
                {
                    "op": "update",
                    "filePath": "static/m3.css",
                    "oldString": "color: blue;",
                    "newString": "color: green;",
                }
            ],
            str(tmp_path),
        )
        assert p2["success"] is True, p2

        # Real external content change MUST still be caught as stale view
        target.write_text(".a {\n  color: yellow;\n}\n", encoding="utf-8")
        st2 = os.stat(target)
        os.utime(target, ns=(st2.st_atime_ns, st2.st_mtime_ns + 50_000_000))
        assert check_file_version(target) == "FS_NOT_OBSERVED"
    finally:
        clear_file_versions_for_tests()


@pytest.mark.asyncio
async def test_p2_3_blank_string_columns_normalized_to_null(project_env):
    pid = project_env["project_id"]
    conn = project_env["conn"]

    # 1) personnel_records.department: create, update_roster, update
    roster = RosterService()
    rec = await roster.create(
        pid, "a1", {"position": "dev", "department": "", "responsibilities": "x"}
    )
    assert rec["department"] is None
    got = await roster.get(pid, "a1")
    assert got is not None and got["department"] is None

    await roster.update_roster(
        pid, "a1", {"position": "dev", "department": "   ", "responsibilities": "x"}
    )
    got2 = await roster.get(pid, "a1")
    assert got2 is not None and got2["department"] is None

    await roster.update(pid, "a1", {"department": "Backend"})
    got3 = await roster.get(pid, "a1")
    assert got3 is not None and got3["department"] == "Backend"

    await roster.update(pid, "a1", {"department": ""})
    got4 = await roster.get(pid, "a1")
    assert got4 is not None and got4["department"] is None

    # 2) agent_charters.project_rules: blank string → NULL
    agent_router.register(
        AgentRoute(
            agent_id="ceo-c",
            project_id=pid,
            workspace_path=str(project_env["workspace"]),
            short_id="A001",
            name="归零",
            role="ceo",
            status="active",
        )
    )
    await CharterService().save_charter(
        pid, "ceo-c", {"title": "C", "content": "body", "project_rules": "   "}
    )
    cur = await conn.execute(
        "SELECT project_rules FROM agent_charters WHERE project_id = ?", [pid]
    )
    crow = await cur.fetchone()
    await cur.close()
    assert crow is not None and crow["project_rules"] is None

    # 3 & 4) project_meta.description & delivery_plane via create_project INSERT
    from hiveweave.api.projects import ProjectCreate, create_project

    with tempfile.TemporaryDirectory() as td:
        ws2 = Path(td).resolve()
        created_pid: dict[str, str] = {}

        async def _fake_meta_query(sql, params=None):
            return []

        async def _fake_meta_query_one(sql, params=None):
            if "FROM projects WHERE id" in sql and params:
                return {
                    "id": params[0],
                    "name": "p2",
                    "workspace_path": str(ws2),
                    "is_started": 1,
                    "additional_read_dirs": "[]",
                    "additional_writable_dirs": "[]",
                    "sandbox_mode": "",
                    "created_at": _now_ms(),
                }
            return None

        async def _fake_meta_exec(sql, params=None):
            if "INSERT INTO projects" in sql and params:
                created_pid["id"] = str(params[0])

        async def _fake_ws_lookup(p: str):
            return str(ws2) if p == created_pid.get("id") else None

        with (
            patch("hiveweave.db.meta.query", side_effect=_fake_meta_query),
            patch("hiveweave.db.meta.query_one", side_effect=_fake_meta_query_one),
            patch("hiveweave.db.meta.execute", side_effect=_fake_meta_exec),
            patch("hiveweave.db.meta.get_project_workspace", side_effect=_fake_ws_lookup),
            patch(
                "hiveweave.api.projects._seed_default_agents",
                AsyncMock(return_value=["ceo-new"]),
            ),
            patch(
                "hiveweave.agents.supervisor.agent_manager.start_project_agents",
                AsyncMock(),
            ),
            patch.object(GameTimeService, "start", AsyncMock()),
        ):
            res = await create_project(
                ProjectCreate(name="p2", workspacePath=str(ws2), description="")
            )

        assert res["project"]["description"] is None
        conn2 = await ensure_project_db(str(ws2))
        cur2 = await conn2.execute(
            "SELECT description, delivery_plane FROM project_meta WHERE project_id = ?",
            [created_pid["id"]],
        )
        mrow = await cur2.fetchone()
        await cur2.close()
        assert mrow is not None
        assert mrow["description"] is None
        assert mrow["delivery_plane"] is None

        async with project_db._ensure_lock:
            c2 = project_db._cache.pop(str(ws2), None)
        if c2 is not None:
            await c2.close()
