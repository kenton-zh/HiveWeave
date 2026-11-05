"""Per-agent conversation history with token-budget trimming and smart compaction.

契约 03: 对话历史与压缩
- Token-budget 裁剪（非消息条数）
- DB 懒加载 + 内存缓存
- Turn-level 裁剪（不拆 assistant(tool_calls)/tool(result) 对）
- Smart compaction via LLM — 摘要存入独立 compacted_prefix_cache（RECONCILE A1 修正）
- System 消息不入库（Streamer 每次重建）
- 孤立 tool 消息（无匹配 tool_call_id）被清理
"""

import asyncio
import functools
import json
import os
import time
import uuid

import structlog

from hiveweave.conversation.compaction import (
    SUMMARY_MARKER,
    Compaction,
    fresh_window_has_tool_output,
    fresh_window_start,
    resolve_compactor_callback,
)
from hiveweave.conversation.token_utils import (
    PRUNE_MINIMUM_TOKENS,
    PRUNE_PLACEHOLDER,
    PRUNE_REASONING_PLACEHOLDER,
    PRUNE_PROTECT_TOKENS,
    TAIL_TURNS,
    estimate_tokens_for_messages,
    resolve_effective_context_window,
    select_prune_indices,
)
from hiveweave.db import meta as meta_db
from hiveweave.db import project as project_db
from hiveweave.services.memory import MemoryService

logger = structlog.get_logger()

DEFAULT_CONTEXT_WINDOW = 128_000

# 上下文边界标记（DSH compaction/summary 事件的等价物）。
# conversation_turns（模型真实上下文）与 chat_messages（UI 展示）是两套
# 独立存储：压缩/裁剪重写前者，后者只追加 —— UI 因此会显示模型早已
# 忘记的历史（用户实证「CHAT 面板上下文与实际不一致」）。DSH 的做法是
# 单一 append-only log + surfaceOp 遮蔽区间，UI 能画出压缩分界线。
# 此处不重构存储，改为在压缩/裁剪实际落地后往 chat_messages 落一条
# role="system" 的标记消息，让 UI 至少能准确画出「模型记忆从此处开始」。
CONTEXT_MARKER_KIND_COMPACTION = "compaction"
CONTEXT_MARKER_KIND_PRUNE = "prune"

# 压缩失败冷却（TEST18 巡检 P1）：LLM 摘要失败后 N 秒内不重新触发——
# 否则超阈值 agent 每次 append 都空耗一次 ~20s 失败调用（16 次回退实证）。
COMPACTION_COOLDOWN_S = 300

# 可抄①（opencode message-v2.ts 先例；T33/T34 2026-09-29）：失败 turn 的
# [ERROR] 标记 assistant 消息**不进下轮模型上下文** —— 它们只陈述「上次
# 挂了」，却污染下轮请求与缓存前缀（缓存域内多一条尾部异形消息 = 整段
# 前缀失效）。标记由平台写入（agents/recovery.py 的 FAILED_TURN_MARKER =
# "[PLATFORM_TURN_FAILED]" 与历史遗留 "[ERROR]" 前缀），此处按内容前缀
# 识别（平台自产数据的形式匹配，不是 agent 意图推断）。⚠ 仅 LLM 上下文
# 读路径过滤（get_history 的 include_failed_turn_markers=False，由
# agent._build_messages 传参）；recovery 的失败接续判定/幂等检查
# （history_ends_with_failed_turn / _same_failed_turn_already_persisted）
# 仍读全量（默认 True）—— 过滤面收窄到「喂给模型的」，不碰平台判据。
FAILED_TURN_CONTENT_MARKERS = ("[PLATFORM_TURN_FAILED]", "[ERROR]")

# 单条 turn 原子写入（C2 fix 保留）：INSERT...SELECT 原子计算 turn_index。
_INSERT_TURN_SQL = (
    "INSERT INTO conversation_turns "
    "(id, agent_id, turn_index, raw_messages, approx_tokens, created_at) "
    "SELECT ?, ?, COALESCE(MAX(turn_index), -1) + 1, ?, ?, ? "
    "FROM conversation_turns WHERE agent_id = ?"
)


