"""Roster service — personnel records management.

契约 17: 人事花名册
- 维护每个 agent 的人事记录（职位/部门/职责/状态/入职日期）
- update_roster 按 (project_id, agent_id) upsert（单连接下 DELETE+INSERT 安全）
- get_roster 返回格式化文本供 coordinator/HR 审查

schema.py 的 personnel_records 表缺 hire_date 列，首次访问时 ALTER TABLE 补齐（幂等）。
"""

import sqlite3
import time
import uuid

import aiosqlite
import structlog

from hiveweave.db import meta as meta_db
from hiveweave.db import project as project_db
from hiveweave.services.org import PERMISSION_LABEL_LEGEND, PERMISSION_TYPE_LABELS

log = structlog.get_logger(__name__)

# ── Locked writes（per-workspace 写锁纪律，TEST18 审计 S1）─────────────
from hiveweave.db.project import execute_by_project, execute_transaction_by_project


async def _execute_rowcount(
    project_id: str, sql: str, params: list | None = None
) -> int:
    """同纪律单语句写 + 返回 rowcount（execute_by_project 不返回 rowcount）。"""
    workspace = await meta_db.get_project_workspace(project_id)
    if not workspace:
        raise project_db.ProjectDbError(
            f"Workspace not found for project {project_id}")
    lock = await project_db.get_workspace_write_lock(workspace)
    async with lock:
        conn = await project_db.ensure_project_db(workspace)
        try:
            cur = await conn.execute(sql, params or [])
            n = cur.rowcount or 0
            await conn.commit()
            await cur.close()
            return n
        except Exception:
            try:
                await conn.rollback()
            except Exception:
                pass
            raise


# Idempotent migration tracking: (workspace, 连接世代) keys whose schema is checked
_migrated: set[tuple[str, int]] = set()


async def _conn(project_id: str) -> aiosqlite.Connection:
    """Resolve project_id to per-project DB connection."""
    workspace = await meta_db.get_project_workspace(project_id)
    if not workspace:
        raise project_db.ProjectDbError(f"Workspace not found for project {project_id}")
    return await project_db.ensure_project_db(workspace)


async def _ensure_schema(project_id: str) -> None:
    """Add missing hire_date column to personnel_records table (idempotent).

    标记键 = ``(workspace, 连接世代)``（机制见
    :func:`db.project.schema_marker_key_for_project`），并修掉原来
    「``except: pass`` + 无条件 ``_migrated.add()``」——那会让一次锁/IO 失败
    变成进程内永久短路，hire_date 列永不补。
    """
    key = await project_db.schema_marker_key_for_project(project_id)
    if key in _migrated:
        return
    try:
        await execute_by_project(
            project_id,
            "ALTER TABLE personnel_records ADD COLUMN hire_date TEXT",
        )
    except sqlite3.OperationalError as exc:
        if "duplicate column" in str(exc).lower():
            pass  # 列已存在 —— 正常幂等路径
        else:
            log.warning(
                "roster_column_migration_failed", error=str(exc)
            )
            return  # 不标记：下次调用重试
    except Exception as exc:  # noqa: BLE001 — 非 OperationalError 同样重试
        log.warning("roster_column_migration_failed", error=str(exc))
        return
    _migrated.add(key)


def _normalize_optional_text(val: object) -> str | None:
    """Normalize blank/empty strings to None for nullable roster columns."""
    if val is None:
        return None
    text = str(val).strip()
    return text if text else None


