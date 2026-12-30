"""CI 平台/Windows/运行时静态与契约守卫。

覆盖历史上反复出现或高代价的平台类故障：
1. Windows 默认 GBK 编码崩溃：``src/hiveweave/`` 内所有文本模式 ``open()`` /
   ``Path.read_text()`` / ``Path.write_text()`` 必须显式传 ``encoding=``。
2. asyncio 子进程 ``StreamReader.readline()`` 64KiB ``LimitOverrunError``（``44db297``）：
   任何调用 ``proc.stdout.readline()`` / ``proc.stderr.readline()`` 的模块必须在
   spawn 时显式传 ``limit=``。
3. Git ACL 锁死对称性（``74f800e`` / ``9f33620``）：``services/git_worktree/`` 与
   ``api/projects.py`` 中调用 ``shutil.rmtree`` 时必须成对接入 ``unlock_git_lockdown``。
4. Windows ``.bat`` / ``.cmd`` 脚本规范（``4c8de9f``）：强制 CRLF 换行 + 禁止 ``REM`` 行
   出现未转义 ``%~``（cmd 预处理会在 REM 中展开损坏参数解析）。
5. 启动非阻塞（``d189e54``）：``main.py::lifespan`` 禁止在 ``yield`` 前直接 ``await``
   全量 ``_recover_worktrees``（必须后台任务化）。
6. 子进程环境变量白名单（防密钥透传）：``util/safe_env.py`` 剥离 ``*API_KEY*`` /
   ``*SECRET*`` 等敏感父进程变量。
7. Windows WSL ``System32\\bash.exe`` 排除（``baf8b29``）：``tools/bash.py`` 解析
   Git Bash 时排除系统 WSL stub。
"""

from __future__ import annotations

import ast
import inspect
import os
import re
from pathlib import Path
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[3]
SRC_DIR = REPO_ROOT / "apps" / "hiveweave-py" / "src" / "hiveweave"

_UNESCAPED_TILDE_IN_REM_RE = re.compile(r"(?<!%)%~")


def _scan_missing_encoding(source: str, rel_path: str) -> list[str]:
    """AST-check text-mode open(), .read_text(), and .write_text() for encoding=."""
    tree = ast.parse(source, filename=rel_path)
    violations: list[str] = []

    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        kw_names = {kw.arg for kw in node.keywords if kw.arg is not None}

        # Case 1: builtin open(...)
        if isinstance(node.func, ast.Name) and node.func.id == "open":
            # Check mode (arg[1] or mode= kwarg)
            mode_val: str | None = None
            if len(node.args) >= 2 and isinstance(node.args[1], ast.Constant) and isinstance(node.args[1].value, str):
                mode_val = node.args[1].value
            for kw in node.keywords:
                if kw.arg == "mode" and isinstance(kw.value, ast.Constant) and isinstance(kw.value.value, str):
                    mode_val = kw.value.value
            if mode_val is not None and "b" in mode_val:
                continue  # binary mode must not pass encoding
            # Dynamic mode variable could be binary — skip only if mode is non-constant
            has_dynamic_mode = (
                (len(node.args) >= 2 and not isinstance(node.args[1], ast.Constant))
                or any(kw.arg == "mode" and not isinstance(kw.value, ast.Constant) for kw in node.keywords)
            )
            if has_dynamic_mode:
                continue
            if "encoding" not in kw_names:
                violations.append(f"{rel_path}:{node.lineno}: open() without encoding=")

        # Case 2: Path.read_text() / Path.write_text() / Path.open()
        elif isinstance(node.func, ast.Attribute) and node.func.attr in ("read_text", "write_text"):
            if "encoding" not in kw_names:
                violations.append(
                    f"{rel_path}:{node.lineno}: .{node.func.attr}() without encoding="
                )

    return violations


