"""Regressions for mattermost-clone_03 P1-1a/b/c and P1-4b cache & metering fixes.

Covers:
1. P1-1a (agents/agent.py + agents/completion.py):
   - Turn hints (_ephemeral_turn_hints + _pending_resume_hint) emitted after
     user_entry are persisted into conversation_turns (never chat_messages) so
     Run #1 -> Run #2 is a strict append-only prefix with 0 prefix mismatch.
   - Tool screenshots remain stripped on persist while user images and pure-text
     turn hints survive intact.
2. P1-1b (llm/streamer/probe.py):
   - TTL-first classification when cache_read == 0 after a long idle window
     (replaying 听澜 094adaa1 54.85 min idle -> cache_window_expired, not
     drift_zero_hit; plus custom ttl_ms for Anthropic 1h cache).
   - Tightened tail_hint_drift: rejects sandwiched ephemeral hint deletion,
     multi-turn tool loops after mismatch, <= len(prev)-2, and single-msg idx 0.
3. P1-1c (llm/provider.py + llm/util.py):
   - DeepSeek prompt_cache_miss_tokens is mapped once into input_tokens and
     NEVER double-counted into cache_creation_tokens (replaying verifier
     b532efba) while preserving creation_unreported=1.
4. P1-4b (services/token_meter.py + agents/agent.py):
   - Active task_id is resolved BEFORE IncrementalUsageFlusher begins flushing
     per-round usage during streamer.stream(), updated mid-run on task tool
     calls, and backfilled for Round 0 when bound mid-run.
"""

from __future__ import annotations

import asyncio
import json
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from hiveweave.agents.agent import Agent, AgentState, _cache_drifts_payload
from hiveweave.agents.completion import handle_completion
from hiveweave.db import project as project_db
from hiveweave.llm.provider import AnthropicHandler, OpenAIHandler
from hiveweave.llm.streamer.probe import (
    CACHE_TTL_MS,
    compare_and_record,
    report_cache_readout,
    reset_probe,
)
from hiveweave.llm.util import normalize_usage
from hiveweave.services.token_meter import token_meter
from hiveweave.services.turn_session import (
    clear_pending_turn_result,
    set_pending_turn_result,
)

PROJECT_ID = "m03-cache-meter-proj"
AGENT_ID = "m03-cache-meter-agent"
MODEL_KEY = "deepseek-v4.1-flash@https://opencode.ai/inference/go/v1"


# ═══════════════════════════════════════════════════════════════
# Fixtures / Helpers
# ═══════════════════════════════════════════════════════════════


@pytest.fixture(autouse=True)
def _clean_probe():
    reset_probe()
    yield
    reset_probe()


@pytest.fixture
async def project_env():
    with tempfile.TemporaryDirectory() as tmpdir:
        ws = str(Path(tmpdir).resolve())

        async def fake_pid(agent_id: str):
            return PROJECT_ID if agent_id == AGENT_ID else None

        async def fake_ws(pid: str):
            return ws if pid == PROJECT_ID else None

        with (
            patch("hiveweave.db.meta.get_agent_project_id", side_effect=fake_pid),
            patch("hiveweave.db.meta.get_project_workspace", side_effect=fake_ws),
        ):
            conn = await project_db.ensure_project_db(ws)
            yield {"ws": ws, "conn": conn}

        async with project_db._ensure_lock:
            c = project_db._cache.pop(ws, None)
        if c is not None:
            try:
                await c.close()
            except Exception as close_err:
                _ = close_err
        project_db._agent_cache.pop(AGENT_ID, None)
        project_db._write_locks.pop(ws, None)


