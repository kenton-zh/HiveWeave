"""Management slimming P1 tests: suppress non-terminal progress wakeups.

Pure in-progress transitions (claimed, running, reviewing, verifying) must NOT
clear task wait contracts or spam superiors with '[任务状态变更]' wakes.
Actionable/terminal transitions (submitted, blocked, rework, approved, closed,
cancelled) MUST still clear waits and wake waiters immediately.
"""

from __future__ import annotations

import tempfile
import time
import uuid
from pathlib import Path
from unittest.mock import patch

import pytest

from hiveweave.db import project as project_db
from hiveweave.services import task as task_module
from hiveweave.services.task import TaskService
from hiveweave.services.wait_contract import should_wake_task_waiters

PROJECT_ID = "proj-p1-silent-progress"
CEO = "agent-ceo"
EXEC = "agent-exec"


async def _noop(*args, **kwargs) -> None:
    return None


@pytest.fixture
async def env():
    with tempfile.TemporaryDirectory() as tmpdir:
        workspace_path = str(Path(tmpdir).resolve())

        async def fake_ws(pid: str):
            return workspace_path if pid == PROJECT_ID else None

        task_module._migrated.clear()
        with patch("hiveweave.db.meta.get_project_workspace", fake_ws):
            yield {"workspace": workspace_path}

        async with project_db._ensure_lock:
            conn = project_db._cache.pop(workspace_path, None)
        if conn is not None:
            try:
                await conn.close()
            except Exception:
                pass


async def _add_task_wait(workspace: str, agent_id: str, task_id: str) -> None:
    conn = await project_db.ensure_project_db(workspace)
    now = int(time.time() * 1000)
    await conn.execute(
        "INSERT INTO agent_waits (id, agent_id, project_id, kind, ref, "
        "wake_on, expires_at, created_at) VALUES (?, ?, ?, 'task', ?, "
        "'[\"task_transition\"]', ?, ?)",
        [str(uuid.uuid4()), agent_id, PROJECT_ID, task_id, now + 600_000, now],
    )
    await conn.commit()


async def _wake_messages(workspace: str, agent_id: str) -> list[str]:
    conn = await project_db.ensure_project_db(workspace)
    cur = await conn.execute(
        "SELECT message FROM inbox WHERE to_agent_id = ? ORDER BY created_at",
        [agent_id],
    )
    rows = await cur.fetchall()
    await cur.close()
    return [str(r[0]) for r in rows]


async def _active_wait_count(workspace: str, task_id: str) -> int:
    conn = await project_db.ensure_project_db(workspace)
    cur = await conn.execute(
        "SELECT COUNT(*) FROM agent_waits WHERE ref = ? AND cleared_at IS NULL",
        [task_id],
    )
    n = (await cur.fetchone())[0]
    await cur.close()
    return int(n)


def test_should_wake_task_waiters_matrix():
    for silent in ("claimed", "running", "reviewing", "verifying"):
        assert should_wake_task_waiters(silent) is False
    for actionable in ("submitted", "blocked", "rework", "approved", "closed", "cancelled"):
        assert should_wake_task_waiters(actionable) is True
    # Multi-step through rework -> running MUST wake
    assert should_wake_task_waiters("running", through_statuses=("reviewing", "rework")) is True
    # Multi-step pure progress created -> claimed -> running stays silent
    assert should_wake_task_waiters("running", through_statuses=("claimed",)) is False


@pytest.mark.asyncio
async def test_claimed_and_running_do_not_break_wait_or_wake_ceo(env):
    ts = TaskService()
    tid = await ts.create_task(PROJECT_ID, "Feature", "desc", creator_id=CEO, assignee_id=EXEC)
    await _add_task_wait(env["workspace"], CEO, tid)

    with patch("hiveweave.agents.trigger.trigger_subordinate", _noop):
        await ts.claim_task(PROJECT_ID, tid, EXEC)
        await ts.start_task(PROJECT_ID, tid)

    # Wait contract must remain active and CEO must NOT receive wake spam
    assert await _active_wait_count(env["workspace"], tid) == 1
    assert await _wake_messages(env["workspace"], CEO) == []

    # When task reaches submitted (actionable), wait clears and CEO wakes once
    with patch("hiveweave.agents.trigger.trigger_subordinate", _noop):
        await ts._transition(PROJECT_ID, tid, "submitted")

    assert await _active_wait_count(env["workspace"], tid) == 0
    msgs = await _wake_messages(env["workspace"], CEO)
    assert len(msgs) == 1
    assert "submitted" in msgs[0]


@pytest.mark.asyncio
async def test_reviewing_transition_stays_silent_for_waiters(env):
    ts = TaskService()
    tid = await ts.create_task(PROJECT_ID, "Feature", "desc", creator_id=CEO, assignee_id=EXEC)
    with patch("hiveweave.agents.trigger.trigger_subordinate", _noop):
        await ts.claim_task(PROJECT_ID, tid, EXEC)
        await ts.start_task(PROJECT_ID, tid)
        await ts._transition(PROJECT_ID, tid, "submitted")

    await _add_task_wait(env["workspace"], CEO, tid)
    with patch("hiveweave.agents.trigger.trigger_subordinate", _noop):
        await ts._transition(PROJECT_ID, tid, "reviewing")

    assert await _active_wait_count(env["workspace"], tid) == 1
    assert await _wake_messages(env["workspace"], CEO) == []
