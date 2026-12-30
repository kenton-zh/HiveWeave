"""CI 静态/结构守卫 — SQLite Schema、SQL EXPLAIN 与行访问不变量。

防止多类历史上反复出现的 DB 回归：
1. Windows WAL 孤儿化/代际分叉损坏（TEST18）：禁止任何 ``PRAGMA journal_mode = WAL``。
2. SQLite 语法错误（``f2af5be``）：禁止 ``ADD COLUMN IF NOT EXISTS``。
3. 迁移列与正典建表漂移（``a516c49`` / ``30d92a3`` / ``c255966`` 等）：全仓所有
   ``ALTER TABLE ... ADD COLUMN`` 与 ``_MISSING_COLUMNS`` 必须落在正典运行期 schema 内。
4. 静态 SQL 错表/错列（``b5670a8`` / ``e699384`` 等）：对 ``src/hiveweave/`` 内所有
   静态 ``SELECT`` / ``INSERT`` / ``UPDATE`` / ``DELETE`` 字面量用内存 SQLite 跑 ``EXPLAIN``。
5. ``sqlite3.Row.get()`` 崩溃（历史 4 次复发）：流敏感 AST 检查 ``fetchone()`` 结果
   未转为 ``dict`` 即调用 ``.get(...)``。
6. 裸 ``_migrated: set[str]`` 跨库重建失效（``0d65882``）：所有服务级 ``_migrated``
   缓存必须按 ``tuple[str, int]``（含 DB 代际号）键控。

**⚠ 本守卫不覆盖什么**
- 动态拼接 SQL（f-string / 拼表名/拼列名）无法在纯静态阶段跑 ``EXPLAIN``。
- 跨函数传递未转换 ``sqlite3.Row`` 对象的 ``.get()`` 调用不在单函数流分析范围内。
"""

from __future__ import annotations

import ast
import re
import sqlite3
from pathlib import Path

from hiveweave.db.meta import _META_MIGRATIONS
from hiveweave.db.schema import META_DB_TABLES, PROJECT_DB_TABLES

SRC_DIR = Path(__file__).resolve().parents[1] / "src" / "hiveweave"

_WAL_PRAGMA_RE = re.compile(
    r"""PRAGMA\s+journal_mode\s*=\s*['"]?WAL['"]?""",
    re.IGNORECASE,
)
_ADD_COL_IF_NOT_EXISTS_RE = re.compile(
    r"\bADD\s+COLUMN\s+IF\s+NOT\s+EXISTS\b",
    re.IGNORECASE,
)
_ALTER_ADD_COL_RE = re.compile(
    r"ALTER\s+TABLE\s+([A-Za-z_][A-Za-z0-9_]*)\s+ADD\s+COLUMN\s+([A-Za-z_][A-Za-z0-9_]*)",
    re.IGNORECASE,
)
_CREATE_TABLE_RE = re.compile(
    r"^CREATE\s+TABLE\s+IF\s+NOT\s+EXISTS\s+",
    re.IGNORECASE,
)