def _make_agent_with_memory_history() -> tuple[Agent, list[dict]]:
    """Construct a lightweight Agent backed by an in-memory turn store."""
    stored_history: list[dict] = []

    async def _get_history(_aid, _pid, **_kw):
        return [dict(m) for m in stored_history]

    async def _append_turn(_aid, _pid, msgs, **_kw):
        for m in msgs:
            if m.get("role") != "system":
                stored_history.append(dict(m))

    agent = Agent.__new__(Agent)
    agent.id = AGENT_ID
    agent.project_id = PROJECT_ID
    agent.config = {
        "name": "观澜",
        "role": "developer",
        "role_type": "executor",
        "model_id": "deepseek-v4.1-flash",
    }
    agent.status = AgentState.PROCESSING
    agent.empty_retry_count = 0
    agent.pending_inbox_msg_ids = None
    agent.current_job = {"started_at": 0}
    agent._cancel_reason = None
    agent._message_queue = []
    agent._streaming_msg_id = None
    agent._resume_cooldown_until = 0.0
    agent._consecutive_errors = 0
    agent._CONSECUTIVE_ERROR_MAX = 3
    agent._resume_suppressed = False
    agent._pending_resume_hint = None
    agent._last_turn_hint_messages = []
    agent._identity_prompt = "STATIC-IDENTITY-V1"
    agent._get_identity_prompt = lambda: "STATIC-IDENTITY-V1"  # type: ignore[method-assign]
    agent._build_context_prompt = AsyncMock(return_value="")
    agent._get_tool_definitions = AsyncMock(return_value=[])
    agent._workspace_path = None
    agent._current_activation_id = "act-test-1"
    agent._current_run_id = None
    agent._current_task_id = None
    agent._pending_usage = []
    agent._run_saw_stream_chunk = False
    agent._usage_flushed_run_id = None
    agent._active_tools = {}
    agent._last_stream_activity_at = 0.0
    agent.disposition = "runnable"
    agent.visibility = "foreground"
    agent._reply_reminder_count = 0
    agent._task_reminder_count = 0
    agent._TASK_REMINDER_MAX = 2
    agent._turn_gate_count = 0
    agent._TURN_GATE_MAX = 1
    agent._slice_budget = 0
    agent._SLICE_BUDGET_MAX = 2
    agent._progress_fingerprint = None
    agent._no_progress_streak = 0
    agent._empty_done_slice_streak = 0
    agent._MERGE_WINDOW_MS = 300
    agent._llm_task = None
    agent._safety_timer = None
    agent._on_status_change = None
    agent._on_stream_event = None
    agent._conversation = SimpleNamespace(
        get_compacted_prefix=lambda *_a, **_k: None,
        get_history=AsyncMock(side_effect=_get_history),
        append_turn=AsyncMock(side_effect=_append_turn),
    )
    agent._inbox = AsyncMock()
    agent._org = AsyncMock()
    agent._chat_msg = AsyncMock()
    agent._work_log = AsyncMock()
    agent._run_ledger = AsyncMock()
    return agent, stored_history


# ═══════════════════════════════════════════════════════════════
# 1. P1-1a: Cross-Run Prefix Stability for Turn Hints
# ═══════════════════════════════════════════════════════════════


