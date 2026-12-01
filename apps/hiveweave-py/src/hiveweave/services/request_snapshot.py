"""每个 agent 最近一次真实 LLM 请求的快照（纯记录，无副作用）。

消费方：``llm/streamer/context.py`` 的 working_set 压缩暖前缀门（批23
P1-9）——据快照判断「主链路前缀是否仍在服务商缓存窗口内」，是则复用
同一前缀发压缩请求。

历史：本模块原是 ``services/cache_warmer.py`` 的快照部分。跨 run 续暖
（空闲时定时重放请求续住缓存）已于 2026-12-01 按用户指示整体删除，
只保留这份快照与 TTL 推断，二者不发起任何请求。
"""

from __future__ import annotations

import time
from typing import Any

import structlog

log = structlog.get_logger(__name__)


def estimate_prompt_cache_ttl_ms(api_format: str | None) -> int | None:
    """按协议推 prompt cache 条目寿命（毫秒；无可靠证据 ⇒ None）。

    - anthropic：``cache_control_long_ttl`` 开 ⇒ 1h，关 ⇒ 5min；
    - openai 系（openai / openai-compatible / openai-responses）：隐式
      prefix caching，实测窗口 5-10min ⇒ 保守取 5min；
    - 其他（google 等）：无可靠证据 ⇒ None。
    """
    fmt = (api_format or "").strip().lower()
    if fmt == "anthropic":
        from hiveweave.config import settings

        if getattr(settings, "cache_control_long_ttl", True):
            return 60 * 60_000
        return 5 * 60_000
    if fmt in ("openai", "openai-compatible", "openai-responses"):
        return 5 * 60_000
    return None


class RequestSnapshotStore:
    """per-agent 最近一次真实请求快照（进程级单例）。"""

    def __init__(self) -> None:
        self._latest: dict[str, dict[str, Any]] = {}

    def observe_request(
        self,
        agent_id: str,
        project_id: str | None,
        model_config: dict,
        messages: list[dict],
        tools: list[dict] | None,
        prompt_tokens: int = 0,
    ) -> None:
        """记录该 agent 最近一次真实请求快照（消息列表浅拷贝钉住发送形态）。

        best-effort：永不 raise。
        """
        try:
            self._latest[agent_id] = {
                "project_id": project_id,
                "model_config": model_config,
                "messages": list(messages),
                "tools": tools,
                "prompt_tokens": int(prompt_tokens or 0),
                "ts": time.monotonic(),
            }
        except Exception as e:  # noqa: BLE001 — 观测不得影响主流程
            log.debug("request_snapshot_observe_failed", agent_id=agent_id, error=str(e))

    def latest_snapshot(self, agent_id: str) -> dict[str, Any] | None:
        """该 agent 最近一次真实请求的只读快照副本（无则 None）。

        快照 = 上次主请求的 wire 形态 + 请求时刻（``ts``，monotonic）。
        消费方不得改写（``messages`` 列表浅拷贝，dict 与 observe 时共享）。
        best-effort 纯读，永不 raise。
        """
        try:
            snap = self._latest.get(agent_id)
            if not isinstance(snap, dict):
                return None
            out = dict(snap)
            msgs = out.get("messages")
            out["messages"] = list(msgs) if isinstance(msgs, list) else None
            return out
        except Exception as e:  # noqa: BLE001 — 读口不得影响任何调用方
            log.debug("request_snapshot_read_failed", agent_id=agent_id, error=str(e))
            return None


request_snapshots = RequestSnapshotStore()
