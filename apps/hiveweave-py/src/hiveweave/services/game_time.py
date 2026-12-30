"""Game time service — per-project simulated clock (契约 07).

1 real hour = 1 game day (3600s real = 86400s game). 5s tick: advance time,
fire alarms, detect stalls. Absolute time model. Cooldown in-memory (A5).
"""

import asyncio
import difflib
import hashlib
import json
import os
import shlex
import time
import uuid
from typing import Any, TYPE_CHECKING

if TYPE_CHECKING:
    from hiveweave.services.task import TaskService

import aiosqlite
import structlog

from hiveweave.db import meta as meta_db
from hiveweave.db.project import (
    ProjectDbError,
    ensure_project_db,
    execute_by_project,
)

# ── Constants ────────────────────────────────────────────────

# Minimal environment variable whitelist for alarm script execution.
# Filters out API keys, DB credentials, and other sensitive env vars.
# Canonical definition: hiveweave.util.safe_env (shared with MCP stdio).
from hiveweave.util.safe_env import SAFE_ENV_KEYS as _SAFE_ENV_KEYS  # noqa: F401
from hiveweave.util.safe_env import filtered_environ

log = structlog.get_logger(__name__)

REAL_SECONDS_PER_GAME_DAY = 3600
GAME_SECONDS_PER_DAY = 86400
TICK_INTERVAL = 5
STALL_CHECK_TICKS = 24        # 24 * 5s = 120s = 2min
STREAMING_SWEEP_TICKS = 6     # 6 * 5s = 30s — auto-heal orphan is_streaming=1
# P0-3: 「卡住中的流」判定阈值 — PROCESSING 但流式超此时长无任何事件
# （delta/round/tool 起止）即视为 streaming 僵尸。健康长流的静默上限为
# max(READ_TIMEOUT 95s, 工具超时 — bash/pwsh 默认 500s、python_script 240s
# (P1-4 A-2))，执行中工具按其超时+60s 单独放宽，见 _streaming_stuck_ms。
STREAMING_ZOMBIE_TIMEOUT_MS = int(
    os.environ.get("HIVEWEAVE_STREAMING_ZOMBIE_TIMEOUT_MS", "300000") or "300000"
)
# 审计 P2-2（2026-09-08）：streamer idle 判死（+socket read 30s）必须早于
# orphan 扫描——env 误配（IDLE ≥ zombie-30s）在 import 期就报出来。
from hiveweave.llm.streamer.constants import (  # noqa: E402
    IDLE_TIMEOUT_S as _IDLE_TIMEOUT_S,
    STREAM_SOCKET_READ_TIMEOUT_S as _STREAM_SOCKET_READ_TIMEOUT_S,
)

assert (
    _STREAM_SOCKET_READ_TIMEOUT_S * 1000 < STREAMING_ZOMBIE_TIMEOUT_MS
), (
    f"STREAM_SOCKET_READ_TIMEOUT_S({_STREAM_SOCKET_READ_TIMEOUT_S}s) 必须 < "
    f"STREAMING_ZOMBIE_TIMEOUT_MS({STREAMING_ZOMBIE_TIMEOUT_MS}ms)——"
    "否则 orphan 扫描先于 idle 看门狗误杀健康流（两层机制勿混）"
)
assert _IDLE_TIMEOUT_S > 0, "IDLE_TIMEOUT_S 必须为正"
del _IDLE_TIMEOUT_S, _STREAM_SOCKET_READ_TIMEOUT_S
WORKTREE_RECONCILE_TICKS = 72  # 72 * 5s = 6min — retry orphan worktree cleanup
TASK_EVENT_RELAY_TICKS = 6   # 6 * 5s = 30s — process undelivered task events
OBLIGATION_SCAN_TICKS = 12   # 12 * 5s = 60s — TEST16 D2: scan overdue obligations
# P0-4 (TEST_DSH_33): approved 收口此前只在 restart / hire / merge 三个事件上
# 搭便车 —— merge 已 fulfilled 后无人再来看，任务永久停在 approved（M-C
# 13b71e0d 停 75min 到会话结束）。装定时器；门槛仍由 migrate_orphan_approved
# 自持（VERIFY 另走 _close_verify_and_parent、10min 宽限、pending merge 义务跳过）。
ORPHAN_APPROVED_SWEEP_TICKS = 24  # 24 * 5s = 120s
# P0-3: 运行时 run 租约 sweep —— 进程内死亡 run 的 running 行（lease 已过期
# 且不在进程内活跃注册表）收口为 interrupted，不再等重启才被 startup sweep。
RUN_LEASE_SWEEP_TICKS = 6    # 6 * 5s = 30s
STALL_IDLE_MS = 10 * 60 * 1000        # 10 min idle threshold
# 2026-08-22 env 化：看门狗节奏可调（TEST_DSH_24 复盘）。默认不变。
# 注意耦合：SILENCE 阈值若下调，应 ≥ STREAMING_ZOMBIE_TIMEOUT_MS 的 1/2
# 且冷却 ≥3× 阈值（防健康长回合被误扰 + 紧缠）。
STALL_COOLDOWN_MS = int(
    os.environ.get("HIVEWEAVE_STALL_COOLDOWN_MS", "900000") or "900000"
)  # 15 min cooldown (避免重复触发)
STALL_ESCALATION_THRESHOLD = 3        # 同一对未回复触发 3 次后升级到上级
# Sender asked for a reply but got silence — wake waiter sooner than recipient stall
AWAITING_REPLY_MS = 3 * 60 * 1000     # 3 min

# 潮汐事故: agent 沉默观测 — 无任何产出的失联检测（消息轴/任务轴看门狗的盲区）
SILENCE_THRESHOLD_MS = int(
    os.environ.get("HIVEWEAVE_SILENCE_THRESHOLD_MS", "600000") or "600000"
)        # 10 min 无任何产出判定失联（兜底层；主力恢复 = recovery 补偿秒级）
SILENCE_NOTIFY_MS = int(
    os.environ.get("HIVEWEAVE_SILENCE_NOTIFY_MS", "1800000") or "1800000"
)           # 失联持续 30 min：只打日志，不 inbox 上级
# I10 批9：看门狗「无事可做」独立档 —— 组织内不存在任何可推进状态
# （无非终态任务且无未满足 agent_waits，见 _project_has_advancable_state）
# 时，沉默唤醒阈值换用本长档；有人待办仍用 SILENCE_THRESHOLD_MS（10min
# 档，P0-1 项目根仲裁形态同归短档）。判据纯状态。只加长、不下调 ——
# 与上方耦合注释不冲突（STREAMING_ZOMBIE 下限约束只对下调有意义）。
SILENCE_NOTHING_TODO_MS = int(
    os.environ.get("HIVEWEAVE_SILENCE_NOTHING_TODO_MS", "1800000") or "1800000"
)        # 30 min — 全员无待办档（与有人待办档区分）
SILENCE_NOTIFY_COOLDOWN_MS = 30 * 60 * 1000  # legacy floor; M7 uses backoff below
# TEST21 M7: exponential notify cooldown 10min → 30min → 2h
SILENCE_NOTIFY_BACKOFF_MS = (
    10 * 60 * 1000,
    30 * 60 * 1000,
    2 * 60 * 60 * 1000,
)
# P0-4 看门狗叫错人：沉默观测看门狗「深陷」判定 —— 同签名 error 终止达
# 该阈值才算 agent 深陷（默认 6）。用于两处：
#   ① legal idle 豁免加组织上下文：直属下级窗口内同签名 error 终止 ≥ 阈值
#      时，中层不再判合法空闲（应被唤醒介入而非豁免沉默）。
#   ② 下级被唤醒 wake_count ≥ 阈值且仍重复同签名终止 → inbox 上级
#      （SILENCE_NOTIFY_MS 只打日志不 inbox 的缺口，据此升级上级）。
DISTRESS_SAME_SIG_REPEAT = int(
    os.environ.get("HIVEWEAVE_DISTRESS_SAME_SIG_REPEAT", "6") or "6"
)
# 同签名 error 终止的观测窗口（默认 30min，与 SILENCE_NOTIFY_MS 同量级）。
DISTRESS_LOOKBACK_MS = int(
    os.environ.get("HIVEWEAVE_DISTRESS_LOOKBACK_MS", "1800000") or "1800000"
)
# T27（2026-09-29，S16 牧云 / D79 木棉复盘）：复读型卡死断路器。
# 病灶：连续多个 run 零工具调用、回执逐字节相同、status=completed、
# work_logs 全是 completion ⇒ 既有 distress 判据（_agent_distress 只认
# work_logs.type='error' 同签名 ≥6 次）对 completed 型空转全盲 —— 上级
# 不知情，token 烧数小时。判据（全部命中）：最新 run 在窗口内 + 最近
# run 连续 ≥ N 个「completed + 零工具调用 + 摘要互似（同文本或高重合，
# 且非平台尾注形状）」。防误报：写文档/汇报类纯文本产出的 run 间摘要
# 互异，不命中；平台尾注摘要（[TURN BUDGET] 类 [TAG] 形状，收口机制
# 自产）不作为复读证据 —— 两类都靠「连续多 run 且输出重复」挡在门外。
RUMINATION_MIN_STREAK = int(
    os.environ.get("HIVEWEAVE_RUMINATION_MIN_STREAK", "3") or "3"
)
RUMINATION_LOOKBACK_MS = int(
    os.environ.get("HIVEWEAVE_RUMINATION_LOOKBACK_MS", "1800000") or "1800000"
)   # 30min — 最新 run 必须在此窗口内（正在烧才断路，陈年旧账归沉默看门狗）
RUMINATION_SIMILARITY_THRESHOLD = 0.85
RUMINATION_SCAN_DEPTH = 10  # streak 回溯的最大 run 数（notice 的次数以此封顶）
# 修 #4: 未激活 agent 检测 — created_at 超过阈值且 activated_at IS NULL
DEAD_AGENT_THRESHOLD_MS = 5 * 60 * 1000   # 5 min 未激活 → 重试 start_agent
DEAD_AGENT_MAX_RETRIES = 3                 # 连续失败 3 次后升级给 CEO
# 合法等待 disposition（commit_turn 落盘 wait contract 时的内存映射，见 turn_exit）
_WAITING_DISPOSITIONS = frozenset({
    "waiting_human", "waiting_agent", "waiting_timer", "blocked",
})

# Ledger dwell clocks (ms). These do **not** inbox-wake anyone to hurry up
# (2026-08-17: 平台催人已关). They still drive platform-owned heals:
# auto-submit if already merged, VERIFY reassign, MERGE PROXY.
TASK_STALL_THRESHOLDS = {
    "running":   20 * 60 * 1000,
    "submitted": 10 * 60 * 1000,
    "reviewing": 10 * 60 * 1000,
    "rework":    10 * 60 * 1000,
    "created":    5 * 60 * 1000,
    "claimed":    5 * 60 * 1000,
}
TASK_STALL_COOLDOWN_MS = 15 * 60 * 1000  # heal / reassign cadence, not inbox
BLOCKED_STALE_MS = 30 * 60 * 1000        # reconcile only; no stale inbox
WAIT_CYCLE_ESCALATION_MS = 30 * 60 * 1000  # 同成员集合 30min 内第 2 次成环升级
DEAD_AGENT_WAKE_COOLDOWN_MS = 15 * 60 * 1000  # same agent dead-check at most every 15 min

# Ledger re-nudge windows — MERGE PROXY still fires; review/merge/orphan
# inbox re-nudges do not (expiry is wait-contract [WAIT_TIMEOUT] only).
LEDGER_REVIEW_STALE_MS = 10 * 60 * 1000   # retained for tests / metrics
MERGE_PENDING_STALE_MS = 5 * 60 * 1000    # one-shot on approve still exists
LEDGER_NUDGE_COOLDOWN_MS = 15 * 60 * 1000
PEER_REVIEW_DEADLOCK_MS = 10 * 60 * 1000
PEER_REVIEW_DEADLOCK_COOLDOWN_MS = 30 * 60 * 1000
MERGE_PROXY_STALE_MS = 15 * 60 * 1000     # escalate to parent with MERGE
MERGE_PROXY_COOLDOWN_MS = 30 * 60 * 1000

_states: dict[str, dict] = {}          # project_id → state
_alarm_project: dict[str, str] = {}    # alarm_id → project_id
# BUG-6: projects whose workspace vanished (deleted) — stop tick + quiet API spam
_tombstoned_projects: set[str] = set()


# P2-5 (slack-clone_01)：曾用于 BLOCKED STALE inbox 过滤。
# 周期性 [BLOCKED STALE] 已禁用；helper 仍供单测 / 将来 reconcile 策略复用。
_UPSTREAM_DELIVERED_OR_DONE = frozenset(
    {"submitted", "reviewing", "approved", "verifying", "closed"}
)


def upstream_nudge_relevant(task: dict, by_id: dict[str, dict]) -> bool:
    """Whether a blocked task's upstream still looks actionable (structured refs).

    Historically gated [BLOCKED STALE] inbox. That nag is gone; kept as a
    pure predicate for unit tests and possible future heal policy.

    - 无 upstream 引用 → True；
    - 任一 upstream 交付前 / archived / 行缺失 → True；
    - 全部 upstream 已交付（submitted…closed）→ False。
    """
    deps = task.get("depends_on") or []
    if isinstance(deps, str):
        try:
            deps = json.loads(deps)
        except (json.JSONDecodeError, TypeError):
            deps = []
    if not isinstance(deps, list):
        deps = []
    refs = {str(d) for d in deps if d}
    reason = (task.get("blocked_reason") or "").strip()
    if reason.lower().startswith("dependency:"):
        reason_l = reason.lower()
        for uid in by_id:
            uid_l = uid.lower()
            if uid_l in reason_l or uid_l[:8] in reason_l:
                refs.add(uid)
    if not refs:
        return True
    for ref in refs:
        status = ((by_id.get(ref) or {}).get("status") or "").lower()
        if status not in _UPSTREAM_DELIVERED_OR_DONE:
            return True
    return False


# ── T27: 复读型卡死判定的纯函数（可单测，不触 DB）──────────────


def _normalized_summary(summary: object) -> str:
    """run 摘要归一化（压空白）——逐字节相同的判定基准。"""
    return " ".join(str(summary or "").split())


def _is_platform_note_summary(summary: str) -> bool:
    """平台尾注形状的摘要（段首 ``[TAG]``，tag ≤40 字符）。

    与 ``agents/completion.py::_is_platform_note`` 同形判据。刻意本地实现
    不反向 import：该文件正被 T16 施工，私有符号不稳定；且本判定语义是
    「平台自产文案不作为复读证据」，与 completion 的旁白分类用途不同。
    """
    text = summary.lstrip()
    if not text.startswith("["):
        return False
    end = text.find("]")
    return 0 < end <= 40


def _summaries_similar(a: str, b: str) -> bool:
    """T27 复读判据的「同文本或高重合」：归一化后全等，或重合度达标。"""
    if not a or not b:
        return False
    if a == b:
        return True
    return (
        difflib.SequenceMatcher(None, a, b).ratio()
        >= RUMINATION_SIMILARITY_THRESHOLD
    )


def mark_project_tombstoned(project_id: str) -> None:
    """Mark a project as gone so tick/API stop hammering a missing workspace."""
    if project_id:
        _tombstoned_projects.add(project_id)


def is_project_tombstoned(project_id: str) -> bool:
    return bool(project_id) and project_id in _tombstoned_projects


async def _conn(project_id: str) -> aiosqlite.Connection:
    if is_project_tombstoned(project_id):
        raise ProjectDbError(f"Workspace not found for project {project_id}")
    workspace = await meta_db.get_project_workspace(project_id)
    if not workspace:
        mark_project_tombstoned(project_id)
        raise ProjectDbError(f"Workspace not found for project {project_id}")
    # BUG-020 修复：切项目后 DB 可能尚未创建/迁移，强制 ensure schema 后再返回连接
    try:
        return await ensure_project_db(workspace)
    except Exception as e:
        log.error("game_time.ensure_project_db_failed",
                  project_id=project_id, workspace=workspace, error=str(e))
        raise


async def _query(project_id, sql, params=None):
    conn = await _conn(project_id)
    cursor = await conn.execute(sql, params or [])
    rows = await cursor.fetchall()
    await cursor.close()
    return rows


async def _execute(project_id, sql, params=None):
    """单语句写 — 走公共 per-workspace 写锁 helper（execute_by_project）。

    保留 BUG-6 tombstone 语义：workspace 缺失时先标记 tombstone 再抛
    "Workspace not found"（tick loop 依此停摆），与旧 _conn 路径一致。
    """
    if is_project_tombstoned(project_id):
        raise ProjectDbError(f"Workspace not found for project {project_id}")
    try:
        await execute_by_project(project_id, sql, params)
    except ProjectDbError as e:
        if "No workspace_path" in str(e):
            mark_project_tombstoned(project_id)
            raise ProjectDbError(
                f"Workspace not found for project {project_id}"
            ) from e
        raise


