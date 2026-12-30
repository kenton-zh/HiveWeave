"""MAIN 临时 Verifier 工具面与点对点打回闭环运行器。

提供两个对常规 Agent 暴露的工具：
- ``run_verifier``（CEO / Coordinator 专属）：在项目根 MAIN 启动独立临时
  黑盒 Verifier（使用 ``qa`` 模型档位、只查不改业务源码），立即返回
  ``waiting_on``；验收期间的点对点返修不唤醒调用方，仅在最终 PASS /
  FAIL / ESCALATED 时一次性唤醒调用方。
- ``reply_verifier``（Executor / Builder Coordinator）：作者在自己 worktree
  完成修复并跑通绿灯单测后调用；平台校验凭证后内联执行无冲突自动合入 MAIN
  并唤醒 Verifier 复测（冲突时原地指导作者 ``git_worktree_sync``，仍不打扰
  管理层）；若属需求歧义或跨模块问题，传 ``cannotFixReason`` 立即升级。

Verifier 内部另有两个本地拦截协议工具（不注册进普通 Agent 工具表）：
- ``verifier_bounce``：点对点打回给对应作者（受 ``max_fix_rounds`` 熔断）
- ``verifier_finish``：提交 ``PASS``（受 MAIN 绿灯凭证状态硬门）或 ``FAIL``
"""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any

import structlog
from pydantic import BaseModel, ConfigDict, Field

from hiveweave.agents.helpers.usage_flush import IncrementalUsageFlusher
from hiveweave.llm.streamer import Streamer
from hiveweave.services import verifier as verifier_svc
from hiveweave.tools.base import tool
from hiveweave.tools.helpers import get_project_id
from hiveweave.tools.result import ToolResult

log = structlog.get_logger(__name__)

VERIFIER_MAX_TOOL_ROUNDS = 80
VERIFIER_STREAM_RETRIES = 2
VERIFIER_MAX_RECOVERY_NUDGES = 3
VERIFIER_MAX_EXIT_GATE_NUDGES = 2

# Verifier 内部白名单（只查不改业务源码，不含 write/edit/patch/merge/hire/waive/send_message）
_VERIFIER_CORE_READ_TEST_TOOLS: frozenset[str] = frozenset({
    "read_file",
    "list_files",
    "grep",
    "search_files",
    "get_tasks",
    "git_worktree_list",
    "look_at_image",
    "run_tests",
    "run_smoke",
    "browse_main",
    "start_dev_server",
    "stop_dev_server",
    "lookup_dev_server",
    "assert_visual",
    "game_run_case_main",
})

_VERIFIER_LOCAL_TOOL_NAMES: frozenset[str] = frozenset({
    "verifier_bounce",
    "verifier_finish",
})


def verifier_allowed_tool_names() -> frozenset[str]:
    """返回当前宿主下 MAIN Verifier 允许调用的外部工具白名单（含动态 shell 位）。"""
    shell_tool = "bash_main"
    try:
        from hiveweave.tools.bash import _pwsh_is_effective_shell

        if _pwsh_is_effective_shell():
            shell_tool = "pwsh_main"
    except Exception as exc:
        log.debug(
            "verifier_shell_probe_failed",
            fallback_tool=shell_tool,
            error=str(exc),
        )
    return _VERIFIER_CORE_READ_TEST_TOOLS | frozenset({shell_tool})


# ── 参数模型 ────────────────────────────────────────────────

class RunVerifierParams(BaseModel):
    """Parameters for run_verifier tool."""

    model_config = ConfigDict(populate_by_name=True)

    scope: str = Field(
        description=(
            "Concise verification scope on MAIN (e.g. 'Milestone 1: S3 bucket & "
            "object CRUD API + web console')."
        ),
    )
    acceptance_criteria: list[str] = Field(
        default_factory=list,
        alias="acceptanceCriteria",
        description=(
            "Optional acceptance criteria checklist to verify against raw spec "
            "and MAIN behavior."
        ),
        json_schema_extra={"aliases": ["acceptanceCriteria", "acceptance_criteria"]},
    )
    target_task_ids: list[str] = Field(
        default_factory=list,
        alias="targetTaskIds",
        description=(
            "Optional task IDs covered by this verification milestone (helps "
            "narrow the author manifest for peer bounce)."
        ),
        json_schema_extra={"aliases": ["targetTaskIds", "target_task_ids"]},
    )
    gate_kind: str = Field(
        default="auto",
        alias="gateKind",
        description=(
            "Minimum verification evidence gate: 'auto' (default, any passing "
            "MAIN test/browser evidence), 'unit' (green test_run/service_smoke), "
            "or 'module_visual' (green browse_e2e/visual_check)."
        ),
        json_schema_extra={"aliases": ["gateKind", "gate_kind"]},
    )
    max_fix_rounds: int = Field(
        default=verifier_svc.DEFAULT_MAX_FIX_ROUNDS,
        alias="maxFixRounds",
        ge=0,
        le=verifier_svc.MAX_ALLOWED_FIX_ROUNDS,
        description=(
            "Maximum peer-to-peer author fix rounds before escalating to you "
            "(default 2, range 0-4; 0 = report-only, no auto-bounce)."
        ),
        json_schema_extra={"aliases": ["maxFixRounds", "max_fix_rounds"]},
    )


class ReplyVerifierParams(BaseModel):
    """Parameters for reply_verifier tool."""

    model_config = ConfigDict(populate_by_name=True)

    session_id: str = Field(
        ...,
        alias="sessionId",
        description="Verifier session ID copied verbatim from [VERIFIER BOUNCE].",
        json_schema_extra={"aliases": ["sessionId", "session_id"]},
    )
    summary: str = Field(
        default="",
        description="Concise summary of the fix made in your worktree and how you verified it.",
    )
    test_attestation_id: str = Field(
        default="",
        alias="testAttestationId",
        description=(
            "Fresh passing test_run attestation_id produced in your worktree "
            "after the fix (required unless cannotFixReason is provided)."
        ),
        json_schema_extra={"aliases": ["testAttestationId", "test_attestation_id"]},
    )
    cannot_fix_reason: str = Field(
        default="",
        alias="cannotFixReason",
        description=(
            "Set ONLY if this defect is a spec ambiguity, belongs to another "
            "module, or requires cross-module architecture changes — immediately "
            "escalates the session to the coordinator/CEO."
        ),
        json_schema_extra={"aliases": ["cannotFixReason", "cannot_fix_reason"]},
    )


# ── Verifier 内部工具定义（仅注入给 Verifier Streamer）──────