class RosterService:
    """Personnel records CRUD — HR manages agent roster.

    所有 DB 操作路由到 per-project DB（通过 project_id → workspace_path）。
    """

    async def create(self, project_id: str, agent_id: str, attrs: dict) -> dict:
        """Create a personnel record. Returns the created record dict.

        attrs 字段: position, department, responsibilities, status, hire_date, updated_by
        """
        await _ensure_schema(project_id)
        record_id = str(uuid.uuid4())
        now_ms = int(time.time() * 1000)
        position = attrs.get("position", "")
        department = _normalize_optional_text(attrs.get("department"))
        responsibilities = attrs.get("responsibilities", "")
        status = attrs.get("status", "active")
        hire_date = attrs.get("hire_date", "")
        updated_by = attrs.get("updated_by", agent_id)

        await execute_by_project(
            project_id,
            "INSERT INTO personnel_records (id, project_id, agent_id, position, "
            "department, responsibilities, status, hire_date, updated_by, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [record_id, project_id, agent_id, position, department,
             responsibilities, status, hire_date, updated_by, now_ms])
        log.info("roster_created", project_id=project_id, agent_id=agent_id,
                 position=position, department=department)
        return {
            "id": record_id, "project_id": project_id, "agent_id": agent_id,
            "position": position, "department": department,
            "responsibilities": responsibilities, "status": status,
            "hire_date": hire_date, "updated_by": updated_by, "updated_at": now_ms,
        }

    async def get(self, project_id: str, agent_id: str) -> dict | None:
        """Get a personnel record by (project_id, agent_id). Returns None if not found."""
        await _ensure_schema(project_id)
        conn = await _conn(project_id)
        cursor = await conn.execute(
            "SELECT id, project_id, agent_id, position, department, responsibilities, "
            "notes, status, hire_date, updated_by, updated_at "
            "FROM personnel_records WHERE project_id = ? AND agent_id = ? LIMIT 1",
            [project_id, agent_id])
        row = await cursor.fetchone()
        await cursor.close()
        return dict(row) if row else None

    async def update(self, project_id: str, agent_id: str, attrs: dict) -> bool:
        """Update a personnel record by (project_id, agent_id).

        Only non-None fields are updated. Returns True if a row was affected.
        """
        await _ensure_schema(project_id)
        fields: list[str] = []
        params: list = []
        for key in ("position", "department", "responsibilities", "status",
                    "hire_date", "updated_by"):
            if key in attrs and attrs[key] is not None:
                val = (
                    _normalize_optional_text(attrs[key])
                    if key == "department"
                    else attrs[key]
                )
                fields.append(f"{key} = ?")
                params.append(val)
        if not fields:
            return False
        now_ms = int(time.time() * 1000)
        fields.append("updated_at = ?")
        params.append(now_ms)
        params.extend([project_id, agent_id])

        ok = await _execute_rowcount(
            project_id,
            f"UPDATE personnel_records SET {', '.join(fields)} "
            f"WHERE project_id = ? AND agent_id = ?", params) > 0
        return ok

    async def delete(self, project_id: str, agent_id: str) -> bool:
        """Delete a personnel record by (project_id, agent_id). Returns True if deleted."""
        await _ensure_schema(project_id)
        ok = await _execute_rowcount(
            project_id,
            "DELETE FROM personnel_records WHERE project_id = ? AND agent_id = ?",
            [project_id, agent_id]) > 0
        return ok

    async def list_by_project(self, project_id: str) -> list[dict]:
        """List all personnel records for a project, ordered by department, position."""
        await _ensure_schema(project_id)
        conn = await _conn(project_id)
        cursor = await conn.execute(
            "SELECT id, project_id, agent_id, position, department, responsibilities, "
            "notes, status, hire_date, updated_by, updated_at "
            "FROM personnel_records WHERE project_id = ? "
            "ORDER BY department, position", [project_id])
        rows = await cursor.fetchall()
        await cursor.close()
        return [dict(r) for r in rows]

    # ── Contract high-level API ───────────────────────────────

    async def update_roster(self, project_id: str, agent_id: str, attrs: dict) -> str:
        """Upsert personnel record by (project_id, agent_id).

        契约 17: 单连接下 DELETE + INSERT 等效原子 upsert。
        status 默认 'active'，可由调用方传入覆盖（修复 E6）。
        """
        await _ensure_schema(project_id)
        record_id = str(uuid.uuid4())
        now_ms = int(time.time() * 1000)
        position = attrs.get("position", "")
        department = _normalize_optional_text(attrs.get("department"))
        responsibilities = attrs.get("responsibilities", "")
        status = attrs.get("status", "active")
        hire_date = attrs.get("hire_date", "")
        updated_by = attrs.get("updated_by", agent_id)

        # 契约 17: DELETE + INSERT 等效原子 upsert。两条语句必须单事务
        # （TEST18 审计 S1）— INSERT 失败时 DELETE 已提交会丢人事记录。
        await execute_transaction_by_project(
            project_id,
            [
                (
                    "DELETE FROM personnel_records WHERE project_id = ? AND agent_id = ?",
                    [project_id, agent_id],
                ),
                (
                    "INSERT INTO personnel_records (id, project_id, agent_id, position, "
                    "department, responsibilities, status, hire_date, updated_by, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    [record_id, project_id, agent_id, position, department,
                     responsibilities, status, hire_date, updated_by, now_ms],
                ),
            ],
        )
        log.info("roster_upserted", project_id=project_id, agent_id=agent_id,
                 position=position, department=department)
        return "Roster updated"

    async def get_roster(self, project_id: str) -> str:
        """Get formatted roster text for a project.

        契约 17: markdown 格式，每条含 name/short_id/role/权限标签 + position/department/...

        真相源归一到 per-project DB 的 agents 表（HR 招聘自动写入），
        personnel_records 通过 LEFT JOIN 补齐 position/department/responsibilities
        等扩展字段。如果某个 agent 在 personnel_records 中没有记录（HR 尚未
        手工 update_roster），仍会展示其 name/short_id/role 基础信息。

        Bug-2 修复: 旧实现只读 personnel_records，所以"刚刚 hire 但未手动
        update_roster"的 agent 在 read_roster 工具里看不到，导致 CEO 误判
        Roster 为空。
        """
        # 真相源: per-project DB agents 表
        conn = await _conn(project_id)
        try:
            cursor = await conn.execute(
                "SELECT id, short_id, name, role, permission_type, status "
                "FROM agents WHERE project_id = ? AND status != 'archived' "
                "ORDER BY short_id", [project_id])
            agents_rows = await cursor.fetchall()
            await cursor.close()
        except Exception as e:
            log.warning("roster.read_agents_failed",
                        project_id=project_id, error=str(e))
            return f"## Personnel Roster\n\nRoster read failed: {e}"

        if not agents_rows:
            return "Roster is empty. No agents found in this project."

        # 扩展字段: 尝试 LEFT JOIN personnel_records
        records_by_agent: dict[str, dict] = {}
        try:
            await _ensure_schema(project_id)
            pr_cursor = await conn.execute(
                "SELECT agent_id, position, department, responsibilities, status, hire_date "
                "FROM personnel_records WHERE project_id = ?",
                [project_id])
            pr_rows = await pr_cursor.fetchall()
            await pr_cursor.close()
            records_by_agent = {r["agent_id"]: dict(r) for r in pr_rows}
        except Exception as e:
            log.debug("roster.read_personnel_records_skipped",
                      project_id=project_id, error=str(e))

        entries: list[str] = []
        for a in agents_rows:
            agent_id = a["id"]
            short_id = a["short_id"] or ""
            name = a["name"] or ""
            role = a["role"] or ""
            agent_status = a["status"] or "active"
            # 可读权限标签: 与组织通讯录一致, 防止把代码任务派给只读协调者
            perm = str(a["permission_type"] or "executor")
            perm_label = PERMISSION_TYPE_LABELS.get(perm.lower(), perm)

            if short_id:
                header = f"{name} ({short_id}) — {role} [{perm_label}]"
            else:
                header = f"{name} — {role} [{perm_label}]"

            r = records_by_agent.get(agent_id)
            lines = [header]
            if r:
                lines.append(f"  Position: {r.get('position') or ''}")
                lines.append(f"  Department: {r.get('department') or ''}")
                lines.append(f"  Responsibilities: {r.get('responsibilities') or ''}")
                lines.append(f"  Status: {r.get('status') or 'active'}")
            else:
                # 没手工登记 personnel_records 也展示 agent 自带 status
                lines.append(f"  Status: {agent_status}")
                lines.append("  (no roster record yet — basic info from agents table)")

            entries.append("\n".join(lines))

        return ("## Personnel Roster\n\n" + PERMISSION_LABEL_LEGEND + "\n\n"
                + "\n---\n".join(entries))