def _tool_quiet_cap_ms(tool_name: str) -> int:
    """执行中工具允许的最大静默间隔。

    Declared tools: their budget + 60s. Foreground shells (bash / pwsh
    family): MAX_TIMEOUT + 60s.
    Undeclared read/write/edit: long hang net (not the 5 min stream-idle /
    zombie default) so a live coding tool is not treated as a dead stream.
    """
    from hiveweave.tools.timeout_policy import (
        UNDECLARED_ACTIVE_QUIET_S,
        declared_timeout_s,
    )

    declared = declared_timeout_s(tool_name)
    if declared is not None:
        return int((declared + 60.0) * 1000)
    if tool_name in ("bash", "bash_main", "run_command", "pwsh", "pwsh_main"):
        from hiveweave.tools.bash import MAX_TIMEOUT_S

        return int((MAX_TIMEOUT_S + 60.0) * 1000)
    if tool_name in ("read_file", "write_file", "edit_file", "apply_patch"):
        return int(UNDECLARED_ACTIVE_QUIET_S * 1000)
    if tool_name == "reply_verifier":
        return max(STREAMING_ZOMBIE_TIMEOUT_MS, 180_000)
    return STREAMING_ZOMBIE_TIMEOUT_MS


def _streaming_allowed_quiet_ms(agent: object) -> int:
    """P0-3: PROCESSING agent 允许的最大流式静默间隔（毫秒）。

    默认 STREAMING_ZOMBIE_TIMEOUT_MS；执行中有工具时放宽为
    max(阈值, 各活跃工具超时+60s)—— question 等长工具不冤杀。
    与 _streaming_stuck_ms 同源；O2 的 stuck 时刻（清行/守卫的
    created_at 界限）复用此值。
    """
    allowed = STREAMING_ZOMBIE_TIMEOUT_MS
    active = getattr(agent, "_active_tools", None) or {}
    for tool_name, _start_ms in active.values():
        allowed = max(allowed, _tool_quiet_cap_ms(str(tool_name)))
    return allowed


def _streaming_stuck_ms(agent: object, now_ms: int) -> int | None:
    """P0-3: PROCESSING agent 的「卡住中的流」判定 — 返回卡住毫秒数或 None。

    信号为内存态 ``agent._last_stream_activity_at``（streamer 事件时间戳，
    见 agents/streaming.py on_delta / agent.py _on_tool_call）。chat_messages
    无 updated_at 列且长工具期 content 不增长（TEST11 H4），DB 侧无法可靠
    判活；PROCESSING 保护集合 list_processing() 同为内存态，语义一致。

    - 执行中有工具：静默上限放宽为 max(阈值, 各活跃工具超时+60s)——
      question 等长工具不冤杀。
    - 无活动时间戳（老实例/属性缺失）：返回 None fail-open，
      由 sweep 的 soft_age（10min）硬龄路径兜底。
    """
    last = float(getattr(agent, "_last_stream_activity_at", 0.0) or 0.0)
    if last <= 0:
        return None
    quiet_ms = now_ms - int(last)
    allowed = _streaming_allowed_quiet_ms(agent)
    return quiet_ms if quiet_ms > allowed else None


