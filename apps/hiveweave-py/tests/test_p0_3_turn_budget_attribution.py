"""P0-3（TEST_DSH_93）：回合预算耗尽必须可结构化归因，不靠中文文案。

报告事实：1710s 墙每次都被写成「请求总超时」⇒ recovery 计进上游超时
streak；run_steps 的 turn 盖戳靠 `error_reason LIKE '%请求总超时%'`，
文案一改就失配。本文件钉住三条：

1. 新码与历史码同时存在且不同值；
2. `is_turn_wall_timeout` 码优先（文案中性也能命中）；
3. `error_run` 把码落库（四登记之一，另三处在 schema/DDL/自检）。
"""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from hiveweave.agents.recovery import is_turn_wall_timeout
from hiveweave.llm.streamer.constants import (
    TURN_BUDGET_EXHAUSTED_ERROR_CODE,
    TURN_TOTAL_TIMEOUT_ERROR_CODE,
)
from hiveweave.services.run_ledger import RunLedger


def test_codes_are_distinct_and_stable() -> None:
    assert TURN_BUDGET_EXHAUSTED_ERROR_CODE == "turn_budget_exhausted"
    assert TURN_TOTAL_TIMEOUT_ERROR_CODE == "turn_total_timeout"
    assert TURN_BUDGET_EXHAUSTED_ERROR_CODE != TURN_TOTAL_TIMEOUT_ERROR_CODE


class _Err(Exception):
    def __init__(self, code: str | None = None) -> None:
        super().__init__("boom")
        if code:
            self.error_code = code


def test_code_first_even_with_neutral_text() -> None:
    """新写入口的正常形态：文案中性，只有码能证明是预算墙。"""
    assert is_turn_wall_timeout(
        _Err(TURN_BUDGET_EXHAUSTED_ERROR_CODE), "TimeoutError: wall clock"
    ) is True
    assert is_turn_wall_timeout(
        _Err(TURN_TOTAL_TIMEOUT_ERROR_CODE), "TimeoutError: wall clock"
    ) is True


def test_legacy_text_still_recognized() -> None:
    """升级前写入的 run / 旧进程只有文案；不能因为改文案就漏判。"""
    assert is_turn_wall_timeout(None, "ValueError: 请求总超时（600s）") is True
    assert is_turn_wall_timeout(
        None, "RuntimeError: 回合预算耗尽（turn budget）"
    ) is True
    assert is_turn_wall_timeout(None, "TimeoutError: total timeout") is True


def test_unrelated_error_not_misclassified() -> None:
    assert is_turn_wall_timeout(_Err("bad_args"), "tool failed") is False
    assert is_turn_wall_timeout(None, "connection reset") is False


@pytest.mark.asyncio
async def test_error_run_persists_error_code() -> None:
    """四登记里的写入口：SQL 必须带 error_code 且参数原样透传。"""
    ledger = RunLedger()
    with (
        patch(
            "hiveweave.services.run_ledger.project_db.execute",
            new=AsyncMock(),
        ) as execute,
        patch.object(
            ledger, "_finalize_orphan_steps", new=AsyncMock()
        ),
        patch.object(
            ledger, "_insert_placeholder_usage_for_dead_run", new=AsyncMock()
        ),
    ):
        await ledger.error_run(
            agent_id="a1",
            run_id="r1",
            error_reason="TimeoutError: wall clock",
            error_code=TURN_BUDGET_EXHAUSTED_ERROR_CODE,
        )

    sql, params = execute.await_args.args[1], execute.await_args.args[2]
    assert "error_code = COALESCE(?, error_code)" in sql
    assert TURN_BUDGET_EXHAUSTED_ERROR_CODE in params


def test_error_code_is_registered_in_all_four_places() -> None:
    """四登记守卫：正典 DDL / ALTER / 列自检 / `_FACT_COLUMNS` 缺一即红。

    本批的目标就是消灭「宣告了却查不到」；只测常量与 SQL 文本不够 ——
    迁移断裂（ALTER 排到 CREATE 前被吞）会让新库永远缺列。
    """
    from hiveweave.db import schema as db_schema
    from hiveweave.services.run_ledger import _FACT_COLUMNS

    # ① 正典 DDL
    ddl = "\n".join(
        x for x in db_schema.PROJECT_DB_TABLES
        if "CREATE TABLE IF NOT EXISTS agent_runs" in x
    )
    assert "error_code TEXT" in ddl

    # ② ALTER 必须在 CREATE 之后（顺序铁律：排到前面会被静默吞）
    create_at = next(
        i for i, x in enumerate(db_schema.PROJECT_DB_TABLES)
        if "CREATE TABLE IF NOT EXISTS agent_runs" in x
    )
    alter_at = next(
        i for i, x in enumerate(db_schema.PROJECT_DB_TABLES)
        if "ALTER TABLE agent_runs ADD COLUMN error_code" in x
    )
    assert alter_at > create_at

    # ③ 启动自检
    assert "error_code" in db_schema.PROJECT_DB_COLUMN_CHECKS["agent_runs"]

    # ④ 存量库懒迁移
    assert ("error_code", "TEXT") in _FACT_COLUMNS

