"""Coordination across managed workspaces in the same project."""
import asyncio
from unittest.mock import AsyncMock

import pytest

from hiveweave.db import project as db
from hiveweave.services.task import TaskService
from hiveweave.services.tasks.db import _execute, _query
from hiveweave.services.tasks.workspace_runtime import workspace_denial

PID = "policy-atomic"


@pytest.fixture
async def service(tmp_path, monkeypatch):
    monkeypatch.setattr("hiveweave.db.meta.get_project_workspace", AsyncMock(return_value=str(tmp_path)))
    for name, role in [("lead", "coordinator"), ("one", "executor"), ("two", "executor")]:
        await _execute(PID, "INSERT INTO agents (id,project_id,name,role,permission_type) VALUES (?,?,?,?,?)",
                       [name, PID, name, role, role])
    try:
        yield TaskService()
    finally:
        await db.evict_project_db(str(tmp_path))
        db.clear_evicted_workspace(str(tmp_path))


async def make(service, actor, mode):
    return await service.create_task(PID, f"{mode} {actor}", "", "lead", assignee_id=actor,
                                     workspace_mode=mode, policy_id="docs_only")


async def test_main_writer_slot_is_atomic_and_released_on_block(service):
    ids = [await make(service, name, "main_serial") for name in ("one", "two")]
    results = await asyncio.gather(*(service.start_task(PID, t) for t in ids), return_exceptions=True)
    assert sum(isinstance(r, ValueError) for r in results) == 1, results
    rows = await _query(PID, "SELECT id FROM tasks WHERE status='running'")
    assert len(rows) == 1
    first = rows[0]["id"]
    other = next(t for t in ids if t != first)
    agent = {"id": "lead", "project_id": PID, "permission_type": "ceo"}
    assert await workspace_denial(agent, "bash")
    await service._transition(PID, first, "blocked")
    await service.start_task(PID, other)
    assert (await service.get_task(PID, other))["status"] == "running"
    assert (await service.get_task(PID, first))["status"] == "blocked"


async def test_same_agent_cannot_mix_read_only_with_other_active_modes(service):
    agent = {"id": "one", "project_id": PID, "permission_type": "executor"}
    read = await make(service, "one", "read_only")
    shared = await make(service, "one", "shared")
    await service.start_task(PID, read)
    with pytest.raises(ValueError):
        await service.start_task(PID, shared)
    for tool in ("bash", "write_file", "apply_patch", "python_script", "git_worktree_checkpoint", "pwsh_main"):
        assert await workspace_denial(agent, tool)
    assert not await workspace_denial(agent, "submit_task")
    await service._transition(PID, read, "blocked")
    await service.start_task(PID, shared)
    with pytest.raises(ValueError):
        await service.submit_task(PID, shared, {"files_changed": ["not-mine.txt"]})
    assert (await service.get_task(PID, shared))["status"] == "running"


async def test_claimed_can_inspect_before_starting_but_not_write(service):
    from hiveweave.services.tasks.workspace_files import access_workspace_file

    tid = await make(service, "one", "shared")
    assert (await service.get_task(PID, tid))["status"] == "claimed"
    assert (await access_workspace_file(PID, "one", tid, "list"))["entries"] == []
    with pytest.raises(ValueError):
        await access_workspace_file(PID, "two", tid, "list")
    with pytest.raises(ValueError):
        await access_workspace_file(PID, "one", tid, "write", path="draft.md", content="too early")
    await service.start_task(PID, tid)
    result = await access_workspace_file(PID, "one", tid, "write", path="draft.md", content="chapter")
    assert result["version"] == 1
    assert not await workspace_denial({"id": "one", "project_id": PID}, "hire_agent")


async def test_read_only_approval_cannot_inspect_private_paths_or_use_a_missing_root(service, tmp_path, monkeypatch):
    from hiveweave.services.tasks.acceptance_gate import assess
    from hiveweave.services.tasks import acceptance_runner

    task = await service.get_task(PID, await make(service, "one", "read_only"))
    for path in ("collaboration/shared/story.md", ".internal/story.md"):
        file = tmp_path / path
        file.parent.mkdir(parents=True)
        file.write_text("story", encoding="utf-8")
    reads = []
    original = acceptance_runner._read

    def record(root, path, limit):
        reads.append(path)
        return original(root, path, limit)

    monkeypatch.setattr(acceptance_runner, "_read", record)
    task["acceptance_rules"] = {"checks": [
        {"type": "text", "id": name, "path": path, "minChars": 1}
        for name, path in (("wrong", "collaboration/shared/story.md"), ("hidden", ".internal/story.md"))
    ]}
    report = await assess(service, PID, task, {}, "submit")
    assert not report["ok"]
    assert reads == []
    task["acceptance_rules"] = None
    monkeypatch.setattr(service, "_resolve_evidence_workspace", AsyncMock(return_value=""))
    report = await assess(service, PID, task, {}, "submit")
    assert not report["ok"]
