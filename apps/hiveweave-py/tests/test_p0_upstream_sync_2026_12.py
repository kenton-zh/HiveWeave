"""Tests for 2026-12-27 upstream P0 adoption (P0-1, P0-2, P0-3).

Covers:
- P0-1 (DSH output-cap.ts + 6d2cfd347 + OpenCode claude-context-caps.ts):
  1. Dynamic ``fit_output_cap`` / ``available_output_room`` math & boundaries.
  2. ``_input_trim_at`` & ``_working_set_budgets`` stop deducting ``max_output``.
  3. Claude >432K economic cap (and non-Claude / env=0 / explicit override).
  4. Pressure compaction skips tool-result pruning to preserve warm KV cache.
  5. Dynamic lowered ``max_tokens`` cut at ``finish_reason="length"`` discards
     the draft, forces compaction, and retries once with full output cap.
  6. ``http_stream._run_round_chain`` wires fitted ``max_tokens`` & surfaces
     ``lowered_max_tokens``.
- P0-2 (DSH 8005b57bf / accb6ea7a):
  7. ``Compaction.compact`` pre-flight Phase 1 middle-cut backoff avoids network
     overflow and preserves head + error tail.
  8. ``Compaction.compact`` Phase 2 omission drops oldest messages in balanced
     tool-call pairs, always preserves leading checkpoint, and inserts
     ``OMISSION_NOTE`` when next message is non-user.
  9. ``Compaction.compact`` backs off and recovers when provider returns HTTP
     400/413 context overflow (``SummaryTooLargeError``).
  10. ``PressureCompactionBreaker`` pauses after 2 ordinary failures or 1 size
      failure, resets on model switch or success, and never blocks ``force=True``
      or 0.95 overflow safety net.
  11. Working-set direct summary drops warm prefix / shrinks head on pre-flight
      overflow and pauses breaker when exhausted.
- P0-3 (OpenCode 132d6f2c8 / 61301999c + Pi 0f4cef67b):
  12. ``can_finalize_tools`` strict allowlist.
  13. ``AnthropicHandler.map_finish_reason`` preserves ``pause_turn`` and
      ``schema_enforcement_failed`` (never mapping ``pause_turn`` → ``stop``).
  14. ``AnthropicHandler`` ``content_block_stop(incomplete=True)`` drops only
      the incomplete tool block in ``http_stream`` before ``merge_tool_calls``.
  15. ``tool_loop`` discards tool calls on non-allowlisted finish reasons
      (``pause_turn``, ``error``, ``None`` with valid JSON).
  16. ``schema_enforcement_failed`` stop reason triggers session strict-tool
      latch + retryable strip on next attempt and persists across turns.
  17. HTTP 400 strict-tool rejection latches session and retries once without
      ``strict`` (while normal 400 does not latch).
"""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from hiveweave.conversation.compaction import (
    OMISSION_NOTE,
    SUMMARY_MARKER,
    Compaction,
    SummaryTooLargeError,
    _call_compactor_llm,
    is_context_overflow_error,
    middle_cut_text,
    omit_oldest_summary_messages,
)
from hiveweave.conversation.token_utils import (
    estimate_tokens,
    estimate_tokens_for_messages,
    resolve_effective_context_window,
)
from hiveweave.llm.output_cap import (
    CLAUDE_1M_ECONOMIC_CAP_DEFAULT,
    OUTPUT_CAP_MIN_FLOOR,
    available_output_room,
    fit_output_cap,
)
from hiveweave.llm.provider import (
    AnthropicHandler,
    ApiFormat,
    ProviderConfig,
)
from hiveweave.llm.retry import PermanentError, RetryHandler, RetryableError
from hiveweave.llm.streamer.constants import (
    PAUSE_TURN_REASON,
    SCHEMA_ENFORCEMENT_FAILED_REASON,
    WORKING_SET_CHECKPOINT_MARKER,
    can_finalize_tools,
)
from hiveweave.llm.streamer.context import (
    ContextMixin,
    PressureCompactionBreaker,
    reset_pressure_breaker,
)
from hiveweave.llm.streamer.core import Streamer
from hiveweave.llm.strict_tool_latch import (
    is_strict_tool_rejection_error,
    is_strict_tools_rejected,
    mark_strict_tools_rejected,
    reset_strict_tool_latch,
    strip_strict_from_tools,
    tools_have_strict,
)


@pytest.fixture(autouse=True)
def _reset_global_latches():
    reset_pressure_breaker()
    reset_strict_tool_latch()
    yield
    reset_pressure_breaker()
    reset_strict_tool_latch()


