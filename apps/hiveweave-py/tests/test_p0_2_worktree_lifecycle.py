"""P0-2 生命周期改造：树跟 Agent 走，合并只释放任务分支.

改造前：merge 成功 / 任务 close ⇒ 删树（任务级回收清 agent 级资源）⇒
下个任务重建 ⇒ 与 heal / close-GC 拔河（TEST_DSH_93：8 棵树变 husk、
14 次 rebuild）。

改造后（本文件钉死）：
1. merge 后 ``release_task_branch`` 只删分支 + 树 detach 到 base，**树还在**；
2. 同一棵树接下一个任务 ⇒ 从 MAIN 当前 HEAD 新建分支（不是接在旧分支上）；
3. 树有未提交的 tracked 改动 ⇒ 拒绝换分支（不 stash / 不 reset）。
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from hiveweave.services.git_worktree import GitWorktreeService


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )


def _git_ok(cwd: Path, *args: str) -> bool:
    return subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True
    ).returncode == 0


@pytest.fixture
def git_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@hiveweave.local")
    _git(repo, "config", "user.name", "HiveWeave Test")
    (repo / "README.md").write_text("hello\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "init")
    return repo


def _commit_in(wt: Path, name: str, text: str) -> None:
    (wt / name).write_text(text, encoding="utf-8")
    _git(wt, "add", name)
    _git(wt, "commit", "-m", f"add {name}")


@pytest.mark.asyncio
async def test_release_keeps_worktree_deletes_branch(git_repo: Path) -> None:
    gwt = GitWorktreeService()
    created = await gwt.create(
        str(git_repo), "A720", "task-one", task_id="aaaa1111-2222"
    )
    assert created["success"] is True
    wt = Path(created["path"])
    branch = created["branch"]
    _commit_in(wt, "a.txt", "1\n")
    _git(git_repo, "merge", "--no-edit", branch)

    released = await gwt.release_task_branch(str(git_repo), "A720", branch=branch)

    assert released["released"] is True
    assert released["kept_worktree"] is True
    assert wt.is_dir(), "树必须留下（agent 生命周期）"
    assert not _git_ok(git_repo, "rev-parse", "--verify", f"refs/heads/{branch}")
    # 树被 detach 到 base，而不是继续停在已合并分支上
    head = _git(wt, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    assert head == "HEAD"


@pytest.mark.asyncio
async def test_retask_branches_from_main_head(git_repo: Path) -> None:
    """下一个任务：同一棵树 → 新分支，起点 = MAIN 当前 HEAD。"""
    gwt = GitWorktreeService()
    first = await gwt.create(
        str(git_repo), "A720", "task-one", task_id="aaaa1111-2222"
    )
    wt = Path(first["path"])
    _commit_in(wt, "a.txt", "1\n")
    _git(git_repo, "merge", "--no-edit", first["branch"])
    # 合并后再落一个 MAIN 提交：新任务必须从这个位置起，而不是旧分支
    (git_repo / "main-only.txt").write_text("m\n", encoding="utf-8")
    _git(git_repo, "add", "main-only.txt")
    _git(git_repo, "commit", "-m", "main moved")
    head_main = _git(git_repo, "rev-parse", "HEAD").stdout.strip()

    await gwt.release_task_branch(
        str(git_repo), "A720", branch=first["branch"]
    )

    second = await gwt.create(
        str(git_repo), "A720", "task-two", task_id="bbbb3333-4444"
    )
    assert second["success"] is True
    assert second["branch"] != first["branch"]
    assert second["branch"].startswith("hw/A720/t-")
    assert Path(second["path"]) == wt, "必须复用同一棵树（不重建）"
    head_wt = _git(wt, "rev-parse", "HEAD").stdout.strip()
    assert head_wt == head_main, "新任务起点必须是 MAIN 当前 HEAD"


@pytest.mark.asyncio
async def test_retask_refuses_dirty_tracked_changes(git_repo: Path) -> None:
    """树有未提交 tracked 改动 ⇒ 拒绝换分支（不 stash / 不 reset）。"""
    gwt = GitWorktreeService()
    first = await gwt.create(
        str(git_repo), "A720", "task-one", task_id="aaaa1111-2222"
    )
    wt = Path(first["path"])
    (wt / "README.md").write_text("dirty\n", encoding="utf-8")

    second = await gwt.create(
        str(git_repo), "A720", "task-two", task_id="bbbb3333-4444"
    )

    assert second["success"] is False
    assert "uncommitted tracked changes" in second["message"]
    # 拒绝后仍停在原分支，改动原样保留
    head = _git(wt, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    assert head == first["branch"]
    assert (wt / "README.md").read_text(encoding="utf-8") == "dirty\n"


@pytest.mark.asyncio
async def test_release_skips_detach_when_assignee_busy(git_repo: Path) -> None:
    """在途任务的 agent 不被 detach（复审修正）。

    merge 可能发生在任务仍 running 时；detach 会把后续提交变成游离 HEAD
    上的孤儿，下一次 merge 还会以 worktree_detached 直接拒。忙 ⇒ 分支留下。
    """
    from unittest.mock import AsyncMock, patch

    gwt = GitWorktreeService()
    created = await gwt.create(
        str(git_repo), "A720", "task-one", task_id="aaaa1111-2222"
    )
    wt = Path(created["path"])
    branch = created["branch"]

    with patch(
        "hiveweave.services.git_worktree.reconcile._assignee_has_open_tasks",
        AsyncMock(return_value=True),
    ):
        released = await gwt.release_task_branch(
            str(git_repo), "A720", branch=branch
        )

    assert released["released"] is False
    assert released["preserved_branch"]["reason"] == "assignee_busy"
    assert _git_ok(git_repo, "rev-parse", "--verify", f"refs/heads/{branch}")
    assert _git(wt, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip() == branch


@pytest.mark.asyncio
async def test_legacy_create_from_detached_gets_work_branch(
    git_repo: Path,
) -> None:
    """无 task_id 的 legacy 调用：detached 树必须切回 hw/<sid>/work。

    旧代码在 detached 时返回 compute_branch_name() 这个**不存在**的分支名，
    调用方拿去 merge 会一路撞 worktree_detached。
    """
    gwt = GitWorktreeService()
    created = await gwt.create(
        str(git_repo), "A720", "task-one", task_id="aaaa1111-2222"
    )
    wt = Path(created["path"])
    _git(wt, "checkout", "--detach", "main")
    assert _git(wt, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip() == "HEAD"

    legacy = await gwt.create(str(git_repo), "A720", "legacy-caller")

    assert legacy["success"] is True
    assert legacy["branch"] == "hw/A720/work"
    assert _git_ok(git_repo, "rev-parse", "--verify", "refs/heads/hw/A720/work")
    assert _git(wt, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip() == (
        "hw/A720/work"
    )