@pytest.mark.asyncio
async def test_p1_1a_run1_to_run2_prefix_stable_with_turn_hints_and_tool_loop():
    """Run #1 with exit_hint + fm_hint + multi-round tool turns must be an
    EXACT prefix of Run #2, eliminating 17/17 Run#1->#2 cache wipeout."""
    agent, _stored_history = _make_agent_with_memory_history()
    set_pending_turn_result(
        AGENT_ID, {"phase": "done_slice", "summary": "run 1 done"}
    )
    try:
        with (
            patch(
                "hiveweave.services.turn_exit.build_exit_contract_hint",
                AsyncMock(return_value="[EXIT_HINT_RUN1]"),
            ),
            patch(
                "hiveweave.services.failure_signature.recent_failure_memories_hint",
                AsyncMock(return_value="[FM_HINT_RUN1]"),
            ),
        ):
            msgs_run1 = await agent._build_messages("build feature W1", {})

        # Simulate Run #1 multi-round tool loop appended after msgs_run1
        tool_turn_msgs = [
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "call_1",
                        "type": "function",
                        "function": {"name": "read_file", "arguments": "{}"},
                    }
                ],
                "round": 0,
            },
            {
                "role": "tool",
                "tool_call_id": "call_1",
                "content": "file contents",
            },
            {"role": "assistant", "content": "Feature W1 implemented.", "round": 1},
        ]
        # Probe Run #1 round 0
        v1 = compare_and_record(AGENT_ID, msgs_run1, model_key=MODEL_KEY)
        assert v1["verdict"] == "no_baseline"

        # Complete Run #1 -> persists into conversation_turns
        with (
            patch(
                "hiveweave.services.task.TaskService.get_open_work_obligations",
                AsyncMock(return_value=[]),
            ),
            patch(
                "hiveweave.services.task.TaskService.list_delegated_in_flight",
                AsyncMock(return_value=[]),
            ),
            patch(
                "hiveweave.services.task.TaskService.clear_owner_parked_for_agent",
                AsyncMock(return_value=None),
            ),
            patch(
                "hiveweave.services.wait_contract.wait_contract_service.clear_waits",
                AsyncMock(return_value=None),
            ),
            patch.object(Agent, "_maybe_self_retrigger", AsyncMock()),
        ):
            await handle_completion(
                agent,
                {
                    "status": "ok",
                    "content": "Feature W1 implemented.",
                    "thinking": None,
                    "tool_calls": [],
                    "tool_turn_messages": tool_turn_msgs,
                    "rounds": 2,
                    "usage": None,
                },
                "build feature W1",
                {},
            )

        # UI chat_messages must NOT be polluted with turn hints
        saved_chat_arg = agent._chat_msg.save_message.await_args.args[0]
        assert "[EXIT_HINT_RUN1]" not in str(saved_chat_arg.get("content") or "")
        assert "[FM_HINT_RUN1]" not in str(saved_chat_arg.get("content") or "")
        # Internal mirror cleared after completion
        assert agent._last_turn_hint_messages == []

        # Run #2 builds messages with fresh hints
        with (
            patch(
                "hiveweave.services.turn_exit.build_exit_contract_hint",
                AsyncMock(return_value="[EXIT_HINT_RUN2]"),
            ),
            patch(
                "hiveweave.services.failure_signature.recent_failure_memories_hint",
                AsyncMock(return_value=""),
            ),
        ):
            msgs_run2 = await agent._build_messages("run tests now", {})

        # Exact prefix invariant: Run #1 wire messages (and Run #1 final round!)
        # must be an EXACT prefix of Run #2!
        assert msgs_run2[: len(msgs_run1)] == msgs_run1
        run1_final_round = msgs_run1 + [
            {k: v for k, v in m.items() if k != "round"} for m in tool_turn_msgs
        ]
        assert msgs_run2[: len(run1_final_round)] == run1_final_round

        # Probe verifies zero prefix mismatch
        v2 = compare_and_record(AGENT_ID, msgs_run2, model_key=MODEL_KEY)
        assert v2["verdict"] == "prefix_stable", v2
        assert v2["drifts"] == []
        assert v2["first_mismatch_index"] is None
    finally:
        clear_pending_turn_result(AGENT_ID)


@pytest.mark.asyncio
async def test_p1_1a_resume_hint_consumed_once_and_persisted_for_prefix_stability():
    """_pending_resume_hint is consumed once in _build_messages AND persisted
    into conversation_turns on completion so Run #2 stays prefix_stable."""
    agent, _stored_history = _make_agent_with_memory_history()
    agent._pending_resume_hint = "[RESUME CHECKPOINT]\nreason: safety_timeout"
    set_pending_turn_result(
        AGENT_ID, {"phase": "done_slice", "summary": "resumed ok"}
    )
    try:
        with (
            patch(
                "hiveweave.services.turn_exit.build_exit_contract_hint",
                AsyncMock(return_value=""),
            ),
            patch(
                "hiveweave.services.failure_signature.recent_failure_memories_hint",
                AsyncMock(return_value=""),
            ),
        ):
            msgs1 = await agent._build_messages("continue", {})
            assert agent._pending_resume_hint is None
            compare_and_record(AGENT_ID, msgs1, model_key=MODEL_KEY)

            with (
                patch(
                    "hiveweave.services.task.TaskService.get_open_work_obligations",
                    AsyncMock(return_value=[]),
                ),
                patch(
                    "hiveweave.services.task.TaskService.list_delegated_in_flight",
                    AsyncMock(return_value=[]),
                ),
                patch(
                    "hiveweave.services.task.TaskService.clear_owner_parked_for_agent",
                    AsyncMock(return_value=None),
                ),
                patch(
                    "hiveweave.services.wait_contract.wait_contract_service.clear_waits",
                    AsyncMock(return_value=None),
                ),
                patch.object(Agent, "_maybe_self_retrigger", AsyncMock()),
            ):
                await handle_completion(
                    agent,
                    {
                        "status": "ok",
                        "content": "resumed ok",
                        "thinking": None,
                        "tool_calls": [],
                        "tool_turn_messages": [
                            {"role": "assistant", "content": "resumed ok"}
                        ],
                        "rounds": 1,
                        "usage": None,
                    },
                    "continue",
                    {},
                )

            msgs2 = await agent._build_messages("next step", {})
            assert msgs2[: len(msgs1)] == msgs1
            v2 = compare_and_record(AGENT_ID, msgs2, model_key=MODEL_KEY)
            assert v2["verdict"] == "prefix_stable", v2
    finally:
        clear_pending_turn_result(AGENT_ID)


