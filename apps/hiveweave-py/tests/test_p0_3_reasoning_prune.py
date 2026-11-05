"""P0-3 守卫：估算器计 reasoning + 选址能选 reasoning（默认关）。

判据（repair-spec §六 P0-3）：
1. `estimate_tokens_for_messages` 必须把 `reasoning_content` / `thinking` 计入
   —— 否则 0.8 压力线、0.95 裁剪线对它全部不可见。
2. `select_prune_indices(include_reasoning=False)` **与改前逐字节一致**：
   `.indices` 仍只含 tool 结果，`entries` 只多一个字段。
3. `include_reasoning=True` 时历史 assistant 的 reasoning 进候选（kind=reasoning），
   但**最近 2 轮不动**（沿用 turns < 2 判据）。
4. `.indices` 的语义**不变**：永远只给 tool 类下标（既有 6 个测试断言它）。
"""

from __future__ import annotations

from hiveweave.conversation.token_utils import (
    estimate_tokens,
    estimate_tokens_for_messages,
    select_prune_indices,
)


def _tool(content: str, cid: str = "c1") -> dict:
    return {"role": "tool", "tool_call_id": cid, "content": content}


def _assistant(text: str = "ok", reasoning: str | None = None) -> dict:
    m = {"role": "assistant", "content": text}
    if reasoning:
        m["reasoning_content"] = reasoning
    return m


def _long(n: int) -> str:
    return "x" * (n * 4)  # 估算器：ASCII 4 字符 / token


def test_reasoning_counted_by_estimator():
    """①同一段文本，放进 reasoning 与放进 content 必须同价。"""
    text = _long(200)
    as_content = estimate_tokens_for_messages([{"role": "assistant", "content": text}])
    as_reasoning = estimate_tokens_for_messages(
        [{"role": "assistant", "content": "", "reasoning_content": text}]
    )
    assert as_reasoning == as_content == estimate_tokens(text)


def test_thinking_alias_also_counted():
    """claude 风格用 `thinking` —— 两个键都要计。"""
    text = _long(100)
    assert estimate_tokens_for_messages(
        [{"role": "assistant", "content": "", "thinking": text}]
    ) == estimate_tokens(text)


def _history(n_turns: int = 8) -> list[dict]:
    msgs = [{"role": "system", "content": "sys"}]
    for i in range(n_turns):
        msgs.append(_assistant("step %d" % i, reasoning=_long(120)))
        msgs.append(_tool(_long(400), cid="c%d" % i))
    return msgs


def test_default_off_is_bytewise_compatible():
    """②默认关：`.indices` 只含 tool 下标，与改前同形。"""
    msgs = _history()
    plan = select_prune_indices(msgs, protect_tokens=500, minimum_tokens=800)
    assert plan.indices, "夹具应当能选出 tool 候选"
    assert all("tool_call_id" in msgs[i] for i in plan.indices)
    assert all(kind == "tool" for _, kind in plan.entries)


def test_include_reasoning_selects_history_reasoning():
    """③开启后 reasoning 进 entries；最近 2 轮不动。"""
    msgs = _history(10)
    plan = select_prune_indices(
        msgs, protect_tokens=50, minimum_tokens=400, include_reasoning=True
    )
    kinds = {kind for _, kind in plan.entries}
    assert "reasoning" in kinds, plan.entries

    # 最新一轮（turns=1）的 reasoning 不得入候选 —— 沿用既有 `turns < 2` 判据，
    # 保住续轮推理连续性（不为了多裁一点而切断正在进行的思考）。
    assistant_idx = [i for i, m in enumerate(msgs) if m.get("role") == "assistant"]
    newest = assistant_idx[-1]
    assert newest not in {i for i, k in plan.entries if k == "reasoning"}


def test_indices_stay_tool_only_when_reasoning_enabled():
    """④`.indices` 语义不变 —— 永远只给 tool 下标。"""
    msgs = _history(10)
    plan = select_prune_indices(
        msgs, protect_tokens=50, minimum_tokens=400, include_reasoning=True
    )
    assert all("tool_call_id" in msgs[i] for i in plan.indices)
    reasoning_idx = {i for i, k in plan.entries if k == "reasoning"}
    assert reasoning_idx, "本用例要求至少选出一个 reasoning 候选"
    assert not (reasoning_idx & set(plan.indices))
