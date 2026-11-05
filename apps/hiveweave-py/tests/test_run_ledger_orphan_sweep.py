"""M3 回归测试 — 孤儿 run_steps 清扫 + record_step_end 有界重试。

背景：record_step_end 的 SELECT+UPDATE 曾失败仅 log.warning 无重试，
slack-clone_03 实测 6 行孤儿 step（run 已完成但 step 永远 running，
跨 17 小时）。修复：create_activation 开头清扫孤儿步骤 + record_step_end
UPDATE 有界重试（2 次，50/100ms 退避）。
"""
from __future__ import annotations

import asyncio
import sqlite3
from contextlib import ExitStack
from unittest.mock import AsyncMock, patch

from hiveweave.services.run_ledger import RunLedger

_SCHEMA = [
    "CREATE TABLE agent_activations ("
    "id TEXT PRIMARY KEY, agent_id TEXT, trigger_type TEXT, trigger_source TEXT, "
    "trigger_detail TEXT, inbox_msg_ids TEXT, interrupted_run_id TEXT, "
    "checkpoint_summary TEXT, created_at INTEGER)",
    # agent_runs 带上事实位列（与 _FACT_COLUMNS 对齐）——这样 _ensure_fact_columns
    # 的 ALTER 走 "duplicate column" 幂等路径，测试不依赖 _fact_columns_ready
    # 的跨测试缓存（否则第二个测试会因缓存命中而 ALTER 被跳过 → 列缺失）。
    # 批20 修复3：complete/interrupt/error_run 会写 ended_at / result_summary /
    # checkpoint_data —— fake schema 必须带上，否则 run 终态 UPDATE 走异常分支。
    "CREATE TABLE agent_runs ("
    "id TEXT PRIMARY KEY, agent_id TEXT, activation_id TEXT, "
    "status TEXT NOT NULL DEFAULT 'running', started_at INTEGER, "
    # P1-6（TEST_DSH_94 轮）：三条收口路径写 ended_at_source='observed'，
    # fake schema 必须带上，否则终态 UPDATE 走异常分支（步骤不再收口）。
    "ended_at INTEGER, ended_at_source TEXT, result_summary TEXT, "
    "checkpoint_data TEXT, "
    # F7 补出口（TEST_DSH_50/51）：孤儿步骤的 timeout_kind 归属要看 run 的
    # error_reason 是否总超时，所以 fake schema 必须带上这一列。
    "error_reason TEXT, error_code TEXT, "
    "empty_stream INTEGER DEFAULT 0, cache_verdict TEXT, "
    "cache_drifts TEXT, orphan_steps INTEGER DEFAULT 0)",
    "CREATE TABLE run_steps ("
    "id TEXT PRIMARY KEY, run_id TEXT, step_index INTEGER, step_type TEXT, "
    "tool_name TEXT, tool_call_id TEXT, tool_args_hash TEXT, "
    "status TEXT NOT NULL DEFAULT 'pending', result_hash TEXT, result_size INTEGER, "
    "result_excerpt TEXT, error TEXT, started_at INTEGER, ended_at INTEGER, "
    "duration_ms INTEGER, "
    # F4/F7 事实位（2026-08-30 加列；本文件 2026-09-10 补进 schema）
    "runner_failed INTEGER DEFAULT 0, command_failed INTEGER DEFAULT 0, "
    "injection_applied INTEGER DEFAULT 0, timeout_kind TEXT, timeout_ms INTEGER, "
    # L5 第三/第四格（2026-09-11）：孤儿步骤的「结果未知」与「从未开始」
    "outcome_unknown INTEGER DEFAULT 0, not_started INTEGER DEFAULT 0, "
    # TEST_DSH_54 #2（2026-09-12）：第五格 —— 「已开始执行」事实位。
    # 区分「从未派发」（started=0）与「执行中被掐死」（started=1）。
    "started INTEGER DEFAULT 0)",
]


