"""Inbox service — inter-agent message delivery with wake policy (P0).

- Progress/ACK: upsert + wake=0 (no LLM trigger)
- Command/ask/task_transition: wake=1
- Idempotency keys prevent duplicate progress spam
"""

from __future__ import annotations

import time
import uuid

import structlog

from hiveweave.db import project as project_db
from hiveweave.services.wake_policy import (
    make_idempotency_key,
    should_wake,
)

log = structlog.get_logger(__name__)

_migrated: set[tuple[str, int]] = set()


async def _execute_rowcount_by_agent(
    agent_id: str, sql: str, params: list | None = None
) -> int:
    """同纪律单语句写（agent 键控）+ 返回 rowcount。

    与 db/project.execute 同纪律：per-workspace 写锁 + 异常 rollback/re-raise。
    锁解析镜像 _get_write_lock（get_project_db_for_agent 填充映射；
    miss 时回退 agent 级锁，仅异常/测试路径）。
    """
    conn = await project_db.get_project_db_for_agent(agent_id)
    ws = project_db._agent_cache.get(agent_id) or f"agent:{agent_id}"
    lock = await project_db.get_workspace_write_lock(ws)
    async with lock:
        conn = await project_db.get_project_db_for_agent(agent_id)
        try:
            cursor = await conn.execute(sql, params or [])
            n = cursor.rowcount or 0
            await conn.commit()
            await cursor.close()
            return int(n)
        except Exception:
            try:
                await conn.rollback()
            except Exception:
                pass
            raise

# FYI-only outbox relay notifications — must NOT wake / keep watcher looping.
# Watcher + trigger_coordinator must use the same filter (TEST6 P1-1).
TASK_EVENT_MESSAGE_TYPE = "task_event"


def is_fyi_task_event(msg: dict | None) -> bool:
    """True when inbox row is a task_event FYI (not actionable wake work)."""
    if not msg:
        return False
    return (msg.get("message_type") or "").lower() == TASK_EVENT_MESSAGE_TYPE


def filter_actionable_pending(messages: list[dict] | None) -> list[dict]:
    """Drop task_event FYI rows so watcher/trigger share one pending口径."""
    return [m for m in (messages or []) if not is_fyi_task_event(m)]


# ── P1-5（2026-10-02）：人类标识**单一权威判据** ─────────────────────────
# 病根：散落各处的字面量集合口径互斥（misc_tools 的 INBOX_UNREAD_HUMAN 门
# 只排 'system'/'用户' ⇒ agent 消息（from=UUID）全被当"人工消息"，DSH_85
# 实测 21/21 任务全 closed 仍 delivery_state=blocked；outstanding-ask 家族
# 又只排 'user'/'system' ⇒ 漏排 '用户' 等别名）。权威源 =
# ``services/wake_policy``（``HUMAN_SENDER_IDS`` 别名集 +
# ``HUMAN_MESSAGE_TYPES`` 类型标记）；本组函数是**唯一**消费入口，
# 新调用点禁止再写发件人字面量集合。


def sender_is_human(
    from_agent_id: str | None, message_type: str | None = None
) -> bool:
    """inbox 行发件人是否人类 —— 行级判据唯一入口。

    单源 = ``wake_policy.is_human_inbox_identity``（from ∈
    ``HUMAN_SENDER_IDS``，或 ``message_type ∈ HUMAN_MESSAGE_TYPES``）。
    inbox 表没有 metadata 列——人类直发消息的真身形态是
    ``from_agent_id='用户'`` + ``message_type='user_message'``
    （api/chat.py busy 路径 / services/user_message.py 投递口），
    ``message_type`` 参数即承载"metadata 标记"位。
    """
    from hiveweave.services.wake_policy import is_human_inbox_identity

    return is_human_inbox_identity(
        from_agent_id=from_agent_id, message_type=message_type
    )


def _sql_ph(n: int) -> str:
    return ",".join("?" * n)


def human_sender_sql(table_prefix: str = "") -> tuple[str, list[str]]:
    """「发件人是人类」SQL 判据碎片（与 :func:`sender_is_human` 同源）。

    返回 ``(fragment, params)``：fragment =
    ``(<prefix>from_agent_id IN (…) OR <prefix>message_type IN (…))``，
    集合取自 wake_policy 权威常量。取反场景用 :func:`non_human_sender_sql`。
    """
    from hiveweave.services.wake_policy import (
        HUMAN_MESSAGE_TYPES,
        HUMAN_SENDER_IDS,
    )

    senders = sorted(HUMAN_SENDER_IDS)
    types = sorted(HUMAN_MESSAGE_TYPES)
    p = table_prefix
    frag = (
        f"({p}from_agent_id IN ({_sql_ph(len(senders))}) "
        f"OR {p}message_type IN ({_sql_ph(len(types))}))"
    )
    return frag, [*senders, *types]


def non_human_sender_sql(table_prefix: str = "") -> tuple[str, list[str]]:
    """「发件人是 agent（非人类非系统）」SQL 判据碎片（outstanding-ask 家族）。

    ask 债只对 agent 记账 ⇒ 排除人类（权威别名集，含旧字面量漏排的
    ``'用户'`` 等）与 ``system``。行为与旧字面量
    ``from_agent_id NOT IN ('user','system')`` 等价或更严（别名补齐）。
    """
    from hiveweave.services.wake_policy import HUMAN_SENDER_IDS

    senders = sorted({*HUMAN_SENDER_IDS, "system"})
    p = table_prefix
    frag = f"{p}from_agent_id NOT IN ({_sql_ph(len(senders))})"
    return frag, senders


def unwrap_user_message_envelope(raw: str | None, *, from_agent_id: str = "", message_type: str = "") -> str:
    """Unwrap busy-queue / BUG-036 body ``{"from":…,"content":…}`` to plain text.

    Trigger digests already serialize inbox rows as JSON lines with ``from`` +
    ``content``. If the body itself is that envelope (legacy phoenix busy path),
    leaving it intact produces double-encoded user text and looks like amnesia.

    Only unwraps human user_message / from=用户 rows — peer JSON stays intact.
    """
    text = raw if isinstance(raw, str) else ""
    mt = (message_type or "").lower()
    from_id = (from_agent_id or "").strip()
    if mt not in ("user_message", "user") and from_id not in ("用户", "user", "User"):
        return text
    s = text.strip()
    if not (s.startswith("{") and s.endswith("}")):
        return text
    try:
        import json

        obj = json.loads(s)
    except (json.JSONDecodeError, TypeError, ValueError):
        return text
    if not isinstance(obj, dict):
        return text
    inner = obj.get("content")
    if "from" not in obj or not isinstance(inner, str):
        return text
    return inner


def inbox_digest_content(msg: dict | None) -> str:
    """Content for trigger digests — unwrap user envelopes when present."""
    if not msg:
        return ""
    return unwrap_user_message_envelope(
        msg.get("message"),
        from_agent_id=str(msg.get("from_agent_id") or ""),
        message_type=str(msg.get("message_type") or ""),
    )


def _row_val(row: object, key: str, default=None):
    """Read a column from aiosqlite.Row / mapping (Row has no ``.get``)."""
    try:
        if hasattr(row, "keys") and key not in row.keys():  # type: ignore[operator]
            return default
        return row[key]  # type: ignore[index]
    except (KeyError, IndexError, TypeError):
        return default


# Give-up ACK / deactivate-park must NOT swallow these — review & escalation
# obligations live in the inbox wake path (BUGFIX: TEST7 429→ACK killed reviews).
ACK_SPARE_MESSAGE_TYPES: frozenset[str] = frozenset(
    {"escalation", "ask", "offturn_completion"}
)
ACK_SPARE_PREFIXES: tuple[str, ...] = (
    "[TASK SUBMITTED]",
    "[ESCALATION]",
    "[REWORK REQUESTED]",
    "[LEDGER REVIEW]",
    "[MERGE PENDING]",
    "[MERGE PROXY]",
    "[PEER_REVIEW_DEADLOCK]",
    "[POST-MERGE VERIFY]",
    "[SHIP READY]",
    "[SUBAGENT DONE]",
    "[SUBAGENT DONE_TRUNCATED]",
    "[SUBAGENT FAILED]",
    "[BASH DONE]",
    "[BASH FAILED]",
    "[VERIFIER PASS]",
    "[VERIFIER FAIL]",
    "[VERIFIER ESCALATED]",
    "[VERIFIER BOUNCE]",
    "[VERIFIER BOUNCE ",
)
"""Give-up ACK 不得吞掉这些（BUGFIX: TEST7 429→ACK killed reviews）。
⚠ `[SUBAGENT DONE_TRUNCATED]`（P0-1）与 `[SUBAGENT DONE]` **同列**：它读作
「干过但没收尾」，在「要不要被 ACK 吞掉」上与 DONE 同族。只把它写进文档
忘了这张表，会造出「回执被 give-up ACK 静默吞掉、父永不知道子代理被切断」
的新漏。"""
PARK_EXEMPT_MESSAGE_TYPES: frozenset[str] = frozenset({"escalation", "ask"})
# Review / escalation obligations stay wake=1 across 下班. Completion
# prefixes are ACK-spare (don't swallow on give-up) but MUST park —
# leftover [BASH DONE] would stampede on 上班.
PARK_EXEMPT_PREFIXES: tuple[str, ...] = (
    "[TASK SUBMITTED]",
    "[ESCALATION]",
    "[REWORK REQUESTED]",
    "[LEDGER REVIEW]",
    "[MERGE PENDING]",
    "[MERGE PROXY]",
    "[PEER_REVIEW_DEADLOCK]",
    "[POST-MERGE VERIFY]",
    "[SHIP READY]",
)