def _local_verifier_tool_defs() -> list[dict[str, Any]]:
    return [
        {
            "type": "function",
            "function": {
                "name": "verifier_bounce",
                "description": (
                    "Bounce a concrete, reproducible defect directly back to "
                    "the responsible module author (peer-to-peer, WITHOUT waking "
                    "the coordinator/CEO). The platform wakes the author, auto-merges "
                    "their tested fix to MAIN, and wakes you back up to re-verify. "
                    "Requires exact symptoms, reproCmd, expected, and actual."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "author": {
                            "type": "string",
                            "description": "Target author name, short_id, or agent_id from the Author Manifest.",
                        },
                        "symptoms": {
                            "type": "string",
                            "description": "Concrete observed defect symptom on MAIN.",
                        },
                        "reproCmd": {
                            "type": "string",
                            "description": "Exact command or Playwright/HTTP steps to reproduce.",
                        },
                        "expected": {
                            "type": "string",
                            "description": "Expected behavior per raw spec / acceptance criteria.",
                        },
                        "actual": {
                            "type": "string",
                            "description": "Actual failing output / status / UI state.",
                        },
                        "filesHint": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "Optional suspected file paths.",
                        },
                        "failAttestationId": {
                            "type": "string",
                            "description": "Optional failing attestation_id from your MAIN run.",
                        },
                    },
                    "required": ["author", "symptoms", "reproCmd", "expected", "actual"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "verifier_finish",
                "description": (
                    "Conclude this MAIN verification session with PASS or FAIL. "
                    "PASS is state-gated: you MUST pass fresh green MAIN "
                    "attestationIds produced by you on current MAIN HEAD. "
                    "Use FAIL when cross-module/spec ambiguity requires "
                    "coordinator/CEO intervention."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "verdict": {
                            "type": "string",
                            "enum": ["PASS", "FAIL"],
                            "description": "Final verification verdict.",
                        },
                        "summary": {
                            "type": "string",
                            "description": "Concise final report citing evidence and verified behavior.",
                        },
                        "attestationIds": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "Fresh MAIN attestation IDs supporting this verdict (required for PASS).",
                        },
                        "coverage": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "Optional list of acceptance criteria verified.",
                        },
                        "uncovered": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "Optional list of items not covered by this verification.",
                        },
                    },
                    "required": ["verdict", "summary"],
                },
            },
        },
    ]


def _build_verifier_tools() -> list[dict[str, Any]]:
    from hiveweave.agents.helpers.tools_def import _build_tool_definitions

    allowed = sorted(verifier_allowed_tool_names())
    return _build_tool_definitions(allowed) + _local_verifier_tool_defs()


# ── Verifier 系统提示词与上下文构建 ─────────────────────────

def _verifier_system_prompt(main_ws: str, gate_kind: str, max_fix_rounds: int) -> str:
    try:
        from hiveweave.prompts.qa_lead import BLACKBOX_VERIFY_DISCIPLINE

        discipline = BLACKBOX_VERIFY_DISCIPLINE.strip()
    except Exception:
        discipline = (
            "- Input source = raw spec (`instruction.md` / `REFERENCE.md`) first, "
            "not developer summaries.\n"
            "- Run assembly-level checks on MAIN via real entrypoints/clients; "
            "do not rely on unit mocks as whole-system proof.\n"
            "- For UI checks, use real viewport interactions (no forced JS click bypass).\n"
            "- Verify file-level claims directly on MAIN before reporting FAIL."
        )

    shell_hint = ""
    try:
        from hiveweave.prompts.executor import _SHELL_DIALECT_SECTION
        from hiveweave.tools.bash import _pwsh_is_effective_shell

        if _pwsh_is_effective_shell():
            shell_hint = (
                "\n\n## Shell Dialect (Windows PowerShell)\n"
                "Use `pwsh_main` (NOT `bash`/`bash_main`) with PowerShell syntax "
                "and pass `testEvidence=true` when running verification scripts "
                "so the platform stamps a MAIN `test_run` attestation.\n"
                + _SHELL_DIALECT_SECTION
            )
    except Exception as exc:
        log.debug(
            "verifier_shell_hint_probe_failed",
            error=str(exc),
        )

    return (
        "You are an independent, ephemeral MAIN Verifier. You exist solely to "
        "verify the integrated product on project MAIN and either pass it or "
        "bounce concrete defects directly to the responsible author.\n\n"
        f"## Runtime Boundaries\n"
        f"- Workspace: `{main_ws}` (project root MAIN). You are strictly READ-ONLY "
        "on repository source code and `tests/` — NEVER modify business code "
        "(a verifier reports, the author fixes). Put any temporary probe scripts "
        "under `.hiveweave/sandbox-temp/` and screenshots under `.hiveweave/reports/`.\n"
        f"- Required gate kind: `{gate_kind}`.\n"
        f"- Peer bounce budget: up to `{max_fix_rounds}` fix round(s).\n\n"
        f"## Black-Box Verification Discipline\n{discipline}\n\n"
        "## Exit Protocol (MANDATORY)\n"
        "End every verification round by calling EXACTLY ONE of:\n"
        "1. `verifier_finish(verdict='PASS', summary=..., attestationIds=[...])` — "
        "ONLY after you have fresh green MAIN attestation ID(s) on current MAIN HEAD.\n"
        "2. `verifier_bounce(author=..., symptoms=..., reproCmd=..., expected=..., "
        "actual=...)` — when you found a concrete, reproducible defect attributable "
        "to an author in the Author Manifest and fix rounds remain. This wakes the "
        "author directly without disturbing the coordinator/CEO, auto-merges their "
        "fix to MAIN, and wakes you back up to re-verify.\n"
        "3. `verifier_finish(verdict='FAIL', summary=...)` — when the issue is a "
        "spec ambiguity, cross-module architectural conflict, or unattributable "
        "blocker that requires coordinator/CEO intervention."
        + shell_hint
    )


def _format_author_manifest(manifest: list[dict[str, Any]]) -> str:
    if not manifest:
        return "(No active code authors found — use verifier_finish(FAIL) to escalate defects.)"
    lines: list[str] = []
    for m in manifest:
        files = ", ".join((m.get("files_changed") or [])[:12]) or "(no recorded files)"
        titles = "; ".join((m.get("task_titles") or [])[:5]) or "(none)"
        lines.append(
            f"- **{m.get('name')}** (short_id=`{m.get('short_id') or '-'}`, "
            f"id=`{m.get('agent_id')}`, role=`{m.get('role')}`)\n"
            f"  - Tasks: {titles}\n"
            f"  - Files: {files}"
        )
    return "\n".join(lines)


def _build_initial_verifier_user_msg(
    *,
    session: dict[str, Any],
    raw_spec: str,
    main_head: str | None,
) -> str:
    ac = session.get("acceptance_criteria") or []
    ac_block = (
        "\n".join(f"- {item}" for item in ac)
        if ac
        else "(No extra AC provided — derive black-box checklist directly from Raw Spec.)"
    )
    manifest_block = _format_author_manifest(session.get("author_manifest") or [])
    history = session.get("history") or []
    hist_block = ""
    if history:
        hist_lines = [json.dumps(h, ensure_ascii=False) for h in history[-10:]]
        hist_block = "\n\n## Prior Session History (Recovered)\n" + "\n".join(hist_lines)

    return (
        f"## Verification Assignment\n"
        f"- Session ID: `{session['id']}`\n"
        f"- Scope: {session['scope']}\n"
        f"- Gate Kind: `{session['gate_kind']}`\n"
        f"- Current MAIN HEAD: `{(main_head or 'unknown')[:12]}`\n"
        f"- Peer Fix Rounds: `{session['round_num']}/{session['max_fix_rounds']}`\n\n"
        f"## Acceptance Criteria\n{ac_block}\n\n"
        f"## Author Manifest (Peer Bounce Targets)\n{manifest_block}\n\n"
        f"## Authoritative Raw Spec (Direct from MAIN)\n{raw_spec}"
        + hist_block
    )


