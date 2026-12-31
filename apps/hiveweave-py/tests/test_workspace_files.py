"""Exercise collaboration paths through the real tool against a temporary project."""
from __future__ import annotations

import asyncio
import hashlib
import os
import sqlite3
from unittest.mock import AsyncMock

import pytest

from hiveweave.db import project as db
from hiveweave.services.tasks.db import _execute, _query
from hiveweave.tools.workspace_files import WorkspaceFileParams, workspace_file_tool

PID = "workspace-io"


@pytest.fixture
async def project(tmp_path, monkeypatch):
    monkeypatch.setattr("hiveweave.db.meta.get_project_workspace", AsyncMock(return_value=str(tmp_path)))
    monkeypatch.setattr("hiveweave.tools.workspace_files.get_project_id", AsyncMock(return_value=PID))
    try:
        for name in ["writer", "peer"]:
            await _execute(PID, "INSERT INTO agents (id, project_id, role, permission_type, name)"
                           " VALUES (?, ?, 'executor', 'executor', ?)", [name, PID, name])
        yield tmp_path
    finally:
        await db.evict_project_db(str(tmp_path))
        db.clear_evicted_workspace(str(tmp_path))


async def order(mode="shared", tid="first", author="writer"):
    await _execute(PID, "INSERT INTO tasks (id, project_id, title, assignee_id, creator_id, status,"
                   " created_at, updated_at, workspace_mode) VALUES (?, ?, 'write', ?, 'manager',"
                   " 'running', 1, 1, ?)", [tid, PID, author, mode])
    return dict((await _query(PID, "SELECT * FROM tasks WHERE id=?", [tid]))[0])


async def run(action, path="", tid="first", actor="writer", **kwargs):
    args = WorkspaceFileParams(action=action, taskId=tid, path=path, **kwargs)
    return await workspace_file_tool(args, actor, "ignored-agent-cwd")


async def test_two_authors_read_and_compare_before_replace(project):
    from hiveweave.services.tasks.workspace_files import verify_workspace_delivery

    first = await order()
    other = await order(tid="second", author="peer")
    chapter = "book/first.md"
    assert (await run("list")).extra["entries"] == []
    assert (await run("write", chapter, content="第一章")).success
    dest = project / "collaboration/shared/book/first.md"
    assert dest.read_text(encoding="utf-8") == "第一章"
    sha = hashlib.sha256("第一章".encode()).hexdigest()
    assert await verify_workspace_delivery(PID, first) == {chapter: sha}
    peer = {"tid": "second", "actor": "peer"}
    receipt = await run("read", chapter, **peer)
    assert receipt.success and receipt.extra["sha256"] == sha
    assert not (await run("write", chapter, content="未读", **peer)).success
    assert not (await run("write", chapter, content="第一章", expectedSha256=sha, **peer)).success
    assert (await run("write", chapter, content="第二章", expectedSha256=sha, **peer)).success
    assert not (await run("write", chapter, content="第三章", expectedSha256=sha)).success
    assert dest.read_text(encoding="utf-8") == "第二章"
    with pytest.raises(ValueError):
        await verify_workspace_delivery(PID, first)
    assert await verify_workspace_delivery(PID, other) == {chapter: hashlib.sha256(dest.read_bytes()).hexdigest()}
    peer_sha = hashlib.sha256(dest.read_bytes()).hexdigest()
    assert (await run("write", chapter, content="第一章", expectedSha256=peer_sha, **peer)).success
    assert hashlib.sha256(dest.read_bytes()).hexdigest() == sha
    with pytest.raises(ValueError):
        await verify_workspace_delivery(PID, first)
    dest.write_text("external change")
    with pytest.raises(ValueError):
        await verify_workspace_delivery(PID, other)


async def test_same_name_independent_partitions_and_immutable_mode(project):
    await order("partitioned")
    await order("partitioned", "second", "peer")
    jobs = [run("write", "a.txt", content="mine"), run("write", "a.txt", "second", "peer", content="other")]
    assert all(reply.success for reply in await asyncio.gather(*jobs))
    base = project / "collaboration/agents"
    assert (base / "writer/a.txt").read_text() == "mine"
    assert (base / "peer/a.txt").read_text() == "other"
    assert not (await run("read", "../peer/a.txt")).success
    assert not (await run("read", "a.txt", "second")).success


