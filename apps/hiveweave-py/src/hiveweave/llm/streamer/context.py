"""Context prune / trim / mid-round reminder / max-rounds summary."""
from __future__ import annotations

import asyncio
import json
import time
from typing import TYPE_CHECKING, Any, Awaitable, Callable, ClassVar

import structlog

from hiveweave.conversation.token_utils import (
    PRUNE_MINIMUM_TOKENS,
    PRUNE_PLACEHOLDER,
    PRUNE_PROTECT_TOKENS,
    estimate_tokens,
    estimate_tokens_for_messages,
    select_prune_indices,
)
from hiveweave.llm.output_cap import (
    PRESSURE_HEADROOM_TOKENS,
    available_output_room,
    effective_requested_max_output,
)
from hiveweave.llm.provider import ProviderConfig

from .constants import (
    CONTEXT_TRIM_RETAIN_RATIO,
    CONTEXT_TRIM_TRIGGER_RATIO,
    MID_ROUND_REMINDER_RATIO,
    OUTPUT_TOKEN_GLOBAL_CAP,
    PRESSURE_COMPACTION_MAX_FAILURES,
    SAFETY_BUFFER_TOKENS,
    SUMMARY_MIN_BUDGET_S,
    WORKING_SET_CHECKPOINT_MARKER,
    WORKING_SET_MIN_HEAD_FLOOR,
    WORKING_SET_MIN_HEAD_RATIO,
    WORKING_SET_PRESSURE_RATIO,
    WORKING_SET_RETAIN_RATIO,
)
from .types import DeltaCallback

log = structlog.get_logger(__name__)


# ── P0-2（2026-12-27，对齐 DSH index.ts:366-392 / accb6ea7a）：压线失败熔断 ──
class PressureCompactionBreaker:
    """按 ``(agent_id, model_key)`` 追踪步边界压线压缩连败，防每轮撞墙空转。

    规则（对齐 DSH）：
    - 普通失败累计达 ``max_failures``（默认 2）⇒ 暂停该组合的步边界压线检查；
    - 摘要体积超限（``size_failure=True``）⇒ **第 1 次即暂停**；
    - 任一压缩成功 或 同一 agent 切换到不同 ``model_key`` ⇒ 自动清零并解除暂停；
    - 仅暂停压线压缩，0.95 溢出安全网（``_trim_context_if_needed``）不受影响。
    """

    def __init__(self, max_failures: int = PRESSURE_COMPACTION_MAX_FAILURES) -> None:
        self._max_failures = max(1, int(max_failures))
        # agent_id -> (model_key, failures, paused)
        self._state: dict[str, tuple[str, int, bool]] = {}

    def is_paused(self, agent_id: str | None, model_key: str) -> bool:
        if not agent_id:
            return False
        entry = self._state.get(agent_id)
        if entry is None:
            return False
        saved_model, _fails, paused = entry
        if saved_model != model_key:
            # 切换模型即复位（新模型可能有更大窗口或可用服务）
            self._state.pop(agent_id, None)
            return False
        return paused

    def record_failure(
        self,
        agent_id: str | None,
        model_key: str,
        *,
        size_failure: bool = False,
    ) -> bool:
        """记录一次压线压缩失败，返回是否进入/处于暂停态。"""
        if not agent_id:
            return False
        entry = self._state.get(agent_id)
        if entry is None or entry[0] != model_key:
            fails = 0
        else:
            fails = entry[1]
        fails += 1
        paused = size_failure or fails >= self._max_failures
        self._state[agent_id] = (model_key, fails, paused)
        if paused:
            log.warning(
                "pressure_compaction_paused",
                agent_id=agent_id,
                model=model_key,
                failures=fails,
                size_failure=size_failure,
            )
        return paused

    def record_success(self, agent_id: str | None, model_key: str) -> None:
        if not agent_id:
            return
        self._state.pop(agent_id, None)

    def reset(self) -> None:
        self._state.clear()


_pressure_breaker = PressureCompactionBreaker()


def reset_pressure_breaker() -> None:
    """清空压线失败熔断器状态（测试隔离用）。"""
    _pressure_breaker.reset()


def warm_main_prefix_gate(
    agent_id: str | None,
    provider: ProviderConfig,
    messages: list[dict],
) -> list[dict] | None:
    """批23 P1-9 五重暖门（批25 修复3 起为模块级**单源**）。

    返回 ``messages``（原样透传作前缀）或 ``None``（冷 run ⇒ 调用方
    维持旧行为）。判定门（任一不满足即 None）：

    - **开关**：``HIVEWEAVE_COMPACTION_WORKING_SET_WARM_PREFIX``
      （默认开，config.compaction_working_set_warm_prefix；批25 一度
      让 compaction_conversation / compaction_memory 通道复用，批26
      回退后仅 working_set 通道消费本门）；
    - **快照存在**：``request_snapshots.latest_snapshot`` —— 前缀来源 =
      agent 每次真实请求收尾时 observe 的 wire 形态（agent.py）；
    - **同缓存域**：快照的 model_id/base_url 与当前 provider 一致
      （failover 换模型 / 专用 compactor 模型不同 ⇒ 换域 ⇒ 前缀必然
      miss ⇒ 冷 run）；
    - **新鲜度**：距上次真实请求 ≤ 协议缓存窗口
      （``request_snapshot.estimate_prompt_cache_ttl_ms``；
      无 TTL 证据的协议（google 等）不判暖）；
    - **前缀未被改写**：快照 messages 必须是当前 messages 的原样前缀
      （逐字节）—— 主链路 prune/trim 改写过 ⇒ 前缀缓存早已在那个点
      断掉，带全量前缀只会全价多付（不引入新改写点，宁可不带）。

    消费方：``ContextMixin._warm_main_prefix_for_working_set``（working_set
    通道）。批25 修复3 曾把 compaction_conversation / compaction_memory
    两通道（``conversation/compaction.py``）也接上来，批26 修复4 已回退
    （见下「批26 结论」）。

    **批26 结论（2026-10-07，d89 第五轮库 + backend 日志诊断）——为何
    本门对 compaction 类型结构上无效（后人勿再接）：**

    1. **conversation 通道：门是结构性死代码。** completion.py 的 P1-2
       接线恒显式传 ``prefix_messages=[identity system]`` + tools 进
       append_turn → … → compact → ``_call_compactor_llm``，而批25 接线
       只在 ``prefix_messages is None`` 时判暖 ⇒ 主路径上暖门**从未执行**。
       实测（d89，30 行压缩样本）命中恰好 = 身份提示大小且 per-agent 恒定
       （space-bunny cr=128-142 / longcat cr=32512-35840），其余全价。
    2. **memory 通道：门能放行，但 provider 不认。** 暖门 attach 全量
       快照前缀的唯一干净样本（10-06 13:33，距上次主请求 1.4min、快照
       新鲜、575 条消息、inp=491861）cache_read=143 —— 即便前缀逐字节
       同源，opencode zen 免费档对非主链路请求形态（stream=False / 跨
       请求）的前缀缓存实测不命中；同窗另有 400/429 风暴（13:54-16:58
       全部 compaction 请求被网关拒，冷暖皆灭；17:04 切 longcat 恢复）。
    3. **换域判冷不是主因**：30/30 压缩行 model_id 与该 agent 主链路
       模型一致（compactor_model_id=""，compactor 走 agent 自己的模型）。

    ⇒ 请求侧前缀已对、provider 侧行为不可控，修法不存在 ⇒ 回退接线，
    避免「带全量前缀零命中白烧 input 钱」。working_set 通道不受影响
    （run 中段直连路径，实测长猫 85.6% 命中）。诊断数据：
    ``TEST_DSH_89/.hiveweave/data.db`` llm_usage + backend-boot.log。

    best-effort：任何异常按冷 run 处理（绝不影响压缩主流程）。
    """
    if not agent_id or not messages:
        return None
    try:
        from hiveweave.config import settings

        if not getattr(
            settings, "compaction_working_set_warm_prefix", True
        ):
            return None
        from hiveweave.services.request_snapshot import (
            estimate_prompt_cache_ttl_ms,
            request_snapshots,
        )

        snap = request_snapshots.latest_snapshot(agent_id)
        if not snap:
            return None
        mc = snap.get("model_config") or {}
        if (
            str(mc.get("model_id") or "") != str(provider.model_name or "")
            or str(mc.get("base_url") or "").rstrip("/")
            != str(provider.base_url or "").rstrip("/")
        ):
            return None
        ttl_ms = estimate_prompt_cache_ttl_ms(provider.api_format.value)
        if ttl_ms is None:
            return None
        ts = snap.get("ts")
        if not isinstance(ts, (int, float)):
            return None
        age_ms = (time.monotonic() - float(ts)) * 1000.0
        if age_ms < 0 or age_ms > ttl_ms:
            return None
        snap_messages = snap.get("messages")
        if not isinstance(snap_messages, list) or not snap_messages:
            return None
        if len(snap_messages) > len(messages):
            return None
        if messages[: len(snap_messages)] != snap_messages:
            return None
        return messages
    except Exception as e:  # noqa: BLE001 — 判定失败 = 冷 run，不影响主流程
        log.debug("working_set_warm_prefix_gate_failed", error=str(e))
        return None


