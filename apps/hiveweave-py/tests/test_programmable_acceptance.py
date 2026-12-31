"""Behavior tests against temporary project databases, no live agent or project."""
from __future__ import annotations

import json
from unittest.mock import AsyncMock, patch

import pytest
from PIL import Image

from hiveweave.db import project as db
from hiveweave.services.task import TaskService
from hiveweave.services.tasks.acceptance_gate import assess
from hiveweave.services.tasks.acceptance_rules import validate_rules
from hiveweave.services.tasks.timeline import timeline_service

PID = "programmatic-acceptance"
TEXT = {"id": "chapter", "type": "text", "path": "chapter.md", "minChars": 3, "maxChars": 6}
EXPR = {
    "id": "stock", "type": "json", "path": "state.json",
    "assert": 'value["before"] - value["used"] == value["after"] and value["after"] >= 0',
    "passSample": {"before": 10, "used": 3, "after": 7},
    "failSample": {"before": 10, "used": 3, "after": 6},
}
REVIEW = {"id": "style", "type": "review", "focus": "叙述视角是否连贯"}


@pytest.fixture
async def svc(tmp_path):
    async def workspace(pid):
        assert pid == PID
        return str(tmp_path)
    with patch("hiveweave.db.meta.get_project_workspace", workspace), \
            patch("hiveweave.services.org.OrgService.get_agent", AsyncMock(
                return_value={"project_id": PID, "id": "author", "workspace_path": str(tmp_path)}
            )):
        yield TaskService()
    async with db._ensure_lock:
        conn = db._cache.pop(str(tmp_path), None)
    if conn:
        await conn.close()


async def create(svc, *checks, **kwargs):
    return await svc.create_task(PID, "Deliver", "", "manager", assignee_id="author",
                                 acceptance_rules={"checks": list(checks)}, **kwargs)


@pytest.mark.parametrize("invalid", [
    {}, {"checks": []}, {"checks": [TEXT, TEXT]}, {"checks": [dict(TEXT, minChars=9)]},
    {"checks": [dict(TEXT, other=True)]}, {"checks": [dict(TEXT, type="shell")]},
    {"checks": [dict(TEXT, path="../x")]}, {"checks": [dict(TEXT, path="C:/secret")]},
    {"checks": [dict(TEXT, path=".hiveweave/data.db")]},
    {"checks": [dict(TEXT, path="file:stream")]},
    {"checks": [dict(TEXT, path="CON")]},
    {"checks": [EXPR, TEXT], "passWhen": {"any": ["chapter"]}},
    {"checks": [TEXT], "passWhen": {"all": ["chapter", "chapter"]}},
    {"checks": [TEXT], "passWhen": {"atLeast": 0, "of": ["chapter"]}},
    {"checks": [dict(EXPR, **{"assert": "True"})]},
    {"checks": [dict(EXPR, **{"assert": "False"})]},
    {"checks": [dict(EXPR, **{"assert": " and ".join(['value["after"] >= 0'] * 18)})]},
    {"checks": [dict(EXPR, **{"assert": 'value["after"] == 7 or open("a")'})]},
    {"checks": [dict(EXPR, **{"assert": 'value["after"] == 7 or value.__class__'})]},
    {"checks": [dict(EXPR, **{"assert": "2 ** 200"})]},
    {"checks": [dict(EXPR, **{"assert": 'value["after"] * 10**9'})]},
])
def test_bad_rules_fail_at_authoring(invalid):
    with pytest.raises(ValueError):
        validate_rules(invalid)


