"""Agent — single agent asyncio task with state machine (契约 04).

核心状态机: idle → processing → idle

关键流程:
1. chat(): 检查 busy/paused → 构建 messages → 启动 LLM task（无整轮墙钟）
2. _run_llm(): LLM 调用 + tool loop + 空响应重试
3. _handle_completion(): 保存消息 + 标记 inbox 已读 + 自检 re-trigger
4. _handle_empty_response(): 退避重试 [5s, 15s, 45s]，超限升级上级
5. _handle_safety_timeout(): 卡住中的流 / 调用预算耗尽时的恢复账（不是 10 分钟墙钟）
6. cancel(): 取消当前 LLM task → 清理 → 重置 idle

消息布局（DeepSeek 前缀缓存友好）:
  [System 1: identity_prompt]        ← 静态，不随轮次变化
  [System: compacted_prefix]         ← 压缩摘要（如果有）
  [history...]                       ← 对话历史
  [System 2: context_prompt]         ← 动态，每轮重建
  [user message]                     ← 当前用户消息

移植自 Elixir agent.ex (909 行 GenServer)。
"""

from __future__ import annotations

import asyncio
import json
import os
import time
import random

import structlog

from hiveweave.conversation.store import conversation_store
from hiveweave.db import meta as meta_db
from hiveweave.llm.retry import (
    UPSTREAM_STREAM_ERROR_KEYWORDS as _UPSTREAM_KEYWORDS_FROM_RETRY,
    compute_backoff,
    is_stream_idle_exhausted,
)
# ── 跨组契约（组3）：上游死亡判定 ────────────────────────────────────
# 契约：is_upstream_death(err) 覆盖 PermanentError(status=403) / 含
# "RegionError" / 含 UPSTREAM_BREAKER_MARKER / 5xx 重试耗尽（TEST_DSH_63
# 批3 组4 的 durable 重醒以此判定）。组3 落地前走开发期桩 —— 到达
# _handle_error 的 5xx 必然已在 llm/retry HTTP 层重试耗尽，故桩把 5xx 一并
# 认死；429 不认（rate-limit 有专属治理路径，重试未必必败）。组3 集成后
# import 成功即自动切换真实现，桩成为死代码（测试 monkeypatch 模块级名字
# `hiveweave.agents.agent.is_upstream_death` 对两态同样有效）。
try:  # 组3 正式实现
    from hiveweave.llm.retry import (  # type: ignore[attr-defined]
        UPSTREAM_BREAKER_MARKER,
        is_upstream_death,
    )
except ImportError:  # 开发期桩（组3 落地前）
    UPSTREAM_BREAKER_MARKER = "__UPSTREAM_BREAKER__"  # type: ignore[assignment]

    def is_upstream_death(err: BaseException | None) -> bool:  # type: ignore[misc]
        status = getattr(err, "status", None)
        try:
            status_i = int(status) if status is not None else None
        except (TypeError, ValueError):
            status_i = None
        if status_i == 403 or (status_i is not None and 500 <= status_i <= 599):
            return True
        text = str(err or "")
        return "RegionError" in text or UPSTREAM_BREAKER_MARKER in text


from hiveweave.llm.streamer import Streamer
from hiveweave.prompts.context import build_context_prompt
from hiveweave.prompts.identity import build_identity_prompt, resolve_prompt_role_type
# 会务 hold 卡口（规格 §hold：Agent.chat / _drain_message_queue 两处）
from hiveweave.services.meetings import hold as meeting_hold
from hiveweave.services.approval import approval_service
from hiveweave.services.charter import charter_service
from hiveweave.services.chat_message import ChatMessageService
from hiveweave.services.crash_loop import crash_loop_guard_enabled, crash_loop_max
from hiveweave.services.inbox import InboxService
from hiveweave.services.memory import MemoryService
from hiveweave.services.model import ModelService, NoModelConfiguredError
from hiveweave.services.org import OrgService
from hiveweave.services.permission import permission_service
from hiveweave.services.skill_registry import SkillRegistryService
from hiveweave.services.system_state import system_state
from hiveweave.services.token_meter import token_meter
from hiveweave.services.work_log import WorkLogService
from hiveweave.util.async_tasks import spawn_background_task
from hiveweave.tools.executor import ToolExecutor

log = structlog.get_logger(__name__)


# P1/P1b split — re-export so `from hiveweave.agents.agent import …` keeps working
from hiveweave.agents.constants import (  # noqa: F401
    SAFETY_TIMEOUT_MS,
    EMPTY_RETRY_DELAYS,
    MAX_EMPTY_RETRIES,
    TRIGGER_DELAY_MS,
    SELF_RETRIGGER_DELAY_MS,
    TIMEOUT_RESUME_COOLDOWN_S,
    ERROR_RESUME_COOLDOWN_S,
    RATE_LIMIT_RESUME_COOLDOWN_S,
    RATE_LIMIT_SOFT_MAX_S,
    RATE_LIMIT_BACKOFF_STEPS_S,
    RATE_LIMIT_SOFT_STREAK_ESCALATE,
    STALL_BREAK_WINDOW_MS,
    STALL_BREAK_PARK_THRESHOLD,
    STALL_BREAK_RECENT_OK_MS,
    DEFAULT_MAX_TOOL_ROUNDS,
)
from hiveweave.agents.types import (  # noqa: F401
    AgentState,
    StatusCallback,
    StreamEventCallback,
)
from hiveweave.agents.helpers.rate_limit import (  # noqa: F401
    is_balance_error,
    is_rate_limit_error,
)
from hiveweave.agents.helpers.stall import (  # noqa: F401
    _stall_break_ledger,
    _turn_has_substantial_progress,
    _recent_successful_run_ms,
)
from hiveweave.agents.helpers.tools_def import (  # noqa: F401
    _build_tool_definitions,
    _short_hash,
)
from hiveweave.agents import streaming as _agent_streaming
from hiveweave.agents import watcher as _agent_watcher
from hiveweave.agents import completion as _agent_completion
from hiveweave.agents import recovery as _agent_recovery


#: 上游/环境类 stream error 关键字 —— #13 批 B（2026-09-18）起**收编**到
#: ``llm/retry.UPSTREAM_STREAM_ERROR_KEYWORDS``（唯一登记点，F9-C 治理：
#: 原 9 词本地表与 tools/subagent 的 14 词表是同族第 3 次复发；分层顾虑
#: 「agents 不依赖 tools 私有符号」随表移入 llm 层而消解）。主循环从 9 词
#: 扩到全量 —— rate limit / overloaded 等同为瞬态族，重试上限不变。
_MAIN_LOOP_UPSTREAM_KEYWORDS = _UPSTREAM_KEYWORDS_FROM_RETRY

#: 主循环上游类 stream error 每 turn 重试上限（审计 #8：1 次不够，
#: auto-retry 2 连败后仍可由既有的 429/5xx / 空响应路径接管）。
_MAIN_LOOP_STREAM_RETRIES = int(
    os.environ.get("HIVEWEAVE_MAIN_LOOP_STREAM_RETRIES", "2")
)

#: 平台→用户无 LLM 通告的**进程内幂等集**（issue-2 §4.1 修正③）。
#: 402 余额熔断天然只响一次；429 月额度没有这个天然性 —— 停车是「每次必败
#: 唤醒都重进」的（TEST_DSH_55 实测 `agent_waits.ref='quota_reset'` 24 行），
#: 不去重会给用户刷最多 24 条近重复消息。键形如
#: `platform-notice:quota:{project_id}:{reset_at_epoch}`，跨 agent 共享
#: （同一项目同一配额窗口只发一条）。DB 侧另有一层查重兜底（进程重启后
#: 仍不重复），此处是快路径。
_sent_platform_notices: set[str] = set()


def _cache_drifts_payload(probe: dict | None) -> str | None:
    """把探针 verdict 的漂移明细 + 归因观测位序列化成 `cache_drifts` 值。

    issue-5 §3.2 ④(b)：`first_mismatch_index` 必须随明细落库。为避免 schema
    迁移，直接放进既有的 `cache_drifts` JSON：`{"drifts": [...],
    "first_mismatch_index": N}`。
    L7-b（TEST_DSH_62 观测批）：`prev_dialog_len` / `dialog_len` / `gap_s`
    一并序列化 —— 机检判「末位单点 vs 中段改写」与缓存窗口是否过期需要
    这三个观测位，此前它们只在日志里。
    批 G P1-7④（2026-09-26）：补 pi cache-stats ``detectMiss`` 的两个归因
    观测位 —— `idle_ms`（同 agent 相邻两次请求间隔，gap_s×1000；报告实测
    「间隔 >60min 命中 0.25%」的判定就靠它）与 `model_changed`（换缓存域
    布尔，cold_start 里 no_baseline 与 model_changed 两因的分诊位）。
    **载荷何时非 None**：有漂移、或带 idle 归因（readout 产物恒带
    `model_changed`）——`prefix_stable`+零命中的 idle 归因此前因
    drifts 空被丢掉（正是要补的洞）。完全无观测（probe=None / 空跑）
    仍返回 None（保持"未确定"语义）。
    """
    probe = probe or {}
    drifts = probe.get("drifts") or []
    idle_ms = probe.get("idle_ms")
    model_changed = probe.get("model_changed")
    if not drifts and idle_ms is None and model_changed is None:
        return None
    return json.dumps(
        {
            "drifts": drifts,
            "first_mismatch_index": probe.get("first_mismatch_index"),
            "prev_dialog_len": probe.get("prev_dialog_len"),
            "dialog_len": probe.get("dialog_len"),
            "gap_s": probe.get("gap_s"),
            "idle_ms": idle_ms,
            "ttl_expired": probe.get("ttl_expired"),
            "model_changed": model_changed,
        },
        ensure_ascii=False,
    )


async def _flush_usage_at_loop_exit(agent: object, *, reason: str) -> None:
    """循环出口前把 sink 里「已推进但尚未落库」的 usage 交接给恢复路径落账。

    P1-6 / R11 补（TEST_DSH_50/51，2026-09-10）。交付后子代理审计发现的残留：
    修好「error 路径不再销毁 sink」之后，仍有三条出口没交接 ——
    `status == "error"` 的上游重试 `continue`、`status == "empty"` 的重试
    `continue` 与放弃 `break`。

    为什么必须交接：`agent._pending_usage` 是**跨 attempt** 的累积器（stream
    重试 / empty 重试共用同一个 sink）。这几条出口上，本轮推进 sink 的轮次
    既没有落库（`record_rounds` 只在拿到非空 `usage_rounds` 时才写），也不该
    被静默丢弃 —— 那些 LLM 调用**确实发生过、也确实计费**。不交接的后果：
      - 下一次成功 attempt 的 `clear()` 会把它们连带丢掉（**漏账**）；或
      - 在随后的 cancel / timeout 里与本轮混在一起落账（**错账**）。

    不变式：**凡推进 sink 却没落库的轮次，退出循环前必须先落账。**
    与 `_handle_error` / `handle_safety_timeout` / `handle_cancel` 三条恢复
    路径共用同一个 `_flush_pending_usage`（它落库后重建 sink，保证不残留）。

    best-effort：失败只记 warning，绝不因记账问题打断 turn 控制流。
    """
    try:
        await _agent_recovery._flush_pending_usage(agent, reason=reason)
    except Exception as e:  # noqa: BLE001
        log.warning(
            "usage_flush_on_loop_exit_failed",
            agent_id=getattr(agent, "id", None),
            reason=reason,
            error=str(e),
        )


def _is_upstream_stream_error(error_text: str, error_status: int | None = None) -> bool:
    """status=error 的 result 是否属上游/环境瞬断（可原样重试）。"""
    if error_status is not None:
        try:
            es = int(error_status)
        except (TypeError, ValueError):
            es = None
        if es is not None and es in {429, 500, 502, 503, 504, 529}:
            return True
    text = (error_text or "").strip().lower()
    if not text:
        return False
    return any(k in text for k in _MAIN_LOOP_UPSTREAM_KEYWORDS)


def _unwrap_user_envelope(message: str) -> str:
    """BUG-036 用户消息以 JSON 信封 {"from":"用户","content":...} 传入 chat()，
    但调用方落库的是纯文本 content。取出 content 供 busy 分支去重与兜底落库。
    仅当结构精确匹配信封时解包，普通文本 / trigger digest（非合法 JSON 或
    无该结构）原样返回，不误伤。"""
    if not isinstance(message, str):
        return message
    try:
        parsed = json.loads(message)
    except (ValueError, TypeError):
        return message
    if isinstance(parsed, dict) and parsed.get("from") == "用户" and "content" in parsed:
        return str(parsed["content"] or "")
    return message


def _task_merge_already_recorded(task: dict | None) -> bool:
    """approved 任务 merge 已实际落库（覆盖当前修订）→ 不再升级 merge proxy。"""
    from hiveweave.services.tasks.verify import evidence_merge_recorded

    return evidence_merge_recorded(task)


def _activation_trigger_fields(
    opts: dict, *, agent_id: str = "", preview: str = ""
) -> tuple[str, str | None]:
    """I15(P2-5) 批 6：激活记录 (trigger_type, trigger_source) 的唯一派生点。

    ① **缺省值不许是业务值**：source 缺失/空 ⇒ ``"unknown"`` + 告警日志。
    旧实现 ``opts.get("source")`` 空值兜底成 "chat"，把「漏传」永久伪装成
    「用户发的」—— ``"chat"`` 只有在用户入口（api/chat.py / realtime/channels.py /
    services/user_message.py / steer）**显式传**它时才是业务值；
    ``unknown`` 出现非零行 = 有调用方漏传，可被机器查出。

    ② **trigger_source 空串/NULL 择一 ⇒ 统一 NULL**（列 DDL 可空）：
    「没填」不许被 ``IS NOT NULL`` 读成「填了」。修法同时修了根因 ——
    旧代码 ``trigger = opts.get("trigger")`` 读到的是**布尔** True，
    ``isinstance(trigger, dict)`` 恒 False、分支是死代码，来源实际在
    ``opts["from_agent_id"]``（trigger.py / offturn.py 的传参位置）。
    2026-09-27 只读普查（83 库 / 11,991 行）：trigger_source 100% 空串、
    零 NULL、零非空值，即此根因 + ``or ""`` 兜底的合成结果。

    ③ **三组「双机制并存、只启用其一」留一裁决**（同一意图不许有两条
    都「能用」的路；判据同 F6：双写点必然漏点）：
    · **门铃**：留 ``agent_waits(kind='user')``（有界 TTL + 唤醒/清除契约，
      本文件 chat() 的 apply_wake_admit_wait_clear 即其消费点）；question
      降为发问 UX 入口，等待/超时/裁决语义全部下沉 agent_waits ——
      由 I9（批 8）落地双写 + 双触发 + 事实位。本批不动 tools/question.py。
    · **验收**：回合作内「>20 行二道审计」唯一路径 = ``request_code_audit``
      （在用、有出口合同、接提示词纪律）；``verify_spawn`` /
      ``verification_cases`` 重定位为「任务级独立验证」，仅中层/CEO 的
      REVIEW 流程显式选用，**不建自动默认入口**（⚠ 本裁决只针对「自动默认
      入口」——verify_spawn 本体的活动调用方（post-approve verify /
      stalled 重派 / QA 阻塞重试）**不受影响，勿删**；本批未改其行为）。
      表保留（verify_merge / attestation 仍有消费方）。
    · **招聘**：唯一招聘执行通道 = ``hire_agent``（HR 独占 + STAFFING
      权限硬门已在）；``staffing_demands`` 收窄为**缺口观测信号**（唯一
      生产者 = verify_spawn 无 QA 阻塞登记），不建「先 demand 后 hire」
      第二道流程，避免同一招聘意图出现双写点。
    """
    opts = opts or {}
    raw_source = str(opts.get("source") or "").strip()
    if raw_source:
        trigger_type = raw_source
    else:
        trigger_type = "unknown"
        log.warning(
            "activation_source_missing",
            agent_id=agent_id,
            trigger=bool(opts.get("trigger")),
            preview=str(preview or "")[:80],
        )
    trigger_source = str(opts.get("from_agent_id") or "").strip() or None
    return trigger_type, trigger_source


# ── 批21 修复4：恢复简报逐唤醒重放去重 ──────────────────────────────
# 实锤（DSH 归零 ×2、木槿 ×3）：重启后同一 agent 7 分钟收到 6 次逐字相同的
# [RUN RECOVERY]（同失败步清单）——每次平台内唤醒（stall/补偿/ productive
# continue…）都重新生成同一份 checkpoint 并全文注入。修法：同 agent 同内容
# 指纹在一次唤醒周期内只注入一次全文；重复触发改注入一行 stub；跨外部唤醒
# 或内容变化则重置重新注入。纯函数 + 显式 state，便于单测锁死判据。

_RECOVERY_BRIEF_FULL_HEAD = "[RUN RECOVERY] Previous run was interrupted."
_RECOVERY_BRIEF_STUB_TMPL = (
    "[RUN RECOVERY] （同前次，第 {n} 次——内容未变，勿重读，"
    "按已登记的等待/动作继续。）"
)


def recovery_brief_fingerprint(run_id: str | None, summary: str) -> str:
    """恢复简报的内容指纹（失败步集合在同一 run 内不变 ⇒ 摘要逐字稳定）。

    ``run_id`` 参与哈希：**不同**中断 run 即使摘要凑巧相同也是新事件，
    必须重新全文注入（agent 需要知道「又中断了一次」）。
    """
    import hashlib

    return hashlib.sha1(
        f"{run_id or ''}|{summary or ''}".encode("utf-8")
    ).hexdigest()


def format_recovery_brief(
    state: dict | None,
    fingerprint: str,
    external_wake: bool,
    summary: str,
) -> tuple[str, dict]:
    """恢复简报注入判据（纯函数）：返回 (注入前缀, 新状态)。

    - 外部唤醒（用户真消息，非平台 trigger）⇒ 重新全文注入并重置计数
      —— 用户到场是新上下文，agent 该重新拿到完整中断图景；
    - 指纹变化（新中断 run / 失败步集合变化）⇒ 重新全文注入并重置；
    - 其余（同指纹的平台内重复唤醒）⇒ 一行 stub，计数累加（第 N 次）。
    全文形态与修前逐字一致（含结尾句号），只多出 stub 分支。
    """
    full = (
        f"{_RECOVERY_BRIEF_FULL_HEAD} "
        f"Completed steps:\n{summary}\n"
        f"Please continue from where you left off."
    )
    prev = state or {}
    prev_fp = prev.get("fingerprint")
    prev_n = int(prev.get("count") or 0)
    if external_wake or not prev_fp or prev_fp != fingerprint:
        return full, {"fingerprint": fingerprint, "count": 1}
    n = prev_n + 1
    return _RECOVERY_BRIEF_STUB_TMPL.format(n=n), {
        "fingerprint": fingerprint,
        "count": n,
    }


# ── 批24 修复3：空唤醒断路器（进程内状态，模块级共享）────────
# 病灶：agent 连续 17 轮被唤醒、每轮零工具调用且账本无任何未了义务
# （idle_wakeup sole-advancer / 沉默看门狗空转唤醒 / dormant 类非关键
# 唤醒源互相接力）。本断路器在唤醒入口（Agent.chat）拦截：同一 agent
# 连续 N 次「唤醒后零工具调用 + 收口时名下无义务且无未回 ask」⇒ 进入
# 空唤醒抑制；真实外部事件（新任务派入 / 人类消息 / @点名 / 上级指令 /
# 审批 / 任务流转通知）强制解除。
# 铁律：**只拦唤醒源，不拦任务流转** —— 任务派发、submit/review/merge
# 等账本动作不经本闸；被抑制 agent 的未读 inbox 原样保留（不 ACK），
# 下一个真实外部事件照常投递。
# 类级默认安全：状态挂在**模块级 dict**（键=agent_id，跨实例存活——
# supervisor 会重建 Agent 实例）；全部经函数访问，stub 构造的假 agent
# （无完整 __init__）也不会 AttributeError。
#: agent_id → {"streak": int, "suppressed": bool, "since_ms": int}
_IDLE_WAKE_STATE: dict[str, dict] = {}

#: 非关键唤醒源（抑制中跳过）：泛 trigger（sole-advancer / 沉默看门狗 /
#: dormant 空转唤醒都经 trigger 通道落到它）+ 平台自续跑家族。
_IDLE_WAKE_INTERNAL_SOURCES = frozenset({
    "trigger",
    "open_task_reminder",
    "productive_continue",
    "interrupted_resume",
    "turn_continue",
})


def idle_wake_breaker_threshold() -> int:
    """空唤醒断路阈值（env ``HIVEWEAVE_IDLE_WAKE_BREAKER``，默认 3）。

    每次判定现读（测试可 monkeypatch env）；非法/非正值回落默认 3。
    """
    try:
        raw = str(os.environ.get("HIVEWEAVE_IDLE_WAKE_BREAKER") or "").strip()
        value = int(raw) if raw else 3
        return value if value >= 1 else 3
    except Exception:
        return 3


def idle_wake_record_turn(agent_id: str, *, empty: bool) -> None:
    """回合收口记账：empty=True 累加空唤醒连击（达阈值置抑制位）。

    empty=False（本轮有工具调用 / 有义务 / 有推进）⇒ 连击清零并解除抑制。
    """
    if not agent_id:
        return
    entry = _IDLE_WAKE_STATE.get(agent_id)
    if not empty:
        if entry is not None and (entry.get("streak") or entry.get("suppressed")):
            log.info(
                "idle_wake_breaker_reset",
                agent_id=agent_id,
                reason="productive_turn",
            )
        _IDLE_WAKE_STATE.pop(agent_id, None)
        return
    if entry is None:
        entry = {"streak": 0, "suppressed": False, "since_ms": 0}
    entry["streak"] = int(entry.get("streak") or 0) + 1
    threshold = idle_wake_breaker_threshold()
    if not entry.get("suppressed") and entry["streak"] >= threshold:
        entry["suppressed"] = True
        entry["since_ms"] = int(time.time() * 1000)
        log.warning(
            "idle_wake_breaker_tripped",
            agent_id=agent_id,
            streak=entry["streak"],
            threshold=threshold,
        )
    _IDLE_WAKE_STATE[agent_id] = entry


def idle_wake_suppressed(agent_id: str) -> bool:
    """该 agent 是否处于空唤醒抑制态（唤醒源跳过判据）。"""
    if not agent_id:
        return False
    entry = _IDLE_WAKE_STATE.get(agent_id)
    return bool(entry and entry.get("suppressed"))


