"""create_task tool

Split from tools/task_tools.py (AI-friendly package layout). Behavior unchanged.
"""
from __future__ import annotations

from typing import Any

import structlog
from pydantic import BaseModel, ConfigDict, Field, field_validator

from hiveweave.config import submit_audit_gate_enabled
from hiveweave.services import task as _task_svc
from hiveweave.services.tasks.workspace_policy import WORKSPACE_MODE_SCHEMA
from hiveweave.services.param_shapes import coerce_list_param
from hiveweave.tools.base import tool
from hiveweave.tools import helpers as _helpers
from hiveweave.tools.result import ToolResult

log = structlog.get_logger(__name__)

# T42：submitGate 枚举文案按 flag 装配（导入期定稿，与
# ``build_submit_task_description`` 同口径：改 env 重启生效）。off（默认）
# 时 code_audit 系列 submitGate 挂了也会被门禁结构性剥离（T42）——模型
# 可见面不再教（prompt-authoring skill §4：运行时门禁即契约）。
_SUBMIT_GATE_ENUM_FULL = (
    "docs | unit | module_visual"
    + (
        " | code_audit | code_audit+module_visual | code_audit+unit"
        if submit_audit_gate_enabled()
        else ""
    )
)
_SUBMIT_GATE_ENUM_SHORT = (
    "docs|unit|module_visual|code_audit|…"
    if submit_audit_gate_enabled()
    else "docs|unit|module_visual|…"
)

# ── create_task ─────────────────────────────────────────


class CreateTaskParams(BaseModel):
    """Parameters for create_task tool."""
    model_config = ConfigDict(populate_by_name=True)

    title: str = Field(
        description="Task title.",
    )
    description: str = Field(
        description="Task description.",
    )
    priority: int = Field(
        default=2,
        description="Task priority (1=high, 2=normal, 3=low).",
    )
    due_at: int | None = Field(
        default=None,
        alias="dueAt",
        description="Due timestamp in milliseconds (optional).",
        json_schema_extra={"aliases": ["dueAt", "due_at", "deadline"]},
    )
    assignee_id: str | None = Field(
        default=None,
        alias="assigneeId",
        description="Assignee agent ID, name, or short_id (optional).",
        json_schema_extra={"aliases": ["assigneeId", "assignee_id", "assignee"]},
    )
    workspace_mode: str | None = Field(
        default=None, alias="workspaceMode", json_schema_extra=WORKSPACE_MODE_SCHEMA,
    )
    acceptance_rules: dict[str, Any] | None = Field(
        default=None, alias="acceptanceRules",
        json_schema_extra={"aliases": ["acceptance_rules"]},
    )
    acceptance_criteria: list[Any] | None = Field(
        default=None,
        alias="acceptanceCriteria",
        description="Acceptance criteria list (optional).",
        json_schema_extra={"aliases": ["acceptanceCriteria", "acceptance_criteria"]},
    )
    parent_task_id: str | None = Field(
        default=None,
        alias="parentTaskId",
        description="Parent task ID (optional).",
        json_schema_extra={"aliases": ["parentTaskId", "parent_task_id"]},
    )
    depends_on: list[str] | None = Field(
        default=None,
        alias="dependsOn",
        description=(
            "Other task ids only (self-id rejected). Unmet → blocked "
            "(not claimed/woken). VERIFY titles skip auto-block. "
            "People-waiting is wait_on(refs=[{kind:agent,…}]), not this list."
        ),
        json_schema_extra={"aliases": ["dependsOn", "depends_on"]},
    )
    expected_modules: list[str] | None = Field(
        default=None,
        alias="expectedModules",
        description="Expected modules (optional).",
        json_schema_extra={"aliases": ["expectedModules", "expected_modules"]},
    )
    tags: list[str] | None = Field(
        default=None,
        description=(
            "Tags for the task (optional). The **task-level delivery plane** "
            "lives here as `plane:<web|native-desktop|game-engine|cli|library>` "
            "— on a non-web plane a visual gate is downgraded instead of "
            "requiring a browser E2E gate that can never pass. A downgrade "
            "tag is appended automatically; the reason also lands in the receipt."
        ),
        json_schema_extra={"aliases": ["tags", "tag"]},
    )
    contract_json: dict[str, Any] | None = Field(
        default=None,
        alias="contractJson",
        description=(
            "Slice contract (optional). When set, this task is a slice: "
            "ready gate blocks start until upstream verified; submit runs "
            "machine acceptance (file_exists/content_contains/min_lines)."
        ),
        json_schema_extra={"aliases": ["contractJson", "contract_json", "contract"]},
    )
    force: bool = Field(
        default=False,
        description=(
            "Force create despite cross-assignee / structured duplicate "
            "(same-assignee dup cannot be forced)."
        ),
    )
    submit_gate: str = Field(
        ...,
        alias="submitGate",
        description=(
            "How this task will be evidenced at submit/review. Required. "
            f"{_SUBMIT_GATE_ENUM_FULL}."
        ),
        json_schema_extra={"aliases": ["submitGate", "submit_gate", "gate"]},
    )
    milestone_verify: bool = Field(
        default=False,
        alias="milestoneVerify",
        description=(
            "Coordinator/CEO only: mint a MAIN-serialized VERIFY: task for "
            "a complete milestone (not per-leaf merge). Testing stays on MAIN."
        ),
        json_schema_extra={"aliases": ["milestoneVerify", "milestone_verify"]},
    )
    allow_empty_criteria: bool = Field(
        default=False,
        alias="allowEmptyCriteria",
        description=(
            "Coordinator/CEO explicit approval to mint a VERIFY task with an "
            "EMPTY acceptance_criteria list. The approval is recorded as an "
            "auditable task event (empty_criteria_approved, with your agent "
            "id) and is later required to approve/close that task. Normal "
            "path: pass a real acceptanceCriteria list instead."
        ),
        json_schema_extra={
            "aliases": ["allowEmptyCriteria", "allow_empty_criteria"]
        },
    )

    @field_validator(
        "acceptance_criteria", "depends_on", "expected_modules", "tags",
        mode="before",
    )
    @classmethod
    def _coerce_list_fields(cls, v: Any) -> Any:
        # TEST_DSH_70 P1-6：平台级入参归一 —— {"item": […]} 群体单键形态
        # 解包（实测 create_task 1 条）；多键 dict 禁展平（fail-closed）。
        return coerce_list_param(v)


