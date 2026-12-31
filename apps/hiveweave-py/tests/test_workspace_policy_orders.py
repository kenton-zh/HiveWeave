"""Project/work-order policy, dispatch, migration, and compact flow event behavior."""
from __future__ import annotations

import json
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from fastapi import FastAPI

from hiveweave.api.tasks import router
from hiveweave.db import meta, project
from hiveweave.services.inbox import InboxService
from hiveweave.services.org import OrgService
from hiveweave.services.task import TaskService
from hiveweave.services.tasks.db import _execute, _query, build_task_event_insert
from hiveweave.services.tasks.timeline import timeline_service
from hiveweave.services.tasks.workspace_policy import get_default, manage
from hiveweave.tools import helpers
from hiveweave.tools.tasks.create import CreateTaskParams, create_task_tool
from hiveweave.tools.tasks.dispatch import DispatchTaskParams, dispatch_task_tool
from hiveweave.tools.workspace_policy_tools import ManageWorkspacePolicyParams, manage_workspace_policy_tool

PID = "workspace-policy"


def test_managers_discover_identical_choices_on_both_tool_schemas():
    from hiveweave.tools.base import get_tool_schema_for_llm as registered
    from hiveweave.tools.executor import get_tool_schema_for_llm as model

    for tool in ("manage_workspace_policy", "create_task", "dispatch_task"):
        for schema in (registered, model):
            prop = schema(tool)["properties"]["workspaceMode"]
            assert set(prop["enum"]) == {"isolated", "main_serial", "partitioned", "shared", "read_only"}


async def disconnect(tmp_path):
    async with project._ensure_lock:
        conn = project._cache.pop(str(tmp_path.resolve()), None)
    if conn:
        await conn.close()


@pytest.fixture
async def svc(tmp_path):
    actors = {}
    for aid, role, parent in [
        ("chief", "ceo", None), ("lead", "coordinator", "chief"),
        ("writer", "executor", "lead"), ("editor", "executor", "lead"),
        ("non_root", "ceo", "chief"),
    ]:
        actors[aid] = dict(id=aid, role=role, permission_type=role, name=aid,
                           project_id=PID, parent_id=parent, status="active")

    async def actor(aid):
        return actors.get(aid)

    with (patch.object(meta, "get_project_workspace", AsyncMock(return_value=str(tmp_path))),
          patch.object(meta, "get_agent_by_id", AsyncMock(side_effect=actor)),
          patch.object(OrgService, "resolve_agent", AsyncMock(side_effect=actor)),
          patch.object(OrgService, "get_agent", AsyncMock(side_effect=actor)),
          patch.object(helpers, "get_project_id", AsyncMock(return_value=PID)),
          patch.object(helpers, "resolve_agent_id", AsyncMock(return_value="writer"))):
        for aid, row in actors.items():
            await _execute(PID, "INSERT INTO agents (id, project_id, role, permission_type, name, parent_id) "
                           "VALUES (?, ?, ?, ?, ?, ?)",
                           [aid, PID, row["role"], row["role"], aid, row["parent_id"]])
        try:
            yield TaskService()
        finally:
            await disconnect(tmp_path)


async def test_hire_and_restart_defer_personal_tree_until_isolated_work(svc, tmp_path):
    from hiveweave.services.tasks.workspace_policy import should_provision_worktree
    from hiveweave.services.tasks.workspace_runtime import workspace_denial

    await _execute(PID, "UPDATE agents SET short_id='A10' WHERE id='writer'")
    writer = await meta.get_agent_by_id("writer")
    assert await should_provision_worktree(PID)
    await manage(PID, "chief", "set", "shared")
    assert not await should_provision_worktree(PID)
    assert await workspace_denial(writer, "pwsh")
    assert not await workspace_denial(writer, "get_tasks")
    await svc.create_task(PID, "Copy", "", "lead", assignee_id="writer", policy_id="docs_only")
    assert not await should_provision_worktree(PID, root=str(tmp_path), short_id="A10")
    tid = await svc.create_task(PID, "Code", "", "lead", assignee_id="writer", workspace_mode="isolated")
    await svc.start_task(PID, tid)
    assert await should_provision_worktree(PID, root=str(tmp_path), short_id="A10")
    assert not await workspace_denial({**writer, "workspace_path": str(tmp_path / "A10")}, "pwsh")