async def test_freeze_failure_submit_review_binding_and_timeline(svc, tmp_path):
    tid = await create(svc, TEXT, REVIEW)
    await svc.update_task(PID, tid, acceptance_rules={}, acceptance_result={"ok": True})
    await svc.start_task(PID, tid)
    task = await svc.get_task(PID, tid)
    assert task["acceptance_rules"] == {"checks": [TEXT, REVIEW]}
    preview = await assess(svc, PID, task, {}, "preview")
    assert preview["ok"] is False and preview["results"][1]["status"] == "PENDING_REVIEW"
    assert (await svc.get_task(PID, tid))["acceptance_result"] is None
    path = tmp_path / "chapter.md"
    path.write_text(" 两 字\n", encoding="utf-8")
    with pytest.raises(ValueError):
        await svc.submit_task(PID, tid, {"acceptance_result": {"status": "PASSED"}})
    blocked = await svc.get_task(PID, tid)
    assert blocked["status"] == "running"
    assert blocked["acceptance_result"]["results"][0]["actual"] == {"chars": 2, "lines": 1}
    with pytest.raises(ValueError):
        await svc._transition(PID, tid, "submitted")
    with pytest.raises(ValueError):
        await svc._transition_multi(PID, tid, "submitted", "reviewing", "approved")
    path.write_text("第一段", encoding="utf-8")
    await svc.submit_task(PID, tid, {"commit": "v1"})
    submitted = await svc.get_task(PID, tid)
    assert submitted["status"] == "submitted"
    assert submitted["acceptance_result"]["status"] == "PENDING_REVIEW"
    path.write_text("短", encoding="utf-8")
    for e in ({"commit": "v2"}, {"commit": "v1"}):
        with pytest.raises(ValueError):
            await svc.submit_task(PID, tid, e)
    assert (await svc.get_task(PID, tid))["evidence"]["commit"] == "v1"
    path.write_text("第二段", encoding="utf-8")
    result = await svc.submit_task(PID, tid, {"commit": "v2"})
    assert result["resubmitted"]
    await svc.start_review(PID, tid, reviewer_id="manager")
    with pytest.raises(ValueError):
        await svc.review_task(PID, tid, "approve", reviewer_id="author")
    path.write_text("第三段", encoding="utf-8")
    with pytest.raises(ValueError):
        await svc.review_task(PID, tid, "approve", reviewer_id="manager")
    assert (await svc.get_task(PID, tid))["status"] == "reviewing"
    path.write_text("第二段", encoding="utf-8")
    await svc.review_task(PID, tid, "approve", reviewer_id="manager")
    view = await timeline_service.get_task_timeline(PID, tid)
    receipt = view["task"]["acceptance_result"]
    assert receipt["status"] == "PASSED"
    assert receipt["results"][1]["reviewer"] == "manager"
    assert any(e["type"] == "task.approved" and e["detail"]["acceptance"] == receipt
               for e in view["events"])


async def test_publish_only_after_evidence_and_receipt_commit(svc, tmp_path):
    tid = await create(svc, TEXT)
    await svc.start_task(PID, tid)
    (tmp_path / "chapter.md").write_text("abc")
    seen = []

    async def observe(*args):
        seen.append(await svc.get_task(PID, tid))

    with patch("hiveweave.services.tasks.transitions.publish_task_event", observe):
        await svc.submit_task(PID, tid, {"commit": "c1"})
    assert len(seen) == 1
    assert seen[0]["status"] == "submitted"
    assert seen[0]["acceptance_result"]["status"] == "PASSED"
    assert seen[0]["evidence"] == {"commit": "c1"}
    assert seen[0]["reviewer_id"] == "manager"


async def test_structured_inputs_and_warnings(svc, tmp_path):
    screen = {"id": "capture", "type": "image", "path": "ui.png", "width": 80,
              "height": 60, "format": "PNG"}
    log = {"id": "logs", "type": "log", "path": "events.jsonl",
           "where": {"event": "saved", "success": True}, "minCount": 1}
    warning = {"id": "extra", "type": "file", "path": "optional", "warning": True}
    rules = {"checks": [screen, EXPR, log, warning],
             "passWhen": {"all": ["stock", {"atLeast": 1, "of": ["capture", "logs"]}]}}
    tid = await svc.create_task(PID, "Report", "", "manager", assignee_id="author",
                                acceptance_rules=rules)
    await svc.start_task(PID, tid)
    task = await svc.get_task(PID, tid)
    state, events = tmp_path / "state.json", tmp_path / "events.jsonl"
    state.write_text(json.dumps(EXPR["passSample"]))
    events.write_text('{"event":"saved","success":1}\n')
    (tmp_path / "ui.png").write_bytes(b"PNG")
    bad = await assess(svc, PID, task, {}, "preview")
    assert not bad["ok"] and bad["results"][2]["actual"]["matches"] == 0
    events.write_text('{"event":"saved","success":true}\n')
    assert (await assess(svc, PID, task, {}, "preview"))["ok"]
    events.write_text("not-json")
    Image.new("RGB", (80, 60)).save(tmp_path / "ui.png")
    state.write_text(json.dumps(EXPR["failSample"]))
    with pytest.raises(ValueError):
        await svc.submit_task(PID, tid, {})
    state.write_text(json.dumps(EXPR["passSample"]))
    await svc.submit_task(PID, tid, {})
    result = (await svc.get_task(PID, tid))["acceptance_result"]
    assert result["ok"] and result["results"][0]["actual"]["width"] == 80
    assert result["results"][3]["warning"] and result["results"][3]["status"] == "FAILED"


