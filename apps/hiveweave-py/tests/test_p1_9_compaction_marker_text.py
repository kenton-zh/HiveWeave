"""P1-9 守卫：压缩标记文案必须与**实际发生的事**一致。

实测 16/22 条标记声称「已被摘要替换」，而摘要根本没生成（has_summary=false）
—— 那是硬裁剪，内容已丢失且无摘要可回溯。分不清这两种，agent 会误以为
上下文只是被摘要压缩过，凭「记忆」复述已丢失的内容。
"""

from __future__ import annotations

import pytest

from hiveweave.conversation.store import (
    CONTEXT_MARKER_KIND_COMPACTION,
    ConversationStore,
)


class _FakeChat:
    saved: list[dict] = []

    async def save_message(self, payload):
        _FakeChat.saved.append(payload)


@pytest.fixture()
def captured(monkeypatch):
    _FakeChat.saved = []
    import hiveweave.services.chat_message as cm

    monkeypatch.setattr(cm, "ChatMessageService", _FakeChat)
    return _FakeChat.saved


@pytest.mark.asyncio
async def test_marker_without_summary_says_hard_prune(captured):
    """①has_summary=False ⇒ 文案说「硬裁剪 / 未保留摘要」+ meta.hard_prune。"""
    store = ConversationStore()
    await store._emit_context_marker(
        "a1", CONTEXT_MARKER_KIND_COMPACTION, kept=3, has_summary=False
    )
    assert captured, "标记必须落库"
    msg = captured[0]
    assert "硬裁剪" in msg["content"]
    assert "已被摘要替换" not in msg["content"]
    assert msg["metadata"].get("hard_prune") is True
    assert msg["metadata"].get("has_summary") is False


@pytest.mark.asyncio
async def test_marker_with_summary_keeps_original_text(captured):
    """②has_summary=True ⇒ 保持原文案，且不写 hard_prune。"""
    store = ConversationStore()
    await store._emit_context_marker(
        "a1", CONTEXT_MARKER_KIND_COMPACTION, kept=5, has_summary=True
    )
    msg = captured[0]
    assert "已被摘要替换" in msg["content"]
    assert "hard_prune" not in msg["metadata"]


@pytest.mark.asyncio
async def test_marker_without_flag_is_unchanged(captured):
    """③历史调用不带 has_summary ⇒ 行为与改前逐字节一致（不猜）。"""
    store = ConversationStore()
    await store._emit_context_marker("a1", CONTEXT_MARKER_KIND_COMPACTION, kept=1)
    msg = captured[0]
    assert "已被摘要替换" in msg["content"]
    assert "hard_prune" not in msg["metadata"]