class GameTimeService:
    """Per-project simulated clock with alarms and stall detection.

    R12: 构造函数接受可选 project_id，供 main.py lifespan 等场景按项目实例化。
    各方法仍接受 project_id 参数（向后兼容），未传时回退到 self._project_id。
    """

    def __init__(self, project_id: str | None = None) -> None:
        self._project_id = project_id

    async def _watchdog_trigger(
        self, agent_id: str, *, role: str | None = None, force: bool = False,
        penetrate: bool = False,
    ) -> None:
        """Wake an agent after a watchdog nudge.

        Skips ``complete`` agents with no open obligations (quota burn),
        unless ``force=True`` (e.g. TEST14 ask-outstanding re-nudge).
        Uses ``trigger_coordinator`` for coordinator roles so empty-pending
        backgrounds do not start an LLM turn.
        ``penetrate=True`` 透传 force 给 trigger——穿透 coordinator 未读
        守卫（看门狗穿透唤醒：inbox 全读但 ledger 有债也醒）。
        """
        from hiveweave.agents.supervisor import agent_manager
        from hiveweave.agents.trigger import (
            is_coordinator,
            trigger_coordinator,
            trigger_subordinate,
        )

        inst = agent_manager.get_agent(agent_id)
        if (
            not force
            and inst is not None
            and getattr(inst, "disposition", None) == "complete"
        ):
            # ADR-001 R2b：skip 判定换闭式 has_open_work（原
            # get_actionable_obligations 白名单漏 blocked/未来状态——
            # complete + 名下 running/blocked 在本出口被债务判空吞掉，
            # 事故从叶子平移到 CEO 的最后一环）。wait 停泊仍豁免
            # （has_open_work 内置 wait 负项）。查询异常 fail-closed 不跳过。
            try:
                from hiveweave.services.task import TaskService

                busy = await TaskService().has_open_work(
                    inst.project_id, agent_id
                )
                if not busy:
                    log.info("watchdog_skip_complete", agent_id=agent_id)
                    return
            except Exception as e:
                log.debug("watchdog_complete_check_failed", error=str(e))

        r = role
        if r is None and inst is not None:
            r = (getattr(inst, "config", None) or {}).get("role", "")
        if is_coordinator(r or ""):
            await trigger_coordinator(agent_id, force=penetrate)
        else:
            await trigger_subordinate(agent_id, force=penetrate)

    async def get_current_time(self, project_id: str) -> dict:
        state = _states.get(project_id) or await self._load_state(project_id)
        _states[project_id] = state
        gs = state["current_game_seconds"]
        # BUG-005 修复：返回 real_started_at 让前端能做纯本地时间计算，
        # 不再需要每秒 HTTP poll 拉 formatted 字符串。
        return {
            "game_seconds": gs,
            "formatted": self._format(gs),
            "real_started_at": state.get("real_started_at", int(time.time())),
            "real_seconds_per_game_day": REAL_SECONDS_PER_GAME_DAY,
        }

    async def start(self, project_id: str) -> None:
        """Start the game-time tick loop (idempotent).

        If a tick loop is already running for this project, keep it and return.
        This prevents duplicate activate() from stacking orphaned tick tasks
        that would double-fire alarms and stall watchdogs.
        """
        existing = _states.get(project_id)
        old_task = existing.get("task") if existing else None
        if old_task is not None and not old_task.done():
            log.info("game_time_start_idempotent_skip", project_id=project_id)
            return

        state = await self._load_state(project_id)
        try:
            from hiveweave.db import project as project_db

            ws = await meta_db.get_project_workspace(project_id)
            if ws:
                project_db.pin_workspace(ws)
        except Exception as exc:
            log.debug(
                "game_time_pin_workspace_failed",
                project_id=project_id,
                error=str(exc),
            )
        # Preserve in-memory trackers across restart of a finished task
        if existing:
            for key in ("stall_trackers", "task_stall_trackers", "stall_cooldowns",
                        "silence_trackers", "ledger_nudge_cooldowns",
                        "rumination_trackers"):
                if key in existing and key not in state:
                    state[key] = existing[key]
        # Duty session baseline — overnight wall-clock must not stampede nudges
        state["duty_session_started_at_ms"] = int(time.time() * 1000)
        _states[project_id] = state
        state["task"] = asyncio.create_task(self._tick_loop(project_id))
        log.info("game_time_start", project_id=project_id,
                 game_seconds=state["current_game_seconds"],
                 duty_session_started_at_ms=state["duty_session_started_at_ms"])
        # 重启/激活恢复：立即处理已到期 wait 并武装未到期 wait 定时器
        # （tick 运行时幂等；off-duty 期间也保证超时唤醒可达）
        try:
            await self.recover_wait_timeouts(project_id)
        except Exception as e:
            log.warning("wait_recovery_on_start_failed",
                        project_id=project_id, error=str(e))
        # 团队开会恢复泵（与 recover_wait_timeouts 同槽位：lifespan /
        # activate / tick；幂等，恢复 hold / 补弃权 / 重投 RESULT）
        try:
            from hiveweave.services.meetings.orchestrator import (
                recover_meetings,
            )

            await recover_meetings(project_id)
        except Exception as e:
            log.warning("meeting_recovery_on_start_failed",
                        project_id=project_id, error=str(e))
        # 根因修复：game_time 启动时立即扫一次 streaming zombie，
        # 不等 30s tick。项目未激活期间 game_time 不运行，zombie
        # 会持续存在；激活后应立即清理而非等待首个扫描周期
        try:
            await self._sweep_orphan_streaming(project_id)
        except Exception as e:
            log.warning("startup_streaming_sweep_failed",
                        project_id=project_id, error=str(e))

    async def stop(self, project_id: str) -> None:
        state = _states.get(project_id)
        self.cancel_wait_recovery_timers(project_id)
        if state and state.get("task"):
            state["task"].cancel()
            try:
                await state["task"]
            except asyncio.CancelledError:
                pass
            state["task"] = None
        await self._persist_time(project_id)
        try:
            from hiveweave.db import project as project_db

            ws = await meta_db.get_project_workspace(project_id)
            if ws:
                project_db.unpin_workspace(ws)
        except Exception as exc:
            log.debug(
                "game_time_unpin_workspace_failed",
                project_id=project_id,
                error=str(exc),
            )
        log.info("game_time_stop", project_id=project_id)

    async def schedule_alarm(self, project_id: str, from_agent_id: str,
                             to_agent_id: str, purpose: str,
                             fire_at_game_seconds: int,
                             repeat_interval_seconds: int = 0,
                             script_command: str = "") -> str:
        alarm_id = str(uuid.uuid4())
        now_ms = int(time.time() * 1000)
        await _execute(project_id,
            "INSERT INTO scheduled_alarms (id, project_id, from_agent_id, to_agent_id, "
            "purpose, fire_at_game_seconds, repeat_interval_seconds, script_command, "
            "status, fired, run_count, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending', 0, 0, ?)",
            [alarm_id, project_id, from_agent_id, to_agent_id, purpose,
             fire_at_game_seconds, repeat_interval_seconds, script_command, now_ms])
        _alarm_project[alarm_id] = project_id
        state = _states.get(project_id)
        if state:
            state["alarms"].append({
                "id": alarm_id, "project_id": project_id,
                "from_agent_id": from_agent_id, "to_agent_id": to_agent_id,
                "purpose": purpose, "fire_at_game_seconds": fire_at_game_seconds,
                "repeat_interval_seconds": repeat_interval_seconds,
                "script_command": script_command,
                "fired": False, "run_count": 0})
        log.info("alarm_scheduled", alarm_id=alarm_id, fire_at=fire_at_game_seconds,
                 recurring=repeat_interval_seconds > 0)
        return alarm_id

    async def cancel_alarm(self, alarm_id: str) -> None:
        project_id = _alarm_project.get(alarm_id)
        if not project_id:
            log.warning("alarm_cancel_no_project", alarm_id=alarm_id)
            return
        await _execute(project_id,
            "UPDATE scheduled_alarms SET status = 'cancelled' WHERE id = ?", [alarm_id])
        state = _states.get(project_id)
        if state:
            state["alarms"] = [a for a in state["alarms"] if a["id"] != alarm_id]
        _alarm_project.pop(alarm_id, None)

    async def cancel_alarms_for_agent(self, project_id: str, agent_id: str) -> int:
        """Cancel all pending alarms for an agent (A4 fix).

        Called when an agent is dismissed to prevent alarms from firing
        on an archived agent. Cancels alarms where to_agent_id or
        from_agent_id matches.

        Returns number of alarms cancelled.
        """
        await _execute(project_id,
            "UPDATE scheduled_alarms SET status = 'cancelled' "
            "WHERE (to_agent_id = ? OR from_agent_id = ?) AND status = 'pending'",
            [agent_id, agent_id])
        state = _states.get(project_id)
        cancelled = 0
        if state:
            before = len(state["alarms"])
            state["alarms"] = [
                a for a in state["alarms"]
                if a.get("to_agent_id") != agent_id
                and a.get("from_agent_id") != agent_id
            ]
            cancelled = before - len(state["alarms"])
        log.info("alarms_cancelled_for_agent",
                 agent_id=agent_id, project_id=project_id, count=cancelled)
        return cancelled

    async def get_alarms(self, project_id: str) -> list[dict]:
        rows = await _query(project_id,
            "SELECT id, project_id, from_agent_id, to_agent_id, purpose, "
            "fire_at_game_seconds, status, fired, fired_at, created_at "
            "FROM scheduled_alarms WHERE project_id = ? ORDER BY fire_at_game_seconds ASC",
            [project_id])
        return [dict(r) for r in rows]

    async def tick(self, project_id: str) -> None:
        state = _states.get(project_id) or await self._load_state(project_id)
        _states[project_id] = state
        now = int(time.time())
        elapsed = now - state["real_started_at"]
        new_gs = int(elapsed * GAME_SECONDS_PER_DAY / REAL_SECONDS_PER_GAME_DAY)
        state["current_game_seconds"] = new_gs
        state["tick_count"] += 1
        await self._persist_time(project_id)
        # Fire due alarms (OpenClaw ordering: run BEFORE recompute, not after)
        due = [a for a in state["alarms"]
               if not a["fired"] and a["fire_at_game_seconds"] <= new_gs]
        for alarm in due:
            try:
                result = await self._fire_alarm(alarm)
                if result:
                    # Recurring: update in-memory state with new fire_at
                    for i, a in enumerate(state["alarms"]):
                        if a["id"] == alarm["id"]:
                            state["alarms"][i] = result
                            break
                else:
                    # One-shot: mark fired, remove from active list
                    alarm["fired"] = True
            except Exception as e:
                log.error("alarm_fire_failed", alarm_id=alarm["id"], error=str(e))
        state["alarms"] = [a for a in state["alarms"] if not a["fired"]]
        # P0 Phase 2: Wait TTL expiry + SCC cycle break (every tick)
        try:
            await self._process_wait_contracts(project_id)
        except Exception as e:
            log.error("wait_contract_tick_failed", project_id=project_id, error=str(e))
        # 团队开会恢复泵（lifespan / activate / tick 同槽位；tick 上幂等）：
        # 恢复 hold、补 collecting 未发言者为弃权、重唤主持、重试 RESULT。
        try:
            from hiveweave.services.meetings.orchestrator import (
                recover_meetings,
            )

            await recover_meetings(project_id)
        except Exception as e:
            log.error("meeting_recovery_tick_failed",
                      project_id=project_id, error=str(e))
        # Auto-heal: clear orphan streaming messages (agent idle but is_streaming=1)
        if state["tick_count"] % STREAMING_SWEEP_TICKS == 0:
            await self._sweep_orphan_streaming(project_id)
        # D5: periodic worktree reconcile (merge cleanup failures / orphans)
        if state["tick_count"] % WORKTREE_RECONCILE_TICKS == 0:
            try:
                await self._reconcile_worktrees(project_id)
            except Exception as e:
                log.error(
                    "worktree_reconcile_tick_failed",
                    project_id=project_id,
                    error=str(e),
                )
        # Task event relay: process undelivered task_events → inbox messages
        if state["tick_count"] % TASK_EVENT_RELAY_TICKS == 0:
            try:
                from hiveweave.services.task_event_relay import task_event_relay

                await task_event_relay.process_pending(project_id)
            except Exception as e:
                log.error(
                    "task_event_relay_tick_failed",
                    project_id=project_id,
                    error=str(e),
                )
        # TEST16 D2: Obligation Ledger — scan overdue obligations, escalate
        if state["tick_count"] % OBLIGATION_SCAN_TICKS == 0:
            try:
                from hiveweave.services.obligation import ObligationLedger

                ledger = ObligationLedger()
                await ledger.scan_overdue(project_id)
                # TEST6 S11: backfill missing review obligations for review-pipe
                await ledger.audit_missing_review_obligations(project_id)
                # 2026-09-17（PLATFORM-ISSUES §11.6）：第三类出口 —— 给陈旧
                # 的「等人裁决」blocked 登记升级义务（只登记、不推进状态）。
                await ledger.audit_missing_arbitration_obligations(project_id)
            except Exception as e:
                log.error(
                    "obligation_scan_failed",
                    project_id=project_id,
                    error=str(e),
                )
        # P0-4: approved ledger closure — periodic sweep (was event-only)
        if state["tick_count"] % ORPHAN_APPROVED_SWEEP_TICKS == 0:
            try:
                await self._sweep_orphan_approved(project_id)
            except Exception as e:
                log.error(
                    "orphan_approved_sweep_failed",
                    project_id=project_id,
                    error=str(e),
                )
        # P0-3: 运行时 run 租约 sweep（30s 槽位）—— lease 已过期且不在进程内
        # 活跃注册表的 running run 收口为 interrupted（与启动 sweep 同语义）。
        # 独立 try/except，故障不拖累既有 tick 槽位。
        if state["tick_count"] % RUN_LEASE_SWEEP_TICKS == 0:
            try:
                await self._sweep_expired_run_leases(project_id)
            except Exception as e:
                log.error(
                    "run_lease_sweep_tick_failed",
                    project_id=project_id,
                    error=str(e),
                )
        # Watchdog: 每 2 分钟检查停滞 agent，直接触发（不经过上级）
        if state["tick_count"] % STALL_CHECK_TICKS == 0:
            await self._check_stalled(project_id)
            await self._nudge_stale_verify(project_id)
            try:
                await self._nudge_stale_ledger(project_id)
            except Exception as e:
                log.error(
                    "stale_ledger_nudge_failed",
                    project_id=project_id,
                    error=str(e),
                )
            # TEST11 #8: blocked reconciliation (depends_on met / timer expired)
            try:
                await self._reconcile_blocked_tasks(project_id)
            except Exception as e:
                log.error(
                    "blocked_reconcile_failed",
                    project_id=project_id,
                    error=str(e),
                )
            # MAIN 临时 Verifier 点对点打回超时收割（15min 无回复自动升级）
            try:
                from hiveweave.services.verifier import (
                    reap_expired_verifier_bounces,
                )

                await reap_expired_verifier_bounces(project_id)
            except Exception as e:
                log.warning(
                    "verifier_bounce_reap_failed",
                    project_id=project_id,
                    error=str(e),
                )
            # 修 #4: 未激活 agent reconciliation — start_agent 失败的兜底
            try:
                await self._check_dead_agents(project_id)
            except Exception as e:
                log.error("dead_agent_check_failed",
                          project_id=project_id, error=str(e))
            # 沉默观测（失联检测）：独立 try/except，故障不拖累既有看门狗
            try:
                await self._check_silent_agents(project_id)
            except Exception as e:
                log.error("silence_watchdog_failed",
                          project_id=project_id, error=str(e))
            # T10: 用户行动诉求 SLA 监控（与休眠中层机制互补不重复——
            # 那条管「有团队没派活」，这条管「用户诉求没转成任何任务」）
            try:
                from hiveweave.services.user_directive_sla import (
                    check_user_directive_sla,
                )

                await check_user_directive_sla(project_id)
            except Exception as e:
                log.error("user_directive_sla_check_failed",
                          project_id=project_id, error=str(e))
            # T27: 复读型卡死断路器（completed 型空转——work_logs 全是
            # completion 时既有 error 签名 distress 判据全盲）。独立
            # try/except，故障不拖累既有看门狗。
            try:
                await self._check_rumination_agents(project_id)
            except Exception as e:
                log.error("rumination_breaker_failed",
                          project_id=project_id, error=str(e))
            # T21（S16）：ask(reply_required) 无回复升级 SLA —— 超过
            # HIVEWEAVE_ASK_ESCALATION_MIN（默认 30 分钟）未获回复 ⇒ 向
            # asker 的组织 parent 投升级 notice（wake=1），再超一倍再升
            # 一级直到 CEO。幂等键防重。尾部追加增量（本文件有在途改动，
            # 不动既有扫描）。
            try:
                from hiveweave.services.ask_escalation import (
                    check_ask_escalation,
                )

                await check_ask_escalation(project_id)
            except Exception as e:
                log.error("ask_escalation_check_failed",
                          project_id=project_id, error=str(e))
        log.debug("game_time_tick", project_id=project_id, game_seconds=new_gs)

    # ── Internal ──────────────────────────────────────────────

    async def _tick_loop(self, project_id: str) -> None:
        while True:
            await asyncio.sleep(TICK_INTERVAL)
            if is_project_tombstoned(project_id):
                log.info(
                    "game_time_tick_stopped_tombstone",
                    project_id=project_id,
                )
                break
            try:
                await self.tick(project_id)
            except ProjectDbError as e:
                # BUG-6: missing workspace → tombstone and exit loop
                if "Workspace not found" in str(e):
                    mark_project_tombstoned(project_id)
                    log.warning(
                        "game_time_tick_tombstone",
                        project_id=project_id,
                        error=str(e),
                    )
                    break
                log.error("game_time_tick_error", project_id=project_id, error=str(e))
            except Exception as e:
                if "Workspace not found" in str(e):
                    mark_project_tombstoned(project_id)
                    log.warning(
                        "game_time_tick_tombstone",
                        project_id=project_id,
                        error=str(e),
                    )
                    break
                log.error("game_time_tick_error", project_id=project_id, error=str(e))

    async def _nudge_stale_verify(self, project_id: str) -> None:
        """Wake assignees of VERIFY children stuck under verifying parents.

        验收串行化（issue #6）：每 2 分钟 tick 同时推进排队队列 —— 若当前
        无 in-flight VERIFY 而队列里有 created VERIFY，则唤醒最老的一个。
        """
        try:
            from hiveweave.tools.task_tools import (
                nudge_pending_verify_tasks,
                nudge_stale_verify_tasks,
            )

            await nudge_stale_verify_tasks(project_id)
            await nudge_pending_verify_tasks(project_id)
        except Exception as e:
            log.error(
                "stale_verify_nudge_failed",
                project_id=project_id,
                error=str(e),
            )

    async def _reconcile_worktrees(self, project_id: str) -> None:
        """Retry orphan worktree cleanup after merge soft-failures.

        Order matches supervisor activate: heal missing executor worktrees
        first, then reconcile orphans (TEST3 — avoid deleting active dirs).
        P2-1: delivered projects (delivery_state='complete') short-circuit so
        background heal/reconcile ticks stop churning the DB post-delivery.
        """
        from hiveweave.services.tasks.obligations import _project_delivered

        if await _project_delivered(project_id):
            log.debug(
                "worktree_reconcile_skipped_delivered",
                project_id=project_id,
            )
            return

        from hiveweave.services.git_worktree import (
            heal_project_executor_worktrees,
            reconcile_worktrees,
        )
        from hiveweave.services.worktree_review import project_main_workspace

        try:
            healed = await heal_project_executor_worktrees(project_id)
            if healed and not healed.get("skipped"):
                log.info(
                    "worktree_heal_tick",
                    project_id=project_id,
                    recovered=healed.get("recovered"),
                    failed=healed.get("failed"),
                )
        except Exception as e:
            log.warning(
                "worktree_heal_tick_failed",
                project_id=project_id,
                error=str(e),
            )

        workspace_path = await project_main_workspace(project_id)
        if not workspace_path:
            return
        result = await reconcile_worktrees(workspace_path)
        if result and (
            result.get("removed_dirs")
            or result.get("skipped_active_dirs")
            or result.get("reattached_dirs")
            or result.get("preserved_branches")
            or result.get("deleted_branches")
        ):
            log.info(
                "worktree_reconcile_tick",
                project_id=project_id,
                result=result,
            )

    async def _sweep_orphan_approved(self, project_id: str) -> None:
        """Periodic approved-task closure (P0-4, TEST_DSH_33).

        Delegates to ``migrate_orphan_approved`` — all safety gates stay
        there (VERIFY → ``_close_verify_and_parent``, ``ORPHAN_APPROVED_
        GRACE_MS`` window, pending merge obligation skip). This only
        supplies the missing clock; it must not relax any gate.
        """
        from hiveweave.services.task import TaskService

        migrated = await TaskService().migrate_orphan_approved(project_id)
        if migrated.get("verifying") or migrated.get("closed"):
            log.info(
                "orphan_approved_sweep_tick",
                project_id=project_id,
                **migrated,
            )

    async def _sweep_expired_run_leases(self, project_id: str) -> None:
        """P0-3 + 批28-2：运行时 run 租约 sweep（30s 槽位）—— 收口悬挂/失控 run。

        病灶：``agent_runs.lease_expires_at`` 此前只写不读 —— 进程内 run 死亡
        （收口路径漏掉 / task 静默消失 / OOM kill）后 running 行悬挂到重启
        才被 startup sweep 收口。本方法把启动 sweep 的收口语义搬到运行时，
        判据 = lease 过期；处置按注册表分流（批28-2 施工2 起）：

        - **不在注册表**（owner 不在跑）：直接收口 interrupted（P0-3 原语义）。
        - **在注册表**（PROCESSING 中 agent 的 ``_current_run_id``）：不再
          无条件豁免 —— 先 ``abort_stream`` 给宽限让流自收口（批28-1 管道
          落 interrupted），宽限过后仍 running ⇒ 双保险收口（Robert 失控
          run 超 lease 6 分钟仍 running 的病灶）。公平性由 ``renew_lease``
          保证：LLM 轮/工具步边界续约，健康 run 的 lease 始续新鲜，收割
          只打续约停止（流死/协程死）的真失控。
        """
        from hiveweave.agents.supervisor import agent_manager
        from hiveweave.agents.types import AgentState
        from hiveweave.services.run_ledger import sweep_expired_run_leases

        live_run_ids: set[str] = set()
        for agent in agent_manager.list_all():
            if agent.project_id != project_id:
                continue
            if agent.status != AgentState.PROCESSING:
                continue
            rid = getattr(agent, "_current_run_id", None)
            if rid:
                live_run_ids.add(rid)

        workspace_path = await meta_db.get_project_workspace(project_id)
        if not workspace_path:
            return
        swept = await sweep_expired_run_leases(
            workspace_path, exempt_run_ids=live_run_ids,
        )
        if swept:
            log.info(
                "run_lease_sweep_tick",
                project_id=project_id,
                swept=swept,
                exempt=len(live_run_ids),
            )

    async def _process_wait_contracts(self, project_id: str) -> None:
        """Expire waits (WAIT_TIMEOUT) and break agent wait cycles."""
        from hiveweave.services.inbox import InboxService
        from hiveweave.services.org import OrgService
        from hiveweave.services.wait_contract import wait_contract_service

        await wait_contract_service.backfill_null_expires(project_id)
        cleared = await wait_contract_service.clear_expired(project_id)
        inbox = InboxService()
        agents = await OrgService().list_agents(project_id)
        by_key: dict[str, str] = {}
        for a in agents:
            aid = a.get("id") or ""
            if not aid:
                continue
            by_key[aid.lower()] = aid
            if a.get("short_id"):
                by_key[str(a["short_id"]).lower()] = aid
            if a.get("name"):
                by_key[str(a["name"]).lower()] = aid

        def resolve_ref(ref: str) -> str | None:
            r = (ref or "").strip().lower()
            if not r:
                return None
            if r in by_key:
                return by_key[r]
            for k, v in by_key.items():
                if len(r) >= 4 and (k.startswith(r) or r.startswith(k)):
                    return v
            return None

        # 审计 #11：同 agent 同 kind+ref 的重复 wait 行合并为一条
        # [WAIT_TIMEOUT]，watchdog 对同一 agent 整轮只触发一次。
        groups: dict[tuple[str, str, str], list[dict]] = {}
        for w in cleared:
            aid = str(w.get("agentId") or "")
            if not aid:
                continue
            gkey = (aid, str(w.get("kind") or "?"), str(w.get("ref") or "?"))
            groups.setdefault(gkey, []).append(w)

        watchdog_agents: set[str] = set()
        # 批24 修复2：交付态空出口 —— 项目已交付（delivery_state=complete）
        # 且被唤醒 agent 名下无 open obligations 时，WAIT_TIMEOUT 正文替换为
        # 出口文案（不要重登等待，直接停）。交付态每次调用只读一次；
        # 非交付态 / 判定异常一律回落原文（逐字保留，fail-open 不改语义）。
        _delivered_project: bool | None = None
        for (aid, kind, ref), group in groups.items():
            ask_outstanding = False
            ref_agent_id: str | None = None
            ref_last_active: str | None = None
            if str(kind).lower() == "agent":
                ref_agent_id = resolve_ref(str(ref))
                if ref_agent_id:
                    try:
                        outstanding = await inbox.get_outstanding_ask_recipients(
                            aid
                        )
                        ask_outstanding = ref_agent_id in outstanding
                    except Exception:
                        ask_outstanding = False
                    # Best-effort last activity from agent row / runs
                    try:
                        for a in agents:
                            if a.get("id") == ref_agent_id:
                                ref_last_active = (
                                    a.get("updated_at")
                                    or a.get("last_active_at")
                                    or a.get("last_seen_at")
                                )
                                if ref_last_active is not None:
                                    ref_last_active = str(ref_last_active)
                                break
                    except Exception:
                        pass
            try:
                # Structured payload for the waiter (TEST14 P1b)
                struct = {
                    "wait_ref": ref,
                    "wait_kind": kind,
                    "ask_outstanding": ask_outstanding,
                    "ref_agent_id": ref_agent_id,
                    "ref_last_active": ref_last_active,
                    "merged_wait_ids": [
                        w.get("id") for w in group if w.get("id")
                    ],
                }
                # P2-8（42 轮报告）：timer wait 唤醒文案区分目标到点 vs TTL 封顶。
                ttl_cap_target = ""
                wakeup_reason = ""
                if str(kind).lower() == "timer":
                    from hiveweave.services.wait_contract import (
                        wait_target_iso,
                        wait_wakeup_reason,
                    )

                    for w in group:
                        reason = wait_wakeup_reason(w) or ""
                        if not reason:
                            continue
                        wakeup_reason = reason
                        if wakeup_reason == "ttl_cap":
                            ttl_cap_target = wait_target_iso(w) or "?"
                        break
                    if wakeup_reason:
                        struct["wakeup_reason"] = wakeup_reason
                    if wakeup_reason == "ttl_cap":
                        struct["wait_target"] = ttl_cap_target
                if wakeup_reason == "ttl_cap":
                    # T16 三期：续等教学面按模式分流（auto 下合法续等 =
                    # wait_on；commit_turn 已下架）。
                    from hiveweave.config import turn_exit_mode

                    if turn_exit_mode() == "auto":
                        rewait = (
                            "请重新 wait_on(refs=[{\"kind\": "
                            f"\"{kind}\", \"ref\": \"{ref}\"}}]) 续等，"
                        )
                    else:
                        rewait = "请重新 commit_turn(waiting_on) 续等，"
                    body = (
                        f"[WAIT_TIMEOUT] wakeup_reason=ttl_cap — "
                        f"这是等待 TTL 上限唤醒，不是目标时刻到点："
                        f"目标 <{ttl_cap_target}> 未到。"
                        f"{rewait}"
                        f"或改用 ScheduledAlarm（schedule_alarm）。 "
                        f"Your wait ({kind}:{ref}) hit the wait-TTL cap. "
                        f"details={struct}"
                    )
                else:
                    # 批24 修复2：交付态 + 被唤醒 agent 名下无义务 ⇒ 出口
                    # 文案（不再引导 resume/re-wait —— 那正是交付后 CEO 被
                    # 空唤醒 5-6 次后重新登记等待、循环继续的根因）。
                    _exit_body: str | None = None
                    if _delivered_project is None:
                        try:
                            from hiveweave.tools.misc_tools import (
                                _read_delivery_state,
                            )

                            _delivered_project = (
                                (await _read_delivery_state(project_id))
                                .get("state")
                                == "complete"
                            )
                        except Exception as e:
                            log.debug(
                                "wait_timeout_delivery_probe_failed",
                                project_id=project_id,
                                error=str(e),
                            )
                            _delivered_project = False
                    if _delivered_project:
                        try:
                            from hiveweave.services.task import TaskService

                            _obls = await TaskService().get_open_work_obligations(
                                project_id, aid
                            )
                            if not _obls:
                                _exit_body = (
                                    "项目已交付且你名下无义务：不要重新登记"
                                    "等待，直接停止输出；本等待已清除，"
                                    "不会再因此唤醒你"
                                )
                        except Exception as e:
                            log.debug(
                                "wait_timeout_obligation_probe_failed",
                                agent_id=aid,
                                error=str(e),
                            )
                    if _exit_body:
                        body = f"[WAIT_TIMEOUT] {_exit_body}。"
                    else:
                        prefix = (
                            "wakeup_reason=target_reached — timer target reached. "
                            if wakeup_reason == "target_reached"
                            else ""
                        )
                        body = (
                            f"[WAIT_TIMEOUT] {prefix}"
                            f"Your wait ({kind}:{ref}) expired. "
                            f"ask_outstanding={ask_outstanding}. "
                            "Resume work or re-establish a wait. "
                            f"details={struct}"
                        )
                await inbox.send_message(
                    from_agent_id="system",
                    to_agent_id=aid,
                    message=body,
                    message_type="system",
                    priority="urgent",
                )
                if aid not in watchdog_agents:
                    watchdog_agents.add(aid)
                    await self._watchdog_trigger(aid)
            except Exception as e:
                log.warning(
                    "wait_timeout_notify_failed",
                    agent_id=aid,
                    error=str(e),
                )
            # Do not [ASK_OUTSTANDING] the other agent — that is platform催人.
            # The waiter owns the clock; they re-arm wait or act after timeout.

        breaks = await wait_contract_service.break_wait_cycles(
            project_id,
            resolve_ref,
            parent_map={
                str(a["id"]): str(a["parent_id"])
                for a in agents
                if a.get("id") and a.get("parent_id")
            },
        )
        now_ms = int(time.time() * 1000)
        state = _states.get(project_id)
        cycle_counts: dict[str, list[int]] = {}
        if state is not None:
            cycle_counts = state.setdefault("cycle_break_counts", {})

        for b in breaks:
            members = list(b.get("memberIds") or b.get("cycle") or [])
            cycle = b.get("cycle") or members
            if not members and b.get("breakerId"):
                members = [b["breakerId"]]
            wake_first = (
                b.get("wakeFirstId") or b.get("breakerId") or (members[0] if members else "")
            )
            # TEST11 #1c: same member set broken twice in 30min → escalate
            key = "|".join(sorted(str(m) for m in members if m))
            history = [t for t in cycle_counts.get(key, []) if now_ms - t < WAIT_CYCLE_ESCALATION_MS]
            history.append(now_ms)
            cycle_counts[key] = history
            escalate = len(history) >= 2

            # TEST11 #1b: asymmetric wake — only earliest waiter is woken with
            # instructional message; others stay parked until messaged.
            for member in members:
                if not member:
                    continue
                is_primary = member == wake_first
                others = [m for m in members if m and m != member]
                other_label = ",".join(o[:8] for o in others[:3]) or "peer"
                if is_primary:
                    msg = (
                        f"[WAIT_CYCLE] Deadlock broken among {cycle}. "
                        f"**Contact/reply to {other_label} first** — "
                        f"do not immediately re-wait. Ask with ask_agent."
                    )
                else:
                    msg = (
                        f"[WAIT_CYCLE] Deadlock broken among {cycle}. "
                        f"Your waits were cleared. Stay parked — "
                        f"{(wake_first or '?')[:8]} will contact you first."
                    )
                try:
                    await inbox.send_message(
                        from_agent_id="system",
                        to_agent_id=member,
                        message=msg,
                        message_type="system",
                        priority="urgent",
                        wake=is_primary,
                    )
                    if is_primary:
                        await self._watchdog_trigger(member)
                except Exception as e:
                    log.warning(
                        "wait_cycle_notify_failed",
                        member=member,
                        error=str(e),
                    )

            # Ping common superior (parent of wake_first) if outside cycle
            parent_id = None
            for a in agents:
                if a.get("id") == wake_first:
                    parent_id = a.get("parent_id")
                    break
            if parent_id and parent_id not in cycle:
                try:
                    esc_prefix = (
                        "[WAIT_CYCLE_ESCALATION] " if escalate else "[WAIT_CYCLE] "
                    )
                    body = (
                        f"{esc_prefix}Subordinate wait deadlock broken "
                        f"(cycle={cycle}, wake_first={wake_first[:8] if wake_first else '?'})."
                    )
                    if escalate:
                        body += (
                            " Same members re-deadlocked within 30min — "
                            "please assign explicit turn order."
                        )
                    await inbox.send_message(
                        from_agent_id="system",
                        to_agent_id=parent_id,
                        message=body,
                        message_type="system",
                        priority="urgent" if escalate else "normal",
                        wake=escalate,
                    )
                    if escalate:
                        await self._watchdog_trigger(parent_id)
                        log.info(
                            "wait_cycle_escalation",
                            project_id=project_id,
                            members=members,
                            escalated_to=parent_id,
                            break_count=len(history),
                        )
                except Exception:
                    pass

    async def recover_wait_timeouts(self, project_id: str) -> dict:
        """重启恢复：重建 wait 超时的"闹钟"语义（P1 — TEST9 停摆）。

        背景：agent_waits 表持久化了 parked wait 及 expires_at，但超时
        唤醒依赖 tick loop 的 _process_wait_contracts；后端重启后项目
        一律 off-duty（is_started=0，Bug K），tick 不跑，超时永不触发，
        parked agent 永久停摆。

        恢复策略（幂等，可在 lifespan / activate 重复调用）：
        1. 已到期 wait → 立即走 _process_wait_contracts（清除 +
           [WAIT_TIMEOUT] + 唤醒），与 tick 路径完全一致。
        2. 未到期 wait → 为每个 wait 武装一次性 asyncio 定时器，到期即
           触发一次 _process_wait_contracts。tick loop 若已运行，两者
           幂等共存（clear_expired 只清一次）；项目 stop 时统一取消。

        Returns: {"expired_processed": bool, "armed": int}
        """
        from hiveweave.services.wait_contract import wait_contract_service

        now_ms = int(time.time() * 1000)
        try:
            active = await wait_contract_service.list_all_active(project_id)
        except Exception as e:
            log.warning("wait_recovery_list_failed", project_id=project_id,
                        error=str(e))
            return {"expired_processed": False, "armed": 0}

        expired = [
            w for w in active
            if w.get("expiresAt") is not None and int(w["expiresAt"]) <= now_ms
        ]
        expired_processed = False
        if expired:
            # 与 tick 路径一致：clear_expired + [WAIT_TIMEOUT] + 唤醒
            await self._process_wait_contracts(project_id)
            expired_processed = True
            log.info("wait_recovery_expired_processed",
                     project_id=project_id, count=len(expired))

        state = _states.get(project_id) or await self._load_state(project_id)
        _states[project_id] = state
        armed_ids: set[str] = state.setdefault("armed_wait_ids", set())
        timers: list = state.setdefault("wait_recovery_timers", [])
        armed = 0
        loop = asyncio.get_running_loop()
        for w in active:
            wid = w.get("id")
            exp = w.get("expiresAt")
            if not wid or exp is None or int(exp) <= now_ms or wid in armed_ids:
                continue
            delay = max(0.0, (int(exp) - now_ms) / 1000.0)

            def _make_cb(pid: str, wait_id: str):
                def _cb() -> None:
                    st = _states.get(pid)
                    if st is not None:
                        st.get("armed_wait_ids", set()).discard(wait_id)
                    from hiveweave.util.async_tasks import spawn_background_task

                    spawn_background_task(
                        self._on_wait_timer(pid, wait_id),
                        name=f"wait-timer-{wait_id[:8]}",
                    )
                return _cb

            timers.append(loop.call_later(delay, _make_cb(project_id, wid)))
            armed_ids.add(wid)
            armed += 1
        if armed:
            log.info("wait_recovery_armed", project_id=project_id, armed=armed)
        return {"expired_processed": expired_processed, "armed": armed}

    async def _on_wait_timer(self, project_id: str, wait_id: str) -> None:
        """一次性 wait 定时器回调：到期处理（幂等，已被 tick 清除则无操作）。"""
        try:
            await self._process_wait_contracts(project_id)
        except Exception as e:
            log.error("wait_recovery_timer_failed", project_id=project_id,
                      wait_id=wait_id, error=str(e))

    def cancel_wait_recovery_timers(self, project_id: str) -> int:
        """取消项目所有 wait 恢复定时器（项目 stop 时调用）。返回取消数。"""
        state = _states.get(project_id)
        if not state:
            return 0
        n = 0
        for h in state.get("wait_recovery_timers", []) or []:
            try:
                h.cancel()
                n += 1
            except Exception:
                pass
        state["wait_recovery_timers"] = []
        state["armed_wait_ids"] = set()
        return n

    async def _break_peer_review_deadlocks(
        self,
        project_id: str,
        agents: list[dict],
        inbox,
    ) -> None:
        """Peer-review mutual-wait breaker — now via ledger scan only.

        Kept for call-site compatibility; logic lives in ``_nudge_stale_ledger``.
        """
        await self._nudge_peer_review_deadlocks(project_id, agents=agents)

    async def _nudge_stale_ledger(self, project_id: str) -> None:
        """Platform-owned ledger heals. No progress-nudge inbox.

        Still: auto-submit running-if-merged, VERIFY executor reassign,
        MERGE PROXY. Does **not** send [TASK STALL] / [LEDGER REVIEW] /
        [ORPHAN TASK] / periodic [MERGE PENDING]. Wait clocks are
        ``[WAIT_TIMEOUT]`` to the waiter only.
        """
        from hiveweave.services.org import OrgService
        from hiveweave.services.task import TaskService

        # Hard gates: off-duty / paused → no nudges
        proj = await meta_db.query_one(
            "SELECT is_started FROM projects WHERE id = ?", [project_id]
        )
        if not proj or not dict(proj).get("is_started"):
            return
        from hiveweave.services.system_state import system_state

        if system_state.paused():
            return

        now_ms = int(time.time() * 1000)
        state = _states.get(project_id)
        if not state:
            return
        cooldowns: dict[str, int] = state.setdefault("ledger_nudge_cooldowns", {})
        session_start = int(
            state.get("duty_session_started_at_ms") or now_ms
        )

        ts = TaskService()
        tasks = await ts.list_tasks(project_id)
        agents = await OrgService().list_agents(project_id)
        by_id: dict[str, dict] = {str(a["id"]): a for a in agents if a.get("id")}

        def _cooled(key: str, window: int) -> bool:
            last = cooldowns.get(key) or 0
            if now_ms - last < window:
                return False
            cooldowns[key] = now_ms
            return True

        def _effective_age_ms(t: dict) -> int:
            """Wall age capped by duty session (overnight does not count)."""
            updated = int(t.get("updated_at") or t.get("created_at") or 0)
            if not updated:
                return 0
            wall = max(0, now_ms - updated)
            since_duty = max(0, now_ms - session_start)
            return min(wall, since_duty)

        def _creator_unavailable(creator_id: str) -> bool:
            from hiveweave.agents.supervisor import agent_manager

            inst = agent_manager.get_agent(creator_id)
            if inst is None:
                return False
            if getattr(inst, "_resume_suppressed", False):
                return True
            disp = getattr(inst, "disposition", None) or ""
            if disp == "blocked":
                return True
            silence = (state.get("silence_trackers") or {}).get(creator_id) or {}
            if silence.get("flagged"):
                return True
            return False

        # submitted|reviewing: one-shot [TASK SUBMITTED] on submit is enough.
        # No periodic [LEDGER REVIEW] / [REVIEW ESCALATION] inbox.

        # ── dwell clocks: auto-submit / VERIFY reassign; no [TASK STALL] ──
        task_stall_counts: dict[str, int] = state.setdefault(
            "task_stall_counts", {}
        )
        # Skip stall wakes when assignee has a live wait contract (audit C2)
        live_wait_agents: set[str] = set()
        try:
            from hiveweave.services.wait_contract import wait_contract_service

            for w in await wait_contract_service.list_all_active(project_id):
                aid = w.get("agentId")
                if aid:
                    live_wait_agents.add(str(aid))
        except Exception:
            pass

        for t in tasks:
            status = t.get("status")
            thresh = TASK_STALL_THRESHOLDS.get(status or "")
            if not thresh:
                continue
            # submitted/reviewing already handled above via ledger review
            if status in ("submitted", "reviewing"):
                continue
            tid = str(t.get("id") or "")
            assignee = t.get("assignee_id")
            if not tid:
                continue
            # Unassigned created: no [ORPHAN TASK] inbox. Creator already
            # knows; dispatch/cancel is their ledger, not a platform nag.
            if not assignee:
                continue
            # TEST21 M5: owner parked — stall mute until agent recovers
            if t.get("owner_parked"):
                continue
            if str(assignee) in live_wait_agents:
                # Legally waiting — do not stall-wake (would burn quota +
                # fight WAIT_WITHOUT_ASK if waits were cleared)
                continue
            # Off-turn bg-bash / bg-sub still running (even without
            # commit_turn waiting). VERIFY serial-lock waiters who are
            # idle with no live job and no wait contract are NOT skipped.
            try:
                from hiveweave.services.offturn import agent_has_live_job_for_task

                if agent_has_live_job_for_task(str(assignee), tid):
                    continue
            except Exception:
                pass
            # P0-3: mutual exclusion — skip agents recently stall-broken
            # (STALL BREAK already parked/escalated; nudge is redundant)
            try:
                from hiveweave.agents.supervisor import agent_manager as _am

                _inst = _am.get_agent(str(assignee))
                if _inst is not None:
                    _lsb = getattr(_inst, "_last_stall_break_ms", 0) or 0
                    if _lsb and now_ms - _lsb < 5 * 60 * 1000:
                        continue
            except Exception:
                pass
            age = _effective_age_ms(t)
            if age < thresh:
                task_stall_counts.pop(tid, None)
                continue
            if not _cooled(f"stall:{tid}", TASK_STALL_COOLDOWN_MS):
                continue
            # 里程碑主任务死锁治愈：running 任务的分支已合入 main → 自动
            # submit，不再发 [TASK STALL]（submitted 后 review 义务接管）。
            if status == "running":
                if _cooled(f"auto-submit-merged:{tid}", TASK_STALL_COOLDOWN_MS):
                    if await _auto_submit_stalled_running_task_if_merged(
                        project_id, t, by_id
                    ):
                        task_stall_counts.pop(tid, None)
                        log.info(
                            "task_stall_auto_submitted_merged",
                            project_id=project_id, task_id=tid,
                        )
                        continue
            title = (t.get("title") or "(untitled)").split("\n")[0][:50]
            stall_count = task_stall_counts.get(tid, 0) + 1
            task_stall_counts[tid] = stall_count
            # VERIFY executor stall: platform reassigns. No [TASK STALL] inbox.
            if (
                stall_count > STALL_ESCALATION_THRESHOLD
                and ts._is_verify_task(t)
                and status in ("claimed", "running", "rework")
            ):
                last_vr = cooldowns.get(f"verify-exec-stall:{tid}") or 0
                if now_ms - last_vr >= LEDGER_NUDGE_COOLDOWN_MS:
                    try:
                        from hiveweave.tools.tasks.verify_spawn import (
                            maybe_reassign_stalled_verify,
                        )

                        if await maybe_reassign_stalled_verify(
                            project_id, t, agents_by_id=by_id
                        ):
                            cooldowns[f"verify-exec-stall:{tid}"] = now_ms
                    except Exception as e:
                        log.warning(
                            "verify_executor_stall_failed",
                            task_id=tid,
                            error=str(e),
                        )
            log.info(
                "task_stall_clock_tick",
                project_id=project_id,
                task_id=tid,
                status=status,
                assignee=(assignee or "")[:8],
                stall_count=stall_count,
                title=title[:40],
            )

        # ── approved (non-VERIFY) → MERGE PROXY only (no periodic PENDING) ──
        # NOTE: the orphan/assignee stall loop ends above; do not duplicate.
        from hiveweave.services.tasks.verify import evidence_merge_recorded

        for t in tasks:
            if t.get("status") != "approved":
                continue
            if TaskService._is_verify_task(t):
                continue
            # merge 已实际落库（覆盖当前修订）的任务不再需要 PROXY——
            # 它停在 approved 只差 migrate 宽限期收口，催 merge 只会制造噪音。
            if evidence_merge_recorded(t):
                continue
            age = _effective_age_ms(t)
            tid = str(t.get("id") or "")
            # 2026-08-11 复盘：与即时 wake / 义务 / 清理一致，stale nudge 也
            # 发 merge owner（resolve_merge_owner，排除 API 人类哨兵）——
            # 哨兵任务由即时 wake 的 fallback（reviewer）及其义务通道覆盖，
            # 不再把 [MERGE PENDING] 发进 "user" 这类非 agent inbox。
            from hiveweave.services.tasks.verify import resolve_merge_owner

            owner = resolve_merge_owner(t, None)
            if not owner or not tid:
                continue

            unavailable = _creator_unavailable(str(owner))
            need_proxy = age >= MERGE_PROXY_STALE_MS or unavailable
            # One-shot [MERGE PENDING] is sent on approve. Do not re-nudge.

            if need_proxy and _cooled(f"proxy:{tid}", MERGE_PROXY_COOLDOWN_MS):
                from hiveweave.services.merge_proxy import escalate_merge_proxy

                reason = "creator_unavailable" if unavailable else "overdue"
                try:
                    await escalate_merge_proxy(
                        project_id,
                        t,
                        reason=reason,
                        agents_by_id=by_id,  # type: ignore[arg-type]
                        trigger=True,
                    )
                except Exception as e:
                    log.warning(
                        "merge_proxy_escalate_failed",
                        task_id=tid,
                        error=str(e),
                    )

        await self._nudge_peer_review_deadlocks(
            project_id, agents=agents, tasks=tasks, now_ms=now_ms
        )

    async def _nudge_peer_review_deadlocks(
        self,
        project_id: str,
        *,
        agents: list[dict] | None = None,
        tasks: list[dict] | None = None,
        now_ms: int | None = None,
    ) -> None:
        """Peer-review deadlock inbox — disabled.

        Mutual wait is a wait-contract concern. Do not催 both sides.
        Leadership sees the ledger; ``[WAIT_TIMEOUT]`` wakes waiters.
        """
        return

    async def _reconcile_blocked_tasks(self, project_id: str) -> None:
        """Unblock met deps / expired timers. No [BLOCKED STALE] inbox."""
        from hiveweave.services.task import TaskService

        proj = await meta_db.query_one(
            "SELECT is_started FROM projects WHERE id = ?", [project_id]
        )
        if not proj or not dict(proj).get("is_started"):
            return
        from hiveweave.services.system_state import system_state

        if system_state.paused():
            return

        ts = TaskService()
        try:
            await ts.reconcile_blocked_tasks(project_id)
        except Exception as e:
            log.warning("reconcile_blocked_tasks_failed", error=str(e))
        # No [BLOCKED STALE] / [BLOCKED ESCALATION] inbox. Waiters use
        # wait contracts; platform unblocks when depends_on / wakeAt fire.

    async def _sweep_orphan_streaming(self, project_id: str) -> None:
        """Clear is_streaming=1 rows whose agent is not actively PROCESSING.

        Users must never need a manual/AI 'zombie clear'. Boot clears crash
        leftovers; this runtime sweep catches mid-session orphans within ~30s.

        Protected (PROCESSING) streams are never age-finalized here.
        Stuck live streams use ``_streaming_stuck_ms`` / quiet cap.

        P0-3 增补：PROCESSING 但流式超 STREAMING_ZOMBIE_TIMEOUT_MS 无任何
        事件的「卡住中的流」（safety timer 单点失效时 zombie 永不清理、
        看门狗因 PROCESSING 豁免永不唤醒 —— A037 事故）——逐 agent 判活，
        卡住则清僵尸行 + 强制中断回合（复用 safety_timeout 恢复账）。

        C1：stuck 检测/中断必须先于孤儿清理 —— 僵尸行年龄 > 软龄（软龄≈
        SAFETY_TIMEOUT_MS，A037 实况 11 分钟）时若先被 clear_orphan_streaming
        摘掉，中断路径的 DB COUNT 守卫查不到行 → 提前 return，不中断、
        不发红框，agent 永久 PROCESSING。protect 快照仍在 sweep 开头按
        processing 列表计算：stuck 中断可能让 agent 变 idle，但孤儿清理只
        摘 created_at < cutoff 的旧行，新回合占位行（时间戳新鲜）不受影响。
        """
        try:
            from hiveweave.agents.supervisor import agent_manager
            from hiveweave.agents.agent import SAFETY_TIMEOUT_MS
            from hiveweave.services.chat_message import ChatMessageService

            processing = [
                (aid, pid)
                for aid, pid in agent_manager.list_processing()
                if pid == project_id
            ]
            protect = {aid for aid, _pid in processing}

            # P0-3: stuck-stream 检测（区别于真孤儿：agent 仍在 PROCESSING）
            # C1: 必须在孤儿清理之前跑 —— DB 行仍在，COUNT 守卫有效。
            now_ms = int(time.time() * 1000)
            for aid, _pid in processing:
                inst = agent_manager.get_agent(aid)
                if inst is None:
                    continue
                stuck_ms = _streaming_stuck_ms(inst, now_ms)
                if stuck_ms is None:
                    continue
                try:
                    await self._handle_stuck_streaming(
                        project_id, inst, stuck_ms
                    )
                except Exception as e:
                    log.warning(
                        "streaming_zombie_handle_failed",
                        project_id=project_id,
                        agent_id=aid,
                        error=str(e),
                    )

            await ChatMessageService().clear_orphan_streaming(
                project_id,
                protect_agent_ids=protect,
                soft_age_ms=SAFETY_TIMEOUT_MS,
                hard_age_ms=SAFETY_TIMEOUT_MS + 60_000,
            )
        except Exception as e:
            log.warning(
                "streaming_sweep_failed",
                project_id=project_id,
                error=str(e),
            )

    async def _handle_stuck_streaming(
        self, project_id: str, agent: Any, stuck_ms: int
    ) -> None:
        """P0-3: 处置「卡住中的流」— 强制中断回合 + 时间限定清僵尸行 + 红框。

        仅当 DB 确有 stuck 时刻之前就存在的 streaming 行才动手（判活信号
        失效时 fail-open，不动健康回合）。中断走 safety_timeout 恢复账
        （统一错误计数 + 冷却 resume / 超限放弃 + 升级上级）。

        O2（动手窗口回合更替误杀）：
        - stuck 时刻 = now - 允许静默上限；DB 守卫 COUNT 与清行 UPDATE 都加
          ``created_at <= ?`` —— 判活（内存时间戳）与动手之间有 DB await，
          窗口内旧回合完成 + 新回合写入新 placeholder（is_streaming=1、
          created_at 新鲜）时，新占位行时间戳新鲜不会被清；
        - ③ 中断前复查 _streaming_stuck_ms —— 已变 None（回合更替、有新
          活动）则跳过中断，避免 cancel 新任务。

        O3（中断失败不可重试）：
        - ③ 中断先行，成功后再 ① 时间限定清行（幂等，兜底 finalize 延迟
          窗口）；中断失败（抛异常 / 返回 False / 无 callable）时不清行，
          保留僵尸行供下一轮 sweep 重试；② 红框广播仍发。
        """
        from hiveweave.realtime.event_bus import status_event_bus

        aid = agent.id
        now_ms = int(time.time() * 1000)
        stuck_epoch = now_ms - _streaming_allowed_quiet_ms(agent)
        rows = await _query(
            project_id,
            "SELECT COUNT(*) AS c FROM chat_messages "
            "WHERE agent_id = ? AND is_streaming = 1 AND created_at <= ?",
            [aid, stuck_epoch],
        )
        if not rows or int(rows[0]["c"] or 0) <= 0:
            return
        minutes = stuck_ms // 60000
        log.warning(
            "streaming_zombie_stuck",
            project_id=project_id,
            agent_id=aid,
            stuck_minutes=minutes,
        )
        # ③ O3: 中断先行 —— 失败则不清行（保留僵尸行供下轮 sweep 重试）
        force = getattr(agent, "force_interrupt_stuck_stream", None)
        interrupt_failed = False
        if callable(force):
            # O2: 中断前复查 —— 回合已更替/有新活动 → 跳过中断（避免
            #    cancel 新任务）；旧僵尸行仍由下方时间限定清行兜底。
            if _streaming_stuck_ms(agent, int(time.time() * 1000)) is None:
                log.info(
                    "streaming_zombie_interrupt_skipped_recovered",
                    project_id=project_id,
                    agent_id=aid,
                )
            else:
                try:
                    ok = await force(
                        reason_detail=f"streaming quiet {minutes}min (zombie sweep)"
                    )
                    interrupt_failed = not bool(ok)
                except Exception as e:
                    interrupt_failed = True
                    log.error(
                        "streaming_zombie_force_interrupt_failed",
                        project_id=project_id,
                        agent_id=aid,
                        error=str(e),
                    )
        else:
            interrupt_failed = True
        # ② 红框广播（同构 agent.py _broadcast_agent_health 事件结构）——
        #    无论中断成败都发（O3：失败时红框仍发，供人工发现）。
        try:
            await status_event_bus.publish_stream_event(aid, {
                "type": "agent_health",
                "agentId": aid,
                "projectId": project_id,
                "health": "error",
                "message": (
                    f"[STREAMING ZOMBIE] 流式响应已 {minutes} 分钟无活动，"
                    "判定卡死并强制中断"
                )[:200],
                "at": now_ms,
            })
        except Exception as e:
            log.warning("streaming_zombie_health_broadcast_failed",
                        agent_id=aid, error=str(e))
        # ① 时间限定清僵尸标志（UI 立即解锁；空内容回填中断文案，兜底
        #    finalize 延迟窗口——成功路径下 handle_safety_timeout 的 finalize
        #    会以 [TIMEOUT] 文案覆盖 content，此路径的排查证据在
        #    streaming_zombie_stuck / streaming_zombie_force_interrupt 日志）
        if interrupt_failed:
            log.info(
                "streaming_zombie_row_preserved_for_retry",
                project_id=project_id,
                agent_id=aid,
            )
            return
        await _execute(
            project_id,
            "UPDATE chat_messages SET is_streaming = 0, "
            "content = CASE "
            "  WHEN content IS NULL OR TRIM(content) = '' "
            "  THEN '[流式响应被中断]' ELSE content END "
            "WHERE agent_id = ? AND is_streaming = 1 AND created_at <= ?",
            [aid, stuck_epoch],
        )

    async def _load_state(self, project_id: str) -> dict:
        rows = await _query(project_id,
            "SELECT game_seconds FROM game_time_state WHERE id = 'singleton' LIMIT 1")
        if rows and rows[0]["game_seconds"]:
            gs = rows[0]["game_seconds"]
            real_started = int(time.time()) - int(
                gs * REAL_SECONDS_PER_GAME_DAY / GAME_SECONDS_PER_DAY)
        else:
            gs, real_started = 0, int(time.time())
        alarm_rows = await _query(project_id,
            "SELECT id, project_id, from_agent_id, to_agent_id, purpose, "
            "fire_at_game_seconds FROM scheduled_alarms "
            "WHERE fired = 0 AND status = 'pending' ORDER BY fire_at_game_seconds ASC")
        alarms = []
        for r in alarm_rows:
            _alarm_project[r["id"]] = project_id
            alarms.append({"id": r["id"], "project_id": r["project_id"],
                "from_agent_id": r["from_agent_id"], "to_agent_id": r["to_agent_id"],
                "purpose": r["purpose"],
                "fire_at_game_seconds": r["fire_at_game_seconds"] or 0, "fired": False})
        return {"project_id": project_id, "current_game_seconds": gs,
                "real_started_at": real_started, "alarms": alarms,
                "tick_count": 0, "task": None, "stall_cooldowns": {}}

    async def _persist_time(self, project_id: str) -> None:
        state = _states.get(project_id)
        if not state:
            return
        await _execute(project_id,
            "INSERT OR REPLACE INTO game_time_state (id, project_id, game_seconds, "
            "updated_at) VALUES ('singleton', ?, ?, ?)",
            [project_id, state["current_game_seconds"], int(time.time() * 1000)])

    async def _fire_alarm(self, alarm: dict) -> dict | None:
        """Fire an alarm. Returns updated alarm dict if recurring, None if one-shot.

        C4 fix ordering preserved: send message/execute script BEFORE marking DB,
        so failures don't lose the alarm.
        """
        # 1. Execute script if bound
        script = alarm.get("script_command", "")
        if script:
            try:
                from hiveweave.tools.bash import _validate_command_safety
                blocked, reason = _validate_command_safety(script)
                if blocked:
                    log.warning("alarm_script_blocked", alarm_id=alarm["id"], reason=reason)
                    # 跳过脚本执行，继续后续 inbox 通知
                else:
                    # Security: 用 create_subprocess_exec + shlex.split 取代
                    # create_subprocess_shell，避免 shell=True 的 prompt injection
                    # 风险（agent 可控的 script_command 不再经 shell 解释）。
                    # Windows 下 shlex.split(posix=True) 对含空格/反斜杠的路径
                    # 可能解析不当 — 解析失败时 ValueError 被捕获并跳过执行。
                    try:
                        cmd_parts = shlex.split(script, posix=True)
                    except ValueError as ve:
                        log.warning(
                            "alarm_script_parse_failed",
                            alarm_id=alarm["id"],
                            error=str(ve),
                        )
                        cmd_parts = []

                    if not cmd_parts:
                        log.warning(
                            "alarm_script_empty_or_unparseable",
                            alarm_id=alarm["id"],
                        )
                    else:
                        _stdout = stderr = b""
                        rc = None
                        # P1 (spec §5.7)：alarm 收编进 ACL 沙箱（项目根边界）。
                        # 顺带修复现状缺陷：native 路径继承后端 cwd（HiveWeave
                        # 源码树）且不受限 —— 受限路径以项目根为 workdir。
                        # #1 治本：判定/路由/盖戳走**唯一入口**（与 bash /
                        # run_command / dev_server / python_script 同源）。
                        project_id_here = _alarm_project.get(alarm["id"], "")
                        agent_here = (
                            alarm.get("to_agent_id") or alarm.get("from_agent_id")
                            or "alarm"
                        )
                        project_root = None
                        from hiveweave.services.acl_sandbox.entry import (
                            spawn_agent_command,
                        )
                        from hiveweave.services.acl_sandbox.integration import (
                            resolve_project_root,
                        )
                        from hiveweave.services.acl_sandbox.policy import (
                            resolve_spawn_decision,
                        )

                        # ⚠ 项目根在受限分支是 alarm 的**工作目录**，因此受限判定
                        # 下必须解析成功；解析不到 ⇒ **整个脚本跳过**（含原生回退，
                        # 原生会继承后端 cwd 且不受限）。
                        # 【行为变更·2026-09-14】此前这里**自称** fail-closed，
                        # 实际只是打了一条 `..._skipped` 警告就**落进原生路径把
                        # 脚本跑了**（注释与代码不一致，"看似有守卫"）。现在按
                        # 注释执行：受限判定 + 项目根解析失败 ⇒ 不跑。
                        decision = await resolve_spawn_decision(project_id_here)
                        if decision.confined:
                            project_root = await resolve_project_root(project_id_here)
                            if not project_root:
                                log.warning(
                                    "alarm_script_sandbox_unresolved_skipped",
                                    alarm_id=alarm["id"],
                                    project_id=project_id_here,
                                )

                        if not decision.confined or project_root:
                            from hiveweave.services.acl_sandbox.service import (
                                spawn_confined,
                            )
                            from hiveweave.util.win_subprocess import list2cmdline

                            async def _confined(ctx):
                                return await spawn_confined(
                                    command=list2cmdline(cmd_parts),
                                    timeout_s=120,
                                    **ctx.confined_kwargs(),
                                )

                            async def _native():
                                from hiveweave.util.win_subprocess import (
                                    hidden_exec,
                                )

                                safe_env = filtered_environ()
                                proc = await hidden_exec(
                                    *cmd_parts,
                                    stdout=asyncio.subprocess.PIPE,
                                    stderr=asyncio.subprocess.PIPE,
                                    env=safe_env,
                                )
                                out_b, err_b = await asyncio.wait_for(
                                    proc.communicate(), timeout=120
                                )
                                return out_b, err_b, proc.returncode

                            routed = await spawn_agent_command(
                                entry="alarm",
                                agent_id=agent_here,
                                workspace_path=project_root or "",
                                workdir=project_root or "",
                                project_id=project_id_here,
                                project_root=project_root,
                                decision=decision,
                                confined=_confined,
                                native=_native,
                            )
                            sres = routed.result
                            if routed.native:
                                _stdout, stderr, rc = sres
                            else:
                                _stdout = (sres.get("stdout") or "").encode()
                                stderr = (sres.get("stderr") or "").encode()
                                rc = sres.get("exit_code")
                        if rc not in (0, None):
                            log.warning(
                                "alarm_script_failed",
                                alarm_id=alarm["id"],
                                rc=rc,
                                stderr=stderr.decode(errors="replace")[:200],
                            )
            except Exception as e:
                log.error("alarm_script_error", alarm_id=alarm["id"], error=str(e))

        # 2. Send inbox notification — JSON format, sender identifies the creator
        to_agent = alarm.get("to_agent_id")
        if to_agent:
            from hiveweave.services.inbox import InboxService
            from hiveweave.agents.trigger import _agent_name as _alarm_agent_name
            import json
            from_id = alarm.get("from_agent_id") or ""
            repeat = alarm.get("repeat_interval_seconds", 0) or 0
            # Resolve creator name: self-alarm → "你自己的闹钟", other → "XXX 的闹钟"
            if from_id == to_agent:
                sender = "你自己的闹钟"
            elif from_id:
                creator_name = await _alarm_agent_name(from_id)
                sender = f"{creator_name}的闹钟"
            else:
                sender = "闹钟"
            entry = {"from": sender, "content": alarm.get("purpose", "")}
            if repeat > 0:
                entry["content"] = f"[每{repeat}游戏秒] {entry['content']}"
            msg = json.dumps(entry, ensure_ascii=False)
            await InboxService().send_message(
                from_agent_id=from_id or to_agent, to_agent_id=to_agent, message=msg,
                message_type="alarm", priority="normal")

        # 3. Update DB
        now_ms = int(time.time() * 1000)
        repeat = alarm.get("repeat_interval_seconds", 0) or 0
        if repeat > 0:
            # Recurring: advance fire_at, increment run_count
            new_fire_at = alarm["fire_at_game_seconds"] + repeat
            await _execute(_alarm_project.get(alarm["id"], ""),
                "UPDATE scheduled_alarms SET fired_at = ?, last_fired_at = ?, "
                "fire_at_game_seconds = ?, run_count = run_count + 1 "
                "WHERE id = ?",
                [now_ms, now_ms, new_fire_at, alarm["id"]])
            alarm["fire_at_game_seconds"] = new_fire_at
            alarm["run_count"] = (alarm.get("run_count", 0) or 0) + 1
            alarm["fired"] = False  # re-arm
            log.info("alarm_recurring_fired", alarm_id=alarm["id"],
                     next_fire=new_fire_at, run_count=alarm["run_count"])
            return alarm
        else:
            # One-shot: mark fired
            await _execute(_alarm_project.get(alarm["id"], ""),
                "UPDATE scheduled_alarms SET fired = 1, fired_at = ?, status = 'fired' "
                "WHERE id = ?", [now_ms, alarm["id"]])
            log.info("alarm_fired", alarm_id=alarm["id"], purpose=alarm.get("purpose"))
            return None

    async def _check_stalled(self, project_id: str) -> None:
        """Stall / unreplied inbox watchdog — disabled.

        Reply obligations are enforced at turn exit via structured
        ``expect_report`` / ``ask`` + recipient ID check. Task advance uses
        the ``agent.turn.after`` hook. Periodic stall nudges were removed.
        Peer-review deadlock break and silent-agent watch remain elsewhere.
        """
        return

    async def _nudge_awaiting_replies(
        self,
        project_id: str,
        now_ms: int,
        name_map: dict[str, str],
    ) -> None:
        """Awaiting-reply sender nudge — disabled (see ``_check_stalled``)."""
        return

    async def _check_dead_agents(self, project_id: str) -> None:
        """未激活 agent reconciliation（审计 C1 收紧后）。

        检测 activated_at IS NULL 且超龄的 active agent：
        - **有活实例**：只补写 activated_at（不 wake）——避免 resume_suppressed /
          存量 NULL 列导致每 2 分钟全员唤醒风暴
        - **无活实例**：限流重试 start_agent；失败满 DEAD_AGENT_MAX_RETRIES 升级

        启动时一次性 backfill：``activated_at = last_active_at``（仅对曾经活跃
        过的存量 agent），避免部署瞬间把全组织当成 dead。
        """
        from hiveweave.services.system_state import system_state
        if system_state.paused():
            return

        now_ms = int(time.time() * 1000)
        state = _states.get(project_id)
        if not state:
            return

        # One-shot backfill: agents that already produced activity are not "dead"
        if not state.get("activated_at_backfilled"):
            try:
                await _execute(
                    project_id,
                    "UPDATE agents SET activated_at = last_active_at "
                    "WHERE activated_at IS NULL AND last_active_at IS NOT NULL",
                    [],
                )
                state["activated_at_backfilled"] = True
            except Exception:
                # Column missing — skip dead-agent checks entirely this tick
                return

        try:
            rows = await _query(
                project_id,
                "SELECT id, name, role, parent_id, short_id, created_at "
                "FROM agents WHERE status = 'active' "
                "AND activated_at IS NULL "
                "AND created_at IS NOT NULL "
                "AND (? - created_at) >= ?",
                [now_ms, DEAD_AGENT_THRESHOLD_MS],
            )
        except Exception:
            return

        if not rows:
            return

        from hiveweave.agents.supervisor import agent_manager
        from hiveweave.services.org import OrgService
        from hiveweave.services.inbox import InboxService

        retry_counts: dict[str, int] = state.setdefault(
            "dead_agent_retries", {}
        )
        wake_cooldowns: dict[str, int] = state.setdefault(
            "dead_agent_wake_cooldowns", {}
        )
        org = OrgService()
        inbox = InboxService()

        for row in rows:
            # aiosqlite.Row has no .get() — coerce to dict once
            row = dict(row)
            aid = row["id"]
            name = row.get("name") or aid[:12]
            parent_id = row.get("parent_id")

            # Live instance: stamp activated_at, never wake-storm
            inst = agent_manager.get_agent(aid)
            if inst is not None:
                try:
                    await org.touch_last_active(aid)
                    log.info(
                        "dead_agent_stamped_live",
                        agent_id=aid, name=name, project_id=project_id,
                    )
                except Exception as e:
                    log.warning(
                        "dead_agent_stamp_failed",
                        agent_id=aid, error=str(e),
                    )
                retry_counts.pop(aid, None)
                continue

            # Per-agent cooldown for restart attempts
            last_try = wake_cooldowns.get(aid) or 0
            if now_ms - last_try < DEAD_AGENT_WAKE_COOLDOWN_MS:
                continue

            retries = retry_counts.get(aid, 0)
            if retries >= DEAD_AGENT_MAX_RETRIES:
                escalate_to = parent_id
                if not escalate_to:
                    ceo = await _query(
                        project_id,
                        "SELECT id FROM agents WHERE role = 'ceo' "
                        "AND status = 'active' LIMIT 1",
                        [],
                    )
                    escalate_to = ceo[0]["id"] if ceo else None

                if escalate_to:
                    log.warning(
                        "dead_agent_escalated_ui_only",
                        agent_id=aid, name=name,
                        escalated_to=escalate_to, retries=retries,
                    )
                # Hold escalated agents: don't reset to infinite retry loops
                wake_cooldowns[aid] = now_ms
                continue

            wake_cooldowns[aid] = now_ms
            try:
                agent_data = await org.get_agent(aid)
                if not agent_data:
                    continue

                from hiveweave.realtime.event_bus import create_agent_callbacks
                on_status, on_stream = create_agent_callbacks(aid, project_id)
                await agent_manager.start_agent(
                    aid, project_id, agent_data,
                    on_status_change=on_status,
                    on_stream_event=on_stream,
                )
                retry_counts[aid] = retries + 1

                await inbox.send_message(
                    from_agent_id="system",
                    to_agent_id=aid,
                    message=(
                        "[ACTIVATION] You are now active. "
                        "Review your tasks via get_tasks and begin work."
                    ),
                    message_type="task",
                    wake=True,
                )
                log.info(
                    "dead_agent_restart_attempted",
                    agent_id=aid, name=name,
                    retry=retry_counts[aid], project_id=project_id,
                )
            except Exception as e:
                retry_counts[aid] = retries + 1
                log.warning(
                    "dead_agent_restart_failed",
                    agent_id=aid, name=name,
                    retry=retry_counts[aid], error=str(e),
                )

    async def _project_has_advancable_state(self, project_id: str) -> bool:
        """I10「无事可做」档判据（纯状态）：项目内存在可推进状态。

        = 存在非终态任务（TERMINAL_STATUSES，ADR-001 R1 唯一终态常量）
          或存在未满足等待（agent_waits.cleared_at IS NULL；含少量已被
          TTL 超时但 clear_expired 未扫到的行）
          或存在未读 expect_report ask（批 9 审计 P2-2 口径对齐：ask 债
          与 compute_sole_advancer/has_open_work 同为义务 —— 缺它会让
          ask-only 组织的兜底从 10min 短档退化为 30min 长档；项目级近似
          判据=「未读 ask 存在」，偏「有事」一侧，方向 fail-safe：宁可早醒）。
          —— 偏「有事」一侧，走有人待办短档。
        查询异常按 True（有事可做 ⇒ 短档）—— 看门狗本就是兜底唤醒源，
        本判据只允许「更晚醒」，不允许读失败变成新的静默面。
        """
        from hiveweave.services.tasks.constants import TERMINAL_STATUSES

        try:
            # P1-5：ask 债只对 agent 记账 ⇒ 排除集合单源自
            # inbox.non_human_sender_sql（wake_policy 权威人类别名集），
            # 不再写字面量 NOT IN ('user','system')。
            from hiveweave.services.inbox import non_human_sender_sql

            _not_frag, _not_params = non_human_sender_sql()
            neg = ",".join("?" for _ in TERMINAL_STATUSES)
            rows = await _query(
                project_id,
                "SELECT "
                "(SELECT COUNT(*) FROM tasks WHERE is_archived = 0 "
                f" AND status NOT IN ({neg})) AS open_tasks, "
                "(SELECT COUNT(*) FROM agent_waits WHERE cleared_at IS NULL) "
                "AS open_waits, "
                "(SELECT COUNT(*) FROM inbox WHERE expect_report = 1 "
                f" AND read = 0 AND {_not_frag}) "
                "AS open_asks",
                [*list(TERMINAL_STATUSES), *_not_params],
            )
        except Exception as e:
            log.debug("advancable_state_check_failed",
                      project_id=project_id, error=str(e))
            return True
        r = rows[0] if rows else {}
        keys = r.keys() if hasattr(r, "keys") else {}
        open_tasks = int(r["open_tasks"] or 0) if "open_tasks" in keys else 0
        open_waits = int(r["open_waits"] or 0) if "open_waits" in keys else 0
        open_asks = int(r["open_asks"] or 0) if "open_asks" in keys else 0
        return open_tasks > 0 or open_waits > 0 or open_asks > 0

    async def _check_silent_agents(self, project_id: str) -> None:
        """Watchdog: agent 沉默观测 — 检测"无任何产出"的失联 agent（每 2 分钟）。

        与 _check_stalled（消息轴）/ task stall（任务轴）互补：覆盖"接活后
        当场死亡、名下无任何待回复消息"的盲区（潮汐事故）。

        判定：active agent 最后产出（chat_messages 的 assistant 消息或
        work_logs，取较新者；均无则以 agents.created_at 为基线）距今超
        SILENCE_THRESHOLD_MS。

        动作：① trigger_subordinate 唤醒（STALL_COOLDOWN_MS 冷却，不每次扫都触发）
              ② 经 event_bus 广播 agent_health error 红框（同构 agent.py
                _broadcast_agent_health 的事件结构，前端组织树节点变红）
              ③ 失联持续超 SILENCE_NOTIFY_MS：只打日志 + 红框（原有，不 inbox）；
                **P0-4 ②：wake_count ≥ 阈值且仍重复同签名失败终止时，
                额外 inbox 上级 + 穿透唤醒上级**（SILENCE_NOTIFY_MS 只打
                日志不 inbox 的缺口，据此升级上级）
        恢复：重新产出后广播 agent_health ok 解除红框。

        豁免（复用既有判断）：processing 中（P0-3：streaming 僵尸除外——
        PROCESSING 但流式超时无事件者不豁免，纳入沉默检测）/ waiting_*、
        blocked disposition 且有未过期 wait contract（**可被义务穿透**：
        有 ledger 义务或未解除回复契约者不豁免——kind=task wait 不被
        下属 submit 清除，穿透保证 creator 欠审必醒）/ 项目 is_started=0 /
        系统 paused / **无义务的合法 idle**（TEST21 M7：无 actionable
        obligations、无未解除 ask 契约、无 wait、或 idle_acknowledged）。
        **P0-4 ①：合法 idle 加组织上下文——直属下级近期深陷（同签名
        error 终止 ≥ 阈值）时不再豁免，走唤醒/红框**。
        """
        state = _states.get(project_id)
        if not state:
            return

        # 豁免 1: 项目未"上班" — 与 _check_stalled Case 4 同一判断
        proj = await meta_db.query_one(
            "SELECT is_started FROM projects WHERE id = ?", [project_id]
        )
        if not proj or not dict(proj).get("is_started"):
            return

        # 豁免 2: 系统全局暂停
        from hiveweave.services.system_state import system_state
        if system_state.paused():
            return

        # P2-1: 交付完成（delivery_state == 'complete'）立即短路 —— 必须在查
        # 陈年 inbound_ask / reply_contract_id / 义务之前退出，彻底消除交付后
        # 看门狗误报与后台 DB 轮询。若交付前有遗留红框则一并清零。
        from hiveweave.services.tasks.obligations import _project_delivered

        delivered = await _project_delivered(project_id)
        if delivered:
            delivered_now_ms = int(time.time() * 1000)
            delivered_trackers: dict = state.get("silence_trackers") or {}
            flagged_ids = [
                aid for aid, tr in delivered_trackers.items()
                if isinstance(tr, dict) and tr.get("flagged")
            ]
            if flagged_ids:
                from hiveweave.realtime.event_bus import status_event_bus

                for aid in flagged_ids:
                    delivered_trackers[aid]["flagged"] = False
                    try:
                        await status_event_bus.publish_stream_event(aid, {
                            "type": "agent_health",
                            "agentId": aid,
                            "projectId": project_id,
                            "health": "ok",
                            "message": "",
                            "at": delivered_now_ms,
                        })
                    except Exception as exc:
                        log.debug(
                            "silence_delivered_clear_health_failed",
                            project_id=project_id,
                            agent_id=aid,
                            error=str(exc),
                        )
            log.debug(
                "silence_watchdog_skipped_delivered",
                project_id=project_id,
            )
            return

        now_ms = int(time.time() * 1000)

        agents_raw = await _query(project_id,
            "SELECT id, name, parent_id, created_at, last_active_at FROM agents "
            "WHERE status = 'active'", [])
        if not agents_raw:
            return
        # aiosqlite.Row has no .get() — coerce once for the rest of this pass
        agents = [dict(a) for a in agents_raw]

        # 豁免 3: processing 中的 agent（复用 supervisor 既有判断）
        from hiveweave.agents.supervisor import agent_manager
        processing_ids = {
            aid for aid, pid in agent_manager.list_processing()
            if pid == project_id
        }

        # 豁免 4: waiting_*/blocked disposition + 未过期 wait contract。
        # wait contract 是 commit_turn 落盘的合法等待凭证（P0 Hard Gates）；
        # 无活实例（进程重启/agent 已死）时以落盘 contract 为准——死亡 agent
        # 死于 turn 中途、没有 contract，不会被误豁免。
        from hiveweave.services.wait_contract import wait_contract_service
        try:
            all_waits = await wait_contract_service.list_all_active(project_id)
        except Exception:
            all_waits = []
        live_waits: dict[str, list[dict]] = {}
        for w in all_waits:
            exp = w.get("expiresAt")
            if exp is None or int(exp) > now_ms:
                live_waits.setdefault(w.get("agentId") or "", []).append(w)

        # 最后活跃：优先 last_active_at，再 assistant/work_logs，再 created_at
        last_output: dict[str, int] = {}
        for a in agents:
            la = a.get("last_active_at")
            if la:
                last_output[a["id"]] = int(la)
        rows = await _query(project_id,
            "SELECT agent_id, MAX(created_at) AS last_ts FROM chat_messages "
            "WHERE role = 'assistant' GROUP BY agent_id", [])
        for r in rows:
            if r["last_ts"]:
                aid = r["agent_id"]
                last_output[aid] = max(last_output.get(aid, 0), int(r["last_ts"]))
        # TEST6 evening P2-5: tool_calls-only turns also count as output
        # (long browse sessions may leave empty assistant text).
        try:
            rows = await _query(
                project_id,
                "SELECT agent_id, MAX(created_at) AS last_ts FROM chat_messages "
                "WHERE role = 'assistant' "
                "AND tool_calls IS NOT NULL AND TRIM(tool_calls) NOT IN ('', '[]', 'null') "
                "GROUP BY agent_id",
                [],
            )
            for r in rows:
                if r["last_ts"]:
                    aid = r["agent_id"]
                    last_output[aid] = max(
                        last_output.get(aid, 0), int(r["last_ts"])
                    )
        except Exception:
            pass
        rows = await _query(project_id,
            "SELECT agent_id, MAX(created_at) AS last_ts FROM work_logs "
            "GROUP BY agent_id", [])
        for r in rows:
            if r["last_ts"]:
                aid = r["agent_id"]
                last_output[aid] = max(last_output.get(aid, 0), int(r["last_ts"]))

        # {agent_id: {"flagged","wake_ts","notify_ts","notify_count","idle_acknowledged"}}
        trackers: dict = state.setdefault("silence_trackers", {})

        from hiveweave.realtime.event_bus import status_event_bus
        from hiveweave.services.task import TaskService

        task_svc = TaskService()

        # wait 豁免穿透探针缓存（有 live wait 且有债的 agent 落入检测时，
        # 复用探针结果避免下方重复查 obligations）
        duty_probes: dict[str, dict] = {}

        # I10 批9：阈值分档 —— 每 pass 算一次「组织是否存在可推进状态」
        # （纯状态：非终态任务 / 未满足 agent_waits，两个 COUNT）。
        # 有人待办 ⇒ SILENCE_THRESHOLD_MS 档；全员无待办 ⇒
        # SILENCE_NOTHING_TODO_MS 长档（无事可做时不再按 10min 节奏
        # 空转唤醒）。P0-1 项目根仲裁形态（root_arbitration）在 agent
        # 循环内并入短档，不受长档拖慢。
        org_has_work = await self._project_has_advancable_state(project_id)

        for a in agents:
            aid = a["id"]
            if aid in processing_ids:
                # P0-3: streaming 僵尸（PROCESSING 但流式超时无事件）不豁免，
                # 落入沉默检测（唤醒 + 红框 + 失联升级）；健康流式仍豁免。
                inst = agent_manager.get_agent(aid)
                stuck_ms = (
                    _streaming_stuck_ms(inst, now_ms)
                    if inst is not None
                    else None
                )
                if stuck_ms is None:
                    continue
                log.warning(
                    "silence_watchdog_streaming_zombie",
                    project_id=project_id, agent_id=aid,
                    name=a["name"], stuck_minutes=stuck_ms // 60000,
                )
            waits = live_waits.get(aid) or []
            # ADR-001 §2：complete 项目根经项目级"无人推进"判定放行后，
            # 必须穿透下方"无个人义务→idle"闸门（否则 P0-1 唤醒在闸门
            # 二次蒸发——CEO 非义务人，个人清单恒空）。
            root_arbitration = False
            if waits:
                inst = agent_manager.get_agent(aid)
                disp = getattr(inst, "disposition", None) if inst else None
                if disp is None or disp in _WAITING_DISPOSITIONS:
                    # BUG(resubmit 唤醒丢失): kind=task wait 不被下属 submit 清除
                    # （event_matches_waits 只认 message/ask_reply/command 事件）。
                    # creator 挂 waiting 后下属 resubmit → wait 豁免 + inbox 全读
                    # → 永久沉默到 TTL。穿透：有未履约义务（ledger 义务 / 未解除
                    # 回复契约）者不豁免，落入沉默检测兜底唤醒（欠债必醒，还债即清）。
                    probe = await self._open_duty_probe(
                        project_id, aid, task_svc)
                    # P0-4① 补全：wait 派深陷也不豁免 —— 中层虽挂 kind=task
                    # wait（无个人义务），但其直属下级已同签名深陷（≥6 次）时
                    # 仍应被唤醒介入（否则"唯一能救它的人合法睡着"在 wait
                    # 场景重演：下级反复撞墙，上级等 wait TTL）。
                    if not probe["has_duty"] and not await self._has_distressed_subordinate(
                        project_id, agents, aid, now_ms
                    ):
                        # 还债后恢复豁免——若此前穿透举过红框，广播 ok
                        # 解除（kind=task wait 不被审阅动作清除，红框不能
                        # 挂到 TTL）
                        prev = trackers.get(aid) or {}
                        if prev.get("flagged"):
                            prev["flagged"] = False
                            trackers[aid] = prev
                            try:
                                await status_event_bus.publish_stream_event(aid, {
                                    "type": "agent_health",
                                    "agentId": aid,
                                    "projectId": project_id,
                                    "health": "ok",
                                    "message": "",
                                    "at": now_ms,
                                })
                            except Exception:
                                pass
                            log.info("silence_recovered",
                                     project_id=project_id, agent_id=aid)
                        continue
                    duty_probes[aid] = probe
            else:
                # No active wait contracts — check open work before skipping complete
                inst = agent_manager.get_agent(aid)
                disp = getattr(inst, "disposition", None) if inst else None
                if disp == "complete":
                    # ADR-001 §2：complete 豁免只信 has_open_work（闭式单一
                    # 判定源）；项目根（无 parent）组合项目级"无人推进"判定
                    # （P0-1 保护：submitted/verifying/待命叶子 → 醒 CEO 仲裁）。
                    # 查询失败不静默豁免（fail-closed）——落入沉默检测。
                    try:
                        busy = await task_svc.has_open_work(project_id, aid)
                        if not busy and not a.get("parent_id"):
                            busy = await self.project_has_unresolved_work(
                                project_id)
                            if busy:
                                root_arbitration = True
                    except Exception as e:
                        log.warning("complete_open_work_check_failed",
                                    project_id=project_id, agent_id=aid,
                                    error=str(e))
                        busy = True
                    if not busy:
                        continue   # 无开放工作 → 合法 idle 豁免

            tracker = trackers.get(aid) or {
                "flagged": False,
                "wake_ts": 0,
                "notify_ts": 0,
                "notify_count": 0,
                "idle_acknowledged": False,
                # P0-4: 沉默唤醒累计次数 / 是否已 inbox 上级（≥阈值且仍重复失败时）
                "wake_count": 0,
                "superior_informed": False,
            }

            # TEST21 M7: legal idle — no duty → never red-box / escalate
            if tracker.get("idle_acknowledged"):
                trackers[aid] = tracker
                continue
            try:
                if aid in duty_probes:
                    obligations = duty_probes[aid]["obligations"]
                else:
                    # ADR-001 §2：沉默检测的义务口径统一为闭式单一判定源
                    # get_open_work_obligations（原 get_actionable_obligations
                    # 白名单漏 blocked/未来状态——complete 项目根走项目级
                    # 判定放行后，会在下方"无义务→idle"闸门被白名单空清单
                    # 再次吞掉；blocked-only assignee 同理永远沉默）。
                    obligations = (
                        await task_svc.get_open_work_obligations(
                            project_id, aid)
                    )
            except Exception:
                obligations = []
            # 契约口径（TEST14 P1a 同源）：ask 未解除 = reply_contract_id 无
            # 对应 reply_to。read=1 但未回复（ghost ask）同样算欠债——
            # read ≠ replied，读遍不回不能清义务。
            inbound_ask = False
            if aid in duty_probes:
                inbound_ask = bool(duty_probes[aid]["ask_senders"])
            else:
                try:
                    from hiveweave.services.inbox import InboxService

                    inbound_ask = bool(
                        await InboxService().get_outstanding_ask_senders(aid)
                    )
                except Exception:
                    inbound_ask = False
            if not obligations and not inbound_ask and not waits \
                    and not root_arbitration:
                # TEST_DSH_77：三空 ≠ 无活 —— obligations/ask/wait 全空时，
                # 中层休眠形态（coordinator 且 CEO 直属 + active executor
                # 下属全员零被派任务 + 自己零未结任务 + 无 active run）只在
                # 闭式 has_open_work 可见；不复核会在「合法 idle」闸门二次
                # 蒸发（延续唤醒链少接一层，中层睡死）。fail-closed（异常按
                # 有活）与上方 complete 分支同向。
                # ⚠ P0-1 复审修正：**不要**在这里按 delivered 短路
                # has_open_work —— 那会抹掉它内部「ask 查询异常 ⇒ True」
                # 的 fail-closed，交付项目 + inbox 抖动 + 真实未回 ask
                # 会因此漏醒（与 obligations.py「宁可多醒」相反）。
                # 交付态的压制点在 has_open_work 的条件 6。
                try:
                    busy_recheck = await task_svc.has_open_work(
                        project_id, aid)
                except Exception as e:
                    log.warning("silence_idle_recheck_failed",
                                project_id=project_id, agent_id=aid,
                                error=str(e))
                    busy_recheck = True
                if busy_recheck:
                    # 此处命中必为休眠形态（obligations/ask 已空、wait 已
                    # 排除）：投递带处方的唤醒 notice —— 幂等键去重，同一批
                    # 下属 + 零派任务状态只投一次，dispatch 后形态自然失效。
                    # 失败不阻断下方唤醒主链（还有 force 唤醒 + digest
                    # 处方块兜底）。
                    try:
                        from hiveweave.agents.trigger import (
                            maybe_notify_dormant_lead,
                        )

                        await maybe_notify_dormant_lead(project_id, aid)
                    except Exception as e:
                        log.debug("dormant_lead_notice_failed",
                                  project_id=project_id, agent_id=aid,
                                  error=str(e))
                elif delivered or not await self._has_distressed_subordinate(
                        project_id, agents, aid, now_ms):
                    # P0-4 ①组织上下文：直属下级近期深陷（同签名 error 终止 ≥
                    # 阈值）时不判合法空闲 —— 中层「名下无开放工作」但其下级反复
                    # 失败时仍应被唤醒介入，否则看门狗叫错人（下级深陷却不升级）。
                    if tracker["flagged"]:
                        tracker["flagged"] = False
                        try:
                            await status_event_bus.publish_stream_event(aid, {
                                "type": "agent_health",
                                "agentId": aid,
                                "projectId": project_id,
                                "health": "ok",
                                "message": "",
                                "at": now_ms,
                            })
                        except Exception:
                            pass
                        log.info("silence_recovered",
                                 project_id=project_id, agent_id=aid)
                    # 真正空闲：清空深陷计数，维持豁免
                    tracker["wake_count"] = 0
                    tracker["superior_informed"] = False
                    trackers[aid] = tracker
                    continue

            baseline = last_output.get(aid) or int(a["created_at"] or now_ms)
            silent_ms = now_ms - baseline

            # I10 批9：分档阈值 —— 有人待办（组织有可推进状态，或本
            # agent 走 P0-1 项目根仲裁）⇒ 有人待办档；全员无待办 ⇒
            # 「无事可做」长档。
            if org_has_work or root_arbitration:
                silence_threshold_ms = SILENCE_THRESHOLD_MS
                threshold_kind = "has_pending_work"
            else:
                silence_threshold_ms = max(
                    SILENCE_NOTHING_TODO_MS, SILENCE_THRESHOLD_MS
                )
                threshold_kind = "nothing_todo"

            if silent_ms < silence_threshold_ms:
                # 有产出 → 若此前举过红框则广播 ok 解除
                if tracker["flagged"]:
                    tracker["flagged"] = False
                    try:
                        await status_event_bus.publish_stream_event(aid, {
                            "type": "agent_health",
                            "agentId": aid,
                            "projectId": project_id,
                            "health": "ok",
                            "message": "",
                            "at": now_ms,
                        })
                    except Exception as e:
                        log.warning("silence_health_broadcast_failed",
                                    agent_id=aid, error=str(e))
                    log.info("silence_recovered",
                             project_id=project_id, agent_id=aid)
                # 恢复产出：深陷计数清零（新活动 = 未卡死）
                tracker["wake_count"] = 0
                tracker["superior_informed"] = False
                trackers[aid] = tracker
                continue

            minutes = int(silent_ms / 60000)

            # ① 唤醒 + ② 红框（冷却内不重复，对齐 stall 看门狗的冷却语义）
            if now_ms - tracker["wake_ts"] >= STALL_COOLDOWN_MS:
                tracker["wake_ts"] = now_ms
                tracker["flagged"] = True
                tracker["wake_count"] = (
                    int(tracker.get("wake_count") or 0) + 1
                )
                log.warning("silence_watchdog_trigger",
                            project_id=project_id, agent_id=aid,
                            name=a["name"], silent_minutes=minutes,
                            threshold_ms=silence_threshold_ms,
                            threshold_kind=threshold_kind)
                try:
                    await status_event_bus.publish_stream_event(aid, {
                        "type": "agent_health",
                        "agentId": aid,
                        "projectId": project_id,
                        "health": "error",
                        "message": (
                            f"[SILENCE WATCHDOG] 已 {minutes} 分钟无产出，疑似失联"
                        )[:200],
                        "at": now_ms,
                    })
                except Exception as e:
                    log.warning("silence_health_broadcast_failed",
                                agent_id=aid, error=str(e))
                try:
                    # penetrate=True：沉默穿透唤醒不发 inbox 消息，必须
                    # 穿透 coordinator 未读守卫，否则 inbox 全读时唤醒
                    # 静默失效（CEO resubmit 事故的根因之一）。
                    # 756/822/859 的调用点先发了 urgent inbox（未读守卫
                    # 自然通过），不需要穿透。
                    # ADR-001 R2a：force=True——走到这里的 agent 都已通过
                    # 上方豁免检查（有义务/ask，或 complete+has_open_work/
                    # 项目根未收口），必须真唤醒；否则 complete+项目级
                    # 信号（CEO 非 assignee，义务为空）会在 _watchdog_trigger
                    # 出口被再次吞掉，升级链路冻结。
                    await self._watchdog_trigger(
                        aid, penetrate=True, force=True)
                except Exception as e:
                    log.error("silence_wake_failed",
                              agent_id=aid, error=str(e))

            # P0-4 ②：wake_count ≥ 阈值 且 仍重复同签名失败 → inbox 上级
            #（SILENCE_NOTIFY_MS 只打日志不 inbox 的缺口）。6+ 次同类终止说明
            # 唤醒本人无效，须上级介入排查/重新派活。only-self 判定用 aid 自己
            # 的 error work_log 签名；已上报一次（superior_informed）即止，防刷。
            parent_id = a.get("parent_id")
            if (parent_id
                    and not tracker.get("superior_informed")
                    and int(tracker.get("wake_count") or 0)
                        >= DISTRESS_SAME_SIG_REPEAT):
                repeats = await self._agent_distress(project_id, aid, now_ms)
                if repeats >= DISTRESS_SAME_SIG_REPEAT:
                    tracker["superior_informed"] = True
                    trackers[aid] = tracker
                    await self._escalate_to_superior(
                        project_id, aid, parent_id,
                        name=a.get("name") or aid, minutes=minutes,
                        repeats=repeats,
                    )

            # ③ 失联持续超阈值：红框 + 日志。不 inbox 催上级。
            notify_count = int(tracker.get("notify_count") or 0)
            backoff_idx = min(notify_count, len(SILENCE_NOTIFY_BACKOFF_MS) - 1)
            notify_cooldown = SILENCE_NOTIFY_BACKOFF_MS[backoff_idx]
            if (silent_ms >= SILENCE_NOTIFY_MS
                    and now_ms - tracker["notify_ts"] >= notify_cooldown):
                tracker["notify_ts"] = now_ms
                tracker["notify_count"] = notify_count + 1
                log.warning(
                    "silence_escalated_ui_only",
                    project_id=project_id,
                    agent_id=aid,
                    parent_id=a.get("parent_id"),
                    silent_minutes=minutes,
                    notify_count=tracker["notify_count"],
                    cooldown_ms=notify_cooldown,
                )

            trackers[aid] = tracker

    async def _open_duty_probe(
        self, project_id: str, agent_id: str, task_svc: "TaskService"
    ) -> dict:
        """wait 豁免穿透探针：该 agent 是否有未履约义务。

        口径（F6 §11.4 订正，2026-09-18）：本探针消费**白名单**
        ``get_actionable_obligations`` —— 它是「醒后行动清单」语义
        （§11.7 分类②：probe 返回的 obligations 供唤醒后行动，不是
        收尾许可），**并非**与 turn-exit 履约门（闭式 has_open_work /
        can_idle）同源 —— 旧 docstring 称「口径同源」是失实的
        「声明同源但漂移」。跨函数数据流（probe["has_duty"] →
        _check_silent_agents）AST 守卫看不穿，靠本声明钉住语义。
        - ledger 义务（get_actionable_obligations：assignee/reviewer/creator，
          含 creator+submitted —— 下属 resubmit 后 creator 必须审）
        - 未解除回复契约（outstanding ask contracts，含 read=1 —— read≠replied）

        返回 ``{"has_duty", "obligations", "ask_senders"}``；
        fail-open：查询异常按有债处理（宁可多醒，不可漏醒）。
        """
        probe: dict = {
            "has_duty": False,
            "obligations": [],
            "ask_senders": set(),
        }
        try:
            probe["obligations"] = (
                await task_svc.get_actionable_obligations(
                    project_id, agent_id, promote=False)
                or []
            )
        except Exception as e:
            log.warning(
                "wait_penetration_obligations_failed",
                project_id=project_id, agent_id=agent_id, error=str(e),
            )
            probe["has_duty"] = True
            return probe
        if probe["obligations"]:
            probe["has_duty"] = True
            return probe
        try:
            from hiveweave.services.inbox import InboxService

            probe["ask_senders"] = (
                await InboxService().get_outstanding_ask_senders(agent_id)
                or set()
            )
        except Exception as e:
            log.warning(
                "wait_penetration_asks_failed",
                project_id=project_id, agent_id=agent_id, error=str(e),
            )
            probe["has_duty"] = True
            return probe
        probe["has_duty"] = bool(probe["ask_senders"])
        return probe

    async def _agent_distress(self, project_id: str, agent_id: str,
                              now_ms: int) -> int:
        """窗口内该 agent 同签名 error 终止的重复数（0 = 未深陷）。

        P0-4 ②：以 error work_log 的 ``summary`` 视为失败签名，同 summary
        记同一签名。查询异常 fail-open 按 0（不过度升级上级）。
        """
        try:
            rows = await _query(
                project_id,
                "SELECT summary, COUNT(*) AS c FROM work_logs "
                "WHERE agent_id = ? AND type = 'error' AND created_at > ? "
                "GROUP BY summary",
                [agent_id, now_ms - DISTRESS_LOOKBACK_MS],
            )
        except Exception:
            return 0
        best = 0
        for r in rows:
            c = int(r["c"] or 0)
            if c > best:
                best = c
        return best

    async def _has_distressed_subordinate(
        self, project_id: str, agents: list[dict], agent_id: str,
        now_ms: int,
    ) -> bool:
        """P0-4 ①组织上下文：直属下级是否近期深陷（同签名 error 终止 ≥ 阈值）。

        仅当该 agent 有 active 直属下级，且窗口内任一下级同签名失败 ≥
        DISTRESS_SAME_SIG_REPEAT 时返回 True（中层应被唤醒介入）。查询异常
        fail-open 按 False（不误唤醒正常空闲中层）。
        """
        children = [
            a["id"] for a in agents if (a.get("parent_id") or "") == agent_id
        ]
        if not children:
            return False
        ph = ",".join("?" for _ in children)
        try:
            rows = await _query(
                project_id,
                "SELECT agent_id, summary, COUNT(*) AS c FROM work_logs "
                "WHERE agent_id IN (" + ph + ") AND type = 'error' "
                "AND created_at > ? GROUP BY agent_id, summary",
                [*children, now_ms - DISTRESS_LOOKBACK_MS],
            )
        except Exception:
            return False
        for r in rows:
            if int(r["c"] or 0) >= DISTRESS_SAME_SIG_REPEAT:
                return True
        return False

    # ── T27: 复读型卡死断路器（completed 型空转的升级通道）─────────

    async def _detect_rumination_streak(
        self, project_id: str, agent_id: str, now_ms: int,
    ) -> dict | None:
        """最近 run 的「复读型卡死」判定（只读 agent_runs，不改写入）。

        判据（全部命中）：
        - 最新 run 在 RUMINATION_LOOKBACK_MS 窗口内（正在烧才断路）；
        - 自最新 run 起连续 ≥ RUMINATION_MIN_STREAK 个 run：
          ``status='completed'`` + ``actual_tool_calls=0`` +
          ``result_summary`` 非空、非平台尾注形状、与最新 run 摘要互似
          （``_summaries_similar``：同文本或重合 ≥ 阈值）。

        任一不满足即断 streak（有工具调用 / 摘要变化 / interrupted/error /
        running / 平台尾注摘要）。摘要互异 = 行为在变（写文档/试错），
        不是复读。查询异常 fail-open 返回 None（不误报）。

        返回 ``{"streak", "summary", "sig"}`` 或 None。
        """
        try:
            rows = await _query(
                project_id,
                "SELECT status, actual_tool_calls, result_summary, started_at "
                "FROM agent_runs WHERE agent_id = ? AND started_at > ? "
                "ORDER BY started_at DESC LIMIT ?",
                [agent_id, now_ms - RUMINATION_LOOKBACK_MS,
                 RUMINATION_SCAN_DEPTH],
            )
        except Exception as e:
            log.debug("rumination_probe_failed",
                      project_id=project_id, agent_id=agent_id, error=str(e))
            return None
        if not rows:
            return None
        base = _normalized_summary(rows[0]["result_summary"])
        if (str(rows[0]["status"] or "") != "completed"
                or int(rows[0]["actual_tool_calls"] or 0) != 0
                or not base
                or _is_platform_note_summary(base)):
            return None
        streak = 0
        for r in rows:
            if str(r["status"] or "") != "completed":
                break
            if int(r["actual_tool_calls"] or 0) != 0:
                break
            s = _normalized_summary(r["result_summary"])
            if (not s or _is_platform_note_summary(s)
                    or not _summaries_similar(base, s)):
                break
            streak += 1
        if streak < RUMINATION_MIN_STREAK:
            return None
        return {
            "streak": streak,
            "summary": base,
            "sig": hashlib.sha1(base.encode("utf-8")).hexdigest()[:12],
        }

    async def _check_rumination_agents(self, project_id: str) -> None:
        """T27: 复读型卡死断路器 — 每 STALL_CHECK 槽位扫一遍 active agent。

        病灶（S16 牧云 / D79 木棉）：连续多个 run 零工具调用、回执逐字节
        相同、status=completed、work_logs 全是 completion ⇒ 既有 distress
        判据（只认 work_logs.type='error' 同签名 ≥6 次）全盲，上级不知情，
        token 烧数小时。

        动作（幂等：同 streak 只投一轮，换行为后重置；挂 wait contract 的
        合法停泊不投 —— 停泊者没有新 run 在烧）：
        ① 给 agent 本体投强处方 notice（platform_notice + wake）；
        ② 同时投其组织上级一份知情 notice（含 agent 名 + 卡死摘要）。
        """
        proj = await meta_db.query_one(
            "SELECT is_started FROM projects WHERE id = ?", [project_id]
        )
        if not proj or not dict(proj).get("is_started"):
            return
        from hiveweave.services.system_state import system_state

        if system_state.paused():
            return

        state = _states.get(project_id)
        if state is None:
            return
        now_ms = int(time.time() * 1000)
        agents = await _query(
            project_id,
            "SELECT id, name, parent_id FROM agents WHERE status = 'active'",
            [],
        )
        if not agents:
            return

        # 合法停泊豁免：有未过期 wait contract 的 agent 不投（自纠停车的
        # 不该被断路器再拽起来；真正持续烧 run 的没有 wait）。
        from hiveweave.services.wait_contract import wait_contract_service

        live_wait_agents: set[str] = set()
        try:
            for w in await wait_contract_service.list_all_active(project_id):
                exp = w.get("expiresAt")
                if exp is None or int(exp) > now_ms:
                    aid = str(w.get("agentId") or "")
                    if aid:
                        live_wait_agents.add(aid)
        except Exception as e:
            log.debug("rumination_wait_probe_failed",
                      project_id=project_id, error=str(e))

        trackers: dict = state.setdefault("rumination_trackers", {})

        for row in agents:
            aid = row["id"]
            if not aid or aid in live_wait_agents:
                continue
            try:
                hit = await self._detect_rumination_streak(
                    project_id, aid, now_ms
                )
            except Exception as e:
                log.warning("rumination_probe_failed",
                            project_id=project_id, agent_id=aid, error=str(e))
                continue
            tracker = trackers.get(aid)
            if hit is None:
                # 形态消失（换行为 / 停跑 / 窗口滑出）→ 重置：streak 断裂
                # 代际 +1，同签名复发也能再投一轮（幂等键随代际换代）。
                if tracker is not None:
                    if tracker.get("notified"):
                        tracker["notified"] = False
                        tracker["gen"] = int(tracker.get("gen") or 0) + 1
                    else:
                        trackers.pop(aid, None)
                continue
            sig = hit["sig"]
            if tracker is None or tracker.get("sig") != sig:
                tracker = {
                    "sig": sig,
                    "notified": False,
                    "gen": int((tracker or {}).get("gen") or 0),
                }
            if tracker.get("notified"):
                continue  # 同 streak 已投过，不刷屏
            tracker["notified"] = True
            trackers[aid] = tracker
            await self._send_rumination_notices(
                project_id, aid, row["name"] or aid[:12], row["parent_id"],
                hit, int(tracker.get("gen") or 0),
            )

    async def _send_rumination_notices(
        self, project_id: str, agent_id: str, name: str,
        parent_id: Any, hit: dict, gen: int,
    ) -> None:
        """投递双 notice：本人强处方 + 上级知情。失败只记日志不抛。"""
        from hiveweave.services.inbox import InboxService

        streak = int(hit["streak"])
        summary = str(hit["summary"])[:120]
        sig = str(hit["sig"])
        log.warning(
            "rumination_breaker_hit",
            project_id=project_id, agent_id=agent_id, streak=streak,
            sig=sig, parent_id=parent_id,
        )
        inbox = InboxService()
        try:
            await inbox.send_message(
                from_agent_id="system",
                to_agent_id=agent_id,
                message=(
                    f"[复读卡断路器] 你已连续 {streak} 个回合零工具调用且"
                    "输出重复（各回合回执几乎逐字相同）——这条路径无效，"
                    "继续重复只会继续空转。立即换方法执行；若确有阻塞，"
                    "用 send_message 向你的上级说明具体阻塞点求助。"
                ),
                message_type="platform_notice",
                priority="urgent",
                wake=True,
                trusted_platform=True,
                idempotency_key=f"rumination:{agent_id}:{gen}:{sig}",
            )
        except Exception as e:
            log.warning("rumination_self_notice_failed",
                        agent_id=agent_id, error=str(e))
        if parent_id and parent_id != agent_id:
            try:
                await inbox.send_message(
                    from_agent_id="system",
                    to_agent_id=parent_id,
                    message=(
                        f"[复读卡断路器] 下级 {name} 已连续 {streak} 个回合"
                        f"零工具调用且回执逐字重复（摘要：{summary}），"
                        "疑似复读型卡死空转。请介入：与其沟通阻塞点、"
                        "调整任务或重新派活。"
                    )[:400],
                    message_type="platform_notice",
                    priority="urgent",
                    wake=True,
                    trusted_platform=True,
                    idempotency_key=f"rumination-esc:{agent_id}:{gen}:{sig}",
                )
            except Exception as e:
                log.warning("rumination_superior_notice_failed",
                            agent_id=agent_id, superior_id=parent_id,
                            error=str(e))

    async def _escalate_to_superior(self, project_id: str, agent_id: str,
                                    parent_id: str, name: str,
                                    minutes: int, repeats: int) -> None:
        """P0-4 ②：沉默看门狗唤醒本人无效（6+ 次同签名失败）→ inbox 提醒上级。

        用 InboxService system 消息 + force 穿透唤醒上级（对齐
        _check_stalled / wait-cycle 的上级升级模式）。单次触发（调用方以
        superior_informed 防刷），失败仅记日志。
        """
        try:
            from hiveweave.services.inbox import InboxService

            body = (
                f"[SILENCE WATCHDOG] 直属下级 {name} 已 {minutes} 分钟无产出，"
                f"同签名失败终止 ≥{repeats} 次且唤醒无效。请介入排查/重新派活。"
            )
            await InboxService().send_message(
                from_agent_id="system",
                to_agent_id=parent_id,
                message=body[:400],
                message_type="system",
                priority="urgent",
                wake=True,
            )
            await self._watchdog_trigger(parent_id, force=True)
            log.warning(
                "silence_escalated_to_superior",
                project_id=project_id,
                subordinate_id=agent_id,
                superior_id=parent_id,
                silent_minutes=minutes,
                same_sig_repeats=repeats,
            )
        except Exception as e:
            log.warning(
                "silence_superior_escalation_failed",
                subordinate_id=agent_id,
                superior_id=parent_id,
                error=str(e),
            )

    async def project_has_unresolved_work(self, project_id: str) -> bool:
        """ADR-001 §1：项目级"无人推进"判定（供 complete 项目根仲裁）。

        形态：submitted/reviewing 待审收口、verifying 待 VERIFY 收口、
        待命叶子（active executor/qa 零任务且超招聘冷却——等派活）。
        **显式不含**有活跃 assignee 推进的 claimed/running/rework/blocked
        子任务——那些由 owner 自己的 has_open_work 兜底，项目根不为
        "有人推的活"醒来（守 F1：派活中协调者不误醒）。

        R3 诚实标注：这是**枚举近似非闭式**——未来新增"无人推进"形态
        （如 escalated/on_hold）不会自动触发，漏项由 dwell 时钟
        （_nudge_stale_ledger，15min 粒度）兜底补位。已知近似误差：
        submitted 正被活跃 reviewer 审着仍会醒项目根，由
        STALL_COOLDOWN_MS 冷却压制。
        """
        # 1. 检查是否有 submitted 任务（待审查）
        rows = await _query(project_id,
            "SELECT COUNT(*) AS c FROM tasks WHERE is_archived=0 AND status='submitted'", [])
        if rows and int(rows[0]["c"] or 0) > 0:
            return True

        # 2. 检查是否有 verifying 任务（待 VERIFY 收口）
        rows = await _query(project_id,
            "SELECT COUNT(*) AS c FROM tasks WHERE is_archived=0 AND status='verifying'", [])
        if rows and int(rows[0]["c"] or 0) > 0:
            return True

        # 3. 检查是否有"待命叶子"（active 执行层但名下零任务）
        #    招聘后 10 分钟冷却期内不算（给 CEO 派活时间）。
        #    N2: 与 turn_exit.ceo_project_pending_obligations 同构 ——
        #    role 存的是中文职称（如 HR 是「人力资源」），SQL 字符串排除
        #    不可靠且会把零任务 coordinator 误计为叶子；统一拉候选行后
        #    Python 侧用 infer_role_family 过滤 executor/qa family。
        #    R2: LIMIT 10 → 50 —— 前 10 行全是 coordinator/HR 时待命叶子
        #    漏判（与 turn_exit 版对齐，无 ORDER BY，保持一致）。
        from hiveweave.services.policy import infer_role_family

        ten_min_ago = int(time.time() * 1000) - 10 * 60 * 1000
        rows = await _query(project_id, """
            SELECT a.id, a.role, a.permission_type FROM agents a
            WHERE a.status='active'
              AND a.created_at IS NOT NULL AND a.created_at < ?
              AND NOT EXISTS (
                  SELECT 1 FROM tasks t
                  WHERE t.assignee_id=a.id AND t.is_archived=0
              )
              AND NOT EXISTS (
                  SELECT 1 FROM tasks t
                  WHERE t.creator_id=a.id AND t.is_archived=0
              )
            LIMIT 50
        """, [ten_min_ago])
        for r in rows:
            if infer_role_family({
                "role": r["role"],
                "permission_type": r["permission_type"],
            }) in ("executor", "qa"):
                return True

        return False

    async def acknowledge_idle(
        self, project_id: str, agent_id: str, *, acknowledged: bool = True
    ) -> None:
        """Mark agent as known-idle so silence watchdog stops escalating (M7)."""
        state = _states.get(project_id)
        if not state:
            return
        trackers: dict = state.setdefault("silence_trackers", {})
        tracker = trackers.get(agent_id) or {
            "flagged": False,
            "wake_ts": 0,
            "notify_ts": 0,
            "notify_count": 0,
            "idle_acknowledged": False,
            "wake_count": 0,
            "superior_informed": False,
        }
        tracker["idle_acknowledged"] = bool(acknowledged)
        if acknowledged:
            tracker["flagged"] = False
        trackers[agent_id] = tracker

    @staticmethod
    def _format(game_seconds: int) -> str:
        day = game_seconds // GAME_SECONDS_PER_DAY
        rem = game_seconds % GAME_SECONDS_PER_DAY
        return f"Day {day} {rem // 3600:02d}:{(rem % 3600) // 60:02d}"


