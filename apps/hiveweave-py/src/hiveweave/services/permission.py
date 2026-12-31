"""Permission service — tool permission evaluation with capability hard gates.

契约 08 + P0 Hard Gates:
- Evaluation order: hard capability deny → user deny → ask → allow → role/mode fallback
- allowed_tools MUST NOT elevate past hard capability denies
- 4 模式: readonly, readwrite, full, custom (executor fallback)
"""

import json
import re
from typing import Any

import structlog

from hiveweave.db import meta as meta_db
from hiveweave.services.policy import (
    infer_role_family,
    policy_service,
    tool_hard_deny,
)

logger = structlog.get_logger()

# ──────────────────────────────────────────────────────────────────────────
# Tool presets — visibility for LLM tool lists (not sole authorization)
# Hard capability in PolicyService is the real gate.
# ──────────────────────────────────────────────────────────────────────────

_BASE_TOOLS = frozenset({
    "grep", "question", "todowrite", "websearch", "webfetch",
    "calculate",
    "schedule_alarm", "list_alarms", "cancel_alarm",
    "review", "read_file", "list_files", "read_skill", "list_available_skills",
    "read_memory", "write_memory", "consolidate_memories",
    "send_message", "message_superior", "message_subordinate",
    "message_peer", "message_team",
    "ask_agent", "notify_agent", "commit_turn", "defer_task_advance",
    "wait_on",  # T16 auto 挂起工具（执行面全员放行；可见面在下面 discard + agent.py auto 接线）
    "lookup_dev_server",
    "read_roster", "update_roster", "write_work_log",
    "list_subordinates", "check_agent_status",
    "get_platform_state",
    "read_charter", "read_goals", "view_org_chart", "read_work_logs",
    "git_worktree_list", "git_worktree_status",
    "get_tasks",
    "claim_task", "update_task_status", "submit_task", "update_progress",
    "attest_doc_review", "workspace_file",
    "look_at_image",
})

CEO_TOOLS = _BASE_TOOLS | frozenset({
    # CEO: 行政 + 里程碑验收 + 文档权 + MAIN 本地写码/执行（SOURCE_WRITE/
    # BASH_SHELL 能力位见 policy；写码收敛到 MAIN 工作树——CEO 无 worktree）。
    # 仍无 run_tests（TEST_RUN；测试执行经 bash 覆盖）/spawn_subagent（派单链
    # 替代）；browse 可看产品。关闸走 waive_attestation(单条 taskId)；
    # 自己的出证仍不算 approve。不能一次关掉所有任务。
    "check_agent_progress",
    # write/edit 任意路径（SOURCE_WRITE 落地后源码/配置不再被 policy 拒）；
    # 文件操作六件套（patch/删除/移动/建目录/搜索）与单兵主 agent 工具面对齐
    # ——「先追平单兵」，写码协作仍靠提示词引导派中层/叶子，不靠工具面硬拦
    "write_file", "edit_file",
    "apply_patch", "delete_file", "move_file",
    "create_directory", "delete_directory", "search_files",
    # MAIN 本地 shell（bash 系在 Windows pwsh 宿主上由 host filter 换成 pwsh 系；
    # MAIN 位的 bash_main/pwsh_main 对 CEO 是默认工作位——它没有 worktree）
    "bash", "bash_main", "pwsh", "pwsh_main",
    "browse", "browse_main",
    "create_task", "dispatch_task", "review_task", "manage_acceptance", "manage_workspace_policy",
    "cancel_task", "unclaim_task", "reassign_task", "remove_task_dependency",
    "waive_attestation",
    "waive_merge",
    "save_charter", "update_goals", "hire_agent", "list_agent_templates",
    "dismiss_agent", "transfer_agent",
    # merge/remove 仅作升级兜底 —— create 仍由系统侧在 dispatch/hire 时建
    "git_worktree_merge", "git_worktree_remove",
    # 终验对用户说
    "message_user",
    # 交付状态写者（DOC_WRITE 硬门 ⇒ CEO 专属；这里才是 CEO 真正消费的
    # 可见面清单 —— 放进 READWRITE_TOOLS/ALL_TOOLS 对 ceo 家族无效，
    # get_tools_for_agent 对 family == "ceo" 只读本集合。F4 守卫：
    # test_blocked_producers_h3::test_doc_write_exclusive_tools_visible_to_ceo）
    "mark_delivery_complete",
    # 团队开会（仅 ceo/coordinator 可开；family 硬门见 policy）
    "start_team_meeting",
    # 专家会诊（P4 模型分级：仅 ceo/coordinator/qa_lead 可调）
    "consult_expert",
    # MAIN 临时 Verifier（按需拉起独立黑盒验收 + 点对点打回闭环）
    "run_verifier",
})

