"""get_tasks tool

Split from tools/task_tools.py (AI-friendly package layout). Behavior unchanged.
"""
from __future__ import annotations

import json
import time
from typing import Any

import structlog
from pydantic import BaseModel, ConfigDict, Field

from hiveweave.services import task as _task_svc
from hiveweave.tools.base import tool
from hiveweave.tools import helpers as _helpers
from hiveweave.tools.result import ToolResult

log = structlog.get_logger(__name__)

# ── get_tasks ───────────────────────────────────────────

# TEST_DSH_64 #7①：截断显式化的取回指针（渲染行内长字段 → 单任务全文）。
_FULL_VIEW_POINTER = 'get_tasks(taskId="{id}")'


def clip_with_pointer(text: str | None, limit: int, pointer: str) -> str:
    """截断 + 显式截断标记 + 全文取回指路（TEST_DSH_64 #7①）。

    截断必须自含出处：模型看到 ``…[truncated n/total chars — full: <pointer>]``
    才知道去哪取全文，而不是把半截文本当全文引用。未超限时原样返回。
    """
    s = str(text or "")
    if len(s) <= limit:
        return s
    return s[:limit] + f" …[truncated {limit}/{len(s)} chars — full: {pointer}]"


class GetTasksParams(BaseModel):
    """Parameters for get_tasks tool."""
    model_config = ConfigDict(populate_by_name=True)

    status: str | None = Field(
        default=None,
        description="Filter by status (optional).",
        json_schema_extra={"aliases": ["status", "state"]},
    )
    assignee_id: str | None = Field(
        default=None,
        alias="assigneeId",
        description="Filter by assignee agent ID (optional).",
        json_schema_extra={"aliases": ["assigneeId", "assignee_id", "assignee"]},
    )
    task_id: str | None = Field(
        default=None,
        alias="taskId",
        description=(
            "Optional single-task view: return only this task (full id, or a "
            "unique 8+ char prefix). Long fields such as review_feedback are "
            "returned in full in this view — use it to read the complete text "
            "behind a 'truncated' pointer in the listing."
        ),
        json_schema_extra={"aliases": ["taskId", "task_id"]},
    )
    updated_since: int | None = Field(
        default=None,
        alias="updatedSince",
        description=(
            "Incremental cursor (epoch ms, from the previous call's "
            "updatedSinceCursor). Returns ONLY tasks changed after this "
            "timestamp plus a compact transition digest — a cheap "
            "'anything changed?' check instead of re-pulling the full "
            "ledger. Omit for the full listing."
        ),
        json_schema_extra={"aliases": ["updatedSince", "updated_since"]},
    )


async def _incremental_tasks_view(
    project_id: str,
    tasks: list[dict],
    updated_since: int,
) -> ToolResult:
    """P1-3（TEST_DSH_70 批3）：``updatedSince`` 增量视图。

    终值 262 次 get_tasks 全量轮询 = 唯一状态通道 —— 轮询税的全量重拉是
    大头。本视图把「有没有变」收敛成一次廉价增量：tasks 表按
    ``updated_at > 游标`` 过滤（状态转移都写 updated_at），task_events
    outbox 提供转移摘要（谁、从什么状态、到什么状态）。返回带
    ``updatedSinceCursor``（本轮观测到的最大变更时间），调用方原样带回
    即可继续增量。事件条数触及 limit 时显式声明截断，游标仍推进
    （tasks 过滤无 cap，漏掉的转移靠任务行兜底可见）。
    """
    from hiveweave.services.tasks.events import TaskEventService

    cursor = int(updated_since)
    try:
        events = await TaskEventService().get_events_since(
            project_id, cursor, limit=100
        )
    except Exception as e:  # noqa: BLE001 — 事件摘要失败不阻断任务行增量
        log.debug("get_tasks_events_since_failed", error=str(e))
        events = []

    changed = [
        t for t in tasks
        if _ts(t.get("updated_at")) > cursor
    ]
    observed = [_ts(t.get("updated_at")) for t in tasks]
    observed += [int(e.get("created_at") or 0) for e in events]
    new_cursor = max([cursor, *observed])

    lines: list[str] = []
    if events:
        lines.append(
            f"Transitions since {cursor} ({len(events)}):"
        )
        for ev in events[:100]:
            lines.append(
                f"  - [{ev.get('created_at')}] {str(ev.get('task_id') or '')[:8]}: "
                f"{ev.get('from_status') or '—'} → {ev.get('to_status') or '—'} "
                f"({ev.get('event_type')})"
            )
        if len(events) >= 100:
            lines.append(
                "  … (digest truncated at 100; task rows below remain the "
                "authoritative full delta)"
            )
    if not changed and not events:
        return ToolResult.ok(
            f"No task changes since {cursor}. Do not re-poll without a "
            "wake/event; pass updatedSince="
            f"{new_cursor} next time.",
            tasks=[],
            updatedSinceCursor=new_cursor,
        )
    for t in changed:
        lines.append(
            f"- [{t.get('status', '?')}] {t.get('title', '?')} "
            f"(id={t.get('id')}, updated_at={t.get('updated_at')}, "
            f"assignee={t.get('assignee_id') or 'unassigned'})"
        )
    header = (
        f"Task changes since {cursor}: {len(changed)} task(s), "
        f"{len(events)} transition(s). Next cursor below."
    )
    return ToolResult.ok(
        f"{header}\n" + "\n".join(lines),
        tasks=changed,
        updatedSinceCursor=new_cursor,
    )