async def test_attestation_cannot_be_replaced_by_a_claim(svc):
    rule = {"id": "browser", "type": "attestation", "kind": "browse_e2e"}
    tid = await create(svc, rule)
    await svc.start_task(PID, tid)
    with pytest.raises(ValueError):
        await svc.submit_task(PID, tid, {"testsPassed": True, "attestation_ids": ["fabricated"]})
    assert (await svc.get_task(PID, tid))["status"] == "running"

async def test_profiles_cannot_be_weakened_by_revision(svc, tmp_path):
    from hiveweave.services.tasks.db import _execute, _query
    from hiveweave.services.tasks.acceptance_profiles import manage
    from hiveweave.services.tasks.acceptance_rules import digest
    from hiveweave.tools.base import get_tool_def
    from hiveweave.tools.executor import TOOL_PARAM_SCHEMAS
    from hiveweave.services.policy import policy_service

    for name in ("manage_acceptance", "create_task", "dispatch_task"):
        assert get_tool_def(name) and name in TOOL_PARAM_SCHEMAS
        assert policy_service.hard_check({"permission_type": "executor"}, name, {})
    for aid, role, parent in [("leader", "ceo", None), ("manager", "coordinator", "leader"),
                              ("author", "executor", "manager")]:
        await _execute(PID, "INSERT INTO agents (id, project_id, role, permission_type, parent_id, name)"
                       " VALUES (?, ?, ?, ?, ?, ?)", [aid, PID, role, role, parent, aid])

    async def update(actor, scope, action, rules=None, expected=None, tid=None):
        return await manage(PID, actor, action, scope=scope, gate="docs", rules=rules,
                            expected=expected, task_id=tid, reason="调整篇幅")

    project = {"checks": [{"id": "toc", "type": "file", "path": "toc.md"}]}
    with pytest.raises(ValueError):
        await update("manager", "project", "set", project)
    with pytest.raises(ValueError):
        await update("author", "team", "set", project)
    profile = await update("leader", "project", "set", project)
    await update("manager", "team", "set", {"checks": [REVIEW]})
    tid = await create(svc, TEXT, policy_id="docs_only")
    await svc.start_task(PID, tid)
    frozen = (await svc.get_task(PID, tid))["acceptance_rules"]
    assert [r["id"] for r in frozen["checks"]] == ["toc", "style", "chapter"]
    await update("leader", "project", "clear", expected=profile["digest"])
    revision = {"checks": [dict(TEXT, minChars=1)]}
    with pytest.raises(ValueError):
        await update("manager", "team", "revise", revision, "stale", tid)
    with pytest.raises(ValueError):
        await update("leader", "project", "revise", revision, digest(frozen), tid)
    await update("manager", "team", "revise", revision, digest(frozen), tid)
    task = await svc.get_task(PID, tid)
    assert task["acceptance_rules"]["checks"] == [project["checks"][0], REVIEW, revision["checks"][0]]
    assert await _query(PID, "SELECT id FROM inbox WHERE task_id=? AND to_agent_id=? AND wake=1", [tid, "author"])
    (tmp_path / "chapter.md").write_text("一", encoding="utf-8")
    with pytest.raises(ValueError):
        await svc.submit_task(PID, tid, {})
    (tmp_path / "toc.md").write_text("chapter")
    await svc.submit_task(PID, tid, {})
    with pytest.raises(ValueError):
        await update("manager", "team", "revise", {"checks": [TEXT]},
                     digest(task["acceptance_rules"]), tid)


async def test_manager_tool_defaults_only_apply_to_own_future_orders_and_gate(svc, tmp_path):
    from hiveweave.services.tasks.db import _execute
    from hiveweave.tools.acceptance_tools import ManageAcceptanceParams, manage_acceptance_tool

    await _execute(PID, "INSERT INTO agents (id, project_id, name, role, permission_type)"
                   " VALUES ('manager', ?, 'manager', 'coordinator', 'coordinator')", [PID])

    async def order(title, issuer="manager", policy="docs_only"):
        tid = await svc.create_task(PID, title, "", issuer, assignee_id="author", policy_id=policy)
        return await svc.get_task(PID, tid)

    async def tool(action, **kwargs):
        params = ManageAcceptanceParams(action=action, submitGate="docs", **kwargs)
        with patch("hiveweave.tools.acceptance_tools.get_project_id", AsyncMock(return_value=PID)):
            return await manage_acceptance_tool(params, "manager", str(tmp_path))

    prior = await order("Earlier")
    rules = {"checks": [TEXT]}
    result = await tool("set", rules=rules)
    assert result.success, result.error
    assert (await svc.get_task(PID, prior["id"]))["acceptance_rules"] is None
    assert (await order("New chapter"))["acceptance_rules"] == rules
    assert (await order("Other book", "other"))["acceptance_rules"] is None
    assert (await order("Run tests", policy="generic_tests"))["acceptance_rules"] is None
    assert not (await tool("set", rules={"checks": [REVIEW]})).success
    listed = await tool("list")
    assert listed.extra["defaults"][0]["digest"] == result.extra["digest"]
    assert (await tool("clear", expectedDigest=result.extra["digest"])).success
    assert (await order("Last"))["acceptance_rules"] is None


