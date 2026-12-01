"""逐轮异步持久化 llm_usage 辅助器（P1-5 / TEST_DSH_96 + s3-clone_25）。

旧实现把整个 turn 的 usage 缓存在内存 ``agent._pending_usage``，直到
``streamer.stream()`` 返回后才一次性 ``token_meter.record_rounds()``；进程在
多轮工具执行途中 OOM / 强杀时，已完成轮次全部蒸发（TEST_DSH_96 1419 轮 /
s3-clone_25 ``c986bbdb`` 9 次调用仅剩 1 条）。

本辅助器维持游标与异步锁：
- ``on_usage(usage)`` 同步追加 ``agent._pending_usage``、立即点亮
  ``_run_saw_stream_chunk``，并排入轻量后台增量落库；
- ``flush_pending()`` 只写 ``[_flushed_count:]`` 切片并在写前推进游标
  （带 ``asyncio.shield``），保证正常收口与中断 ``_flush_pending_usage`` 零双计；
- ``flush_and_drain()`` 等待所有在途后台任务并补齐尾差。
"""
from __future__ import annotations

import asyncio
from typing import Any

import structlog

log = structlog.get_logger(__name__)


class IncrementalUsageFlusher:
    """Per-attempt 增量 usage 持久化协调器（无状态迁移、零双计）。"""

    def __init__(self, agent: Any, model_config: dict[str, Any] | None = None) -> None:
        self._agent = agent
        self._model_config = dict(model_config or {})
        self._lock = asyncio.Lock()
        self._flushed_count = 0
        self._tasks: set[asyncio.Task[Any]] = set()
        if getattr(agent, "_pending_usage", None) is None:
            agent._pending_usage = []

    @property
    def flushed_count(self) -> int:
        return self._flushed_count

    def on_usage(self, usage: dict[str, Any]) -> None:
        """tool_loop 同步回调：先缓存 + 点亮事实位，再后台增量落库。"""
        agent = self._agent
        if getattr(agent, "_pending_usage", None) is None:
            agent._pending_usage = []
        agent._pending_usage.append(usage)
        agent._run_saw_stream_chunk = True
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        task = loop.create_task(self.flush_pending())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def flush_pending(self) -> int:
        """在串行锁内把未落库后缀写入 SQLite；返回本次写入条数。"""
        async with self._lock:
            agent = self._agent
            pending: list[dict[str, Any]] = getattr(agent, "_pending_usage", None) or []
            start = self._flushed_count
            if start >= len(pending):
                return 0
            batch = list(pending[start:])
            # 先推进游标再落库：token_meter.record_rounds 内部已捕获异常并走
            # JSONL sidecar spill 兜底，重入/中断绝不能把同批轮次写第二遍。
            self._flushed_count = start + len(batch)
            try:
                from hiveweave.services.token_meter import token_meter

                mc = self._model_config
                if not mc and hasattr(agent, "_get_model_config"):
                    try:
                        mc = await agent._get_model_config() or {}
                    except Exception:
                        mc = {}
                await asyncio.shield(
                    token_meter.record_rounds(
                        agent_id=agent.id,
                        project_id=agent.project_id,
                        run_id=getattr(agent, "_current_run_id", None),
                        task_id=getattr(agent, "_current_task_id", None),
                        rounds=batch,
                        model_id=mc.get("model_id"),
                        provider=mc.get("provider_type"),
                        request_type="main",
                        round_offset=start,
                    )
                )
            except Exception as exc:  # noqa: BLE001 — 落库失败绝不杀主流程
                log.warning(
                    "incremental_usage_flush_failed",
                    agent_id=getattr(agent, "id", None),
                    error=str(exc),
                )
            return len(batch)

    async def flush_and_drain(self, *, clear: bool = True) -> list[dict[str, Any]]:
        """等待在途后台写任务完结并补齐剩余尾部，返回全量 attempt snapshot。"""
        while self._tasks:
            pending_tasks = list(self._tasks)
            await asyncio.gather(*pending_tasks, return_exceptions=True)
        await self.flush_pending()
        agent = self._agent
        snapshot = list(getattr(agent, "_pending_usage", None) or [])
        if clear:
            if getattr(agent, "_pending_usage", None) is not None:
                agent._pending_usage.clear()
            self._flushed_count = 0
            agent._usage_flushed_run_id = getattr(agent, "_current_run_id", None)
        return snapshot