# ═══════════════════════════════════════════════════════════════
# 2. P1-1b: Probe TTL-First Classification & tail_hint_drift Hardening
# ═══════════════════════════════════════════════════════════════


def test_p1_1b_ttl_expired_classified_before_drift_tinglan_replay():
    """Replay 听澜 094adaa1: 54.85 min idle (3291s) + cr=0 + prefix drift
    must classify as cache_window_expired (ttl_expired=True), NOT drift_zero_hit."""
    msgs1 = [
        {"role": "system", "content": "IDENTITY"},
        {"role": "user", "content": "task 1"},
        {"role": "assistant", "content": "done 1"},
        {"role": "user", "content": "task 2"},
        {"role": "user", "content": "[EXIT_HINT]"},
    ]
    msgs2 = [
        {"role": "system", "content": "IDENTITY"},
        {"role": "user", "content": "task 1"},
        {"role": "assistant", "content": "done 1"},
        {"role": "user", "content": "task 2"},
        {"role": "assistant", "content": "done 2"},
        {"role": "user", "content": "signoff"},
        {"role": "user", "content": "[EXIT_HINT]"},
    ]
    t0 = 1_700_000_000.0
    compare_and_record("tinglan", msgs1, model_key=MODEL_KEY, now=t0)
    v2 = compare_and_record(
        "tinglan", msgs2, model_key=MODEL_KEY, now=t0 + 3291.0
    )
    assert v2["gap_s"] == 3291.0
    assert v2["drifts"] == ["history_rewritten"]

    r = report_cache_readout(
        "tinglan", input_tokens=320_737, cache_read=0, cache_creation=0
    )
    assert r is not None
    assert r["final"] == "cache_window_expired", r
    assert r["ttl_expired"] is True
    assert r["idle_ms"] == 3_291_000
    # Diagnostics preserved even though TTL won the final verdict
    assert r["drifts"] == ["history_rewritten"]

    payload = json.loads(_cache_drifts_payload(r) or "{}")
    assert payload["ttl_expired"] is True
    assert payload["idle_ms"] == 3_291_000


def test_p1_1b_live_window_drift_still_reports_drift_zero_hit():
    """Within live cache window (gap_s=2.6s < CACHE_TTL_MS), real prefix drift
    with cr=0 MUST still classify as drift_zero_hit."""
    t0 = 1_700_000_000.0
    compare_and_record(
        "live-agent",
        [{"role": "system", "content": "SYS"}, {"role": "user", "content": "u1"}],
        model_key=MODEL_KEY,
        now=t0,
    )
    compare_and_record(
        "live-agent",
        [{"role": "system", "content": "SYS-CHANGED"}, {"role": "user", "content": "u1"}],
        model_key=MODEL_KEY,
        now=t0 + 2.6,
    )
    r = report_cache_readout(
        "live-agent", input_tokens=50_000, cache_read=0, cache_creation=0
    )
    assert r is not None
    assert r["final"] == "drift_zero_hit"
    assert r["ttl_expired"] is False
    assert r["idle_ms"] == 2600


def test_p1_1b_custom_ttl_ms_respects_anthropic_1h_window():
    """With 1h TTL (3_600_000 ms), 10 min idle + drift is drift_zero_hit,
    while 65 min idle + drift is cache_window_expired."""
    t0 = 1_700_000_000.0
    # 10 min idle under 1h TTL -> still live -> drift_zero_hit
    compare_and_record(
        "anth-live",
        [{"role": "system", "content": "S1"}, {"role": "user", "content": "u1"}],
        model_key="claude@anth",
        now=t0,
    )
    compare_and_record(
        "anth-live",
        [{"role": "system", "content": "S2"}, {"role": "user", "content": "u1"}],
        model_key="claude@anth",
        now=t0 + 600.0,
    )
    r_live = report_cache_readout(
        "anth-live",
        input_tokens=10_000,
        cache_read=0,
        cache_creation=0,
        ttl_ms=60 * 60 * 1000,
    )
    assert r_live is not None
    assert r_live["final"] == "drift_zero_hit"
    assert r_live["ttl_expired"] is False

    # 65 min idle under 1h TTL -> expired -> cache_window_expired
    compare_and_record(
        "anth-exp",
        [{"role": "system", "content": "S1"}, {"role": "user", "content": "u1"}],
        model_key="claude@anth",
        now=t0,
    )
    compare_and_record(
        "anth-exp",
        [{"role": "system", "content": "S2"}, {"role": "user", "content": "u1"}],
        model_key="claude@anth",
        now=t0 + 3900.0,
    )
    r_exp = report_cache_readout(
        "anth-exp",
        input_tokens=10_000,
        cache_read=0,
        cache_creation=0,
        ttl_ms=60 * 60 * 1000,
    )
    assert r_exp is not None
    assert r_exp["final"] == "cache_window_expired"
    assert r_exp["ttl_expired"] is True