async def test_main_and_read_only_can_never_write_into_collaboration(project):
    await order("main_serial")
    await order("read_only", "second", "peer")
    assert (await run("write", "src/a.py", content="hello")).success
    assert (project / "src/a.py").read_text() == "hello"
    assert (await run("read", "src/a.py", "second", "peer")).success
    assert not (await run("write", "src/b.py", "second", "peer", content="no")).success
    assert not (await run("write", "collaboration/shared/a.py", content="no")).success
    assert not (project / "src/b.py").exists()


async def test_serialized_compare_and_swap_race(project):
    await order()
    await order(tid="second", author="peer")
    peer = {"tid": "second", "actor": "peer"}
    jobs = [run("write", "x", content="one"), run("write", "x", content="two", **peer)]
    winner, = [r for r in await asyncio.gather(*jobs) if r.success]
    digest = winner.extra["sha256"]
    jobs = [run("write", "x", content="three", expectedSha256=digest),
            run("write", "x", content="four", expectedSha256=digest, **peer)]
    latest, = [r for r in await asyncio.gather(*jobs) if r.success]
    assert latest.extra["sha256"] == hashlib.sha256((project / "collaboration/shared/x").read_bytes()).hexdigest()


async def test_every_write_advances_only_affected_task_revisions(project):
    await order()
    await order(tid="second", author="peer")
    await order(tid="third")

    async def revisions():
        return dict(await _query(PID, "SELECT id, workspace_revision FROM tasks"))

    first = await run("write", "x", content="1")
    assert first.success
    assert await revisions() == {"first": 1, "second": 0, "third": 0}
    second = await run("write", "x", "second", "peer", expectedSha256=first.extra["sha256"], content="2")
    assert second.success
    assert await revisions() == {"first": 2, "second": 1, "third": 0}
    assert not (await run("write", "x", content="3", expectedSha256=first.extra["sha256"])).success
    assert await revisions() == {"first": 2, "second": 1, "third": 0}


async def test_file_write_failure_rolls_back_version_and_leaves_original(project):
    await order()
    written = await run("write", "x", content="first")
    directory = project / "collaboration/shared"
    (directory / "empty").mkdir()
    denied = await run("write", "empty", content="unpublished")
    assert not denied.success
    assert (directory / "x").read_text() == "first"
    assert (directory / "empty").is_dir()
    rows = await _query(PID, "SELECT path, sha256 FROM workspace_file_versions")
    assert [tuple(row) for row in rows] == [("x", written.extra["sha256"])]
    assert (await _query(PID, "SELECT workspace_revision FROM tasks"))[0][0] == 1


async def test_failed_commit_restores_old_contents_and_ownership(project, monkeypatch):
    from hiveweave.services.tasks.workspace_files import verify_workspace_delivery

    task = await order()
    initial = await run("write", "x", content="before")
    digest = initial.extra["sha256"]
    conn = await db.ensure_project_db(str(project))
    with monkeypatch.context() as fail:
        fail.setattr(conn, "commit", AsyncMock(side_effect=sqlite3.OperationalError("disk full")))
        assert not (await run("write", "x", content="after", expectedSha256=digest)).success
        assert not (await run("write", "y", content="new file")).success
    assert not (project / "collaboration/shared/y").exists()
    assert (project / "collaboration/shared/x").read_text() == "before"
    assert await verify_workspace_delivery(PID, task) == {"x": digest}
    assert (await _query(PID, "SELECT workspace_revision FROM tasks"))[0][0] == 1


@pytest.mark.parametrize("path", [
    "/tmp/out", "D:/out", "../x", "x/../x", "x/.git/config", ".hiveweave/data.db",
    "private/key.pem", "dir/.env.demo", "credentials.json", "token.json", "id_ed25519",
    "CON", "foo:bar", "foo. ", "a~1/file", ".ssh/config",
])
async def test_denied_paths(project, path):
    await order("main_serial")
    assert not (await run("write", path, content="x")).success
    assert not (await run("read", path)).success


