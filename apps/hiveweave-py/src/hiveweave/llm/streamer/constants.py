"""Streamer constants and LLM concurrency semaphore."""
from __future__ import annotations

import asyncio
import os as _os


# ── Turn 预算（写死启用，2026-08-19 TEST_DSH_11 复盘）──────────────
# 历史开关 HIVEWEAVE_STREAM_SESSION_WALL_CLOCK 已移除。TEST21 M4 曾默认
# 关闭（「长工作可以跑很久」），DSH_11 实锤其外部伤害：coordinator 单
# turn 无界磨 44+ 轮 × 120k tokens，busy 期间 inbox 全部排队，CEO 派工
# 令被屏蔽 40+ 分钟、executor 全程闲置 —— 长 turn 阻断管理通道，组织
# 纠偏失灵。预算是疏导型设计（半程 pacing 提示 → 软截止留 commit_turn
# 窗 → 硬截止优雅收口保留全部产出），agent 层对 budget_exhausted 自动
# retrigger 续跑（completion.py），长工作仍持续，只是每 ~9.5 分钟强制
# 经过一次 turn 边界：inbox 被处理、上下文 checkpoint、token 有帽。
# 下方 TOTAL/HARD/ACTIVITY/PACING 数值仍可 env 微调。
#
# ── T16 增补（2026-09-30 钦定）：回合墙钟预算仅在 TURN_EXIT_MODE=legacy
# 生效 ──────────────────────────────────────────────────────────────
# auto 模式（HIVEWEAVE_TURN_EXIT_MODE=auto）下 tool_loop 不武装
# hard/soft deadline，回合时长由模型停止自然决定 —— 对齐上游三仓
# （pi/opencode/DSH 均无回合总预算，只有调用级超时）。auto 的安全网 =
# 调用级超时（T3' 首块总帽 FIRST_BYTE_TOTAL_CAP_S=300s / idle 150s /
# 工具声明超时 timeout_policy）+ 600 轮帽（DEFAULT_MAX_TOOL_ROUNDS，
# 唯一轮数级硬停：到点走 auto 出口门禁收口，宽限后强制 blocked）+
# T9 同参拒绝 / T27 复读断路器 + 用户停止按钮。
# 本文件全部常量值【一律不动】：legacy 分支与下方结构断言继续消费；
# auto 分支的退役是 tool_loop 不武装（deadline=None），不是删常量。

MAX_TOOL_ROUNDS = 1_000_000
"""最大 tool loop 轮次 — 仅作极端安全网，实际由 doom loop 按工具分级保护。峰值复现真实死循环(同参数反复调用) 。"""

# ── E14 (复盘 P2): turn 工具轮次疏导上限 ───────────────────────
# 复盘 S7 根源：单 turn 无界磨工具轮次（44+ 轮 × 120k tokens），busy 期
# 间管理通道被屏蔽。疏导设计：单 turn 内工具轮次过 FORCE_COMMIT_ROUNDS →
# 注入强制 commit_turn 提示；再过 GRACE 轮仍未 commit → 优雅收口（复用
# budget_exhausted 收口 + agent 层自动 retrigger 续跑，零产出损失）。
# 与 MAX_TOOL_ROUNDS（安全网）不同：本阈值是主动疏导，默认远低于安全网。
# `or "40"` 兜空值：`HIVEWEAVE_FORCE_COMMIT_ROUNDS=`（空）会让 `int("")`
# 在 import 期炸掉整个后端（同 `_LLM_MAX_CONCURRENT` 的坑）。
FORCE_COMMIT_ROUNDS = int(
    _os.environ.get("HIVEWEAVE_FORCE_COMMIT_ROUNDS", "40") or "40"
)
"""单 turn 工具轮次疏导线：达到该轮数强制提示 commit_turn(in_progress)。

09-02 双触发修正：纯轮数线在现实预算下永不触发（07 实测 ~52s/轮，
40 轮 ≈ 35min >> 1710s 硬顶；.env 一度被调到 400 当静音）——现与
FORCE_COMMIT_WALL_PCT 墙钟线**任一越线即进入疏导**。轮数线抓快轮 churn
（短轮 agents），墙钟线抓慢轮无界磨。"""
FORCE_COMMIT_GRACE_ROUNDS = int(
    _os.environ.get("HIVEWEAVE_FORCE_COMMIT_GRACE_ROUNDS", "8")
)
"""疏导线后的宽限轮数：仍未 commit → 优雅收口强制续跑。"""
FORCE_COMMIT_WALL_PCT = float(
    _os.environ.get("HIVEWEAVE_FORCE_COMMIT_WALL_PCT", "0.85")
)
"""累计墙钟疏导线：硬预算走过该比例即进入疏导（无论轮数）。

默认 0.85 × hard(1710s) = 1453s，落在 pacing 提示（1410s）之后、硬闸口
（1710s）之前，与 soft(1500s) 同窗口——疏导两阶段（提示→宽限→优雅收口）
在长预算下真的参与 turn 收口，而非全死于墙钟闸口。"""
FORCE_COMMIT_GRACE_WALL_S = float(
    _os.environ.get("HIVEWEAVE_FORCE_COMMIT_GRACE_WALL_S", "120")
)
"""墙钟线触发后的宽限秒数：仍未 commit → 优雅收口强制续跑。"""