class ConversationStore:
    """Per-agent 对话历史管理（内存缓存 + DB 持久化）。"""

    def __init__(self) -> None:
        # 历史缓存：(project_id, agent_id) -> list[dict]
        self._cache: dict[tuple[str, str], list[dict]] = {}
        # 压缩摘要缓存：(project_id, agent_id) -> summary_text
        self._prefix_cache: dict[tuple[str, str], str] = {}
        # per-agent 压缩锁 — 防止同一 agent 并发压缩导致竞态丢消息
        self._compaction_locks: dict[tuple[str, str], asyncio.Lock] = {}
        self._compaction = Compaction()
        # per-agent 写队列 — 串行化所有 DB 写操作，防止 persist/compaction/clear 竞态
        self._write_queues: dict[tuple[str, str], asyncio.Queue] = {}
        self._write_workers: dict[tuple[str, str], asyncio.Task] = {}
        # 标记已被 clear 的 agent，使排队中的 persist 任务被丢弃
        self._cleared_agents: set[tuple[str, str]] = set()
        # 已入队待执行的压缩（防连续两次 append 双入队 — TEST18 02:42:06/08 实证）
        self._compaction_pending: set[tuple[str, str]] = set()
        # 最近一次压缩实际执行时间（失败冷却，防失败循环空耗）
        self._last_compaction_ts: dict[tuple[str, str], float] = {}

    def _get_compaction_lock(self, key: tuple[str, str]) -> asyncio.Lock:
        """获取或创建 per-agent 压缩锁。"""
        lock = self._compaction_locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._compaction_locks[key] = lock
        return lock

    def _get_write_queue(self, key: tuple[str, str]) -> asyncio.Queue:
        """获取或创建 per-agent 写队列。"""
        if key not in self._write_queues:
            self._write_queues[key] = asyncio.Queue()
            self._write_workers[key] = asyncio.create_task(
                self._write_worker(key)
            )
        return self._write_queues[key]

    async def _write_worker(self, key: tuple[str, str]) -> None:
        """per-agent 写队列 worker — 顺序执行所有 DB 写操作。"""
        queue = self._write_queues[key]
        while True:
            try:
                task = await queue.get()
                if task is None:
                    # 哨兵值，停止 worker
                    break
                func, args = task
                # 如果 agent 已被 clear 且这是 persist 操作，跳过
                if key in self._cleared_agents and func.__name__ == "_persist_turn":
                    logger.debug("persist_skipped_after_clear", key=key)
                    queue.task_done()
                    continue
                try:
                    await func(*args)
                except Exception as e:
                    logger.warning("write_queue_task_error", key=key, error=str(e))
                queue.task_done()
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.warning("write_worker_error", key=key, error=str(e))

    async def _enqueue_write(self, key: tuple[str, str], func, *args) -> None:
        """向 per-agent 写队列投递一个写任务。"""
        queue = self._get_write_queue(key)
        await queue.put((func, args))

    # ── 公共 API ─────────────────────────────────────────────

    async def get_history(
        self,
        agent_id: str,
        project_id: str,
        token_budget: int | None = None,
        *,
        include_failed_turn_markers: bool = True,
    ) -> list[dict]:
        """获取对话历史，裁剪到 token budget 内，不含 system 消息。

        T8（2026-09-29）：裁剪带新鲜性保护——最近几轮的工具输出不参与驱逐；
        预算连保护窗都装不下时**不硬驱逐**，改为触发既有 compaction（LLM
        摘要），本请求携带完整保护窗返回（上游 streamer 95% 硬裁兜底）。

        ``include_failed_turn_markers=False``（可抄①，LLM 上下文读路径专用）：
        过滤失败 turn 的 [ERROR] 标记 assistant 消息 —— 失败尝试不进下轮
        模型上下文（opencode message-v2.ts 先例），不污染缓存前缀。默认
        True 保持 recovery 判据/幂等检查读全量，行为不变。
        """
        key = (project_id, agent_id)
        if key not in self._cache:
            loaded = await self._load_from_db(agent_id)
            self._cache[key] = self._clean_messages(loaded)
            # 加载持久化的压缩摘要（CRITICAL #1 持久化修复）
            if key not in self._prefix_cache:
                await self._load_compacted_prefix(agent_id, project_id)
        cleaned = self._clean_messages(self._cache[key])
        if not include_failed_turn_markers:
            cleaned = [
                m
                for m in cleaned
                if not (
                    isinstance(m, dict)
                    and m.get("role") == "assistant"
                    and str(m.get("content") or "")
                    .lstrip()
                    .startswith(FAILED_TURN_CONTENT_MARKERS)
                )
            ]
        trimmed, fresh_overflow = self._trim_fresh_aware(cleaned, token_budget)
        if fresh_overflow:
            # T8：保护窗本身超预算 ⇒ 硬驱逐只会重演「读入即驱逐」死循环。
            # 走既有 compaction（去重/冷却/写队列都在 _maybe_trigger_compaction
            # 里）；budget_override 让它跳过 70% 窗口线检查（预算线的触发
            # 量纲是本次传入的 token_budget，不是模型窗口）。
            await self._maybe_trigger_compaction(
                agent_id, project_id, key, cleaned,
                budget_override=max(token_budget or 0, 1),
            )
        return trimmed

    async def append_turn(
        self, agent_id: str, project_id: str, messages: list[dict],
        *, prefix_messages: list[dict] | None = None, tools: list | None = None,
    ) -> None:
        """追加一轮消息，过滤 system，异步持久化到 DB。"""
        if not messages:
            return
        key = (project_id, agent_id)
        # 新消息写入，清除 clear 标记
        self._cleared_agents.discard(key)
        if key not in self._cache:
            loaded = await self._load_from_db(agent_id)
            existing = self._clean_messages(loaded)
            # 加载持久化的压缩摘要（CRITICAL #1 持久化修复）
            if key not in self._prefix_cache:
                await self._load_compacted_prefix(agent_id, project_id)
        else:
            existing = self._clean_messages(self._cache[key])

        # 过滤 system 消息（Streamer 负责重建）
        filtered_new = [m for m in messages if m.get("role") != "system"]
        if not filtered_new:
            return

        combined = existing + filtered_new
        self._cache[key] = combined

        # 通过 per-agent 写队列串行化持久化，防止与 compaction 竞态
        await self._enqueue_write(key, self._persist_turn, agent_id, filtered_new)

        # 触发 compaction 检查
        await self._maybe_trigger_compaction(
            agent_id, project_id, key, combined,
            prefix_messages=prefix_messages, tools=tools,
        )

    async def clear(self, agent_id: str, project_id: str) -> None:
        """清空指定 agent 的缓存和 DB 记录。"""
        key = (project_id, agent_id)
        self._cache.pop(key, None)
        self._prefix_cache.pop(key, None)
        self._compaction_locks.pop(key, None)
        self._compaction_pending.discard(key)
        self._last_compaction_ts.pop(key, None)
        self._cleared_agents.add(key)  # 标记已清除，排队中的 persist 将被丢弃
        try:
            await project_db.execute(
                agent_id,
                "DELETE FROM conversation_turns WHERE agent_id = ?",
                [agent_id],
            )
        except Exception as e:
            logger.warning("clear_failed", agent_id=agent_id, error=str(e))
        # 清除标记（给一个短暂的窗口让排队任务被丢弃，然后移除标记）
        # 实际清除由下次 append_turn 重新创建队列时重置

    def clear_all(self) -> None:
        """清空所有内存缓存（不删 DB）— 启动时调用。"""
        self._cache.clear()
        self._prefix_cache.clear()
        self._compaction_locks.clear()
        self._cleared_agents.clear()
        self._compaction_pending.clear()
        self._last_compaction_ts.clear()
        # 停止所有 worker
        for key, queue in self._write_queues.items():
            queue.put_nowait(None)  # 哨兵值停止 worker
        self._write_queues.clear()
        self._write_workers.clear()

    def stop_project_workers(self, project_id: str) -> None:
        """停止项目下所有 agent 的 write worker — 删除项目时调用。

        防止后台 worker 在 evict_project_db 后重新打开 DB 连接。
        """
        keys_to_stop = [k for k in self._write_queues if k[0] == project_id]
        for key in keys_to_stop:
            queue = self._write_queues.pop(key, None)
            worker = self._write_workers.pop(key, None)
            if queue is not None:
                queue.put_nowait(None)  # 哨兵值停止 worker
            # worker 会在下一个循环迭代退出，不需要 cancel
            # 清理缓存
            self._cache.pop(key, None)
            self._prefix_cache.pop(key, None)
            self._compaction_locks.pop(key, None)
            self._compaction_pending.discard(key)
            self._last_compaction_ts.pop(key, None)
            self._cleared_agents.add(key)

    def get_compacted_prefix(self, project_id: str, agent_id: str) -> str | None:
        """获取压缩摘要（DeepSeek 前缀缓存 System 3 布局）。"""
        return self._prefix_cache.get((project_id, agent_id))

    async def maybe_compact_on_model_switch(
        self,
        agent_id: str,
        project_id: str,
        old_context_window: int = DEFAULT_CONTEXT_WINDOW,
        new_context_window: int = DEFAULT_CONTEXT_WINDOW,
        current_tokens: int = 0,
    ) -> bool:
        """模型切换时检查是否需要紧急压缩。返回 True 表示已压缩。"""
        old_effective = resolve_effective_context_window(old_context_window)
        new_effective = resolve_effective_context_window(new_context_window)
        if new_effective >= old_effective:
            return False
        budget = self._compaction.check_overflow(current_tokens, new_effective)
        if budget is None:
            return False
        key = (project_id, agent_id)
        messages = self._cache.get(key) or await self._load_from_db(agent_id)
        if not messages:
            return False
        # 压缩目标压到新窗口的一半，给系统提示/工具/输出留余量
        read_budget = max(new_effective // 2, 16_000)
        target_budget = min(budget, read_budget)
        logger.info("model_switch_compact", agent_id=agent_id, budget=target_budget)
        await self._do_compaction(agent_id, project_id, key, messages, target_budget)
        return True

    # ── Compaction ──────────────────────────────────────────

    async def _maybe_trigger_compaction(
        self, agent_id, project_id, key, messages,
        *, prefix_messages=None, tools=None,
        budget_override: int | None = None,
    ) -> None:
        """超线触发 compaction（去重 + 失败冷却 + 写队列串行）。

        ``budget_override``（T8，2026-09-29）：显式目标预算——提供时跳过
        70% 模型窗口线检查，直接以该预算入队（新鲜性保护窗装不下时的
        裁剪侧出口：触发 LLM 摘要而不是硬驱逐）。去重/冷却语义不变。
        """
        total = estimate_tokens_for_messages(messages)
        if budget_override is None:
            ctx = await self._get_agent_context_window(agent_id)
            budget = self._compaction.check_overflow(total, ctx)
            if budget is not None:
                # 压缩目标把历史压到约半个上下文：_build_messages 现在不设读预算、
                # 读取全部压缩后历史，压缩负责把总量控制在此值以下，给系统提示/工具/
                # 输出留出上半区，超限时再由 streamer 95% 硬裁兜底。
                read_budget = max(ctx // 2, 16_000)
                budget = min(budget, read_budget)
        else:
            budget = max(budget_override, 1)
        if budget is not None:
            # 去重：已入队待执行的压缩不再重复入队（连续两次 append 双入队实证）
            if key in self._compaction_pending:
                logger.debug(
                    "compaction_skip_pending", agent_id=agent_id, total=total
                )
                return
            # 失败冷却：上次压缩【实际发起】后 N 秒内不重触发——LLM 摘要失败期间
            # 每次 append 都重试 = 每轮空耗 ~20s（TEST18 巡检 P1）。
            # 时间戳在 _do_compaction 压缩实际发起时写入
            # （M2：锁被占早退不消耗冷却；缓存为空不发请求也不消耗）。
            now = time.time()
            if now - self._last_compaction_ts.get(key, 0.0) < COMPACTION_COOLDOWN_S:
                logger.debug(
                    "compaction_skip_cooldown",
                    agent_id=agent_id,
                    total=total,
                    cooldown_s=COMPACTION_COOLDOWN_S,
                )
                return
            self._compaction_pending.add(key)
            target_budget = budget
            logger.info(
                "compaction_triggered",
                agent_id=agent_id,
                total=total,
                target=target_budget,
            )
            try:
                # P1-2：`_enqueue_write` 只吃位置参数 ⇒ 用 partial 把前缀/tools 绑进去
                await self._enqueue_write(
                    key,
                    functools.partial(
                        self._do_compaction,
                        agent_id, project_id, key, messages, target_budget,
                        prefix_messages=prefix_messages, tools=tools,
                    ),
                )
            except Exception:
                # 入队失败（loop 关闭等罕见）→ 清 pending，避免该 agent 永久不再压缩
                self._compaction_pending.discard(key)
                raise

    async def _emit_context_marker(
        self,
        agent_id: str,
        kind: str,
        *,
        kept: int | None = None,
        has_summary: bool | None = None,
        pruned_count: int | None = None,
        pruned_tokens: int | None = None,
    ) -> None:
        """往 chat_messages 落一条上下文边界标记，供 UI 画分界线。

        DSH 纪律：标记只在操作**实际落地后**发出（compaction noop /
        prune 无候选都不落），且失败绝不影响已完成的压缩/裁剪 —— 标记
        是展示层补充，不是上下文正确性的一部分。
        """
        try:
            from hiveweave.services.chat_message import ChatMessageService

            meta: dict = {"source": "system", "context_marker": kind}
            if kind == CONTEXT_MARKER_KIND_COMPACTION:
                # P1-9（TEST_DSH_94）：文案必须与**实际发生的事**一致。
                # 实测 16/22 条标记声称「已被摘要替换」，而摘要根本没生成
                # （`has_summary=false`）—— 那是**硬裁剪**，内容已丢失且无摘要
                # 可回溯。分不清这两种，agent 会以为上下文只是被摘要压缩了。
                if has_summary is False:
                    content = (
                        "上下文已硬裁剪（摘要生成失败）— 分界线以上的内容已丢失，"
                        "未保留任何摘要。如需细节，请回看文件或向相关方确认，"
                        "不要凭记忆复述分界线以上的内容。"
                    )
                    meta["hard_prune"] = True
                else:
                    content = (
                        "上下文已压缩 — 此前的对话已被摘要替换，"
                        "模型不再逐字记得分界线以上的内容。"
                    )
                if kept is not None:
                    meta["kept"] = kept
                if has_summary is not None:
                    meta["has_summary"] = has_summary
            else:
                content = (
                    "旧工具输出已从模型上下文移除 — "
                    "分界线以上的工具结果模型已不可见（此处仍保留供你查阅）。"
                )
                if pruned_count is not None:
                    meta["pruned_count"] = pruned_count
                if pruned_tokens is not None:
                    meta["pruned_tokens"] = pruned_tokens

            await ChatMessageService().save_message({
                "agent_id": agent_id,
                "role": "system",
                "content": content,
                "is_read": True,
                "metadata": meta,
            })
        except Exception as e:
            logger.warning(
                "context_marker_emit_failed",
                agent_id=agent_id,
                kind=kind,
                error=str(e),
            )

    async def _do_compaction(
        self, agent_id, project_id, key, messages, budget,
        *, prefix_messages=None, tools=None,
    ) -> None:
        lock = self._get_compaction_lock(key)
        if lock.locked():
            # 已有压缩在进行 — 跳过，下次 append_turn 会重新检查
            logger.info("compaction_skipped_concurrent", agent_id=agent_id)
            return
        async with lock:
            try:
                # 治根（audit T1#2）：持锁后重读 cache，不用 enqueue 时的快照。
                # 前次压缩会缩短 cache，len(cache)>original_len 启发式必然失效。
                live = self._clean_messages(list(self._cache.get(key, []) or []))
                if not live:
                    return

                def _msg_fp(m: dict) -> tuple:
                    tc = m.get("tool_calls")
                    return (
                        m.get("role"),
                        m.get("content") or "",
                        json.dumps(tc, sort_keys=True, ensure_ascii=False)
                        if tc
                        else None,
                    )

                anchor_fp = _msg_fp(live[-1]) if live else None

                callback = await resolve_compactor_callback(agent_id)
                # P1-2：把主前缀/tools 传到压缩请求（None ⇒ 维持旧行为）
                compacted = await self._compaction.compact(
                    live, budget, callback,
                    prefix_messages=prefix_messages, tools=tools,
                )
                # 压缩实际发起后写入冷却时间戳（M2：锁被占早退不消耗冷却；
                # 缓存为空不发请求也不消耗）。成功/失败/无变化都写——成功
                # 后历史必在预算内（成功=摘要替换旧段，失败=硬裁），故只防
                # 失败循环；锚点丢失等已消耗 LLM 请求的路径同样受冷却保护。
                self._last_compaction_ts[key] = time.time()

                # 提取摘要到 prefix_cache，history 不含 summary（RECONCILE A1）
                summary_text = None
                history = []
                for m in compacted:
                    content = m.get("content") or ""
                    if m.get("role") == "system" and SUMMARY_MARKER in content:
                        summary_text = content
                    else:
                        history.append(m)

                # Merge messages appended while compact awaited (identity via
                # last live message fingerprint — not length arithmetic).
                post = self._cache.get(key, []) or []
                if anchor_fp is not None and post:
                    last_i = -1
                    for i, m in enumerate(post):
                        if isinstance(m, dict) and _msg_fp(m) == anchor_fp:
                            last_i = i
                    if last_i >= 0 and last_i + 1 < len(post):
                        history = history + list(post[last_i + 1 :])
                    elif last_i < 0:
                        # Anchor vanished (concurrent rewrite) — keep live cache,
                        # do not overwrite with compacted history (silent loss).
                        logger.warning(
                            "compaction_anchor_miss_keep_live",
                            agent_id=agent_id,
                        )
                        return

                # 无变化压缩（LLM 失败 + 未超预算 + 无新消息）：跳过全部写操作。
                # TEST18 巡检 P1/P2：空回退不再无条件 DELETE+INSERT 重写整段历史
                # （16 次回退 = 16 次非原子窗口 + 写队列阻塞 ~20s），也不追加
                # 记忆快照到前缀（否则 compacted_prefix 无界增长）。
                if summary_text is None and history == live:
                    logger.info(
                        "compaction_noop_skip_persist",
                        agent_id=agent_id,
                        kept=len(history),
                    )
                    return

                self._cache[key] = history

                # 记忆快照 + 记忆压缩同步（2026-08-01 用户钦定）：
                # 1) 压缩对话的同时检查 agent 私有记忆 — ≥_COMPACT_TRIGGER 条
                #    才压缩一次（合并最老 8 条 + 旧摘要 → LLM 新摘要；
                #    LLM 失败硬裁剪保最新 10 条）。只在压缩时触发，不随写入。
                # 2) 把 agent 记忆快照（最新 10 条未压缩 + 压缩摘要）追加到
                #    压缩摘要末尾 — 历史被压缩掉后，记忆需要补一次快照，
                #    随 compacted_prefix 持久化注入（重启后仍生效）。
                # 记忆相关失败不阻断对话压缩。
                prefix_text = summary_text
                try:
                    mem = MemoryService()
                    await mem.maybe_compact_agent_memories(agent_id, project_id)
                    snapshot = await mem.build_agent_context(agent_id, project_id)
                    if snapshot:
                        block = f"## Current Memory Snapshot\n{snapshot}"
                        if summary_text is not None:
                            prefix_text = f"{summary_text}\n\n{block}"
                        else:
                            # LLM 压缩失败（硬裁剪）路径：快照追加到已有前缀，
                            # 绝不覆盖旧摘要 — 否则每次无 key 压缩都会丢失上文
                            existing = self._prefix_cache.get(key) or summary_text
                            prefix_text = f"{existing}\n\n{block}" if existing else block
                except Exception as e:
                    logger.warning(
                        "memory_snapshot_failed", agent_id=agent_id, error=str(e)
                    )

                if prefix_text is not None:
                    self._prefix_cache[key] = prefix_text

                # 持久化压缩结果到 DB — 删除旧 turn 行，写入压缩后的 turn
                # 防止重启后从 DB 加载到已压缩的旧消息（CRITICAL #1）
                await self._persist_compaction(agent_id, history, prefix_text)

                logger.info(
                    "compaction_applied",
                    agent_id=agent_id,
                    kept=len(history),
                    has_summary=summary_text is not None,
                )
                # 标记在持久化成功后才落 —— _persist_compaction 抛异常时
                # 历史已整体回滚，不存在边界，不得画线。
                await self._emit_context_marker(
                    agent_id,
                    CONTEXT_MARKER_KIND_COMPACTION,
                    kept=len(history),
                    has_summary=summary_text is not None,
                )
            except Exception as e:
                logger.warning("compaction_error", agent_id=agent_id, error=str(e))
            finally:
                # 无论成败都清除入队标记，允许下次 append 重新触发
                self._compaction_pending.discard(key)

    async def _persist_compaction(
        self, agent_id: str, history: list[dict], summary: str | None
    ) -> None:
        """持久化压缩结果：单事务删除旧 turn 行 + 写入压缩后的 turn。

        防止重启后 _load_from_db 加载到已压缩的旧消息（CRITICAL #1）。
        summary 存入 agents 表的 compacted_prefix 列（如果存在）。

        TEST18 巡检 P1 修复：DELETE + INSERT 原为两个独立事务（各自 commit）
        ——中间暴露空历史读取窗口；INSERT 失败时 DELETE 已提交 = 历史永久
        丢失且 _persist_turn 吞异常近乎静默。现用 execute_transaction 单事务，
        失败整体回滚 + error 级日志 + telemetry 计数 + 上抛。
        """
        try:
            statements: list[tuple[str, list]] = [
                ("DELETE FROM conversation_turns WHERE agent_id = ?", [agent_id])
            ]
            if history:
                turn_id = str(uuid.uuid4())
                now = int(time.time() * 1000)
                raw = json.dumps(history, ensure_ascii=False)
                tokens = estimate_tokens_for_messages(history)
                statements.append(
                    (_INSERT_TURN_SQL, [turn_id, agent_id, raw, tokens, now, agent_id])
                )
            await project_db.execute_transaction(agent_id, statements)  # type: ignore[arg-type]
            # summary 持久化到 agent 配置（独立于历史重写，旧 schema 无该列时容错）
            if summary is not None:
                try:
                    await project_db.execute(
                        agent_id,
                        "UPDATE agents SET compacted_prefix = ? WHERE id = ?",
                        [summary, agent_id],
                    )
                except Exception:
                    # compacted_prefix 列可能不存在（旧 schema）— 忽略
                    pass
        except Exception as e:
            from hiveweave.services.telemetry import telemetry

            logger.error("persist_compaction_failed", agent_id=agent_id, error=str(e))
            telemetry.bump("compaction_persist_failed")
            raise

    async def _get_agent_context_window(self, agent_id: str) -> int:
        """Agent 模型的**有效**上下文窗口（已按封顶收敛）。

        声明值只是 API 上限；压缩预算与 read_budget 都按 min(声明, 封顶) 走，
        否则 1M 声明会让压缩线（686K）高于实际 prompt 峰值 → 永不触发。
        """
        try:
            # agents 表在 per-project DB，llm_models 在 meta DB — 无法 JOIN
            agent_row = await project_db.query_one(
                agent_id,
                "SELECT model_id FROM agents WHERE id = ? LIMIT 1",
                [agent_id],
            )
            if agent_row and agent_row["model_id"]:
                model_row = await meta_db.query_one(
                    "SELECT context_window FROM llm_models WHERE id = ? LIMIT 1",
                    [agent_row["model_id"]],
                )
                if model_row and model_row["context_window"] and model_row["context_window"] > 0:
                    return resolve_effective_context_window(
                        model_row["context_window"]
                    )
        except Exception as e:
            logger.warning("get_context_window_failed", error=str(e))
        return resolve_effective_context_window(DEFAULT_CONTEXT_WINDOW)

    # ── 消息清理 ─────────────────────────────────────────────

    @staticmethod
    def _sanitize_tool_call_arguments(messages: list[dict]) -> None:
        """修复 assistant tool_calls 中非法的 function.arguments（就地修复）。

        BUGFIX(taskflow CEO A044 砖化): 流式中断(stall_break)时 tool_call 的
        arguments 可能被截断成非法 JSON 并随轮次持久化。后续每次请求都携带
        这条历史 → ARK 网关校验请求体直接 400「Invalid request body」→
        确定性死循环, agent 永久砖化。

        策略: 读时修复 — 非法 arguments 替换为合法占位 JSON(保留 preview
        供调试), 对应 tool 结果(执行期已容错为 Parameter error)保持不变,
        语义自洽。None/非字符串一并归一化为合法 JSON 字符串。
        """
        for m in messages:
            if m.get("role") != "assistant":
                continue
            tcs = m.get("tool_calls")
            if not isinstance(tcs, list):
                continue
            for tc in tcs:
                if not isinstance(tc, dict):
                    continue
                fn = tc.get("function")
                if not isinstance(fn, dict):
                    continue
                args = fn.get("arguments")
                if args is None:
                    fn["arguments"] = "{}"
                    continue
                if not isinstance(args, str):
                    try:
                        fn["arguments"] = json.dumps(args, ensure_ascii=False)
                    except (TypeError, ValueError):
                        fn["arguments"] = "{}"
                    continue
                try:
                    json.loads(args)
                except (json.JSONDecodeError, ValueError):
                    fn["arguments"] = json.dumps(
                        {
                            "_repaired_truncated_arguments": True,
                            "preview": args[:200],
                        },
                        ensure_ascii=False,
                    )
                    logger.warning(
                        "tool_call_arguments_repaired",
                        tool_call_id=tc.get("id"),
                        tool_name=fn.get("name"),
                        preview=args[:80],
                    )

    @classmethod
    def _clean_messages(cls, messages: list[dict]) -> list[dict]:
        """移除 system + 孤立 tool 消息 + 修复非法 tool_call arguments。"""
        no_system = [m for m in messages if m.get("role") != "system"]
        # 先就地修复截断/非法的 tool_call arguments（防 ARK 400 砖化）
        cls._sanitize_tool_call_arguments(no_system)
        # 收集所有 tool_call_id
        tool_call_ids: set[str] = set()
        for m in no_system:
            tcs = m.get("tool_calls")
            if isinstance(tcs, list):
                for tc in tcs:
                    tc_id = tc.get("id")
                    if tc_id:
                        tool_call_ids.add(tc_id)
        # 保留有匹配 tool_call_id 的 tool 消息
        return [
            m
            for m in no_system
            if not m.get("tool_call_id") or m["tool_call_id"] in tool_call_ids
        ]

    # ── 持久化裁剪（OpenCode prune 模式）──────────────────

    #: 永远不被裁剪的工具名（如 skill）
    _PRUNE_PROTECTED_TOOLS: set[str] = set()

    async def prune_persisted(self, agent_id: str, project_id: str) -> None:
        """持久化裁剪旧工具输出 — OpenCode prune() 模式。

        只在溢出改写点调用（completion 3.5：result.context_rewritten 时），
        不再每 run 结束都跑——每次改写历史中段都会作废下一 run 首请求的
        前缀缓存（星轨 91% vs 稳态 99% 根因，2026-08-23）。逆序遍历 cache：
        1. 跳过最近 2 轮（保护当前上下文）
        2. 停在压缩摘要边界
        3. 累积 tool 输出 token；保护窗口(40K)外的旧 tool 输出标记为裁剪候选
        4. 候选总量 > 10K 时，永久替换 cache + DB 中的内容为占位符

        与 _prune_tool_outputs（读时临时裁剪）的区别：
        - 本方法写入 cache 和 DB，后续请求永远看不到旧工具输出
        - 避免历史无限膨胀导致每次 get_history 都加载完整数据
        """
        key = (project_id, agent_id)
        messages = self._cache.get(key)
        # 消息数下限（< 6）由 select_prune_indices 的 `min_messages` 拥有。
        if not messages:
            return

        # 选址走**单一实现**（token_utils.select_prune_indices）—— 与 in-loop
        # 裁剪（llm/streamer/context.py）共用同一个函数：本路径**多一条**边界
        # 「停在压缩摘要边界」，用 stop_predicate 声明，而不是就地再写一遍循环。
        plan = select_prune_indices(
            messages,
            protect_tokens=PRUNE_PROTECT_TOKENS,
            minimum_tokens=PRUNE_MINIMUM_TOKENS,
            placeholder=PRUNE_PLACEHOLDER,
            stop_predicate=lambda m: (
                m.get("role") == "system"
                and SUMMARY_MARKER in (m.get("content") or "")
            ),
            # P0-3：历史 reasoning 一并选址。开关默认开；置 0 只停新裁、
            # **不回填**（已裁内容不可恢复，回滚边界 = 代码 revert + 快照）。
            include_reasoning=(os.environ.get("HIVEWEAVE_REASONING_PRUNE", "1") != "0"),
        )
        turns = plan.turns
        protected = plan.protected_tokens
        if plan.candidate_count == 0:
            logger.debug(
                "prune_no_candidates",
                agent_id=agent_id,
                msg_count=len(messages),
                turns=turns,
                protected_tokens=protected,
            )
            return
        prune_tokens = plan.prune_tokens
        # ⭐ P0-3：门**不能看 `plan.indices`** —— 它按语义只含 tool 类，
        # 「reasoning-only」计划恒为空 ⇒ 最该生效的会话（reasoning 占一半、
        # tool 输出早已是占位符）一次都不会跑（审计实证）。
        # 也不能只看 entries：`token_utils` 的「收益不足」分支同样会填
        # entries ⇒ 必须同时守住 `prune_tokens >= minimum`。
        if prune_tokens < PRUNE_MINIMUM_TOKENS:
            logger.debug(
                "prune_insufficient",
                agent_id=agent_id,
                prune_tokens=prune_tokens,
                minimum=PRUNE_MINIMUM_TOKENS,
                candidates=plan.candidate_count,
            )
            return  # 收益不足，不执行
        to_prune_indices = tuple(
            sorted({i for i, _k in plan.entries}, reverse=True)
        )
        if not to_prune_indices:
            return

        # P1-7①（TEST_DSH_70 批3）：**修剪显式记账** —— 原地改写中段
        # （条数不变、内容变 ⇒ 前缀缓存从首个被改写下标起整段作废），这条
        # 损失此前只有 pruned_tokens（被裁内容本身）；「改写点之前的全部
        # token = 下一请求必然 miss 的前缀跨度」不落任何桶 = 隐形。
        # 修法选**显式记账**而非「可修剪内容排尾」：tool 消息必须紧跟其
        # tool_call（OpenAI 语义），把被裁段挪到序列尾部会拆散配对 —— 不是
        # 最小一致改。硬禁令照守：不动探针末位分流判据（probe.py）。
        first_pruned_index = min(to_prune_indices)
        prefix_invalidated_tokens = estimate_tokens_for_messages(
            messages[:first_pruned_index]
        )

        # 永久替换 cache 中的内容（in-place 修改）。
        # P0-3：按 entries 的种类分别处理 —— tool 换 content 占位符，
        # reasoning 换 **reasoning_content** 占位符（不动 content）。
        _kinds = dict(plan.entries)
        for i in to_prune_indices:
            if _kinds.get(i) == "reasoning":
                messages[i] = {**messages[i],
                               "reasoning_content": PRUNE_REASONING_PLACEHOLDER}
            else:
                messages[i] = {**messages[i], "content": PRUNE_PLACEHOLDER}

        # 持久化到 DB — 通过写队列串行化，读取执行时的最新 cache
        await self._enqueue_write(key, self._persist_pruned, agent_id, key)

        logger.info(
            "prune_persisted",
            agent_id=agent_id,
            pruned_count=len(to_prune_indices),
            pruned_tokens=prune_tokens,
            protected_tokens=protected,
            first_pruned_index=first_pruned_index,
            prefix_invalidated_tokens=prefix_invalidated_tokens,
        )
        # 记账进 telemetry 计数器（与 persist_pruned_failed 同机制）——
        # 命中率事后归因时「有多少次中段改写」不再只靠翻日志。
        from hiveweave.services.telemetry import telemetry

        telemetry.bump("prune_prefix_invalidated")
        # 标记依据的是 cache（模型的活上下文）已被 in-place 改写成占位符 ——
        # 这一步在上面已完成且不可失败，所以画线此刻就是准确的，无需等
        # _persist_pruned 落库。compaction 相反：它的 cache 替换与 DB 重写
        # 是一体的，DB 回滚即无边界，故那边必须等持久化成功。
        await self._emit_context_marker(
            agent_id,
            CONTEXT_MARKER_KIND_PRUNE,
            pruned_count=len(to_prune_indices),
            pruned_tokens=prune_tokens,
        )

    async def _persist_pruned(self, agent_id: str, key: tuple[str, str]) -> None:
        """持久化裁剪后的历史到 DB — 单事务删除所有旧 turn + 写入当前 cache。

        在写队列中执行，读取执行时的最新 cache（可能包含 prune 后新追加的消息）。
        TEST18 巡检 P1：DELETE+INSERT 单事务，失败整体回滚不丢历史。
        """
        messages = self._cache.get(key)
        if not messages:
            return
        try:
            statements: list[tuple[str, list]] = [
                ("DELETE FROM conversation_turns WHERE agent_id = ?", [agent_id])
            ]
            if messages:
                turn_id = str(uuid.uuid4())
                now = int(time.time() * 1000)
                raw = json.dumps(list(messages), ensure_ascii=False)
                tokens = estimate_tokens_for_messages(messages)
                statements.append(
                    (_INSERT_TURN_SQL, [turn_id, agent_id, raw, tokens, now, agent_id])
                )
            await project_db.execute_transaction(agent_id, statements)  # type: ignore[arg-type]
        except Exception as e:
            # 与 _persist_compaction 对齐：计数 + 上抛（写队列 worker 兜住），
            # 失败不再静默（TEST18 巡检 P1）
            from hiveweave.services.telemetry import telemetry

            logger.warning("persist_pruned_failed", agent_id=agent_id, error=str(e))
            telemetry.bump("persist_pruned_failed")
            raise

    # ── Token 预算裁剪 ───────────────────────────────────────

    @staticmethod
    def _trim_to_budget(messages: list[dict], budget: int | None) -> list[dict]:
        """裁剪到 token budget 内。

        持久化 prune 已在 append_turn 后执行，cache 中的旧工具输出已是占位符。
        此方法仅做预算检查：如果仍超限，用 turn-level 裁剪丢弃最旧的轮次
        （T8：带新鲜性保护——保护窗内的工具输出不参与驱逐）。
        """
        trimmed, _overflow = ConversationStore._trim_fresh_aware(messages, budget)
        return trimmed

    @classmethod
    def _trim_fresh_aware(
        cls, messages: list[dict], budget: int | None
    ) -> tuple[list[dict], bool]:
        """T8 新鲜性保护裁剪。返回 ``(裁剪结果, 保护窗是否连预算都装不下)``。

        溢出标志为 True 的语义：最老历史已裁光、保护窗内新鲜工具输出一个
        未动、仍然超预算 ⇒ 调用方（get_history）应触发既有 compaction
        （LLM 摘要），**不得**对保护窗做硬驱逐——那是「读入即驱逐」死循环
        的裁剪侧根因。此时返回值携带完整保护窗（超预算交上游 95% 硬裁兜底）。

        保护窗 = 最近 min(FRESH_PROTECT_TURNS 轮, FRESH_PROTECT_MAX_TOOL_RESULTS
        条工具结果)（取小值防爆量）。窗内没有工具输出时保护空转，维持既有
        裁剪语义（`_trim_turns`）——保护只为工具输出而设，不为散文扩权。
        """
        if budget is None or budget <= 0:
            return messages, False
        total = estimate_tokens_for_messages(messages)
        if total <= budget:
            return messages, False
        prefix, rest = cls._split_leading_system(messages)
        if not rest:
            return prefix, False
        if not fresh_window_has_tool_output(rest):
            # 窗内无新鲜工具输出 ⇒ 没有要护的东西，维持既有裁剪语义
            return cls._trim_turns(messages, budget, total), False
        w = fresh_window_start(rest)
        head, protected = rest[:w], rest[w:]
        prefix_tokens = estimate_tokens_for_messages(prefix)
        protected_tokens = estimate_tokens_for_messages(protected)
        effective = budget - prefix_tokens - protected_tokens
        # 最老历史（head）按 turn 从新到旧尽量保留——与既有 fitting 语义
        # 一致：保住连续的最新可塞段，绝不进入保护窗。
        head_turns = cls._split_into_turns(head)
        fitting: list[list[dict]] = []
        for turn in reversed(head_turns):
            tt = estimate_tokens_for_messages(turn)
            if tt <= effective:
                fitting.insert(0, turn)
                effective -= tt
            else:
                break
        result = prefix + [m for t in fitting for m in t] + protected
        if estimate_tokens_for_messages(result) <= budget:
            return result, False
        # 连保护窗都装不下 ⇒ 不硬驱逐，交 compaction（LLM 摘要）
        return prefix + protected, True

    @staticmethod
    def _split_leading_system(messages: list[dict]) -> tuple[list[dict], list[dict]]:
        """把开头的连续 system 消息拆出，作为不可裁剪的前缀。

        DSH KV-cache：system（身份/工具定义/上下文提示）是前缀缓存命中的
        主体；裁剪若从头部丢弃 system，整段前缀作废、命中率骤降。因此
        trim 时 prefix 恒保留，只对剩余消息做轮次裁剪。
        """
        n = 0
        while n < len(messages) and messages[n].get("role") == "system":
            n += 1
        return messages[:n], messages[n:]

    @staticmethod
    def _trim_turns(messages: list[dict], budget: int, total: int) -> list[dict]:
        """Turn-level 裁剪：保留最近 TAIL_TURNS 轮完整 + 系统前缀不丢。"""
        prefix, rest = ConversationStore._split_leading_system(messages)
        turns = ConversationStore._split_into_turns(rest)
        if not turns:
            return prefix
        if len(turns) <= TAIL_TURNS:
            # cur 从含 prefix 的 total 起算、只丢 rest，恰好满足
            # prefix+rest <= budget，无需额外扣减（审计确认）。
            return prefix + ConversationStore._trim_messages(
                rest, budget, total
            )
        # prefix 非空时预算必须扣减：prefix 恒保留占预算，剩余预算才
        # 能分给 rest（否则 prefix+fitting+recent 会超窗溢出上下文）。
        prefix_tokens = estimate_tokens_for_messages(prefix)
        effective = max(0, budget - prefix_tokens)
        recent = [m for t in turns[-TAIL_TURNS:] for m in t]
        recent_tokens = estimate_tokens_for_messages(recent)
        if recent_tokens > effective:
            return prefix + ConversationStore._trim_messages(
                recent, effective, recent_tokens
            )
        # 尝试塞入更旧的 turn
        remaining = effective - recent_tokens
        fitting: list[list[dict]] = []
        for turn in reversed(turns[:-TAIL_TURNS]):
            tt = estimate_tokens_for_messages(turn)
            if tt <= remaining:
                fitting.insert(0, turn)
                remaining -= tt
            else:
                break
        return prefix + [m for t in fitting for m in t] + recent

    @staticmethod
    def _split_into_turns(messages: list[dict]) -> list[list[dict]]:
        """按 user 消息分割 turn。每个 turn = [user, assistant, tool...]"""
        turns: list[list[dict]] = []
        current: list[dict] = []
        for msg in messages:
            if msg.get("role") == "user" and current:
                turns.append(current)
                current = [msg]
            else:
                current.append(msg)
        if current:
            turns.append(current)
        return turns

    @staticmethod
    def _trim_messages(messages: list[dict], budget: int, total: int) -> list[dict]:
        """回退：消息级裁剪，不拆 assistant(tool_calls)/tool(result) 对。"""
        result = list(messages)
        cur = total
        while len(result) > 1 and cur > budget:
            drop = 1
            if "tool_calls" in result[0] and "tool_call_id" in result[1]:
                drop = 2
            elif "tool_call_id" in result[0] and "tool_calls" in result[1]:
                drop = 2
            cur -= estimate_tokens_for_messages(result[:drop])
            result = result[drop:]
        return result

    # ── DB 持久化 ────────────────────────────────────────────

    async def _load_from_db(self, agent_id: str) -> list[dict]:
        try:
            rows = await project_db.query(
                agent_id,
                "SELECT raw_messages FROM conversation_turns "
                "WHERE agent_id = ? ORDER BY turn_index ASC",
                [agent_id],
            )
            messages: list[dict] = []
            for row in rows:
                raw = row["raw_messages"] or "[]"
                try:
                    msgs = json.loads(raw)
                    if isinstance(msgs, list):
                        messages.extend(msgs)
                except (json.JSONDecodeError, TypeError):
                    pass
            return messages
        except Exception as e:
            logger.warning("load_from_db_failed", agent_id=agent_id, error=str(e))
            return []

    async def _load_compacted_prefix(
        self, agent_id: str, project_id: str
    ) -> None:
        """从 per-project DB 加载持久化的压缩摘要到 _prefix_cache。

        CRITICAL #1 修复：重启后 _prefix_cache 为空，需从 agents.compacted_prefix
        列恢复，否则 agent 重新面对完整未压缩历史。
        """
        key = (project_id, agent_id)
        try:
            row = await project_db.query_one(
                agent_id,
                "SELECT compacted_prefix FROM agents WHERE id = ? LIMIT 1",
                [agent_id],
            )
            if row and row["compacted_prefix"]:
                self._prefix_cache[key] = row["compacted_prefix"]
        except Exception as e:
            # compacted_prefix 列可能不存在（旧 schema 未迁移）— 静默跳过
            logger.debug("load_compacted_prefix_skipped", agent_id=agent_id, error=str(e))

    async def _persist_turn(self, agent_id: str, messages: list[dict]) -> None:
        try:
            turn_id = str(uuid.uuid4())
            now = int(time.time() * 1000)
            raw = json.dumps(messages, ensure_ascii=False)
            tokens = estimate_tokens_for_messages(messages)
            # C2 fix: 单语句原子计算 turn_index，消除 SELECT MAX + INSERT 的 TOCTOU 竞态
            # COALESCE(MAX(turn_index), -1) + 1 在同一条 INSERT...SELECT 中完成，
            # SQLite 的语句级原子性保证并发不会产生重复 turn_index
            await project_db.execute(
                agent_id,
                _INSERT_TURN_SQL,
                [turn_id, agent_id, raw, tokens, now, agent_id],
            )
        except Exception as e:
            # 异常不吞——计数上抛给写队列 worker 记录（TEST18 巡检 P1 静默失败修复）
            from hiveweave.services.telemetry import telemetry

            logger.warning("persist_turn_failed", agent_id=agent_id, error=str(e))
            telemetry.bump("persist_turn_failed")
            raise


# 模块级单例
conversation_store = ConversationStore()
