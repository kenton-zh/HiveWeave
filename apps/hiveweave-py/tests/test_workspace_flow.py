"""Exercise the management, collaboration, attestation and review tools end to end."""
from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

from hiveweave.db import meta
from hiveweave.db import project as db
from hiveweave.services.attestation import require_canonical_task_id
from hiveweave.services.org import OrgService
from hiveweave.services.task import TaskService
from hiveweave.services.tasks.db import _execute, _query
from hiveweave.tools.tasks.attestation_tools import AttestDocReviewParams, attest_doc_review_tool
from hiveweave.tools.tasks.dispatch import DispatchTaskParams, dispatch_task_tool
from hiveweave.tools.tasks.lifecycle import UpdateTaskStatusParams, update_task_status_tool
from hiveweave.tools.tasks.review import ReviewTaskParams, review_task_tool
from hiveweave.tools.tasks.submit import SubmitTaskParams, submit_task_tool
from hiveweave.tools.workspace_files import WorkspaceFileParams, workspace_file_tool

PID = "managed-task-flow"
FILE = "book/chapter.md"
TEXT = "第一章\n主角终于出发了。\n"
RULES = {
    "checks": [
        {"id": "chapter", "type": "text", "path": FILE, "minChars": 9},
        {"id": "narrative", "type": "review", "focus": "开头交代了人物的动机"},
    ],
}


@pytest.fixture
async def project(tmp_path, monkeypatch):
    async def lookup(aid):
        rows = await _query(PID, "SELECT * FROM agents WHERE id=?", [aid])
        return dict(rows[0]) if rows else None

    monkeypatch.setattr(meta, "get_project_workspace", AsyncMock(return_value=str(tmp_path)))
    monkeypatch.setattr(meta, "get_agent_project_id", AsyncMock(return_value=PID))
    monkeypatch.setattr(meta, "get_agent_by_id", lookup)
    monkeypatch.setattr(OrgService, "resolve_agent", AsyncMock(side_effect=lookup))
    monkeypatch.setattr("hiveweave.agents.trigger.trigger_subordinate", AsyncMock())
    monkeypatch.setattr("hiveweave.agents.trigger.trigger_coordinator", AsyncMock())
    monkeypatch.setattr("hiveweave.services.dispatch_facts.collect_and_format", Mock(return_value=""))
    try:
        for agent, family, parent in [
            ("manager", "coordinator", None),
            ("author", "executor", "manager"),
            ("peer", "executor", "manager"),
        ]:
            await _execute(PID, "INSERT INTO agents (id, project_id, role, permission_type, parent_id, name)"
                           " VALUES (?, ?, ?, ?, ?, ?)", [agent, PID, family, family, parent, agent])
        yield str(tmp_path)
    finally:
        await db.evict_project_db(str(tmp_path))
        db.clear_evicted_workspace(str(tmp_path))


async def dispatch(project, mode, author="author"):
    params = DispatchTaskParams(target=author, task=f"{author} 阅读第一章并交付", submitGate="docs",
                                workspaceMode=mode, acceptanceRules=RULES)
    sent = await dispatch_task_tool(params, "manager", project)
    assert sent.success, sent.error
    tid = sent.extra["task_id"]
    row = await TaskService().get_task(PID, tid)
    assert row["workspace_mode"] == mode
    assert row["contract_json"] is None
    started = await update_task_status_tool(UpdateTaskStatusParams(taskId=tid), author, project)
    assert started.success, started.error
    return tid


async def file(project, tid, actor, action, **kwargs):
    params = WorkspaceFileParams(taskId=tid, action=action, path=FILE, **kwargs)
    return await workspace_file_tool(params, actor, project)


async def attest(project, tid, actor="author"):
    args = AttestDocReviewParams(taskId=tid, files=[{"path": FILE, "minLines": 2}])
    result = await attest_doc_review_tool(args, actor, project)
    assert result.success, result.error
    rows = await _query(PID, "SELECT * FROM tool_attestations WHERE task_id=? AND agent_id=? AND kind='doc_review'",
                        [await require_canonical_task_id(PID, tid), actor])
    assert len(rows) == 1
    return dict(rows[0])


async def submit(project, tid, aid):
    args = SubmitTaskParams(taskId=tid, summary="第一章已核实", attestationIds=[aid], filesChanged=[FILE])
    return await submit_task_tool(args, "author", project)


async def approve(project, tid):
    args = ReviewTaskParams(taskId=tid, decision="approve", feedback="动机清楚，章节已核对")
    return await review_task_tool(args, "manager", project)


