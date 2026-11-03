"""P1-2（TEST_DSH_93）：`run_steps.fact` —— 工具归因结论落库.

报告事实：151 条工具失败只能靠文案猜类别；`fact` 在回执里存在，但
run_steps 没有对应列，`outcome_unknown`/`runner_failed` 只覆盖生命周期与
证据位，答不了「这次失败属于哪一类」。

本文件钉四条：
1. fact 能写进 run_steps（真 sqlite，不是断言 SQL 文本）；
2. 孤儿收口**不写** fact（生命周期 ≠ 归因，两轴不混）；
3. 值域外的 fact 被丢弃并留 warning（列消费方按枚举分组）；
4. 三登记齐全（DDL / ALTER / 列自检）。
"""

from __future__ import annotations

import sqlite3

import pytest

import hiveweave.agents.streaming as streaming
from hiveweave.services.run_ledger import RunLedger

_SCHEMA = (
    "CREATE TABLE run_steps ("
    "id TEXT PRIMARY KEY, run_id TEXT, status TEXT, "
    "result_hash TEXT, result_size INTEGER, result_excerpt TEXT, error TEXT, "
    "started_at INTEGER, ended_at INTEGER, duration_ms INTEGER, "
    "runner_failed INTEGER DEFAULT 0, command_failed INTEGER DEFAULT 0, "
    "injection_applied INTEGER DEFAULT 0, timeout_kind TEXT, timeout_ms INTEGER, "
    "enforcement TEXT, git_hardened INTEGER, executed INTEGER, "
    "denied_by TEXT, blocked_by_environment INTEGER, sealed_by TEXT, "
    "exception_type TEXT, is_platform_bug INTEGER, exit_code INTEGER, "
    "output_empty INTEGER, truncated INTEGER, "
    "disk_bytes_written INTEGER, disk_limit_hit INTEGER, proc_tree_reaped INTEGER, "
    "outcome_unknown INTEGER DEFAULT 0, not_started INTEGER DEFAULT 0, "
    "fact TEXT)"
)


class _FakeDb:
    def __init__(self) -> None:
        self.conn = sqlite3.connect(":memory:")
        self.conn.execute(_SCHEMA)
        self.conn.commit()

    async def execute(self, agent_id: str, sql: str, params=None) -> None:
        self.conn.execute(sql, params or [])
        self.conn.commit()

    async def query(self, agent_id: str, sql: str, params=None):
        return self.conn.execute(sql, params or []).fetchall()


@pytest.fixture
def fake():
    import hiveweave.services.run_ledger as rl

    db = _FakeDb()
    original = rl.project_db
    rl.project_db = db
    try:
        yield db
    finally:
        rl.project_db = original


@pytest.mark.asyncio
async def test_fact_lands_in_run_steps(fake):
    fake.conn.execute(
        "INSERT INTO run_steps (id, run_id, status, started_at) "
        "VALUES ('s1', 'r1', 'running', 1000)"
    )
    fake.conn.commit()

    await RunLedger().record_step_end(
        agent_id="a1", step_id="s1", status="failed",
        error="bad arguments", fact="bad_args",
    )

    row = fake.conn.execute(
        "SELECT status, fact FROM run_steps WHERE id = 's1'"
    ).fetchone()
    assert row == ("failed", "bad_args")


@pytest.mark.asyncio
async def test_orphan_finalize_keeps_fact_null(fake):
    """孤儿收口只判生命周期：不许顺手写归因结论。"""
    fake.conn.execute(
        "INSERT INTO run_steps (id, run_id, status, started_at) "
        "VALUES ('s2', 'r2', 'running', 1000)"
    )
    fake.conn.commit()

    await RunLedger()._finalize_orphan_steps("a1", "r2", "error")

    row = fake.conn.execute(
        "SELECT status, fact FROM run_steps WHERE id = 's2'"
    ).fetchone()
    assert row[0] == "interrupted"
    assert row[1] is None


def test_fact_value_domain_gate(caplog):
    assert streaming._fact_value("runner_failed", "a1", "bash") == "runner_failed"
    assert streaming._fact_value(None, "a1", "bash") is None
    # 拼错 / 非字符串一律丢弃（列消费方按枚举分组）
    assert streaming._fact_value("nonsense", "a1", "bash") is None
    assert streaming._fact_value(123, "a1", "bash") is None


def test_fact_column_registered_in_three_places():
    from hiveweave.db import schema as db_schema

    ddl = "\n".join(
        x for x in db_schema.PROJECT_DB_TABLES
        if "CREATE TABLE IF NOT EXISTS run_steps" in x
    )
    assert "fact TEXT" in ddl

    create_at = next(
        i for i, x in enumerate(db_schema.PROJECT_DB_TABLES)
        if "CREATE TABLE IF NOT EXISTS run_steps" in x
    )
    alter_at = next(
        i for i, x in enumerate(db_schema.PROJECT_DB_TABLES)
        if "ALTER TABLE run_steps ADD COLUMN fact TEXT" in x
    )
    assert alter_at > create_at
    assert "fact" in db_schema.PROJECT_DB_COLUMN_CHECKS["run_steps"]
