"""Meta DB — global SQLite database for projects + global config.

契约 11: Meta DB
- 全局单例，DELETE journal mode（避免 Windows WAL 孤儿化损坏，TEST18 2026-08-05）
- 表: projects (id, name, workspace_path, created_at), agent_templates, llm_models, global_settings, meta_index
- 不再存储 agent_index 或任何 per-project 业务数据
- agent_id → project_id 路由由 AgentRouter 内存映射完成
"""

import asyncio
import os

import aiosqlite
import structlog
from pathlib import Path
from typing import Any

from hiveweave.db.schema import (
    META_DB_COLUMN_CHECKS,
    META_DB_INDEXES,
    META_DB_TABLES,
)
from hiveweave.config import settings as app_settings

log = structlog.get_logger(__name__)

_db: aiosqlite.Connection | None = None


class MetaDbError(RuntimeError):
    """Meta DB schema 自检失败（迁移断裂 ⇒ 关键列缺失）—— fail-loud。

    与 db/project.py::ProjectDbError 同构：启动即崩比静默断账好
    （TEST_DSH_37 P0-① 教训）。
    """

# R1: 保护 init_meta_db 的懒初始化，避免并发调用创建多个连接
_init_lock = asyncio.Lock()

# R7: per-connection 迁移标记。close_meta_db 时重置为 False，
# 这样 DB 被重建后重新 init 会重新执行迁移（而非误认为已迁移）。
_migrated: bool = False

# ── Schema migration ───────────────────────────────────────
# 旧 Meta DB 可能有已删除的表（agent_index, agent_charters, chat_messages 等）。
# 迁移时执行 DROP TABLE IF EXISTS 清理这些遗留表。
# 同时用 ALTER TABLE ADD COLUMN 补齐缺失列。

_META_MIGRATIONS: list[tuple[str, str, str]] = [
    # (table, column, column_def)
    # agent_templates — TS schema 无 updated_at
    ("agent_templates", "updated_at", "INTEGER"),
    # agent_templates — add discipline_suite
    ("agent_templates", "discipline_suite", "TEXT DEFAULT ''"),
    # llm_models — add provider_type for multi-format LLM support
    ("llm_models", "provider_type", "TEXT DEFAULT ''"),
    # thinking dialect (reasoning_effort / thinking.type / enable_thinking / ...)
    ("llm_models", "thinking_format", "TEXT DEFAULT ''"),
    # Bug J fix: add fallback column for circuit breaker fallback
    ("llm_models", "fallback", "TEXT"),
    # Model tiering: management | executor (NULL = unclassified legacy)
    ("llm_models", "tier", "TEXT"),
    # 模型配置重构（2026-08-26）：图片输入能力 + 采样参数 + 工具轮数 + 系列 + 思考三态
    ("llm_models", "supports_vision", "INTEGER DEFAULT 0"),
    ("llm_models", "top_p", "REAL"),
    ("llm_models", "top_k", "INTEGER"),
    ("llm_models", "tool_call_rounds", "INTEGER"),
    ("llm_models", "model_family", "TEXT DEFAULT ''"),
    # '' = 跟随默认(现状) / 'on' / 'off'；用户意图，与 supports_thinking 能力位分离
    ("llm_models", "thinking_mode", "TEXT DEFAULT ''"),
    # I6（fixplan 批 11，2026-09-27）：全仓唯一价格源四列（单位 = USD / 1M
    # tokens，NULL = 不可得）。语义与消费方见 db/schema.py llm_models 建表
    # 注释；存量老库由此补列，正典 DDL 已含（新库不跑）。
    ("llm_models", "price_input", "REAL"),
    ("llm_models", "price_output", "REAL"),
    ("llm_models", "price_cache_read", "REAL"),
    ("llm_models", "price_cache_write", "REAL"),
    # Bug K fix: per-project is_started flag (上班/下班)
    ("projects", "is_started", "INTEGER DEFAULT 0"),
    # P1 (spec §5.5b①)：外部只读参考目录（JSON 数组；file.py 读白名单扩展）
    ("projects", "additional_read_dirs", "TEXT DEFAULT '[]'"),
    # P2 (spec §5.5b②)：附加可写目录（JSON 数组；acl_sandbox extra SID grant）
    ("projects", "additional_writable_dirs", "TEXT DEFAULT '[]'"),
    # P3 (spec §9)：项目级沙箱模式（'' = 继承 env；danger-full-access = 逃生门）
    ("projects", "sandbox_mode", "TEXT DEFAULT ''"),
    # 注: 不再添加 projects.language — 该列的真相源在 per-project DB
    # 的 project_meta 表（见 db/schema.py PROJECT_DB_TABLES），见
    # api/projects.py:_fetch_project_meta 注释。旧 DB 残留的 language 列
    # 是孤儿列, 无害, 不读即可。
]

# 旧 Meta DB 中需要 DROP 的遗留表（已迁移到 per-project DB 或已废弃）
_LEGACY_TABLES_TO_DROP = [
    "agent_index",
    "agent_charters",
    "charter_attachments",
    "chat_messages",
    "conversation_turns",
    "handoffs",
    "inbox",
    "memories",
    "work_logs",
    "personnel_records",
    "permission_requests",
    "permission_rules",
    "modules",
    "merges",
    "__new_agents",
]