# DESIGN-2 / Magentic-One Progress Ledger: consecutive no-progress rounds
# force an outer-loop exit (commit / replan) instead of burning tokens.
TOOL_LOOP_STALL_LIMIT = 2
# Pure-readonly polling gets a higher runway (dogfood 2026-07-24: 61 stalls
# were mostly get_tasks/list_files). Failed/empty rounds still use limit=2.
TOOL_LOOP_READONLY_STALL_LIMIT = 8

MAX_TOOLS_PER_ROUND = 5
"""单轮工具调用数上限。对齐 Elixir streamer.ex:488。"""

EMPTY_RESPONSE_MAX_RETRIES = 3
"""空响应重试上限。契约 01: 最多 3 次。"""

EMPTY_RESPONSE_BACKOFF_MS = [5_000, 15_000, 45_000]
"""空响应退避序列（5s/15s/45s）。契约 01。"""

NO_TEXT_ROUNDS_THRESHOLD = 3
"""连续无文字轮次阈值: 3 轮后注入系统提示。"""

TRUNCATED_TOOL_CALL_ROUNDS_LIMIT = 3
"""连续「tool_call arguments 截断」轮上限（TEST_DSH_16 实证）。

SSE 提前断流（网关丢 response.completed，finish=None）时 tool_call
arguments 只收到半截 JSON。畸形调用进历史回传 → 网关 400
"`arguments` must be valid JSON" 杀死整个 turn。丢弃畸形 + 注入提示
让模型重发；连续 N 轮仍畸形说明链路持续劣化，优雅收口保产出。"""

NO_TEXT_HINT_MAX = 5
"""无文字提示注入上限: 超过 5 次后强制结束 tool loop 走总结。

设计意图 (project_memory):
- 连续 3 轮只调工具不说话 → 第 1 次注入提示，计数重置
- 重复 5 次（共 ~18 轮）→ 第 5 次注入触发 break，强制走 _make_max_rounds_summary
- 给 executor 更多空间完成多文件写入（如初始化项目骨架需 10+ write_file）
- 仍可避免卡死的 agent 空转到 60/80 硬上限
"""

DEFAULT_PLACEHOLDER = "好的，开始处理。\n"
"""默认占位文本（UI 提示，不计为真实输出）。"""

MID_ROUND_REMINDER_RATIO = 0.8
"""中轮提醒注入时机: 80% 轮次时。"""

SAFETY_BUFFER_TOKENS = 20_000
"""上下文溢出检查的安全缓冲。

覆盖未计量开销：工具定义 JSON Schema（15-25K tokens）、system prompt 框架文本等。
旧值 4K 远不够，导致 token 估算认为还有空间但实际 API 已超限。
"""

# Hard trim is an API safety net near the true usable input ceiling.
# Soft compaction (COMPACTION_TRIGGER_RATIO=0.50) is a separate product policy
# that summarizes old turns earlier; do NOT conflate the two.
# Leave a small headroom so one large tool result does not immediately 400.
CONTEXT_TRIM_TRIGGER_RATIO = 0.95
"""输入预算占用达到该比例时才硬截断历史（保留 system 头 + 最近 turn）。"""

CONTEXT_TRIM_RETAIN_RATIO = 0.70
"""硬截断的目标保留线：裁到 usable × 此值，而非触发线 0.95。

P1-1 (s3-clone_26): 从 0.85 拉宽至 0.70，与触发线之间留 25% 滞回带——避免
上下文贴近上限时每隔几步就重剪前缀打碎 KV 缓存（opencode 历史改写滞回口径）。
"""

# P0-1（2026-12-27，对齐 DSH compaction-trigger-without-output-reservation）：
# 压线触发点改为 floor(min(W * 0.90, W - 32_768))，不再整块扣除 max_output；
# 请求侧靠 llm/output_cap.fit_output_cap 动态拟合 max_tokens，压低后若撞 length
# 仅触发一次压缩重发。
WORKING_SET_PRESSURE_RATIO = 0.90
"""循环内工作集压力线比例（对齐 DSH 0.90 × effective_window，上限 W - 32_768）。"""

PRESSURE_COMPACTION_MAX_FAILURES = 2
"""P0-2（对齐 DSH index.ts:366-392）：同一 (agent, model) 压线压缩连续失败
达此次数后暂停步边界压线检查（体积超限 Failure 1 次即暂停），直到模型切换或
一次压缩成功。"""

