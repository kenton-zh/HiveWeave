"""0B 三件（P1-5 / P1-6 / P1-7）的守卫。

判据来源：`docs/platform-issue-research/repair-spec-2026-11-04-TEST_DSH_94.md`
- P1-5：`fact='outcome_unknown'` ⇒ 布尔列 1；`fact=None` 不得冲刷既有 1。
- P1-6：sweep 的 `ended_at` 由「最后活动 step」派生，不是清扫时刻；
         混合场景必须取**标量 MAX**（专抓 v1 的 COALESCE 错：会得 T+3s）。
- P1-7：占位 usage 行写模型名 + `request_type='placeholder'`；Meta 不可达时回落。

另有两条**登记位**守卫：`ended_at_source` 必须在 4 处同时登记
（schema DDL / schema ALTER / 列自检 / `_FACT_COLUMNS`）—— 漏一处就是
「新库有列、存量库没有」的分叉，写列时直接报错。
"""

from __future__ import annotations

import sqlite3

import pytest

from hiveweave.services.run_ledger import RunLedger, sweep_stale_agent_runs
from hiveweave.db import project as project_db


# ── 夹具 ──────────────────────────────────────────────

class _AsyncCursor:
    def __init__(self, cur):
        self._cur = cur

    async def fetchall(self):
        return self._cur.fetchall()

    async def fetchone(self):
        return self._cur.fetchone()

    async def close(self):
        pass