# 旧 Meta DB 中需要 DROP 的遗留列（真相源已迁到 per-project DB project_meta）
# 见 db/schema.py PROJECT_DB_TABLES / api/projects.py:_fetch_project_meta 注释
_LEGACY_COLUMNS_TO_DROP = [
    ("projects", "language"),
]


async def _migrate_meta_schema(conn: aiosqlite.Connection) -> None:
    """Run schema migrations — drop legacy tables + add missing columns.

    R7: 使用 per-connection 的 _migrated 标记，避免每次调用都重复执行。
    标记在 close_meta_db 中重置，保证 DB 重建后能重新迁移。
    """
    global _migrated
    if _migrated:
        return

    # 1. Drop legacy per-project tables that no longer belong in Meta DB
    for table_name in _LEGACY_TABLES_TO_DROP:
        try:
            await conn.execute(f"DROP TABLE IF EXISTS [{table_name}]")
        except Exception as exc:
            # 具名：`DROP ... IF EXISTS` 自身幂等，这里吞的是锁/IO 之类的瞬时
            # 错误 —— 遗留表残留不阻塞启动，但要留痕（DSH AGENTS.md:122）
            log.debug(
                "meta_legacy_table_drop_failed", table=table_name, error=str(exc)
            )

    # 2. Drop legacy indexes that reference dropped tables
    legacy_indexes = [
        "idx_agent_index_project_id",
        "idx_agent_index_short_id",
        "idx_agent_charters_project_id",
    ]
    for idx_name in legacy_indexes:
        try:
            await conn.execute(f"DROP INDEX IF EXISTS [{idx_name}]")
        except Exception as exc:
            # 具名：同上的遗留索引 best-effort 清理
            log.debug(
                "meta_legacy_index_drop_failed", index=idx_name, error=str(exc)
            )

    # 3. Add missing columns to remaining tables
    for table, column, col_def in _META_MIGRATIONS:
        try:
            await conn.execute(
                f"ALTER TABLE {table} ADD COLUMN {column} {col_def}"
            )
            log.info("schema_migrated", table=table, column=column)
        except aiosqlite.OperationalError as e:
            msg = str(e).lower()
            if "duplicate column" in msg or "no such table" in msg:
                continue
            raise

    # 4. Drop legacy columns that no longer belong in Meta DB
    #    真相源已迁到 per-project DB (见 db/schema.py PROJECT_DB_TABLES / project_meta).
    for table, column in _LEGACY_COLUMNS_TO_DROP:
        try:
            await conn.execute(
                f"ALTER TABLE {table} DROP COLUMN {column}"
            )
            log.info("schema_column_dropped", table=table, column=column)
        except aiosqlite.OperationalError as e:
            msg = str(e).lower()
            if "no such column" in msg or "no such table" in msg:
                continue
            raise

    await conn.commit()
    _migrated = True


async def _assert_meta_columns(conn: aiosqlite.Connection) -> None:
    """Meta 侧建表自检（I6，fixplan 批 11）：关键列缺失 = 迁移断裂 = fail-loud。

    与 db/project.py 对 ``PROJECT_DB_COLUMN_CHECKS`` 的消费同构
    （TEST_DSH_37 P0-① 防护）：价格列缺失 ⇒ 迁移断裂 ⇒ 必须启动即崩
    而不是静默丢列。
    ⚠ 为什么在 Meta 侧单独立检而不用 PROJECT_DB_COLUMN_CHECKS：llm_models
    是 Meta 表，per-project DB 没有它 —— 见 db/schema.py::META_DB_COLUMN_CHECKS。
    """
    for table, required_cols in META_DB_COLUMN_CHECKS.items():
        cur = await conn.execute(f"PRAGMA table_info({table})")
        rows = await cur.fetchall()
        cols = {row[1] for row in rows}
        missing = required_cols - cols
        if missing:
            raise MetaDbError(
                f"meta schema self-check failed: table '{table}' missing "
                f"column(s) {sorted(missing)} — migration broken, "
                f"price source would silently degrade (I6 fail-loud)"
            )


async def init_meta_db() -> None:
    """Initialize Meta DB — create tables and indexes if not exist.

    R1: 使用 asyncio.Lock 保护懒初始化，并发调用时只创建一个连接。
    """
    global _db
    db_path = app_settings.get_meta_db_path()

    async with _init_lock:
        if _db is not None:
            return

        Path(db_path).parent.mkdir(parents=True, exist_ok=True)

        _db = await aiosqlite.connect(db_path)
        _db.row_factory = aiosqlite.Row

        # DELETE journal mode for Meta DB（与 per-project DB 一致，避免 Windows
        # WAL 孤儿化/代际分叉损坏 —— TEST18 事故根因 2026-08-05）
        await _db.execute("PRAGMA encoding = 'UTF-8'")
        await _db.execute("PRAGMA journal_mode=DELETE")
        from hiveweave.config import sqlite_busy_timeout_sql

        await _db.execute(sqlite_busy_timeout_sql())
        await _db.execute("PRAGMA foreign_keys=ON")

        # Create tables
        for sql in META_DB_TABLES:
            await _db.execute(sql)

        # Create indexes
        for sql in META_DB_INDEXES:
            await _db.execute(sql)

        # Migrate: drop legacy tables + add missing columns
        await _migrate_meta_schema(_db)

        # 建表自检（I6）：关键列缺失 = 迁移断裂，fail-loud（启动即崩）。
        await _assert_meta_columns(_db)

        await _db.commit()