def _build_canonical_dbs() -> tuple[sqlite3.Connection, sqlite3.Connection]:
    """Build in-memory canonical (project_db, meta_db) matching runtime boot."""
    meta_conn = sqlite3.connect(":memory:")
    for ddl in META_DB_TABLES:
        meta_conn.execute(ddl)
    for tbl, col, cdef in _META_MIGRATIONS:
        try:
            meta_conn.execute(f"ALTER TABLE {tbl} ADD COLUMN {col} {cdef}")
        except sqlite3.OperationalError as exc:
            if "duplicate column" not in str(exc).lower():
                raise

    proj_conn = sqlite3.connect(":memory:")
    for ddl in PROJECT_DB_TABLES:
        if ddl.strip().upper().startswith("ALTER "):
            try:
                proj_conn.execute(ddl)
            except sqlite3.OperationalError as exc:
                if "duplicate column" not in str(exc).lower():
                    raise
        else:
            proj_conn.execute(ddl)

    # Also execute service-owned CREATE TABLE IF NOT EXISTS DDL constants
    for py in sorted((SRC_DIR / "services").rglob("*.py")):
        tree = ast.parse(py.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                s = node.value.strip()
                if _CREATE_TABLE_RE.match(s):
                    proj_conn.execute(s)

    return proj_conn, meta_conn


def _table_columns(conn: sqlite3.Connection) -> dict[str, set[str]]:
    tables = [
        r[0]
        for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()
    ]
    out: dict[str, set[str]] = {}
    for tbl in tables:
        cols = {
            r[1]
            for r in conn.execute(f"PRAGMA table_info({tbl})").fetchall()
        }
        out[tbl] = cols
    return out


def _explain_sql(conn: sqlite3.Connection, sql: str) -> None:
    stripped = re.sub(r"'(?:''|[^'])*'", "''", sql)
    named = re.findall(r":([A-Za-z_][A-Za-z0-9_]*)", stripped)
    if named:
        conn.execute("EXPLAIN " + sql, {k: None for k in named})
    else:
        conn.execute("EXPLAIN " + sql, [None] * stripped.count("?"))


def _scan_string_constants_for_regex(
    source: str, pattern: re.Pattern[str], rel_path: str
) -> list[str]:
    """Scan only actual code string literals (ignoring comments/docstrings)."""
    tree = ast.parse(source, filename=rel_path)
    doc_nodes: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(
            node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
        ):
            if (
                node.body
                and isinstance(node.body[0], ast.Expr)
                and isinstance(node.body[0].value, ast.Constant)
                and isinstance(node.body[0].value.value, str)
            ):
                doc_nodes.add(id(node.body[0].value))

    hits: list[str] = []
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and id(node) not in doc_nodes
        ):
            if pattern.search(node.value):
                hits.append(f"{rel_path}:{node.lineno}: {node.value.strip()[:90]!r}")
    return hits


def _scan_sqlite_row_dot_get(source: str, rel_path: str) -> list[str]:
    """Flow-sensitive per-function AST check for `row = fetchone(); row.get(...)`."""
    tree = ast.parse(source, filename=rel_path)
    violations: list[str] = []

    def is_fetchone_call(expr: ast.expr) -> bool:
        if isinstance(expr, ast.Await):
            expr = expr.value
        return (
            isinstance(expr, ast.Call)
            and isinstance(expr.func, ast.Attribute)
            and expr.func.attr == "fetchone"
        )

    def check_expr(expr: ast.AST, row_vars: set[str]) -> None:
        for sub in ast.walk(expr):
            if (
                isinstance(sub, ast.Call)
                and isinstance(sub.func, ast.Attribute)
                and sub.func.attr == "get"
                and isinstance(sub.func.value, ast.Name)
                and sub.func.value.id in row_vars
            ):
                violations.append(
                    f"{rel_path}:{sub.lineno}: {sub.func.value.id}.get(...) on raw fetchone() Row"
                )

    def walk_block(stmts: list[ast.stmt], row_vars: set[str]) -> None:
        for stmt in stmts:
            if isinstance(stmt, ast.Assign):
                check_expr(stmt.value, row_vars)
                if is_fetchone_call(stmt.value):
                    for t in stmt.targets:
                        if isinstance(t, ast.Name):
                            row_vars.add(t.id)
                else:
                    # Variable rebound to dict/something else — stop tracking as Row
                    for t in stmt.targets:
                        if isinstance(t, ast.Name):
                            row_vars.discard(t.id)
            elif isinstance(stmt, ast.AnnAssign):
                if stmt.value is not None:
                    check_expr(stmt.value, row_vars)
                    if isinstance(stmt.target, ast.Name):
                        if is_fetchone_call(stmt.value):
                            row_vars.add(stmt.target.id)
                        else:
                            row_vars.discard(stmt.target.id)
            elif isinstance(stmt, (ast.For, ast.AsyncFor)):
                check_expr(stmt.iter, row_vars)
                inner = set(row_vars)
                for name in ast.walk(stmt.target):
                    if isinstance(name, ast.Name):
                        inner.discard(name.id)
                walk_block(stmt.body, inner)
                walk_block(stmt.orelse, set(row_vars))
            elif isinstance(stmt, ast.If):
                check_expr(stmt.test, row_vars)
                walk_block(stmt.body, set(row_vars))
                walk_block(stmt.orelse, set(row_vars))
            elif isinstance(stmt, (ast.With, ast.AsyncWith)):
                for item in stmt.items:
                    check_expr(item.context_expr, row_vars)
                walk_block(stmt.body, set(row_vars))
            elif isinstance(stmt, ast.Try):
                walk_block(stmt.body, set(row_vars))
                for h in stmt.handlers:
                    walk_block(h.body, set(row_vars))
                walk_block(stmt.orelse, set(row_vars))
                walk_block(stmt.finalbody, set(row_vars))
            elif isinstance(stmt, ast.While):
                check_expr(stmt.test, row_vars)
                walk_block(stmt.body, set(row_vars))
                walk_block(stmt.orelse, set(row_vars))
            elif not isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                check_expr(stmt, row_vars)

    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            walk_block(node.body, set())

    return violations


