"""grep tool — regex search across files in the workspace.

契约 02: 工具执行器 — grep 子模块
- ripgrep 兼容的正则搜索（优先调用 rg，回退到 Python 内置扫描）
- 支持 glob 过滤（include 参数）、上下文行（context）、多行模式（multiline）
- 路径沙箱：search_path 相对 agent workspace 解析，但可读整个项目目录
- 输出按文件分组，前缀 "<file>:<line>: <content>"
"""

from __future__ import annotations

import asyncio
import re
import sys
from pathlib import Path
from typing import Any

import structlog

from hiveweave.tools.security import is_sensitive_path
from hiveweave.util.subprocess_decode import decode_subprocess_output

log = structlog.get_logger(__name__)

# ── Constants ───────────────────────────────────────────────

MAX_RESULTS = 500
"""默认结果上限（R4）。大目录搜索结果封顶，防止海量匹配导致输出过大。"""
MAX_CHARS_PER_LINE = 500
MAX_FILE_SIZE = 1_048_576  # 1MB — skip larger files

# rg 输出管道的 StreamReader 缓冲上限。asyncio 默认 64KiB，>64KiB 单行
# （压缩/混淆产物常态）会让 readline 抛 ValueError。1MiB 足够容纳
# --max-columns 截断后的行；刻意不用 8MiB —— StreamReader 高水位是
# 2×limit，stdout/stderr 双管道最坏 ~32MiB 驻留。
_RG_STREAM_LIMIT = 1 * 1024 * 1024

# Directories to skip during fallback scan
IGNORED_DIRS = frozenset({
    "node_modules", ".git", ".svn", ".hg", "__pycache__",
    "dist", "build", "target", ".next", ".nuxt", ".turbo",
    ".cache", "coverage", ".idea", ".vscode", ".hiveweave",
})

# ripgrep 输出行解析: <file>:<line>:<content>
# 用非贪婪 .+? 配合 \d+ 约束，正确处理 Windows 盘符冒号（C:\...）。
_RG_LINE_RE = re.compile(r"^(.+?):(\d+):(.*)$", re.DOTALL)


def _resolve_safe(workspace_path: str, path: str) -> str | None:
    """Resolve a search path for READ: may land anywhere under the project root."""
    from hiveweave.tools.file import resolve_for_read

    if not path:
        return str(Path(workspace_path).resolve())
    return resolve_for_read(workspace_path, path)


def _format_results(matches: list[dict[str, Any]]) -> str:
    if not matches:
        return "No matches found."
    groups: dict[str, list[dict[str, Any]]] = {}
    for m in matches:
        groups.setdefault(m["file"], []).append(m)
    parts: list[str] = []
    for file, ms in groups.items():
        parts.append(f"\n{file}:")
        for m in ms:
            parts.append(f'  {m["line"]}: {m["content"]}')
    return "\n".join(parts).strip()


async def _try_ripgrep(
    cwd: str, pattern: str, include: str | None,
    limit: int, context: int, multiline: bool,
    include_ignored: bool = False,
) -> list[dict[str, Any]] | None:
    """Try ripgrep; return None if rg is unavailable.

    R4: 流式逐行读取 stdout，达到 limit 上限即终止 rg 进程，
    避免大目录扫描全量输出载入内存。
    """
    args = ["rg", "--line-number", "--no-heading", "--color=never"]
    # 源头限长：>2000 列的匹配行只输出预览（只截显示，不减少匹配数——
    # 匹配发生在完整行上）。防止兆级单行把输出管道撑到 StreamReader 上限；
    # 本侧 content 本来就截到 MAX_CHARS_PER_LINE，行为自洽。
    args.extend(["--max-columns=2000", "--max-columns-preview"])
    if include_ignored:
        # 审查 worktree 等被 gitignore/隐藏规则屏蔽的目录
        args.extend(["--no-ignore-vcs", "--hidden"])
    if multiline:
        args.append("-U")
    if context > 0:
        args.append(f"-C{context}")
    if include:
        args.extend(["--glob", include])
    args.extend(["-e", pattern, cwd])

    try:
        from hiveweave.util.win_subprocess import hidden_exec

        proc = await hidden_exec(
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            limit=_RG_STREAM_LIMIT,
        )
    except FileNotFoundError:
        return None
    except OSError:
        return None

    matches: list[dict[str, Any]] = []
    assert proc.stdout is not None
    try:
        # R4: 逐行流式读取，达到上限即 break（不再 consume 全部输出）
        while len(matches) < limit:
            try:
                raw_line = await asyncio.wait_for(
                    proc.stdout.readline(), timeout=30
                )
            except asyncio.TimeoutError:
                break
            if not raw_line:
                break
            # 共享解码漏斗：strict utf-8 → 系统 ANSI（Windows mbcs）→ replace，
            # 避免本机代码页输出（GBK 文件内容/报错）被硬解成 U+FFFD 垃圾
            line = decode_subprocess_output(raw_line).rstrip("\r\n")
            if not line:
                continue
            # Format: <file>:<line>:<content>
            # 用正则切分而非 find(":") — Windows 绝对路径含盘符冒号（C:\）
            # 会让 find(":") 命中盘符而非分隔符。正则用 \d+ 约束回溯到正确位置。
            m = _RG_LINE_RE.match(line)
            if not m:
                continue
            file, line_num_str, content = m.groups()
            try:
                line_num = int(line_num_str)
            except ValueError:
                continue
            content = content[:MAX_CHARS_PER_LINE]
            # Normalize path separators
            file = file.replace("\\", "/")
            matches.append({"file": file, "line": line_num, "content": content})
    except ValueError:
        # 单行超过 StreamReader limit：readline 超限时先清缓冲再抛
        # ValueError('Separator is not found, and chunk exceed the limit')，
        # 曾穿出整个 rg 路径、把本可工作的 _scan_python 兜底也跳过。
        # 与 rg 不可见（FileNotFoundError/OSError）同构：丢弃本批已读匹配，
        # 降级 Python 扫描（finally 仍保证 return 前杀进程清资源）。
        log.info("grep_rg_line_limit_exceeded", falling_back="python_scan")
        return None
    finally:
        # 达到上限或读取完毕后，若 rg 仍在运行则终止，释放资源
        if proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
        try:
            await proc.wait()
        except Exception:  # noqa: BLE001
            pass

    return matches


