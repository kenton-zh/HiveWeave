"""request_snapshot：每 agent 最近一次真实请求快照 + 协议缓存寿命推断。

2026-12-01 起取代已删除的 cache_warmer 中的快照部分（续暖功能整体删除）。
"""

from __future__ import annotations

import time

from hiveweave.config import settings
from hiveweave.services.request_snapshot import (
    RequestSnapshotStore,
    estimate_prompt_cache_ttl_ms,
)


def test_ttl_anthropic_follows_long_ttl_switch(monkeypatch):
    monkeypatch.setattr(settings, "cache_control_long_ttl", True)
    assert estimate_prompt_cache_ttl_ms("anthropic") == 60 * 60_000
    monkeypatch.setattr(settings, "cache_control_long_ttl", False)
    assert estimate_prompt_cache_ttl_ms("anthropic") == 5 * 60_000


def test_ttl_openai_family_conservative_5min():
    for fmt in ("openai", "openai-compatible", "openai-responses"):
        assert estimate_prompt_cache_ttl_ms(fmt) == 5 * 60_000, fmt


def test_ttl_unknown_protocol_is_none():
    assert estimate_prompt_cache_ttl_ms("google") is None
    assert estimate_prompt_cache_ttl_ms(None) is None
    assert estimate_prompt_cache_ttl_ms("") is None


def test_observe_then_latest_snapshot_is_detached_copy():
    store = RequestSnapshotStore()
    msgs = [{"role": "system", "content": "s"}, {"role": "user", "content": "u"}]
    before = time.monotonic()
    store.observe_request("a1", "p1", {"model_id": "m"}, msgs, None, prompt_tokens=42)
    msgs.append({"role": "assistant", "content": "later"})  # 观测后改原列表

    snap = store.latest_snapshot("a1")
    assert snap is not None
    assert snap["project_id"] == "p1"
    assert snap["prompt_tokens"] == 42
    assert len(snap["messages"]) == 2, "快照须钉住观测时形态"
    assert snap["ts"] >= before

    snap["messages"].append({"role": "user", "content": "x"})  # 改副本
    assert len(store.latest_snapshot("a1")["messages"]) == 2


def test_latest_snapshot_missing_agent_is_none():
    assert RequestSnapshotStore().latest_snapshot("nobody") is None
