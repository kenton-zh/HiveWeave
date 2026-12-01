"""I6（fixplan 批 11）模型单价四列：DDL / Meta 侧 fail-loud 自检 / ModelService 与 API 读写。

2026-12-01：唯一运行时消费方 cache_warmer（跨 run 续暖）已按用户指示整体删除，
续暖相关断言随之移除；价格列本身（用户配置数据）及其读写契约保留。

⚠ llm_models 是 **Meta DB** 表，登记在 ``META_DB_COLUMN_CHECKS``。**不许**登进
``PROJECT_DB_COLUMN_CHECKS``（per-project DB 无此表 ⇒ 恒 fail-loud 假阳性）。

不写生产库（conftest._isolate_meta_db 钉 tmp）；不 wrap aiosqlite.Connection。
"""

from __future__ import annotations

import re

import aiosqlite
import pytest

from hiveweave.db import meta as meta_db_mod
from hiveweave.db.schema import (
    META_DB_COLUMN_CHECKS,
    META_DB_TABLES,
    PROJECT_DB_COLUMN_CHECKS,
)
from hiveweave.services.model import InvalidModelConfig, ModelService

SONNET_PRICES = {
    "price_input": 3.0,
    "price_output": 15.0,
    "price_cache_read": 0.30,
    "price_cache_write": 3.75,
}


# ── 验收③：llm_models 价格列 + fail-loud 自检登记 ───────────────


def _canonical_llm_models_ddl() -> str:
    for ddl in META_DB_TABLES:
        if "CREATE TABLE IF NOT EXISTS llm_models" in ddl:
            return ddl
    raise AssertionError("META_DB_TABLES 里找不到 llm_models 正典 DDL")


def test_price_columns_in_canonical_meta_ddl():
    ddl = _canonical_llm_models_ddl()
    for col in (
        "price_input",
        "price_output",
        "price_cache_read",
        "price_cache_write",
    ):
        assert re.search(rf"^\s*{col}\s+REAL,", ddl, re.M), (
            f"llm_models 正典 DDL 缺 {col} —— 每个新库都会缺唯一价格源"
        )


def test_price_columns_registered_in_fail_loud_check():
    registered = META_DB_COLUMN_CHECKS.get("llm_models")
    assert registered is not None, "价格列必须进 Meta 侧 fail-loud 自检登记"
    assert {
        "price_input",
        "price_output",
        "price_cache_read",
        "price_cache_write",
    } <= registered


def test_llm_models_must_not_be_in_project_db_checks():
    """回归守卫：llm_models 是 Meta 表，登进 PROJECT_DB_COLUMN_CHECKS 会让
    每个项目库建连时 PRAGMA table_info 落空 ⇒ 恒 fail-loud 假阳性炸全场。"""
    assert "llm_models" not in PROJECT_DB_COLUMN_CHECKS


@pytest.mark.asyncio
async def test_meta_column_check_green_on_canonical_ddl():
    """自检绿灯：按正典 DDL 建的 llm_models 必须过 _assert_meta_columns。"""
    conn = await aiosqlite.connect(":memory:")
    try:
        await conn.execute(_canonical_llm_models_ddl())
        await meta_db_mod._assert_meta_columns(conn)  # 不 raise 即绿
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_meta_column_check_fails_loud_on_missing_column():
    """阳性对照（改坏 → 红）：抽掉一列价格 ⇒ 自检必须 fail-loud。"""
    stripped = re.sub(
        r"^\s*price_cache_read REAL,\n", "", _canonical_llm_models_ddl(),
        flags=re.M,
    )
    assert "price_cache_read" not in stripped, "测试前置：剥离必须生效"
    conn = await aiosqlite.connect(":memory:")
    try:
        await conn.execute(stripped)
        with pytest.raises(meta_db_mod.MetaDbError) as ei:
            await meta_db_mod._assert_meta_columns(conn)
        assert "price_cache_read" in str(ei.value)
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_legacy_meta_db_migration_adds_price_columns(tmp_path):
    """存量老库路径：无价格列的旧 llm_models 经 _migrate_meta_schema 补列
    后必须通过自检（迁移断裂才会 fail-loud，正常迁移不炸）。"""
    await meta_db_mod.close_meta_db()  # 复位 per-connection 迁移标记
    conn = await aiosqlite.connect(str(tmp_path / "legacy-meta.db"))
    try:
        await conn.execute(
            "CREATE TABLE llm_models ("
            "id TEXT PRIMARY KEY, name TEXT NOT NULL, model_id TEXT NOT NULL, "
            "created_at INTEGER, updated_at INTEGER)"
        )
        await conn.commit()
        await meta_db_mod._migrate_meta_schema(conn)
        await meta_db_mod._assert_meta_columns(conn)
        cur = await conn.execute("PRAGMA table_info(llm_models)")
        cols = {r[1] for r in await cur.fetchall()}
        assert {
            "price_input",
            "price_output",
            "price_cache_read",
            "price_cache_write",
        } <= cols
    finally:
        await conn.close()
        await meta_db_mod.close_meta_db()


# ── 验收③续：模型管理写入点（ModelService / API 映射）──────────


@pytest.mark.asyncio
async def test_model_service_price_roundtrip():
    """create 写价 → get/list 读价；update 显式 None 清回「不可得」。"""
    svc = ModelService()
    created = await svc.create(
        {
            "name": "priced",
            "model_id": "priced-model",
            "base_url": "https://gw.example/v1",
            "api_key": "k",
            "provider_type": "openai-compatible",
            **SONNET_PRICES,
        }
    )
    row = await svc.get(created["id"])
    assert row["price_input"] == 3.0
    assert row["price_output"] == 15.0
    assert row["price_cache_read"] == 0.30
    assert row["price_cache_write"] == 3.75

    # 清空 ⇒ NULL（不可得）——PATCH 显式 null 穿透语义
    await svc.update(created["id"], {"price_input": None})
    row = await svc.get(created["id"])
    assert row["price_input"] is None
    assert row["price_output"] == 15.0, "未触碰的列不得被连带清掉"

    listed = await svc.list_all()
    assert listed[0]["price_cache_read"] == 0.30


@pytest.mark.asyncio
async def test_model_service_rejects_negative_price():
    svc = ModelService()
    with pytest.raises(InvalidModelConfig):
        await svc.create(
            {
                "name": "bad",
                "model_id": "bad-model",
                "price_input": -0.5,
            }
        )
    created = await svc.create(
        {"name": "ok", "model_id": "ok-model", **SONNET_PRICES}
    )
    with pytest.raises(InvalidModelConfig):
        await svc.update(created["id"], {"price_output": float("nan")})


def test_api_attr_mapping_and_response_echo():
    from hiveweave.api.models import ModelCreate, _model_response, _normalize_attrs

    attrs = _normalize_attrs(
        ModelCreate(
            name="n",
            priceInput=3.0,
            priceOutput=15.0,
            priceCacheRead=0.3,
            priceCacheWrite=3.75,
        )
    )
    assert attrs["price_input"] == 3.0
    assert attrs["price_cache_write"] == 3.75

    echo = _model_response({"price_input": 0.3, "price_output": None})
    assert echo["priceInput"] == 0.3 and echo["price_input"] == 0.3
    assert echo["priceOutput"] is None and echo["price_output"] is None