def _walk_files(
    root: Path, include: str | None, include_ignored: bool = False
) -> list[Path]:
    """Walk the tree, returning files that match the include glob (if any)."""
    out: list[Path] = []
    if include:
        try:
            glob_re = re.compile(
                "^" + re.escape(include).replace(r"\*", ".*").replace(r"\?", ".") + "$"
            )
        except re.error:
            glob_re = None
    else:
        glob_re = None

    ignored = IGNORED_DIRS - {".hiveweave"} if include_ignored else IGNORED_DIRS
    for path in root.rglob("*"):
        if not path.is_file():
            continue
        # Skip ignored dirs
        if any(part in ignored for part in path.parts):
            continue
        if path.stat().st_size > MAX_FILE_SIZE:
            continue
        if glob_re is not None and not glob_re.search(path.name):
            continue
        out.append(path)
    return out


def _scan_python(
    root: Path, pattern: str, include: str | None,
    head_limit: int, context: int, multiline: bool,
    include_ignored: bool = False,
) -> list[dict[str, Any]]:
    """Fallback grep using Python's re module."""
    try:
        if multiline:
            flags = re.MULTILINE | re.DOTALL
        else:
            flags = re.MULTILINE
        regex = re.compile(pattern, flags)
    except re.error as exc:
        raise ValueError(f"Invalid regex: {exc}") from exc

    matches: list[dict[str, Any]] = []
    files = _walk_files(root, include, include_ignored=include_ignored)
    root_str = str(root)
    for fp in files:
        try:
            text = fp.read_text(encoding="utf-8", errors="replace")
            # Normalize CRLF → LF so grep works on Windows-written files
            text = text.replace("\r\n", "\n").replace("\r", "\n")
        except OSError:
            continue
        if multiline:
            # For multiline mode, scan whole text and report line of first match
            for m in regex.finditer(text):
                if len(matches) >= head_limit:
                    return matches
                line_num = text.count("\n", 0, m.start()) + 1
                content = m.group(0)
                # Truncate long content / newlines
                content = content.replace("\n", "\\n")[:MAX_CHARS_PER_LINE]
                rel = str(fp).replace(root_str + os_sep(), "").replace("\\", "/")
                matches.append({"file": rel, "line": line_num, "content": content})
        else:
            for line_idx, line in enumerate(text.split("\n"), start=1):
                if len(matches) >= head_limit:
                    return matches
                match = regex.search(line)
                if match:
                    content = line[:MAX_CHARS_PER_LINE]
                    rel = str(fp).replace(root_str + os_sep(), "").replace("\\", "/")
                    matches.append({"file": rel, "line": line_idx,
                                    "content": content})
                # context lines not implemented for fallback (ripgrep handles it)
    return matches


def os_sep() -> str:
    """Return OS path separator (helper for testability)."""
    return "\\" if sys.platform.startswith("win") else "/"


