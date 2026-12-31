"""Manager-authorized reads of a single approved upstream deliverable."""
from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path

from hiveweave.services.policy import Capability, has_capability

from .acceptance_runner import _read
from .db import _query, build_task_event_insert

def _approved(source) -> bool:
    receipt = json.loads(source["acceptance_result"] or "{}")
    return (
        source["workspace_mode"] in ("shared", "partitioned", "main_serial")
        and source["status"] in ("approved", "closed")
        and receipt.get("stage") == "approve" and receipt.get("ok") is True
        and receipt.get("assigneeId") == source["assignee_id"]
        and receipt.get("workspaceRevision") == source["workspace_revision"]
    )


def _approved_text(root: Path, path: str, expected_sha: str) -> str:
    """Undo a uniform checkout conversion only if it recovers the approved bytes."""
    from .workspace_files import _MAX_BYTES

    data = _read(root, path, 2 * _MAX_BYTES)
    if hashlib.sha256(data).hexdigest() != expected_sha:
        lf = data.replace(b"\r\n", b"\n")
        original = lf if lf != data else data.replace(b"\n", b"\r\n")
        if ((lf != data and lf.replace(b"\n", b"\r\n") != data)
                or hashlib.sha256(original).hexdigest() != expected_sha):
            raise ValueError("The approved file has changed.")
        data = original
    if len(data) > _MAX_BYTES or b"\0" in data:
        raise ValueError("Invalid workspace text file.")
    return data.decode("utf-8")


def read_request(source_id: str, target_id: str, path: str) -> dict[str, str]:
    return {"action": "read", "taskId": source_id, "targetTaskId": target_id, "path": path}


async def incoming_handoffs(
    project_id: str, target_id: str, recipient: str, *, version: int | None = None,
) -> list[dict[str, str]]:
    """Discover grants by the recipient's own order, including isolated orders."""
    if not await _query(project_id, "SELECT 1 FROM sqlite_master WHERE type='table' "
                        "AND name='workspace_handoffs'"):
        return []
    rows = await _query(
        project_id,
        "SELECT g.source_id, g.path, s.status, s.workspace_mode, s.acceptance_result, "
        "s.workspace_revision, s.assignee_id FROM workspace_handoffs g "
        "JOIN tasks t ON t.id=g.target_id AND t.creator_id=g.issuer_id AND t.assignee_id=g.recipient_id "
        "JOIN tasks s ON s.id=g.source_id AND s.project_id=t.project_id "
        "JOIN agents a ON a.id=g.recipient_id AND a.project_id=t.project_id "
        "JOIN workspace_file_versions v ON v.version=g.version AND v.task_id=s.id "
        "AND v.author_id=s.assignee_id AND v.path=g.path AND v.mode=s.workspace_mode "
        "WHERE t.project_id=? AND t.id=? AND t.status IN ('claimed','running') "
        "AND t.is_archived=0 AND s.is_archived=0 AND a.id=? AND a.status='active' "
        "AND (? IS NULL OR g.version=?) "
        "AND g.version=(SELECT MAX(version) FROM workspace_file_versions WHERE file_key=v.file_key) "
        "ORDER BY g.source_id, g.path", [project_id, target_id, recipient, version, version],
    )
    return [read_request(r["source_id"], target_id, r["path"]) for r in rows if _approved(r)]


async def handoff(conn, project_id, source, target_id, actor, root, path, *, grant: bool):
    targets = await conn.execute_fetchall(
        "SELECT t.assignee_id, t.creator_id, t.status FROM tasks t JOIN agents a ON a.id=t.assignee_id "
        "WHERE t.id=? AND t.project_id=? AND a.project_id=t.project_id AND a.status='active' "
        "AND t.is_archived=0 AND t.status IN ('claimed','blocked','running')",
        [target_id, project_id],
    )
    if not targets or not _approved(source):
        raise ValueError("Hand off an approved file to a current assignment.")
    target = targets[0]
    recipient, manager = target["assignee_id"], target["creator_id"]
    if grant:
        if (actor["id"] != manager or manager == recipient
                or manager not in (source["assignee_id"], source["creator_id"], source["reviewer_id"])
                or not has_capability(actor, Capability.DISPATCH)
                or not has_capability(actor, Capability.REVIEW)):
            raise ValueError("The target issuer must be a manager on the approved source task.")
    elif actor["id"] != recipient or not has_capability(actor, Capability.SOURCE_READ):
        raise ValueError("Only the current recipient may read this handoff.")
    elif target["status"] == "blocked":
        raise ValueError("Wait until your target task is claimed or running.")
    rows = await conn.execute_fetchall(
        "SELECT v.version,v.sha256 FROM workspace_file_versions v WHERE v.task_id=? "
        "AND v.author_id=? AND v.path=? AND v.mode=? AND v.version=("
        "SELECT MAX(version) FROM workspace_file_versions WHERE file_key=v.file_key)",
        [source["id"], source["assignee_id"], path, source["workspace_mode"]],
    )
    if not rows:
        raise ValueError("Select a file delivered by the approved source task.")
    key = [source["id"], path, target_id, recipient, manager, rows[0]["version"]]
    existing = await conn.execute_fetchall(
        "SELECT 1 FROM workspace_handoffs WHERE source_id=? AND path=? AND target_id=? "
        "AND recipient_id=? AND issuer_id=? AND version=?", key,
    )
    if not grant and not existing:
        raise ValueError("Ask the issuing manager to hand off this file to your task.")
    sha = rows[0]["sha256"]
    text = await asyncio.to_thread(_approved_text, root, path, sha)
    result = {"path": path, "targetTaskId": target_id, "sha256": sha}
    if not grant:
        return {**result, "content": text}, None
    result.update({"recipientId": recipient, "sendToRecipient": {
        "tool": "workspace_file", **read_request(source["id"], target_id, path),
    }})
    if existing:
        return result, None
    await conn.execute("INSERT OR REPLACE INTO workspace_handoffs "
                       "(source_id,path,target_id,recipient_id,issuer_id,version) VALUES (?,?,?,?,?,?)", key)
    (sql, params), ts, _ = build_task_event_insert(
        project_id, target_id, "task.workspace_handoff", None, None, actor_id=manager,
        payload={"from_assignee": manager, "to_assignee": recipient, "source_id": source["id"],
                 "path": path, "version": rows[0]["version"]},
    )
    await conn.execute(sql, params)
    return result, ts
