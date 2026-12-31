"""Task CRUD, lookup, and row helpers."""
from __future__ import annotations

import json
import time
import uuid
from typing import TYPE_CHECKING, Any

import structlog

from .db import (
    _ensure_schema,
    _execute,
    _execute_tx,
    _query,
    build_task_event_insert,
    publish_task_event,
)
from .policy import resolve_task_policy

log = structlog.get_logger(__name__)

# 平台保留 tag：仅系统 spawn（verify_spawn.py）可打。agent/user 提交时剥离，
# 防止普通任务被误判为 VERIFY 系统任务（TEST19 教训：tags=verify 污染
# 触发 review 隔离门 / 强制 main / sibling 清扫等 14+ 处特殊逻辑）。
_PLATFORM_RESERVED_TAGS = frozenset({"verify", "mandatory", "post-merge"})


def _strip_platform_reserved_tags(
    tags: list[str] | None, *, source: str, title: str = ""
) -> list[str] | None:
    """Strip reserved tags for non-system writers. Returns cleaned list or None."""
    if source == "system" or not tags:
        return tags
    stripped: list[str] = []
    clean: list[str] = []
    for t in tags:
        if str(t).strip().lower() in _PLATFORM_RESERVED_TAGS:
            stripped.append(t)
        else:
            clean.append(t)
    if stripped:
        log.warning(
            "reserved_tag_stripped",
            task_title=(title or "")[:60],
            stripped=stripped,
            source=source,
        )
    return clean if clean else None


# ⚠ 2026-09-14（#11）：**这里原先有一道「伪造 VERIFY 标题」拒绝门，已删除。**
# 它存在的唯一理由是「标题前缀 = VERIFY 判据」—— agent 起个 `VERIFY: xxx`
# 的标题就能拿到 VERIFY 的隔离门 / MAIN 证据闸 / 串行锁（提权）。
# 判据改成 `kind` 之后：
#   · `kind` **不是工具参数**，agent 侧传不进来（结构性防护，见 create_task
#     docstring）⇒ 原来的提权路径**结构上不存在**了；
#   · 标题退化为**纯展示** ⇒ 起个像 VERIFY 的标题什么都不影响（验收②）。
# ⇒ 那道门挡的是一个无害动作，而且会**阻止验收②要求的场景被建出来**（普通任务
# 加 `VERIFY:` 前缀必须能存在）。删。
# ⚠ 真正的授权门不是它，而是 `milestone_verify` 路径上的**调用方身份校验**
# （`family in ("ceo","coordinator")`，见 tools/tasks/create.py / dispatch.py）。
# 删掉的只是「按标题拒绝」，不是「按身份拒绝」。