def idle_wake_force_clear(agent_id: str, *, reason: str = "") -> None:
    """真实外部事件强制解除抑制（新任务派入 / 人类消息 / @点名 …）。"""
    entry = _IDLE_WAKE_STATE.get(agent_id)
    if entry is None:
        return
    _IDLE_WAKE_STATE.pop(agent_id, None)
    log.info(
        "idle_wake_breaker_cleared",
        agent_id=agent_id,
        reason=reason or "external_event",
        streak=int(entry.get("streak") or 0),
    )


def _idle_wake_is_external_event(opts: dict) -> bool:
    """唤醒是否携带真实外部事件证据（⇒ 强制解除抑制，永不拦）。

    - 非 trigger = 用户直聊（人类消息）；
    - task 类（task_id / message_type=task|user_message / 任务态 source）；
    - wake_category ∈ ask|command|approval|task_transition（@点名 / 上级
      指令 / 审批 / 任务流转 —— 都是别人对**你**做的动作）；
    - source 不在非关键清单里（wait_satisfied / message_from_ref /
      upstream_recovery / chat / user …）。
    """
    if not opts.get("trigger"):
        return True
    if opts.get("from_user"):
        return True
    if str(opts.get("message_type") or "") in ("task", "user_message"):
        return True
    if opts.get("task_id"):
        return True
    if str(opts.get("wake_category") or "") in (
        "ask", "command", "approval", "task_transition",
    ):
        return True
    return (opts.get("source") or "trigger") not in _IDLE_WAKE_INTERNAL_SOURCES


async def broadcast_agent_health(
    agent_id: str, health: str, message: str = ""
) -> None:
    """Module-level health broadcast by agent_id (misc_tools / external callers).

    Looks up the live Agent in agent_manager and delegates to streaming helper.
    No-op if the agent is not running — never raises to callers.
    """
    try:
        from hiveweave.agents.supervisor import agent_manager

        agent = agent_manager.get_agent(agent_id)
        if agent is None:
            return
        _agent_streaming.broadcast_agent_health(agent, health, message)
    except Exception:
        pass


# ── oneshot LLM（审计 / 评审 / run_tests）────────────────────
# 批 B（审计 P0·L6）：旧实现是非流式单发 HTTP（_review_llm_post_with_retry，
# httpx read=90s 等效「总时长墙」+ 110s 重试窗恒死循环）—— request_code_audit
# 69-86% 调用整齐卡死在 111-112s。现整链路迁到 llm/streamer/oneshot.py：
# SSE 流式 + idle 看门狗（事件间隔判活）+ 独立总时长帽（env
# HIVEWEAVE_CODE_AUDIT_TIMEOUT_S，默认 540（< turn 硬预算 570s），内外层单一真相）+ 重试仅针对
# 连接失败/立即拒绝。usage 经 record_oneshot_usage 进 llm_usage 记账。
# 上游裁决：pi / DSH / opencode 均无 request_code_audit 同类工具（HiveWeave
# 特有），流式机制复用本仓主链路机件（http_stream 传输形状 + constants
# 看门狗语义 + retry 错误分类）。


# ── Agent 类 ────────────────────────────────────────────────