WORKING_SET_MIN_HEAD_RATIO = 0.125
"""可摘要头的最小体积（相对 `retain_at`）：`max(2_048, retain_at × 本值)`。

P0-4（TEST_DSH_94）：实测 103 次摘要的输入中位数只有 36 token —— 头太小，
摘要出来必然比头本身长，付了钱还把上下文变大。低于此线直接不摘要。
"""

WORKING_SET_MIN_HEAD_FLOOR = 2_048
"""最小头阈值下限（token）。"""

WORKING_SET_RETAIN_RATIO = 0.16
"""压力压缩后从尾按 token 保留的原文比例（滞回，避免每步都压）。"""

WORKING_SET_CHECKPOINT_MARKER = "[Working-set checkpoint]"
"""循环内摘要节点标记。不要用跨回合 SUMMARY_MARKER，以免写入 compacted_prefix。"""

OUTPUT_TOKEN_GLOBAL_CAP = 32_000
"""非 reasoning 模型的 max_tokens 全局上限。"""

# ── N3 批28-1 施工1（2026-10-08）：finish=length 分类恢复 ────────────
# 病灶（第六轮实锤）：模型烧满输出上限（Robert 两次 out=128000、各
# 20-21.5 分钟）后 run 直接收口，下个 run 从头再来（跨 run 重读税）。
# 修法对齐 pi（agent-session.ts:2936-2955 / overflow.ts:179
# isRecoverableLength）：length 不走 error 整杀，而是同 run 内做恰好
# 一次恢复（最小形态：截断本轮 assistant 输出 + 注入 [OUTPUT TRUNCATED]
# 重问一轮）；第二次 length ⇒ interrupted/budget 型终态收口，不再重试；
# 正常轮（非 length）复位恢复旗标。
OUTPUT_LENGTH_TRUNCATED_CODE = "output_length_truncated"
"""finish_reason=length 的稳定分类码（非 error/PermanentError —— run 不因
烧满输出上限走 error 路径；下游按码机检：恢复/终态两形态都随行）。"""

LENGTH_RECOVERY_KEEP_CHARS = 8_000
"""length 恢复重问时本轮 assistant 输出保留的尾部字符数（正文与 thinking
同帽）。pi 形态是 compact-and-retry（LLM 摘要压缩）；本最小形态用机械
尾部截断 —— 不再续写上一段叙述，只保留最近的连续性锚点。"""

OUTPUT_TRUNCATED_HINT = (
    "[OUTPUT TRUNCATED] 上一输出撞输出上限被截断（finish_reason=length）。"
    "不要继续上一段叙述：立即基于已保留的内容给出精简结论/下一步行动，"
    "停止输出时自然收尾。"
)
"""length 恢复重问提示（只进请求副本，不落持久化历史 —— 与 pacing/
[WALL APPROACHING] 等瞬态提示同纪律）。"""

# ── N3 批28-1 施工2（2026-10-08）：abort 信号管道 ───────────────────
# 抄 pi（openai-completions.ts:371/688/718）：signal 全 API 层透传，abort
# 时 stopReason="aborted" 而非 error —— 下游可区分「人为掐」与「真失败」。
# 我们的 httpx 层是同步线程 + queue 事件泵（Windows 上 CancelledError 掐
# 不断 socket read），故落地为：模块级注册表（abort_source.py）+ 请求循环
# 周期检查（每 chunk + 2s 心动 poller），置位 ⇒ 主动关 client 断流 +
# 归类 aborted（run 走 interrupted 语义而非 error）。本件只做机制不接
# 检测器（批28-2 的失控流检测器经 abort_stream 掐流）。
ABORT_POLL_S = 2.0
"""abort 源心动检查间隔（秒）：静默流（无 chunk）时唯一的掐流时钟。"""

ABORTED_STOP_REASON = "aborted"
"""人为掐流的 finish_reason 分类（对齐 pi stopReason="aborted" 语义）。"""

# ── P0-3（2026-12-27）：流式工具调用 Finalize 严格白名单（对齐 opencode 132d6f2c8）──
# 仅当流以明确允许工具完成的终态收尾时，才允许把 tool_calls 送入执行器；
# 其余终态（length / content_filter / pause_turn / refusal / error /
# schema_enforcement_failed / None / 未知值）一律丢弃 tool_calls，杜绝半截或
# 被中断响应的工具调用漏网执行。
FINALIZABLE_TOOL_FINISH_REASONS: frozenset[str] = frozenset({
    "stop",
    "tool_calls",
    "tool_use",
    "function_call",
})

SCHEMA_ENFORCEMENT_FAILED_REASON = "schema_enforcement_failed"
"""Anthropic/Claude strict tool 语法约束解码失败 stop_reason（可重试 + 闩锁降级）。"""

PAUSE_TURN_REASON = "pause_turn"
"""Anthropic pause_turn 终态（不可映射为 stop，不可放行未闭合工具调用）。"""