def test_p1_1b_sandwiched_hint_removal_is_history_rewritten_not_tail_hint_drift():
    """Deleting a separate trailing hint message shifts assistant/tool turns
    left by 1 (role changes user -> assistant at fmi) -> MUST report
    history_rewritten, NOT harmless tail_hint_drift."""
    run1 = [
        {"role": "system", "content": "IDENTITY"},
        {"role": "user", "content": "task 1"},
        {"role": "user", "content": "[EXIT_HINT]"},
    ]
    run2_stripped = [
        {"role": "system", "content": "IDENTITY"},
        {"role": "user", "content": "task 1"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [{"id": "t1", "type": "function", "function": {"name": "ls", "arguments": "{}"}}],
        },
        {"role": "tool", "tool_call_id": "t1", "content": "ok"},
        {"role": "assistant", "content": "done"},
        {"role": "user", "content": "task 2"},
        {"role": "user", "content": "[EXIT_HINT]"},
    ]
    compare_and_record("m03-wipe", run1, model_key=MODEL_KEY)
    v = compare_and_record("m03-wipe", run2_stripped, model_key=MODEL_KEY)
    assert v["first_mismatch_index"] == 1
    assert v["drifts"] == ["history_rewritten"], v
    assert "tail_hint_drift" not in v["drifts"]


def test_p1_1b_inplace_tail_edit_before_multi_turn_tool_loop_is_history_rewritten():
    """Even when slot role remains user->user, stripping a hint that sat before
    a multi-turn tool loop wiped out the tool-loop KV cache -> history_rewritten."""
    run1 = [
        {"role": "system", "content": "IDENTITY"},
        {"role": "user", "content": "q1"},
        {"role": "assistant", "content": "a1"},
        {"role": "user", "content": "go|exit_hint"},
    ]
    run2 = [
        {"role": "system", "content": "IDENTITY"},
        {"role": "user", "content": "q1"},
        {"role": "assistant", "content": "a1"},
        {"role": "user", "content": "go"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "bash", "arguments": "{}"}}],
        },
        {"role": "tool", "tool_call_id": "c1", "content": "out"},
        {"role": "assistant", "content": "finished"},
        {"role": "user", "content": "next"},
    ]
    compare_and_record("m03-tools", run1, model_key=MODEL_KEY)
    v = compare_and_record("m03-tools", run2, model_key=MODEL_KEY)
    assert v["first_mismatch_index"] == 2
    assert v["drifts"] == ["history_rewritten"], v


def test_p1_1b_mismatch_at_len_minus_2_is_never_tail_hint_drift():
    """Mismatch at <= len(prev_d) - 2 is always history_rewritten."""
    run1 = [
        {"role": "system", "content": "IDENTITY"},
        {"role": "user", "content": "q1"},
        {"role": "assistant", "content": "a1"},
        {"role": "user", "content": "q2"},
    ]
    run2 = [
        {"role": "system", "content": "IDENTITY"},
        {"role": "user", "content": "q1"},
        {"role": "assistant", "content": "a1-EDITED"},
        {"role": "user", "content": "q2"},
        {"role": "assistant", "content": "a2"},
        {"role": "user", "content": "q3"},
    ]
    compare_and_record("m03-mid", run1, model_key=MODEL_KEY)
    v = compare_and_record("m03-mid", run2, model_key=MODEL_KEY)
    assert v["first_mismatch_index"] == 1  # len(prev_d) - 2
    assert v["drifts"] == ["history_rewritten"]


def test_p1_1b_inner_drift_cleared_between_runs():
    """Stale _inner_drift from Run #1 must not contaminate Run #2."""
    msgs = [{"role": "system", "content": "S1"}, {"role": "user", "content": "u1"}]
    compare_and_record("a-clr", msgs, model_key=MODEL_KEY, slot="run_first")
    compare_and_record(
        "a-clr",
        [{"role": "system", "content": "S1"}, {"role": "user", "content": "mutated"}],
        slot="run_inner",
    )
    # New run_first clears stale _inner_drift
    compare_and_record("a-clr", msgs, model_key=MODEL_KEY, slot="run_first")
    r = report_cache_readout("a-clr", input_tokens=5000, cache_read=0, cache_creation=0)
    assert r is not None
    assert r["final"] == "cache_window_expired"
    assert CACHE_TTL_MS == 5 * 60 * 1000