@pytest.mark.parametrize(("mode", "directory"), [
    ("shared", "collaboration/shared"),
    ("partitioned", "collaboration/agents/author"),
    ("read_only", "."),
    ("main_serial", "."),
])
async def test_managed_orders_reach_closed(project, mode, directory):
    target = Path(project) / directory / FILE
    if mode == "read_only":
        target.parent.mkdir(parents=True)
        target.write_text(TEXT, encoding="utf-8")
    tid = await dispatch(project, mode)
    written = await file(project, tid, "author", "write", content=TEXT)
    assert written.success == (mode != "read_only"), written.error
    assert (await file(project, tid, "author", "read")).success
    assert target.read_text(encoding="utf-8") == TEXT
    receipt = await attest(project, tid)
    assert Path(receipt["workspace"]) == Path(project) / directory
    submitted = await submit(project, tid, receipt["id"])
    assert submitted.success, submitted.error
    row = await TaskService().get_task(PID, tid)
    assert row["status"] == "submitted"
    assert row["acceptance_result"]["status"] == "PENDING_REVIEW"
    assert (await file(project, tid, "manager", "read")).success
    approved = await approve(project, tid)
    assert approved.success, approved.error
    row = await TaskService().get_task(PID, tid)
    assert row["acceptance_result"]["status"] == "PASSED"
    assert row["acceptance_result"]["assigneeId"] == "author"
    assert row["acceptance_result"]["results"][-1]["reviewer"] == "manager"
    if row["status"] == "approved":
        await TaskService().close_task(PID, tid)
    assert (await TaskService().get_task(PID, tid))["status"] == "closed"


@pytest.mark.parametrize(("mode", "prefix"), [
    ("shared", "collaboration/shared/"),
    ("partitioned", "collaboration/agents/author/"),
])
async def test_managed_evidence_accepts_own_project_prefix(project, mode, prefix):
    tid = await dispatch(project, mode)
    assert (await file(project, tid, "author", "write", content=TEXT)).success
    aid = (await attest(project, tid))["id"]
    args = SubmitTaskParams(taskId=tid, summary="交付章节", attestationIds=[aid], filesChanged=[prefix + FILE])
    sent = await submit_task_tool(args, "author", project)
    assert sent.success, sent.error
    reviewed = await approve(project, tid)
    assert reviewed.success, reviewed.error


async def test_managed_submission_rejects_another_partition_early(project):
    tid = await dispatch(project, "partitioned")
    assert (await file(project, tid, "author", "write", content=TEXT)).success
    aid = (await attest(project, tid))["id"]
    args = SubmitTaskParams(taskId=tid, summary="交付章节", attestationIds=[aid],
                            filesChanged=["collaboration/agents/peer/" + FILE])
    for dry in (True, False):
        args.dry_run = dry
        sent = await submit_task_tool(args, "author", project)
        if dry:
            assert sent.success and not sent.extra["acceptance"]["ok"]
        else:
            assert not sent.success
        assert (await TaskService().get_task(PID, tid))["status"] == "running"


async def test_rework_retires_current_receipt_and_preserves_submission_history(project):
    tid = await dispatch(project, "shared")
    assert (await file(project, tid, "author", "write", content=TEXT)).success
    assert (await submit(project, tid, (await attest(project, tid))["id"])).success
    decision = ReviewTaskParams(taskId=tid, decision="rework", feedback="第一章需要补完第二条线索",
                                prescriptionKind="clause-violation")
    result = await review_task_tool(decision, "manager", project)
    assert result.success, result.error
    row = await TaskService().get_task(PID, tid)
    assert row["status"] == "running"
    assert row["acceptance_result"] is None
    history = await _query(PID, "SELECT json_extract(payload,'$.acceptance.status') "
                           "FROM task_events WHERE task_id=? AND event_type='task.submitted'", [tid])
    assert history[0][0] == "PENDING_REVIEW"


