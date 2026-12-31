"""Dispatch service — task dispatch from superior to subordinate (contract 04).

契约 04: 多 Agent 编排 (dispatch 部分)
- Coordinator dispatches task to subordinate
- 写 work_log (type=discussion) 到 per-project DB (日志读取协议)
- 通过 InboxService 发送 inbox 消息给 subordinate
- 通过 HandoffService 创建 handoff 记录 (生命周期追踪)

注意: work_log 读写 / approve / reject 由 WorkLogService + HandoffService 接管
(dispatch_task 内部仍写 dispatch 日志, get_work_logs_for_task 查询按 task 关联日志).

路由: 所有 work_log 查询通过 project_id 解析到 per-project DB
(镜像 Elixir ProjectFactory.query, 与 handoff.py 一致)。
"""

import json
import sqlite3
import time
import uuid

import aiosqlite
import structlog

from hiveweave.db import meta as meta_db
from hiveweave.db.project import (
    ProjectDbError,
    ensure_project_db,
)
from hiveweave.services.handoff import HandoffService
from hiveweave.services.inbox import InboxService
from hiveweave.services.task import TaskService

log = structlog.get_logger(__name__)


async def _conn(project_id: str) -> aiosqlite.Connection:
    """Resolve project_id to per-project DB connection."""
    workspace = await meta_db.get_project_workspace(project_id)
    if not workspace:
        raise ProjectDbError(f"Workspace not found for project {project_id}")
    return await ensure_project_db(workspace)


async def _query(project_id: str, sql: str,
                 params: list | None = None) -> list:
    """Execute a SELECT on the per-project DB (routed by project_id)."""
    conn = await _conn(project_id)
    cursor = await conn.execute(sql, params or [])
    rows = await cursor.fetchall()
    await cursor.close()
    return rows


async def _execute(project_id: str, sql: str,
                   params: list | None = None) -> None:
    """Execute an INSERT/UPDATE/DELETE on the per-project DB（写锁纪律）。"""
    await execute_by_project(project_id, sql, params)


# ── Locked writes（per-workspace 写锁纪律，TEST18 审计 S1）─────────────
from hiveweave.db.project import execute_by_project


# Columns missing from older work_logs tables
_MISSING_COLUMNS = [
    ("task_id", "TEXT"),
]
_migrated: set[tuple[str, int]] = set()


async def _ensure_schema(project_id: str) -> None:
    """Add missing columns to work_logs table (idempotent).

    标记键 = ``(workspace, 连接世代)``（机制见
    :func:`db.project.schema_marker_key_for_project`）：project_id 只是槽位，
    库才是载体 —— 同路径库被整代重建后按 project_id 记忆的旧标记会继续命中，
    补列被静默跳过、下游炸 ``no such column``（与 inbox 的 TEST_DSH_52_A 同形）。

    顺带修掉本处原有的「补列失败也标记完成」：``except: pass`` 后无条件
    ``_migrated.add()``，撞上锁/IO 一次就在进程内永久短路。
    """
    from hiveweave.db import project as project_db

    key = await project_db.schema_marker_key_for_project(project_id)
    if key in _migrated:
        return
    pending = False
    for col_name, col_def in _MISSING_COLUMNS:
        try:
            await _execute(project_id,
                           f"ALTER TABLE work_logs ADD COLUMN {col_name} {col_def}")
        except sqlite3.OperationalError as exc:
            if "duplicate column" in str(exc).lower():
                continue  # 列已存在 —— 正常幂等路径
            pending = True
            log.warning(
                "dispatch_column_migration_failed",
                column=col_name, error=str(exc),
            )
        except Exception as exc:  # noqa: BLE001 — 非 OperationalError 同样重试
            pending = True
            log.warning(
                "dispatch_column_migration_failed",
                column=col_name, error=str(exc),
            )
    if not pending:
        _migrated.add(key)


