"""Issuer and project defaults are copied into new tasks, never read at submit."""
from __future__ import annotations

import json
import time
from typing import Any

from .acceptance_rules import describe, digest, encode, validate_rules
from .db import (
    _execute_tx, _query, build_inbox_wake_insert, build_task_event_insert,
    publish_task_event,
)


def compose(layers: list[dict]) -> dict | None:
    """Every layer must pass independently. Reject id collisions rather than overwrite."""
    if not layers:
        return None
    if len(layers) == 1:
        return validate_rules(layers[0])
    checks: list[dict] = []
    groups: list[dict] = []
    for layer in layers:
        validate_rules(layer)
        checks.extend(layer["checks"])
        ids = [c["id"] for c in layer["checks"] if not c.get("warning") and c["type"] != "review"]
        if ids:
            groups.append(layer.get("passWhen", {"all": ids}))
    final: dict[str, Any] = {"checks": checks}
    if groups:
        final["passWhen"] = {"all": groups}
    return validate_rules(final)


async def defaults(pid: str, author: str, policy: str) -> list[dict]:
    rows = await _query(
        pid, "SELECT owner_id, author_id, rules, updated_at FROM acceptance_defaults "
        "WHERE policy_id=? AND owner_id IN ('', ?) ORDER BY owner_id",
        [policy, author],
    )
    result = []
    for row in rows:
        rules = validate_rules(json.loads(row["rules"]))
        result.append({"scope": "team" if row["owner_id"] else "project",
                       "author": row["author_id"], "updatedAt": row["updated_at"],
                       "digest": digest(rules), "rules": rules})
    return result


async def manage(pid: str, actor_id: str, action: str, *, scope: str, gate: str | None,
                 rules: dict | None, expected: str | None, task_id: str | None,
                 reason: str | None) -> dict:
    from hiveweave.services.attestation import policy_from_submit_gate
    from hiveweave.services.policy import Capability, has_capability, infer_role_family

    agents = await _query(pid, "SELECT * FROM agents WHERE project_id=? AND id=?", [pid, actor_id])
    agent = dict(agents[0]) if agents else {}
    if agent.get("status") != "active" or not has_capability(agent, Capability.DISPATCH):
        raise ValueError("Only active dispatchers can manage acceptance rules.")
    if action == "revise":
        if not task_id or not rules or not expected or not reason or not reason.strip():
            raise ValueError("Supply taskId, rules, expectedDigest and reason.")
        return await _revise(pid, actor_id, task_id, rules, expected, reason)
    if task_id is not None:
        raise ValueError("Only revise can change an existing task.")
    if not gate or scope not in ("team", "project"):
        raise ValueError("Supply submitGate and scope (team/project).")
    policy = policy_from_submit_gate(gate)
    if action == "list":
        if rules is not None or expected is not None:
            raise ValueError("list accepts no rules or expectedDigest.")
        return {"defaults": await defaults(pid, actor_id, policy)}
    if scope == "project" and (agent.get("parent_id") or infer_role_family(agent) != "ceo"):
        raise ValueError("Only the root CEO can change project defaults.")
    owner = "" if scope == "project" else actor_id
    layers = await defaults(pid, actor_id, policy)
    prior = next((layer for layer in layers if layer["scope"] == scope), None)
    if expected != (prior["digest"] if prior else None):
        raise ValueError("Defaults changed. List them and supply expectedDigest.")
    now = int(time.time() * 1000)
    if action == "set" and rules is not None:
        rules = validate_rules(rules)
        others = [layer["rules"] for layer in layers if layer["scope"] != scope]
        compose([*others, rules])
        if prior:
            stmt = ("UPDATE acceptance_defaults SET rules=?, author_id=?, updated_at=? "
                    "WHERE owner_id=? AND policy_id=? AND rules=?",
                    [encode(rules), actor_id, now, owner, policy, encode(prior["rules"])])
        else:
            stmt = ("INSERT OR IGNORE INTO acceptance_defaults "
                    "(rules,author_id,updated_at,owner_id,policy_id) VALUES (?,?,?,?,?)",
                    [encode(rules), actor_id, now, owner, policy])
    elif action == "clear" and prior and rules is None:
        stmt = ("DELETE FROM acceptance_defaults WHERE owner_id=? AND policy_id=? AND rules=?",
                [owner, policy, encode(prior["rules"])])
    else:
        raise ValueError("set requires rules; clear requires an existing profile and no rules.")
    await _execute_tx(pid, [stmt], require_first_match=True)
    return {"scope": scope, "policy": policy, "digest": digest(rules) if rules else None,
            "appliesTo": "new tasks only"}


async def _revise(pid: str, actor: str, tid: str, rules: dict, expected: str, reason: str) -> dict:
    from hiveweave.services.task import TaskService

    svc = TaskService()
    task = await svc.get_task(pid, tid)
    if not task or actor != task["creator_id"] or actor == task.get("assignee_id"):
        raise ValueError("Only the original non-executing issuer can revise a task.")
    old = task.get("acceptance_rules")
    if (not old or digest(old) != expected or task.get("is_archived")
            or task["status"] not in ("created", "claimed", "running", "blocked", "rework")):
        raise ValueError("Refresh the frozen rule digest. Return submitted work for rework first.")
    tid = task["id"]
    # Inherit the original snapshots, even if those defaults have since been removed.
    origin = await _query(pid, "SELECT payload FROM task_events WHERE task_id=? "
                          "AND from_status IS NULL AND event_type IN ('task.created','task.claimed') "
                          "ORDER BY rowid LIMIT 1", [tid])
    if not origin:
        raise ValueError("Missing original acceptance snapshot.")
    payload = json.loads(origin[0]["payload"])
    inherited = payload["acceptanceDefaults"] if "acceptanceDefaults" in payload else None
    if inherited is None:
        raise ValueError("Missing inherited acceptance snapshot.")
    effective = compose([*inherited, rules])
    if not effective or digest(effective) == expected:
        raise ValueError("Revision must change the task-specific checks.")
    now = int(time.time() * 1000)
    state = task["status"]
    event, _, _ = build_task_event_insert(
        pid, tid, "task.rules_revised", state, state, actor_id=actor,
        payload={"previousRules": old, "newDigest": digest(effective), "reason": reason[:500]},
        now_ms=now,
    )
    stmts = [
        ("UPDATE tasks SET acceptance_rules=?,acceptance_result=NULL,updated_at=? "
         "WHERE id=? AND status=? AND creator_id=? AND assignee_id IS ? AND is_archived=0 "
         "AND acceptance_rules=?", [encode(effective), now, tid, state, actor,
                                    task.get("assignee_id"), encode(old)]),
        event,
    ]
    if task.get("assignee_id"):
        wake, _, _ = build_inbox_wake_insert(
            task["assignee_id"], f"验收规则已修订 taskId={tid}。{reason[:500]}\n"
            + describe(effective, tid), from_agent_id=actor, task_id=tid,
            wake_category="acceptance_revision", now_ms=now,
        )
        stmts.append(wake)
    await _execute_tx(pid, stmts, require_first_match=True)
    await publish_task_event(pid, tid, "task.rules_revised", state, now)
    return {"taskId": tid, "digest": digest(effective)}