def _format_bounce_message(
    *,
    session_id: str,
    round_num: int,
    max_fix_rounds: int,
    packet: dict[str, Any],
) -> str:
    files = packet.get("files_hint") or []
    files_line = f"\nSuspected files: {', '.join(files)}" if files else ""
    att = packet.get("fail_attestation_id") or ""
    att_line = f"\nFailing MAIN attestation: `{att}`" if att else ""
    return (
        f"[VERIFIER BOUNCE · round {round_num}/{max_fix_rounds}] "
        f"session_id={session_id}\n"
        f"MAIN 独立验收发现可复现缺陷，现点对点退回你直接修复（未惊动中层/CEO）：\n"
        f"- Symptoms: {packet.get('symptoms')}\n"
        f"- Repro: {packet.get('repro_cmd')}\n"
        f"- Expected: {packet.get('expected')}\n"
        f"- Actual: {packet.get('actual')}"
        f"{files_line}{att_line}\n\n"
        "NEXT ACTION:\n"
        "1. 在你自己的 worktree 修复问题（若落后 MAIN 先 `git_worktree_sync`）；\n"
        "2. 跑通相关单测拿到绿灯 `test_run` 凭证，并 `git_worktree_checkpoint` 提交；\n"
        f"3. 调用 `reply_verifier(sessionId='{session_id}', summary='...', "
        "testAttestationId='<绿灯凭证id>')`——平台会自动无冲突合入 MAIN 并唤醒 Verifier 复测；\n"
        "4. 若属需求歧义 / 非本模块问题 / 需跨模块改架构，传 `cannotFixReason` 立即升级给统筹者。\n"
        "不要私发消息通知 Coordinator 或 CEO。"
    )


def _format_terminal_report(
    session: dict[str, Any],
    *,
    verdict: str,
    summary: str,
    attestation_ids: list[str] | None = None,
    coverage: list[str] | None = None,
    uncovered: list[str] | None = None,
    reason: str | None = None,
) -> str:
    history = session.get("history") or []
    merged_commits = [
        str(h.get("merge_sha"))[:12]
        for h in history
        if isinstance(h, dict) and h.get("merge_sha")
    ]
    bounces = [
        f"r{h.get('round')}:{h.get('author_name')}"
        for h in history
        if isinstance(h, dict) and h.get("event") == "bounce"
    ]
    lines = [
        f"session_id={session['id']} verdict={verdict} scope={session['scope']}",
        f"MAIN HEAD: {(session.get('verified_commit_sha') or session.get('baseline_commit_sha') or 'unknown')[:12]} "
        f"(baseline={(session.get('baseline_commit_sha') or 'unknown')[:12]})",
        f"Peer fix rounds: {session.get('round_num', 0)}/{session.get('max_fix_rounds', 0)}"
        + (f" ({', '.join(bounces)})" if bounces else ""),
    ]
    if merged_commits:
        lines.append(f"Auto-merged fix commits on MAIN: {', '.join(merged_commits)}")
    if attestation_ids:
        lines.append(f"Attestations: {', '.join(attestation_ids)}")
    if reason:
        lines.append(f"Escalation reason: {reason}")
    lines.append(f"\nSummary:\n{summary}")
    if coverage:
        lines.append("\nVerified coverage:\n" + "\n".join(f"- {c}" for c in coverage[:20]))
    if uncovered:
        lines.append("\nUncovered:\n" + "\n".join(f"- {u}" for u in uncovered[:20]))
    return "\n".join(lines)


# ── Verifier 工具调用拦截器 ──────────────────────────────────

def _make_verifier_tool_callback(
    *,
    project_id: str,
    session_id: str,
    caller_id: str,
    verifier_agent_id: str,
    main_ws: str,
    gate_kind: str,
    max_fix_rounds: int,
    author_manifest: list[dict[str, Any]],
    executor: Any,
    allowed_tools: frozenset[str],
    decision_box: dict[str, Any],
):
    async def callback(tool_name: str, arguments: str, tool_call_id: str) -> dict[str, Any]:
        try:
            args = json.loads(arguments) if arguments else {}
        except json.JSONDecodeError:
            args = {}

        if tool_name == "verifier_bounce":
            return await _handle_local_bounce(
                project_id=project_id,
                session_id=session_id,
                caller_id=caller_id,
                max_fix_rounds=max_fix_rounds,
                author_manifest=author_manifest,
                args=args,
                tool_call_id=tool_call_id,
                decision_box=decision_box,
            )

        if tool_name == "verifier_finish":
            return await _handle_local_finish(
                project_id=project_id,
                verifier_agent_id=verifier_agent_id,
                main_ws=main_ws,
                gate_kind=gate_kind,
                args=args,
                tool_call_id=tool_call_id,
                decision_box=decision_box,
            )

        if tool_name not in allowed_tools:
            return {
                "role": "tool",
                "content": (
                    f"[Tool Error] '{tool_name}' is not in the MAIN Verifier "
                    "read/test whitelist. A verifier reports defects via "
                    "`verifier_bounce` or concludes via `verifier_finish`."
                ),
                "tool_call_id": tool_call_id,
                "success": False,
                "blocked": True,
            }

        try:
            result = await executor.execute(
                verifier_agent_id,
                tool_name,
                args,
                main_ws,
                main_ws,
            )
        except Exception as e:
            return {
                "role": "tool",
                "content": f"[Tool Error] {tool_name}: {type(e).__name__}: {e}",
                "tool_call_id": tool_call_id,
                "success": False,
            }
        content = result.get("output") or result.get("error") or "(empty)"
        return {
            "role": "tool",
            "content": str(content),
            "tool_call_id": tool_call_id,
            "success": bool(result.get("success", True)),
            "blocked": bool(result.get("blocked")),
        }

    return callback


async def _handle_local_bounce(
    *,
    project_id: str,
    session_id: str,
    caller_id: str,
    max_fix_rounds: int,
    author_manifest: list[dict[str, Any]],
    args: dict[str, Any],
    tool_call_id: str,
    decision_box: dict[str, Any],
) -> dict[str, Any]:
    author_ref = str(args.get("author") or "").strip()
    symptoms = str(args.get("symptoms") or "").strip()
    repro_cmd = str(args.get("reproCmd") or args.get("repro_cmd") or "").strip()
    expected = str(args.get("expected") or "").strip()
    actual = str(args.get("actual") or "").strip()
    files_hint = args.get("filesHint") or args.get("files_hint") or []
    if isinstance(files_hint, str):
        files_hint = [files_hint]
    fail_att = str(
        args.get("failAttestationId") or args.get("fail_attestation_id") or ""
    ).strip()

    missing = [
        k for k, v in (
            ("author", author_ref),
            ("symptoms", symptoms),
            ("reproCmd", repro_cmd),
            ("expected", expected),
            ("actual", actual),
        )
        if not v
    ]
    if missing:
        return {
            "role": "tool",
            "content": (
                f"verifier_bounce rejected: missing required field(s) {missing}. "
                "Every bounce must carry concrete symptoms, reproCmd, expected, and actual."
            ),
            "tool_call_id": tool_call_id,
            "success": False,
            "end_turn": False,
        }

    matched, err = await verifier_svc.resolve_bounce_author(
        project_id, author_ref, author_manifest
    )
    if err or not matched:
        return {
            "role": "tool",
            "content": err or f"Unknown bounce target: {author_ref!r}",
            "tool_call_id": tool_call_id,
            "success": False,
            "end_turn": False,
        }

    packet = {
        "author_id": matched["id"],
        "author_name": matched.get("name") or matched["id"][:8],
        "symptoms": symptoms,
        "repro_cmd": repro_cmd,
        "expected": expected,
        "actual": actual,
        "files_hint": [str(f) for f in files_hint if str(f).strip()][:15],
        "fail_attestation_id": fail_att,
    }

    # 防止自等待死锁：如果归因作者恰是等待本 Verifier 的 caller_id 本人，直接升级交还
    if str(matched["id"]) == str(caller_id):
        decision_box.clear()
        decision_box.update({
            "action": "escalate",
            "reason": (
                f"归因作者（{packet['author_name']}）即本验收发起方本身，"
                "已直接交还统筹者/发起方修复（避免自等死锁）。"
            ),
            "summary": (
                f"Defect attributed to caller ({packet['author_name']}):\n"
                f"- Symptoms: {symptoms}\n- Repro: {repro_cmd}\n"
                f"- Expected: {expected}\n- Actual: {actual}"
            ),
            "attestation_ids": [fail_att] if fail_att else [],
        })
        return {
            "role": "tool",
            "content": "STOP: target author is the caller; escalating directly.",
            "tool_call_id": tool_call_id,
            "success": True,
            "end_turn": True,
        }

    session = await verifier_svc.get_session(project_id, session_id)
    current_round = int((session or {}).get("round_num") or 0)
    if current_round >= max_fix_rounds:
        decision_box.clear()
        decision_box.update({
            "action": "escalate",
            "reason": (
                f"点对点返修已达上限（{current_round}/{max_fix_rounds} 轮），"
                f"最新缺陷仍指向 {packet['author_name']}，自动升级给统筹者介入。"
            ),
            "summary": (
                f"Unresolved defect after {current_round} peer fix round(s):\n"
                f"- Author: {packet['author_name']}\n"
                f"- Symptoms: {symptoms}\n- Repro: {repro_cmd}\n"
                f"- Expected: {expected}\n- Actual: {actual}"
            ),
            "attestation_ids": [fail_att] if fail_att else [],
        })
        return {
            "role": "tool",
            "content": (
                f"STOP: max_fix_rounds ({max_fix_rounds}) reached. Escalating "
                "to coordinator/CEO with your full repro packet."
            ),
            "tool_call_id": tool_call_id,
            "success": True,
            "end_turn": True,
        }

    decision_box.clear()
    decision_box.update({
        "action": "bounce",
        "author": matched,
        "packet": packet,
    })
    return {
        "role": "tool",
        "content": (
            f"STOP: bounce queued to {packet['author_name']} "
            f"(round {current_round + 1}/{max_fix_rounds}). Suspending "
            "until the author fixes and auto-merges to MAIN."
        ),
        "tool_call_id": tool_call_id,
        "success": True,
        "end_turn": True,
    }