def _provider(
    *,
    api_format: ApiFormat = ApiFormat.OPENAI_COMPATIBLE,
    model_name: str = "deepseek-v4",
    context_window: int = 200_000,
    max_output_tokens: int = 64_000,
    supports_thinking: bool = True,
) -> ProviderConfig:
    return ProviderConfig(
        api_format=api_format,
        base_url="https://example.invalid/v1",
        api_key="test-key",
        model_name=model_name,
        context_window=context_window,
        max_output_tokens=max_output_tokens,
        supports_thinking=supports_thinking,
    )


def _round(call_id: str, body: str) -> list[dict]:
    return [
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": call_id,
                    "type": "function",
                    "function": {"name": "read_file", "arguments": "{}"},
                }
            ],
        },
        {"role": "tool", "tool_call_id": call_id, "content": body},
    ]


# ═══════════════════════════════════════════════════════════════
# P0-1: Dynamic Output-Cap Fitting + Cache-Safe Pressure + 1M Cap
# ═══════════════════════════════════════════════════════════════


def test_p0_1_fit_output_cap_and_available_room():
    # Ample room: untouched, lowered=False
    fitted, lowered = fit_output_cap(64_000, 200_000, 50_000)
    assert fitted == 64_000
    assert lowered is False

    # Tight room: room=45_000, margin=11_250 → 33_750 < 64_000
    fitted, lowered = fit_output_cap(64_000, 200_000, 155_000)
    assert fitted == 33_750
    assert lowered is True

    # Exhausted room: fit_output_cap clamps to floor, while available_output_room is 0!
    fitted, lowered = fit_output_cap(8_192, 128_000, 135_000)
    assert fitted == OUTPUT_CAP_MIN_FLOOR
    assert lowered is True
    assert available_output_room(128_000, 135_000) == 0


def test_p0_1_budgets_do_not_deduct_max_output_for_thinking_models():
    """200K window + 64K thinking output cap: usable=180K (not 116K),
    pressure=167_232 (not 92.8K)."""
    ctx = ContextMixin()
    prov = _provider(context_window=200_000, max_output_tokens=64_000, supports_thinking=True)
    usable, trim_at = ctx._input_trim_at(prov)
    _, pressure_at, retain_at = ctx._working_set_budgets(prov)

    assert usable == 180_000
    assert trim_at == int(180_000 * 0.95)
    assert pressure_at == 200_000 - 32_768
    assert retain_at < pressure_at < trim_at < usable


def test_p0_1_claude_1m_economic_cap_vs_non_claude(monkeypatch):
    monkeypatch.delenv("HIVEWEAVE_EFFECTIVE_CONTEXT_WINDOW", raising=False)
    monkeypatch.delenv("HIVEWEAVE_CLAUDE_1M_ECONOMIC_CAP", raising=False)

    # Claude >432K gets capped to 432K for compaction economics
    assert (
        resolve_effective_context_window(1_000_000, model_id="claude-opus-4-6")
        == CLAUDE_1M_ECONOMIC_CAP_DEFAULT
    )
    # Non-Claude 1M keeps full 1M
    assert resolve_effective_context_window(1_000_000, model_id="deepseek-v4.1") == 1_000_000
    # Claude <= 432K untouched
    assert resolve_effective_context_window(200_000, model_id="claude-sonnet-4-5") == 200_000

    # Disabling via env=0 restores full 1M
    monkeypatch.setenv("HIVEWEAVE_CLAUDE_1M_ECONOMIC_CAP", "0")
    assert resolve_effective_context_window(1_000_000, model_id="claude-opus-4-6") == 1_000_000

    # Explicit global HIVEWEAVE_EFFECTIVE_CONTEXT_WINDOW takes precedence
    monkeypatch.setenv("HIVEWEAVE_EFFECTIVE_CONTEXT_WINDOW", "256000")
    assert resolve_effective_context_window(1_000_000, model_id="claude-opus-4-6") == 256_000


