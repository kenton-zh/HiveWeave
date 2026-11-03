"""P1-1（TEST_DSH_93）：受限 spawn 的三事实位不再恒 NULL.

病灶（实测 0/133）：`acl_sandbox._Spawned` 是 `__slots__` 包装，没有事实槽
⇒ `disk_guard._attach` 的 `setattr` 抛 AttributeError 被吞 ⇒ `finish` 取不到
facts ⇒ 工具回执三键全缺席 ⇒ `run_steps.disk_*` 恒 NULL。

修法（双保险）：
1. `_Spawned.__slots__` 加 `_hiveweave_disk_facts`；
2. `finish` 在属性取不到时退回 `_sessions` 里的同一份 facts。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from hiveweave.services import disk_guard as dg
from hiveweave.services.acl_sandbox.spawn import _Spawned


class _Handle:
    pass


def _spawned() -> _Spawned:
    return _Spawned(_Handle(), 4321, _Handle(), _Handle(), _Handle())


def test_spawned_slots_cover_the_facts_attr() -> None:
    """防漂移绊线：槽名必须与 disk_guard 的常量一致。"""
    assert dg._FACTS_ATTR == "_hiveweave_disk_facts"
    assert dg._FACTS_ATTR in _Spawned.__slots__


def test_watch_attaches_and_finish_returns_three_facts(tmp_path: Path) -> None:
    obj = _spawned()
    try:
        facts = dg.watch(
            obj, str(tmp_path), is_alive=lambda: True, pid=obj.pid
        )
        assert dg.facts_of(obj) is facts

        done = dg.finish(obj)
        assert done is not None
        flags = dg.facts_flag(done)
        # 三键正交：written/hit 至少要有值（tree_reaped 只在触顶时才有）
        assert "disk_bytes_written" in flags
        assert "disk_limit_hit" in flags
        assert flags["disk_limit_hit"] is False
    finally:
        dg.finish(obj)


def test_finish_falls_back_to_session_when_attr_missing(tmp_path: Path) -> None:
    """属性挂不上（旧 __slots__ 形态）时会话表兜底，不许返回 None。"""
    obj = _spawned()
    try:
        dg.watch(obj, str(tmp_path), is_alive=lambda: True, pid=obj.pid)
        # 模拟「没有事实槽」：把属性抹掉，只剩 _sessions
        setattr(obj, dg._FACTS_ATTR, None)

        done = dg.finish(obj)
        assert done is not None, "属性丢失时必须退回会话表"
        assert dg.facts_flag(done)
        # 幂等：会话已注销，第二次没有来源
        assert dg.finish(obj) is None
    finally:
        dg.finish(obj)


def test_positive_control_no_session_no_facts(tmp_path: Path) -> None:
    """没挂过监控 ⇒ None（兜底不得凭空造事实）。"""
    obj = _spawned()
    assert dg.finish(obj) is None