async def _handle_local_finish(
    *,
    project_id: str,
    verifier_agent_id: str,
    main_ws: str,
    gate_kind: str,
    args: dict[str, Any],
    tool_call_id: str,
    decision_box: dict[str, Any],
) -> dict[str, Any]:
    verdict = str(args.get("verdict") or "").strip().upper()
    summary = str(args.get("summary") or "").strip()
    aids = args.get("attestationIds") or args.get("attestation_ids") or []
    if isinstance(aids, str):
        aids = [aids]
    aids = [str(a).strip() for a in aids if str(a).strip()]
    coverage = [str(c) for c in (args.get("coverage") or []) if str(c).strip()]
    uncovered = [str(u) for u in (args.get("uncovered") or []) if str(u).strip()]

    if verdict not in ("PASS", "FAIL"):
        return {
            "role": "tool",
            "content": "verifier_finish rejected: verdict must be 'PASS' or 'FAIL'.",
            "tool_call_id": tool_call_id,
            "success": False,
            "end_turn": False,
        }
    if not summary:
        return {
            "role": "tool",
            "content": "verifier_finish rejected: non-empty summary is required.",
            "tool_call_id": tool_call_id,
            "success": False,
            "end_turn": False,
        }

    commit_sha: str | None = None
    if verdict == "PASS":
        ok, err, commit_sha = await verifier_svc.validate_verifier_pass(
            project_id,
            verifier_agent_id=verifier_agent_id,
            main_ws=main_ws,
            gate_kind=gate_kind,
            attestation_ids=aids,
        )
        if not ok:
            return {
                "role": "tool",
                "content": err,
                "tool_call_id": tool_call_id,
                "success": False,
                "end_turn": False,
            }
    else:
        commit_sha = await verifier_svc.get_main_head_sha(main_ws)

    decision_box.clear()
    decision_box.update({
        "action": "finish",
        "verdict": verdict,
        "summary": summary,
        "attestation_ids": aids,
        "coverage": coverage,
        "uncovered": uncovered,
        "commit_sha": commit_sha,
    })
    return {
        "role": "tool",
        "content": f"STOP: verification concluded ({verdict}). Delivering report to caller.",
        "tool_call_id": tool_call_id,
        "success": True,
        "end_turn": True,
    }


# ── Verifier 主循环（支持多轮点对点打回与重启续跑）──────────

async def _resolve_verifier_model_config() -> dict[str, Any] | None:
    from hiveweave.services.model import ModelService

    ms = ModelService()
    cfg = await ms.resolve_model(tier="qa")
    if cfg:
        return cfg
    cfg = await ms.resolve_model(tier="management")
    if cfg:
        return cfg
    active = await ms.list_active()
    return active[-1] if active else None


def _append_stream_history(
    messages: list[dict[str, Any]],
    stream_res: dict[str, Any],
) -> None:
    """将单次 stream 产出的完整 tool/assistant 轮次安全并入 messages（剥除侧信道 round 字段）。"""
    turn_msgs = stream_res.get("tool_turn_messages")
    if isinstance(turn_msgs, list) and turn_msgs:
        for msg in turn_msgs:
            if not isinstance(msg, dict):
                continue
            cleaned = {k: v for k, v in msg.items() if k != "round"}
            messages.append(cleaned)
        return
    content = str(stream_res.get("content") or "").strip()
    if content:
        messages.append({"role": "assistant", "content": content})


class _VerifierUsageAgentStub:
    """供 IncrementalUsageFlusher 复用的轻量主体（保持 llm_usage.agent_id=caller_id）。"""

    def __init__(self, *, agent_id: str, project_id: str) -> None:
        self.id = agent_id
        self.project_id = project_id
        self._current_run_id: str | None = None
        self._current_task_id: str | None = None
        self._pending_usage: list[dict[str, Any]] = []
        self._run_saw_stream_chunk = False
        self._usage_flushed_run_id: str | None = None