def _ts(value: Any) -> int:
    """任务行时间戳的宽容取整（None/脏数据 = 0，永不误判为已变更）。"""
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def task_id_variant_match(tk: str, wanted: str) -> bool:
    """TEST_DSH_70 P1-1：task_id 短/长双形态变体集合匹配（纯函数）。

    attestation 侧存 canonical 形态（去横线小写 32 位 hex，×359）而 tasks.id
    是 36 位带横线 UUID（×21）—— 门内 ``canonical_task_id()`` 已兜住，但
    外部按 task_id 的查询（``get_tasks(taskId=…)`` 单任务视图）拿原始写法
    精确/前缀匹配 canonical 串**必 0 行**。这里按身份变体集合匹配：
    去横线小写后相等，或 ≥8 字符前缀命中（与 ``resolve_task_id`` 的前缀
    长度纪律一致，防短前缀歧义爆炸）。
    """
    tk_norm = str(tk or "").strip().lower().replace("-", "")
    w_norm = str(wanted or "").strip().lower().replace("-", "")
    if not tk_norm or not w_norm:
        return False
    if tk_norm == w_norm:
        return True
    return len(w_norm) >= 8 and tk_norm.startswith(w_norm)


@tool(
    "get_tasks",
    "List tasks in the Task Ledger with optional filters (status, assignee). "
    "Pass updatedSince (epoch ms cursor from the previous call's "
    "updatedSinceCursor) for a cheap incremental check instead of the full "
    "ledger re-pull.",
    requires_workspace=False,
    security_level="standard",
)
async def get_tasks_tool(
    params: GetTasksParams, agent_id: str, workspace: str
) -> ToolResult:
    """List tasks with optional filters."""
    project_id = await _helpers.get_project_id(agent_id)
    if not project_id:
        return ToolResult.err(f"Agent {agent_id} has no project")
    try:
        ts = _task_svc.TaskService()
        tasks = await ts.list_tasks(
            project_id, status=params.status, assignee_id=params.assignee_id
        )
        # P1-3（TEST_DSH_70 批3）：增量游标视图 —— 在做任何重预取之前短路，
        # 全量路径的 waiver/audit/verify 预取一个都不跑（这正是省的部分）。
        if params.updated_since is not None and int(params.updated_since) > 0:
            # taskId 与增量游标互斥：增量视图不解析 taskId，静默忽略会让
            # 「查某个任务」变成「返回全量增量」—— 显式拒绝。
            if (params.task_id or "").strip():
                return ToolResult.err(
                    "taskId and updatedSince are mutually exclusive: "
                    "incremental view does not filter by taskId. Pass one, "
                    "not both."
                )
            return await _incremental_tasks_view(
                project_id, tasks, int(params.updated_since)
            )
        # TEST_DSH_64 #7①：单任务视图 —— 截断指针承诺的全文取回通道。
        # 整 id 精确匹配；否则接受唯一 8+ 前缀（与 claim/submit 的解析口径
        # 一致）；前缀撞多辆 → 报歧义拒绝。
        wanted = (params.task_id or "").strip()
        single_task_view = bool(wanted)
        if single_task_view:
            exact = [t for t in tasks if str(t.get("id") or "") == wanted]
            if exact:
                tasks = exact
            else:
                prefixed = [
                    t for t in tasks
                    if str(t.get("id") or "").startswith(wanted)
                ]
                if len(prefixed) > 1:
                    return ToolResult.err(
                        f"taskId '{wanted}' is ambiguous — "
                        f"{len(prefixed)} tasks share this prefix. Copy the "
                        "entire id from the listing."
                    )
                if not prefixed:
                    # TEST_DSH_70 P1-1：原始写法必 0 行时按 canonical 变体集合
                    # 再匹配一轮（attestation 回执里的 32 位去横线 id → 带横线
                    # tasks.id），否则外部查询对 canonical 形态必 0 行。
                    variants = [
                        t for t in tasks
                        if task_id_variant_match(str(t.get("id") or ""), wanted)
                    ]
                    if len(variants) > 1:
                        return ToolResult.err(
                            f"taskId '{wanted}' is ambiguous — {len(variants)} "
                            "tasks match its id variants. Copy the entire id "
                            "from the listing."
                        )
                    tasks = variants
                else:
                    tasks = prefixed
        if not tasks:
            body = "No tasks found matching the filters."
            if single_task_view:
                body = (
                    f"No task matching taskId='{wanted}'. Copy the entire id "
                    "from the get_tasks listing."
                )
            try:
                from hiveweave.llm.streamer import _build_obligations_snapshot
                snap = await _build_obligations_snapshot(agent_id)
                if snap:
                    body += snap
            except Exception:
                pass
            return ToolResult.ok(body, tasks=[])
        # #9（2026-09-11）：Tip 与**同屏展示**必须自洽。
        #
        # 原先的形态是平台自造矛盾：Tip 写「Do not truncate」，紧接着每行却
        # 同时印 `id=<完整>` 与 `short=<前 8 位>` —— 同一份列表里给模型**两种**
        # 可回填 id，且其中一个（`short=`）不告诉它"这是缩写"。实测后果：模型
        # 抄 short= 去 claim/submit 失败，然后被当成"幻觉"。**这不是纯幻觉，
        # 是平台给的输入自相矛盾。**
        #
        # 现在：**同屏只给一种可回填形态**（完整 id），Tip 宣传 = 实现。
        # 8 位前缀解析**保留**（`resolve_task_id` 的既有能力，且有唯一性回退
        # 与歧义候选报错），只是**不再在同屏主动推销第二种写法**。
        lines = [
            "Tip: copy the entire id= string from this listing into "
            "claim/submit/review/cancel. An 8+ char unique prefix also "
            "resolves, but the full id is always unambiguous.",
            # T4.3: evidence= 字段说明（submitGate 所需凭证 kind 前置可见）
            "evidence= lists the attestation kinds this task's submitGate "
            "requires — attach matching attestation ids at submit_task; "
            "soft policies show none.",
        ]
        # Prefetch verification cases for VERIFY visibility (TEST12 dogfood)
        case_by_verify: dict[str, dict] = {}
        case_by_original: dict[str, dict] = {}
        try:
            from hiveweave.services.task import VerificationCaseService

            for case in await VerificationCaseService().list_cases_for_project(
                project_id, limit=50
            ):
                vid = case.get("verify_task_id")
                oid = case.get("original_task_id")
                if vid:
                    case_by_verify[str(vid)] = case
                if oid:
                    case_by_original[str(oid)] = case
        except Exception as case_err:  # noqa: BLE001
            # 棘轮纪律（2026-09-21）：verification_cases 预取失败要可观测
            #（原来是 `pass` —— 预取为空会让下游把"查不到"当成"没有"）。
            log.debug("verification_cases_prefetch_failed", error=str(case_err))
        # P0-1: prefetch active waivers so agents can SEE who waived a task
        # (waived_by third-party isolation is otherwise invisible — agents
        # guessed wrong in TEST18 and deadlocked approve for hours).
        waiver_by_task: dict[str, dict] = {}
        try:
            from hiveweave.services.attestation import (
                WAIVER_KIND,
                _conn as _attestation_conn,
                attestation_service,
                canonical_task_id,
            )
            import time as _time

            await attestation_service.ensure_schema(project_id)
            # Normalize task ids to the same canonical form `create()` stored
            # (full UUID, dash-stripped) so the IN-match never misses on the
            # dashed form agents/tasks table carry.
            tids: list[str] = []
            for t in tasks:
                tid = str(t.get("id") or "")
                if not tid:
                    continue
                ctid = await canonical_task_id(project_id, tid) or tid
                tids.append(ctid)
            if tids:
                placeholders = ",".join(["?"] * len(tids))
                now_ms = int(_time.time() * 1000)
                # _conn returns a cached LRU connection — do NOT close it
                conn = await _attestation_conn(project_id)
                cur = await conn.execute(
                    "SELECT task_id, agent_id, expires_at "
                    "FROM tool_attestations "
                    "WHERE project_id = ? AND kind = ? "
                    f"AND task_id IN ({placeholders}) "
                    "AND (expires_at IS NULL OR expires_at > ?) "
                    "ORDER BY created_at DESC",
                    [project_id, WAIVER_KIND, *tids, now_ms],
                )
                rows = await cur.fetchall()
                await cur.close()
                for r in rows:
                    stored_tid = str(r["task_id"]) if "task_id" in r.keys() else None
                    if stored_tid and stored_tid not in waiver_by_task:
                        waiver_by_task[stored_tid] = {
                            "waived_by": str(r["agent_id"]) if "agent_id" in r.keys() else None,
                            "waiver_expires_at": r["expires_at"] if "expires_at" in r.keys() else None,
                        }
        except Exception as e:
            log.debug("get_tasks_waiver_prefetch_failed", error=str(e))
        # Map waived_by id -> short_id/name for display
        waver_names: dict[str, str] = {}
        try:
            from hiveweave.services.org import OrgService

            org = OrgService()
            for w in waiver_by_task.values():
                wid = w.get("waived_by")
                if wid and wid not in waver_names:
                    a = await org.get_agent(wid)
                    if a:
                        waver_names[wid] = f"{a.get('name','?')} ({a.get('short_id','?')})"
        except Exception:
            pass

        # code_audit 视角：每任务透出其 assignee 最近一次审计结论（只读）。
        # 与 waiver 预取同模式 —— 一次 IN 查询取最新行，按 agent 分组，无 N+1。
        latest_audit_by_agent: dict[str, str] = {}
        try:
            from hiveweave.services.attestation import (
                _conn as _attestation_conn_audit,
                attestation_service,
                parse_audit_verdict,
            )
            from hiveweave.services.code_audit import CODE_AUDIT_KIND

            await attestation_service.ensure_schema(project_id)
            agent_ids = sorted(
                {
                    str(t.get("assignee_id") or "")
                    for t in tasks
                    if t.get("assignee_id")
                }
            )
            if agent_ids:
                _placeholders = ",".join(["?"] * len(agent_ids))
                _now_ms = int(time.time() * 1000)
                conn = await _attestation_conn_audit(project_id)
                cur = await conn.execute(
                    "SELECT agent_id, command_or_url, exit_code "
                    "FROM tool_attestations "
                    "WHERE project_id = ? AND kind = ? "
                    f"AND agent_id IN ({_placeholders}) "
                    "AND created_at >= ? "
                    "ORDER BY created_at DESC",
                    [project_id, CODE_AUDIT_KIND, *agent_ids, _now_ms - 3600_000],
                )
                rows = await cur.fetchall()
                await cur.close()
                seen: set[str] = set()
                for r in rows:
                    aid = str(r["agent_id"]) if "agent_id" in r.keys() else ""
                    if not aid or aid in seen:
                        continue
                    seen.add(aid)
                    verdict = parse_audit_verdict(dict(r))
                    if verdict:
                        latest_audit_by_agent[aid] = verdict
        except Exception as e:
            log.debug("get_tasks_latest_audit_prefetch_failed", error=str(e))

        # 撞门前透出 VERIFY 串行锁 + attestation 基线状态（claim/review
        # 前置）。slack-clone_01 成本审计根因二：claim 54% 撞门 —— get_tasks
        # 不透锁状态，QA 反复 claim 被挡；review 23% —— attestation 基线过期
        # 只在 review_task 才暴露。此处每行只读透出，_in_flight_verify_task /
        # check_verify_baseline 原样复用（不重写逻辑）。
        _f2_ts = _task_svc.TaskService()
        _f2_holder = None
        try:
            from hiveweave.tools.tasks.verify_spawn import _in_flight_verify_task

            _f2_holder = await _in_flight_verify_task(project_id)
        except Exception:
            _f2_holder = None
        _VERIFY_UNLOCK = (
            "unlocks when that VERIFY reaches closed/cancelled "
            "(not when claimed); no estimated duration"
        )
        _resolve_holder_label: Any = None
        try:
            from hiveweave.tools.tasks.verify_spawn import (
                VERIFY_LOCK_UNLOCK_HINT as _VERIFY_UNLOCK,
                resolve_verify_holder_assignee_label as _resolve_holder_label,
            )
        except Exception:
            pass
        _f2_queued = sorted(
            (
                t
                for t in tasks
                if _f2_ts._is_verify_task(t)
                and t.get("status") == "created"
                and t.get("assignee_id")
            ),
            key=lambda t: ((t.get("created_at") or 0), (t.get("id") or "")),
        )
        _f2_queue_pos = {
            str(t.get("id") or ""): i for i, t in enumerate(_f2_queued)
        }
        for t in tasks:
            tk = str(t.get("id") or "")
            t["verify_in_flight"] = False
            t["verify_in_flight_id"] = None
            t["verify_queue_position"] = None
            t["attestation_baseline_ok"] = None
            if _f2_ts._is_verify_task(t):
                # claim 门按 except_id 自豁免 —— 持有者自己不被挡，其余
                # VERIFY 被当前持有者挡（与 claim.py 同一判定）。
                blocker = None
                if _f2_holder is not None:
                    if str(_f2_holder.get("id")) != tk:
                        blocker = _f2_holder
                    else:
                        try:
                            from hiveweave.tools.tasks.verify_spawn import (
                                _in_flight_verify_task as _ift,
                            )

                            blocker = await _ift(project_id, except_id=tk)
                        except Exception:
                            blocker = None
                t["verify_in_flight"] = blocker is not None
                if blocker:
                    t["verify_in_flight_id"] = str(blocker.get("id") or "")
                t["verify_queue_position"] = _f2_queue_pos.get(tk)
            if t.get("status") == "reviewing":
                try:
                    from hiveweave.services.attestation import check_verify_baseline

                    _baseline_err = await check_verify_baseline(
                        project_id, t, max_behind=5
                    )
                    t["attestation_baseline_ok"] = _baseline_err is None
                except Exception:
                    t["attestation_baseline_ok"] = None
            t["latest_audit_verdict"] = latest_audit_by_agent.get(
                str(t.get("assignee_id") or "")
            )
        _f2_holder_label = "?"
        if _f2_holder is not None:
            _h = _f2_holder
            if _resolve_holder_label is not None:
                try:
                    _f2_holder_label = await _resolve_holder_label(_h)
                except Exception:
                    _f2_holder_label = str(_h.get("assignee_id") or "?")[:12]
            else:
                _f2_holder_label = str(_h.get("assignee_id") or "?")[:12]
            lines.append(
                f"verify_serial_lock: held by {str(_h.get('id') or '')[:8]} "
                f"({_h.get('status')}, "
                f"assignee={_f2_holder_label}) — created "
                f"VERIFY 的 claim 会被挡，{_VERIFY_UNLOCK}"
            )
        for t in tasks:
            tk = str(t.get("id") or "")
            # T4.3: submitGate 所需证据 kind 前置可见（契约写了没人看见 →
            # 3 个 Agent 各踩一遍的修复；软 policy 无要求则不显示）
            from hiveweave.services.attestation import (
                ledger_policy_id,
                policy_required_kinds_label,
            )

            _ev = policy_required_kinds_label(ledger_policy_id(t))
            lines.append(
                f"- [{t.get('status', '?')}] {t.get('title', '?')} "
                f"(id={tk}, "
                f"progress={t.get('progress', 0)}%, "
                f"assignee={t.get('assignee_id') or 'unassigned'}, "
                f"workspaceMode={t.get('workspace_mode', 'isolated')})"
                + (f" evidence={_ev}" if _ev else "")
            )
            if wanted and t.get("workspace_mode", "isolated") != "isolated":
                from hiveweave.services.tasks.workspace_policy import describe_workspace

                lines.append(describe_workspace(t["workspace_mode"], tk))
            if wanted and t.get("assignee_id") == agent_id and t.get("status") in ("claimed", "running"):
                from hiveweave.services.tasks.acceptance_rules import encode
                from hiveweave.services.tasks.workspace_handoff import incoming_handoffs

                if calls := await incoming_handoffs(project_id, tk, agent_id):
                    t["workspaceHandoffs"] = calls
                    lines.append("上游已授权文件，逐项调用 workspace_file " + encode(calls))
            if t.get("acceptance_rules"):
                from hiveweave.services.tasks.acceptance_rules import describe, encode
                lines.append(describe(t["acceptance_rules"], tk, full=bool(wanted)))
                if wanted and t.get("acceptance_result"):
                    lines.append("最近验收结果 " + encode(t["acceptance_result"]))
            if t.get("verify_in_flight"):
                _blk = str(t.get("verify_in_flight_id") or "")[:8]
                lines.append(
                    f"    verify_lock: blocked by in-flight VERIFY "
                    f"({_blk}, assignee={_f2_holder_label}) — claim waits "
                    f"until MAIN frees (unlocks when that VERIFY reaches "
                    f"closed/cancelled, not when claimed)"
                )
            _qp = t.get("verify_queue_position")
            if _qp is not None:
                lines.append(
                    "    verify_queue_position: "
                    + (
                        "0 — next in line"
                        if _qp == 0
                        else f"{_qp} ({_qp} VERIFY ahead)"
                    )
                )
            if t.get("attestation_baseline_ok") is True:
                lines.append("    attestation_baseline: ok")
            elif t.get("attestation_baseline_ok") is False:
                lines.append(
                    "    attestation_baseline: STALE — 需在 MAIN 当前 tip "
                    "重跑测试后再 approve"
                )
            _av = t.get("latest_audit_verdict")
            if _av:
                lines.append(f"    latest_audit_verdict: {_av}")
            # waiver_by_task is keyed by the canonical (dash-stripped) form that
            # `create_waiver` stored — look up with the same canonical key so the
            # dotted task id never misses (P0-1 waiver visibility regression).
            wv = waiver_by_task.get(
                (await canonical_task_id(project_id, tk)) or tk
            )
            if wv:
                wname = waver_names.get(
                    str(wv.get("waived_by")), str(wv.get("waived_by") or "?")[:8]
                )
                lines.append(
                    f"    waiver: waived_by={wname} "
                    f"expires_at={wv.get('waiver_expires_at')} "
                    f"(waived_by CANNOT approve; rework clears waiver)"
                )
            case = case_by_verify.get(tk) or case_by_original.get(tk)  # type: ignore[assignment]
            if case:
                # TEST_DSH_64 #7①：截断必须显式标记 + 指路（单任务视图不截）。
                notes_full = (case.get("review_notes") or "").replace("\n", " ")
                notes = (
                    notes_full if single_task_view
                    else clip_with_pointer(
                        notes_full, 120, _FULL_VIEW_POINTER.format(id=tk)
                    )
                )
                lines.append(
                    f"    verification_case: status={case.get('status')}, "
                    f"merge={str(case.get('merge_commit_hash') or '')[:12] or '—'}, "
                    f"notes={notes or '—'}"
                )
            ev = t.get("evidence") or {}
            if isinstance(ev, str):
                try:
                    ev = json.loads(ev)
                except Exception:
                    ev = {}
            # TEST_DSH_32 P2（反馈通路）：review feedback 一等可达——
            # 返工后 assignee 靠本字段自助取全文，不再人肉找 reviewer 复述。
            rf = ev.get("review_feedback") if isinstance(ev, dict) else None
            if rf:
                # 全文放结构化字段；listing 行内截 400 防长反馈撑爆列表
                #（审计 P3-7），截断显式标记 + get_tasks(taskId=…) 指路
                #（TEST_DSH_64 #7①：单任务视图给全文）。
                t["review_feedback"] = rf
                reviewed_by = ev.get("reviewed_by") or "?"
                shown_rf = (
                    str(rf) if single_task_view
                    else clip_with_pointer(
                        str(rf), 400, _FULL_VIEW_POINTER.format(id=tk)
                    )
                )
                lines.append(
                    f"    review_feedback (from {str(reviewed_by)[:12]}): "
                    f"{shown_rf}"
                )
            if isinstance(ev, dict) and ev.get("verification_case") and not case:
                vc = ev["verification_case"]
                if isinstance(vc, dict):
                    vc_notes_full = str(vc.get("review_notes") or "")
                    vc_notes = (
                        vc_notes_full if single_task_view
                        else clip_with_pointer(
                            vc_notes_full, 80, _FULL_VIEW_POINTER.format(id=tk)
                        )
                    )
                    lines.append(
                        f"    verification_case(evidence): "
                        f"status={vc.get('status')}, "
                        f"notes={vc_notes}"
                    )
        # Informational (TEST11 #7): creator tracking of running work —
        # not an obligation, just a Lead visibility partition.
        tracking = [
            t for t in tasks
            if t.get("creator_id") == agent_id
            and t.get("status") == "running"
            and t.get("assignee_id") != agent_id
        ]
        if tracking and not params.assignee_id:
            lines.append(
                "\n[tracking] Created by you, currently running "
                "(informational — not your review obligation):"
            )
            for t in tracking[:10]:
                tid = str(t.get("id") or "")
                lines.append(
                    f"  · {t.get('title', '?')[:40]} "
                    f"(id={tid}, "
                    f"assignee={str(t.get('assignee_id') or '?')[:12]}, "
                    f"progress={t.get('progress', 0)}%)"
                )
        body = f"Tasks ({len(tasks)}):\n" + "\n".join(lines)
        try:
            from hiveweave.llm.streamer import _build_obligations_snapshot
            snap = await _build_obligations_snapshot(agent_id)
            if snap:
                body += snap
        except Exception:
            pass
        return ToolResult.ok(body, tasks=tasks)
    except Exception as e:
        return ToolResult.err(f"Failed to list tasks: {e}")