async def test_dry_run_and_http(svc, tmp_path):
    import httpx
    from fastapi import FastAPI
    from hiveweave.api.tasks import router
    from hiveweave.tools.tasks.submit import SubmitTaskParams, submit_task_tool
    from hiveweave.tools import helpers
    app = FastAPI()
    app.include_router(router)
    base = f"/api/projects/{PID}/tasks"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        data = {"title": "Write", "assigneeId": "author", "policyId": "coordinator_review",
                "acceptanceRules": {"checks": [TEXT, REVIEW]}}
        malformed = await client.post(base, json={**data, "acceptanceRules": {"checks": []}})
        assert 400 <= malformed.status_code < 500
        assert not await svc.list_tasks(PID)
        tid = (await client.post(base, json=data)).json()["task_id"]
        await svc.start_task(PID, tid)
        args = SubmitTaskParams(taskId=tid, dryRun=True, summary="draft")
        with patch.object(helpers, "get_project_id", AsyncMock(return_value=PID)):
            result = await submit_task_tool(args, "author", str(tmp_path))
        assert result.success and not result.extra["acceptance"]["ok"]
        assert (await svc.get_task(PID, tid))["acceptance_result"] is None
        post = f"{base}/{tid}/submit"
        assert (await client.post(post, json={"evidence": {"contract_waived": True}})).is_error
        (tmp_path / "chapter.md").write_text("draft")
        assert (await client.post(post, json={"evidence": {}})).is_success
        assert (await svc.get_task(PID, tid))["status"] == "submitted"
        actor = {"id": "manager", "project_id": PID, "permission_type": "coordinator"}
        with (patch("hiveweave.services.org.OrgService.resolve_agent", AsyncMock(return_value=actor)),
              patch("hiveweave.services.git_worktree.ensure_executor_worktree", AsyncMock()),
              patch("hiveweave.services.worktree_review.review_worktree_gate",
                    AsyncMock(return_value=(None, None)))):
            res = await client.post(f"{base}/{tid}/review",
                                    json={"actorAgentId": "M", "decision": "approve"})
            assert res.is_success, res.text
        approved = await svc.get_task(PID, tid)
        assert approved["acceptance_result"]["results"][1]["reviewer"] == "manager"
        assert approved["evidence"]["reviewed_by"] == "manager"


async def test_real_receipt_binding(svc):
    from hiveweave.services.attestation import attestation_service
    tid = await create(svc, {"type": "attestation", "kind": "test_run", "id": "verified"})
    await svc.start_task(PID, tid)
    other = await svc.create_task(PID, "Other", "", "manager", assignee_id="author")
    for ref, rc in ((other, 0), (tid, 1), (tid, 0)):
        aid = await attestation_service.create(PID, agent_id="author", kind="test_run",
                                               task_id=ref, exit_code=rc, stdout=f"exit={rc}")
        evidence = {"attestation_ids": [aid]}
        if ref != tid or rc:
            with pytest.raises(ValueError):
                await svc.submit_task(PID, tid, evidence)
        else:
            await svc.submit_task(PID, tid, evidence)
            row = await svc.get_task(PID, tid)
            assert row["acceptance_result"]["results"][0]["attestationId"] == aid


@pytest.mark.parametrize("binding", ["missing", "main", "unknown"])
async def test_artifact_never_uses_main_when_worktree_missing(svc, tmp_path, binding):
    tid = await create(svc, TEXT)
    await svc.start_task(PID, tid)
    (tmp_path / "chapter.md").write_text("abc", encoding="utf-8")
    agent = {"project_id": PID, "short_id": "A004", "permission_type": "executor",
             "workspace_path": str(tmp_path if binding == "main" else tmp_path / "missing")}
    with patch("hiveweave.services.org.OrgService.get_agent",
               AsyncMock(return_value=None if binding == "unknown" else agent)):
        with pytest.raises(ValueError):
            await svc.submit_task(PID, tid, {})
    task = await svc.get_task(PID, tid)
    assert task["status"] == "running"
    assert task["acceptance_result"]["status"] == "ENV_ERROR"


