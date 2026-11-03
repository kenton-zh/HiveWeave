"""L2 项目规范：schema 校验 + 三层指纹 + P1 安全校验（产物不得命中跟踪文件）.

本文件只测纯函数/只读加载，不接线、不改行为。

安全口径（复审 2026-11-03 收紧）：
- 目录名不带尾斜杠（``src``）与带斜杠（``src/``）都必须命中子树；
- 匹配两侧折叠大小写（Windows 文件系统不敏感，执行侧 ``SRC/`` 照样命中）；
- ``./``、``.`` 一律非法（否则归一化成空串 ⇒ 匹配不到任何东西 ⇒ 假通过）；
- 非空 profile 必须显式 ``schema_version``；``null`` 字段按类型错处理；
- 拼写相近的未知键（``artifact``）是 error，不是警告。
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from hiveweave.services import project_profile as pp


def _p(**kw) -> dict:
    """带 schema_version 的 profile payload（非空必须显式声明）。"""
    base = {"schema_version": 1}
    base.update(kw)
    return base


# ── 基础 ────────────────────────────────────────────────────


def test_default_profile_when_missing(tmp_path: Path) -> None:
    result = pp.load_profile(str(tmp_path))
    assert result.ok is True
    assert result.profile["type"] == "custom"
    assert result.profile["artifacts"] == []
    # 空 profile 合并后与 baseline 完全一致
    assert result.env_hash == result.baseline_hash == pp.BASELINE_HASH
    assert result.layers["kernel_version"] == pp.KERNEL_VERSION


def test_valid_godot_template() -> None:
    raw = pp.PROFILE_TEMPLATES["godot"]
    result = pp.validate_profile(raw, tracked_paths=["src/main.gd", "README.md"])
    assert result.ok is True, [e.message for e in result.errors]
    assert result.profile["type"] == "godot"
    assert result.profile["binary_merge_reject"] == [
        ".png", ".jpg", ".ogg", ".glb"
    ]
    assert result.profile["hooks"]["prewarm"] == ["godot.import"]
    assert result.env_hash != result.baseline_hash


def test_template_is_deepcopied() -> None:
    """模板与默认值不得共享可变对象（否则一次 append 污染全局基线）。"""
    import copy

    tpl = copy.deepcopy(pp.PROFILE_TEMPLATES["custom"])
    tpl["artifacts"].append("poison/")
    assert "poison/" not in pp.DEFAULT_PROFILE["artifacts"]
    assert "poison/" not in pp.PROFILE_TEMPLATES["custom"]["artifacts"]


# ── P1：产物不得命中跟踪文件 ───────────────────────────────


def test_artifact_matching_tracked_file_is_error() -> None:
    """CEO 若把 src/ 声明成产物，等于让源码不进 checkpoint/merge。"""
    result = pp.validate_profile(
        _p(artifacts=["src/"]),
        tracked_paths=["src/main.py", "README.md"],
    )
    assert result.ok is False
    codes = {e.code for e in result.errors}
    assert "artifact_tracked" in codes
    assert "src/main.py" in " ".join(e.message for e in result.errors)


def test_dir_without_trailing_slash_still_caught() -> None:
    """``src``（无尾斜杠）也必须命中 ``src/...``（复审①）。"""
    result = pp.validate_profile(
        _p(artifacts=["src"]),
        tracked_paths=["src/main.py"],
    )
    assert result.ok is False
    assert {e.code for e in result.errors} == {"artifact_tracked"}


def test_case_insensitive_artifact_check() -> None:
    """``SRC/**`` 在 Windows 上照样命中 ``src/``，校验必须同样宽（复审③）。"""
    result = pp.validate_profile(
        _p(artifacts=["SRC/**"]),
        tracked_paths=["src/main.py"],
    )
    assert result.ok is False
    assert {e.code for e in result.errors} == {"artifact_tracked"}


def test_artifact_not_matching_tracked_is_ok() -> None:
    result = pp.validate_profile(
        _p(artifacts=[".godot/", "build/"]),
        tracked_paths=["src/main.gd", "build.sh"],  # build.sh 不等于 build/
    )
    assert result.ok is True
    assert result.artifacts_verified is True


def test_artifacts_without_tracked_list_fails_closed() -> None:
    result = pp.validate_profile(_p(artifacts=[".godot/"]), tracked_paths=None)
    assert result.ok is False
    assert {e.code for e in result.errors} == {"tracked_unavailable"}


def test_empty_artifacts_do_not_need_tracked_list() -> None:
    result = pp.validate_profile({}, tracked_paths=None)
    assert result.ok is True
    assert result.artifacts_verified is False


# ── 路径 / 命令 / 扩展名 / 类型 ────────────────────────────


@pytest.mark.parametrize("bad", ["../outside", "/abs/path", "C:/win", "",
                                 ".", "./", "././"])
def test_illegal_paths_rejected(bad: str) -> None:
    result = pp.validate_profile(_p(single_writer=[bad]))
    assert result.ok is False
    assert {e.code for e in result.errors} == {"bad_path"}


def test_unknown_key_warns_and_is_reported() -> None:
    result = pp.validate_profile(_p(type="godot", owner="ceo"))
    assert result.ok is True
    assert any(w.code == "unknown_key" for w in result.warnings)
    assert result.ignored_keys == ["owner"]
    assert "owner" not in result.profile


def test_typo_key_is_error_not_warning() -> None:
    """``artifact`` 少个 s = 产物规则静默失效 ⇒ 必须 error。"""
    result = pp.validate_profile(_p(artifact=["src/"]))
    assert result.ok is False
    assert {e.code for e in result.errors} == {"likely_typo"}


def test_unknown_command_rejected() -> None:
    result = pp.validate_profile(_p(verify=["rm -rf /"]))
    assert result.ok is False
    assert {e.code for e in result.errors} == {"unknown_command"}


def test_command_id_accepted() -> None:
    result = pp.validate_profile(_p(verify=["godot.check"]))
    assert result.ok is True
    assert result.profile["verify"] == ["godot.check"]


def test_binary_extensions_normalized_and_validated() -> None:
    ok = pp.validate_profile(_p(binary_merge_reject=[".PNG", ".uasset"]))
    assert ok.ok is True
    assert ok.profile["binary_merge_reject"] == [".png", ".uasset"]

    for bad in ("png", ".pn/g", ""):
        bad_result = pp.validate_profile(_p(binary_merge_reject=[bad]))
        assert bad_result.ok is False
        assert {e.code for e in bad_result.errors} == {"bad_extension"}


def test_null_fields_are_type_errors() -> None:
    """``null`` 不得静默回落默认值（复审：方向错，等于规则没配却 ok）。"""
    expected = {
        "binary_merge_reject": "not_list",
        "artifacts": "not_list",
        "hooks": "not_object",
    }
    for field_name, code in expected.items():
        result = pp.validate_profile(_p(**{field_name: None}))
        assert result.ok is False
        assert {e.code for e in result.errors} == {code}, field_name


def test_missing_schema_version_on_nonempty_is_error() -> None:
    result = pp.validate_profile({"type": "godot"})
    assert result.ok is False
    assert {e.code for e in result.errors} == {"schema_version"}
    # 空对象仍走基线（安装即用，不需要手写 schema_version）
    assert pp.validate_profile({}).ok is True


@pytest.mark.parametrize("bad", ["游戏", "godot!", "", "x" * 65])
def test_bad_type_rejected(bad: str) -> None:
    result = pp.validate_profile(_p(type=bad))
    assert result.ok is False
    assert {e.code for e in result.errors} == {"type"}


def test_type_is_lowercased() -> None:
    result = pp.validate_profile(_p(type="Godot"))
    assert result.ok is True
    assert result.profile["type"] == "godot"


# ── glob 语义 ───────────────────────────────────────────────


@pytest.mark.parametrize("path,patterns,expected", [
    ("scenes/main.tscn", ["scenes/**"], True),
    ("scenes/ui/main.tscn", ["scenes/**"], True),
    ("scenes/ui/main.tscn", ["scenes/*.tscn"], False),
    ("assets/hero.png", ["*.png"], False),      # * 不跨目录
    ("assets/hero.png", ["assets/**/*.png"], True),
    (".godot/imported/a.ctex", [".godot/"], True),
    ("build.sh", ["build/"], False),
])
def test_glob_semantics(path: str, patterns: list[str], expected: bool) -> None:
    assert pp.path_matches(path, patterns) is expected