class _FakeDb:
    """最小内存 stand-in for project_db：执行 run_ledger 的 SQL 并记账。

    所有调用发生在同一线程（asyncio.run 的循环线程），plain sqlite3 安全。
    """

    def __init__(self) -> None:
        self.conn = sqlite3.connect(":memory:")
        for sql in _SCHEMA:
            self.conn.execute(sql)
        self.conn.commit()
        self.executed: list[tuple[str, list]] = []
        self.fail_first_update = False

    async def execute(self, agent_id: str, sql: str, params=None) -> None:
        params = params or []
        self.executed.append((sql, params))
        if self.fail_first_update and sql.strip().startswith("UPDATE run_steps"):
            self.fail_first_update = False
            # 锁竞争在真实链路是 sqlite3.OperationalError（busy_timeout 耗尽）；
            # run_ledger 只对该类型重试，RuntimeError 属非瞬断直接放弃（复审收窄）。
            raise sqlite3.OperationalError("simulated sqlite lock")
        self.conn.execute(sql, params)
        self.conn.commit()

    async def query(self, agent_id: str, sql: str, params=None):
        """只读查询（run 级 orphan_steps 聚合走这里）。"""
        return self.conn.execute(sql, params or []).fetchall()

    async def schema_marker_key_for_agent(self, agent_id: str):
        return ("fake-ws", 1)

    def seed_run_step(self, run_id: str, step_id: str, run_status: str,
                      step_status: str = "running",
                      error_reason: str | None = None,
                      started: int | None = None,
                      error_code: str | None = None) -> None:
        self.conn.execute(
            "INSERT OR IGNORE INTO agent_runs (id, agent_id, status, started_at, "
            "error_reason, error_code) VALUES (?, 'a1', ?, 1000, ?, ?)",
            [run_id, run_status, error_reason, error_code],
        )
        self.conn.execute(
            "INSERT INTO run_steps (id, run_id, step_index, step_type, status, "
            "started_at, started) VALUES (?, ?, 0, 'llm_request', ?, 1000, ?)",
            [step_id, run_id, step_status, started],
        )
        self.conn.commit()

    def step_status(self, step_id: str) -> tuple[str, object, object]:
        row = self.conn.execute(
            "SELECT status, ended_at, error FROM run_steps WHERE id = ?",
            [step_id],
        ).fetchone()
        assert row is not None, f"step {step_id} not found"
        return row

    def activation_count(self) -> int:
        return self.conn.execute(
            "SELECT COUNT(*) FROM agent_activations"
        ).fetchone()[0]

    def step_timeout_kind(self, step_id: str):
        return self.conn.execute(
            "SELECT timeout_kind FROM run_steps WHERE id = ?", [step_id]
        ).fetchone()[0]

    def step_flags(self, step_id: str) -> tuple[object, object]:
        """L5：孤儿步骤的 (outcome_unknown, not_started)。"""
        return self.conn.execute(
            "SELECT outcome_unknown, not_started FROM run_steps WHERE id = ?",
            [step_id],
        ).fetchone()

    def run_orphan_steps(self, run_id: str):
        """TEST_DSH_54 #2：run 级孤儿计数事实位。"""
        return self.conn.execute(
            "SELECT orphan_steps FROM agent_runs WHERE id = ?", [run_id]
        ).fetchone()[0]


def _patched_db(fake: _FakeDb):
    """把 run_ledger 用到的 project_db 面全部接到 fake 上（单一上下文管理器，
    保持所有既有调用点 `with _patched_db(fake):` 不变）。

    query / schema_marker_key_for_agent 必须一起接：run 级 orphan_steps 聚合
    与事实位列补列都走它们，漏接会让新逻辑静默落进 except 分支。
    """
    stack = ExitStack()
    stack.enter_context(
        patch("hiveweave.services.run_ledger.project_db.execute", new=fake.execute)
    )
    stack.enter_context(
        patch("hiveweave.services.run_ledger.project_db.query", new=fake.query)
    )
    stack.enter_context(
        patch(
            "hiveweave.services.run_ledger.project_db.schema_marker_key_for_agent",
            new=fake.schema_marker_key_for_agent,
        )
    )
    return stack


