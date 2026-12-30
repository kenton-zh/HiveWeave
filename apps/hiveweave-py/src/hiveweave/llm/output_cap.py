"""Dynamic output-cap fitting & economic context window helpers (P0-1).

Aligned with upstream designs:
- DSH ``packages/llm/llm/src/output-cap.ts:95-121`` (``b60c92d4c`` / ``a7d7b38af``):
  Fit ``max_tokens`` dynamically against remaining room instead of subtracting
  the full theoretical ``max_output_tokens`` from the input budget::

      room   = max(0, context_window - estimated_input)
      margin = min(32_768, room // 4)
      fitted = max(min(1_024, requested), min(requested, room - margin))

  If a reply is cut at a *lowered* cap (``fitted < requested``), the caller can
  compact once and resend with the full cap instead of triggering compaction
  prematurely at 35%–69% of the window.
- OpenCode ``packages/core/src/plugin/provider/claude-context-caps.ts:12-28``
  (``ba07d23b2``):
  Cap >432k Claude windows at 432_000 for compaction economics (avoiding ~2x
  per-step resending cost at 700k–850k) unless explicitly overridden via env.
"""

from __future__ import annotations

import os
from typing import Any

OUTPUT_CAP_MIN_FLOOR = 1_024
"""Never fit ``max_tokens`` below this floor (unless requested is smaller)."""

OUTPUT_CAP_MARGIN_CAP = 32_768
"""Safety margin reserved above ``estimated_input`` when fitting output cap."""

PRESSURE_HEADROOM_TOKENS = 32_768
"""DSH compaction pressure headroom: ``min(0.9 * W, W - 32_768)``."""

CLAUDE_1M_ECONOMIC_CAP_DEFAULT = 432_000
"""Economic input cap for >432k Claude windows (opencode claude-context-caps.ts)."""

_OPENAI_MAX_OUTPUT_HARD_CAP = 128_000
_NON_THINKING_GLOBAL_CAP = 32_000


def claude_economic_context_cap() -> int:
    """Read optional Claude 1M economic cap from ``HIVEWEAVE_CLAUDE_1M_ECONOMIC_CAP``.

    0 disables the model-family economic cap. Invalid/negative values fall back
    to :data:`CLAUDE_1M_ECONOMIC_CAP_DEFAULT`.
    """
    raw = os.environ.get("HIVEWEAVE_CLAUDE_1M_ECONOMIC_CAP")
    if raw is None or not raw.strip():
        return CLAUDE_1M_ECONOMIC_CAP_DEFAULT
    try:
        val = int(raw.strip())
    except ValueError:
        return CLAUDE_1M_ECONOMIC_CAP_DEFAULT
    if val < 0:
        return CLAUDE_1M_ECONOMIC_CAP_DEFAULT
    return val


def is_claude_model(model_id: str | None) -> bool:
    """Return True if *model_id* names an Anthropic/Claude model."""
    if not model_id:
        return False
    return "claude" in str(model_id).lower()


def apply_model_economic_cap(
    context_window: int,
    model_id: str | None = None,
) -> int:
    """Apply model-specific economic context cap (e.g. Claude >432k → 432k)."""
    if context_window <= 0 or not is_claude_model(model_id):
        return context_window
    econ = claude_economic_context_cap()
    if econ <= 0:
        return context_window
    return min(context_window, econ)


def effective_requested_max_output(provider: Any) -> int:
    """Resolve the effective ``max_tokens`` a provider would normally send."""
    raw = int(getattr(provider, "max_output_tokens", 0) or 0)
    if raw <= 0:
        return 0
    supports_thinking = bool(getattr(provider, "supports_thinking", False))
    api_format = getattr(provider, "api_format", None)
    fmt_val = str(getattr(api_format, "value", api_format or "")).lower()
    # Anthropic / Google forward max_output_tokens directly; OpenAI chat/responses
    # cap non-thinking at 32k and thinking at 128k.
    if fmt_val in ("openai", "openai-compatible", "openai-responses"):
        if supports_thinking:
            return min(raw, _OPENAI_MAX_OUTPUT_HARD_CAP)
        return min(raw, _NON_THINKING_GLOBAL_CAP)
    return raw


def available_output_room(
    context_window: int,
    estimated_input_tokens: int,
) -> int:
    """Unclamped output tokens safely available after reserving DSH safety margin.

    Unlike :func:`fit_output_cap` (which floors at ``OUTPUT_CAP_MIN_FLOOR`` so
    regular requests never emit invalid tiny ``max_tokens``), this returns the
    *true* unclamped room (0 when ``estimated_input_tokens >= context_window``)
    so pre-flight compaction size checks can accurately detect overflow.
    """
    if context_window <= 0:
        return 0
    est_in = max(0, int(estimated_input_tokens))
    room = int(context_window) - est_in
    if room <= 0:
        return 0
    margin = min(OUTPUT_CAP_MARGIN_CAP, room // 4)
    return max(0, room - margin)


def fit_output_cap(
    requested_max_tokens: int,
    context_window: int,
    estimated_input_tokens: int,
) -> tuple[int, bool]:
    """Fit ``max_tokens`` to remaining context room (DSH output-cap.ts formula).

    Returns ``(fitted_max_tokens, lowered)`` where ``lowered`` is True iff
    ``fitted_max_tokens < requested_max_tokens``.
    """
    if requested_max_tokens <= 0 or context_window <= 0:
        return requested_max_tokens, False
    avail = available_output_room(context_window, estimated_input_tokens)
    floor_cap = min(OUTPUT_CAP_MIN_FLOOR, requested_max_tokens)
    fitted = max(floor_cap, min(requested_max_tokens, avail))
    return fitted, fitted < requested_max_tokens