# ── 批 D 第 2 步任务 5：旁路 LLM 调用的记账 ────────────────────────
# 病灶（审计 §6 第 2 步④）：本模块两条旁路 client.post（工作集头摘要、
# 收尾总结）整条不进 llm_usage —— Token 页/命中率对这两类流量全盲，
# duration 也无从统计。此处接进 token_meter.record_rounds（批 B
# record_oneshot_usage 同一漏斗/sink；不复用该函数是因为它要求 provider
# 对象 + model_config 形状，而这里只有 ProviderConfig —— 直接走
# record_rounds 少一层包装，记账语义一致）。
# request_type 取值风格照现有枚举（main/subagent/oneshot/cache_warm/
# compaction_<kind>）：
#   compaction_working_set — 压缩类（工作集压力摘要，compaction_ 前缀族）
#   turn_summary           — 收尾总结（max_rounds / stall_break / no_text）


def _extract_bypass_usage(data: Any) -> dict | None:
    """从非流式响应体提取 wire usage（openai / anthropic / responses 形状）。"""
    if not isinstance(data, dict):
        return None
    usage = data.get("usage")
    choices = data.get("choices")
    if not usage and isinstance(choices, list) and choices:
        usage = (choices[0] or {}).get("usage") if isinstance(choices[0], dict) else None
    if not usage and isinstance(data.get("response"), dict):
        usage = data["response"].get("usage")
    return usage if isinstance(usage, dict) and usage else None


async def _record_bypass_usage(
    agent_id: str | None,
    provider: ProviderConfig,
    data: Any,
    duration_ms: int,
    request_type: str,
) -> None:
    """旁路调用进 llm_usage 记账（token + 实测耗时）。best-effort。

    ``project_id`` 由 agent 反查后传入（独立审计 P1-1）：record_rounds 的
    四类消费方（agent_summary / project_by_agent / daily_summary /
    run_summary）全按 project_id/run_id 过滤 —— project_id=None 的行只有
    platform_overview 看得到，等于「旁路全盲」只修了一半。同文件
    ``record_compaction`` 既有做法 = ``meta_db.get_agent_project_id``；
    run_id 本模块无源（旁路调用在 Streamer 内执行，Streamer 不持有
    run），保持 NULL 与压缩行同形。

    anthropic 的 cache 字段映射与 conversation/compaction.py 同款
    （批 G P1-2：``cache_read_input_tokens`` 必须进 raw["cache_read"]，
    否则命中被记 0）。
    """
    if not agent_id:
        return
    usage = _extract_bypass_usage(data)
    if not usage:
        return
    try:
        from hiveweave.db import meta as meta_db
        from hiveweave.llm.util import normalize_usage
        from hiveweave.services.token_meter import token_meter

        try:
            project_id = await meta_db.get_agent_project_id(agent_id)
        except Exception:  # noqa: BLE001 — project 反查失败不挡记账本体
            project_id = None

        provider_value = provider.api_format.value
        raw_usage: dict[str, Any] = {
            "input": usage.get("prompt_tokens") or usage.get("input_tokens") or 0,
            "output": usage.get("completion_tokens") or usage.get("output_tokens") or 0,
            "prompt_tokens_details": (
                usage.get("prompt_tokens_details")
                or usage.get("input_tokens_details")
            ),
            "prompt_cache_hit_tokens": usage.get("prompt_cache_hit_tokens"),
            "prompt_cache_miss_tokens": usage.get("prompt_cache_miss_tokens"),
        }
        for wire_field, src in (
            ("cache_read", "cache_read_input_tokens"),
            ("cache_creation", "cache_creation_input_tokens"),
            ("cache_creation_tokens", "cache_creation_tokens"),
        ):
            if usage.get(src) is not None:
                raw_usage[wire_field] = usage.get(src)
        norm = normalize_usage(raw_usage, provider_value)
        if not norm:
            return
        await token_meter.record_rounds(
            agent_id,
            # P1-1（独立审计）：project_id 解析后传入 —— Token 页四类消费方
            # 全按 project_id 过滤，NULL 行等于没修盲区。
            project_id,
            [
                {
                    "input": norm["input"],
                    "output": norm["output"],
                    "cache_read": norm["cache_read"],
                    "cache_creation": norm["cache_creation"],
                    "total": norm["total"],
                    "duration_ms": int(duration_ms or 0),
                    "cache_creation_reported": bool(
                        norm["cache_creation_reported"]
                    ),
                }
            ],
            model_id=str(getattr(provider, "model_name", "") or ""),
            provider=provider_value,
            request_type=request_type,
        )
    except Exception as e:  # noqa: BLE001 — 记账失败绝不影响主流程
        log.debug("bypass_usage_meter_failed", error=str(e),
                  request_type=request_type)


