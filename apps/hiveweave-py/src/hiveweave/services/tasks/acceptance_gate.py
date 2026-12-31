"""Work-order checks for preview, submit, resubmit and independent approval."""
from __future__ import annotations

import asyncio
import time
from typing import Any

from .acceptance_rules import combine, digest, encode, validate_rules
from .acceptance_runner import inspect_artifacts
from .db import _execute
from .workspace_runtime import managed


async def _credentials(project_id: str, task: dict, evidence: dict,
                       checks: list[dict]) -> dict[str, dict]:
    from hiveweave.services.attestation import attestation_service

    kinds = {c["kind"] for c in checks if c["type"] == "attestation"}
    ids = evidence.get("attestation_ids") or []
    if not isinstance(ids, list) or len(ids) > 64:
        ids = []
    found: dict[str, dict] = {}
    for aid in ids:
        if not isinstance(aid, str) or not kinds - found.keys():
            continue
        row = await attestation_service.get(project_id, aid)
        if not row or row["kind"] not in kinds or row["kind"] in found:
            continue
        if str(row.get("task_id") or "").replace("-", "") != task["id"].replace("-", ""):
            continue
        ok, _ = await attestation_service.verify_ids(
            project_id, [row["id"]], expected_agent_id=task.get("assignee_id"),
            expected_kinds=[row["kind"]], task_id=task["id"],
        )
        if ok:
            found[row["kind"]] = {"status": "PASSED", "attestationId": row["id"]}
    return found


def failure_text(result: dict) -> str:
    errors = []
    for r in result["results"]:
        if not r["warning"] and r["status"] in ("FAILED", "CHECK_ERROR", "ENV_ERROR"):
            errors.append(f"{r['id']} ({r['status']}): {r.get('reason', '')} "
                          f"{r.get('actual', '')}")
    summary = result.get("reason") or " / ".join(errors[:5]) or "passWhen unmet"
    return f"acceptanceRules [{result['status']}]: {summary}"


async def assess(service: Any, pid: str, task: dict, evidence: dict, stage: str,
                 reviewer: str | None = None) -> dict:
    rules = (validate_rules(task["acceptance_rules"]) if task.get("acceptance_rules") is not None
             else {"checks": []})
    checks = rules["checks"]
    artifacts = {}
    ws = ""
    delivery: dict[str, str] = {}
    workspace_error = None
    mode = task.get("workspace_mode", "isolated")
    if managed(task) or any("path" in c for c in checks):
        try:
            ws = await service._resolve_evidence_workspace(pid, task, strict=True)
            if managed(task) and not ws:
                raise ValueError("当前工单的工作区不可用。")
            if managed(task) and mode != "read_only":
                from .workspace_files import verify_workspace_delivery
                delivery = await verify_workspace_delivery(pid, task)
                if not delivery:
                    workspace_error = "本工单尚无交付记录。请用 workspace_file 写入交付文件。"
            if managed(task):
                from .workspace_files import evidence_path

                claimed = evidence.get("files_changed") or evidence.get("filesChanged") or []
                if not isinstance(claimed, list) or len(claimed) > 256:
                    raise ValueError("filesChanged 需要提供不超过 256 条工单相对路径。")
                for name in claimed:
                    relative = evidence_path(ws, task, name)
                    if mode != "read_only" and relative not in delivery:
                        raise ValueError(f"这份文件没有本工单的写入凭据。{relative}")
        except (ValueError, OSError) as exc:
            workspace_error = str(exc)[:320]
        artifacts = await asyncio.to_thread(inspect_artifacts, ws, checks, workspace_mode=mode)
    creds: dict[str, dict] = {}
    credentials_error = False
    if any(c["type"] == "attestation" for c in checks):
        try:
            creds = await _credentials(pid, task, evidence, checks)
        except Exception:
            credentials_error = True
    rows: list[dict] = []
    if managed(task):
        rows.append({"id": "workspace", "type": "workspace", "warning": False, "mode": mode,
                     "status": "FAILED" if workspace_error else "PASSED",
                     "actual": {"files": len(delivery)}, "reason": workspace_error})
    blocking: dict[str, bool] = {}
    pending = False
    independent = True
    for c in checks:
        key, kind = c["id"], c["type"]
        if kind == "attestation":
            row = creds.get(c["kind"]) or {
                "status": "ENV_ERROR" if credentials_error else "FAILED",
                "reason": f"cannot verify {c['kind']} for this task",
            }
        elif kind == "review":
            pending = stage != "approve"
            independent = pending or bool(reviewer and reviewer not in (
                task.get("assignee_id"), task.get("implementer_id")
            ))
            row = {"status": "PENDING_REVIEW" if pending else "PASSED",
                   "focus": c["focus"]}
            if not independent:
                row = {"status": "FAILED", "reason": "independent reviewer required"}
            elif not pending:
                row["reviewer"] = reviewer
        else:
            row = artifacts[key]
            path = c["path"].replace("\\", "/")
            if (managed(task) and mode != "read_only" and row["status"] == "PASSED"
                    and delivery.get(path) != row.get("sha256")):
                row = {"status": "FAILED", "reason": "这份文件没有本工单的写入凭据。"}
        warning = c.get("warning", False)
        rows.append({"id": key, "type": kind, "warning": warning, **row})
        if not warning and kind != "review":
            blocking[key] = row["status"] == "PASSED"
    machine = (combine(rules["passWhen"], blocking) if "passWhen" in rules
               else all(blocking.values()))
    error = next((r["status"] for r in rows if not r["warning"]
                  and r["status"] in ("ENV_ERROR", "CHECK_ERROR")), None)
    # Optional alternatives may fail their assertions but a broken checker
    # cannot silently turn a mandatory group into a success.
    ok = machine and independent and not error and workspace_error is None
    version = digest(rules)
    binding = [mode, delivery] if managed(task) else []
    snapshot = digest([task["id"], task.get("assignee_id"), str(ws), version, *binding, [
        (r["id"], r.get("sha256"), r.get("attestationId"))
        for r in rows if not r["warning"] and r["type"] != "review"
    ]])
    result: dict[str, Any] = {
        "stage": stage, "ruleDigest": version, "inputDigest": snapshot,
        "assigneeId": task.get("assignee_id"), "workspaceRevision": task.get("workspace_revision", 0),
        "checkedAt": int(time.time() * 1000), "results": rows,
        "ok": ok, "status": error or ("FAILED" if not ok else
                                     "PENDING_REVIEW" if pending else "PASSED"),
    }
    if stage == "approve" and ok:
        prior = task.get("acceptance_result") or {}
        if (not prior.get("ok") or prior.get("stage") != "submit"
                or prior.get("inputDigest") != snapshot):
            result.update(ok=False, status="FAILED",
                          reason="提交后验收输入发生变化，退回重交并重新验收。")
    return result


async def enforce(service: Any, pid: str, task: dict, evidence: dict, stage: str,
                  reviewer: str | None = None) -> dict:
    report = await assess(service, pid, task, evidence, stage, reviewer)
    if not report["ok"]:
        # A rejected resubmission or approval must not replace the last
        # accepted submission's binding.
        if task["status"] == "running":
            await _execute(pid, "UPDATE tasks SET acceptance_result=?, updated_at=? "
                           "WHERE id=? AND status='running' AND assignee_id IS ? AND acceptance_rules IS ?",
                           [encode(report), report["checkedAt"], task["id"], task.get("assignee_id"),
                            encode(task["acceptance_rules"]) if task.get("acceptance_rules") else None])
        raise ValueError(failure_text(report))
    return report