async def test_policy_tool_access_and_freeze(svc, tmp_path):
    async def tool(aid, action, mode=None):
        args = ManageWorkspacePolicyParams(action=action, workspaceMode=mode)
        return await manage_workspace_policy_tool(args, aid, str(tmp_path))

    async def issue(title, **kwargs):
        tid = await svc.create_task(PID, title, "", "lead", **kwargs)
        return (await svc.get_task(PID, tid))["workspace_mode"]

    assert (await tool("lead", "get")).extra["workspaceMode"] == "isolated"
    old = await svc.create_task(PID, "Original", "", "lead")
    for actor in ("lead", "non_root", "writer", "outsider"):
        assert not (await tool(actor, "set", "shared")).success
    assert not (await tool("chief", "set", "unrestricted")).success
    assert (await tool("chief", "set", "shared")).success
    assert (await tool("lead", "get")).extra["workspaceMode"] == "shared"
    await svc.update_task(PID, old, workspace_mode="shared")
    assert (await svc.get_task(PID, old))["workspace_mode"] == "isolated"
    assert await issue("Inherited") == "shared"
    assert await issue("Branch", workspace_mode="isolated") == "isolated"
    assert await issue("Notes", workspace_mode="partitioned") == "partitioned"
    assert await issue("Inspect", workspace_mode="read_only") == "read_only"
    assert await issue("Serial", workspace_mode="main_serial") == "main_serial"
    assert await issue("Verification", source="system", kind="verify") == "isolated"
    assert await issue("Platform audit", source="system") == "isolated"
    with pytest.raises(ValueError):
        await issue("Original", workspace_mode="shared")
    with pytest.raises(ValueError):
        await issue("Forbidden", source="system", workspace_mode="shared")
    with pytest.raises(ValueError):
        await issue("Bad", workspace_mode="unknown")
    with pytest.raises(ValueError):
        await issue("Unsafe dependencies", contract_json={"id": "script", "deps": ["pytest"]})
    with pytest.raises(ValueError):
        await svc.create_task(PID, "No authority", "", "writer", workspace_mode="shared")
    await _execute(PID, "UPDATE agents SET status='dismissed' WHERE id IN ('lead','chief')", [])
    with pytest.raises(ValueError):
        await issue("Dismissed", workspace_mode="shared")
    assert not (await tool("chief", "set", "isolated")).success
    assert await get_default(PID) == "shared"


async def test_legacy_workspaces_migrate_without_changing_old_orders(svc, tmp_path):
    await _execute(PID, "INSERT INTO project_meta(project_id, description) VALUES (?,?)", [PID, "Kept"])
    await _execute(PID, "INSERT INTO tasks(id, project_id, title, creator_id, created_at, updated_at) "
                   "VALUES (?,?,?,?,1,1)",
                   ["legacy-01", PID, "Old order", "lead"])
    await _execute(PID, "ALTER TABLE project_meta DROP COLUMN workspace_mode", [])
    await _execute(PID, "ALTER TABLE tasks DROP COLUMN workspace_mode", [])
    await _execute(PID, "ALTER TABLE tasks DROP COLUMN workspace_revision", [])
    await disconnect(tmp_path)
    assert await get_default(PID) == "isolated"
    await manage(PID, "chief", "set", "partitioned")
    legacy = await svc.get_task(PID, "legacy-01")
    assert legacy["workspace_mode"] == "isolated"
    assert legacy["workspace_revision"] == 0
    assert (await _query(PID, "SELECT description FROM project_meta"))[0]["description"] == "Kept"
    tid = await svc.create_task(PID, "New order", "", "lead")
    new = await svc.get_task(PID, tid)
    assert new["workspace_mode"] == "partitioned"
    assert new["workspace_revision"] == 0


async def test_task_creation_and_redispatch_bind_original_mode(svc, tmp_path):
    await manage(PID, "chief", "set", "shared")
    with (patch("hiveweave.services.dispatch_facts.collect_and_format", return_value=""),
          patch("hiveweave.agents.trigger.trigger_subordinate", AsyncMock()),
          patch("hiveweave.services.git_worktree.ensure_executor_worktree", AsyncMock()) as ensure,
          patch.object(InboxService, "send_message", AsyncMock(return_value="msg"))):
        params = CreateTaskParams(title="Write chapter", description="First chapter",
                                  assigneeId="writer", submitGate="docs")
        created = await create_task_tool(params, "lead", str(tmp_path))
        assert created.success, created.error
        tid = created.extra["task_id"]
        assert created.extra["workspace_mode"] == "shared"
        await manage(PID, "chief", "set", "isolated")
        conflicting = DispatchTaskParams(target="writer", taskId=tid, workspaceMode="isolated")
        assert not (await dispatch_task_tool(conflicting, "lead", str(tmp_path))).success
        args = DispatchTaskParams(target="writer", taskId=tid)
        dispatched = await dispatch_task_tool(args, "lead", str(tmp_path))
        assert dispatched.success, dispatched.error
        assert dispatched.extra["workspace_mode"] == "shared"
        assert (await svc.get_task(PID, tid))["contract_json"] is None
        args = DispatchTaskParams(target="writer", task="Collect index", submitGate="docs",
                                  workspaceMode="partitioned")
        new = await dispatch_task_tool(args, "lead", str(tmp_path))
        assert new.success, new.error
        assert new.extra["workspace_mode"] == "partitioned"
        assert (await svc.get_task(PID, new.extra["task_id"]))["contract_json"] is None
        ensure.assert_not_awaited()


