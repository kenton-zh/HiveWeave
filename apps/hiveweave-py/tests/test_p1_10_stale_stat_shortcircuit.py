"""P1-10 守卫：stat 变了 ≠ 内容变了。

旧实现 `(mtime,size)` 一变就判 `FS_NOT_OBSERVED`，从不比已存的摘要 ⇒
「整文件重写、内容一字未改」被当成陈旧（实测 5/5 全败形态）。
判据：**内容相同 ⇒ 放行**；真改内容 ⇒ 仍必须转红（不得为了少报错而放水）。
"""

from __future__ import annotations

import os

import pytest

from hiveweave.tools.file import (
    check_file_version,
    clear_file_versions_for_tests,
    record_file_version,
)


@pytest.fixture(autouse=True)
def _clean():
    clear_file_versions_for_tests()
    yield
    clear_file_versions_for_tests()


def _bump_mtime(path, delta_ns=10_000_000):
    st = os.stat(path)
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + delta_ns))


def test_same_content_rewrite_is_not_stale(tmp_path):
    """①内容不变、只重写（mtime 变）⇒ 放行，且缓存 stat 被刷新。"""
    p = tmp_path / "a.txt"
    p.write_text("hello", encoding="utf-8")
    record_file_version(p)
    p.write_text("hello", encoding="utf-8")   # 整文件重写，内容相同
    _bump_mtime(p)
    assert check_file_version(p) is None
    # 第二次仍应放行（说明 stat 已刷新，不是每次都靠 hash）
    assert check_file_version(p) is None


def test_real_change_still_stale(tmp_path):
    """②真改内容 ⇒ 必须仍报陈旧（守卫不能放水）。"""
    p = tmp_path / "b.txt"
    p.write_text("hello", encoding="utf-8")
    record_file_version(p)
    p.write_text("hello world", encoding="utf-8")
    _bump_mtime(p)
    assert check_file_version(p) == "FS_NOT_OBSERVED"


def test_same_length_change_still_stale(tmp_path):
    """③同长度改内容（stat 三元组最容易漏的形态）⇒ 仍陈旧。"""
    p = tmp_path / "c.txt"
    p.write_text("abc", encoding="utf-8")
    record_file_version(p)
    p.write_text("xyz", encoding="utf-8")
    assert check_file_version(p) == "FS_NOT_OBSERVED"


# ── P1-10 的第二半：回执要说「谁改的」 ──────────────────

def test_stale_receipt_names_the_writer(tmp_path):
    """①`with_writer=True` ⇒ 回执里出现写者名（模型据此判断要不要整份重读）。"""
    p = tmp_path / "w.txt"
    p.write_text("v1", encoding="utf-8")
    record_file_version(p, "write_file")
    p.write_text("v2", encoding="utf-8")
    _bump_mtime(p)
    msg = check_file_version(p, with_writer=True)
    assert msg and msg.startswith("FS_NOT_OBSERVED")
    assert "write_file" in msg


def test_stale_receipt_unknown_writer_is_honest(tmp_path):
    """②没记写者 ⇒ 说「未记录」，不要编一个名字。"""
    p = tmp_path / "u.txt"
    p.write_text("v1", encoding="utf-8")
    record_file_version(p)          # 默认 unknown
    p.write_text("v2", encoding="utf-8")
    _bump_mtime(p)
    msg = check_file_version(p, with_writer=True)
    assert "未记录" in msg


def test_default_receipt_stays_bare_token(tmp_path):
    """③默认调用方拿到的仍是**裸 token**（既有调用点/断言零影响）。"""
    p = tmp_path / "t.txt"
    p.write_text("v1", encoding="utf-8")
    record_file_version(p, "write_file")
    p.write_text("v2", encoding="utf-8")
    _bump_mtime(p)
    assert check_file_version(p) == "FS_NOT_OBSERVED"