def can_finalize_tools(finish_reason: str | None) -> bool:
    """仅当 finish_reason 落在显式白名单时允许 finalize 并执行 tool_calls。"""
    if not finish_reason or not isinstance(finish_reason, str):
        return False
    return finish_reason in FINALIZABLE_TOOL_FINISH_REASONS

def continue_sentinel_text() -> str:
    """T16 三期：续跑哨兵的挂起话术按模式分流（auto 下 commit_turn 已下架）。

    ⚠ 哨兵文本进入请求前缀（cache key）：任何需要复刻主链路 wire 形状的
    调用方**必须**同源调用本函数，勿各写一份文案（P1-3 教训）。

    批26-A（回合收尾契约设计收敛）：auto 分支文案改为**形状真实**的机械
    续跑陈述 —— 旧文案「The platform treats your work as still open, so
    you are woken again to continue」是**状态盲**的断言：模型刚执行完
    wait_on（合法停泊）后的必然续跑轮里，这句话与 DB 事实（wait 契约有
    效/义务空）直接矛盾，模型既不能重登记（回执禁止重复 wait_on）、又不
    被给出生路 ⇒ 在「如何结束回合」决策点上打转（Emitting 循环，单响应
    烧满 128k 输出预算）。新文案：① 只陈述机械事实（尾非 user ⇒ 平台补
    静态 user 尾）；② 明确「这不代表你的工作未收口」；③ 给出与停泊状态
    无关的确定出口 —— 有余步就继续；已停泊/无事就输出收尾文本并停止
    （平台自动收口）。legacy 分支逐字节不动（兼容约束：commit_turn 在
    legacy 仍是合法出口信号，其 wire 形态不变）。
    """
    from hiveweave.config import turn_exit_mode

    if turn_exit_mode() == "auto":
        return (
            "[HiveWeave runtime] Mechanical continuation, not a new human "
            "instruction: the request did not end with a user message (your "
            "previous message ended with tool output), so the platform "
            "appended this static tail. This does NOT mean your work is "
            "unresolved. Consume the tool results above — if outstanding "
            "steps remain, continue them; if you have already parked "
            "(wait_on registered) or nothing is outstanding, reply with "
            "your closing message and then stop (the platform auto-closes "
            "the turn when you stop; commit_turn is delisted in this mode). "
            "To park a still-open wait: "
            'wait_on(refs=[{"kind": "task|agent|fact|user", "ref": "<id>"}]).'
        )
    return (
        "[HiveWeave runtime] Re-invoking this turn: the request did not end with a "
        "user message (usually after tool/assistant output). The platform treats "
        "your work as still open, so you are woken again to continue — finish "
        "outstanding steps or commit_turn. This is not a new human instruction."
    )


CONTINUE_SENTINEL = (
    "[HiveWeave runtime] Re-invoking this turn: the request did not end with a "
    "user message (usually after tool/assistant output). The platform treats "
    "your work as still open, so you are woken again to continue — finish "
    "outstanding steps or commit_turn. This is not a new human instruction."
)
"""legacy 文案（保留兼容旧导入）。live wire 请用 :func:`continue_sentinel_text`。

Dual purpose:
1. Gateway FIX(gateway-tool-id-400): trailing non-user history can 400; a
   static user tail skips that check (see ``_stream_single_round``).
2. Model clarity: explain *why* this invocation exists so the agent does not
   invent a human ``(continue)`` / user wake. Content must stay constant.
"""

TOTAL_TIMEOUT_S = float(
    _os.environ.get("HIVEWEAVE_STREAM_TOTAL_TIMEOUT_S", "540") or "540"
)
"""软预算切片（秒）。有工具/流式活动时续命，见 ``HARD_TOTAL_TIMEOUT_S``。

可通过 env ``HIVEWEAVE_STREAM_TOTAL_TIMEOUT_S`` 覆盖（默认 540）。

TEST21 M4: 不再用这一值对整段 tool loop 做硬杀；活跃长 turn 在硬上限内
续命，耗尽时优雅收口（保留 tool 产出）而非裸 ValueError。
"""

HARD_TOTAL_TIMEOUT_S = float(
    _os.environ.get("HIVEWEAVE_STREAM_HARD_TIMEOUT_S", "570") or "570"
)
"""Turn 绝对硬上限（秒），须 < agent 侧墙钟天花板（默认 600s，见下）。

可通过 env ``HIVEWEAVE_STREAM_HARD_TIMEOUT_S`` 覆盖（默认 570）。长 turn
场景（如近似无限 turn：set 30min 左右）同步放大
``HIVEWEAVE_STREAM_AGENT_CEILING_S`` 即可，两值只受结构断言约束（见下）。
"""

