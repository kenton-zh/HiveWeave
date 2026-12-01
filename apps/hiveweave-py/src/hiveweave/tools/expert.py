"""Expert consultation tool — high-leverage one-shot escalation (Blueprint §2).

Allows CEO / Coordinators (including QA Lead) to consult the ``expert`` model
tier (falling back to ``management`` when unset) with a distilled technical
blocker, without putting an expensive model on every routine turn.
"""

from __future__ import annotations

import structlog
from pydantic import BaseModel, ConfigDict, Field

from hiveweave.tools.base import tool
from hiveweave.tools.result import ToolResult

log = structlog.get_logger(__name__)

_EXPERT_SYSTEM_PROMPT = (
    "You are a principal software architect called in for a focused, high-leverage "
    "expert consultation because the engineering team hit a hard technical blocker. "
    "Give a direct, concrete, actionable root-cause analysis and fix plan. "
    "No filler, no meta-commentary."
)


class ConsultExpertParams(BaseModel):
    """Parameters for consult_expert tool."""

    model_config = ConfigDict(populate_by_name=True)

    problem: str = Field(
        description=(
            "Distilled, specific technical problem statement (what is failing, "
            "exact error/symptom, and what you need decided or solved)."
        ),
    )
    context: str = Field(
        default="",
        description=(
            "Minimal relevant evidence: key code snippets, failing test output, "
            "or approaches already tried and why they failed."
        ),
    )
    expected_output: str = Field(
        default="",
        alias="expectedOutput",
        description=(
            "Optional format/focus for the answer (e.g., 'root cause + exact patch "
            "strategy' or 'choose between option A and B with trade-offs')."
        ),
        json_schema_extra={"aliases": ["expectedOutput", "expected_output"]},
    )


@tool(
    "consult_expert",
    "Escalate a distilled, hard technical blocker to the 'expert' tier model "
    "(falls back to 'management' tier) for a single focused consultation. "
    "Use only when stuck or after repeated rework/failures — pass a concise "
    "problem statement and relevant evidence rather than raw logs.",
    requires_workspace=False,
    security_level="standard",
)
async def consult_expert_tool(
    params: ConsultExpertParams, agent_id: str, workspace: str
) -> ToolResult:
    """Perform a single-shot consultation against the expert model tier."""
    problem = (params.problem or "").strip()
    if not problem:
        return ToolResult.err("consult_expert requires a non-empty 'problem' description.")

    from hiveweave.services.model import ModelService
    from hiveweave.tools.org_tools import get_project_id

    project_id = await get_project_id(agent_id)
    ms = ModelService()
    model_cfg = await ms.resolve_model(tier="expert")
    if not model_cfg:
        return ToolResult.err(
            "No active model configured for 'expert' (or fallback 'management') tier."
        )

    parts = [f"## Problem\n{problem}"]
    if (params.context or "").strip():
        parts.append(f"## Context & Attempts\n{params.context.strip()[:12_000]}")
    if (params.expected_output or "").strip():
        parts.append(f"## Expected Output\n{params.expected_output.strip()[:1_000]}")
    user_prompt = "\n\n".join(parts)

    try:
        from hiveweave.llm.provider import provider_factory
        from hiveweave.llm.streamer.oneshot import (
            record_oneshot_usage,
            stream_oneshot_with_retry,
        )

        provider = provider_factory.create(model_cfg)
        result = await stream_oneshot_with_retry(
            provider,
            [
                {"role": "system", "content": _EXPERT_SYSTEM_PROMPT},
                {"role": "user", "content": user_prompt},
            ],
            agent_id=agent_id,
            temperature=0.2,
        )
        await record_oneshot_usage(
            agent_id=agent_id,
            project_id=project_id,
            provider=provider,
            model_config=model_cfg,
            result=result,
            request_type="expert_consult",
        )
        answer = (result.get("text") or "").strip()
        if not answer and result.get("thinking"):
            answer = str(result["thinking"]).strip()
        if not answer:
            return ToolResult.err("Expert model returned an empty response.")
        model_label = model_cfg.get("name") or model_cfg.get("model_id") or "expert"
        log.info(
            "consult_expert_completed",
            agent_id=agent_id,
            project_id=project_id,
            model=model_label,
            answer_len=len(answer),
        )
        return ToolResult.ok(
            f"[EXPERT CONSULTATION · {model_label}]\n{answer}",
            extra={"expert_model": model_label},
        )
    except Exception as e:
        log.warning("consult_expert_failed", agent_id=agent_id, error=str(e))
        return ToolResult.err(f"Expert consultation failed: {e}")
