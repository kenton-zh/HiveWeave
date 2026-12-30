"""Conversation compaction — summarize old turns when history exceeds budget.

契约 03: 对话历史与压缩
- 70% 阈值触发压缩（产品策略，非模型能力上限；可用 HIVEWEAVE_COMPACTION_TRIGGER_RATIO 覆盖）
- LLM 生成结构化摘要（Goal/Constraints/Progress/Decisions/Next Steps/Critical Context/Relevant Files）
- 摘要存入独立 compacted_prefix_cache，不混入 history（RECONCILE A1 修正）
- LLM 失败时回退到硬截断
- 与 streamer 硬裁（CONTEXT_TRIM_TRIGGER_RATIO≈95%）正交：压缩早、硬裁晚
"""

from typing import Any, Awaitable, Callable, TypeGuard

import asyncio
import inspect
import json
import os
import structlog
import time

from hiveweave.conversation.token_utils import (
    COMPACTION_BUFFER,
    PRESERVE_RECENT_MAX,
    PRESERVE_RECENT_MIN,
    TOOL_OUTPUT_MAX_CHARS,
    estimate_tokens,
    estimate_tokens_for_messages,
    resolve_effective_context_window,
)
from hiveweave.llm.output_cap import available_output_room

logger = structlog.get_logger()

# ── 常量 ────────────────────────────────────────────────────
# 压缩触发比例（产品策略，非模型能力上限）。可用环境变量
# HIVEWEAVE_COMPACTION_TRIGGER_RATIO 覆盖（如 0.70 = 70%）。
# 现代大窗口模型（512K）下 50% 过早触发压缩会频繁丢弃历史；调高到
# 70% 让 agent 在更大占用下才压缩，减少不必要的历史浓缩。
COMPACTION_TRIGGER_RATIO = float(
    os.environ.get("HIVEWEAVE_COMPACTION_TRIGGER_RATIO", "0.70")
)


def _compaction_ratio() -> float:
    """Clamp the configured ratio into (0, 1) so a bad env value cannot
    trigger-everything (>=1) or never-compact (<=0)."""
    r = COMPACTION_TRIGGER_RATIO
    if r <= 0:
        return 0.50
    if r >= 1:
        return 0.99
    return r
SUMMARY_TEMPERATURE = 0.3
# P0-2 (s3-clone_26): 压缩单次调用总墙钟上限（默认 120s，旧值 30s 导致 19/37 次失败退硬剪）。
COMPACTION_TIMEOUT_S = float(
    os.environ.get("HIVEWEAVE_COMPACTION_TIMEOUT_S", "120.0")
)
COMPACTION_READ_TIMEOUT_S = min(COMPACTION_TIMEOUT_S, 90.0)
# 摘要预算回退值：模型行没有 max_output_tokens（旧数据/未探测）时使用。
# 对齐 opencode：压缩调用不设小 max_tokens，直接用模型配置的输出上限
# （TEST18 巡检 P0：曾用 2000 首试，reasoning 模型把预算花在思考链上
# 导致 content 空，成功率仅 7/24）。首试 = 模型上限；命中
# finish_reason=length + content 空时用相同预算幂等重试一次兜偶发失败。
SUMMARY_MAX_TOKENS_ESCALATED = 8000

# 摘要消息特殊标记 — store 据此识别并提取到 compacted_prefix_cache
# R10: 已验证与 Elixir streamer.ex:2260 完全一致 ——
#   Elixir: "[Earlier conversation summary]\n#{summary}"
#   Python: SUMMARY_MARKER + "\n\n" + summary
# marker 字符串本身逐字符相同，store 用 startswith(SUMMARY_MARKER) 识别。
SUMMARY_MARKER = "[Earlier conversation summary]"

# ── P0-2（2026-12-27，对齐 DSH 8005b57bf / accb6ea7a）：摘要体积退避原语 ──
MIN_SUMMARY_OUTPUT_TOKENS = 1_024
"""摘要请求必须保留的最小可用输出空间（低于此值预检即拒，不撞网络）。"""

MAX_SUMMARY_OMISSIONS = 6
"""阶段二按 tool-call 成对丢弃最旧节点的最大退避轮数。"""

SUMMARY_MIDDLE_CUT_HEAD_CHARS = 600
SUMMARY_MIDDLE_CUT_TAIL_CHARS = 400

OMISSION_NOTE = (
    "[... earlier messages omitted to fit summarization context window ...]"
)
"""阶段二丢弃最旧消息后若剩余段首非 user，插入本占位保证 chat 端点合法。"""


class SummaryTooLargeError(RuntimeError):
    """摘要输入过大，不足以留出 ``MIN_SUMMARY_OUTPUT_TOKENS`` 输出空间或被上游
    上下文超窗拒绝（DSH ``SummaryTooLargeError`` 同构）。"""

    def __init__(
        self,
        message: str,
        *,
        input_tokens: int = 0,
        input_budget_tokens: int = 0,
    ) -> None:
        super().__init__(message)
        self.input_tokens = int(input_tokens)
        self.input_budget_tokens = int(input_budget_tokens)


def is_context_overflow_error(status: int | None, body: str) -> bool:
    """判定上游错误是否属于上下文窗口/请求体超限（驱动体积退避而非普通重试）。"""
    if status == 413:
        return True
    text = (body or "").lower()
    if not text:
        return False
    return (
        "context_length_exceeded" in text
        or "context_window_exceeded" in text
        or "maximum context length" in text
        or "prompt is too long" in text
        or "input is too long" in text
        or "too many tokens" in text
        or "decoded body exceeds 50331648" in text
        or ("context" in text and ("exceed" in text or "overflow" in text))
    )


