"""Tool-loop orchestration mixin."""
from __future__ import annotations

import asyncio
import json
import time
from typing import TYPE_CHECKING, Any, Awaitable, Callable

import structlog

from hiveweave.llm.provider import ProviderConfig

from .constants import (
    ABORTED_STOP_REASON,
    ACTIVITY_EXTEND_S,
    BUDGET_PACING_HINT_S,
    DEFAULT_PLACEHOLDER,
    FORCE_COMMIT_GRACE_ROUNDS,
    FORCE_COMMIT_GRACE_WALL_S,
    FORCE_COMMIT_ROUNDS,
    FORCE_COMMIT_WALL_PCT,
    HARD_TOTAL_TIMEOUT_S,
    LENGTH_RECOVERY_KEEP_CHARS,
    MAX_TOOLS_PER_ROUND,
    MIN_ROUND_BUDGET_S,
    MIN_TOOL_BUDGET_S,
    NO_TEXT_HINT_MAX,
    NO_TEXT_ROUNDS_THRESHOLD,
    OUTPUT_LENGTH_TRUNCATED_CODE,
    OUTPUT_TRUNCATED_HINT,
    PAUSE_TURN_REASON,
    TOOL_BUDGET_GRACE_S,
    TOOL_LOOP_READONLY_STALL_LIMIT,
    TOOL_LOOP_STALL_LIMIT,
    TOTAL_TIMEOUT_S,
    TRUNCATED_TOOL_CALL_ROUNDS_LIMIT,
    TURN_BUDGET_EXHAUSTED_ERROR_CODE,
    TURN_STREAM_CUT_GRACE_S,
    WALL_APPROACH_PCT,
    can_finalize_tools,
)
from .doom_loop import (
    BLOCKED_STALL_LIMIT,
    GATE_REJECT_STALL_LIMIT,
    STALL_REASON_BLOCKED,
    STALL_REASON_GATE_REJECT,
    STALL_REASON_NO_PROGRESS,
    STALL_REASON_READONLY,
    STALL_REASON_RUNNER_FAILED,
    STALL_REASON_TOOL_FAILED,
    TOOL_FAIL_STALL_LIMIT,
    classify_stall_round,
    doom_loop_limit,
    fail_signature_for_round,
    readonly_fingerprint,
)
# F8：advisory 重复提醒（3/5/8，never block，per-agent 计数）
from .advisory import advisory_guard
from .types import DeltaCallback, ToolCallCallback

log = structlog.get_logger(__name__)

#: T16 auto：轮帽宽限轮数。auto 模式回合墙钟预算退役（2026-09-30 钦定，
#: 对齐上游三仓 pi/opencode/DSH —— 均无回合总预算，只有调用级超时），
#: 600 轮帽（DEFAULT_MAX_TOOL_ROUNDS）成为唯一轮数级硬停：到点先走
#: auto 出口门禁收口（自然停同款：结算 ⇒ 平台 commit / 未结算 ⇒ hint），
#: 再给这么多轮宽限；宽限耗尽仍不停 ⇒ 强制收口（blocked + 通知 creator）。
TURN_ROUND_CAP_GRACE_ROUNDS = 50

#: P0-3 (mattermost-clone_03): consecutive divergent tool/runner failure cap.
#: Same-signature retries still trip quickly at TOOL_FAIL_STALL_LIMIT (2),
#: while troubleshooting with changing tool/args signatures is allowed up to
#: this cap before force-breaking (aligned with DSH repeat-tool-reminder and
#: opencode goal.ts).
DIVERGENT_TOOL_FAIL_STALL_LIMIT = 6


def e14_steering_decision(
    *,
    round_num: int,
    elapsed_s: float,
    hard_budget_s: float,
    hint_injected: bool,
) -> tuple[str, str]:
    """E14 双触发判定（纯函数，便于单测）：轮数线 OR 累计墙钟线。

    09-02 修正：纯轮数线在现实预算下永不触发（07 实测 ~52s/轮，40 轮
    ≈35min >> 1710s 硬顶，.env 一度被调到 400 当静音）——疏导两阶段
    （提示 → 宽限 → 优雅收口）全部死于墙钟闸口之前，turn 边界全由墙钟
    决定。双触发后：轮数线抓快轮 churn，墙钟线（硬预算 FORCE_COMMIT_WALL_PCT）
    抓慢轮无界磨，任一越线即进入疏导。

    调用方契约（审计[1]）：本判定必须位于循环体内**轮闸检查之前**——
    否则越过墙钟宽限点后的轮边界会被轮闸（MIN_ROUND_BUDGET_S）先行收走，
    疏导的 note/归因全部漂移成 hard_budget，宽限期名存实亡。

    Returns:
        (decision, trigger)：
        - decision: ``"hint"``（注入疏导提示）/ ``"force"``（宽限已过，
          优雅收口）/ ``"none"``
        - trigger: ``"rounds"`` / ``"wall_clock"`` / ``"-"``；force 时
          标签跟随**实际过宽限的那条线**（审计[6]：两线同越但仅墙钟宽限
          到时不得误报 rounds）
    """
    rounds_hit = round_num >= FORCE_COMMIT_ROUNDS
    wall_at = hard_budget_s * FORCE_COMMIT_WALL_PCT
    wall_hit = elapsed_s >= wall_at
    if not (rounds_hit or wall_hit):
        return ("none", "-")
    trigger = "rounds" if rounds_hit else "wall_clock"
    grace_rounds_hit = round_num >= FORCE_COMMIT_ROUNDS + FORCE_COMMIT_GRACE_ROUNDS
    grace_wall_hit = elapsed_s >= wall_at + FORCE_COMMIT_GRACE_WALL_S
    if (rounds_hit and grace_rounds_hit) or (wall_hit and grace_wall_hit):
        # force 标签跟随实际过宽限的那条线（审计[6]：仅墙钟宽限先到时
        # 不得误报 rounds——churn 信号与墙钟信号要可区分）
        force_trigger = (
            "rounds"
            if (rounds_hit and grace_rounds_hit)
            else "wall_clock"
        )
        return ("force", force_trigger)
    if hint_injected:
        return ("none", trigger)  # 提示已注入，宽限中
    return ("hint", trigger)


def _round_fact_flags(
    tool_results: list[dict[str, Any]], error_ids: set[str]
) -> dict[str, bool]:
    """F4：从本轮工具回执聚合正交事实位（runner_failed / command_failed /
    blocked）。供 F8 advisory 生成归因一句话。best-effort：任何失败回执带
    blocked=true 即 blocked；优先 runner_failed（DSH 顺序：runner 失败优先
    于 denial —— 命令没跑起来时只能记 runner）。
    """
    flags = {"runner_failed": False, "command_failed": False, "blocked": False}
    try:
        for tr in tool_results:
            tid = tr.get("tool_call_id") or ""
            if tid and tid not in error_ids:
                continue
            if tr.get("blocked"):
                flags["blocked"] = True
            if tr.get("runner_failed"):
                flags["runner_failed"] = True
            elif tr.get("command_failed"):
                flags["command_failed"] = True
    except Exception:
        pass
    return flags


def _report_budget_exhausted(agent_id: str) -> None:
    """预算收口观测打点（best-effort，绝不影响收口主流程）。

    批25 修复1b（auto 墙软着陆）新增第 5 处打点时，把本文件 5 处逐字节
    同款的「try telemetry / except Exception: pass」收敛为单源 —— 空
    catch 棘轮（test_silent_except_ratchet）不许净增、鼓励净降：
    tool_loop.py 9 → 6（4 处打点收敛进本 helper，helper 自身留 1 处）。
    """
    try:
        from hiveweave.services.telemetry import telemetry

        telemetry.stream_budget_exhausted(agent_id)
    except Exception:  # noqa: BLE001 — 打点失败不影响预算收口主流程
        pass


def _is_valid_json_arguments(arguments: Any) -> bool:
    """tool_call arguments 合法性（截断检测）。

    空串/None = 无参调用，合法；非字符串（已结构化）合法；
    非空字符串必须可 json.loads —— SSE 提前断流时 arguments 只收到
    半截 JSON（TEST_DSH_16 实证：round 1 finish=None，round 2 网关
    400 "`arguments` must be valid JSON"）。
    """
    if arguments is None or arguments == "":
        return True
    if not isinstance(arguments, str):
        return True
    try:
        json.loads(arguments)
        return True
    except (json.JSONDecodeError, ValueError):
        return False


def _tail_keep(text: str, cap: int) -> str:
    """length 恢复重问用的机械尾部截断（N3 批28-1 施工1）。

    超过 ``cap`` 字符 ⇒ 只保留尾部（最近的连续性锚点）并前置截断标记。
    pi 形态是 compact-and-retry（LLM 摘要压缩上下文后重发）；本最小形态
    用机械截断 —— 恢复轮的指令是「给出精简结论」而非「接着写」，保留
    开头的长篇叙述只会把同一输出预算再烧一遍。
    """
    if not text or len(text) <= cap:
        return text
    return f"[... truncated, kept last {cap} chars ...]\n{text[-cap:]}"


def _assistant_with_reasoning(
    content: str, supports_thinking: bool, reasoning: str
) -> dict:
    """Final assistant 消息：reasoning 模型把本轮 thinking 一并落账。

    供 build_display_segments 原位保留 thinking 块（DSH 整轮视图）——
    主收口与预算/截断/内容过滤等提前收口路径统一，避免末轮思考在
    done reload 后因 segments 缺 thinking 块而丢失（segments 含
    中间轮 thinking 时 MessageBubble 会隐藏 _thinking 列）。
    """
    msg: dict = {"role": "assistant", "content": content}
    if supports_thinking and reasoning:
        msg["reasoning_content"] = reasoning
    return msg


def strip_round_annotations(messages: list | None) -> list[dict]:
    """剥除 ``_acc`` 标注在 tool_turn_acc 元素上的展示侧信道轮号（"round"）。

    消息落 conversation store / 回传 LLM 前必须调用 —— 未知键随 assistant
    消息进请求体会被严格网关 400（同 F8 tool 消息白名单的理由）。
    """
    return [
        {k: v for k, v in m.items() if k != "round"}
        if isinstance(m, dict) and "round" in m
        else m
        for m in (messages or [])
    ]