def test_no_wal_journal_mode() -> None:
    """Windows WAL orphan corruption ban (TEST18): zero PRAGMA journal_mode=WAL."""
    hits: list[str] = []
    for py in sorted(SRC_DIR.rglob("*.py")):
        rel = py.relative_to(SRC_DIR).as_posix()
        hits.extend(
            _scan_string_constants_for_regex(
                py.read_text(encoding="utf-8"), _WAL_PRAGMA_RE, rel
            )
        )
    assert not hits, (
        "禁止启用 SQLite WAL 模式（Windows 易孤儿化损坏，须使用 DELETE）：\n"
        + "\n".join(hits)
    )
    # Negative control
    assert _scan_string_constants_for_regex(
        'sql = "PRAGMA journal_mode = WAL"\n', _WAL_PRAGMA_RE, "neg.py"
    )


def test_no_invalid_sqlite_add_column_if_not_exists() -> None:
    """SQLite rejects `ADD COLUMN IF NOT EXISTS` at runtime (f2af5be)."""
    hits: list[str] = []
    for py in sorted(SRC_DIR.rglob("*.py")):
        rel = py.relative_to(SRC_DIR).as_posix()
        hits.extend(
            _scan_string_constants_for_regex(
                py.read_text(encoding="utf-8"), _ADD_COL_IF_NOT_EXISTS_RE, rel
            )
        )
    assert not hits, (
        "SQLite 不支持 ADD COLUMN IF NOT EXISTS（请捕获 duplicate column 异常）：\n"
        + "\n".join(hits)
    )
    # Negative control
    assert _scan_string_constants_for_regex(
        'q = "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS foo TEXT"\n',
        _ADD_COL_IF_NOT_EXISTS_RE,
        "neg.py",
    )


def test_all_migration_columns_exist_in_canonical_schema() -> None:
    """Every `ALTER TABLE ... ADD COLUMN` across src/ must exist in canonical schema."""
    proj_conn, meta_conn = _build_canonical_dbs()
    proj_cols = _table_columns(proj_conn)
    meta_cols = _table_columns(meta_conn)

    missing: list[str] = []
    for py in sorted(SRC_DIR.rglob("*.py")):
        rel = py.relative_to(SRC_DIR).as_posix()
        tree = ast.parse(py.read_text(encoding="utf-8"), filename=rel)
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                for m in _ALTER_ADD_COL_RE.finditer(node.value):
                    table, col = m.group(1), m.group(2)
                    in_proj = table in proj_cols and col in proj_cols[table]
                    in_meta = table in meta_cols and col in meta_cols[table]
                    if not (in_proj or in_meta):
                        missing.append(
                            f"{rel}:{node.lineno}: {table}.{col} not in canonical schema"
                        )
    assert not missing, (
        "发现迁移列未进入正典 schema（新库建表会缺列）：\n" + "\n".join(missing)
    )