def middle_cut_text(
    text: str,
    *,
    head_chars: int = SUMMARY_MIDDLE_CUT_HEAD_CHARS,
    tail_chars: int = SUMMARY_MIDDLE_CUT_TAIL_CHARS,
) -> str:
    """中截长文本：保留头部结构与尾部报错/结论，中段以省略字符数替换。"""
    if not text or len(text) <= head_chars + tail_chars + 40:
        return text
    omitted = len(text) - head_chars - tail_chars
    return f"{text[:head_chars]}\n...[omitted {omitted} chars]...\n{text[-tail_chars:]}"


def _is_checkpoint_message(msg: dict) -> bool:
    """判断消息是否为既有压缩 checkpoint（阶段二退避时必须钉住不丢）。"""
    if not isinstance(msg, dict):
        return False
    text = _safe_content(msg.get("content"))
    return SUMMARY_MARKER in text or "[Working-set checkpoint]" in text


def omit_oldest_summary_messages(
    messages: list[dict],
    *,
    drop_fraction: float = 0.5,
) -> tuple[list[dict], int]:
    """P0-2 阶段二退避：按 tool-call 成对丢弃最旧消息，始终保留开头旧 checkpoint。

    - 若首条是既有 checkpoint（``SUMMARY_MARKER`` / ``[Working-set checkpoint]``），
      ``lead = 1`` 永不丢弃；
    - 从 ``messages[lead:]`` 前端以 tool-call 完整单元丢弃约 ``drop_fraction``
      （至少 1 个单元），避免拆散 ``assistant(tool_calls)`` 与紧随其后的 ``tool``；
    - 剩余段（不含 lead）若首条不是 ``user``，插入 ``OMISSION_NOTE`` 保证严格
      chat 端点以 user 开头。

    返回 ``(shrunk_messages, dropped_count)``；无法继续缩小时 ``dropped_count == 0``。
    """
    if not messages:
        return messages, 0
    lead = 1 if _is_checkpoint_message(messages[0]) else 0
    # 若前面已插过 OMISSION_NOTE，也先剥离再计算真实可丢弃段，避免重复叠加。
    body = list(messages[lead:])
    if body and body[0].get("role") == "user" and body[0].get("content") == OMISSION_NOTE:
        body = body[1:]
    if len(body) <= 1:
        return messages, 0

    target_drop = max(1, int(len(body) * drop_fraction))
    idx = 0
    while idx < len(body) - 1 and idx < target_drop:
        m = body[idx]
        tcs = m.get("tool_calls") if isinstance(m, dict) else None
        if isinstance(tcs, list) and tcs:
            idx += 1
            while idx < len(body) and _is_tool_result_msg(body[idx]):
                idx += 1
        elif _is_tool_result_msg(m):
            idx += 1
            while idx < len(body) and _is_tool_result_msg(body[idx]):
                idx += 1
        else:
            idx += 1
    # 绝不把全部消息都丢光（至少留最后一条，除非整段就是单个不可分大 tool 批）
    if idx >= len(body):
        return messages, 0

    remaining = body[idx:]
    # 剥离留在最前面的孤立 tool 消息（防万一）
    while len(remaining) > 1 and _is_tool_result_msg(remaining[0]):
        remaining = remaining[1:]
        idx += 1

    out: list[dict] = list(messages[:lead])
    if remaining:
        out.append({"role": "user", "content": OMISSION_NOTE})
    out.extend(remaining)
    return out, idx

# LLM 回调类型：(prompt: str) -> summary_text | None
LLMCallback = Callable[[str], Awaitable[str | None]]
#: 支持「带主前缀」的回调（P1-2）：额外收 ``prefix_messages``/``tools``，令**压缩请求
#: 与主请求共享同一段前缀** ⇒ provider 端前缀缓存可命中（现状 `messages=[{user,prompt}]`
#: + `tools=None` ⇒ 第 0 个 token 即偏离 ⇒ `cache_read=0`）。
#: ⚠ 旧回调只收 prompt 文本；调用侧用 `_callback_accepts_prefix` **按参数名**探测后分流，
#:   **不**用 try/except TypeError（那会把回调内部的真实 TypeError 吞掉并重试一次，掩盖故障）。
PrefixLLMCallback = Callable[..., Awaitable[str | None]]


def _callback_accepts_prefix(cb: Any) -> TypeGuard[PrefixLLMCallback]:
    """回调是否支持 `prefix_messages`（按参数名探测）。"""
    try:
        params = inspect.signature(cb).parameters
    except (TypeError, ValueError):
        return False
    return "prefix_messages" in params


