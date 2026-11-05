"""P1-13 守卫：`v_tool_attestations` 把 task_id 归一成带横线形态。

背景：写侧存 32 hex（去横线），`tasks.id` 带横线 ⇒ 读侧 JOIN 不上。
视图只做展示归一，**不改存储**；历史 12 字符截断行不在修复范围（缺字符，
SQL 补不出来）。
"""

from __future__ import annotations

import sqlite3

from hiveweave.db.schema import PROJECT_DB_TABLES

_DDL = [
    d for d in PROJECT_DB_TABLES
    if "tool_attestations" in d and ("CREATE TABLE" in d or "CREATE VIEW" in d)
]


def _db() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    for ddl in _DDL:
        conn.execute(ddl)
    return conn


def test_view_is_registered_in_project_schema():
    """①视图 DDL 必须在建表清单里（否则存量库永远没有它）。"""
    assert any("CREATE VIEW IF NOT EXISTS v_tool_attestations" in d for d in PROJECT_DB_TABLES)


def test_32hex_gets_dashes():
    """②32 hex ⇒ 标准 UUID 形态。"""
    conn = _db()
    conn.execute(
        "INSERT INTO tool_attestations (id, task_id, agent_id, kind, created_at, project_id) "
        "VALUES ('a', '37e3c801c9b34f0e8a2d5b6c7d8e9f01', 'ag', 'shell', 1, 'p')"
    )
    row = conn.execute("SELECT task_id FROM v_tool_attestations").fetchone()
    assert row[0] == "37e3c801-c9b3-4f0e-8a2d-5b6c7d8e9f01"


def test_existing_dashed_id_passes_through():
    """③已带横线的（或合成 id）原样返回，不二次加工。"""
    conn = _db()
    conn.execute(
        "INSERT INTO tool_attestations (id, task_id, agent_id, kind, created_at, project_id) "
        "VALUES ('b', 'task-1', 'ag', 'shell', 1, 'p')"
    )
    assert conn.execute("SELECT task_id FROM v_tool_attestations").fetchone()[0] == "task-1"


def test_short_truncated_id_is_not_faked():
    """④12 字符截断行**不得**被视图「猜」成完整 id —— 原样暴露。"""
    conn = _db()
    conn.execute(
        "INSERT INTO tool_attestations (id, task_id, agent_id, kind, created_at, project_id) "
        "VALUES ('c', '37e3c801-c9b', 'ag', 'shell', 1, 'p')"
    )
    assert conn.execute("SELECT task_id FROM v_tool_attestations").fetchone()[0] == "37e3c801-c9b"