# ═══════════════════════════════════════════════════════════════
# 3. P1-1c: DeepSeek ds_miss Single-Source Accounting
# ═══════════════════════════════════════════════════════════════


@pytest.mark.asyncio
async def test_p1_1c_deepseek_ds_miss_no_double_count_and_preserves_unreported(project_env):
    """Replay verifier b532efba: prompt_cache_miss_tokens must land ONLY in
    input_tokens with cache_creation_tokens=0 and creation_unreported=1."""
    raw_chunk = {
        "usage": {
            "prompt_tokens": 15_000,
            "completion_tokens": 300,
            "total_tokens": 15_300,
            "prompt_cache_hit_tokens": 260,
            "prompt_cache_miss_tokens": 14_740,
        }
    }
    extracted = OpenAIHandler.extract_usage(raw_chunk)
    assert extracted is not None
    assert "cache_creation" not in extracted
    assert extracted["cache_read"] == 260
    assert extracted["prompt_cache_miss_tokens"] == 14_740

    norm = normalize_usage(extracted, "openai-compatible")
    assert norm is not None
    assert norm["input"] == 14_740
    assert norm["output"] == 300
    assert norm["cache_read"] == 260
    assert norm["cache_creation"] == 0
    assert norm["total"] == 15_040
    assert norm["cache_creation_reported"] == 0
    # R3 denominator identity: input + cache_read + cache_creation == prompt_tokens
    assert norm["input"] + norm["cache_read"] + norm["cache_creation"] == 15_000

    # Defensive check: even if a legacy payload passed both ds_miss and cache_creation
    synthetic = {**extracted, "cache_creation": 14_740}
    norm_def = normalize_usage(synthetic, "openai-compatible")
    assert norm_def is not None
    assert norm_def["input"] == 14_740
    assert norm_def["cache_creation"] == 0
    assert norm_def["cache_creation_reported"] == 0
    assert norm_def["total"] == 15_040

    # End-to-end DB persistence check
    await token_meter.record_rounds(
        agent_id=AGENT_ID,
        project_id=PROJECT_ID,
        run_id="run-b532efba",
        rounds=[norm],
        model_id="deepseek-v4.1-flash",
        provider="openai-compatible",
        request_type="verifier",
    )
    conn = project_env["conn"]
    cur = await conn.execute(
        "SELECT input_tokens, cache_read_tokens, cache_creation_tokens, "
        "total_tokens, creation_unreported FROM llm_usage WHERE run_id='run-b532efba'"
    )
    row = await cur.fetchone()
    assert tuple(row) == (14_740, 260, 0, 15_040, 1)


def test_p1_1c_anthropic_cache_creation_unaffected():
    """Anthropic disjoint usage keeps cache_creation and reported=1 untouched."""
    extracted = AnthropicHandler.extract_usage({
        "usage": {
            "input_tokens": 120,
            "output_tokens": 80,
            "cache_read_input_tokens": 4000,
            "cache_creation_input_tokens": 900,
        }
    })
    assert extracted is not None
    norm = normalize_usage(extracted, "anthropic")
    assert norm is not None
    assert norm["input"] == 120
    assert norm["cache_read"] == 4000
    assert norm["cache_creation"] == 900
    assert norm["cache_creation_reported"] == 1
    assert norm["total"] == 120 + 80 + 900


# ═══════════════════════════════════════════════════════════════
# 4. P1-4b: llm_usage.task_id Wiring
# ═══════════════════════════════════════════════════════════════


