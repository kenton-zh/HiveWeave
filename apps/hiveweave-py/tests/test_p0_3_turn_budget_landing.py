"""P0-3（TEST_DSH_93）：1710s 回合墙要走**流内软着陆**，不是外层整杀。

病灶：auto 模式下 `hard_deadline=None` ⇒ 传给 `_stream_with_empty_retry` 的
`budget_deadline` 也是 None ⇒ 流内 `budget_cut` 不可达；到点只能被
`core.wait_for(HARD+30)` 整杀成 error，下个 run 从头再来。

修法：流级截止与「回合预算是否武装」解耦 —— auto 也传
`loop_start + HARD_TOTAL_TIMEOUT_S - GRACE`；到点走既有
`_budget_exhausted_result`（status=ok + budget_exhausted=True）。
legacy 的 `hard_deadline - GRACE` 逐字节不变。
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

import hiveweave.llm.streamer.tool_loop as tool_loop_module
from hiveweave.config import settings
from hiveweave.llm.streamer.core import Streamer


@pytest.fixture
def legacy_mode(monkeypatch):
    monkeypatch.setattr(settings, "turn_exit_mode", "legacy")


@pytest.fixture
def auto_mode(monkeypatch):
    monkeypatch.setattr(settings, "turn_exit_mode", "auto")


class _FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.t = start

    def monotonic(self) -> float:
        return self.t


class _FakeProvider:
    provider_type = "fake"
    model_name = "fake-model"
    fallback = None
    max_output_tokens = 4096
    supports_thinking = False
    context_window = 128_000


def _make_streamer() -> Streamer:
    provider_factory = MagicMock()
    provider_factory.create.return_value = _FakeProvider()
    breaker = MagicMock()
    breaker.register = AsyncMock()
    breaker.check = AsyncMock(return_value=MagicMock(allowed=True, fallback=None))
    breaker.report_failure = AsyncMock()
    breaker.report_success = AsyncMock()
    streamer = Streamer(
        provider_factory_inst=provider_factory,
        circuit_breaker_inst=breaker,
        retry_handler=MagicMock(),
    )
    streamer._trim_context_if_needed = lambda messages, provider: messages  # type: ignore[method-assign]

    async def _ident_pressure(messages, provider, **kwargs):
        return messages

    streamer._pressure_compact_if_needed = _ident_pressure  # type: ignore[method-assign]
    streamer._maybe_inject_mid_round_reminder = (  # type: ignore[method-assign]
        lambda messages, round_num, cap: messages
    )
    return streamer


def _patch_clock(monkeypatch, clock: _FakeClock) -> None:
    monkeypatch.setattr(
        tool_loop_module, "time", SimpleNamespace(monotonic=clock.monotonic)
    )


async def _drive(streamer, fake_stream, max_rounds: int = 6) -> dict:
    streamer._stream_with_empty_retry = fake_stream  # type: ignore[method-assign]
    streamer._execute_tools = AsyncMock(  # type: ignore[method-assign]
        return_value=(
            [{"role": "tool", "content": "ok", "tool_call_id": "tc-1"}],
            set(), set(), set(), False,
        )
    )
    return await streamer._run_tool_loop(
        agent_id="a1",
        provider=_FakeProvider(),
        provider_name="fake",
        messages=[{"role": "user", "content": "hi"}],
        tools=None,
        on_delta=None,
        on_tool_call=AsyncMock(),
        max_tool_rounds=max_rounds,
    )


async def test_auto_stream_deadline_is_armed(monkeypatch, auto_mode):
    """核心回归：auto 下必须给出非空 budget_deadline（旧实现为 None）。"""
    clock = _FakeClock()
    _patch_clock(monkeypatch, clock)
    streamer = _make_streamer()
    seen: list[float | None] = []

    async def fake_stream(*, budget_deadline=None, **_kw):
        seen.append(budget_deadline)
        return {
            "status": "ok", "text": "done", "thinking": "",
            "tool_calls": [], "finish_reason": "stop", "usage": None,
        }

    result = await _drive(streamer, fake_stream)

    assert result["status"] == "ok"
    assert seen and seen[0] is not None, "auto 下流级截止必须武装"
    expected = (
        clock.t + tool_loop_module.HARD_TOTAL_TIMEOUT_S
        - tool_loop_module.TURN_STREAM_CUT_GRACE_S
    )
    assert abs(seen[0] - expected) < 1.0
    # 必须早于外层 wait_for（HARD+30）：否则软着陆赶不上，仍会被整杀。
    assert seen[0] < clock.t + tool_loop_module.HARD_TOTAL_TIMEOUT_S


async def test_auto_budget_cut_lands_instead_of_error(monkeypatch, auto_mode):
    """流内 budget_cut ⇒ status=ok + budget_exhausted（不是 error）。"""
    clock = _FakeClock()
    _patch_clock(monkeypatch, clock)
    streamer = _make_streamer()

    async def fake_stream(**_kw):
        return {
            "status": "ok", "text": "half", "thinking": "",
            "tool_calls": [], "finish_reason": "length",
            "usage": None, "budget_cut": True,
        }

    result = await _drive(streamer, fake_stream, max_rounds=1)

    assert result["status"] == "ok"
    assert result.get("budget_exhausted") is True
    assert result.get("steering_reason")


async def test_legacy_deadline_unchanged(monkeypatch, legacy_mode):
    """legacy 仍用 hard_deadline - GRACE（逐字节不动）。"""
    clock = _FakeClock()
    _patch_clock(monkeypatch, clock)
    streamer = _make_streamer()
    seen: list[float | None] = []

    async def fake_stream(*, budget_deadline=None, **_kw):
        seen.append(budget_deadline)
        return {
            "status": "ok", "text": "done", "thinking": "",
            "tool_calls": [], "finish_reason": "stop", "usage": None,
        }

    await _drive(streamer, fake_stream)
    expected = (
        clock.t + tool_loop_module.HARD_TOTAL_TIMEOUT_S
        - tool_loop_module.TURN_STREAM_CUT_GRACE_S
    )
    assert abs(seen[0] - expected) < 1.0
    # 必须早于外层 wait_for（HARD+30）：否则软着陆赶不上，仍会被整杀。
    assert seen[0] < clock.t + tool_loop_module.HARD_TOTAL_TIMEOUT_S


async def test_positive_control_no_cut_without_budget_cut(monkeypatch, auto_mode):
    """阳性对照：没有 budget_cut 时不得伪造软着陆（防「恒切断」假绿）。"""
    clock = _FakeClock()
    _patch_clock(monkeypatch, clock)
    streamer = _make_streamer()

    async def fake_stream(**_kw):
        return {
            "status": "ok", "text": "done", "thinking": "",
            "tool_calls": [], "finish_reason": "stop", "usage": None,
        }

    result = await _drive(streamer, fake_stream)
    assert result["status"] == "ok"
    assert not result.get("budget_exhausted")