def _expose_task_id_to_gate() -> None:
    """把 ``GetTasksParams.taskId`` 同步进 executor 的手写门禁 schema。

    ``TOOL_PARAM_SCHEMAS["get_tasks"]`` 是 executor.py 里的**手写** schema
    （本组所有权禁改 executor.py），但别名棘轮
    （``test_no_new_unreachable_aliases_ratchet``）要求 pydantic 声明与
    门禁两侧同步，否则模型照 clip 截断指针调 ``get_tasks(taskId=…)``
    会被 Unknown parameters 拒——单任务全文视图就永远兑现不了。
    executor 在 tools 包 ``__init__`` 里先于本模块导入（:23 vs :48），
    延迟导入无环；失败静默（棘轮测试会兜底报警）。
    """
    try:
        from hiveweave.tools.executor import TOOL_PARAM_SCHEMAS

        schema = TOOL_PARAM_SCHEMAS.get("get_tasks")
        if not schema:
            return
        props = schema.setdefault("properties", {})
        if "taskId" not in props:
            props["taskId"] = {
                "type": "string",
                "aliases": ["task_id"],
                "description": (
                    "Single-task view: full task id (or unique 8+ char "
                    "prefix). Long fields such as review_feedback return "
                    "untruncated — use it to read the full text behind a "
                    "'truncated' pointer in the listing."
                ),
            }
    except Exception:
        pass


