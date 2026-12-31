"""Workspace policy management for order issuers."""
from __future__ import annotations

import json
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from hiveweave.services.tasks.workspace_policy import WORKSPACE_MODES, manage
from hiveweave.tools import helpers
from hiveweave.tools.base import tool
from hiveweave.tools.result import ToolResult

DESCRIPTION = (
    "get the project workspace policy as an active dispatcher. Only the root CEO may "
    "set the default for future orders. Existing tasks keep their frozen workspaceMode. "
    "Use workspaceMode on create_task or dispatch_task to override for a new task."
)


class ManageWorkspacePolicyParams(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    action: Literal["get", "set"]
    workspace_mode: str | None = Field(
        None, alias="workspaceMode",
        description="Required on set. Omit on get. Choose isolated for shell access.",
        json_schema_extra={"aliases": ["workspace_mode"], "enum": list(WORKSPACE_MODES)},
    )


@tool("manage_workspace_policy", DESCRIPTION, requires_workspace=False, security_level="standard")
async def manage_workspace_policy_tool(
    params: ManageWorkspacePolicyParams, agent_id: str, workspace: str,
) -> ToolResult:
    pid = await helpers.get_project_id(agent_id)
    if not pid:
        return ToolResult.err("Select a project first.")
    try:
        reply = await manage(pid, agent_id, params.action, params.workspace_mode)
    except ValueError as exc:
        return ToolResult.err(str(exc))
    return ToolResult.ok(json.dumps(reply), **reply)
