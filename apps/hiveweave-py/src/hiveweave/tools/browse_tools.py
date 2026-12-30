"""browse — agent-browser (Vercel Labs) Chromium CLI adapter for agent UI/E2E testing.

The tool-facing contract is "browse subcommand argv" (goto/snapshot/click/…).
``_map_ab_argv`` translates that gstack-style surface onto the agent-browser
CLI; only the subcommand layer changes, so both the dev (node_modules) and
packaged (Electron resources) states share one code path.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import shlex
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any, Literal

import structlog
from pydantic import BaseModel, ConfigDict, Field

from hiveweave.config import resolve_browse_bin, settings
from hiveweave.conversation.token_utils import TOOL_OUTPUT_MAX_BYTES
from hiveweave.tools.base import tool
from hiveweave.tools.result import ToolResult

log = structlog.get_logger(__name__)

# Minimum structured observation length for assert_visual (not free-text scrape —
# the field itself is the structured assertion evidence).
_VISUAL_OBSERVED_MIN = 40


async def agent_is_look_only_browser(agent_id: str) -> bool:
    """CEO (BROWSE, no test duty) looks; do not nudge assert_visual / stamp."""
    try:
        from hiveweave.db import meta as meta_db
        from hiveweave.services.policy import has_visual_test_duty

        agent = await meta_db.get_agent_by_id(agent_id)
        if not agent:
            return False
        return not has_visual_test_duty(agent)
    except Exception:
        return False


def screenshot_followup_text(shot_display: str, *, look_only: bool) -> str:
    """Post-screenshot copy. Pixels are attached; do not prescribe a tool."""
    extra = " Looking-only: no test stamp." if look_only else ""
    return (
        f"[VISION] Screenshot pixels attached (path={shot_display}).{extra}"
    )

# agent-browser `eval <js>` is a direct argv expression. Direct form is used
# for short snippets; base64 (-b) avoids shell/argv escaping for the rest;
# --stdin carries scripts too large for the Windows argv limit (32767).
# The size guards compare UTF-8 byte length: base64 inflates by 4/3, and
# multibyte sources would otherwise blow the argv cap unnoticed.
_EVAL_DIRECT_MAX = 1024
_EVAL_B64_MAX = 24000  # 24k UTF-8 bytes → ~32k base64, clear of the argv cap

# 快照短契约 —— snapshot ≥50KB 时只把结构化摘要返回给 agent，
# 完整快照落盘（镜像 executor 的 .hiveweave/tool_outputs/ 约定）并回传句柄。
_SNAPSHOT_CONTRACT_TEXT_CHARS = 1_500  # 可见内容摘要预算（1-2K 字符内）
_SNAPSHOT_LINE_MAX_CHARS = 500  # 单行超长（JSON 等）不能击穿摘要预算


def _is_path_stub_observed(observed: str, screenshot_path: str) -> bool:
    """True when ``observed`` is basically the path/basename (language-agnostic).

    No NL keyword lists — only structured equality / path-token dominance.
    """
    import re as _re

    o = (observed or "").strip()
    if len(o) < _VISUAL_OBSERVED_MIN:
        return True
    path_norm = screenshot_path.replace("\\", "/").strip().lower()
    o_norm = o.replace("\\", "/").strip().lower()
    basename = Path(screenshot_path).name.lower() if screenshot_path else ""
    if path_norm and (
        o_norm == path_norm or o_norm.rstrip("/") == path_norm.rstrip("/")
    ):
        return True
    if basename and o_norm == basename:
        return True
    if basename and basename in o_norm:
        remainder = o_norm.replace(basename, "")
        if path_norm:
            remainder = remainder.replace(path_norm, "")
        remainder = _re.sub(r"[\s./\\:_\-]+", "", remainder)
        if len(remainder) < 16:
            return True
    return False


class BrowseParams(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    args: list[str] | None = Field(
        default=None,
        description=(
            "browse CLI argv, e.g. [\"goto\", \"http://127.0.0.1:3000\"] "
            "or [\"snapshot\", \"-i\"] or [\"screenshot\", \"evidence/bug.png\"]. "
            "Prefer this over free-form shell. Any Chromium CLI flag can be "
            "injected via the universal passthrough [\"--args\", \"<flags>\", ...] "
            "placed BEFORE the subcommand (applies at browser cold-start only, so "
            "use after browse(args=[\"restart\"]) for a long-lived session). "
            "Common: pass [\"--args\", \"--disable-http-cache,--disk-cache-size=1\"] "
            "before goto to defeat stale HTTP cache when a hot-fixed page keeps "
            "showing the old build."
        ),
    )
    command: str | None = Field(
        default=None,
        description=(
            "Alternative to args: space-separated browse subcommand "
            '(e.g. \'goto http://127.0.0.1:3000\'). Ignored if args is set.'
        ),
    )
    timeout_sec: int = Field(
        default=60,
        alias="timeoutSec",
        description=(
            "Max seconds to wait for the browse command "
            "(default 60; click/wait floored at 30)."
        ),
    )
    task_id: str | None = Field(
        default=None,
        alias="taskId",
        description="Optional task id to bind browse_e2e attestation evidence.",
        json_schema_extra={"aliases": ["taskId", "task_id"]},
    )


def _parse_argv(params: BrowseParams) -> list[str] | None:
    if params.args:
        return [str(a) for a in params.args if str(a).strip()]
    if params.command and params.command.strip():
        try:
            return shlex.split(params.command.strip(), posix=os.name != "nt")
        except ValueError:
            return params.command.strip().split()
    return None


async def _resolve_task_id(
    project_id: str,
    agent_id: str,
    explicit: str | None,
    command: str | None = None,
) -> tuple[str | None, str]:
    """Bind browse evidence to a task.

    TEST18 P0-2: 与 bash 的 _resolve_test_attestation_task_id 同源 —
    多 open VERIFY 时 refuse 并列出候选（而非错绑第一个 active），
    避免 worktree 上的 browse_e2e 绑定到错误任务。返回 (task_id, note)。
    """
    if explicit:
        return explicit, ""
    try:
        from hiveweave.tools.bash import _resolve_test_attestation_task_id

        return await _resolve_test_attestation_task_id(
            project_id, agent_id, None, command=command
        )
    except Exception:
        return None, ""


async def _maybe_git_commit(workspace: str) -> str | None:
    if not workspace or not Path(workspace).is_dir():
        return None
    try:
        # #19：改走**接信任锚**的 git 入口（原先是裸 `hidden_exec("git", …)`）。
        from hiveweave.services.git_worktree.git_cmd import _git as _anchored_git

        # ⚠ **不传 project_root**（审计必修 2）：`workspace` 可能是 agent 的
        # worktree，而传 `project_root=<worktree>` 会让 `resolve_anchor` 去派生
        # `<wt>/.git/worktrees/<basename>`（`.git` 是**文件** ⇒ 该路径不可能存在）
        # ⇒ `AnchorRefusal` ⇒ 拒跑 ⇒ `commit=None` **静默降级**（比不传更差：
        # 不传时锚自己上溯，平台布局下能正确派生）。
        ok, out = await _anchored_git(
            ["rev-parse", "HEAD"], workspace, timeout=5,
        )
        if ok and out:
            return out.strip()[:40] or None
    except Exception:
        pass
    return None


def _screenshot_path_from_argv(argv: list[str]) -> str | None:
    """Extract explicit output path from ``screenshot [path]`` argv.

    Supports both ``screenshot path.png``, ``screenshot --selector canvas path.png``
    and the agent-browser positional form ``screenshot canvas path.png``
    (also under the ``shoot`` alias). Returns None when the caller omitted a
    path — callers must inject an explicit workspace-relative path before spawn.
    """
    if not argv:
        return None
    if _subcommand_of(argv) not in ("screenshot", "shoot"):
        return None
    # Skip a leading Chromium-flag passthrough so path positions stay aligned.
    argv = _strip_chrom_prefix(argv)
    # Last non-flag positional that looks like a path wins.
    candidates: list[str] = []
    i = 1
    while i < len(argv):
        tok = str(argv[i]).strip()
        if tok in ("--selector", "-s") and i + 1 < len(argv):
            i += 2
            continue
        if tok.startswith("-"):
            i += 1
            continue
        if tok:
            candidates.append(tok)
        i += 1
    if candidates:
        return candidates[-1]
    return None


def _screenshot_agent_dir(agent_id: str | None) -> str:
    raw = str(agent_id or "agent").strip() or "agent"
    safe = "".join(ch for ch in raw if ch.isalnum() or ch in "-_")
    if not safe:
        return "agent"
    compact = safe.replace("-", "")
    if len(compact) >= 32:
        return compact[:8]
    return safe[:40]


def default_screenshot_relpath(
    agent_id: str | None, *, now_ms: int | None = None
) -> str:
    """Workspace-relative default for a screenshot with no caller path."""
    stamp = int(now_ms if now_ms is not None else time.time() * 1000)
    return (
        f".hiveweave/reports/{_screenshot_agent_dir(agent_id)}/shot-{stamp}.png"
    )


def ensure_screenshot_argv(
    argv: list[str],
    agent_id: str | None = None,
    *,
    now_ms: int | None = None,
) -> list[str]:
    """Always pass an explicit workspace-relative path to the screenshot CLI.

    HiveWeave must not rely on CLI cwd/tmp defaults. If the agent omitted a
    path, inject ``.hiveweave/reports/<agent>/shot-<ts>.png``.
    """
    if not argv:
        return list(argv)
    head = _subcommand_of(argv)
    if head not in ("screenshot", "shoot"):
        return list(argv)
    if _screenshot_path_from_argv(argv):
        return list(argv)
    return [*argv, default_screenshot_relpath(agent_id, now_ms=now_ms)]


def _screenshot_missing_diagnostic(
    workspace: str, shot_rel: str
) -> str:
    """Locate where the screenshot actually landed instead of a vague error.

    With paths pinned absolute this should be an edge case, but when the file
    still isn't where we expect, search likely roots (workspace, OS temp, the
    agent-browser daemon cwd) by basename so the agent isn't left guessing.
    """
    name = Path(shot_rel).name
    import tempfile

    roots: list[str] = []
    if workspace and Path(workspace).is_dir():
        roots.append(workspace)
    tmp = tempfile.gettempdir()
    if tmp and Path(tmp).is_dir():
        roots.append(tmp)
    if os.getcwd():
        roots.append(os.getcwd())
    hits: list[str] = []
    checked = {r for r in roots if r}
    for root in checked:
        try:
            for p in Path(root).rglob(name):
                if p.is_file():
                    hits.append(str(p))
        except OSError:
            continue
    if hits:
        return (
            "Screenshot was written to: "
            f"{hits[0]} (agent-browser daemon cwd drifted from the "
            "workspace). Do not copy from there — re-take pinned to the "
            f"workspace: browse(args=[\"screenshot\", \"{shot_rel}\"])."
        )
    return (
        "The screenshot command exited 0 but no PNG was found under the "
        f"workspace ({shot_rel}) or the OS temp dir. The daemon may not "
        "have flushed the file — restart the session and re-take: "
        'browse(args=["restart"]), then '
        f'browse(args=["screenshot", "{shot_rel}"]).'
    )


def _workspace_rel_shot_display(
    workspace: str, shot_rel: str, shot_path: Path | None
) -> str:
    """Receipt path: workspace-relative posix, never a CLI tmp guess."""
    rel = (shot_rel or "").strip().replace("\\", "/")
    if rel and not Path(rel).is_absolute():
        return rel
    if shot_path and workspace:
        try:
            return (
                shot_path.resolve()
                .relative_to(Path(workspace).resolve())
                .as_posix()
            )
        except ValueError:
            pass
    return rel or (str(shot_path or "").replace("\\", "/"))


# gstack-style head → agent-browser head. Commands absent from this table
# pass through unchanged (agent-browser is a superset: click/fill/press/wait/
# snapshot/console/network/get/read/tab/frame/close/…).
_HEAD_ALIASES = {
    "goto": "open",
    "navigate": "open",
    "evaluate": "eval",
    "wait_for": "wait",
    "waitfor": "wait",
    "quit": "close",
    "exit": "close",
    "restart": "close",
    "reset": "close",
    "shoot": "screenshot",
}

# agent-browser subcommand vocabulary. Two sources, one authority:
#   · the vendored agent-browser README — the **authoritative** top-level command
#     set (goto/snapshot/click/…). `test_vocabulary_is_superset_of_vendored_readme_
#     commands` parses that README and asserts this table ⊇ it, so the table cannot
#     silently drift from upstream (README is the source of truth, not this list);
#   · gstack-style head aliases (`_HEAD_ALIASES`) plus a few gstack-only names
#     (`download`/`viewport`/`set_viewport`) the README does not list.
# Used ONLY to flag a *second* subcommand inside one browse argv (see
# `_multi_subcommand_tokens`); it is not a gate on which commands exist.
_AB_SUBCOMMANDS = frozenset({
    *_HEAD_ALIASES,
    *_HEAD_ALIASES.values(),
    "a11y", "addinitscript", "auth", "back", "batch", "chat", "check", "click",
    "clipboard", "close", "connect", "console", "cookies", "dashboard", "dblclick",
    "device", "dialog", "diff", "doctor", "drag", "errors", "eval", "fill", "find",
    "focus", "forward", "frame", "get", "highlight", "hover", "inspect", "install",
    "is", "keyboard", "keydown", "keyup", "mcp", "mouse", "network", "open", "pdf",
    "plugin", "press", "profiler", "profiles", "pushstate", "react", "read",
    "reload", "removeinitscript", "screenshot", "scroll", "scrollintoview",
    "select", "session", "set", "skills", "snapshot", "state", "storage", "stream",
    "tab", "trace", "type", "uncheck", "upgrade", "upload", "vitals", "wait",
    "window",
    # gstack-only names (kept for existing callers; absent from the README).
    "download", "set_viewport", "viewport",
})

#: README-documented **two-level** commands — ``(head, child)`` — whose child is
#: itself a top-level name in `_AB_SUBCOMMANDS` (``cookies set``, ``keyboard type``,
#: ``set viewport`` …). These are a *single* browse command, so a bare child token
#: must NOT count as a second subcommand. This is exactly the collision surface the
#: rule in `_multi_subcommand_tokens` must exclude; it is derived from the same
#: README parser that guards `_AB_SUBCOMMANDS`
#: (`test_two_level_forms_match_vendored_readme`) rather than being maintained as a
#: second hand-written vocabulary.
_AB_TWO_LEVEL_COMMANDS = frozenset({
    ("clipboard", "read"),
    ("cookies", "set"),
    ("diff", "screenshot"),
    ("diff", "snapshot"),
    ("keyboard", "type"),
    ("react", "inspect"),
    ("set", "device"),
    ("set", "viewport"),
    ("skills", "get"),
    ("storage", "session"),
    ("tab", "close"),
})
#: Prescription for a browse call that carries a second subcommand. Platform
#: contract: one browse call = one subcommand (the CLI reads only ``argv[0]``).
MULTI_SUBCOMMAND_HINT = (
    "browse runs exactly ONE subcommand per call: a later token ({extra}) is a "
    "second subcommand, so its output would be dropped and you would reuse a "
    "stale ref. 一条 browse 只跑一个子命令；要批处理请分多次调用（每步单独取结果）。"
    'Example: browse(args=["goto","http://127.0.0.1:3000"]) then '
    'browse(args=["snapshot","-i"]).'
)

# Session recycle: close the current agent-browser daemon; the next command
# respawns via AGENT_BROWSER_SESSION=hiveweave-<agent_id>.
BROWSE_RESTART_OK = (
    "browser session closed; next browse command starts fresh. "
    "If goto/eval keep timing out, call browse restart first."
)
BROWSE_RESTART_HINT = (
    'If goto/eval keep timing out, call browse(["restart"]).'
)

# Desktop default. goto always applies this so a leftover mobile session
# cannot stamp "desktop" screenshots (TEST_DSH_05). Narrow checks: viewport
# AFTER goto.
DEFAULT_VIEWPORT = (1280, 900)
_GOTO_HEADS = frozenset({"goto", "navigate", "open"})
_VIEWPORT_HEADS = frozenset({"viewport", "set_viewport"})
_VIEWPORT_MIN, _VIEWPORT_MAX = 32, 4096
VIEWPORT_USAGE = (
    'viewport needs width height. Example: args=["viewport","390","844"] '
    'or args=["viewport","390x844"]. Optional scale: '
    'args=["viewport","1280","900","2"].'
)


def parse_viewport_args(rest: list[str]) -> tuple[int, int, int | None] | None:
    """Parse ``390 844 [scale]`` or ``390x844 [scale]``. None if invalid."""
    if not rest:
        return None
    tokens = [str(t).strip() for t in rest if str(t).strip()]
    if not tokens:
        return None
    first = tokens[0].lower().replace("*", "x")
    w = h = None
    extra: list[str] = []
    if "x" in first:
        parts = first.split("x")
        if len(parts) != 2 or not parts[0].isdigit() or not parts[1].isdigit():
            return None
        w, h = int(parts[0]), int(parts[1])
        extra = tokens[1:]
    elif len(tokens) >= 2 and tokens[0].lstrip("-").isdigit() and tokens[1].lstrip("-").isdigit():
        w, h = int(tokens[0]), int(tokens[1])
        extra = tokens[2:]
    else:
        return None
    if w is None or h is None:
        return None
    if not (_VIEWPORT_MIN <= w <= _VIEWPORT_MAX and _VIEWPORT_MIN <= h <= _VIEWPORT_MAX):
        return None
    scale = None
    if extra:
        if not extra[0].isdigit():
            return None
        scale = int(extra[0])
        if scale < 1 or scale > 4:
            return None
    return w, h, scale


def _viewport_cli_argv(dims: tuple[int, int, int | None]) -> list[str]:
    w, h, scale = dims
    out = ["set", "viewport", str(w), str(h)]
    if scale is not None:
        out.append(str(scale))
    return out


def _is_viewport_command(argv: list[str]) -> bool:
    if not argv:
        return False
    stripped = _strip_chrom_prefix(argv)
    head = _subcommand_of(argv)
    if head in _VIEWPORT_HEADS:
        return True
    if head == "set" and len(stripped) > 1 and str(stripped[1]).lower() == "viewport":
        return True
    return False


def _viewport_rest(argv: list[str]) -> list[str]:
    argv = _strip_chrom_prefix(argv)
    head = _subcommand_of(argv)
    if head in _VIEWPORT_HEADS:
        return [str(a) for a in argv[1:]]
    return [str(a) for a in argv[2:]]


def _map_ab_argv(argv: list[str], workspace: str) -> tuple[list[str], str | None]:
    """Translate browse (gstack-style) argv to agent-browser argv.

    Returns ``(mapped_argv, stdin_payload)`` — ``stdin_payload`` is set only
    for ``eval --stdin`` (script too large for argv). The tool-facing
    contract is unchanged: ``BrowseParams.args`` still carries browse
    subcommand argv; only the CLI underneath is swapped.
    """
    if not argv:
        return [], None
    # Universal Chromium-flag passthrough: `--args` (as a leading element)
    # carries comma-joined flags that apply at browser cold-start. Peel it
    # off so the real subcommand still goes through normal mapping, then
    # re-prefix the result so the global flag layout (`[--args, flags, cmd]`)
    # is preserved for agent-browser.
    chrom_args: list[str] | None = None
    if argv and (argv[0] or "").lower() in ("--args", "_args"):
        if len(argv) >= 2:
            chrom_args = ["--args", str(argv[1])]
            argv = [str(a) for a in argv[2:]]
        else:
            argv = argv[1:]
    head = (argv[0] or "").lower().replace("-", "_") if argv else ""
    rest = [str(a) for a in argv[1:]]

    if head in ("js", "eval", "evaluate"):
        argv, stdin = _eval_argv(head, rest, workspace)
        return _prepend_chrom_args(argv, stdin, chrom_args)
    if head in ("screenshot", "shoot"):
        return _prepend_chrom_args(_screenshot_argv(rest), None, chrom_args)
    if _is_viewport_command(argv):
        dims = parse_viewport_args(_viewport_rest(argv))
        if dims is None:
            return _prepend_chrom_args(["set", "viewport"], None, chrom_args)
        return _prepend_chrom_args(_viewport_cli_argv(dims), None, chrom_args)

    head = _HEAD_ALIASES.get(head, head)
    return _prepend_chrom_args([head, *rest], None, chrom_args)


def _prepend_chrom_args(
    argv: list[str], stdin_payload, chrom_args: list[str] | None
) -> tuple[list[str], str | None]:
    """Re-prefix the peeled Chromium flag passthrough (returns ``(argv, payload)``)."""
    if chrom_args:
        return [*chrom_args, *argv], stdin_payload
    return argv, stdin_payload


def _strip_chrom_prefix(argv: list[str]) -> list[str]:
    """Drop a leading ``--args <flags>`` passthrough (``--args`` becomes
    another subcommand only if a flag value is absent)."""
    a = list(argv)
    if a and (a[0] or "").lower() in ("--args", "_args"):
        a = a[2:] if len(a) >= 2 else a[1:]
    return a


def _subcommand_of(argv: list[str]) -> str:
    """Return the effective subcommand token, ignoring a leading Chromium
    flag passthrough (``--args <flags>``). Upper layers must derive the real
    command from this, never from ``argv[0]``/``mapped[0]``."""
    a = _strip_chrom_prefix(argv)
    return (a[0] or "").lower().replace("-", "_") if a else ""


def _multi_subcommand_tokens(argv: list[str]) -> list[str]:
    """Later tokens that are a *second* browse subcommand (else ``[]``).

    Structural criterion, not a text guess: after peeling a leading ``--args``
    passthrough, ``stripped[0]`` is the head; a later *bare-word* token counts as
    a second subcommand only when it is a top-level command (``_AB_SUBCOMMANDS``)
    **and is not a child of the head** (``_AB_TWO_LEVEL_COMMANDS``). The
    parent/child exclusion is what keeps legitimate two-level calls such as
    ``cookies set --domain x`` / ``keyboard type hello`` / ``set viewport 390 844``
    from being flagged. Only bare words qualify (``str.isidentifier``), so values
    never match: URLs (``http://x``), selectors (``text=Close``), flags (``-i``)
    and paths (``evidence/a.png``) are not identifiers. Returns ``[]`` when the
    head itself is not a known subcommand.
    """
    stripped = _strip_chrom_prefix(argv)
    if len(stripped) < 2:
        return []
    head = str(stripped[0] or "").lower().replace("-", "_")
    if head not in _AB_SUBCOMMANDS:
        return []
    out: list[str] = []
    for tok in stripped[1:]:
        t = str(tok)
        key = t.lower()
        if (
            t.isidentifier()
            and key in _AB_SUBCOMMANDS
            and (head, key) not in _AB_TWO_LEVEL_COMMANDS
            and t not in out
        ):
            out.append(t)
    return out


def top_level_await_rewrite(argv: list[str], stderr: str) -> str | None:
    """顶层 await 的确定性 SyntaxError → 返回可直接复制的改写建议。

    agent-browser 的 ``eval`` 在**非 async 作用域**求值，`await new Promise(...)`
    这类等渲染写法必然 `SyntaxError: await is only valid in async functions`。
    agent 普遍以为这是 flake 而反复重试（s3-clone_06 实测 ≥4 次、每次
    75–200ms 失败，直接挡住 M5 的 E2E 取证）。这里按最常见的
    ``await <expr>; <取值表达式>`` 形态生成等价的 async IIFE 改写。

    只给建议、不改脚本：静默重写会让 agent 学不到契约，且无法覆盖所有形态。
    """
    if not stderr or "await is only valid in async" not in stderr:
        return None
    if not argv or (argv[0] or "").lower() != "eval":
        return None
    src = ""
    for tok in argv[1:]:
        if tok in ("-b", "--stdin"):
            continue
        if len(tok) > len(src):
            src = tok
    src = (src or "").strip()
    if not src or "await" not in src:
        return (
            "[browse eval] 脚本用了顶层 await，但 eval 在非 async 作用域求值。"
            "把整段包进 async IIFE：`(async () => { <你的脚本> })()`，"
            "并把最后的取值表达式写成 `return ...`（否则拿到 undefined）。"
        )
    # 常见形态：首句 await ...;  之后是取值表达式
    head, sep, tail = src.partition(";")
    if sep and "await" in head and tail.strip():
        fixed = f"(async () => {{\n  {head.strip()};\n  return ({tail.strip()});\n}})()"
        return (
            "[browse eval] 顶层 await 不受支持（非 async 作用域），这不是 flake —— "
            "同样的脚本每次都会失败。改写为：\n"
            f"{fixed}\n"
            "然后作为一条 eval 重新提交。"
        )
    return (
        "[browse eval] 顶层 await 不受支持（非 async 作用域），这不是 flake。"
        "改写为 `(async () => { <脚本> })()` 并把取值表达式写成 `return ...`。"
    )


# 内部别名保留（调用点用短名）
_top_level_await_rewrite = top_level_await_rewrite


def _eval_argv(head: str, rest: list[str], workspace: str) -> tuple[list[str], str | None]:
    """agent-browser eval semantics: inline JS only (direct / -b / --stdin).

    gstack split js (inline) vs eval (file path). agent-browser evaluates
    expressions; file-based usage keeps working by reading the file content
    here. Small snippets go direct, medium ones base64-encoded, oversized
    ones via stdin.
    """
    if not rest:
        return ["eval"], None
    src = rest[0]
    if head in ("js", "eval", "evaluate"):
        candidates = [Path(src)]
        if workspace:
            candidates.append(Path(workspace) / src)
        for p in candidates:
            try:
                if p.is_file():
                    src = p.read_text(encoding="utf-8", errors="replace")
                    break
            except OSError:
                continue
    src = src or ""
    if len(src.encode("utf-8")) <= _EVAL_DIRECT_MAX and not src.lstrip().startswith("-"):
        return ["eval", src], None
    if len(src.encode("utf-8")) <= _EVAL_B64_MAX:
        b64 = base64.b64encode(src.encode("utf-8")).decode("ascii")
        return ["eval", "-b", b64], None
    return ["eval", "--stdin"], src


def _screenshot_argv(rest: list[str]) -> list[str]:
    """screenshot — agent-browser takes ``[selector] [path]`` positionals.

    gstack used ``--selector <sel>``; translate the flag into the first
    positional (``screenshot canvas evidence/x.png``). Other flags
    (--full/-f, --annotate) pass through unchanged.
    """
    out: list[str] = ["screenshot"]
    selector: str | None = None
    i = 0
    while i < len(rest):
        tok = rest[i]
        if tok in ("--selector", "-s") and i + 1 < len(rest):
            selector = rest[i + 1]
            i += 2
            continue
        out.append(tok)
        i += 1
    if selector is not None:
        # Insert the selector right after the subcommand; the path remains
        # the last positional (flags may appear in between).
        out.insert(1, selector)
    return out


def _inject_shot_abs_path(workspace: str, shot_rel: str) -> str:
    """Resolve a workspace-relative screenshot path to absolute.

    agent-browser persists screenshots relative to its own cwd. The CLI is
    spawned with ``cwd=workspace``, but the long-lived daemon
    (AGENT_BROWSER_SESSION) reuses a session whose working directory can
    drift from the workspace — a relative path then lands in the daemon's
    cwd/tmp and browse_tool's is_file() check misses it. Pin the output to
    an absolute workspace path so the file always lands under the workspace.
    """
    if Path(shot_rel).is_absolute():
        return str(Path(shot_rel))
    if workspace and Path(workspace).is_dir():
        return str(Path(workspace).resolve() / shot_rel)
    return shot_rel


def _pin_shot_path(
    mapped: list[str], workspace: str, shot_rel: str
) -> list[str]:
    """Pin the CLI screenshot output path to an absolute workspace path.

    ``mapped`` is the agent-browser argv; agent-browser takes the output
    path as the last positional (see _screenshot_argv, which keeps the path
    last even with ``--selector``/flags). If the tail already equals the raw
    relative path, replace it; otherwise append the absolute path. Pinning
    abs makes the is_file() check in browse_tool trustworthy even when the
    daemon cwd drifts.
    """
    out = list(mapped)
    if not out:
        return out
    abs_shot = _inject_shot_abs_path(workspace, shot_rel)
    if out[-1] == shot_rel:
        out[-1] = abs_shot
    else:
        out.append(abs_shot)
    return out


def _browse_child_env(agent_id: str | None = None) -> dict[str, str]:
    """Env for agent-browser — per-agent headless daemon session.

    agent-browser keeps one Chromium daemon per ``--session``; pinning each
    agent to its own session reuses the same browser instance across calls
    (the gstack BROWSE_STATE_FILE equivalent). The daemon idles out after
    ``AGENT_BROWSER_IDLE_TIMEOUT_MS`` so Chromium does not leak. Chrome
    itself is agent-browser's own concern: it auto-detects system
    Chrome/Brave/Playwright/Puppeteer, and `agent-browser install` fetches
    Chrome for Testing when none exists (no HIVE-side download logic).
    """
    env = {**os.environ}
    if agent_id:
        env["AGENT_BROWSER_SESSION"] = f"hiveweave-{agent_id[:40]}"
        env.setdefault("AGENT_BROWSER_IDLE_TIMEOUT_MS", str(2 * 60 * 60 * 1000))
    # 默认禁缓存：agent-browser 用 AGENT_BROWSER_ARGS 提供全局 Chromium 启动
    # 参数（README: `--args` 的 env 对应）。关闭 HTTP/disk 缓存免去调试时反复
    # 手动 ?cb=/?v= 整页重载绕过旧页面；调用方显式设 AGENT_BROWSER_ARGS 覆盖它。
    env.setdefault(
        "AGENT_BROWSER_ARGS", "--disable-http-cache,--disk-cache-size=1"
    )
    # 代理策略（09-08 修订）：**保留**进程里的 HTTP(S)_PROXY/ALL_PROXY/
    # AGENT_BROWSER_PROXY，回环直连交给下方 NO_PROXY 合并 + BYPASS 变量。
    # 历史（A155）：旧版这里把代理变量全剥——browse 只测本地 dev server
    # 的年代，代理吃 loopback 流量导致「browse 反复起不来」，全剥求确定。
    # 但 agent 现在用 browse 做外部调研（搜索引擎/GitHub），全剥=永远直
    # 连，用户网络环境下搜索必超时（「搜索通道不稳」root cause）。bypass
    # 机制正是 A155 的正解：loopback 例外已声明，代理对本地导航不再生效，
    # 对外部导航则恢复可用（用户代理 7890 等）。
    _bypass = "localhost,127.0.0.1,::1"
    _bypass_list = ("localhost", "127.0.0.1", "::1")
    existing = env.get("NO_PROXY") or env.get("no_proxy") or ""
    if existing:
        parts = [p.strip() for p in existing.split(",") if p.strip()]
        for _h in _bypass_list:
            if _h not in parts:
                parts.append(_h)
        merged = ",".join(parts)
    else:
        merged = _bypass
    env["NO_PROXY"] = merged
    env["no_proxy"] = merged
    env["AGENT_BROWSER_PROXY_BYPASS"] = _bypass
    return env


async def browse_exec(
    argv: list[str],
    workspace: str,
    *,
    timeout_sec: int = 60,
    agent_id: str | None = None,
) -> tuple[int, str, str]:
    """Run agent-browser CLI. Returns ``(exit_code, stdout, stderr)``.

    Raises ``FileNotFoundError`` / ``OSError`` on spawn failure.
    On timeout returns exit_code=-1 and an error message in stderr.

    ``agent_id`` pins the agent-browser daemon to an agent-scoped session so
    the agent reuses one browser instance across calls instead of spawning a
    fresh Chromium per call (see _browse_child_env).
    """
    bin_path = resolve_browse_bin()
    if not bin_path:
        raise FileNotFoundError("agent-browser binary not found")

    # Native binaries ship without the exec bit on some unix installs.
    if os.name != "nt":
        try:
            bin_path.chmod(bin_path.stat().st_mode | 0o111)
        except OSError:
            pass

    argv = [str(a) for a in argv]
    argv = ensure_screenshot_argv(argv, agent_id)
    mapped, stdin_payload = _map_ab_argv(argv, workspace)

    timeout = max(5, min(int(timeout_sec or 60), 300))
    head = _subcommand_of(mapped)
    if head in (
        "click", "wait", "fill", "press", "type", "select", "eval",
        "close", "reload",
    ):
        timeout = max(30, timeout)

    # Screenshot paths land under the workspace; make sure the parent dir
    # exists (agents write to evidence/… which may not exist yet). Pin the
    # CLI output to an absolute path so the daemon's cwd drift cannot
    # misplace the file (see _inject_shot_abs_path).
    if head == "screenshot":
        shot_rel = _screenshot_path_from_argv(argv)
        if shot_rel:
            parent = Path(shot_rel).parent
            if workspace and parent and not parent.is_absolute():
                try:
                    (Path(workspace) / parent).mkdir(parents=True, exist_ok=True)
                except OSError:
                    pass
            elif parent:
                try:
                    parent.mkdir(parents=True, exist_ok=True)
                except OSError:
                    pass
            mapped = _pin_shot_path(mapped, workspace, shot_rel)

    cmd = [str(bin_path), *mapped]
    cwd = workspace if workspace and Path(workspace).is_dir() else None
    from hiveweave.util.win_subprocess import hidden_exec

    # 用临时文件重定向替代 asyncio PIPE（agent-browser Windows 已知缺陷，
    # issue #1407/#1308：CLI spawn daemon 用 bInheritHandles=TRUE，daemon 继承
    # stdout/stderr 管道写端 → 捕获输出的调用方永远等不到 all-writers-closed，
    # 首条命令必挂到超时）。改文件重定向后 daemon 继承的是文件句柄，无管道
    # EOF 语义，CLI 退出即可读回输出，从根上消除 Windows 首命令卡死。
    stdout_f = tempfile.TemporaryFile(mode="w+b")
    stderr_f = tempfile.TemporaryFile(mode="w+b")
    stdin_f = None
    try:
        if stdin_payload is not None:
            stdin_f = tempfile.TemporaryFile(mode="w+b")
            try:
                stdin_f.write(stdin_payload.encode("utf-8"))
                stdin_f.flush()
                stdin_f.seek(0)
            except (OSError, ValueError):
                try:
                    stdin_f.close()
                except (OSError, ValueError):
                    pass
                stdin_f = None
        proc = await hidden_exec(
            *cmd,
            stdout=stdout_f,
            stderr=stderr_f,
            stdin=stdin_f if stdin_f is not None else asyncio.subprocess.DEVNULL,
            cwd=cwd,
            env=_browse_child_env(agent_id),
        )
        try:
            rc = await asyncio.wait_for(proc.wait(), timeout=timeout)
        except asyncio.TimeoutError:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            # reap 防僵尸；daemon 可能仍持临时文件句柄（Windows 固有代价）。
            try:
                await asyncio.wait_for(proc.wait(), timeout=2)
            except (asyncio.TimeoutError, ProcessLookupError):
                pass
            return -1, "", (
                f"browse timed out after {timeout}s: {' '.join(argv)}. "
                f"{BROWSE_RESTART_HINT}"
            )
        # CLI 已退出（输出已落盘）。按 TOOL_OUTPUT_MAX_BYTES 封顶读取，
        # 防大输出（console/network/长 eval）一次性打爆内存；返回文本
        # 本就另有短契约截断。
        stdout_f.seek(0)
        stderr_f.seek(0)
        stdout_b = stdout_f.read(TOOL_OUTPUT_MAX_BYTES + 1)
        stderr_b = stderr_f.read(TOOL_OUTPUT_MAX_BYTES + 1)
        return (
            rc,
            stdout_b.decode("utf-8", errors="replace").strip(),
            stderr_b.decode("utf-8", errors="replace").strip(),
        )
    finally:
        for _f in (stdout_f, stderr_f, stdin_f):
            if _f is not None:
                try:
                    _f.close()
                except (OSError, ValueError):
                    pass


async def _hard_recycle_browser() -> str:
    """Hard-recycle the agent-browser session (kill daemon + orphan Chromium).

    A wedged agent-browser daemon makes subsequent browse commands hang even
    after the agent-browser ``close`` — the CLI cannot reach a wedged daemon,
    so ``restart`` (→close) alone never recovers, and the agent loops on
    timeouts until the official VERIFY visual gate gets waived. Killing the
    daemon process tree (``taskkill /T`` recurses its Chromium children) plus
    any orphaned agent-browser Chromium (identified by the
    ``agent-browser-chrome-`` user-data-dir marker) forces the next browse
    command to spawn a fresh session.

    Only agent-browser-owned processes are touched — never the operator's own
    Chrome (different user-data-dir) or the platform host. Sessions are
    per-agent (AGENT_BROWSER_SESSION) and respawn on the next browse call, so
    recycling is safe even if another agent's session is torn down too.
    """
    from hiveweave.config import agent_browser_bin_name
    from hiveweave.util.win_subprocess import hidden_exec

    bin_name = agent_browser_bin_name()
    # taskkill /IM (或 pkill -f) 杀掉的是**所有** agent-browser daemon ——
    # 全部会话的 errors 缓冲随之归零，pageerror 去重状态必须整体作废，
    # 否则重建会话里重生的同文本错误会被误吞。
    _pageerror_seen.clear()
    try:
        if os.name == "nt":
            # 1) Daemon + its Chromium tree (taskkill /T is recursive).
            p = await hidden_exec(
                "taskkill", "/F", "/T", "/IM", bin_name,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            try:
                await asyncio.wait_for(p.wait(), timeout=20)
            except asyncio.TimeoutError:
                try:
                    p.kill()
                except ProcessLookupError:
                    pass
            # 2) Reap orphaned agent-browser Chromium (daemon already gone).
            ps = (
                "Get-CimInstance Win32_Process -Filter \"Name='chrome.exe'\" | "
                "Where-Object { $_.CommandLine -match 'agent-browser-chrome-' } | "
                "ForEach-Object { Stop-Process -Id $_.ProcessId "
                "-Force -ErrorAction SilentlyContinue }"
            )
            q = await hidden_exec(
                "powershell", "-NoProfile", "-Command", ps,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            try:
                await asyncio.wait_for(q.wait(), timeout=20)
            except asyncio.TimeoutError:
                try:
                    q.kill()
                except ProcessLookupError:
                    pass
        else:
            # POSIX: pkill the daemon binary, then orphaned agent-browser
            # Chromium (user-data-dir marker) — SIGKILL on the daemon does not
            # propagate to reparented Chromium, mirroring the Windows step.
            for pat in (bin_name, "agent-browser-chrome-"):
                p = await hidden_exec(
                    "pkill", "-9", "-f", pat,
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                )
                try:
                    await asyncio.wait_for(p.wait(), timeout=20)
                except asyncio.TimeoutError:
                    try:
                        p.kill()
                    except ProcessLookupError:
                        pass
        # 3) Reap leaked Chromium profile dirs. agent-browser mints a fresh
        #    `agent-browser-chrome-<uuid>` user-data-dir per session and never
        #    cleans them (37 dirs / ~2.2GB after a month on TEST machines).
        #    After killing every daemon + Chromium above, any remaining profile
        #    is orphaned garbage — safe to delete here.
        import tempfile as _tempfile

        try:
            _profiles = list(
                Path(_tempfile.gettempdir()).glob("agent-browser-chrome-*")
            )
        except Exception:
            _profiles = []
        for _d in _profiles:
            try:
                import shutil as _shutil

                _shutil.rmtree(str(_d), ignore_errors=True)
            except Exception:
                pass
        return "browser session hard-recycled"
    except Exception as e:  # pragma: no cover - defensive
        log.warning("browse_hard_recycle_failed", error=str(e))
        return f"browser hard-recycle attempted ({e})"


async def _apply_default_viewport(
    workspace: str, agent_id: str | None, timeout_sec: int
) -> tuple[bool, str]:
    """Force desktop viewport after goto. Fail-open: goto still succeeds."""
    w, h = DEFAULT_VIEWPORT
    code, stdout, stderr = await browse_exec(
        ["set", "viewport", str(w), str(h)],
        workspace,
        timeout_sec=min(30, max(5, timeout_sec)),
        agent_id=agent_id,
    )
    if code != 0:
        err = (stderr or stdout or "").strip()[:200]
        return False, (
            f"viewport reset to {w}×{h} failed ({err or f'exit={code}'}). "
            f'Call browse(args=["viewport","{w}","{h}"]) before screenshot.'
        )
    return True, (
        f"viewport reset to {w}×{h} (desktop default). "
        "For narrow/mobile: "
        'browse(args=["viewport","390","844"]) then screenshot — '
        "do not set viewport before goto; goto always resets."
    )


def browse_missing_bin_hint() -> str:
    hint = (
        "agent-browser CLI binary not found. Install it once:\n"
        "  cd apps/web && pnpm add agent-browser\n"
        "(or `npm i -g agent-browser` for a global install)\n"
        "Or set HIVEWEAVE_BROWSE_BIN to the agent-browser binary path."
    )
    if settings.browse_bin:
        hint = (
            f"HIVEWEAVE_BROWSE_BIN={settings.browse_bin!r} is missing or not a file.\n"
            + hint
        )
    return hint


# ── Browser console capture (browse_e2e / visual_check evidence) ─────────
#
# Why: DOM probes alone fly blind — a page whose JS throws (e.g. an undeclared
# variable) can still render a plausible a11y tree, and agents burned hours
# mis-reading that as a product bug. agent-browser buffers both streams:
#
#   console [--clear]   console output (log/warn/error/info)
#   errors  [--clear]   uncaught page exceptions
#
# both honoring the global ``--json`` flag. Envelopes verified live
# (2026-09-05, agent-browser CLI):
#   console --json → {"success":true,"data":{"messages":[{"type","text"}…]}}
#   errors  --json → {"success":true,"data":{"errors":[{"text","line",…}]}}
#
# Buffer semantics (verified live 2026-09-05, drives the design below):
# - The combined form is NOT an atomic read+clear: ``console --clear --json``
#   discards the buffer and returns {"cleared":true} (content lost), so read
#   and clear must stay separate spawns.
# - ``errors --clear`` is a no-op in this CLI build (buffer survives, CLI
#   prints ✗): the errors stream cannot be cleared at all. Deltas therefore
#   come from an in-process seen-text ledger (_dedup_pageerrors) instead of
#   clearing; ledger resets when the daemon session is rebuilt (restart/
#   close/hard-recycle). Same-text errors are reported once per session.
# - console read → clear race window: a console error arriving between the
#   read returning and the clear landing is destroyed and NOT counted (lost
#   within this slice). The window is one spawn gap (clear is issued right
#   after read); errors fired after the command returned surface on the next
#   command's read instead.
# - A failed console clear (rc≠0 / spawn error, e.g. timeout rc=-1) is
#   fail-open but declared: the next read may repeat this batch (note in the
#   [console] section).
#
# Fail-open contract: capture problems (binary missing, old CLI without the
# subcommands, wedged daemon, bad payload — including key-name drift where
# data is a dict without the expected list keys) must never fail the browse
# command itself — they degrade to console_errors=0 plus an explicit "not
# captured" line in the result text instead of silently claiming a clean page.
#
# Upgrade path: if the CLI buffer proves unreliable (lost across daemon
# restarts, dropped in future versions), replace the spawn reads below
# with an in-process playwright session (page.on("console") /
# page.on("pageerror")) behind the same capture_browser_console signature —
# callers and the [console] result contract stay unchanged.
_CONSOLE_CAPTURE_TIMEOUT_SEC = 10
_CONSOLE_TEXT_MAX_LINES = 50
_CONSOLE_TEXT_MAX_BYTES = 4096
_ERROR_SEEN_CAP = 500
CONSOLE_CAPTURE_UNAVAILABLE_NOTE = (
    "[console] agent-browser CLI 未提供 console 捕获（版本/不可用或输出不可读），"
    "如需排查前端错误请用 bash 跑浏览器开发者协议"
)
CONSOLE_CLEAR_FAILED_NOTE = (
    "[console] console 缓冲清理失败（退出码非 0/超时），"
    "下条命令可能重复本批 console 错误。"
)

# errors 流的增量状态：agent_id(→daemon session 名) → 已上报文本集。
# 仅进程内 —— 后端重启后同批错误会重报一次（宁重报，不漏报）。
_pageerror_seen: dict[str, dict[str, None]] = {}


def _reset_pageerror_tracker(agent_id: str | None) -> None:
    """Daemon session rebuilt (close/restart): the new buffer starts empty, so
    stale seen-texts must be dropped or a recurring same-text error would be
    wrongly suppressed."""
    _pageerror_seen.pop((agent_id or "default")[:40], None)


def _dedup_pageerrors(agent_id: str | None, entries: list[str]) -> list[str]:
    """Suppress already-reported page errors (errors buffer cannot be
    cleared — see block comment). Text-level dedup: the same ReferenceError
    fired by ten clicks is reported on the first occurrence only."""
    key = (agent_id or "default")[:40]
    seen = _pageerror_seen.setdefault(key, {})
    fresh = [e for e in entries if e not in seen]
    for e in fresh:
        seen[e] = None
    if len(seen) > _ERROR_SEEN_CAP:  # anti-growth: worst case one batch re-reports
        _pageerror_seen[key] = dict.fromkeys(fresh[-_ERROR_SEEN_CAP:])
    return fresh


async def _read_ab_console_json(
    argv: list[str], workspace: str, agent_id: str | None
) -> dict[str, Any] | None:
    """Run ``agent-browser <argv> --json`` and return its ``data`` envelope.

    None on spawn failure, nonzero exit, timeout, or a payload that is not
    ``{"success": true, "data": {...}}`` — older CLI builds without the
    console/errors subcommands land here and the caller degrades to the
    "unavailable" note.
    """
    try:
        code, stdout, _stderr = await browse_exec(
            [*argv, "--json"],
            workspace,
            timeout_sec=_CONSOLE_CAPTURE_TIMEOUT_SEC,
            agent_id=agent_id,
        )
    except Exception:
        return None
    if code != 0:
        return None
    try:
        payload = json.loads(stdout)
    except (ValueError, TypeError):
        return None
    if not isinstance(payload, dict) or payload.get("success") is not True:
        return None
    data = payload.get("data")
    return data if isinstance(data, dict) else None


def _console_error_entries(
    console_data: dict[str, Any] | None,
    errors_data: dict[str, Any] | None,
) -> tuple[list[str], list[str]]:
    """``(console_entries, pageerror_entries)`` — console messages with
    type == "error" only, plus every page error (uncaught exceptions). One
    rendered entry per source item."""
    console_entries: list[str] = []
    pageerror_entries: list[str] = []
    msgs = (
        console_data.get("messages") if isinstance(console_data, dict) else None
    )
    if isinstance(msgs, list):
        for m in msgs:
            if not isinstance(m, dict):
                continue
            if str(m.get("type") or m.get("level") or "").lower() != "error":
                continue
            text = str(m.get("text") or "").strip()
            if text:
                console_entries.append(f"[error] {text}")
    errs = errors_data.get("errors") if isinstance(errors_data, dict) else None
    if isinstance(errs, list):
        for e in errs:
            text = (
                str(e.get("text") or e.get("message") or "").strip()
                if isinstance(e, dict)
                else str(e).strip()
            )
            if text:
                pageerror_entries.append(f"[pageerror] {text}")
    return console_entries, pageerror_entries


def _render_console_note(count: int, entries: list[str]) -> str:
    """``[console]`` result section: header + raw error text, capped at
    ``_CONSOLE_TEXT_MAX_LINES`` lines / ``_CONSOLE_TEXT_MAX_BYTES`` bytes."""
    lines: list[str] = [f"[console] {count} browser console/page error(s):"]
    shown = 0
    used = 0
    for entry in entries:
        for raw in entry.splitlines() or [""]:
            if shown >= _CONSOLE_TEXT_MAX_LINES:
                lines.append("[console] …(truncated)")
                return "\n".join(lines)
            prefixed = f"[console] {raw}" if raw else "[console]"
            cost = len(prefixed.encode("utf-8", errors="replace")) + 1
            if used + cost > _CONSOLE_TEXT_MAX_BYTES:
                lines.append("[console] …(truncated)")
                return "\n".join(lines)
            lines.append(prefixed)
            used += cost
            shown += 1
    return "\n".join(lines)


async def capture_browser_console(
    workspace: str, agent_id: str | None
) -> tuple[int, str]:
    """Read browser console errors + uncaught page errors from the agent's
    agent-browser session. Returns ``(console_errors, note)``.

    ``note`` is the ``[console]`` section for the tool result text: raw error
    lines when errors exist, a ``[console] 0 errors.`` line on a clean read,
    or ``CONSOLE_CAPTURE_UNAVAILABLE_NOTE`` when the CLI cannot be read
    (missing/old binary, wedged daemon, bad payload — including key-name
    drift). Only in the unavailable case does 0 mean "not captured" — the
    note says so explicitly.

    Fail-open: never raises; capture failures must not fail the browse (or
    assert_visual) command that triggered them.
    """
    try:
        if not resolve_browse_bin():
            return 0, CONSOLE_CAPTURE_UNAVAILABLE_NOTE
        console_data = await _read_ab_console_json(
            ["console"], workspace, agent_id
        )
        console_usable = isinstance(console_data, dict) and isinstance(
            console_data.get("messages"), list
        )
        clear_note = ""
        if console_usable:
            # Clear right after the read (window shrinks to one spawn gap —
            # see block comment). rc≠0/spawn error must not fail the capture,
            # but the next read may repeat this batch → declare it (N-1).
            try:
                rc, _out, _err = await browse_exec(
                    ["console", "--clear"],
                    workspace,
                    timeout_sec=_CONSOLE_CAPTURE_TIMEOUT_SEC,
                    agent_id=agent_id,
                )
                if rc != 0:
                    clear_note = CONSOLE_CLEAR_FAILED_NOTE
            except Exception:
                clear_note = CONSOLE_CLEAR_FAILED_NOTE
        errors_data = await _read_ab_console_json(
            ["errors"], workspace, agent_id
        )
        errors_usable = isinstance(errors_data, dict) and isinstance(
            errors_data.get("errors"), list
        )
        if not console_usable and not errors_usable:
            # Both streams unreadable: spawn failure / old CLI / bad payload
            # (key-name drift keeps data a dict without the expected list
            # keys). Declare "not captured" — never a fake-clean 0 (N-2).
            return 0, CONSOLE_CAPTURE_UNAVAILABLE_NOTE
        console_entries, pageerror_entries = _console_error_entries(
            console_data, errors_data
        )
        # errors 缓冲清不掉 → 增量靠已读清单去重（见块注释）。
        entries = [
            *console_entries,
            *_dedup_pageerrors(agent_id, pageerror_entries),
        ]
        if not entries:
            note = "[console] 0 errors."
        else:
            note = _render_console_note(len(entries), entries)
        if clear_note:
            note = f"{note}\n{clear_note}"
        return len(entries), note
    except Exception as e:  # belt & braces — broken capture stays invisible
        log.warning("browse_console_capture_failed", error=str(e))
        return 0, CONSOLE_CAPTURE_UNAVAILABLE_NOTE


async def issue_browse_e2e_attestation(
    *,
    agent_id: str,
    workspace: str,
    argv: list[str],
    stdout: str,
    task_id: str | None = None,
    core_interaction: bool = False,
    screenshot_path: str | None = None,
    console_errors: int = 0,
) -> str:
    """Create browse_e2e attestation; return note fragment (may be empty).

    ``screenshot_path`` (abs) is merged into ``artifact_hashes`` so a
    reviewer can load the PNG via ``look_at_image(attestation_id=...)``.

    ``console_errors`` is the REAL count of browser console errors + uncaught
    page errors captured around this command (delta since the previous read,
    see capture_browser_console). Callers that do not capture (e.g. the
    game_run_case harness) keep the default 0 — 0 therefore means "not
    captured or zero errors", not a verified-clean page.
    """
    needs_main = False
    try:
        from hiveweave.services.attestation import (
            attestation_service,
            hash_stdout,
        )
        from hiveweave.tools.helpers import get_project_id

        project_id = await get_project_id(agent_id)
        if not project_id:
            return ""
        from hiveweave.db import meta as meta_db
        from hiveweave.services.policy import has_visual_test_duty

        agent_row = await meta_db.get_agent_by_id(agent_id)
        if agent_row and not has_visual_test_duty(agent_row):
            return (
                "\n\n[look-only] No browse_e2e stamp — looking at the "
                "product is not test evidence. Formal VERIFY stays with QA.\n"
            )
        from hiveweave.services.verifier import is_verifier_agent_id
        from hiveweave.tools.bash import _is_same_workspace

        is_ephemeral_verifier = is_verifier_agent_id(agent_id)
        resolved_task, bind_note = await _resolve_task_id(
            project_id, agent_id, task_id, command=" ".join(argv)
        )
        if not resolved_task and not is_ephemeral_verifier:
            return bind_note or ""
        # TEST18 P0-2: VERIFY 任务的 browse 证据必须在 main 工作区执行 —
        # worktree 嵌在项目根下，「在根下面」会放行，必须目录等值（同 bash）。
        # Fail-closed: bound task that cannot be loaded / MAIN unresolved
        # must not stamp worktree evidence as MAIN.
        from hiveweave.services.task import TaskService
        from hiveweave.services.worktree_review import project_main_workspace
        from hiveweave.tools.bash import _task_needs_main_workspace

        if not resolved_task:
            needs_main = True
        else:
            try:
                task = await TaskService().get_task(project_id, resolved_task)
            except Exception as e:
                return (
                    "\n\n[browse_e2e REJECTED] cannot load bound task for "
                    f"MAIN check: {e}"
                    + bind_note
                )
            if task is None:
                return (
                    "\n\n[browse_e2e REJECTED] bound task not found — "
                    "no attestation issued."
                    + bind_note
                )
            needs_main = _task_needs_main_workspace(task)
        if needs_main:
            try:
                main_ws = await project_main_workspace(project_id)
            except Exception as e:
                return (
                    "\n\n[browse_e2e REJECTED] cannot resolve MAIN workspace: "
                    f"{e}"
                    + bind_note
                )
            if not main_ws:
                return (
                    "\n\n[browse_e2e REJECTED] cannot resolve MAIN workspace. "
                    "Use browse_main (project root)."
                    + bind_note
                )
            if not workspace or not _is_same_workspace(workspace, main_ws):
                return (
                    "\n\n[browse_e2e REJECTED] VERIFY UI "
                    f"evidence must run on MAIN (workspace={workspace!r} "
                    f"main={main_ws!r}). Use browse_main (project root), "
                    "not browse (your worktree)."
                    + bind_note
                )
        commit = await _maybe_git_commit(workspace or "")
        cmd_url = " ".join(argv)[:500]
        if core_interaction:
            cmd_url = f"[core_interaction=1] {cmd_url}"
        artifact_hashes: dict[str, str] | None = None
        shot = (screenshot_path or "").strip()
        if shot:
            artifact_hashes = {"screenshot_path": shot}
        att_id = await attestation_service.create(
            project_id,
            agent_id=agent_id,
            kind="browse_e2e",
            tool_call_id=str(uuid.uuid4()),
            task_id=resolved_task,
            command_or_url=cmd_url,
            exit_code=0,
            workspace=workspace or None,
            commit=commit,
            stdout_hash=hash_stdout(stdout),
            artifact_hashes=artifact_hashes,
            console_errors=max(0, int(console_errors or 0)),
        )
        extra = " core_interaction=1" if core_interaction else ""
        return f"\n[attestation_id={att_id} kind=browse_e2e{extra}]{bind_note}"
    except Exception as e:
        if needs_main:
            return (
                "\n\n[browse_e2e REJECTED] attestation failed after MAIN "
                f"check: {e}"
            )
        return ""


def _contract_snapshot_output(
    output: str, agent_id: str, workspace: str
) -> str:
    """大 snapshot 输出收成短契约返回。

    阈值复用 TOOL_OUTPUT_MAX_BYTES（50KB）：未超限原样返回。超限时返回
    标题/URL/元素数 + 可见内容摘要，完整快照落盘（executor 同款
    .hiveweave/tool_outputs/ 约定，7 天保留）并回传句柄。agent-browser
    snapshot 是 a11y 树（Page:/URL: 头 + @eN refs），树本身即结构化文本，
    无需 HTML 剥离；--json 模式按 "role" 字段计数兜底。
    """
    byte_len = len(output.encode("utf-8", errors="replace"))
    if byte_len <= TOOL_OUTPUT_MAX_BYTES:
        return output

    import re as _re

    title = ""
    url = ""
    for line in output.splitlines():
        if not title and line.startswith("Page: "):
            title = line[len("Page: "):].strip()
        elif not url and line.startswith("URL: "):
            url = line[len("URL: "):].strip()
        if title and url:
            break

    element_count = len(_re.findall(r"@e\d+", output))
    if not element_count:
        element_count = len(_re.findall(r'"role"\s*:', output))

    lines = output.splitlines()
    drop = 0
    while drop < min(2, len(lines)) and (
        lines[drop].startswith("Page: ") or lines[drop].startswith("URL: ")
    ):
        drop += 1
    summary_bits: list[str] = []
    used = 0
    for line in lines[drop:]:
        capped = line if len(line) <= _SNAPSHOT_LINE_MAX_CHARS else (
            f"{line[:_SNAPSHOT_LINE_MAX_CHARS - 1]}…"
        )
        if used + len(capped) + 1 > _SNAPSHOT_CONTRACT_TEXT_CHARS:
            break
        summary_bits.append(capped)
        used += len(capped) + 1
    if len(summary_bits) < len(lines[drop:]):
        summary_bits.append("…")
    summary = "\n".join(summary_bits)

    from hiveweave.tools.executor import ToolExecutor

    file_path = ToolExecutor._save_tool_output_file(
        output, agent_id, "browse", workspace
    )
    return (
        f"[snapshot 已落盘: {file_path}]（{len(lines)} 行，{byte_len} 字节）\n"
        f"页面标题: {title or '(未提取)'}\n"
        f"URL: {url or '(未提取)'}\n"
        f"元素数: {element_count}\n"
        f"可见内容摘要（已截断，完整快照见落盘文件）:\n{summary}"
    )


@tool(
    "browse",
    "Drive a real Chromium browser via agent-browser (goto/click/fill/snapshot/"
    "screenshot/viewport/console/network/js/eval). Use js/eval for canvas MouseEvent "
    "injection when snapshot refs are insufficient. "
    "CLI contract: only the first argv token runs — "
    'args=["goto",url,"snapshot"] runs goto and DROPS snapshot, so you then reuse '
    "a stale ref. Never chain subcommands in one args; send one call per step "
    "(goto, then snapshot in a separate call). "
    "Prefer lookup_dev_server / start_dev_server for the app URL first. "
    "EVAL CONTRACT (read before writing js/eval): the script is evaluated in a "
    "NON-async scope — top-level `await` is a SyntaxError (not a flake; it "
    "fails in <200ms every time). To wait for rendering, wrap your script: "
    "browse(args=[\"eval\", \"(async () => { await new Promise(r=>setTimeout(r,900)); "
    "return (JSON.stringify({rows: document.querySelectorAll('[data-testid=\\\"row\\\"]').length})); "
    "})()\"]) — the final value expression MUST be `return (...)`, otherwise you get "
    "undefined. Do NOT retry the same unwrapped script with different delays. "
    "goto always resets the window to 1280×900. For mobile: goto first, then "
    "browse(args=[\"viewport\",\"390\",\"844\"]), then screenshot. "
    "After screenshot, pixels inject into the next turn. "
    "Looking-only roles (CEO) do not stamp. "
    "For H5/canvas games, evidence roles prefer game_run_case after goto "
    "(MAIN VERIFY: game_run_case_main). "
    "Example: browse(args=[\"goto\",\"http://127.0.0.1:3000\"]) then "
    "browse(args=[\"snapshot\",\"-i\"]). If goto/eval keep timing out, "
    "call browse(args=[\"restart\"]) to close the session first. "
    "On success, evidence roles issue a browse_e2e attestation. Your "
    "worktree UI checks use this tool. Milestone VERIFY / full-site MAIN "
    "QA: use browse_main. CEO looking at MAIN may also use browse_main.",
    requires_workspace=True,
    security_level="shell",
)
async def browse_tool(
    params: BrowseParams, agent_id: str, workspace: str
) -> ToolResult:
    argv = _parse_argv(params)
    if argv:
        from hiveweave.services.eval_seal import sealed_browse_argv_deny

        seal_deny = sealed_browse_argv_deny(workspace, argv)
        if seal_deny:
            log.warning(
                "browse.eval_sealed",
                agent_id=agent_id,
                argv_preview=" ".join(argv)[:120],
            )
            return ToolResult.blocked_err(seal_deny, sealed_by="eval_seal")

    if not resolve_browse_bin():
        return ToolResult.err(browse_missing_bin_hint())

    if not argv:
        return ToolResult.err(
            'browse requires args or command. Example: '
            'args=["goto","http://127.0.0.1:3000"]'
        )
    # Advisory, NOT a gate. The CLI runs only ``argv[0]`` and silently drops the
    # rest, so a later subcommand token is worth flagging — but a *legitimate*
    # single command whose argument happens to be a command word (e.g.
    # ``cookies set --domain x``, ``keyboard type hello``, ``set viewport 390 844``)
    # must still run; `_multi_subcommand_tokens` excludes those two-level forms via
    # ``_AB_TWO_LEVEL_COMMANDS``. Execution stays byte-for-byte identical; the hint
    # is appended to the success text (see ``multi_subcommand_note``), which also
    # restores reachability of the cookies/profile soft guard below.
    extra_subs = _multi_subcommand_tokens(argv)
    multi_subcommand_note = (
        "\n\n" + MULTI_SUBCOMMAND_HINT.format(extra=", ".join(extra_subs))
        if extra_subs
        else ""
    )
    argv = ensure_screenshot_argv(argv, agent_id)

    if _is_viewport_command(argv):
        dims = parse_viewport_args(_viewport_rest(argv))
        if dims is None:
            return ToolResult.err(VIEWPORT_USAGE)

    # Soft guard: discourage attaching to the operator's daily profile URLs
    # that look like credential harvesting — still allow localhost / file / http(s).
    joined = " ".join(argv).lower()
    cred_tokens = ("cookies set", "cookies import", "--restore", "--profile", "--state")
    if any(tok in joined for tok in cred_tokens) and "--domain" not in joined:
        return ToolResult.err(
            "Cookie/profile attach commands (cookies set/import, --restore, "
            "--profile, --state) are blocked for agents without an explicit "
            "--domain. Import cookies manually, or pass an explicit --domain."
        )

    head = _subcommand_of(argv)
    # Normalize through the alias table so `wait_for`/`waitfor` count as the
    # intentionally long-lived `wait` (the raw head is used elsewhere).
    head_norm = _HEAD_ALIASES.get(head, head)
    is_restart = head in ("restart", "reset")
    if is_restart:
        # Hard-recycle instead of the CLI `close` — a wedged daemon ignores or
        # hangs on close, so restart must not depend on it. The next browse
        # command respawns a fresh session.
        recycle_note = await _hard_recycle_browser()
        return ToolResult.ok(
            f"{BROWSE_RESTART_OK} [{recycle_note}]{multi_subcommand_note}"
        )
    try:
        code, stdout, stderr = await browse_exec(
            argv, workspace, timeout_sec=params.timeout_sec or 60, agent_id=agent_id
        )
    except FileNotFoundError:
        return ToolResult.err(browse_missing_bin_hint())
    except OSError as e:
        return ToolResult.err(f"browse spawn failed: {e}")

    if code != 0:
        parts = [f"browse exit={code}: {' '.join(argv)}"]
        if stdout:
            parts.append(stdout[-4000:])
        if stderr:
            parts.append(f"stderr:\n{stderr[-2000:]}")
        err = "\n".join(parts)
        if code == -1 and head_norm != "wait":
            # Timeout usually means a wedged daemon — recycle so the next
            # command starts fresh instead of looping on timeouts. `wait` is
            # intentionally long-lived, so it keeps the plain hint.
            await _hard_recycle_browser()
            err = (
                f"{err}\nBrowser session hard-recycled. "
                "Retry the command — the next call starts a fresh browser."
            )
        elif code == -1 and BROWSE_RESTART_HINT not in err:
            err = f"{err}\n{BROWSE_RESTART_HINT}"
        # s3-clone_06 #9：agent 惯用的 `await new Promise(r=>setTimeout(r,N)); …`
        # 在 agent-browser 的 eval 里是**确定性 SyntaxError**（非 async 作用域），
        # 每次 75–200ms 就失败，Agent 却当 flake 反复重试（本项目 ≥4 次，挡住
        # M5 的 E2E 取证）。这里给出**可直接复制的改写**，不静默重写脚本
        # （静默翻译是坑，见 _map_unix_to_pwsh 退役注）。
        _await_fix = _top_level_await_rewrite(argv, stderr)
        if _await_fix:
            err = f"{err}\n{_await_fix}"
        return ToolResult.err(err)

    viewport_note = ""
    if head in _GOTO_HEADS:
        _ok, viewport_note = await _apply_default_viewport(
            workspace, agent_id, params.timeout_sec or 60
        )
    elif _is_viewport_command(argv):
        dims = parse_viewport_args(_viewport_rest(argv))
        if dims:
            w, h, scale = dims
            scale_bit = f" scale={scale}" if scale else ""
            viewport_note = (
                f"viewport is now {w}×{h}{scale_bit}. "
                f"The next goto resets to {DEFAULT_VIEWPORT[0]}×{DEFAULT_VIEWPORT[1]}; "
                "set viewport AFTER goto for mobile checks."
            )

    out = stdout or "(no output)"
    if stderr:
        out = f"{out}\n--- stderr ---\n{stderr}"
    if viewport_note:
        out = f"{out}\n[{viewport_note}]"
    # Advisory (never a rejection): appended to every success return below.
    out = f"{out}{multi_subcommand_note}"

    if _is_viewport_command(argv):
        return ToolResult.ok(out)

    extra_fields: dict[str, Any] = {}
    screenshot_abs: str | None = None
    img = None
    shot_path = None
    shot_rel = _screenshot_path_from_argv(argv)
    if shot_rel:
        from hiveweave.services.vision import (
            load_image_for_llm,
            resolve_screenshot_path,
        )

        shot_path = resolve_screenshot_path(workspace, shot_rel)
        # Only trust a path that actually exists on disk — do not hand the
        # attestation a guessed absolute path before is_file() has passed
        # (that used to mint "fake success" browse_e2e stamps on missing PNGs).
        shot_exists = shot_path is not None and shot_path.is_file()
        img = load_image_for_llm(shot_path) if (shot_path is not None and shot_exists) else None
        if shot_path and shot_exists:
            screenshot_abs = str(shot_path)

    core_interaction = head in ("js", "eval", "evaluate")
    look_only = await agent_is_look_only_browser(agent_id)
    console_count = 0
    console_note = ""
    console_suffix = ""
    if look_only:
        attest_note = (
            "\n\n[look-only] No browse_e2e stamp — looking at the product "
            "is not test evidence. Formal VERIFY stays with QA.\n"
        )
    else:
        # Console capture BEFORE stamping: feeds the attestation's
        # console_errors and the [console] result section. Read-then-clear
        # gives per-command deltas; late async page errors surface on the
        # next command's read. Skipped where it is meaningless or
        # self-defeating: console/errors (the agent is reading the buffer
        # itself — capture would eat what they asked for) and close
        # (quit/exit/restart aliases — the buffer dies with the session).
        if head_norm == "close":
            # This agent's daemon session dies with close (quit/exit aliases
            # included): its errors buffer is gone, so the pageerror seen-text
            # ledger must reset or a recurring error would be suppressed.
            _reset_pageerror_tracker(agent_id)
        if head_norm not in ("console", "errors", "close"):
            console_count, console_note = await capture_browser_console(
                workspace, agent_id
            )
            console_suffix = f"\n{console_note}" if console_note else ""
        attest_note = await issue_browse_e2e_attestation(
            agent_id=agent_id,
            workspace=workspace,
            argv=argv,
            stdout=out,
            task_id=params.task_id,
            core_interaction=core_interaction,
            screenshot_path=screenshot_abs,
            console_errors=console_count,
        )
        if "[browse_e2e REJECTED]" in attest_note:
            # The buffer was already read (and cleared) for the count, so the
            # captured text must not be dropped with the rejected evidence —
            # the agent may be debugging exactly why VERIFY got rejected.
            return ToolResult.err(attest_note.strip() + console_suffix)

    # 大快照短契约化 —— attestation 先按全量 stdout 出证（stdout_hash
    # 完整性），返回文本再收短契约；<50KB 的快照原样返回。
    if head == "snapshot":
        out = _contract_snapshot_output(out, agent_id, workspace)

    if shot_rel:
        if img and screenshot_abs:
            extra_fields["images"] = [img]
            extra_fields["screenshot_path"] = screenshot_abs
            # NOTE: tool_exec drops extra fields before the next LLM round —
            # keep the path in the text so the model can re-take or optionally
            # call assert_visual / look_at_image.
            shot_display = _workspace_rel_shot_display(
                workspace, shot_rel, shot_path
            )
            out = (
                f"{out}{attest_note}\n"
                + screenshot_followup_text(shot_display, look_only=look_only)
                + console_suffix
            )
            return ToolResult.ok(out, **extra_fields)

        shot_display = _workspace_rel_shot_display(
            workspace, shot_rel, shot_path
        )
        missing = shot_path is None or not Path(shot_path).is_file()
        if missing:
            return ToolResult.err(
                f"Screenshot file missing at {shot_display}. "
                + _screenshot_missing_diagnostic(workspace, shot_rel)
            )
        fail_hint = "re-take the screenshot; the file path is in this result."
        out = (
            f"{out}{attest_note}\n"
            "[VISION] Screenshot file could not be loaded into multimodal "
            f"context (path={shot_display}). Re-take screenshot using "
            f"{shot_display}; {fail_hint}"
            + console_suffix
        )
        return ToolResult.ok(out)

    return ToolResult.ok(out + attest_note + console_suffix)


@tool(
    "browse_main",
    "Drive Chromium at the PROJECT ROOT (shared MAIN), not your worktree. "
    "Same params as browse. QA: milestone VERIFY / full-site so browse_e2e "
    "stamps MAIN HEAD. CEO: look at the shipped product on MAIN (not a "
    "test duty). goto resets viewport to 1280×900; viewport AFTER goto "
    "for mobile. Module visual in your slice stays on browse. "
    "Same EVAL CONTRACT as browse: js/eval runs in a NON-async scope, so "
    "top-level `await` is a SyntaxError — wrap in (async () => { ... return "
    "(...); })() instead of retrying. "
    "Platform does not rewrite browse cwd.",
    requires_workspace=True,
    security_level="shell",
)
async def browse_main_tool(
    params: BrowseParams, agent_id: str, workspace: str
) -> ToolResult:
    from hiveweave.tools.bash import _with_cwd_note, resolve_project_main_cwd
    from hiveweave.tools.helpers import get_project_id

    project_id = await get_project_id(agent_id)
    main_ws, err = await resolve_project_main_cwd(project_id)
    if not main_ws:
        return ToolResult.err(err)
    result = await browse_tool(params, agent_id, main_ws)
    return _with_cwd_note(result, "\n\n[cwd=project root]")


class AssertVisualParams(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    screenshot_path: str = Field(
        ...,
        alias="screenshotPath",
        description=(
            "Path to the PNG/JPEG produced by browse screenshot. Copy it from "
            "the browse tool result text after 'Screenshot saved at:' — do not "
            "guess the path."
        ),
        json_schema_extra={"aliases": ["screenshotPath", "screenshot_path", "path"]},
    )
    observed: str = Field(
        ...,
        description=(
            "What you SEE in the image pixels (UI state, text, layout, errors). "
            f"Min {_VISUAL_OBSERVED_MIN} chars. Path-only or 'looks fine' is rejected."
        ),
    )
    verdict: Literal["pass", "fail"] = Field(
        ...,
        description="pass if the screenshot satisfies the criterion; else fail.",
    )
    criteria: str | None = Field(
        default=None,
        description="Optional acceptance criterion / expected UI state this check covers.",
    )
    task_id: str | None = Field(
        default=None,
        alias="taskId",
        description="Optional task id to bind visual_check attestation.",
        json_schema_extra={"aliases": ["taskId", "task_id"]},
    )


@tool(
    "assert_visual",
    "Optional stamp: record a pixel-grounded UI assertion AFTER "
    "browse(screenshot). Describe what you SEE, then verdict=pass|fail. "
    "Creates a visual_check attestation if you want one — screenshots "
    "already inject into chat, this is not a seeing ritual.",
    requires_workspace=True,
    security_level="standard",
)
async def assert_visual_tool(
    params: AssertVisualParams, agent_id: str, workspace: str
) -> ToolResult:
    from hiveweave.services.vision import load_image_for_llm, resolve_screenshot_path

    observed = (params.observed or "").strip()
    if len(observed) < _VISUAL_OBSERVED_MIN:
        return ToolResult.err(
            f"assert_visual.observed must be >= {_VISUAL_OBSERVED_MIN} chars "
            "describing what you SEE in the image (not the file path). "
            "Example: 'Level select shows 3 cards; Start button bottom-right; "
            "no console-error overlay.'"
        )

    orig_ws = workspace
    shot = resolve_screenshot_path(workspace, params.screenshot_path)
    if shot is None:
        try:
            from hiveweave.tools.bash import resolve_project_main_cwd
            from hiveweave.tools.helpers import get_project_id

            project_id = await get_project_id(agent_id)
            main_ws, _err = await resolve_project_main_cwd(project_id)
            if main_ws:
                shot = resolve_screenshot_path(main_ws, params.screenshot_path)
                if shot is not None:
                    workspace = main_ws
        except Exception:
            pass
    if shot is None and orig_ws and orig_ws != workspace:
        shot = resolve_screenshot_path(orig_ws, params.screenshot_path)
    if shot is None:
        return ToolResult.err(
            f"Screenshot path rejected or outside workspace: "
            f"{params.screenshot_path!r}. Use a path under MAIN / your "
            f"worktree (e.g. evidence/flow.png)."
        )
    if not shot.is_file():
        return ToolResult.err(
            f"Screenshot not found: {params.screenshot_path!r}. "
            "Re-run browse(args=[\"screenshot\", \"evidence/...png\"]) first."
        )

    if _is_path_stub_observed(observed, str(shot)) or _is_path_stub_observed(
        observed, params.screenshot_path
    ):
        return ToolResult.err(
            "assert_visual.observed looks like a path stub. Describe "
            "visible UI content (labels, layout, errors) from the image pixels — "
            "not the file path."
        )

    img = load_image_for_llm(shot)
    if img is None:
        return ToolResult.err(
            f"Could not load screenshot for vision context: {shot}. "
            "File missing, not an image, or exceeds size cap."
        )

    attest_note = ""
    att_id = None
    console_note = ""
    try:
        from hiveweave.services.attestation import (
            VISUAL_CHECK_KIND,
            attestation_service,
            hash_stdout,
        )
        from hiveweave.tools.helpers import get_project_id

        project_id = await get_project_id(agent_id)
        if project_id:
            task_id, bind_note = await _resolve_task_id(
                project_id, agent_id, params.task_id
            )
            # TEST18 P0-2: 绑定失败（多 open VERIFY 等）时拼 note 且不创建
            # 未绑定 attestation — 否则 LLM 看到 [attestation_id=...] 以为
            # 证据已录，approve 时 baseline gate 按 task_id 查不到，白浪费一轮。
            if not task_id and bind_note:
                return ToolResult.ok(
                    f"\n[visual_check NOT ISSUED] 未绑定任务，不生成证据。{bind_note}",
                    att_id=None,
                )
            # TEST18 P0-2: VERIFY 任务的 visual_check 证据同 browse_e2e —
            # 必须在 main 工作区执行，否则拒发（baseline gate 的 kind 查询
            # 含 visual_check，留这个旁路等于白堵）。
            if task_id:
                from hiveweave.services.task import TaskService
                from hiveweave.services.worktree_review import (
                    project_main_workspace,
                )
                from hiveweave.tools.bash import (
                    _is_same_workspace,
                    _task_needs_main_workspace,
                )

                try:
                    _task = await TaskService().get_task(project_id, task_id)
                except Exception as e:
                    return ToolResult.err(
                        "[visual_check REJECTED] cannot load bound task "
                        f"for MAIN check: {e}"
                        + (bind_note or "")
                    )
                if _task is None:
                    return ToolResult.err(
                        "[visual_check REJECTED] bound task not found."
                        + (bind_note or "")
                    )
                if _task_needs_main_workspace(_task):
                    try:
                        _main_ws = await project_main_workspace(project_id)
                    except Exception as e:
                        return ToolResult.err(
                            "[visual_check REJECTED] cannot resolve MAIN: "
                            f"{e}"
                            + (bind_note or "")
                        )
                    if not _main_ws:
                        return ToolResult.err(
                            "[visual_check REJECTED] cannot resolve MAIN. "
                            "Take the screenshot with browse_main "
                            "(project root)."
                            + (bind_note or "")
                        )
                    if not workspace or not _is_same_workspace(
                        workspace, _main_ws
                    ):
                        return ToolResult.err(
                            "[visual_check REJECTED] VERIFY "
                            "UI evidence must run on MAIN. Take the "
                            "screenshot with browse_main (project root), "
                            "not browse (your worktree)."
                            + (bind_note or "")
                        )
            # Console capture for the visual_check stamp: same read-then-clear
            # delta semantics as browse_tool. The preceding browse command
            # already consumed its share, so this counts page errors fired
            # since the screenshot — and stays honest (fail-open note) when
            # the CLI cannot be read. Never raises (fail-open inside).
            console_count, console_note = await capture_browser_console(
                workspace, agent_id
            )
            commit = await _maybe_git_commit(workspace or "")
            payload = {
                "kind": VISUAL_CHECK_KIND,
                "screenshot_path": str(shot),
                "observed": observed,
                "verdict": params.verdict,
                "criteria": (params.criteria or "").strip() or None,
            }
            import json as _json

            blob = _json.dumps(payload, ensure_ascii=False, sort_keys=True)
            att_id = await attestation_service.create(
                project_id,
                agent_id=agent_id,
                kind=VISUAL_CHECK_KIND,
                tool_call_id=str(uuid.uuid4()),
                task_id=task_id,
                command_or_url=(
                    f"assert_visual:{params.verdict}:{shot.name}"
                )[:500],
                exit_code=0 if params.verdict == "pass" else 1,
                workspace=workspace or None,
                commit=commit,
                stdout_hash=hash_stdout(blob),
                stdout=blob,
                artifact_hashes={"screenshot_path": str(shot)},
                console_errors=max(0, int(console_count or 0)),
            )
            attest_note = (
                f"\n[attestation_id={att_id} kind={VISUAL_CHECK_KIND} "
                f"verdict={params.verdict}]"
            )
    except Exception as e:
        # The console buffer was already read (and possibly cleared) for the
        # count before the stamp failed — do not drop the captured text with
        # the exception (N-5): it may be the only trace of those errors.
        msg = f"assert_visual attestation failed: {e}"
        if console_note:
            msg = f"{msg}\n{console_note}"
        return ToolResult.err(msg)

    out = (
        f"Visual check recorded: verdict={params.verdict}.\n"
        f"screenshot={shot}\n"
        f"observed={observed[:500]}"
        f"{attest_note}\n"
        "[VISION] Image re-attached — confirm your observation still matches "
        "the pixels before submit_task."
    )
    if console_note:
        out = f"{out}\n{console_note}"
    return ToolResult.ok(
        out,
        images=[img],
        screenshot_path=str(shot),
        attestation_id=att_id,
        verdict=params.verdict,
    )
