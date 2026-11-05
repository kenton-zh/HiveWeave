"""P1-12 守卫：解雇时回收私有 sandbox-temp，且**删后复核**。"""

from __future__ import annotations

import pytest

from hiveweave.services.acl_sandbox.policy import SANDBOX_TEMP_REL
from hiveweave.services.acl_sandbox.service import reap_sandbox_temp


@pytest.mark.asyncio
async def test_reap_removes_agent_temp_tree(tmp_path):
    """①目录连同内部文件一起删掉。"""
    root = tmp_path
    d = root / SANDBOX_TEMP_REL / "A001"
    (d / "cache").mkdir(parents=True)
    (d / "cache" / "x.bin").write_bytes(b"x")
    assert await reap_sandbox_temp(str(root), "A001") is True
    assert not d.exists()


@pytest.mark.asyncio
async def test_reap_missing_dir_is_ok(tmp_path):
    """②本来就没有 ⇒ 幂等成功（不能报错，否则解雇流程会看到假失败）。"""
    assert await reap_sandbox_temp(str(tmp_path), "A999") is True


@pytest.mark.asyncio
async def test_reap_only_touches_target_agent(tmp_path):
    """③不得误删邻居的目录。"""
    root = tmp_path
    keep = root / SANDBOX_TEMP_REL / "A002"
    keep.mkdir(parents=True)
    (keep / "keep.txt").write_text("keep", encoding="utf-8")
    (root / SANDBOX_TEMP_REL / "A001").mkdir(parents=True)
    await reap_sandbox_temp(str(root), "A001")
    assert keep.exists() and (keep / "keep.txt").exists()


@pytest.mark.asyncio
async def test_sweep_removes_only_orphans(tmp_path):
    """④启动清扫：只删没有对应 agent 的目录，全表 id（含停用）都算活。"""
    from hiveweave.services.acl_sandbox.service import sweep_sandbox_temp_orphans

    base = tmp_path / SANDBOX_TEMP_REL
    for name in ("A001", "A002", "A003"):
        d = base / name
        (d / "cache").mkdir(parents=True)
        (d / "cache" / "x.bin").write_bytes(b"x")

    # A001=active，A002=停用但仍在 agents 表；A003 无主
    removed = await sweep_sandbox_temp_orphans(str(tmp_path), {"A001", "A002"})
    assert removed == 1
    assert (base / "A001").exists()
    assert (base / "A002").exists(), "停用 agent 的目录不能删（可能含未提交产物）"
    assert not (base / "A003").exists()


@pytest.mark.asyncio
async def test_sweep_is_noop_without_dir(tmp_path):
    """⑤没有 sandbox-temp 目录 ⇒ 0，且不抛。"""
    from hiveweave.services.acl_sandbox.service import sweep_sandbox_temp_orphans

    assert await sweep_sandbox_temp_orphans(str(tmp_path), set()) == 0