@tool(
    "create_task",
    "Ledger entry. Unassigned → status=created (draft). With assigneeId → claimed "
    "(assign=claim; no separate claim_task) unless depends_on is unmet (blocked). "
    "dependsOn = other task ids only (self-id rejected); waiting on a person "
    "is wait_on(refs=[{kind:agent,…}]). Does NOT wake anyone — call dispatch_task to deliver. "
    "submitGate is required "
    f"({_SUBMIT_GATE_ENUM_SHORT}). "
    "If you are delegating/transferring an EXISTING task to someone else, prefer "
    "dispatch_task(taskId=<existing_id>) instead — it re-assigns in a single ledger "
    "entry and avoids duplicate tasks with untracked free-text dependencies. "
    "Coordinator/CEO milestone MAIN QA: milestoneVerify=true (mints VERIFY:).",
    requires_workspace=False,
    security_level="standard",
)
async def create_task_tool(
    params: CreateTaskParams, agent_id: str, workspace: str, ctx=None
) -> ToolResult:
    """Create a new task."""
    from hiveweave.services.org_span import (
        validate_ceo_dispatch_target,
        validate_dispatch_span,
        validate_executor_assignee,
    )

    project_id = await _helpers.get_project_id(agent_id)
    if not project_id:
        return ToolResult.err(f"Agent {agent_id} has no project")

    assignee_id = params.assignee_id
    org_service = ctx.org if ctx else None
    description = params.description
    if assignee_id:
        resolved = await _helpers.resolve_agent_id(project_id, assignee_id, org_service)
        if resolved:
            assignee_id = resolved
            from hiveweave.services.tasks.verify import VERIFY_KIND

            _is_verify_create = bool(
                (getattr(params, "kind", None) or "").strip().lower() == VERIFY_KIND
            )
            span_err = await validate_dispatch_span(
                agent_id,
                assignee_id,
                org_service,
                allow_peer_qa_verify=_is_verify_create,
            )
            if span_err:
                return ToolResult.err(span_err)
            ceo_err = await validate_ceo_dispatch_target(
                agent_id, assignee_id, org_service
            )
            if ceo_err:
                return ToolResult.err(ceo_err)
            coord_err = await validate_executor_assignee(assignee_id, org_service)
            if coord_err:
                return ToolResult.err(coord_err)
            # CODE AUDIT POLICY: 写码 assignee 创建即钉审计门禁（幂等，
            # create→dispatch 双钉无害；无 worktree 能力（CEO/HR）不钉）
            try:
                from hiveweave.db.project import ProjectDbError
                from hiveweave.services.code_audit import append_code_audit_notice
                from hiveweave.services.git_worktree import agent_gets_write_worktree
                from hiveweave.services.org import OrgService
                from hiveweave.services.tasks.workspace_policy import get_default

                assignee_agent = await OrgService().resolve_agent(assignee_id)
                if (assignee_agent and agent_gets_write_worktree(assignee_agent)
                        and not params.milestone_verify):
                    try:
                        notice_mode = params.workspace_mode or await get_default(project_id)
                    except ProjectDbError:
                        # Only the advisory text falls back. The order itself must resolve the policy.
                        notice_mode = "isolated"
                    if notice_mode == "isolated":
                        description = append_code_audit_notice(description)
            except Exception as e:
                log.warning(
                    "create_task_audit_notice_failed",
                    assignee_id=assignee_id,
                    error=str(e),
                )

    try:
        ts = _task_svc.TaskService()
        force_note = ""
        struct_dup = await ts.find_structured_open_dup(
            project_id,
            parent_task_id=params.parent_task_id,
            expected_modules=params.expected_modules,
        )
        if struct_dup and not params.force:
            return ToolResult.err(
                f"结构化重复任务 id={struct_dup['id']} "
                f"status={struct_dup.get('status')}。"
                f"请复用 taskId=\"{struct_dup['id']}\" 或 force=true。"
            )
        dup = await ts.find_similar_open_task(
            project_id,
            params.title,
            assignee_id=assignee_id,
            include_unassigned=True,
        )
        if dup:
            dup_assignee = dup.get("assignee_id")
            if assignee_id and dup_assignee == assignee_id:
                return ToolResult.err(
                    f"已有相似未完成任务 id={dup['id']} "
                    f"title={dup.get('title', '')[:60]!r}。"
                    f"请复用 taskId=\"{dup['id']}\"（同 assignee 不可 force）。"
                )
            if not dup_assignee:
                if not params.force:
                    return ToolResult.err(
                        f"已有相似未分配任务 id={dup['id']} "
                        f"title={dup.get('title', '')[:60]!r}。"
                        f"请复用 taskId=\"{dup['id']}\" 或 force=true。"
                    )
                force_note = " (force=true: proceeding despite unassigned dup)"
            elif dup_assignee and dup_assignee != assignee_id:
                if not params.force:
                    return ToolResult.err(
                        f"跨 assignee 相似任务 id={dup['id']} "
                        f"assignee={dup_assignee[:8]}。"
                        f"请复用、cancel 旧任务，或 force=true。"
                    )
                force_note = (
                    " (force=true: proceeding despite cross-assignee dup)"
                )
        cross_dup = await ts.find_similar_open_task(
            project_id, params.title, assignee_id=None
        )
        if (
            cross_dup
            and cross_dup.get("assignee_id")
            and cross_dup.get("assignee_id") != assignee_id
        ):
            if not params.force:
                return ToolResult.err(
                    f"跨 assignee 相似任务 id={cross_dup['id']} "
                    f"assignee={cross_dup.get('assignee_id', '?')[:8]}。"
                    f"请复用 taskId=\"{cross_dup['id']}\" 或 force=true。"
                )
            if not force_note:
                force_note = (
                    " (force=true: proceeding despite cross-assignee dup)"
                )
        from hiveweave.services.attestation import policy_from_submit_gate

        try:
            policy_id = policy_from_submit_gate(params.submit_gate)
        except ValueError as e:
            return ToolResult.err(str(e))

        # fixplan §6 #12：交付物平面降档（视觉门遇非 web 平面 → 降档 + 留痕）。
        # 留痕 tag 追加到任务 tags；原因进回执 —— 降档不许静默。
        from hiveweave.services.delivery_plane import resolve_and_downgrade

        policy_id, _plane_tag, _plane_reason = await resolve_and_downgrade(
            policy_id, project_id=project_id, tags=params.tags
        )
        if _plane_tag:
            params.tags = sorted({*(params.tags or []), _plane_tag})

        title = params.title
        source = "agent"
        # ⚠ 必须在 if **之外**给初值：`kind=kind` 在下面的 create_task 调用里
        # （块外）使用，只在块内赋值会让 `milestone_verify=False` 时 NameError。
        kind: str | None = None
        if params.milestone_verify:
            from hiveweave.services.policy import infer_role_family
            from hiveweave.services.org import OrgService
            from hiveweave.services.tasks.verify import (
                VERIFY_KIND,
                ensure_verify_display_prefix,
            )

            me = await OrgService().resolve_agent(agent_id)
            family = infer_role_family(me or {})
            if family not in ("ceo", "coordinator"):
                return ToolResult.err(
                    "milestoneVerify is for coordinators/CEO arranging MAIN QA, "
                    "not leaf self-service."
                )
            # #11：判定来源是 `kind`；标题前缀**只是展示**（幂等加，去掉它
            # 不改变任何门的行为）。
            title = ensure_verify_display_prefix(title)
            kind = VERIFY_KIND
            source = "system"
            # TEST_DSH_70 P0-3：VERIFY 建单空 acceptance_criteria = coverage
            # 门失去适用对象 = 合规绕过终验（第 6 张空清单单一次通过终验的
            # 实证）⇒ 硬拒；确需空清单须显式 allowEmptyCriteria 批准位，
            # 批准事实落 task_events 审计（建单成功后写入，见下方）。
            from hiveweave.services.tasks.verify_criteria_gate import (
                verify_creation_criteria_error,
            )

            _criteria_err = verify_creation_criteria_error(
                criteria=params.acceptance_criteria,
                allow_empty=params.allow_empty_criteria,
            )
            if _criteria_err:
                return ToolResult.err(_criteria_err)
        task_id = await ts.create_task(
            project_id=project_id,
            title=title,
            description=description,
            creator_id=agent_id,
            assignee_id=assignee_id,
            priority=params.priority,
            due_at=params.due_at,
            acceptance_criteria=params.acceptance_criteria,
            acceptance_rules=params.acceptance_rules,
            workspace_mode=params.workspace_mode,
            parent_task_id=params.parent_task_id,
            depends_on=params.depends_on,
            expected_modules=params.expected_modules,
            tags=params.tags,
            source=source,
            contract_json=params.contract_json,
            policy_id=policy_id,
            kind=kind,
        )
        # TEST_DSH_70 P0-3：空清单 VERIFY 的显式批准事实落 task_events 审计
        # （approve/close 侧以此放行；无此事实行的空清单 VERIFY 过不了关单门）。
        # ⚠ 用 milestone_verify 判定（kind==VERIFY_KIND ⇔ 它；且 VERIFY_KIND
        # 只在上方分支内 import，复用/普通路径上该名字未绑定）。
        empty_criteria_note = ""
        if params.milestone_verify:
            from hiveweave.services.tasks.verify_criteria_gate import (
                record_empty_criteria_approval,
                verify_criteria_is_empty,
            )

            if params.allow_empty_criteria and verify_criteria_is_empty(
                params.acceptance_criteria
            ):
                await record_empty_criteria_approval(
                    project_id, task_id, agent_id, title=params.title
                )
                empty_criteria_note = (
                    " ⚠ empty acceptance_criteria APPROVED by you"
                    " (allowEmptyCriteria=true) — recorded as audit event"
                    " empty_criteria_approved; this fact is required to"
                    " approve/close the task later."
                )
        task = await ts.get_task(project_id, task_id)
        if (assignee_id and task and task.get("assignee_id") == assignee_id
                and not params.milestone_verify and task.get("workspace_mode", "isolated") == "isolated"):
            # builder coordinator / executor assignee 须真正 ensure 成功；
            # 失败只降级为告警日志（任务照建），但绝不静默 pass。
            try:
                from hiveweave.services.git_worktree import ensure_executor_worktree

                ensured = await ensure_executor_worktree(
                    project_id, assignee_id, task_name=params.title
                )
                if not ensured.get("success"):
                    log.warning(
                        "create_task_worktree_ensure_failed",
                        assignee_id=assignee_id,
                        error=ensured.get("message"),
                    )
            except Exception as e:
                log.warning(
                    "create_task_worktree_ensure_error",
                    assignee_id=assignee_id,
                    error=str(e),
                )
        st = (task or {}).get("status") or "created"
        if st == "blocked":
            note = (
                "status=blocked (depends_on unmet; assignee recorded, "
                "not claimed or woken)"
            )
        elif assignee_id and st == "claimed":
            note = "status=claimed (assign=claim)"
        else:
            note = f"status={st}"
        # 39 审计 P0-1 第二步：契约 deps 代装——平台以宿主令牌把
        # contractJson.deps 安装进项目 .venv（agent 沙箱写不进依赖树，
        # venv_setup 的 E9 只铺壳）。best-effort：失败不阻断建任务，
        # 结果写进建任务回执供派单方即时看到。
        deps_note = ""
        _cj = params.contract_json if isinstance(params.contract_json, dict) else {}
        _deps = _cj.get("deps")
        if isinstance(_deps, list) and _deps and task and task.get("workspace_mode") == "isolated":
            try:
                from hiveweave.db import meta as _meta_db
                from hiveweave.services.venv_setup import (
                    install_project_deps_async,
                )

                _ws = await _meta_db.get_project_workspace(project_id) or ""
                dep_res = await install_project_deps_async(_ws, _deps)
                if dep_res.get("ok"):
                    deps_note = " deps installed into project .venv ✓"
                else:
                    deps_note = (
                        f" ⚠ deps install FAILED: {dep_res.get('reason') or ''}"
                        f"{str(dep_res.get('output') or '')[-300:]}"
                    )
            except Exception as dep_err:  # noqa: BLE001 — 代装失败不阻断建任务
                deps_note = f" ⚠ deps install error: {dep_err}"
        dod_hint = "" if params.acceptance_criteria else (
            " hint: acceptance_criteria is empty — reviewers will have no "
            "per-item DoD to check against (free-text review only)."
        )
        # 45 轮 C 案③：里程碑 VERIFY 创建时的 QA 深度提示（软引导，不阻断）
        qa_note = ""
        if params.milestone_verify:
            try:
                from hiveweave.services.org_invariants import qa_depth_advisory

                _agents = await OrgService().list_agents(project_id)
                _tasks = await ts.list_tasks(project_id)
                qa_note = qa_depth_advisory(agents=_agents, tasks=_tasks) or ""
            except Exception as qa_err:  # noqa: BLE001 — fail-open
                log.debug("qa_depth_advisory_failed", error=str(qa_err))
        plane_note = f" ⚠ {_plane_reason}" if _plane_reason else ""
        workspace_mode = (task or {}).get("workspace_mode", "isolated")
        return ToolResult.ok(
            f"Task created (id={task_id}, {note}, workspaceMode={workspace_mode}): {title}"
            f"{force_note}{deps_note}{dod_hint}{empty_criteria_note}{qa_note}{plane_note}",
            task_id=task_id,
            workspace_mode=workspace_mode,
            status=st,
        )
    except Exception as e:
        return ToolResult.err(f"Failed to create task: {e}")