def test_create_activation_sweeps_orphan_steps_of_ended_run():
    """① 已完成 run + running step → create_activation 后 step 被清扫为 error。"""
    fake = _FakeDb()
    fake.seed_run_step("r1", "s1", "completed")
    fake.seed_run_step("r1", "s2", "completed")
    ledger = RunLedger()

    with _patched_db(fake):
        asyncio.run(ledger.create_activation("a1", "wake"))

    for sid in ("s1", "s2"):
        status, ended_at, error = fake.step_status(sid)
        assert status == "error"
        assert ended_at is not None
        assert "orphan" in error


def test_swept_orphan_carries_outcome_unknown_and_retry_guide():
    """L5：清扫的孤儿步骤带第三格事实位 + DSH 三段式重试指引原文。

    分野照 DSH `repair.ts:14-18`：调用**已记录**但结果未持久化 ⇒
    outcome_unknown=1（不是 not_started —— 那个留给 startup_sweep）。
    指引必须含「明确的可执行判据」，且**逐字**保留 "Do not retry blindly."
    """
    fake = _FakeDb()
    fake.seed_run_step("r1", "s1", "completed")
    ledger = RunLedger()

    with _patched_db(fake):
        asyncio.run(ledger.create_activation("a1", "wake"))

    outcome_unknown, not_started = fake.step_flags("s1")
    assert outcome_unknown == 1, "孤儿步骤必须声明 outcome_unknown"
    assert not_started == 0, "本清扫不是 not_started 语义（那是 startup_sweep）"

    _status, _ended, error = fake.step_status("s1")
    # 回溯锚点保留（既有 F7 timeout_kind 回填靠它匹配）
    assert error.startswith("orphan step swept")
    # 三段式指引逐字校验（照抄 DSH repair.ts:106）
    assert "Its outcome is unknown." in error
    assert "retry only if the operation is read-only or idempotent" in error
    assert "first verify external state or ask the user" in error
    assert "Do not retry blindly." in error


def test_create_activation_keeps_steps_of_running_run():
    """② running 中的 run 的 step 不被清扫；仅结束 run 的被清扫。"""
    fake = _FakeDb()
    fake.seed_run_step("r-running", "s-running", "running")
    fake.seed_run_step("r-done", "s-done", "completed")
    ledger = RunLedger()

    with _patched_db(fake):
        asyncio.run(ledger.create_activation("a1", "wake"))

    assert fake.step_status("s-running")[0] == "running"
    assert fake.step_status("s-done")[0] == "error"
    assert fake.activation_count() == 1


def test_swept_orphan_of_hard_timeout_run_gets_timeout_kind_turn():
    """F7 补出口（TEST_DSH_50/51）：整轮兜底超时的 run，其孤儿步骤要带
    timeout_kind='turn' —— 这是「超时不可分类」的唯一漏网出口。

    实测基线：4 个 600s 硬杀 run（50 ×1 / 51 ×3）的末步 timeout_kind 全 NULL。
    """
    fake = _FakeDb()
    fake.seed_run_step("r-timeout", "s-timeout", "error",
                       error_reason="ValueError: 请求总超时")
    ledger = RunLedger()

    with _patched_db(fake):
        asyncio.run(ledger.create_activation("a1", "wake"))

    assert fake.step_status("s-timeout")[0] == "error"
    assert fake.step_timeout_kind("s-timeout") == "turn"