async def test_untrusted_links_and_private_entries_are_hidden(project):
    await order("main_serial")
    source = project / "source.txt"
    source.write_text("ok")
    os.link(source, project / "alias.txt")
    (project / ".env").write_text("sensitive")
    (project / "book").mkdir()
    listings = (await run("list")).extra["entries"]
    assert [entry["name"] for entry in listings] == ["book"]
    assert not (await run("read", "alias.txt")).success
    assert not (await run("write", "alias.txt", content="test",
                          expectedSha256=hashlib.sha256(b"ok").hexdigest())).success
    assert source.read_text() == "ok"


async def test_project_cannot_redirect_shared_root_to_another_directory(project):
    from hiveweave.services.tasks.workspace_files import workspace_root

    task = await order()
    target = project / "other"
    target.mkdir()
    try:
        (project / "collaboration").symlink_to(target, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"symlinks unavailable: {exc}")
    with pytest.raises(ValueError):
        workspace_root(str(project), task)
    assert not (await run("write", "x", content="unsafe")).success
    assert not (target / "shared").exists()


@pytest.mark.parametrize("table,column,key,value", [
    ("tasks", "workspace_mode", "first", "isolated"),
    ("tasks", "assignee_id", "first", "peer"),
    ("tasks", "status", "first", "blocked"),
    ("tasks", "is_archived", "first", 1),
    ("agents", "status", "writer", "dismissed"),
    ("agents", "project_id", "writer", "another"),
])
async def test_access_follows_live_task_and_agent_rows(project, table, column, key, value):
    await order()
    await _execute(PID, f"UPDATE {table} SET {column}=? WHERE id=?", [value, key])
    assert not (await run("list")).success
    assert not (await run("write", "a", content="x")).success
    assert not (project / "collaboration").exists()


async def test_read_capability_does_not_grant_write(project):
    await order("main_serial")
    await _execute(PID, "UPDATE agents SET role='hr',permission_type='hr' WHERE id='writer'")
    assert not (await run("write", "a", content="x")).success
    assert not (project / "a").exists()


async def test_readonly_role_can_access_assigned_files_but_cannot_write(project):
    await order("main_serial")
    await _execute(PID, "UPDATE agents SET permission_type='readonly' WHERE id='writer'")
    (project / "book.md").write_text("draft")
    assert (await run("read", "book.md")).success
    assert not (await run("write", "a", content="no")).success


def test_parameter_aliases_match_the_gate():
    from hiveweave.tools.executor import _schema_fields_from_pydantic

    schema = _schema_fields_from_pydantic(WorkspaceFileParams)
    assert set(schema["required"]) == {"taskId", "action"}
    assert "task_id" in schema["properties"]["taskId"]["aliases"]
    assert "expected_sha256" in schema["properties"]["expectedSha256"]["aliases"]


async def test_only_assignee_writes_and_owner_reviewers_read(project):
    await order("partitioned")
    assert (await run("write", "book.md", content="初稿")).success
    for agent, role in [("manager", "coordinator"), ("reviewer", "coordinator"),
                        ("other", "coordinator")]:
        await _execute(PID, "INSERT INTO agents (id, project_id, role, permission_type, name)"
                       " VALUES (?,?,?,?,?)", [agent, PID, role, role, agent])
    await _execute(PID, "UPDATE tasks SET reviewer_id='reviewer' WHERE id='first'")
    for status in ("running", "submitted", "reviewing", "approved", "closed"):
        await _execute(PID, "UPDATE tasks SET status=? WHERE id='first'", [status])
        for actor in ("manager", "reviewer"):
            assert (await run("list", actor=actor)).success
            assert (await run("read", "book.md", actor=actor)).success
            assert not (await run("write", "x.md", actor=actor, content="no")).success
        assert not (await run("list", actor="other")).success
        if status == "submitted":
            assert (await run("read", "book.md")).success
            assert not (await run("write", "x.md", content="no")).success
    await _execute(PID, "UPDATE tasks SET reviewer_id='peer' WHERE id='first'")
    assert not (await run("list", actor="peer")).success
    await _execute(PID, "UPDATE agents SET status='dismissed' WHERE id='manager'")
    assert not (await run("list", actor="manager")).success
    rows = await _query(PID, "SELECT author_id, task_id, path FROM workspace_file_versions")
    assert [tuple(row) for row in rows] == [("writer", "first", "book.md")]