async def test_writer_checks_its_bound_tree_and_keeps_it_through_review(svc, tmp_path):
    from hiveweave.services.git_worktree.paths import _worktree_path
    from pathlib import Path

    tid = await create(svc, TEXT)
    await svc.start_task(PID, tid)
    agent = {"project_id": PID, "short_id": "A004", "permission_type": "executor"}
    with patch("hiveweave.services.org.OrgService.get_agent", AsyncMock(return_value=agent)):
        for name in ("A004", "A004-b"):
            wt = Path(_worktree_path(str(tmp_path), name))
            wt.mkdir(parents=True)
            (wt / ".git").write_text("fixture")
            (wt / "chapter.md").write_text("abc")
            agent["workspace_path"] = str(wt)
            if name == "A004":
                await svc.submit_task(PID, tid, {})
                await svc.start_review(PID, tid, reviewer_id="manager")
        with pytest.raises(ValueError):
            await svc.review_task(PID, tid, "approve", reviewer_id="manager")
    assert (await svc.get_task(PID, tid))["status"] == "reviewing"


def test_tool_schemas_offer_rule_objects():
    from hiveweave.tools.base import get_tool_schema_for_llm as registered
    from hiveweave.tools.executor import get_tool_schema_for_llm as exported
    for name, field in [("dispatch_task", "acceptanceRules"), ("create_task", "acceptanceRules"),
                        ("manage_acceptance", "rules")]:
        assert registered(name)["properties"][field]["type"] == "object"
        assert exported(name)["properties"][field]["type"] == "object"


async def test_dispatch_to_author_with_frozen_rules(svc, tmp_path):
    from hiveweave.tools.tasks.dispatch import DispatchTaskParams, dispatch_task_tool
    from hiveweave.tools import helpers
    from hiveweave.services.tasks.db import _execute
    from hiveweave.services.org import OrgService
    from hiveweave.db import meta
    from hiveweave.services.inbox import InboxService

    agents = {
        "manager": {"permission_type": "coordinator", "parent_id": None},
        "author": {"permission_type": "executor", "parent_id": "manager"},
    }
    for aid, agent in agents.items():
        agent.update(id=aid, name=aid, project_id=PID, role=agent["permission_type"], status="active")
        await _execute(PID, "INSERT INTO agents (id, project_id, role, permission_type, parent_id, name)"
                       " VALUES (?, ?, ?, ?, ?, ?)", [aid, PID, agent["role"], agent["role"], agent["parent_id"], aid])

    async def lookup(aid):
        return agents.get(aid)

    args = DispatchTaskParams(target="author", task="写第一章", submitGate="docs",
                              acceptanceRules={"checks": [TEXT, REVIEW]})
    with (patch.object(helpers, "get_project_id", AsyncMock(return_value=PID)),
          patch.object(helpers, "resolve_agent_id", AsyncMock(return_value="author")),
          patch.object(OrgService, "get_agent", lookup_mock := AsyncMock(side_effect=lookup)),
          patch.object(OrgService, "resolve_agent", lookup_mock),
          patch.object(meta, "get_agent_by_id", AsyncMock(side_effect=lookup)),
          patch("hiveweave.services.dispatch_facts.collect_and_format", return_value=""),
          patch("hiveweave.agents.trigger.trigger_subordinate", AsyncMock()),
          patch("hiveweave.services.git_worktree.ensure_executor_worktree", AsyncMock(return_value={"success": False})),
          patch.object(InboxService, "send_message", AsyncMock(return_value="message"))):
        result = await dispatch_task_tool(args, "manager", str(tmp_path))
        assert result.success, result.error
        tid = result.extra["task_id"]
        row = await svc.get_task(PID, tid)
        assert row["acceptance_rules"] == args.acceptance_rules
        assert row["policy_id"] == "docs_only"
        assert row["contract_json"] is None
        bad = DispatchTaskParams(target="author", taskId=tid, acceptanceRules={"checks": [REVIEW]})
        assert not (await dispatch_task_tool(bad, "manager", str(tmp_path))).success
        assert (await svc.get_task(PID, tid))["acceptance_rules"] == args.acceptance_rules