def should_spare_from_give_up_ack(msg: dict | None) -> bool:
    """True → keep unread/wake on consecutive-error give-up (do not mark_read)."""
    if not msg:
        return False
    if msg.get("expect_report"):
        return True
    mt = (msg.get("message_type") or "").lower()
    if mt in ACK_SPARE_MESSAGE_TYPES:
        return True
    text = (msg.get("message") or "").lstrip()
    return any(text.startswith(p) for p in ACK_SPARE_PREFIXES)


def should_exempt_from_park(msg: dict | None) -> bool:
    """True → deactivate/activate park must leave this wake=1 message alone."""
    if not msg:
        return False
    mt = (msg.get("message_type") or "").lower()
    if mt in PARK_EXEMPT_MESSAGE_TYPES:
        return True
    if msg.get("expect_report"):
        return True
    text = (msg.get("message") or "").lstrip()
    return any(text.startswith(p) for p in PARK_EXEMPT_PREFIXES)

_MISSING_COLUMNS = [
    ("priority", "TEXT DEFAULT 'normal'"),
    ("task_id", "TEXT"),
    ("wake", "INTEGER DEFAULT 1"),
    ("idempotency_key", "TEXT"),
    # delivered: 是否进入过对话上下文。与 read/wake 正交——
    # progress 类消息 wake=0（不触发 LLM）但必须能在下一次自然触发时
    # 作为 background updates 捎带进上下文，否则证据类消息永久静默丢失。
    # 存量行默认 1（视为已交付，避免迁移后历史消息倒灌）。
    ("delivered", "INTEGER DEFAULT 1"),
    # parked: deactivate 时把 wake=1 未读压住，activate 时合并成一条 briefing
    ("parked", "INTEGER DEFAULT 0"),
    # triage: batch assignment + persisted wake category for digests
    ("triage_batch_id", "TEXT"),
    ("wake_category", "TEXT"),
    # delivery_state: 正式交付状态机 pending → delivered → acked
    # 存量行按 delivered/read 推导默认值
    ("delivery_state", "TEXT DEFAULT 'delivered'"),
    # reply_contract_id: 消息要求回复时的合约 ID（expect_report=1 时生成）
    ("reply_contract_id", "TEXT"),
    # reply_to: 回复消息引用的原始合约 ID
    ("reply_to", "TEXT"),
]


async def _ensure_schema(agent_id: str) -> None:
    """Add missing columns to inbox table (idempotent).

    标记按 ``(workspace, 连接世代)`` 键控（非 agent id）：同一 agent id 映射到
    不同 DB（测试跨文件复用 "exec-1" 等固定 id 切换临时 workspace）时，按
    agent 记忆会让新库跳过补列 → wake 等列缺失 → inbox 写入/读取全部
    静默失败（全量回归 test_archive_direct_push 0 通知事故根因，
    2026-08-19）。**世代维度是 2026-09-11 补的**：只按路径记忆时，同一路径上
    的库被整代重建仍会命中旧标记 → 永不补列（TEST_DSH_52_A 事故）。

    键的算法院在 :func:`db.project.schema_marker_key_for_agent`（同一模式在
    本仓共 9 处，抽成机制而不是逐点抄），此处直接调用、不再包一层同义函数。

    补列失败不再无条件标记完成（09-08 office-godot 实测事故）：ALTER
    撞上「database is locked」等瞬态错误曾被 `except: pass` 吞掉后照
    标 `_migrated`，收养项目整个进程生命周期 send_message/inbox_watcher
    全断（wake 列永不补）。现在区分「列已存在」（良性，静默）与其余
    错误（warning 留痕），并以 PRAGMA 实测列齐为准——不齐不标记，下
    次调用重试。
    """
    key = await project_db.schema_marker_key_for_agent(agent_id)
    if key in _migrated:
        return
    for col_name, col_def in _MISSING_COLUMNS:
        try:
            await project_db.execute(
                agent_id,
                f"ALTER TABLE inbox ADD COLUMN {col_name} {col_def}",
            )
        except Exception as e:
            msg = str(e).lower()
            if "duplicate column" not in msg and "already exists" not in msg:
                log.warning(
                    "inbox_schema_alter_failed",
                    agent_id=agent_id,
                    column=col_name,
                    error=str(e)[:200],
                )
    # Unique-ish index for idempotency (best-effort)
    try:
        await project_db.execute(
            agent_id,
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_inbox_idempotency "
            "ON inbox(to_agent_id, idempotency_key) "
            "WHERE idempotency_key IS NOT NULL AND idempotency_key != ''",
        )
    except Exception as exc:
        # 具名：这是「unique-ish」幂等索引的 best-effort 创建，失败只降低去重
        # 强度、不影响正确性 —— 补列的完成判定在下面的 PRAGMA 验列。
        log.debug(
            "inbox_schema_index_create_failed",
            agent_id=agent_id,
            error=str(exc)[:200],
        )
    # 验列后才标记：吞错/瞬态锁导致补列不齐时保持未标记，下次重试
    missing: list[str] = []
    try:
        rows = await project_db.query(agent_id, "PRAGMA table_info(inbox)")
        present = {
            name
            for name in (_row_val(r, "name") for r in rows)
            if name is not None
        }
        missing = [c for c, _ in _MISSING_COLUMNS if c not in present]
    except Exception as e:
        log.warning(
            "inbox_schema_verify_failed", agent_id=agent_id, error=str(e)[:200]
        )
        return
    if missing:
        log.warning(
            "inbox_schema_ensure_incomplete",
            agent_id=agent_id,
            missing=missing,
        )
        return
    _migrated.add(key)



# 39 审计 P1-3/P2-1（确认洪水折叠去抖）：可折叠的消息类型白名单——
# 普通进度 chat/normal 可折叠（TTL 兜底）；notify（ask-reply 唤醒例外）、
# ask、system 简报的唤醒语义不碰。
FOLDABLE_WAIT_MESSAGE_TYPES = frozenset({"chat", "normal"})


def is_foldable_wait_message(message_type: str | None) -> bool:
    return (message_type or "").strip().lower() in FOLDABLE_WAIT_MESSAGE_TYPES


async def _new_verifier_result(
    project_id: str, sender: str, recipient: str, matched_waits: list[dict],
) -> bool:
    """Fallback for an awaited result that was not relayed directly."""
    starts = [w["createdAt"] for w in matched_waits if w.get("createdAt") is not None]
    if not starts:
        return False
    row = await project_db.query_one(
        recipient,
        "SELECT 1 FROM verifier_sessions v WHERE v.project_id=? AND v.caller_id=? "
        "AND v.completed_at >= ? AND v.status IN ('passed','failed','escalated') "
        "AND NOT EXISTS (SELECT 1 FROM inbox i WHERE i.to_agent_id=? AND i.from_agent_id=? "
        "AND i.delivered=1 AND (i.idempotency_key='verifier-result:'||v.id||':'||i.to_agent_id "
        "OR (i.created_at>=v.completed_at AND i.message_type IN ('normal','chat')))) "
        "LIMIT 1",
        [project_id, sender, min(starts), recipient, sender],
    )
    return row is not None