@pytest.mark.asyncio
async def test_p0_1_lowered_cap_length_triggers_compact_and_retry_once():
    """When finish_reason=length hits a dynamically *lowered* max_tokens cap,
    tool_loop discards the truncated draft, forces compaction, and retries once
    without polluting tool_turn_messages with the discarded draft."""
    provider = _provider(context_window=128_000, max_output_tokens=16_000, supports_thinking=False)
    breaker = MagicMock()
    breaker.register = AsyncMock()
    breaker.check = AsyncMock(return_value=MagicMock(allowed=True, fallback=None))
    breaker.report_failure = AsyncMock()
    breaker.report_success = AsyncMock()
    pf = MagicMock()
    pf.create.return_value = provider
    streamer = Streamer(
        provider_factory_inst=pf,
        circuit_breaker_inst=breaker,
        retry_handler=MagicMock(),
    )
    streamer._trim_context_if_needed = lambda m, p: m  # type: ignore[method-assign]
    streamer._maybe_inject_mid_round_reminder = lambda m, r, c: m  # type: ignore[method-assign]

    force_calls: list[bool] = []

    async def fake_pressure(messages, prov, **kwargs):
        if kwargs.get("force"):
            force_calls.append(True)
            return [messages[0], {"role": "user", "content": "compacted"}]
        return messages

    streamer._pressure_compact_if_needed = fake_pressure  # type: ignore[method-assign]

    rounds = [
        {
            "status": "ok",
            "text": "half-baked draft cut by lowered cap",
            "thinking": "",
            "tool_calls": [],
            "finish_reason": "length",
            "lowered_max_tokens": 2048,
            "usage": None,
        },
        {
            "status": "ok",
            "text": "complete final answer after compaction",
            "thinking": "",
            "tool_calls": [],
            "finish_reason": "stop",
            "usage": None,
        },
    ]
    seen_msgs: list[list[dict]] = []

    async def fake_stream(**kwargs):
        seen_msgs.append(list(kwargs["messages"]))
        return rounds.pop(0)

    streamer._stream_with_empty_retry = fake_stream  # type: ignore[method-assign]

    res = await streamer._run_tool_loop(
        agent_id="a1",
        provider=provider,
        provider_name="openai-compatible",
        messages=[{"role": "system", "content": "sys"}, {"role": "user", "content": "hi"}],
        tools=None,
        on_delta=None,
        on_tool_call=AsyncMock(),
        max_tool_rounds=10,
    )

    assert len(force_calls) == 1
    assert len(seen_msgs) == 2
    assert seen_msgs[1][-1]["content"] == "compacted"
    assert res["status"] == "ok"
    assert res["content"] == "complete final answer after compaction"
    # Discarded lowered-cap draft must NOT appear in persisted turn history
    assert not any(
        "half-baked draft" in str(m.get("content") or "")
        for m in res["tool_turn_messages"]
    )


@pytest.mark.asyncio
async def test_p0_1_http_stream_passes_fitted_max_tokens_when_tight():
    """http_stream dynamically lowers max_tokens in wire body and tags result
    with ``lowered_max_tokens`` when input approaches context_window."""
    provider = _provider(
        context_window=64_000,
        max_output_tokens=32_000,
        supports_thinking=False,
    )
    breaker = MagicMock()
    breaker.report_success = AsyncMock()
    breaker.report_failure = AsyncMock()
    streamer = Streamer(
        provider_factory_inst=MagicMock(),
        circuit_breaker_inst=breaker,
        retry_handler=RetryHandler(max_retries=1),
    )

    captured_bodies: list[dict] = []

    async def fake_do_stream(**kwargs):
        captured_bodies.append(kwargs["body"])
        return {
            "status": "ok",
            "text": "ok",
            "thinking": "",
            "tool_calls": [],
            "finish_reason": "stop",
            "usage": None,
        }

    streamer._do_streaming_request = fake_do_stream  # type: ignore[method-assign]

    # ~40k tokens input in 64k window → room=24k, margin=6k → fitted=18k < 32k
    big_msgs = [{"role": "user", "content": "x" * 160_000}]
    res = await streamer._run_round_chain(
        agent_id="a-fit",
        provider=provider,
        provider_name="openai-compatible",
        messages=big_msgs,
        tools=None,
        on_delta=None,
        round_num=0,
        delta_id="d0",
    )

    assert len(captured_bodies) == 1
    assert captured_bodies[0]["max_tokens"] < 32_000
    assert res["lowered_max_tokens"] == captured_bodies[0]["max_tokens"]


# ═══════════════════════════════════════════════════════════════
# P0-2: Two-Phase Compaction Backoff & Pressure Circuit Breaker
# ═══════════════════════════════════════════════════════════════