async def test_manager_hands_one_approved_file_to_a_different_workspace(project):
    tid = await dispatch(project, "shared")
    peer = await dispatch(project, "partitioned", "peer")
    assert (await file(project, tid, "author", "write", content=TEXT)).success
    assert (await submit(project, tid, (await attest(project, tid))["id"])).success

    async def cross(actor, action, path=FILE):
        args = WorkspaceFileParams(taskId=tid, action=action, path=path, targetTaskId=peer)
        return await workspace_file_tool(args, actor, project)

    assert not (await cross("manager", "handoff")).success
    assert (await approve(project, tid)).success
    assert not (await cross("author", "handoff")).success
    assert not (await cross("peer", "read")).success
    granted = await cross("manager", "handoff")
    assert granted.success, granted.error
    assert (await cross("manager", "handoff")).success
    assert not (await cross("author", "read")).success
    assert not (await cross("peer", "list")).success
    assert not (await cross("peer", "write")).success
    assert not (await cross("peer", "read", "unassigned.md")).success
    read = await cross("peer", "read")
    assert read.success and read.extra["sha256"] == granted.extra["sha256"]
    assert not (Path(project) / "collaboration/agents/peer" / FILE).exists()
    assert not (await file(project, tid, "peer", "read")).success
    changes = await _query(PID, "SELECT actor_id FROM task_events "
                           "WHERE task_id=? AND event_type='task.workspace_handoff'", [peer])
    assert [r[0] for r in changes] == ["manager"]
    path = Path(project) / "collaboration/shared" / FILE
    path.write_text("changed", encoding="utf-8")
    assert not (await cross("peer", "read")).success
    path.write_bytes(TEXT.encode("utf-8"))
    await _execute(PID, "UPDATE tasks SET assignee_id='author' WHERE id=?", [peer])
    assert not (await cross("peer", "read")).success
    assert not (await cross("author", "read")).success


async def test_duplicate_contents_by_another_writer_cannot_satisfy_approval(project):
    tid = await dispatch(project, "shared")
    original = await file(project, tid, "author", "write", content=TEXT)
    assert original.success
    aid = (await attest(project, tid))["id"]
    sent = await submit(project, tid, aid)
    assert sent.success, sent.error
    peer = await dispatch(project, "shared", "peer")
    replaced = await file(project, peer, "peer", "write", content=TEXT + "改稿",
                          expectedSha256=original.extra["sha256"])
    assert replaced.success
    restored = await file(project, peer, "peer", "write", content=TEXT,
                          expectedSha256=replaced.extra["sha256"])
    assert restored.success and restored.extra["sha256"] == original.extra["sha256"]
    assert not (await approve(project, tid)).success
    row = await TaskService().get_task(PID, tid)
    assert row["status"] in ("submitted", "reviewing")
    assert row["acceptance_result"]["status"] == "PENDING_REVIEW"
    records = await _query(PID, "SELECT author_id, task_id FROM workspace_file_versions ORDER BY version")
    assert [tuple(r) for r in records] == [("author", tid), ("peer", peer), ("peer", peer)]


async def test_registered_tool_routes_by_task_and_denies_ordinary_writes(project):
    from hiveweave.services.permission import permission_service
    from hiveweave.tools.pipeline import execute_registered_tool

    await _execute(PID, "UPDATE agents SET permission_mode='readwrite' WHERE id='author'")
    tid = await dispatch(project, "shared")
    ordinary = await execute_registered_tool(
        "write_file", {"filePath": FILE, "content": TEXT}, "author", project, permission_service, None,
    )
    assert not ordinary["success"] and ordinary["blocked"]
    assert not (Path(project) / FILE).exists()
    managed = await execute_registered_tool(
        "workspace_file", {"taskId": tid, "action": "write", "path": FILE, "content": TEXT},
        "author", project, permission_service, None,
    )
    assert managed["success"], managed["error"]
    actual = Path(project) / "collaboration/shared" / FILE
    assert actual.read_text(encoding="utf-8") == TEXT
    assert not (Path(project) / FILE).exists()


async def registered_file(project, actor, **kwargs):
    from hiveweave.services.permission import permission_service
    from hiveweave.tools.pipeline import execute_registered_tool

    return await execute_registered_tool(
        "workspace_file", kwargs, actor, project, permission_service, None,
    )