def _expose_updated_since_to_gate() -> None:
    """把 ``GetTasksParams.updated_since`` 同步进 executor 的手写门禁 schema。

    与 :func:`_expose_task_id_to_gate` 同模式（本组所有权禁改 executor.py）：
    pydantic 声明了但 ``TOOL_PARAM_SCHEMAS`` 没有 ⇒ ``_canonical_for_arg``
    第 3 步归一不到 schema 正名 ⇒ 模型传 ``updatedSince`` 会被判 Unknown。
    棘轮（test_no_new_unreachable_aliases_ratchet）会在漏同步时报警。
    """
    try:
        from hiveweave.tools.executor import TOOL_PARAM_SCHEMAS

        schema = TOOL_PARAM_SCHEMAS.get("get_tasks")
        if not schema:
            return
        props = schema.setdefault("properties", {})
        if "updatedSince" not in props:
            props["updatedSince"] = {
                "type": "integer",
                "aliases": ["updated_since"],
                "description": (
                    "Incremental cursor (epoch ms) from the previous call's "
                    "updatedSinceCursor. Returns only tasks changed after it "
                    "plus a compact transition digest."
                ),
            }
    except Exception as e:
        # 棘轮纪律：不做裸 except —— schema 同步失败有棘轮测试兜底报警
        # （test_no_new_unreachable_aliases_ratchet），此处只留痕。
        log.debug("updatedSince_gate_schema_sync_failed", error=str(e))


_expose_task_id_to_gate()
_expose_updated_since_to_gate()