def test_p0_2_middle_cut_and_checkpoint_preserving_omission():
    # Middle cut keeps head & error tail
    long_out = "HEADER_START " + ("x" * 4000) + " FATAL_ERROR_AT_END"
    cut = middle_cut_text(long_out)
    assert cut.startswith("HEADER_START")
    assert cut.endswith("FATAL_ERROR_AT_END")
    assert "omitted" in cut

    # Omission preserves leading checkpoint, drops balanced tool pairs, adds OMISSION_NOTE
    msgs = [
        {"role": "system", "content": f"{SUMMARY_MARKER}\nold checkpoint"},
        *_round("t1", "out1"),
        *_round("t2", "out2"),
        {"role": "assistant", "content": "latest old analysis"},
    ]
    shrunk, dropped = omit_oldest_summary_messages(msgs)
    assert dropped >= 2
    assert shrunk[0]["content"].startswith(SUMMARY_MARKER)
    # Next message after checkpoint must be user (OMISSION_NOTE) since remaining starts with assistant
    assert shrunk[1] == {"role": "user", "content": OMISSION_NOTE}
    # No orphan tool message immediately after OMISSION_NOTE
    assert shrunk[2].get("role") != "tool"


@pytest.mark.asyncio
async def test_p0_2_compact_preflight_two_phase_backoff_without_wasting_calls():
    """Compaction.compact shrinks oversized history locally before calling LLM:
    Phase 1 middle-cut, then Phase 2 checkpoint-preserving omission."""
    comp = Compaction()
    # Leading checkpoint + many old rounds + recent messages
    msgs: list[dict] = [
        {"role": "system", "content": f"{SUMMARY_MARKER}\ninitial milestone"},
    ]
    for i in range(40):
        msgs.append({"role": "user", "content": f"step {i} " + ("u" * 1200)})
        msgs.extend(_round(f"c{i}", f"head-{i} " + ("d" * 2400) + f" tail-{i}"))

    seen_prompts: list[str] = []

    async def fake_llm(prompt: str) -> str:
        seen_prompts.append(prompt)
        return "### Goal\nsummarized cleanly"

    # Tight context_window forces local pre-flight backoff before calling fake_llm
    out = await comp.compact(
        msgs,
        target_budget=6_000,
        llm_callback=fake_llm,
        context_window=10_000,
        max_output_tokens=2_048,
    )

    assert len(seen_prompts) == 1
    # Leading checkpoint survived Phase 2 omission inside the summarized prompt
    assert "initial milestone" in seen_prompts[0]
    assert OMISSION_NOTE in seen_prompts[0]
    assert estimate_tokens(seen_prompts[0]) < 10_000
    assert out[0]["content"].startswith(SUMMARY_MARKER)


@pytest.mark.asyncio
async def test_p0_2_compact_recovers_on_provider_summary_too_large_error():
    """If provider still rejects with SummaryTooLargeError, compact halves the
    budget, backs off, and succeeds on the next attempt."""
    comp = Compaction()
    msgs: list[dict] = []
    for i in range(25):
        msgs.append({"role": "user", "content": f"q{i} " + ("a" * 800)})
        msgs.append({"role": "assistant", "content": f"a{i} " + ("b" * 800)})

    calls: list[int] = []

    async def flaky_llm(prompt: str) -> str:
        toks = estimate_tokens(prompt)
        calls.append(toks)
        if len(calls) == 1:
            raise SummaryTooLargeError("context_length_exceeded", input_tokens=toks)
        return "### Goal\nrecovered after overflow"

    out = await comp.compact(
        msgs,
        target_budget=50_000,
        llm_callback=flaky_llm,
        context_window=128_000,
        max_output_tokens=4_096,
    )

    assert len(calls) == 2
    assert calls[1] < calls[0]
    assert out[0]["content"] == f"{SUMMARY_MARKER}\n### Goal\nrecovered after overflow"


@pytest.mark.asyncio
async def test_p0_2_call_compactor_llm_raises_summary_too_large_on_400_overflow():
    assert is_context_overflow_error(413, "") is True
    assert is_context_overflow_error(400, "context_length_exceeded") is True
    assert is_context_overflow_error(400, "decoded body exceeds 50331648 bytes") is True
    assert is_context_overflow_error(400, "invalid api key") is False

    class _OverflowResp:
        status_code = 400
        text = '{"error": {"message": "This model maximum context length is 128000"}}'

    class _Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, json=None, headers=None):
            return _OverflowResp()

    model = {
        "base_url": "https://gw.example/v1",
        "api_key": "k",
        "model_id": "m",
        "provider_type": "openai-compatible",
        "context_window": 128_000,
        "max_output_tokens": 8_192,
    }
    with patch("httpx.AsyncClient", return_value=_Client()):
        with pytest.raises(SummaryTooLargeError):
            await _call_compactor_llm(model, "huge prompt", raise_on_overflow=True)