COORDINATOR_BUILDER_TOOLS = _BASE_TOOLS | frozenset({
    # 中层（设计者+接缝工）：协调权 + 写码权（写码收敛到叶子间接缝；
    # 与 executor 同契约拥有独立 worktree）。
    "write_file",
    "bind_skill", "unbind_skill",
    "bind_mcp", "unbind_mcp", "list_available_mcp",
    "create_task", "dispatch_task", "review_task", "manage_acceptance", "manage_workspace_policy",
    # 台账出口：废弃/释放误绑任务 + 摘除错边 + 豁免 attestation（policy 已映射 DISPATCH/REVIEW）
    "cancel_task", "unclaim_task", "reassign_task", "remove_task_dependency",
    "waive_attestation",
    "waive_merge",
    "save_charter", "update_goals", "hire_agent", "list_agent_templates",
    "dismiss_agent", "transfer_agent",
    # merge/remove only — create is system-side on dispatch/hire
    "git_worktree_merge", "git_worktree_remove",
    "start_dev_server",
    "stop_dev_server",
    # 写码/验证工具
    "edit_file", "apply_patch", "deliver_patch", "delete_file", "move_file",
    "create_directory", "delete_directory", "search_files",
    "bash", "bash_main", "run_command", "run_tests", "run_smoke", "browse", "browse_main", "game_run_case", "game_run_case_main",
    "pwsh", "pwsh_main",
    "job_kill",
    "spawn_subagent",
    "generate_image",
    "git_worktree_checkpoint",
    "git_worktree_sync",
    "run_code_review", "run_security_audit", "run_perf_audit",
    "run_full_review",
    "request_code_audit",
    "assert_visual",
    # 团队开会（仅 ceo/coordinator 可开；family 硬门见 policy）
    "start_team_meeting",
    # 专家会诊（P4 模型分级：仅 ceo/coordinator/qa_lead 可调）
    "consult_expert",
    # MAIN 临时 Verifier：中层可发起，也可作为 builder 响应点对点打回
    "run_verifier",
    "reply_verifier",
})

# Legacy alias — builder coordinator 即原 COORDINATOR_TOOLS 语义的超集。
COORDINATOR_TOOLS = COORDINATOR_BUILDER_TOOLS

HR_TOOLS = _BASE_TOOLS | frozenset({
    "hire_agent", "dismiss_agent", "transfer_agent",
    "list_agent_templates",
    "bind_skill", "unbind_skill",
    "bind_mcp", "unbind_mcp",
    "list_available_mcp",
    "write_file",
})

# Executor base set（45 轮批次6 由误导性的 READONLY_TOOLS 改名——集合里
# 全是 bash/write/spawn 级工具，与 readonly 毫无关系）。审计遗留低危销项。
# Do NOT include hire/dispatch/bash elevation beyond builder semantics;
# PolicyService still hard-denies based on role family.
EXECUTOR_BASE_TOOLS = _BASE_TOOLS | frozenset({
    "bash", "bash_main", "python_script", "write_file", "browse", "browse_main", "assert_visual", "game_run_case", "game_run_case_main", "edit_file",
    "pwsh", "pwsh_main",
    "job_kill",
    "spawn_subagent",
    "generate_image",
    "bind_skill", "unbind_skill",
    # MCP 自助绑定（09-08）：叶子/qa 可见，capability 硬门 MCP_BIND 见 policy
    "bind_mcp", "unbind_mcp", "list_available_mcp",
    "start_dev_server",
    "stop_dev_server",
    "run_tests", "run_smoke", "apply_patch", "deliver_patch",
    "create_directory", "delete_file", "move_file", "search_files",
    "delete_directory",
    "run_code_review", "run_security_audit", "run_perf_audit", "run_full_review",
    "git_worktree_checkpoint",
    # MAIN→worktree 同步（executor/builder 自助把 MAIN 新提交合进自己的树；
    # capability 硬门 SOURCE_WRITE|MERGE 见 policy.TOOL_CAPABILITY）
    "git_worktree_sync",
    # 响应 MAIN Verifier 点对点打回（校验 worktree 绿灯测试后自动合入 MAIN）
    "reply_verifier",
})

# Legacy alias（tests/外部 import 仍在用；勿删）
READONLY_TOOLS = EXECUTOR_BASE_TOOLS

READWRITE_TOOLS = EXECUTOR_BASE_TOOLS | frozenset({
    "run_command",
    "request_code_audit",
    "mark_delivery_complete",  # #8：CEO 专属状态写者（见 policy.TOOL_CAPABILITY）
})

ALL_TOOLS = READWRITE_TOOLS | COORDINATOR_BUILDER_TOOLS | HR_TOOLS | frozenset({
    "run_command",
    "mark_delivery_complete",  # #8：与 CEO_TOOLS 同步（full mode）
    "git_worktree_create", "git_worktree_merge", "git_worktree_remove",
    "create_task", "dispatch_task", "review_task", "manage_acceptance", "manage_workspace_policy",
    "hire_agent", "dismiss_agent", "transfer_agent",
    "save_charter", "update_goals",
    "message_user",
})