@pytest.mark.asyncio
async def test_p1_4b_resolve_active_task_id_priority():
    """Explicit opts > bound _current_task_id > DB running > DB claimed > None."""
    agent, _ = _make_agent_with_memory_history()

    # 1. Explicit opts["task_id"] wins
    assert await agent._resolve_active_task_id({"task_id": "  task-explicit  "}) == "task-explicit"

    # 2. DB running preferred over claimed (even if claimed appears first!)
    fake_tasks = [
        {"id": "task-arch", "status": "running", "is_archived": 1},
        {"id": "task-claimed", "status": "claimed", "is_archived": 0},
        {"id": "task-running", "status": "running", "is_archived": 0},
    ]
    with patch(
        "hiveweave.services.task.TaskService.list_tasks",
        AsyncMock(return_value=fake_tasks),
    ):
        assert await agent._resolve_active_task_id({}) == "task-running"

    # 3. Falls back to claimed when no running task
    with patch(
        "hiveweave.services.task.TaskService.list_tasks",
        AsyncMock(
            return_value=[
                {"id": "task-closed", "status": "closed", "is_archived": 0},
                {"id": "task-claimed-only", "status": "claimed", "is_archived": 0},
            ]
        ),
    ):
        assert await agent._resolve_active_task_id({}) == "task-claimed-only"

    # 4. None when no active tasks
    with patch(
        "hiveweave.services.task.TaskService.list_tasks",
        AsyncMock(return_value=[{"id": "t-done", "status": "closed", "is_archived": 0}]),
    ):
        assert await agent._resolve_active_task_id({}) is None


@pytest.mark.asyncio
async def test_p1_4b_incremental_flusher_writes_task_id_before_stream_returns(project_env):
    """P1-4b root cause test: _current_task_id MUST be populated BEFORE
    IncrementalUsageFlusher flushes rounds during streamer.stream(), so
    llm_usage.task_id is non-NULL on every round."""
    from hiveweave.agents.helpers.usage_flush import IncrementalUsageFlusher

    agent, _ = _make_agent_with_memory_history()
    agent._current_run_id = "run-task-wired"

    with patch(
        "hiveweave.services.task.TaskService.list_tasks",
        AsyncMock(
            return_value=[
                {"id": "task-w1-001", "status": "running", "is_archived": 0}
            ]
        ),
    ):
        agent._current_task_id = await agent._resolve_active_task_id({})

    flusher = IncrementalUsageFlusher(
        agent,
        {"model_id": "deepseek-v4.1-flash", "provider_type": "openai-compatible"},
    )
    flusher.on_usage({"input": 1000, "output": 50, "cache_read": 9000, "cache_creation": 0, "total": 1050})
    flusher.on_usage({"input": 200, "output": 30, "cache_read": 10000, "cache_creation": 0, "total": 230})
    await flusher.flush_and_drain(clear=True)

    conn = project_env["conn"]
    cur = await conn.execute(
        "SELECT task_id FROM llm_usage WHERE run_id='run-task-wired' ORDER BY rowid"
    )
    rows = [r[0] for r in await cur.fetchall()]
    assert rows == ["task-w1-001", "task-w1-001"]


@pytest.mark.asyncio
async def test_p1_4b_on_tool_call_binds_task_id_and_backfill_fills_round0(project_env):
    """If Round 0 flushes with task_id=NULL before the agent calls start_task,
    _on_tool_call binds _current_task_id for subsequent rounds and
    backfill_run_task_id populates Round 0's NULL task_id."""
    agent, _ = _make_agent_with_memory_history()
    agent._current_run_id = "run-mid-bind"
    agent._current_task_id = None

    # Round 0 flushed before task was started
    await token_meter.record_rounds(
        agent_id=AGENT_ID,
        project_id=PROJECT_ID,
        run_id="run-mid-bind",
        task_id=agent._current_task_id,
        rounds=[{"input": 500, "output": 20, "cache_read": 0, "cache_creation": 0, "total": 520}],
        model_id="deepseek-v4.1-flash",
        provider="openai-compatible",
        request_type="main",
    )

    # Failed start_task must NOT bind task_id
    with patch(
        "hiveweave.agents.streaming.on_tool_call",
        AsyncMock(return_value={"role": "tool", "content": "err", "tool_call_id": "c0", "success": False}),
    ):
        await agent._on_tool_call("start_task", json.dumps({"taskId": "task-bad"}), "c0")
    assert agent._current_task_id is None

    # Successful start_task binds task_id
    with patch(
        "hiveweave.agents.streaming.on_tool_call",
        AsyncMock(return_value={"role": "tool", "content": "ok", "tool_call_id": "c1", "success": True}),
    ):
        await agent._on_tool_call("start_task", json.dumps({"taskId": "task-mid-42"}), "c1")
    assert agent._current_task_id == "task-mid-42"

    # Round 1 flushed with bound task_id
    await token_meter.record_rounds(
        agent_id=AGENT_ID,
        project_id=PROJECT_ID,
        run_id="run-mid-bind",
        task_id=agent._current_task_id,
        rounds=[{"input": 100, "output": 10, "cache_read": 500, "cache_creation": 0, "total": 110}],
        model_id="deepseek-v4.1-flash",
        provider="openai-compatible",
        request_type="main",
        round_offset=1,
    )

    # End-of-attempt backfill fills Round 0's NULL
    await token_meter.backfill_run_task_id(AGENT_ID, "run-mid-bind", agent._current_task_id)

    conn = project_env["conn"]
    cur = await conn.execute(
        "SELECT task_id FROM llm_usage WHERE run_id='run-mid-bind' ORDER BY rowid"
    )
    rows = [r[0] for r in await cur.fetchall()]
    assert rows == ["task-mid-42", "task-mid-42"]


