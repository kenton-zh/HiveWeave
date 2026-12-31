"""Task Ledger REST API (contract 19, task ledger group).

任务账本 HTTP 接口 — 围绕 TaskService 状态机:
    created → claimed → running → blocked/submitted → reviewing → approved/rework → closed

P0 Hard Gates: submit/review enforce attestation; create may require actor capability.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Query
from pydantic import AliasChoices, BaseModel, Field
import structlog

from hiveweave.services import dispatch as dispatch_svc
from hiveweave.services.attestation import (
    attestation_service,
    has_valid_waiver,
    ledger_policy_id,
    policy_from_submit_gate,
    required_attestation_kinds,
)
from hiveweave.services.org import OrgService
from hiveweave.services.policy import policy_service
from hiveweave.services.task import TaskService
from hiveweave.services.tasks.review import ReworkPrescriptionAbsent

log = structlog.get_logger(__name__)

router = APIRouter(prefix="/api/projects/{project_id}/tasks", tags=["tasks"])

_tasks = TaskService()
_org = OrgService()


class TaskCreate(BaseModel):
    title: str
    description: str | None = None
    assigneeId: str | None = None
    creatorId: str = "user"
    priority: int = 2
    dueAt: int | None = None
    acceptanceCriteria: list[dict] | None = None
    acceptanceRules: dict[str, Any] | None = Field(
        default=None, validation_alias=AliasChoices("acceptanceRules", "acceptance_rules")
    )
    workspaceMode: str | None = Field(
        default=None, validation_alias=AliasChoices("workspaceMode", "workspace_mode")
    )
    parentTaskId: str | None = None
    dependsOn: list[str] | None = None
    expectedModules: list[str] | None = None
    tags: list[str] | None = None
    source: str = "user"
    actorAgentId: str | None = None
    submitGate: str | None = None
    policyId: str | None = None


class TaskUpdate(BaseModel):
    title: str | None = None
    description: str | None = None
    assigneeId: str | None = None
    priority: int | None = None
    dueAt: int | None = None
    progress: int | None = None
    tags: list[str] | None = None
    expectedModules: list[str] | None = None


class TaskSubmit(BaseModel):
    evidence: dict[str, Any]
    actorAgentId: str | None = None


class TaskReview(BaseModel):
    decision: str  # "approve" or "rework"
    feedback: str | None = None
    actorAgentId: str | None = None
    # 返修处方的结构化类别（见 worktree_review.REWORK_PRESCRIPTION_KINDS）。
    # decision='rework' 且 feedback 写不出文件路径时必填 —— 否则 400
    # （ReworkPrescriptionAbsent 是 ValueError 子类，走 _raise_from_value_error）。
    prescriptionKind: str | None = None


class TaskClaim(BaseModel):
    agentId: str


class TaskForceApprove(BaseModel):
    reason: str
    note: str | None = None
    operator: str | None = None
    confirm: bool = False


def _raise_from_value_error(e: ValueError) -> None:
    """Map ValueError to 404 (not found) or 400 (illegal transition)."""
    # 处方缺失按**类型**判定，优先于消息子串匹配：problem 码里会带上调用方
    # 传入的 kind（如 prescriptionKind="clause not found"），靠子串匹配会把
    # 本该 400 的请求误判成 404（审计 L4）。
    if isinstance(e, ReworkPrescriptionAbsent):
        raise HTTPException(status_code=400, detail=str(e))
    msg = str(e)
    if "not found" in msg.lower():
        raise HTTPException(status_code=404, detail=msg)
    raise HTTPException(status_code=400, detail=msg)


async def _gate_attestation_for_task(
    project_id: str, task: dict, evidence: dict
) -> None:
    # Tool-path waive_attestation must also unlock HTTP/UI approve/submit
    if await has_valid_waiver(project_id, task.get("id")):
        return
    policy_id = ledger_policy_id(task)
    # T42：flag off ⇒ 任务级 submitGate 政策里的 code_audit kind 结构性剥离
    # （与 submit preflight 同源同判据）——S19 实测 approve/HTTP 侧仍要
    # code_audit 的结构性不可满足门在此收口。
    from hiveweave.services.code_audit import (
        drop_code_audit_kind_if_soft,
        strip_code_audit_kind_for_gate,
    )

    needed = strip_code_audit_kind_for_gate(required_attestation_kinds(policy_id))
    needed, _ = await drop_code_audit_kind_if_soft(
        needed,
        project_id,
        agent_id=str(task.get("assignee_id") or "") or None,
        task_id=task.get("id"),
        evidence=evidence,
    )
    if not needed:
        return
    aids = evidence.get("attestation_ids") or []
    if not isinstance(aids, list):
        aids = []
    ok, err = await attestation_service.verify_ids(
        project_id,
        [str(x) for x in aids],
        expected_kinds=needed,
        task_id=task.get("id"),
    )
    if not ok:
        raise HTTPException(
            status_code=400,
            detail=f"Attestation gate failed ({policy_id}): {err}",
        )


@router.get("")
async def list_tasks(
    project_id: str,
    status: str | None = Query(default=None),
    assignee: str | None = Query(default=None),
) -> dict:
    """列出任务（可按 status / assignee 过滤，排除已归档）。"""
    tasks = await _tasks.list_tasks(
        project_id, status=status, assignee_id=assignee
    )
    return {"tasks": tasks}


@router.post("")
async def create_task(project_id: str, body: TaskCreate) -> dict:
    """创建任务。Agent actors need dispatch capability; user creator is open."""
    creator = body.creatorId or "user"
    actor_id = (body.actorAgentId or "").strip()
    if actor_id or (creator and creator not in ("user", "用户", "human")):
        aid = actor_id or creator
        actor = await _org.resolve_agent(aid)
        if actor is None:
            raise HTTPException(status_code=404, detail=f"Actor not found: {aid}")
        hard = policy_service.hard_check(actor, "create_task", {})
        if hard:
            raise HTTPException(status_code=403, detail=hard)
        creator = actor.get("id") or creator

    try:
        # 服务端强制 source 白名单：客户端不可传 "system"（否则穿透 VERIFY
        # 伪造门与平台保留 tag 剥离，可铸全权 VERIFY 任务——2026-08-13 审计）。
        source = body.source if body.source in ("agent", "user") else "user"
        policy_id = None
        downgrade_tag_v: str | None = None
        if body.policyId and str(body.policyId).strip():
            policy_id = str(body.policyId).strip()
        elif body.submitGate:
            try:
                policy_id = policy_from_submit_gate(body.submitGate)
            except ValueError as e:
                raise HTTPException(status_code=400, detail=str(e)) from e
            # fixplan §6 #12：交付物平面降档（视觉门遇非 web 平面）。
            # 降档留痕 tag 追进 tags（任务账本可见）——不许静默。
            from hiveweave.services.delivery_plane import resolve_and_downgrade

            policy_id, downgrade_tag_v, _plane_reason = (
                await resolve_and_downgrade(
                    policy_id, project_id=project_id, tags=body.tags
                )
            )
        elif actor_id or (creator and creator not in ("user", "用户", "human")):
            raise HTTPException(
                status_code=400,
                detail="submitGate (or policyId) is required when an agent creates a task",
            )
        _body_tags = list(body.tags or [])
        if downgrade_tag_v and downgrade_tag_v not in _body_tags:
            _body_tags.append(downgrade_tag_v)
        task_id = await _tasks.create_task(
            project_id,
            title=body.title,
            description=body.description or "",
            creator_id=creator,
            assignee_id=body.assigneeId,
            priority=body.priority,
            due_at=body.dueAt,
            acceptance_criteria=body.acceptanceCriteria,
            acceptance_rules=body.acceptanceRules,
            workspace_mode=body.workspaceMode,
            parent_task_id=body.parentTaskId,
            depends_on=body.dependsOn,
            expected_modules=body.expectedModules,
            tags=_body_tags,
            source=source,
            policy_id=policy_id,
        )
    except ValueError as e:
        _raise_from_value_error(e)
    return {"task_id": task_id, "success": True}


@router.get("/{task_id}")
async def get_task(project_id: str, task_id: str) -> dict:
    """查任务详情（含关联 work_logs）。"""
    task = await _tasks.get_task(project_id, task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    try:
        ds = dispatch_svc.DispatchService()
        logs = await ds.get_work_logs_for_task(project_id, task_id)
        task["work_logs"] = logs
    except Exception as e:
        log.warning("get_task_work_logs_failed", task_id=task_id, error=str(e))
        task["work_logs"] = []
    return task


@router.patch("/{task_id}")
async def update_task(project_id: str, task_id: str, body: TaskUpdate) -> dict:
    """部分更新（仅传入字段）。progress 走 update_progress 单独处理。"""
    raw = body.model_dump(exclude_none=True)
    progress = raw.pop("progress", None)
    if progress is not None:
        try:
            await _tasks.update_progress(project_id, task_id, progress)
        except ValueError as e:
            _raise_from_value_error(e)
    camel_to_snake = {
        "assigneeId": "assignee_id",
        "dueAt": "due_at",
        "expectedModules": "expected_modules",
    }
    fields = {camel_to_snake.get(k, k): v for k, v in raw.items()}
    # Timeline v4 §4.6: assignee 变更在端点层改道 reassign_task ——
    # 产生 task.reassigned 事件（含 WS 失效信号）。仅端点层改道，
    # crud.update_task 不动（dispatch/verify_spawn 内部直调不受影响）。
    # 语义变化（仅外部 API 调用方可见）：reviewing 任务会被强制打回
    # claimed 且 progress 重置 10；archived/终态任务抛错（现状为静默成功）。
    # 规格要求检测"变更"：同值重放是幂等 no-op，不得触发状态副作用，
    # 也不得伪造 from==to 的 reassigned 事件污染时间轴。
    if "assignee_id" in fields:
        new_assignee = fields.pop("assignee_id")
        if not new_assignee:
            # 清空 assignee（""）不是换人——reassign_task 语义不适用，
            # 放回 fields 走原 update_task 路径，保持旧语义。
            fields["assignee_id"] = new_assignee
        else:
            current = await _tasks.get_task(project_id, task_id)
            cur_assignee = (current or {}).get("assignee_id") or ""
            if str(cur_assignee) != str(new_assignee):
                try:
                    await _tasks.reassign_task(
                        project_id,
                        task_id,
                        new_assignee_id=str(new_assignee),
                        reassigned_by="user",
                        reason="PATCH assignee via API",
                    )
                except ValueError as e:
                    _raise_from_value_error(e)
    if fields:
        await _tasks.update_task(project_id, task_id, **fields)
    return {"success": True}


@router.post("/{task_id}/claim")
async def claim_task(project_id: str, task_id: str, body: TaskClaim) -> dict:
    """认领任务（created → claimed → running，一步到位）。"""
    try:
        await _tasks.claim_task(project_id, task_id, body.agentId)
        await _tasks.start_task(project_id, task_id)
    except ValueError as e:
        _raise_from_value_error(e)
    return {"success": True}


class TaskArchive(BaseModel):
    reason: str
    actorAgentId: str | None = None


@router.post("/{task_id}/archive")
async def archive_task(project_id: str, task_id: str, body: TaskArchive) -> dict:
    """废弃任务（任意非 closed 状态 → archived，人类操作者通道）。"""
    if not (body.reason or "").strip():
        raise HTTPException(status_code=400, detail="reason is required")
    try:
        from_status = await _tasks.archive_task(
            project_id,
            task_id,
            archived_by=(body.actorAgentId or "human-operator"),
            reason=body.reason,
        )
    except ValueError as e:
        _raise_from_value_error(e)
    return {"success": True, "fromStatus": from_status}


@router.post("/{task_id}/unclaim")
async def unclaim_task(project_id: str, task_id: str) -> dict:
    """释放认领（claimed → created，清空 assignee，供重新分配）。"""
    try:
        await _tasks.unclaim_task(project_id, task_id)
    except ValueError as e:
        _raise_from_value_error(e)
    return {"success": True}


@router.post("/{task_id}/force-approve")
async def force_approve_task(
    project_id: str, task_id: str, body: TaskForceApprove
) -> dict:
    """Operator 强制批准（human-operator 通道）——审批死锁逃生门。

    E2E 实测发现（2026-08-05 feature-test 项目）：waive→approve 需第三方
    REVIEW 持有者，但当 waiver 发起人是唯一 REVIEW 持有者且小团队豁免
    不成立时（如 HR 无 review 能力、CEO 与测试负责人均已 waive），任务
    永远卡在 submitted/reviewing——agent 工具路径无任何解法，团队实测
    陷入"rework 清 waiver"空转。

    operator 是最终权威。本端点跳过 agent 能力检查与 waived_by 第三方
    隔离（人类操作者不受 agent 权限约束），强制批准并在 evidence 落
    审计戳：reviewed_by=human-operator[:operator]，feedback 含 reason +
    死锁诊断。仅限 submitted/reviewing 状态；其他状态走正常 review 或
    archive。死锁探针未确认死锁时须显式 confirm=true 才放行（防把
    逃生门当常规审批捷径）。
    """
    if not (body.reason or "").strip():
        raise HTTPException(status_code=400, detail="reason is required")
    task = await _tasks.get_task(project_id, task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    status = task.get("status")
    if status not in ("submitted", "reviewing"):
        raise HTTPException(
            status_code=400,
            detail=f"Only submitted/reviewing tasks can be force-approved, "
                   f"but is '{status}'",
        )
    # 死锁诊断（best-effort，写入审计 feedback）
    deadlock = None
    try:
        from hiveweave.services.unblock_soft import no_lawful_approver

        deadlock = await no_lawful_approver(project_id, task)
    except Exception as e:
        log.warning("force_approve_deadlock_probe_failed", error=str(e))
    # 审计 P2-3（2026-08-05）：探针确认存在合法 approver（非死锁）时，
    # 逃生门须多一道人为确认——防止把 force-approve 当常规审批捷径。
    if not deadlock and not body.confirm:
        raise HTTPException(
            status_code=409,
            detail="Deadlock probe did NOT confirm an approval deadlock "
                   "(a lawful approver appears to exist). If you still "
                   "intend to override, re-send with confirm=true.",
        )
    operator = (body.operator or "").strip()
    reviewer_id = f"human-operator:{operator}" if operator else "human-operator"
    feedback = f"[operator-force-approve] {body.reason.strip()}"
    if body.note and body.note.strip():
        feedback += f" — {body.note.strip()}"
    if deadlock:
        feedback += f" | deadlock: {deadlock}"
    try:
        if status == "submitted":
            await _tasks.start_review(
                project_id, task_id, reviewer_id=reviewer_id
            )
        await _tasks.review_task(
            project_id, task_id, "approve", feedback,
            reviewer_id=reviewer_id,
            # 逃生门语义：operator 要求放行。但若证据闸（verdict=FAIL /
            # integrity=fail）把它强制转成返修，那一步同样需要处方——这里
            # 按「证据缺失」类别给出，避免应急路径被新门禁挡成 400（审计 L6）。
            prescription_kind="missing-evidence",
        )
    except ValueError as e:
        _raise_from_value_error(e)
    log.warning("task_force_approved", project_id=project_id, task_id=task_id,
                operator=operator or None,
                reason=body.reason.strip(), deadlock=deadlock)
    return {"success": True, "deadlock": deadlock}


@router.post("/{task_id}/submit")
async def submit_task(project_id: str, task_id: str, body: TaskSubmit) -> dict:
    """提交任务（running → submitted），附 evidence + attestation gate."""
    task = await _tasks.get_task(project_id, task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    evidence = dict(body.evidence or {})
    await _gate_attestation_for_task(project_id, task, evidence)
    try:
        await _tasks.submit_task(project_id, task_id, evidence)
    except ValueError as e:
        _raise_from_value_error(e)
    return {"success": True}


@router.post("/{task_id}/review")
async def review_task(project_id: str, task_id: str, body: TaskReview) -> dict:
    """审批任务（submitted/reviewing → approved/rework）。"""
    actor_id = (body.actorAgentId or "").strip()
    if not actor_id:
        raise HTTPException(
            status_code=400,
            detail="actorAgentId is required to review tasks",
        )
    actor = await _org.resolve_agent(actor_id)
    if actor is None:
        raise HTTPException(status_code=404, detail=f"Actor not found: {actor_id}")
    if actor.get("project_id", project_id) != project_id or not actor.get("id"):
        raise HTTPException(status_code=403, detail="Reviewer must belong to this project.")
    hard = policy_service.hard_check(actor, "review_task", {})
    if hard:
        raise HTTPException(status_code=403, detail=hard)

    try:
        task = await _tasks.get_task(project_id, task_id)
        if not task:
            raise HTTPException(status_code=404, detail="Task not found")
        if body.decision.lower() == "approve":
            evidence = task.get("evidence") or {}
            if isinstance(evidence, str):
                import json

                try:
                    evidence = json.loads(evidence)
                except Exception:
                    evidence = {}
            if not isinstance(evidence, dict):
                evidence = {}
            await _gate_attestation_for_task(project_id, task, evidence)
            if task.get("assignee_id") and task.get("workspace_mode", "isolated") == "isolated":
                try:
                    from hiveweave.services.git_worktree import ensure_executor_worktree

                    await ensure_executor_worktree(
                        project_id, str(task["assignee_id"])
                    )
                except Exception:
                    pass
            from hiveweave.services.worktree_review import review_worktree_gate

            wt_deny, _ = await review_worktree_gate(project_id, task, evidence)
            if wt_deny:
                raise HTTPException(status_code=400, detail=wt_deny)
        current_status = task["status"]
        decision = body.decision.lower()
        if decision == "approve":
            if current_status == "submitted":
                await _tasks.start_review(project_id, task_id)
            elif current_status != "reviewing":
                raise HTTPException(
                    status_code=400,
                    detail=f"Task must be 'submitted' or 'reviewing' to approve, "
                           f"but is '{current_status}'",
                )
        else:
            if current_status == "submitted":
                await _tasks.start_review(project_id, task_id)
            elif current_status not in ("reviewing", "approved"):
                raise HTTPException(
                    status_code=400,
                    detail=f"Task must be 'submitted', 'reviewing', or 'approved' "
                           f"to rework, but is '{current_status}'",
                )
        await _tasks.review_task(
            project_id, task_id, body.decision, body.feedback,
            reviewer_id=actor["id"],
            prescription_kind=body.prescriptionKind,
        )
    except ValueError as e:
        _raise_from_value_error(e)
    return {"success": True}