# 工具本体（task_tools）无角色守卫；executor 滥用由两层拦截：
# policy 硬能力门（DISPATCH/REVIEW，executor 族不具备）+ 此集合 deny。
COORDINATOR_ONLY_TOOLS = frozenset({
    "create_task", "dispatch_task", "review_task", "manage_acceptance", "manage_workspace_policy",
    "cancel_task", "unclaim_task", "reassign_task", "remove_task_dependency",
    "waive_attestation",
    "waive_merge",
    "git_worktree_merge", "git_worktree_remove",
})


class PermissionService:
    """Evaluates tool permissions with hard capability gates first."""

    async def get_permission_mode(self, agent_id: str) -> str:
        agent = await meta_db.get_agent_by_id(agent_id)
        if agent is None:
            return "custom"
        return agent.get("permission_mode") or "readonly"

    async def evaluate(
        self, agent_id: str, tool_name: str, tool_args: dict | None = None
    ) -> str:
        """Evaluate whether a tool is allowed. Returns 'allow'/'deny'/'ask'."""
        decision, _reason = await self.evaluate_detailed(
            agent_id, tool_name, tool_args
        )
        return decision

    async def evaluate_detailed(
        self, agent_id: str, tool_name: str, tool_args: dict | None = None
    ) -> tuple[str, str | None]:
        """Like evaluate, but also returns a deny reason for the model.

        Order: hard capability → user deny → ask → allow → role/mode fallback.
        ``allowed_tools`` cannot override hard capability deny.
        Returns ``(action, reason)`` — reason is set only on deny.
        """
        agent = await meta_db.get_agent_by_id(agent_id)
        if agent is None:
            return "ask", None

        hard = policy_service.hard_check(agent, tool_name, tool_args)
        if hard:
            logger.info(
                "policy.hard_deny",
                agent_id=agent_id,
                tool=tool_name,
                reason=hard[:200],
            )
            return "deny", hard

        from .tasks.workspace_runtime import workspace_denial

        denial = await workspace_denial(agent, tool_name)
        if denial:
            return "deny", denial
        mode = agent.get("permission_mode") or "readonly"
        denied = self._parse_list(agent.get("denied_tools"))
        ask = self._parse_list(agent.get("ask_tools"))
        allowed = self._parse_list(agent.get("allowed_tools"))

        if self._matches_pattern(tool_name, denied, tool_args):
            return (
                "deny",
                f"User denied_tools rule blocks '{tool_name}' "
                "(operator configured deny — not a role-capability gap)",
            )
        if self._matches_pattern(tool_name, ask, tool_args):
            return "ask", None
        if self._matches_pattern(tool_name, allowed, tool_args):
            return "allow", None

        # MCP 绑定即用（45 轮 #9）：mcp__ 工具不在任何家族预设里——按
        # agent 绑定判定（server 绑定 + 工具表在册）。硬门与 denied/ask
        # glob 已在上文先生效，无 MCP 特殊权限分支（mcp__ 只是名字形状，
        # denied_tools 可按 `mcp__server__*` glob 配置）。
        if tool_name.startswith("mcp__"):
            from hiveweave.services import mcp_supervisor

            if await mcp_supervisor.agent_can_use(agent_id, tool_name):
                return "allow", None
            return (
                "deny",
                f"MCP tool '{tool_name}' is not bound to this agent "
                "(bind it with the bind_mcp tool first, or check server "
                "degraded state)",
            )

        family = infer_role_family(agent)
        permission_type = (agent.get("permission_type") or "").lower()

        if family == "verifier":
            from hiveweave.tools.verifier_tools import verifier_allowed_tool_names

            if tool_name in verifier_allowed_tool_names():
                return "allow", None
            return (
                "deny",
                f"Tool '{tool_name}' is not in the MAIN Verifier tool allowlist",
            )
        if family == "hr":
            if tool_name in HR_TOOLS:
                return "allow", None
            return (
                "deny",
                f"Tool '{tool_name}' is not in the HR tool allowlist",
            )
        if family == "ceo":
            if tool_name in CEO_TOOLS:
                return "allow", None
            return (
                "deny",
                f"Tool '{tool_name}' is not in the CEO tool allowlist",
            )
        if family == "coordinator" or permission_type == "coordinator":
            if (
                tool_name in COORDINATOR_ONLY_TOOLS
                or tool_name in COORDINATOR_BUILDER_TOOLS
            ):
                return "allow", None
            return (
                "deny",
                f"Tool '{tool_name}' is not in the coordinator tool allowlist",
            )

        if tool_name in COORDINATOR_ONLY_TOOLS:
            return (
                "deny",
                f"Tool '{tool_name}' is coordinator-only "
                f"(role_family={family or 'unknown'})",
            )

        if mode == "full":
            return "allow", None
        if mode == "readwrite":
            if tool_name in READWRITE_TOOLS:
                return "allow", None
            return "ask", None
        if mode == "readonly":
            if tool_name in READONLY_TOOLS:
                return "allow", None
            return "ask", None
        if mode == "custom":
            return "ask", None
        return "ask", None

    def get_tools_for_mode(self, mode: str) -> list[str]:
        if mode == "readonly":
            return sorted(READONLY_TOOLS)
        if mode == "readwrite":
            return sorted(READWRITE_TOOLS)
        if mode == "full":
            return sorted(ALL_TOOLS)
        return []

    def get_tools_for_agent(self, agent: dict[str, Any]) -> list[str]:
        family = infer_role_family(agent)
        names: frozenset[str] | set[str]
        if family == "verifier":
            from hiveweave.tools.verifier_tools import verifier_allowed_tool_names

            names = verifier_allowed_tool_names()
        elif family == "hr":
            names = HR_TOOLS
        elif family == "ceo":
            # 显式 ceo 分支 —— 禁止 unknown family 落 READWRITE 兜底泄漏工具。
            names = CEO_TOOLS
        elif family == "coordinator":
            names = COORDINATOR_BUILDER_TOOLS | COORDINATOR_ONLY_TOOLS
        elif family == "qa":
            names = READWRITE_TOOLS
        elif family == "executor":
            mode = agent.get("permission_mode") or "readwrite"
            names = set(self.get_tools_for_mode(
                mode if mode != "readonly" else "readwrite"
            ))
        else:
            # Unknown family — 最小暴露，不给 READWRITE 兜底。
            names = READONLY_TOOLS
        # 工具表可见性跟硬门对齐：列在表里但 capability 不够的不要发给模型（撞门）。
        visible = {n for n in names if tool_hard_deny(agent, n) is None}
        # T16 一期：wait_on 只在 auto 回合出口模式进模型工具面 —— 这里从
        # 可见清单剔除（legacy 工具表逐字节不变），执行面仍放行（幻觉调用
        # 拿到的是工具自身的模式回执而非权限拒绝）。auto 可见性由
        # agent._get_tool_definitions 接线加回。
        visible.discard("wait_on")
        # T3.2: 宿主不暴露的工具（Windows pwsh 宿主上的 bash/bash_main）
        # 不发给模型 —— tool_hard_deny 的 host 段已含同一判定，这里再过滤
        # 一道保证清单干净。
        from hiveweave.services.host_env import filter_tools_for_host

        visible = set(filter_tools_for_host(visible))
        return sorted(visible)

    def _parse_list(self, raw: Any) -> list[str]:
        if not raw:
            return []
        try:
            result = json.loads(raw) if isinstance(raw, str) else raw
            return result if isinstance(result, list) else []
        except (json.JSONDecodeError, TypeError):
            return []

    def _matches_pattern(
        self, tool_name: str, patterns: list[str], tool_args: dict | None
    ) -> bool:
        if not patterns:
            return False
        args = self._extract_args_string(tool_name, tool_args)
        return any(self._single_match(tool_name, p, args) for p in patterns)

    def _single_match(self, tool_name: str, pattern: str, args: str) -> bool:
        if pattern == "*":
            return True
        if self._has_param_pattern(pattern):
            return self._match_param_pattern(tool_name, pattern, args)
        if pattern == tool_name:
            return True
        if "*" in pattern:
            regex = self._glob_to_regex(pattern)
            return re.match(f"^{regex}$", tool_name) is not None
        return False

    def _has_param_pattern(self, pattern: str) -> bool:
        return "(" in pattern and pattern.endswith(")")

    def _match_param_pattern(
        self, tool_name: str, pattern: str, args: str
    ) -> bool:
        m = re.match(r"^(\w+)\((.+)\)$", pattern)
        if not m:
            return False
        rule_tool, arg_pattern = m.group(1), m.group(2)
        if rule_tool.lower() != tool_name.lower():
            return False
        regex = self._glob_to_regex(arg_pattern)
        return re.match(f"^{regex}$", args) is not None

    def _glob_to_regex(self, pattern: str) -> str:
        return re.escape(pattern).replace(r"\*", ".*")

    def _extract_args_string(self, tool_name: str, tool_args: dict | None) -> str:
        if tool_args is None:
            return ""
        if tool_name in ("bash", "bash_main", "pwsh", "pwsh_main"):
            return str(tool_args.get("command", tool_args.get("cmd", "")))
        parts = []
        for v in tool_args.values():
            parts.append(v if isinstance(v, str) else str(v))
        return " ".join(parts)


permission_service = PermissionService()
