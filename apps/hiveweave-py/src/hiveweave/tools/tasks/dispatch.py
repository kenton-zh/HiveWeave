"""dispatch_task tool

Split from tools/task_tools.py (AI-friendly package layout). Behavior unchanged.
"""
from __future__ import annotations

from typing import Any

import structlog
from pydantic import BaseModel, ConfigDict, Field, field_validator

from hiveweave.config import submit_audit_gate_enabled
from hiveweave.services import task as _task_svc
from hiveweave.services.tasks.workspace_policy import WORKSPACE_MODE_SCHEMA
from hiveweave.tools.base import tool
from hiveweave.tools import helpers as _helpers

_coerce_to_list = _helpers.coerce_to_list
from hiveweave.tools.result import ToolResult

log = structlog.get_logger(__name__)

# T42：submitGate 枚举文案按 flag 装配（导入期定稿，与 create.py /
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

# ── dispatch_task ───────────────────────────────────────

_SHARED_ARTIFACT_PREFIX = ".hiveweave/shared"


def _is_shared_artifact_ref(ref_clean: str) -> bool:
    """True for ``.hiveweave/shared`` itself or a file/dir under it."""
    n = (ref_clean or "").replace("\\", "/")
    return n == _SHARED_ARTIFACT_PREFIX or n.startswith(
        _SHARED_ARTIFACT_PREFIX + "/"
    )


def _is_invisible_hiveweave_ref(ref_clean: str) -> bool:
    """True when a ref is under ``.hiveweave/`` but not the shared draft tree.

    Canonical contracts live in ``docs/``. ``.hiveweave/shared/`` is
    git-tracked draft/collab and is visible cross-worktree.
    """
    n = (ref_clean or "").replace("\\", "/")
    if ".hiveweave/" not in n and not n.startswith(".hiveweave"):
        return False
    if _is_shared_artifact_ref(n):
        return False
    return True


