"""Fogpost T3/T4: exercise real Git and the project ledger through the tools."""

import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from hiveweave.services.task import TaskService
from hiveweave.services.tasks.db import _execute, _query
from hiveweave.services.tasks.verify import VERIFY_KIND
from hiveweave.tools.misc_tools import GitWorktreeMergeParams, git_worktree_merge_tool
from hiveweave.tools.tasks.review import ReviewTaskParams, review_task_tool
from tests.test_idle_architecture_p0 import COORD, EXEC, task_env as task_env
from tests.test_merge_alias_branch_resolution import _add_worktree, _git


BRANCH = "hw/A845/work"
FILE = "第一章.py"
pytestmark = pytest.mark.asyncio


@pytest.fixture
async def feature(task_env, monkeypatch):
    repo = Path(task_env["workspace"])
    pid = task_env["project_id"]
    for kind in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{kind}_NAME", "HiveWeave")
        monkeypatch.setenv(f"GIT_{kind}_EMAIL", "test@hiveweave.local")
    _git(repo, "init", "-b", "main")
    (repo / ".gitignore").write_text(".hiveweave/\n")
    _git(repo, "add", ".gitignore")
    _git(repo, "commit", "-m", "init")
    wt = _add_worktree(repo, "A845", BRANCH, FILE)
    leaf = dict(id=EXEC, project_id=pid, short_id="A845", workspace_path=str(wt))
    mid = dict(id=COORD, project_id=pid, short_id="A843", workspace_path=str(repo))

    async def agent(aid, *args, **kwargs):
        return {EXEC: leaf, COORD: mid}.get(aid)

    monkeypatch.setattr("hiveweave.db.meta.get_agent_by_id", agent)
    for fn in ("get_agent", "resolve_agent"):
        monkeypatch.setattr("hiveweave.services.org.OrgService." + fn, AsyncMock(side_effect=agent))
    monkeypatch.setattr("hiveweave.services.org.OrgService.list_agents", AsyncMock(return_value=[leaf, mid]))
    monkeypatch.setattr("hiveweave.tools.misc_tools._get_worktree_context", AsyncMock(return_value=(str(repo), "A843", pid)))
    monkeypatch.setattr("hiveweave.tools.tasks.review._helpers.get_project_id", AsyncMock(return_value=pid))
    monkeypatch.setattr("hiveweave.services.inbox.InboxService.send_message", AsyncMock())
    monkeypatch.setattr("hiveweave.services.inbox.InboxService.supersede_watchdog_messages", AsyncMock())
    monkeypatch.setattr("hiveweave.agents.trigger.trigger_subordinate", AsyncMock())
    monkeypatch.setattr("hiveweave.services.attestation.has_valid_waiver", AsyncMock(return_value=True))
    return TaskService(), pid, repo, wt


async def submit(ts, pid, *, title="Feature", approve=True, **extra):
    tid = await ts.create_task(pid, title, title, creator_id=COORD, assignee_id=EXEC)
    await ts.claim_task(pid, tid, EXEC)
    await ts.start_task(pid, tid)
    await ts.submit_task(pid, tid, evidence={
        "files_changed": [FILE], "tests_passed": True, "test_output": "ok", **extra,
    })
    if approve:
        await ts.start_review(pid, tid)
        await ts.review_task(pid, tid, "approve")
    return tid


async def merge(repo, tid):
    result = await git_worktree_merge_tool(
        GitWorktreeMergeParams(branchName=BRANCH, taskId=tid), COORD, str(repo)
    )
    assert result.success, result.error


async def receipts(pid, tid):
    return [json.loads(r["payload"])["merge_commit"] for r in await _query(
        pid, "SELECT payload FROM task_events WHERE task_id=? AND event_type='task.merged'", [tid]
    )]


async def test_review_approve_closes_the_actual_merge_once(feature):
    ts, pid, repo, wt = feature
    tid = await submit(ts, pid, approve=False)
    result = await review_task_tool(
        ReviewTaskParams(task_id=tid, decision="approve", feedback="LGTM"), COORD, str(repo)
    )
    assert result.success, result.error
    assert (repo / FILE).read_bytes() == (wt / FILE).read_bytes()
    task = await ts.get_task(pid, tid)
    assert task["status"] == "closed"
    assert result.extra["task_status"] == task["status"]
    assert result.extra["merge_commit"] == task["evidence"]["merge_commit"]
    assert task["evidence"].get("merge_waived") is not True
    await merge(repo, tid)
    assert await receipts(pid, tid) == [task["evidence"]["merge_commit"]]
    assert len(await _query(pid, "SELECT id FROM task_events WHERE task_id=? AND to_status='closed'", [tid])) == 1


async def test_retry_requires_clean_tree_and_a_real_receipt(feature):
    ts, pid, repo, wt = feature
    tid = await submit(ts, pid)
    with patch.object(TaskService, "close_task", AsyncMock(side_effect=RuntimeError("interrupted"))):
        await merge(repo, tid)
    [landed] = await receipts(pid, tid)
    (wt / "extra.py").write_text("pending\n")
    await merge(repo, tid)
    assert (await ts.get_task(pid, tid))["status"] == "approved"
    await _execute(pid, "UPDATE tasks SET updated_at=1 WHERE id=?", [tid])
    await ts.migrate_orphan_approved(pid)
    assert (await ts.get_task(pid, tid))["status"] == "approved"
    (wt / "extra.py").rename(repo / ".hiveweave" / "extra.py")
    await asyncio.gather(merge(repo, tid), merge(repo, tid))
    assert (await ts.get_task(pid, tid))["status"] == "closed"
    assert await receipts(pid, tid) == [landed]
    assert len(await _query(pid, "SELECT id FROM task_events WHERE task_id=? AND to_status='closed'", [tid])) == 1
    fake = await submit(ts, pid, merge_commit=landed, merged_by=COORD)
    await merge(repo, fake)
    assert (await ts.get_task(pid, fake))["status"] == "approved"
    assert await receipts(pid, fake) == []


