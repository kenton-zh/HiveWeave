"""Bounded text files and durable delivery provenance for managed workspaces."""
from __future__ import annotations

import asyncio
import hashlib
import os
import sqlite3
import stat
import tempfile
import time
from pathlib import Path
from typing import Any

from hiveweave.db import project as db
from hiveweave.services.policy import (
    FAMILY_CAPABILITIES,
    Capability,
    has_capability,
)

from .acceptance_rules import relative_parts
from .acceptance_runner import _read
from .db import _resolve_workspace

_MAX_BYTES = 256 * 1024
_MAX_ENTRIES = 100
def workspace_parts(path: str, mode: str, *, root: str | None = None) -> list[str]:
    from hiveweave.tools.file import _is_sensitive

    parts = relative_parts(path)
    if any(part.startswith(".") or _is_sensitive(part) for part in parts):
        raise ValueError("Private workspace path.")
    if mode in ("main_serial", "read_only") and parts[0].casefold() == "collaboration":
        raise ValueError("Use the assigned collaboration workspace.")
    if root is not None:
        _walk(Path(root), parts)
    return parts


def _inspect(path: Path) -> os.stat_result | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if (stat.S_ISLNK(info.st_mode)
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise ValueError("Linked files and directories are not workspace artifacts.")
    if not stat.S_ISDIR(info.st_mode) and (
        not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
    ):
        raise ValueError("Expected a regular file with one link.")
    return info


def _walk(root: Path, parts: list[str]) -> Path:
    current = root
    for part in parts:
        current = current / part
        _inspect(current)
    return current


def _prefix(task: dict) -> list[str]:
    mode = task.get("workspace_mode")
    if mode in ("read_only", "main_serial"):
        return []
    if mode == "shared":
        return ["collaboration", "shared"]
    if mode == "partitioned":
        owner = relative_parts(task.get("assignee_id", ""))
        if len(owner) != 1 or owner[0].startswith("."):
            raise ValueError("Invalid partition owner.")
        return ["collaboration", "agents", owner[0]]
    raise ValueError("Use the ordinary worktree tools on isolated tasks.")


def workspace_root(project_root: str, task: dict) -> str:
    """Derive a task's root from the project and its frozen mode, never the caller's cwd."""
    base = Path(project_root)
    if not base.is_absolute() or not base.is_dir() or _inspect(base) is None:
        raise ValueError("Project workspace unavailable.")
    directory = _walk(base, _prefix(task))
    if directory.exists() and not directory.is_dir():
        raise ValueError("Workspace root must be a directory.")
    return str(directory)


def evidence_path(root: str, task: dict, path: str) -> str:
    """Accept project-relative receipts only for the exact frozen workspace."""
    prefix = _prefix(task)
    parts = workspace_parts(path, task["workspace_mode"])
    if prefix and parts[:len(prefix)] == prefix:
        parts = parts[len(prefix):]
    if not parts or not _walk(Path(root), parts).is_file():
        raise ValueError(f"文件不在工单目录。请使用 workspace_file 返回的相对路径。{path}")
    return "/".join(parts)


def _listing(root: Path, mode: str, path: str) -> dict:
    parts = [] if path in ("", ".") else workspace_parts(path, mode)
    folder = _walk(root, parts)
    entries = []
    if folder.exists() or parts:
        for child in folder.iterdir():
            rel = "/".join([*parts, child.name])
            try:
                workspace_parts(rel, mode)
                info = _inspect(child)
            except (OSError, ValueError):
                continue
            if info:
                kind = "directory" if stat.S_ISDIR(info.st_mode) else "file"
                entries.append({"name": child.name, "type": kind})
                if len(entries) > _MAX_ENTRIES:
                    break
    return {"entries": sorted(entries[:_MAX_ENTRIES], key=lambda e: e["name"]),
            "truncated": len(entries) > _MAX_ENTRIES}


def _text(root: Path, path: str) -> tuple[str, str]:
    data = _read(root, path, _MAX_BYTES)
    if b"\0" in data:
        raise ValueError("Expected a UTF-8 text file.")
    return data.decode("utf-8"), hashlib.sha256(data).hexdigest()


def _install(root: Path, path: str, content: bytes, previous: str | None) -> None:
    target = _walk(root, relative_parts(path))
    target.parent.mkdir(parents=True, exist_ok=True)
    staged = None
    try:
        with tempfile.NamedTemporaryFile(dir=target.parent, prefix=".hw-", delete=False) as f:
            staged = Path(f.name)
            f.write(content)
        if previous is None:
            if os.name == "nt":
                os.rename(staged, target)  # Fails on an existing destination on Windows.
            else:
                os.link(staged, target)
        else:
            if _text(root, path)[1] != previous:
                raise ValueError("The file changed. Read the new version before replacing it.")
            if os.name != "nt":
                staged.chmod(stat.S_IMODE(target.stat().st_mode))
            os.replace(staged, target)
    finally:
        if staged is not None:
            staged.unlink(missing_ok=True)


async def _write(conn, task: dict, root: Path, path: str, content: bytes,
                 expected: str | None) -> dict:
    target = _walk(root, relative_parts(path))
    original, before = _text(root, path) if target.exists() else (None, None)
    if before != expected:
        raise ValueError("File version mismatch. Read the file and pass its sha256 as expectedSha256.")
    after = hashlib.sha256(content).hexdigest()
    if before == after:
        raise ValueError("Identical contents do not establish a new delivery.")
    file_key = os.path.normcase(str(target))
    cursor = await conn.execute(
        "INSERT INTO workspace_file_versions "
        "(task_id,author_id,mode,path,file_key,previous_sha256,sha256,updated_at) "
        "VALUES (?,?,?,?,?,?,?,?)",
        [task["id"], task["assignee_id"], task["workspace_mode"], path,
         file_key, before, after, int(time.time() * 1000)],
    )
    await conn.execute(
        "UPDATE tasks SET workspace_revision=workspace_revision+1 WHERE id IN "
        "(SELECT task_id FROM workspace_file_versions WHERE file_key=?)", [file_key],
    )
    _install(root, path, content, before)
    commit = asyncio.create_task(conn.commit())
    try:
        try:
            await asyncio.shield(commit)
        except asyncio.CancelledError:
            await commit
            raise
    except sqlite3.Error:
        # SQLite cannot roll back a published file. Restore it only while our
        # version is still present and the project lock remains held.
        if original is not None:
            _install(root, path, original.encode("utf-8"), after)
        elif _text(root, path)[1] == after:
            target.unlink()
        raise
    return {"path": path, "sha256": after, "previousSha256": before, "version": cursor.lastrowid}


def _authorize(task: dict, agent: dict, action: str) -> None:
    actor = agent["id"]
    status = task["status"]
    assignee = actor == task["assignee_id"]
    permitted = agent["permission_type"] in FAMILY_CAPABILITIES
    if action == "write":
        if (permitted and assignee and status == "running" and task["workspace_mode"] != "read_only"
                and has_capability(agent, Capability.SOURCE_WRITE)):
            return
        raise ValueError("Only the active assignee of a running writable task can write files.")
    if has_capability(agent, Capability.SOURCE_READ):
        if (assignee and status in ("claimed", "running", "submitted")
                and (permitted or agent["permission_type"] == "readonly")):
            return
        if (permitted and actor in (task["creator_id"], task["reviewer_id"])
                and status in ("running", "submitted", "reviewing", "approved", "closed")
                and has_capability(agent, Capability.REVIEW)):
            return
    raise ValueError("Read access requires a current assignment or a reviewer on this task.")


async def access_workspace_file(
    project_id: str, actor_id: str, task_id: str, action: str, *, path: str = "",
    content: str | None = None, expected_sha256: str | None = None,
    target_task_id: str | None = None,
) -> dict[str, Any]:
    from hiveweave.services.task import TaskService

    data = b""
    if action == "write":
        if not isinstance(content, str) or "\0" in content:
            raise ValueError("write requires UTF-8 text content.")
        data = content.encode("utf-8")
        if len(data) > _MAX_BYTES:
            raise ValueError("Text file exceeds 256 KiB.")
    elif action not in ("list", "read", "handoff") or content is not None or expected_sha256 is not None:
        raise ValueError("Use list or read without write parameters.")

    tid = await TaskService().require_task_id(project_id, task_id)
    if (action == "handoff" and not target_task_id) or (target_task_id is not None and action not in ("handoff", "read")):
        raise ValueError("Use targetTaskId for a handoff or for reading a handed-off file only.")
    target = (await TaskService().require_task_id(project_id, target_task_id)
              if target_task_id is not None else None)
    event_ts = None
    project = await _resolve_workspace(project_id)
    async with await db.get_workspace_write_lock(project):
        conn = await db.ensure_project_db(project)
        try:
            await conn.execute("BEGIN IMMEDIATE")
            tasks = list(await conn.execute_fetchall(
                "SELECT id, workspace_mode, assignee_id, creator_id, reviewer_id, status, "
                "workspace_revision, acceptance_result "
                "FROM tasks WHERE id=? AND project_id=? AND is_archived=0", [tid, project_id],
            ))
            agents = list(await conn.execute_fetchall(
                "SELECT * FROM agents WHERE id=? AND project_id=? AND status='active'",
                [actor_id, project_id],
            ))
            if not tasks or not agents:
                raise ValueError("Select an active agent and an unarchived task in the same project.")
            task, agent = dict(tasks[0]), dict(agents[0])
            if not target:
                _authorize(task, agent, action)
            mode = task["workspace_mode"]
            root = Path(workspace_root(project, task))
            if target:
                from .workspace_handoff import handoff
                path = "/".join(workspace_parts(path, mode))
                result, event_ts = await handoff(conn, project_id, task, target, agent, root, path,
                                                 grant=action == "handoff")
            elif action == "list":
                result = await asyncio.to_thread(_listing, root, mode, path)
            else:
                path = "/".join(workspace_parts(path, mode))
                if action == "read":
                    text, sha = await asyncio.to_thread(_text, root, path)
                    result = {"path": path, "sha256": sha, "content": text}
                else:
                    result = await _write(conn, task, root, path, data, expected_sha256)
            if action != "write":
                await conn.commit()
        except BaseException:
            await conn.rollback()
            raise
    if target and event_ts is not None:
        from .db import publish_task_event
        await publish_task_event(project_id, target, "task.workspace_handoff", None, event_ts)
    return {"taskId": tid, "workspaceMode": mode, **result}


def _verify(root: Path, rows: list) -> dict[str, str]:
    result = {}
    for row in rows:
        path = row["path"]
        if row["version"] != row["latest"]:
            raise ValueError(f"Another task replaced {path}. Refresh the delivery.")
        try:
            actual = _text(root, path)[1]
        except OSError as exc:
            raise ValueError(f"Unavailable workspace delivery: {path}") from exc
        if actual != row["sha256"]:
            raise ValueError(f"Workspace delivery changed after writing: {path}")
        result[path] = actual
    return result


async def verify_workspace_delivery(project_id: str, task: dict) -> dict[str, str]:
    """Check the last write per file by this task against the global last writer and disk."""
    mode = task["workspace_mode"]
    if mode in ("read_only", "isolated"):
        return {}
    project = await _resolve_workspace(project_id)
    async with await db.get_workspace_write_lock(project):
        root = Path(workspace_root(project, task))
        conn = await db.ensure_project_db(project)
        exists = await conn.execute_fetchall(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='workspace_file_versions'"
        )
        if not exists:
            return {}
        rows = await conn.execute_fetchall(
            "SELECT v.path, v.sha256, v.version, "
            "(SELECT MAX(version) FROM workspace_file_versions WHERE file_key=v.file_key) AS latest "
            "FROM workspace_file_versions v JOIN (SELECT MAX(version) AS last_write "
            "FROM workspace_file_versions WHERE task_id=? AND author_id=? AND mode=? GROUP BY file_key) own "
            "ON v.version=own.last_write",
            [task["id"], task.get("assignee_id"), mode],
        )
        return await asyncio.to_thread(_verify, root, list(rows))
