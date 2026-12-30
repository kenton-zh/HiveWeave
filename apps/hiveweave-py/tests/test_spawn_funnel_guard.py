"""防退化守卫（AST 升级版）：spawn 只能走 util/win_subprocess.py 唯一漏斗。

对齐上游 opencode 的纪律（util/process.ts 是唯一 spawn 入口）：业务代码
禁止 ``import subprocess`` / ``from subprocess import ...`` /
``importlib.import_module("subprocess")`` / ``__import__("subprocess")``，
禁止直接调 ``subprocess.*`` / ``Popen(...)`` / ``asyncio.create_subprocess_*`` /
``os.system`` / ``os.popen`` / ``os.spawn*`` / ``os.posix_spawn*`` /
``*.subprocess_exec`` / ``*.subprocess_shell``。

本守卫采用 Python AST 静态分析（替代早期逐行文本 token 扫描），并附正/负
样本单测，防止守卫本身退化成空跑。

**⚠ 本网不覆盖什么（引用本守卫前必读）**

1. **``CreateProcessAsUserW`` 语法上不属于 subprocess/os.spawn** ⇒ 扫不到是
   **设计结果、不是漏网**：agent 的 bash/pwsh 命令在沙箱开启时走
   ``acl_sandbox`` 的 ``ConfinedRunner``（``CreateProcessAsUserW``），完全
   绕过 subprocess 漏斗。补偿守卫见 ``tests/test_git_spawn_hardening_guard.py``
   与 ``tests/test_git_callsites_anchored.py``。
2. **动态构造字符串反射**（如 ``importlib.import_module("sub" + "process")``）
   无法被轻量 AST 穷尽拦截。
3. **只扫 ``src/hiveweave``**：apps/desktop、scripts/、tests/ 不在扫描面。
"""

from __future__ import annotations

import ast
from pathlib import Path

SRC_DIR = Path(__file__).resolve().parents[1] / "src" / "hiveweave"

WHITELIST_FILES = frozenset({"util/win_subprocess.py"})

_SUBPROCESS_ATTRS = frozenset({
    "Popen",
    "run",
    "check_output",
    "check_call",
    "call",
    "getoutput",
    "getstatusoutput",
})

_ASYNCIO_SPAWN_ATTRS = frozenset({
    "create_subprocess_exec",
    "create_subprocess_shell",
    "subprocess_exec",
    "subprocess_shell",
})

_OS_SPAWN_PREFIXES = ("spawn", "posix_spawn")
_OS_SPAWN_EXACT = frozenset({"system", "popen"})


def _dotted_name(node: ast.AST) -> str:
    """Best-effort dotted attribute path (e.g. 'asyncio.subprocess.create_subprocess_exec')."""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        parent = _dotted_name(node.value)
        return f"{parent}.{node.attr}" if parent else node.attr
    return ""


def _const_str(node: ast.AST) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def scan_source_for_raw_spawns(source: str, rel_path: str = "<string>") -> list[str]:
    """AST-scan Python *source* for direct subprocess/os.spawn usage."""
    tree = ast.parse(source, filename=rel_path)
    violations: list[str] = []

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "subprocess" or alias.name.startswith("subprocess."):
                    violations.append(f"{rel_path}:{node.lineno}: import {alias.name}")
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            if mod == "subprocess" or mod.startswith("subprocess."):
                violations.append(f"{rel_path}:{node.lineno}: from {mod} import ...")
        elif isinstance(node, ast.Call):
            dotted = _dotted_name(node.func)
            attr = node.func.attr if isinstance(node.func, ast.Attribute) else ""
            bare = node.func.id if isinstance(node.func, ast.Name) else ""

            # Dynamic import of subprocess
            if (
                dotted in ("importlib.import_module", "__import__", "builtins.__import__")
                or bare in ("import_module", "__import__")
            ):
                if node.args:
                    target = _const_str(node.args[0])
                    if target == "subprocess" or (target and target.startswith("subprocess.")):
                        violations.append(
                            f"{rel_path}:{node.lineno}: dynamic import({target!r})"
                        )

            # Bare Popen(...)
            if bare == "Popen":
                violations.append(f"{rel_path}:{node.lineno}: bare Popen(...)")

            # subprocess.* calls (even if accessed without direct import)
            if dotted.startswith("subprocess.") and attr in _SUBPROCESS_ATTRS:
                violations.append(f"{rel_path}:{node.lineno}: {dotted}(...)")

            # asyncio / loop subprocess calls
            if attr in _ASYNCIO_SPAWN_ATTRS:
                violations.append(f"{rel_path}:{node.lineno}: {dotted or attr}(...)")

            # os.system / os.popen / os.spawn* / os.posix_spawn*
            if dotted.startswith("os.") and (
                attr in _OS_SPAWN_EXACT or attr.startswith(_OS_SPAWN_PREFIXES)
            ):
                violations.append(f"{rel_path}:{node.lineno}: {dotted}(...)")

            # References to subprocess.* passed as callable arg (e.g. asyncio.to_thread(subprocess.run, ...))
            for arg in node.args:
                arg_dotted = _dotted_name(arg)
                if arg_dotted.startswith("subprocess.") and arg_dotted.split(".")[-1] in _SUBPROCESS_ATTRS:
                    violations.append(
                        f"{rel_path}:{node.lineno}: passed raw {arg_dotted} to {dotted or bare}"
                    )

    return violations


def test_no_raw_spawn_outside_funnel() -> None:
    violations: list[str] = []
    for py in sorted(SRC_DIR.rglob("*.py")):
        rel = py.relative_to(SRC_DIR).as_posix()
        if rel in WHITELIST_FILES:
            continue
        source = py.read_text(encoding="utf-8")
        violations.extend(scan_source_for_raw_spawns(source, rel))
    assert not violations, (
        "spawn 漏斗守卫命中（业务代码禁止直接 spawn / import subprocess，"
        "请改用 hiveweave.util.win_subprocess 的 hidden_run/hidden_popen/"
        "hidden_exec/hidden_shell，常量与类型从同模块再导出取）：\n"
        + "\n".join(violations)
    )


def test_spawn_funnel_guard_positive_and_negative_controls() -> None:
    """正负对照：确保 AST 守卫能抓出绕过写法，且不误报合法漏斗用法。"""
    # Positive control: approved funnel import & call
    clean_code = """
from hiveweave.util.win_subprocess import hidden_run, hidden_exec, PIPE
async def f():
    hidden_run(["git", "status"])
    await hidden_exec("rg", "foo", stdout=PIPE)
"""
    assert scan_source_for_raw_spawns(clean_code, "clean.py") == []

    # Negative controls: direct import, aliased import, dynamic import, os.system, asyncio, to_thread
    bad_samples = [
        "import subprocess as _sp\n",
        "from subprocess import Popen\n",
        'import importlib\nmod = importlib.import_module("subprocess")\n',
        '__import__("subprocess")\n',
        'import os\nos.system("echo hi")\n',
        'import os\nos.popen("dir")\n',
        'import asyncio\nasync def f(): await asyncio.create_subprocess_exec("ls")\n',
        'async def f(loop): await loop.subprocess_exec(object, "ls")\n',
        'async def f(asyncio, subprocess): await asyncio.to_thread(subprocess.run, ["ls"])\n',
    ]
    for sample in bad_samples:
        hits = scan_source_for_raw_spawns(sample, "bad.py")
        assert hits, f"Expected AST spawn guard to catch:\n{sample}"