def _scan_subprocess_readline_without_limit(source: str, rel_path: str) -> list[str]:
    """AST-check modules calling `proc.stdout.readline()` pass explicit `limit=` to spawn."""
    tree = ast.parse(source, filename=rel_path)
    has_proc_readline = False
    readline_lines: list[int] = []
    has_limit_kw = False

    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        if (
            isinstance(node.func, ast.Attribute)
            and node.func.attr == "readline"
            and isinstance(node.func.value, ast.Attribute)
            and node.func.value.attr in ("stdout", "stderr")
        ):
            has_proc_readline = True
            readline_lines.append(node.lineno)
        if isinstance(node.func, (ast.Name, ast.Attribute)):
            fn_name = node.func.id if isinstance(node.func, ast.Name) else node.func.attr
            if fn_name in ("hidden_exec", "hidden_shell", "create_subprocess_exec", "create_subprocess_shell"):
                if any(kw.arg == "limit" for kw in node.keywords):
                    has_limit_kw = True

    if has_proc_readline and not has_limit_kw:
        return [
            f"{rel_path}:{ln}: subprocess stdout/stderr.readline() without explicit limit= on spawn"
            for ln in readline_lines
        ]
    return []


def _scan_bat_content(raw_bytes: bytes, rel_path: str) -> list[str]:
    issues: list[str] = []
    # Check for bare LF (without preceding CR)
    if b"\n" in raw_bytes.replace(b"\r\n", b""):
        issues.append(f"{rel_path}: contains non-CRLF (LF-only) line endings")
    text = raw_bytes.decode("utf-8", errors="replace")
    for lineno, line in enumerate(text.splitlines(), 1):
        stripped = line.lstrip()
        if re.match(r"^REM(?:\s|$)", stripped, re.IGNORECASE):
            if _UNESCAPED_TILDE_IN_REM_RE.search(stripped):
                issues.append(
                    f"{rel_path}:{lineno}: unescaped '%~' inside REM comment (escape as '%%~')"
                )
    return issues


def test_all_text_file_io_specifies_encoding() -> None:
    """Zero-tolerance: every text-mode open/read_text/write_text in src/ passes encoding=."""
    violations: list[str] = []
    for py in sorted(SRC_DIR.rglob("*.py")):
        rel = py.relative_to(SRC_DIR).as_posix()
        violations.extend(_scan_missing_encoding(py.read_text(encoding="utf-8"), rel))
    assert not violations, (
        "文本 I/O 缺少显式 encoding=（Windows 默认 GBK 会炸 UTF-8 文件）：\n"
        + "\n".join(violations)
    )

    # Positive & negative controls
    assert _scan_missing_encoding('open("a.txt", "r")\n', "neg.py")
    assert _scan_missing_encoding('p.read_text()\n', "neg.py")
    assert _scan_missing_encoding('p.write_text("hi")\n', "neg.py")
    assert _scan_missing_encoding('open("a.bin", "rb")\n', "pos.py") == []
    assert _scan_missing_encoding('open("a.txt", "r", encoding="utf-8")\n', "pos.py") == []
    assert _scan_missing_encoding('p.read_text(encoding="utf-8")\n', "pos.py") == []


def test_subprocess_readline_specifies_large_stream_limit() -> None:
    """44db297: any module reading subprocess stdout/stderr via .readline() must pass limit=."""
    violations: list[str] = []
    for py in sorted(SRC_DIR.rglob("*.py")):
        rel = py.relative_to(SRC_DIR).as_posix()
        violations.extend(
            _scan_subprocess_readline_without_limit(py.read_text(encoding="utf-8"), rel)
        )
    assert not violations, "\n".join(violations)

    # Negative control
    bad = """
async def f():
    proc = await hidden_exec("rg", "foo", stdout=PIPE)
    line = await proc.stdout.readline()
"""
    assert _scan_subprocess_readline_without_limit(bad, "bad.py")