def test_dir_prefix_and_casefold_flags() -> None:
    assert pp.path_matches("src/a.py", ["src"]) is False
    assert pp.path_matches("src/a.py", ["src"], dir_prefix=True) is True
    assert pp.path_matches("src/a.py", ["SRC"], dir_prefix=True) is False
    assert pp.path_matches(
        "src/a.py", ["SRC"], dir_prefix=True, ignore_case=True
    ) is True


# ── 三层指纹 ───────────────────────────────────────────────


def test_env_hash_is_stable_and_sensitive() -> None:
    a = pp.validate_profile(_p(type="godot"))
    b = pp.validate_profile(_p(type="godot"))
    c = pp.validate_profile(_p(type="godot", artifacts=[".godot/"]),
                            tracked_paths=[])
    assert a.env_hash == b.env_hash
    assert a.env_hash != c.env_hash
    assert a.baseline_hash == pp.BASELINE_HASH


def test_list_order_does_not_change_hash() -> None:
    a = pp.validate_profile(_p(artifacts=["a/", "b/"]), tracked_paths=[])
    b = pp.validate_profile(_p(artifacts=["b/", "a/"]), tracked_paths=[])
    assert a.env_hash == b.env_hash


# ── 只读加载（真实文件） ───────────────────────────────────


def test_load_profile_from_repo_file(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / ".hiveweave").mkdir(parents=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "config", "user.email", "t@t"], check=True
    )
    subprocess.run(
        ["git", "-C", str(repo), "config", "user.name", "t"], check=True
    )
    (repo / "src").mkdir()
    (repo / "src" / "main.gd").write_text("extends Node\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "commit", "-qm", "init"], check=True
    )

    (repo / pp.PROFILE_RELPATH).write_text(json.dumps({
        "schema_version": 1,
        "type": "godot",
        "artifacts": [".godot/"],
        "single_writer": ["scenes/"],
        "hooks": {"prewarm": ["godot.import"]},
    }), encoding="utf-8")

    result = pp.load_profile(str(repo))
    assert result.ok is True, [e.message for e in result.errors]
    assert result.profile["type"] == "godot"
    assert result.profile["single_writer"] == ["scenes/**"]
    assert result.artifacts_verified is True
    assert result.layers["baseline_hash"]
    assert result.layers["env_hash"]