class ContextMixin:
    """Context management methods for Streamer."""

    if TYPE_CHECKING:
        max_tool_rounds: Any
        _fire_delta: Any

    #: Prune 保护窗口（token）— 最近工具输出保留原文
    #: ⚠ 2026-09-21 收口：三个阈值/占位符改为**引用 token_utils 的单一源**
    #: （原来两份各写一份常量、靠注释对齐；测试 `test_prune_flush_at_compaction`
    #: 对本类属性做 `==` 断言 ⇒ 必须保留这三个类属性名）。
    _PRUNE_PROTECT_TOKENS = PRUNE_PROTECT_TOKENS
    #: Prune 最低收益（token）— 候选总量不足此值则不执行
    _PRUNE_MINIMUM_TOKENS = PRUNE_MINIMUM_TOKENS
    #: Prune 占位符
    _PRUNE_PLACEHOLDER = PRUNE_PLACEHOLDER
    #: 本 run 是否改写过请求前缀（prune/trim/summary 任一实际生效）。
    #: run 结束后据此决定是否把等价裁剪回写 DB（见 completion.py 3.5 节）：
    #: 改写点即前缀缓存断点，回写不产生额外缓存代价；未改写则 DB 必须
    #: append-only，否则下一 run 首请求从改写点全 miss（星轨 91% 根因）。
    #: 注：仅 strip_images 而未 prune/trim 的改写**故意不打标**——images
    #: 从不落 DB（completion append_turn 前剥离），漏标不产生 DB 漂移。
    _context_rewrote = False

    def _mark_context_rewrite(self) -> None:
        self._context_rewrote = True

    def _prune_old_tool_outputs(self, messages: list[dict]) -> list[dict]:
        """溢出压缩点才替换旧工具正文（DSH compaction，不是每轮）。

        逆序遍历：跳过最近 2 轮（assistant 消息计轮次），保护窗口(40K)外的
        旧 tool 输出替换为占位符。候选总量 > 10K 时才执行。
        同一 tool loop 内每轮 replace 会从被改的 token 起作废 DeepSeek 前缀缓存。
        """
        # ⚠ 消息数下限（< 6）由 select_prune_indices 的 `min_messages` 拥有 ——
        # 这里不再各写一遍，否则默认值改了也不会有人发现。
        # 选址走**单一实现**（token_utils.select_prune_indices）—— 持久化裁剪
        # 路径（conversation/store.py）共用同一个函数，别再就地写一遍。
        plan = select_prune_indices(
            messages,
            protect_tokens=self._PRUNE_PROTECT_TOKENS,
            minimum_tokens=self._PRUNE_MINIMUM_TOKENS,
            placeholder=self._PRUNE_PLACEHOLDER,
        )
        if not plan.indices:
            return messages
        to_prune_indices = plan.indices

        result = list(messages)
        for i in to_prune_indices:
            pruned = {
                **result[i],
                "content": self._PRUNE_PLACEHOLDER,
            }
            # Drop multimodal payloads with pruned text — pixels are useless
            # once the observation text is gone, and they blow the context.
            pruned.pop("images", None)
            result[i] = pruned
        self._mark_context_rewrite()

        # P1-7①（TEST_DSH_70 批3）：与持久化裁剪（conversation/store.py）
        # 同一套显式记账 —— 首个被改写下标之前的前缀跨度是下一请求必然
        # miss 的量；不带这个数，「中段改写作废了多少缓存」隐形。
        first_pruned_index = min(to_prune_indices)
        prefix_invalidated_tokens = estimate_tokens_for_messages(
            result[:first_pruned_index]
        )

        log.info(
            "tool_loop_prune",
            pruned_count=len(to_prune_indices),
            pruned_tokens=plan.prune_tokens,
            protected_tokens=plan.protected_tokens,
            first_pruned_index=first_pruned_index,
            prefix_invalidated_tokens=prefix_invalidated_tokens,
        )
        return result

    def _input_trim_at(self, provider: ProviderConfig) -> tuple[int, int]:
        """Return ``(usable, trim_at)`` token budgets for this provider.

        P0-1（2026-12-27，对齐 DSH compaction-trigger-without-output-reservation）：
        不再从有效上下文窗口里整块扣除 ``max_output_tokens``（思考模型 64K–256K
        的输出帽此前把 35%–50% 的可用窗口白白扣掉，触发过早压缩与缓存坍缩）。
        请求侧改由 ``llm.output_cap.fit_output_cap`` 按实时剩余空间拟合
        ``max_tokens``；此处仍保留非法模型配置（``max_output >= context_window``
        或扣完安全缓冲后 <= 0）的 fail-loud 守卫。
        """
        max_output = int(getattr(provider, "max_output_tokens", 0) or 0)
        if getattr(provider, "supports_thinking", False):
            max_output = max(max_output, OUTPUT_TOKEN_GLOBAL_CAP)
        else:
            max_output = min(max_output, OUTPUT_TOKEN_GLOBAL_CAP)

        from hiveweave.conversation import resolve_effective_context_window

        raw_window = int(getattr(provider, "context_window", 0) or 0)
        model_name = getattr(provider, "model_name", None)
        context_window = resolve_effective_context_window(
            raw_window, model_id=model_name
        )
        if context_window <= 0 or max_output >= context_window:
            raise ValueError(
                f"非法模型配置：context_window={context_window:,}, "
                f"max_output={max_output:,}（输出预算吃掉整个窗口或窗口非正），"
                "请修复模型配置的 max_output_tokens / context_window。"
            )
        input_budget = context_window - SAFETY_BUFFER_TOKENS
        if input_budget <= 0:
            raise ValueError(
                f"非法模型配置：context_window={context_window:,} - "
                f"safety_buffer={SAFETY_BUFFER_TOKENS:,} "
                f"= {input_budget}（输入预算 <= 0）。"
                "请修复模型配置的 context_window。"
            )
        # 合法小窗口模型的兜底：input_budget > 0 但小于 8192 时，
        # 保证输入至少有 8192 可用（此时 max_output 会被 fit_output_cap 压低）。
        usable = max(input_budget, 8_192)
        # Overflow compact (prune/strip) and hard trim share this 95% ceiling.
        trim_at = max(int(usable * CONTEXT_TRIM_TRIGGER_RATIO), 8_192)
        return usable, trim_at

    def _compact_overflow_messages(self, messages: list[dict]) -> list[dict]:
        """One-shot prefix rewrite at overflow (DSH compaction, not every round).

        Large tool bodies should already be spilled at write time; this is the
        last-resort replace when the window is actually full.
        """
        from hiveweave.services.vision import strip_images_from_messages

        compacted = self._prune_old_tool_outputs(messages)
        return strip_images_from_messages(compacted)

    def _hard_trim_tail(
        self,
        messages: list[dict],
        trim_at: int,
    ) -> list[dict]:
        """Drop oldest non-system turns until ``trim_at``. Keeps tool pairs intact."""
        # 只钉住开头连续的 system（identity / compacted_prefix）。
        # TEST18 根因：旧逻辑 head=messages[:2] 在无 compacted 时把历史首条
        # assistant(tool_calls) 钉进 head，随后从 tail 裁掉其 tool 回执 →
        # 网关 400「tool_calls must be followed by tool messages」。
        if len(messages) <= 4:
            return self._drop_orphan_tool_artifacts(messages)

        head_end = self._leading_system_count(messages)
        if head_end < len(messages):
            pinned = str(messages[head_end].get("content") or "")
            if WORKING_SET_CHECKPOINT_MARKER in pinned:
                head_end += 1
        # 无 leading system 时仍要能裁；head 可为空。
        head = messages[:head_end]
        tail = messages[head_end:]

        # 从 tail 前端逐步裁剪直到 token 数回到阈值以下
        dropped = False
        while len(tail) > 2 and estimate_tokens_for_messages(head + tail) > trim_at:
            # R3: 保持 tool_calls + tool_result 对的完整性，避免产生孤儿 tool_result
            # （没有对应 tool_calls 的 tool_result 会导致 API 400 错误）。
            # 原实现只检查相邻 2 条，多 tool_result 批次会留下孤儿。
            first = tail[0]
            drop = 1
            tcs = first.get("tool_calls")
            if isinstance(tcs, list) and tcs:
                # assistant(tool_calls) — 连同其后所有同批 tool_result 一起裁剪
                drop = 1
                while drop < len(tail) and (
                    "tool_call_id" in tail[drop] or tail[drop].get("role") == "tool"
                ):
                    drop += 1
            elif first.get("tool_call_id") or first.get("role") == "tool":
                # 孤儿 tool_result（其 tool_calls 已被裁剪）— 裁剪它及后续同批 tool_result
                drop = 0
                while drop < len(tail) and (
                    "tool_call_id" in tail[drop] or tail[drop].get("role") == "tool"
                ):
                    drop += 1
            if drop <= 0:
                drop = 1
            tail = tail[drop:]
            dropped = True

        if dropped:
            self._mark_context_rewrite()
        return self._drop_orphan_tool_artifacts(head + tail)

    def _trim_context_if_needed(
        self,
        messages: list[dict],
        provider: ProviderConfig,
    ) -> list[dict]:
        """Keep the in-loop prefix append-only unless the window overflows.

        DSH KV-cache: ordinary history growth is append-only. A surface
        replacement (placeholder prune, stripping old screenshots) invalidates
        reuse from the first rewritten token. HiveWeave used to prune/strip
        every tool-loop round, which pinned DeepSeek hits at ~50% (identity +
        tool schemas only). Spill large results at write time; rewrite here
        only at a declared compaction point (over ``trim_at``).
        """
        messages = self._drop_orphan_tool_artifacts(messages)
        usable, trim_at = self._input_trim_at(provider)
        total = estimate_tokens_for_messages(messages)
        if total <= trim_at:
            return messages

        # 硬裁目标 = 滞回保留线（0.85），不是触发线（0.95）：裁完留出
        # 10% 带，避免持续贴近上限时连续轮次「涨一点→裁一点」改写尾部。
        retain_at = max(int(usable * CONTEXT_TRIM_RETAIN_RATIO), 8_192)
        log.info(
            "context_overflow_compact",
            total=total,
            usable=usable,
            trim_at=trim_at,
            retain_at=retain_at,
            ratio=CONTEXT_TRIM_TRIGGER_RATIO,
        )
        compacted = self._compact_overflow_messages(messages)
        compacted_total = estimate_tokens_for_messages(compacted)
        if compacted_total <= trim_at:
            return self._drop_orphan_tool_artifacts(compacted)

        trimmed = self._hard_trim_tail(compacted, retain_at)
        log.info(
            "context_trimmed",
            original=len(messages),
            trimmed=len(trimmed),
            tokens=estimate_tokens_for_messages(trimmed),
        )
        return trimmed

    @staticmethod
    def _working_set_min_head(retain_at: int) -> int:
        """头太小就没必要摘要 —— 摘要本身也会占 token（P0-4）。"""
        return max(WORKING_SET_MIN_HEAD_FLOOR,
                   int(retain_at * WORKING_SET_MIN_HEAD_RATIO))

    def _working_set_budgets(self, provider: ProviderConfig) -> tuple[int, int, int]:
        """Return ``(usable, pressure_at, retain_at)`` for in-loop DSH pressure.

        P0-1（DSH a7d7b38af）：``pressure_at = min(floor(W * 0.90), W - 32_768)``
        （不再扣除 ``max_output``），且钳制在 ``[8_192, trim_at]`` 以保证压线永不
        晚于 0.95 溢出安全网。
        """
        from hiveweave.conversation import resolve_effective_context_window

        usable, trim_at = self._input_trim_at(provider)
        raw_window = int(getattr(provider, "context_window", 0) or 0)
        eff_window = resolve_effective_context_window(
            raw_window, model_id=getattr(provider, "model_name", None)
        )
        dsh_pressure = min(
            int(eff_window * WORKING_SET_PRESSURE_RATIO),
            max(eff_window - PRESSURE_HEADROOM_TOKENS, 8_192),
        )
        pressure_at = min(max(dsh_pressure, 8_192), trim_at)
        retain_at = max(int(usable * WORKING_SET_RETAIN_RATIO), 2_048)
        if retain_at >= pressure_at:
            retain_at = max(pressure_at // 5, 1_024)
        return usable, pressure_at, retain_at

    def _split_working_set_tail(
        self,
        messages: list[dict],
        retain_tokens: int,
    ) -> tuple[list[dict], list[dict], list[dict]] | None:
        """Split into (leading system, compactable head, retained tail).

        Tail is accumulated from the newest message until ``retain_tokens``.
        Tool-call/result pairs are not split. ``None`` if there is no head
        worth summarizing.
        """
        head_end = self._leading_system_count(messages)
        prefix = messages[:head_end]
        rest = messages[head_end:]
        if len(rest) < 2:
            return None

        accumulated = 0
        keep_from = len(rest)
        for i in range(len(rest) - 1, -1, -1):
            accumulated += estimate_tokens_for_messages([rest[i]])
            keep_from = i
            if accumulated >= retain_tokens:
                break

        while keep_from > 0:
            m = rest[keep_from]
            if m.get("role") == "tool" or m.get("tool_call_id"):
                keep_from -= 1
                continue
            break

        if keep_from <= 0:
            return None
        compactable = rest[:keep_from]
        tail = rest[keep_from:]
        if not compactable or not tail:
            return None
        return prefix, compactable, tail

    @staticmethod
    def _format_working_set_transcript(
        messages: list[dict], *, middle_cut: bool = False
    ) -> str:
        """Compact transcript for the step-boundary summarizer (not Compaction.compact)."""
        from hiveweave.conversation.compaction import middle_cut_text

        parts: list[str] = []
        budget = 80_000
        used = 0
        for m in messages:
            role = m.get("role", "unknown")
            content = m.get("content")
            text = content if isinstance(content, str) else ("" if content is None else str(content))
            tcs = m.get("tool_calls")
            tool_info = ""
            if isinstance(tcs, list) and tcs:
                names = []
                for tc in tcs:
                    if not isinstance(tc, dict):
                        continue
                    fn = tc.get("function") or {}
                    names.append(str(fn.get("name") or "unknown"))
                if names:
                    tool_info = " tools=" + ",".join(names)
            if middle_cut:
                text = middle_cut_text(text)
            elif len(text) > 4096:
                text = text[:4096] + "\n…" + text[-1024:]
            chunk = f"[{role}{tool_info}]: {text}"
            if used + len(chunk) > budget:
                parts.append("[transcript truncated]")
                break
            parts.append(chunk)
            used += len(chunk)
        return "\n\n".join(parts)

    def _working_set_checkpoint_message(self, summary: str) -> dict:
        body = (summary or "").strip()
        return {
            "role": "user",
            "content": (
                f"{WORKING_SET_CHECKPOINT_MARKER}\n"
                "Earlier tool-loop steps were summarized to keep the working "
                "set under the pressure line. Continue from this checkpoint.\n\n"
                f"{body}"
            ),
        }

    async def _summarize_working_set_head(
        self,
        provider: ProviderConfig,
        transcript: str,
        session_id: str | None = None,
        agent_id: str | None = None,
        tools: list[dict] | None = None,
        prefix_messages: list[dict] | None = None,
    ) -> str | None:
        """One-shot non-tool LLM call. Empty/error → None (caller hard-trims).

        ``agent_id``（批 D 第 2 步任务 5）：记账归属 —— 传入时本次调用
        进 llm_usage（request_type="compaction_working_set"，含实测耗时）；
        缺省维持旧行为（不记账）。由 ``_pressure_compact_if_needed`` 从
        tool_loop 透传。

        ``tools``（批 10 / I5，2026-09-27）：旁路请求**不再丢工具表** ——
        照抄 ``conversation/compaction.py`` P1-2 的同构形态（真实 tools 进
        ``build_body``），与主链路同源 ⇒ 不换缓存域。模型真回了 tool_call
        时只读 ``message.content`` ⇒ 空 → 返回 None → 调用方硬裁兜底，
        路径本来就有，无新增风险。

        ``prefix_messages``（批23 P1-9，2026-10-03）：工作集摘要请求**携带
        已暖主前缀** —— 照抄同文件 P1-2 的形态
        ``messages=[*prefix_messages, {"role": "user", "content": prompt}]``
        （qoder 处方：命中缓存读 1/10 价 + 保持前缀热）。I5 时期「有意不带
        主前缀」的裁决就此被批23 推翻：transcript 是长上下文的截断重写
        （实测 compaction_working_set 命中仅 33-43%），带主前缀后命中段
        走 cache_read。前缀由 ``_warm_main_prefix_for_working_set`` 判定：
        冷 run / 开关关 / 前缀被改写 ⇒ None ⇒ 请求与旧行为**逐字节一致**
        （transcript 单消息）。摘要指令与 transcript 内容不变 ⇒ 摘要输出
        语义不变（与 compaction.py P1-2「前缀 + 摘要 prompt」同构先例一致）。
        """
        prompt = (
            "Summarize the following in-progress agent tool-loop history.\n"
            "Keep: goal, constraints, files touched, commands run, errors, "
            "decisions, and the next concrete step.\n"
            "Do not mention that this is a summary. Use short bullets.\n\n"
            f"{transcript}"
        )
        # 批23 P1-9：前缀可选——None 时与旧行为逐字节一致（单 user 消息）。
        # ⚠ 前缀必须与主请求**逐字相同**才有意义（compaction.py P1-2 同款
        # 纪律）：不在此做任何改写/裁剪，messages 原样透传。
        summary_messages = [
            *(prefix_messages or []),
            {"role": "user", "content": prompt},
        ]
        url = provider.build_url()
        headers = provider.build_headers(session_id=session_id)
        from hiveweave.llm.provider import build_body_compat

        body = build_body_compat(
            provider,
            messages=summary_messages,
            stream=False,
            temperature=0.3,
            # max_tokens 不传 ⇒ build_body 缺省走 self.max_output_tokens
            # （与主压缩同源；pi 6fcb48670 / opencode #57564：reasoning 与
            # 输出共享帽时，固定 8192 帽会把摘要顶死）。
            # 批 10 / I5（2026-09-27）：`tools=None` ⇒ 请求级工具表与主链路
            # 不同 ⇒ 缓存域切换（报告 I5：turn_summary 13 条命中率 7.4%）。
            # 本请求与主链路同 session（build_headers 已对齐），补上同源
            # tools 后不再平白换域。
            tools=tools,
            prompt_cache_key=session_id,
        )
        from hiveweave.conversation.compaction import COMPACTION_TIMEOUT_S

        client = provider.build_client()
        try:
            _t0 = time.monotonic()
            resp = await asyncio.wait_for(
                client.post(
                    url,
                    headers=headers,
                    content=json.dumps(body, ensure_ascii=False).encode("utf-8"),
                ),
                timeout=COMPACTION_TIMEOUT_S,
            )
            _elapsed_ms = int((time.monotonic() - _t0) * 1000)
            if resp.status_code != 200:
                log.warning(
                    "working_set_summary_http",
                    status=resp.status_code,
                )
                if resp.status_code in (400, 413):
                    from hiveweave.conversation.compaction import (
                        SummaryTooLargeError,
                        is_context_overflow_error,
                    )

                    resp_text = str(getattr(resp, "text", "") or "")
                    if not resp_text:
                        try:
                            resp_text = json.dumps(resp.json(), ensure_ascii=False)
                        except Exception:
                            resp_text = ""
                    if is_context_overflow_error(resp.status_code, resp_text):
                        raise SummaryTooLargeError(
                            f"working_set summary HTTP {resp.status_code} overflow: "
                            f"{resp_text[:200]}"
                        )
                return None
            data = resp.json()
            # 批 D 第 2 步任务 5：旁路调用记账（token + 实测耗时）。
            await _record_bypass_usage(
                agent_id, provider, data, _elapsed_ms,
                "compaction_working_set",
            )
            choices = data.get("choices") or []
            if not choices:
                return None
            content = choices[0].get("message", {}).get("content")
            if isinstance(content, str) and content.strip():
                return content.strip()
            return None
        except Exception as e:
            from hiveweave.conversation.compaction import SummaryTooLargeError

            if isinstance(e, SummaryTooLargeError):
                raise
            log.warning("working_set_summary_error", error=str(e))
            return None
        finally:
            await client.aclose()

    def _warm_main_prefix_for_working_set(
        self,
        agent_id: str | None,
        provider: ProviderConfig,
        messages: list[dict],
    ) -> list[dict] | None:
        """批23 P1-9：working_set 摘要请求的**已暖主前缀判定**（委托门）。

        批25 修复3（2026-10-05）起判定体抽为模块级
        :func:`warm_main_prefix_gate` 单源 —— compaction_conversation /
        compaction_memory 两通道（``conversation/compaction.py``）复用
        **同一个**五重暖门。本方法保留为 working_set 调用点（含测试）的
        兼容入口，行为逐字节不变。
        """
        return warm_main_prefix_gate(agent_id, provider, messages)

    async def _pressure_compact_if_needed(
        self,
        messages: list[dict],
        provider: ProviderConfig,
        *,
        summarize: Callable[[str], Awaitable[str | None]] | None = None,
        session_id: str | None = None,
        agent_id: str | None = None,
        tools: list[dict] | None = None,
        force: bool = False,
    ) -> list[dict]:
        """DSH-style step-boundary compact: direct warm-prefix LLM summary.

        P0-1（2026-12-27，对齐 DSH 6d2cfd347 #10944）：
        - **压力线不再做 tool-result pruning**：在压力线改写旧工具正文会立即
          打碎 KV 前缀缓存，且剪完常常仍需摘要。tool-result pruning 现仅保留在
          真正溢出安全网（``_trim_context_if_needed``，0.95 线）兜底。
        - 压力线直接在**未改写的原始 ``messages``** 上分割旧头 + 携带原样暖前缀
          做 LLM 摘要，使摘要请求复用高命中 KV 缓存。
        - ``force=True``（用于 P0-1 被压低的 output cap 撞 length 后的强制压缩
          重发）：无视压线门槛、单 run 改写短路与压线熔断暂停，强制尝试释放空间。

        P0-2（对齐 DSH 8005b57bf / accb6ea7a）：
        - 压线失败熔断器（``_pressure_breaker``）按 ``(agent_id, model_key)`` 记账，
          连败 2 次或体积超限 1 次即暂停压线检查（不打断 0.95 安全网）；
        - 直连摘要前做输出空间预检 + 两阶段体积退避（中截工具输出 → 成对丢弃
          最旧节点并保留开头 checkpoint）。
        """
        from hiveweave.conversation.compaction import (
            MAX_SUMMARY_OMISSIONS,
            MIN_SUMMARY_OUTPUT_TOKENS,
            SummaryTooLargeError,
            omit_oldest_summary_messages,
        )
        from hiveweave.conversation.token_utils import (
            resolve_effective_context_window,
        )

        messages = self._drop_orphan_tool_artifacts(messages)
        _usable, pressure_at, retain_at = self._working_set_budgets(provider)
        total = estimate_tokens_for_messages(messages)
        if not force and total < pressure_at:
            return messages

        # ⭐ P1-1①（2026-09-21）：**本 run 已改写即短路**（force 除外）。
        if not force and self._context_rewrote:
            return messages

        model_key = str(getattr(provider, "model_name", "") or "")
        # P0-2：压线失败熔断暂停中（force 除外）⇒ 保持 append-only，把保护交给 0.95 安全网。
        if not force and _pressure_breaker.is_paused(agent_id, model_key):
            log.debug(
                "working_set_pressure_skipped_breaker_paused",
                agent_id=agent_id,
                model=model_key,
                total=total,
                pressure_at=pressure_at,
            )
            return messages

        log.info(
            "working_set_pressure",
            total=total,
            pressure_at=pressure_at,
            retain_at=retain_at,
            force=force,
        )
        # P0-1（DSH 6d2cfd347）：压力线跳过 tool-result pruning，直接在未改写
        # 原文上分割 + 暖前缀摘要，保护前缀缓存。
        split = self._split_working_set_tail(messages, retain_at)
        # ⭐ P0-4（TEST_DSH_94 轮）：先判「有没有头可留」，再决定要不要花钱。
        head_tokens = tail_tokens = 0
        if split is not None:
            _p, _head, _tail = split
            head_tokens = estimate_tokens_for_messages(_head)
            tail_tokens = estimate_tokens_for_messages(_tail)
            _min_head = self._working_set_min_head(retain_at)
            if not force and (tail_tokens >= pressure_at or head_tokens < _min_head):
                log.info(
                    "working_set_summary_skipped",
                    head_tokens=head_tokens, tail_tokens=tail_tokens,
                    retain_at=retain_at, min_head=_min_head,
                    reason=("tail_fills_budget" if tail_tokens >= pressure_at
                            else "head_too_small"),
                )
                split = None

        summary_text: str | None = None
        size_failure = False
        if split is not None:
            prefix, compactable, tail = split
            if summarize is not None:
                transcript = self._format_working_set_transcript(compactable)
                try:
                    summary_text = await summarize(transcript)
                except SummaryTooLargeError:
                    size_failure = True
                    summary_text = None
                except Exception as e:
                    log.warning("working_set_summarize_failed", error=str(e))
                    summary_text = None
            else:
                # 批23 P1-9 + P0-2：直连路径携带暖前缀 + 体积预检与两阶段退避
                warm_prefix = self._warm_main_prefix_for_working_set(
                    agent_id, provider, messages
                )
                raw_ctx = int(getattr(provider, "context_window", 0) or 0)
                eff_ctx = (
                    resolve_effective_context_window(
                        raw_ctx, model_id=model_key or None
                    )
                    if raw_ctx > 0
                    else 0
                )
                req_max_out = effective_requested_max_output(provider) or 8_192
                candidate_head = list(compactable)
                middle_cut_used = False
                omissions_used = 0
                total_omitted = 0
                explicit_budget: int | None = None

                while True:
                    transcript = self._format_working_set_transcript(
                        candidate_head, middle_cut=middle_cut_used
                    )
                    prefix_toks = estimate_tokens_for_messages(warm_prefix or [])
                    est_in = prefix_toks + estimate_tokens(transcript) + 128
                    too_large = False
                    if eff_ctx > 0:
                        avail_out = min(
                            req_max_out,
                            available_output_room(eff_ctx, est_in),
                        )
                        if avail_out < MIN_SUMMARY_OUTPUT_TOKENS:
                            too_large = True
                    if explicit_budget is not None and est_in > explicit_budget:
                        too_large = True

                    if too_large:
                        # 带暖前缀超窗时先放弃暖前缀（暖前缀本身占满大半窗口）
                        if warm_prefix is not None:
                            warm_prefix = None
                            continue
                        if not middle_cut_used:
                            middle_cut_used = True
                            shrunk_t = self._format_working_set_transcript(
                                candidate_head, middle_cut=True
                            )
                            if estimate_tokens(shrunk_t) < estimate_tokens(transcript):
                                continue
                        if omissions_used >= MAX_SUMMARY_OMISSIONS:
                            size_failure = True
                            summary_text = None
                            log.warning(
                                "working_set_summary_too_large_exhausted",
                                est_in=est_in,
                                eff_ctx=eff_ctx,
                                omitted=total_omitted,
                            )
                            break
                        shrunk_head, dropped = omit_oldest_summary_messages(
                            candidate_head
                        )
                        if dropped <= 0:
                            size_failure = True
                            summary_text = None
                            break
                        candidate_head = shrunk_head
                        omissions_used += 1
                        total_omitted += dropped
                        continue

                    try:
                        summary_text = await self._summarize_working_set_head(
                            provider,
                            transcript,
                            session_id=session_id,
                            agent_id=agent_id,
                            tools=tools,
                            prefix_messages=warm_prefix,
                        )
                        break
                    except SummaryTooLargeError:
                        next_cap = max(1_024, est_in // 2)
                        explicit_budget = (
                            min(explicit_budget, next_cap)
                            if explicit_budget is not None
                            else next_cap
                        )
                        if warm_prefix is not None:
                            warm_prefix = None
                            continue
                        if not middle_cut_used:
                            middle_cut_used = True
                            continue
                        if omissions_used >= MAX_SUMMARY_OMISSIONS:
                            size_failure = True
                            summary_text = None
                            break
                        shrunk_head, dropped = omit_oldest_summary_messages(
                            candidate_head
                        )
                        if dropped <= 0:
                            size_failure = True
                            summary_text = None
                            break
                        candidate_head = shrunk_head
                        omissions_used += 1
                        total_omitted += dropped
                        continue
                    except Exception as e:
                        log.warning("working_set_summarize_failed", error=str(e))
                        summary_text = None
                        break

            if summary_text and summary_text.strip():
                rebuilt = [
                    *prefix,
                    self._working_set_checkpoint_message(summary_text),
                    *tail,
                ]
                rebuilt = self._drop_orphan_tool_artifacts(rebuilt)
                after = estimate_tokens_for_messages(rebuilt)
                log.info(
                    "working_set_summarized",
                    before=total,
                    after=after,
                    compactable=len(compactable),
                    tail=len(tail),
                )
                # P0-4：采用判据是「比压缩前更小」，不是「低于保留线」。
                if after < total:
                    _pressure_breaker.record_success(agent_id, model_key)
                    self._mark_context_rewrite()
                    if after > retain_at:
                        return self._hard_trim_tail(rebuilt, retain_at)
                    return rebuilt
                log.info(
                    "working_set_summary_discarded",
                    before=total, after=after,
                    head_tokens=head_tokens, tail_tokens=tail_tokens,
                    reason="not_smaller_than_before",
                )
                _pressure_breaker.record_failure(
                    agent_id, model_key, size_failure=False
                )
            else:
                _pressure_breaker.record_failure(
                    agent_id, model_key, size_failure=size_failure
                )

        trimmed = self._hard_trim_tail(messages, retain_at)
        log.info(
            "working_set_hard_trim",
            before=total,
            after=estimate_tokens_for_messages(trimmed),
            retain_at=retain_at,
            had_summary=bool(summary_text),
        )
        return trimmed

    @staticmethod
    def _leading_system_count(messages: list[dict]) -> int:
        """Count consecutive role=system messages at the front."""
        n = 0
        while n < len(messages) and messages[n].get("role") == "system":
            n += 1
        return n

    @staticmethod
    def _drop_orphan_tool_artifacts(messages: list[dict]) -> list[dict]:
        """Drop broken tool pairs left after hard trim.

        Keeps assistant(tool_calls) only when every tool_call_id has a following
        tool result in the immediate tool batch; drops orphan tool results.
        """
        out: list[dict] = []
        i = 0
        n = len(messages)
        while i < n:
            m = messages[i]
            tcs = m.get("tool_calls")
            if m.get("role") == "assistant" and isinstance(tcs, list) and tcs:
                needed = {
                    tc.get("id")
                    for tc in tcs
                    if isinstance(tc, dict) and tc.get("id")
                }
                j = i + 1
                found: set[str] = set()
                while j < n and (
                    messages[j].get("role") == "tool"
                    or messages[j].get("tool_call_id")
                ):
                    tid = messages[j].get("tool_call_id")
                    if tid:
                        found.add(tid)
                    j += 1
                if needed and needed <= found:
                    out.extend(messages[i:j])
                # else: skip broken assistant + any partial tools
                i = j
                continue
            if m.get("role") == "tool" or m.get("tool_call_id"):
                # Orphan tool result (no kept assistant ahead)
                i += 1
                continue
            out.append(m)
            i += 1
        if len(out) == n and all(out[k] is messages[k] for k in range(n)):
            return messages
        return out

    # ── 中轮提醒 ────────────────────────────────────────────

    def _maybe_inject_mid_round_reminder(
        self,
        messages: list[dict],
        round_num: int,
        rounds_cap: int | None = None,
    ) -> list[dict]:
        """80% 轮次时注入「开始收尾」系统提示。"""
        cap = rounds_cap if rounds_cap else self.max_tool_rounds
        reminder_round = max(int(cap * MID_ROUND_REMINDER_RATIO), 1)
        if round_num == reminder_round and round_num < cap:
            rounds_left = cap - round_num
            log.info("inject_mid_round_reminder",
                     round=round_num, rounds_left=rounds_left)
            messages = messages + [{
                "role": "system",
                "content": (
                    f"⚠️ You have {rounds_left} tool calls remaining. "
                    "Start wrapping up: finish critical actions now and prepare a summary."
                ),
            }]
        return messages

    # ── 最大轮次总结 ────────────────────────────────────────

    # 总结请求失败时的如实 fallback（不冒充"达到轮数上限"）。
    # 未知 reason 兜底显示原文（与 prompt 分支的 else 风格一致）。
    _SUMMARY_FALLBACK_BY_REASON: ClassVar[dict[str, str]] = {
        "max_rounds": "limit reached",
        "stall_break": "stalled",
        "no_text": "no text output",
    }

    # stall_break 的归因细分（DSH_33）：工具失败不得笼统报 "stalled" ——
    # 那会让模型把工具层故障读成自己空转。键对齐 doom_loop.STALL_REASON_*。
    _SUMMARY_FALLBACK_BY_STALL_REASON: ClassVar[dict[str, str]] = {
        "tool_failed": "consecutive tool-call failures (not model idling)",
        "runner_failed": "tool runner failure (not model idling)",
        "blocked": "calls refused by platform guards (not model idling)",
        "readonly": "stalled on repeated readonly polling (identical args)",
        "no_progress": "stalled",
    }

    def _summary_fallback(
        self, reason: str, stall_reason: str | None = None
    ) -> str:
        if reason == "stall_break" and stall_reason:
            label = self._SUMMARY_FALLBACK_BY_STALL_REASON.get(
                stall_reason, self._SUMMARY_FALLBACK_BY_REASON[reason]
            )
        else:
            label = self._SUMMARY_FALLBACK_BY_REASON.get(reason, reason)
        return (
            f"⚠️ Turn ended early: tool-loop {label}. "
            "Some tasks may be incomplete."
        )

    async def _make_max_rounds_summary(
        self,
        agent_id: str,
        provider: ProviderConfig,
        messages: list[dict],
        on_delta: DeltaCallback | None,
        reason: str = "max_rounds",
        budget_deadline: float | None = None,
        stall_reason: str | None = None,
        tools: list[dict] | None = None,
    ) -> str:
        """回合强制收尾的总结调用（真实原因由 ``reason`` 说明）。

        三种场景共用：max_rounds（达到工具轮数上限）/ stall_break（tool
        loop 停滞，只调只读工具无进展）/ no_text（连续只调工具不说话）。
        fallback 文案必须如实反映 ``reason`` —— 不要冒充"达到轮数上限"。

        ``stall_reason``（reason="stall_break" 时）进一步细分归因，取值见
        ``doom_loop.STALL_REASON_*``：工具执行失败的轮次不得报成模型空转
        （DSH_33 实测 90.4% 的 stall 属此类误报）。

        ``budget_deadline``（monotonic 刻度）是 turn 硬预算截止：总结也是
        LLM 调用（非流式 read=95s），无帽可在 t≈560s 触发时冲过 HARD 直至
        agent SAFETY_TIMEOUT 强杀（2026-08-08 审计发现——三道预算闸口的
        结构保证会被这条收尾路径打穿）。剩余不足时跳过总结走 fallback；
        允许时等待时长也钳在预算内。

        ``tools``（批 10 / I5，2026-09-27）：旁路收尾总结**不再丢工具表**
        —— messages 本就带完整主链路前缀，唯独 `tools=None` 让请求级工具
        表与主链路不同 ⇒ 第一个不同 token 提前到 tools 段 ⇒ 整段前缀缓存
        失效（实测 request_type="turn_summary" 13 条命中率仅 7.4%，多条与
        上一请求仅隔 10–31s，远在缓存窗口内 ⇒ 不是过期，是换域）。
        「禁用工具」语义改走**对话内撤工具**形态（上游 pi
        `packages/ai/src/api/anthropic-messages.ts:1126-1127`「tools stay
        declared and are withdrawn by tool_removal; the request-level list
        therefore only grows」在本仓 OpenAI 兼容 wire 上的适配：无
        tool_removal 块类型 ⇒ 请求级 tools 保真，撤工具由 summary prompt
        的「Respond with text ONLY / Do NOT attempt any tool calls」在对话
        内完成）。响应只读 ``message.content`` ⇒ 模型真回 tool_call 时
        content 为空 → 落既有 fallback 文案，无新增风险。缺省 None 保持
        旧调用方行为。
        """
        if budget_deadline is not None:
            remain_s = budget_deadline - time.monotonic()
            if remain_s < SUMMARY_MIN_BUDGET_S:
                log.warning(
                    "summary_skipped_budget",
                    agent_id=agent_id,
                    reason=reason,
                    remain_s=round(remain_s, 1),
                )
                return self._summary_fallback(reason, stall_reason)
        if reason == "max_rounds":
            summary_prompt = (
                "CRITICAL — MAXIMUM TOOL ROUNDS REACHED\n\n"
                "You have reached the maximum number of tool calls for this turn. "
                "Tools are now disabled.\n\n"
                "You MUST respond with a text summary. Include:\n"
                "1. What you have accomplished so far\n"
                "2. What tasks remain incomplete\n"
                "3. Recommended next steps\n\n"
                "Respond with text ONLY. Do NOT attempt any tool calls."
            )
        elif reason == "stall_break":
            if stall_reason in ("tool_failed", "runner_failed"):
                summary_prompt = (
                    "CRITICAL — CONSECUTIVE TOOL-CALL FAILURES\n\n"
                    "Your last several tool calls failed at the tool layer "
                    "(the tools returned execution failures) — this is not "
                    "you idling. Tools are now disabled.\n\n"
                    "You MUST respond with a text summary. Include:\n"
                    "1. What you have accomplished so far\n"
                    "2. Which tool calls failed and the actual error they "
                    "returned (wrong tool name / wrong arguments / unmet "
                    "precondition?)\n"
                    "3. Recommended next steps — a different approach or "
                    "tool, not a retry of the same failing call\n\n"
                    "Respond with text ONLY. Do NOT attempt any tool calls."
                )
            elif stall_reason == "blocked":
                summary_prompt = (
                    "CRITICAL — CALLS REFUSED BY PLATFORM GUARDS\n\n"
                    "Your last several tool calls were refused by platform "
                    "guards (permission / sandbox / security rules) — not "
                    "model errors. Tools are now disabled.\n\n"
                    "You MUST respond with a text summary. Include:\n"
                    "1. What you have accomplished so far\n"
                    "2. Which permission or guard is blocking you\n"
                    "3. Recommended next steps (change approach, or request "
                    "the missing permission from your superior)\n\n"
                    "Respond with text ONLY. Do NOT attempt any tool calls."
                )
            else:
                summary_prompt = (
                    "CRITICAL — TOOL LOOP STALLED\n\n"
                    "Your last several tool calls made no progress (only "
                    "readonly / failed / duplicate calls). Tools are now "
                    "disabled.\n\n"
                    "You MUST respond with a text summary. Include:\n"
                    "1. What you have accomplished so far\n"
                    "2. What is blocking progress\n"
                    "3. Recommended next steps\n\n"
                    "Respond with text ONLY. Do NOT attempt any tool calls."
                )
        else:  # no_text
            summary_prompt = (
                "CRITICAL — NO TEXT OUTPUT\n\n"
                "You have called tools repeatedly without producing any text. "
                "Tools are now disabled.\n\n"
                "You MUST respond with a text summary. Include:\n"
                "1. What you have accomplished so far\n"
                "2. What tasks remain incomplete\n"
                "3. Recommended next steps\n\n"
                "Respond with text ONLY. Do NOT attempt any tool calls."
            )
        summary_messages = messages + [{"role": "user", "content": summary_prompt}]

        url = provider.build_url()
        headers = provider.build_headers(session_id=agent_id)
        body = provider.build_body(
            messages=summary_messages,
            stream=False,
            temperature=0.3,
            # 批 10 / I5（2026-09-27）：保主链路同源工具表，不换缓存域。
            # 「禁用工具」由 summary prompt 在对话内撤（见 docstring）。
            tools=tools,
        )

        client = provider.build_client()
        try:
            _t0 = time.monotonic()
            post_coro = client.post(
                url, headers=headers,
                content=json.dumps(body, ensure_ascii=False).encode("utf-8"),
            )
            if budget_deadline is not None:
                # 等待时长钳在预算内（留 5s 记账/返回），超时走 fallback —
                # 不让收尾路径成为预算结构保证的漏洞。
                wait_s = max(5.0, budget_deadline - time.monotonic() - 5.0)
                resp = await asyncio.wait_for(post_coro, timeout=wait_s)
            else:
                resp = await post_coro
            _elapsed_ms = int((time.monotonic() - _t0) * 1000)
            if resp.status_code == 200:
                data = resp.json()
                # 批 D 第 2 步任务 5：收尾总结也是 LLM 调用 —— 旁路此前
                # 整条不进 llm_usage（审计 §6 第 2 步④），此处接账
                # （request_type="turn_summary"，含实测耗时）。
                await _record_bypass_usage(
                    agent_id, provider, data, _elapsed_ms, "turn_summary",
                )
                choices = data.get("choices") or []
                if choices:
                    content = choices[0].get("message", {}).get("content")
                    if content:
                        await self._fire_delta(on_delta, {
                            "type": "text_delta",
                            "content": content,
                            "delta_id": "summary",
                        })
                        return content
            log.warning("summary_request_failed", status=resp.status_code, reason=reason)
            return self._summary_fallback(reason, stall_reason)
        except Exception as e:
            log.warning("summary_request_error", error=str(e), reason=reason)
            return self._summary_fallback(reason, stall_reason)
        finally:
            await client.aclose()
