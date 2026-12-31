"""Agent adapter for task-scoped collaboration files."""
from __future__ import annotations

import sqlite3
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from hiveweave.tools.base import tool
from hiveweave.tools.helpers import get_project_id
from hiveweave.tools.result import ToolResult

WORKSPACE_FILE_DESCRIPTION = (
    "Access managed files. Assignees can list/read from claimed, write only when running. "
    "The task's issuer or reviewer with REVIEW can read. Paths are relative to its assigned "
    "workspace. list defaults to the root. read returns UTF-8 text and sha256. "
    "write creates a new file with content (up to 256 KiB). To replace a file, "
    "read it first and supply its expectedSha256. read_only tasks cannot write. "
    "Managers: to pass one approved file to another assignee, use action=handoff, "
    "taskId=source, path, targetTaskId=order you issued. The recipient gets a read call automatically. "
    "Recipients (including isolated): get_tasks(taskId=your order) lists workspaceHandoffs once claimed. "
    "Use action=read with the listed source taskId, targetTaskId and path. No directory access."
)


class WorkspaceFileParams(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    task_id: str = Field(alias="taskId", min_length=1, json_schema_extra={"aliases": ["task_id"]})
    action: Literal["list", "read", "write", "handoff"]
    target_task_id: str | None = Field(None, alias="targetTaskId", min_length=1)
    path: str = Field("", max_length=320)
    content: str | None = Field(None, max_length=262144)
    expected_sha256: str | None = Field(
        None, alias="expectedSha256", min_length=64, max_length=64,
        json_schema_extra={"aliases": ["expected_sha256"]},
    )


@tool("workspace_file", WORKSPACE_FILE_DESCRIPTION, requires_workspace=False, security_level="file_op")
async def workspace_file_tool(
    params: WorkspaceFileParams, agent_id: str, workspace: str,
) -> ToolResult:
    from hiveweave.services.tasks.acceptance_rules import encode
    from hiveweave.services.tasks.workspace_files import access_workspace_file

    project_id = await get_project_id(agent_id)
    if not project_id:
        return ToolResult.err("Select a project first.", remedy="Select the agent's project.")
    try:
        result = await access_workspace_file(
            project_id, agent_id, params.task_id, params.action,
            path=params.path, content=params.content, expected_sha256=params.expected_sha256,
            target_task_id=params.target_task_id,
        )
    except ValueError as exc:
        order = params.target_task_id or params.task_id
        return ToolResult.err(
            str(exc), remedy=f"Check assignment, status and workspace with get_tasks(taskId={order})."
        )
    except (OSError, sqlite3.Error) as exc:
        return ToolResult.err(
            f"Workspace file unavailable ({type(exc).__name__}).",
            remedy="Check the path and workspace before retrying.",
        )
    content = result.pop("content", None)
    output = encode(result)
    if content is not None:
        output += "\n" + content
    return ToolResult.ok(output, **result)