@pytest.mark.parametrize("default,override,expected", [
    (None, None, "isolated"),
    ("shared", "isolated", "isolated"),
    ("partitioned", None, "partitioned"),
    (None, "shared", "shared"),
])
async def test_dispatch_provisions_only_for_persisted_isolated_assignment(svc, tmp_path, default, override, expected):
    if default:
        await manage(PID, "chief", "set", default)
    ensure = AsyncMock(return_value={"success": True, "short_id": "A10", "path": str(tmp_path / "A10")})
    with (
        patch("hiveweave.services.dispatch_facts.collect_and_format", return_value=""),
        patch("hiveweave.agents.trigger.trigger_subordinate", AsyncMock()),
        patch("hiveweave.services.git_worktree.ensure_executor_worktree", ensure),
        patch("hiveweave.services.git_worktree.worktree_commits_behind_main", AsyncMock(return_value=0)),
        patch.object(InboxService, "send_message", AsyncMock(return_value="msg")),
    ):
        args = DispatchTaskParams(target="writer", task="整理发布文件", submitGate="docs", workspaceMode=override)
        sent = await dispatch_task_tool(args, "lead", str(tmp_path))
    assert sent.success, sent.error
    row = await svc.get_task(PID, sent.extra["task_id"])
    assert row["workspace_mode"] == expected
    if expected == "isolated":
        ensure.assert_awaited_once()
        assert ensure.await_args.args == (PID, "writer")
        assert ensure.await_args.kwargs["task_id"] == row["id"]
    else:
        ensure.assert_not_awaited()


async def test_http_override_and_frozen_mode(svc):
    app = FastAPI()
    app.include_router(router)
    url = f"/api/projects/{PID}/tasks"
    args = {"title": "Draft", "actorAgentId": "lead", "submitGate": "docs", "workspaceMode": "read_only"}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        for extra in ({"workspaceMode": "unknown"}, {"actorAgentId": "writer"}):
            response = await client.post(url, json={**args, **extra})
            assert 400 <= response.status_code < 500
        assert not await svc.list_tasks(PID)
        response = await client.post(url, json=args)
        assert response.is_success, response.text
        tid = response.json()["task_id"]
        assert (await svc.get_task(PID, tid))["workspace_mode"] == "read_only"


async def test_flow_is_bounded_and_keeps_event_time_actors(svc):
    tid = await svc.create_task(PID, "Story", "", "lead", assignee_id="writer", workspace_mode="shared")
    row = await svc.get_task(PID, tid)
    ts = row["created_at"]

    async def event(event_type, at, actor, payload):
        stmt, _, _ = build_task_event_insert(PID, tid, event_type, "claimed", "claimed",
                                             actor_id=actor, payload=payload, now_ms=at)
        await _execute(PID, *stmt)

    await event("task.submitted", ts + 1, "writer",
                {"acceptance": {"status": "PENDING_REVIEW", "results": ["hold"]}, "other": "private"})
    await event("task.reassigned", ts + 2, "lead",
                {"from_assignee": "writer", "to_assignee": "editor"})
    await _execute(PID, "UPDATE tasks SET assignee_id=?, acceptance_result=? WHERE id=?",
                   ["editor", json.dumps({"status": "PASSED"}), tid])
    team = await timeline_service.get_team_activity(PID, ts + 1, ts + 10)
    assert team["task_segments"][-1]["workspace_mode"] == "shared"
    assert team["task_segments"][-1]["acceptance_status"] == "PASSED"
    submit, transfer = team["task_events"]
    assert submit["detail"] == {
        "assignee_id": "writer", "creator_id": "lead", "acceptance_status": "PENDING_REVIEW",
    }
    assert submit["task_title"] == "Story"
    assert (transfer["from_agent_id"], transfer["to_agent_id"]) == ("writer", "editor")
    assert transfer["detail"]["assignee_id"] == "editor"
    view = await timeline_service.get_task_timeline(PID, tid)
    assert view["task"]["workspace_mode"] == "shared"
    await event("task.running", ts + 12, "lead", {"via": "rework"})
    updated = await timeline_service.get_team_activity(PID, ts + 11, ts + 14)
    assert updated["task_events"][0]["detail"]["via"] == "rework"
    for x in range(101):
        await event("task.running", ts + 20 + x, "editor", {})
    recent = await timeline_service.get_team_activity(PID, 0, ts + 130)
    assert [e["ts"] for e in recent["task_events"]] == list(range(ts + 21, ts + 121))