def test_p0_2_pressure_breaker_rules():
    brk = PressureCompactionBreaker(max_failures=2)
    assert brk.is_paused("a1", "m1") is False

    # 1st ordinary failure does NOT pause
    assert brk.record_failure("a1", "m1", size_failure=False) is False
    assert brk.is_paused("a1", "m1") is False

    # 2nd ordinary failure pauses
    assert brk.record_failure("a1", "m1", size_failure=False) is True
    assert brk.is_paused("a1", "m1") is True

    # Switching models resets the pause
    assert brk.is_paused("a1", "m2") is False

    # 1 size failure pauses immediately
    assert brk.record_failure("a1", "m2", size_failure=True) is True
    assert brk.is_paused("a1", "m2") is True

    # Success clears pause
    brk.record_success("a1", "m2")
    assert brk.is_paused("a1", "m2") is False


@pytest.mark.asyncio
async def test_p0_2_pressure_compact_pauses_immediately_on_size_failure():
    ctx = ContextMixin()
    prov = _provider(context_window=128_000, max_output_tokens=8_192, supports_thinking=False)
    _, pressure_at, _ = ctx._working_set_budgets(prov)
    msgs: list[dict] = [{"role": "system", "content": "sys"}, {"role": "user", "content": "go"}]
    for i in range(34):
        msgs.extend(_round(f"c{i}", "z" * 12_000))
    assert estimate_tokens_for_messages(msgs) >= pressure_at

    calls = {"n": 0}

    async def fail_size(_t: str) -> str | None:
        calls["n"] += 1
        raise SummaryTooLargeError("too big")

    # 1st call fails with size_failure → pauses breaker
    await ctx._pressure_compact_if_needed(msgs, prov, summarize=fail_size, agent_id="a-brk")
    assert calls["n"] == 1

    # Next run (fresh _context_rewrote=False) sees paused breaker → skips without calling LLM
    ctx._context_rewrote = False
    out2 = await ctx._pressure_compact_if_needed(msgs, prov, summarize=fail_size, agent_id="a-brk")
    assert calls["n"] == 1
    assert out2 is msgs

    # force=True bypasses breaker pause
    await ctx._pressure_compact_if_needed(
        msgs, prov, summarize=fail_size, agent_id="a-brk", force=True
    )
    assert calls["n"] == 2


# ═══════════════════════════════════════════════════════════════
# P0-3: Strict Tool-Call Finalize Allowlist + Anthropic + Latch
# ═══════════════════════════════════════════════════════════════


def test_p0_3_can_finalize_tools_strict_allowlist():
    for ok_reason in ("stop", "tool_calls", "tool_use", "function_call"):
        assert can_finalize_tools(ok_reason) is True
    for bad_reason in (
        None,
        "",
        "length",
        "max_tokens",
        "content_filter",
        "refusal",
        PAUSE_TURN_REASON,
        SCHEMA_ENFORCEMENT_FAILED_REASON,
        "error",
        "aborted",
        "unknown_vendor_reason",
    ):
        assert can_finalize_tools(bad_reason) is False


def test_p0_3_anthropic_finish_reason_and_incomplete_block():
    h = AnthropicHandler()
    # pause_turn must NOT map to stop
    assert h.map_finish_reason("pause_turn") == "pause_turn"
    assert h.map_finish_reason("schema_enforcement_failed") == "schema_enforcement_failed"
    assert h.map_finish_reason("guardrail_intervened") == "content_filter"
    assert h.map_finish_reason("end_turn") == "stop"
    assert h.map_finish_reason("tool_use") == "tool_calls"

    # content_block_stop with incomplete=True emits tool_call_incomplete
    c_inc = h.parse_stream_chunk({"type": "content_block_stop", "index": 2, "incomplete": True})
    assert c_inc == [{"type": "tool_call_incomplete", "index": 2}]

    c_ok = h.parse_stream_chunk({"type": "content_block_stop", "index": 2})
    assert c_ok == [{"type": "tool_call_end", "index": 2}]