def test_swept_orphan_uses_error_code_when_text_is_neutral():
    """P0-3：结构化码优先 —— 文案不含「超时」也必须归到 turn。

    这是升级后新写入口的正常形态：error_reason 是 `TimeoutError: ...`，
    `error_code='turn_budget_exhausted'`。旧实现只看文案 ⇒ 这条会落
    `'swept'`，把「回合预算耗尽」混进「run 死因不明」。
    """
    fake = _FakeDb()
    fake.seed_run_step(
        "r-budget", "s-budget", "error",
        error_reason="TimeoutError: wall clock", started=1,
        error_code="turn_budget_exhausted",
    )
    ledger = RunLedger()

    with _patched_db(fake):
        asyncio.run(ledger.create_activation("a1", "wake"))

    assert fake.step_timeout_kind("s-budget") == "turn"


def test_swept_orphan_of_non_timeout_run_keeps_timeout_kind_null():
    """反向：非超时死亡的 run，其孤儿步骤盖 'swept'（A3 批3，2026-09-28）。

    旧期望是 NULL（「startup_sweep / cancel 造成的孤儿不是超时，不得误标」
    —— 该约束仍然成立：**不许标 'turn'/'command' 等超时值**）。A3 在此之上
    补了「被扫断」的专属值 'swept'：修「被扫断步骤与 record_step_end 写下的
    真失败（status='failed'）共用 error 系终态、九个分类位上不可分」的混同。
    'swept' 不是超时值 —— 语义是步骤级的「这一行的终态是清扫员写的」。
    """
    fake = _FakeDb()
    fake.seed_run_step("r-restart", "s-restart", "interrupted",
                       error_reason="startup_sweep: stale running run from prior process")
    ledger = RunLedger()

    with _patched_db(fake):
        asyncio.run(ledger.create_activation("a1", "wake"))

    assert fake.step_status("s-restart")[0] == "error"
    assert fake.step_timeout_kind("s-restart") == "swept"


def test_record_step_end_retries_after_update_failure():
    """③ UPDATE 首次失败（sqlite 锁竞争）→ 有界重试成功，status 落库 completed。"""
    fake = _FakeDb()
    fake.seed_run_step("r1", "s1", "completed")
    fake.fail_first_update = True
    ledger = RunLedger()

    with _patched_db(fake), patch(
        "hiveweave.services.run_ledger.project_db.query",
        AsyncMock(return_value=[{"started_at": 1000}]),
    ):
        asyncio.run(ledger.record_step_end("a1", "s1", "completed",
                                           result_hash="abc123"))

    updates = [sql for sql, _ in fake.executed
               if sql.strip().startswith("UPDATE run_steps")]
    assert len(updates) == 2, f"expected 2 attempts, got {len(updates)}"
    status, ended_at, _ = fake.step_status("s1")
    assert status == "completed"
    assert ended_at is not None
    row = fake.conn.execute(
        "SELECT result_hash, duration_ms FROM run_steps WHERE id = 's1'"
    ).fetchone()
    assert row[0] == "abc123"
    assert row[1] is not None


def test_record_step_end_exhausts_retries_without_raising():
    """重试耗尽后仍不抛异常（best-effort 语义），仅记 warning。"""
    fake = _FakeDb()
    fake.seed_run_step("r1", "s1", "completed")
    ledger = RunLedger()

    async def always_fail(*_a, **_k):
        raise RuntimeError("persistent lock")

    with patch("hiveweave.services.run_ledger.project_db.execute",
               new=always_fail), patch(
        "hiveweave.services.run_ledger.project_db.query",
        AsyncMock(return_value=[{"started_at": 1000}]),
    ), patch("hiveweave.services.run_ledger.log") as log:
        asyncio.run(ledger.record_step_end("a1", "s1", "completed"))

    assert log.warning.called
    assert len(fake.executed) == 0  # 未触达真实执行器（全被 mock 拦截）


# ── TEST_DSH_54 #2/#9：started 事实位把「从未派发」与「结果未知」分开 ──
#
# 报告原文（Layer 7 STEP 1）：
#   「agents/streaming.py:242 的 record_step_start（INSERT，status='running'）
#     发生在 :258 execute() **之前** —— 所以一行 running 记录无法区分
#     "从没派发执行"与"执行中被整轮超时掐死"。」
# 实测后果：116 步（含 submit_task×7 / update_task_status×12）被要求
# "先核实外部状态"；not_started 全库为 0。