def test_all_static_sql_statements_explain_cleanly() -> None:
    """Run SQLite EXPLAIN on every static SELECT/INSERT/UPDATE/DELETE in src/hiveweave."""
    proj_conn, meta_conn = _build_canonical_dbs()
    checked = 0
    errors: list[str] = []

    for py in sorted(SRC_DIR.rglob("*.py")):
        rel = py.relative_to(SRC_DIR).as_posix()
        tree = ast.parse(py.read_text(encoding="utf-8"), filename=rel)
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                if node.func.attr not in (
                    "execute",
                    "execute_by_project",
                    "query",
                    "query_one",
                    "fetchone",
                    "fetchall",
                ):
                    continue
                for idx in (0, 1):
                    if (
                        idx < len(node.args)
                        and isinstance(node.args[idx], ast.Constant)
                        and isinstance(node.args[idx].value, str)
                    ):
                        sql = node.args[idx].value.strip()
                        head = sql.split(None, 1)[0].upper() if sql else ""
                        if head not in ("SELECT", "INSERT", "UPDATE", "DELETE"):
                            continue
                        checked += 1
                        ok = False
                        err_msgs: list[str] = []
                        for label, conn in (("proj", proj_conn), ("meta", meta_conn)):
                            try:
                                _explain_sql(conn, sql)
                                ok = True
                                break
                            except (sqlite3.OperationalError, sqlite3.ProgrammingError) as exc:
                                err_msgs.append(f"{label}: {exc}")
                        if not ok:
                            errors.append(
                                f"{rel}:{node.lineno}: {sql[:100]!r} -> {' | '.join(err_msgs)}"
                            )

    assert checked >= 300, f"Expected >=300 static SQL statements, only scanned {checked}"
    assert not errors, (
        "静态 SQL EXPLAIN 失败（引用了不存在的表或列）：\n" + "\n".join(errors)
    )

    # Negative control: bogus column MUST fail EXPLAIN on both canonical schemas
    for conn in (proj_conn, meta_conn):
        failed = False
        try:
            _explain_sql(conn, "SELECT definitely_nonexistent_col_xyz FROM agents")
        except sqlite3.OperationalError:
            failed = True
        assert failed


def test_no_sqlite_row_dot_get() -> None:
    """Ban `.get(...)` on raw `fetchone()` sqlite3.Row without dict() conversion."""
    violations: list[str] = []
    for py in sorted(SRC_DIR.rglob("*.py")):
        rel = py.relative_to(SRC_DIR).as_posix()
        violations.extend(
            _scan_sqlite_row_dot_get(py.read_text(encoding="utf-8"), rel)
        )
    assert not violations, (
        "发现对未转 dict 的 sqlite3.Row 直接调用 .get(...)：\n"
        + "\n".join(violations)
    )

    # Positive & negative controls
    bad_code = """
async def broken(conn):
    cur = await conn.execute("SELECT id FROM agents")
    row = await cur.fetchone()
    return row.get("id")
"""
    assert _scan_sqlite_row_dot_get(bad_code, "bad.py")

    good_code = """
async def fixed(conn, items):
    cur = await conn.execute("SELECT id FROM agents")
    row = await cur.fetchone()
    d = dict(row) if row else {}
    _ = d.get("id")
    for row in items:
        _ = row.get("id")
"""
    assert _scan_sqlite_row_dot_get(good_code, "good.py") == []


def test_service_migrated_sets_keyed_by_generation_tuple() -> None:
    """Service-level `_migrated` sets must be keyed by (workspace, generation), not bare str."""
    bad: list[str] = []
    found = 0
    for py in sorted((SRC_DIR / "services").rglob("*.py")):
        rel = py.relative_to(SRC_DIR).as_posix()
        tree = ast.parse(py.read_text(encoding="utf-8"), filename=rel)
        for stmt in tree.body:
            if (
                isinstance(stmt, ast.AnnAssign)
                and isinstance(stmt.target, ast.Name)
                and stmt.target.id == "_migrated"
            ):
                found += 1
                ann_src = ast.unparse(stmt.annotation)
                if "tuple[" not in ann_src.replace(" ", "").lower():
                    bad.append(f"{rel}:{stmt.lineno}: _migrated: {ann_src}")
            elif isinstance(stmt, ast.Assign):
                for t in stmt.targets:
                    if isinstance(t, ast.Name) and t.id == "_migrated":
                        bad.append(
                            f"{rel}:{stmt.lineno}: unannotated _migrated (must be set[tuple[str, int]])"
                        )
    assert found >= 5, f"Expected >=5 service _migrated caches, found {found}"
    assert not bad, (
        "服务级 _migrated 必须用 set[tuple[str, int]] 绑定 DB 代际号（防重建库跳过迁移）：\n"
        + "\n".join(bad)
    )


def test_project_db_enforces_delete_mode_and_write_lock() -> None:
    """Verify db/project.py exposes workspace write lock and uses DELETE journal mode."""
    from hiveweave.db import project as project_db

    assert callable(getattr(project_db, "get_workspace_write_lock", None))
    src_text = (SRC_DIR / "db" / "project.py").read_text(encoding="utf-8")
    assert "journal_mode=DELETE" in src_text or "journal_mode = DELETE" in src_text