class ToolLoopMixin:
    """Tool loop main cycle for Streamer."""

    if TYPE_CHECKING:
        max_tool_rounds: Any
        _strip_placeholder: Any
        _fire_delta: Any
        _error_result: Any
        _trim_context_if_needed: Any
        _pressure_compact_if_needed: Any
        _maybe_inject_mid_round_reminder: Any
        _stream_with_empty_retry: Any
        _detect_doom_loop: Any
        _execute_tools: Any
        _make_max_rounds_summary: Any
        _effective_provider: Any

    @staticmethod
    def _normalize_usage(
        usage: dict | None, provider: str | None = None
    ) -> dict | None:
        """归一化一轮 usage（provider 差异 + total 口径），供 token metering 使用。"""
        from hiveweave.llm.util import normalize_usage

        return normalize_usage(usage, provider)

    def _stamp_round_model(self, usage: dict) -> None:
        """批23（5-6）：给单轮 usage 盖**当轮实际模型**（round 级事实）。

        病灶：failover（T34）切换发生在 ``_stream_single_round`` 内部 ——
        切换后该 run 的 wire 请求全走新模型，但本循环的 ``provider`` 变量
        与 agent 侧批量记账的 ``model_id`` 仍来自主 model_config ⇒
        ``llm_failover_switched``（longcat→space-bunny）后该 run 的
        llm_usage 行 model_id 仍记 longcat。

        修法（最小侵入）：切换态（``RunFailover.active_config``）非空时把
        切换后模型的 ``model_id`` 盖进该轮 usage dict；``token_meter.
        record_rounds`` 按行优先取它（缺省仍用批量值）。**只在已切换时盖**
        —— 未切换 run 不带该键，落库逐字节不变。切上文的时序自洽：切换
        只发生在 round 内部的失败重启链里，带 usage 返回的 round 必然
        已经跑在当时的生效模型上。best-effort：状态机缺失/异常 ⇒ 不盖。
        """
        try:
            fo = getattr(self, "_failover", None)
            active = getattr(fo, "active_config", None) if fo else None
            if not active:
                return
            mid = str(active.get("model_id") or "").strip()
            if mid:
                usage["model_id"] = mid
        except Exception as e:  # noqa: BLE001 — 盖戳失败绝不影响记账本体
            log.debug("round_model_stamp_failed", error=str(e))

    def _budget_exhausted_result(
        self,
        *,
        text_acc: str,
        thinking_acc: str,
        tool_history: list[dict],
        tool_turn_acc: list[dict],
        round_num: int,
        last_usage: dict | None,
        note: str | None = None,
        reason: str = "hard_budget",
        current_reasoning: str = "",
        current_round_text: str = "",
    ) -> dict:
        """硬预算耗尽的优雅收口（所有预算闸口共用）。

        保留全部 tool 产出与已累积文本，明确指引 commit_turn 续跑 ——
        与「agent SAFETY_TIMEOUT 强杀 → run interrupted + 90s 冷却 +
        上下文重建」相比，这条路径零损失：下一轮 wake 直接继续。

        疏通（2026-08-08）：无论是否有累积文本都附收口说明 —— 下轮
        wake 的 agent 能从历史中读懂「上轮为何结束、如何继续」；否则
        它面对一截突兀的半截文本，不知预算耗尽，容易重试同款重型
        操作再次撞闸。

        E14：``note``/``reason`` 可覆盖默认措辞 —— 轮次疏导上限
        （force_commit_rounds）宽限轮用尽后同样走本收口，仅文案区分。

        ``current_reasoning``：当前（被切断）轮的 thinking，仅补本轮
        （不是 accumulated）—— 中间轮 thinking 已由各轮 assistant
        消息的 reasoning_content 落账，避免重复。

        结构化收口（09-08 去复读，替代被用户否决的文本相似度折叠——
        那条路线靠猜文案语义，换语言/换措辞即失效）：content 不再把
        text_acc 全量拼接 blob 塞进正文（每轮同义复述的旁白会堆成「收
        到：…」×N 复读串，还会作为下轮上下文自我强化）。选取顺序：
        ``current_round_text``（流中被切断的当前轮文本，尚未入
        tool_turn_acc——调用方 :824/:1027 传 new_text）→ 倒序找
        tool_turn_acc 里最近一条带正文的 assistant 消息（轮间闸口）→
        兜底 text_acc。轮次结构自 tool_turn_acc 读取，语言无关、零猜
        测；完整逐轮时间线仍由 tool_turn_acc / metadata.segments 承载。
        """
        # 结构化收口（09-08 去复读，替代被否决的文本相似度折叠——那条路
        # 线靠猜文案语义，换语言/换措辞即失效）：content 只取**最后一轮**
        # 的旁白 + 收口说明，不把 text_acc 全量拼接 blob 塞进正文。轮次
        # 结构就在 tool_turn_acc 里（每轮一条 assistant 消息），倒序找最
        # 近一条带正文的即是，语言无关、零猜测。完整逐轮时间线仍由
        # tool_turn_acc / metadata.segments 承载；下一轮模型上下文里也
        # 不再出现 N 连同义复述（复读不会被自己强化）。
        current = self._strip_placeholder(current_round_text or "")
        if current.strip():
            # 流中被切断：当前轮部分文本只在 text_acc/combined_text 里，
            # 调用方已把它作为 current_round_text 显式传入
            base = current
        else:
            base = ""
            for _m in reversed(tool_turn_acc):
                if _m.get("role") != "assistant":
                    continue
                _c = _m.get("content")
                if isinstance(_c, str) and self._strip_placeholder(_c).strip():
                    base = self._strip_placeholder(_c)
                    break
            if not base:
                base = self._strip_placeholder(text_acc)
        if note is None:
            # P0-3（2026-11-03）：auto 下的常规软着陆入口有两个 ——
            # ① 流内 budget_cut（stream_cut_deadline = HARD-GRACE，见上）；
            # ② 轮边界「auto 绝对墙软着陆」（本块，100% 墙时优先收口）。
            # 两者都收口到 interrupted + 自动续跑，不是 error。
            from hiveweave.config import turn_exit_mode as _turn_exit_mode

            if _turn_exit_mode() == "auto":
                note = (
                    "[TURN BUDGET] Hard turn budget exhausted — all progress "
                    "so far is kept. This run is marked interrupted and the "
                    "platform will wake you in ~10 minutes to continue. "
                    "Next wake: work in smaller slices; when obligations are "
                    "settled just stop outputting."
                )
            else:
                note = (
                    "[TURN BUDGET] Hard turn budget exhausted — all progress so "
                    "far is kept. Call commit_turn(phase='in_progress') to "
                    "checkpoint, then continue next wake with smaller slices "
                    "(split large operations; prefer background + polling over "
                    "long blocking calls)."
                )
        final_text = f"{base}\n\n{note}" if base else note
        final_msg = {"role": "assistant", "content": final_text}
        # 仅补当前被切断轮的 thinking（调用方已按 provider.supports_thinking
        # 门控 current_reasoning）；中间轮已由各轮 reasoning_content 落账。
        if current_reasoning:
            final_msg["reasoning_content"] = current_reasoning
        tool_turn_acc.append(final_msg)
        return {
            "status": "ok",
            "content": final_text,
            "thinking": thinking_acc,
            "tool_calls": tool_history,
            "tool_turn_messages": tool_turn_acc,
            "rounds": round_num,
            "usage": last_usage,
            "budget_exhausted": True,
            "steering_reason": reason,
        }

    async def _run_tool_loop(
        self,
        agent_id: str,
        provider: ProviderConfig,
        provider_name: str,
        messages: list[dict],
        tools: list[dict] | None,
        on_delta: DeltaCallback | None,
        on_tool_call: ToolCallCallback | None,
        max_tool_rounds: int | None = None,
        steer_queue: asyncio.Queue | None = None,
        usage_sink: Callable[[dict], None] | None = None,
        exit_gate_check: Callable[[list[dict]], Awaitable[str | None]] | None = None,
    ) -> dict:
        """Tool loop: 流式请求 → 检查 tool_calls → 执行工具 → 重复。

        ``steer_queue``：插话通道。每轮开头的 next-step 窗口 poll 其中消息，
        作为 user 消息注入本轮 LLM 请求（参考 DSH session.prompt(mode='steer')），
        让运行中的 turn 不必等整轮结束即可响应用户插话。

        ``exit_gate_check``（批 C 第1步②）：出口门禁同 run 补步接缝。在模型
        产出收尾文本（无 tool_calls）即将自然关闭 run 之前调用一次
        ``exit_gate_check(tool_history)``；返回 hint 字符串则把该 hint 作为
        user 消息注入当前 run 的同一上下文并续跑（等价 DSH 的
        session.append('user/message') 续当前 open step），让模型补上缺失的
        commit_turn/收尾工具调用后再正常关闭；返回 None 则按原样收口。
        预算与违规判定在回调内（``completion.build_gate_supplement_hint``），
        本循环不持有补步计数。已 commit 的 run（end_turn 短路）永远不会
        走到注入点，零额外开销。
        """
        # 使用调用方传入的上限，回退到实例默认值
        rounds_cap = max_tool_rounds if max_tool_rounds else self.max_tool_rounds
        # F8：新 run（新一轮用户消息/唤醒）重置 advisory 计数 —— 计数只在
        # 同一轮内追踪连续失败（对齐 DSH「new user prompt resets」）。
        advisory_guard.reset_for_user_message(agent_id)
        text_acc = ""
        thinking_acc = ""
        tool_history: list[dict] = []
        tool_turn_acc: list[dict] = []

        # 轮次标注（round_boundary 数据源，2026-09-05）：tool_turn_acc 的
        # 每个元素在**副本**上记录产出轮号（round_start 同款 0 起号口径）。
        # 用副本是因为同一消息对象还会进请求 messages —— "round" 是展示
        # 侧信道，不得进 LLM 请求体（严格网关对 assistant 消息做 schema
        # 校验）；落 conversation store 前由 strip_round_annotations 再剥
        # 一次（completion / recovery 持久化路径）。
        def _acc(msg: dict) -> None:
            tool_turn_acc.append({**msg, "round": round_num})

        def _acc_extend(msgs: list[dict]) -> None:
            tool_turn_acc.extend({**m, "round": round_num} for m in msgs)

        last_usage: dict | None = None
        no_text_rounds = 0
        no_text_hint_count = 0  # 无文字提示注入次数，超过 NO_TEXT_HINT_MAX 时 break
        # R2: 跟踪连续相同的 (tool_name, tool_args) 调用。
        # 累加式计数会误判合法的跨轮重复操作；改为「连续相同」计数，
        # 遇到不同调用时重置。只在连续 DOOM_LOOP_THRESHOLD 次相同调用时才判定。
        doom_tracker: dict[str, Any] = {"last_key": None, "count": 0}

        # Doom loop 警告标志: 第一次触发时注入反馈给 LLM 纠正机会，
        # 只有第二次再次触发才真正中断。
        doom_warning_given: bool = False

        # Bug-5 修复: 跟踪本对话是否已注入过占位符，避免 LLM 把占位符当
        # 自己的输出后陷入 "调工具不说话 → 占位注入 → LLM 看到 '好的开始处理'
        # → 不结束 → 再调工具 → 再注入" 的死循环。
        placeholder_injected: bool = False

        # Per-turn poll fingerprint counts (TEST4 get_tasks hard reject)
        poll_turn_counts: dict[tuple[str, str], int] = {}

        # DESIGN-2: Magentic-One stall counter — consecutive no-progress rounds
        stall_count = 0
        readonly_stall_count = 0
        # P0-1: 跨轮历史只读指纹（工具名, 规范化参数）—— readonly stall 只
        # 计「同参重复」轮，读不同文件/参数的合法只读轮不算空转。
        seen_readonly_fingerprints: set[tuple[str, str]] = set()
        # H3: 平台护栏拒绝轮（blocked）独立计数 —— 护栏拒绝是平台拒环境，
        # 不是模型空转，不累计普通 stall_count；超过 BLOCKED_STALL_LIMIT
        # 仍收口兜底。
        blocked_stall_count = 0
        # DSH_33: 工具自身执行失败轮独立计数 —— 与 blocked_stall_count 同为
        # 正交事实位。收口时机不变（限值同 TOOL_LOOP_STALL_LIMIT），但归因
        # 落到工具层，文案不再说「模型无进展」。
        tool_fail_stall_count = 0
        # P0-3 (mattermost-clone_03): 连续发散工具失败（换参/换工具试错）总帽 ——
        # 同签名 2 轮快收口（tool_fail_stall_count），换参试错不进 2 轮
        # stall_count，但连续发散失败超 DIVERGENT_TOOL_FAIL_STALL_LIMIT 仍兜底收口。
        divergent_tool_fail_count = 0
        # 39 审计 P2-1: submit 门禁按设计拒收轮（gate_reject）独立计数 ——
        # 负样本演练/正常打回是流程回执，不进 tool_fail 连败。
        gate_reject_stall_count = 0
        # P0-1（R3）：同源失败判据 —— 上轮失败指纹（tool_name, 全参 SHA-256
        # 前 16 位；40 轮修正：args[:60] 前缀对 pwsh 命令互相碰撞误判同墙）。
        # 同指纹 = 原地撞同一面墙（2 轮快收口）；指纹变化 = 试错/方向在变
        # （不快速掐，交给普通 stall_count 总限兜底）。
        last_fail_signature: tuple[str, str] | None = None
        # 触发收口那一轮的归因（供文案 / 返回值 stall_reason）。
        last_stall_reason: str | None = None

        # 连续「arguments 截断」轮计数（TRUNCATED_TOOL_CALL_ROUNDS_LIMIT 兜底）
        truncated_rounds = 0

        # N3 批28-1 施工1：length 恢复旗标 —— per-run 恰好一次（对齐 pi
        # agent-session 的 _overflowRecoveryAttempted；第二次 length 直接
        # 终态收口，不循环）。正常轮（finish != length）复位（pi :1135）。
        length_recovery_used = False
        # P0-1（DSH output-cap.ts + agent/request-finish）：动态压低 max_tokens
        # 后撞 length ⇒ 强制压缩一次并丢弃截断草稿重发完整 max_tokens（恰好一次）。
        lowered_cap_retry_used = False

        # Turn budget（写死启用，见 constants.py 顶部说明）: session wall clock。
        # T16 增补（2026-09-30 钦定）：回合墙钟预算退役 —— auto 模式下
        # hard/soft deadline 均不武装（None），回合时长由模型停止自然决定。
        # 安全网 = 调用级超时（T3' 首块总帽 300s / idle 150s / 工具声明超时）
        # + 600 轮帽（唯一轮数级硬停，见下方轮帽收口块）+ T9/T27 断路器
        # + 用户停止按钮。deadline 为 None 时下游 SSE wait_s 的 min(...)
        # 自然退化为无预算钳制（http_stream/context 全链路 None-safe）。
        # legacy 分支逐字节不动。
        from hiveweave.config import turn_exit_mode as _turn_exit_mode_fn

        _turn_budget_armed = _turn_exit_mode_fn() != "auto"
        loop_start = time.monotonic()
        hard_deadline: float | None = (
            loop_start + HARD_TOTAL_TIMEOUT_S if _turn_budget_armed else None
        )
        soft_deadline: float | None = (
            loop_start + TOTAL_TIMEOUT_S if _turn_budget_armed else None
        )
        # P0-3（TEST_DSH_93）：**流级**截止与「回合预算是否武装」解耦。
        # auto 下 hard_deadline=None ⇒ 过去 budget_deadline 也是 None ⇒
        # 外层 wait_for(HARD+30) 到点只能把 run 整杀成 error（1710s 墙，
        # 实测每次都要从头再来）。流级截止始终存在：到点让 SSE wait 自然
        # 返回 budget_cut，走既有 `_budget_exhausted_result` 软着陆。
        # 提前 TURN_STREAM_CUT_GRACE_S 收，保证软着陆赶在外层墙之前返回。
        stream_cut_deadline: float = (
            (hard_deadline if hard_deadline is not None
             else loop_start + HARD_TOTAL_TIMEOUT_S)
            - TURN_STREAM_CUT_GRACE_S
        )
        budget_hint_injected = False
        # 批25 修复1a：墙前收口提示一次性（auto 与 legacy 都注入；
        # [WALL APPROACHING] 只进请求副本不落库，同 [TURN BUDGET] 纪律）。
        wall_hint_injected = False
        # pacing 提示一次性；记录注入轮次供 soft 提示做【同轮】去重 ——
        # 永久性压制会让 soft（临近硬截止的最后通牒）在默认常量下成死代码：
        # pacing（剩余<300s）恒早于 soft（剩余≤30s）触发，凡走到 soft 的
        # turn 必然已注入 pacing（审计 2026-08-08 P1）。
        pacing_hint_injected = False
        pacing_hint_round = -1
        # E14: 轮次疏导线提示一次性（不重复塞系统消息浪费 token）
        force_commit_hint_injected = False
        # T16 auto：轮帽收口状态位（600 到点 hint 一次性；宽限见常量）。
        _round_cap_gate_ran = False

        # T16 auto：轮帽宽限 —— auto 下循环可越过 rounds_cap 继续
        # （600 hint → 650 强制收口）；legacy 维持原轮数硬出。
        if _turn_budget_armed:
            _loop_round_limit = rounds_cap
        else:
            _loop_round_limit = rounds_cap + TURN_ROUND_CAP_GRACE_ROUNDS + 1

        for round_num in range(_loop_round_limit):
            # T34：每轮刷新生效 provider —— 故障转移切换后（http_stream 层
            # 置位 _failover.active_config），本轮请求体构建 / 上下文裁剪 /
            # 思考方言 / usage 归一全部按切换后模型走；未切换时原样返回
            # （同一对象直通，零开销）。
            provider, provider_name = self._effective_provider(
                provider, provider_name
            )
            now_mono = time.monotonic()
            if hard_deadline is not None and now_mono >= hard_deadline:
                log.warning(
                    "stream_budget_hard_exhausted",
                    agent_id=agent_id,
                    round=round_num,
                    elapsed_s=round(now_mono - loop_start, 1),
                    tools=len(tool_history),
                )
                _report_budget_exhausted(agent_id)
                if tool_history:
                    return self._budget_exhausted_result(
                        text_acc=text_acc,
                        thinking_acc=thinking_acc,
                        tool_history=tool_history,
                        tool_turn_acc=tool_turn_acc,
                        round_num=round_num,
                        last_usage=last_usage,
                    )
                await self._fire_delta(on_delta, {
                    "type": "error",
                    "content": (
                        "回合预算耗尽（turn budget，"
                        f"{HARD_TOTAL_TIMEOUT_S}s 墙）"
                    ),
                })
                # F7：与 core.py 的同名出口保持一致 —— 整轮兜底超时必须可机检
                # 分类。**注意落点**：这两键只在 turn 级 result 上，供日志与上层
                # 判断；`run_steps.timeout_kind` 的落点在
                # `run_ledger.py` 的孤儿步骤清扫（那里的 `'turn'` 才是落库值），
                # 别以为这里写上就等于步骤级事实位已覆盖。
                _r = self._error_result("回合预算耗尽", loop_start)
                _r["timeout_kind"] = "turn"
                _r["timeout_ms"] = int((HARD_TOTAL_TIMEOUT_S + 30.0) * 1000)
                _r["error_code"] = TURN_BUDGET_EXHAUSTED_ERROR_CODE
                return _r
            # ── 批25 修复1b（2026-10-05）：auto 绝对墙轮边界软着陆 ──────
            # auto 无回合预算（hard_deadline=None ⇒ 上块跳过），但 core.py
            # 外层 wait_for(HARD+30) 仍会在 ~1740s 把 run 整杀成 error ——
            # A 桶第四轮实测 33+10 条 run 全灭于该墙，下个 run 从头再来
            # （跨 run 重读税）。修法：轮边界到达 100% 墙时优先软着陆
            # （budget_exhausted → completion._t16_budget_stop → run 标
            # interrupted + 延续唤醒自动续跑），赶在外层整杀之前返回。
            # 约束（P0-3 更新）：流级截止**已武装**（HARD-GRACE），到点由
            # budget_cut 软着陆；本块只负责「轮边界已过 100% 墙」的兜底，
            # 不再声称「不武装 budget_deadline」。无工具产出的 run 不在此
            # 软着陆（外层墙仍是兜底，与 legacy 无产出 error 出口对称）。
            if (
                hard_deadline is None
                and tool_history
                and now_mono >= loop_start + HARD_TOTAL_TIMEOUT_S
            ):
                log.warning(
                    "stream_wall_soft_landing",
                    agent_id=agent_id,
                    round=round_num,
                    elapsed_s=round(now_mono - loop_start, 1),
                    tools=len(tool_history),
                )
                _report_budget_exhausted(agent_id)
                return self._budget_exhausted_result(
                    text_acc=text_acc,
                    thinking_acc=thinking_acc,
                    tool_history=tool_history,
                    tool_turn_acc=tool_turn_acc,
                    round_num=round_num,
                    last_usage=last_usage,
                )
            # ── 批25 修复1a（2026-10-05）：墙前收口提示（85% 墙）────────
            # auto 与 legacy 都注入（安全疏导非回合预算）：legacy 的 E14/
            # [TURN BUDGET] 提示全部挂在 _turn_budget_armed 下，auto 对
            # 绝对墙完全盲视；且 legacy 这批提示指挥 commit_turn，本提示
            # 只要求「收尾当前步、停止输出工具调用」，两种出口模式都成立。
            # 一次性；只进请求副本（messages.append）不落库 —— 与 pacing/
            # soft 提示同形态，无 _acc。
            if (
                not wall_hint_injected
                and (now_mono - loop_start)
                >= HARD_TOTAL_TIMEOUT_S * WALL_APPROACH_PCT
            ):
                wall_hint_injected = True
                _wall_remaining_s = max(
                    0, int(loop_start + HARD_TOTAL_TIMEOUT_S - now_mono)
                )
                messages.append({
                    "role": "system",
                    "content": (
                        "[WALL APPROACHING] 请求墙钟即将到顶"
                        f"（剩余 ~{_wall_remaining_s}s）：立即收尾当前步并"
                        "停止输出工具调用——平台会收口本 slice 并自动续跑，"
                        "上下文不丢。"
                    ),
                })
                log.info(
                    "wall_approach_hint_injected",
                    agent_id=agent_id,
                    round=round_num,
                    remaining_s=_wall_remaining_s,
                )
            # E14 (复盘 P2) + 09-02 双触发修正：轮数线 OR 累计墙钟线——
            # 纯轮数线在现实预算下永不触发（07 实测 ~52s/轮，40 轮 ≈35min
            # >> 1710s 硬顶，.env 一度被调到 400 当静音），疏导两阶段
            # （提示 → 宽限 → 优雅收口）全部死于墙钟闸口之前，turn 边界
            # 全由墙钟决定。双触发：轮数线抓快轮 churn，墙钟线（硬预算
            # FORCE_COMMIT_WALL_PCT，默认 85%）抓慢轮无界磨。
            # T16 增补：auto 无墙钟 ⇒ E14 整体退役（其 hint 文案指挥
            # commit_turn(in_progress)，该工具在 auto 已下架）；auto 的
            # 疏导职责由自然停出口门禁阶梯 + 轮帽收口承担。
            decision, trigger = ("none", "-")
            if _turn_budget_armed:
                decision, trigger = e14_steering_decision(
                    round_num=round_num,
                    elapsed_s=now_mono - loop_start,
                    hard_budget_s=HARD_TOTAL_TIMEOUT_S,
                    hint_injected=force_commit_hint_injected,
                )
            if tool_history and decision == "hint":
                force_commit_hint_injected = True
                line_desc = (
                    f"轮数疏导线（{FORCE_COMMIT_ROUNDS} 轮）"
                    if trigger == "rounds"
                    else f"墙钟疏导线（硬预算 {int(FORCE_COMMIT_WALL_PCT * 100)}%）"
                )
                messages.append({
                    "role": "system",
                    "content": (
                        f"[TURN ROUND CAP] 已达单 turn {line_desc}。"
                        "本轮已足够：停止继续调用工具，立即调用 "
                        "commit_turn(phase='in_progress') 收束当前 slice "
                        "—— 平台会自动续跑，上下文与产出全部保留。"
                        "不要启动新的重型操作 / 全量测试 / 长轮询。"
                    ),
                })
                log.info(
                    "stream_round_cap_hint",
                    agent_id=agent_id,
                    round=round_num,
                    reason="force_commit_steering",
                    trigger=trigger,
                )
            elif tool_history and decision == "force":
                log.warning(
                    "stream_round_cap_forced_commit",
                    agent_id=agent_id,
                    round=round_num,
                    tools=len(tool_history),
                    force_commit_rounds=FORCE_COMMIT_ROUNDS,
                    trigger=trigger,
                )
                return self._budget_exhausted_result(
                    text_acc=text_acc,
                    thinking_acc=thinking_acc,
                    tool_history=tool_history,
                    tool_turn_acc=tool_turn_acc,
                    round_num=round_num,
                    last_usage=last_usage,
                    note=(
                        f"[TURN ROUND CAP] 单 turn 超过疏导线宽限"
                        f"（{trigger} 线触发：{FORCE_COMMIT_ROUNDS} 轮或"
                        f" {int(FORCE_COMMIT_WALL_PCT * 100)}% 硬预算，"
                        "宽限内仍未被 commit_turn 收口）。全部产出已保留。"
                        "立即调用 commit_turn(phase='in_progress') 收束，"
                        "平台会自动续跑；后续避免单 turn 内无限调用工具。"
                    ),
                    reason="force_commit_rounds",
                )

            # 新轮预算闸门（结构性修复 2026-08-07）：硬截止只在轮间检查
            # 不够 —— 单轮（流式 + 工具批）时长无界，可冲过 HARD 直至 agent
            # SAFETY_TIMEOUT 强杀。剩余预算买不起一轮有意义的 LLM 请求时
            # （思考模型首 chunk 即可达 90s），不开新轮，直接优雅收口。
            # 首轮（无 tool_history）不受此闸门限制 —— 预算刚起始必充足。
            if (
                tool_history
                and hard_deadline is not None
                and hard_deadline - now_mono < MIN_ROUND_BUDGET_S
            ):
                log.warning(
                    "stream_budget_round_gate",
                    agent_id=agent_id,
                    round=round_num,
                    remaining_s=round(hard_deadline - now_mono, 1),
                    tools=len(tool_history),
                )
                _report_budget_exhausted(agent_id)
                return self._budget_exhausted_result(
                    text_acc=text_acc,
                    thinking_acc=thinking_acc,
                    tool_history=tool_history,
                    tool_turn_acc=tool_turn_acc,
                    round_num=round_num,
                    last_usage=last_usage,
                )
            # 预算 pacing 提示（疏通层 2026-08-08）：在撞任何闸口【之前】
            # 把预算状态告诉 agent —— 剩余硬预算首次低于阈值（默认 300s，
            # 约半程）时注入一次温和提示，让它主动规划收口、避免启动
            # 全量测试/大重构/长阻塞轮询等重型操作。一次性、不打断当前轮；
            # agent 不收口才轮到闸口（堵截兜底）动手。
            if (
                not pacing_hint_injected
                and tool_history
                and hard_deadline is not None
                and hard_deadline - now_mono < BUDGET_PACING_HINT_S
            ):
                pacing_hint_injected = True
                pacing_hint_round = round_num
                messages.append({
                    "role": "system",
                    "content": (
                        f"[TURN BUDGET] ~{int(now_mono - loop_start)}s "
                        f"elapsed, ~{int(hard_deadline - now_mono)}s of "
                        "hard turn budget left. Plan "
                        "your exit: finish the current slice and checkpoint "
                        "with commit_turn(phase='in_progress'). Avoid "
                        "launching new heavy operations (full test suites, "
                        "large refactors, long blocking polls) — they will "
                        "be cut off when the budget runs out."
                    ),
                })
            # soft 提示与 pacing 提示职责重叠（都是催收口）：同轮不重复
            # 注入（两条措辞相似的 [TURN BUDGET] 浪费 token）；但 pacing 在
            # 更早轮次注入过【不】压制 soft —— soft 是临近硬截止的最后通牒
            # （附 soft 续命给 commit_turn 留窗），强度不同，缺了它 agent
            # 在半程温和提示之后直到撞闸再无警告（审计 2026-08-08 P1）。
            if (
                soft_deadline is not None
                and hard_deadline is not None
                and now_mono >= soft_deadline
                and not budget_hint_injected
                and pacing_hint_round != round_num
                and tool_history
            ):
                budget_hint_injected = True
                remaining = max(0.0, hard_deadline - now_mono)
                messages.append({
                    "role": "system",
                    "content": (
                        f"[TURN BUDGET] Soft budget reached "
                        f"(~{int(now_mono - loop_start)}s elapsed, "
                        f"~{int(remaining)}s hard remaining). "
                        "You have been productive — call "
                        "commit_turn(phase='in_progress') now to checkpoint, "
                        "then continue next wake. Do not start large new work."
                    ),
                })
                # One more soft slice to allow commit_turn
                soft_deadline = min(
                    now_mono + ACTIVITY_EXTEND_S, hard_deadline
                )

            # ── T16 auto：600 轮帽收口（唯一轮数级硬停）────────────────
            # auto 无墙钟预算 ⇒ 轮帽接管 turn 级硬停。到点语义 = 自然停
            # 同款平台收口：跑一次 auto 出口门禁（exit_gate_check 接缝）
            # —— 全部结算（或 5 连停强挂标记已置位）⇒ break，loop 走下方
            # max_rounds 收口，handle_completion 权威落账（平台 commit /
            # blocked）；未结算 ⇒ 注入 gate hint 再给
            # TURN_ROUND_CAP_GRACE_ROUNDS 轮宽限（600 轮还没停已是病态，
            # 但 hint 仍给模型一次自纠机会）。宽限耗尽仍不见自然停 ⇒ 强制
            # 收口：置强挂标记后返回，handle_completion 收口 blocked 并
            # 通知 creator（_escalate_gate_exhaustion）。legacy 不进此块。
            if (
                not _turn_budget_armed
                and tool_history
                and round_num >= rounds_cap
            ):
                if round_num >= rounds_cap + TURN_ROUND_CAP_GRACE_ROUNDS:
                    from hiveweave.services.turn_session import (
                        set_force_exit_block,
                    )

                    set_force_exit_block(
                        agent_id,
                        {
                            "violations": ["TURN_ROUND_CAP_EXCEEDED"],
                            "source": "turn_round_cap_force_close",
                            "rounds": round_num,
                        },
                    )
                    cap_note = (
                        f"[TURN ROUND CAP] {round_num} tool rounds in one "
                        "turn without a natural stop — the platform has "
                        "force-closed this turn. All progress is kept; the "
                        "turn is marked blocked and your superior has been "
                        "notified. On next wake: settle obligations first, "
                        "then stop outputting (wait_on(refs) is the only "
                        "legal mid-turn suspend)."
                    )
                    _acc({"role": "assistant", "content": cap_note})
                    log.warning(
                        "turn_round_cap_force_closed",
                        agent_id=agent_id,
                        rounds=round_num,
                    )
                    return {
                        "status": "ok",
                        "content": cap_note,
                        "thinking": thinking_acc,
                        "tool_calls": tool_history,
                        "tool_turn_messages": tool_turn_acc,
                        "rounds": round_num,
                        "usage": last_usage,
                        "round_cap_forced": True,
                    }
                if not _round_cap_gate_ran:
                    _round_cap_gate_ran = True
                    if exit_gate_check is None:
                        # 无 auto 门禁接缝（子代理/会议等旁路）→ 原样走
                        # 下方 max_rounds 收口，不扩轮。
                        break
                    try:
                        cap_gate_hint = await exit_gate_check(tool_history)
                    except Exception as exc:
                        log.warning(
                            "exit_gate_check_failed",
                            agent_id=agent_id,
                            round=round_num,
                            error=str(exc),
                        )
                        cap_gate_hint = None
                    if cap_gate_hint is None:
                        # 结算（平台 commit 已合成）或 5 连停强挂 —— 交
                        # handle_completion 权威收口。
                        break
                    messages.append({
                        "role": "user",
                        "content": cap_gate_hint,
                    })
                    _acc({"role": "user", "content": cap_gate_hint})
                    log.info(
                        "turn_round_cap_hint_injected",
                        agent_id=agent_id,
                        round=round_num,
                    )
                    continue

            # 通知回调：新一轮开始（用于重置流式文本累积器）
            # BUG-7: also fire on round 0 so LLM call counters stay accurate
            if on_delta:
                await self._fire_delta(on_delta, {
                    "type": "round_start",
                    "round": round_num,
                })

            # 溢出才改写前缀。未过 0.8×usable 必须 append-only，否则 DeepSeek
            # 前缀缓存从第一处 replace 整段作废。压力线先 DSH 锯齿（prune /
            # 摘要旧头），0.95 硬裁仍是 API 安全网。
            messages = await self._pressure_compact_if_needed(
                messages, provider, session_id=agent_id,
                # 批 D 第 2 步任务 5：记账归属 —— 工作集压力摘要的旁路
                # LLM 调用进 llm_usage（request_type=compaction_working_set）。
                agent_id=agent_id,
                # 批 10 / I5：工作集头摘要请求带主链路同源工具表（不换缓存域）。
                tools=tools,
            )
            messages = self._trim_context_if_needed(messages, provider)
            # P1-1②另半（2026-09-21）：**run 内每次请求前也对比一次** —— 否则
            # 「本 run 内部（prune/摘要改写之后）的漂移」从不进任何桶，零命中会被
            # 归成「缓存窗口过期（平台侧不可修）」（探针只比相邻 run 首请求 ⇒
            # 这就是「只报 2 条」的原因）。best-effort：探针失败绝不影响主流程。
            try:
                from hiveweave.llm.streamer.probe import compare_and_record

                # P1-7④（2026-09-26）：run 内请求同样带 tools 哈希
                # （run_inner 不覆盖首请求 verdict，只在真漂移时立粘性标记）。
                compare_and_record(
                    agent_id, messages, slot="run_inner", tools=tools
                )
            except Exception as probe_err:  # noqa: BLE001
                # 探针是诊断设施：失败不得影响主流程，但**不许静默**（棘轮纪律：
                # 写明吞掉了什么）。此处只记 debug，因为下一轮还会再探。
                log.debug("inner_prefix_probe_failed", error=str(probe_err))

            # 中轮提醒: 80% 轮次时注入
            messages = self._maybe_inject_mid_round_reminder(
                messages, round_num, rounds_cap
            )

            log.info("tool_loop_round",
                     agent_id=agent_id, round=round_num,
                     msg_count=len(messages))

            # 插话注入：poll steer 队列，把用户插话作为 user 消息塞进本轮
            # 请求的 next-step 窗口（参考 DSH steer）。上一轮的工具
            # assistant+tool_results 已在 messages 尾部，追加 user 顺序合法。
            # 注意：只进本轮内存 messages，不写 tool_turn_acc —— 持久化由
            # phoenix_adapter 的 _save_user_and_ack 以纯文本落库到历史，
            # 避免把 {"from":...} JSON 信封写进对话历史污染下一轮上下文。
            if steer_queue is not None:
                try:
                    while True:
                        _steer_msg = steer_queue.get_nowait()
                        messages.append(
                            {"role": "user", "content": _steer_msg}
                        )
                        await self._fire_delta(on_delta, {
                            "type": "insert_accepted",
                            "content": _steer_msg,
                        })
                        log.info("steer_injected",
                                 agent_id=agent_id, round=round_num)
                except asyncio.QueueEmpty:
                    pass

            # 单轮流式请求（带空响应重试）。预算截止提前
            # TURN_STREAM_CUT_GRACE_S —— 给 merge/记账/返回留出时间，
            # 保证 streamer 总在 agent SAFETY_TIMEOUT 之前返回。
            # P0-3：流级截止在 auto 下也武装（见 stream_cut_deadline）——
            # 到点由 SSE wait 返回 budget_cut，走软着陆而不是外层整杀。
            # TEST_DSH_32 O2（测量补齐）：实测本轮耗时，供 llm_usage.duration_ms。
            _round_t0 = time.monotonic()
            round_result = await self._stream_with_empty_retry(
                agent_id=agent_id,
                provider=provider,
                provider_name=provider_name,
                messages=messages,
                tools=tools,
                on_delta=on_delta,
                round_num=round_num,
                budget_deadline=stream_cut_deadline,
            )
            round_result["round_duration_ms"] = int(
                (time.monotonic() - _round_t0) * 1000
            )

            if round_result["status"] == "error":
                # 45 轮 P1：断流/超时轮已收到的部分 usage 保账——此前随
                # 异常丢弃（budget_cut 返回路径有保，raise 路径没有），
                # SSL 风暴期这批丢失正好集中在要归因的重试窗口。
                partial = round_result.get("partial_usage")
                if partial:
                    try:
                        p_usage = self._normalize_usage(
                            partial, provider.provider_type
                        )
                        if p_usage:
                            if not p_usage.get("duration_ms"):
                                p_usage["duration_ms"] = int(
                                    round_result.get("round_duration_ms") or 0
                                )
                            p_usage["ts"] = int(time.time() * 1000)
                            p_usage["partial"] = True
                            # 批23（5-6）：round 级事实 —— failover 切换后
                            # 该轮 usage 记**当轮实际模型**（批量侧 model_id
                            # 来自 agent 的主 model_config，切换后失真）。
                            self._stamp_round_model(p_usage)
                            # L4（2026-09-11）：**只经 sink**推送 —— result 里
                            # 的 usage_rounds 已退役（两个权威源会分叉）。
                            if usage_sink is not None:
                                try:
                                    usage_sink(p_usage)
                                except Exception:
                                    log.warning(
                                        "usage_sink_failed", agent_id=agent_id
                                    )
                    except Exception:
                        log.warning(
                            "partial_usage_normalize_skipped",
                            agent_id=agent_id,
                            round=round_num,
                        )
                return {
                    "status": "error",
                    "content": text_acc or "",
                    "thinking": thinking_acc,
                    "tool_calls": tool_history,
                    "tool_turn_messages": tool_turn_acc,
                    "rounds": round_num + 1,
                    "usage": last_usage,
                    "error": round_result.get("error"),
                    "error_status": round_result.get("error_status"),
                    "error_headers": round_result.get("error_headers"),
                    # TEST_DSH_64 暗坑①：组 error result 时透传稳定错误码 ——
                    # stream_idle_exhausted（流空转重试耗尽）此前在这里被丢，
                    # agent 层重醒门只剩文案可判。
                    "error_code": round_result.get("error_code"),
                }

            new_text = round_result["text"] or ""
            new_thinking = round_result["thinking"] or ""
            tool_calls = round_result["tool_calls"]
            finish_reason = round_result["finish_reason"]

            # N3 批28-1 施工1（pi 对齐 :1135）：正常轮（非 length）复位恢复
            # 旗标 —— length→恢复→正常轮→length 的序列里，第二次 length 允许
            # 再做一次恢复（pi：成功响应即复位 _overflowRecoveryAttempted）。
            if finish_reason != "length":
                length_recovery_used = False
                lowered_cap_retry_used = False

            # budget_cut 的流几乎必无 usage 事件（usage 在流末尾 chunk），
            # 无条件覆盖会把上一轮的记账抹成 None（审计 2026-08-08）。
            last_usage = round_result.get("usage") or last_usage

            # Token metering: 归一化本轮 usage 并累加（错误轮无 usage 则跳过）
            # best-effort：畸形 provider 数据不得中断主流程，异常时跳过该轮计费
            # （记账放在截断防御之前 —— 全畸形 continue 路径不漏计）
            try:
                usage = self._normalize_usage(
                    round_result.get("usage"), provider.provider_type
                )
            except Exception:
                log.warning("usage_normalize_skipped",
                            agent_id=agent_id, round=round_num)
                usage = None
            if usage:
                # TEST_DSH_32 O2（测量补齐）：provider 不报 duration——
                # 用本轮实测耗时补齐（此前 294/294 全空）。
                if not usage.get("duration_ms"):
                    usage["duration_ms"] = int(
                        round_result.get("round_duration_ms") or 0
                    )
                # cache_creation 上报 vs 真 0 的区分已由 llm/util.normalize_usage
                # 统一处理（cache_creation_reported 位）——勿在此重复。
                # P2 观测（八轮 TEST_DSH_38）：逐次真实时间戳随行——批量落库
                # 在 run 结束，created_at 若统一盖 end 章，按小时指标与时间
                # 对齐分析全部失真（本轮审计两度被误导）。写路径不变，仅补时刻。
                usage["ts"] = int(time.time() * 1000)
                # 批23（5-6）：round 级事实 —— failover 切换后该轮 usage
                # 记**当轮实际模型**（切换发生在 _stream_single_round 内部，
                # 本循环的 provider 变量仍是主模型 ⇒ 批量 model_id 失真）。
                self._stamp_round_model(usage)
                # P1-6：usage 实时推给调用方（取消/中断路径不依赖最终 return ——
                # 用户取消时 result 永不返回，账本会蒸发）。
                # L4（2026-09-11）：sink 是**唯一权威源** —— 原 `usage_rounds`
                # 本地累加器与 result 键全部退役，两处记录同一件事必然分叉
                # （`_error_result` 恒空 vs sink 有数据，即 R11 的 7/7 零账）。
                if usage_sink is not None:
                    try:
                        usage_sink(usage)
                    except Exception:
                        log.warning("usage_sink_failed", agent_id=agent_id)

            # ── 截断 tool_calls 防御（TEST_DSH_16 实证）─────────────
            # SSE 提前断流（网关丢 response.completed，finish=None）时
            # arguments 只收到半截 JSON。畸形调用一旦写进 assistant
            # (tool_calls) 历史回传，网关 400 "`arguments` must be valid
            # JSON" 杀死整个 turn。丢弃畸形 + 注入提示让模型重发。
            combined_text_pre = text_acc + new_text
            malformed_names = [
                str(tc.get("name") or "?") for tc in tool_calls
                if not _is_valid_json_arguments(tc.get("arguments"))
            ]
            if malformed_names:
                truncated_rounds += 1
                log.warning(
                    "drop_truncated_tool_calls",
                    agent_id=agent_id,
                    round=round_num,
                    finish=finish_reason,
                    names=malformed_names,
                    consecutive=truncated_rounds,
                )
                if truncated_rounds >= TRUNCATED_TOOL_CALL_ROUNDS_LIMIT:
                    # 链路持续劣化：继续重发只会继续截断。保产出收口。
                    # FIX(text-acc)：只用末轮文本 —— 中间轮文本已通过
                    # per-round assistant 消息保存，拼接会重复（审计）。
                    real_text = self._strip_placeholder(new_text)
                    warning = (
                        "\n\n⚠️ 响应流连续 "
                        f"{truncated_rounds} 轮截断（工具调用参数不完整），"
                        "已丢弃未执行。请稍后重试该调用。"
                    )
                    _acc(_assistant_with_reasoning(
                        real_text + warning,
                        provider.supports_thinking,
                        new_thinking,
                    ))
                    return {
                        "status": "ok",
                        "content": real_text + warning,
                        "thinking": thinking_acc + new_thinking,
                        "tool_calls": tool_history,
                        "tool_turn_messages": tool_turn_acc,
                        "rounds": round_num + 1,
                        "usage": last_usage,
                    }
                tool_calls = [
                    tc for tc in tool_calls
                    if _is_valid_json_arguments(tc.get("arguments"))
                ]
                messages.append({
                    "role": "system",
                    "content": (
                        "[STREAM TRUNCATED] Your tool call(s) arrived "
                        "incomplete (arguments JSON cut off mid-stream): "
                        f"{', '.join(malformed_names)}. Discarded, NOT "
                        "executed. Re-send the complete call(s)."
                    ),
                })
                if not tool_calls:
                    # 全部畸形：本轮文本留作中间轮，继续循环让模型看到
                    # 提示后立即重发（不走 turn 收口）。
                    if new_text:
                        _acc(_assistant_with_reasoning(
                            new_text, provider.supports_thinking, new_thinking
                        ))
                    text_acc = self._strip_placeholder(combined_text_pre)
                    thinking_acc = (
                        f"{thinking_acc}\n\n---\n\n{new_thinking}"
                        if thinking_acc and new_thinking
                        else thinking_acc + new_thinking
                    )
                    continue
            else:
                truncated_rounds = 0

            combined_text = text_acc + new_text
            combined_thinking = (
                f"{thinking_acc}\n\n---\n\n{new_thinking}"
                if thinking_acc and new_thinking
                else thinking_acc + new_thinking
            )

            log.info("round_result",
                     agent_id=agent_id, round=round_num,
                     text_len=len(new_text), tool_count=len(tool_calls),
                     finish=finish_reason)

            # 流式被硬预算中途切断：已累积文本保留（usage 已在上方记账），
            # 不完整 tool_calls 已在流内丢弃 —— 直接优雅收口，本轮产出
            # 全部保留，下轮 wake 续跑。先于 finish_reason 分支判断：
            # budget_cut 与 length/content_filter 语义不同，不走截断告警。
            # P0-3：流级截止在 auto 下也武装（stream_cut_deadline），本出口
            # 因此可达；legacy 的 hard_deadline 语义未动。
            if round_result.get("budget_cut"):
                log.warning(
                    "stream_budget_cut_return",
                    agent_id=agent_id,
                    round=round_num,
                    tools=len(tool_history),
                )
                _report_budget_exhausted(agent_id)
                return self._budget_exhausted_result(
                    text_acc=combined_text,
                    thinking_acc=combined_thinking,
                    tool_history=tool_history,
                    tool_turn_acc=tool_turn_acc,
                    round_num=round_num + 1,
                    last_usage=last_usage,
                    current_round_text=new_text,
                    current_reasoning=(
                        new_thinking if provider.supports_thinking else ""
                    ),
                )

            # ── N3 批28-1 施工2：平台 abort（人为掐流）⇒ interrupted 语义 ──
            # 对齐 pi：abort 是 stopReason="aborted" 而非 error —— 保留已
            # 累积产出（不完整 tool_calls 已在流内丢弃），run 按 interrupted
            # 收口（completion 的 _stream_aborted 分支 interrupt_run），
            # 不做门禁收口/不自动续跑 —— 后续处置归 abort 发起方（批28-2
            # 检测器）。
            if round_result.get("aborted") or finish_reason == ABORTED_STOP_REASON:
                _abort_reason = round_result.get("abort_reason") or "aborted"
                log.warning(
                    "stream_aborted_return",
                    agent_id=agent_id,
                    round=round_num,
                    reason=_abort_reason,
                    tools=len(tool_history),
                    text_len=len(combined_text),
                )
                # N3 批28-2 施工1：退化掐流的 steering 说明 —— [STREAM
                # ABORTED] 骨架之上补「请直接给出精简结论」的定向指引
                #（Robert token soup 形态掐流后，下一唤醒最需要的行为纠偏
                # 就是别再铺陈长输出；随 abort_reason 分类位机检）。
                _degenerate_desc = ""
                if _abort_reason.startswith("degenerate_output:"):
                    _degenerate_kind = _abort_reason.split(":", 1)[1]
                    _degenerate_desc = (
                        "（输出退化："
                        + ("短语循环" if _degenerate_kind == "loop"
                           else "工具标签泄漏")
                        + "已掐断——请直接给出精简结论，不要再铺陈长输出）"
                    )
                _abort_note = (
                    "[STREAM ABORTED] 本轮流已被平台中止"
                    f"（reason={_abort_reason}）—— 已完成的产出全部保留；"
                    f"{_degenerate_desc}"
                    "后续处置由平台安排，不要自行重试同一操作。"
                )
                _abort_base = self._strip_placeholder(new_text)
                if not _abort_base.strip():
                    for _m in reversed(tool_turn_acc):
                        if _m.get("role") != "assistant":
                            continue
                        _c = _m.get("content")
                        if isinstance(_c, str) and self._strip_placeholder(_c).strip():
                            _abort_base = self._strip_placeholder(_c)
                            break
                _abort_final = (
                    f"{_abort_base}\n\n{_abort_note}"
                    if _abort_base.strip() else _abort_note
                )
                _acc(_assistant_with_reasoning(
                    _abort_final, provider.supports_thinking, new_thinking
                ))
                return {
                    "status": "ok",
                    "content": _abort_final,
                    "thinking": thinking_acc,
                    "tool_calls": tool_history,
                    "tool_turn_messages": tool_turn_acc,
                    "rounds": round_num + 1,
                    "usage": last_usage,
                    "aborted": True,
                    "abort_reason": _abort_reason,
                    "steering_reason": "stream_aborted",
                }

            # P0-1（DSH b60c92d4c + agent/request-finish）：回复撞在被动态
            # 压低的 max_tokens 帽上（非用户/模型完整输出帽）⇒ 丢弃本次截断
            # 草稿（不污染历史），立即强制压缩释放输入空间并重发一次。
            if (
                finish_reason == "length"
                and round_result.get("lowered_max_tokens") is not None
                and not lowered_cap_retry_used
            ):
                lowered_cap_retry_used = True
                log.warning(
                    "lowered_output_cap_cut_compact_retry",
                    agent_id=agent_id,
                    round=round_num,
                    lowered_max_tokens=round_result.get("lowered_max_tokens"),
                    had_tool_calls=bool(tool_calls),
                )
                try:
                    messages = await self._pressure_compact_if_needed(
                        messages,
                        provider,
                        session_id=agent_id,
                        agent_id=agent_id,
                        tools=tools,
                        force=True,
                    )
                except TypeError:
                    # 测试 stub 可能未声明 force 参数，回退无 force 调用
                    messages = await self._pressure_compact_if_needed(
                        messages,
                        provider,
                        session_id=agent_id,
                        agent_id=agent_id,
                        tools=tools,
                    )
                messages = self._trim_context_if_needed(messages, provider)
                continue

            # P0-3（opencode 132d6f2c8）：工具调用 finalize 严格白名单 ——
            # 仅 stop / tool_calls / tool_use / function_call 允许把 tool_calls
            # 送入执行器；其余终态（length / content_filter / pause_turn /
            # refusal / error / None / 未知值）一律丢弃 tool_calls，绝不放行。
            if tool_calls and not can_finalize_tools(finish_reason):
                log.warning(
                    "discard_unfinalizable_tool_calls",
                    agent_id=agent_id,
                    round=round_num,
                    finish=finish_reason,
                    dropped_count=len(tool_calls),
                )
                real_text = self._strip_placeholder(combined_text)
                warning = (
                    f"\n\n⚠️ 响应被截断或中止（{finish_reason or 'unknown'}），"
                    "部分工具调用可能不完整，已丢弃未执行。"
                )
                _acc(_assistant_with_reasoning(
                    real_text + warning, provider.supports_thinking, new_thinking
                ))
                _trunc_tool_result = {
                    "status": "ok",
                    "content": real_text + warning,
                    "thinking": combined_thinking,
                    "tool_calls": tool_history,
                    "tool_turn_messages": tool_turn_acc,
                    "rounds": round_num + 1,
                    "usage": last_usage,
                }
                if finish_reason == "length":
                    # N3 批28-1 施工1：分类位随行（此形态不做恢复重问 ——
                    # 截断 tool_calls 的重发已由 [STREAM TRUNCATED] 防御
                    # 族覆盖，恢复语义只接管纯文本烧满形态）。
                    _trunc_tool_result["output_length_truncated"] = True
                    _trunc_tool_result["error_code"] = (
                        OUTPUT_LENGTH_TRUNCATED_CODE
                    )
                return _trunc_tool_result

            if finish_reason == PAUSE_TURN_REASON:
                log.info(
                    "anthropic_pause_turn_close",
                    agent_id=agent_id,
                    round=round_num,
                )
                real_text = self._strip_placeholder(combined_text)
                _acc(_assistant_with_reasoning(
                    real_text, provider.supports_thinking, new_thinking
                ))
                return {
                    "status": "ok",
                    "content": real_text,
                    "thinking": combined_thinking,
                    "tool_calls": tool_history,
                    "tool_turn_messages": tool_turn_acc,
                    "rounds": round_num + 1,
                    "usage": last_usage,
                }

            if finish_reason == "length":
                # ── N3 批28-1 施工1：length 分类恢复（对齐 pi 语义）─────
                # 分类 = output_length_truncated（非 error/PermanentError，
                # 稳定码随行）—— 烧满输出上限不再直接收口让下个 run 从头
                # 再来（跨 run 重读税）。恢复恰好一次：第一次截断本轮
                # assistant 输出 + 注入 [OUTPUT TRUNCATED] 重问一轮；第二次
                # 走 interrupted/budget 型终态（budget_exhausted 收口），
                # 不再重试（pi agent-session.ts:3019 第二次直接报错不循环）。
                if not length_recovery_used:
                    length_recovery_used = True
                    log.warning(
                        "output_length_truncated_recovery",
                        agent_id=agent_id,
                        round=round_num,
                        text_len=len(new_text),
                        thinking_len=len(new_thinking),
                        keep_chars=LENGTH_RECOVERY_KEEP_CHARS,
                        error_code=OUTPUT_LENGTH_TRUNCATED_CODE,
                    )
                    # 截断本轮 assistant 输出（正文/thinking 同帽保尾），落
                    # 历史（持久化与请求同形）+ 注入重问提示（只进请求副本，
                    # 不落库 —— 瞬态提示纪律）后续一轮。
                    truncated_msg = _assistant_with_reasoning(
                        _tail_keep(new_text, LENGTH_RECOVERY_KEEP_CHARS),
                        provider.supports_thinking,
                        _tail_keep(new_thinking, LENGTH_RECOVERY_KEEP_CHARS),
                    )
                    messages.append(truncated_msg)
                    _acc(truncated_msg)
                    messages.append({
                        "role": "system",
                        "content": OUTPUT_TRUNCATED_HINT,
                    })
                    text_acc = self._strip_placeholder(combined_text)
                    thinking_acc = combined_thinking
                    continue
                log.warning(
                    "output_length_truncated_terminal",
                    agent_id=agent_id,
                    round=round_num,
                    error_code=OUTPUT_LENGTH_TRUNCATED_CODE,
                    note="recovery re-ask already used once; closing as "
                    "interrupted/budget terminal state",
                )
                result = self._budget_exhausted_result(
                    text_acc=text_acc,
                    thinking_acc=thinking_acc,
                    tool_history=tool_history,
                    tool_turn_acc=tool_turn_acc,
                    round_num=round_num + 1,
                    last_usage=last_usage,
                    note=(
                        "⚠️ 回复被截断（达到最大输出长度），且恢复重问一轮后"
                        "再次撞上限 —— 本 run 按 interrupted 收口（全部产出已"
                        "保留，平台会另行安排续跑）；下次请直接给出精简结论，"
                        "不要铺陈长输出。"
                    ),
                    reason=OUTPUT_LENGTH_TRUNCATED_CODE,
                    current_reasoning=(
                        new_thinking if provider.supports_thinking else ""
                    ),
                    current_round_text=new_text,
                )
                # 分类位：稳定码 + 事实位（interrupted/budget 型终态可机检）
                result["output_length_truncated"] = True
                result["error_code"] = OUTPUT_LENGTH_TRUNCATED_CODE
                return result

            if finish_reason == "content_filter":
                log.warning("content_filtered", round=round_num)
                real_text = self._strip_placeholder(combined_text)
                warning = "\n\n⚠️ 回复被内容过滤器截断。"
                _acc(_assistant_with_reasoning(
                    real_text + warning, provider.supports_thinking, new_thinking
                ))
                return {
                    "status": "ok",
                    "content": real_text + warning,
                    "thinking": combined_thinking,
                    "tool_calls": tool_history,
                    "tool_turn_messages": tool_turn_acc,
                    "rounds": round_num + 1,
                    "usage": last_usage,
                }

            # 有 tool_calls → 执行工具，继续循环
            if tool_calls:
                # 截断到每轮最多 MAX_TOOLS_PER_ROUND 个
                if len(tool_calls) > MAX_TOOLS_PER_ROUND:
                    log.warning("truncate_tool_calls",
                                round=round_num,
                                total=len(tool_calls),
                                capped=MAX_TOOLS_PER_ROUND)
                    tool_calls = tool_calls[:MAX_TOOLS_PER_ROUND]

                # 占位文本: 如果累积文本为空且本轮还没注入过占位符，广播占位（UI 提示）
                # Bug-5 修复: 1) 同一 round 只注入一次 2) 占位不进入 text_acc
                # 避免 UI 上看到 5 个 "好的，开始处理" 的循环。
                if not combined_text and not placeholder_injected:
                    await self._fire_delta(on_delta, {
                        "type": "text_delta",
                        "content": DEFAULT_PLACEHOLDER,
                        "delta_id": f"default_{round_num}",
                        "is_placeholder": True,
                    })
                    # 不要把占位符塞进 combined_text / text_acc，避免下一轮再次注入
                    placeholder_injected = True

                # Doom loop 检测
                doom = self._detect_doom_loop(tool_calls, doom_tracker)
                if doom:
                    limit = doom_loop_limit(doom)
                    if not doom_warning_given:
                        # 第一次触发: 拦截重复调用，注入反馈给 LLM 纠正机会
                        log.warning("doom_loop_warned",
                                    agent_id=agent_id, tool=doom, count=limit)
                        try:
                            from hiveweave.services.telemetry import telemetry
                            telemetry.doom_loop(agent_id, doom, stage="warned")
                        except Exception:
                            pass
                        doom_warning_given = True
                        # 构造 assistant 消息（含 tool_calls）让 LLM 看到自己的请求
                        doom_assistant_msg: dict[str, Any] = {
                            "role": "assistant",
                            "content": new_text if new_text else None,
                            "tool_calls": [
                                {
                                    "id": tc["id"],
                                    "type": "function",
                                    "function": {
                                        "name": tc["name"],
                                        "arguments": tc["arguments"],
                                    },
                                }
                                for tc in tool_calls
                            ],
                        }
                        if provider.supports_thinking and new_thinking:
                            doom_assistant_msg["reasoning_content"] = new_thinking
                        _acc(doom_assistant_msg)
                        for tc in tool_calls:
                            tool_history.append({
                                "id": tc["id"],
                                "type": "function",
                                "function": {
                                    "name": tc["name"],
                                    "arguments": tc["arguments"],
                                },
                            })
                        # 返回拦截结果（不执行真正的工具）
                        tool_results = [
                            {
                                "role": "tool",
                                "content": (
                                    f"[DOOM LOOP 拦截] 你已连续 {limit} 次用完全相同的参数调用 '{doom}'。"
                                    f"这可能是死循环。请换用其他工具、调整参数，或先用文字说明"
                                    f"你为何需要重复执行相同命令。"
                                ),
                                "tool_call_id": tc["id"],
                            }
                            for tc in tool_calls
                        ]
                        messages = messages + [doom_assistant_msg] + tool_results
                        _acc_extend(tool_results)
                        # 重置 tracker，给 LLM 一轮纠正机会
                        doom_tracker = {"last_key": None, "count": 0}
                        # 累积文本和 thinking
                        text_acc = self._strip_placeholder(combined_text)
                        thinking_acc = combined_thinking
                        continue
                    else:
                        # 第二次触发: 真正中断
                        log.warning("doom_loop_detected",
                                    agent_id=agent_id, tool=doom)
                        try:
                            from hiveweave.services.telemetry import telemetry
                            telemetry.doom_loop(agent_id, doom, stage="detected")
                        except Exception:
                            pass
                        return {
                            "status": "error",
                            "content": text_acc or "",
                            "thinking": thinking_acc,
                            "tool_calls": tool_history,
                            "tool_turn_messages": tool_turn_acc,
                            "rounds": round_num + 1,
                            "usage": last_usage,
                            "error": f"Doom loop detected: tool '{doom}' called "
                                     f"{limit}+ times with same args (after warning)",
                        }

                # 工具批预算闸门（结构性修复 2026-08-07）：剩余预算不足以
                # 执行工具批时（一批最长 question 200s / bash 120s；
                # spawn_subagent 已改为 off-turn 立即返回），丢弃本批
                # tool_calls 优雅收口。闸口必须在
                # assistant(tool_calls) 落账【之前】——否则持久化的
                # assistant(tool_calls) 缺对应 tool 回执，下次请求 400。
                # 丢弃无副作用：未执行的工具由下次唤醒重新发起。
                # T16 增补：auto 无墙钟 ⇒ 本闸门不武装（工具批时长由
                # 声明式工具超时 timeout_policy 管）。
                tool_budget_s = (
                    hard_deadline - TOOL_BUDGET_GRACE_S - time.monotonic()
                    if hard_deadline is not None
                    else None
                )
                if tool_budget_s is not None and tool_budget_s < MIN_TOOL_BUDGET_S:
                    log.warning(
                        "stream_budget_tool_gate",
                        agent_id=agent_id,
                        round=round_num,
                        tool_budget_s=round(tool_budget_s, 1),
                        discarded_tools=len(tool_calls),
                    )
                    _report_budget_exhausted(agent_id)
                    return self._budget_exhausted_result(
                        text_acc=combined_text,
                        thinking_acc=combined_thinking,
                        tool_history=tool_history,
                        tool_turn_acc=tool_turn_acc,
                        round_num=round_num + 1,
                        last_usage=last_usage,
                        current_round_text=new_text,
                        current_reasoning=(
                            new_thinking if provider.supports_thinking else ""
                        ),
                    )

                # 构建 assistant 消息（含 tool_calls）
                assistant_msg: dict[str, Any] = {
                    "role": "assistant",
                    "content": new_text if new_text else None,
                    "tool_calls": [
                        {
                            "id": tc["id"],
                            "type": "function",
                            "function": {
                                "name": tc["name"],
                                "arguments": tc["arguments"],
                            },
                        }
                        for tc in tool_calls
                    ],
                }
                # reasoning 模型: 附加 reasoning_content 保持思维链
                if provider.supports_thinking and new_thinking:
                    assistant_msg["reasoning_content"] = new_thinking

                _acc(assistant_msg)

                # 累积 tool_history
                for tc in tool_calls:
                    tool_history.append({
                        "id": tc["id"],
                        "type": "function",
                        "function": {
                            "name": tc["name"],
                            "arguments": tc["arguments"],
                        },
                    })

                # 执行工具
                end_turn = False
                error_ids: set[str] = set()
                blocked_ids: set[str] = set()
                duplicate_ids: set[str] = set()
                runner_failed = False
                if on_tool_call is None:
                    log.error("no_tool_executor", agent_id=agent_id)
                    tool_results = [
                        {"role": "tool", "content": "[No tool executor]",
                         "tool_call_id": tc["id"]}
                        for tc in tool_calls
                    ]
                    error_ids = {tc["id"] for tc in tool_calls}
                    # 执行器缺失 = runner 故障，不是工具体报错、更不是模型空转。
                    runner_failed = True
                else:
                    tool_results, error_ids, blocked_ids, duplicate_ids, end_turn = (
                        await self._execute_tools(
                            agent_id=agent_id,
                            tool_calls=tool_calls,
                            on_tool_call=on_tool_call,
                            on_delta=on_delta,
                            poll_turn_counts=poll_turn_counts,
                            budget_s=tool_budget_s,
                        )
                    )
                    # duplicate 信号：工具返回 duplicate=True 表示本次调用无新
                    # 效果（如 commit_turn 同参已接受过）。强制 +1 计数，让下一轮
                    # _detect_doom_loop 更快触顶。error_ids 保留用于日志/观测。
                    if duplicate_ids:
                        doom_tracker["count"] = (
                            doom_tracker.get("count", 0) + 1
                        )

                # ADR-001 补丁：失败调用在 tool_history 条目上落 ok=False
                # （条目在执行前已 append，失败也留账）。完成闸窄集
                # _task_ids_gate_resolved_this_turn 只认未失败调用——
                # 否则"submit 被证据门拒收 → commit done_slice"以失败
                # 调用解除义务，逃逸口换壳复活。无标记 = 成功（兼容）。
                if error_ids:
                    for _e in tool_history:
                        if _e.get("id") in error_ids:
                            _e["ok"] = False

                # 追加 assistant + tool_results 到 messages
                messages = messages + [assistant_msg] + tool_results
                _acc_extend(tool_results)

                # BUG-3: commit_turn accepted → hard-stop tool loop (no next LLM round)
                if end_turn:
                    log.info(
                        "commit_turn_end_turn",
                        agent_id=agent_id,
                        round=round_num,
                    )
                    final_text = self._strip_placeholder(combined_text)
                    if not final_text:
                        final_text = "(turn committed)"
                    return {
                        "status": "ok",
                        "content": final_text,
                        "thinking": combined_thinking,
                        "tool_calls": tool_history,
                        "tool_turn_messages": tool_turn_acc,
                        "rounds": round_num + 1,
                        "usage": last_usage,
                        "end_turn": True,
                    }

                # 批29 N4：SELF_REPEAT 跨 run 累计击杀 —— 复用 doom-loop
                # 击杀路径的 run 级收口形状（status=error + 稳定 error 文案）。
                # 击杀信号由 _execute_tools 搭 tool_results 顺风车
                # （self_repeat_kill_reason 键，provider 组包时剥离）；击杀
                # 回执（处方）已随 assistant+tool 消息落账（上方
                # messages/_acc_extend），模型下次唤醒可见「此参数组合已死
                # ——禁止再用」。放在 end_turn 之后：commit 语义优先
                # （commit_turn 本就豁免自重复计数，两者不会同批）。
                _kill_reason = next(
                    (
                        str(m.get("self_repeat_kill_reason"))
                        for m in tool_results
                        if m.get("self_repeat_kill_reason")
                    ),
                    None,
                )
                if _kill_reason:
                    log.warning(
                        "self_repeat_run_killed",
                        agent_id=agent_id,
                        round=round_num,
                    )
                    try:
                        from hiveweave.services.telemetry import telemetry

                        telemetry.doom_loop(
                            agent_id, "self_repeat", stage="cumulative_kill"
                        )
                    except Exception as e:  # noqa: BLE001 — 遥测失败不拦击杀
                        log.debug(
                            "self_repeat_kill_telemetry_failed",
                            agent_id=agent_id, error=str(e),
                        )
                    return {
                        "status": "error",
                        "content": self._strip_placeholder(combined_text),
                        "thinking": combined_thinking,
                        "tool_calls": tool_history,
                        "tool_turn_messages": tool_turn_acc,
                        "rounds": round_num + 1,
                        "usage": last_usage,
                        "error": _kill_reason,
                    }

                # DESIGN-2: stall counter — no mutating progress → force outer
                # loop exit. Pure-readonly polling uses a higher limit.
                # 归因与计数分离（DSH_33）：classify_stall_round 先摘出
                # 「工具/runner 没跑成」的轮次，再判护栏拒绝 / 只读 / 空转 ——
                # 顺序不可换（DSH: runner failure outranks denial）。
                # H3: 护栏拒绝（blocked）≠ 模型空转 —— 走独立
                # blocked_stall_count；工具执行失败同理走 tool_fail_stall_count。
                round_reason = classify_stall_round(
                    tool_calls,
                    error_ids=error_ids,
                    blocked_ids=blocked_ids,
                    duplicate_ids=duplicate_ids,
                    seen_readonly_fingerprints=seen_readonly_fingerprints,
                )
                # P0-1：判定之后再并入本轮成功只读指纹（判定期历史不含本轮，
                # 否则新指纹会被误判为"已见过"）。readonly_fingerprint 内部
                # 自带容错（json 失败回退 repr），不再包宽 except。
                for tc in tool_calls:
                    tid = tc.get("id") or ""
                    if tid in (error_ids or set()) or tid in (duplicate_ids or set()):
                        continue
                    fp = readonly_fingerprint(tc)
                    if fp is not None:
                        seen_readonly_fingerprints.add(fp)
                if round_reason == STALL_REASON_TOOL_FAILED and runner_failed:
                    round_reason = STALL_REASON_RUNNER_FAILED
                if round_reason is None:
                    stall_count = 0
                    readonly_stall_count = 0
                    blocked_stall_count = 0
                    gate_reject_stall_count = 0
                    tool_fail_stall_count = 0
                    divergent_tool_fail_count = 0
                    last_fail_signature = None
                    last_stall_reason = None
                    # TEST21 M4: activity renews soft budget within hard cap
                    # T16 增补：auto 无墙钟 ⇒ 无预算可续命（deadline 恒 None）
                    if soft_deadline is not None and hard_deadline is not None:
                        soft_deadline = min(
                            time.monotonic() + ACTIVITY_EXTEND_S, hard_deadline
                        )
                elif round_reason == STALL_REASON_READONLY:
                    readonly_stall_count += 1
                    stall_count = 0
                    blocked_stall_count = 0
                    gate_reject_stall_count = 0
                    tool_fail_stall_count = 0
                    divergent_tool_fail_count = 0
                    last_fail_signature = None
                    last_stall_reason = round_reason
                elif round_reason == STALL_REASON_BLOCKED:
                    # 全部失败都是平台护栏拒绝（blocked）→ 独立计数，
                    # 不给模型判空转（H3）。不清零普通 stall_count 或
                    # tool_fail 计数：[error, blocked] 交替轮必须仍能累计
                    # 到 STALL BREAK（2026-08-13 审计：清零会让交替序列永不触顶）。
                    blocked_stall_count += 1
                    last_stall_reason = round_reason
                elif round_reason == STALL_REASON_GATE_REJECT:
                    # 39 审计 P2-1：submit 门禁按设计拒收（负样本演练/正常
                    # 打回）→ 正交事实位 gate_reject，独立计数不进 tool_fail
                    # 连败（演练语义：被拒 = 成功）。普通 stall_count 仍累计
                    # 兜底，防无限故意撞门；超 GATE_REJECT_STALL_LIMIT 收口。
                    gate_reject_stall_count += 1
                    last_stall_reason = round_reason
                elif round_reason in (
                    STALL_REASON_TOOL_FAILED, STALL_REASON_RUNNER_FAILED
                ):
                    # 工具自身执行失败（非护栏拒绝、非模型空转）→ 独立归因位。
                    # P0-1（R3）+ P0-3（mattermost-clone_03）：只对「同源失败」
                    # 快速收口 —— 同工具同参同墙才算原地踏步（2 轮收口）；换参/
                    # 换工具失败 = 试错在收敛，不得自增普通 stall_count 导致 2 轮
                    # 掐死，改为由 divergent_tool_fail_count (cap=6) 兜底。
                    # 仅当本连续无进展序列之前已有普通无进展轮（stall_count > 0，
                    # 如 [no_progress, tool_failed] 混合序列）时才顺延 stall_count；
                    # 不清零 blocked_stall_count 以保证 [error(diff), blocked]
                    # 交替序列仍可触顶（防逃逸）。
                    fail_sig = fail_signature_for_round(
                        tool_calls,
                        error_ids=error_ids,
                        duplicate_ids=duplicate_ids,
                    )
                    if fail_sig is not None and fail_sig == last_fail_signature:
                        tool_fail_stall_count += 1  # 同墙原地：连续累计
                        stall_count += 1
                    else:
                        # 方向在变/首轮建立：重置同源计数为 1，不让普通
                        # stall_count 在第 2 轮发散试错时误杀。
                        tool_fail_stall_count = 1
                        if stall_count > 0:
                            stall_count += 1
                    divergent_tool_fail_count += 1
                    last_fail_signature = fail_sig
                    readonly_stall_count = 0
                    gate_reject_stall_count = 0
                    last_stall_reason = round_reason
                else:
                    stall_count += 1
                    readonly_stall_count = 0
                    blocked_stall_count = 0
                    gate_reject_stall_count = 0
                    tool_fail_stall_count = 0
                    divergent_tool_fail_count = 0
                    last_fail_signature = None
                    last_stall_reason = STALL_REASON_NO_PROGRESS
                stalled = (
                    stall_count >= TOOL_LOOP_STALL_LIMIT
                    or readonly_stall_count >= TOOL_LOOP_READONLY_STALL_LIMIT
                    or blocked_stall_count >= BLOCKED_STALL_LIMIT
                    or tool_fail_stall_count >= TOOL_FAIL_STALL_LIMIT
                    or divergent_tool_fail_count >= DIVERGENT_TOOL_FAIL_STALL_LIMIT
                    or gate_reject_stall_count >= GATE_REJECT_STALL_LIMIT
                )
                if stalled:
                    # 收口归因：工具失败优先（DSH 顺序），其次护栏，
                    # 再退回本轮观测到的原因。
                    if (
                        tool_fail_stall_count >= TOOL_FAIL_STALL_LIMIT
                        or divergent_tool_fail_count >= DIVERGENT_TOOL_FAIL_STALL_LIMIT
                    ):
                        stall_reason = (
                            last_stall_reason
                            if last_stall_reason == STALL_REASON_RUNNER_FAILED
                            else STALL_REASON_TOOL_FAILED
                        )
                    elif (
                        blocked_stall_count >= BLOCKED_STALL_LIMIT
                        and stall_count < TOOL_LOOP_STALL_LIMIT
                        and readonly_stall_count < TOOL_LOOP_READONLY_STALL_LIMIT
                    ):
                        stall_reason = STALL_REASON_BLOCKED
                    elif readonly_stall_count >= TOOL_LOOP_READONLY_STALL_LIMIT:
                        stall_reason = STALL_REASON_READONLY
                    else:
                        stall_reason = last_stall_reason or STALL_REASON_NO_PROGRESS
                    log.warning(
                        "tool_loop_stall",
                        agent_id=agent_id,
                        round=round_num,
                        stall_count=stall_count,
                        readonly_stall_count=readonly_stall_count,
                        blocked_stall_count=blocked_stall_count,
                        tool_fail_stall_count=tool_fail_stall_count,
                        divergent_tool_fail_count=divergent_tool_fail_count,
                        stall_reason=stall_reason,
                    )
                    try:
                        from hiveweave.services.telemetry import telemetry

                        telemetry.tool_loop_stall(
                            agent_id,
                            stall_count=max(
                                stall_count,
                                readonly_stall_count,
                                blocked_stall_count,
                                tool_fail_stall_count,
                                divergent_tool_fail_count,
                            ),
                        )
                    except Exception:
                        pass
                    # T16 二期（commit_turn 退役）：auto 下收口文案不得指挥
                    # 调用已下架的 commit_turn —— 改为「停止工具调用，平台将
                    # 结算义务并给予后续指示」。legacy 分支文案逐字节不动
                    # （那边 commit_turn 仍是合法出口）。
                    if stall_reason in (
                        STALL_REASON_TOOL_FAILED, STALL_REASON_RUNNER_FAILED
                    ):
                        fail_rounds_display = max(
                            tool_fail_stall_count, divergent_tool_fail_count
                        )
                        # 计数如实：触发闸口可能是普通 stall_count（[无进展,
                        # 工具失败] 混合序列），此时补报总轮数，避免只写工具
                        # 失败连续数让模型误判收口时机。
                        scope = (
                            f"（最近 {stall_count} 轮均无进展）"
                            if stall_count > fail_rounds_display
                            else ""
                        )
                        if not _turn_budget_armed:  # auto：commit_turn 已下架
                            break_text = (
                                f"[STALL BREAK] 连续 {fail_rounds_display} 轮工具"
                                f"调用失败（非模型空转）{scope}—— 工具自身返回了执行"
                                "失败，不是你没动作。先读失败回执的具体报错：检查工具"
                                "名与参数用法是否正确、前置条件是否满足；换一种方式或"
                                "换工具达成同一目标。不要原样重发同一个失败调用；"
                                "修不好或已到停点就停止输出工具调用——平台将结算"
                                "义务并给予后续指示。"
                            )
                        else:
                            break_text = (
                                f"[STALL BREAK] 连续 {fail_rounds_display} 轮工具"
                                f"调用失败（非模型空转）{scope}—— 工具自身返回了执行"
                                "失败，不是你没动作。先读失败回执的具体报错：检查工具"
                                "名与参数用法是否正确、前置条件是否满足；换一种方式或"
                                "换工具达成同一目标，或用 commit_turn 提交已完成的"
                                "部分并说明卡点。不要原样重发同一个失败调用。"
                            )
                    elif stall_reason == STALL_REASON_BLOCKED:
                        if not _turn_budget_armed:  # auto：commit_turn 已下架
                            break_text = (
                                f"[STALL BREAK] {blocked_stall_count} consecutive "
                                "tool-loop rounds were refused by platform guards "
                                "(permission / sandbox / security rules) — not "
                                "model errors. Stop repeating blocked calls: "
                                "change approach, or ask your superior for the "
                                "missing permission. If it cannot be resolved, "
                                "stop calling tools — the platform will settle "
                                "obligations and give follow-up instructions."
                            )
                        else:
                            break_text = (
                                f"[STALL BREAK] {blocked_stall_count} consecutive "
                                "tool-loop rounds were refused by platform guards "
                                "(permission / sandbox / security rules) — not "
                                "model errors. Stop repeating blocked calls: "
                                "change approach, commit partial work with "
                                "commit_turn, or ask your superior for the missing "
                                "permission."
                            )
                    elif not _turn_budget_armed:  # auto：commit_turn 已下架
                        break_text = (
                            f"[STALL BREAK] {max(stall_count, readonly_stall_count)} "
                            "consecutive tool-loop "
                            "rounds repeated identical readonly calls (same tool + "
                            "same args) with no mutating progress. Stop polling the "
                            "same state: change approach, or stop calling tools — "
                            "the platform will settle obligations and give "
                            "follow-up instructions. Do not repeat the same "
                            "readonly call."
                        )
                    else:
                        break_text = (
                            f"[STALL BREAK] {max(stall_count, readonly_stall_count)} "
                            "consecutive tool-loop "
                            "rounds repeated identical readonly calls (same tool + "
                            "same args) with no mutating progress. Stop polling the "
                            "same state: call commit_turn now (waiting/blocked/"
                            "done_slice) or change approach — do not repeat the "
                            "same readonly call."
                        )
                    messages.append({
                        "role": "system",
                        "content": break_text,
                    })
                    summary = await self._make_max_rounds_summary(
                        agent_id, provider, messages, on_delta,
                        reason="stall_break",
                        budget_deadline=stream_cut_deadline,
                        stall_reason=stall_reason,
                        # 批 10 / I5：旁路总结带主链路同源工具表（不换缓存域）。
                        tools=tools,
                    )
                    final_text = self._strip_placeholder(summary)
                    if not final_text:
                        if stall_reason in (
                            STALL_REASON_TOOL_FAILED, STALL_REASON_RUNNER_FAILED
                        ):
                            _fail_n = max(
                                tool_fail_stall_count, divergent_tool_fail_count
                            )
                            final_text = (
                                f"[STALL BREAK] 连续 {_fail_n} 轮"
                                "工具调用失败（非模型空转）—— 回合结束。"
                            )
                        else:
                            final_text = (
                                "[STALL BREAK] No progress for "
                                f"{max(stall_count, readonly_stall_count, blocked_stall_count)} rounds — "
                                "turn ended."
                            )
                    # 本轮 assistant_msg（含 reasoning_content）已在上方
                    # append（line 847），此处只追加 summary 文本，不重复附 thinking。
                    _acc({"role": "assistant", "content": final_text})
                    return {
                        "status": "ok",
                        "content": final_text,
                        "thinking": combined_thinking,
                        "tool_calls": tool_history,
                        "tool_turn_messages": tool_turn_acc,
                        "rounds": round_num + 1,
                        "usage": last_usage,
                        "stall_break": True,
                        "stall_reason": stall_reason,
                    }

                # F8（平台修复计划 2026-08-30）：advisory 重复工具失败提醒 —
                # 硬门（doom/stall）之前先给软提醒（3/5/8，never block）。
                # 计数按 (agent, tool, canonical args)；提醒附上次失败归因
                # （来自本轮工具回执的 F4 事实位），注入 messages 让下一轮
                # LLM 请求看到。per-agent 独立，不阻断本轮。
                if error_ids:
                    _advisory_attribution = ""
                    try:
                        # F4 事实位 → 一句话归因（先 runner 后 command）
                        _rf = _round_fact_flags(tool_results, error_ids)
                        if _rf.get("runner_failed"):
                            _advisory_attribution = (
                                "runner_failed: 命令未执行（执行器/方言/权限/审批）"
                            )
                        elif _rf.get("command_failed"):
                            _advisory_attribution = (
                                "command_failed: 命令执行了但失败（业务/测试未过）"
                            )
                        elif _rf.get("blocked"):
                            _advisory_attribution = (
                                "blocked: 平台护栏拒绝（权限/沙箱/安全）"
                            )
                    except Exception:
                        _advisory_attribution = ""
                    _adv_hits = []
                    for _tc in tool_calls:
                        _tid = _tc.get("id") or ""
                        if _tid not in (error_ids or set()):
                            continue
                        _at = advisory_guard.record_failure(
                            agent_id,
                            _tc.get("name") or "",
                            _tc.get("arguments"),
                            _advisory_attribution,
                        )
                        if _at:
                            _adv_hits.append(_at)
                            log.info(
                                "advisory_repeat_tool_reminder",
                                agent_id=agent_id,
                                tool=_tc.get("name") or "",
                                round=round_num,
                            )
                    if _adv_hits:
                        messages.append(
                            {"role": "system", "content": " ".join(_adv_hits)}
                        )
                        _acc(
                            {"role": "assistant", "content": " ".join(_adv_hits)}
                        )

                # 连续无文字轮次检测
                if not new_text:
                    no_text_rounds += 1
                    if no_text_rounds >= NO_TEXT_ROUNDS_THRESHOLD:
                        no_text_hint_count += 1
                        if no_text_hint_count > NO_TEXT_HINT_MAX:
                            # 第 2 次注入后仍然只调工具不说话 → 强制结束 tool loop
                            log.warning("no_text_hint_exhausted",
                                        agent_id=agent_id,
                                        round=round_num,
                                        hint_count=no_text_hint_count)
                            summary = await self._make_max_rounds_summary(
                                agent_id, provider, messages, on_delta,
                                reason="no_text",
                                budget_deadline=stream_cut_deadline,
                                # 批 10 / I5：同上，不换缓存域。
                                tools=tools,
                            )
                            # FIX(text-acc): 同 max_rounds 路径，只用 summary
                            final_text = self._strip_placeholder(summary)
                            # 本轮 assistant_msg 已含 reasoning_content（line 847），
                            # 此处不重复附 thinking。
                            _acc({"role": "assistant", "content": final_text})
                            return {
                                "status": "ok",
                                "content": final_text,
                                "thinking": thinking_acc,
                                "tool_calls": tool_history,
                                "tool_turn_messages": tool_turn_acc,
                                "rounds": round_num + 1,
                                "usage": last_usage,
                            }
                        log.info("inject_no_text_hint", round=round_num,
                                 no_text_rounds=no_text_rounds,
                                 hint_count=no_text_hint_count)
                        messages.append({
                            "role": "system",
                            "content": (
                                f"你已经连续{no_text_rounds}轮只调用工具没有输出文字。"
                                "从现在开始，你必须在调用工具之前先用一段文字说明"
                                "你正在做什么、分析到了什么。不要只调用工具不说话。"
                            ),
                        })
                        no_text_rounds = 0
                else:
                    no_text_rounds = 0

                # Bug-5 修复: 累积前剥除可能混入的占位符（防御性，多余但安全）
                text_acc = self._strip_placeholder(combined_text)
                thinking_acc = combined_thinking
                continue

            # 无 tool_calls — 检查是否有真实文本
            has_real_text = bool(combined_text) and combined_text != DEFAULT_PLACEHOLDER
            if not has_real_text:
                log.warning("empty_response_final", round=round_num)
                return {
                    "status": "empty",
                    "content": "",
                    "thinking": combined_thinking,
                    "tool_calls": tool_history,
                    "tool_turn_messages": tool_turn_acc,
                    "rounds": round_num + 1,
                    "usage": last_usage,
                }

            # 有真实文本 — 剥离占位符，结束
            # FIX(text-acc): 只用最终轮的文本 (new_text)，不拼接中间轮。
            # 中间轮文本已通过 line 777 的 per-round assistant 消息保存在
            # tool_turn_acc 中，无需在最终消息中重复。之前的 combined_text
            # 会拼接所有轮的文本，导致同一分析语句在最终消息中重复 3-5 次，
            # 进而污染 conversation_turns 和下一轮的 LLM 上下文。
            final_text = self._strip_placeholder(new_text)
            # reasoning 模型末轮 thinking 一并写入 tool_turn_messages →
            # build_display_segments 原位保留 thinking 块（DSH 整轮视图：
            # 末轮思考在 done reload 后仍可见）。
            final_msg = _assistant_with_reasoning(
                final_text, provider.supports_thinking, new_thinking
            )

            # ── 批 C 第1步②：出口门禁同 run 补步（DSH: retry in the open
            # step，docs/agent-lifecycle.md:51）────────────────────────
            # 模型产出了收尾文本但没有 commit_turn ⇒ run 即将关闭。在关闭
            # 【前】问一次出口门禁：可修复违规且补步预算未耗尽时，把 hint
            # 作为一条 user 消息注入当前 run 的同一上下文并续跑（同族机制：
            # 与上方 stall/budget/no-text 提示同为 messages.append + continue，
            # 不另造第二套），让模型补齐 commit_turn/收尾工具调用后正常关闭。
            # 旧路径是 run 关闭后 _retrigger_for_turn_gate 重开整轮 —— 已退役。
            # hint 随 _acc 落 tool_turn_acc ⇒ 与整轮一起持久化进对话历史。
            if exit_gate_check is not None:
                try:
                    gate_hint = await exit_gate_check(tool_history)
                except Exception as exc:
                    log.warning(
                        "exit_gate_check_failed",
                        agent_id=agent_id,
                        round=round_num,
                        error=str(exc),
                    )
                    gate_hint = None
                if gate_hint:
                    # 末轮 assistant 消息原先只落 tool_turn_acc 不进请求
                    # messages（循环随即退出）；续跑时必须先补进请求历史。
                    # ⚠ 必须同时 _acc(final_msg)（P2-2 账本缺口）：补步轮若
                    # 再走文本收口（预算耗尽判 None）或 end_turn，原收尾文本
                    # 否则只活在直播流 —— tool_turn_acc（→ conversation_turns
                    # / metadata.segments）与 result.content 双双丢失，且
                    # segments 与 content 失配会触发展示层全量兜底复读。
                    messages.append(final_msg)
                    _acc(final_msg)
                    messages.append({"role": "user", "content": gate_hint})
                    _acc({"role": "user", "content": gate_hint})
                    log.info(
                        "exit_gate_supplement_injected",
                        agent_id=agent_id,
                        round=round_num,
                        hint_len=len(gate_hint),
                    )
                    # 续跑前同步累积器（与工具轮 continue 前的口径一致），
                    # 后续轮的 combined_text/combined_thinking 才不丢前文。
                    text_acc = self._strip_placeholder(combined_text)
                    thinking_acc = combined_thinking
                    continue

            _acc(final_msg)

            log.info("stream_complete",
                     agent_id=agent_id,
                     text_len=len(final_text),
                     rounds=round_num + 1)

            return {
                "status": "ok",
                "content": final_text,
                "thinking": combined_thinking,
                "tool_calls": tool_history,
                "tool_turn_messages": tool_turn_acc,
                "rounds": round_num + 1,
                "usage": last_usage,
            }

        # 达到最大轮次 — 做一次无工具的总结调用
        log.warning("max_rounds_reached",
                    agent_id=agent_id,
                    max_rounds=rounds_cap)
        summary = await self._make_max_rounds_summary(
            agent_id, provider, messages, on_delta,
            reason="max_rounds",
            budget_deadline=stream_cut_deadline,
            # 批 10 / I5：同上，不换缓存域。
            tools=tools,
        )
        # FIX(text-acc): 只用 summary，不拼接 text_acc。
        # summary 是专门的 LLM 调用，已概括全部进展。拼接 text_acc 会引入
        # 所有中间轮的重复文本（同正常退出路径的修复逻辑）。
        final_text = self._strip_placeholder(summary)
        final_msg = {"role": "assistant", "content": final_text}
        tool_turn_acc.append(final_msg)

        return {
            "status": "ok",
            "content": final_text,
            "thinking": thinking_acc,
            "tool_calls": tool_history,
            "tool_turn_messages": tool_turn_acc,
            "rounds": rounds_cap,
            "usage": last_usage,
        }

