"""Batch 4 regressions: P2-8 bad_args/maxdepth, P2-9 spawn EPERM & Win32 error 5, P2-10 branch preservation, P2-11 host_env."""
from __future__ import annotations

import subprocess
from unittest.mock import AsyncMock, MagicMock, patch

import pytest


# ── P2-8: ListFilesParams maxdepth clamp + NotFound fact=bad_args ────


@pytest.mark.asyncio
async def test_list_files_maxdepth_clamps_to_3_and_sets_bad_args_on_miss(tmp_path):
    from hiveweave.tools.file import ListFilesParams, list_files_tool, read_file_tool
    from hiveweave.tools.fact_positions import finalize_tool_result

    p = ListFilesParams(recursive=True, maxdepth=9)
    assert p.maxdepth == 9

    captured: dict = {}

    async def _fake_list_files(**kwargs):
        captured.update(kwargs)
        return {"success": True, "output": "ok"}

    with patch("hiveweave.tools.file.list_files", side_effect=_fake_list_files):
        res = await list_files_tool(p, "a1", str(tmp_path))
    assert res.success is True
    assert captured["maxdepth"] == 3

    miss_file = await read_file_tool(
        __import__("hiveweave.tools.file", fromlist=["ReadFileParams"]).ReadFileParams(
            file_path="nope.txt"
        ),
        "a1",
        str(tmp_path),
    )
    finalized = finalize_tool_result("read_file", miss_file)
    assert finalized["fact"] == "bad_args"
    assert "unclassified_sample" not in finalized


# ── P2-9: spawn EPERM & Git Bash signal pipe Win32 error 5 ───────────


def test_classify_denied_by_detects_spawn_eperm_and_git_bash_signal_pipe():
    from hiveweave.tools.bash import _maybe_append_spawn_eperm_hint
    from hiveweave.tools.fact_positions import classify_denied_by

    assert classify_denied_by("Error: spawn EPERM", 1) == "unknown_acl"
    bash_out = (
        "0 [main] bash (28664) C:\\Program Files\\Git\\bin\\..\\usr\\bin\\bash.exe: "
        "*** fatal error - couldn't create signal pipe, Win32 error 5"
    )
    assert classify_denied_by("", 1, stdout=bash_out) == "unknown_acl"
    assert classify_denied_by("", 0, stdout=bash_out) is None

    hinted = _maybe_append_spawn_eperm_hint("pytest", bash_out)
    assert "Git Bash (bash.exe)" in hinted
    assert _maybe_append_spawn_eperm_hint("pytest", hinted) == hinted


# ── P2-10: Active work branch & dirty/unmerged tree preserved ─────────


@pytest.mark.asyncio
async def test_release_task_branch_preserves_unmerged_or_dirty_worktree(tmp_path):
    from hiveweave.services.git_worktree import GitWorktreeService

    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "t@e.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "T"], cwd=repo, check=True)
    (repo / "README.md").write_text("hi\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)

    gwt = GitWorktreeService()
    created = await gwt.create(str(repo), "A750", "work", task_id="11112222-3333")
    wt = tmp_path / "repo" / ".hiveweave" / "worktrees" / "A750"
    (wt / "unmerged.txt").write_text("wip\n", encoding="utf-8")
    subprocess.run(["git", "add", "unmerged.txt"], cwd=wt, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "wip"], cwd=wt, check=True)

    with patch(
        "hiveweave.services.git_worktree.reconcile._assignee_has_open_tasks",
        new=AsyncMock(return_value=False),
    ):
        rel = await gwt.release_task_branch(str(repo), "A750", branch=created["branch"])

    assert rel["released"] is False
    assert rel["preserved_branch"]["reason"] == "worktree_unmerged_or_dirty"
    # Branch still exists and worktree was NOT detached
    br = subprocess.run(
        ["git", "rev-parse", "--abbrev-ref", "HEAD"],
        cwd=wt,
        capture_output=True,
        text=True,
        check=True,
    )
    assert br.stdout.strip() == created["branch"]


# ── P2-11: host_env toolchain sandbox advisory ────────────────────────


def test_probe_toolchain_sandbox_env_advisory():
    from hiveweave.services.host_env.probes.toolchain import probe_toolchain_sandbox_env
    from hiveweave.services.host_env.types import CapabilityLevel

    res = probe_toolchain_sandbox_env()
    assert res.level == CapabilityLevel.FULL
    assert "[Host Env Advisory]" in res.detail