def test_started_orphan_is_outcome_unknown_not_not_started():
    """started=1（执行中被掐死）⇒ outcome_unknown，**不是** not_started。

    这是 v1 稿会误判的那一类：把它标成 not_started 并配"可安全重试"，
    对 submit_task / dispatch_task 就是副作用双发。
    """
    fake = _FakeDb()
    fake.seed_run_step("r1", "s1", "completed", started=1)
    ledger = RunLedger()

    with _patched_db(fake):
        asyncio.run(ledger.create_activation("a1", "wake"))

    outcome_unknown, not_started = fake.step_flags("s1")
    assert outcome_unknown == 1
    assert not_started == 0
    _s, _e, error = fake.step_status("s1")
    assert error.startswith("orphan step swept")
    assert "Do not retry blindly." in error


def test_never_started_orphan_is_not_started():
    """started=0（从未派发）⇒ not_started + "没有副作用"文案。

    run 已结束、步骤仍 running、但执行从未开始 —— 这是"必然无副作用"的
    唯一一类，理应可以直接重试（不是"先核实外部状态"）。
    """
    fake = _FakeDb()
    fake.seed_run_step("r1", "s1", "completed", started=0)
    ledger = RunLedger()

    with _patched_db(fake):
        asyncio.run(ledger.create_activation("a1", "wake"))

    outcome_unknown, not_started = fake.step_flags("s1")
    assert not_started == 1
    assert outcome_unknown == 0
    _s, _e, error = fake.step_status("s1")
    assert error.startswith("orphan step never started")
    assert "had no side effect" in error
    # 反向断言：不得把"别盲目重试"的警告浪费在从未发生的调用上
    assert "Do not retry blindly." not in error


def test_legacy_null_started_falls_back_to_conservative_bucket():
    """存量行 started IS NULL（无法判定）⇒ 保守归 outcome_unknown。

    宁可少给"可安全重试"，不可错给 —— 错给的代价是副作用双发。
    """
    fake = _FakeDb()
    fake.seed_run_step("r1", "s1", "completed", started=None)
    ledger = RunLedger()

    with _patched_db(fake):
        asyncio.run(ledger.create_activation("a1", "wake"))

    outcome_unknown, not_started = fake.step_flags("s1")
    assert outcome_unknown == 1, "NULL 不可假定为'从未执行'"
    assert not_started == 0


def test_sweep_writes_run_level_orphan_steps_fact():
    """run 级事实位：不改 `completed` 终态枚举，但让孤儿计数可被机器读出。

    报告要求「run 不再报 completed 建议改用事实位（orphan_steps>0），
    不改终态枚举 —— 下游 UI 与回归脚本都按 completed 统计」。
    """
    fake = _FakeDb()
    fake.seed_run_step("r1", "s1", "completed", started=1)
    fake.seed_run_step("r1", "s2", "completed", started=0)
    ledger = RunLedger()

    with _patched_db(fake):
        asyncio.run(ledger.create_activation("a1", "wake"))

    assert fake.run_orphan_steps("r1") == 2
    # run 终态保持不动（本清扫不该改 run 状态）
    status = fake.conn.execute(
        "SELECT status FROM agent_runs WHERE id = 'r1'"
    ).fetchone()[0]
    assert status == "completed"


def test_mark_step_started_sets_flag():
    """mark_step_started 是 execute() 前一刻的落点位（streaming 调用它）。"""
    fake = _FakeDb()
    fake.seed_run_step("r1", "s1", "running", started=0)
    ledger = RunLedger()

    with _patched_db(fake):
        asyncio.run(ledger.mark_step_started("a1", "s1"))

    row = fake.conn.execute(
        "SELECT started FROM run_steps WHERE id = 's1'"
    ).fetchone()[0]
    assert row == 1