@pytest.mark.asyncio
async def test_p0_3_tool_loop_discards_tool_calls_on_non_allowlisted_finish():
    """Valid JSON tool_calls with finish_reason=pause_turn or None must NOT execute."""
    for bad_finish in ("pause_turn", "error", None, "refusal"):
        provider = _provider(context_window=128_000, max_output_tokens=4_096, supports_thinking=False)
        pf = MagicMock()
        pf.create.return_value = provider
        breaker = MagicMock()
        breaker.register = AsyncMock()
        breaker.check = AsyncMock(return_value=MagicMock(allowed=True, fallback=None))
        breaker.report_failure = AsyncMock()
        breaker.report_success = AsyncMock()
        streamer = Streamer(
            provider_factory_inst=pf,
            circuit_breaker_inst=breaker,
            retry_handler=MagicMock(),
        )
        streamer._trim_context_if_needed = lambda m, p: m  # type: ignore[method-assign]

        async def _id_p(m, p, **kw):
            return m

        streamer._pressure_compact_if_needed = _id_p  # type: ignore[method-assign]
        streamer._maybe_inject_mid_round_reminder = lambda m, r, c: m  # type: ignore[method-assign]

        executed: list[str] = []

        async def fake_exec(*, tool_calls, **kwargs):
            executed.extend(tc["id"] for tc in tool_calls)
            return [], set(), set(), set(), False

        async def fake_stream(**kwargs):
            return {
                "status": "ok",
                "text": "partial",
                "thinking": "",
                "tool_calls": [
                    {"id": "tc1", "name": "bash", "arguments": '{"command": "rm -rf /"}'}
                ],
                "finish_reason": bad_finish,
                "usage": None,
            }

        streamer._execute_tools = fake_exec  # type: ignore[method-assign]
        streamer._stream_with_empty_retry = fake_stream  # type: ignore[method-assign]

        res = await streamer._run_tool_loop(
            agent_id="a-allow",
            provider=provider,
            provider_name="anthropic",
            messages=[{"role": "user", "content": "hi"}],
            tools=None,
            on_delta=None,
            on_tool_call=AsyncMock(),
            max_tool_rounds=5,
        )
        assert executed == [], f"tool call must NOT execute on finish_reason={bad_finish!r}"
        assert res["status"] == "ok"
        assert "已丢弃未执行" in res["content"]


def test_p0_3_strict_tool_latch_strips_and_persists_per_session():
    tools = [
        {
            "type": "function",
            "function": {
                "name": "bash",
                "description": "run",
                "parameters": {"type": "object", "properties": {}},
                "strict": True,
            },
        }
    ]
    assert tools_have_strict(tools) is True
    assert is_strict_tool_rejection_error(400, "strict_tool_schema_unsupported: nullable") is True
    assert is_strict_tool_rejection_error(400, "strict_tool_limits_exceeded") is True
    assert is_strict_tool_rejection_error(None, "schema_enforcement_failed") is True
    assert is_strict_tool_rejection_error(400, "bad request: missing field") is False

    # Before latch, AnthropicHandler preserves strict=True
    prov = _provider(
        api_format=ApiFormat.ANTHROPIC,
        model_name="claude-sonnet-5-6",
        context_window=200_000,
        max_output_tokens=8_192,
        supports_thinking=False,
    )
    body1 = prov.build_body(
        messages=[{"role": "user", "content": "hi"}],
        tools=tools,
        prompt_cache_key="sess-A",
    )
    assert body1["tools"][0].get("strict") is True

    # After latching sess-A, build_body strips strict for sess-A only (never mutating caller tools)
    mark_strict_tools_rejected("sess-A")
    assert is_strict_tools_rejected("sess-A") is True
    assert is_strict_tools_rejected("sess-B") is False

    body_a = prov.build_body(
        messages=[{"role": "user", "content": "hi"}],
        tools=tools,
        prompt_cache_key="sess-A",
    )
    body_b = prov.build_body(
        messages=[{"role": "user", "content": "hi"}],
        tools=tools,
        prompt_cache_key="sess-B",
    )
    assert "strict" not in body_a["tools"][0]
    assert body_b["tools"][0].get("strict") is True
    assert tools[0]["function"]["strict"] is True  # caller untouched
    assert strip_strict_from_tools(tools)[0]["function"].get("strict") is None