class Agent:
    """单个 agent 的 asyncio task 封装。

    对应 Elixir 的 Hiveweave.Agents.Agent GenServer。
    不是长驻 task — LLM 调用是短生命周期 asyncio.Task。
    Agent 对象本身是长期存在的状态容器。

    批21 恢复简报去重的状态位用类级默认兜底——测试桩常以 object.__new__
    构造 Agent（不跑 __init__），实例级赋值会让它们撞 AttributeError。

    生命周期:
        am = AgentManager()
        agent = await am.start_agent(agent_id, project_id, config)
        result = await agent.chat("hello")
        # ... agent 内部异步处理 ...
        await am.stop_agent(agent_id)
    """

    # 批21：恢复简报去重状态位（类级默认 —— stub 构造不跑 __init__ 也安全）
    _recovery_brief: dict | None = None

    def __init__(
        self,
        agent_id: str,
        project_id: str,
        config: dict,
        *,
        on_status_change: StatusCallback | None = None,
        on_stream_event: StreamEventCallback | None = None,
    ) -> None:
        """初始化 Agent。

        Args:
            agent_id: Agent UUID
            project_id: 项目 UUID
            config: agent 配置 dict（来自 Meta DB agents 表）
            on_status_change: 状态变更回调（批次 4 连接 WebSocket）
            on_stream_event: 流事件回调（批次 4 连接 WebSocket）
        """
        self.id = agent_id
        self.project_id = project_id
        self.config = config

        # ── 状态 ──
        self.status = AgentState.IDLE
        self.empty_retry_count = 0
        self.pending_inbox_msg_ids: list[str] | None = None
        # TEST_DSH_32 P1：[INBOX] 预览 steer 注入成功时登记其引用的
        # inbox id（并入 pending_inbox_msg_ids，微回合继承签收语义）；
        # 若 turn 结束时预览残留未消费，finally 里据此回滚，防止
        # 「没看见却被 ACK」。
        self._steer_preview_ids: set[str] = set()
        # TEST_DSH_32 O2：llm_usage.task_id 归属（turn 内懒解析，见 _run_llm）
        self._current_task_id: str | None = None
        self.current_job: dict | None = None
        self._cancel_reason: str | None = None
        self._message_queue: list[tuple[str, dict, int]] = []
        # 插话（steer）队列：turn 运行期间由 streamer 每轮 poll 注入 next-step 窗口，
        # 不等待整轮结束（参考 DSH session.prompt(mode='steer')）。None = 无活跃 turn。
        self._steer_q: asyncio.Queue | None = None
        self._streaming_msg_id: str | None = None
        # P0-3 streaming 僵尸检测信号：streamer 事件（delta/round/tool 起止）
        # 时间戳（ms epoch；0 = 本回合尚无活动）。健康长流的静默间隔上限为
        # max(READ_TIMEOUT 95s, 工具超时 ≤200s)——超阈值即「卡住中的流」。
        # chat_messages 无 updated_at 列，且长工具期 content 不增长
        # （TEST11 H4），DB 侧无法可靠判活，故用内存信号（PROCESSING 保护
        # 集合 list_processing() 同为内存态，语义一致）。
        self._last_stream_activity_at: float = 0.0
        # TEST_DSH_64 #7 empty_stream 判据：本 run 是否真的收到过 chunk。
        # recovery._flush_pending_usage 只有在 False 时才允许标
        # empty_stream=1 —— 此前「sink 已在别处落账后清空」的中断也被标
        # （64 实测 5/5 带账 run 全污染），R11 回归判据受累。置位点：
        # _on_delta 的 text/thinking delta + 主循环 usage 快照非空；run
        # 创建时复位。
        self._run_saw_stream_chunk: bool = False
        # 执行中的工具：{tool_call_id: (tool_name, start_ms)}——僵尸判定按
        # 当前工具超时 + 余量放宽（question 200s 不冤杀长工具）。
        self._active_tools: dict[str, tuple[str, float]] = {}
        self._reply_reminder_count = 0  # expect_reply 提示次数，3 次后升级到上级
        self._REPLY_REMINDER_MAX = 3   # 即时提醒上限
        self._task_reminder_count = 0  # open-task 收工续跑次数
        self._TASK_REMINDER_MAX = 2    # 防死循环
        self._turn_gate_count = 0      # 本 run 内出口门禁补步次数（批C：同 run 补步，见 completion.build_gate_supplement_hint）
        self._TURN_GATE_MAX = 1        # 单 run 补步上限；耗尽仍违规 ⇒ 关闭 run + 显式记录，不再跨 run 重开
        self._resume_cooldown_until: float = 0.0  # monotonic deadline；超时后防 doom loop
        self._consecutive_errors: int = 0  # 连续错误次数，超过阈值后停止 resume
        self._CONSECUTIVE_ERROR_MAX = 3   # 连续错误上限，超过后 ACK inbox 不再 resume
        # Give-up latch: block non-user wakes until user / task unlock / decay
        self._resume_suppressed: bool = False
        self._resume_suppressed_at: float = 0.0  # monotonic when latch armed
        self._RESUME_SUPPRESS_DECAY_S = 30 * 60  # 30 min auto-unlock
        # crash-loop 守卫（施工单 2026-11-03 §4）：持久化崩溃连击（跨进程）。
        # 进程内存的 _consecutive_errors 死亡即归零 ⇒ 由 agents.crash_streak
        # 承接跨进程语义：启动 sweep 记账，成功 run 清零（run_ledger）。加载
        # 时已达上限 ⇒ 武装上面的 give-up latch（30min 衰减；user/task wake
        # 仍可穿透手动恢复 —— try_clear_resume_suppressed 契约不变）。
        # ⚠ 必须在 latch 三个属性初始化之后（否则武装被覆写回 False）。
        self._crash_streak = (
            int(config.get("crash_streak") or 0)
            if crash_loop_guard_enabled() else 0
        )
        if self._crash_streak >= crash_loop_max():
            self._arm_resume_suppressed()
            log.warning(
                "crash_loop_resume_suppressed_on_boot",
                agent_id=agent_id, crash_streak=self._crash_streak,
            )
        # Ephemeral resume hint — injected once into next _build_messages
        self._pending_resume_hint: str | None = None
        # P1-1a (m03): exact trailing turn-hint user message(s) emitted by
        # _build_messages for this turn, persisted into conversation_turns by
        # completion.py so Run N+1 keeps an append-only prefix.
        self._last_turn_hint_messages: list[dict] = []
        self.disposition: str = "runnable"  # waiting_human|blocked|complete|…
        self._slice_budget: int = 0  # remaining auto-slices for this external wake
        self._SLICE_BUDGET_MAX = 2
        self._productive_continue_timer: asyncio.TimerHandle | None = None
        self._interrupted_resume_timer: asyncio.TimerHandle | None = None
        self._pending_usage: list[dict] = []
        self._PRODUCTIVE_CONTINUE_DELAY_S = 30.0
        self._progress_fingerprint: str | None = None
        self._no_progress_streak: int = 0
        self._empty_done_slice_streak: int = 0
        self._last_stall_break_ms: int = 0  # P0-3: mutual exclusion with task_stall_nudge
        self._stream_timeout_streak: int = 0
        self._rate_limit_streak: int = 0  # soft 429s before hard park / escalate
        self.visibility: str = "foreground"  # foreground|background|system
        self._MERGE_WINDOW_MS = 300  # P1: coalesce trigger wakes

        # ── asyncio 原语 ──
        self._llm_task: asyncio.Task | None = None
        self._safety_timer: asyncio.TimerHandle | None = None
        self._lock = asyncio.Lock()
        self._heartbeat_task: asyncio.Task | None = None
        self._heartbeat_active = False

        # ── 回调 ──
        self._on_status_change = on_status_change
        self._on_stream_event = on_stream_event

        # ── 服务实例 ──
        self._streamer: Streamer | None = None  # 延迟创建（需要 role）
        self._tool_executor = ToolExecutor(
            permission_service, approval_service,
            review_llm_callback=self._review_llm_callback,
            oneshot_llm_callback=self._oneshot_llm,
        )
        self._conversation = conversation_store
        self._inbox = InboxService()
        self._org = OrgService()
        self._model_service = ModelService()
        self._memory = MemoryService()
        self._chat_msg = ChatMessageService()
        self._work_log = WorkLogService()

        # ── Durable Run Ledger ──
        from hiveweave.services.run_ledger import run_ledger
        self._run_ledger = run_ledger
        self._current_activation_id: str | None = None
        self._current_run_id: str | None = None
        self._run_step_counter: int = 0
        # P1 escape valve(TEST10): 连续被 UNREPLIED_ASKS 阻塞的次数
        self._unreplied_asks_streak: int = 0
        # 批21 修复4：恢复简报逐唤醒重放去重 —— {"fingerprint": str, "count": int}
        # （None = 本进程内还没注入过）。同指纹的平台内重复唤醒只注入 stub，
        # 跨外部唤醒或内容变化则重置重新注入全文（判据见 format_recovery_brief）。
        self._recovery_brief: dict | None = None

        # ── 缓存 ──
        self._identity_prompt: str | None = None
        self._workspace_path: str | None = None

        # ── 后台 inbox watcher（BUG-010 修复）───────────────
        # 启动协程，每 5s 轮询未读 inbox 消息并触发 trigger。
        # 解决：executor inbox→agent.run() 链路断裂 — API 写入 inbox 后
        # 没有调用方主动 trigger target agent。
        self._inbox_watcher_task: asyncio.Task | None = None
        self._stop_watcher = False
        self._ensure_watcher_alive()

        log.info(
            "agent_init",
            agent_id=agent_id,
            project_id=project_id,
            name=config.get("name"),
            role=config.get("role"),
        )

    async def _inbox_watcher_loop(self) -> None:
        """BUG-010 修复：后台轮询 inbox，未读时触发 trigger_subordinate。

        间隔 5s（与前端的 chat polling 节流一致），避免过度空转。
        只在 idle 状态触发；processing 状态由 trigger 自己 skip。

        BUG-010 增强：如果 trigger 返回后 agent 仍 idle 且仍有 pending
        inbox 消息，说明 trigger 静默跳过了（e.g. auto-start 失败），
        使用指数退避重试 [5s, 15s, 45s]。
        """
        return await _agent_watcher.inbox_watcher_loop(self)

    def _ensure_watcher_alive(self) -> None:
        """确保 inbox watcher 存活；被 cancel() 杀掉后复活它。

        cancel() 置 _stop_watcher=True 并取消 watcher 协程，但 Agent 对象
        仍留在 manager 中可被再次激活（chat/trigger；deactivate→activate
        时 supervisor 跳过已存在实例）。不复活的话 watcher 永久死亡，
        agent 读不到同伴消息（"失联"），直到进程重启。

        幂等：watcher 存活时直接返回，不重复启动。同步方法（检查与赋值
        之间无 await），与 cancel() 在同一事件循环内不会交错；
        cancel() 置标志 + cancel task 之间同样无 await，即时停止语义不变。
        """
        return _agent_watcher.ensure_watcher_alive(self)

    def _arm_resume_suppressed(self) -> None:
        """Arm give-up latch (blocks non-user/non-task wakes until decay)."""
        self._resume_suppressed = True
        self._resume_suppressed_at = time.monotonic()

    def _clear_resume_suppressed(self, *, reason: str = "ok") -> None:
        if not getattr(self, "_resume_suppressed", False):
            return
        self._resume_suppressed = False
        self._resume_suppressed_at = 0.0
        log.info(
            "resume_suppressed_cleared",
            agent_id=self.id,
            by=reason,
        )

    def try_clear_resume_suppressed(self, opts: dict | None = None) -> bool:
        """Clear latch if user/task wake or 30min decay. Return True if still blocked."""
        if not getattr(self, "_resume_suppressed", False):
            return False
        opts = opts or {}
        is_user_wake = not bool(opts.get("trigger"))
        source = opts.get("source") or ""
        is_task_wake = (
            source
            in (
                "task",
                "dispatch",
                "task_transition",
                "inbox_task",
                "verify",
                "wait_satisfied",
                # 上游死亡 durable 重醒（组4）：平台自己的定时唤醒信必须
                # 穿透 give-up latch —— 否则 3 连败置位的闩会把重醒触发
                # 吞掉（唤醒行到期、信已投递、trigger 却在最后一米蒸发）。
                "upstream_recovery",
            )
            or bool(opts.get("task_id"))
            or opts.get("message_type") == "task"
        )
        suppressed_at = float(getattr(self, "_resume_suppressed_at", 0.0) or 0.0)
        decay_s = float(
            getattr(self, "_RESUME_SUPPRESS_DECAY_S", 30 * 60) or (30 * 60)
        )
        aged = (
            time.monotonic() - suppressed_at >= decay_s if suppressed_at else False
        )
        if is_user_wake or is_task_wake or aged:
            self._clear_resume_suppressed(
                reason=(
                    "user"
                    if is_user_wake
                    else "task"
                    if is_task_wake
                    else "decay"
                )
            )
            return False
        return True

    # ── 公共 API ─────────────────────────────────────────────

    async def chat(self, message: str, opts: dict | None = None) -> dict:
        """发起 LLM 调用。返回 {ok, error}。

        - 如果 processing → 入 _message_queue 队列，返回 {ok: true, queued: true}
        - 如果系统暂停 → 返回 {error: "paused"}
        - 否则启动 LLM task，返回 {ok: true}

        对齐 Elixir agent.ex:67 handle_call({:chat, message, opts})。
        """
        opts = opts or {}

        async with self._lock:
            # cancel() 会杀掉 inbox watcher — agent 再次被激活时复活它，
            # 否则 agent 此后读不到同伴消息（"失联"）直到进程重启。
            self._ensure_watcher_alive()

            # ── 会务 hold 卡口（docs/spec/team-meeting.md §hold 三处卡口）──
            # held 且非会务 → 重新入队，不启动 LLM。队列原样保留，散会
            # 回岗时随普通 trigger 一起消化。
            if meeting_hold.is_held(self.id) and not (opts or {}).get(
                "meeting_turn"
            ):
                self._message_queue.append(
                    (message, opts, int(time.time() * 1000))
                )
                log.info(
                    "chat_held_requeued",
                    agent_id=self.id,
                    queue_len=len(self._message_queue),
                    preview=message[:80],
                )
                return {"ok": True, "queued": True, "held": True}

            # 检查 busy → queue the message instead of dropping it
            if self.status == AgentState.PROCESSING:
                self._message_queue.append((message, opts, int(time.time() * 1000)))
                # 去重/兜底落库用的文本，优先级：
                #  1) opts.dedup_content（trigger.py 传入的 strip 后 chat_context，
                #     与 trigger.py 自己落库的 digest 文本一致 → 去重命中，避免重复）；
                #  2) 否则解包 BUG-036 JSON 信封（api/chat.py、phoenix_adapter.py
                #     落库纯文本 content 但传 {"from":"用户","content":...} 给 chat()），
                #     取纯文本用于去重比对与兜底落库，避免 JSON 外壳存给前端。
                # 队列仍存原始 message，LLM 保留完整输入（含 sender 信息）。
                display_message = opts.get("dedup_content") or _unwrap_user_envelope(message)
                already_saved = False
                try:
                    recent = await self._chat_msg.get_messages(
                        self.id, limit=3
                    )
                    now_ms = int(time.time() * 1000)
                    for m in (recent or []):
                        if (
                            m.get("role") == "user"
                            and m.get("content") == display_message
                            and (now_ms - (m.get("created_at") or 0)) < 3000
                        ):
                            already_saved = True
                            break
                except Exception:
                    pass  # 去重失败不阻断，宁可多存一条
                if not already_saved:
                    # Trigger digest 在 busy 期间入队（enqueue_wake 路径不落库），
                    # drain 后仍 busy 时才走到这里。必须与 trigger.py 的 digest
                    # 落库标志一致（background + context + team 归属），否则
                    # 前端会把它渲染成主聊用户气泡（蓝泡泄漏）。
                    is_trigger_wake = bool(opts.get("trigger"))
                    _from_agent = opts.get("from_agent_id")
                    if is_trigger_wake:
                        # lazy import — trigger.py 顶部依赖 agent 模块，顶层互导成环
                        from hiveweave.agents.trigger import classify_digest_source
                        _digest_source = classify_digest_source(
                            _from_agent, display_message
                        )
                    else:
                        _digest_source = "user"
                    await self._chat_msg.save_message({
                        "agent_id": self.id, "role": "user",
                        "content": display_message,
                        "is_background": is_trigger_wake, "is_read": False,
                        **({
                            "is_context": True,
                            "team_from_agent_id": _from_agent,
                            "team_to_agent_id": self.id,
                            "metadata": {
                                "source": _digest_source,
                                "from_agent_id": _from_agent,
                            },
                        } if is_trigger_wake else {"metadata": {"source": "user"}}),
                    })
                log.info("chat_queued", agent_id=self.id,
                         queue_len=len(self._message_queue),
                         preview=message[:80],
                         deduped=already_saved)
                return {"ok": True, "queued": True}

            # 检查暂停
            if system_state.paused():
                return {"error": "paused"}

            # 全局余额耗尽熔断（HTTP 402，TEST19）——立即拒绝所有新 LLM 回合，
            # 避免连环 give up；余额恢复由用户充值后自然解冻（cooldown 到期）。
            try:
                from hiveweave.agents.helpers.rate_limit import (
                    balance_exhausted_remaining,
                )

                if balance_exhausted_remaining() > 0:
                    return {"error": "balance_exhausted"}
            except Exception:
                pass

            # Bug K fix: 检查项目是否"上班"状态
            from hiveweave.db import meta as _meta_db
            _proj = await _meta_db.query_one(
                "SELECT is_started FROM projects WHERE id = ?",
                [self.project_id]
            )
            if not _proj or not dict(_proj).get("is_started"):
                return {"error": "project_not_started"}

            # Give-up latch: user / task-class wakes unlock; else 30min decay
            if self.try_clear_resume_suppressed(opts):
                log.info(
                    "wake_suppressed_gave_up",
                    agent_id=self.id,
                    source=(opts or {}).get("source") or "trigger",
                )
                return {"ok": True, "suppressed": True}

            # 批24 修复3：空唤醒断路器 —— 真实外部事件强制解除；非关键
            # 唤醒源（sole-advancer / 沉默看门狗空转 / dormant / 平台自续跑）
            # 在抑制态直接跳过（不启动 LLM、不 ACK 未读）。只拦唤醒源，
            # 不拦任务流转（dispatch/submit/review 等账本动作不经此闸）。
            if _idle_wake_is_external_event(opts):
                idle_wake_force_clear(
                    self.id,
                    reason=str((opts or {}).get("source") or "user"),
                )
            elif idle_wake_suppressed(self.id):
                log.info(
                    "idle_wake_breaker_skip",
                    agent_id=self.id,
                    source=(opts or {}).get("source") or "trigger",
                    wake_category=(opts or {}).get("wake_category"),
                )
                return {"ok": True, "suppressed": "idle_wake_breaker"}

            # Complete + non-user trigger: skip unless admit_wake pierces
            # (same gate as inbox wake bits — ask / superior command / task).
            if self.disposition == "complete" and (opts or {}).get("trigger"):
                o = opts or {}
                from hiveweave.services.wake_policy import admit_wake

                wake_cat = (o.get("wake_category") or "command") or "command"
                if wake_cat not in (
                    "command",
                    "ask",
                    "approval",
                    "task_transition",
                    "progress",
                ):
                    wake_cat = "command"
                parent_id = self.config.get("parent_id")
                admit = admit_wake(
                    wake_cat,  # type: ignore[arg-type]
                    disposition="complete",
                    from_agent_id=o.get("from_agent_id"),
                    recipient_parent_id=parent_id,
                )
                # Task-class sources still pierce even if category missing
                source = o.get("source") or ""
                is_task_wake = source in (
                    "task",
                    "dispatch",
                    "task_transition",
                    "inbox_task",
                    "verify",
                    # 批 C：ADR-002 切片续跑（原 source=turn_exit_gate 的
                    # continue_slice 分支），与门禁修复彻底分流。
                    "turn_continue",
                ) or o.get("message_type") == "task" or bool(o.get("task_id"))
                # Reminder / wait-timeout must not burn tokens after complete.
                # ADR-001 §2：complete 不再是无条件免死金牌——名下有开放
                # 工作（闭式 has_open_work，含 running/blocked/未来状态）
                # 时不得 skip（Orion 事故：19:32 半截回合被静默终结后
                # 无人认领 running 任务 80min）。查询 fail-closed（异常按
                # 有活，不 skip）。
                if source in (
                    "open_task_reminder",
                    "wait_timeout",
                ):
                    _complete_has_work = True
                    try:
                        from hiveweave.services.task import TaskService

                        _complete_has_work = await TaskService().has_open_work(
                            self.project_id, self.id
                        )
                    except Exception as e:
                        log.warning(
                            "complete_open_work_check_failed",
                            agent_id=self.id,
                            error=str(e),
                        )
                    if not _complete_has_work:
                        log.info(
                            "chat_complete_skip_trigger",
                            agent_id=self.id,
                            source=source,
                            wake_category=wake_cat,
                            admit_reason="complete_no_reminder",
                        )
                        return {"ok": True, "skipped": "complete"}
                if not admit.ok and not is_task_wake and not o.get("from_user"):
                    log.info(
                        "chat_complete_skip_trigger",
                        agent_id=self.id,
                        source=source,
                        wake_category=wake_cat,
                        admit_reason=admit.reason,
                    )
                    return {"ok": True, "skipped": "complete"}

            # 设置状态
            self.status = AgentState.PROCESSING
            self._cancel_reason = None
            self.empty_retry_count = 0
            # 批 C 第1步②：补步预算按 run 计 —— 新 run 重新获得
            # _TURN_GATE_MAX 次同 run 补步机会（原跨 run 计数语义退役）。
            self._turn_gate_count = 0
            self._cancel_productive_continue()
            self._cancel_interrupted_resume()
            # T16 auto：新 run 开始 → 旧的预算延续唤醒作废（已有人续跑）
            self._cancel_budget_continue()
            source = (opts or {}).get("source") or ""
            # External wakes refill slice budget; reminder/productive-continue/
            # slice-continue turns do not (ADR-002 + audit P1-3). 批 C 第1步②：
            # 原 turn_exit_gate（门禁重触）已无生产者 —— 门禁修复 = run 内补步。
            if source not in (
                "open_task_reminder",
                "productive_continue",
                "interrupted_resume",
                "turn_continue",
            ):
                self._slice_budget = self._SLICE_BUDGET_MAX
                # New wake: allow [TASK ADVANCE] again; clear explicit 不推进
                self._task_reminder_count = 0
                try:
                    from hiveweave.services.turn_session import (
                        clear_task_advance_deferred,
                    )

                    clear_task_advance_deferred(self.id)
                except Exception:
                    pass
                # Clear wait contracts on user / timeout wakes. Inbox-from-
                # person (message_from_ref or peer from_agent_id) only clears
                # matching kind=agent waits — never wipe sibling bg-bash.
                # Explicit False: wait_satisfied / sibling off-turn jobs.
                try:
                    from hiveweave.services.wait_contract import (
                        apply_wake_admit_wait_clear,
                    )

                    await apply_wake_admit_wait_clear(
                        self.project_id,
                        self.id,
                        source=source,
                        from_agent_id=opts.get("from_agent_id"),
                        from_agent_ids=opts.get("wait_clear_sender_ids")
                        or opts.get("from_agent_ids"),
                        trigger=bool(opts.get("trigger")),
                        clear_waits=opts.get("clear_waits"),
                    )
                except Exception as e:
                    log.debug("clear_waits_on_wake_failed", error=str(e))
                if source in ("user", "chat", "") or not opts.get("trigger"):
                    # User-facing chat clears waiting_human into runnable while processing
                    if self.disposition == "waiting_human" and not opts.get("trigger"):
                        self.disposition = "runnable"
            self.visibility = (
                "system" if source in ("open_task_reminder", "turn_continue")
                else "foreground" if not opts.get("trigger") else "background"
            )
            try:
                from hiveweave.services.telemetry import telemetry

                reason = (
                    "user" if not opts.get("trigger")
                    else source or "trigger"
                )
                if opts.get("merged_wakes"):
                    reason = "merged_trigger"
                telemetry.agent_wake(self.id, reason, source=source)
            except Exception:
                pass
            self._broadcast_status(
                "processing",
                {
                    "disposition": self.disposition,
                    "visibility": self.visibility,
                },
            )

            # Fresh turn — drop stale TurnResult + re-resolve workspace (worktree may bind mid-flight)
            from hiveweave.services.turn_session import clear_pending_turn_result

            clear_pending_turn_result(self.id)
            self._workspace_path = None

            # 保存 inbox_msg_ids（在 LLM 非空输出后标记已读）
            self.pending_inbox_msg_ids = opts.get("inbox_msg_ids")
            # P1-4b (m03): honor explicit wake task_id immediately; otherwise
            # _run_llm resolves the active assigned task BEFORE streaming starts.
            self._current_task_id = str(opts.get("task_id") or "").strip() or None
            # P1-1a (m03): reset per-turn hint mirror before _build_messages runs.
            self._last_turn_hint_messages = []

            # 记录当前 job
            self.current_job = {
                "message": message,
                "opts": opts,
                "started_at": int(time.time() * 1000),
            }

            # ── Durable Run Ledger: create activation ──
            # Check for interrupted run from previous activation
            # 批26-A（回合收尾契约）：装载逻辑（含 freshness 守卫）提取为
            # `_load_recovery_context` —— 陈旧中断 run 不再产出恢复简报，
            # 判据与语义见该方法 docstring。
            interrupted_run_id, interrupted_summary = (
                await self._load_recovery_context()
            )

            # ⭐ P1-5：承接判定**不在本函数求值** —— `interrupted_run_id` 只在这里
            # 派生（它同时要给下面的 `create_activation`），值本身必须在 `_run_llm`
            # 里、紧贴 `create_run` **之上**求。理由：**跨函数的行号序不是时序**，
            # 只有同一函数作用域内的先后才是真时序（下面把 id 显式传过去）。
            # ⚠ 这里曾写成 `restored_upstream_attempt = await …` 存**局部变量** ——
            # 那是 `chat()` 的局部量，`_run_llm`（另一个函数）看不见它 ⇒ 每轮
            # `NameError`（2026-09-23 线上实测：所有 agent turn 在首请求前崩）。
            # 守卫见 tests/test_p1_5_upstream_retry_budget.py 的 F/G/H。

            # Create activation record —— 派生唯一入口 _activation_trigger_fields
            # （I15(P2-5) 批 6 值域治理 + 三组双机制留一裁决，注释在该函数）。
            trigger_type, trigger_source = _activation_trigger_fields(
                opts, agent_id=self.id, preview=str(message or "")
            )
            inbox_ids = opts.get("inbox_msg_ids") or []
            try:
                self._current_activation_id = await self._run_ledger.create_activation(
                    agent_id=self.id,
                    trigger_type=trigger_type,
                    trigger_source=trigger_source,  # None ⇒ NULL（I15 ②；
                    # run_ledger 形参已翻 `str | None = None`，落库直绑无中间层）
                    trigger_detail=message[:200],
                    inbox_msg_ids=inbox_ids,
                    interrupted_run_id=interrupted_run_id,
                    checkpoint_summary=interrupted_summary,
                )
            except Exception as e:
                log.debug("run_ledger.create_activation_failed", error=str(e))
            self._current_run_id = None
            self._run_step_counter = 0

            # If we have an interrupted run checkpoint, prepend it to the message
            # 批21 修复4：同指纹的平台内重复唤醒只注入一行 stub（防 7 分钟
            # 6 次逐字重放）；外部唤醒 / 内容变化重置重新全文注入。
            if interrupted_summary:
                _brief_prefix, self._recovery_brief = format_recovery_brief(
                    self._recovery_brief,
                    recovery_brief_fingerprint(
                        interrupted_run_id, interrupted_summary
                    ),
                    external_wake=not opts.get("trigger"),
                    summary=interrupted_summary,
                )
                message = f"{_brief_prefix}\n\n{message}"

            # Drop leftover streaming rows from a prior incomplete turn before
            # inserting a new placeholder (product auto-heal — no manual clear).
            try:
                await self._chat_msg.update_streaming_messages_done(self.id)
            except Exception as e:
                log.warning(
                    "pre_turn_clear_streaming_failed",
                    agent_id=self.id,
                    error=str(e),
                )

            # Save a streaming placeholder BEFORE the LLM call.
            # If the agent crashes mid-response, this partial record survives.
            is_trigger = opts.get("trigger", False)
            saved = await self._chat_msg.save_message({
                "agent_id": self.id,
                "role": "assistant",
                "content": "",
                "thinking": None,
                "tool_calls": "[]",
                "is_streaming": True,
                "is_background": True if is_trigger else False,
            })
            self._streaming_msg_id = saved["id"]
            # turn 起点重置文本累积器：round_start 不再清零（turn 级累计，
            # 见 streaming.on_delta），跨 turn 残留必须在这里丢弃，否则
            # 上一 turn 的全文会泄进本 turn placeholder 的 DB 快照。
            self._streaming_text_acc = ""
            # P0-3: 回合流式活动起点（placeholder 落库时刻）——之后由
            # on_delta / _on_tool_call 持续刷新，供 streaming 僵尸判定。
            self._last_stream_activity_at = time.time() * 1000
            self._active_tools = {}

            # 启动 LLM task
            # ⚠ `interrupted_run_id` 必须**显式传参**（P1-5 承接判定的输入）：
            # 它排在本函数里被派生，求值却在 `_run_llm`（时序承重，见那里的注释）。
            self._llm_task = asyncio.create_task(
                self._run_llm(
                    message, opts, interrupted_run_id=interrupted_run_id
                ),
                name=f"agent-{self.id}-llm",
            )

            # 设置安全超时
            self._start_safety_timer()

            return {"ok": True}

    async def steer(
        self,
        message: str,
        opts: dict | None = None,
        *,
        platform_preview: bool = False,
    ) -> dict:
        """插话：向正在运行的 turn 注入用户消息，不等整轮结束。

        - PROCESSING 且存在活跃 steer 队列 → 入队，由 streamer 的 tool_loop 在
          下一轮 LLM 请求前注入 next-step 窗口，AI 随即「看到并响应」。
        - 否则退化为普通 chat()：idle 时即时处理；busy 但无队列时走普通排队。
        - platform_preview=True（TEST_DSH_32 P1）：平台 [INBOX] 预览专用——
          队列失效时**禁止**回退 chat()（会造出无签收的幻影回合），
          直接丢弃返回 {"ok": False}，未读交由正式 trigger 投递。
        """
        # steer 是用户插话通道（phoenix 用户 steer / [INBOX] 预览残留回收），
        # 未显式传 source 时按用户消息报 "chat" —— I15：缺省不许落
        # "unknown"（unknown 只留给真正的漏传，见 _activation_trigger_fields）。
        opts = {"source": "chat", **(opts or {})}
        q = self._steer_q
        if self.status == AgentState.PROCESSING and q is not None:
            q.put_nowait(message)
            log.info("steer_queued", agent_id=self.id, preview=message[:80])
            return {"ok": True, "steer": True}
        if platform_preview:
            log.info(
                "steer_preview_dropped_queue_gone",
                agent_id=self.id,
                preview=message[:60],
            )
            return {"ok": False, "steer": False, "dropped": True}
        return await self.chat(message, opts)

    async def _settle_steer_channel(self) -> None:
        """插话通道收尾（幂等，TEST_DSH_32 P1）。

        - 平台 [INBOX] 预览残留 → 丢弃不回放：其引用的未读仍在库，由正式
          trigger 路径（带 inbox_msg_ids → ACK 语义）投递；回放成普通用户
          消息会造出无签收的幻影回合（18 回合空转根因）。
        - 残留即未消费 → 回滚 _steer_preview_ids 登记的签收 id（防
          「没看见却被 ACK」）。ok 路径在 _handle_completion 之前调用，
          error/cancel 路径由 finally 兜底（那些路径本就不 ACK）。
        - 真实用户 steer 残留 → 保留回放（不可丢数据）。
        """
        steer_q = self._steer_q
        self._steer_q = None
        if steer_q is None:
            return
        reclaimed = 0
        dropped = 0
        try:
            while True:
                _rest = steer_q.get_nowait()
                if isinstance(_rest, str) and _rest.startswith("[INBOX]"):
                    dropped += 1
                    continue
                self._message_queue.append(
                    # 真实用户 steer 残留回放按用户消息报 "chat"（I15：
                    # 回放 opts 不得为空 ⇒ unknown；[INBOX] 残留在上面已丢弃）。
                    (_rest, {"source": "chat"}, int(time.time() * 1000))
                )
                reclaimed += 1
        except asyncio.QueueEmpty:
            pass
        if dropped:
            log.info(
                "steer_inbox_preview_dropped",
                agent_id=self.id,
                dropped=dropped,
            )
            # 预览未被消费 → 回滚其登记的签收 id，保持未读，
            # 交由正式 trigger 路径投递（防「没看见却被 ACK」）。
            if self._steer_preview_ids:
                rolled = self._steer_preview_ids
                self.pending_inbox_msg_ids = [
                    i for i in (self.pending_inbox_msg_ids or [])
                    if i not in rolled
                ] or None
                self._steer_preview_ids = set()
        else:
            # 全部已消费：登记 id 留在 pending_inbox_msg_ids，
            # 本轮成功完成后一并 ACK（微回合继承签收语义）。
            self._steer_preview_ids = set()
        if reclaimed:
            log.info(
                "steer_reclaimed",
                agent_id=self.id,
                reclaimed=reclaimed,
            )

    async def cancel(self, *, reason: str = "cancelled") -> None:
        """取消当前对话。

        对应 Elixir agent.ex:131 handle_cast(:cancel)。
        reason=off_duty（下班停机）：不 ACK pending inbox，避免 park 后丢消息；
        streaming 文案走下班专用中断。

        普通用户/WS cancel：同样**不** ACK pending inbox（与 recovery.handle_cancel
        一致）。切 Agent 误发 cancel（TEST6）时若 ACK，HR 回信会被吃掉且不再
        自动唤醒。仅当本轮持有非空 pending claim 时才复活 watcher，让未读
        再 trigger；无 pending / stop_agent / IDLE 保持「watcher 死到下次
        chat()/enqueue_wake()」契约，避免 Stop 不停与孤儿 watcher。

        必须持 self._lock：与 chat() setup 窗口串行，消灭
        「cancel 见 IDLE/无 task → 复位；随后 chat 仍 create_task」竞态。
        await 已取消的 task/watcher 在锁外，避免 task finally 间接触锁死锁。
        """
        from hiveweave.services.project_lifecycle import (
            OFF_DUTY_CANCEL_REASON,
            OFF_DUTY_STREAM_CONTENT,
        )

        task_to_await: asyncio.Task | None = None
        watcher_to_await: asyncio.Task | None = None
        was_processing = False
        # Revive only when we dropped a non-empty in-memory claim while
        # preserving DB unread (TEST6 mistaken cancel recovery).
        revive_watcher_for_pending = False

        async with self._lock:
            self._cancel_reason = reason
            is_off_duty = reason == OFF_DUTY_CANCEL_REASON
            self._cancel_safety_timer()
            self._cancel_productive_continue()
            self._cancel_interrupted_resume()

            if self._llm_task and not self._llm_task.done():
                self._llm_task.cancel()
                task_to_await = self._llm_task

            # BUG-010 修复：停 inbox watcher；下次激活时由
            # _ensure_watcher_alive() 复活（见 chat()/enqueue_wake()）。
            # 例外：下方非空 pending + 非 off_duty 时主动 revive 一次。
            self._stop_watcher = True
            if self._inbox_watcher_task and not self._inbox_watcher_task.done():
                self._inbox_watcher_task.cancel()
                watcher_to_await = self._inbox_watcher_task

            # 确保状态干净
            if self.status == AgentState.PROCESSING:
                was_processing = True
                # User/WS cancel: keep inbox unread so a mistaken cancel
                # (e.g. agent switch) can re-wake. Off-duty already preserves
                # unread; clear only the in-memory claim so a revived watcher
                # re-claims from DB.
                pending = self.pending_inbox_msg_ids
                if pending:
                    log.info(
                        "cancel_preserved_inbox_unread",
                        agent_id=self.id,
                        msg_count=len(pending),
                        reason=reason,
                    )
                    if not is_off_duty:
                        revive_watcher_for_pending = True
                    self.pending_inbox_msg_ids = None
                elif pending is not None:
                    self.pending_inbox_msg_ids = None
                # A6(2) 修复：cancel 时清除 streaming 标志，防止僵尸消息
                try:
                    await self._finalize_streaming_turn(
                        content=(
                            OFF_DUTY_STREAM_CONTENT
                            if is_off_duty
                            else "[对话被中断]"
                        ),
                    )
                except Exception as e:
                    log.warning("cancel_clear_streaming_failed",
                                agent_id=self.id, error=str(e))
                # Defer _reset_to_idle until after awaiting the cancelled task
                # so CancelledError handler still sees _cancel_reason (not
                # "unknown"). handle_cancel / safety_timeout also reset.
            elif is_off_duty:
                # idle：只清下班状态，不强制写「被中断」文案
                self.pending_inbox_msg_ids = None
                self._reset_to_idle()

        for t in (task_to_await, watcher_to_await):
            if t is None:
                continue
            try:
                await t
            except asyncio.CancelledError:
                pass
            except RuntimeError as e:
                # 跨 loop 取消（TestClient 等多 loop 场景）
                if "attached to a different loop" in str(e):
                    pass
                else:
                    raise

        # 批 2 A7（2026-09-28）：取消面补账兜底 —— 状态脱钩（PROCESSING 但
        # 无活 LLM task）时 CancelledError handler 不会跑，handle_cancel 的
        # flush 没人执行；此后实例被 pop / 复位，内存 sink 随之丢弃 ⇒
        # interrupted run 零账（R11 的进程内来源之一）。此处补一次幂等
        # flush：handler 已 flush 过 ⇒ sink 空 = no-op（只留 debug 日志）。
        # ⚠ 仅在无活 LLM task 时动手：等锁窗口里若有新 chat() 起了新流，
        # 抢摘 sink 会孤儿化新流的 usage_sink（流中途丢账）—— 那条流的
        # 账由它自己的恢复路径接管。
        _flush_task = self._llm_task
        if (
            getattr(self, "_pending_usage", None)
            and (_flush_task is None or _flush_task.done())
        ):
            try:
                await _agent_recovery._flush_pending_usage(self, reason=reason)
            except Exception as flush_err:  # noqa: BLE001
                log.warning(
                    "cancel_pending_usage_flush_failed",
                    agent_id=self.id,
                    reason=reason,
                    error=str(flush_err),
                )

        try:
            from hiveweave.services.offturn import (
                cancel_should_reap_offturn,
                reap_offturn_for_agent,
            )

            if cancel_should_reap_offturn(reason):
                await reap_offturn_for_agent(self.id)
        except Exception as e:
            log.warning(
                "cancel_offturn_reap_failed",
                agent_id=self.id,
                error=str(e),
            )

        # If CancelledError path did not reset (e.g. task already done), idle now.
        if was_processing and self.status == AgentState.PROCESSING:
            self._reset_to_idle()

        # TEST6: re-arm watcher only when unread claim was preserved.
        # stop_agent / intentional Stop without pending / off_duty: stay dead
        # until chat()/enqueue_wake() (avoids orphan watcher + Stop 不停).
        if revive_watcher_for_pending:
            try:
                self._ensure_watcher_alive()
            except Exception as e:
                log.warning(
                    "cancel_revive_watcher_failed",
                    agent_id=self.id,
                    error=str(e),
                )

    async def trigger(self, trigger_type: str = "subordinate") -> dict:
        """触发 agent 处理待处理内容。

        延迟导入 trigger.py 避免循环依赖:
        agent.py → trigger.py → supervisor.py → agent.py
        """
        from hiveweave.agents.trigger import _do_trigger

        await _do_trigger(self.id, trigger_type)
        return {"ok": True}

    # ── 内部: LLM 调用 ───────────────────────────────────────

    async def _run_llm(
        self,
        message: str,
        opts: dict,
        *,
        interrupted_run_id: str | None,
    ) -> None:
        """内部: LLM 调用 + tool loop + 空响应重试。作为 asyncio.Task 运行。

        对齐 Elixir agent.ex:336 run_llm/2 + handle_info({ref, result})。

        ⚠ `interrupted_run_id` **无默认值**（keyword-only 必填）：P1-5 的承接判定
        依赖它，允许省略就等于允许"静默退回每轮归零"。缺参时是**当场 TypeError**，
        不是跑到一半才发现（对比 2026-09-23 那次：名字跨函数不可见 ⇒ 每轮 NameError）。
        """
        current_task = asyncio.current_task()
        # Placeholder created in chat() before this task starts — own it so
        # finally never clears a newer turn's streaming row.
        owned_streaming_id = self._streaming_msg_id
        try:
            # 插话通道：本 turn 内由 streamer 的 tool_loop 每轮轮询注入。
            self._steer_q = asyncio.Queue()
            # 构建 messages（读取全部压缩后历史，无读预算）
            messages = await self._build_messages(message, opts)

            # 获取模型配置
            model_config = await self._get_model_config()
            if model_config is None:
                await self._handle_error(
                    ValueError(
                        f"No model configured for agent {self.id} "
                        f"(model_id={self.config.get('model_id')})"
                    )
                )
                return

            # 获取工具定义
            tools = await self._get_tool_definitions()

            # P1-3 Phase 0：前缀漂移探针（纯观测，best-effort 不阻塞）。
            # 对相邻两 run 首请求做逐段指纹对比，分类漂移源
            # （identity/compacted/history/model），报告见
            # docs/platform-issue-research/P1-3-run-cache-prefix-plan.md。
            try:
                from hiveweave.llm.streamer.probe import (
                    clear_verdict,
                    compare_and_record,
                )

                probe_verdict = compare_and_record(
                    self.id,
                    messages,
                    model_key=(
                        f"{model_config.get('model_id') or ''}"
                        f"@{model_config.get('base_url') or ''}"
                    ),
                    tools=tools,  # P1-7④：tools 哈希并入指纹
                )
                log.info(
                    "prompt_prefix_probe",
                    agent_id=self.id,
                    **probe_verdict,
                )
            except Exception as probe_err:
                log.debug(
                    "prefix_probe_failed",
                    agent_id=self.id,
                    error=str(probe_err),
                )
                # compare 失败 → 清待消费 verdict，防止 readout 用上一
                # run 的陈旧指纹合成错误分类。
                try:
                    clear_verdict(self.id)
                except Exception:
                    pass

            # ⭐⭐ P1-5（2026-09-22，用户选 **E**）：本轮上游重试预算的**起点**。
            # 求值点就在这儿 —— **必须在本函数内、且排在紧下面的 `create_run`
            # 之前**：`_resume_upstream_attempt` 内部的 `is_latest_run` 问的是
            # "那条中断 run 是不是本 agent **最后一个** run"。若挪到 `create_run`
            # **之后**，"最后一个 run"永远是**本轮刚建的那一条** ⇒ 恒 False ⇒
            # **承接永不生效**，整个 P1-5 退化成旧的"每轮归零"（而且行为类测试
            # 全绿 —— 它们构造的"库里只有那条中断 run"这一状态在生产里**不可达**）。
            # ⚠⚠ 形态是**内联 await、不经中间变量**：跨函数的局部变量看不见
            # （2026-09-23 线上 NameError 的根因）；同函数内再套一级变量则让
            # "接线"只能靠弱判据（原 F 守卫的 `ast.Name` 分支就是那个逃生口）。
            # 两条守卫（同一作用域 + 行号序）见
            # tests/test_p1_5_upstream_retry_budget.py 的 F / G。
            self._main_upstream_attempt = await self._resume_upstream_attempt(
                interrupted_run_id
            )

            # ── Durable Run Ledger: create run ──
            try:
                self._current_run_id = await self._run_ledger.create_run(
                    agent_id=self.id,
                    activation_id=self._current_activation_id or "",
                )
            except Exception as e:
                log.debug("run_ledger.create_run_failed", error=str(e))
            self._run_step_counter = 0
            # empty_stream 判据随 run 复位（TEST_DSH_64 #7，见 __init__ 注）
            self._run_saw_stream_chunk = False

            # 创建 Streamer（统一 max_tool_rounds = 600）
            max_rounds = self._get_max_tool_rounds()
            streamer = Streamer(max_tool_rounds=max_rounds)

            log.info(
                "llm_start",
                agent_id=self.id,
                model=model_config.get("model_id"),
                tool_count=len(tools),
                max_rounds=max_rounds,
                msg_count=len(messages),
            )

            # 通知前端本轮实际使用的模型（tier 解析结果）
            self._broadcast_stream_event({
                "type": "model_resolved",
                "agentId": self.id,
                "modelName": model_config.get("name"),
                "modelId": model_config.get("model_id"),
                "source": "tier_resolved",
            })

            # 启动 thinking 心跳 — 让前端知道 agent 在工作
            self._start_heartbeat()

            # 空响应重试循环
            current_messages = list(messages)
            # 46 轮 #2：上游类 stream error（75s idle / SSL EOF）主循环
            # 边界重试——每 turn 至多 _MAIN_LOOP_STREAM_RETRIES 次
            # （子代理侧同款语义，批次 1 已落）。
            # 46/11 实测主循环 idle 死亡 3+8 run / 68min error run。
            #
            # ⭐ P1-5（2026-09-22，用户选 **E**）：**只在"新工作"时清零**。
            # 旧形态是无条件 `= 0` —— 而计数器是**内存属性**，于是"每轮 ≤2 次"
            # 实际是"每一轮 ≤2 次"，轮可无限开（重启 / 被重新唤醒）⇒ **同一个活的
            # 累计重试没有上界**（实测锚点：本文件原先只有归零 / 自增两处）。
            # 现改为：本次 activation **承接了被中断的 run** ⇒ 续算它那一行的
            # `upstream_retry_attempt`；否则（真正的新工作）才归零。
            # ⇒ 赋值点已上移到上面紧邻 `create_run` 处（时序承重，理由见那一段）。
            while True:
                # Unified activation budget check — stop before exceeding limits
                _run_id = getattr(self, "_current_run_id", None)
                if _run_id:
                    try:
                        exceeded, reason = await self._run_ledger.check_budget(
                            self.id, _run_id
                        )
                        if exceeded:
                            log.warning(
                                "activation_budget_exceeded",
                                agent_id=self.id,
                                reason=reason,
                            )
                            await self._handle_safety_timeout()
                            return
                    except Exception:
                        pass  # best-effort

                # P1-4b (m03): Resolve active task_id BEFORE IncrementalUsageFlusher
                # starts flushing per-round usage during streamer.stream().
                # Previously this ran only AFTER stream() returned, so every
                # incrementally flushed llm_usage row landed with task_id=NULL.
                self._current_task_id = await self._resolve_active_task_id(opts)

                # P1-6 + P1-5（TEST_DSH_96）：streamer 每轮 usage 实时推送并增量
                # 异步单条落库（带游标去重），防进程崩溃/OOM 蒸发前几轮账。
                from hiveweave.agents.helpers.usage_flush import (
                    IncrementalUsageFlusher,
                )

                _usage_flusher = IncrementalUsageFlusher(self, model_config)
                self._usage_flusher: IncrementalUsageFlusher | None = _usage_flusher
                pending_sink = _usage_flusher.on_usage

                # 批 C 第1步②：出口门禁同 run 补步回调 —— run 关闭前
                # （tool loop 末轮收尾文本出口）评估门禁，可修复违规时在
                # 同一 run 的同一上下文注入 user hint 续跑补齐 commit_turn，
                # 替代旧的「run 关闭后重开整轮」。判定逻辑在
                # completion.build_gate_supplement_hint。
                # T16 一期：auto 模式分发到平台程序化收口判据
                # （turn_exit_auto.build_auto_exit_gate_hint —— hint 1-2 常规 /
                # 3 起升级 / 5 连停强制挂起），legacy 原样。
                async def _gate_supplement_check(tool_calls: list) -> str | None:
                    from hiveweave.config import turn_exit_mode

                    if turn_exit_mode() == "auto":
                        from hiveweave.services.turn_exit_auto import (
                            build_auto_exit_gate_hint,
                        )

                        return await build_auto_exit_gate_hint(self, tool_calls)
                    from hiveweave.agents.completion import (
                        build_gate_supplement_hint,
                    )

                    return await build_gate_supplement_hint(self, tool_calls)

                result = await streamer.stream(
                    agent_id=self.id,
                    messages=current_messages,
                    model_config=model_config,
                    tools=tools,
                    on_delta=self._on_delta,
                    on_tool_call=self._on_tool_call,
                    max_tool_rounds=max_rounds,
                    steer_queue=self._steer_q,
                    usage_sink=pending_sink,
                    exit_gate_check=_gate_supplement_check,
                    # N3 批28-1 施工2：run_id 登记 abort 注册表 —— 平台侧
                    # abort_stream 按 run 陈旧判废（老 run 的迟到 abort 不掐
                    # 新 run 的流）。
                    run_id=self._current_run_id,
                )

                # Token metering: 主对话路径落库（best-effort，不阻塞主流程）。
                # L4（2026-09-11）：**从 sink 取，不从 result 取** —— sink 是
                # usage 的唯一权威源（result 里的 usage_rounds 已退役）。
                # 原设计有两个源且会分叉：error 路径的 result 恒空，而轮次
                # 早已推入 sink → 紧跟着的 clear() 把账销毁（R11 实测 7/7）。
                # 现在「有没有账」只有 sink 能回答，分叉从根上消失。
                # P1-4b (m03): Re-check active task_id if still unbound (e.g.
                # task self-created/assigned mid-run) before final drain + backfill.
                if getattr(self, "_current_task_id", None) is None:
                    self._current_task_id = await self._resolve_active_task_id(opts)
                _rounds_this_attempt = list(self._pending_usage)
                await _usage_flusher.flush_and_drain(clear=True)
                self._usage_flusher = None
                if _rounds_this_attempt:
                    # 有 usage 轮 = 有真实 chunk 到达（empty_stream 判据，
                    # TEST_DSH_64 #7）。置于 record_rounds/clear 之前：
                    # 清空后这个事实只剩这里能作证。
                    self._run_saw_stream_chunk = True
                    # Backfill Round 0 if task_id was only bound after a mid-run
                    # claim_task/start_task/review_task tool call.
                    _bound_tid = getattr(self, "_current_task_id", None)
                    if _bound_tid and self._current_run_id:
                        await token_meter.backfill_run_task_id(
                            self.id, self._current_run_id, _bound_tid
                        )
                else:
                    await token_meter.record_rounds(
                        agent_id=self.id,
                        project_id=self.project_id,
                        run_id=self._current_run_id,
                        task_id=getattr(self, "_current_task_id", None),
                        rounds=[],
                        model_id=model_config.get("model_id"),
                        provider=model_config.get("provider_type"),
                        request_type="main",
                    )
                # 记录本 attempt 最后一次真实请求快照（working_set 压缩暖前缀门
                # 据此判断主前缀是否仍在缓存窗口内；不发起任何请求）。
                # prompt_tokens 取末轮 usage（input+cache_read+cache_creation）。
                # best-effort。
                try:
                    from hiveweave.services.request_snapshot import request_snapshots

                    _warm_last_round = (
                        _rounds_this_attempt[-1] if _rounds_this_attempt else {}
                    )
                    request_snapshots.observe_request(
                        agent_id=self.id,
                        project_id=self.project_id,
                        model_config=model_config,
                        messages=list(current_messages),
                        tools=tools,
                        prompt_tokens=(
                            int(_warm_last_round.get("input") or 0)
                            + int(_warm_last_round.get("cache_read") or 0)
                            + int(_warm_last_round.get("cache_creation") or 0)
                        ),
                    )
                except Exception as warm_err:
                    log.debug(
                        "request_snapshot_observe_failed",
                        agent_id=self.id,
                        error=str(warm_err),
                    )

                # P1-3 Phase 0：首请求 usage 回读，与前缀指纹 verdict
                # 联合合成最终分类（hit_ok / cache_window_expired /
                # drift_zero_hit）。best-effort。
                # L4：首轮取自上一步的 sink 快照（不再是 result 的键）。
                try:
                    from hiveweave.llm.streamer.probe import (
                        CACHE_TTL_MS,
                        report_cache_readout,
                    )
                    from hiveweave.services.request_snapshot import (
                        estimate_prompt_cache_ttl_ms,
                    )

                    _first_round = (
                        _rounds_this_attempt[0] if _rounds_this_attempt else None
                    )
                    if _first_round:
                        _ttl_ms = (
                            estimate_prompt_cache_ttl_ms(
                                model_config.get("provider_type")
                            )
                            or CACHE_TTL_MS
                        )
                        _probe = report_cache_readout(
                            self.id,
                            input_tokens=int(_first_round.get("input") or 0),
                            cache_read=int(_first_round.get("cache_read") or 0),
                            cache_creation=int(
                                _first_round.get("cache_creation") or 0
                            ),
                            ttl_ms=_ttl_ms,
                        )
                        # 批次 1（2026-09-11）：把前缀 verdict **落库**。
                        # R3 判据需要在 DB 里分清 hit_ok / cache_window_expired /
                        # drift_zero_hit —— 只有后者是"平台自己改写了前缀"的实锤；
                        # 混成一个命中率数字会把 provider 缓存窗口过期也算到我们头上。
                        #
                        # ⚠ Q2（TEST_DSH_66，2026-09-22）：`hit_ok` 已改为**比例**
                        # 判据（命中率 ≥ `_HIT_OK_MIN_RATIO`，当前 **0.05**），
                        # 形式命中单列 `near_zero_hit`。
                        # 旧的存在性判据（cache_read > 0）使这一列在"命中是否达标"
                        # 上不可用于判 FAIL（77 条近零命中全绿）。
                        # ⇒ 消费该列的判据要认 `near_zero_hit`，别再只认三档。
                        #
                        # TEST_DSH_54 #6（2026-09-12）：同时落**漂移明细**
                        # （`drifts[]`：到底是 compacted_drift /
                        # history_rewritten / tail_hint_drift）。此前明细只在
                        # 日志，平台日志文件一停就再也答不出"漂移的是哪一段
                        # 前缀"。也可能出现 cold_start（无可读缓存域）—— 与
                        # drift 分开记，免得把"必然零命中"当成"平台改写了
                        # 前缀"去排查。
                        # issue-5 §3.2 ④(b)：把探针新算出的
                        # `first_mismatch_index`（首个不一致下标）一并落库。
                        # 不放新列、不改 schema —— 直接放进既有的 `cache_drifts`
                        # JSON 结构（`agent_runs.cache_drifts` 为 TEXT，无
                        # 类型约束，存量行仍是旧数组形态，新行读得出下标即可）。
                        # 语义：末位单点且 history 仍在增长 ⇒ 探针直接报
                        # tail_hint_drift（本仓已实测的 exit_hint 假阳签名，
                        # L7-c 起不再与中段改写混报）；居中 ⇒ 真·中段改写
                        # （history_rewritten）。
                        if _probe and self._current_run_id:
                            await self._run_ledger.set_run_fact(
                                self.id,
                                self._current_run_id,
                                cache_verdict=_probe.get("final"),
                                cache_drifts=_cache_drifts_payload(_probe),
                            )
                except Exception as probe_err:
                    log.debug(
                        "prefix_probe_readout_failed",
                        agent_id=self.id,
                        error=str(probe_err),
                    )

                status = result.get("status", "error")

                # 46 轮 #2：上游类 stream error → 主循环边界重试一次
                # （退避后重建 messages 原样重跑；与子代理 attempt 循环
                # 同语义。仅 status=error 且分类=upstream；HTTP 429/5xx
                # 仍走下方既有路径——llm/retry.py 已在 HTTP 层处理过）。
                if (
                    status == "error"
                    and result.get("error_status") is None
                    and self._main_upstream_attempt < _MAIN_LOOP_STREAM_RETRIES
                ):
                    # error_status 为 None：流内判死（idle/EOF）而非 HTTP 码——
                    # 429/5xx 有专属治理路径（quota park/熔断），勿被此缝截胡
                    err_text = str(result.get("error") or "")
                    if _is_upstream_stream_error(err_text):
                        self._main_upstream_attempt += 1
                        # P1-5：**随增随落库** —— 本 run 若随后被中断/失败，
                        # 下一个 turn 的承接才有源可读（内存值不算承载）。
                        # ⚠ **不要再包一层 try/except**：写口
                        # `run_ledger.set_upstream_attempt` 自己已 best-effort
                        # （内部 try + 告警）。在此再加一层只会多一个**裸 except**
                        # —— 本仓有「静默 except 棘轮」逐文件盯着（实测：加它立即
                        # 把 agent.py 从 19 顶到 20 并转红）。
                        _rid = getattr(self, "_current_run_id", None)
                        if _rid:
                            await self._run_ledger.set_upstream_attempt(
                                self.id, _rid, self._main_upstream_attempt
                            )
                        delay_s = compute_backoff(self._main_upstream_attempt) / 1000.0
                        log.warning(
                            "main_loop_stream_retry",
                            agent_id=self.id,
                            delay_s=round(delay_s, 2),
                            upstream_error=err_text[:160],
                        )
                        await asyncio.sleep(delay_s)
                        current_messages = await self._build_messages(
                            message, opts
                        )
                        # 出口交接：本轮 sink 里的 usage 先落账再重试，
                        # 否则会被下一次 attempt 的 clear() 连带丢弃。
                        await _flush_usage_at_loop_exit(
                            self, reason="upstream_retry"
                        )
                        continue

                if status == "empty":
                    # 空响应处理
                    should_retry = await self._handle_empty_response(
                        result, current_messages
                    )
                    if not should_retry:
                        # 已升级上级，退出循环 —— 出口交接（同上游重试）。
                        await _flush_usage_at_loop_exit(
                            self, reason="empty_giveup"
                        )
                        break
                    # 重置文本累积器 — 防止跨重试轮次堆叠"（收到空响应…）"
                    self._streaming_text_acc = ""
                    # 重新构建 messages（注入重试提示）
                    current_messages = await self._build_messages(
                        message, opts, retry_hint=True
                    )
                    # 出口交接（同上游重试）。
                    await _flush_usage_at_loop_exit(self, reason="empty_retry")
                    continue

                if status == "ok":
                    # TEST_DSH_32 P1 补（审计 P1-2）：steer 收尾必须在
                    # _handle_completion 的 ACK 之前——否则未消费的
                    # [INBOX] 预览 id 已被 mark_read，finally 回滚失效
                    # （消息静默丢失）。幂等：finally 里再调一次是 no-op。
                    await self._settle_steer_channel()
                    await self._handle_completion(result, message, opts)
                else:
                    error_msg = result.get("error") or "Unknown LLM error"
                    err_status = result.get("error_status")
                    err_headers = result.get("error_headers")
                    # 同 tier 自动切换备用模型已移除（对标 DSH，2026-08-26）：
                    # 换 model = 换缓存域，整条前缀缓存作废；且静默改变模型
                    # 身份会掩盖真实故障。可重试错误已由 llm/retry.py 在 HTTP
                    # 层处理（含退避 + Retry-After），此处直接走错误治理。
                    #
                    # ⚠ #22（2026-09-16）：**不要把错误压成裸 `ValueError`**。
                    # 原来下面两处都写 `ValueError(error_msg)` ⇒
                    # ① 明确的终态错误（HTTP 403 + `RegionError`：模型地域不可用）
                    #    被记成 `llm_error.ValueError`，**status 丢了** —— 而这正是
                    #    #13 刚立下的「优先 HTTP status / 错误码」纪律在这里没兜住；
                    # ② `ValueError` 本身就是**谎**：它不是参数错。
                    # 改用 `PermanentError`（`llm/retry.py` 既有、**自带 status**）⇒
                    # `error_type=PermanentError` + payload 带 `error_status`，
                    # 与流层用的是同一套错误词汇（不是新发明一个）。
                    from hiveweave.llm.retry import PermanentError as _PermanentError

                    _err_status_int = err_status if isinstance(err_status, int) else None

                    # ── Existing error handling ──
                    # 402 余额耗尽优先判断：账号级、重试必败、全局熔断。
                    # is_balance_error 兜底消息 needle —— 部分错误面
                    # （tool_exec 异常、core.py 通用 except）不带 error_status。
                    # ⚠ #22：探针也用 `PermanentError`（不是 `ValueError`）——
                    # `is_balance_error` 的结构化分支认的就是它（`status==402`），
                    # 用 ValueError 只能走文案 needle，白白丢掉 status 这一层。
                    if err_status == 402 or is_balance_error(
                        _PermanentError(error_msg, status=_err_status_int)
                    ):
                        # TEST19 P0-2: 余额耗尽 → 立即全局停唤醒 + 通知用户。
                        # 402 重试必败，且是账号级问题 —— 所有 agent 的唤醒
                        # 同样必败。广播熔断 + 保留未读 inbox（恢复后重试）。
                        from hiveweave.agents.helpers.rate_limit import (
                            broadcast_balance_exhausted,
                        )

                        broadcast_balance_exhausted(source_agent_id=self.id)
                        await self._notify_user_balance_exhausted(error_msg)
                        await self._handle_error(
                            _PermanentError(error_msg, status=402)
                        )
                    elif err_status == 429 or (
                        isinstance(err_headers, dict) and err_headers
                    ):
                        from hiveweave.llm.retry import RetryableError

                        _err = RetryableError(
                            error_msg,
                            status=err_status if isinstance(err_status, int) else 429,
                            headers=err_headers if isinstance(err_headers, dict) else {},
                        )
                        # 5xx 重试耗尽会以 RetryableError 形态到达这里
                        # （429/限流有专属治理路径，is_upstream_death 不认 429）。
                        await self._maybe_schedule_upstream_recovery(_err)
                        await self._handle_error(_err)
                    else:
                        # TEST_DSH_64 暗坑②：重建 PermanentError 时必须保留
                        # result 里的稳定错误码 —— stream_idle_exhausted
                        # （流空转重试耗尽）的码若在这里丢掉，重醒门窄谓词
                        # 只剩文案 needle 可判。_perr 异名：与 if 支的
                        # RetryableError 区分（mypy 同名变量跨支异型）。
                        _perr = _PermanentError(
                            error_msg,
                            status=_err_status_int,
                            error_code=result.get("error_code"),
                        )
                        await self._maybe_schedule_upstream_recovery(_perr)
                        await self._handle_error(_perr, partial_result=result)

                break

        except asyncio.CancelledError:
            reason = self._cancel_reason or "unknown"
            log.warning("llm_task_cancelled", agent_id=self.id, reason=reason)
            if reason == "safety_timeout":
                await self._handle_safety_timeout()
            else:
                await self._handle_cancel()
            # 吞掉 CancelledError — 已在 handler 中清理

        except Exception as e:
            log.error(
                "llm_task_crashed",
                agent_id=self.id,
                error=str(e),
                exc_info=True,
            )
            await self._maybe_schedule_upstream_recovery(e)
            await self._handle_error(e)

        finally:
            # 确保心跳停止（所有退出路径的兜底）
            self._stop_heartbeat()
            # 插话通道收尾（幂等；ok 路径已在 ACK 前调用过，此处兜底
            # error/cancel 路径的队列清理）
            await self._settle_steer_channel()
            # 只有当前 task 仍是 self._llm_task 时才清理状态
            # （cancel() 后若新 chat() 启动了新 task，不应清理新 task 的状态）
            if self._llm_task is current_task:
                self._llm_task = None
                self._cancel_safety_timer()
                # Finalize only this task's placeholder. Prefer row update;
                # allow agent-wide fallback only if we still own the pointer
                # (no newer chat() has replaced _streaming_msg_id).
                if owned_streaming_id:
                    try:
                        await self._finalize_streaming_turn(
                            msg_id=owned_streaming_id,
                            allow_agent_wide_fallback=(
                                self._streaming_msg_id == owned_streaming_id
                            ),
                        )
                    except Exception as e:
                        log.warning(
                            "finally_clear_streaming_failed",
                            agent_id=self.id,
                            error=str(e),
                        )
                if self.status == AgentState.PROCESSING:
                    self._reset_to_idle()

    # ── 内部: 消息构建 ────────────────────────────────────────

    async def _build_messages(
        self,
        message: str,
        opts: dict,
        *,
        retry_hint: bool = False,
    ) -> list[dict]:
        """构建 LLM 消息列表。

        布局（DeepSeek 前缀缓存友好）:
        [System 1: identity_prompt]        ← 静态
        [System: compacted_prefix]         ← 压缩摘要（如果有）
        [history...]                       ← 对话历史
        [System 2: context_prompt]         ← 动态
        [user message]                     ← 当前用户消息

        对齐 Elixir agent.ex:433 build_messages/3。
        """
        messages: list[dict] = []

        # 1. Identity prompt (System 1 — 静态，前缀缓存友好)
        identity = self._get_identity_prompt()
        messages.append({"role": "system", "content": identity})

        # 2. Compacted prefix (System — 压缩摘要)
        compacted = self._conversation.get_compacted_prefix(
            self.project_id, self.id
        )
        if compacted:
            messages.append({"role": "system", "content": compacted})

        # 3. History — 读取全部压缩后历史，不设读预算。
        # 设计分工：压缩(compaction)负责把库中历史瘦身——旧轮次被总结成摘要存入
        # compacted_prefix（上面第 2 步已加入），原文从缓存和 DB 中删除。因此
        # get_history 只返回压缩后的对话，与摘要相加即为完整上下文，不会把压缩前
        # 的原文重复计入。历史总量由压缩控制，超限时由 streamer 95% 硬裁兜底。
        # 可抄①（T33/T34 2026-09-29，opencode message-v2.ts 先例）：失败 turn
        # 的 [ERROR] 标记消息不进下轮模型上下文（本读路径过滤；recovery 的
        # 失败接续判定/幂等检查走默认全量读，不受影响）——失败尝试不污染
        # 下轮请求与缓存前缀；原始 user 指令保留（recovery 唤醒的
        # 「任务与上下文不变」依赖它）。
        history = await self._conversation.get_history(
            self.id, self.project_id, include_failed_turn_markers=False
        )
        messages.extend(history)

        # 4. Context prompt (System 2 — 动态)
        # FIX(trigger-dedup): trigger 调用时跳过 handoffs（已在 trigger 上下文中）
        is_trigger = bool(opts.get("trigger"))
        context = await self._build_context_prompt(skip_handoffs=is_trigger)
        if context:
            messages.append({"role": "system", "content": context})

        # 5. User message
        user_content = message
        if retry_hint:
            user_content = (
                f"{message}\n\n"
                "[系统提示] 上一轮响应为空。请确保输出有效内容或调用工具。"
            )
        # 5a. 回合出口条件 & 失败记忆：走独立尾插 ephemeral user message
        # （与 5b 同契约：不拼接进 user_content / 永不污染 chat_messages 历史），
        # 使已发送的用户消息正文在后续轮次字节恒定，避免首轮即触发 index-0 KV 漂移。
        _ephemeral_turn_hints: list[str] = []
        try:
            from hiveweave.services.turn_exit import build_exit_contract_hint

            exit_hint = await build_exit_contract_hint(self.id, self.project_id)
            if exit_hint:
                _ephemeral_turn_hints.append(exit_hint)
        except Exception as e:
            log.debug(
                "exit_contract_hint_inject_failed",
                agent_id=self.id,
                error=str(e),
            )
        # 5a-2. 失败记忆读侧自动注入（批 D 第 2 步任务 6，读写比 1:15）。
        # failure_signature 此前只写不读 —— 要等 agent 主动撞到同签名才被
        # hint 命中。装配期反查「本 agent 最近失败的工具 ↔ 共享签名条目」，
        # 有解法的条目自动注入（top3、24h 新鲜度、纯镜子条目不注入 ——
        # 最小实现，无推荐系统）。best-effort：失败静默跳过。
        try:
            from hiveweave.services.failure_signature import (
                recent_failure_memories_hint,
            )

            fm_hint = await recent_failure_memories_hint(
                self.id, self.project_id
            )
            if fm_hint:
                _ephemeral_turn_hints.append(fm_hint)
        except Exception as e:
            log.debug(
                "failure_memory_inject_failed",
                agent_id=self.id,
                error=str(e),
            )
        # Failed LLM turns persist user+[ERROR] into history; a short nudge
        # like 继续 must still see that pending instruction (no text scan).
        try:
            user_content = _agent_recovery.attach_failed_turn_hint(
                history, user_content
            )
        except Exception:
            pass
        user_entry: dict = {"role": "user", "content": user_content}
        # 用户发图：opts.images（vision.parse_user_images 产出的内部格式）随
        # 本轮 user 消息进请求 — provider 按 supports_images 渲染多模态 parts
        # 或剥图留指引。历史里的用户图走 conversation 用户 turn（见 completion）。
        turn_images = (opts or {}).get("images")
        if turn_images:
            user_entry["images"] = turn_images
        messages.append(user_entry)

        # 5b. Turn hints & RESUME CHECKPOINT — isolated as separate trailing
        # user message(s) after user_entry, AND recorded on
        # ``self._last_turn_hint_messages`` so completion.py persists the exact
        # same message(s) into conversation_turns (UI chat_messages stays clean).
        # P1-1a (m03): omitting these from conversation_turns caused every
        # Run N -> Run N+1 boundary to drop the message sandwiched before
        # tool_turn_messages, shifting all subsequent tokens and wiping KV cache.
        turn_hint_messages: list[dict] = []
        if _ephemeral_turn_hints:
            hint_msg = {
                "role": "user",
                "content": "\n\n".join(_ephemeral_turn_hints),
            }
            messages.append(hint_msg)
            turn_hint_messages.append(hint_msg)
        hint = self._pending_resume_hint
        if hint:
            resume_msg = {"role": "user", "content": hint}
            messages.append(resume_msg)
            turn_hint_messages.append(resume_msg)
            self._pending_resume_hint = None
        self._last_turn_hint_messages = turn_hint_messages

        # 批次 D：请求级图片预算 offload——历史图片 base64 总量超预算时
        # 最老优先淘汰（确定性，不改输入；近期图片优先保留）。
        from hiveweave.services.vision import offload_old_images

        messages = offload_old_images(messages)

        return messages

    def _get_identity_prompt(self) -> str:
        """构建 identity prompt（缓存）。

        对齐 Elixir streamer.ex: build_identity_prompt/1。
        """
        # ⚠ 用 `getattr` 读缓存：本方法会被**半构造**的 agent 调用（测试常直接
        # `Agent.__new__` 造对象 —— P1-2 把 `_get_identity_prompt()` 接进 completion
        # 落库路径后，`test_prune_flush_at_compaction` 的两个用例即因此炸在这里）。
        # 与类级默认（如 `_context_rewrote = False`）同款：**未初始化 = 未缓存**，
        # 就地构建即可，不必要求调用方一定跑过 `__init__`。
        cached = getattr(self, "_identity_prompt", None)
        if cached is not None:
            return cached

        self._identity_prompt = build_identity_prompt(
            role=self.config.get("role", "executor"),
            role_type=self.config.get("role_type") or "",
            backstory=self.config.get("backstory", ""),
            name=self.config.get("name", ""),
            goal=self.config.get("goal", ""),
            model_id=self.config.get("model_id", ""),
            permission_type=self.config.get("permission_type") or "",
        )
        return self._identity_prompt

    async def _build_context_prompt(self, *, skip_handoffs: bool = False) -> str:
        """构建 context prompt（动态，每轮重建）。

        对齐 Elixir streamer.ex: build_context_prompt/1。

        skip_handoffs: trigger 调用时为 True — trigger 上下文的 Pending Tasks
        block 已包含 handoff 信息，context prompt 不再重复。
        """
        # Memories — 2026-08-01 注入模型：每轮只注入 project 共享层
        # （宪章类，团队对齐必需）。agent 私有记忆不每轮注入——对话历史
        # 已含 agent 写过的内容；压缩后由 store._do_compaction 把快照追加
        # 到 compacted_prefix 一次性注入（见 conversation/store.py）。
        memory_text = await self._memory.build_project_context(
            self.project_id
        )

        # Goals — ALWAYS inject (byte-stable per turn).
        # T4.1（run 首请求零命中根因）：旧「dirty 才注入、注入后清标记」让
        # 同一 run 第 1 轮带 goals 块、第 2 轮没有 → system 段逐轮变化 →
        # 前缀缓存从 System 2 起整体失配（TEST_DSH_35：1,994,408 tokens 浪费）。
        # 改为每轮注入当前内容：内容未变时逐轮字节一致（前缀稳定命中）；
        # 内容变更时缓存本就该失效。dirty 标记仍按版本记录清掉 —— 它是
        # agents/trigger.py 后台「目标更新」通知的独立信号，不能停摆。
        goals = await charter_service.read_goals(self.project_id)
        if charter_service.goals_dirty(self.id, self.project_id):
            cur_ver = charter_service.get_goals_version(self.project_id)
            await charter_service.set_agent_goals_version(self.id, cur_ver)

        # Org directory — ALWAYS inject (同 T4.1；org_dirty 标记同理保留给
        # 其既有消费方，注入本身不再受其门控)。
        org_directory = await self._org.build_org_directory(self.project_id) or ""
        if self._org.org_dirty(self.id, self.project_id):
            cur_org_ver = self._org.get_org_version(self.project_id)
            await self._org.set_agent_org_version(self.id, cur_org_ver)

        # Involvement level
        involvement = self.config.get("involvement_level", "medium")

        # Bound skills
        bound_skills_json = self.config.get("bound_skills", "[]")
        skills_section = SkillRegistryService.build_active_skills_section(
            bound_skills_json
        )

        # Handoffs (accepted, for context)
        # FIX(trigger-dedup): trigger 上下文已包含 handoff 信息，跳过以避免重复
        from hiveweave.services.handoff import HandoffService

        handoff_service = HandoffService()
        if skip_handoffs:
            handoffs = None
        else:
            handoffs = await handoff_service.get_accepted_handoffs(
                self.project_id, self.id
            )

        # Project rules from charter (CEO 摸底后填入)
        project_rules = ""
        try:
            charter_data = await charter_service.read_charter(self.project_id)
            if charter_data and charter_data.get("project_rules"):
                project_rules = charter_data["project_rules"]
        except Exception:
            log.debug("read_charter for project_rules failed", project_id=self.project_id, exc_info=True)

        workspace_path = ""
        try:
            workspace_path = await self._get_workspace_path()
        except Exception:
            log.debug(
                "workspace_path for context failed",
                agent_id=self.id,
                exc_info=True,
            )

        context = build_context_prompt(
            agent_id=self.id,
            memories=None,  # memory_text 单独传（见下），不走 memories list
            handoffs=handoffs,
            goals=goals,
            involvement_level=involvement,
            bound_skills=bound_skills_json,
            memory_text=memory_text,
            project_rules=project_rules,
            workspace_path=workspace_path,
            role=str(self.config.get("role") or ""),
        )

        # 追加 skills section
        if skills_section:
            context = f"{context}\n\n{skills_section}"

        # 追加 org directory (仅 org chart 变更后首次对话注入)
        if org_directory:
            context = f"{context}\n\n{org_directory}"

        # P2-11：为决策者（CEO/Coordinator）注入一次性的只读工具链边界提示，
        # 按实例缓存保持跨 turn 字节恒定（不引发 System 2 漂移）。
        try:
            from hiveweave.services.policy import infer_role_family

            if infer_role_family(self.config) in ("ceo", "coordinator"):
                adv = getattr(self, "_host_env_advisory_cache", None)
                if adv is None:
                    from hiveweave.services.host_env.probes.toolchain import (
                        build_sandbox_toolchain_advisory,
                    )

                    adv = build_sandbox_toolchain_advisory()
                    self._host_env_advisory_cache = adv
                if adv:
                    context = f"{context}\n\n{adv}"
        except Exception as _adv_err:
            log.debug(
                "host_env_advisory_failed",
                agent_id=self.id,
                error=str(_adv_err),
            )

        return context

    # ── 内部: 模型 & 工具 ────────────────────────────────────

    async def _get_model_config(self) -> dict | None:
        """获取模型配置；按 tier 主备解析，不再全池 round-robin。

        解析链: role_family → tier → resolve_model(primary→backup)
        向后兼容: 若 tier 未配置任何主备，退化为旧 pick_from_pool。
        """
        model_id = self.config.get("model_id")
        try:
            from hiveweave.services.policy import model_tier_for_agent

            tier = model_tier_for_agent(self.config)
            resolved = await self._model_service.resolve_model(
                tier=tier,
                preferred=model_id,
            )
            if resolved:
                return resolved
        except Exception as e:
            log.debug("model_tier_resolve_failed", error=str(e))

        # Fallback: direct lookup by model_id
        if not model_id:
            return None
        return await self._model_service.get(model_id)

    async def _oneshot_llm(
        self, model_config: dict, system_prompt: str, user_prompt: str,
        *, request_type: str = "oneshot",
    ) -> str:
        """Streaming one-shot completion on an explicit model config.

        Shared by review tools (author's model) and request_code_audit
        (peer model when the live team has another family).

        批 B（审计 P0·L6）：旧实现是非流式单发（``stream=False`` +
        ``Accept: application/json``），httpx read 等效「总时长墙」，
        request_code_audit 69-86% 卡死在 111-112s。现走 SSE 流式
        （``llm/streamer/oneshot``）：超时单位 = 事件间隔（idle 看门狗）
        + 独立总时长帽；重试只对连接失败/立即拒绝生效；usage 进
        llm_usage 记账（``request_type`` 默认 "oneshot" —— review 套件
        各工具共用同一回调漏斗，无法在漏斗处区分，留本参数作接缝）。
        """
        if not model_config:
            raise NoModelConfiguredError("No model configured for oneshot LLM")

        from hiveweave.llm.provider import provider_factory
        from hiveweave.llm.streamer.oneshot import (
            record_oneshot_usage,
            stream_oneshot_with_retry,
        )

        provider = provider_factory.create(model_config)
        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ]
        result = await stream_oneshot_with_retry(
            provider, messages, agent_id=self.id, temperature=0.3,
        )
        await record_oneshot_usage(
            agent_id=self.id,
            project_id=self.project_id,
            provider=provider,
            model_config=model_config,
            result=result,
            request_type=request_type,
        )
        text = result["text"]
        if not text and result.get("thinking"):
            # Review 回调专属的 reasoning 回退：审查结论可能被 reasoning
            # 模型写进 reasoning/thinking（test_review_llm_callback_retry
            # 钉住）。流式形状下该内容走 thinking 通道；回退语义与旧单发
            # 实现一致，留在消费方（compactor 的「content 空 = 失败」守卫
            # 依赖共享解析器不做这一步）。
            text = str(result["thinking"])
        return text

    async def _review_llm_callback(self, system_prompt: str, user_prompt: str) -> str:
        """LLM callback for review tools — streaming one-shot LLM call.

        Uses the agent's model config + provider to call the LLM with
        system_prompt + user_prompt and return the text response.
        This is used by run_code_review / run_tests / etc.
        request_code_audit uses ``_oneshot_llm`` with a peer-team model.

        持全局 LLM 信号量（与流式调用同帽；信号量只在 HTTP 请求级占槽，
        tool 执行期间父 stream 已释放，无自死锁）。流式 + idle 看门狗 +
        总时长帽语义见 ``_oneshot_llm`` / ``llm/streamer/oneshot.py``。
        """
        model_config = await self._get_model_config()
        if model_config is None:
            raise NoModelConfiguredError("No model configured for review LLM callback")
        return await self._oneshot_llm(model_config, system_prompt, user_prompt)

    async def _get_tool_definitions(self) -> list[dict]:
        """获取工具定义列表（family-aware；硬能力由 PolicyService 在 evaluate 时再挡）。"""
        mode = await permission_service.get_permission_mode(self.id)
        role_type = resolve_prompt_role_type(
            self.config.get("permission_type"),
            self.config.get("role_type"),
        )
        tool_names = permission_service.get_tools_for_agent({
            **self.config,
            "role": self.config.get("role") or role_type,
            "permission_type": self.config.get("permission_type") or role_type,
            "permission_mode": mode,
        })
        if not tool_names:
            tool_names = permission_service.get_tools_for_mode(mode)

        if not tool_names and mode == "custom":
            allowed_raw = self.config.get("allowed_tools", "[]")
            try:
                tool_names = json.loads(allowed_raw) if isinstance(
                    allowed_raw, str
                ) else (allowed_raw or [])
            except (json.JSONDecodeError, TypeError):
                tool_names = []

        # T3.2: 宿主不暴露的工具（Windows pwsh 宿主上的 bash/bash_main）
        # 不进模型工具表 —— custom 模式的存量 allowed_tools 也一并过滤。
        from hiveweave.services.host_env import filter_tools_for_host

        visible_names = filter_tools_for_host(tool_names)

        # T16 一期（auto 回合出口模式）：commit_turn 从模型工具面下架，
        # 唯一合法中途挂起 wait_on 上架。实现/schema 保留在代码里（legacy
        # 用）；幻觉调用在 auto 下也仍有注册实现可回执。legacy 模式零变化。
        from hiveweave.config import turn_exit_mode

        if turn_exit_mode() == "auto":
            visible_names = [
                n for n in visible_names if n != "commit_turn"
            ]
            if "wait_on" not in visible_names:
                visible_names = [*visible_names, "wait_on"]

        # MCP 绑定即用（45 轮 #9）：绑定的 server 工具按公开名追加进
        # 工具表（schema 来自 tools/list 原样透传）。best-effort：supervisor
        # 失败/降级 → 该 server 工具静默不可见；执行层再按绑定二次校验。
        mcp_defs: list[dict] = []
        try:
            from hiveweave.services import mcp_supervisor

            await mcp_supervisor.ensure_agent_tools_synced(self.id)
            bound = await mcp_supervisor.agent_bound_servers(self.id)
            for server in bound:
                for public_name in mcp_supervisor.server_tool_names(server):
                    entry = mcp_supervisor.get_tool_entry(public_name)
                    if entry is None:
                        continue
                    mcp_defs.append({
                        "type": "function",
                        "function": {
                            "name": public_name,
                            "description": entry.description
                            or f"MCP tool {entry.raw_name} on server {server}.",
                            "parameters": entry.input_schema
                            or {"type": "object", "additionalProperties": True},
                        },
                    })
        except Exception as mcp_err:  # noqa: BLE001 — fail-open
            log.debug("mcp_tool_defs_skip", agent_id=self.id, error=str(mcp_err))

        # KV 前缀纪律（审计 L4）：mcp 段按公开名字典序，绑定/解绑不改顺序
        mcp_defs.sort(key=lambda d: d["function"]["name"])
        return _build_tool_definitions(visible_names) + mcp_defs

    def _get_max_tool_rounds(self) -> int:
        """获取 tool loop 最大轮次。所有角色统一 600 次。"""
        return DEFAULT_MAX_TOOL_ROUNDS

    async def _get_workspace_path(self) -> str:
        """获取工作区路径（每轮 chat 开始会清空缓存）。

        优先使用 agent 专属的 worktree 路径（agents.workspace_path），
        实现 agent 间工作区隔离。Executor / builder coordinator 若未绑定或
        路径失效，会懒创建 worktree 并写回 DB（不依赖仅启动时的 lifespan
        recovery）。CEO/HR 强制项目根（并清掉误绑的 worktree 路径）；
        恢复失败时回退到项目根目录。

        VERIFY 取证走 bash_main / browse_main，不在这里按任务标题改 cwd。
        **不要**因 VERIFY 清掉 agents.workspace_path：绑定是 merge/reconcile
        的路标；把「本轮走 MAIN」写成「抹掉绑定」后，approved 未 merge 的树
        会从账本消失，团队只能反复撞 merge 门。
        """
        if self._workspace_path is not None:
            return self._workspace_path

        import os as _os
        from pathlib import Path as _Path

        project_ws = await meta_db.get_project_workspace(self.project_id) or ""

        try:
            from hiveweave.services.org import OrgService
            from hiveweave.services.git_worktree import agent_gets_write_worktree

            org = OrgService()
            agent_row = await org.get_agent(self.id)
            if agent_row:
                ws = agent_row.get("workspace_path") or ""

                # CEO/HR must never work from a write worktree；builder
                # coordinator（family=coordinator 有 SOURCE_WRITE）保留自己的树
                if not agent_gets_write_worktree(agent_row):
                    if ws and "worktrees" in ws.replace("\\", "/"):
                        try:
                            await org.update_agent(self.id, {"workspace_path": None})
                        except Exception:
                            pass
                    self._workspace_path = project_ws
                    return self._workspace_path

                short_id = (agent_row.get("short_id") or "").strip()
                if project_ws and short_id:
                    try:
                        from hiveweave.services.git_worktree import (
                            _assignee_needs_write_worktree,
                            heal_workspace_binding_from_disk,
                        )

                        live = await heal_workspace_binding_from_disk(
                            org, self.id, project_ws, short_id, current_ws=ws,
                        )
                        if live:
                            ws = live
                        needs_write = await _assignee_needs_write_worktree(
                            project_ws, short_id
                        )
                        if not needs_write:
                            live_ok = (
                                bool(ws)
                                and _os.path.isdir(ws)
                                and (_Path(ws) / ".git").exists()
                            )
                            if not live_ok:
                                self._workspace_path = project_ws
                                return self._workspace_path
                            # idle / approved-unmerged with a live tree:
                            # stay on the tree so merge can still find it
                    except Exception:
                        pass

                if ws and _os.path.isdir(ws) and (_Path(ws) / ".git").exists():
                    self._workspace_path = ws
                    return self._workspace_path

                # Writer without a valid worktree — allocate now
                if project_ws and (_Path(project_ws) / ".git").exists():
                    from hiveweave.services.git_worktree import ensure_executor_worktree

                    # P0: 此处没有当前任务上下文（agent 不跟踪 current task），
                    # 不传 task_id → 落 hw/<shortId>/work 稳定分支；
                    # task_name 兼容保留但不再参与命名。
                    ensured = await ensure_executor_worktree(
                        self.project_id,
                        self.id,
                        task_name=agent_row.get("role") or "executor",
                    )
                    if ensured.get("success") and ensured.get("path"):
                        self._workspace_path = ensured["path"]
                        # P2: clear stale worktree_error on successful ensure
                        # — otherwise a prior failure's breadcrumb sticks on
                        # the agent forever even after recovery.
                        try:
                            await org.update_agent(
                                self.id, {"worktree_error": None}
                            )
                        except Exception:
                            pass
                        return self._workspace_path
                    # P2: persist worktree_error for non-skipped failures so
                    # ws=None+err=None inconsistency is diagnosable. A skipped
                    # result (no in-flight write tasks) is expected and must
                    # NOT set an error — agents doing VERIFY-only / idle stay
                    # clean. Real failures (git error, disk, etc.) leave a
                    # breadcrumb so reconcile / debug surfaces the cause.
                    if not ensured.get("skipped"):
                        err_msg = ensured.get("message") or "worktree ensure failed"
                        try:
                            await org.update_agent(
                                self.id, {"worktree_error": err_msg}
                            )
                        except Exception:
                            pass
        except Exception:
            pass  # 回退到项目根

        self._workspace_path = project_ws
        return self._workspace_path

    # ── 内部: 完成处理 ────────────────────────────────────────

    async def _handle_completion(
        self,
        result: dict,
        message: str,
        opts: dict,
    ) -> None:
        """正常完成处理。

        对齐 Elixir agent.ex:553 handle_info({ref, {:ok, ...}})。

        流程:
        1. 取消安全定时器
        2. 保存消息到 chat_messages + conversation store
        3. 标记 inbox 已读
        4. 状态 → idle
        5. 自检 re-trigger
        """
        return await _agent_completion.handle_completion(self, result, message, opts)

    def _compute_progress_fingerprint(
        self,
        obligations: list[dict],
        tool_calls: list,
        tasks_advanced: set[str],
    ) -> str:
        """Minimal fingerprint: task versions + tool outcome signals."""
        import hashlib

        parts: list[str] = []
        for t in obligations:
            parts.append(f"{t.get('id')}:{t.get('status')}")
        parts.sort()
        replied = any(
            isinstance(tc, dict)
            and ((tc.get("function") or {}).get("name") in (
                "send_message", "ask_agent", "notify_agent", "submit_task",
                "review_task", "claim_task", "write_file", "edit_file", "bash",
                "bash_main", "browse", "browse_main", "assert_visual",
                "game_run_case", "game_run_case_main",
                "spawn_subagent",
            ))
            for tc in (tool_calls or [])
        )
        parts.append(f"adv={','.join(sorted(tasks_advanced))}")
        parts.append(f"replied={int(replied)}")
        return hashlib.sha256("|".join(parts).encode()).hexdigest()

    @staticmethod
    def _is_empty_done_slice_turn(tool_calls: list) -> bool:
        """True when the turn only had commit_turn (or no tools) — hollow exit."""
        substantive = {
            "submit_task", "review_task", "claim_task", "create_task",
            "hire_agent", "write_file", "edit_file", "bash", "bash_main", "apply_patch",
            "browse", "browse_main", "assert_visual", "game_run_case",
            "game_run_case_main", "run_tests",
            "git_worktree_merge", "ask_agent", "send_message",
            "dispatch_task", "spawn_subagent",
        }
        names: set[str] = set()
        for tc in tool_calls or []:
            if not isinstance(tc, dict):
                continue
            n = (tc.get("function") or {}).get("name") or tc.get("name") or ""
            if n:
                names.add(n)
        if not names:
            return True
        return not (names & substantive)

    async def _enrich_hint_with_inbox(self, hint: str) -> str:
        """修 #2: 把未读 inbox 消息摘要拼进 hint，避免 retrigger 时遗漏紧急消息。"""
        try:
            pending = await self._inbox.get_pending_messages(self.id)
        except Exception:
            return hint
        if not pending:
            return hint
        # 构建简洁摘要：发件人 + 消息预览（截断）
        lines: list[str] = []
        for msg in pending[:5]:  # 最多 5 条，避免 hint 过长
            sender = msg.get("from_agent_name") or msg.get("from_agent_id", "?")
            if isinstance(sender, str) and len(sender) > 12:
                sender = sender[:12]
            preview = (msg.get("message") or "")[:80]
            lines.append(f"  - {sender}: {preview}")
        summary = "\n".join(lines)
        return (
            f"{hint}\n\n"
            f"[INBOX] 处理上述事项之前，先查看以下未读消息：\n{summary}"
        )

    async def _persist_gate_notice(
        self,
        title: str,
        body: str,
        *,
        footer: str = "",
    ) -> None:
        """Write a gate/park/escape notice into conversation for the next wake.

        Does **not** re-enter chat (no auto LLM). Persists via append_turn so
        the reason survives process restart and appears once in history.
        """
        parts = [f"[{title}]", (body or "").strip()]
        if footer:
            parts.append(footer.strip())
        notice = "\n".join(p for p in parts if p)
        if not notice.strip():
            return
        try:
            await self._conversation.append_turn(
                self.id,
                self.project_id,
                [{"role": "user", "content": notice}],
            )
        except Exception as e:
            # Fallback: ephemeral inject on next build if persist failed
            self._pending_resume_hint = notice
            log.warning(
                "persist_gate_notice_failed",
                agent_id=self.id,
                title=title,
                error=str(e),
            )

    async def _retrigger_slice_continue(self, hint: str) -> None:
        """ADR-002 切片续跑：门禁已 ok、仍有义务且本轮有进展时的下一片。

        批 C 第1步②：本方法取代 _retrigger_for_turn_gate —— 后者的门禁修复
        语义已退役（门禁修复 = run 关闭前的同 run 补步，见
        completion.build_gate_supplement_hint；不再有任何 source=turn_exit_gate
        的新 run）。切片续跑是设计内的跨 run 延续（source=turn_continue），
        与门禁修复彻底分流，遥测可区分。
        """
        await asyncio.sleep(SELF_RETRIGGER_DELAY_MS / 1000.0)
        if self._in_resume_cooldown():
            return
        if self.status != AgentState.IDLE:
            return
        # retrigger 前查 inbox，把未读消息摘要拼进 hint（与旧路径同款）
        hint = await self._enrich_hint_with_inbox(hint)
        log.info("turn_slice_continue", agent_id=self.id)
        spawn_background_task(
            self.chat(
                hint,
                opts={
                    "trigger": True,
                    "is_background": True,
                    "source": "turn_continue",
                },
            ),
            name=f"agent-{self.id}-turn-slice-continue",
        )

    def _cancel_productive_continue(self) -> None:
        t = getattr(self, "_productive_continue_timer", None)
        if t is not None:
            try:
                t.cancel()
            except Exception:
                pass
            self._productive_continue_timer = None

    def _arm_productive_continue(self) -> None:
        """TEST6 evening P2-5: schedule a short deferred wake after productive
        in_progress when same-turn slice budget is exhausted.

        Scheduler-layer (not unlimited slices). no-progress breaker still parks.
        Source ``productive_continue`` refills slice budget on next chat().
        """
        if not hasattr(self, "_productive_continue_timer"):
            self._productive_continue_timer = None
        if not hasattr(self, "_PRODUCTIVE_CONTINUE_DELAY_S"):
            self._PRODUCTIVE_CONTINUE_DELAY_S = 30.0
        self._cancel_productive_continue()
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        delay = float(self._PRODUCTIVE_CONTINUE_DELAY_S)

        def _fire() -> None:
            self._productive_continue_timer = None
            if self.status != AgentState.IDLE:
                return
            # T16 残尾尾巴：唤醒话术按模式分流（auto 下 commit_turn 已下架）。
            from hiveweave.config import turn_exit_mode

            if turn_exit_mode() == "auto":
                hint = (
                    "[PRODUCTIVE CONTINUE] Previous slice ended in_progress after "
                    "tool activity. Resume work; when blocked on an external "
                    "party park with wait_on(refs=[{\"kind\": \"task|agent|fact|user\","
                    " \"ref\": \"<id>\"}]) first, then just stop (the platform "
                    "auto-closes the turn)."
                )
            else:
                hint = (
                    "[PRODUCTIVE CONTINUE] Previous slice ended in_progress after "
                    "tool activity. Resume work; commit_turn(waiting/done_slice) "
                    "when blocked on an external party or finished."
                )
            log.info(
                "productive_continue_wake",
                agent_id=self.id,
                delay_s=delay,
            )
            spawn_background_task(
                self.chat(
                    hint,
                    opts={
                        "trigger": True,
                        "is_background": True,
                        "source": "productive_continue",
                    },
                ),
                name=f"agent-{self.id}-productive-continue",
            )

        self._productive_continue_timer = loop.call_later(delay, _fire)
        log.info(
            "productive_continue_armed",
            agent_id=self.id,
            delay_s=delay,
        )

    def _cancel_interrupted_resume(self) -> None:
        t = getattr(self, "_interrupted_resume_timer", None)
        if t is not None:
            try:
                t.cancel()
            except Exception:
                pass
            self._interrupted_resume_timer = None

    def _arm_interrupted_resume(self, task_refs: list[str]) -> None:
        """slack-clone_01 P1-3: STALL BREAK 未停泊且名下有 running 任务时，
        延迟补偿唤醒一次。

        缺口：首轮 stall break 后 agent 直接 idle，running 任务冻结到 20min
        task-stall 催办才动（A020 M6 卡 30min）。这里 ~45s 后唤醒，引导
        agent 先核实磁盘/账本状态再续跑或收口。已停泊（parked）不进入此路径。
        """
        if not task_refs:
            return
        if not hasattr(self, "_interrupted_resume_timer"):
            self._interrupted_resume_timer = None
        if not hasattr(self, "_INTERRUPTED_RESUME_DELAY_S"):
            self._INTERRUPTED_RESUME_DELAY_S = 45.0
        self._cancel_interrupted_resume()
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        delay = float(self._INTERRUPTED_RESUME_DELAY_S)
        refs_blob = ", ".join(task_refs[:8])

        def _fire() -> None:
            self._interrupted_resume_timer = None
            if self.status != AgentState.IDLE:
                return
            # TEST_DSH_24 审计：守卫扩全停泊 disposition——commit_turn(waiting)
            # 映射 waiting_agent/waiting_human/waiting_timer（不止 blocked）。
            # 已合法停泊的 agent 不补偿唤醒（绕过 wait contract 匹配 + 空烧）；
            # 断流路径 disposition 停留在 chat 进入时的 "runnable"，不受影响。
            _parked = {"blocked", "waiting_human", "waiting_agent",
                       "waiting_timer", "complete"}
            if self.disposition in _parked:
                return
            # T16 残尾尾巴：唤醒话术按模式分流（auto 下 commit_turn 已下架）。
            from hiveweave.config import turn_exit_mode

            if turn_exit_mode() == "auto":
                hint = (
                    f"[TASK INTERRUPTED] Previous turn ended early (tool-loop "
                    f"stall). Tasks still open under you: {refs_blob}. "
                    f"Verify current state from disk/ledger first, then resume "
                    f"with smaller steps. If external input is needed, park "
                    f"with wait_on(refs=[{{\"kind\": \"task|agent|fact|user\", "
                    f"\"ref\": \"<id>\"}}]) first, then just stop (commit_turn "
                    f"is delisted; the platform auto-closes the turn)."
                )
            else:
                hint = (
                    f"[TASK INTERRUPTED] Previous turn ended early (tool-loop "
                    f"stall). Tasks still open under you: {refs_blob}. "
                    f"Verify current state from disk/ledger first, then resume "
                    f"with smaller steps; commit_turn(in_progress) to keep "
                    f"working, or commit_turn(waiting/blocked) with a ref if "
                    f"external input is needed."
                )
            log.info(
                "interrupted_resume_wake",
                agent_id=self.id,
                task_refs=task_refs[:8],
                delay_s=delay,
            )
            spawn_background_task(
                self.chat(
                    hint,
                    opts={
                        "trigger": True,
                        "is_background": True,
                        "source": "interrupted_resume",
                    },
                ),
                name=f"agent-{self.id}-interrupted-resume",
            )

        self._interrupted_resume_timer = loop.call_later(delay, _fire)
        log.info(
            "interrupted_resume_armed",
            agent_id=self.id,
            task_refs=task_refs[:8],
            delay_s=delay,
        )

    # ── T16 auto：预算掐断延续唤醒（原 T16 唤醒兜底的落点）──────────

    def _cancel_budget_continue(self) -> None:
        t = getattr(self, "_budget_continue_timer", None)
        if t is not None:
            try:
                t.cancel()
            except Exception:
                pass
        self._budget_continue_timer: asyncio.TimerHandle | None = None
        self._budget_continue_armed_run: str | None = None

    def _arm_budget_continue(self, run_id: str | None = None) -> None:
        """T16 auto 预算掐断兜底：+10min 延续唤醒，幂等键 per-run。

        同一 run 只武装一次（重复收口/并发路径不会双排）；任一新 run 开始
        （chat() 入口 ``_cancel_budget_continue``）即作废 —— 已有人在续跑。
        唤醒走 ``source="budget_continue"``（外部语义，回填 slice budget）。

        【dead — T16 增补（09-30）】auto 模式回合墙钟预算已退役：tool_loop
        不再武装 budget_deadline ⇒ 预算停（interrupted）不可达 ⇒ 本武装点
        当前无调用路径（completion 的 dead 分支是唯一调用者）。保留代码供
        灰度回切 / 旁路结果防御；唯一仍活跃的关联动作是 chat() 入口的
        ``_cancel_budget_continue``（对未武装 timer 是无害 no-op）。
        """
        armed_key: str = run_id or str(
            getattr(self, "_current_run_id", None) or ""
        )
        if getattr(self, "_budget_continue_armed_run", None) == armed_key:
            return  # 幂等：同 run 已排
        if not hasattr(self, "_budget_continue_timer"):
            self._budget_continue_timer = None
        if not hasattr(self, "_BUDGET_CONTINUE_DELAY_S"):
            self._BUDGET_CONTINUE_DELAY_S = 600.0
        self._cancel_budget_continue()
        if not armed_key:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        delay = float(self._BUDGET_CONTINUE_DELAY_S)
        self._budget_continue_armed_run = armed_key

        def _fire() -> None:
            self._budget_continue_timer = None
            armed_run = getattr(self, "_budget_continue_armed_run", None)
            self._budget_continue_armed_run = None
            if self.status != AgentState.IDLE:
                return
            hint = (
                "[BUDGET CONTINUE] Your previous turn was cut by the turn "
                "budget and marked interrupted. Work already done is kept. "
                "Resume from where the ledger stands (smaller slices); stop "
                "outputting when obligations are settled, or wait_on(refs) "
                "to suspend legally."
            )
            log.info(
                "budget_continue_wake",
                agent_id=self.id,
                run_id=armed_run,
                delay_s=delay,
            )
            spawn_background_task(
                self.chat(
                    hint,
                    opts={
                        "trigger": True,
                        "is_background": True,
                        "source": "budget_continue",
                    },
                ),
                name=f"agent-{self.id}-budget-continue",
            )

        self._budget_continue_timer = loop.call_later(delay, _fire)
        log.info(
            "budget_continue_armed",
            agent_id=self.id,
            run_id=armed_key,
            delay_s=delay,
        )

    async def _handle_empty_response(
        self,
        result: dict,
        current_messages: list[dict],
    ) -> bool:
        """空响应处理。

        对齐 Elixir agent.ex:587 handle_info({ref, {:empty, ...}})。

        - retry_count + 1
        - 如果 > MAX_EMPTY_RETRIES: 升级上级，返回 False
        - 否则: 退避 [5s, 15s, 45s]，返回 True（重试）

        Returns:
            True = 重试, False = 已升级上级（退出循环）
        """
        return await _agent_recovery.handle_empty_response(self, result, current_messages)

    async def _escalate_empty_response(self) -> None:
        """空响应超限，升级到上级。

        对齐 Elixir agent.ex:610 escalate_empty/1。

        流程:
        1. 清理 streaming placeholder（防止僵尸消息）
        2. 标记 pending inbox 已读（避免重复触发）
        3. 通知上级 agent
        4. 状态 → idle
        """
        return await _agent_recovery.escalate_empty_response(self)

    async def _handle_error(
        self, error: Exception, partial_result: dict | None = None
    ) -> None:
        """错误处理。

        对齐 Elixir agent.ex:644 handle_info({:DOWN, ref, :process, ...})。

        BUG-032 修复: 先广播 error 事件再 reset_to_idle。之前顺序导致
        前端先收到 status→idle 再收到 error，错误信息可能因 streamDraft
        已被清理而无法展示。参考 OpenCode SSE 错误模式：错误事件作为终止
        信号先于状态变更到达。

        ``partial_result``：断流时 streamer 返回的 error result（含已产出
        的 tool_turn_messages），透传给 recovery 持久化中间轮，避免断流
        丢失已完成产出（参考 DSH 事件溯源）。
        """
        return await _agent_recovery.handle_error(self, error, partial_result)

    async def _maybe_schedule_upstream_recovery(self, error: Exception) -> None:
        """上游死亡（403 RegionError / 5xx 重试耗尽 / 流空转重试耗尽等）→ durable 自动重醒。

        TEST_DSH_63 批3 组4：run 永久死亡后 agent 此前无任何自动恢复 ——
        6 个 run 死于同一 30 秒抖动窗、全员停摆到人工介入。现按 DSH 参照
        哲学：死亡可接受、恢复靠 durable 触发 —— 判定真时给**同一 agent**
        排一次自动唤醒（60s/180s/600s… 退避、封顶 6 次可续期——T33.3
        2026-09-29，次数持久化在 agent_waits 行上，机制与口径见
        :func:`hiveweave.services.wait_contract.schedule_upstream_recovery_wait`）；
        6 次耗尽仍死 → 停止重醒，交人工（ORG_ESCALATION，独立去重）。

        TEST_DSH_64 #6：判定扩为 ``is_upstream_death(error) or
        is_stream_idle_exhausted(error)`` —— 后者是流空转（首 chunk 后
        150s 静默）同请求重试 1 次仍空转的**耗尽终态**，此前不接重醒。

        位置契约：必须在 ``_handle_error`` **之前**调用 —— handle_error 会
        置位 give-up latch / resume cooldown，但排队本身走 DB 等待行，不受
        两者影响；唤醒 trigger 侧由 ``upstream_recovery`` source 穿透闩。

        best-effort：判定/排队/通知任何一步失败都只记日志，绝不改变既有
        错误治理控制流。
        """
        try:
            # TEST_DSH_64 #6：流空转重试耗尽（stream_idle_exhausted）也接
            # durable 重醒 —— idle 原 PermanentError(status=None) 无 region
            # 文案无 marker，is_upstream_death 判 False，64 现场重醒排队 0 条。
            # ⚠ 只接**耗尽终态**窄谓词；不许把 is_upstream_death 本身扩到
            # idle（它与 60s 快熔共判据，扩它 = 慢流对全项目关闸），也不碰熔断。
            if not (
                is_upstream_death(error) or is_stream_idle_exhausted(error)
            ):
                return
        except Exception as e:  # noqa: BLE001 — 判定故障不拦错误治理
            log.debug(
                "upstream_death_check_failed",
                agent_id=self.id,
                error=str(e),
            )
            return
        run_id = str(getattr(self, "_current_run_id", None) or "")
        project_id = str(getattr(self, "project_id", None) or "")
        try:
            from hiveweave.services.wait_contract import (
                schedule_upstream_recovery_wait,
            )

            outcome = await schedule_upstream_recovery_wait(
                project_id, self.id, run_id=run_id
            )
        except Exception as e:  # noqa: BLE001 — 排队失败退化为旧行为
            outcome = None
            log.warning(
                "upstream_recovery_schedule_failed",
                agent_id=self.id,
                error=str(e),
            )
        if outcome and outcome.get("exhausted"):
            try:
                from hiveweave.services import health_notice

                await health_notice.notify_upstream_recovery_exhausted(
                    project_id, self.id, int(outcome.get("attempt") or 3)
                )
            except Exception as e:  # noqa: BLE001
                log.warning(
                    "upstream_recovery_exhausted_notice_failed",
                    agent_id=self.id,
                    error=str(e),
                )
        # 观测面：死亡进通知去重窗（≥2 次/300s 才汇总给 CEO，见
        # health_notice.notify_upstream_deaths）。耗尽升级单独发，不经此窗。
        try:
            from hiveweave.services import health_notice

            await health_notice.notify_upstream_deaths(
                project_id, self.id, run_id
            )
        except Exception as e:  # noqa: BLE001
            log.debug(
                "upstream_death_notice_failed",
                agent_id=self.id,
                error=str(e),
            )

    async def _park_after_quota_exhausted(
        self,
        *,
        inbox_ids: list[str],
        error_msg: str,
        reset_at_epoch: float | None,
        reason: str = "daily_quota",
        is_daily: bool = False,
    ) -> None:
        """Park agent until quota reset — stop doomed 429 retry loops (TEST20 P0-B)."""
        return await _agent_recovery.park_after_quota_exhausted(self, inbox_ids=inbox_ids, error_msg=error_msg, reset_at_epoch=reset_at_epoch, reason=reason, is_daily=is_daily)

    async def _count_recent_ask_gate_rejections(self, window_ms: int = 30 * 60 * 1000) -> int:
        """Count recent commit_turn rejections caused by UNREPLIED_ASKS (DB evidence).

        The in-memory ``_unreplied_asks_streak`` resets every run, so the escape
        valve could never reach its threshold across runs. This queries the
        durable run ledger for failed commit_turn steps whose error mentions
        unreplied asks within ``window_ms``, giving a cross-run cumulative
        streak. Best-effort: returns 0 on any failure.
        """
        try:
            from hiveweave.db import project as project_db

            since_ms = int(time.time() * 1000) - window_ms
            rows = await project_db.query(
                self.id,
                "SELECT COUNT(*) AS c FROM run_steps rs "
                "JOIN agent_runs ar ON ar.id = rs.run_id "
                "WHERE ar.agent_id = ? AND rs.tool_name = 'commit_turn' "
                "AND rs.status = 'failed' "
                "AND rs.error LIKE '%有未回复的 ask%' "
                "AND rs.started_at >= ?",
                [self.id, since_ms],
            )
            if rows:
                return int(rows[0]["c"] or 0)
        except Exception as e:
            log.debug("ask_gate_rejection_count_failed", error=str(e))
        return 0

    async def _park_after_stream_timeouts(
        self, *, inbox_ids: list[str], error_msg: str
    ) -> None:
        """After consecutive stream total timeouts: park waiting + wake parent.

        TEST21 M5: payload lists assignee's open tasks, marks owner_parked,
        and escalates with ``[PARKED WITH TASKS]`` (facts + suggested actions).
        """
        return await _agent_recovery.park_after_stream_timeouts(self, inbox_ids=inbox_ids, error_msg=error_msg)

    # ── 内部: thinking 心跳 ──────────────────────────────────

    _HEARTBEAT_INTERVAL_S: float = 5.0
    """心跳间隔（秒）。每 5 秒发一次 thinking 事件，让前端知道 agent 还在工作。"""

    def _start_heartbeat(self) -> None:
        """启动 thinking 心跳任务。

        在 LLM 调用期间周期性广播 thinking 事件，让前端在 agent
        长时间无输出（thinking 模式/多轮工具调用）时不至于"看似卡死"。
        首个 text_delta/thinking_delta/tool_call_start 事件会停止心跳。
        """
        if self._heartbeat_task is not None:
            return
        self._heartbeat_active = True
        self._heartbeat_task = asyncio.create_task(
            self._heartbeat_loop(), name=f"agent-{self.id}-heartbeat"
        )

    async def _heartbeat_loop(self) -> None:
        """心跳循环 — 每 N 秒广播一次 thinking 事件。"""
        elapsed = 0.0
        try:
            while self._heartbeat_active:
                await asyncio.sleep(self._HEARTBEAT_INTERVAL_S)
                if not self._heartbeat_active:
                    break
                elapsed += self._HEARTBEAT_INTERVAL_S
                self._broadcast_stream_event({
                    "type": "thinking",
                    "elapsed_s": elapsed,
                    "agentId": self.id,
                })
        except asyncio.CancelledError:
            pass

    def _stop_heartbeat(self) -> None:
        """停止 thinking 心跳任务。"""
        self._heartbeat_active = False
        if self._heartbeat_task is not None:
            self._heartbeat_task.cancel()
            self._heartbeat_task = None

    # ── 内部: 安全超时 ────────────────────────────────────────

    def _start_safety_timer(self) -> None:
        """No agent-level session wall clock.

        The streamer-level turn budget (always on, ~570s hard cap with
        graceful checkpoint) enforces the wall clock. Hung LLM is the
        stream idle watchdog; hung tools are declared timeouts or bash's
        own kill; stuck agents are stall/silence. The agent layer does
        not double-kill at 10 minutes.
        """
        self._cancel_safety_timer()

    def _extend_safety_timer(self, extra_s: float) -> None:
        """No-op: wall clock lives in the streamer turn budget; spawn is
        already off-turn."""
        return

    def _cancel_safety_timer(self) -> None:
        """取消安全定时器。"""
        if self._safety_timer is not None:
            self._safety_timer.cancel()
            self._safety_timer = None

    def _on_safety_timeout_sync(self) -> None:
        """安全超时同步回调（由事件循环 call_later 调用）。

        只做最小操作：设置取消原因 + 取消 LLM task。
        异步清理在 _run_llm 的 CancelledError handler 中执行。
        """
        log.warning(
            "safety_timeout",
            agent_id=self.id,
            msg="safety timeout callback cancelling LLM task",
        )
        self._cancel_reason = "safety_timeout"
        if self._llm_task and not self._llm_task.done():
            self._llm_task.cancel()

    async def _handle_safety_timeout(self) -> None:
        """安全超时异步清理。

        与 _handle_error 统一的非致命中断策略（计数 + 冷却 resume + 超限放弃）:
        - 未超限: 不 ACK inbox（消息保持未读）+ RESUME CHECKPOINT + 冷却 resume
        - 连续超限: ACK inbox 放弃本轮 + 升级上级一次 —— 堵住
          「卡住中断 → 90s 冷却 → 再卡住」的无限死循环，且不再注入
          CHECKPOINT 撑大上下文让下一轮更易超时
        - 记录 work_log，便于监控/stall watchdog 关联
        """
        return await _agent_recovery.handle_safety_timeout(self)

    async def force_interrupt_stuck_stream(self, *, reason_detail: str = "") -> bool:
        """P0-3 streaming 僵尸强制中断（game_time sweep 调用）。

        safety timer 单点失效时的外部兜底；复用 safety_timeout 恢复账。
        """
        return await _agent_recovery.force_interrupt_stuck_stream(
            self, reason_detail=reason_detail
        )

    async def _ack_inbox_on_give_up(self, inbox_ids: list[str]) -> None:
        """ACK noisy inbox on give-up but keep review/escalation/ask wakes.

        MERGE PROXY heal still runs for approved creator duties (assignment,
        not progress催). No synthetic [LEDGER REVIEW] / [MERGE PENDING] inject.
        """
        to_ack, to_spare = await self._inbox.partition_give_up_ack(
            self.id, list(inbox_ids or [])
        )
        if to_ack:
            await self._inbox.mark_read_by_ids(self.id, to_ack)
        if to_spare:
            await self._inbox.ensure_wake(self.id, to_spare)
        log.warning(
            "llm_error_inbox_selective_ack",
            agent_id=self.id,
            inbox_acked=len(to_ack),
            inbox_spared=len(to_spare),
            consecutive_errors=self._consecutive_errors,
        )
        await self._inject_ledger_review_wake()

    async def _inject_ledger_review_wake(self) -> None:
        """On give-up: MERGE PROXY for approved creator duties only.

        Does **not** inject [LEDGER REVIEW] / [MERGE PENDING] inbox催
        (2026-08-17). Spare/ensure_wake already keeps real task wakes.
        """
        try:
            from hiveweave.services.task import TaskService

            obl = await TaskService().get_actionable_obligations(
                self.project_id, self.id
            )
        except Exception as e:
            log.debug("ledger_obligations_lookup_failed", error=str(e))
            return
        merge = [
            t
            for t in (obl or [])
            if t.get("role_hint") == "creator"
            and t.get("status") == "approved"
            and not _task_merge_already_recorded(t)
        ]
        if not merge:
            return
        try:
            from hiveweave.services.merge_proxy import escalate_merge_proxy

            for t in merge[:5]:
                await escalate_merge_proxy(
                    self.project_id,
                    t,
                    reason="creator_give_up",
                    trigger=True,
                )
        except Exception as e:
            log.debug(
                "merge_proxy_on_give_up_failed",
                agent_id=self.id,
                error=str(e),
            )

    async def _escalate_turn_interruption(self, *, reason: str) -> None:
        """连续中断超限，给上级发一次升级消息。

        每个失败 streak 只升级一次（计数恰好越限的那次）——后续连续失败仍
        选择性 ACK inbox 止血，但不重复打扰上级，避免「升级 → 上级追问 → 再失败 →
        再升级」的跨 agent 振荡。成功后计数归零，新的 streak 会再次升级。
        best-effort：升级失败只记日志，不阻断清理流程。
        """
        return await _agent_recovery.escalate_turn_interruption(self, reason=reason)

    async def _handle_cancel(self) -> None:
        """用户取消处理。

        对齐 Elixir agent.ex:131 handle_cast(:cancel)。
        """
        return await _agent_recovery.handle_cancel(self)

    # ── 内部: expect_reply 回复检查 ──────────────────────────

    async def _check_unreplied_expect_report(
        self, tool_calls: list
    ) -> list[dict]:
        """检查这轮处理的 inbox 消息中，是否有 expect_report=1 但没被 send_message 回复的。

        精准检测：A 收到 B/C/D 要求回复的消息，只回复了 B → 仍返回 C/D 的消息。
        不再因为"调了 send_message"就认为全部已回复。

        返回需要回复的消息列表（空列表 = 不需要提示）。
        """
        if not self.pending_inbox_msg_ids:
            return []

        pending = await self._inbox.get_pending_messages(self.id)
        msg_ids_set = set(self.pending_inbox_msg_ids)
        target_msgs = [m for m in pending if m["id"] in msg_ids_set]

        # Structural only: expect_report (ask-chain downgrade clears it)
        expect_reply_msgs = [
            m
            for m in target_msgs
            if m.get("expect_report")
        ]
        if not expect_reply_msgs:
            return []

        # 批量解析 from_agent_id → name（避免 N+1 查询）
        from_ids = {m.get("from_agent_id", "") for m in expect_reply_msgs if m.get("from_agent_id")}
        name_map: dict[str, str] = {}
        for fid in from_ids:
            agent = await meta_db.get_agent_by_id(fid)
            if agent:
                name_map[fid] = agent.get("name", fid[:8])
        for m in expect_reply_msgs:
            fid = m.get("from_agent_id", "")
            m["from_name"] = name_map.get(fid, fid[:8])

        # 从 tool_calls 中提取 send_message 的实际收件人
        replied_to: set[str] = set()
        for tc in tool_calls:
            if not isinstance(tc, dict):
                continue
            func = tc.get("function", {})
            if func.get("name") != "send_message":
                continue
            raw_args = func.get("arguments", "")
            if isinstance(raw_args, str):
                try:
                    args = json.loads(raw_args)
                except (json.JSONDecodeError, TypeError):
                    continue
            elif isinstance(raw_args, dict):
                args = raw_args
            else:
                continue
            recipients = args.get("recipients") or args.get("to") or []
            if isinstance(recipients, str):
                recipients = [recipients]
            replied_to.update(recipients)

        # 如果没有调 send_message，全部未回复
        if not replied_to:
            return expect_reply_msgs

        # 精准过滤：只保留 A 没有回复的消息
        unreplied: list[dict] = []
        for m in expect_reply_msgs:
            from_id = m.get("from_agent_id", "")
            from_name = m.get("from_name", "")
            if from_id in replied_to or (from_name and from_name in replied_to):
                continue  # 已回复
            unreplied.append(m)

        return unreplied

    async def _build_reply_hint(self, unreplied_msgs: list[dict]) -> str:
        """构建精准回复提示：列出已回复和未回复的人。

        场景: A 收到 B/C/D/E 消息，B/C/D 要求回复，A 只回复了 B。
        提示应明确告诉 A："你已回复 B，但 C/D 仍未回复"。
        """
        # unreplied_msgs 已带有 from_name（由 _check_unreplied_expect_report 解析）
        unreplied_details: list[str] = []
        unreplied_names: list[str] = []
        for m in unreplied_msgs:
            name = m.get("from_name") or m.get("from_agent_id", "?")[:8]
            unreplied_names.append(name)
            preview = (m.get("message") or "")[:60]
            unreplied_details.append(f"  ❌ {name}：{preview}")

        # 查找本轮已回复的人
        replied_names: list[str] = []
        if self.pending_inbox_msg_ids:
            pending = await self._inbox.get_pending_messages(self.id)
            unreplied_ids = {m["id"] for m in unreplied_msgs}
            # 需要解析名字的 from_id 集合
            replied_from_ids = [
                m.get("from_agent_id", "") for m in pending
                if m["id"] in self.pending_inbox_msg_ids
                and m["id"] not in unreplied_ids
                and (
                    m.get("expect_report")
                )
            ]
            # 批量解析
            for fid in replied_from_ids:
                agent = await meta_db.get_agent_by_id(fid)
                name = agent.get("name", fid[:8]) if agent else fid[:8]
                replied_names.append(name)

        round_num = self._reply_reminder_count + 1
        parts = [f"[REPLY REQUIRED] (第 {round_num} 次提醒)"]

        if replied_names:
            parts.append(f"你已回复：{', '.join(replied_names)} ✅")
            parts.append(f"但以下 {len(unreplied_names)} 人仍在等待你的回复：")
        else:
            parts.append(f"以下 {len(unreplied_names)} 人标记了需要回复，但你上一轮没有调用 send_message：")

        parts.extend(unreplied_details)
        parts.append(
            "你的文字输出其他 agent 看不到。"
            "请立即调用 send_message(recipients=['花名'], message='...') "
            "回复上述每一个人。注意：回复给其他人不算回复给这些人。"
        )
        return "\n".join(parts)

    async def _escalate_unreplied(self, unreplied_msgs: list[dict]) -> None:
        """达到提醒上限后，升级到上级。

        给上级发消息，列出下属未回复的人员和消息。
        """
        return await _agent_recovery.escalate_unreplied(self, unreplied_msgs)

    async def _escalate_gate_exhaustion(
        self, violations: list[str], detail: dict | None = None
    ) -> None:
        """T16 auto：出口门禁补步耗尽强制挂起（blocked）→ 通知 creator。

        creator = 上级 agent；CEO（无 parent）落 work_log/门禁公告可见。
        """
        return await _agent_recovery.escalate_gate_exhaustion(
            self, violations, detail
        )

    async def _escalate_trigger_fuse(self, pending: list[dict]) -> None:
        """Fuse tripped: notify parent, keep actionable inbox unread."""
        return await _agent_recovery.escalate_trigger_fuse(self, pending)

    # ── 内部: open-task 收工提醒 ─────────────────────────────

    @staticmethod
    def _tool_call_name(tc: dict) -> str:
        if not isinstance(tc, dict):
            return ""
        func = tc.get("function") or {}
        if isinstance(func, dict) and func.get("name"):
            return str(func["name"])
        return str(tc.get("name") or "")

    @staticmethod
    def _tool_call_args(tc: dict) -> dict:
        if not isinstance(tc, dict):
            return {}
        func = tc.get("function") or {}
        raw = func.get("arguments") if isinstance(func, dict) else tc.get("arguments")
        if isinstance(raw, dict):
            return raw
        if isinstance(raw, str) and raw.strip():
            try:
                parsed = json.loads(raw)
                return parsed if isinstance(parsed, dict) else {}
            except (json.JSONDecodeError, TypeError):
                return {}
        return {}

    def _task_ids_advanced_this_turn(self, tool_calls: list) -> set[str]:
        """Task IDs that this turn already progressed (submit/review/block).

        宽集：任何推进信号（claim/start/block/progress）都算——供
        失速豁免（stall break forgive）与 progress fingerprint 用。
        **不供 turn-exit 完成闸用**（见 _task_ids_gate_resolved_this_turn）。
        """
        advanced: set[str] = set()
        for tc in tool_calls or []:
            name = self._tool_call_name(tc)
            args = self._tool_call_args(tc)
            tid = args.get("taskId") or args.get("task_id") or args.get("id")
            if not tid:
                continue
            tid = str(tid)
            if name == "submit_task":
                advanced.add(tid)
            elif name == "review_task":
                advanced.add(tid)
            elif name in ("claim_task", "dispatch_task", "close_task"):
                advanced.add(tid)
            elif name == "update_task_status":
                status = str(args.get("status") or "running").lower()
                if status in ("blocked", "running", "claimed"):
                    advanced.add(tid)
            elif name == "update_progress":
                advanced.add(tid)
        return advanced

    def _task_ids_gate_resolved_this_turn(self, tool_calls: list) -> set[str]:
        """完成闸专用窄集：本轮**实际解除义务**的任务 ID（ADR-001 补丁）。

        只认成功的义务解除动作：submit_task / review_task / close_task。
        排除项及理由：
        - claim / 拨 running / blocked / update_progress / dispatch：
          活动不是义务解除（DSH_22 场景A 逃逸口——宽集把"刚认领"当
          "已推进"，exit backstop 豁免 assignee 义务 → 持 running 任务
          合法 complete）。
        - update_task_status 分支整体删除：该工具运行时只接受
          running/blocked（lifecycle 硬拒 review 窗口状态），到不了
          义务解除态——保留分支只会给"失败的幻影调用"留逃逸口。
        - 条目 ok=False（执行失败，tool_loop 落账）：失败的 submit/review
          不解除义务（submit 被证据门拒收后 commit done_slice 同样
          是逃逸）。无标记 = 成功。
        宽集（_task_ids_advanced_this_turn）继续承担活动量语义
        （fingerprint / stall forgive），两集不得混用。
        """
        resolved: set[str] = set()
        for tc in tool_calls or []:
            if not isinstance(tc, dict) or tc.get("ok") is False:
                continue
            name = self._tool_call_name(tc)
            args = self._tool_call_args(tc)
            tid = args.get("taskId") or args.get("task_id") or args.get("id")
            if not tid:
                continue
            if name in ("submit_task", "review_task", "close_task"):
                resolved.add(str(tid))
        return resolved

    def _build_open_task_hint(self, obligations: list[dict]) -> str:
        """Deprecated wrapper — hint text lives in hooks.handlers.task_advance."""
        from hiveweave.hooks.handlers.task_advance import build_task_advance_hint

        return build_task_advance_hint(obligations)

    async def _retrigger_for_open_tasks(self, hint: str) -> None:
        """Chat with [TASK ADVANCE] hint from agent.turn.after hook."""
        await asyncio.sleep(SELF_RETRIGGER_DELAY_MS / 1000.0)
        if self._in_resume_cooldown():
            return
        if self.status != AgentState.IDLE:
            return
        # Dogfood 2026-07-24: complete agents were still woken into
        # open_task_reminder → stall burn after ledger close.
        # ADR-001 §2：complete 豁免只信闭式 has_open_work——名下有
        # running/blocked/未来状态任务时仍要 retrigger（不静默蒸发）。
        if self.disposition == "complete":
            _complete_has_work = True
            try:
                from hiveweave.services.task import TaskService

                _complete_has_work = await TaskService().has_open_work(
                    self.project_id, self.id
                )
            except Exception as e:
                log.warning(
                    "complete_open_work_check_failed",
                    agent_id=self.id,
                    error=str(e),
                )
            if not _complete_has_work:
                log.info(
                    "open_task_retrigger_skip_complete",
                    agent_id=self.id,
                )
                return
        # 修 #2: retrigger 前查 inbox，把未读消息摘要拼进 hint
        hint = await self._enrich_hint_with_inbox(hint)
        log.info("open_task_retrigger", agent_id=self.id)
        spawn_background_task(
            self.chat(
                hint,
                opts={
                    "trigger": True,
                    "is_background": True,
                    "source": "open_task_reminder",
                },
            ),
            name=f"agent-{self.id}-open-task-retrigger",
        )

    # ── 内部: 自检 re-trigger ────────────────────────────────

    async def _resume_upstream_attempt(self, interrupted_run_id: str | None) -> int:
        """P1-5（用户选 **E**）：本轮的上游重试预算**起点** —— 续跑则承接，新工作才归零。

        判据是**状态**，不是文案/措辞：
        - `interrupted_run_id` 非空 ⇒ 本次 activation 在**承接一个被中断的 run**
          （它由 `run_ledger.find_interrupted_run` 派生，见本方法调用点上方）
          ⇒ 读那一行的 `upstream_retry_attempt` **续算**；
        - 为空 ⇒ 这是**新工作**（上一轮正常结束，或压根没有上一轮）⇒ 归零。

        ⚠ 为什么必须落在 DB 而不是内存：旧形态计数器是 `self._main_upstream_attempt`
        （挂在 live agent 上的**内存属性**）⇒ 进程重启 / agent 重建即归零，
        "每轮 ≤2 次"于是变成"每个**轮** ≤2 次"而轮无上界。承载落在
        `agent_runs.upstream_retry_attempt` ⇒ **可跨进程重启重建**。

        ⚠ 读失败 → 0（保守）：退回到改动前的行为，不制造"读不到就把正常工作卡死"的新故障面。

        ⚠⚠ **必须同时要求"那条 run 是本 agent 最新的一行"**（`is_latest_run`）——
        这一步是本条唯一的 P0 防线，不要删：`status='interrupted'` 全仓**无人清除**，
        而 `find_interrupted_run` 只取"最新一条 interrupted" ⇒ **一条陈旧的中断 run
        会一直当选**。若只看"非空就承接"，则"某轮成功续跑之后，之后每一轮都继续
        承接那条陈旧计数" ⇒ 计数达上限后**该 agent 永久不再重试**（把"无上界"换成
        "永久关闭"）。三场景对照见 `run_ledger.is_latest_run` 的 docstring。
        """
        rid = str(interrupted_run_id or "").strip()
        if not rid:
            return 0
        try:
            if not await self._run_ledger.is_latest_run(self.id, rid):
                log.debug("resume_upstream_attempt_stale_run_skipped",
                          agent_id=self.id, interrupted_run_id=rid)
                return 0
            return await self._run_ledger.get_upstream_attempt(self.id, rid)
        except Exception as e:  # noqa: BLE001
            log.debug("resume_upstream_attempt_failed", agent_id=self.id,
                      interrupted_run_id=rid, error=str(e))
            return 0

    async def _load_recovery_context(self) -> tuple[str | None, str | None]:
        """装载「上一条中断 run」上下文：``(interrupted_run_id, checkpoint_summary)``。

        批26-A（回合收尾契约设计收敛，第五轮诊断 C5 头号）：恢复简报让位于
        **收口事实** —— 加 ``is_latest_run`` freshness 守卫（与 P1-5
        ``_resume_upstream_attempt`` 同一判据、同一理由）。

        ## 为什么必须守（芥末 s23-A667 实锤，DB 站在 agent 一边）

        ``find_interrupted_run`` 只取「最新一条 interrupted」，而
        ``status='interrupted'`` 全仓无人清除 ⇒ 一条陈旧中断 run 在其后每次
        唤醒都会再次当选：芥末 10-05 11:20 一条 safety_timeout 中断 run 之后
        又完成了 52 个 run，每次唤醒仍注入 ``[RUN RECOVERY]``（stub 计数到
        「第 45 次」）。模型看到的是平台每次都宣称「上一回合未结束、继续」，
        而其任务早已 closed、disposition=waiting_human、wait 有效 —— 控诉
        「反复唤醒来自运行时收口判定，不来自我的动作缺口」成立。这是
        「『未以用户消息结束』类续跑判定必须让位于停泊事实」不变式的 run 侧
        落点：**中断历史一旦被后续成功 run 覆盖，就不再是续跑判据。**

        ## 语义

        - 中断 run 是本 agent **最新一行**（其后没有任何 run 被创建）⇒
          正在续跑 ⇒ 生成 checkpoint 简报（行为与修前一致）。
        - 其后已有新 run（上次中断已被成功续跑/收口）⇒ 陈旧历史 ⇒
          ``summary=None``（不注入简报，stub 计数链随之消失）；
          ``interrupted_run_id`` 仍返回 —— ``create_activation`` 照实记录
          「唤醒时存在一条中断 run」（取证位），P1-5 承接判定自身有同款守卫。
        - fail 方向：读失败 ⇒ 不注入。恢复简报只是提示性附加物，对话历史
          本就在上下文里；误注入的代价 = 芥末式 45 连醒（本次病灶），
          漏注入的代价 = 单次唤醒少一段摘要，两害相权取后者。

        错误路径语义与提取前逐字一致：``find_interrupted_run`` 成功而
        checkpoint 生成失败 ⇒ ``run_id`` 保留、``summary=None``；整体异常 ⇒
        ``(None, None)``。
        """
        interrupted_summary: str | None = None
        interrupted_run_id: str | None = None
        try:
            prev_interrupted = await self._run_ledger.find_interrupted_run(self.id)
            if prev_interrupted:
                interrupted_run_id = prev_interrupted["run_id"]
                # crash-loop 守卫（施工单 2026-11-03 §4）：崩溃连击达上限时
                # 不注入恢复简报（避免把更老的 interrupted run 回捞成「继续」
                # 的依据）；run_id 照实返回 —— create_activation 的取证位不受
                # 影响（「唤醒时存在中断 run」仍是事实）。
                if getattr(self, "_crash_streak", 0) >= crash_loop_max():
                    log.info(
                        "run_recovery_crash_loop_skip",
                        agent_id=self.id,
                        interrupted_run_id=interrupted_run_id,
                        crash_streak=getattr(self, "_crash_streak", 0),
                    )
                elif await self._run_ledger.is_latest_run(self.id, interrupted_run_id):
                    interrupted_summary = await self._run_ledger.generate_checkpoint(
                        self.id, interrupted_run_id
                    )
                    log.info(
                        "run_ledger.found_interrupted",
                        agent_id=self.id,
                        interrupted_run_id=interrupted_run_id,
                        summary_preview=interrupted_summary[:200],
                    )
                else:
                    log.info(
                        "run_recovery_stale_skipped",
                        agent_id=self.id,
                        interrupted_run_id=interrupted_run_id,
                    )
        except Exception as e:
            log.debug("run_ledger.check_interrupted_failed", error=str(e))
        return interrupted_run_id, interrupted_summary

    async def _maybe_self_retrigger(self) -> None:
        """自检 re-trigger。

        对齐 Elixir agent.ex:890 maybe_self_retrigger/1。

        检查:
        1. 是否有未读 inbox 消息 → trigger
        2. 是否有未回答的用户消息 → trigger
        """
        await asyncio.sleep(SELF_RETRIGGER_DELAY_MS / 1000.0)

        if self._resume_suppressed:
            # 被动衰减检查：30min 过期则清除锁存器，继续自检
            if self.try_clear_resume_suppressed(opts={"trigger": True}):
                log.info("self_retrigger_suppressed_skip", agent_id=self.id)
                return

        if self.disposition == "complete":
            # ADR-001 §2：complete 豁免只信闭式 has_open_work——名下有
            # 开放工作（含 blocked/未来状态）仍自检 retrigger。
            _complete_has_work = True
            try:
                from hiveweave.services.task import TaskService

                _complete_has_work = await TaskService().has_open_work(
                    self.project_id, self.id
                )
            except Exception as e:
                log.warning(
                    "complete_open_work_check_failed",
                    agent_id=self.id,
                    error=str(e),
                )
            if not _complete_has_work:
                log.info("self_retrigger_complete_skip", agent_id=self.id)
                return

        if self._in_resume_cooldown():
            log.info(
                "self_retrigger_cooldown_skip",
                agent_id=self.id,
                cooldown_remaining_s=round(
                    self._resume_cooldown_until - time.monotonic(), 1
                ),
            )
            return

        # 检查未读 inbox
        pending = await self._inbox.get_pending_messages(self.id)
        if pending:
            log.info(
                "self_retrigger_inbox",
                agent_id=self.id,
                pending_count=len(pending),
            )
            from hiveweave.agents.trigger import trigger_subordinate

            await trigger_subordinate(self.id)
            return

        # 检查未回答的用户消息
        has_unanswered = await self._chat_msg.has_unanswered_user_messages(
            self.id
        )
        if has_unanswered:
            log.info(
                "self_retrigger_unanswered",
                agent_id=self.id,
            )
            from hiveweave.agents.trigger import trigger_subordinate

            await trigger_subordinate(self.id)

    # ── 内部: 超时/错误恢复 ──────────────────────────────────

    def _in_resume_cooldown(self) -> bool:
        """Whether this agent is inside a post-timeout/error resume cooldown.

        Also honors project-wide account rate-limit throttle (TEST18 P0-5)
        and the global 402 balance-exhaustion wake-stop (TEST19).
        Do NOT peek circuit OPEN here — HALF_OPEN only advances inside
        ``circuit_breaker.check()``; blocking resume on raw OPEN permanently
        prevents the probe that would clear the breaker.
        """
        if time.monotonic() < self._resume_cooldown_until:
            return True
        try:
            from hiveweave.agents.helpers.rate_limit import (
                balance_exhausted_remaining,
                project_rate_limit_remaining,
            )

            if balance_exhausted_remaining() > 0:
                return True
            if project_rate_limit_remaining(self.project_id) > 0:
                return True
        except Exception as e:  # noqa: BLE001 — 余额探针 fail-open，按无余额处理
            log.debug("balance_probe_failed", agent_id=self.id, error=str(e))
        return False

    def _arm_resume_cooldown(self, seconds: float) -> None:
        """Arm cooldown so inbox watcher won't immediately re-fire.

        Adds ±25% jitter so concurrent agents don't resurrect in lockstep
        and stampede the LLM semaphore (TEST3 timeout storms).
        """
        base = max(0.0, seconds)
        if base > 0:
            jitter = base * 0.25
            base = base + random.uniform(-jitter, jitter)
            base = max(1.0, base)
        self._resume_cooldown_until = time.monotonic() + base

    async def _write_resume_checkpoint(
        self, *, reason: str, inbox_ids: list[str]
    ) -> None:
        """Store an ephemeral resume hint for the next LLM turn only.

        Does **not** append into conversation history (avoids checkpoint bloat).
        Next ``_build_messages`` injects the hint once, then clears it.
        Work_log retains an ops trail.
        """
        now_ms = int(time.time() * 1000)
        ids_preview = ", ".join(inbox_ids[:8]) if inbox_ids else "(none)"
        checkpoint = (
            "[RESUME CHECKPOINT]\n"
            f"reason: {reason}\n"
            f"timeout_at_ms: {now_ms}\n"
            f"pending_inbox_ids: {ids_preview}\n"
            "Instruction: Your previous turn did not finish. Continue the "
            "unfinished work from where you left off. Do NOT restart from "
            "scratch if partial progress exists. Call get_tasks to locate any "
            "running/claimed/rework tasks and resume them.\n"
            "IMPORTANT: For tasks already in 'running' status, DO NOT call "
            "claim_task or update_task_status again — just continue coding "
            "and call submit_task when done."
        )
        prev = getattr(self, "_pending_resume_hint", None)
        self._pending_resume_hint = (
            f"{prev}\n\n{checkpoint}" if prev else checkpoint
        )
        try:
            await self._work_log.write_work_log(
                self.project_id,
                self.id,
                None,
                "error",
                f"[{reason}] turn interrupted; inbox left unread for resume",
                details={
                    "reason": reason,
                    "inbox_ids": inbox_ids[:20],
                    "resume": True,
                },
            )
        except Exception as e:
            log.warning(
                "resume_checkpoint_work_log_failed",
                agent_id=self.id,
                error=str(e),
            )

    async def _go_idle(self) -> None:
        """Finalize any leftover streaming placeholder, then reset to idle."""
        if self._streaming_msg_id:
            try:
                await self._finalize_streaming_turn(
                    allow_agent_wide_fallback=True
                )
            except Exception as e:
                log.warning(
                    "go_idle_finalize_failed",
                    agent_id=self.id,
                    error=str(e),
                )
        try:
            await self._org.touch_last_active(self.id)
        except Exception as e:
            log.warning(
                "touch_last_active_failed",
                agent_id=self.id,
                error=str(e),
            )
        self._reset_to_idle()

    # ── 内部: 状态管理 ────────────────────────────────────────

    async def enqueue_wake(
        self, message: str, opts: dict | None = None
    ) -> dict:
        """Enqueue a wake while busy (P1 single-flight). Does not start LLM."""
        opts = opts or {}
        if self.try_clear_resume_suppressed(opts) and opts.get("trigger"):
            log.info(
                "enqueue_wake_suppressed_gave_up",
                agent_id=self.id,
                source=opts.get("source") or "trigger",
            )
            return {"ok": True, "suppressed": True}
        async with self._lock:
            # 与 chat() 同理：busy 期间的 trigger wake 也算一次激活信号
            self._ensure_watcher_alive()
            self._message_queue.append(
                (message, opts, int(time.time() * 1000))
            )
            log.info(
                "wake_enqueued",
                agent_id=self.id,
                queue_len=len(self._message_queue),
                trigger=bool(opts.get("trigger")),
                preview=(message or "")[:80],
            )
            return {"ok": True, "queued": True}

    async def _drain_message_queue(self) -> None:
        """Process queued wakes with a short merge window (P1).

        Trigger/watcher wakes coalesce into one turn; user messages stay FIFO.
        """
        # ── 会务 hold 卡口：held → 完全 no-op（不清队列，不启动 LLM）。
        # 会务回合不进 _message_queue；散会回岗后一次性 drain。
        if meeting_hold.is_held(self.id):
            log.info(
                "drain_held_noop",
                agent_id=self.id,
                queue_len=len(self._message_queue),
            )
            return
        if not self._message_queue:
            return
        # Merge window: let near-simultaneous triggers pile up
        await asyncio.sleep(self._MERGE_WINDOW_MS / 1000.0)
        if not self._message_queue:
            return

        batch = list(self._message_queue)
        self._message_queue.clear()

        triggers = [(m, o, t) for m, o, t in batch if (o or {}).get("trigger")]
        users = [(m, o, t) for m, o, t in batch if not (o or {}).get("trigger")]

        if triggers:
            from hiveweave.agents.trigger import merge_queued_triggers

            # Completions (wait_satisfied) concatenate — wake=0 while
            # PROCESSING so the watcher cannot re-fetch dropped siblings.
            # Other trigger sources stay last-wins (ACK=seen).
            message, opts = merge_queued_triggers(triggers)
            inbox_ids = list((opts.get("inbox_msg_ids") or []))
            # User messages wait behind the coalesced trigger
            self._message_queue.extend(users)
            log.info(
                "wake_merged",
                agent_id=self.id,
                merged=len(triggers),
                inbox_ids=len(inbox_ids),
                source=opts.get("source"),
                users_queued=len(users),
            )
            await self.chat(message, opts)
            return

        if users:
            message, opts, _ts = users[0]
            self._message_queue.extend(users[1:])
            log.info(
                "chat_dequeued",
                agent_id=self.id,
                remaining=len(self._message_queue),
                preview=message[:80],
            )
            await self.chat(message, opts)

    async def _finalize_streaming_turn(
        self,
        *,
        msg_id: str | None = None,
        content: str | None = None,
        thinking: object | None = None,
        tool_calls_json: str | None = None,
        metadata: dict | None = None,
        allow_agent_wide_fallback: bool = True,
    ) -> bool:
        """Close this turn's streaming placeholder — never leave a DB orphan.

        ``update_message`` can return False without raising (no DB / no row).
        Callers used to clear ``_streaming_msg_id`` anyway → true orphans.
        This helper only drops the in-memory pointer after a confirmed clear.
        """
        return await _agent_streaming.finalize_streaming_turn(self, msg_id=msg_id, content=content, thinking=thinking, tool_calls_json=tool_calls_json, metadata=metadata, allow_agent_wide_fallback=allow_agent_wide_fallback)

    def _reset_to_idle(self) -> None:
        """重置到 idle 状态。

        对齐 Elixir agent.ex:876 reset_to_idle/1。
        """
        self.status = AgentState.IDLE
        self.empty_retry_count = 0
        self.current_job = None
        self._llm_task = None
        self._cancel_reason = None
        self._broadcast_status(
            "idle",
            {"disposition": self.disposition},
        )
        # 根因修复：安全网 — 回到 idle 时若有残留 streaming msg_id，
        # 异步清除 DB 标志（不阻塞 reset）。_finalize_streaming_turn
        # 正常路径应已清除，此处仅兜底防漏
        if self._streaming_msg_id is not None:
            orphan_id = self._streaming_msg_id
            self._streaming_msg_id = None
            spawn_background_task(
                self._chat_msg.finalize_streaming_message(
                    self.id, orphan_id, None,
                    allow_agent_wide_fallback=False,
                ),
                name=f"agent-{self.id}-orphan-streaming-cleanup",
            )

    # ── 内部: 回调 ───────────────────────────────────────────

    def _broadcast_status(self, status: str, extra: dict | None = None) -> None:
        """广播状态变更（通过回调，不直接依赖 WebSocket）。"""
        return _agent_streaming.broadcast_status(self, status, extra)

    def _broadcast_stream_event(self, event: dict) -> None:
        """广播流事件（通过回调，不直接依赖 WebSocket）。"""
        return _agent_streaming.broadcast_stream_event(self, event)

    def _broadcast_agent_health(self, health: str, message: str = "") -> None:
        """广播 agent 健康事件（LLM 调用出错 / 恢复）。

        前端契约（经 publish_stream_event 发到 lobby + agent:{id} 频道）::

            {"type": "agent_health", "agentId": ..., "projectId": ...,
             "health": "error" | "ok", "message": "<错误摘要，截断 200 字符；ok 时为空串>",
             "at": <毫秒时间戳>}

        "agent_health" 不属于 _DELTA_ONLY_TYPES，因此会分发到 lobby。
        广播失败静默吞掉 —— 绝不能因广播异常搞挂 agent。
        """
        return _agent_streaming.broadcast_agent_health(self, health, message)

    async def _notify_user_balance_exhausted(
        self,
        error_msg: str,
        *,
        reason: str = "balance_402",
        reset_at_epoch: float | None = None,
    ) -> None:
        """平台→用户无 LLM 通告：账号级失能（402 余额 / 429 月额度）。

        走 message_user 同款通道（ChatMessageService + status_event_bus），
        消息落在触发 agent 的聊天窗口，**不需要任何 Agent 回合** —— 这正是
        TEST_DSH_55 事故里唯一能在「全员被额度打停」时仍触达用户的通道
        （`recovery.py` 原有的 `_inbox.send_message(to_agent_id="user")` 收件人
        不存在，是死通道）。

        入参（issue-2 §4.1 修正②：文案必须参数化，不得把 402 事实写给 429）：
        - ``reason``：``"balance_402"``（默认，保持 402 调用点零改动）或
          ``"daily_quota"``（429 月/窗口额度耗尽）。
        - ``reset_at_epoch``：配额重置时刻（epoch 秒），仅 daily_quota 有意义。

        去重（issue-2 §4.1 修正③）：``reason="daily_quota"`` 时按
        ``platform-notice:quota:{project_id}:{reset_at_epoch}`` 幂等；402 保持
        原有语义（由全局熔断天然只发一次）。

        **调用方注意**：本函数只发通知，**不**负责熔断。429 月额度的正确暂停
        已由 ``broadcast_project_capacity_pause`` 完成；切勿在此调
        ``broadcast_balance_exhausted``（那是 402 的 1 小时全局熔断，套在
        8 天窗口上语义错误）。
        """
        dedupe_key: str | None = None
        if reason == "daily_quota":
            # ⚠ 幂等键必须**量化**：`parse_quota_reset` 在 provider 只回相对
            # `Retry-After`（或 HTTP-date）时给的是 now+secs ⇒ 每次调用 reset 都在
            # 漂移（审计实测同窗口 4 次调用漂移 0/3/7/12 秒 ⇒ 秒级键会发 4 条、
            # 等同无去重）。量化到 **UTC 小时桶**：秒级漂移被吸收，而相差 1 小时的
            # 真窗口变化仍会重发（按"日"量化会把同一天的两个窗口误并）。
            reset_token = (
                time.strftime("%Y-%m-%dT%H", time.gmtime(float(reset_at_epoch)))
                if reset_at_epoch
                else "unknown"
            )
            dedupe_key = (
                f"platform-notice:quota:{self.project_id}:{reset_token}"
            )
            if dedupe_key in _sent_platform_notices:
                return
            # 先占位再 await：两次并发调用会在 DB 查重的 await 窗口内**都**通过上面
            # 的检查（TOCTOU）。失败路径必须归还占位，否则会把失能通告**闷掉**
            # （宁可偶发重复，不可漏报）。
            _sent_platform_notices.add(dedupe_key)
            try:
                from hiveweave.db import project as project_db

                existing = await project_db.query_one(
                    self.id,
                    "SELECT 1 FROM chat_messages WHERE metadata LIKE ? LIMIT 1",
                    [f"%{dedupe_key}%"],
                )
                if existing is not None:
                    return
            except Exception as e:
                # 查重失败不阻断通知（宁可偶尔重复，不可把失能通告闷掉）。
                log.debug(
                    "platform_notice_dedupe_probe_failed",
                    agent_id=self.id,
                    error=str(e),
                )

        if reason == "daily_quota":
            if reset_at_epoch:
                local = time.strftime(
                    "%Y-%m-%d %H:%M", time.localtime(float(reset_at_epoch))
                )
                days = max(
                    1,
                    int((float(reset_at_epoch) - time.time()) // 86400) + 1,
                )
                window = f"约 {days} 天后（{local}）重置"
            else:
                window = "重置时刻未知（请查 provider 控制台）"
            content = (
                "[PLATFORM] 账号 LLM 额度耗尽（HTTP 429，重置窗口较长），本项目所有 "
                f"agent 已暂停唤醒，配额{window}。可更换 API key / 充值额度"
                f"立即恢复。最近错误：{error_msg[:200]}"
            )
        else:
            content = (
                "[PLATFORM] 账号余额耗尽（HTTP 402），已全局暂停唤醒所有 "
                f"agent 约 1 小时。请充值后等待熔断自动解除：{error_msg[:200]}"
            )

        metadata: dict = {"source": "system", "kind": "platform_notice"}
        if dedupe_key:
            metadata["dedupe_key"] = dedupe_key
        try:
            from hiveweave.services.chat_message import ChatMessageService

            chat_service = ChatMessageService()
            await chat_service.save_message({
                "agent_id": self.id,
                "role": "assistant",
                "content": content,
                "thinking": None,
                "tool_calls": "[]",
                "is_streaming": False,
                "is_background": False,
                "metadata": metadata,
            })
            from hiveweave.realtime.event_bus import status_event_bus

            await status_event_bus.publish_chat_message(
                agent_id=self.id,
                message={"role": "assistant", "content": content},
            )
        except Exception as e:
            # 发送失败必须归还占位（否则该 key 永久静音 = 失能通告被闷掉；
            # 占位已在上面"先占位再 await"处写入，这里不再重复 add）。
            if dedupe_key:
                _sent_platform_notices.discard(dedupe_key)
            log.warning(
                "notify_user_balance_failed",
                agent_id=self.id,
                error=str(e),
            )

    # ── Streamer 回调 ────────────────────────────────────────

    async def _on_delta(self, event: dict) -> None:
        """SSE delta 回调 — 转发给流事件回调 + 实时落库。

        每次 text_delta 都立即写入 DB streaming placeholder，确保：
        1. 前端长时间看不到新消息时（agent 多轮工具调用，
           placeholder 一直空），不会误判为 [对话被中断]
        2. 后端崩溃/重启时，部分输出已持久化

        FIX(text-acc): 收到 round_start 时重置累积器并清空 streaming 占位正文。
        前端 stream draft 必须同步丢掉上一轮 text/thinking 段。
        """
        # TEST_DSH_64 #7：内容 delta（text/thinking）= 真 chunk 到达的证据，
        # 供 recovery._flush_pending_usage 的 empty_stream 判据用。
        # 排除 llm_queue（信号量排队 ping，请求还没发）与 round_start
        # （每轮 HTTP 请求**之前**就发，零 chunk 死亡的 run 也会有）。
        if event.get("type") in ("text_delta", "thinking_delta"):
            self._run_saw_stream_chunk = True
        return await _agent_streaming.on_delta(self, event)

    async def _resolve_active_task_id(
        self, opts: dict | None = None
    ) -> str | None:
        """Resolve active task_id for llm_usage attribution (P1-4b).

        Priority:
        1. Explicit ``opts["task_id"]`` carried on the wake/trigger.
        2. Already-bound ``self._current_task_id`` on this turn.
        3. Active assigned task in DB (preferring ``running`` over ``claimed``;
           excluding archived tasks).
        """
        explicit = str((opts or {}).get("task_id") or "").strip()
        if explicit:
            return explicit
        existing = str(getattr(self, "_current_task_id", None) or "").strip()
        if existing:
            return existing
        try:
            from hiveweave.services.task import TaskService

            my_tasks = await TaskService().list_tasks(
                self.project_id, assignee_id=self.id
            )
            running = next(
                (
                    str(t.get("id"))
                    for t in my_tasks
                    if (t.get("status") or "") == "running"
                    and not t.get("is_archived")
                    and t.get("id")
                ),
                None,
            )
            if running:
                return running
            return next(
                (
                    str(t.get("id"))
                    for t in my_tasks
                    if (t.get("status") or "") == "claimed"
                    and not t.get("is_archived")
                    and t.get("id")
                ),
                None,
            )
        except Exception as _te:
            log.debug(
                "token_meter_task_resolve_failed",
                agent_id=self.id,
                error=str(_te),
            )
            return None

    async def _on_tool_call(
        self, tool_name: str, arguments: str, tool_call_id: str
    ) -> dict:
        """工具执行回调 — 桥接 Streamer 和 ToolExecutor。

        Streamer 期望返回: {"role": "tool", "content": "...", "tool_call_id": "..."}
        ToolExecutor 返回: {"success": bool, "output": str, "error": str | None}
        """
        # P0-3: 登记执行中工具（streaming 僵尸判定按工具超时放宽静默上限）。
        # wait_for 超时/异常均走 finally 注销，不会残留。
        now_ms = time.time() * 1000
        self._last_stream_activity_at = now_ms
        self._active_tools[tool_call_id] = (tool_name, now_ms)
        try:
            res = await _agent_streaming.on_tool_call(
                self, tool_name, arguments, tool_call_id
            )
            # P1-4b (m03): Keep _current_task_id updated mid-run when the agent
            # claims/starts/submits/reviews a task so subsequent incrementally
            # flushed llm_usage rows carry the active task_id immediately.
            if (
                isinstance(res, dict)
                and res.get("success")
                and tool_name in ("start_task", "claim_task", "submit_task", "review_task")
            ):
                try:
                    parsed_args = (
                        json.loads(arguments)
                        if isinstance(arguments, str) and arguments.strip()
                        else (arguments if isinstance(arguments, dict) else {})
                    )
                    raw_tid = (
                        parsed_args.get("taskId")
                        or parsed_args.get("task_id")
                        if isinstance(parsed_args, dict)
                        else None
                    )
                    tid = str(raw_tid or "").strip()
                    if tid and (
                        tool_name in ("start_task", "claim_task")
                        or getattr(self, "_current_task_id", None) is None
                    ):
                        self._current_task_id = tid
                except Exception as parse_err:
                    log.debug(
                        "token_meter_tool_task_id_parse_failed",
                        agent_id=self.id,
                        tool_name=tool_name,
                        error=str(parse_err),
                    )
            return res
        finally:
            self._active_tools.pop(tool_call_id, None)
            self._last_stream_activity_at = time.time() * 1000