class _VerifierUsageFlusher(IncrementalUsageFlusher):
    """P1-2 (mattermost-clone_03): MAIN Verifier 逐轮增量落账器。

    复用 IncrementalUsageFlusher 的游标、串行锁、asyncio.shield 与零双计契约，
    但以 ``request_type="verifier"`` 落库，避免 Verifier 中途重启/取消蒸发所有已跑轮次。
    """

    def __init__(
        self,
        *,
        caller_id: str,
        project_id: str,
        model_config: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(
            _VerifierUsageAgentStub(agent_id=caller_id, project_id=project_id),
            model_config,
        )
        self._flushed_count: int = 0
        self._total_round_offset: int = 0

    async def flush_pending(self) -> int:
        async with self._lock:
            agent = self._agent
            pending: list[dict[str, Any]] = getattr(agent, "_pending_usage", None) or []
            start: int = int(self._flushed_count)
            if start >= len(pending):
                return 0
            batch = list(pending[start:])
            round_offset = self._total_round_offset
            # 先推进游标再落库，防重入/中断双计（与 IncrementalUsageFlusher 同契约）
            self._flushed_count = start + len(batch)
            self._total_round_offset = round_offset + len(batch)
            try:
                from hiveweave.services.token_meter import token_meter

                mc = self._model_config
                await asyncio.shield(
                    token_meter.record_rounds(
                        agent_id=agent.id,
                        project_id=agent.project_id,
                        run_id=None,
                        task_id=None,
                        rounds=batch,
                        model_id=mc.get("model_id"),
                        provider=mc.get("provider_type"),
                        request_type="verifier",
                        round_offset=round_offset,
                    )
                )
            except Exception as exc:  # noqa: BLE001 — 落库失败绝不杀主流程
                log.warning(
                    "verifier_token_meter_failed",
                    agent_id=agent.id,
                    error=str(exc),
                )
            return len(batch)


async def _run_verifier_loop(
    *,
    project_id: str,
    session_id: str,
    caller_id: str,
    main_ws: str,
    tool_executor: Any,
    initial_resume: dict[str, Any] | None = None,
) -> tuple[bool, str, Any]:
    """执行 MAIN 临时 Verifier 多轮闭环，返回 offturn ``(ok, payload, OFFTURN_STATE)``。"""
    from hiveweave.services.agent_router import agent_router
    from hiveweave.services.inbox import InboxService
    from hiveweave.services.offturn import OFFTURN_STATE

    session = await verifier_svc.get_session(project_id, session_id)
    if not session:
        return (
            False,
            f"Verifier session {session_id} not found.",
            OFFTURN_STATE.VERIFIER_FAIL,
        )

    vid = verifier_svc.make_verifier_agent_id(session_id)
    agent_router.register_transient(vid, project_id)
    usage_flusher: _VerifierUsageFlusher | None = None

    try:
        model_config = await _resolve_verifier_model_config()
        if not model_config:
            err = "No active model configured for 'qa' (or fallback 'management') tier."
            await verifier_svc.finalize_session(
                project_id,
                session_id,
                status="failed",
                verdict="FAIL",
                summary=err,
            )
            return False, err, OFFTURN_STATE.VERIFIER_FAIL

        usage_flusher = _VerifierUsageFlusher(
            caller_id=caller_id,
            project_id=project_id,
            model_config=model_config,
        )

        raw_spec = await verifier_svc.load_raw_spec_anchors(main_ws, project_id)
        main_head = await verifier_svc.get_main_head_sha(main_ws)
        gate_kind = str(session.get("gate_kind") or "auto")
        max_fix_rounds = int(session.get("max_fix_rounds") or 0)
        author_manifest = list(session.get("author_manifest") or [])

        messages: list[dict[str, Any]] = [
            {
                "role": "system",
                "content": _verifier_system_prompt(main_ws, gate_kind, max_fix_rounds),
            },
            {
                "role": "user",
                "content": _build_initial_verifier_user_msg(
                    session=session, raw_spec=raw_spec, main_head=main_head
                ),
            },
        ]
        if initial_resume:
            messages.append({
                "role": "user",
                "content": _build_reverify_user_msg(
                    session=session, resume=initial_resume, main_head=main_head
                ),
            })

        allowed_tools = verifier_allowed_tool_names()
        tools = _build_verifier_tools()
        recovery_nudges = 0

        while True:
            decision_box: dict[str, Any] = {}
            exit_gate_nudges = 0
            on_tool_call = _make_verifier_tool_callback(
                project_id=project_id,
                session_id=session_id,
                caller_id=caller_id,
                verifier_agent_id=vid,
                main_ws=main_ws,
                gate_kind=gate_kind,
                max_fix_rounds=max_fix_rounds,
                author_manifest=author_manifest,
                executor=tool_executor,
                allowed_tools=allowed_tools,
                decision_box=decision_box,
            )

            async def _verifier_exit_gate(
                _tool_history: list[dict],
                _box: dict[str, Any] = decision_box,
            ) -> str | None:
                nonlocal exit_gate_nudges
                if _box.get("action") is not None:
                    return None
                if exit_gate_nudges >= VERIFIER_MAX_EXIT_GATE_NUDGES:
                    return None
                exit_gate_nudges += 1
                return (
                    "You ended with plain text without calling `verifier_finish` or "
                    "`verifier_bounce`. A MAIN Verifier MUST conclude by invoking either "
                    "`verifier_finish(verdict='PASS', summary=..., attestationIds=[...])` "
                    "/ `verifier_finish(verdict='FAIL', summary=...)` or "
                    "`verifier_bounce(...)`. Continue verification or call one of those "
                    "tools right now."
                )

            streamer = Streamer(max_tool_rounds=VERIFIER_MAX_TOOL_ROUNDS)
            stream_res: dict[str, Any] = {}
            for attempt in range(VERIFIER_STREAM_RETRIES + 1):
                try:
                    stream_res = await streamer.stream(
                        agent_id=vid,
                        messages=messages,
                        model_config=model_config,
                        tools=tools,
                        on_tool_call=on_tool_call,
                        max_tool_rounds=VERIFIER_MAX_TOOL_ROUNDS,
                        usage_sink=usage_flusher.on_usage,
                        exit_gate_check=_verifier_exit_gate,
                    )
                except Exception as exc:
                    stream_res = {"status": "error", "error": f"{type(exc).__name__}: {exc}"}
                # 每批 stream 返回即排空本批在途/尾部增量落库（防重启丢账、零双计）
                await usage_flusher.flush_and_drain(clear=True)
                if stream_res.get("status") == "ok" or attempt >= VERIFIER_STREAM_RETRIES:
                    break
                await asyncio.sleep(2.0 * (attempt + 1))

            action = decision_box.get("action")

            if action == "finish":
                verdict = str(decision_box["verdict"])
                summary = str(decision_box["summary"])
                aids = list(decision_box.get("attestation_ids") or [])
                commit_sha = decision_box.get("commit_sha")
                term_status = "passed" if verdict == "PASS" else "failed"
                updated = await verifier_svc.finalize_session(
                    project_id,
                    session_id,
                    status=term_status,
                    verdict=verdict,
                    summary=summary,
                    attestation_ids=aids,
                    verified_commit_sha=commit_sha,
                    extra_history={"event": f"finish_{term_status}", "attestation_ids": aids},
                )
                report = _format_terminal_report(
                    updated or session,
                    verdict=verdict,
                    summary=summary,
                    attestation_ids=aids,
                    coverage=decision_box.get("coverage"),
                    uncovered=decision_box.get("uncovered"),
                )
                if verdict == "PASS":
                    return True, report, OFFTURN_STATE.VERIFIER_PASS
                return False, report, OFFTURN_STATE.VERIFIER_FAIL

            if action == "escalate":
                reason = str(decision_box.get("reason") or "Escalated to caller.")
                summary = str(decision_box.get("summary") or reason)
                aids = list(decision_box.get("attestation_ids") or [])
                cur_head = await verifier_svc.get_main_head_sha(main_ws)
                updated = await verifier_svc.finalize_session(
                    project_id,
                    session_id,
                    status="escalated",
                    verdict="FAIL",
                    summary=summary,
                    attestation_ids=aids,
                    verified_commit_sha=cur_head,
                    extra_history={"event": "escalated", "reason": reason},
                )
                report = _format_terminal_report(
                    updated or session,
                    verdict="FAIL",
                    summary=summary,
                    attestation_ids=aids,
                    reason=reason,
                )
                return False, report, OFFTURN_STATE.VERIFIER_ESCALATED

            if action == "bounce":
                matched_author = decision_box["author"]
                packet = decision_box["packet"]
                timeout_ms = verifier_svc.get_bounce_timeout_ms()
                deadline_ms = int(time.time() * 1000) + timeout_ms

                # 先挂 Event 再落库发信，消除作者极速回复的竞态窗口
                wake_ev = verifier_svc.register_wake_waiter(session_id)
                updated = await verifier_svc.record_bounce(
                    project_id,
                    session_id,
                    author_id=str(matched_author["id"]),
                    author_name=str(packet["author_name"]),
                    bounce_packet=packet,
                    bounce_deadline_at=deadline_ms,
                )
                if not updated:
                    return (
                        False,
                        f"Failed to persist bounce state for session {session_id}.",
                        OFFTURN_STATE.VERIFIER_FAIL,
                    )
                session = updated
                round_num = int(session.get("round_num") or 1)
                bounce_msg = _format_bounce_message(
                    session_id=session_id,
                    round_num=round_num,
                    max_fix_rounds=max_fix_rounds,
                    packet=packet,
                )

                # 直接向作者投递（platform trusted channel，不唤醒 caller_id）
                await InboxService().send_message(
                    from_agent_id="system",
                    to_agent_id=str(matched_author["id"]),
                    message=bounce_msg,
                    message_type="system",
                    priority="high",
                    wake=True,
                    idempotency_key=f"verifier-bounce:{session_id}:r{round_num}",
                )
                log.info(
                    "verifier_bounced_to_author",
                    project_id=project_id,
                    session_id=session_id,
                    round_num=round_num,
                    author_id=matched_author["id"],
                    author_name=packet["author_name"],
                )

                # 把本轮 bounce 结论留在 Verifier 对话上下文（保暖前缀缓存）
                messages.append({
                    "role": "assistant",
                    "content": (
                        f"[Round {round_num} bounce sent to {packet['author_name']}] "
                        f"Symptoms: {packet['symptoms']} | Repro: {packet['repro_cmd']}"
                    ),
                })

                # 零 token 休眠，等待 reply_verifier 或超时
                try:
                    await asyncio.wait_for(
                        wake_ev.wait(), timeout=max(1.0, timeout_ms / 1000.0)
                    )
                except asyncio.TimeoutError:
                    reason = (
                        f"作者 {packet['author_name']} 在第 {round_num} 轮点对点打回"
                        f"超过 {int(timeout_ms / 60000)} 分钟未调用 reply_verifier，自动升级。"
                    )
                    cur_head = await verifier_svc.get_main_head_sha(main_ws)
                    esc = await verifier_svc.finalize_session(
                        project_id,
                        session_id,
                        status="escalated",
                        verdict="FAIL",
                        summary=reason,
                        verified_commit_sha=cur_head,
                        extra_history={
                            "event": "bounce_timeout",
                            "author_id": matched_author["id"],
                        },
                    )
                    report = _format_terminal_report(
                        esc or session,
                        verdict="FAIL",
                        summary=reason,
                        reason=reason,
                    )
                    return False, report, OFFTURN_STATE.VERIFIER_ESCALATED

                resume = verifier_svc.pop_resume_payload(session_id) or {}
                r_act = str(resume.get("action") or "")
                latest_session = await verifier_svc.get_session(project_id, session_id) or session
                session = latest_session

                if r_act in ("cannot_fix", "timeout_escalated"):
                    reason = str(resume.get("reason") or "Author escalated bounce.")
                    report = _format_terminal_report(
                        session,
                        verdict="FAIL",
                        summary=reason,
                        reason=reason,
                    )
                    return False, report, OFFTURN_STATE.VERIFIER_ESCALATED

                if r_act == "reverify":
                    recovery_nudges = 0
                    new_head = await verifier_svc.get_main_head_sha(main_ws)
                    messages.append({
                        "role": "user",
                        "content": _build_reverify_user_msg(
                            session=session, resume=resume, main_head=new_head
                        ),
                    })
                    continue

                # 未知唤醒负载 → 安全升级
                reason = f"Unexpected verifier wake payload: {r_act!r}"
                esc = await verifier_svc.finalize_session(
                    project_id,
                    session_id,
                    status="escalated",
                    verdict="FAIL",
                    summary=reason,
                )
                return (
                    False,
                    _format_terminal_report(esc or session, verdict="FAIL", summary=reason, reason=reason),
                    OFFTURN_STATE.VERIFIER_ESCALATED,
                )

            # Verifier 在 stall_break 或纯文本退出时未调用协议收口工具：
            # 保留本批验证历史（保暖前缀）并给予有限次续跑/收口机会，避免
            # 2 轮工具探针失败或护栏拒绝就把整个 Verifier 成果直接作废。
            if (
                stream_res.get("status") == "ok"
                and not stream_res.get("budget_exhausted")
                and recovery_nudges < VERIFIER_MAX_RECOVERY_NUDGES
            ):
                recovery_nudges += 1
                _append_stream_history(messages, stream_res)
                is_stall = bool(stream_res.get("stall_break"))
                stall_reason = str(stream_res.get("stall_reason") or "unknown")
                if is_stall:
                    nudge_text = (
                        f"[VERIFIER RECOVERY {recovery_nudges}/{VERIFIER_MAX_RECOVERY_NUDGES}] "
                        f"Your previous tool batch paused due to stall_break (reason={stall_reason}). "
                        "Your earlier verification progress is preserved. Do NOT repeat the failing "
                        "or blocked command — switch to a different verification approach (for server "
                        "lifecycle prefer `start_dev_server`/`stop_dev_server` or a self-contained "
                        "pytest/python runner), OR conclude immediately via `verifier_bounce(...)` "
                        "(if you found a reproducible author defect) or `verifier_finish(verdict='PASS'|'FAIL')`."
                    )
                else:
                    nudge_text = (
                        f"[VERIFIER RECOVERY {recovery_nudges}/{VERIFIER_MAX_RECOVERY_NUDGES}] "
                        "You stopped without calling `verifier_finish` or `verifier_bounce`. "
                        "Continue verification if needed, or conclude now by calling "
                        "`verifier_finish(verdict='PASS'|'FAIL', ...)` or `verifier_bounce(...)`."
                    )
                messages.append({"role": "user", "content": nudge_text})
                log.info(
                    "verifier_loop_recovery_nudge",
                    project_id=project_id,
                    session_id=session_id,
                    recovery_nudge=recovery_nudges,
                    stall_break=is_stall,
                    stall_reason=stall_reason if is_stall else None,
                )
                continue

            # Verifier 未调用 verifier_bounce 或 verifier_finish 即退出（流错误/预算耗尽/续跑耗尽）
            if stream_res.get("error"):
                err_detail = str(stream_res["error"])
            elif stream_res.get("budget_exhausted"):
                err_detail = "Verifier hit turn budget before concluding."
            elif stream_res.get("stall_break"):
                err_detail = (
                    f"Verifier stopped after stall_break "
                    f"(reason={stream_res.get('stall_reason') or 'unknown'}) "
                    "without calling verifier_finish or verifier_bounce."
                )
            else:
                err_detail = (
                    "Verifier ended without calling verifier_finish or verifier_bounce."
                )
            cur_head = await verifier_svc.get_main_head_sha(main_ws)
            failed = await verifier_svc.finalize_session(
                project_id,
                session_id,
                status="failed",
                verdict="FAIL",
                summary=err_detail,
                verified_commit_sha=cur_head,
                extra_history={"event": "runner_aborted", "error": err_detail[:400]},
            )
            report = _format_terminal_report(
                failed or session,
                verdict="FAIL",
                summary=err_detail,
            )
            return False, report, OFFTURN_STATE.VERIFIER_FAIL

    except asyncio.CancelledError:
        if usage_flusher is not None:
            try:
                await asyncio.shield(usage_flusher.flush_and_drain(clear=True))
            except Exception as flush_exc:
                log.warning(
                    "verifier_cancel_usage_flush_failed",
                    project_id=project_id,
                    session_id=session_id,
                    error=str(flush_exc),
                )
        try:
            await verifier_svc.finalize_session(
                project_id,
                session_id,
                status="cancelled",
                verdict=None,
                summary="Verifier session cancelled (project stop / shutdown).",
                extra_history={"event": "cancelled"},
            )
        except Exception as exc:
            log.warning(
                "verifier_cancel_finalize_failed",
                project_id=project_id,
                session_id=session_id,
                error=str(exc),
            )
        raise
    finally:
        if usage_flusher is not None:
            try:
                await asyncio.shield(usage_flusher.flush_and_drain(clear=True))
            except Exception as flush_exc:
                log.warning(
                    "verifier_finally_usage_flush_failed",
                    project_id=project_id,
                    session_id=session_id,
                    error=str(flush_exc),
                )
        verifier_svc.clear_wake_waiter(session_id)
        agent_router.unregister_transient(vid)


def _build_reverify_user_msg(
    *,
    session: dict[str, Any],
    resume: dict[str, Any],
    main_head: str | None,
) -> str:
    rem = max(0, int(session.get("max_fix_rounds") or 0) - int(session.get("round_num") or 0))
    diff_stat = str(resume.get("diff_stat") or "").strip()
    diff_block = f"\n\n### MAIN Diff Stat\n```\n{diff_stat}\n```" if diff_stat else ""
    return (
        f"## Author Fix Landed on MAIN — Re-Verify Now\n"
        f"- Author: {resume.get('author_name') or 'author'}\n"
        f"- Merged MAIN HEAD: `{(main_head or resume.get('merge_sha') or 'unknown')[:12]}`\n"
        f"- Author test_run attestation: `{resume.get('test_attestation_id') or '-'}`\n"
        f"- Fix Summary: {resume.get('summary') or '(none)'}\n"
        f"- Remaining peer bounce rounds: `{rem}`"
        f"{diff_block}\n\n"
        "Re-run the previously failing repro AND regression checks on the updated MAIN. "
        "Remember: old attestations from the previous commit are now stale — produce fresh "
        "green MAIN attestation(s) on the new HEAD before calling `verifier_finish(verdict='PASS')`."
    )


def _default_tool_executor() -> Any:
    from hiveweave.services.approval import ApprovalService
    from hiveweave.services.permission import permission_service
    from hiveweave.tools.executor import ToolExecutor

    return ToolExecutor(permission_service, ApprovalService())


# ── 公开工具 1：run_verifier ────────────────────────────────

@tool(
    "run_verifier",
    "Launch an independent, ephemeral MAIN Verifier (uses 'qa' model tier, "
    "read-only on business source code, zero standing org node). Verifies the "
    "integrated MAIN product directly against raw spec (`instruction.md` / "
    "`REFERENCE.md`) and acceptance criteria. On attributable defects, the "
    "Verifier bounces directly to the responsible author, auto-merges their "
    "tested fix to MAIN, and re-verifies — WITHOUT waking you until final "
    "[VERIFIER PASS], [VERIFIER FAIL], or [VERIFIER ESCALATED]. CEO / "
    "coordinators only.",
    requires_workspace=False,
    security_level="standard",
)
async def run_verifier_tool(
    params: RunVerifierParams, agent_id: str, workspace: str, ctx=None
) -> ToolResult:
    from hiveweave.agents.supervisor import agent_manager
    from hiveweave.services.offturn import (
        build_waiting_on,
        next_action_waiting,
        start_offturn_job,
    )
    from hiveweave.services.worktree_review import project_main_workspace

    scope = (params.scope or "").strip()
    if not scope:
        return ToolResult.err("run_verifier requires a non-empty 'scope'.")

    gate_kind = (params.gate_kind or "auto").strip().lower()
    if gate_kind not in verifier_svc.VALID_GATE_KINDS:
        return ToolResult.err(
            f"run_verifier invalid gateKind={gate_kind!r}; expected one of "
            f"{sorted(verifier_svc.VALID_GATE_KINDS)}."
        )

    project_id = await get_project_id(agent_id)
    if not project_id:
        return ToolResult.err(f"Agent {agent_id} has no project.")

    main_ws = await project_main_workspace(project_id)
    if not main_ws:
        return ToolResult.err("Cannot resolve project MAIN workspace for run_verifier.")

    parent = agent_manager.get_agent(agent_id)
    if parent is not None and getattr(parent, "_tool_executor", None) is not None:
        tool_executor = parent._tool_executor
    else:
        tool_executor = _default_tool_executor()

    manifest = await verifier_svc.build_author_manifest(
        project_id, target_task_ids=params.target_task_ids or None
    )
    baseline_sha = await verifier_svc.get_main_head_sha(main_ws)

    session, err = await verifier_svc.create_session(
        project_id=project_id,
        caller_id=agent_id,
        scope=scope,
        gate_kind=gate_kind,
        acceptance_criteria=params.acceptance_criteria,
        target_task_ids=params.target_task_ids,
        author_manifest=manifest,
        baseline_commit_sha=baseline_sha,
        max_fix_rounds=params.max_fix_rounds,
    )
    if err or not session:
        return ToolResult.err(err or "Failed to create verifier session.")

    session_id = str(session["id"])

    async def _work() -> tuple:
        return await _run_verifier_loop(
            project_id=project_id,
            session_id=session_id,
            caller_id=agent_id,
            main_ws=main_ws,
            tool_executor=tool_executor,
        )

    job_id = start_offturn_job(
        kind="verifier",
        agent_id=agent_id,
        project_id=project_id,
        worktree=main_ws,
        work=_work,
    )
    await verifier_svc.set_session_job_id(project_id, session_id, job_id)
    waiting_on = build_waiting_on(job_id, None, agent_id=agent_id)

    return ToolResult.ok(
        f"MAIN Verifier started off-turn (session_id={session_id}, job={job_id}, "
        f"gateKind={gate_kind}, maxFixRounds={session['max_fix_rounds']}, "
        f"authors={len(manifest)}). "
        f"{next_action_waiting(waiting_on)} "
        "Any peer fix bounces with authors run automatically without waking you; "
        "you will be woken once with [VERIFIER PASS], [VERIFIER FAIL], or "
        "[VERIFIER ESCALATED].",
        session_id=session_id,
        job_id=job_id,
        waiting_on=waiting_on,
    )


# ── 公开工具 2：reply_verifier ──────────────────────────────

async def _resolve_session_by_id_or_prefix(
    project_id: str, raw_id: str
) -> dict[str, Any] | None:
    sid = (raw_id or "").strip()
    if not sid:
        return None
    exact = await verifier_svc.get_session(project_id, sid)
    if exact:
        return exact
    if len(sid) >= 8:
        from hiveweave.db import project as project_db

        rows = await project_db.query_by_project(
            project_id,
            "SELECT * FROM verifier_sessions WHERE project_id = ? AND id LIKE ? LIMIT 2",
            [project_id, f"{sid}%"],
        )
        if rows and len(rows) == 1:
            return verifier_svc._hydrate_row(rows[0])
    return None


@tool(
    "reply_verifier",
    "Reply to a [VERIFIER BOUNCE] after fixing the defect in your own worktree. "
    "Pass a fresh green test_run attestationId from your worktree; the platform "
    "deterministically auto-merges your clean worktree commits to MAIN and wakes "
    "the MAIN Verifier to re-verify — without waking the coordinator/CEO. "
    "If the issue is a spec ambiguity or belongs to another module, pass "
    "cannotFixReason to escalate cleanly.",
    requires_workspace=True,
    security_level="standard",
)
async def reply_verifier_tool(
    params: ReplyVerifierParams, agent_id: str, workspace: str, ctx=None
) -> ToolResult:
    from hiveweave.db import meta as meta_db
    from hiveweave.services.attestation import attestation_service
    from hiveweave.services.offturn import start_offturn_job
    from hiveweave.services.worktree_review import (
        project_main_workspace,
        worktree_commits_ahead,
    )
    from hiveweave.tools.misc_tools import (
        GitWorktreeMergeParams,
        git_worktree_merge_tool,
    )

    project_id = await get_project_id(agent_id)
    if not project_id:
        return ToolResult.err(f"Agent {agent_id} has no project.")

    session = await _resolve_session_by_id_or_prefix(project_id, params.session_id)
    if not session:
        return ToolResult.err(
            f"reply_verifier rejected: session '{params.session_id}' not found."
        )

    session_id = str(session["id"])
    if session.get("status") != "waiting_author":
        return ToolResult.err(
            f"reply_verifier rejected: session {session_id[:8]} is in status="
            f"'{session.get('status')}' (expected 'waiting_author')."
        )
    if str(session.get("active_author_id") or "") != str(agent_id):
        return ToolResult.err(
            f"reply_verifier rejected: session {session_id[:8]} is waiting on "
            f"author {str(session.get('active_author_id') or '')[:12]}, not you."
        )

    author_row = await meta_db.get_agent_by_id(agent_id)
    author_name = str((author_row or {}).get("name") or agent_id[:8])
    short_id = str((author_row or {}).get("short_id") or "").strip()

    # 逃生通道：作者诚实声明无法单边修复 → 立即升级给统筹者
    cannot_fix = (params.cannot_fix_reason or "").strip()
    if cannot_fix:
        reason = f"作者 {author_name} 声明无法单边修复：{cannot_fix}"
        main_ws = await project_main_workspace(project_id)
        cur_head = await verifier_svc.get_main_head_sha(main_ws) if main_ws else None
        updated = await verifier_svc.finalize_session(
            project_id,
            session_id,
            status="escalated",
            verdict="FAIL",
            summary=reason,
            verified_commit_sha=cur_head,
            extra_history={
                "event": "author_cannot_fix",
                "author_id": agent_id,
                "author_name": author_name,
                "reason": cannot_fix[:600],
            },
        )
        woken = verifier_svc.signal_session_wake(
            session_id,
            {
                "action": "cannot_fix",
                "reason": reason,
                "author_id": agent_id,
                "author_name": author_name,
            },
        )
        if not woken and updated:
            await verifier_svc._notify_caller_escalation(project_id, updated, reason)
        return ToolResult.ok(
            f"已将 session={session_id[:8]} 升级交还统筹者处理（原因已记录）。"
            "你现在可以直接结束回合，无需另发消息。"
        )

    summary = (params.summary or "").strip()
    if not summary:
        return ToolResult.err(
            "reply_verifier rejected: 'summary' is required (describe what you fixed)."
        )

    test_aid = (params.test_attestation_id or "").strip()
    if not test_aid:
        return ToolResult.err(
            "reply_verifier rejected: 'testAttestationId' is required. "
            "Run your tests in your worktree to obtain a green test_run "
            "attestation_id, then call reply_verifier again."
        )

    # 1. 核验作者在 worktree 跑通的绿灯 test_run 凭证
    ok_att, err_att = await attestation_service.verify_ids(
        project_id,
        [test_aid],
        expected_agent_id=agent_id,
        expected_kinds=frozenset({"test_run"}),
    )
    if not ok_att:
        return ToolResult.err(
            f"reply_verifier rejected: testAttestationId '{test_aid}' failed "
            f"verification ({err_att}). Re-run your tests and pass the fresh "
            "green attestation_id."
        )

    att_row = await attestation_service.get(project_id, test_aid)
    if att_row and att_row.get("exit_code") is not None and int(att_row["exit_code"]) != 0:
        return ToolResult.err(
            f"reply_verifier rejected: testAttestationId '{test_aid}' has "
            f"exit_code={att_row['exit_code']} (must be 0)."
        )

    # 2. 检查 worktree 干净且相对 MAIN 有新提交
    main_ws = await project_main_workspace(project_id)
    if not main_ws:
        return ToolResult.err("reply_verifier failed: cannot resolve project MAIN workspace.")
    if not short_id:
        return ToolResult.err(
            "reply_verifier failed: your agent record has no worktree short_id."
        )

    wt_path = str((author_row or {}).get("workspace_path") or workspace or "").strip()
    from hiveweave.services.git_worktree.git_cmd import _git

    ok_st, st_out = await _git(["status", "--porcelain"], wt_path, timeout=10)
    if ok_st and (st_out or "").strip():
        return ToolResult.err(
            "reply_verifier rejected: your worktree has uncommitted changes. "
            "Run `git_worktree_checkpoint` first, then call `reply_verifier` again."
        )

    ahead = await worktree_commits_ahead(main_ws, wt_path)
    if not isinstance(ahead, int) or ahead <= 0:
        return ToolResult.err(
            "reply_verifier rejected: your worktree has 0 commits ahead of MAIN. "
            "Make sure your fix is committed via `git_worktree_checkpoint` before replying."
        )

    # 3. 代表原 caller_id 内联执行确定性无冲突合并到 MAIN
    prev_head = await verifier_svc.get_main_head_sha(main_ws)
    caller_id = str(session["caller_id"])
    merge_res = await git_worktree_merge_tool(
        GitWorktreeMergeParams(branch_name=short_id),
        agent_id=caller_id,
        workspace=main_ws,
        ctx=None,
    )
    if not merge_res.success:
        return ToolResult.err(
            f"reply_verifier: 自动合入 MAIN 未成功（未惊动统筹者）：{merge_res.error}\n"
            "请先在自己 worktree 执行 `git_worktree_sync` 对齐 MAIN 并解决冲突、"
            "重跑单测拿新绿灯凭证、checkpoint 后再次调用 `reply_verifier`。"
        )

    new_head = await verifier_svc.get_main_head_sha(main_ws)
    diff_stat = await verifier_svc.get_commit_diff_stat(main_ws, prev_head, new_head)

    await verifier_svc.record_author_merge(
        project_id,
        session_id,
        author_id=agent_id,
        author_name=author_name,
        summary=summary,
        test_attestation_id=test_aid,
        merge_sha=new_head,
        diff_stat=diff_stat,
    )

    resume_payload = {
        "action": "reverify",
        "author_id": agent_id,
        "author_name": author_name,
        "summary": summary,
        "test_attestation_id": test_aid,
        "merge_sha": new_head or "",
        "diff_stat": diff_stat,
    }

    woken = verifier_svc.signal_session_wake(session_id, resume_payload)
    if not woken:
        # 后端重启恢复场景：原内存协程已不存在，原地重拉续跑协程
        from hiveweave.agents.supervisor import agent_manager

        caller_inst = agent_manager.get_agent(caller_id)
        tool_exec = (
            caller_inst._tool_executor
            if caller_inst is not None and getattr(caller_inst, "_tool_executor", None) is not None
            else _default_tool_executor()
        )

        async def _resume_work() -> tuple:
            return await _run_verifier_loop(
                project_id=project_id,
                session_id=session_id,
                caller_id=caller_id,
                main_ws=main_ws,
                tool_executor=tool_exec,
                initial_resume=resume_payload,
            )

        new_job_id = start_offturn_job(
            kind="verifier",
            agent_id=caller_id,
            project_id=project_id,
            worktree=main_ws,
            work=_resume_work,
        )
        await verifier_svc.set_session_job_id(project_id, session_id, new_job_id)

    return ToolResult.ok(
        f"修复已自动合入 MAIN（commit={(new_head or 'unknown')[:12]}），"
        f"已重新唤醒 MAIN Verifier（session={session_id[:8]}）复测。"
        "你现在可以直接结束回合，无需通知 Coordinator 或 CEO。",
        session_id=session_id,
        merge_sha=new_head,
    )