@pytest.mark.asyncio
async def test_p1_4b_record_rounds_normalizes_blank_and_supports_round_task_id(project_env):
    """Blank task_id normalizes to NULL; per-round task_id overrides batch value."""
    await token_meter.record_rounds(
        agent_id=AGENT_ID,
        project_id=PROJECT_ID,
        run_id="run-norm-tid",
        task_id="   ",
        rounds=[
            {"input": 10, "output": 5, "total": 15},
            {"input": 20, "output": 5, "total": 25, "task_id": "task-override"},
        ],
        model_id="m",
        provider="openai-compatible",
        request_type="main",
    )
    conn = project_env["conn"]
    cur = await conn.execute(
        "SELECT task_id FROM llm_usage WHERE run_id='run-norm-tid' ORDER BY rowid"
    )
    rows = [r[0] for r in await cur.fetchall()]
    assert rows == [None, "task-override"]


@pytest.mark.asyncio
async def test_p1_4b_run_llm_resolves_task_id_before_streaming(project_env):
    """End-to-end _run_llm check: task_id is resolved BEFORE streamer.stream()
    fires usage_sink so the first round already carries task_id in SQLite."""
    agent, _ = _make_agent_with_memory_history()
    agent._run_ledger = MagicMock()
    agent._run_ledger.create_run = AsyncMock(return_value="run-e2e-tid")
    agent._run_ledger.check_budget = AsyncMock(return_value=(False, ""))
    agent._run_ledger.set_run_fact = AsyncMock()
    agent._resume_upstream_attempt = AsyncMock(return_value=0)
    agent._get_model_config = AsyncMock(
        return_value={
            "id": "m1",
            "name": "DeepSeek",
            "model_id": "deepseek-v4.1-flash",
            "provider_type": "openai-compatible",
            "base_url": "https://example.invalid/v1",
            "api_key": "k",
        }
    )
    agent._get_max_tool_rounds = MagicMock(return_value=10)
    agent._broadcast_stream_event = MagicMock()
    agent._start_heartbeat = MagicMock()
    agent._stop_heartbeat = MagicMock()
    agent._settle_steer_channel = AsyncMock()
    agent._handle_completion = AsyncMock()
    agent._cancel_safety_timer = MagicMock()
    agent._reset_to_idle = MagicMock()
    agent._build_messages = AsyncMock(
        return_value=[{"role": "system", "content": "S1"}, {"role": "user", "content": "hi"}]
    )

    seen_task_ids_during_stream: list[str | None] = []

    async def _fake_stream(self_streamer, **kwargs):
        sink = kwargs["usage_sink"]
        seen_task_ids_during_stream.append(agent._current_task_id)
        sink({"input": 300, "output": 40, "cache_read": 0, "cache_creation": 0, "total": 340})
        await asyncio.sleep(0)
        return {
            "status": "ok",
            "content": "all done",
            "thinking": None,
            "tool_calls": [],
            "tool_turn_messages": [{"role": "assistant", "content": "all done"}],
            "rounds": 1,
            "usage": None,
        }

    with (
        patch(
            "hiveweave.services.task.TaskService.list_tasks",
            AsyncMock(
                return_value=[
                    {"id": "task-live-99", "status": "running", "is_archived": 0}
                ]
            ),
        ),
        patch("hiveweave.agents.agent.Streamer.stream", _fake_stream),
    ):
        await agent._run_llm("hi", {}, interrupted_run_id=None)

    assert seen_task_ids_during_stream == ["task-live-99"]
    conn = project_env["conn"]
    cur = await conn.execute(
        "SELECT task_id, run_id FROM llm_usage WHERE run_id='run-e2e-tid'"
    )
    rows = [tuple(r) for r in await cur.fetchall()]
    assert rows == [("task-live-99", "run-e2e-tid")]