async def get_meta_db() -> aiosqlite.Connection:
    """Get the Meta DB connection. Initializes if needed."""
    global _db
    if _db is None:
        await init_meta_db()
    assert _db is not None
    return _db


async def close_meta_db() -> None:
    """Close the Meta DB connection."""
    global _db, _migrated
    async with _init_lock:
        if _db is not None:
            await _db.close()
            _db = None
        _migrated = False


async def query(sql: str, params: list[Any] | None = None) -> list[aiosqlite.Row]:
    """Execute a SELECT query and return rows."""
    db = await get_meta_db()
    cursor = await db.execute(sql, params or [])
    rows = await cursor.fetchall()
    await cursor.close()
    return rows


async def query_one(sql: str, params: list[Any] | None = None) -> aiosqlite.Row | None:
    """Execute a SELECT query and return a single row."""
    db = await get_meta_db()
    cursor = await db.execute(sql, params or [])
    row = await cursor.fetchone()
    await cursor.close()
    return row


async def execute(sql: str, params: list[Any] | None = None) -> None:
    """Execute an INSERT/UPDATE/DELETE query."""
    db = await get_meta_db()
    await db.execute(sql, params or [])
    await db.commit()


# ── Project routing (Meta DB projects table) ──────────────

async def get_project_workspace(project_id: str) -> str | None:
    """Look up a project's workspace path."""
    row = await query_one(
        "SELECT workspace_path FROM projects WHERE id = ? LIMIT 1", [project_id]
    )
    if row is None:
        return None
    return row["workspace_path"]


async def get_project_id_by_workspace(workspace_path: str) -> str | None:
    """反向查：``workspace_path`` → ``project_id``（正向只有 `get_project_workspace`）。

    用途：merge 成功时要发 `merge_landed` 事实，而 `fact_bus._persist` **必须**有
    `project_id` 才落库（`fact_bus.py:74` 第一行就是 `if not fact.project_id: return`）。
    merge 侧的上下文只有 workspace ⇒ 需要这个反向查。

    ⚠ 精确匹配失败再试 normcase/normpath 形态：`projects.workspace_path` 存的是登记时
    的写法，调用方手上可能是 realpath/另一种分隔符形态。两形态都试，避免"查不到 ⇒
    事实静默不落库"（落库本身就是 fail-open，再静默就没有任何信号了）。
    """
    cands = [workspace_path, os.path.normcase(os.path.normpath(str(workspace_path)))]
    for cand in cands:
        row = await query_one(
            "SELECT id FROM projects WHERE workspace_path = ? LIMIT 1", [cand]
        )
        if row:
            return str(row["id"])
    return None


async def get_agent_by_id(agent_id: str) -> dict | None:
    """Get full agent record from per-project DB.

    路由链: agent_id → AgentRouter(内存) → project_id → projects(Meta DB) → workspace_path
            → per-project DB → agents 表
    """
    from hiveweave.services.agent_router import agent_router

    # Step 1: agent_id → project_id (in-memory route)
    project_id = agent_router.get_project_id(agent_id)
    if project_id is None:
        # Transient MAIN Verifier identity (never persisted in agents table)
        from hiveweave.services.verifier import (
            is_verifier_agent_id,
            synthetic_verifier_agent,
        )

        if is_verifier_agent_id(agent_id):
            t_pid = agent_router.resolve_transient_project_id(agent_id)
            if t_pid is not None:
                ws = await get_project_workspace(t_pid)
                if ws is not None:
                    return synthetic_verifier_agent(agent_id, t_pid, ws)
        return None

    # Step 2: project_id → workspace_path
    workspace_path = await get_project_workspace(project_id)
    if workspace_path is None:
        return None

    # Step 3: Open per-project DB and query agents table
    from hiveweave.db.project import ensure_project_db, ProjectDbError
    try:
        conn = await ensure_project_db(workspace_path)
    except ProjectDbError:
        return None

    cursor = await conn.execute(
        "SELECT * FROM agents WHERE id = ? LIMIT 1", [agent_id]
    )
    row = await cursor.fetchone()
    await cursor.close()
    if row is None:
        return None
    return dict(row)


async def get_agent_project_id(agent_id: str) -> str | None:
    """Look up which project an agent belongs to.

    路由链: agent_id → AgentRouter(内存) → project_id
    """
    from hiveweave.services.agent_router import agent_router

    pid = agent_router.get_project_id(agent_id)
    if pid is not None:
        return pid
    from hiveweave.services.verifier import is_verifier_agent_id

    if is_verifier_agent_id(agent_id):
        return agent_router.resolve_transient_project_id(agent_id)
    return None