class _SweepConn:
    """sweep 的共享连接桩（aiosqlite 形状）。"""

    def __init__(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        self.conn.execute(
            "CREATE TABLE agent_runs ("
            "id TEXT PRIMARY KEY, agent_id TEXT, status TEXT, started_at INTEGER, "
            "lease_expires_at INTEGER, ended_at INTEGER, ended_at_source TEXT, "
            "error_reason TEXT, result_summary TEXT, error_code TEXT, "
            "actual_llm_calls INTEGER DEFAULT 0, "
            "inflight_request_started_at INTEGER)"
        )
        self.conn.execute(
            "CREATE TABLE run_steps ("
            "id TEXT PRIMARY KEY, run_id TEXT, step_index INTEGER, step_type TEXT, "
            "tool_name TEXT, status TEXT, error TEXT, started_at INTEGER, "
            "ended_at INTEGER, started INTEGER, outcome_unknown INTEGER DEFAULT 0, "
            "not_started INTEGER DEFAULT 0, timeout_kind TEXT)"
        )
        self.conn.commit()

    async def execute(self, sql, params=None):
        return _AsyncCursor(self.conn.execute(sql, params or []))

    async def commit(self):
        self.conn.commit()

    def seed(self, *, started=1_000, steps=()):
        self.conn.execute(
            "INSERT INTO agent_runs (id, agent_id, status, started_at) "
            "VALUES ('run-x', 'a1', 'running', ?)", [started])
        for i, (st, en) in enumerate(steps):
            self.conn.execute(
                "INSERT INTO run_steps (id, run_id, step_index, step_type, "
                "tool_name, status, started_at, ended_at) "
                "VALUES (?, 'run-x', ?, 'tool', 'bash', 'completed', ?, ?)",
                ["st%d" % i, i, st, en])
        self.conn.commit()

    def run_row(self):
        return self.conn.execute(
            "SELECT ended_at, ended_at_source FROM agent_runs WHERE id='run-x'"
        ).fetchone()


class _ProjectDb:
    """record_step_end / 占位行用的最小 project_db 桩。"""

    def __init__(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        self.conn.execute(
            "CREATE TABLE run_steps (id TEXT PRIMARY KEY, run_id TEXT, "
            "step_index INTEGER, step_type TEXT, tool_name TEXT, "
            "status TEXT NOT NULL DEFAULT 'pending', result_hash TEXT, "
            "result_size INTEGER, result_excerpt TEXT, error TEXT, "
            "started_at INTEGER, ended_at INTEGER, duration_ms INTEGER, "
            "runner_failed INTEGER DEFAULT 0, command_failed INTEGER DEFAULT 0, "
            "injection_applied INTEGER DEFAULT 0, timeout_kind TEXT, "
            "timeout_ms INTEGER, outcome_unknown INTEGER DEFAULT 0, "
            "not_started INTEGER DEFAULT 0, started INTEGER DEFAULT 0, "
            "enforcement TEXT, git_hardened INTEGER, executed INTEGER, "
            "denied_by TEXT, blocked_by_environment INTEGER, sealed_by TEXT, "
            "exception_type TEXT, is_platform_bug INTEGER, exit_code INTEGER, "
            "output_empty INTEGER, truncated INTEGER, fact TEXT, "
            "disk_bytes_written INTEGER, disk_limit_hit INTEGER, "
            "proc_tree_reaped INTEGER)"
        )
        self.conn.execute(
            "CREATE TABLE agent_runs (id TEXT PRIMARY KEY, agent_id TEXT, "
            "status TEXT, started_at INTEGER, actual_llm_calls INTEGER DEFAULT 0, "
            "result_summary TEXT)"
        )
        self.conn.execute("CREATE TABLE llm_usage (id TEXT PRIMARY KEY, "
                          "agent_id TEXT, project_id TEXT, run_id TEXT, task_id TEXT, "
                          "model_id TEXT, request_type TEXT, provider TEXT, "
                          "input_tokens INTEGER, output_tokens INTEGER, "
                          "cache_read_tokens INTEGER, cache_creation_tokens INTEGER, "
                          "total_tokens INTEGER, duration_ms INTEGER, "
                          "cold_start INTEGER, creation_unreported INTEGER, "
                          "created_at INTEGER)")
        self.conn.execute("CREATE TABLE agents (id TEXT PRIMARY KEY, model_id TEXT)")
        self.conn.commit()

    async def execute(self, agent_id, sql, params=None):
        self.conn.execute(sql, params or [])
        self.conn.commit()

    async def query(self, agent_id, sql, params=None):
        return self.conn.execute(sql, params or []).fetchall()

    async def query_one(self, agent_id, sql, params=None):
        rows = await self.query(agent_id, sql, params)
        return rows[0] if rows else None


# ── P1-5 ──────────────────────────────────────────────

@pytest.mark.asyncio
async def test_fact_outcome_unknown_projects_to_bool(monkeypatch):
    """①`fact='outcome_unknown'` ⇒ 布尔列 1（改前恒 0，即阳性对照）。"""
    fake = _ProjectDb()
    fake.conn.execute(
        "INSERT INTO run_steps (id, run_id, step_index, step_type, tool_name, status) "
        "VALUES ('s1', 'r1', 0, 'tool', 'bash', 'running')")
    fake.conn.commit()
    monkeypatch.setattr(
        "hiveweave.services.run_ledger.project_db", fake, raising=True)
    await RunLedger().record_step_end(
        "a1", "s1", status="failed", error="unknown", fact="outcome_unknown")
    row = fake.conn.execute(
        "SELECT outcome_unknown, fact FROM run_steps WHERE id='s1'").fetchone()
    assert row["outcome_unknown"] == 1
    assert row["fact"] == "outcome_unknown"


@pytest.mark.asyncio
async def test_fact_none_does_not_clear_existing_flag(monkeypatch):
    """③`fact=None` 不得把既有 1 冲成 0。"""
    fake = _ProjectDb()
    fake.conn.execute(
        "INSERT INTO run_steps (id, run_id, step_index, step_type, tool_name, "
        "status, outcome_unknown) VALUES ('s2', 'r1', 0, 'tool', 'bash', "
        "'running', 1)")
    fake.conn.commit()
    monkeypatch.setattr(
        "hiveweave.services.run_ledger.project_db", fake, raising=True)
    await RunLedger().record_step_end("a1", "s2", status="failed", error="e")
    assert fake.conn.execute(
        "SELECT outcome_unknown FROM run_steps WHERE id='s2'").fetchone()[0] == 1


# ── P1-6 ──────────────────────────────────────────────

async def _sweep(monkeypatch, conn, now):
    from contextlib import asynccontextmanager

    async def fake_ensure(ws):
        return conn

    @asynccontextmanager
    async def _lock_cm(ws):
        yield

    async def fake_lock(ws):
        return _lock_cm(ws)

    monkeypatch.setattr(project_db, "ensure_project_db", fake_ensure)
    monkeypatch.setattr(project_db, "get_workspace_write_lock", fake_lock)
    return await sweep_stale_agent_runs("/tmp/fake-0b-ws")


@pytest.mark.asyncio
async def test_sweep_derives_ended_at_from_last_step(monkeypatch):
    """①step 结束于 T+5s、sweep 在 T+10h ⇒ ended_at=T+5s / derived_step。"""
    conn = _SweepConn()
    conn.seed(steps=[(1_000, 6_000)])
    await _sweep(monkeypatch, conn, now=None)
    row = conn.run_row()
    assert row["ended_at"] == 6_000
    assert row["ended_at_source"] == "derived_step"


@pytest.mark.asyncio
async def test_sweep_open_step_uses_started_at(monkeypatch):
    """②全孤儿 step ⇒ 取 step.started_at / derived_step_open。"""
    conn = _SweepConn()
    conn.seed(steps=[(9_000, None)])
    await _sweep(monkeypatch, conn, now=None)
    row = conn.run_row()
    assert row["ended_at"] == 9_000
    assert row["ended_at_source"] == "derived_step_open"


@pytest.mark.asyncio
async def test_sweep_mixed_takes_max_not_coalesce(monkeypatch):
    """③混合：已结束 T+3s + 孤儿 T+9s ⇒ 取 T+9s（COALESCE 口径会得 4_000）。"""
    conn = _SweepConn()
    conn.seed(steps=[(1_000, 4_000), (10_000, None)])
    await _sweep(monkeypatch, conn, now=None)
    row = conn.run_row()
    assert row["ended_at"] == 10_000
    # 胜出的是孤儿 step 的 started_at ⇒ 来源必须是 derived_step_open
    # （标成 derived_step 会把「被掐在步中」的信号抹掉）
    assert row["ended_at_source"] == "derived_step_open"


@pytest.mark.asyncio
async def test_sweep_without_steps_falls_back_to_started(monkeypatch):
    """④无 step ⇒ ended_at=started_at / sweep_now。"""
    conn = _SweepConn()
    conn.seed(steps=[])
    await _sweep(monkeypatch, conn, now=None)
    row = conn.run_row()
    assert row["ended_at"] == 1_000
    assert row["ended_at_source"] == "sweep_now"


# ── P1-7 ──────────────────────────────────────────────

@pytest.mark.asyncio
async def test_placeholder_writes_model_name_and_request_type(monkeypatch):
    """①占位行写模型名（非 UUID）+ request_type='placeholder'。"""
    fake = _ProjectDb()
    fake.conn.execute("INSERT INTO agents (id, model_id) VALUES "
                      "('a1', '11111111-2222-3333-4444-555555555555')")
    fake.conn.execute(
        "INSERT INTO agent_runs (id, agent_id, status, started_at, actual_llm_calls) "
        "VALUES ('r1', 'a1', 'error', 1000, 3)")
    fake.conn.commit()
    monkeypatch.setattr(
        "hiveweave.services.run_ledger.project_db", fake, raising=True)

    async def _q(sql, params=None):
        assert "llm_models" in sql
        # 取的是 model_id（provider 串），不是 name（展示名）—— 正常行写的是前者
        return {"model_id": "deepseek-v4.1-flash", "provider_type": "openai"}

    monkeypatch.setattr("hiveweave.db.meta.query_one", _q, raising=True)
    await RunLedger()._insert_placeholder_usage_for_dead_run("a1", "r1", "boom", 2_000)
    row = fake.conn.execute(
        "SELECT model_id, request_type, provider FROM llm_usage").fetchone()
    assert row["model_id"] == "deepseek-v4.1-flash"
    assert row["request_type"] == "placeholder"
    assert row["provider"] == "openai"


@pytest.mark.asyncio
async def test_placeholder_falls_back_when_meta_unreachable(monkeypatch):
    """④Meta 不可达 ⇒ 回落原值、照常记账、不抛。"""
    fake = _ProjectDb()
    fake.conn.execute("INSERT INTO agents (id, model_id) VALUES ('a1', 'uuid-x')")
    fake.conn.execute(
        "INSERT INTO agent_runs (id, agent_id, status, started_at, actual_llm_calls) "
        "VALUES ('r1', 'a1', 'error', 1000, 3)")
    fake.conn.commit()
    monkeypatch.setattr(
        "hiveweave.services.run_ledger.project_db", fake, raising=True)

    async def _boom(sql, params=None):
        raise RuntimeError("meta down")

    monkeypatch.setattr("hiveweave.db.meta.query_one", _boom, raising=True)
    await RunLedger()._insert_placeholder_usage_for_dead_run("a1", "r1", "boom", 2_000)
    row = fake.conn.execute(
        "SELECT model_id, request_type FROM llm_usage").fetchone()
    assert row["model_id"] == "uuid-x"
    assert row["request_type"] == "placeholder"


# ── 登记位守卫（三处登记纪律）────────────────────────────

def test_ended_at_source_registered_in_all_four_places():
    """漏一处 = 新库有列 / 存量库没有 ⇒ 写列即报错。"""
    from pathlib import Path

    root = Path(__file__).resolve().parents[1] / "src" / "hiveweave"
    schema = (root / "db" / "schema.py").read_text(encoding="utf-8")
    ledger = (root / "services" / "run_ledger.py").read_text(encoding="utf-8")

    assert "ended_at_source TEXT," in schema, "① CREATE DDL 未登记"
    assert "ALTER TABLE agent_runs ADD COLUMN ended_at_source TEXT" in schema, \
        "② ALTER 迁移清单未登记"
    assert '"agent_runs": {"inflight_request_started_at", "error_code", ' \
           '"ended_at_source"}' in schema, "③ 列自检白名单未登记"
    assert '("ended_at_source", "TEXT")' in ledger, "④ _FACT_COLUMNS 未登记"


# ── P1-7 第二条写入口（sweep 占位）──────────────────────
# 审计发现：只改 dead-run 路径时，sweep 占位仍写 UUID + request_type NULL，
# 而真实库里占位行主要来自 sweep ⇒ 规格验收「UUID 行 = 0」永远打不穿。

@pytest.mark.asyncio
async def test_swept_placeholder_also_writes_placeholder_type(monkeypatch):
    from hiveweave.services.run_ledger import (
        _insert_placeholder_usage_for_swept_runs,
    )

    conn = _SweepConn()
    conn.conn.execute("CREATE TABLE agents (id TEXT PRIMARY KEY, model_id TEXT)")
    conn.conn.execute(
        "CREATE TABLE llm_usage (id TEXT PRIMARY KEY, agent_id TEXT, "
        "project_id TEXT, run_id TEXT, task_id TEXT, model_id TEXT, "
        "request_type TEXT, provider TEXT, input_tokens INTEGER, "
        "output_tokens INTEGER, cache_read_tokens INTEGER, "
        "cache_creation_tokens INTEGER, total_tokens INTEGER, "
        "duration_ms INTEGER, cold_start INTEGER, creation_unreported INTEGER, "
        "created_at INTEGER)")
    conn.conn.execute("INSERT INTO agents VALUES ('a1', 'uuid-ref-1')")
    conn.conn.commit()

    async def _q(sql, params=None):
        return {"model_id": "deepseek-v4.1-flash", "provider_type": "openai"}

    monkeypatch.setattr("hiveweave.db.meta.query_one", _q)
    rows = [{"id": "run-x", "agent_id": "a1", "actual_llm_calls": 2,
             "result_summary": ""}]
    await _insert_placeholder_usage_for_swept_runs(conn, rows, "swept", 2_000, None)
    row = conn.conn.execute(
        "SELECT model_id, request_type, provider FROM llm_usage").fetchone()
    assert row["model_id"] == "deepseek-v4.1-flash"
    assert row["request_type"] == "placeholder"
    assert row["provider"] == "openai"
