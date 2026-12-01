"""Batch 3 regressions: P1-6 review gate symmetry & P1-7 pre-dispatch docs/role guards."""
from __future__ import annotations

import subprocess
from unittest.mock import AsyncMock, patch

import pytest


# ── P1-6: reviewer_required_kinds respects submit_audit_gate ──────────


def test_reviewer_required_kinds_strips_code_audit_when_gate_off(monkeypatch):
    from hiveweave.config import settings
    from hiveweave.services.attestation import (
        BROWSE_E2E_KIND,
        VISUAL_CHECK_KIND,
        reviewer_required_kinds,
    )

    monkeypatch.setattr(settings, "submit_audit_gate", "off")
    assert reviewer_required_kinds("code_audit") == frozenset()
    assert reviewer_required_kinds("code_audit_visual") == frozenset(
        {BROWSE_E2E_KIND, VISUAL_CHECK_KIND}
    )

    monkeypatch.setattr(settings, "submit_audit_gate", "on")
    assert reviewer_required_kinds("code_audit") == frozenset({"code_audit"})


# ── P1-7: Uncommitted docs on MAIN + readonly generic_tests rejection ─


@pytest.mark.asyncio
async def test_dispatch_rejects_uncommitted_docs_for_isolated_worktree(tmp_path):
    from hiveweave.services.dispatch import DispatchService
    from hiveweave.services.org import OrgService
    from hiveweave.services.task import TaskService
    from hiveweave.tools.task_tools import DispatchTaskParams, dispatch_task_tool

    main_ws = tmp_path / "repo"
    wt_ws = main_ws / ".hiveweave" / "worktrees" / "A009"
    (main_ws / "docs").mkdir(parents=True)
    wt_ws.mkdir(parents=True)

    subprocess.run(["git", "init", "-q"], cwd=main_ws, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=main_ws, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=main_ws, check=True)
    (main_ws / "README.md").write_text("init\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=main_ws, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=main_ws, check=True)

    # Create uncommitted spec under docs/
    (main_ws / "docs" / "design.md").write_text("# Draft spec\n", encoding="utf-8")

    async def _get_agent(aid: str):
        if aid == "lead":
            return {"id": "lead", "role": "技术负责人", "permission_type": "coordinator", "parent_id": "boss"}
        return {"id": "leaf", "role": "executor", "permission_type": "executor", "parent_id": "lead"}

    dispatch_mock = AsyncMock()
    with (
        patch("hiveweave.tools.helpers.get_project_id", AsyncMock(return_value="p1")),
        patch("hiveweave.tools.helpers.resolve_agent_id", AsyncMock(return_value="leaf")),
        patch("hiveweave.db.meta.get_project_workspace", AsyncMock(return_value=str(main_ws))),
        patch("hiveweave.services.worktree_review.agent_worktree_path", AsyncMock(return_value=str(wt_ws))),
        patch.object(OrgService, "get_agent", AsyncMock(side_effect=_get_agent)),
        patch.object(TaskService, "find_similar_open_task", AsyncMock(return_value=None)),
        patch.object(DispatchService, "dispatch_task", dispatch_mock),
    ):
        res = await dispatch_task_tool(
            DispatchTaskParams(target="A009", task="Implement feature", submitGate="unit"),
            "lead",
            str(main_ws),
        )

    assert res.success is False
    assert "uncommitted docs/" in (res.error or "")
    assert "git add" in (res.error or "")
    dispatch_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_dispatch_rejects_generic_tests_for_readonly_subordinate():
    from hiveweave.services.dispatch import DispatchService
    from hiveweave.services.org import OrgService
    from hiveweave.services.task import TaskService
    from hiveweave.tools.task_tools import DispatchTaskParams, dispatch_task_tool

    async def _get_agent(aid: str):
        if aid == "lead":
            return {"id": "lead", "role": "技术负责人", "permission_type": "coordinator", "parent_id": "boss"}
        return {
            "id": "sub-ro",
            "role": "executor",
            "permission_type": "readonly",
            "parent_id": "lead",
        }

    dispatch_mock = AsyncMock()
    with (
        patch("hiveweave.tools.helpers.get_project_id", AsyncMock(return_value="p1")),
        patch("hiveweave.tools.helpers.resolve_agent_id", AsyncMock(return_value="sub-ro")),
        patch("hiveweave.db.meta.get_project_workspace", AsyncMock(return_value="D:/nonexistent")),
        patch("hiveweave.services.worktree_review.agent_worktree_path", AsyncMock(return_value=None)),
        patch.object(OrgService, "get_agent", AsyncMock(side_effect=_get_agent)),
        patch.object(TaskService, "find_similar_open_task", AsyncMock(return_value=None)),
        patch.object(DispatchService, "dispatch_task", dispatch_mock),
    ):
        res = await dispatch_task_tool(
            DispatchTaskParams(target="A002", task="Build app", submitGate="unit"),
            "lead",
            "D:/nonexistent",
        )

    assert res.success is False
    assert "read-only" in (res.error or "")
    dispatch_mock.assert_not_awaited()