# 结构约束的「天花板」：agent 层的墙钟（_start_safety_timer 已是 no-op，
# 墙钟全在 streamer 预算）曾以 600s 硬杀；该约束随定时器退役而陈旧化，
# 现改为 env 可调天花板，仅作「HARD 必须留余量」的断言参照。
AGENT_SAFETY_CEILING_S = float(
    _os.environ.get("HIVEWEAVE_STREAM_AGENT_CEILING_S", "600") or "600"
)
"""墙钟天花板（秒）：HARD_TOTAL_TIMEOUT_S 必须严格小于它。

默认 600（历史 SAFETY 语义）；近似无限 turn（如 30min）建议
HARD=1710 / CEILING=1800（.env 已配）。
"""

ACTIVITY_EXTEND_S = float(
    _os.environ.get("HIVEWEAVE_STREAM_ACTIVITY_EXTEND_S", "180") or "180"
)
"""每次有进展的工具轮后，软预算续命这么多秒（不超过硬上限）。"""

# ── 硬截止结构性执行（2026-08-07 slack-clone 压测根因修复）────────
# 根因：HARD_TOTAL_TIMEOUT_S 此前只在 tool_loop 轮次【之间】检查，而单轮
# 时长无界 —— 一次 LLM 流式（有事件就续命，思考模型可流数分钟）+ 一批并行
# 工具（bash 120s / question 200s；spawn_subagent 已改为 off-turn 立即返回）。在 t≈560s 进入一轮可冲到
# 700s+，越过 agent SAFETY_TIMEOUT(600s) 被整体 cancel（run interrupted →
# 90s 冷却 → resume 重建上下文）。实测 Aria 两次 run 在恰好 600s 被杀，
# 且所有长 turn 都贴着 570~600s 边缘运行。HARD↔天花板 仅 30s 默认余量
# （实际余量 = AGENT_SAFETY_CEILING_S − HARD，动态），远小于
# 单轮最坏时长 —— 只靠轮间检查，「HARD < 天花板」是统计成立而非结构成立。
# 以下三个闸口把硬截止变成结构保证：streamer 承诺在 HARD 之前返回。
MIN_ROUND_BUDGET_S = float(
    _os.environ.get("HIVEWEAVE_STREAM_MIN_ROUND_BUDGET_S", "120") or "120"
)
"""开启新一轮 LLM 请求所需的最低剩余硬预算（秒）。

剩余预算低于此值不再开新轮，直接走预算耗尽优雅收口（产出保留）。
依据：思考模型首 chunk 可达 FIRST_CHUNK_TIMEOUT_S(90s)，剩余预算买不起
一轮有意义产出时开新轮只会被中途切断，白烧 token。"""

TURN_STREAM_CUT_GRACE_S = float(
    _os.environ.get("HIVEWEAVE_STREAM_CUT_GRACE_S", "20") or "20"
)
"""流式中途预算切断提前量（秒）：读到 hard_deadline − 本值即收口。

保留已累积文本、丢弃不完整 tool_calls（同 finish_reason=length 语义），
留出 merge/记账/返回时间。必须 < HARD↔SAFETY 的 30s 余量。"""

MIN_TOOL_BUDGET_S = float(
    _os.environ.get("HIVEWEAVE_STREAM_MIN_TOOL_BUDGET_S", "15") or "15"
)
"""执行工具批所需的最低剩余预算（秒）。低于此值跳过执行直接优雅收口 —
即便执行也会被预算帽压到近乎立即超时，产出的错误结果只会再烧一轮 LLM。
被丢弃的本批 tool_calls 由下次唤醒重新发起，无副作用。"""

TOOL_BUDGET_GRACE_S = float(
    _os.environ.get("HIVEWEAVE_STREAM_TOOL_GRACE_S", "15") or "15"
)
"""工具批执行后的记账/返回预留（秒）。工具实际超时帽 = 剩余硬预算 − 本值。"""

SUMMARY_MIN_BUDGET_S = float(
    _os.environ.get("HIVEWEAVE_STREAM_SUMMARY_MIN_BUDGET_S", "45") or "45"
)
"""强制收尾总结调用（stall/no_text/max_rounds 的非流式总结）所需的最低
剩余预算（秒）。低于此值跳过总结 LLM 调用直接走 fallback 文案 —— 总结
调用 read 超时 95s，无帽可在 t≈560s 触发时冲过 HARD 直至 SAFETY 强杀，
把三道闸口建立的结构保证打穿（2026-08-08 多子代审计发现）。"""