async def _auto_submit_stalled_running_task_if_merged(
    project_id: str,
    task: dict,
    by_id: dict[str, dict],
) -> bool:
    """running 滞留任务的分支已合入 main → 自动 submit（里程碑结转治愈）。

    只处理稳定命名分支 hw/<sid>/t-<taskid8>；分支不存在 / 未合入 /
    任务非 running → False（平台不再发 [TASK STALL]，仅记 clock tick）。
    失败仅记日志。
    """
    tid = str(task.get("id") or "")
    assignee = task.get("assignee_id")
    agent = by_id.get(str(assignee or "")) or {}
    short_id = (agent.get("short_id") or "").strip()
    if not tid or not short_id:
        return False
    try:
        workspace = await meta_db.get_project_workspace(project_id)
        if not workspace:
            return False
        from hiveweave.services.git_worktree import compute_branch_name
        from hiveweave.services.git_worktree.service_merge import (
            auto_submit_running_task_after_merge,
        )

        branch = compute_branch_name(short_id, tid)
        n, _titles = await auto_submit_running_task_after_merge(
            project_id,
            workspace,
            branch=branch,
            short_id=short_id,
            merged_by="system",
            merge_commit=None,
            already_on_main=False,
        )
        return n > 0
    except Exception as e:
        log.warning("task_stall_auto_submit_failed", task_id=tid, error=str(e))
        return False