async def test_next_task_on_same_branch_and_file_preserves_first_receipt(feature):
    ts, pid, repo, wt = feature
    first = await submit(ts, pid)
    with patch.object(TaskService, "close_task", AsyncMock(side_effect=RuntimeError("interrupted"))):
        await merge(repo, first)
    [landed] = await receipts(pid, first)
    (wt / FILE).write_text("print(2)\n")
    _git(wt, "commit", "-am", "second")
    second = await submit(ts, pid, title="Another")
    await merge(repo, first)
    assert (repo / FILE).read_bytes() != (wt / FILE).read_bytes()
    assert (await ts.get_task(pid, first))["status"] == "approved"
    await merge(repo, second)
    assert await receipts(pid, first) == [landed]
    assert (await ts.get_task(pid, first))["evidence"]["merge_commit"] == landed
    assert (await ts.get_task(pid, second))["status"] == "closed"
    await merge(repo, None)
    assert (await ts.get_task(pid, first))["status"] == "closed"


async def test_verify_child_keeps_its_own_review_gate(feature):
    ts, pid, repo, _wt = feature
    tid = await submit(ts, pid)
    child = await ts.create_task(
        pid, "Inspection", "inspect", creator_id=COORD, assignee_id="independent-qa",
        parent_task_id=tid, source="system", kind=VERIFY_KIND,
    )
    with patch("hiveweave.tools.tasks.verify_merge._nudge_one_verify_task", AsyncMock(return_value=True)):
        await merge(repo, tid)
        await merge(repo, tid)
    assert (await ts.get_task(pid, tid))["status"] == "verifying"
    assert (await ts.get_task(pid, child))["status"] == "created"
    assert len(await receipts(pid, tid)) == 1


async def test_receipt_whose_commit_is_not_on_main_cannot_close(feature):
    ts, pid, repo, _wt = feature
    from hiveweave.tools.tasks.verify_merge import _stamp_merge_fact_on_parent_tasks

    tid = await submit(ts, pid)
    with patch.object(TaskService, "close_task", AsyncMock(side_effect=RuntimeError("interrupted"))):
        await merge(repo, tid)
    unrelated = _add_worktree(repo, "A911", "hw/A911/work", "unrelated.py")
    sha = _git(unrelated, "rev-parse", "HEAD").strip()
    other = await submit(ts, pid, title="Second")
    await _stamp_merge_fact_on_parent_tasks(
        pid, [await ts.get_task(pid, other)], merged_by=COORD, merge_commit=sha,
        merged_files=[FILE], target_branch="main",
    )
    await merge(repo, other)
    assert (await ts.get_task(pid, other))["status"] == "approved"


async def test_approval_cannot_turn_a_submitted_sha_into_a_merge_receipt(feature):
    ts, pid, repo, _wt = feature
    await merge(repo, await submit(ts, pid))
    bogus = await submit(ts, pid, title="Documentation", approve=False,
                         files_changed=[], merge_commit=_git(repo, "rev-parse", "HEAD").strip())
    await review_task_tool(
        ReviewTaskParams(task_id=bogus, decision="approve", feedback="LGTM"), COORD, str(repo)
    )
    assert (await ts.get_task(pid, bogus))["status"] != "closed"


async def test_zero_ahead_preserves_unfulfilled_merge_duty(feature):
    from hiveweave.services.obligation import ObligationLedger

    ts, pid, repo, _wt = feature
    await merge(repo, await submit(ts, pid))
    tid = await submit(ts, pid, title="Follow-up")
    ledger = ObligationLedger()
    await ledger.create(pid, owner_agent_id=COORD, obligation_type="merge",
                        task_id=tid, context={"short_id": "A845"})
    await merge(repo, None)
    await merge(repo, tid)
    pending = await ledger.get_pending_for_agent(pid, COORD)
    assert any(o["task_id"] == tid and o["obligation_type"] == "merge" for o in pending)
    assert (await ts.get_task(pid, tid))["status"] == "approved"
    assert await receipts(pid, tid) == []


async def test_unrelated_branch_changes_do_not_land_a_task(feature):
    ts, pid, repo, wt = feature
    tid = await submit(ts, pid, files_changed=["absent.py"])
    await merge(repo, None)
    assert (repo / FILE).read_bytes() == (wt / FILE).read_bytes()
    assert (await ts.get_task(pid, tid))["status"] == "approved"
    assert await receipts(pid, tid) == []


async def test_assignee_alone_is_not_a_task_receipt(feature):
    from hiveweave.tools.tasks.verify_merge import nudge_verify_tasks_after_merge

    ts, pid, repo, _wt = feature
    await merge(repo, await submit(ts, pid))
    tid = await submit(ts, pid, title="Unrelated")
    await nudge_verify_tasks_after_merge(
        pid, COORD, merged_agent_id=EXEC, merged_branch=BRANCH, merged_files=None,
        merge_commit=_git(repo, "rev-parse", "HEAD").strip(), target_branch="main",
    )
    assert await receipts(pid, tid) == []
    assert (await ts.get_task(pid, tid))["status"] == "approved"