class Compaction:
    """对话历史压缩逻辑。"""

    def check_overflow(self, total_tokens: int, context_window: int) -> int | None:
        """检查是否需要压缩，返回目标 budget 或 None。

        当 total_tokens > (effective_window - COMPACTION_BUFFER) * ratio 时触发，
        ratio 默认 0.70（可用 HIVEWEAVE_COMPACTION_TRIGGER_RATIO 覆盖）。
        effective_window = min(声明 context_window, HIVEWEAVE_EFFECTIVE_CONTEXT_WINDOW)
        —— 1M 之类的声明值不得把压缩线抬到永不触发（TEST_DSH_33）。
        """
        if context_window <= 0:
            return None
        budget = resolve_effective_context_window(context_window) - COMPACTION_BUFFER
        if budget <= 0:
            return None
        if total_tokens > budget * _compaction_ratio():
            return budget
        return None

    def should_compact(self, total_tokens: int, context_window: int) -> bool:
        """判断是否达到压缩阈值（默认 70%）。"""
        return self.check_overflow(total_tokens, context_window) is not None

    async def compact(
        self,
        messages: list[dict],
        target_budget: int,
        llm_callback: LLMCallback | PrefixLLMCallback | None = None,
        *,
        prefix_messages: list[dict] | None = None,
        tools: list | None = None,
        context_window: int | None = None,
        max_output_tokens: int | None = None,
    ) -> list[dict]:
        """压缩消息列表：LLM 摘要旧消息 + 保留近期消息。

        返回 [summary_msg] + to_keep（近期消息）。
        LLM 失败或无回调时回退到硬截断。
        摘要消息用 role=system + SUMMARY_MARKER 标记，store 负责提取到独立缓存。

        P0-2（DSH 8005b57bf）：摘要请求前做输出空间预检；预检不足或上游返回
        ``SummaryTooLargeError`` 时执行两阶段体积退避（①中截长工具输出 →
        ②按 tool-call 成对丢弃最旧节点并保留开头 checkpoint + ``OMISSION_NOTE``），
        不盲撞网络、不无条件退硬裁。
        """
        if not messages:
            return messages

        # 确定分割点（消息条数量纲，对齐 Elixir）
        recent_count = min(
            PRESERVE_RECENT_MAX,
            max(PRESERVE_RECENT_MIN, len(messages) // 3),
        )
        split_idx = max(0, len(messages) - recent_count)

        # 边界对齐：避免拆散 assistant(tool_calls) / tool(result) 对。
        # 如果分割点恰好落在 tool_calls 之后（下一条是 tool result），
        # 将 tool result 也纳入 old_messages（向前扩展 split_idx），
        # 或将 tool_calls 也纳入 recent_messages（向后收缩 split_idx）。
        # 选择后者（收缩）—— 保留完整的 tool 对在 recent 中更安全。
        if split_idx > 0 and split_idx < len(messages):
            prev = messages[split_idx - 1]
            curr = messages[split_idx]
            # case 1: prev 是 assistant(tool_calls), curr 是 tool(result) → 收缩
            if (
                "tool_calls" in prev
                and curr.get("role") == "tool"
            ):
                split_idx -= 1  # 把 assistant(tool_calls) 也纳入 recent
            # case 2: prev 是 tool(result), curr 是 assistant(tool_calls) → 不需调整（两段各自完整）
            # case 3: prev 的 tool_calls 对应的 result 在更前面 → 向前找到 result 纳入 old
            elif curr.get("role") == "tool" and "tool_calls" not in prev:
                # curr 是孤立 tool result — 检查它的 tool_call_id 是否在 old_messages 的末尾
                tc_id = curr.get("tool_call_id")
                if tc_id:
                    for i in range(split_idx - 1, max(split_idx - 5, -1), -1):
                        if i < 0:
                            break
                        tcs = messages[i].get("tool_calls") or []
                        if any(tc.get("id") == tc_id for tc in tcs):
                            split_idx = i  # 把 assistant(tool_calls) 及其 result 都纳入 recent
                            break

        old_messages = messages[:split_idx]
        recent_messages = messages[split_idx:]

        if not old_messages:
            # 无旧消息可压缩 — 直接硬截断
            return self._trim_to_budget(messages, target_budget)

        # 构建 LLM 摘要 prompt 并调用（带 P0-2 两阶段体积退避）
        summary = None
        total_omitted = 0
        middle_cut_used = False
        if llm_callback is not None:
            summary_ctx = int(
                context_window
                or getattr(llm_callback, "_compactor_context_window", 0)
                or 0
            )
            summary_max_out = int(
                max_output_tokens
                or getattr(llm_callback, "_compactor_max_output", 0)
                or SUMMARY_MAX_TOKENS_ESCALATED
            )
            prefix_tokens = estimate_tokens_for_messages(prefix_messages or [])
            candidate_msgs = list(old_messages)
            omissions_used = 0
            explicit_input_budget: int | None = None

            while True:
                prompt = self._build_compaction_prompt(
                    self._format_for_summary(
                        candidate_msgs, middle_cut=middle_cut_used
                    )
                )
                est_input = prefix_tokens + estimate_tokens(prompt)
                too_large = False
                if summary_ctx > 0:
                    avail_out = min(
                        summary_max_out,
                        available_output_room(summary_ctx, est_input),
                    )
                    if avail_out < MIN_SUMMARY_OUTPUT_TOKENS:
                        too_large = True
                if (
                    explicit_input_budget is not None
                    and est_input > explicit_input_budget
                ):
                    too_large = True

                if too_large:
                    # 阶段一（最多一次）：中截长工具输出，只有真的变小才采纳
                    if not middle_cut_used:
                        middle_cut_used = True
                        shrunk_prompt = self._build_compaction_prompt(
                            self._format_for_summary(
                                candidate_msgs, middle_cut=True
                            )
                        )
                        if estimate_tokens(shrunk_prompt) < estimate_tokens(prompt):
                            continue
                    # 阶段二（最多 MAX_SUMMARY_OMISSIONS 轮）：成对丢弃最旧节点
                    if omissions_used >= MAX_SUMMARY_OMISSIONS:
                        logger.warning(
                            "compaction_summary_too_large_exhausted",
                            est_input=est_input,
                            context_window=summary_ctx,
                            omitted_messages=total_omitted,
                        )
                        summary = None
                        break
                    shrunk, dropped = omit_oldest_summary_messages(candidate_msgs)
                    if dropped <= 0:
                        logger.warning(
                            "compaction_summary_cannot_omit_further",
                            est_input=est_input,
                            context_window=summary_ctx,
                            omitted_messages=total_omitted,
                        )
                        summary = None
                        break
                    candidate_msgs = shrunk
                    omissions_used += 1
                    total_omitted += dropped
                    logger.info(
                        "compaction_summary_omitted_oldest",
                        round=omissions_used,
                        dropped=dropped,
                        total_omitted=total_omitted,
                        middle_cut=middle_cut_used,
                    )
                    continue

                try:
                    if _callback_accepts_prefix(llm_callback):
                        # P1-2：前缀透传给回调（回调再交给 `_call_compactor_llm`）
                        summary = await llm_callback(
                            prompt, prefix_messages=prefix_messages, tools=tools
                        )
                    else:
                        # 旧回调（只收 prompt 文本）：行为一字不变
                        summary = await llm_callback(prompt)
                    break
                except SummaryTooLargeError as size_err:
                    # 上游实报 CONTEXT_WINDOW_EXCEEDED：按减半预算回退重算
                    next_cap = (
                        size_err.input_budget_tokens
                        if size_err.input_budget_tokens > 0
                        else max(1_024, est_input // 2)
                    )
                    explicit_input_budget = (
                        min(explicit_input_budget, next_cap)
                        if explicit_input_budget is not None
                        else next_cap
                    )
                    logger.warning(
                        "compaction_summary_provider_overflow_backoff",
                        est_input=est_input,
                        next_budget=explicit_input_budget,
                        omissions_used=omissions_used,
                    )
                    if not middle_cut_used:
                        middle_cut_used = True
                        continue
                    if omissions_used >= MAX_SUMMARY_OMISSIONS:
                        summary = None
                        break
                    shrunk, dropped = omit_oldest_summary_messages(candidate_msgs)
                    if dropped <= 0:
                        summary = None
                        break
                    candidate_msgs = shrunk
                    omissions_used += 1
                    total_omitted += dropped
                    continue
                except Exception as e:
                    logger.warning("compaction_llm_failed", error=str(e))
                    summary = None
                    break

        if not summary:
            logger.info(
                "compaction_fallback_trim",
                old_count=len(old_messages),
            )
            return self._trim_to_budget(messages, target_budget)

        logger.info(
            "compaction_done",
            old_count=len(old_messages),
            summary_chars=len(summary),
            omitted_messages=total_omitted,
            middle_cut=middle_cut_used,
        )
        summary_msg = {
            "role": "system",
            # R9 fix: 格式对齐 Elixir streamer.ex:2260
            #   "[Earlier conversation summary]\n#{summary}"
            # store 通过 SUMMARY_MARKER 子串匹配提取，格式一致确保跨后端兼容。
            "content": f"{SUMMARY_MARKER}\n{summary}",
        }
        return [summary_msg] + recent_messages

    # ── 摘要 prompt 构建 ─────────────────────────────────────

    @staticmethod
    def _build_compaction_prompt(transcript: str) -> str:
        """构建结构化摘要 prompt（OpenCode compaction 模板）。"""
        return (
            "Create a concise anchored summary from the conversation history below.\n\n"
            "## Summary Format (preserve ALL sections)\n"
            "### Goal\n(What is the user trying to accomplish?)\n\n"
            "### Constraints & Preferences\n(Technical constraints, style preferences, requirements)\n\n"
            "### Progress\n- **Done**: (Completed work)\n"
            "- **In Progress**: (Current tasks)\n"
            "- **Blocked**: (Blockers with reasons)\n\n"
            "### Key Decisions\n(Important decisions and their rationale)\n\n"
            "### Next Steps\n(What needs to happen next)\n\n"
            "### Critical Context\n(Any other context the assistant needs to continue effectively)\n\n"
            "### Relevant Files\n(Important file paths mentioned)\n\n"
            "## Rules\n"
            "- Use concise bullet points\n"
            "- Preserve exact file paths, commands, error strings\n"
            "- Do NOT mention the summarization process itself\n"
            "- Keep all sections even if empty (write \"None\" if applicable)\n\n"
            f"## Conversation to summarize:\n{transcript}"
        )

    @staticmethod
    def _format_for_summary(
        messages: list[dict], *, middle_cut: bool = False
    ) -> str:
        """格式化消息为摘要 transcript。

        常规模式工具输出截断到 TOOL_OUTPUT_MAX_CHARS；``middle_cut=True``
        （P0-2 阶段一体积退避）改为头尾中截（保留开头结构与末尾报错）。
        """
        parts = []
        for m in messages:
            role = m.get("role", "unknown")
            content = _safe_content(m.get("content"))
            if middle_cut:
                content = middle_cut_text(content)
            elif len(content) > TOOL_OUTPUT_MAX_CHARS:
                content = (
                    content[:TOOL_OUTPUT_MAX_CHARS]
                    + f"...[truncated {len(content) - TOOL_OUTPUT_MAX_CHARS} chars]"
                )
            tool_info = ""
            tcs = m.get("tool_calls")
            if isinstance(tcs, list) and tcs:
                lines = []
                for tc in tcs:
                    fn = tc.get("function") or {}
                    name = fn.get("name", "unknown")
                    args = fn.get("arguments", "") or ""
                    if len(args) > 200:
                        args = args[:200] + "..."
                    lines.append(f"  - {name}({args})")
                tool_info = "\n[Tool calls:\n" + "\n".join(lines) + "]"
            parts.append(f"[{role}]: {content}{tool_info}")
        return "\n\n".join(parts)

    @staticmethod
    def _trim_to_budget(messages: list[dict], budget: int) -> list[dict]:
        """硬截断回退：从最旧消息开始移除直到在预算内（不拆 tool 对）。

        T8（2026-09-29）：新鲜性保护窗内的工具输出**不参与驱逐**——本回退
        是 LLM 摘要失败时的兜底，此前窗口尾部超预算时会把新鲜工具结果也吃掉
        （读入即驱逐死循环的裁剪侧根因之一）。现在截断停在保护窗起点：
        宁可带着超预算的保护窗返回（上游 streamer 95% 硬裁兜底、且从最老
        处裁），也不驱逐新鲜工具输出。
        """
        if budget <= 0:
            return messages[-2:] if len(messages) > 2 else list(messages)
        result = list(messages)
        # 窗内有工具输出才启用保护；纯散文窗维持旧语义（裁到最少）
        # P0-2 (s3-clone_26): protected_start 是原列表的下标，必须折算成受保护尾长
        # protected_tail = len(result) - protected_start；旧实现拿变短后的
        # len(result) 直接和 protected_start 比较，607 条消息只弹 5 条就停。
        if fresh_window_has_tool_output(result):
            protected_start = fresh_window_start(result)
            protected_tail = len(result) - protected_start
        else:
            protected_tail = 0
        total = estimate_tokens_for_messages(result)
        while len(result) > protected_tail and total > budget:
            # 尝试成对移除 tool_calls + tool_result
            drop_count = 1
            if len(result) > 1 and "tool_calls" in result[0] and "tool_call_id" in result[1]:
                drop_count = 2
            # 成对丢弃不得越过保护窗起点（窗内第一条是工具结果时 drop=2 会吃进窗）
            drop_count = min(drop_count, len(result) - protected_tail)
            dropped = estimate_tokens_for_messages(result[:drop_count])
            result = result[drop_count:]
            total -= dropped
        return result


# ── T8（2026-09-29）：新鲜性保护窗 ─────────────────────────────
# 病灶（S15 朝露，101 run 长项目实测）：会话被历史撑满后，token 预算裁剪
# 不断驱逐**新鲜**工具输出 → 模型永远凑不齐信息 → 同参 read_file（同文件
# 同 offset）重复 8+ 次死循环，每次读入又被驱逐。修法（裁剪侧保护）：
# 最近 N 轮 / 最近 K 条工具结果（**取小值**防爆量）内的工具输出**不参与
# 驱逐**——宁可多裁最老的对话历史；预算连保护窗都装不下 ⇒ 触发既有
# compaction（LLM 摘要），不做硬驱逐。
#
# 选小值的原因：每轮并发出多条工具结果时，纯轮数窗口会膨胀（3 轮 × 多工具
# 可能几十条大结果）；K 封住单窗总量。两界任一先到即停。
FRESH_PROTECT_TURNS = 3
FRESH_PROTECT_MAX_TOOL_RESULTS = 4


def _is_tool_result_msg(m: object) -> bool:
    """消息是否为工具结果（tool role / 带 tool_call_id）。"""
    if not isinstance(m, dict):
        return False
    return bool(m.get("tool_call_id") or m.get("role") == "tool")


def fresh_window_start(messages: list[dict]) -> int:
    """新鲜性保护窗起点下标——``messages[start:]`` 受保护。

    逆序扫描：assistant 消息计一轮（对齐 token_utils.select_prune_indices
    的计轮口径），工具结果单独计数；**任一上限先到即停**（取小值防爆量）。
    触界的那条消息本身属于保护窗（它是窗内最老的一条）。

    边界对齐（不拆 pair）：起点若落在某批 tool results 中间，回退到批首并
    连同其 owning assistant(tool_calls) 一起划入保护窗——否则 head 侧裁剪
    会把 assistant 裁掉、让受保护的 tool result 变孤儿（_clean_messages
    随手清掉，保护形同虚设）。起点落在 assistant 上时 head 以完整 pair
    结尾，无需回退。
    """
    turns = 0
    tool_results = 0
    start = 0
    for i in range(len(messages) - 1, -1, -1):
        m = messages[i]
        if not isinstance(m, dict):
            start = i
            continue
        if m.get("role") == "assistant":
            turns += 1
        if _is_tool_result_msg(m):
            tool_results += 1
        start = i
        if (
            turns >= FRESH_PROTECT_TURNS
            or tool_results >= FRESH_PROTECT_MAX_TOOL_RESULTS
        ):
            break
    if start > 0 and _is_tool_result_msg(messages[start]):
        while start > 0 and _is_tool_result_msg(messages[start - 1]):
            start -= 1
        prev = messages[start - 1] if start > 0 else None
        if isinstance(prev, dict) and prev.get("tool_calls"):
            start -= 1
    return start


def fresh_window_has_tool_output(messages: list[dict]) -> bool:
    """保护窗内是否存在新鲜工具输出。

    窗内无工具输出 ⇒ 保护空转（没有要护的东西），调用方应维持既有裁剪
    语义——保护机制只为工具输出而设，不为散文扩权。
    """
    return any(_is_tool_result_msg(m) for m in messages[fresh_window_start(messages):])


def _safe_content(content) -> str:
    """规范化 content 为字符串（多模态 content 可能是列表）。"""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(
            p.get("text", "") if isinstance(p, dict) else str(p)
            for p in content
        )
    return str(content)


async def resolve_compactor_callback(
    agent_id: str, kind: str = "conversation"
) -> LLMCallback | None:
    """解析 agent 的 compactor LLM 回调。

    优先使用专用压缩模型（HIVEWEAVE_COMPACTOR_MODEL_ID，llm_models 表 id）；
    未配置或该模型不可用时回退到 agent 自己的模型（或首个活跃模型）。
    专用模型解耦 agent 主模型故障与压缩故障（TEST18 巡检 P0④：原实现
    compactor 硬绑 agent 同款模型，错误完全相关）。
    无可用模型时返回 None（compact 将回退到硬截断）。

    kind: 压缩类型（conversation | memory），用于 token metering 归类。
    """
    from hiveweave.config import settings
    from hiveweave.db import meta as meta_db
    from hiveweave.db import project as project_db

    async def _pick_model() -> tuple[dict | None, str | None]:
        # 1. 专用压缩模型（配置优先；须 active 且带 key）
        if settings.compactor_model_id:
            model = await meta_db.query_one(
                "SELECT model_id, base_url, api_key, max_output_tokens, "
                "provider_type, supports_thinking, thinking_format, "
                "default_reasoning_effort, context_window "
                "FROM llm_models "
                "WHERE id = ? AND is_active = 1 LIMIT 1",
                [settings.compactor_model_id],
            )
            if model and model["base_url"] and model["api_key"]:
                return dict(model), "dedicated"
        # 2. agent 的 model_id
        agent_row = await project_db.query_one(
            agent_id,
            "SELECT model_id FROM agents WHERE id = ? LIMIT 1", [agent_id]
        )
        model_id = agent_row["model_id"] if agent_row else None
        if model_id:
            model = await meta_db.query_one(
                "SELECT model_id, base_url, api_key, max_output_tokens, "
                "provider_type, supports_thinking, thinking_format, "
                "default_reasoning_effort, context_window "
                "FROM llm_models WHERE id = ? LIMIT 1",
                [model_id],
            )
            if model and model["base_url"] and model["api_key"]:
                return dict(model), "agent"
        # 3. 首个活跃模型
        model = await meta_db.query_one(
            "SELECT model_id, base_url, api_key, max_output_tokens, "
            "provider_type, supports_thinking, thinking_format, "
            "default_reasoning_effort, context_window "
            "FROM llm_models "
            "WHERE is_active = 1 ORDER BY created_at ASC LIMIT 1",
            [],
        )
        if model and model["base_url"] and model["api_key"]:
            return dict(model), "active"
        return None, None

    try:
        model, source = await _pick_model()
        if model is None:
            logger.warning(
                "compactor_model_unavailable",
                agent_id=agent_id,
                hint="no usable model (base_url/api_key empty, dedicated id invalid, "
                "or none active) - compaction will hard-trim",
            )
            return None

        model_name = str(model["model_id"])
        # 对齐 opencode：max_tokens 用模型配置的输出上限（无该列/为 0 时
        # 由 _call_compactor_llm 回退 SUMMARY_MAX_TOKENS_ESCALATED）
        max_output = int(model.get("max_output_tokens") or 0)
        logger.info(
            "compactor_model_resolved",
            agent_id=agent_id,
            source=source,
            model=model_name,
            max_output_tokens=max_output or SUMMARY_MAX_TOKENS_ESCALATED,
        )

        async def callback(
            prompt: str,
            *,
            prefix_messages: list[dict] | None = None,
            tools: list | None = None,
            reasoning_effort: str | None = None,
        ) -> str | None:
            # P1-2：接受并转发主前缀/tools（`compact` 用 `_callback_accepts_prefix`
            # 探测到这里支持 ⇒ 会带参调用；旧回调仍只收 prompt）。
            return await _call_compactor_llm(
                model, prompt,
                max_tokens=max_output or None,
                agent_id=agent_id,
                kind=kind,
                prefix_messages=prefix_messages,
                tools=tools,
                reasoning_effort=reasoning_effort,
                raise_on_overflow=True,
            )

        # P0-2：把压缩模型的窗口与输出上限附在回调上，供 Compaction.compact
        # 在发请求前做本地体积预检（不改变函数签名与向后兼容）。
        _raw_ctx = int(model.get("context_window") or 0)
        setattr(  # noqa: B010
            callback,
            "_compactor_context_window",
            resolve_effective_context_window(_raw_ctx, model_id=model_name)
            if _raw_ctx > 0
            else 0,
        )
        setattr(  # noqa: B010
            callback,
            "_compactor_max_output",
            max_output or SUMMARY_MAX_TOKENS_ESCALATED,
        )
        return callback
    except Exception as e:
        logger.warning("resolve_compactor_failed", agent_id=agent_id, error=str(e))
        return None


async def _call_compactor_llm(
    model: dict,
    prompt: str,
    max_tokens: int | None = None,
    agent_id: str | None = None,
    kind: str = "conversation",
    *,
    prefix_messages: list[dict] | None = None,
    tools: list | None = None,
    reasoning_effort: str | None = None,
    raise_on_overflow: bool = False,
) -> str | None:
    """Call the configured provider (Chat / Responses / Anthropic / Gemini).

    预算 = 模型配置的输出上限（resolve_compactor_callback 传入）；
    未传时回退 SUMMARY_MAX_TOKENS_ESCALATED。命中截断且 content 空时
    用相同预算幂等重试一次。

    agent_id 非空时做 token metering（F3：压缩绕过 Streamer，需单独打点）。
    """
    import httpx

    from hiveweave.llm.failover import (
        _pick_candidate,
        get_sticky_override,
        record_sticky_override,
    )
    from hiveweave.llm.provider import build_body_compat, provider_factory
    from hiveweave.llm.util import normalize_usage
    from hiveweave.llm.wire_endpoint import extract_nonstream_text
    from hiveweave.services.token_meter import token_meter

    active_model = get_sticky_override(agent_id, model) or model
    tried_ids = {
        str(x)
        for x in (model.get("id"), active_model.get("id"))
        if str(x or "").strip()
    }
    budget = max_tokens if max_tokens is not None else SUMMARY_MAX_TOKENS_ESCALATED
    max_attempts = 4  # 兼容截断重跑 1 次 + 最多 2 次 429/5xx failover
    truncation_retried = False

    for attempt in range(1, max_attempts + 1):
        model_name = str(active_model.get("model_id") or "")
        try:
            config = provider_factory.create(active_model)
        except ValueError as e:
            logger.warning("compactor_provider_invalid", error=str(e), model=model_name)
            return None
        provider = config.api_format.value
        url = config.build_url()
        headers = config.build_headers(session_id=agent_id)
        client_timeout = httpx.Timeout(
            connect=15.0,
            read=COMPACTION_READ_TIMEOUT_S,
            write=30.0,
            pool=15.0,
        )
        data: dict = {}
        content: str | None = None
        usage: dict | None = None
        truncated_stream = False
        try:
            _t0 = time.monotonic()
            async with httpx.AsyncClient(timeout=client_timeout) as client:
                use_stream = callable(getattr(client, "stream", None))
                body_kwargs: dict = {
                    "messages": [*(prefix_messages or []), {"role": "user", "content": prompt}],
                    "stream": use_stream,
                    "temperature": SUMMARY_TEMPERATURE,
                    "max_tokens": budget,
                    "tools": tools,
                    "prompt_cache_key": agent_id,
                }
                if reasoning_effort is not None:
                    body_kwargs["reasoning_effort"] = reasoning_effort
                body = build_body_compat(config, **body_kwargs)
                if use_stream:
                    text_parts: list[str] = []
                    stream_usage: dict | None = None
                    stream_finish: str | None = None
                    err_body_text = ""

                    # 绑定本次 attempt 的值作默认参数：闭包只在本次迭代内 await，
                    # 这样即使将来把 await 挪出循环也不会读到下一次 attempt 的值。
                    async def _consume_stream(
                        client=client,
                        url=url,
                        body=body,
                        headers=headers,
                        config=config,
                        text_parts=text_parts,
                    ) -> tuple[int, bool]:
                        nonlocal data, stream_usage, stream_finish, err_body_text
                        async with client.stream("POST", url, json=body, headers=headers) as resp:
                            if resp.status_code != 200:
                                try:
                                    raw_err = await resp.aread()
                                    err_body_text = raw_err.decode("utf-8", errors="replace")[:500]
                                except Exception:
                                    err_body_text = ""
                                return resp.status_code, False
                            ctype = (resp.headers.get("content-type") or "").lower()
                            if "application/json" in ctype and "event-stream" not in ctype:
                                raw_bytes = await resp.aread()
                                data = json.loads(raw_bytes.decode("utf-8", errors="replace"))
                                return 200, False
                            async for line in resp.aiter_lines():
                                if not line:
                                    continue
                                s = line.strip()
                                if not s.startswith("data:"):
                                    continue
                                payload = s[5:].strip()
                                if not payload or payload == "[DONE]":
                                    continue
                                try:
                                    raw_evt = json.loads(payload)
                                except Exception:
                                    continue
                                u = config.extract_usage(raw_evt)
                                if u:
                                    if stream_usage is None:
                                        stream_usage = dict(u)
                                    else:
                                        stream_usage.update(u)
                                for ch in config.parse_stream_chunk(raw_evt):
                                    ctype_ch = ch.get("type")
                                    if ctype_ch == "text" and ch.get("content"):
                                        text_parts.append(str(ch["content"]))
                                    elif ctype_ch == "finish" and ch.get("reason"):
                                        stream_finish = str(ch["reason"])
                            return 200, True

                    status_code, was_sse = await asyncio.wait_for(
                        _consume_stream(), timeout=COMPACTION_TIMEOUT_S
                    )
                    if status_code != 200:
                        logger.warning(
                            "compactor_llm_http_error",
                            status=status_code,
                            model=model_name,
                        )
                        if (
                            raise_on_overflow
                            and status_code in (400, 413)
                            and is_context_overflow_error(status_code, err_body_text)
                        ):
                            raise SummaryTooLargeError(
                                f"Compactor HTTP {status_code} context overflow: {err_body_text[:200]}",
                            )
                        if (status_code == 429 or status_code >= 500) and attempt < max_attempts:
                            cand = await _pick_candidate(active_model, tried_ids)
                            if cand is not None:
                                tried_ids.add(str(cand.get("id") or ""))
                                record_sticky_override(agent_id, model, cand)
                                active_model = cand
                                continue
                        return None
                    if was_sse:
                        content = "".join(text_parts).strip() or None
                        usage = stream_usage
                        truncated_stream = stream_finish in ("length", "max_tokens", "incomplete")
                else:
                    resp = await client.post(url, json=body, headers=headers)
                    if resp.status_code != 200:
                        logger.warning(
                            "compactor_llm_http_error",
                            status=resp.status_code,
                            model=model_name,
                        )
                        if raise_on_overflow and resp.status_code in (400, 413):
                            resp_text = str(getattr(resp, "text", "") or "")
                            if not resp_text:
                                try:
                                    resp_text = json.dumps(resp.json(), ensure_ascii=False)
                                except Exception:
                                    resp_text = ""
                            if is_context_overflow_error(resp.status_code, resp_text):
                                raise SummaryTooLargeError(
                                    f"Compactor HTTP {resp.status_code} context overflow: {resp_text[:200]}",
                                )
                        if (resp.status_code == 429 or resp.status_code >= 500) and attempt < max_attempts:
                            cand = await _pick_candidate(active_model, tried_ids)
                            if cand is not None:
                                tried_ids.add(str(cand.get("id") or ""))
                                record_sticky_override(agent_id, model, cand)
                                active_model = cand
                                continue
                        return None
                    try:
                        data = resp.json()
                    except Exception as e:
                        logger.warning("compactor_llm_bad_json", error=str(e))
                        return None
            _elapsed_ms = int((time.monotonic() - _t0) * 1000)
        except SummaryTooLargeError:
            raise
        except Exception as e:
            logger.warning("compactor_llm_call_failed", error=str(e), model=model_name)
            cand = await _pick_candidate(active_model, tried_ids) if attempt < max_attempts else None
            if cand is not None:
                tried_ids.add(str(cand.get("id") or ""))
                record_sticky_override(agent_id, model, cand)
                active_model = cand
                continue
            return None
        if content is None and data:
            content = extract_nonstream_text(data)
        if usage is None and data:
            usage = data.get("usage")
            if not usage and isinstance(data.get("response"), dict):
                usage = data["response"].get("usage")
        if agent_id and usage:
            try:
                details = (
                    usage.get("prompt_tokens_details")
                    or usage.get("input_tokens_details")
                )
                raw_usage = {
                    "input": (
                        usage.get("input")
                        if usage.get("input") is not None
                        else (usage.get("prompt_tokens") or usage.get("input_tokens") or 0)
                    ),
                    "output": (
                        usage.get("output")
                        if usage.get("output") is not None
                        else (usage.get("completion_tokens") or usage.get("output_tokens") or 0)
                    ),
                    "prompt_tokens_details": details,
                    "prompt_cache_hit_tokens": usage.get("prompt_cache_hit_tokens"),
                    "prompt_cache_miss_tokens": usage.get("prompt_cache_miss_tokens"),
                }
                if usage.get("cache_read") is not None:
                    raw_usage["cache_read"] = usage.get("cache_read")
                if usage.get("cache_creation") is not None:
                    raw_usage["cache_creation"] = usage.get("cache_creation")
                # 透传 cache 写入原字段：仅在上游真的带值时加键 ——
                # usage_has_cache_creation_field 按键存在判定 reported，
                # 恒加键会把「没回传」误标成「真回传 0」（42 轮 P2-9）。
                # ⭐ 批 G P1-2（审计 2026-09-26）：anthropic 的
                # ``cache_read_input_tokens`` 必须映射进 raw["cache_read"]
                # （llm/util.openai_wire_cache_read 的兜底键）——漏映射 ⇒
                # anthropic 压缩请求的命中被记成 cache_read=0，恰好打在
                # P1-7②「压缩 cache_read 由 0 变正」的验收口径上。
                for wire_field, src in (
                    ("cache_read", "cache_read_input_tokens"),
                    ("cache_creation", "cache_creation_input_tokens"),
                    ("cache_creation_tokens", "cache_creation_tokens"),
                ):
                    if usage.get(src) is not None:
                        raw_usage[wire_field] = usage.get(src)
                norm = normalize_usage(raw_usage, provider)
                if norm:
                    await token_meter.record_compaction(
                        agent_id=agent_id,
                        model_id=model_name,
                        input_tokens=norm["input"],
                        output_tokens=norm["output"],
                        cache_read_tokens=norm["cache_read"],
                        cache_creation_tokens=norm["cache_creation"],
                        kind=kind,
                        provider=provider,
                        creation_unreported=0 if norm["cache_creation_reported"] else 1,
                        duration_ms=_elapsed_ms,
                    )
            except Exception as meter_err:
                logger.warning("compactor_token_meter_failed",
                               agent_id=agent_id, error=str(meter_err))
        if content:
            return content
        truncated = truncated_stream or _compaction_looks_truncated(data)
        if truncated and not truncation_retried:
            truncation_retried = True
            logger.info(
                "compactor_llm_retry",
                model=model_name,
                max_tokens=budget,
                reason="truncated with empty content",
            )
            continue
        return None
    return None


def _compaction_looks_truncated(data: dict) -> bool:
    choices = data.get("choices") or []
    if choices and isinstance(choices[0], dict):
        return choices[0].get("finish_reason") == "length"
    status = data.get("status")
    if not status and isinstance(data.get("response"), dict):
        status = data["response"].get("status")
    if status == "incomplete":
        return True
    stop = data.get("stop_reason")
    return stop == "max_tokens"


def provider_type_from_model(model: dict) -> str | None:
    """从模型行推断 provider_type（best-effort，token metering 用）。"""
    try:
        return str(model.get("provider_type") or "") or None
    except Exception:
        return None