def test_git_rmtree_callsites_pair_with_unlock_git_lockdown() -> None:
    """74f800e/9f33620: git_worktree & api/projects rmtree paths must integrate unlock_git_lockdown."""
    # Modules that delete project/worktree dirs containing locked .git/config files
    targets = [
        SRC_DIR / "api" / "projects.py",
        SRC_DIR / "services" / "git_worktree" / "paths.py",
        SRC_DIR / "services" / "git_worktree" / "service_lifecycle.py",
    ]
    missing: list[str] = []
    for path in targets:
        text = path.read_text(encoding="utf-8")
        if "rmtree(" in text and "unlock_git_lockdown" not in text:
            missing.append(path.relative_to(SRC_DIR).as_posix())
    assert not missing, (
        "以下删除项目/worktree 目录的模块调用了 rmtree 但未对接 unlock_git_lockdown：\n"
        + "\n".join(missing)
    )


def test_windows_bat_scripts_crlf_and_escaped_percent_in_rem() -> None:
    """4c8de9f: repo .bat/.cmd scripts must pin eol=crlf in .gitattributes, use CRLF, and escape `%~` in REM."""
    gitattributes = REPO_ROOT / ".gitattributes"
    assert gitattributes.is_file(), ".gitattributes must exist to enforce CRLF for .bat/.cmd"
    ga_text = gitattributes.read_text(encoding="utf-8")
    assert "*.bat text eol=crlf" in ga_text, ".gitattributes must pin '*.bat text eol=crlf'"
    assert "*.cmd text eol=crlf" in ga_text, ".gitattributes must pin '*.cmd text eol=crlf'"

    bat_files = list(REPO_ROOT.glob("*.bat")) + list(REPO_ROOT.glob("*.cmd"))
    scripts_dir = REPO_ROOT / "scripts"
    if scripts_dir.is_dir():
        bat_files.extend(scripts_dir.glob("*.bat"))
        bat_files.extend(scripts_dir.glob("*.cmd"))

    issues: list[str] = []
    for bf in sorted(set(bat_files)):
        rel = bf.relative_to(REPO_ROOT).as_posix()
        issues.extend(_scan_bat_content(bf.read_bytes(), rel))

    assert not issues, "\n".join(issues)

    # Negative controls
    assert _scan_bat_content(b"@echo off\necho hi\n", "lf.bat")
    assert _scan_bat_content(b"@echo off\r\nREM path is %~dp0\r\n", "rem.bat")
    # Positive control
    assert _scan_bat_content(b"@echo off\r\nREM path is %%~dp0\r\n", "ok.bat") == []


def test_startup_lifespan_does_not_await_bulk_worktree_recovery_before_yield() -> None:
    """d189e54: main.py::lifespan must schedule _recover_worktrees in background, never await before yield."""
    main_py = SRC_DIR / "main.py"
    tree = ast.parse(main_py.read_text(encoding="utf-8"), filename="main.py")

    lifespan_fn: ast.AsyncFunctionDef | None = None
    for node in tree.body:
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "lifespan":
            lifespan_fn = node
            break
    assert lifespan_fn is not None, "main.py::lifespan not found"

    # Inspect statements in lifespan top-level body before `yield`
    direct_awaits: list[int] = []
    scheduled_bg = False
    for stmt in lifespan_fn.body:
        if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Yield):
            break
        for sub in ast.walk(stmt):
            if (
                isinstance(sub, ast.Await)
                and isinstance(sub.value, ast.Call)
                and isinstance(sub.value.func, ast.Name)
                and sub.value.func.id == "_recover_worktrees"
            ):
                direct_awaits.append(sub.lineno)
            if (
                isinstance(sub, ast.Call)
                and isinstance(sub.func, (ast.Name, ast.Attribute))
                and (
                    (isinstance(sub.func, ast.Name) and sub.func.id in ("create_task", "spawn_background_task"))
                    or (isinstance(sub.func, ast.Attribute) and sub.func.attr in ("create_task", "spawn_background_task"))
                )
            ):
                if any(
                    isinstance(a, ast.Call)
                    and isinstance(a.func, ast.Name)
                    and a.func.id == "_recover_worktrees"
                    for a in sub.args
                ):
                    scheduled_bg = True

    assert not direct_awaits, (
        f"main.py::lifespan directly awaits _recover_worktrees at lines {direct_awaits} "
        "(blocks server boot for minutes!)"
    )
    assert scheduled_bg, "Expected lifespan to schedule _recover_worktrees as a background task"


