"""Task-scoped workspace access. Persistent agent worktree bindings stay intact."""
from __future__ import annotations

from .db import _query


def managed(task: dict | None) -> bool:
    return (task or {}).get("workspace_mode", "isolated") != "isolated"


def requires_receipt(task: dict | None) -> bool:
    return managed(task) or (task or {}).get("acceptance_rules") is not None


# The database owns the slot. A crash, rework or reassignment cannot leave a
# separate in-memory lease out of sync with the task ledger.
def workspace_triggers() -> list[str]:
    return [f"""
        CREATE TRIGGER IF NOT EXISTS workspace_slot_{name}
        BEFORE {operation} ON tasks
        WHEN NEW.status='running' AND NEW.is_archived=0
        BEGIN
          SELECT RAISE(ABORT, 'Main workspace busy. Wait for the running main_serial task.')
          WHERE NEW.workspace_mode='main_serial' AND EXISTS (
            SELECT 1 FROM tasks WHERE project_id=NEW.project_id AND id<>NEW.id
              AND status='running' AND is_archived=0 AND workspace_mode='main_serial'
          );
          SELECT RAISE(ABORT, 'Finish or block the active task before switching workspace modes.')
          WHERE EXISTS (
            SELECT 1 FROM tasks WHERE project_id=NEW.project_id AND id<>NEW.id
              AND status='running' AND is_archived=0 AND assignee_id=NEW.assignee_id
              AND workspace_mode<>NEW.workspace_mode
          );
        END
    """ for name, operation in (
        ("insert", "INSERT"),
        ("update", "UPDATE OF status,assignee_id,is_archived,workspace_mode"),
    )]


# Explicit capabilities for brokered work. Unregistered future tools, MCP
# tools and subprocesses never acquire implicit write access to a shared root.
_SAFE = frozenset({
    "workspace_file", "attest_doc_review", "question", "calculate",
    "get_tasks", "claim_task", "update_task_status", "submit_task", "update_progress",
    "read_skill", "list_available_skills", "read_memory", "write_memory", "todowrite",
    "get_platform_state", "commit_turn", "wait_on", "defer_task_advance",
    "send_message", "message_superior", "message_subordinate", "message_peer", "message_team",
    "ask_agent", "notify_agent", "message_user", "schedule_alarm", "list_alarms", "cancel_alarm",
    "write_work_log", "read_work_logs", "read_charter", "read_goals", "view_org_chart",
    "list_subordinates", "check_agent_status", "list_available_mcp", "read_roster",
    "create_task", "dispatch_task", "manage_workspace_policy", "manage_acceptance",
    "cancel_task", "remove_task_dependency", "unclaim_task", "reassign_task",
    "hire_agent", "dismiss_agent", "transfer_agent", "list_agent_templates",
    "update_goals", "save_charter", "update_roster",
    "waive_attestation", "waive_merge", "review_task",
})


async def workspace_denial(agent: dict, tool: str) -> str | None:
    pid, aid = agent.get("project_id"), agent.get("id")
    if not pid or not aid or tool in _SAFE:
        return None
    from .db import _ensure_schema

    await _ensure_schema(pid)
    rows = await _query(pid,
        "SELECT workspace_mode,status,assignee_id FROM tasks WHERE project_id=? AND is_archived=0 "
        "AND ((assignee_id=? AND status IN ('claimed','running')) OR "
        "(workspace_mode='main_serial' AND status='running')) ORDER BY status DESC",
        [pid, aid])
    own = [r for r in rows if r["assignee_id"] == aid]
    current = [r for r in own if r["status"] == "running"] or own
    for row in current:
        if row["workspace_mode"] != "isolated":
            return (f"{row['workspace_mode']} 工单仅通过 workspace_file(taskId, action, path) "
                    "操作文件。claimed 即可 list、read，写入须为可写工单且已 running。"
                    "需要命令行时请另派 isolated 工单。")
    from hiveweave.services.git_worktree.ensure import agent_gets_write_worktree
    if not agent.get("workspace_path") and not current and agent_gets_write_worktree(agent):
        from .workspace_policy import get_default

        if await get_default(pid) != "isolated" and tool != "git_worktree_merge":
            return "尚未绑定独立工作树。受管工单请使用 workspace_file，需要命令行请先派 isolated 工单。"
    if any(r["workspace_mode"] == "main_serial" and r["status"] == "running" for r in rows):
        if not agent_gets_write_worktree(agent) or tool not in {
            "read_file", "list_files", "grep", "search_files", "write_file", "edit_file",
            "create_directory", "move_file", "delete_file", "delete_directory", "apply_patch",
        }:
            return "主目录有 main_serial 工单正在写入。请等待释放后再执行该工具。"
    return None