class DispatchService:
    """Task dispatch → execute → review workflow.

    Flow:
        Coordinator dispatch_task → Executor works → Executor reports
        → Coordinator reviews (reads code + logs) → approve_work / reject_work

    All work_log queries route to per-project DB via project_id
    (mirrors Elixir ``ProjectFactory.query``).
    """

    def _parent_for_new_dispatch(self, explicit_parent: str | None) -> str | None:
        """派单新建任务时的 parent **单一决策点**（P1-7 ①，2026-09-21）。

        **只认显式 parent，不再自动认父。**

        旧行为：未显式给 parent 时调 `_infer_parent_task_id` —— 只要派发者当前
        恰好有**唯一一个**「别人派给我、我在跑」的任务（`role_hint=assignee` +
        `claimed|running` + `creator != 我`），就把它当成新任务的父
        ⇒ **任何派单都被挂到那个任务下**：父子不是拆解出来的，是被**猜**出来的。
        该函数 `grep tests = 0`（零测试），且这条猜法无法区分「我一边在跑 X、
        一边被要求单独立一个 Y」—— 误挂父子会污染任务图与进度口径。

        `_infer_parent_task_id` **保留但不默认调用**：需要「挂到当前任务下」时由
        调用方显式传 `parent_task_id`；想复用推断也由调用方自己显式调。

        ⚠ 验收（§10.3 AC2）：无 `parentTaskId` 新建 ⇒ `SELECT parent_task_id` IS NULL。
        """
        return (explicit_parent or "").strip() or None

    def __init__(self) -> None:
        self.inbox = InboxService()
        self.handoff = HandoffService()
        self.task_service = TaskService()

    async def _infer_parent_task_id(
        self, project_id: str, from_agent_id: str
    ) -> str | None:
        """Link a new child to the dispatcher's sole claimed/running task."""
        try:
            mine = await self.task_service.get_actionable_obligations(
                project_id, from_agent_id
            )
        except Exception as e:
            log.debug("infer_parent_task_failed", error=str(e))
            return None
        umbrellas = [
            t
            for t in mine
            if t.get("role_hint") == "assignee"
            and (t.get("status") or "") in ("claimed", "running")
        ]
        received = [
            t
            for t in umbrellas
            if str(t.get("creator_id") or "") != from_agent_id
        ]
        if len(received) != 1:
            return None
        tid = str(received[0].get("id") or "").strip()
        return tid or None

    # ── DISPATCH ─────────────────────────────────────────────

    async def dispatch_task(self, project_id: str, from_agent_id: str,
                            to_agent_id: str, description: str,
                            session_id: str | None = None,
                            expect_report: bool = False,
                            create_handoff: bool = True,
                            existing_task_id: str | None = None,
                            policy_id: str | None = None,
                            title: str | None = None,
                            source: str = "agent",
                            depends_on: list[str] | None = None,
                            parent_task_id: str | None = None,
                            acceptance_criteria: list | None = None,
                            acceptance_rules: dict | None = None,
                            tags: list[str] | None = None,
                            kind: str | None = None,
                            workspace_mode: str | None = None) -> dict:
        """Coordinator dispatches a task to a subordinate.

        1. Create a Task Ledger entry via :class:`TaskService` — obtains
           the canonical ``task_id`` that threads through inbox / work_log /
           handoff (Task Ledger 全链路串联). If ``existing_task_id`` is
           provided, reuse it instead of creating a new one.
        2. Ensure executor worktree (branch hw/<shortId>/t-<taskid8>,
           P0 稳定命名) and pin the worktree path into the delivery
           message; the pinned description is synced back to the task row.
        3. Write ``work_log`` (type=discussion) on coordinator's side —
           traceable in the session timeline (日志读取协议), 携带 task_id.
        4. Send inbox message to subordinate via :class:`InboxService`,
           携带 task_id.
        5. Create handoff record via :class:`HandoffService` (if
           ``create_handoff``) — enables lifecycle tracking (pending →
           accepted → completed → approved), 携带 task_id.

        Returns ``{success, task_id, handoff_id, from_agent_id, to_agent_id,
        description}``.
        """
        await _ensure_schema(project_id)

        # Hard gates: direct-report span + CEO 只派直属中层 coordinator +
        # assignee 须具备 SOURCE_WRITE（executor/qa/builder coordinator）
        from hiveweave.services.org_span import (
            validate_ceo_dispatch_target,
            validate_dispatch_span,
            validate_executor_assignee,
        )

        from hiveweave.services.tasks.verify import VERIFY_KIND, is_verify_task

        _is_verify_dispatch = (kind or "").strip().lower() == VERIFY_KIND
        if existing_task_id and workspace_mode is not None:
            return {"success": False, "message": "Existing task workspace is frozen. Omit workspaceMode."}
        if existing_task_id and acceptance_rules is not None:
            return {"success": False, "message": "Existing task rules are frozen. Omit acceptanceRules."}
        if not _is_verify_dispatch and existing_task_id:
            try:
                from hiveweave.services.task import TaskService

                _existing_t = await TaskService().get_task(
                    project_id, existing_task_id
                )
                if is_verify_task(_existing_t):
                    _is_verify_dispatch = True
            except Exception as exc:
                log.debug(
                    "dispatch_verify_task_lookup_failed",
                    task_id=existing_task_id,
                    error=str(exc),
                )

        span_err = await validate_dispatch_span(
            from_agent_id,
            to_agent_id,
            allow_peer_qa_verify=_is_verify_dispatch,
        )
        if span_err:
            return {
                "success": False,
                "message": span_err,
                "from_agent_id": from_agent_id,
                "to_agent_id": to_agent_id,
            }
        ceo_err = await validate_ceo_dispatch_target(from_agent_id, to_agent_id)
        if ceo_err:
            return {
                "success": False,
                "message": ceo_err,
                "from_agent_id": from_agent_id,
                "to_agent_id": to_agent_id,
            }
        coord_err = await validate_executor_assignee(to_agent_id)
        if coord_err:
            return {
                "success": False,
                "message": coord_err,
                "from_agent_id": from_agent_id,
                "to_agent_id": to_agent_id,
            }

        # 1) Task Ledger: 先创建 task 记录，获得真正的 task_id（全链路主键）。
        #    worktree 分支命名契约 hw/<shortId>/t-<taskid8> 依赖它（P0 分支
        #    命名稳定化），所以建账必须先于 ensure_executor_worktree。
        #    如果传入了 existing_task_id，复用已有 task 而不是创建新的
        if existing_task_id:
            # P0-3: resolve short prefix / dashed id first. get_task tolerates
            # prefixes (archive check passes) but update_task below does a raw
            # `WHERE id = ?` — a short prefix would silently match 0 rows and
            # the assignee would never change. require_task_id raises on
            # unknown/ambiguous refs.
            existing_task_id = await self.task_service.require_task_id(
                project_id, existing_task_id
            )
            task_id = existing_task_id
            # B3: 归档任务写保护 —— 不可对已归档任务 dispatch
            existing = await self.task_service.get_task(project_id, task_id)
            if existing and existing.get("is_archived"):
                return {
                    "success": False,
                    "message": (
                        f"Task {task_id[:8]} is archived and cannot be dispatched. "
                        f"Create a new task instead."
                    ),
                    "from_agent_id": from_agent_id,
                    "to_agent_id": to_agent_id,
                }
            # 更新 assignee 为实际接收者；指派即认领（VERIFY 除外）
            await self.task_service.update_task(
                project_id, task_id, assignee_id=to_agent_id
            )
            if not parent_task_id:
                # 复用既有任务的 parent 是**事实继承**（不是猜），保留。
                parent_task_id = (existing or {}).get("parent_task_id") or None
            # P1-7 ①：兜底不再自动认父（见 `_parent_for_new_dispatch`）。
            parent_task_id = self._parent_for_new_dispatch(parent_task_id)
            if parent_task_id and not (existing or {}).get("parent_task_id"):
                try:
                    await self.task_service.update_task(
                        project_id, task_id, parent_task_id=parent_task_id
                    )
                except Exception as e:
                    log.debug("dispatch_set_parent_failed", error=str(e))
            if depends_on:
                try:
                    await self.task_service.apply_depends_on(
                        project_id, task_id, depends_on
                    )
                except ValueError as e:
                    return {
                        "success": False,
                        "message": str(e),
                        "from_agent_id": from_agent_id,
                        "to_agent_id": to_agent_id,
                    }
            existing_after = await self.task_service.get_task(project_id, task_id)
            if (existing_after or {}).get("status") != "blocked":
                try:
                    await self.task_service.ensure_assignee_claimed(
                        project_id, task_id
                    )
                except Exception as e:
                    log.warning(
                        "dispatch_ensure_claimed_failed",
                        task_id=task_id,
                        error=str(e),
                    )
        else:
            # P1-7 ①：不再自动认父 —— 只认显式传进来的 parent。
            parent_task_id = self._parent_for_new_dispatch(parent_task_id)
            task_id = await self.task_service.create_task(
                project_id=project_id,
                title=(title or description)[:100],
                description=description,
                creator_id=from_agent_id,
                assignee_id=to_agent_id,
                source=source,
                policy_id=policy_id,
                depends_on=depends_on,
                parent_task_id=parent_task_id,
                acceptance_criteria=acceptance_criteria,
                acceptance_rules=acceptance_rules,
                workspace_mode=workspace_mode,
                tags=tags,
                # #11：VERIFY 的种类由**创建方**决定（平台路径传 'verify'）。
                # 复用既有任务（existing_task_id）时不覆盖那行的 kind。
                kind=kind,
            )

        # Ensure executor/builder-coordinator worktree + pin paths in the message
        description_out = description
        wt_meta: dict = {}
        try:
            from hiveweave.services.git_worktree import (
                agent_gets_write_worktree,
                ensure_executor_worktree,
                pin_dispatch_message_to_worktree,
                worktree_commits_behind_main,
            )
            from hiveweave.services.org import OrgService

            ws = await meta_db.get_project_workspace(project_id) or ""
            assignee = await OrgService().resolve_agent(to_agent_id)
            # Resolve task early so VERIFY skips write-worktree ensure (P0-1)
            task_row_early = await self.task_service.get_task(project_id, task_id)
            from hiveweave.services.task import TaskService as _TS

            is_verify_dispatch = bool(
                task_row_early and _TS._is_verify_task(task_row_early)
            )
            if task_row_early and task_row_early.get("workspace_mode", "isolated") != "isolated":
                from hiveweave.services.tasks.policy import format_submit_expectations

                description_out += "\n\n" + format_submit_expectations(task_row_early, include_rules=False)
            elif (
                assignee
                and task_row_early
                and agent_gets_write_worktree(assignee)
                and not is_verify_dispatch
            ):
                ensured = await ensure_executor_worktree(
                    project_id,
                    to_agent_id,
                    task_name=(description[:40] if description else None),
                    task_id=task_id,
                )
                wt_meta = ensured
                if ensured.get("success") and ensured.get("path"):
                    description_out = pin_dispatch_message_to_worktree(
                        description,
                        short_id=ensured.get("short_id") or assignee.get("short_id") or "",
                        worktree_path=ensured["path"],
                    )
                    # P0-1: detect worktree behind main and warn in dispatch
                    try:
                        behind = await worktree_commits_behind_main(
                            ws, ensured["path"]
                        )
                        if behind > 0:
                            description_out += (
                                f"\n\n[WORKTREE BEHIND MAIN] Your worktree is "
                                f"{behind} commit(s) behind main. "
                                f"Sync MAIN into your worktree before "
                                f"starting work so you do not build on stale "
                                f"code: call `git_worktree_sync` "
                                f"（untracked 撞车自动进隔离区、dirty 自动 "
                                f"checkpoint、可预判的内容冲突默认提前拒绝；"
                                f"要把冲突就地手工解则 "
                                f"mode=materialize_conflict）。"
                            )
                    except Exception as e:
                        log.debug(
                            "dispatch_behind_main_check_failed",
                            to_agent_id=to_agent_id,
                            error=str(e),
                        )
                    # task 行先行创建时存的是原始 description —— 钉上 worktree
                    # 路径后回写，保持 Task Ledger 里可见路径（与原行为一致）。
                    if description_out != description:
                        try:
                            await self.task_service.update_task(
                                project_id, task_id,
                                description=description_out,
                            )
                        except Exception as e:
                            log.warning(
                                "dispatch_task_desc_pin_failed",
                                task_id=task_id, error=str(e),
                            )
                else:
                    log.warning(
                        "dispatch_worktree_ensure_failed",
                        to_agent_id=to_agent_id,
                        error=ensured.get("message"),
                    )
                # CODE AUDIT POLICY: 写码 assignee 的任务描述钉审计门禁（幂等，
                # 放在 pin/behind-main 之后，避免被 pin 覆盖）
                from hiveweave.services.code_audit import append_code_audit_notice

                description_out = append_code_audit_notice(description_out)

                # DELIVERY CONTRACT: 写树 assignee 的代码任务默认生成轻量
                # slice 契约（复用 contract_json 机制，非再造文本模板）。
                # 幂等：任务已有契约（含协调者自建 slice）不覆盖；无 inputs
                # 不触发 ready-gate，普通任务流转零侵入。
                try:
                    from hiveweave.services.delivery_contract import (
                        build_default_contract,
                    )

                    _trow = await self.task_service.get_task(project_id, task_id)
                    if (_trow and not _trow.get("contract_json") and not (
                        _trow.get("acceptance_rules") and _trow.get("policy_id") == "docs_only"
                    )):
                        await self.task_service._persist_contract_json(
                            project_id, task_id, build_default_contract(task_id)
                        )
                except Exception as e:
                    log.warning("dispatch_contract_setup_failed", error=str(e))

                # P1-7 (TEST_DSH_33): 收口期望前置下发 —— submit 侧本来就能
                # 算出 attestation kind 与 deliveryContract 必填项，此前只在
                # submit 被拒时才反推（13 次调用失败 6 次，5 次是"撞了才知道
                # 规则"）。这里复用同一份推导（services/tasks/policy.py），
                # 钉进 assignee 可见的任务描述。放在 contract 落库之后，
                # 否则 delivery_contract_fields 读不到刚建的契约。
                try:
                    from hiveweave.services.tasks.policy import (
                        format_submit_expectations,
                    )

                    _trow2 = await self.task_service.get_task(
                        project_id, task_id
                    )
                    block = format_submit_expectations(_trow2, include_rules=False)
                    if block and block not in description_out:
                        description_out += f"\n\n{block}"
                        # 回写账本：dispatch 自动认领的 assignee 不会再调
                        # claim_task（那里也回显同一块），inbox 消息读过即走，
                        # 任务描述是它日后唯一能重读到期望的地方。
                        await self.task_service.update_task(
                            project_id, task_id, description=description_out
                        )
                except Exception as e:
                    log.warning(
                        "dispatch_submit_expectations_failed",
                        task_id=task_id,
                        error=str(e),
                    )
            elif not task_row_early and assignee and agent_gets_write_worktree(assignee):
                # No workspace binding to act on. Keep only the advisory notice.
                from hiveweave.services.code_audit import append_code_audit_notice

                description_out = append_code_audit_notice(description_out)
            elif assignee and not agent_gets_write_worktree(assignee):
                log.warning(
                    "dispatch_to_non_writer",
                    to_agent_id=to_agent_id,
                    permission_type=assignee.get("permission_type"),
                )

            # P0-1: VERIFY/E2E tasks — guide to project root main checkout
            try:
                from hiveweave.services.task import TaskService as _TS

                task_row = await self.task_service.get_task(project_id, task_id)
                if task_row and _TS._is_verify_task(task_row):
                    short = str(task_id)[:8]
                    description_out += (
                        f"\n\n[VERIFY GUIDANCE] This is a verification task. "
                        f"Validate against the project root (main branch) at "
                        f"`{ws}`, NOT your personal worktree — the worktree "
                        f"may be stale. Use `read_file` / `bash` with cwd at "
                        f"the project root to inspect the merged result."
                        f"\n[EVIDENCE LOCATION] 官方证据落点（唯一约定）："
                        f"`.hiveweave/reports/{short}/`（evidence*.md / "
                        f"test*.log）。禁止把证据写到 `.hiveweave/` 其他位置、"
                        f"`tool_outputs/` 或工作区外。提交时附相对路径。"
                    )
                    # Re-pin description with VERIFY guidance
                    if description_out != description:
                        try:
                            await self.task_service.update_task(
                                project_id, task_id,
                                description=description_out,
                            )
                        except Exception:
                            pass
            except Exception as e:
                log.debug(
                    "dispatch_verify_guidance_failed",
                    task_id=task_id,
                    error=str(e),
                )
        except Exception as e:
            log.warning("dispatch_worktree_pin_failed", error=str(e))

        log_id = str(uuid.uuid4())
        now_ms = int(time.time() * 1000)

        details = json.dumps({
            "type": "dispatch",
            "task_id": task_id,
            "from_agent_id": from_agent_id,
            "to_agent_id": to_agent_id,
            "description": description_out,
            "worktree_path": wt_meta.get("path"),
            "worktree_short_id": wt_meta.get("short_id"),
        })

        # 3) work_log 携带 task_id
        await _execute(
            project_id,
            "INSERT INTO work_logs (id, agent_id, project_id, session_id, "
            "type, summary, details, created_at, task_id) "
            "VALUES (?, ?, ?, ?, 'discussion', ?, ?, ?, ?)",
            [log_id, from_agent_id, project_id, session_id,
             description_out, details, now_ms, task_id],
        )

        # 4) inbox 消息携带 task_id（路径已钉到 assignee worktree）
        task_after = None
        try:
            task_after = await self.task_service.get_task(project_id, task_id)
        except Exception:
            task_after = None
        is_blocked = task_after is None or (
            (task_after or {}).get("status") == "blocked"
        )
        if task_after and task_after.get("acceptance_rules"):
            from hiveweave.services.tasks.acceptance_rules import describe

            description_out += "\n\n" + describe(task_after["acceptance_rules"], task_id)
        await self.inbox.send_message(
            from_agent_id, to_agent_id, description_out,
            message_type="task",
            expect_report=expect_report,
            task_id=task_id,
            wake=False if is_blocked else None,
        )

        # 4b) T19（S16 铁蛋/Iris）：出生即 blocked 的派单，上面的派单消息
        # 按设计 wake=0（等依赖是合法等待，不做持续催办），但 assignee 必须
        # **知情**——否则 claimed_at=NULL 不入义务表 + 沉默看门狗按合法 idle
        # 豁免，「雇而未用 2h45m」零信号。补一条一次性轻量待命 wake
        # （幂等键 born-blocked:{task_id}，任务一生一条；依赖解除时
        # reconcile_blocked_tasks 自动唤醒）。形态不符（非 born-blocked）
        # 时该函数自校验后静默不发。
        if is_blocked:
            try:
                from hiveweave.agents.trigger import maybe_notify_born_blocked

                await maybe_notify_born_blocked(project_id, task_id)
            except Exception as e:
                log.warning(
                    "born_blocked_notify_failed",
                    task_id=task_id,
                    error=str(e),
                )

        # 5) handoff 携带 task_id（如启用）
        handoff_id: str | None = None
        if create_handoff:
            handoff_id = await self.handoff.create_handoff(
                project_id, from_agent_id, to_agent_id, description_out,
                expect_report=expect_report,
                task_id=task_id,
            )

        log.info("dispatch.task", from_agent_id=from_agent_id,
                 to_agent_id=to_agent_id, task_id=task_id,
                 log_id=log_id, handoff_id=handoff_id,
                 worktree=wt_meta.get("path"),
                 preview=description_out[:80])

        # TEST6 S11: review obligation from birth (owner = dispatcher/creator)
        try:
            from hiveweave.services.obligation import ObligationLedger

            await ObligationLedger().create(
                project_id,
                from_agent_id,
                "review",
                task_id=task_id,
                context={
                    "source": "dispatch",
                    "assignee_id": to_agent_id,
                },
            )
        except Exception as e:
            log.warning(
                "dispatch_review_obligation_failed",
                task_id=task_id,
                error=str(e),
            )

        return {
            "success": True,
            "task_id": task_id,
            "handoff_id": handoff_id,
            "from_agent_id": from_agent_id,
            "to_agent_id": to_agent_id,
            "description": description_out,
            "worktree_path": wt_meta.get("path"),
            "worktree_short_id": wt_meta.get("short_id"),
            "blocked": is_blocked,
            "workspace_mode": (task_after or {}).get("workspace_mode", "isolated"),
            "parent_task_id": parent_task_id
            or (task_after or {}).get("parent_task_id"),
        }

    # ── WORK LOG ─────────────────────────────────────────────

    async def get_work_logs_for_task(self, project_id: str,
                                     task_id: str,
                                     include_details_fallback: bool = False,
                                     conn=None,
                                     limit: int | None = None) -> list[dict]:
        """Get all work logs associated with a task (oldest first).

        Public API for querying work_logs by task_id — used by the Task Ledger
        API to include related logs in task detail responses.

        ``include_details_fallback``（Timeline v4 §4.3）：兜底捞
        ``type='task_event'`` 且 details JSON 里带该 task_id 的行
        （json_valid 防御畸形 JSON）。``conn``：可选外部连接
        （timeline 只读事务复用）；None 时走共享连接。
        ``limit``：仅保留最新 limit 条（取 DESC 后反转，返回仍升序）——
        timeline 回放预算对齐，防 work_logs 挤掉状态事件。
        """
        if conn is None:
            # 外部连接路径由调用方（timeline）先迁移 schema；在只读事务
            # 内走共享连接做 DDL 会破坏降级路径的显式 BEGIN。
            await _ensure_schema(project_id)
        if include_details_fallback:
            where = (
                "WHERE task_id = ? "
                "OR (type = 'task_event' AND json_valid(details) "
                "    AND json_extract(details, '$.task_id') = ?)"
            )
            params: list = [task_id, task_id]
        else:
            where = "WHERE task_id = ?"
            params = [task_id]
        order = "DESC" if limit is not None else "ASC"
        sql = (
            "SELECT id, agent_id, type, summary, details, created_at, task_id "
            f"FROM work_logs {where} ORDER BY created_at {order}"
        )
        if limit is not None:
            sql += " LIMIT ?"
            params = [*params, limit]
        if conn is not None:
            cursor = await conn.execute(sql, params)
            rows = await cursor.fetchall()
            await cursor.close()
        else:
            rows = await _query(project_id, sql, params)
        out = [self._row(r) for r in rows]
        if limit is not None:
            out.reverse()
        return out

    # ── HELPERS ──────────────────────────────────────────────

    @staticmethod
    def _row(row) -> dict:
        """Convert a work_log DB row to a dict, decoding details JSON."""
        d = dict(row)
        raw = d.get("details")
        if isinstance(raw, str):
            try:
                d["details"] = json.loads(raw)
            except (json.JSONDecodeError, TypeError):
                d["details"] = {}
        elif raw is None:
            d["details"] = {}
        return d