class DispatchTaskParams(BaseModel):
    """Parameters for dispatch_task tool."""
    model_config = ConfigDict(populate_by_name=True)

    target: str = Field(
        description="Target agent: name, short_id (e.g. A009), or UUID.",
        json_schema_extra={
            "aliases": [
                "agentId", "agent_id", "subordinate", "to", "toAgentId",
                "to_agent_id", "recipient", "agent", "assignee",
            ]
        },
    )
    # A6（S14 实测 ×4 同秒 'task': Field required，批 2）：模型可见契约
    # （executor.TOOL_PARAM_SCHEMAS 的手写层）给 task 宣传了 message /
    # content / summary 别名，pydantic 强制面此前只认 task/description/
    # desc —— 模型照契约传别名即撞 "Field required"。此处收编全部已宣传
    # 名 + 常见易混名，让强制面 ⊇ 宣传面。task 同时改为「复用 taskId 时
    # 可省」，新建路径由工具函数内的守卫回执兜底（带处方）。
    task: str | None = Field(
        default=None,
        description=(
            "Task description to dispatch to the subordinate. Required when "
            "creating a NEW task (omit taskId); optional when reusing "
            "taskId (the existing task keeps its own description)."
        ),
        json_schema_extra={
            "aliases": [
                "description", "desc", "message", "content", "summary",
                "instructions", "taskDescription",
            ]
        },
    )
    expect_report: bool = Field(
        default=False,
        alias="expectReport",
        description="Whether to expect a report back from the subordinate.",
        json_schema_extra={"aliases": ["expectReport", "expect_report"]},
    )
    task_id: str | None = Field(
        default=None,
        alias="taskId",
        description="Existing task ID to reuse (optional).",
        json_schema_extra={"aliases": ["taskId", "task_id", "existingTaskId", "existing_task_id"]},
    )
    force: bool = Field(
        default=False,
        description=(
            "Force create despite cross-assignee / structured duplicate "
            "(same-assignee dup cannot be forced)."
        ),
    )
    parent_task_id: str | None = Field(
        default=None,
        alias="parentTaskId",
        description="Parent task ID for structured dedup (optional).",
        json_schema_extra={"aliases": ["parentTaskId", "parent_task_id"]},
    )
    expected_modules: list[str] | None = Field(
        default=None,
        alias="expectedModules",
        description="Expected modules for structured dedup (optional).",
        json_schema_extra={"aliases": ["expectedModules", "expected_modules"]},
    )
    artifact_refs: list[str] | None = Field(
        default=None,
        alias="artifactRefs",
        description=(
            "Structured file paths the assignee must be able to read "
            "(e.g. specs, contracts). Validated at dispatch time in the "
            "assignee's worktree — missing paths are reported immediately."
        ),
        json_schema_extra={"aliases": ["artifactRefs", "artifact_refs", "required_paths"]},
    )
    submit_gate: str | None = Field(
        default=None,
        alias="submitGate",
        description=(
            "Required when creating a NEW task (omit taskId). "
            f"{_SUBMIT_GATE_ENUM_FULL}."
        ),
        json_schema_extra={"aliases": ["submitGate", "submit_gate", "gate"]},
    )
    tags: list[str] | None = Field(
        default=None,
        description=(
            "Tags for a NEW task (ignored when reusing taskId). The task-level "
            "delivery-plane fact lives here as `plane:<web|native-desktop|"
            "game-engine|cli|library>`; supplying it lets a visual gate be "
            "downgraded for a non-web plane instead of dispatching a browser "
            "E2E gate that can never pass. A downgrade tag is appended "
            "automatically."
        ),
        json_schema_extra={"aliases": ["tags", "tag"]},
    )
    milestone_verify: bool = Field(
        default=False,
        alias="milestoneVerify",
        description=(
            "Coordinator/CEO: mint a MAIN-serialized VERIFY: milestone QA task."
        ),
        json_schema_extra={"aliases": ["milestoneVerify", "milestone_verify"]},
    )
    allow_empty_criteria: bool = Field(
        default=False,
        alias="allowEmptyCriteria",
        description=(
            "Coordinator/CEO explicit approval to mint a VERIFY task with an "
            "EMPTY acceptance_criteria list. Recorded as an auditable task "
            "event (empty_criteria_approved); that fact is later required to "
            "approve/close the task. Normal path: pass acceptanceCriteria."
        ),
        json_schema_extra={
            "aliases": ["allowEmptyCriteria", "allow_empty_criteria"]
        },
    )
    depends_on: list[str] | None = Field(
        default=None,
        alias="dependsOn",
        description=(
            "Other task ids only (self-id rejected). Unmet → blocked "
            "(assignee recorded, not woken). VERIFY titles skip auto-block. "
            "People-waiting is not this list — suspend via the turn's "
            "park channel with kind=agent (wait_on(refs=[…]) in auto mode; "
            "legacy mode declares waiting_on via commit_turn)."
        ),
        json_schema_extra={"aliases": ["dependsOn", "depends_on"]},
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
        description=(
            "Structured per-item DoD for NEW tasks, e.g. "
            "[{id: 'ac1', description: '外景≥12项', evidenceHint: 'browse_e2e'}]. "
            "Stored on the task row; reviewers check submissions against it. "
            "Omitting it = free-text review only (no machine-checkable DoD)."
        ),
        json_schema_extra={"aliases": ["acceptanceCriteria", "acceptance_criteria"]},
    )
    verified_facts: list[str] | None = Field(
        default=None,
        alias="verifiedFacts",
        description=(
            "已核事实（40 轮 verifiedFacts L1）：派单方**亲自核验过**的现场"
            "事实，逐条注入任务卡（执行者免盲探索）。只写你亲自确认过的："
            "文件状态/路径/服务端口/上游结论。带不确定性的事实不要写。"
        ),
        json_schema_extra={"aliases": ["verifiedFacts", "verified_facts"]},
    )

    @field_validator(
        "expected_modules", "artifact_refs", "depends_on", "acceptance_criteria",
        "verified_facts",
        mode="before",
    )
    @classmethod
    def _coerce_dispatch_lists(cls, v: Any) -> Any:
        return _coerce_to_list(v)