def validate_include_shape(include: str) -> str | None:
    """``include`` 形状校验：非法 ⇒ 返回**带替代写法**的错误文案，合法 ⇒ None。

    移植自 DSH ``packages/fs/tool-fs-search/src/grep.ts:67-78 validateInclude``
    （HEAD 477b4f420，行号现测）—— 原话（docstring）：
    ``Reject an include that is not ONE positive glob filter: blank strings,
    negated patterns ('!…'), and comma-separated lists. A comma inside a
    brace group is fine — *.{ts,tsx} is one glob with alternation, not a
    list.`` 三条报错文案逐字照搬（第三条自带处方 ``use {a,b} alternation
    instead``）。拒绝必带处方（批E#3）：不猜改、不静默吞 —— 非法 include
    传给 rg 会被当成字面 glob 静默零命中，agent 只能盲试。
    """
    inc = (include or "").strip()
    if not inc:
        return (
            "include must be a non-empty glob when given "
            "(omit the parameter entirely to search all files)"
        )
    if inc.startswith("!"):
        return (
            'include must be a positive glob filter; negated patterns '
            '("!…") are not supported'
        )
    brace_depth = 0
    for ch in inc:
        if ch == "{":
            brace_depth += 1
        elif ch == "}":
            brace_depth = max(0, brace_depth - 1)
        elif ch == "," and brace_depth == 0:
            return (
                "include must be one glob, not a comma-separated list "
                "(use {a,b} alternation instead)"
            )
    return None


async def execute_grep(
    pattern: str,
    path: str,
    include: str | None,
    workspace_path: str,
    head_limit: int | None = None,
    context: int = 0,
    multiline: bool = False,
    max_results: int = 500,
    include_ignored: bool = False,
    project_root: str | None = None,
    extra_read_dirs: list[str] | None = None,
) -> dict[str, Any]:
    """Search files for a regex pattern. Returns {success, output, error}.

    R4: max_results 控制结果上限（默认 500），达到上限后停止搜索。
    head_limit（若提供）与 max_results 取较小值作为有效上限。

    include_ignored: 跳过 gitignore/hidden/IGNORED_DIRS 过滤——
    coordinator 审查 worktree 代码时需要（.hiveweave/worktrees 默认被
    rg 的 gitignore 规则和内置 IGNORED_DIRS 双重屏蔽，井字棋实测 #4）。
    搜索路径位于 .hiveweave/worktrees 下时自动开启。
    """
    if not pattern:
        return {"success": False, "output": "",
                "error": "Error: pattern is required"}

    # include 形状校验（批E#3，移植 DSH validateInclude）：非法形状显式拒绝
    # 并给替代写法，不传给 rg 静默零命中。
    if include:
        inc_err = validate_include_shape(include)
        if inc_err:
            return {"success": False, "output": "",
                    "error": f"Error: {inc_err}"}

    from hiveweave.tools.file import infer_project_root, resolve_for_read

    root = project_root or infer_project_root(workspace_path)
    if not path:
        search_path = str(Path(workspace_path).resolve())
    else:
        search_path = resolve_for_read(  # type: ignore[assignment]
            workspace_path, path, root, extra_read_dirs
        )
    if search_path is None:
        return {"success": False, "output": "",
                "error": "Error: Sandbox violation - "
                         "path must be within project"}

    # worktrees 内的搜索自动放开 ignore 过滤（审查场景）
    try:
        rel_to_root = Path(search_path).resolve().relative_to(Path(root).resolve())
        if len(rel_to_root.parts) >= 2 and rel_to_root.parts[0] == ".hiveweave" \
           and rel_to_root.parts[1] in ("worktrees", "tool_outputs", "merge-quarantine"):
            include_ignored = True
    except ValueError:
        pass

    # .hiveweave 系统目录保护 — 拒绝显式搜索系统目录（data.db 等不应被 grep）
    from hiveweave.tools.file import _check_hiveweave_dir, HIVEWEAVE_DIR
    if _check_hiveweave_dir(search_path, root) or \
       Path(search_path).name == HIVEWEAVE_DIR:
        return {"success": False, "output": "",
                "error": "Error: `.hiveweave` is the HiveWeave system "
                         "directory. NEVER grep files inside .hiveweave. "
                         "System files are managed by HiveWeave internals."}

    if not Path(search_path).exists():
        return {"success": False, "output": "",
                "error": f"Error: Path not found: {path}"}

    # R4: 有效上限 = min(head_limit, max_results)，未提供 head_limit 时用 max_results
    if head_limit is not None and head_limit > 0:
        limit = min(head_limit, max_results)
    else:
        limit = max_results

    # 1. Try ripgrep first
    rg_matches = await _try_ripgrep(
        search_path, pattern, include, limit, context, multiline,
        include_ignored=include_ignored,
    )
    if rg_matches is not None:
        # 过滤敏感文件路径的匹配（C6）— 不暴露 .env / *.pem / credentials 等内容
        total_before = len(rg_matches)
        rg_matches = [m for m in rg_matches if not is_sensitive_path(m["file"])]
        hidden = total_before - len(rg_matches)
        out = _format_results(rg_matches)
        if hidden > 0:
            out += f"\n\n({hidden} results hidden by security policy — sensitive file patterns)"
        return {"success": True, "output": out, "error": None}

    # 2. Fallback to Python scan
    try:
        matches = _scan_python(
            Path(search_path), pattern, include, limit, context, multiline,
            include_ignored=include_ignored,
        )
    except ValueError as exc:
        return {"success": False, "output": "",
                "error": f"Error: {type(exc).__name__}: {exc}"}
    except Exception as exc:  # noqa: BLE001
        return {"success": False, "output": "",
                "error": f"Error: {type(exc).__name__}: {exc}"}

    # 过滤敏感文件路径的匹配（C6）
    total_before = len(matches)
    matches = [m for m in matches if not is_sensitive_path(m["file"])]
    hidden = total_before - len(matches)
    out = _format_results(matches)
    if hidden > 0:
        out += f"\n\n({hidden} results hidden by security policy — sensitive file patterns)"
    return {"success": True, "output": out, "error": None}