def test_mark_step_started_is_best_effort_on_failure():
    """落位失败不得炸运行时（漏置位只会让该行退回保守桶）。"""
    fake = _FakeDb()
    ledger = RunLedger()

    async def boom(*_a, **_k):
        raise sqlite3.OperationalError("locked")

    with patch("hiveweave.services.run_ledger.project_db.execute", new=boom):
        asyncio.run(ledger.mark_step_started("a1", "s1"))  # 不得抛

    # 失败即止：不得退到别的写入路径（唯一漏斗 = 不要偷偷补写）
    assert fake.executed == []


# ── TEST_DSH_54 #6：漂移明细落库（opaque 的 final 分类之外，要能答"哪一段"）──
#
# 报告原文：「真正仍缺的只有 drifts[] 那份明细（到底哪一段前缀漂了：
# compacted_drift？history_rewritten？），它只在日志；平台日志文件停在 09-08
# ⇒ 事后仍无法回答"漂移的是哪一段前缀"。」


def test_set_run_fact_persists_cache_drifts():
    """cache_drifts 必须真的落到 agent_runs —— 被 allowed 白名单漏掉会静默丢弃。"""
    fake = _FakeDb()
    fake.seed_run_step("r1", "s1", "completed", started=1)
    ledger = RunLedger()

    with _patched_db(fake):
        asyncio.run(
            ledger.set_run_fact(
                "a1", "r1",
                cache_verdict="drift_zero_hit",
                cache_drifts='["compacted_drift"]',
            )
        )

    row = fake.conn.execute(
        "SELECT cache_verdict, cache_drifts FROM agent_runs WHERE id = 'r1'"
    ).fetchone()
    assert row[0] == "drift_zero_hit"
    assert row[1] == '["compacted_drift"]', (
        "cache_drifts 不在 set_run_fact 的 allowed 白名单里就会被**静默丢弃**"
    )


def test_set_run_fact_persists_first_mismatch_index_in_cache_drifts():
    """issue-5 §3.2 ④(b)：first_mismatch_index 必须随 cache_drifts 落库。

    路径 = `agent._cache_drifts_payload`（构造载荷）→ `set_run_fact`（写库）。
    不放新列，直接进既有 JSON；此处锁死"下标被丢弃会转红"。
    """
    import json

    from hiveweave.agents.agent import _cache_drifts_payload

    fake = _FakeDb()
    fake.seed_run_step("r1", "s1", "completed", started=1)
    ledger = RunLedger()

    payload = _cache_drifts_payload(
        {"drifts": ["history_rewritten"], "first_mismatch_index": 41}
    )
    with _patched_db(fake):
        asyncio.run(
            ledger.set_run_fact(
                "a1", "r1",
                cache_verdict="drift_zero_hit",
                cache_drifts=payload,
            )
        )

    row = fake.conn.execute(
        "SELECT cache_verdict, cache_drifts FROM agent_runs WHERE id = 'r1'"
    ).fetchone()
    assert row[0] == "drift_zero_hit"
    decoded = json.loads(row[1])
    assert decoded["first_mismatch_index"] == 41
    assert decoded["drifts"] == ["history_rewritten"]


def test_set_run_fact_skips_none_drifts():
    """无漂移（None / 空）不写 —— 保持"未确定"语义，别把 NULL 写成 '[]'。"""
    fake = _FakeDb()
    fake.seed_run_step("r1", "s1", "completed", started=1)
    ledger = RunLedger()

    with _patched_db(fake):
        asyncio.run(
            ledger.set_run_fact("a1", "r1", cache_verdict="hit_ok", cache_drifts=None)
        )

    row = fake.conn.execute(
        "SELECT cache_verdict, cache_drifts FROM agent_runs WHERE id = 'r1'"
    ).fetchone()
    assert row[0] == "hit_ok"
    assert row[1] is None


