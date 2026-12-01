"""Management slimming P2 tests: inline auto-merge on approve & safe pytest-exclude injection."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from hiveweave.services.process_registry import _inject_hiveweave_test_exclude
from hiveweave.tools.result import ToolResult


def test_git_commit_and_quoted_pytest_not_corrupted():
    cmd1 = 'git commit -m "docs(readme): sync pytest count to 328"'
    rewritten1, note1 = _inject_hiveweave_test_exclude(cmd1)
    assert rewritten1 == cmd1 and note1 is None

    cmd2 = 'echo "please run pytest tests/"'
    rewritten2, note2 = _inject_hiveweave_test_exclude(cmd2)
    assert rewritten2 == cmd2 and note2 is None

    # Real pytest invocation MUST still get excludes injected
    cmd3 = "uv run pytest -q tests/"
    rewritten3, _ = _inject_hiveweave_test_exclude(cmd3)
    assert "--ignore=.hiveweave" in rewritten3


@pytest.mark.asyncio
async def test_review_approve_auto_merges_when_owner_and_clean_ahead():
    from hiveweave.tools.tasks.review import ReviewTaskParams, review_task_tool

    task_row = {
        "id": "task-p2-11111111",
        "project_id": "proj-p2",
        "title": "Implement module",
        "status": "submitted",
        "creator_id": "coord-1",
        "assignee_id": "exec-1",
        "evidence": {"no_code_change": False},
    }
    task_after = dict(task_row, status="approved")

    fake_ts = MagicMock()
    fake_ts.get_task = AsyncMock(side_effect=[task_row, task_after])
    fake_ts.start_review = AsyncMock(return_value=task_row)
    fake_ts.review_task = AsyncMock(return_value=task_after)
    fake_ts._is_verify_task = MagicMock(return_value=False)

    fake_org = MagicMock()
    fake_org.resolve_agent = AsyncMock(return_value={"id": "exec-1", "short_id": "A779"})
    fake_org.get_agent = AsyncMock(return_value={"id": "coord-1", "project_id": "proj-p2"})

    mock_merge = AsyncMock(
        return_value=ToolResult.ok("Merged hw/A779/work into main (commit abc1234)")
    )
    mock_wake = AsyncMock()

    with (
        patch("hiveweave.tools.tasks.review._helpers.get_project_id", AsyncMock(return_value="proj-p2")),
        patch("hiveweave.services.task.TaskService", return_value=fake_ts),
        patch("hiveweave.services.org.OrgService", return_value=fake_org),
        patch("hiveweave.services.inbox.InboxService.send_message", AsyncMock()),
        patch("hiveweave.agents.trigger.trigger_subordinate", AsyncMock()),
        patch("hiveweave.services.worktree_review.agent_worktree_path", AsyncMock(return_value="/ws/.hiveweave/worktrees/A779")),
        patch("hiveweave.services.worktree_review.project_main_workspace", AsyncMock(return_value="/ws")),
        patch("hiveweave.services.worktree_review.worktree_commits_ahead", AsyncMock(return_value=2)),
        patch("hiveweave.services.worktree_review.effective_delivery", AsyncMock(return_value={"dirty_count": 0})),
        patch("hiveweave.services.attestation.has_valid_waiver", AsyncMock(return_value=True)),
        patch("hiveweave.tools.misc_tools.git_worktree_merge_tool", mock_merge),
        patch("hiveweave.tools.tasks.review._inject_merge_pending_wake", mock_wake),
    ):
        res = await review_task_tool(
            ReviewTaskParams(task_id="task-p2-11111111", decision="approve", feedback="LGTM"),
            agent_id="coord-1",
            workspace="/ws",
        )

    assert res.success, res.error
    assert "AUTO-MERGED" in res.output
    mock_merge.assert_awaited_once()
    mock_wake.assert_not_awaited()


@pytest.mark.asyncio
async def test_review_approve_falls_back_to_merge_pending_on_conflict():
    from hiveweave.tools.tasks.review import ReviewTaskParams, review_task_tool

    task_row = {
        "id": "task-p2-22222222",
        "project_id": "proj-p2",
        "title": "Conflicting module",
        "status": "submitted",
        "creator_id": "coord-1",
        "assignee_id": "exec-1",
        "evidence": {},
    }
    task_after = dict(task_row, status="approved")

    fake_ts = MagicMock()
    fake_ts.get_task = AsyncMock(side_effect=[task_row, task_after])
    fake_ts.start_review = AsyncMock(return_value=task_row)
    fake_ts.review_task = AsyncMock(return_value=task_after)
    fake_ts._is_verify_task = MagicMock(return_value=False)

    fake_org = MagicMock()
    fake_org.resolve_agent = AsyncMock(return_value={"id": "exec-1", "short_id": "A780"})
    fake_org.get_agent = AsyncMock(return_value={"id": "coord-1", "project_id": "proj-p2"})

    mock_merge = AsyncMock(return_value=ToolResult.err("Merge conflict in app.py; aborted"))
    mock_wake = AsyncMock()

    with (
        patch("hiveweave.tools.tasks.review._helpers.get_project_id", AsyncMock(return_value="proj-p2")),
        patch("hiveweave.services.task.TaskService", return_value=fake_ts),
        patch("hiveweave.services.org.OrgService", return_value=fake_org),
        patch("hiveweave.services.inbox.InboxService.send_message", AsyncMock()),
        patch("hiveweave.agents.trigger.trigger_subordinate", AsyncMock()),
        patch("hiveweave.services.worktree_review.agent_worktree_path", AsyncMock(return_value="/ws/.hiveweave/worktrees/A780")),
        patch("hiveweave.services.worktree_review.project_main_workspace", AsyncMock(return_value="/ws")),
        patch("hiveweave.services.worktree_review.worktree_commits_ahead", AsyncMock(return_value=1)),
        patch("hiveweave.services.worktree_review.effective_delivery", AsyncMock(return_value={"dirty_count": 0})),
        patch("hiveweave.services.attestation.has_valid_waiver", AsyncMock(return_value=True)),
        patch("hiveweave.tools.misc_tools.git_worktree_merge_tool", mock_merge),
        patch("hiveweave.tools.tasks.review._inject_merge_pending_wake", mock_wake),
    ):
        res = await review_task_tool(
            ReviewTaskParams(task_id="task-p2-22222222", decision="approve", feedback="LGTM"),
            agent_id="coord-1",
            workspace="/ws",
        )

    assert res.success, res.error
    assert "auto-merge fallback" in res.output
    mock_merge.assert_awaited_once()
    mock_wake.assert_awaited_once()
