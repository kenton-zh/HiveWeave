"""P0-4 工作集摘要判据守卫（TEST_DSH_94 §六 P0-4）。

三条判据：
1. 尾段已吃满 `retain_at` ⇒ **不发起**摘要请求（尾段自己就会触发硬裁）。
2. 头 < 最小头阈值 ⇒ 不发起（实测 103 次的头只有 36 token）。
3. 采用判据 = `after < compacted_total`（比压缩前更小），不是「低于保留线」
   —— 后者在 split 非 None 时恒假，摘要永远被丢。

⚠ 这些用例**不**证明「摘要质量」，只证明「不该花的钱不再花、该采用的会采用」。
"""

from __future__ import annotations

import pytest

from hiveweave.llm.streamer.context import ContextMixin


class _Provider:
    """占位 provider：用例全部走 summarize 回调，provider 不被触碰。"""

    max_output_tokens = 8_000
    supports_thinking = False


class _Harness(ContextMixin):
    """把预算与裁剪都钉死的子类，保证用例只测摘要判据本身。"""

    _context_rewrote = False

    def __init__(self, *, usable: int, retain_at: int, pressure_at: int = None):
        self._usable = usable
        self._retain_at = retain_at
        self._pressure_at = pressure_at if pressure_at is not None else usable * 8 // 10
        self.summarize_calls = 0

    def _working_set_budgets(self, provider):
        return self._usable, self._pressure_at, self._retain_at

    def _compact_overflow_messages(self, messages):
        return messages

    def _drop_orphan_tool_artifacts(self, messages):
        return messages

    def _warm_main_prefix_for_working_set(self, agent_id, provider, messages):
        return None

    def _hard_trim_tail(self, messages, retain_at):
        return messages


def _msg(role: str, tokens: int) -> dict:
    # 估算器对 ASCII 是 4 字符 / token
    return {"role": role, "content": "x" * (tokens * 4)}


def _messages(head_tokens: int, tail_tokens: int) -> list[dict]:
    msgs = [{"role": "system", "content": "sys"}]
    spent = 0
    i = 0
    while spent < head_tokens:
        chunk = min(200, head_tokens - spent)
        msgs.append(_msg("assistant", chunk))
        msgs.append({"role": "tool", "tool_call_id": "c%d" % i,
                     "content": "y" * (chunk * 4)})
        spent += chunk * 2
        i += 1
    # 尾段合计 = tail_tokens（拆成 assistant + tool 一对，避免翻倍）
    half = tail_tokens // 2
    msgs.append(_msg("assistant", half))
    msgs.append({"role": "tool", "tool_call_id": "tail",
                 "content": "z" * ((tail_tokens - half) * 4)})
    return msgs


async def _run(h, msgs, summary_text):
    async def _summarize(_transcript: str) -> str:
        h.summarize_calls += 1
        return summary_text

    return await h._pressure_compact_if_needed(
        msgs, _Provider(), summarize=_summarize, agent_id="a1"
    )


@pytest.mark.asyncio
async def test_tail_fills_budget_skips_summary():
    """①尾段自己已越过压力线 ⇒ 一次摘要请求都不发（头再大也没用）。"""
    h = _Harness(usable=10_000, retain_at=1_000, pressure_at=5_000)
    out = await _run(h, _messages(head_tokens=3_000, tail_tokens=9_000), "S" * 400)
    assert h.summarize_calls == 0
    assert out is not None  # 硬裁路径仍在（安全网不删）


@pytest.mark.asyncio
async def test_head_too_small_skips_summary():
    """②头 < max(2048, retain×0.125) ⇒ 不发请求（线上 36 token 的那种）。"""
    h = _Harness(usable=10_000, retain_at=1_000, pressure_at=5_000)
    out = await _run(h, _messages(head_tokens=40, tail_tokens=1_200), "S" * 400)
    assert h.summarize_calls == 0


@pytest.mark.asyncio
async def test_summary_larger_than_head_is_discarded():
    """③摘要比头还长 ⇒ 不采用，且不置 `_context_rewrote`。"""
    h = _Harness(usable=20_000, retain_at=1_000, pressure_at=3_000)
    # head ≈ 2,200（刚好过最小头线 2,048），摘要 3,000 ⇒ after > before
    out = await _run(h, _messages(head_tokens=2_200, tail_tokens=1_200), "S" * (3_000 * 4))
    assert h.summarize_calls == 1
    assert h._context_rewrote is False
    assert out is not None


@pytest.mark.asyncio
async def test_summary_smaller_than_head_is_adopted():
    """④摘要确实更小 ⇒ 采用、插 checkpoint、置改写标记。"""
    h = _Harness(usable=40_000, retain_at=1_000, pressure_at=5_000)
    out = await _run(h, _messages(head_tokens=6_000, tail_tokens=1_200), "S" * (100 * 4))
    assert h.summarize_calls == 1
    assert h._context_rewrote is True
    assert any("[Working-set checkpoint]" in str(m.get("content") or "") for m in out)
