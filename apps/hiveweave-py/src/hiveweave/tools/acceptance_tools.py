"""Manager-only interface to versioned task rules and issuer defaults."""
from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from hiveweave.services.tasks.acceptance_profiles import manage
from hiveweave.services.tasks.acceptance_rules import encode
from hiveweave.tools.base import tool
from hiveweave.tools.helpers import get_project_id
from hiveweave.tools.result import ToolResult

DESCRIPTION = (
    "Manage acceptance rules. list/set/clear defaults by submitGate: team means your own "
    "future orders, project means all future orders (root CEO only). To update/clear, "
    "pass expectedDigest from list. For a disputed unsubmitted task, only its original "
    "non-executing issuer may revise the task-specific layer with taskId, reason, "
    "expectedDigest from get_tasks and new rules. Retains frozen inherited requirements."
)


class ManageAcceptanceParams(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    action: Literal["list", "set", "clear", "revise"]
    scope: Literal["project", "team"] = "team"
    submit_gate: str | None = Field(None, alias="submitGate")
    task_id: str | None = Field(None, alias="taskId")
    expected_digest: str | None = Field(None, alias="expectedDigest")
    reason: str | None = Field(None, max_length=500)
    rules: dict[str, Any] | None = None


@tool("manage_acceptance", DESCRIPTION, requires_workspace=False, security_level="standard")
async def manage_acceptance_tool(
    params: ManageAcceptanceParams, agent_id: str, workspace: str,
) -> ToolResult:
    pid = await get_project_id(agent_id)
    if not pid:
        return ToolResult.err("Select a project first.")
    try:
        reply = await manage(pid, agent_id, params.action, scope=params.scope,
                             gate=params.submit_gate, rules=params.rules, expected=params.expected_digest,
                             task_id=params.task_id, reason=params.reason)
    except ValueError as exc:
        return ToolResult.err(str(exc))
    return ToolResult.ok(encode(reply), **reply)