# ── 结构约束断言：env 误配直接 import 失败，不许静默破坏 ──────────
# 「HARD < 天花板」「切断提前量 < 余量」是本文件的结构性承诺；
# 只靠注释约束会被 env 覆盖静默击穿（审计 2026-08-08）。
# 注意：余量不是常量 30s，而是 CEILING − HARD（HARD/CEILING 本身 env
# 可调）——断言必须引用实际余量，否则 HARD=CEILING−10 时 grace 落在
# 天花板之后，assert 全绿但结构保证已击穿（审计 2026-08-08 P2）。
assert HARD_TOTAL_TIMEOUT_S < AGENT_SAFETY_CEILING_S, (
    "HARD_TOTAL_TIMEOUT_S 必须 < AGENT_SAFETY_CEILING_S，"
    "否则轮间硬检查失去意义"
)
assert 0 < TURN_STREAM_CUT_GRACE_S < AGENT_SAFETY_CEILING_S - HARD_TOTAL_TIMEOUT_S, (
    "TURN_STREAM_CUT_GRACE_S 必须为正且 < 硬上限↔天花板 的实际余量 "
    "(AGENT_SAFETY_CEILING_S - HARD_TOTAL_TIMEOUT_S)"
)
assert 0 < MIN_ROUND_BUDGET_S < HARD_TOTAL_TIMEOUT_S, (
    "MIN_ROUND_BUDGET_S 必须在 (0, HARD) 内 —— ≥HARD 轮闸门恒关、"
    "<=0 闸门失效"
)
assert MIN_TOOL_BUDGET_S > 0 and TOOL_BUDGET_GRACE_S > 0
# context.py wait_s = max(5.0, remain − 5.0) 要求总结闸口 ≥10s，
# 否则 floor 5s 与「截止前留 5s 记账」无法同时成立（审计 2026-08-08 P2）。
assert SUMMARY_MIN_BUDGET_S >= 10.0, (
    "SUMMARY_MIN_BUDGET_S 必须 >= 10s（总结等待钳制的双 5s 预留）"
)

# ── 疏通层：预算可见性（2026-08-08）────────────────────────────────
# 三道闸口是堵截兜底；疏通层的职责是让 agent 在撞闸【之前】就能自我
# pacing。此前 agent 对 turn 预算完全盲视，直到软截止（~95% 处）才收到
# 唯一一次提示 —— 长 turn 里启动全量测试/大重构等重型操作纯属不知情。
# 剩余硬预算首次低于本阈值时注入一次温和提示，把「规划收口」的决策权
# 提前交还给 agent（疏通），闸口只在它不收口时才动手（堵截兜底）。
BUDGET_PACING_HINT_S = float(
    _os.environ.get("HIVEWEAVE_STREAM_PACING_HINT_S", "300") or "300"
)
"""预算 pacing 提示的剩余阈值（秒）。默认 300 ≈ 硬预算一半，一次性注入。"""

assert 0 < BUDGET_PACING_HINT_S < HARD_TOTAL_TIMEOUT_S, (
    "BUDGET_PACING_HINT_S 必须在 (0, HARD) 内 —— >=HARD 每个 turn 第 2 轮"
    "起就注入提示，纯白烧 token"
)

WALL_APPROACH_PCT = float(
    _os.environ.get("HIVEWEAVE_STREAM_WALL_APPROACH_PCT", "0.85") or "0.85"
)
"""墙前收口提示阈值：累计墙钟走过硬预算该比例即注入一次
``[WALL APPROACHING]`` 收口提示（批25 修复1a，2026-10-05 钦定）。

与 ``FORCE_COMMIT_WALL_PCT``（legacy E14 疏导线，恰好同为 0.85）语义
不同、互不引用：E14 是**回合预算**疏导（auto 下退役），本阈值是**绝对
请求墙**的安全疏导 —— auto 模式下 tool_loop 不武装 hard_deadline，但
core.py 外层 ``wait_for(HARD+30)`` 仍会在 ~1740s 整杀 run ⇒ A 桶实测
33+10 条 run 全灭于该墙、下个 run 从头再来。提示 auto 与 legacy 都注入；
``HARD_TOTAL_TIMEOUT_S`` 本身不动（分段疏导，不是提墙）。"""

assert 0 < WALL_APPROACH_PCT < 1, (
    "WALL_APPROACH_PCT 必须在 (0,1) 内 —— >=1 永不触发、<=0 第 2 轮起"
    "每轮都注入"
)

FIRST_CHUNK_TIMEOUT_S = 90.0
"""首 chunk 超时（TS 防线②，thinking 模型首 token 可能 60-90s）。"""

IDLE_TIMEOUT_S = float(
    _os.environ.get("HIVEWEAVE_STREAM_IDLE_TIMEOUT_S", "150") or "150"
)
"""后续 chunk 空闲看门狗（默认 150s，2026-09-08 46/11 #2 重审上调）。

历史三档：300s（42 轮前）→ 75s（42 轮 P1-7：429 风暴期一条已开口的流
静默判死要等 5min，单次检测烧满 5min，全场实测 100min 空窗/9 次）→
150s（本次）。再上调理由：当年风暴经济学已变——主循环上游重试缝
（6219cb3）+ 退避/熔断在库，判死后重试已是常态路径，75s 对中转/弱网
下的健康慢流误杀率偏高（46/11 #2 idle 死亡 4/11）；而 DSH 默认 300s
不适配本平台多 agent 并发（52 项目级）——僵尸检测代价按 agent 数放大，
且「必须显著低于 STREAMING_ZOMBIE_TIMEOUT_MS（默认 300s）」的既有约束
会把改动级联到 orphan 扫描。150s = 误杀耐心翻倍、socket read
（idle+30=180s）自动跟涨、对 zombie 层仍留 120s 余量。首 token 前的
思考等待仍由 FIRST_CHUNK_TIMEOUT_S(90s) 单独承担。到点语义不变
（判死 → 既有重试/收口接管），只调阈值。两层机制勿混。"""

