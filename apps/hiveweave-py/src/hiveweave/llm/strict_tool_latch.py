"""Session-latched strict-tool fallback (aligned with pi strict-tool-rejections.ts).

Problem (pi 0f4cef67b):
- Models such as Claude 5.6 reject non-JSON-Schema keywords (``nullable``,
  ``x-order``, unsupported grammar constructs) on strict tool schemas with
  HTTP 400 or terminate with ``stop_reason="schema_enforcement_failed"``.
- Retrying strict every turn wastes requests; toggling strict on/off across
  turns mutates tool definitions and invalidates the provider KV prompt cache.

Mechanism:
- Maintain a bounded process-local LRU-like latch keyed by ``session_id``
  (usually ``agent_id``). Once a session hits a strict-tool rejection or
  ``schema_enforcement_failed``, all subsequent turns in that session strip
  ``strict`` from tool definitions before wire serialization — keeping both
  request reliability and prompt-cache prefix stability.
"""

from __future__ import annotations

from collections import OrderedDict

_MAX_LATCHED_SESSIONS = 10_000
_latched_sessions: OrderedDict[str, None] = OrderedDict()


def is_strict_tools_rejected(session_id: str | None) -> bool:
    """Return True if *session_id* has latched onto non-strict tool mode."""
    if not session_id:
        return False
    key = str(session_id).strip()
    if not key or key not in _latched_sessions:
        return False
    _latched_sessions.move_to_end(key)
    return True


def mark_strict_tools_rejected(session_id: str | None) -> None:
    """Latch *session_id* into non-strict tool mode (bounded LRU)."""
    if not session_id:
        return
    key = str(session_id).strip()
    if not key:
        return
    _latched_sessions[key] = None
    _latched_sessions.move_to_end(key)
    while len(_latched_sessions) > _MAX_LATCHED_SESSIONS:
        _latched_sessions.popitem(last=False)


def clear_strict_tools_rejected(session_id: str | None) -> None:
    """Remove a single session from the strict-tool latch."""
    if not session_id:
        return
    _latched_sessions.pop(str(session_id).strip(), None)


def reset_strict_tool_latch() -> None:
    """Clear all latched sessions (for test isolation)."""
    _latched_sessions.clear()


def tools_have_strict(tools: list[dict] | None) -> bool:
    """Return True if any tool declaration explicitly sets ``strict``."""
    if not tools:
        return False
    for tool in tools:
        if not isinstance(tool, dict):
            continue
        if tool.get("strict") is True:
            return True
        fn = tool.get("function")
        if isinstance(fn, dict) and fn.get("strict") is True:
            return True
    return False


def strip_strict_from_tools(tools: list[dict] | None) -> list[dict] | None:
    """Return a shallow copy of *tools* with ``strict`` removed.

    Never mutates caller-owned dicts. Returns the original list untouched if
    no tool carries ``strict``.
    """
    if not tools or not tools_have_strict(tools):
        return tools
    out: list[dict] = []
    for tool in tools:
        if not isinstance(tool, dict):
            out.append(tool)
            continue
        copied = dict(tool)
        copied.pop("strict", None)
        fn = copied.get("function")
        if isinstance(fn, dict) and "strict" in fn:
            fn_copy = dict(fn)
            fn_copy.pop("strict", None)
            copied["function"] = fn_copy
        out.append(copied)
    return out


def is_strict_tool_rejection_error(status: int | None, body: str) -> bool:
    """Classify provider 400/protocol rejections caused by strict tool schemas.

    Matches canonical upstream error codes/diagnostics from Anthropic/Bedrock/
    OpenAI strict-tool validators without creating a broad text-matching table:
    - ``schema_enforcement_failed``
    - ``strict_tool_limits_exceeded`` / ``strict_tool_schema_unsupported``
    - HTTP 400 mentioning strict tool schema / grammar unsupported.
    """
    text = (body or "").lower()
    if not text:
        return False
    if (
        "schema_enforcement_failed" in text
        or "strict_tool_limits_exceeded" in text
        or "strict_tool_schema_unsupported" in text
    ):
        return True
    if status == 400 and "strict" in text and (
        "schema" in text or "grammar" in text or "tool" in text
    ):
        return (
            "unsupported" in text
            or "not supported" in text
            or "limit" in text
            or "invalid" in text
        )
    return False
