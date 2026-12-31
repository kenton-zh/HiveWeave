"""Reconcile an approved leaf with the merge recorded for this approval."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

from .db import _query

if TYPE_CHECKING:
    from .verify import VerifyMixin


async def current_merge_receipt(project_id: str, task: dict) -> dict | None:
    """Only the platform outbox binds a merge to a task. Evidence is user input.

    A second approval after rework invalidates the previous receipt, including
    transitions in the same millisecond. Use insertion order within the ledger.
    """
    evidence = task.get("evidence") or {}
    if not isinstance(evidence, dict) or not evidence.get("merge_commit"):
        return None
    rows = await _query(
        project_id,
        "SELECT event_type, payload FROM task_events "
        "WHERE task_id=? AND event_type IN ('task.approved', 'task.merged') "
        "ORDER BY rowid DESC LIMIT 1",
        [task["id"]],
    )
    if not rows or rows[0]["event_type"] != "task.merged":
        return None
    payload = json.loads(rows[0]["payload"])
    if payload.get("merge_commit") != evidence["merge_commit"]:
        return None
    return payload


async def settle_receipted_merge(ts: VerifyMixin, project_id: str, task: dict) -> bool:
    """Finish through the normal close gate. A missing/dirty tree isn't proof."""
    from hiveweave.services.git_worktree import _git, _resolve_base_branch
    from hiveweave.services.worktree_review import (
        agent_worktree_path, effective_delivery, project_main_workspace,
    )

    if (task.get("status") != "approved" or task.get("is_archived")
            or ts._is_verify_task(task) or not task.get("assignee_id")):
        return False
    receipt = await current_merge_receipt(project_id, task)
    if not receipt:
        return False
    main = await project_main_workspace(project_id)
    tree = await agent_worktree_path(task["assignee_id"])
    if not main or not tree:
        return False
    base = await _resolve_base_branch(main)
    if not base or receipt.get("target_branch") != base:
        return False
    landed, _ = await _git(
        ["merge-base", "--is-ancestor", receipt["merge_commit"], f"refs/heads/{base}"], main
    )
    if not landed:
        return False
    delivery = await effective_delivery(main, tree, target_branch=base)
    if delivery.get("commits_ahead") != 0 or delivery.get("dirty_count") != 0:
        return False
    children = await _query(
        project_id,
        "SELECT kind FROM tasks WHERE parent_task_id=? AND is_archived=0 AND status<>'closed'",
        [task["id"]],
    )
    if any(ts._is_verify_task(dict(child)) for child in children):
        return False
    await ts.close_task(project_id, task["id"], reason_code="merged")
    return True