# Socket read must outlive the idle watchdog so httpx does not kill first.
# （read 同时覆盖「等响应头」阶段 —— httpx 把响应头接收也计入 read timeout。）
STREAM_SOCKET_READ_TIMEOUT_S = IDLE_TIMEOUT_S + 30.0

# ── T3'（TEST_DSH_78）：pre-first-chunk 悬挂逃逸看门狗 ────────────────
# 事故形态：首轮 kickoff 请求已发、上游（longcat）一个 chunk 都不来、悬挂
# 11 分钟（llm_start/llm_queue/流事件全零、interrupt note="request started
# but zero chunks arrived"）。根因：FIRST_CHUNK/IDLE/PING 三层守卫全是
# **单次尝试**语义 —— RetryableError 重试链的**总墙钟**无人负责，
# 90s × MAX_RETRIES(5) + 退避可合法拉到 8-11 分钟。
# 修法：单次请求（含其全部重试/退避/排队）武装一个绝对零输出 deadline，
# 只认上游真实字节续命；到点 PermanentError(first_byte_total_timeout)，
# 走 run 级收口，不再重试。实现见 http_stream._stream_single_round /
# _do_streaming_request（budget_deadline 同款 min() 进 wait_s）。
FIRST_BYTE_TOTAL_CAP_S = float(
    _os.environ.get("HIVEWEAVE_LLM_FIRST_BYTE_TOTAL_CAP_S", "300") or "300"
)
"""零输出总帽（秒）：从单次请求武装点到首个真实上游 SSE 字节的墙钟上限
（跨该请求的全部重试/退避/排队等待）。

- 起算点：``_stream_single_round`` 进入 ``with_retry`` 之前（一次武装）。
- 续命条件：**只认上游真实 SSE 字节** —— 首个解析事件到达即溶解（跨重试
  永久生效，此后由既有 IDLE 层接管）；内部控制事件（llm_queue ping、
  attempt 切换、退避 sleep）**不续命**（sleep 期间同样无字节，计入墙钟）。
- 与 ``budget_deadline``（turn 硬预算，570s 级、有进展即续命）是两条独立
  绝对线：SSE wait 取两者 min；budget 到点 = 优雅切断（保已收文本），
  本帽到点 = PermanentError（明确「上游零输出总超时」）。
- 默认 300 对齐 DSH/pi/opencode 三仓；env
  ``HIVEWEAVE_LLM_FIRST_BYTE_TOTAL_CAP_S`` 可调。
"""

FIRST_BYTE_TOTAL_TIMEOUT_ERROR_CODE = "first_byte_total_timeout"
"""零输出总帽到点的稳定错误码（PermanentError 随行，供观测/收口按码消费）。"""

TURN_TOTAL_TIMEOUT_ERROR_CODE = "turn_total_timeout"
"""整轮兜底总超时（外层 wait_for，``timeout_kind='turn'``）的稳定错误码。

P0-2（qoder 双项目报告）：总超时此前被转成裸 error result，下游
with_retry / 熔断器 / T34 failover 全都看不见 → 不进重试、不上报、
不换模型（实测 13,125 次调用仅 5 次 failover）。归因修复 = 把总超时
按「上游级失败」喂三处闸门（``http_stream._feed_turn_total_timeout_gates``），
熔断器 ``last_error_code`` 与 error result 都带本码，供机检消费。
与 T3' 的 ``first_byte_total_timeout``（单请求零输出帽，语义不动）、
工具自身超时（``timeout_kind='command'``）三者互斥。"""

TURN_BUDGET_EXHAUSTED_ERROR_CODE = "turn_budget_exhausted"
"""回合预算耗尽（同一堵外层墙，但**归因是平台侧预算**，不是上游故障）。

P0-3（TEST_DSH_93）：1710s 墙每次都被写成「请求总超时」，于是
``recovery.py`` 把它计进上游超时 streak、连续 2 次就停泊 —— 而真相是
平台自己的回合预算到点。判据拆分：
- ``turn_total_timeout``：**历史码**（旧进程/旧行），读侧仍需兼容；
- ``turn_budget_exhausted``：新写入口一律用本码，模型可见文案同步改
  「回合预算耗尽（turn budget）」。两者同墙同因，读侧按集合处理。"""

