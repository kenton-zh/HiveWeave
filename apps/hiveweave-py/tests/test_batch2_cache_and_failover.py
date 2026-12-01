"""Batch 2 regressions: P1-3 ephemeral tail hints, P1-4 sticky failover & compactor fallback."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest


# ── P1-3: index-0 dialog stability ─────


def test_probe_index0_single_msg_not_labeled_tail_hint_drift():
    from hiveweave.llm.streamer import probe

    probe.reset_probe("agent-idx0")
    probe.compare_and_record(
        "agent-idx0",
        [{"role": "system", "content": "sys"}, {"role": "user", "content": "hello v1"}],
        model_key="p@m",
    )
    v = probe.compare_and_record(
        "agent-idx0",
        [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "hello v2"},
            {"role": "assistant", "content": "reply"},
        ],
        model_key="p@m",
    )
    assert v["first_mismatch_index"] == 0
    assert "history_rewritten" in v["drifts"]
    assert "tail_hint_drift" not in v["drifts"]
    probe.reset_probe("agent-idx0")


@pytest.mark.asyncio
async def test_agent_build_messages_isolates_hints_into_ephemeral_trailing_msg():
    from hiveweave.agents.agent import Agent

    agent = Agent.__new__(Agent)
    agent.id = "agent-hints"
    agent.project_id = "proj-hints"
    agent._pending_resume_hint = None
    agent._get_identity_prompt = MagicMock(return_value="identity")
    agent._build_context_prompt = AsyncMock(return_value="ctx")
    agent._conversation = SimpleNamespace(
        get_compacted_prefix=MagicMock(return_value=None),
        get_history=AsyncMock(return_value=[]),
    )

    with patch(
        "hiveweave.services.turn_exit.build_exit_contract_hint",
        new=AsyncMock(return_value="[EXIT_HINT]"),
    ), patch(
        "hiveweave.services.failure_signature.recent_failure_memories_hint",
        new=AsyncMock(return_value="[FM_HINT]"),
    ):
        msgs = await agent._build_messages("original instruction", {})

    user_msgs = [m for m in msgs if m["role"] == "user"]
    assert len(user_msgs) == 2
    assert user_msgs[0]["content"] == "original instruction"
    assert "[EXIT_HINT]" in user_msgs[1]["content"]
    assert "[FM_HINT]" in user_msgs[1]["content"]


# ── P1-4: Agent-level sticky 300s failover + compactor fallback ───────


@pytest.mark.asyncio
async def test_run_failover_sticky_cooldown_across_turns():
    from hiveweave.llm.failover import (
        RunFailover,
        clear_sticky_overrides,
        record_sticky_override,
    )

    clear_sticky_overrides("agent-sticky")
    primary = {"id": "m-primary", "model_id": "hungerg-free", "provider_type": "openai", "base_url": "https://gw", "api_key": "k"}
    backup = {"id": "m-backup", "model_id": "beam-free", "provider_type": "openai", "base_url": "https://gw", "api_key": "k"}

    record_sticky_override("agent-sticky", primary, backup, cooldown_s=300.0)

    # Next turn gets a fresh RunFailover instance -> bind_primary reuses sticky backup
    fo2 = RunFailover()
    fo2.bind_primary(primary, agent_id="agent-sticky")
    assert fo2.effective_config(primary) == backup

    # Without agent_id (unit/legacy reset contract), bind_primary keeps primary
    fo3 = RunFailover()
    fo3.bind_primary(primary)
    assert fo3.effective_config(primary) == primary

    clear_sticky_overrides("agent-sticky")


@pytest.mark.asyncio
async def test_compactor_llm_fails_over_on_429_instead_of_hard_trim():
    from hiveweave.conversation.compaction import _call_compactor_llm
    from hiveweave.llm.failover import clear_sticky_overrides, get_sticky_override

    clear_sticky_overrides("agent-compact-fo")
    primary = {
        "id": "p-id",
        "model_id": "hungerg-free",
        "provider_type": "openai",
        "base_url": "https://gw/v1",
        "api_key": "k1",
    }
    backup = {
        "id": "b-id",
        "model_id": "beam-free",
        "provider_type": "openai",
        "base_url": "https://gw/v1",
        "api_key": "k1",
    }

    calls: list[str] = []

    class _FakeResp:
        def __init__(self, status_code: int, body: dict):
            self.status_code = status_code
            self._body = body

        def json(self):
            return self._body

    class _FakeClient:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, json=None, headers=None):
            calls.append(str((json or {}).get("model") or ""))
            if len(calls) == 1:
                return _FakeResp(429, {"error": {"message": "rate_limit"}})
            return _FakeResp(
                200,
                {
                    "choices": [{"message": {"content": "clean summary"}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 50, "completion_tokens": 10},
                },
            )

    with patch("httpx.AsyncClient", _FakeClient), patch(
        "hiveweave.llm.failover._pick_candidate",
        new=AsyncMock(return_value=backup),
    ):
        res = await _call_compactor_llm(
            primary,
            "summarize history",
            agent_id="agent-compact-fo",
        )

    assert res == "clean summary"
    assert calls == ["hungerg-free", "beam-free"]
    assert get_sticky_override("agent-compact-fo", primary) == backup
    clear_sticky_overrides("agent-compact-fo")
