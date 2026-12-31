"""Materialize the project workspace policy when a manager issues an order."""
from __future__ import annotations

import time
from typing import Any

from .db import _execute_tx, _query

_MODE_LABELS = {
    "isolated": "独立工作树",
    "shared": "项目共享目录",
    "partitioned": "按执行人分区",
    "main_serial": "项目主目录串行写入",
    "read_only": "只读",
}
WORKSPACE_MODES = tuple(_MODE_LABELS)
WORKSPACE_MODE_SCHEMA: dict[str, Any] = {
    "type": "string",
    "aliases": ["workspace_mode"],
    "enum": list(WORKSPACE_MODES),
    "description": (
        "Workspace policy for a NEW task only. Omit to inherit the CEO's project default. "
        "isolated = existing worktree with normal tools (choose for builds, tests and shell). "
        "shared = shared project files, partitioned = per-assignee files, main_serial = "
        "one writer on MAIN, read_only = no writes. Non-isolated tasks use workspace_file "
        "without a shell. Prefer submitGate=docs with attest_doc_review for documents."
    ),
}


def describe_workspace(mode: str, task_id: str | None) -> str:
    heading = f"workspaceMode={mode}（{_MODE_LABELS[mode]}）"
    if mode == "isolated":
        return heading
    write = "" if mode == "read_only" else "用 write 新建，更新已有文件须传回 expectedSha256。"
    return (
        f"{heading}。用 workspace_file(taskId={task_id}, action=list) 查看目录，用 read 读取相对路径。{write}"
        "认领后即可查看。写入前用 update_task_status 进入 running。文档任务用 attest_doc_review 取证。"
        "提交门仍生效，需要 Shell 的任务请发单人使用 isolated。"
    )


def _validate_mode(mode: str) -> str:
    if mode not in WORKSPACE_MODES:
        raise ValueError(f"workspaceMode must be one of {', '.join(WORKSPACE_MODES)}")
    return mode


async def _dispatcher(pid: str, actor_id: str) -> dict:
    from hiveweave.services.policy import Capability, has_capability

    rows = await _query(pid, "SELECT * FROM agents WHERE project_id=? AND id=?", [pid, actor_id])
    actor = dict(rows[0]) if rows else {}
    if actor.get("status") != "active" or not has_capability(actor, Capability.DISPATCH):
        raise ValueError("Only active dispatchers in this project can choose workspace policies.")
    return actor


async def get_default(pid: str) -> str:
    rows = await _query(pid, "SELECT workspace_mode FROM project_meta WHERE project_id=?", [pid])
    return _validate_mode(rows[0]["workspace_mode"]) if rows else "isolated"


async def should_provision_worktree(pid: str, *, root: str = "", short_id: str = "") -> bool:
    """Eager allocation for traditional projects, otherwise only for isolated work."""
    from hiveweave.db.project import ProjectDbError
    from hiveweave.services.git_worktree import _assignee_needs_write_worktree

    try:
        if await get_default(pid) == "isolated":
            return True
    except ProjectDbError:
        return True
    return bool(root and short_id and await _assignee_needs_write_worktree(root, short_id))


async def manage(pid: str, actor_id: str, action: str, mode: str | None = None) -> dict:
    from hiveweave.services.policy import infer_role_family

    actor = await _dispatcher(pid, actor_id)
    if action == "get" and mode is None:
        return {"workspaceMode": await get_default(pid)}
    if action != "set" or mode is None:
        raise ValueError("Use get without workspaceMode or set with workspaceMode.")
    if actor.get("parent_id") or infer_role_family(actor) != "ceo":
        raise ValueError("Only the root CEO can set the project workspace policy.")
    await _execute_tx(pid, [(
        "INSERT INTO project_meta(project_id, workspace_mode, updated_at) VALUES (?,?,?) "
        "ON CONFLICT(project_id) DO UPDATE SET workspace_mode=excluded.workspace_mode, "
        "updated_at=excluded.updated_at",
        [pid, _validate_mode(mode), int(time.time() * 1000)],
    )])
    return {"workspaceMode": mode, "appliesTo": "new orders only"}


async def resolve_for_order(
    pid: str, creator: str, requested: str | None, source: str, kind: str | None,
) -> str:
    if source == "system" or kind is not None:
        if requested is not None:
            raise ValueError("Platform tasks and VERIFY own their workspace. Omit workspaceMode.")
        return "isolated"
    if requested is None:
        return await get_default(pid)
    await _dispatcher(pid, creator)
    return _validate_mode(requested)