def test_child_env_whitelist_strips_secrets() -> None:
    """Subprocess env builders must strip parent API keys and secret vars."""
    from hiveweave.util.safe_env import build_child_env, filtered_environ

    injected = {
        "HIVEWEAVE_OPENCODE_API_KEY": "sk-secret-opencode",
        "OPENAI_API_KEY": "sk-secret-openai",
        "ANTHROPIC_API_KEY": "sk-ant-secret",
        "STEP_API_KEY": "step-secret",
        "AWS_SECRET_ACCESS_KEY": "aws-secret",
        "MY_CUSTOM_TOKEN": "tok-secret",
    }
    with patch.dict(os.environ, injected, clear=False):
        env1 = filtered_environ()
        env2 = build_child_env("/tmp/ws", bash_markers=True)
        for secret_key in injected:
            assert secret_key not in env1, f"filtered_environ leaked {secret_key}"
            assert secret_key not in env2, f"build_child_env leaked {secret_key}"


def test_wsl_system32_bash_excluded() -> None:
    """baf8b29: _find_bash_exe must explicitly skip Windows System32 WSL bash.exe stub."""
    from hiveweave.tools.bash import _find_bash_exe

    src = inspect.getsource(_find_bash_exe).lower()
    assert "system32" in src, "_find_bash_exe must exclude Windows System32 WSL bash.exe"


def _scan_git_rm_cached_missing_ignore_unmatch(source: str, rel_path: str) -> list[str]:
    """6277573: Any `["rm", "--cached", ...]` git arg list must pass `--ignore-unmatch`."""
    tree = ast.parse(source, filename=rel_path)
    violations: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.List, ast.Tuple)):
            str_items = [
                el.value
                for el in node.elts
                if isinstance(el, ast.Constant) and isinstance(el.value, str)
            ]
            if "rm" in str_items and "--cached" in str_items:
                if "--ignore-unmatch" not in str_items:
                    violations.append(
                        f"{rel_path}:{node.lineno}: git rm --cached missing --ignore-unmatch"
                    )
    return violations


def test_git_rm_cached_uses_ignore_unmatch() -> None:
    """6277573: git rm --cached in git_worktree must pass --ignore-unmatch (avoid rc=128 abort)."""
    violations: list[str] = []
    for py in sorted((SRC_DIR / "services" / "git_worktree").rglob("*.py")):
        rel = py.relative_to(SRC_DIR).as_posix()
        violations.extend(
            _scan_git_rm_cached_missing_ignore_unmatch(
                py.read_text(encoding="utf-8"), rel
            )
        )
    assert not violations, "\n".join(violations)
    # Positive & negative controls
    assert _scan_git_rm_cached_missing_ignore_unmatch(
        'cmd = ["rm", "--cached", "--quiet", "--"]\n', "neg.py"
    )
    assert (
        _scan_git_rm_cached_missing_ignore_unmatch(
            'cmd = ["rm", "--cached", "-f", "--ignore-unmatch", "--quiet", "--"]\n',
            "pos.py",
        )
        == []
    )


def test_workspace_path_expands_env_vars() -> None:
    """def9304: api/projects.py must expand Windows %ENV% vars before resolving paths."""
    src = (SRC_DIR / "api" / "projects.py").read_text(encoding="utf-8")
    assert "expandvars" in src, (
        "api/projects.py must call os.path.expandvars() to prevent literal %SystemDrive% dirs"
    )
