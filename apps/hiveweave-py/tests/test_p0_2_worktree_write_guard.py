"""P0-2（TEST_DSH_93）：写守卫 fail-closed —— 绑定在、树不在 ⇒ 拒绝写项目根.

事故：8 个执行者的 worktree 先后变 husk；写守卫在「任务已 submitted /
approved（不再算在途写任务）」时放行，A720 直接在 MAIN 写 manifest 并
`git add -A` + `git commit`，4 个提交可达 main（791375d 等）。

判据变化（本文件钉死）：
- `agents.workspace_path` 非空（有绑定）⇒ 哪怕任务全收口，也不得在项目根写
  —— 绑定 = 平台认为它该在自己的树里；解析成项目根就是树坏了。
- 无绑定 + 无在途写任务 ⇒ 保留 TEST6 的 VERIFY-only/idle 豁免（允许）。
- 证明不了（判据抛异常 / 缺 short_id/project_id）⇒ 拒绝。
- shell 三件（bash/pwsh/run_command）同受此门 —— 事故的提交是经 pwsh 打的。
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from hiveweave.tools.pipeline import (
    _WRITE_REQUIRE_WORKTREE_TOOLS,
    ToolContext,
    _refuse_project_root_write,
)


def _agent(**over) -> dict:
    base = {
        "id": "a1",
        "short_id": "A720",
        "permission_type": "executor",
        "project_id": "p1",
        "role": "dev",
        "workspace_path": "",
    }
    base.update(over)
    return base


def _ctx(agent: dict) -> ToolContext:
    org = MagicMock()
    org.get_agent = AsyncMock(return_value=agent)
    return ToolContext(org=org)


def _patches(tmp_path, *, needs_write=False, writer=True, needs_side=None):
    """统一打桩：项目根 = tmp；写树需求判据可控。"""
    return (
        patch(
            "hiveweave.services.git_worktree.agent_gets_write_worktree",
            return_value=writer,
        ),
        patch(
            "hiveweave.tools.file.infer_project_root",
            return_value=str(tmp_path),
        ),
        patch(
            "hiveweave.db.meta.get_project_workspace",
            AsyncMock(return_value=str(tmp_path)),
        ),
        patch(
            "hiveweave.services.git_worktree._assignee_needs_write_worktree",
            AsyncMock(side_effect=needs_side) if needs_side
            else AsyncMock(return_value=needs_write),
        ),
    )


@pytest.mark.asyncio
async def test_bound_agent_refused_even_when_no_write_task(tmp_path):
    """核心回归：有绑定 + 任务已收口（needs_write=False）仍必须拒绝。

    旧实现在这里 return None（放行）——正是事故形态。"""
    agent = _agent(
        workspace_path=str(tmp_path / ".hiveweave" / "worktrees" / "A720")
    )
    p1, p2, p3, p4 = _patches(tmp_path, needs_write=False)
    with p1, p2, p3, p4:
        err = await _refuse_project_root_write(
            "a1", str(tmp_path), "write_file", _ctx(agent)
        )
    assert err and "Refusing write_file on project root" in err
    assert "A720" in err
    assert "do NOT write to main" in err


@pytest.mark.asyncio
async def test_bound_agent_shell_refused(tmp_path):
    """shell 三件同门：事故的 4 个提交是 bash/pwsh 打的，不是 write_file。"""
    agent = _agent(
        workspace_path=str(tmp_path / ".hiveweave" / "worktrees" / "A720")
    )
    p1, p2, p3, p4 = _patches(tmp_path, needs_write=False)
    with p1, p2, p3, p4:
        err = await _refuse_project_root_write(
            "a1", str(tmp_path), "bash", _ctx(agent)
        )
    assert err and "Refusing bash on project root" in err


def test_shell_tools_are_guarded():
    """清单钉子：shell 三件必须在守卫集合里（显式 MAIN 通道 *_main 不在）。"""
    for name in ("bash", "pwsh", "run_command",
                 "write_file", "apply_patch"):
        assert name in _WRITE_REQUIRE_WORKTREE_TOOLS
    for name in ("bash_main", "pwsh_main", "read_file"):
        assert name not in _WRITE_REQUIRE_WORKTREE_TOOLS


@pytest.mark.asyncio
async def test_unbound_verify_only_writer_allowed(tmp_path):
    """TEST6 契约保留：无绑定 + 无在途写任务 ⇒ 允许在 MAIN 写临时验证脚本。"""
    agent = _agent(workspace_path="")
    p1, p2, p3, p4 = _patches(tmp_path, needs_write=False)
    with p1, p2, p3, p4:
        err = await _refuse_project_root_write(
            "a1", str(tmp_path), "write_file", _ctx(agent)
        )
    assert err is None


@pytest.mark.asyncio
async def test_unbound_with_write_task_refused(tmp_path):
    """无绑定 + 确有在途写任务 ⇒ 拒绝（树该被 ensure 却不在）。"""
    agent = _agent(workspace_path="")
    p1, p2, p3, p4 = _patches(tmp_path, needs_write=True)
    with p1, p2, p3, p4:
        err = await _refuse_project_root_write(
            "a1", str(tmp_path), "write_file", _ctx(agent)
        )
    assert err and "in-flight write tasks" in err


@pytest.mark.asyncio
async def test_probe_exception_fails_closed(tmp_path):
    """判据抛异常 ⇒ 拒绝（旧实现 fail-open，把异常当豁免）。"""
    agent = _agent(workspace_path="")
    p1, p2, p3, p4 = _patches(
        tmp_path, needs_side=RuntimeError("db locked"))
    with p1, p2, p3, p4:
        err = await _refuse_project_root_write(
            "a1", str(tmp_path), "write_file", _ctx(agent)
        )
    assert err and "cannot verify" in err


@pytest.mark.asyncio
async def test_ceo_still_allowed_on_root(tmp_path):
    """CEO/HR 按设计在项目根工作 —— 守卫不得误伤。"""
    agent = _agent(permission_type="coordinator", role="ceo",
                   workspace_path="")
    p1, p2, p3, p4 = _patches(tmp_path, writer=False)
    with p1, p2, p3, p4:
        err = await _refuse_project_root_write(
            "a1", str(tmp_path), "write_file", _ctx(agent)
        )
    assert err is None