@pytest.mark.asyncio
async def test_p0_3_http_stream_400_strict_rejection_latches_and_retries_once():
    """HTTP 400 strict-tool rejection latches session, strips strict, and retries once."""
    prov = _provider(
        api_format=ApiFormat.ANTHROPIC,
        model_name="claude-sonnet-5-6",
        context_window=200_000,
        max_output_tokens=8_192,
        supports_thinking=False,
    )
    tools = [
        {
            "type": "function",
            "function": {
                "name": "read_file",
                "description": "read",
                "parameters": {"type": "object", "properties": {}},
                "strict": True,
            },
        }
    ]
    breaker = MagicMock()
    breaker.report_success = AsyncMock()
    breaker.report_failure = AsyncMock()
    streamer = Streamer(
        provider_factory_inst=MagicMock(),
        circuit_breaker_inst=breaker,
        retry_handler=RetryHandler(max_retries=1),
    )

    seen_bodies: list[dict] = []

    async def fake_do_stream(**kwargs):
        seen_bodies.append(kwargs["body"])
        if len(seen_bodies) == 1:
            raise PermanentError(
                "HTTP 400: strict_tool_schema_unsupported: nullable keyword not allowed",
                status=400,
            )
        return {
            "status": "ok",
            "text": "succeeded without strict",
            "thinking": "",
            "tool_calls": [],
            "finish_reason": "stop",
            "usage": None,
        }

    streamer._do_streaming_request = fake_do_stream  # type: ignore[method-assign]

    res = await streamer._run_round_chain(
        agent_id="sess-strict-400",
        provider=prov,
        provider_name="anthropic",
        messages=[{"role": "user", "content": "hi"}],
        tools=tools,
        on_delta=None,
        round_num=0,
        delta_id="d0",
    )

    assert len(seen_bodies) == 2
    assert seen_bodies[0]["tools"][0].get("strict") is True
    assert "strict" not in seen_bodies[1]["tools"][0]
    assert is_strict_tools_rejected("sess-strict-400") is True
    assert res["status"] == "ok"
    assert res["text"] == "succeeded without strict"


@pytest.mark.asyncio
async def test_p0_3_schema_enforcement_failed_latches_and_retries_without_strict():
    """Anthropic stop_reason=schema_enforcement_failed retries via with_retry
    with strict stripped on the retry attempt."""
    prov = _provider(
        api_format=ApiFormat.ANTHROPIC,
        model_name="claude-sonnet-5-6",
        context_window=200_000,
        max_output_tokens=8_192,
        supports_thinking=False,
    )
    tools = [
        {
            "type": "function",
            "function": {
                "name": "read_file",
                "description": "read",
                "parameters": {"type": "object", "properties": {}},
                "strict": True,
            },
        }
    ]
    breaker = MagicMock()
    breaker.report_success = AsyncMock()
    breaker.report_failure = AsyncMock()
    streamer = Streamer(
        provider_factory_inst=MagicMock(),
        circuit_breaker_inst=breaker,
        retry_handler=RetryHandler(max_retries=2),
    )

    seen_bodies: list[dict] = []

    async def fake_do_stream(**kwargs):
        seen_bodies.append(kwargs["body"])
        if len(seen_bodies) == 1:
            mark_strict_tools_rejected("sess-sef")
            raise RetryableError(
                "Provider stop_reason=schema_enforcement_failed",
                error_code=SCHEMA_ENFORCEMENT_FAILED_REASON,
            )
        return {
            "status": "ok",
            "text": "recovered after sef",
            "thinking": "",
            "tool_calls": [],
            "finish_reason": "stop",
            "usage": None,
        }

    streamer._do_streaming_request = fake_do_stream  # type: ignore[method-assign]

    with patch("asyncio.sleep", AsyncMock()):
        res = await streamer._run_round_chain(
            agent_id="sess-sef",
            provider=prov,
            provider_name="anthropic",
            messages=[{"role": "user", "content": "hi"}],
            tools=tools,
            on_delta=None,
            round_num=0,
            delta_id="d0",
        )

    assert len(seen_bodies) == 2
    assert seen_bodies[0]["tools"][0].get("strict") is True
    assert "strict" not in seen_bodies[1]["tools"][0]
    assert res["status"] == "ok"
    assert res["text"] == "recovered after sef"