# ── Pydantic models + @tool registration (Phase 2 migration) ──────

from pydantic import BaseModel, Field, ConfigDict

from .base import tool
from .result import ToolResult


class GrepParams(BaseModel):
    """Parameters for grep tool."""
    model_config = ConfigDict(populate_by_name=True)

    pattern: str = Field(
        description=(
            "Regular expression pattern (pure regex, passed to ripgrep "
            "directly — no shell, no quoting: match a literal '(' with "
            "'\\(' )."
        ),
        json_schema_extra={"aliases": ["regex", "query", "search"]},
    )
    path: str = Field(
        default=".",
        description="Directory path to search in (relative to workspace). Default: workspace root.",
        json_schema_extra={"aliases": ["dir", "directory", "search_path"]},
    )
    include: str = Field(
        default="",
        description=(
            "ONE positive glob filter (e.g. '*.py'). Comma lists and "
            "'!' negation are rejected — use {a,b} alternation instead. "
            "Empty means all files."
        ),
        json_schema_extra={"aliases": ["glob", "filter"]},
    )
    exclude: str = Field(
        default="",
        description="Glob pattern to exclude (e.g. '*.test.py'). Empty means no exclusions.",
        json_schema_extra={"aliases": ["ignore", "skip"]},
    )
    context: int = Field(
        default=0,
        ge=0,
        description="Number of context lines to show around each match. Default: 0.",
        json_schema_extra={"aliases": ["context_lines", "before_after"]},
    )
    include_ignored: bool = Field(
        default=False,
        description="Search inside gitignored/hidden dirs too (e.g. "
        ".hiveweave/worktrees when reviewing executor code). Default: false.",
        json_schema_extra={"aliases": ["include_ignored", "no_ignore"]},
    )
    head_limit: int = Field(
        default=500,
        ge=1,
        le=10000,
        description="Maximum number of matching results to return. Default: 500.",
        json_schema_extra={"aliases": ["limit", "max_results"]},
    )
    output_mode: str = Field(
        default="content",
        description="Output mode: 'content' shows matching lines, 'files_with_matches' lists only file names. Default: 'content'.",
        json_schema_extra={"aliases": ["mode", "format"]},
    )
    case_insensitive: bool = Field(
        default=False,
        description="If true, perform case-insensitive matching. Default: false.",
        json_schema_extra={"aliases": ["ignore_case", "i"]},
    )
    multiline: bool = Field(
        default=False,
        description="If true, enable multiline mode where patterns can span multiple lines. Default: false.",
        json_schema_extra={"aliases": ["multi_line"]},
    )


@tool(
    "grep",
    "Search file contents using regex (ripgrep). Returns matching lines with "
    "file/line info. Contract: `pattern` is a PURE regex passed to ripgrep as "
    "a plain argument — there is NO shell layer, so no quoting applies: do "
    "NOT wrap the pattern in quotes, and escape regex metacharacters "
    "yourself (match a literal paren with '\\(', a literal dot with '\\.'). "
    "`include` is ONE positive glob (e.g. '*.py'); '!…' negation and "
    "comma lists are rejected — use brace alternation '{a,b}'.",
    requires_workspace=True,
    security_level="standard",
)
async def grep_tool(params: GrepParams, agent_id: str, workspace: str) -> ToolResult:
    """Search files for a regex pattern."""
    from hiveweave.tools.file import fetch_additional_read_dirs, infer_project_root

    extra = await fetch_additional_read_dirs(infer_project_root(workspace))
    result = await execute_grep(
        pattern=params.pattern,
        path=params.path,
        include=params.include or None,
        context=params.context,
        head_limit=params.head_limit,
        multiline=params.multiline,
        workspace_path=workspace,
        include_ignored=params.include_ignored,
        extra_read_dirs=extra,
    )
    if result.get("success"):
        return ToolResult.ok(result["output"])
    return ToolResult.err(result.get("error", "Unknown error"))
