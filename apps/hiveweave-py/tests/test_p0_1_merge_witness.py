"""P0-1 witness 判据守卫 —— 重点是 **husk 不得被当成活树**。

审计实证：husk 目录（无 `.git`）里 `git rev-parse HEAD` 会**上溯到主仓**
并成功返回 main 的 HEAD ⇒ 只看 `is_dir()` 的判据会得出
`_is_ancestor(main_HEAD, main) == True` ⇒ 谎报 `already_merged`。
那正是 P0-1 要消灭的假成功（且 husk 里可能还有未提交文件）。
"""

from __future__ import annotations

import subprocess

import pytest

from hiveweave.services.git_worktree.merge_support import (
    VERDICT_ALREADY_MERGED,
    VERDICT_BRANCH_GONE_UNMERGED_HEAD,
    VERDICT_WORKTREE_HUSK,
    resolve_merge_witness,
)


def _git(*args, cwd):
    p = subprocess.run(["git"] + list(args), cwd=str(cwd),
                       capture_output=True, text=True,
                       encoding="utf-8", errors="replace")
    assert p.returncode == 0, p.stderr
    return p.stdout


@pytest.fixture()
def repo(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    _git("init", "-q", "-b", "main", cwd=root)
    _git("config", "user.email", "t@t", cwd=root)
    _git("config", "user.name", "t", cwd=root)
    (root / "f.txt").write_text("x", encoding="utf-8")
    _git("add", ".", cwd=root)
    _git("commit", "-qm", "init", cwd=root)
    return root


@pytest.mark.asyncio
async def test_husk_is_not_treated_as_live_tree(repo):
    """①husk（目录在、无 .git）⇒ worktree_husk，绝不 already_merged。"""
    husk = repo / ".hiveweave" / "worktrees" / "A001"
    husk.mkdir(parents=True)
    (husk / "leftover.txt").write_text("uncommitted", encoding="utf-8")

    w = await resolve_merge_witness(
        str(repo), branch="hw/A001", short_id="A001"
    )
    assert w["verdict"] == VERDICT_WORKTREE_HUSK, w
    assert w["verdict"] != VERDICT_ALREADY_MERGED
    assert w["verified"] is False


@pytest.mark.asyncio
async def test_no_tree_no_merge_history_needs_merge(repo):
    """②无 ref、无树、无 merge 文案 ⇒ needs_merge（不许凭空判已合并）。"""
    w = await resolve_merge_witness(
        str(repo), branch="hw/A999", short_id="A999"
    )
    assert w["verdict"] == "needs_merge", w


@pytest.mark.asyncio
async def test_ranked_tree_with_unmerged_head(repo):
    """③真活树（有 .git）+ HEAD 不是 main 祖先 ⇒ branch_gone_unmerged_head。"""
    wt = repo / ".hiveweave" / "worktrees" / "A001"
    wt.parent.mkdir(parents=True)
    _git("worktree", "add", "-q", "-b", "hw/A001/work", str(wt), cwd=repo)
    (wt / "g.txt").write_text("y", encoding="utf-8")
    _git("add", ".", cwd=wt)
    _git("commit", "-qm", "work", cwd=wt)

    w = await resolve_merge_witness(
        str(repo), branch="hw/A001", short_id="A001"
    )
    assert w["verdict"] == VERDICT_BRANCH_GONE_UNMERGED_HEAD, w
    assert w["head_sha"]