# ── `started` 列的**迁移形态**（审计 2026-09-12 发现的反向危险）──────────
#
# 这条不是风格问题：SQLite 的 `ALTER TABLE ADD COLUMN … DEFAULT 0` 会给
# **存量行回填 0**（实测 legacy running 行读出 started=0，`IS NULL` 命中 0 行）。
# 于是升级前遗留的 running 行会落进 started=0 → 被判 "从未执行、无副作用、
# 可直接重试" —— 正是本次修复要消灭的那次**副作用双发邀请**。
# 因此该 ALTER **必须不带 DEFAULT**：存量行 → NULL → 保守归 outcome_unknown。
# 新行由 record_step_start 的 INSERT 显式写 0。


def test_started_migration_leaves_legacy_rows_null():
    """迁移 DDL 不得给 started 带 DEFAULT —— 否则存量行被回填成"从未执行"。"""
    from hiveweave.db import schema as schema_mod

    ddl = [
        s for s in schema_mod.PROJECT_DB_TABLES
        if isinstance(s, str) and "ADD COLUMN started" in s
    ]
    assert len(ddl) == 1, f"started 的 ALTER 应恰好一条，实得 {ddl}"
    assert "DEFAULT" not in ddl[0].upper(), (
        "`ALTER TABLE run_steps ADD COLUMN started … DEFAULT 0` 会把存量 running 行"
        "回填为 0 ⇒ 被误判为 not_started（'可直接重试'）⇒ 副作用双发风险。"
        f" 实测 DDL：{ddl[0]!r}"
    )


def test_sqlite_alter_with_default_would_backfill_zero():
    """把上一条的判据钉在 SQLite 的真实行为上（防止有人"简化"成 DEFAULT 0）。"""
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE legacy (id TEXT PRIMARY KEY, status TEXT)")
    conn.execute("INSERT INTO legacy VALUES ('s','running')")
    conn.execute("ALTER TABLE legacy ADD COLUMN started INTEGER")
    assert conn.execute(
        "SELECT started IS NULL FROM legacy"
    ).fetchone()[0] == 1, "不带 DEFAULT 时存量行必须是 NULL（保守桶入口）"

    conn.execute("ALTER TABLE legacy ADD COLUMN started2 INTEGER DEFAULT 0")
    assert conn.execute(
        "SELECT started2 FROM legacy"
    ).fetchone()[0] == 0, (
        "带 DEFAULT 0 会被回填成 0 —— 正是不可采用的写法"
    )





# ── 批20 修复3（N1）：run 落终态时同点收口未终态 run_steps ──────────────
#
# 实测（DSH browse 步）：步 00:31 开始、父 run 00:48 completed，步至今
# status='running' —— 运行期没有步级收口，只有 create_activation 的 M3 清扫
# （下次激活才跑）与 startup sweep 兜底。修法：complete_run / interrupt_run /
# error_run 这个单一咽喉（勿在 agents/completion.py 散改）同点收口。


def test_complete_run_finalizes_non_terminal_steps():
    """run 完成 ⇒ 未终态子步被收口为 interrupted；已终态子步不动。"""
    fake = _FakeDb()
    fake.seed_run_step("r1", "s-running", "running", step_status="running",
                       started=1)
    # 幂等对照：已终态步（completed / failed）必须原样
    fake.seed_run_step("r1", "s-done", "running", step_status="completed",
                       started=1)
    fake.seed_run_step("r1", "s-failed", "running", step_status="failed",
                       started=1)
    ledger = RunLedger()

    with _patched_db(fake):
        asyncio.run(ledger.complete_run("a1", "r1", "done"))

    status, ended_at, error = fake.step_status("s-running")
    assert status == "interrupted", "run completed 但仍 running 的步必须被收口"
    assert ended_at is not None
    assert error.startswith("run_completed: step orphaned at finalize")
    assert fake.step_timeout_kind("s-running") == "swept", (
        "终态是收口员写的 ⇒ timeout_kind='swept'（与 startup sweep 同语义）"
    )
    # 幂等：已终态步不动
    assert fake.step_status("s-done")[0] == "completed"
    assert fake.step_status("s-failed")[0] == "failed"
    run_status = fake.conn.execute(
        "SELECT status FROM agent_runs WHERE id = 'r1'"
    ).fetchone()[0]
    assert run_status == "completed"