@pytest.mark.parametrize("mode", ["shared", "partitioned"])
async def test_claimed_assignee_inspects_through_registered_tool_before_start(project, mode):
    await _execute(PID, "UPDATE agents SET permission_mode='readwrite'")
    args = DispatchTaskParams(target="author", task="检查资料", submitGate="docs", workspaceMode=mode)
    assigned = await dispatch_task_tool(args, "manager", project)
    assert assigned.success, assigned.error
    tid = assigned.extra["task_id"]
    target = Path(project) / "collaboration" / ("agents/author" if mode == "partitioned" else "shared")
    target.mkdir(parents=True, exist_ok=True)
    (target / "brief.md").write_bytes(TEXT.encode())
    assert (await TaskService().get_task(PID, tid))["status"] == "claimed"
    listing = await registered_file(project, "author", action="list", taskId=tid)
    assert listing["success"] and listing["entries"] == [{"name": "brief.md", "type": "file"}]
    read = await registered_file(project, "author", action="read", taskId=tid, path="brief.md")
    assert read["success"] and read["sha256"] == hashlib.sha256(TEXT.encode()).hexdigest()
    assert not (await registered_file(project, "peer", action="list", taskId=tid))["success"]
    write = dict(action="write", taskId=tid, path=FILE, content=TEXT)
    assert not (await registered_file(project, "author", **write))["success"]
    assert not (target / FILE).exists()
    started = await update_task_status_tool(UpdateTaskStatusParams(taskId=tid), "author", project)
    assert started.success
    assert (await registered_file(project, "author", **write))["success"]


async def approved_document(project, text=TEXT):
    tid = await dispatch(project, "shared")
    assert (await file(project, tid, "author", "write", content=text)).success
    assert (await submit(project, tid, (await attest(project, tid))["id"])).success
    assert (await approve(project, tid)).success
    return tid


@pytest.mark.parametrize("mode", ["partitioned", "isolated"])
async def test_assignee_discovers_handoff_without_chatting_file_contents(project, mode):
    from hiveweave.services.inbox import InboxService, filter_actionable_pending
    from hiveweave.services.task_event_relay import task_event_relay
    from hiveweave.tools.tasks.query import GetTasksParams, get_tasks_tool

    await _execute(PID, "UPDATE agents SET permission_mode='readwrite'")
    source = await approved_document(project)
    target = await TaskService().create_task(PID, "整合", "", "manager", assignee_id="peer",
                                             workspace_mode=mode, policy_id="docs_only")
    args = dict(action="handoff", taskId=source, path=FILE, targetTaskId=target)
    for _ in range(2):
        grant = await registered_file(project, "manager", **args)
        assert grant["success"], grant
    result = await get_tasks_tool(GetTasksParams(taskId=target), "peer", project)
    assert result.success, result.error
    [call] = result.extra["tasks"][0]["workspaceHandoffs"]
    assert call == {"action": "read", "taskId": source, "targetTaskId": target, "path": FILE}
    other = await get_tasks_tool(GetTasksParams(taskId=target), "author", project)
    assert other.success and not other.extra["tasks"][0].get("workspaceHandoffs")
    await task_event_relay.process_pending(PID)
    await task_event_relay.process_pending(PID)
    [event] = await _query(PID, "SELECT id FROM task_events WHERE task_id=? AND event_type=?",
                           [target, "task.workspace_handoff"])
    [message] = await _query(PID, "SELECT id,to_agent_id,message,wake FROM inbox WHERE idempotency_key=?",
                             [f"task_event:{event['id']}:peer"])
    assert message["to_agent_id"] == "peer" and message["wake"] == 1
    pending = await InboxService().get_pending_messages("peer")
    assert message["id"] in {item["id"] for item in filter_actionable_pending(pending)}
    assert json.loads(message["message"].splitlines()[-1]) == call
    read = await registered_file(project, "peer", **call)
    assert read["success"] and read["output"].split("\n", 1)[1] == TEXT
    assert not (await registered_file(project, "author", **call))["success"]
    await _execute(PID, "UPDATE tasks SET assignee_id='author' WHERE id=?", [target])
    for actor in ("peer", "author"):
        current = await get_tasks_tool(GetTasksParams(taskId=target), actor, project)
        assert current.success and not current.extra["tasks"][0].get("workspaceHandoffs")
        assert not (await registered_file(project, actor, **call))["success"]


async def test_handoff_never_unblocks_a_dependent_task(project):
    from hiveweave.tools.tasks.query import GetTasksParams, get_tasks_tool

    source = await approved_document(project)
    dependency = await dispatch(project, "shared")
    args = DispatchTaskParams(target="peer", task="整合上游", workspaceMode="partitioned",
                              submitGate="docs", dependsOn=[dependency])
    sent = await dispatch_task_tool(args, "manager", project)
    assert sent.success, sent.error
    target = sent.extra["task_id"]
    assert (await TaskService().get_task(PID, target))["status"] == "blocked"
    assert (await file(project, source, "manager", "handoff", targetTaskId=target)).success
    assert not (await registered_file(project, "peer", action="list", taskId=target))["success"]
    assert not (await file(project, source, "peer", "read", targetTaskId=target)).success
    assert (await TaskService().get_task(PID, target))["status"] == "blocked"
    blocked = await get_tasks_tool(GetTasksParams(taskId=target), "peer", project)
    assert blocked.success and not blocked.extra["tasks"][0].get("workspaceHandoffs")
    cleared = await TaskService().remove_dependency_edge(PID, target, dependency, removed_by="manager")
    assert cleared["unblocked"]
    ready = await get_tasks_tool(GetTasksParams(taskId=target), "peer", project)
    [call] = ready.extra["tasks"][0]["workspaceHandoffs"]
    assert (await registered_file(project, "peer", **call))["success"]