# ── L3 事实总线 → 按事实唤醒订阅（2026-09-08，repair-plan-20260902 §L3）──
_FACT_WAKE_SUBSCRIBED = False
_FACT_WAKE_TASKS: set = set()  # P2-4：持住 fire-and-forget task 引用防 GC


def ensure_fact_wake_subscription() -> None:
    """订阅事实总线：kind=fact 的等待由事实发布事件唤醒（进程内一次性）。

    事实是参考上下文：唤醒信附核验时间戳与来源，等待方可复核；未匹配的
    等待继续等，TTL 兜底饿死保险不变。lifespan 启动时调用。
    """
    global _FACT_WAKE_SUBSCRIBED
    if _FACT_WAKE_SUBSCRIBED:
        return
    from hiveweave.services import fact_bus

    def _on_fact(fact: "fact_bus.Fact") -> None:
        if not getattr(fact, "project_id", None):
            return  # 平台级事实不参与项目内等待唤醒
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return  # 同步上下文发布：不投递，等待方 TTL 兜底
        task = loop.create_task(_wake_fact_waiters_for(fact))
        _FACT_WAKE_TASKS.add(task)
        task.add_done_callback(_FACT_WAKE_TASKS.discard)

    fact_bus.subscribe(_on_fact)
    _FACT_WAKE_SUBSCRIBED = True
    log.info("fact_wake_subscription_started")


async def _wake_fact_waiters_for(fact) -> None:
    from hiveweave.services.wait_contract import wake_fact_waiters

    payload = fact.payload if isinstance(fact.payload, dict) else {}
    try:
        woken = await wake_fact_waiters(
            fact.project_id,
            fact.kind,
            fact.subject,
            value=str(payload.get("value") or ""),
            verified_by=fact.source,
            verified_at=fact.verified_at,
        )
    except Exception as e:
        log.warning("fact_wake_failed", fact_kind=fact.kind, error=str(e))
        return
    if not woken:
        return
    from hiveweave.agents.supervisor import agent_manager
    from hiveweave.agents.trigger import (
        is_coordinator,
        trigger_coordinator,
        trigger_subordinate,
    )

    for aid in woken:
        inst = agent_manager.get_agent(aid)
        if inst is None:
            continue
        try:
            if is_coordinator(getattr(inst, "role", "")):
                await trigger_coordinator(aid)
            else:
                await trigger_subordinate(aid)
        except Exception as e:
            log.warning("fact_wake_trigger_failed", agent_id=aid, error=str(e))