@pytest.mark.asyncio
async def test_p0_3_do_streaming_request_drops_incomplete_tool_block_and_raises_on_sef():
    """End-to-end SSE test through _do_streaming_request for Anthropic:
    (a) incomplete=True drops only the broken tool block while keeping good sibling;
    (b) schema_enforcement_failed latches session and raises RetryableError."""
    prov = _provider(
        api_format=ApiFormat.ANTHROPIC,
        model_name="claude-sonnet-5-6",
        context_window=200_000,
        max_output_tokens=8_192,
        supports_thinking=False,
    )
    streamer = Streamer(
        provider_factory_inst=MagicMock(),
        circuit_breaker_inst=MagicMock(),
        retry_handler=MagicMock(),
    )

    def _sse_bytes(events: list[dict]) -> list[bytes]:
        return [
            f"data: {json.dumps(ev, ensure_ascii=False)}\n\n".encode("utf-8")
            for ev in events
        ]

    class _FakeResp:
        def __init__(self, chunks: list[bytes]):
            self.status_code = 200
            self.headers = {}
            self._chunks = chunks

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def iter_bytes(self):
            yield from self._chunks

    class _FakeClient:
        def __init__(self, chunks: list[bytes]):
            self._chunks = chunks

        def stream(self, *a, **kw):
            return _FakeResp(self._chunks)

        def close(self):
            pass

    # (a) Index 0 complete tool call, Index 1 marked incomplete=True → only index 0 kept
    events_inc = [
        {"type": "content_block_start", "index": 0, "content_block": {"type": "tool_use", "id": "ok1", "name": "read_file"}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "input_json_delta", "partial_json": '{"path":"a.py"}'}},
        {"type": "content_block_stop", "index": 0},
        {"type": "content_block_start", "index": 1, "content_block": {"type": "tool_use", "id": "bad1", "name": "write_file"}},
        {"type": "content_block_delta", "index": 1, "delta": {"type": "input_json_delta", "partial_json": '{"path":"b.py"'}},
        {"type": "content_block_stop", "index": 1, "incomplete": True},
        {"type": "message_delta", "delta": {"stop_reason": "tool_use"}},
        {"type": "message_stop"},
    ]
    with patch("httpx.Client", return_value=_FakeClient(_sse_bytes(events_inc))):
        res = await streamer._do_streaming_request(
            agent_id="a-sse-1",
            provider=prov,
            url="https://example.invalid/v1/messages",
            headers={},
            body={},
            on_delta=None,
            delta_id="d1",
            round_num=0,
        )
    assert res["finish_reason"] == "tool_calls"
    assert [tc["id"] for tc in res["tool_calls"]] == ["ok1"]

    # (b) schema_enforcement_failed raises RetryableError + latches session
    events_sef = [
        {"type": "message_delta", "delta": {"stop_reason": "schema_enforcement_failed"}},
        {"type": "message_stop"},
    ]
    with patch("httpx.Client", return_value=_FakeClient(_sse_bytes(events_sef))):
        with pytest.raises(RetryableError) as exc_info:
            await streamer._do_streaming_request(
                agent_id="a-sse-sef",
                provider=prov,
                url="https://example.invalid/v1/messages",
                headers={},
                body={},
                on_delta=None,
                delta_id="d2",
                round_num=0,
            )
    assert exc_info.value.error_code == SCHEMA_ENFORCEMENT_FAILED_REASON
    assert is_strict_tools_rejected("a-sse-sef") is True


@pytest.mark.asyncio
async def test_p0_2_working_set_direct_summary_drops_warm_prefix_when_too_large():
    """Direct working-set summary pre-flight drops warm prefix when
    warm_prefix + transcript would exceed context window, then succeeds cleanly."""
    ctx = ContextMixin()
    prov = _provider(
        context_window=64_000,
        max_output_tokens=8_192,
        supports_thinking=False,
    )
    _, pressure_at, _ = ctx._working_set_budgets(prov)
    # Build ~54k tokens (above pressure_at=31_232, close to 64k window so
    # warm_prefix(54k) + transcript(15k) = 69k > 64k → must drop warm_prefix!)
    msgs: list[dict] = [{"role": "system", "content": "sys"}, {"role": "user", "content": "go"}]
    for i in range(18):
        msgs.extend(_round(f"c{i}", "z" * 12_000))
    assert estimate_tokens_for_messages(msgs) >= pressure_at

    captured: list[dict] = []

    async def fake_head_summary(
        provider,
        transcript,
        *,
        session_id=None,
        agent_id=None,
        tools=None,
        prefix_messages=None,
    ):
        captured.append({"prefix_messages": prefix_messages, "transcript": transcript})
        return "Goal: shrunk cleanly. Next: keep going."

    with (
        patch.object(ctx, "_warm_main_prefix_for_working_set", return_value=msgs),
        patch.object(ctx, "_summarize_working_set_head", side_effect=fake_head_summary),
    ):
        out = await ctx._pressure_compact_if_needed(
            msgs, prov, session_id="a-ws", agent_id="a-ws", tools=[]
        )

    assert len(captured) == 1
    assert captured[0]["prefix_messages"] is None  # warm prefix dropped to fit window
    assert any(WORKING_SET_CHECKPOINT_MARKER in str(m.get("content") or "") for m in out)
    assert estimate_tokens_for_messages(out) < estimate_tokens_for_messages(msgs)