@pytest.mark.parametrize("stale", ["reassigned", "replaced"])
async def test_handoff_revoked_before_relay_is_not_advertised(project, stale):
    from hiveweave.services.task_event_relay import task_event_relay
    from hiveweave.tools.tasks.query import GetTasksParams, get_tasks_tool

    source = await approved_document(project)
    target = await dispatch(project, "partitioned", "peer")
    grant = await file(project, source, "manager", "handoff", targetTaskId=target)
    assert grant.success, grant.error
    if stale == "reassigned":
        await _execute(PID, "UPDATE tasks SET assignee_id='author' WHERE id=?", [target])
    else:
        # Same bytes and author, but no approval for the latest version.
        successor = await dispatch(project, "shared")
        updated = await file(project, successor, "author", "write", content=TEXT + "改",
                             expectedSha256=grant.extra["sha256"])
        restored = await file(project, successor, "author", "write", content=TEXT,
                              expectedSha256=updated.extra["sha256"])
        assert restored.success and restored.extra["sha256"] == grant.extra["sha256"]
    await task_event_relay.process_pending(PID)
    assert not await _query(PID, "SELECT 1 FROM inbox i JOIN task_events e ON "
                            "i.idempotency_key='task_event:'||e.id||':'||i.to_agent_id "
                            "WHERE e.task_id=? AND e.event_type='task.workspace_handoff'", [target])
    info = await get_tasks_tool(GetTasksParams(taskId=target), "peer", project)
    assert info.success and not info.extra["tasks"][0].get("workspaceHandoffs")
    assert not (await file(project, source, "peer", "read", targetTaskId=target)).success


@pytest.mark.parametrize("before,after,eol", [
    (TEXT, TEXT.replace("\n", "\r\n"), "crlf"),
    (TEXT.replace("\n", "\r\n"), TEXT, "lf"),
], ids=["lf-to-crlf", "crlf-to-lf"])
async def test_handoff_replays_exact_approved_bytes_after_checkout(project, before, after, eol):
    source = await approved_document(project, before)
    target = await dispatch(project, "partitioned", "peer")
    path = Path(project) / "collaboration/shared" / FILE
    relative = path.relative_to(project).as_posix()
    (Path(project) / ".gitattributes").write_bytes(f"*.md text eol={eol}\n".encode())

    def git(*args):
        subprocess.run(["git", "-c", "core.safecrlf=false", *args], cwd=project,
                       check=True, capture_output=True, timeout=10)

    git("init", "-q")
    git("add", "--", relative)
    path.unlink()  # Force a fresh checkout instead of retaining the index-matching file.
    git("checkout-index", "--", relative)
    assert path.read_bytes() == after.encode()
    grant = await file(project, source, "manager", "handoff", targetTaskId=target)
    assert grant.success, grant.error
    read = await file(project, source, "peer", "read", targetTaskId=target)
    assert read.success and read.output.split("\n", 1)[1] == before
    assert read.extra["sha256"] == hashlib.sha256(before.encode()).hexdigest()
    assert path.read_bytes() == after.encode()
    path.write_bytes(TEXT.replace("\n", "\r\n", 1).encode())
    assert not (await file(project, source, "peer", "read", targetTaskId=target)).success
    path.write_bytes((after + "改稿").encode())
    assert not (await file(project, source, "peer", "read", targetTaskId=target)).success
    assert not (await file(project, source, "manager", "handoff", targetTaskId=target)).success


async def test_checkout_exception_never_weakens_submission(project):
    tid = await dispatch(project, "shared")
    assert (await file(project, tid, "author", "write", content=TEXT)).success
    path = Path(project) / "collaboration/shared" / FILE
    path.write_bytes(TEXT.replace("\n", "\r\n").encode())
    receipt = await attest(project, tid)
    assert not (await submit(project, tid, receipt["id"])).success
    assert (await TaskService().get_task(PID, tid))["status"] == "running"
