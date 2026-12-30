"""Task status transition helpers."""
from __future__ import annotations

import json
import time
from typing import TYPE_CHECKING, Any

import structlog

from .db import (
    _ensure_schema,
    _execute,
    _execute_tx,
    _query,
    build_task_event_insert,
    build_task_wait_clear_statement,
    publish_task_event,
)
from .constants import _TRANSITIONS

log = structlog.get_logger(__name__)


def _illegal_transition_error(current: str, target: str) -> str:
    """A4 附带项（D76 实测，批 2）：非法转移报错自带处方。

    裸 ``Illegal transition: a → b`` 只给结论不给出口 —— agent 会原样重试
    或用更糟的绕路（实测：把任务移回 running 再重提）。处方 = 事实（当前
    状态的合法出口清单）+ 下一步（重试同一调用无效，先经合法出口推进）。
    """
    legal = sorted(_TRANSITIONS.get(current, set()))
    exits = ", ".join(legal) if legal else "(none — terminal state)"
    return (
        f"Illegal transition: {current} → {target}. "
        f"Legal exits from '{current}': {exits}. "
        f"Retrying the same call will not help — move the task through a "
        f"legal exit (or use the tool that owns that transition) first."
    )


class TransitionsMixin:
    """_transition / _transition_multi."""

    if TYPE_CHECKING:
        _clear_task_wait_contracts: Any
        _durable_wake_stmts: Any
        _pending_task_waiters: Any
        _wake_task_waiters: Any

    async def _transition(self, project_id: str, task_id: str, target: str,
                          *, actor_id: str | None = None,
                          reason_code: str | None = None,
                          detail: str | None = None) -> None:
        """Validate and execute a status transition.

        Raises ValueError if the task is not found or the transition is illegal.
        Writes a task_events row in the same transaction (Transactional Outbox).

        TEST21 M9: system migrations pass ``reason_code`` + ``detail`` into
        task_events.payload.

        Leaving ``blocked`` clears wait metadata (blocked_reason / wait_kind /
        wake_at) in the same transaction — state-machine invariant: not blocked
        means not waiting. Fixes residual wait_kind on running tasks when
        ``start_task`` is used instead of ``unblock_task`` (TEST11 #5-L1).
        """
        await _ensure_schema(project_id)
        rows = await _query(project_id,
            "SELECT status FROM tasks WHERE id = ?", [task_id])
        if not rows:
            raise ValueError(f"Task not found: {task_id}")
        current = rows[0]["status"]
        if target not in _TRANSITIONS.get(current, set()):
            raise ValueError(_illegal_transition_error(current, target))
        now_ms = int(time.time() * 1000)
        payload_obj: dict = {}
        if reason_code:
            payload_obj["reason_code"] = str(reason_code)[:80]
        if detail:
            payload_obj["detail"] = str(detail)[:500]
        payload = json.dumps(payload_obj) if payload_obj else "{}"
        (event_sql, event_params), event_ts, _event_id = build_task_event_insert(
            project_id, task_id, f"task.{target}", current, target,
            actor_id=actor_id, payload=payload, now_ms=now_ms,
        )
        # P2-5: 清等待必须与 task 状态写 + outbox 事件**同一次提交**——
        # 否则崩溃窗口可只落一边（等待已清、唤醒事件没落 ⇒ 唤醒永久丢失）。
        # 先读 waiter 行（供提交后唤醒用），再把它作为第三条语句追加进
        # 下面既有的事务；唤醒在 `_execute_tx` 返回之后。
        # ⚠ 取舍（有意）：语句并进事务 ⇒ 它失败则整批回滚，**状态转换会失败**
        # （旧版清等待在事务外、失败被吞）。这里不为此加二次降级：同一批里
        # `UPDATE tasks` 先执行，能读写 `agent_waits` 的连接/锁问题会先在那里
        # 暴露；而 blocked-exit 支保有的降级重试只服务「保住状态转换」这个
        # 既有目标（见下）。
        # 管理层瘦身 P1：仅决策态/终态转换（submitted/blocked/rework/approved/
        # closed/cancelled 等）才清等待并唤醒；claimed/running/reviewing/
        # verifying 纯进度推进保留等待合同，避免 CEO/中层空转。
        from hiveweave.services.wait_contract import should_wake_task_waiters

        wake_waiters = should_wake_task_waiters(target, from_status=current)
        waiters = (
            await self._pending_task_waiters(project_id, task_id)
            if wake_waiters
            else []
        )
        wait_clear = (
            build_task_wait_clear_statement(now_ms, [r["id"] for r in waiters])
            if wake_waiters
            else None
        )
        if current == "blocked":
            # Defensive: any exit from blocked clears wait metadata
            try:
                stmts: list[tuple[str, list]] = [
                    ("UPDATE tasks SET status = ?, blocked_reason = NULL, "
                     "wait_kind = NULL, wake_at = NULL, updated_at = ? WHERE id = ?",
                     [target, now_ms, task_id]),
                    (event_sql, event_params),
                ]
                if wait_clear is not None:
                    stmts.append(wait_clear)
                await _execute_tx(project_id, stmts)
            except Exception as e:
                # Prefer status transition over abort; then best-effort clear
                log.warning(
                    "blocked_exit_clear_metadata_failed",
                    task_id=task_id,
                    error=str(e),
                )
                # 降级路径**故意**不带清等待语句：本支存在的理由就是
                # 「宁可牺牲附带清理也要保住状态转换」。等待清理由提交后
                # 的 `_clear_task_wait_contracts` 兜底（退化为 P2-5 之前的
                # 语义）。
                # ⚠ `waiters` 必须同时清空：不清空会出现**双重唤醒**
                # （下面 `_wake_task_waiters` 叫醒一次 + 事务外兜底再叫一次，
                # 因为等待此时确实还没清）—— 阳性对照实测 2 次调用。
                waiters = []
                await _execute_tx(project_id, [
                    ("UPDATE tasks SET status = ?, updated_at = ? WHERE id = ?",
                     [target, now_ms, task_id]),
                    (event_sql, event_params),
                ])
                try:
                    await _execute(
                        project_id,
                        "UPDATE tasks SET blocked_reason = NULL, wait_kind = NULL, "
                        "wake_at = NULL, updated_at = ? WHERE id = ?",
                        [now_ms, task_id],
                    )
                except Exception as e2:
                    log.warning(
                        "blocked_exit_metadata_retry_failed",
                        task_id=task_id,
                        error=str(e2),
                    )
        else:
            stmts = [
                ("UPDATE tasks SET status = ?, updated_at = ? WHERE id = ?",
                 [target, now_ms, task_id]),
                (event_sql, event_params),
            ]
            if wait_clear is not None:
                stmts.append(wait_clear)
            # 新-①：唤醒行并入**同一次提交**（否则崩在「提交后、trigger 前」= 等待
            # 已清而唤醒永不发生）。单一实现见 `_durable_wake_stmts`。
            # T22-②：透传 from→to，解除声明按事实终态条件化。
            stmts.extend(
                await self._durable_wake_stmts(
                    task_id, waiters, now_ms,
                    to_status=target, from_status=current,
                )
            )
            await _execute_tx(project_id, stmts)
        await publish_task_event(
            project_id, task_id, f"task.{target}", target, event_ts
        )
        log.info("task_transition", task_id=task_id,
                 from_status=current, to_status=target,
                 reason_code=reason_code)

        # TEST17 fix: clear agent_waits referencing this task and wake waiters.
        # wake_on=["task_transition"] was dead code — no production caller ever
        # matched it. Wire it up here: actionable/terminal transitions clear
        # matching waits (P1: pure progress states keep waits intact).
        if wake_waiters:
            await self._wake_task_waiters(project_id, task_id, waiters, in_tx=True)
            await self._clear_task_wait_contracts(
                project_id, task_id, to_status=target, from_status=current,
            )

    async def _transition_multi(self, project_id: str, task_id: str,
                               *targets: str,
                               actor_id: str | None = None,
                               reason_code: str | None = None,
                               detail: str | None = None) -> None:
        """Validate and execute a multi-step transition atomically.

        Validates each step against _TRANSITIONS, then performs a single
        UPDATE to the final state — no intermediate state is ever visible
        to concurrent readers. Writes a task_events row in the same tx.

        Example: _transition_multi(pid, tid, "rework", "running")
        validates reviewing → rework → running, then UPDATEs directly
        to "running" in one statement.
        """
        await _ensure_schema(project_id)
        rows = await _query(project_id,
            "SELECT status FROM tasks WHERE id = ?", [task_id])
        if not rows:
            raise ValueError(f"Task not found: {task_id}")
        current = rows[0]["status"]
        # Validate each step
        state = current
        for target in targets:
            if target not in _TRANSITIONS.get(state, set()):
                raise ValueError(_illegal_transition_error(state, target))
            state = target
        # Single UPDATE to final state — atomic, no intermediate visible
        now_ms = int(time.time() * 1000)
        final = targets[-1]
        payload_obj: dict = {}
        if reason_code:
            payload_obj["reason_code"] = str(reason_code)[:80]
        if detail:
            payload_obj["detail"] = str(detail)[:500]
        payload = json.dumps(payload_obj) if payload_obj else "{}"
        (event_sql, event_params), event_ts, _event_id = build_task_event_insert(
            project_id, task_id, f"task.{final}", current, final,
            actor_id=actor_id, payload=payload, now_ms=now_ms,
        )
        # P2-5 + 管理层瘦身 P1: 同 `_transition` —— 仅目标态或途经态含决策/终态
        # （如 rework）时才清等待并唤醒；纯进度推进保留等待合同。
        from hiveweave.services.wait_contract import should_wake_task_waiters

        wake_waiters = should_wake_task_waiters(
            final, from_status=current, through_statuses=targets[:-1]
        )
        waiters = (
            await self._pending_task_waiters(project_id, task_id)
            if wake_waiters
            else []
        )
        wait_clear = (
            build_task_wait_clear_statement(now_ms, [r["id"] for r in waiters])
            if wake_waiters
            else None
        )
        multi_stmts: list[tuple[str, list]] = [
            ("UPDATE tasks SET status = ?, updated_at = ? WHERE id = ?",
             [final, now_ms, task_id]),
            (event_sql, event_params),
        ]
        if wait_clear is not None:
            multi_stmts.append(wait_clear)
        # 新-①：同上（multi 路径的 waiters 同样要 durable 唤醒）。
        # T22-②：透传 from→final。
        if wake_waiters:
            multi_stmts.extend(
                await self._durable_wake_stmts(
                    task_id, waiters, now_ms,
                    to_status=final, from_status=current,
                )
            )
        await _execute_tx(project_id, multi_stmts)
        await publish_task_event(
            project_id, task_id, f"task.{final}", final, event_ts
        )
        log.info("task_transition_multi", task_id=task_id,
                 from_status=current, through=list(targets[:-1]),
                 to_status=final, reason_code=reason_code)

        # L2 fix: clear wait contracts on multi-step transitions too
        # (rework path uses _transition_multi, waiters need to be woken)
        if wake_waiters:
            await self._wake_task_waiters(project_id, task_id, waiters, in_tx=True)
            await self._clear_task_wait_contracts(
                project_id, task_id, to_status=final, from_status=current,
            )