class CrudMixin:
    """create / get / list / resolve / update / dedup helpers."""

    if TYPE_CHECKING:
        _is_verify_task: Any
        emit_task_event: Any
        ensure_assignee_claimed: Any
        unblock_task: Any
        _transition: Any

    # 列顺序与 tasks 表一致（含 due_at / wait_kind / wake_at / policy_id / reviewer_id）
    _COLUMNS = (
        "id, project_id, title, description, assignee_id, creator_id, "
        "status, priority, progress, tags, parent_task_id, depends_on, "
        "acceptance_criteria, evidence, expected_modules, blocked_reason, source, "
        "retry_count, created_at, claimed_at, submitted_at, closed_at, updated_at, "
        "is_archived, due_at, wait_kind, wake_at, policy_id, reviewer_id, "
        "contract_json, implementer_id, implementer_worktree, owner_parked, kind, "
        "acceptance_rules, acceptance_result, workspace_mode, workspace_revision"
    )

    async def create_task(self, project_id: str, title: str, description: str,
                          creator_id: str, assignee_id: str | None = None,
                          priority: int = 2, due_at: int | None = None,
                          acceptance_criteria: list | None = None,
                          parent_task_id: str | None = None,
                          depends_on: list[str] | None = None,
                          expected_modules: list[str] | None = None,
                          tags: list[str] | None = None,
                          source: str = "agent",
                          dedup_policy: str = "reuse",
                          evidence: dict | None = None,
                          contract_json: dict | None = None,
                          policy_id: str | None = None,
                          kind: str | None = None,
                          acceptance_rules: dict | None = None,
                          workspace_mode: str | None = None) -> str:
        """Create a task. JSON-serializes list/dict fields. Returns task_id.

        ``kind``：任务**种类**（闭合枚举，非成员 ⇒ None）。普通任务留 None；
        **系统 spawn 的 VERIFY 任务必须显式传 ``kind="verify"``**
        （见 ``services/tasks/verify.py::VERIFY_KIND``）。它是 VERIFY 判定的
        **唯一权威来源**（#11：取代了原先按**任务标题**判的文本判据）。

        ⚠ **agent 侧不得可传**：`kind` 不是工具参数，只能由平台内部路径写。
        否则缺口就从「改标题」变成「传 kind」—— 验收问句「能否写一个绕过它的
        调用方？」必须答"不能"。

        Assign = claim: if ``assignee_id`` is set and the task is not VERIFY,
        insert as ``claimed`` (with ``claimed_at``). Unassigned drafts and
        VERIFY children stay ``created`` until claimed / post-merge nudge.

        When ``contract_json`` is set the task is a slice: validated, given an
        initial ``slice_status`` (draft|ready), and subject to ready / pre-run
        gates on start/submit.

        ``dedup_policy``（**P1-7 ②，2026-09-21**）：查重门**下沉到本方法**（唯一写口）。
        此前门只在工具层（`tools/tasks/create.py` / `dispatch.py`），三条旁路
        —— HTTP `POST /tasks`（`api/tasks.py:199`）、`services/dispatch.py:312`、
        `tools/misc_tools.py:338` —— **都能绕过**（该文件查重函数 grep = 0）。
        取值：``reuse``（默认：命中相似 open 任务 ⇒ **返回既有 id**，不新建 ——
        与工具层回执里已有的「请复用 dispatch_task(...)」同向，属「复用而非拦截」）·
        ``warn``（命中只告警、照常新建）· ``allow``（完全跳过检查）。

        **豁免**：`source != "agent"`（平台内部 spawn）**或** 显式 `kind`
        （VERIFY 等系统种类）—— 两条都是**状态判据**（不是标题文案），且平台
        内部 spawn 路径本来就传 `source="system"`（`verify_spawn.py:499` /
        `misc_tools.py:346`）。不加豁免会把 VERIFY 自动建单挡掉。
        """
        await _ensure_schema(project_id)
        from .acceptance_profiles import compose, defaults
        from .acceptance_rules import digest, encode
        from .workspace_policy import resolve_for_order

        effective_mode = await resolve_for_order(project_id, creator_id, workspace_mode, source, kind)
        # Strip platform-only tags before resolving the effective submit policy.
        tags = _strip_platform_reserved_tags(tags, source=source, title=title)
        policy_id = (policy_id or "").strip() or resolve_task_policy(title, tags, description)
        from hiveweave.services.attestation import POLICY_REQUIRED_KINDS
        if policy_id not in POLICY_REQUIRED_KINDS:
            raise ValueError(f"unknown policy_id {policy_id!r}")
        layers = await defaults(project_id, creator_id, policy_id)
        inherited = [layer["rules"] for layer in layers]
        acceptance_rules = compose([*inherited, *([acceptance_rules] if acceptance_rules is not None else [])])
        rules_blob = encode(acceptance_rules) if acceptance_rules else None
        # P1-7 ②：唯一写口上的查重门（旁路也走这里）。
        if dedup_policy != "allow" and source == "agent" and kind is None:
            try:
                existing = await self.find_similar_open_task(
                    project_id, title, assignee_id, include_unassigned=True
                )
            except Exception as e:  # noqa: BLE001
                # ⚠ 查重是**建议性**门，不是安全不变量 ⇒ **查不动时不阻断创建**：
                # 它内部要 `_ensure_schema` + 解析 workspace，未注册 workspace 的场景
                #（如 `test_audit_secondpass_regression::test_create_task_normalizes_depends_on`）
                # 以前能建任务，加了门之后不能 ⇒ 那是把建议性门当成了硬前置。
                # 失败留一条 debug（不静默：可观测，但不改变创建语义）。
                log.debug(
                    "task_dedup_lookup_failed",
                    project_id=project_id,
                    error=str(e),
                )
                existing = None
            if existing is not None:
                existing_id = str(existing.get("id") or "")
                if dedup_policy == "reuse" and existing_id:
                    if rules_blob is not None or workspace_mode is not None:
                        prior = await self.get_task(project_id, existing_id)
                        if workspace_mode is not None and (prior or {}).get("workspace_mode") != effective_mode:
                            raise ValueError("Similar task has a different frozen workspaceMode. "
                                             "Use a distinct task or reuse its original mode.")
                        if rules_blob is not None and (prior or {}).get("acceptance_rules") != acceptance_rules:
                            raise ValueError("Similar task has different frozen acceptanceRules. "
                                             "Use a distinct task or reuse its original rules.")
                    log.warning(
                        "task_create_reused_similar_open",
                        project_id=project_id,
                        existing_task_id=existing_id,
                        title=(title or "")[:60],
                    )
                    return existing_id
                log.warning(
                    "task_create_duplicate_title",
                    project_id=project_id,
                    existing_task_id=existing_id,
                    title=(title or "")[:60],
                )
        now_ms = int(time.time() * 1000)
        task_id = str(uuid.uuid4())

        # `kind` 是闭合枚举：非成员**拒绝**（不写进库、更不许静默当普通任务）。
        # 「未知」在读取侧一律 None（不猜，见 task_kind），但**写入侧**必须
        # fail loud —— 否则一个拼错的 kind 会静默退化成普通任务，而"它本该是
        # VERIFY"这件事永远不会有人知道。
        if kind is not None:
            from hiveweave.services.tasks.verify import task_kind as _norm_kind

            if _norm_kind({"kind": kind}) is None:
                raise ValueError(
                    f"unknown task kind {kind!r}: 必须是闭合枚举成员或 None"
                    "（见 services/tasks/verify.py::VERIFY_KIND）"
                )
            kind = _norm_kind({"kind": kind})

        # Normalize parent_task_id: agents may pass 8-char prefixes; always
        # store the full UUID so downstream queries (siblings, umbrella) match.
        if parent_task_id:
            resolved_parent = await self.resolve_task_id(project_id, parent_task_id)
            if resolved_parent:
                parent_task_id = resolved_parent

        # P0-4: normalize depends_on the same way. obligation.py uses exact
        # membership (`fulfilled_task_id not in deps` / `WHERE id IN (...)`),
        # so a short prefix stored verbatim would never match the full UUID
        # fulfilled_task_id → blocked tasks never unblock. resolve each entry;
        # unresolvable refs keep their raw value (fail-open, matches
        # canonical_task_id semantics).
        if depends_on:
            _resolved_deps: list[str] = []
            for dep in depends_on:
                dep = str(dep or "").strip()
                if not dep:
                    continue
                _r = await self.resolve_task_id(project_id, dep)
                _resolved_deps.append(_r or dep)
            depends_on = _resolved_deps

        wait_kind: str | None = None
        blocked_reason: str | None = None
        # ⚠ `kind` **必须**在这个"函数内视图"里（#11 遗留缺口，2026-09-14 实测）：
        # 判定函数 `_is_verify_task` 读的是 dict 的 `kind`，而下面两处 draft 一度
        # 只带 title/tags ⇒ 即便 INSERT 把 kind 写进了库，**本函数内部的每个决策
        # 看到的仍是"没有 kind"** ⇒ 一律按普通任务处理：
        #   · assign-as-claim：VERIFY 被插成 `claimed`（绕过 claim 路径 ⇒ 串行锁
        #     在创建口就被跳过）；
        #   · depends_on 自动阻塞：VERIFY 被错误地自动 block。
        # 这是"字段加了、但调用链里的**中间视图**没加"的典型：单测绿（读库往返
        # 正常）、生产里行为不对。守卫：tests/test_verify_serialization_lock.py。
        draft_for_verify = {"title": title, "tags": tags or [], "kind": kind}
        auto_block_deps = bool(depends_on) and not self._is_verify_task(
            draft_for_verify
        )
        if auto_block_deps:
            unmet: list[str] = []
            _done = frozenset({"approved", "closed"})
            for dep_id in depends_on or []:
                dep_row = await self.get_task(project_id, dep_id)
                st = (dep_row or {}).get("status")
                if st not in _done:
                    unmet.append(dep_id)
            if unmet:
                wait_kind = "dependency"
                blocked_reason = (
                    f"Waiting on {len(unmet)} dependenc"
                    f"{'y' if len(unmet) == 1 else 'ies'}"
                )

        contract_blob = None
        if contract_json is not None:
            from hiveweave.services.task_contract import (
                ensure_slice_status,
                parse_contract,
                validate_contract,
                compute_initial_slice_status,
                check_ready_gate,
            )

            parsed = parse_contract(contract_json)
            if parsed is None:
                raise ValueError("contract_json must be a non-empty object")
            verr = validate_contract(parsed)
            if verr:
                raise ValueError(verr)
            if effective_mode != "isolated" and (
                parsed.get("deps") or (isinstance(contract_json, dict) and contract_json.get("deps")) or any(
                    clause.get("type") == "service_smoke" for clause in parsed.get("acceptance") or []
                )
            ):
                raise ValueError("Dependency installation and service_smoke require workspaceMode=isolated.")

            async def _lookup_tid(tid: str):
                return await self.get_task(project_id, tid)

            async def _lookup_sid(sid: str):
                return await self.find_task_by_slice_id(project_id, sid)

            # Probe upstream for initial status (ignore gate error — just classify)
            probe_task = {
                "contract_json": parsed,
                "depends_on": depends_on or [],
            }
            ready_err = await check_ready_gate(
                project_id,
                probe_task,
                lookup_by_slice_id=_lookup_sid,
                lookup_by_task_id=_lookup_tid,
            )
            initial = compute_initial_slice_status(
                parsed, upstream_all_verified=(ready_err is None)
            )
            parsed = ensure_slice_status(parsed, initial)
            contract_blob = json.dumps(parsed, ensure_ascii=False)

        # Assign = claim (VERIFY stays created until post-merge / stale nudge)
        draft = {
            "title": title,
            "tags": tags or [],
            "kind": kind,   # 同上：判定读这个键，缺了就把 VERIFY 当普通任务
        }
        assign_is_claim = (
            bool(assignee_id)
            and not self._is_verify_task(draft)
            and wait_kind != "dependency"
        )
        status = "blocked" if wait_kind == "dependency" else (
            "claimed" if assign_is_claim else "created"
        )
        claimed_at = now_ms if assign_is_claim else None
        event_type = "task.claimed" if assign_is_claim else "task.created"
        payload = json.dumps({
            "title": title[:200],
            "creator_id": creator_id,
            "assignee_id": assignee_id,
            "priority": priority,
            "workspace_mode": effective_mode,
            **({"acceptanceDefaults": inherited, "ruleDigest": digest(acceptance_rules)}
               if acceptance_rules else {}),
        })
        (event_sql, event_params), event_ts, _event_id = build_task_event_insert(
            project_id, task_id, event_type, None, status,
            actor_id=creator_id, payload=payload, now_ms=now_ms,
        )
        await _execute_tx(project_id, [
            ("INSERT INTO tasks (id, project_id, title, description, assignee_id, "
            "creator_id, status, priority, progress, tags, parent_task_id, depends_on, "
            "acceptance_criteria, evidence, expected_modules, blocked_reason, source, "
            "retry_count, created_at, claimed_at, submitted_at, closed_at, updated_at, "
            "is_archived, due_at, wait_kind, policy_id, contract_json, kind, acceptance_rules, workspace_mode) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?, ?, "
            "0, ?, ?, NULL, NULL, ?, 0, ?, ?, ?, ?, ?, ?, ?)",
            [task_id, project_id, title, description, assignee_id, creator_id,
             status, priority, json.dumps(tags) if tags else None, parent_task_id,
             json.dumps(depends_on) if depends_on else None,
             json.dumps(acceptance_criteria) if acceptance_criteria else None,
             json.dumps(evidence) if evidence else None,
             json.dumps(expected_modules) if expected_modules else None,
             blocked_reason, source, now_ms, claimed_at, now_ms, due_at,
             wait_kind, policy_id, contract_blob, kind, rules_blob, effective_mode]),
            (event_sql, event_params),
        ])
        await publish_task_event(project_id, task_id, event_type, status, event_ts)
        log.info("task_created", task_id=task_id, title=title[:60],
                 creator_id=creator_id, assignee_id=assignee_id,
                 status=status, policy_id=policy_id,
                 has_contract=bool(contract_blob))
        if assign_is_claim:
            await self.emit_task_event(
                project_id,
                task_id,
                "claimed",
                agent_id=assignee_id,
                summary=f"[claimed] task {task_id[:8]} on assign",
            )
        return task_id

    _DEP_DONE = frozenset({"approved", "closed"})

    @staticmethod
    def _depends_on_list(raw: Any) -> list[str]:
        if not raw:
            return []
        if isinstance(raw, str):
            try:
                raw = json.loads(raw)
            except Exception:
                return []
        if not isinstance(raw, list):
            return []
        return [str(x).strip() for x in raw if str(x).strip()]

    async def unmet_depends_on(
        self, project_id: str, depends_on: list[str] | None
    ) -> list[str]:
        """Return dependency ids that are not approved/closed."""
        unmet: list[str] = []
        for dep_id in depends_on or []:
            dep = str(dep_id or "").strip()
            if not dep:
                continue
            dep_row = await self.get_task(project_id, dep)
            if (dep_row or {}).get("status") not in self._DEP_DONE:
                unmet.append(dep)
        return unmet

    async def apply_depends_on(
        self, project_id: str, task_id: str, depends_on: list[str]
    ) -> bool:
        """Persist depends_on. Auto-block created/claimed if unmet (non-VERIFY).

        Returns True when the row is blocked after this call.
        """
        from .lifecycle import SELF_DEPENDENCY_BLOCK_ERROR, _same_task_id

        task_id = await self.require_task_id(project_id, task_id)
        row = await self.get_task(project_id, task_id)
        if not row:
            raise ValueError(f"Task not found: {task_id}")
        resolved: list[str] = []
        for dep in depends_on:
            dep = str(dep or "").strip()
            if not dep:
                continue
            found = await self.resolve_task_id(project_id, dep)
            resolved.append(found or dep)
        if any(_same_task_id(d, task_id) for d in resolved):
            raise ValueError(SELF_DEPENDENCY_BLOCK_ERROR)
        now_ms = int(time.time() * 1000)
        await _execute(
            project_id,
            "UPDATE tasks SET depends_on = ?, updated_at = ? WHERE id = ?",
            [json.dumps(resolved) if resolved else None, now_ms, task_id],
        )
        if self._is_verify_task(row):
            return (row.get("status") or "") == "blocked"
        unmet = await self.unmet_depends_on(project_id, resolved)
        if not unmet:
            return (row.get("status") or "") == "blocked"
        st = (row.get("status") or "").lower()
        if st in (
            "running", "submitted", "reviewing", "approved", "verifying", "rework"
        ):
            raise ValueError(
                f"dependsOn cannot park a {st} task; queue the draft before start"
            )
        reason = (
            f"Waiting on {len(unmet)} dependenc"
            f"{'y' if len(unmet) == 1 else 'ies'}"
        )
        if st != "blocked":
            await self._transition(project_id, task_id, "blocked")
        try:
            await _execute(
                project_id,
                "UPDATE tasks SET blocked_reason = ?, wait_kind = ?, "
                "claimed_at = NULL, updated_at = ? WHERE id = ?",
                [reason, "dependency", now_ms, task_id],
            )
        except Exception as e:
            log.warning("apply_depends_on_wait_meta_failed", task_id=task_id, error=str(e))
        return True

    async def remove_dependency_edge(
        self, project_id: str, task_id: str, dep_ref: str, *,
        removed_by: str | None = None,
    ) -> dict:
        """摘除一条 depends_on 边（批26 修复3：死依赖/循环依赖的平台账）。

        病灶（d89 三条取消单）：依赖边建错（循环 / 死依赖）后平台不支持
        摘除，只能整单 cancel 重铸。本入口做**最小摘边**：

        - **幂等**：边不存在（或任务本无依赖）⇒ ``removed=False`` 原样
          返回，不报错、不改动、不触发状态机；
        - **重算 blocked**：摘除后任务仍 blocked 且 ``wait_kind ∈
          ('', 'dependency')`` 且剩余依赖全部满足（或已为空）⇒ 自动
          unblock（对齐 ``reconcile_blocked_tasks`` 的 deps_met 语义；
          timer / user / external 等待另有关口，摘边**不**提前放行）；
        - **不校验循环**：摘边只会减少边，不引入新依赖（建边侧
          ``apply_depends_on`` / ``block_task`` 已有自依赖/校验门）。

        Returns ``{removed, idempotent, unblocked, depends_on, status}``。
        未知任务/未知 dep ref 语义：任务不存在抛 ValueError；dep ref 解析
        不到真实任务按原样匹配（幂等摘不存在的边 = no-op）。
        """
        from .lifecycle import _same_task_id

        task_id = await self.require_task_id(project_id, task_id)
        row = await self.get_task(project_id, task_id)
        if not row:
            raise ValueError(f"Task not found: {task_id}")
        deps = self._depends_on_list(row.get("depends_on"))
        dep_id = (
            await self.resolve_task_id(project_id, str(dep_ref or "").strip())
            or str(dep_ref or "").strip()
        )
        remaining = [d for d in deps if not _same_task_id(d, dep_id)]
        if len(remaining) == len(deps):
            # 幂等：边不存在 ⇒ no-op 成功（不写行、不触发状态机）
            return {
                "removed": False,
                "idempotent": True,
                "unblocked": False,
                "depends_on": deps,
                "status": row.get("status"),
            }
        now_ms = int(time.time() * 1000)
        await _execute(
            project_id,
            "UPDATE tasks SET depends_on = ?, updated_at = ? WHERE id = ?",
            [json.dumps(remaining) if remaining else None, now_ms, task_id],
        )
        try:
            await self.emit_task_event(
                project_id,
                task_id,
                "dependency_removed",
                agent_id=removed_by,
                summary=(
                    f"[dependency_removed] edge → {str(dep_ref)[:12]} removed"
                    f" from task {task_id[:8]} (remaining={len(remaining)})"
                ),
            )
        except Exception as e:
            log.warning(
                "remove_dependency_event_failed", task_id=task_id, error=str(e)
            )
        unblocked = False
        st = (row.get("status") or "").lower()
        wk = (row.get("wait_kind") or "").lower()
        if st == "blocked" and wk in ("", "dependency"):
            unmet = await self.unmet_depends_on(project_id, remaining)
            if not unmet:
                try:
                    await self.unblock_task(project_id, task_id)
                    unblocked = True
                except Exception as e:  # noqa: BLE001 — VERIFY 串行占用等
                    # 保持 blocked，回执层如实透出（不静默假装解锁）
                    log.warning(
                        "remove_dependency_unblock_failed",
                        task_id=task_id,
                        error=str(e),
                    )
        after = await self.get_task(project_id, task_id)
        return {
            "removed": True,
            "idempotent": False,
            "unblocked": unblocked,
            "depends_on": remaining,
            "status": (after or {}).get("status") or row.get("status"),
        }

    async def find_task_by_slice_id(
        self, project_id: str, slice_id: str
    ) -> dict | None:
        """Find a non-archived task whose contract_json.id/slice_id matches."""
        await _ensure_schema(project_id)
        sid = (slice_id or "").strip()
        if not sid:
            return None
        rows = await _query(
            project_id,
            f"SELECT {self._COLUMNS} FROM tasks WHERE is_archived = 0 "
            "AND contract_json IS NOT NULL",
        )
        for r in rows:
            d = self._row(r)
            from hiveweave.services.task_contract import (
                parse_contract,
                slice_id_of,
            )

            c = parse_contract(d.get("contract_json"))
            if c and slice_id_of(c) == sid:
                return d
        return None

    async def _persist_contract_json(
        self, project_id: str, task_id: str, contract: dict
    ) -> None:
        now_ms = int(time.time() * 1000)
        await _execute(
            project_id,
            "UPDATE tasks SET contract_json = ?, updated_at = ? WHERE id = ?",
            [json.dumps(contract, ensure_ascii=False), now_ms, task_id],
        )

    async def resolve_task_id(self, project_id: str, ref: str) -> str | None:
        """Resolve a task reference to a full UUID.

        **契约（#9，2026-09-11 显式化）**——解析侧接受两种形态，且只有两种：

        1. **完整 id**（权威形态，展示侧只推销这一种）；
        2. **≥8 字符的前缀**（UI/回执里的缩写），要求**唯一**命中；
           多义时返回 ``None``（由 ``require_task_id`` 抛出带候选列表的
           可行动错误），**不做任意挑一个**。

        ⚠️ <8 字符一律不解析（`len(raw) >= 8` 门槛）：前缀太短时碰撞概率显著
        上升，"唯一命中"不再能证明是同一个任务 —— 宁可让调用方补全 id，
        不可给一个可能是错的解。这条门槛与展示侧（`query.py` / `poll.py`）
        的 `shortId=` 长度**必须一致**，否则又会出现"平台给的能填、解析器不认"。

        Returns None if not found / ambiguous.
        """
        await _ensure_schema(project_id)
        raw = (ref or "").strip()
        if not raw:
            return None
        # Exact id
        rows = await _query(
            project_id, "SELECT id FROM tasks WHERE id = ? LIMIT 1", [raw]
        )
        if rows:
            return rows[0]["id"] if isinstance(rows[0], dict) else rows[0][0]
        # 8+ char prefix (UUID without dashes or first segment)
        prefix = raw.lower().replace("-", "")
        if len(raw) >= 8:
            # Match id starting with raw (case-insensitive) or dashed form
            all_rows = await _query(
                project_id,
                "SELECT id FROM tasks WHERE lower(id) LIKE ? OR replace(lower(id), '-', '') LIKE ?",
                [f"{raw.lower()}%", f"{prefix}%"],
            )
            ids = [
                (r["id"] if isinstance(r, dict) else r[0]) for r in all_rows
            ]
            # Prefer non-archived if multiple
            if len(ids) == 1:
                return ids[0]
            if len(ids) > 1:
                open_rows = await _query(
                    project_id,
                    "SELECT id FROM tasks WHERE is_archived = 0 AND ("
                    "lower(id) LIKE ? OR replace(lower(id), '-', '') LIKE ?)",
                    [f"{raw.lower()}%", f"{prefix}%"],
                )
                open_ids = [
                    (r["id"] if isinstance(r, dict) else r[0]) for r in open_rows
                ]
                if len(open_ids) == 1:
                    return open_ids[0]
                return None  # ambiguous
        return None

    async def require_task_id(self, project_id: str, ref: str) -> str:
        """Resolve task ref or raise ValueError with candidates when ambiguous.

        claim/submit/review/cancel/update must call this — agents often pass
        the 8-char prefix shown in get_tasks lists.
        """
        raw = (ref or "").strip()
        if not raw:
            raise ValueError("Task id is required")
        resolved = await self.resolve_task_id(project_id, raw)
        if resolved:
            return resolved
        # Distinguish ambiguous vs missing for actionable errors
        if len(raw) >= 8:
            prefix = raw.lower().replace("-", "")
            all_rows = await _query(
                project_id,
                "SELECT id, title, status FROM tasks WHERE "
                "lower(id) LIKE ? OR replace(lower(id), '-', '') LIKE ? "
                "LIMIT 8",
                [f"{raw.lower()}%", f"{prefix}%"],
            )
            if len(all_rows) > 1:
                bits = []
                for r in all_rows[:5]:
                    tid = r["id"] if isinstance(r, dict) else r[0]
                    title = (
                        (r["title"] if isinstance(r, dict) else "") or ""
                    )[:30]
                    bits.append(f"{tid[:8]}:{title}")
                raise ValueError(
                    f"Ambiguous task id prefix '{raw}' — matches "
                    f"{len(all_rows)} tasks [{', '.join(bits)}]. "
                    f"Pass the full UUID from get_tasks."
                )
        raise ValueError(
            f"Task not found: {raw}. Copy the full id=… from get_tasks "
            f"(8-char prefixes work only when unique)."
        )

    async def get_task(self, project_id: str, task_id: str) -> dict | None:
        """Get a single task by id (full UUID or short prefix). Returns all fields or None."""
        await _ensure_schema(project_id)
        resolved = await self.resolve_task_id(project_id, task_id)
        if not resolved:
            return None
        rows = await _query(project_id,
            f"SELECT {self._COLUMNS} FROM tasks WHERE id = ?", [resolved])
        return self._row(rows[0]) if rows else None

    async def list_tasks(self, project_id: str, status: str | None = None,
                         assignee_id: str | None = None,
                         *, include_archived: bool = False) -> list[dict]:
        """List tasks with optional filters. Excludes archived unless include_archived=True. ORDER BY created_at DESC."""
        await _ensure_schema(project_id)
        sql = f"SELECT {self._COLUMNS} FROM tasks"
        params: list = []
        if not include_archived:
            sql += " WHERE is_archived = 0"
        if status is not None:
            sql += " AND status = ?" if not include_archived else " WHERE status = ?"
            params.append(status)
        if assignee_id is not None:
            sql += " AND assignee_id = ?" if "WHERE" in sql or "AND" in sql else " WHERE assignee_id = ?"
            params.append(assignee_id)
        sql += " ORDER BY created_at DESC"
        rows = await _query(project_id, sql, params)
        return [self._row(r) for r in rows]

    @staticmethod
    def modules_fingerprint(modules: object | None) -> str | None:
        """Stable hash of expected_modules for language-agnostic dedup (TEST21 M3)."""
        import hashlib

        raw = modules
        if isinstance(raw, str):
            try:
                raw = json.loads(raw)
            except Exception:
                raw = [raw]
        if not isinstance(raw, (list, tuple)):
            return None
        norm = sorted(
            {str(m).strip().lower() for m in raw if str(m).strip()}
        )
        if not norm:
            return None
        return hashlib.md5("|".join(norm).encode("utf-8")).hexdigest()[:16]

    async def find_similar_open_task(
        self,
        project_id: str,
        title: str,
        assignee_id: str | None = None,
        *,
        include_unassigned: bool = False,
    ) -> dict | None:
        """Find an open (non-terminal) task with similar title.

        Similarity = normalized title equality or shared prefix (≥12 chars).
        TEST21 M3: ``include_unassigned`` folds assignee IS NULL into the domain
        so drafts without an owner still block duplicate creates.
        """
        await _ensure_schema(project_id)
        norm = " ".join((title or "").lower().split())
        if not norm:
            return None
        prefix = norm[:24]
        sql = (
            f"SELECT {self._COLUMNS} FROM tasks "
            "WHERE is_archived = 0 "
            "AND status NOT IN ('done','cancelled','archived','completed','closed') "
        )
        params: list = []
        if assignee_id and include_unassigned:
            sql += "AND (assignee_id = ? OR assignee_id IS NULL OR assignee_id = '') "
            params.append(assignee_id)
        elif assignee_id:
            sql += "AND assignee_id = ? "
            params.append(assignee_id)
        elif include_unassigned:
            sql += "AND (assignee_id IS NULL OR assignee_id = '') "
        # ⭐ P1-7 ③（2026-09-21）：**去掉 `LIMIT 40`**。
        # 原实现先截「最近 40 条 open」再在 Python 里比标题 ⇒ 一旦 open 任务 > 40，
        # 命中项落窗外就**静默查重失效**（同一件事被派两次的真根因之一）。
        # ⚠ 不在 SQL 里复刻标题比对口径：`" ".join(lower().split())` 的归一化
        # 无法逐字搬进 SQL ⇒ 会造成「同一规则两处实现」的漂移（本仓通病）。
        # 代价：本项目 open 任务的整表扫（配 `is_archived/status` 过滤）；正确性优先。
        sql += "ORDER BY created_at DESC"
        rows = await _query(project_id, sql, params)
        for r in rows:
            row = self._row(r)
            other = " ".join((row.get("title") or "").lower().split())
            if not other:
                continue
            if other == norm or (
                len(prefix) >= 12
                and (other.startswith(prefix) or norm.startswith(other[:24]))
            ):
                return row
        return None

    async def find_structured_open_dup(
        self,
        project_id: str,
        *,
        parent_task_id: str | None = None,
        expected_modules: object | None = None,
        exclude_task_id: str | None = None,
    ) -> dict | None:
        """Language-agnostic dup: same parent_task_id + expected_modules hash.

        TEST21 M3 — title text is NOT used. Includes unassigned open tasks.
        """
        await _ensure_schema(project_id)
        parent = (parent_task_id or "").strip() or None
        fp = self.modules_fingerprint(expected_modules)
        if not parent and not fp:
            return None
        sql = (
            f"SELECT {self._COLUMNS} FROM tasks "
            "WHERE is_archived = 0 "
            "AND status NOT IN ('done','cancelled','archived','completed','closed') "
        )
        params: list = []
        if parent:
            sql += "AND parent_task_id = ? "
            params.append(parent)
        sql += "ORDER BY created_at DESC LIMIT 80"
        rows = await _query(project_id, sql, params)
        for r in rows:
            row = self._row(r)
            if exclude_task_id and row.get("id") == exclude_task_id:
                continue
            if parent and row.get("parent_task_id") != parent:
                continue
            if fp:
                other_fp = self.modules_fingerprint(row.get("expected_modules"))
                if other_fp != fp:
                    continue
            elif parent:
                # parent-only match when both lack modules — still a dup signal
                if self.modules_fingerprint(row.get("expected_modules")):
                    continue
            return row
        return None

    async def get_tasks_for_agent(self, project_id: str,
                                  agent_id: str) -> list[dict]:
        """Get tasks assigned to an agent. Excludes archived. ORDER BY created_at DESC."""
        await _ensure_schema(project_id)
        rows = await _query(project_id,
            f"SELECT {self._COLUMNS} FROM tasks "
            "WHERE assignee_id = ? AND is_archived = 0 ORDER BY created_at DESC",
            [agent_id])
        return [self._row(r) for r in rows]

    async def update_task(self, project_id: str, task_id: str, **fields) -> None:
        """Generic PATCH update.

        Supports: title, description, priority, due_at, assignee_id, tags,
        expected_modules, parent_task_id. JSON-serializes list fields.
        Updates updated_at.

        Non-system writers cannot mint ``VERIFY:`` titles or reserved tags
        via PATCH (mirrors create_task hardening).
        """
        allowed = {"title", "description", "priority", "due_at", "assignee_id",
                   "tags", "expected_modules", "parent_task_id"}
        updates = {k: v for k, v in fields.items() if k in allowed}
        if not updates:
            return
        if updates.get("parent_task_id"):
            resolved_parent = await self.resolve_task_id(
                project_id, str(updates["parent_task_id"])
            )
            if resolved_parent:
                updates["parent_task_id"] = resolved_parent
        # ⚠ #11：原先这里有一句 `if "title" in updates: _reject_forged_verify_title(...)`，
        # 随伪造门一起删除（改标题已不构成提权 —— 判定读 `kind`，见 create_task 上方
        # 那段说明）。删时留下了一个空 `if` 体，已一并清掉。
        if "tags" in updates:
            updates["tags"] = _strip_platform_reserved_tags(
                updates.get("tags"),
                source="agent",
                title=str(updates.get("title") or ""),
            )
        await _ensure_schema(project_id)
        set_clauses: list[str] = []
        params: list = []
        for k, v in updates.items():
            if k in ("tags", "expected_modules"):
                v = json.dumps(v) if v is not None else None
            set_clauses.append(f"{k} = ?")
            params.append(v)
        now_ms = int(time.time() * 1000)
        set_clauses.append("updated_at = ?")
        params.append(now_ms)
        params.append(task_id)
        await _execute(project_id,
            f"UPDATE tasks SET {', '.join(set_clauses)} WHERE id = ?", params)
        # Assign = claim when PATCH sets an assignee on a created (non-VERIFY) task
        if "assignee_id" in updates and updates.get("assignee_id"):
            try:
                await self.ensure_assignee_claimed(project_id, task_id)
            except Exception as e:
                log.warning(
                    "update_task_ensure_claimed_failed",
                    task_id=task_id,
                    error=str(e),
                )

    @staticmethod
    def _row(row) -> dict:
        d = dict(row)
        # JSON 反序列化
        for k in ("tags", "depends_on", "acceptance_criteria", "evidence",
                  "expected_modules", "contract_json", "acceptance_rules", "acceptance_result"):
            v = d.get(k)
            if isinstance(v, str):
                try:
                    d[k] = json.loads(v)
                except (json.JSONDecodeError, TypeError):
                    pass
        return d