class InboxService:
    """Agent inbox — message delivery with priority, wake flag, read tracking."""

    async def send_message(
        self,
        from_agent_id: str,
        to_agent_id: str,
        message: str,
        message_type: str = "normal",
        priority: str = "normal",
        expect_report: bool = False,
        task_id: str | None = None,
        *,
        wake: bool | None = None,
        idempotency_key: str | None = None,
        recipient_disposition: str | None = None,
        reply_to: str | None = None,
        trusted_platform: bool = False,
        platform_signal: str | None = None,
    ) -> dict:
        """Send a message. Returns dict including ``should_wake``.

        Args:
            reply_to: reply_contract_id of the original message being replied to.
                When set, closes the reply contract — collect_unreplied_asks
                checks for matching reply_to instead of heuristic recipient scan.
            trusted_platform: Required to write human-identity rows
                (``user_message`` / from=用户) and platform-reserved types
                (``offturn_completion``). REST/tools must leave False;
                phoenix busy-queue / notify_completion pass True.
        """
        from hiveweave.services.wake_policy import (
            is_human_inbox_identity,
            is_platform_reserved_inbox_identity,
        )

        if is_human_inbox_identity(
            from_agent_id=from_agent_id, message_type=message_type
        ) and not trusted_platform:
            raise ValueError(
                "Human inbox identity requires trusted_platform sender "
                f"(from={from_agent_id!r}, type={message_type!r})"
            )
        if is_platform_reserved_inbox_identity(
            message_type=message_type, from_agent_id=from_agent_id
        ) and not trusted_platform:
            raise ValueError(
                "offturn_completion requires trusted_platform sender "
                f"(from={from_agent_id!r}, type={message_type!r})"
            )

        try:
            from hiveweave.db import meta as meta_db

            dest = await meta_db.get_agent_by_id(to_agent_id)
            if dest and (dest.get("status") or "") == "archived":
                raise ValueError(
                    f"Cannot message archived agent {to_agent_id[:12]} "
                    f"({dest.get('name', '?')})"
                )
        except ValueError:
            raise
        except Exception as e:
            log.warning("inbox_archived_check_failed", error=str(e))

        if platform_signal is not None and (
            not trusted_platform or message_type != "task"
            or platform_signal not in {"verifier_result", "ship_ready"}
        ):
            raise ValueError("Invalid platform task signal")
        category = platform_signal or "message"
        wake_flag = bool(wake) if wake is not None else should_wake()

        # TEST13 P2-2: open task_id + explicit wake=False → force wake.
        # NL "forward" with wake=0 left executors idle forever.
        force_wake_note = ""
        if task_id and wake is False:
            try:
                from hiveweave.services.task import TaskService

                # Resolve project via recipient
                from hiveweave.db import meta as meta_db

                dest_row = await meta_db.get_agent_by_id(to_agent_id)
                pid = (dest_row or {}).get("project_id")
                open_task = False
                if pid:
                    t = await TaskService().get_task(pid, str(task_id))
                    if t and not t.get("is_archived"):
                        st = (t.get("status") or "").lower()
                        if st not in ("closed", "cancelled", "blocked"):
                            open_task = True
                            assignee = t.get("assignee_id")
                            if assignee and str(assignee) != str(to_agent_id):
                                force_wake_note = (
                                    "warning: recipient is not task assignee — "
                                    "they have no obligation; use reassign_task"
                                )
                if open_task:
                    wake_flag = True
                    log.info(
                        "inbox_force_wake_open_task",
                        task_id=str(task_id)[:8],
                        to_agent_id=to_agent_id[:8],
                        note=force_wake_note or "wake forced",
                    )
            except Exception as e:
                log.warning("inbox_force_wake_check_failed", error=str(e))

        key = idempotency_key or make_idempotency_key(
            from_agent_id=from_agent_id,
            to_agent_id=to_agent_id,
            message=message,
            task_id=task_id,
        )

        await _ensure_schema(to_agent_id)
        # Idempotent insert: if key exists, return existing / skip wake
        try:
            existing = await project_db.query_one(
                to_agent_id,
                "SELECT id, read, wake FROM inbox "
                "WHERE to_agent_id = ? AND idempotency_key = ? LIMIT 1",
                [to_agent_id, key],
            )
            if existing:
                # TEST_DSH_26 竞态：rework→快速 re-submit 的 [TASK SUBMITTED]
                # 直推与上一轮同键（from/to/task/message 全同）。若旧行
                # **已读**（reviewer 已消费过上一轮通知），本轮是状态变化
                # 的重申——判重吞掉会让 submitted 卡 60s 无人审（relay
                # 补投窗口）。降级为改投新行（新 key 加序号防再撞）。
                # 旧行未读 = 真重复投递，维持吞掉（防风暴）。
                # 审计 D：仅限**自动生成键**的直推——显式 idempotency_key
                # 调用方（ship_nudge「同 anchor 只提醒一次」、verify_spawn
                # 时间桶限频）的"只通知一次"契约不得被击穿。
                if (
                    bool(existing["read"])
                    and message_type == "task"
                    and task_id
                    and not idempotency_key
                ):
                    # 审计 B/F 收敛：上轮 rearm 行（:re{ts}）若仍未读，
                    # 说明 reviewer 还没消费上一轮重申——不再叠加（吞）。
                    try:
                        unread_variant = await project_db.query_one(
                            to_agent_id,
                            "SELECT id FROM inbox "
                            "WHERE to_agent_id = ? AND read = 0 "
                            "AND (idempotency_key = ? "
                            "     OR idempotency_key LIKE ? || ':re%') "
                            "LIMIT 1",
                            [to_agent_id, key, key],
                        )
                    except Exception:
                        unread_variant = None
                    if unread_variant is None:
                        log.info(
                            "inbox_deduped_rearm_task_notice",
                            to_agent_id=to_agent_id,
                            task_id=str(task_id)[:8],
                            old_row=existing["id"][:8],
                        )
                        key = f"{key}:re{int(time.time() * 1000)}"
                        # 落到下方 INSERT（不走 dedupe return）
                    else:
                        log.info(
                            "inbox_deduped_rearm_suppressed_unread",
                            to_agent_id=to_agent_id,
                            task_id=str(task_id)[:8],
                        )
                        return {
                            "id": unread_variant["id"],
                            "from_agent_id": from_agent_id,
                            "to_agent_id": to_agent_id,
                            "message": message,
                            "message_type": message_type,
                            "priority": priority,
                            "expect_report": expect_report,
                            "read": False,
                            "created_at": int(time.time() * 1000),
                            "task_id": task_id,
                            "should_wake": False,
                            "category": category,
                            "deduped": True,
                        }
                else:
                    log.info(
                        "inbox_deduped",
                        to_agent_id=to_agent_id,
                        category=category,
                        key=key[:12],
                    )
                    try:
                        from hiveweave.services.telemetry import telemetry

                        telemetry.inbox_deduped(to_agent_id, category)
                    except Exception:
                        pass
                    return {
                        "id": existing["id"],
                        "from_agent_id": from_agent_id,
                        "to_agent_id": to_agent_id,
                        "message": message,
                        "message_type": message_type,
                        "priority": priority,
                        "expect_report": expect_report,
                        # Row 对象无 .get（此前这里抛异常 → 落入 INSERT 撞 UNIQUE
                        # → 返回未落库的幻影 id；修复后正确返回已存在行的 id）
                        "read": bool(existing["read"]),
                        "created_at": int(time.time() * 1000),
                        "task_id": task_id,
                        "should_wake": False,
                        "category": category,
                        "deduped": True,
                    }
        except Exception as e:
            log.debug("inbox_idempotency_lookup_failed", error=str(e))

        msg_id = str(uuid.uuid4())
        now_ms = int(time.time() * 1000)

        # ── Auto-close reply contract（TEST10 修复）────────────────────
        # 背景: LLM 常忽略 how_to_reply 提示、不显式传 reply_to 就直接
        # send_message 回复对方，导致 reply_to 全为 NULL、合约永远关闭不了，
        # commit_turn 被 UNREPLIED_ASKS gate 反复死锁。
        # 这里在发送方未显式传 reply_to 时，自动关联「收件人 → 发送方」方向
        # 最老一条未关闭合约。系统消息（task/task_event/alarm）不参与，
        # 避免 [TASK APPROVED] 之类的通知误关合约。
        if (
            reply_to is None
            and from_agent_id
            and to_agent_id != from_agent_id
            and message_type in ("normal", "ask", "notify")
        ):
            try:
                open_contracts = await project_db.query(
                    from_agent_id,
                    "SELECT reply_contract_id FROM inbox "
                    "WHERE from_agent_id = ? AND to_agent_id = ? "
                    "AND reply_contract_id IS NOT NULL "
                    "ORDER BY created_at ASC",
                    [to_agent_id, from_agent_id],
                )
                if open_contracts:
                    closed_rows = await project_db.query(
                        to_agent_id,
                        "SELECT DISTINCT reply_to FROM inbox "
                        "WHERE from_agent_id = ? AND to_agent_id = ? "
                        "AND reply_to IS NOT NULL",
                        [from_agent_id, to_agent_id],
                    )
                    closed_set = {
                        r["reply_to"] for r in closed_rows if r["reply_to"]
                    }
                    for c in open_contracts:
                        cid = c["reply_contract_id"]
                        if cid and cid not in closed_set:
                            reply_to = cid
                            log.info(
                                "inbox_auto_close_reply_contract",
                                from_agent_id=from_agent_id,
                                to_agent_id=to_agent_id,
                                contract=cid[:8],
                            )
                            break
            except Exception as e:
                log.debug("inbox_auto_close_contract_failed", error=str(e))

        # 根因修复: ask-reply 链断裂 — auto-close 匹配到 reply_to（或 LLM
        # 显式传 reply_to）说明本消息是对先前 ask 的回复。回复不应再产生
        # 新的 reply 义务，否则 A→ask→B→ask→A→ask→B... 无限循环
        # （TEST11 doom loop 根因）。
        # 必须在 expect/contract_id 计算之前执行，否则 DB 仍写入
        # expect_report=1 + 新合约 ID，降级形同虚设。
        # 结构化判定（基于 reply_contract 匹配），不扫描文案。
        if reply_to is not None and (
            expect_report or (message_type or "").lower() == "ask"
        ):
            expect_report = False
        # Also strip message_type=ask — reply_required is expect_report-only;
        # leaving mt=ask would confuse logs/UI even though gates ignore it.
            if (message_type or "").lower() == "ask":
                message_type = "notify"
            log.info(
                "ask_chain_downgraded",
                from_agent_id=from_agent_id,
                to_agent_id=to_agent_id,
                reply_to=reply_to[:8],
                message_type=message_type,
            )
            # 垃圾 reply_to 软警告（TEST18 P0-1 顺手项）：显式 reply_to 不在
            # 「收件人→发送方」方向的合同集合内（幻觉 ID）时，新 ask 会被
            # 静默降级为 notify → 义务丢失且收件人不必然回复。只警告不硬拦：
            # 方向型 auto-close 大多能自愈，硬拦会制造新往返。
            if from_agent_id and to_agent_id != from_agent_id:
                try:
                    known = await project_db.query(
                        from_agent_id,
                        "SELECT reply_contract_id FROM inbox "
                        "WHERE from_agent_id = ? AND to_agent_id = ? "
                        "AND reply_contract_id IS NOT NULL",
                        [to_agent_id, from_agent_id],
                    )
                    # aiosqlite.Row 没有 .get() —— 直接 r["col"]（SQL 已过滤
                    # NOT NULL；列在 SELECT 里，bracket 访问不会 raise）。
                    # 旧代码 r.get() 在非空方向上必抛 AttributeError 被下方
                    # except 吞掉 → 警告在真实风暴场景是死代码（P0，三次复现）。
                    known_set = {
                        r["reply_contract_id"]
                        for r in known or []
                        if r["reply_contract_id"]
                    }
                    rt = (reply_to or "").strip()
                    # P0-5 治本：reply_to 前缀归一化。agent 常传 gate 提示里的
                    # contract 前 12 位前缀；若原样落库，查询侧
                    # get_outstanding_ask_senders 用 `reply_to IN (full_uuid)`
                    # 精确匹配会 miss → 假 UNREPLIED_ASKS → commit_turn 死锁。
                    # 这里在 known_set（收件人→发送方方向的全部合同）里唯一前缀
                    # 命中则替换为完整 contract id——一处归一化，所有读取侧受益。
                    if rt and known_set and rt not in known_set:
                        _prefix_matches = [
                            c for c in known_set if c and c.startswith(rt)
                        ]
                        if len(_prefix_matches) == 1:
                            reply_to = _prefix_matches[0]
                            rt = reply_to
                            log.info(
                                "inbox_reply_to_prefix_resolved",
                                from_agent_id=from_agent_id,
                                to_agent_id=to_agent_id,
                                contract=rt[:8],
                            )
                    match = bool(
                        rt
                        and any(
                            cid == rt
                            or cid.startswith(rt)
                            or rt.startswith(cid[:12])
                            for cid in known_set
                            if cid
                        )
                    )
                    if not match:
                        log.warning(
                            "inbox_reply_to_unknown_contract",
                            from_agent_id=from_agent_id,
                            to_agent_id=to_agent_id,
                            reply_to=rt[:16],
                        )
                        warn = (
                            f"⚠️ replyTo={rt[:16]}... 不是 {to_agent_id[:8]} 发给你的"
                            "合同 ID — 已按回复处理但不会闭合任何合同；"
                            "请用对方消息里的 reply_contract_id 重发。"
                        )
                        force_wake_note = (
                            force_wake_note + " " + warn
                            if force_wake_note
                            else warn
                        )
                except Exception as e:
                    # 不静默：上一次裸 except 把 Row.get() 的 AttributeError
                    # 吞了三轮。警告失败不阻塞发送，但必须留痕。
                    log.debug(
                        "inbox_reply_to_warning_failed",
                        from_agent_id=from_agent_id,
                        to_agent_id=to_agent_id,
                        error=str(e),
                    )

        # Wake economics (TEST18): a notify (FYI, no reply needed) must not
        # wake the recipient — it goes to background (delivered=0) and is
        # bundled into the next natural wake (trigger block 3b). Exception: a
        # notify that REPLIES to an ask contract must wake — the asker is
        # waiting on it (UNREPLIED_ASKS gate); absorbing would delay the reply
        # until wait-contract expiry / next unrelated wake. Placement AFTER
        # auto-close so the carve-out sees the resolved reply_to (auto-filled),
        # not only the caller's explicit value. urgent priority notifies also
        # wake — "production incident, FYI" must not wait for a natural wake.
        # kind=agent wait: a matching notify (no replyTo) still wakes — the
        # waiter parked on this person. Do not clear the wait here (admit).
        if wake is None and (message_type or "").lower() == "notify":
            wake_flag = reply_to is not None or (priority or "").lower() == "urgent"
            if not wake_flag:
                try:
                    from hiveweave.services.wait_contract import (
                        kind_agent_wait_matches_sender,
                        project_id_for_agent,
                        wait_contract_service,
                    )

                    pid = await project_id_for_agent(to_agent_id)
                    if pid:
                        waits = await wait_contract_service.list_active(
                            pid, to_agent_id
                        )
                        if await kind_agent_wait_matches_sender(
                            pid, waits, from_agent_id=from_agent_id
                        ):
                            wake_flag = True
                            log.info(
                                "inbox_notify_wakes_agent_wait",
                                from_agent_id=from_agent_id,
                                to_agent_id=to_agent_id,
                            )
                except Exception as e:
                    log.debug(
                        "inbox_wait_wake_check_failed",
                        from_agent_id=from_agent_id,
                        to_agent_id=to_agent_id,
                        error=str(e),
                    )

        # 39 审计 P1-1（确认洪水折叠去抖）：kind=agent 等待被同 ref 唤醒后
        # 冷却窗（默认 5min）内的同 ref 普通 chat 消息只入 inbox 不再唤醒——
        # 等待方由 TTL 超时/冷却窗后的下一条消息兜底（永不饿死）。仅折叠
        # 普通 chat；notify（ask-reply 唤醒例外）与 ask 语义不碰。
        if (
            wake_flag
            and is_foldable_wait_message(message_type)
            and from_agent_id
            and from_agent_id != to_agent_id
        ):
            try:
                from hiveweave.services.wait_contract import (
                    WAIT_FOLD_COOLDOWN_MS,
                    matching_kind_agent_waits,
                    project_id_for_agent,
                    wait_contract_service,
                )

                pid = await project_id_for_agent(to_agent_id)
                if pid:
                    waits = await wait_contract_service.list_active(
                        pid, to_agent_id
                    )
                    matched = await matching_kind_agent_waits(
                        pid, waits, from_agent_id=from_agent_id
                    )
                    if matched:
                        # 等待 ref 可能是花名而非 UUID：解析发送者名字一起交给
                        # wait-contract 的变体匹配（否则 ref=花名 的等待永远折不了）。
                        from_agent_name: str | None = None
                        from_short_id = ""
                        try:
                            from hiveweave.db import meta as meta_db

                            _sender = await meta_db.get_agent_by_id(from_agent_id)
                            from_short_id = str((_sender or {}).get("short_id") or "")
                            from_agent_name = (
                                str((_sender or {}).get("name") or "") or None
                            )
                        except Exception as e:
                            log.debug(
                                "inbox_sender_name_lookup_failed",
                                from_agent_id=from_agent_id,
                                error=str(e),
                            )
                        recent = await wait_contract_service.has_recent_cleared_agent_wait(
                            pid,
                            to_agent_id,
                            [from_agent_id, str(from_agent_name or ""), from_short_id,
                             *(str(w["ref"]) for w in matched)],
                        )
                        if recent and not await _new_verifier_result(
                            pid, from_agent_id, to_agent_id, matched,
                        ):
                            wake_flag = False
                            log.info(
                                "inbox_wait_wake_folded",
                                from_agent_id=from_agent_id,
                                to_agent_id=to_agent_id,
                                cooldown_ms=WAIT_FOLD_COOLDOWN_MS,
                            )
            except Exception as e:
                log.debug("inbox_wait_fold_check_failed", error=str(e))

        # 在降级之后计算 DB 写入值，确保降级生效
        expect = 1 if expect_report else 0
        wake_int = 1 if wake_flag else 0
        # Product default: messages wake (wake_flag True → unread pending).
        # Explicit wake=False still parks as background (delivered=0).
        read_int = 0 if wake_flag else 1
        delivered_int = 1 if wake_flag else 0
        # Generate reply_contract_id only when this message requires a reply
        # （降级后 expect_report=False → 不生成新合约，打破循环）
        contract_id = str(uuid.uuid4()) if expect_report else None

        try:
            await project_db.execute(
                to_agent_id,
                "INSERT INTO inbox (id, from_agent_id, to_agent_id, message, read, "
                "created_at, message_type, expect_report, priority, task_id, "
                "wake, idempotency_key, delivered, wake_category, "
                "reply_contract_id, reply_to, delivery_state) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    msg_id,
                    from_agent_id,
                    to_agent_id,
                    message,
                    read_int,
                    now_ms,
                    message_type,
                    expect,
                    priority,
                    task_id,
                    wake_int,
                    key,
                    delivered_int,
                    category,
                    contract_id,
                    reply_to,
                    "delivered" if delivered_int else "pending",
                ],
            )
        except Exception as e:
            # Unique conflict → treat as dedupe
            if "UNIQUE" in str(e).upper() or "unique" in str(e).lower():
                log.info("inbox_deduped_race", key=key[:12])
                return {
                    "id": msg_id,
                    "from_agent_id": from_agent_id,
                    "to_agent_id": to_agent_id,
                    "message": message,
                    "message_type": message_type,
                    "priority": priority,
                    "expect_report": expect_report,
                    "read": True,
                    "created_at": now_ms,
                    "task_id": task_id,
                    "should_wake": False,
                    "category": category,
                    "deduped": True,
                }
            raise

        log.info(
            "inbox_sent",
            from_agent_id=from_agent_id,
            to_agent_id=to_agent_id,
            message_type=message_type,
            priority=priority,
            preview=message[:80],
            task_id=task_id,
            category=category,
            wake=wake_flag,
        )

        try:
            from hiveweave.realtime.event_bus import status_event_bus

            await status_event_bus.publish_chat_message(
                to_agent_id,
                {
                    "role": "team",
                    "content": message,
                    "from_agent_id": from_agent_id,
                    "message_type": message_type,
                    "priority": priority,
                    "inbox_id": msg_id,
                    "wake": wake_flag,
                    "category": category,
                },
            )
        except Exception as e:
            log.debug("inbox_event_push_failed", error=str(e))

        return {
            "id": msg_id,
            "from_agent_id": from_agent_id,
            "to_agent_id": to_agent_id,
            "message": message,
            "message_type": message_type,
            "priority": priority,
            "expect_report": expect_report,
            "read": bool(read_int),
            "created_at": now_ms,
            "task_id": task_id,
            "should_wake": wake_flag,
            "category": category,
            "deduped": False,
            "reply_contract_id": contract_id,
            **({"warning": force_wake_note} if force_wake_note else {}),
        }

    async def get_pending_messages(self, agent_id: str) -> list[dict]:
        """Unread messages that may wake the agent (wake=1 or legacy NULL)."""
        await _ensure_schema(agent_id)
        rows = await project_db.query(
            agent_id,
            "SELECT id, from_agent_id, to_agent_id, message, read, created_at, "
            "message_type, expect_report, priority, task_id, "
            "COALESCE(wake, 1) AS wake, wake_category, triage_batch_id, "
            "reply_contract_id "
            "FROM inbox "
            "WHERE to_agent_id = ? AND read = 0 AND COALESCE(wake, 1) = 1 "
            "ORDER BY created_at ASC LIMIT 80",
            [agent_id],
        )
        return [self._row_to_msg(r) for r in rows]

    async def count_pending_and_background(self, agent_id: str) -> tuple[int, int]:
        """Total wake=1 unread and undelivered background (no LIMIT)."""
        await _ensure_schema(agent_id)
        pending = 0
        background = 0
        try:
            row = await project_db.query_one(
                agent_id,
                "SELECT COUNT(*) AS c FROM inbox "
                "WHERE to_agent_id = ? AND read = 0 AND COALESCE(wake, 1) = 1",
                [agent_id],
            )
            pending = int(row["c"]) if row else 0
            row2 = await project_db.query_one(
                agent_id,
                "SELECT COUNT(*) AS c FROM inbox "
                "WHERE to_agent_id = ? AND COALESCE(wake, 1) = 0 "
                "AND COALESCE(delivered, 1) = 0",
                [agent_id],
            )
            background = int(row2["c"]) if row2 else 0
        except Exception as e:
            log.debug("inbox_count_failed", error=str(e))
        return pending, background

    async def get_undelivered_background(
        self, agent_id: str, limit: int = 20
    ) -> list[dict]:
        """wake=0 且尚未进过任何对话上下文的消息（progress/ACK 类）。

        这些消息不触发 LLM（wake=0），但必须在 agent 因其他原因自然醒来时
        捎带进上下文（作为 background updates），否则交付证据类信息永久丢失。
        """
        await _ensure_schema(agent_id)
        rows = await project_db.query(
            agent_id,
            "SELECT id, from_agent_id, to_agent_id, message, read, created_at, "
            "message_type, expect_report, priority, task_id, "
            "COALESCE(wake, 1) AS wake, wake_category, triage_batch_id "
            "FROM inbox "
            "WHERE to_agent_id = ? AND COALESCE(wake, 1) = 0 "
            "AND COALESCE(delivered, 1) = 0 "
            "ORDER BY created_at ASC LIMIT ?",
            [agent_id, limit],
        )
        return [self._row_to_msg(r) for r in rows]

    async def mark_read_by_ids(self, agent_id: str, message_ids: list[str]) -> None:
        """标记消息已读 + 已交付（进过上下文）。

        delivered 与 read 同步置 1：凡是进入过对话上下文的消息（无论 wake 通道
        还是 background 捎带）都视为已交付，不再重复捎带。
        """
        if not message_ids:
            return
        await _ensure_schema(agent_id)
        placeholders = ", ".join(["?"] * len(message_ids))
        await project_db.execute(
            agent_id,
            f"UPDATE inbox SET read = 1, delivered = 1, wake = 0, delivery_state = 'acked' "
            f"WHERE to_agent_id = ? AND id IN ({placeholders})",
            [agent_id] + message_ids,
        )
        # Consume triage batch(es) covering these messages
        try:
            from hiveweave.services.inbox_triage import inbox_triage_service

            rows = await project_db.query(
                agent_id,
                f"SELECT DISTINCT triage_batch_id FROM inbox "
                f"WHERE id IN ({placeholders}) AND triage_batch_id IS NOT NULL",
                message_ids,
            )
            for r in rows or []:
                bid = r["triage_batch_id"] if "triage_batch_id" in r.keys() else None
                if bid:
                    await inbox_triage_service.mark_consumed(agent_id, bid)
        except Exception as e:
            log.debug("inbox_triage_consume_on_read_failed", error=str(e))

    async def mark_all_read(self, agent_id: str) -> None:
        await _ensure_schema(agent_id)
        await project_db.execute(
            agent_id,
            "UPDATE inbox SET read = 1, delivered = 1, wake = 0, delivery_state = 'acked' "
            "WHERE to_agent_id = ? AND read = 0",
            [agent_id],
        )

    async def supersede_watchdog_messages(
        self,
        agent_id: str,
        prefixes: list[str] | tuple[str, ...] | None = None,
        *,
        contains: str | None = None,
    ) -> int:
        await _ensure_schema(agent_id)
        if prefixes is None:
            prefixes = [
                "[TASK WATCHDOG]",
                "[WATCHDOG]",
                "[POST-MERGE VERIFY]",
            ]
        clauses = " OR ".join(["message LIKE ?" for _ in prefixes])
        params: list = [agent_id] + [f"{p}%" for p in prefixes]
        extra = ""
        if contains:
            extra = " AND message LIKE ?"
            params.append(f"%{contains}%")
        try:
            await project_db.execute(
                agent_id,
                f"UPDATE inbox SET read = 1, delivered = 1 "
                f"WHERE to_agent_id = ? AND read = 0 "
                f"AND ({clauses}){extra}",
                params,
            )
            return 1
        except Exception as e:
            log.warning(
                "supersede_watchdog_failed", agent_id=agent_id, error=str(e)
            )
            return 0

    async def get_unread_count(self, agent_id: str) -> int:
        await _ensure_schema(agent_id)
        row = await project_db.query_one(
            agent_id,
            "SELECT COUNT(*) AS cnt FROM inbox WHERE to_agent_id = ? AND read = 0",
            [agent_id],
        )
        return row["cnt"] if row else 0

    async def get_messages_by_ids(
        self, agent_id: str, message_ids: list[str]
    ) -> list[dict]:
        """Fetch inbox rows by id (any read/wake state)."""
        ids = [m for m in (message_ids or []) if m]
        if not ids:
            return []
        await _ensure_schema(agent_id)
        placeholders = ", ".join(["?"] * len(ids))
        rows = await project_db.query(
            agent_id,
            "SELECT id, from_agent_id, to_agent_id, message, read, created_at, "
            "message_type, expect_report, priority, task_id, "
            "COALESCE(wake, 1) AS wake, COALESCE(parked, 0) AS parked, "
            "wake_category, triage_batch_id "
            f"FROM inbox WHERE to_agent_id = ? AND id IN ({placeholders})",
            [agent_id, *ids],
        )
        return [self._row_to_msg(r) for r in rows]

    async def partition_give_up_ack(
        self, agent_id: str, message_ids: list[str]
    ) -> tuple[list[str], list[str]]:
        """Split ids into (ack_now, spare_review_critical)."""
        ids = [m for m in (message_ids or []) if m]
        if not ids:
            return [], []
        rows = await self.get_messages_by_ids(agent_id, ids)
        by_id = {m["id"]: m for m in rows if m.get("id")}
        to_ack: list[str] = []
        to_spare: list[str] = []
        for mid in ids:
            if should_spare_from_give_up_ack(by_id.get(mid)):
                to_spare.append(mid)
            else:
                to_ack.append(mid)
        return to_ack, to_spare

    async def ensure_wake(self, agent_id: str, message_ids: list[str]) -> int:
        """Force wake=1, parked=0 on unread ids (keep review-critical alive)."""
        ids = [m for m in (message_ids or []) if m]
        if not ids:
            return 0
        await _ensure_schema(agent_id)
        placeholders = ", ".join(["?"] * len(ids))
        try:
            n = await _execute_rowcount_by_agent(
                agent_id,
                f"UPDATE inbox SET wake = 1, parked = 0 "
                f"WHERE to_agent_id = ? AND read = 0 "
                f"AND id IN ({placeholders})",
                [agent_id, *ids],
            )
            return n
        except Exception as e:
            log.warning("inbox_ensure_wake_failed", agent_id=agent_id, error=str(e))
            return 0

    async def park_pending_wakes(self, agent_id: str) -> int:
        """Deactivate: demote wake=1 unread → wake=0 + parked=1 (no LLM stampede).

        Escalation / ask / TASK SUBMITTED / LEDGER REVIEW stay wake=1 so
        leadership and review obligations are not silenced by off-duty park.
        """
        await _ensure_schema(agent_id)
        try:
            pending = await project_db.query(
                agent_id,
                "SELECT id, message, message_type, expect_report, "
                "from_agent_id FROM inbox "
                "WHERE to_agent_id = ? AND read = 0 AND COALESCE(wake, 1) = 1",
                [agent_id],
            )
            wait_pid = None
            active_waits: list[dict] = []
            try:
                from hiveweave.services.wait_contract import (
                    project_id_for_agent,
                    wait_contract_service,
                )

                wait_pid = await project_id_for_agent(agent_id)
                if wait_pid:
                    active_waits = await wait_contract_service.list_active(
                        wait_pid, agent_id
                    )
            except Exception as e:
                log.debug("inbox_park_wait_lookup_failed", error=str(e))
            park_ids: list[str] = []
            for r in pending or []:
                msg = {
                    "id": r["id"],
                    "message": r["message"] if "message" in r.keys() else "",
                    "message_type": (
                        r["message_type"] if "message_type" in r.keys() else "normal"
                    ),
                    "expect_report": (
                        bool(r["expect_report"])
                        if "expect_report" in r.keys()
                        else False
                    ),
                    "from_agent_id": _row_val(r, "from_agent_id") or "",
                }
                if should_exempt_from_park(msg):
                    continue
                from_id = str(msg.get("from_agent_id") or "").strip()
                if from_id and active_waits and wait_pid:
                    try:
                        from hiveweave.services.wait_contract import (
                            kind_agent_wait_matches_sender,
                        )

                        if await kind_agent_wait_matches_sender(
                            wait_pid, active_waits, from_agent_id=from_id
                        ):
                            continue
                    except Exception as e:
                        log.debug(
                            "inbox_park_wait_match_failed",
                            error=str(e),
                        )
                if msg.get("id"):
                    park_ids.append(msg["id"])
            if not park_ids:
                return 0
            placeholders = ", ".join(["?"] * len(park_ids))
            n = await _execute_rowcount_by_agent(
                agent_id,
                f"UPDATE inbox SET wake = 0, parked = 1 "
                f"WHERE to_agent_id = ? AND id IN ({placeholders})",
                [agent_id, *park_ids],
            )
            if n:
                log.info("inbox_parked", agent_id=agent_id, count=n)
            return int(n)
        except Exception as e:
            log.warning("inbox_park_failed", agent_id=agent_id, error=str(e))
            return 0

    async def demote_wake(
        self,
        agent_id: str,
        msg_ids: list[str],
        *,
        reason: str = "",
    ) -> int:
        """Set wake=0 for unread ids without ACK (keep read=0).

        Used when trigger/chat skips (e.g. complete gate) so the 5s watcher
        stops spinning, while leaving messages available for a later real wake.
        """
        ids = [m for m in (msg_ids or []) if m]
        if not ids:
            return 0
        await _ensure_schema(agent_id)
        try:
            placeholders = ", ".join("?" * len(ids))
            n = await _execute_rowcount_by_agent(
                agent_id,
                f"UPDATE inbox SET wake = 0 "
                f"WHERE to_agent_id = ? AND read = 0 "
                f"AND COALESCE(wake, 1) = 1 AND id IN ({placeholders})",
                [agent_id, *ids],
            )
            if n:
                log.info(
                    "inbox_wake_demoted",
                    agent_id=agent_id,
                    count=n,
                    reason=reason or "",
                )
            return int(n)
        except Exception as e:
            log.warning(
                "inbox_demote_wake_failed",
                agent_id=agent_id,
                error=str(e),
            )
            return 0

    async def demote_wake_for_task(
        self, project_id: str, task_id: str, *, reason: str = ""
    ) -> int:
        """TEST_DSH_32 P1（closed 事件作废）：任务达终态时，降级其名下
        残留的 unread wake=1 通知（[REWORK REQUESTED]/[TASK APPROVED]/
        [MERGE PENDING] 等）为 wake=0 背景——义务已消失，不得继续唤醒
        agent 签到空转。read 保持 0（审计可见），只摘除唤醒语义。
        """
        if not task_id:
            return 0
        try:
            from hiveweave.db import meta as meta_db

            ws = await meta_db.get_project_workspace(project_id)
            lock = (
                await project_db.get_workspace_write_lock(str(ws))
                if ws else None
            )
            conn = await project_db.get_project_db_by_project_id(project_id)

            # 新-①：durable 唤醒行（`task_wait_cleared`）语义与「义务消失、
            # 别再唤醒」**相反**（它要唤醒 agent 去转向别的工作）⇒ 必须排除，
            # 否则刚落库就被降成 wake=0，durable 唤醒形同虚设（2026-09-21 实测）。
            from hiveweave.services.tasks.db import (
                WAKE_CATEGORY_TASK_WAIT_CLEARED,
            )

            async def _demote() -> int:
                cursor = await conn.execute(
                    "UPDATE inbox SET wake = 0 "
                    "WHERE task_id = ? AND read = 0 AND COALESCE(wake, 1) = 1 "
                    "AND COALESCE(wake_category, '') != ?",
                    [task_id, WAKE_CATEGORY_TASK_WAIT_CLEARED],
                )
                n = cursor.rowcount or 0
                await conn.commit()
                await cursor.close()
                return int(n)

            if lock is not None:
                async with lock:
                    n = await _demote()
            else:
                n = await _demote()
            if n:
                log.info(
                    "inbox_wake_demoted_for_task",
                    project_id=project_id,
                    task_id=task_id[:12],
                    count=n,
                    reason=reason or "",
                )
            return n
        except Exception as e:
            log.warning(
                "inbox_demote_wake_for_task_failed",
                project_id=project_id,
                task_id=task_id[:12],
                error=str(e),
            )
            return 0

    async def get_outstanding_ask_recipients(
        self, from_agent_id: str
    ) -> set[str]:
        """Recipients of unanswered expect_report/ask messages from this agent.

        Used by WAIT_WITHOUT_ASK (TEST11 #1a): waiting on X is legal if an
        unanswered ask to X already exists (even if sent in a prior turn).
        An ask is outstanding when its reply_contract_id has not been closed
        via any reply_to, or (fallback) the message is still unread.
        """
        await _ensure_schema(from_agent_id)
        try:
            rows = await project_db.query(
                from_agent_id,
                "SELECT to_agent_id, reply_contract_id, read FROM inbox "
                "WHERE from_agent_id = ? AND expect_report = 1 "
                "ORDER BY created_at DESC LIMIT 100",
                [from_agent_id],
            )
            if not rows:
                return set()
            contracts = [
                r["reply_contract_id"]
                for r in rows
                if _row_val(r, "reply_contract_id")
            ]
            closed: set[str] = set()
            if contracts:
                # Find which contracts have been replied to (any agent)
                placeholders = ",".join("?" * len(contracts))
                closed_rows = await project_db.query(
                    from_agent_id,
                    f"SELECT DISTINCT reply_to FROM inbox "
                    f"WHERE reply_to IN ({placeholders})",
                    list(contracts),
                )
                closed = {
                    r["reply_to"]
                    for r in closed_rows
                    if _row_val(r, "reply_to")
                }
            out: set[str] = set()
            for r in rows:
                to_id = _row_val(r, "to_agent_id")
                if not to_id:
                    continue
                cid = _row_val(r, "reply_contract_id")
                if cid and cid in closed:
                    continue
                if cid and cid not in closed:
                    out.add(to_id)
                elif not cid and not _row_val(r, "read"):
                    # Legacy ask without contract: unread counts as outstanding
                    out.add(to_id)
            return out
        except Exception as e:
            log.debug("inbox_outstanding_asks_failed", error=str(e))
            return set()

    async def get_outstanding_ask_senders(
        self, to_agent_id: str
    ) -> set[str]:
        """Senders of unanswered expect_report asks *to* this agent.

        Contract-based (TEST14 P1a): an ask is outstanding when its
        ``reply_contract_id`` has not been closed via any ``reply_to``.
        Legacy asks without a contract fall back to unread.
        Used by ``pre_check_exit_gates`` so read≠replied no longer clears
        the UNREPLIED_ASKS pre-check.
        """
        await _ensure_schema(to_agent_id)
        try:
            # P1-5：排除集合单源自 wake_policy（non_human_sender_sql），
            # 不再写字面量 NOT IN ('user','system')（漏排 '用户' 等别名）。
            _not_frag, _not_params = non_human_sender_sql()
            rows = await project_db.query(
                to_agent_id,
                "SELECT from_agent_id, reply_contract_id, read FROM inbox "
                "WHERE to_agent_id = ? AND expect_report = 1 "
                f"AND {_not_frag} "
                "ORDER BY created_at DESC LIMIT 100",
                [to_agent_id, *_not_params],
            )
            if not rows:
                return set()
            contracts = [
                r["reply_contract_id"]
                for r in rows
                if _row_val(r, "reply_contract_id")
            ]
            closed: set[str] = set()
            if contracts:
                placeholders = ",".join("?" * len(contracts))
                closed_rows = await project_db.query(
                    to_agent_id,
                    f"SELECT DISTINCT reply_to FROM inbox "
                    f"WHERE reply_to IN ({placeholders})",
                    list(contracts),
                )
                closed = {
                    r["reply_to"]
                    for r in closed_rows
                    if _row_val(r, "reply_to")
                }
            out: set[str] = set()
            for r in rows:
                from_id = _row_val(r, "from_agent_id")
                if not from_id:
                    continue
                cid = _row_val(r, "reply_contract_id")
                if cid and cid in closed:
                    continue
                if cid and cid not in closed:
                    out.add(from_id)
                elif not cid and not _row_val(r, "read"):
                    out.add(from_id)
            if not out:
                return set()
            # Align with evaluate_turn_exit exempt_senders (TEST14 review):
            # archived / missing senders must not hard-reject the debtor.
            placeholders = ",".join("?" * len(out))
            agent_rows = await project_db.query(
                to_agent_id,
                f"SELECT id, status FROM agents WHERE id IN ({placeholders})",
                list(out),
            )
            active_ids = {
                _row_val(a, "id")
                for a in agent_rows
                if _row_val(a, "id")
                and (_row_val(a, "status") or "active") != "archived"
            }
            return {sid for sid in out if sid in active_ids}
        except Exception as e:
            log.debug("inbox_outstanding_ask_senders_failed", error=str(e))
            return set()

    async def void_open_asks_from(
        self, from_agent_id: str, *, reason: str = ""
    ) -> int:
        """作废该 agent 名下**未关闭**的 ask 契约（清退时调用）。

        P1-6（TEST_DSH_93）：ask 只有「有 reply_to 即关闭」这一条终态，
        清退只改组织表 ⇒ 收件人永远关不掉（事故：铆钉 8 次回复被
        Archived 拒绝，账挂 5 小时，只能写裁决文档）。

        做法：以 system 身份向每个收件人补一条 ``reply_to=<contract>``
        的收口消息 —— **复用读侧既有判据**（存在 reply_to 即关闭），
        不新增状态列、不改 `get_outstanding_ask_senders` 的判定。
        幂等键 ``ask-void-<contract>`` 防重复投递。

        Returns: 本次作废的契约数（已关闭/无契约的跳过）。
        """
        await _ensure_schema(from_agent_id)
        try:
            rows = await project_db.query(
                from_agent_id,
                "SELECT id, to_agent_id, reply_contract_id FROM inbox "
                "WHERE from_agent_id = ? AND expect_report = 1 "
                "ORDER BY created_at DESC LIMIT 200",
                [from_agent_id],
            )
        except Exception as e:
            log.warning(
                "inbox_void_asks_query_failed",
                from_agent_id=from_agent_id, error=str(e),
            )
            return 0
        if not rows:
            return 0

        contracts = [
            _row_val(r, "reply_contract_id")
            for r in rows
            if _row_val(r, "reply_contract_id")
        ]
        # 同库聚合计价：一次查完已关闭的契约（含本函数此前写过的收口行）
        closed: set[str] = set()
        if contracts:
            try:
                placeholders = ",".join("?" * len(contracts))
                closed_rows = await project_db.query(
                    from_agent_id,
                    f"SELECT DISTINCT reply_to FROM inbox "
                    f"WHERE reply_to IN ({placeholders})",
                    list(contracts),
                )
                closed = {
                    _row_val(r, "reply_to")
                    for r in closed_rows
                    if _row_val(r, "reply_to")
                }
            except Exception as e:
                log.warning(
                    "inbox_void_asks_closed_query_failed",
                    from_agent_id=from_agent_id, error=str(e),
                )

        voided = 0
        note = f" 原因：{reason}" if reason else ""
        for r in rows:
            cid = _row_val(r, "reply_contract_id")
            to_id = _row_val(r, "to_agent_id")
            if not cid or not to_id or cid in closed:
                continue
            try:
                await self.send_message(
                    from_agent_id="system",
                    to_agent_id=to_id,
                    message=(
                        "[ASK VOIDED] 提问者已离开组织，此问题不再需要回复，"
                        "也不计入你的未收口账。[contract="
                        f"{cid}]{note}"
                    ),
                    message_type="system",
                    priority="normal",
                    # 不 wake：作废是减法，叫醒只会产生一次无事可做的回合。
                    wake=False,
                    reply_to=cid,
                    idempotency_key=f"ask-void-{cid}",
                )
                voided += 1
            except Exception as e:
                log.warning(
                    "inbox_void_ask_failed",
                    from_agent_id=from_agent_id,
                    to_agent_id=to_id,
                    contract=cid,
                    error=str(e),
                )
        if voided:
            log.info(
                "inbox_asks_voided",
                from_agent_id=from_agent_id,
                voided=voided,
                reason=reason or None,
            )
        return voided

    async def void_inbound_asks_for(
        self, agent_id: str, *, reason: str = ""
    ) -> int:
        """作废**发给该 agent** 的未关闭 ask（收件人离职方向，P1-6 镜像）。

        `void_open_asks_from` 只收「他问别人」的方向；「别人问他」的 ask
        同样没有终态 —— 他已被 Archived，回复必被拒，提问者永远等不到
        答案、账也关不掉。这里给每个提问者补一条 ``reply_to=<contract>``
        的 system 收口（读侧判据同源），幂等键 ``ask-void-in-<contract>``。

        Returns: 本次作废的契约数。
        """
        await _ensure_schema(agent_id)
        try:
            rows = await project_db.query(
                agent_id,
                "SELECT id, from_agent_id, reply_contract_id FROM inbox "
                "WHERE to_agent_id = ? AND expect_report = 1 "
                "ORDER BY created_at DESC LIMIT 200",
                [agent_id],
            )
        except Exception as e:
            log.warning(
                "inbox_void_inbound_query_failed",
                agent_id=agent_id, error=str(e),
            )
            return 0
        if not rows:
            return 0

        contracts = [
            _row_val(r, "reply_contract_id")
            for r in rows
            if _row_val(r, "reply_contract_id")
        ]
        closed: set[str] = set()
        if contracts:
            try:
                placeholders = ",".join("?" * len(contracts))
                closed_rows = await project_db.query(
                    agent_id,
                    f"SELECT DISTINCT reply_to FROM inbox "
                    f"WHERE reply_to IN ({placeholders})",
                    list(contracts),
                )
                closed = {
                    _row_val(r, "reply_to")
                    for r in closed_rows
                    if _row_val(r, "reply_to")
                }
            except Exception as e:
                log.warning(
                    "inbox_void_inbound_closed_query_failed",
                    agent_id=agent_id, error=str(e),
                )

        voided = 0
        note = f" 原因：{reason}" if reason else ""
        for r in rows:
            cid = _row_val(r, "reply_contract_id")
            asker = _row_val(r, "from_agent_id")
            if not cid or not asker or cid in closed:
                continue
            try:
                await self.send_message(
                    from_agent_id="system",
                    to_agent_id=asker,
                    message=(
                        "[ASK VOIDED] 你提的问题因收件人离开组织而作废，"
                        "不再需要回复，也不计入他的未收口账。[contract="
                        f"{cid}]{note}"
                    ),
                    message_type="system",
                    priority="normal",
                    wake=False,
                    reply_to=cid,
                    idempotency_key=f"ask-void-in-{cid}",
                )
                voided += 1
            except Exception as e:
                log.warning(
                    "inbox_void_inbound_failed",
                    agent_id=agent_id,
                    asker=asker,
                    contract=cid,
                    error=str(e),
                )
        if voided:
            log.info(
                "inbox_inbound_asks_voided",
                agent_id=agent_id, voided=voided,
                reason=reason or None,
            )
        return voided

    async def get_outstanding_ask_messages(
        self, to_agent_id: str, *, limit: int = 20
    ) -> list[dict]:
        """Open expect_report asks to this agent, including read=1.

        Contract still open until some row's ``reply_to`` matches
        ``reply_contract_id``. Does **not** mark unread or ACK. Structural
        ``expect_report`` only — no intent-from-wording.
        """
        await _ensure_schema(to_agent_id)
        try:
            # P1-5：排除集合单源自 wake_policy（non_human_sender_sql）。
            _not_frag, _not_params = non_human_sender_sql("i.")
            rows = await project_db.query(
                to_agent_id,
                "SELECT i.id, i.from_agent_id, i.to_agent_id, i.message, i.read, "
                "i.created_at, i.message_type, i.expect_report, i.priority, "
                "i.task_id, COALESCE(i.wake, 1) AS wake, i.wake_category, "
                "i.triage_batch_id, i.reply_contract_id, "
                "substr(i.message, 1, 80) AS snippet "
                "FROM inbox AS i "
                "WHERE i.to_agent_id = ? AND i.expect_report = 1 "
                f"AND {_not_frag} "
                "AND ("
                "  (i.reply_contract_id IS NOT NULL AND i.reply_contract_id NOT IN ("
                "    SELECT DISTINCT reply_to FROM inbox WHERE reply_to IS NOT NULL))"
                "  OR (i.reply_contract_id IS NULL AND i.read = 0)"
                ") ORDER BY i.created_at DESC LIMIT ?",
                [to_agent_id, *_not_params, int(limit)],
            )
            msgs = [self._row_to_msg(r) for r in rows]
            from_ids = [
                str(m.get("from_agent_id"))
                for m in msgs
                if m.get("from_agent_id")
            ]
            names: dict[str, str] = {}
            if from_ids:
                placeholders = ",".join("?" * len(from_ids))
                agent_rows = await project_db.query(
                    to_agent_id,
                    f"SELECT id, name FROM agents WHERE id IN ({placeholders})",
                    from_ids,
                )
                for a in agent_rows:
                    aid = _row_val(a, "id")
                    if aid:
                        names[str(aid)] = str(_row_val(a, "name") or "")
            for m in msgs:
                fid = m.get("from_agent_id")
                if fid and str(fid) in names:
                    m["from_name"] = names[str(fid)]
                if not m.get("snippet") and m.get("message"):
                    m["snippet"] = str(m["message"]).replace("\n", " ").strip()[:80]
            return msgs
        except Exception as e:
            log.debug("inbox_outstanding_ask_messages_failed", error=str(e))
            return []

    async def waive_reply_contracts(
        self,
        agent_id: str,
        items: list[dict],
        *,
        reason: str = "escape_valve",
    ) -> int:
        """Close open reply contracts by writing ``reply_to`` rows (TEST14).

        Escape valve previously only ``mark_read`` — after P1a pre_check is
        contract-based, mark_read alone left ``commit_turn`` hard-rejecting.
        Each item: ``{"contract_id": str, "to_agent_id": str}`` (to = original asker).
        Returns number of contracts newly closed.
        """
        await _ensure_schema(agent_id)
        closed_n = 0
        now_ms = int(time.time() * 1000)
        for item in items:
            cid = (item.get("contract_id") or "").strip()
            to_id = (item.get("to_agent_id") or "").strip()
            if not cid or not to_id:
                continue
            try:
                existing = await project_db.query(
                    agent_id,
                    "SELECT 1 AS ok FROM inbox WHERE reply_to = ? LIMIT 1",
                    [cid],
                )
                if existing:
                    continue
                msg_id = str(uuid.uuid4())
                await project_db.execute(
                    agent_id,
                    "INSERT INTO inbox (id, from_agent_id, to_agent_id, message, "
                    "read, created_at, message_type, expect_report, priority, "
                    "task_id, wake, idempotency_key, delivered, wake_category, "
                    "reply_contract_id, reply_to, delivery_state) "
                    "VALUES (?, ?, ?, ?, 1, ?, 'system', 0, 'normal', NULL, "
                    "0, NULL, 0, NULL, NULL, ?, 'pending')",
                    [
                        msg_id,
                        agent_id,
                        to_id,
                        f"[CONTRACT_WAIVED:{reason}] reply obligation released",
                        now_ms,
                        cid,
                    ],
                )
                closed_n += 1
            except Exception as e:
                log.debug(
                    "inbox_waive_contract_failed",
                    contract=cid[:8],
                    error=str(e),
                )
        if closed_n:
            log.info(
                "inbox_reply_contracts_waived",
                agent_id=agent_id,
                count=closed_n,
                reason=reason,
            )
        return closed_n

    async def get_sent_recipients_since(
        self, agent_id: str, since_ms: int
    ) -> set[str]:
        """Recipients (to_agent_id) this agent successfully messaged since ``since_ms``.

        reply_required 硬门用：inbox 落库即 send_message/message 工具成功
        送达的 DB 证据（工具调用本身可能失败，以落库为准）。
        """
        await _ensure_schema(agent_id)
        try:
            rows = await project_db.query(
                agent_id,
                "SELECT DISTINCT to_agent_id FROM inbox "
                "WHERE from_agent_id = ? AND created_at >= ?",
                [agent_id, int(since_ms)],
            )
            return {
                r["to_agent_id"]
                for r in rows
                if _row_val(r, "to_agent_id")
            }
        except Exception as e:
            log.debug("inbox_sent_since_failed", error=str(e))
            return set()

    async def get_replied_contracts_since(
        self, agent_id: str, since_ms: int
    ) -> set[str]:
        """Reply contract IDs that this agent has closed since ``since_ms``.

        Returns the set of reply_to values from messages sent by this agent.
        Used by collect_unreplied_asks to deterministically check if a
        reply contract has been fulfilled.
        """
        await _ensure_schema(agent_id)
        try:
            rows = await project_db.query(
                agent_id,
                "SELECT DISTINCT reply_to FROM inbox "
                "WHERE from_agent_id = ? AND created_at >= ? "
                "AND reply_to IS NOT NULL",
                [agent_id, int(since_ms)],
            )
            return {
                r["reply_to"] for r in rows if _row_val(r, "reply_to")
            }
        except Exception as e:
            log.debug("inbox_replied_contracts_failed", error=str(e))
            return set()

    async def get_pending_ids_since(
        self, agent_id: str, since_ms: int
    ) -> list[str]:
        """Unread wake=1 message ids created at/after ``since_ms`` (mid-turn)."""
        await _ensure_schema(agent_id)
        try:
            rows = await project_db.query(
                agent_id,
                "SELECT id FROM inbox "
                "WHERE to_agent_id = ? AND read = 0 "
                "AND COALESCE(wake, 1) = 1 AND created_at >= ? "
                "ORDER BY created_at ASC",
                [agent_id, int(since_ms)],
            )
            # Row 没有 .get()——旧写法在有未读行时必抛 AttributeError，
            # 被下方 except 吞成恒空列表（潜伏雷，同 415 已知坑）。
            return [r["id"] for r in rows if r["id"]]
        except Exception as e:
            log.debug("inbox_pending_since_failed", error=str(e))
            return []

    async def list_parked_messages(self, agent_id: str, limit: int = 50) -> list[dict]:
        await _ensure_schema(agent_id)
        rows = await project_db.query(
            agent_id,
            "SELECT id, from_agent_id, to_agent_id, message, read, created_at, "
            "message_type, expect_report, priority, task_id, "
            "COALESCE(wake, 0) AS wake, COALESCE(parked, 0) AS parked "
            "FROM inbox "
            "WHERE to_agent_id = ? AND COALESCE(parked, 0) = 1 AND read = 0 "
            "ORDER BY created_at ASC LIMIT ?",
            [agent_id, limit],
        )
        return [self._row_to_msg(r) for r in rows]

    async def deliver_parked_briefing(self, agent_id: str) -> tuple[int, bool]:
        """Activate: coalesce parked inbox into one wake message; clear parked rows.

        Returns (parked_cleared_count, briefing_sent).
        """
        parked = await self.list_parked_messages(agent_id)
        if not parked:
            return 0, False

        # Resolve sender names for a short digest
        lines: list[str] = []
        for m in parked[:12]:
            preview = (m.get("message") or "").replace("\n", " ").strip()[:100]
            lines.append(f"- from={m.get('from_agent_id', '?')[:8]}…: {preview}")
        extra = len(parked) - len(lines)
        if extra > 0:
            lines.append(f"- …另有 {extra} 条已折叠")

        briefing = (
            f"[RESUME AFTER OFF-DUTY] 下班期间积压 {len(parked)} 条待处理消息"
            f"（已合并，避免复工踩踏）。请按优先级处理：\n"
            + "\n".join(lines)
        )

        ids = [m["id"] for m in parked if m.get("id")]
        await self.mark_read_by_ids(agent_id, ids)
        # Clear parked flag even if already marked read
        try:
            await project_db.execute(
                agent_id,
                "UPDATE inbox SET parked = 0 WHERE to_agent_id = ? AND COALESCE(parked, 0) = 1",
                [agent_id],
            )
        except Exception as e:
            log.warning("clear_parked_flag_failed", agent_id=agent_id, error=str(e))

        # One coalesced wake from system — wakes the agent once
        await self.send_message(
            from_agent_id="system",
            to_agent_id=agent_id,
            message=briefing,
            message_type="resume_briefing",
            priority="normal",
            expect_report=False,
            wake=True,
        )
        log.info(
            "resume_briefing_sent",
            agent_id=agent_id,
            parked_cleared=len(ids),
        )
        return len(ids), True

    @staticmethod
    def _row_to_msg(r) -> dict:
        keys = r.keys() if hasattr(r, "keys") else []
        return {
            "id": r["id"],
            "from_agent_id": r["from_agent_id"],
            "to_agent_id": r["to_agent_id"],
            "message": r["message"],
            "read": bool(r["read"]),
            "created_at": r["created_at"],
            "message_type": r["message_type"] if "message_type" in keys else "normal",
            "expect_report": bool(r["expect_report"]) if "expect_report" in keys else False,
            "priority": r["priority"] if "priority" in keys else "normal",
            "task_id": r["task_id"] if "task_id" in keys else None,
            "wake": bool(r["wake"]) if "wake" in keys else True,
            "parked": bool(r["parked"]) if "parked" in keys else False,
            "wake_category": r["wake_category"] if "wake_category" in keys else None,
            "triage_batch_id": (
                r["triage_batch_id"] if "triage_batch_id" in keys else None
            ),
            "reply_contract_id": (
                r["reply_contract_id"] if "reply_contract_id" in keys else None
            ),
            "reply_to": r["reply_to"] if "reply_to" in keys else None,
            "snippet": (
                r["snippet"] if "snippet" in keys and r["snippet"] is not None else None
            ),
        }
