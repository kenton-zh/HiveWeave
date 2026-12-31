"""Deliver verifier results to waiting CEOs and gate milestone review notices."""
from __future__ import annotations

import json

import structlog

from .constants import TERMINAL_STATUSES
from .db import _query, _resolve_workspace
from .obligations import _project_delivered
from .verify import VERIFY_KIND, is_verify_task, normalize_verdict

log = structlog.get_logger(__name__)

SHIP_READY_PREFIX = "[SHIP READY]"

# ADR-001 R1：终态判定引用唯一常量（原窄口径 {closed, cancelled} 漏
# completed/done——未归档的这类行会被误当"剩余开放任务"，CEO 永不收 ship 提醒）
_SHIP_OPEN_EXCLUDE = tuple(TERMINAL_STATUSES)


def ship_anchor_id(task: dict | None) -> str:
    """Idempotency key fragment: children share the parent so close is quiet."""
    if not task:
        return ""
    return str(task.get("parent_task_id") or task.get("id") or "")


def ship_ready_message(task: dict) -> str:
    tid = str(task.get("id") or "")
    title = str(task.get("title") or "").strip()[:80]
    return (
        f"{SHIP_READY_PREFIX} Milestone QA closed for task {tid}"
        f"{f' ({title})' if title else ''}. "
        "CEO next: review the evidence pack (browse_main to look is optional "
        "and is not a test duty), then message_user with the ship conclusion "
        "for the human. Do not disposition=complete until message_user succeeds."
    )


async def _active_ceo_id(project_id: str) -> str | None:
    rows = await _query(
        project_id,
        "SELECT id FROM agents WHERE lower(role) = 'ceo' "
        "AND status = 'active' LIMIT 1",
        [],
    )
    if not rows:
        return None
    return str(rows[0]["id"] or "") or None


async def _has_remaining_open_tasks(project_id: str) -> bool:
    ph = ",".join("?" for _ in _SHIP_OPEN_EXCLUDE)
    rows = await _query(
        project_id,
        "SELECT id FROM tasks WHERE is_archived = 0 "
        f"AND status NOT IN ({ph}) LIMIT 1",
        list(_SHIP_OPEN_EXCLUDE),
    )
    return bool(rows)


async def _can_review(project_id: str, ceo_id: str) -> bool:
    """Reuse the same structured blockers as mark_delivery_complete."""
    from hiveweave.tools.misc_tools import _delivery_blockers

    return not await _has_remaining_open_tasks(project_id) and not await _delivery_blockers(ceo_id)


async def _verified_main(project_id: str, ceo_id: str, session: dict) -> bool:
    from hiveweave.services import verifier

    sha = session.get("verified_commit_sha")
    if not sha or session["status"] != "passed" or normalize_verdict(session.get("verdict")) != "PASS":
        return False
    if not await _can_review(project_id, ceo_id):
        return False
    return sha == await verifier.get_main_head_sha(await _resolve_workspace(project_id))


async def _notify(
    project_id: str, ceo_id: str, sender: str, message: str, key: str,
    *, ready: bool, task_id: str | None = None,
) -> None:
    from hiveweave.agents.trigger import trigger_coordinator
    from hiveweave.services.inbox import InboxService

    result = await InboxService().send_message(
        from_agent_id=sender, to_agent_id=ceo_id, message=message,
        message_type="task", priority="urgent", task_id=task_id, wake=True,
        idempotency_key=key, trusted_platform=True,
        platform_signal="ship_ready" if ready else "verifier_result",
    )
    if result.get("deduped") or not result.get("should_wake", True):
        return
    log.info("milestone_signal_sent", project_id=project_id, ceo_id=ceo_id,
             inbox_id=result.get("id"), key=key, ready=ready)
    await trigger_coordinator(ceo_id)