def test_error_run_finalizes_with_run_error_prefix():
    """run error ⇒ 未终态步收口，error 前缀 run_error: step orphaned at finalize。"""
    fake = _FakeDb()
    fake.seed_run_step("r1", "s1", "running", step_status="running", started=0)
    ledger = RunLedger()

    with _patched_db(fake):
        asyncio.run(ledger.error_run("a1", "r1", "boom"))

    status, _ended, error = fake.step_status("s1")
    assert status == "interrupted"
    assert error.startswith("run_error: step orphaned at finalize")


def test_interrupt_run_finalizes_with_run_interrupted_prefix():
    """run interrupted ⇒ 未终态步收口，error 前缀 run_interrupted: ...。"""
    fake = _FakeDb()
    fake.seed_run_step("r1", "s1", "running", step_status="running")
    ledger = RunLedger()

    with _patched_db(fake):
        asyncio.run(ledger.interrupt_run("a1", "r1", "hard timeout"))

    status, _ended, error = fake.step_status("s1")
    assert status == "interrupted"
    assert error.startswith("run_interrupted: step orphaned at finalize")


def test_finalize_is_idempotent_on_repeat():
    """重复终态（重放/双写调用方）不重复改写 —— interrupted 已是终态。"""
    fake = _FakeDb()
    fake.seed_run_step("r1", "s1", "running", step_status="running", started=1)
    ledger = RunLedger()

    with _patched_db(fake):
        asyncio.run(ledger.complete_run("a1", "r1", "done"))
        _s1, _e1, err1 = fake.step_status("s1")
        asyncio.run(ledger.complete_run("a1", "r1", "done again"))

    _s2, _e2, err2 = fake.step_status("s1")
    assert _s2 == "interrupted"
    assert err2 == err1, "第二次 finalize 不得改写已收口步的 error 文案"


def test_finalize_does_not_double_write_with_activation_sweep():
    """对照 M3 清扫不双写：complete_run 收口后的步，create_activation 不再改写。

    M3 清扫的谓词是 `status = 'running'`；本修复把收口值定为 'interrupted'
    ⇒ 清扫不再命中 —— 孤儿步只有一个收口员。
    """
    fake = _FakeDb()
    fake.seed_run_step("r1", "s1", "running", step_status="running", started=1)
    ledger = RunLedger()

    with _patched_db(fake):
        asyncio.run(ledger.complete_run("a1", "r1", "done"))
        _s1, _e1, err1 = fake.step_status("s1")
        asyncio.run(ledger.create_activation("a1", "wake"))

    s2, _e2, err2 = fake.step_status("s1")
    assert s2 == "interrupted", "M3 清扫不得把已收口的步改成 error"
    assert err2 == err1
    # run 级 orphan_steps 事实位也不把已收口步计成 outcome_unknown/not_started
    assert fake.run_orphan_steps("r1") == 0


def test_finalize_skipped_when_run_update_fails():
    """run 终态 UPDATE 失败 ⇒ 不收步（「run 终态 ⇒ 步收口」单向蕴含）。"""
    fake = _FakeDb()
    fake.seed_run_step("r1", "s1", "running", step_status="running")
    ledger = RunLedger()

    real_execute = fake.execute

    async def guarded_execute(agent_id, sql, params=None):
        if sql.strip().startswith("UPDATE agent_runs"):
            raise RuntimeError("simulated run update failure")
        return await real_execute(agent_id, sql, params)

    with patch("hiveweave.services.run_ledger.project_db.execute",
               new=guarded_execute):
        asyncio.run(ledger.complete_run("a1", "r1", "done"))

    assert fake.step_status("s1")[0] == "running", (
        "run 仍 running ⇒ 步不得被收口（活 run 的步可能仍会被补 end）"
    )