STREAM_NO_TERMINATOR_ERROR_CODE = "stream_no_terminator"
"""SSE 传输正常关闭但从未见到终止事件（message_stop/finish/[DONE]）的
稳定错误码（RetryableError 随行，对齐 pi「ended without message_stop」
先例 —— 截断流不许当成功返回）。"""

# ── httpx 超时四元组（T3' #2）────────────────────────────────────────
# 四项必须显式齐全（httpx.Timeout 单标量=四项同值，显式四元组防漂移）。
# read 必须覆盖「等响应头」阶段（httpx 将响应头接收计入 read timeout），
# 且 socket read 必须活得比 idle 看门狗久（否则 httpx 先杀，归因失真）。
# write 原为 10s：大上下文请求体（MB 级 JSON）在弱网上行可被误杀 → 60s。
# pool 原为 10s：语义是「等连接池借出」，60s 与 connect 同量级更稳。
STREAM_SOCKET_CONNECT_TIMEOUT_S = 10.0
STREAM_SOCKET_WRITE_TIMEOUT_S = 60.0
STREAM_SOCKET_POOL_TIMEOUT_S = 60.0

LLM_QUEUE_PING_S = 15.0
"""While waiting for the global LLM semaphore, fire ``llm_queue`` this often
so zombie sweep does not treat a healthy waiter as a silent stream.
Must stay well below ``STREAMING_ZOMBIE_TIMEOUT_MS`` (default 5 min).
"""


def stream_chunk_wait_s(*, got_event: bool) -> float:
    """Seconds to wait for the next SSE event (first chunk vs idle)."""
    return FIRST_CHUNK_TIMEOUT_S if not got_event else IDLE_TIMEOUT_S

assert FIRST_BYTE_TOTAL_CAP_S > 0, (
    "FIRST_BYTE_TOTAL_CAP_S 必须为正 —— <=0 会让零输出帽立即触发"
)

# ── Bug B fix: 全局 LLM 并发控制 ───────────────────────────
# 防止多 agent 同时打 LLM API 超过 provider 并发限制（默认 8）。
# Semaphore 在 HTTP 请求级别获取/释放，tool 执行期间不占槽。
# `or "8"` 不可省：`HIVEWEAVE_LLM_MAX_CONCURRENT=`（空值）时 `.get` 返回 `""`
# 而非默认值 ⇒ `int("")` 在 **import 期**抛 ValueError ⇒ 后端根本起不来。
# 本文件其余 11 处 env 读取都用 `or "N"` 兜空值，此处曾漏。
_LLM_MAX_CONCURRENT = int(
    _os.environ.get("HIVEWEAVE_LLM_MAX_CONCURRENT", "8") or "8"
)

#: 公开别名（`effective_budget()` / 冒烟断言 / 运维都要读它）。
#:
#: 为什么不直接改私有名：`_LLM_MAX_CONCURRENT` 已被 `llm/streamer/__init__.py`
#: 再导出、且下游有 `from ... import _LLM_MAX_CONCURRENT` 的既有引用。加 alias
#: 而非改名，是「先给它一等可读出口」而不制造一处沉默的行为变化
#: （DSH `AGENTS.md:118`「No hardcoded tunables in plugins」）。
#:
#: ⚠️ 该值曾**从未生效**：`llm/streamer/__init__.py:18-20` 自陈
#: `LLM_MAX_CONCURRENT=12` 未被读到 ⇒ 13 次 hard timeout 烧掉约 123.5 分钟
#:（≈总墙钟 40%）。独立失败面（吞吐/限流）、无结构断言覆盖 ——
#: 故必须进 `effective_budget()` 并**在冒烟里按键级断言**。
LLM_MAX_CONCURRENT = _LLM_MAX_CONCURRENT

_LLM_SEMAPHORE: asyncio.Semaphore | None = None


def _get_llm_semaphore() -> asyncio.Semaphore:
    """Lazy-init global LLM semaphore (must be created inside event loop)."""
    global _LLM_SEMAPHORE
    if _LLM_SEMAPHORE is None:
        _LLM_SEMAPHORE = asyncio.Semaphore(_LLM_MAX_CONCURRENT)
    return _LLM_SEMAPHORE

TOOL_EXECUTION_TIMEOUT_S = 120.0
"""Legacy default. Streamer no longer wraps undeclared tools in this wait_for.
Declared budgets live in ``hiveweave.tools.timeout_policy.DECLARED_TIMEOUT_S``.
"""

# question waits on human answer (QUESTION_TIMEOUT_S=180) — must outlive that.
_QUESTION_TOOL_TIMEOUT_S = 200.0

# spawn_subagent returns immediately (off-turn job).
_SUBAGENT_TOOL_TIMEOUT_S = TOOL_EXECUTION_TIMEOUT_S