@tool(
    "dispatch_task",
    "Deliver work NOW: ledger entry + inbox wake (unless blocked on depends_on). "
    "Always pass submitGate (docs|unit|module_visual"
    + ("|code_audit" if submit_audit_gate_enabled() else "")
    + "|…) — required for "
    "new tasks, ignored on taskId reuse. New tasks SHOULD also carry "
    "acceptanceCriteria=[{id, description, …}] (per-item DoD; without it review "
    "is free-text only). Unmet dependsOn also applies when reusing "
    "taskId (blocked, not woken). dependsOn = other task ids only "
    "(self-id rejected); waiting on a person is "
    "wait_on(refs=[{kind:agent,…}]). "
    "To re-assign/delegate an EXISTING task, pass taskId — this keeps a single "
    "ledger entry (assignee changes, no duplicate task). "
    "Only create a NEW task (omit taskId) when the work is genuinely new. "
    "Only direct reports; never assign coordinators code work. "
    "Writer leaves auto-carry a delivery contract — executor fills "
    "deliveryContract={summary, test} at submit (see submit_task). "
    "Milestone MAIN QA: milestoneVerify=true (coordinator/CEO).",
    requires_workspace=False,
    security_level="standard",
    # A6（批 2）：参数校验失败回执附带的**可抄正确形状样例**（pi
    # validation.ts 模式；pipeline 的 parameter-error 回执自动附带）——
    # "Field required" 类拒绝必须同时给「正确参数名长什么样」。
    param_example=(
        '{"target": "A009", "task": "Implement X: <one-paragraph scope>", '
        '"submitGate": "unit", '
        '"acceptanceCriteria": [{"id": "ac1", "description": "<per-item DoD>"}]} '
        "— required: target, task, submitGate (task may be omitted only when "
        "reusing an existing task via taskId)."
    ),
)
async def dispatch_task_tool(
    params: DispatchTaskParams, agent_id: str, workspace: str, ctx=None
) -> ToolResult:
    """Dispatch a task to a subordinate."""
    # A6（批 2）：参数形状错误在进任何服务/DB 之前给**自带处方**的回执。
    # task 现为「复用 taskId 时可省」；新建任务缺 task 在这里硬拒并列出
    # 必填/可选参数名 —— 不再让模型面对裸 pydantic 报错猜参数名。
    if not params.task_id and not (params.task or "").strip():
        return ToolResult.err(
            "dispatch_task requires 'task' (the task description) when "
            "creating a NEW task. Required: target, task, submitGate. "
            "Optional: taskId, expectReport, artifactRefs, dependsOn, "
            "acceptanceCriteria, verifiedFacts, tags, force. Example: "
            'dispatch_task(target="A009", task="Implement X: ...", '
            'submitGate="unit"). To re-delegate an EXISTING task, pass '
            "taskId (task is then optional and the existing description "
            "stays)."
        )

    from hiveweave.services.dispatch import DispatchService
    if params.task_id and params.workspace_mode is not None:
        return ToolResult.err("Existing task workspace is frozen. Omit workspaceMode.")
    if params.acceptance_rules is not None:
        from hiveweave.services.tasks.acceptance_rules import validate_rules
        if params.task_id:
            return ToolResult.err("Existing task rules are frozen. Omit acceptanceRules.")
        try:
            validate_rules(params.acceptance_rules)
        except ValueError as exc:
            return ToolResult.err(str(exc))
    from hiveweave.services.org_span import (
        validate_ceo_dispatch_target,
        validate_dispatch_span,
        validate_executor_assignee,
    )

    project_id = await _helpers.get_project_id(agent_id)
    if not project_id:
        return ToolResult.err(f"Agent {agent_id} has no project")

    org_service = ctx.org if ctx else None
    resolved_id = await _helpers.resolve_agent_id(project_id, params.target, org_service)
    if not resolved_id:
        return ToolResult.err(
            f"Cannot resolve target agent '{params.target}'. "
            f"Use the agent's name, short_id (e.g. A009), or UUID."
        )

    from hiveweave.services.tasks.verify import VERIFY_KIND, is_verify_task

    _is_verify_dispatch = bool(
        (getattr(params, "kind", None) or "").strip().lower() == VERIFY_KIND
        or getattr(params, "milestone_verify", False)
    )
    _existing_t = None
    if not _is_verify_dispatch and params.task_id:
        try:
            _existing_t = await _task_svc.TaskService().get_task(
                project_id, params.task_id
            )
            if is_verify_task(_existing_t):
                _is_verify_dispatch = True
        except Exception as exc:
            log.debug(
                "dispatch_verify_task_lookup_failed",
                task_id=params.task_id,
                error=str(exc),
            )

    span_err = await validate_dispatch_span(
        agent_id,
        resolved_id,
        org_service,
        allow_peer_qa_verify=_is_verify_dispatch,
    )
    if span_err:
        return ToolResult.err(span_err)

    ceo_err = await validate_ceo_dispatch_target(agent_id, resolved_id, org_service)
    if ceo_err:
        return ToolResult.err(ceo_err)

    coord_err = await validate_executor_assignee(resolved_id, org_service)
    if coord_err:
        return ToolResult.err(coord_err)

    # 批24 修复4：dependsOn 建单即拒（fail-closed）——逐个校验依赖 ref 是
    # 本项目真实 task id（复用既有解析器 require_task_id：全 id / 唯一短前缀
    # 皆可，缺失/歧义抛 ValueError）。占位符（"task-2"、"dep-1" 这类编造 id）
    # 此前会整单落账成永久 blocked 的死任务。任一坏 ref ⇒ 整单拒绝，
    # 回执点名坏 ref + 处方；混合（真+假）只点名假的。
    if params.depends_on:
        _dep_bad: list[tuple[str, str]] = []
        _dep_seen: set[str] = set()
        for _dep_raw in params.depends_on:
            _dep_ref = str(_dep_raw or "").strip()
            if not _dep_ref or _dep_ref in _dep_seen:
                continue
            _dep_seen.add(_dep_ref)
            try:
                await _task_svc.TaskService().require_task_id(
                    project_id, _dep_ref
                )
            except ValueError as e:
                _dep_bad.append((_dep_ref, str(e)))
            except Exception as e:  # noqa: BLE001 — 校验通道故障同样 fail-closed
                _dep_bad.append((_dep_ref, f"依赖校验失败：{e}"))
        if _dep_bad:
            _dep_lines = "\n".join(f'- "{ref}": {reason}' for ref, reason in _dep_bad)
            return ToolResult.err(
                "拒绝派单：dependsOn 含非真实 task id（fail-closed，本单未创建、"
                "未入账）。坏 ref：\n"
                f"{_dep_lines}\n"
                "处方：先 get_tasks 确认依赖任务——未建则先 dispatch 依赖任务、"
                "拿到真实 task_id 再回填 dependsOn；不需要的依赖直接去掉该项。"
                "（等人是 wait_on(kind=agent)，不是 dependsOn。）"
            )

    # Dedup (TEST21 M3): structured + title similarity + cross-assignee force gate
    force_note = ""
    if not params.task_id:
        ts_dedup = _task_svc.TaskService()
        try:
            struct_dup = await ts_dedup.find_structured_open_dup(
                project_id,
                parent_task_id=params.parent_task_id,
                expected_modules=params.expected_modules,
            )
            if struct_dup and not params.force:
                return ToolResult.err(
                    f"结构化重复任务 id={struct_dup['id']} "
                    f"status={struct_dup.get('status')} "
                    f"parent={struct_dup.get('parent_task_id', '')[:8]}。"
                    f"请复用 taskId=\"{struct_dup['id']}\"，"
                    f"或 force=true 强制新建。"
                    f"（force 是工具参数；写在标题里的 [force] 不生效。）"
                )
        except Exception as e:
            log.warning("dispatch_structured_dedup_failed", error=str(e))
        try:
            dup = await ts_dedup.find_similar_open_task(
                project_id,
                (params.task or "")[:100],
                assignee_id=resolved_id,
                include_unassigned=True,
            )
            if dup:
                dup_assignee = dup.get("assignee_id")
                if dup_assignee == resolved_id:
                    return ToolResult.err(
                        f"已有相似未完成任务 id={dup['id']} "
                        f"status={dup.get('status')} "
                        f"title={dup.get('title', '')[:60]!r}。"
                        f"请复用：dispatch_task(..., taskId=\"{dup['id']}\")，"
                        f"或先 cancel_task(taskId=\"{dup['id']}\", reason=\"...\")。"
                        f"（同 assignee 重复不可 force。）"
                    )
                if not dup_assignee:
                    if not params.force:
                        return ToolResult.err(
                            f"已有相似未分配任务 id={dup['id']} "
                            f"title={dup.get('title', '')[:60]!r}。"
                            f"请复用 taskId=\"{dup['id']}\" 或 force=true。"
                        )
                    force_note = " (force=true: proceeding despite unassigned dup)"
        except Exception as e:
            log.warning("dispatch_dedup_check_failed", error=str(e))
        try:
            cross_dup = await ts_dedup.find_similar_open_task(
                project_id, (params.task or "")[:100], assignee_id=None
            )
            if cross_dup and cross_dup.get("assignee_id") != resolved_id:
                if not params.force:
                    return ToolResult.err(
                        f"跨 assignee 相似任务 id={cross_dup['id']} "
                        f"assignee={cross_dup.get('assignee_id', '?')[:8]} "
                        f"title={cross_dup.get('title', '')[:40]!r}。"
                        f"请复用 taskId=\"{cross_dup['id']}\"、"
                        f"cancel_task 旧任务，或 force=true 强制派发。"
                    )
                if not force_note:
                    force_note = (
                        " (force=true: proceeding despite cross-assignee dup)"
                    )
        except Exception:
            pass

    # P1-2: artifact_refs existence validation at dispatch time.
    # Catches "spec file not visible" bugs immediately (creator-side check).
    artifact_warnings: list[str] = []
    shared_refs_ok = False
    # 同族缺陷（与上方 `_dispatch_tags` 同一形态，2026-09-12 一并修）：
    # `meta_db` 原先只在 `if params.artifact_refs:` 分支内 import，却在下方
    # L2 自动核验快照块（共用路径）里使用 ⇒ `artifact_refs` 为空时必抛
    # NameError，被那个块的 `except Exception` 以 debug 级静默吞掉 ——
    # **平台自动核验快照在绝大多数派单上是死的**（日志可见
    # `dispatch_auto_facts_failed error="cannot access local variable 'meta_db'"`）。
    # 提到分支外 import，让两条路径都绑定。
    from pathlib import Path as _P

    from hiveweave.db import meta as meta_db
    from hiveweave.services.worktree_review import (
        agent_worktree_path,
        normalize_evidence_path,
    )

    main_ws = await meta_db.get_project_workspace(project_id)
    assignee_wt: str | None = None
    dispatcher_wt: str | None = None
    try:
        assignee_wt = await agent_worktree_path(resolved_id)
    except Exception:
        pass

    if params.artifact_refs:
        try:
            dispatcher_wt = await agent_worktree_path(agent_id)
        except Exception:
            pass
        dispatcher_on_main = False
        try:
            dispatcher_on_main = bool(
                dispatcher_wt
                and main_ws
                and _P(dispatcher_wt).resolve() == _P(main_ws).resolve()
            )
        except (OSError, ValueError):
            dispatcher_on_main = False

        for ref in params.artifact_refs:
            # Do NOT use str.lstrip("./") — strips every leading '.' and breaks
            # ".hiveweave/…" into "hiveweave/…" (TEST11/TEST19).
            ref_clean = normalize_evidence_path(ref)
            if not ref_clean:
                continue
            # Private .hiveweave/ paths are invisible cross-worktree.
            # .hiveweave/shared/ is git-tracked draft/collab — allow + exist-check.
            if _is_invisible_hiveweave_ref(ref_clean):
                artifact_warnings.append(
                    f"PATH INVISIBLE: '{ref_clean}' is under .hiveweave/ "
                    f"(gitignored, not visible to other agents). "
                    f"Move shared specs to docs/ or a git-tracked path."
                )
                continue
            if _is_shared_artifact_ref(ref_clean):
                shared_refs_ok = True
            # Check existence in main workspace and/or assignee worktree
            found = False
            if main_ws and (_P(main_ws) / ref_clean).exists():
                found = True
            if not found and assignee_wt and (_P(assignee_wt) / ref_clean).exists():
                found = True
            on_dispatcher = bool(
                dispatcher_wt
                and not dispatcher_on_main
                and (_P(dispatcher_wt) / ref_clean).exists()
            )
            if not found and on_dispatcher:
                artifact_warnings.append(
                    f"EXISTS ON YOUR TREE ONLY: '{ref_clean}' is in your "
                    f"worktree, not MAIN. Assignee will treat it as absent "
                    f"until git_worktree_merge. That is OK."
                )
            elif not found:
                artifact_warnings.append(
                    f"NOT FOUND: '{ref_clean}' does not exist in MAIN or "
                    f"the assignee worktree. Assignee will treat it as "
                    f"absent until it is on MAIN. That is OK."
                )

    ds = DispatchService()
    policy_id: str | None = None
    title: str | None = None
    source = "agent"
    # ⚠ 与 create.py 同款：`kind` 在下面的 `ds.dispatch_task` 调用（块外）使用，
    # 只在块内赋值会让非 milestone 路径 NameError。
    kind: str | None = None
    plane_reason: str | None = None
    # P0 修复（report TEST_DSH_54 §3-4 / Layer 6「路坏型」）：`_dispatch_tags`
    # 必须在**两个分支之前**绑定。
    #
    # 历史缺陷：a818d70（2026-09-12 03:08）把它的赋值写在 `if not params.task_id:`
    # 分支内（旧 :432），却在**新建/复用共用的出口**（:496 `tags=_dispatch_tags`）
    # 使用 ⇒ 带 `taskId` 走复用分支时变量从未绑定，必抛
    # `UnboundLocalError: cannot access local variable '_dispatch_tags'`。
    # 团队把它误读成「2026-06 的陈账」而选择绕行（ask_agent）不报修 —— 实际是
    # 9 小时前的自伤回归。守卫测试 tests/test_dispatch_plane_tag_wiring.py 只有
    # AST 断言、无一例真带 taskId 调用，11 例全绿 ⇒ 复用路径零覆盖。
    #
    # 语义不变：**复用已有任务时不追加降档 tag**（那是改既有数据），
    # 由下方 `if plane_tag and not params.task_id:` 守卫保证。
    _dispatch_tags: list[str] = list(params.tags or [])
    if not params.task_id:
        from hiveweave.services.attestation import policy_from_submit_gate

        try:
            policy_id = policy_from_submit_gate(params.submit_gate)
        except ValueError as e:
            return ToolResult.err(str(e))
        # fixplan §6 #12：交付物平面降档（视觉门遇非 web 平面 → 降档 + 留痕）。
        # P1-4（2026-09-12）：原实现**不传 tags** ⇒ 任务级 `plane:<x>` 在此路径
        # 失效（只剩项目级 `project_meta.delivery_plane` 生效），且返回的 tag
        # 被丢弃 ⇒ 账本无 `gate_downgraded:` 留痕 —— 而 `delivery_plane.py`
        # 自己写着「create / dispatch / api 三处调用方必须把 tag 写进任务……
        # 降档不许静默」。现补接线：新建任务时把 tags 透传进去，降档 tag 追加；
        # **复用已有任务（taskId）时不追加** —— 那是改既有数据，超出本次范围，
        # 只保留回执提示。
        #
        # 注：`_dispatch_tags` 的绑定已上提到分支之外（见上方 P0 修复注释）——
        # 它必须对**新建与复用两条路径**都可见，否则复用分支在 :496 处崩。
        from hiveweave.services.delivery_plane import resolve_and_downgrade

        policy_id, plane_tag, plane_reason = await resolve_and_downgrade(
            policy_id, project_id=project_id, tags=_dispatch_tags
        )
        if plane_tag and not params.task_id:
            _dispatch_tags = sorted({*_dispatch_tags, plane_tag})
        if params.milestone_verify:
            from hiveweave.services.org import OrgService
            from hiveweave.services.policy import infer_role_family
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
            title = (params.task or "")[:100]
            # #11：判定来源是 `kind`；标题前缀**只是展示**（见 create.py 同款说明）。
            title = ensure_verify_display_prefix(title)
            kind = VERIFY_KIND
            source = "system"
            # TEST_DSH_70 P0-3：VERIFY 建单空 acceptance_criteria = coverage
            # 门失去适用对象 = 合规绕过终验 ⇒ 硬拒（与 create_task 同款门；
            # 只堵 create 不堵 dispatch 等于留着同一条例外）。确需空清单须
            # 显式 allowEmptyCriteria 批准位，事实在建单成功后落 task_events。
            from hiveweave.services.tasks.verify_criteria_gate import (
                verify_creation_criteria_error,
            )

            _criteria_err = verify_creation_criteria_error(
                criteria=params.acceptance_criteria,
                allow_empty=params.allow_empty_criteria,
            )
            if _criteria_err:
                return ToolResult.err(_criteria_err)
    elif params.milestone_verify:
        return ToolResult.err(
            "milestoneVerify only applies when creating a new task (omit taskId)."
        )

    # P1-7（TEST_DSH_96）：派单前双前置守卫
    # 1) MAIN 上 docs/ 存在未提交规格且承接方运行在独立 worktree ⇒ 隔离树看
    #    不到未提交文档（36 轮 NotFound 死循环），派前硬拒并附 git commit 处方。
    # 2) 新建非 milestone_verify 的 generic_tests / ui_browser_e2e 任务不得
    #    派给只读或无 TEST_RUN 权限的角色。
    if not params.milestone_verify:
        if main_ws and assignee_wt:
            _iso_wt = False
            try:
                _iso_wt = _P(assignee_wt).resolve() != _P(main_ws).resolve()
            except (OSError, ValueError):
                _iso_wt = False
            if _iso_wt:
                from hiveweave.services.tasks.workspace_policy import get_default

                mode = ((_existing_t or {}).get("workspace_mode", "isolated") if params.task_id
                        else params.workspace_mode or await get_default(project_id))
                _iso_wt = mode == "isolated"
            if _iso_wt:
                from hiveweave.services.dispatch_facts import find_uncommitted_docs

                dirty_docs = find_uncommitted_docs(main_ws)
                if dirty_docs:
                    preview = ", ".join(dirty_docs[:5])
                    sample_add = " ".join(dirty_docs[:3])
                    return ToolResult.err(
                        f"Cannot dispatch to isolated worktree while MAIN has "
                        f"uncommitted docs/ file(s): {preview}. Assignee worktrees "
                        f"branch from HEAD and cannot see uncommitted MAIN docs. "
                        f"Commit them first (`git add {sample_add} && "
                        f"git commit -m 'docs: commit specs before dispatch'`), "
                        f"then retry dispatch_task.",
                        remedy=f"git add {sample_add} && git commit on MAIN first, then retry dispatch_task.",
                    )
        if not params.task_id and policy_id in ("generic_tests", "ui_browser_e2e"):
            from hiveweave.services.org import OrgService
            from hiveweave.services.policy import Capability, has_capability

            _asg_row = await (org_service or OrgService()).get_agent(resolved_id)
            _perm_ro = str((_asg_row or {}).get("permission_type") or "").lower() == "readonly"
            if _asg_row is not None and (_perm_ro or not has_capability(_asg_row, Capability.TEST_RUN)):
                return ToolResult.err(
                    f"Cannot dispatch '{policy_id}' task to read-only / non-testing "
                    f"agent '{params.target}'. Use submitGate=\"docs\" for doc-only work "
                    f"or dispatch code/test deliverables to an executor/builder coordinator.",
                    remedy='Use submitGate="docs" or dispatch to an executor/coordinator with TEST_RUN capability.',
                )

    # verifiedFacts L1：派单方核验过的现场事实钉进任务描述——执行者免盲
    # 探索（40 轮实测：事实打包直派效率高一个数量级）。
    # A6（批 2）：task 在「复用 taskId 且未带描述」时为 None —— 复用路径
    # 保留既有任务卡描述，派单消息正文允许为空（自动事实块仍会附上）。
    dispatch_description = params.task or ""
    if params.verified_facts:
        facts = [str(f).strip() for f in params.verified_facts if str(f).strip()]
        if facts:
            block = "\n\n## 已核事实（派单方核验，可直接采信；与你的观察冲突时先复核再行动）\n" + "\n".join(
                f"- {fact}" for fact in facts
            )
            dispatch_description = dispatch_description.rstrip() + block

    # L2：平台自动核验快照（廉价机器探测：MAIN HEAD/未提交改动/交付物文件），
    # 与派单方手写事实互补。best-effort，失败静默。
    try:
        from hiveweave.services.dispatch_facts import collect_and_format

        main_ws_for_facts = await meta_db.get_project_workspace(project_id)
        auto_block = collect_and_format(main_ws_for_facts)
        if auto_block:
            dispatch_description = (
                dispatch_description.rstrip() + "\n\n" + auto_block
            )
    except Exception as e:  # noqa: BLE001 — 快照失败不阻塞派单
        log.debug("dispatch_auto_facts_failed", error=str(e))

    try:
        result = await ds.dispatch_task(
            project_id=project_id,
            from_agent_id=agent_id,
            to_agent_id=resolved_id,
            description=dispatch_description,
            expect_report=params.expect_report,
            existing_task_id=params.task_id,
            policy_id=policy_id,
            title=title,
            source=source,
            kind=kind,
            depends_on=params.depends_on,
            parent_task_id=params.parent_task_id,
            acceptance_criteria=params.acceptance_criteria,
            acceptance_rules=params.acceptance_rules,
            workspace_mode=params.workspace_mode,
            tags=_dispatch_tags or None,
        )
    except ValueError as exc:
        return ToolResult.err(str(exc))
    if result.get("success"):
        # TEST_DSH_70 P0-3：空清单 VERIFY 的显式批准事实落 task_events 审计
        # （approve/close 侧以此放行）。⚠ 用 milestone_verify 判定（kind 是
        # VERIFY ⇔ 它；VERIFY_KIND 只在上方分支内 import，普通路径未绑定）。
        if params.milestone_verify and params.allow_empty_criteria:
            from hiveweave.services.tasks.verify_criteria_gate import (
                record_empty_criteria_approval,
                verify_criteria_is_empty,
            )

            if verify_criteria_is_empty(params.acceptance_criteria):
                await record_empty_criteria_approval(
                    project_id,
                    str(result.get("task_id") or ""),
                    agent_id,
                    title=title or "",
                )
        # Align with review_task: inbox alone is not enough — wake assignee
        # unless the ledger parked the task on unmet depends_on.
        if not result.get("blocked"):
            try:
                from hiveweave.agents.trigger import trigger_subordinate

                await trigger_subordinate(resolved_id)
            except Exception as e:
                log.warning(
                    "dispatch_trigger_failed",
                    target=resolved_id,
                    error=str(e),
                )
        output = (
            f"Task dispatched to {result.get('to_agent_id', resolved_id)} "
            f"(task_id={result.get('task_id', '')})"
        )
        workspace_mode = result.get("workspace_mode", "isolated")
        output += f" workspaceMode={workspace_mode}."
        wt_sid = result.get("worktree_short_id")
        if wt_sid:
            output += f" worktree={wt_sid}."
            # 39 审计 P2-3：叶子开工第一步撞「app/ 不在树里」三连——切树时
            # 上游产物还没合入 main。派单回执里直接把正确姿势说掉。
            output += (
                " Note: your worktree was cut from current main — upstream "
                "deliverables may not be merged yet. Build from the design "
                "doc now; do NOT read main's implementation files (they "
                "arrive via merge)."
            )
        parent = result.get("parent_task_id") or ""
        # 45 轮批次6：批量派单叙事（旧文案单数 + 与 waiting_on 列表形
        # 不一致，模型被引导成一次只派一个子任务——45 轮潮汐反证并行
        # 派 4 单无冲突，引导是唯一枷锁）。T16 残尾尾巴：收尾话术按模式
        # 分流（auto ⇒ wait_on 批量 refs）。
        from hiveweave.config import turn_exit_mode

        if turn_exit_mode() == "auto":
            output += (
                " If more independent children remain, keep dispatching them"
                " all this turn; then ONE wait_on(refs=[{"
                '"kind": "task", "ref": "<each task_id>"}, ...]) covers every'
                " dispatch (commit_turn is delisted; stop after parking)."
                " Do not ask_agent the assignee to submit."
            )
        else:
            output += (
                " If more independent children remain, keep dispatching them"
                " all this turn; then ONE commit_turn(waiting, waiting_on=["
                "{kind:task, ref:<each task_id>}, ...]) covers every dispatch."
                " Do not ask_agent the assignee to submit."
            )
        if not params.verified_facts:
            # 45 轮批次6：verifiedFacts 主动提示（42 轮 0/20 + 45 轮 0/18
            # 采用——schema 缺失与引导弱双重根因，本批双双补齐）。
            output += (
                " verifiedFacts is still empty — pin facts YOU verified"
                " firsthand (MAIN HEAD, test output, file states) so the"
                " assignee skips blind re-exploration."
            )
        if parent:
            output += f" parent_task_id={parent}."
        if result.get("blocked"):
            output += (
                " Task is blocked on unmet depends_on; assignee recorded, "
                "not woken."
            )
        if shared_refs_ok:
            output += (
                " Note: .hiveweave/shared is draft/collab; "
                "canonical contracts live in docs/."
            )
        if artifact_warnings:
            output += (
                "\n\n⚠ ARTIFACT_REF WARNINGS:\n"
                + "\n".join(f"- {w}" for w in artifact_warnings)
            )
        # P1-7: 同一份收口期望回显给派单方 —— 派完就知道对方要交什么凭证，
        # 便于同轮补 waive / 改 submitGate，而不是等 submit 被拒才发现。
        try:
            from hiveweave.services.tasks.policy import (
                format_submit_expectations,
            )

            block = format_submit_expectations(
                await _task_svc.TaskService().get_task(
                    project_id, str(result.get("task_id") or "")
                )
            )
            if block:
                output += f"\n\n{block}"
        except Exception as e:
            log.debug("dispatch_expectations_echo_failed", error=str(e))
        if plane_reason:
            output += f"\n\n⚠ {plane_reason}"
        return ToolResult.ok(output + force_note, task_id=result.get("task_id"), workspace_mode=workspace_mode)
    return ToolResult.err(result.get("message", "Dispatch failed"))

