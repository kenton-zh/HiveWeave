"""P0-3 落库侧守卫：**reasoning-only** 的历史也必须真的被裁。

审计实证：`prune_persisted` 原来的门是 `if not plan.indices: return`，而
`plan.indices` 按语义只含 tool 下标 ⇒ reasoning-only 计划恒为空 ⇒
最该生效的会话（reasoning 占一半、tool 输出早已是占位符）一次都不跑。

本用例直接打 `prune_persisted`（不是打 `select_prune_indices`），
因为缺陷在「门」，不在「选址」。
"""

from __future__ import annotations

import pytest

import hiveweave.conversation.store as store_mod
from hiveweave.conversation.store import ConversationStore
from hiveweave.conversation.token_utils import PRUNE_REASONING_PLACEHOLDER

PID, AID = "p1", "a1"


def _reasoning_only_history(n: int = 6, tokens_each: int = 400) -> list[dict]:
    msgs: list[dict] = [{"role": "system", "content": "sys"}]
    for i in range(n):
        msgs.append({
            "role": "assistant",
            "content": "step %d" % i,
            "reasoning_content": "x" * (tokens_each * 4),
        })
    return msgs


@pytest.fixture()
def store(monkeypatch):
    # 把阈值压小，让夹具不需要几十万字符；测的是**接线**不是常量
    monkeypatch.setattr(store_mod, "PRUNE_PROTECT_TOKENS", 1_000)
    monkeypatch.setattr(store_mod, "PRUNE_MINIMUM_TOKENS", 500)
    st = ConversationStore()
    st._cache[(PID, AID)] = _reasoning_only_history()

    async def _noop(*a, **k):
        return None

    monkeypatch.setattr(st, "_enqueue_write", _noop)
    return st


@pytest.mark.asyncio
async def test_reasoning_only_history_gets_pruned(store):
    """①只有 reasoning 候选时，落库裁剪必须执行（改前此处静默返回）。"""
    before = [m.get("reasoning_content") for m in store._cache[(PID, AID)]]
    await store.prune_persisted(AID, PID)
    after = [m.get("reasoning_content") for m in store._cache[(PID, AID)]]
    assert after != before, "reasoning-only 历史没有被裁剪"
    assert any(a == PRUNE_REASONING_PLACEHOLDER for a in after), after


@pytest.mark.asyncio
async def test_last_turn_reasoning_kept(store):
    """②最新一轮的 reasoning 必须保留（续轮推理连续性）。"""
    await store.prune_persisted(AID, PID)
    msgs = store._cache[(PID, AID)]
    last_assistant = [m for m in msgs if m.get("role") == "assistant"][-1]
    assert last_assistant.get("reasoning_content") != PRUNE_REASONING_PLACEHOLDER


@pytest.mark.asyncio
async def test_insufficient_savings_is_noop(store, monkeypatch):
    """③收益不足（< minimum）⇒ 一个字都不改（门不能只看 entries）。"""
    monkeypatch.setattr(store_mod, "PRUNE_MINIMUM_TOKENS", 10**9)
    before = [dict(m) for m in store._cache[(PID, AID)]]
    await store.prune_persisted(AID, PID)
    assert store._cache[(PID, AID)] == before