async def on_verifier_terminal(project_id: str, session: dict) -> None:
    """Relay a committed result without waiting for a follow-up chat.

    Keep the coordinator as sender so normal wake admission consumes only
    their matching agent wait. Enqueueing alone never clears a wait.
    """
    from hiveweave.services import verifier
    from hiveweave.services.wait_contract import matching_kind_agent_waits, wait_contract_service

    caller = session.get("caller_id")
    if not caller or session["status"] not in {"passed", "failed", "escalated"}:
        return
    ceo = await _active_ceo_id(project_id)
    if not ceo or caller == ceo or await _project_delivered(project_id):
        return
    waits = await wait_contract_service.list_active(project_id, ceo)
    matched = await matching_kind_agent_waits(project_id, waits, from_agent_id=caller)
    waiting = any((w.get("createdAt") or 0) <= session["completed_at"] for w in matched)
    if waits and not waiting:
        return
    latest = await verifier.get_latest_session(project_id)
    if not latest or latest["id"] != session["id"]:
        return
    try:
        ready = await _verified_main(project_id, ceo, session)
    except Exception as exc:
        log.warning("milestone_readiness_unknown", session_id=session["id"], error=str(exc))
        ready = False
    if not waiting and not ready:
        return
    sid = session["id"]
    decision = (
        f"{SHIP_READY_PREFIX} CEO review the evidence before message_user."
        if ready else "[VERIFIER RESULT] Check the ledger and remaining delivery gates."
    )
    await _notify(
        project_id, ceo, caller,
        f"{decision} Platform receipt for MAIN session={sid} status={session['status']} "
        f"verdict={session.get('verdict') or 'NONE'} commit={session.get('verified_commit_sha') or 'unknown'}.",
        f"verifier-result:{sid}:{ceo}", ready=ready,
    )


async def maybe_nudge_ceo_ship_ready(project_id: str, task: dict | None) -> None:
    """Closing a stage alone says nothing about independent QA."""
    if not task or not project_id:
        return
    if not is_verify_task(task):
        if await _has_remaining_open_tasks(project_id):
            return
        # In the legacy lifecycle the child closes first, then its parent.
        # Only a linked, closed verifier can carry a verdict over to this close.
        children = await _query(
            project_id,
            "SELECT id,parent_task_id,title,kind,status,evidence FROM tasks "
            "WHERE parent_task_id=? AND project_id=? AND kind=? AND is_archived=0 "
            "ORDER BY created_at DESC,rowid DESC LIMIT 1",
            [task.get("id"), project_id, VERIFY_KIND],
        )
        if children:
            task = dict(children[0])
            if task["status"] != "closed":
                return
            task["evidence"] = json.loads(task.get("evidence") or "{}")

    if is_verify_task(task):
        evidence = task.get("evidence")
        if not isinstance(evidence, dict) or normalize_verdict(evidence.get("verdict")) != "PASS":
            return
        ceo = await _active_ceo_id(project_id)
        anchor = ship_anchor_id(task)
        if not ceo or not anchor or await _project_delivered(project_id):
            return
        if await _can_review(project_id, ceo):
            await _notify(
                project_id, ceo, "system", ship_ready_message(task),
                f"ship-ready:{project_id}:{anchor}", ready=True, task_id=task.get("id"),
            )
        return

    # A verifier may have passed before its target task was closed. Never
    # reuse an earlier milestone's PASS for a new or unrelated task.
    from hiveweave.services import verifier

    session = await verifier.get_latest_session(project_id)
    if not session or task.get("id") not in (session.get("target_task_ids") or []):
        return
    ceo = await _active_ceo_id(project_id)
    if not ceo or await _project_delivered(project_id) or not await _verified_main(project_id, ceo, session):
        return
    sid = session["id"]
    await _notify(
        project_id, ceo, "system",
        f"{SHIP_READY_PREFIX} MAIN session={sid} passed on {session['verified_commit_sha']}. "
        "CEO review the evidence before message_user.",
        f"verifier-result:{sid}:{ceo}", ready=True, task_id=task["id"],
    )
