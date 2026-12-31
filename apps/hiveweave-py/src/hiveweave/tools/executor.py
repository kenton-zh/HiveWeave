"""ToolExecutor — permission gating + tool dispatch + output truncation.

契约 02: 工具执行器 — 主分发器
- 接收 tool_name + tool_args，执行对应工具
- 执行前检查权限（PermissionService.evaluate → allow/deny/ask）
- ask → ApprovalService.request_permission（120s 超时）
- 工具输出截断（> 2000 行或 50KB 存临时文件，返回 head+tail 预览）
- 错误处理：工具异常不崩溃，返回 "Error: ..." 字符串
- 临时文件保留 7 天（.hiveweave/tool_outputs/<agent>_<ts>_<tool>.txt）
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import threading
import time
from pathlib import Path
from typing import Any

import structlog

from hiveweave.db import meta as meta_db
from hiveweave.services.approval import (
    ApprovalService, PermissionRejected, PermissionTimeout,
)
from hiveweave.services.charter import CharterService
from hiveweave.services.health_notice import (
    KIND_ORG_ESCALATION,
    KIND_SELF_REPEAT,
    KIND_SHARED_FIX,
    deliver_notice,
)
from hiveweave.services.inbox import InboxService
from hiveweave.services.org import OrgService
from hiveweave.services.permission import PermissionService
from hiveweave.services.roster import RosterService
from hiveweave.services.skill_registry import SkillRegistryService
from hiveweave.services.template import TemplateService
# B6 契约单源化（缺口 19）：四个重灾工具的描述常量与 pydantic 参数模型
# 直接 import —— 手写层条目只保留「优先级壳」，文本与字段全部单源。
# ⚠ 这些模块不能反过来在模块级 import executor（tools/__init__ 先于本文件
# 完成 bash→executor 的导入链，见仓库 AGENTS.md「File size / split discipline」
# 同款循环导入纪律）；现状 question/org_tools/tasks.submit 均不反向依赖。
from hiveweave.tools.bash import (
    BASH_MAIN_TOOL_DESCRIPTION,
    BASH_TOOL_DESCRIPTION,
    PWSH_COMMAND_DESCRIPTION,
    PWSH_MAIN_TOOL_DESCRIPTION,
    PWSH_TOOL_DESCRIPTION,
    TOOL_DEFAULT_TIMEOUT_MS,
    BashParams,
)
from hiveweave.tools.base import ToolDef
from hiveweave.services.tasks.acceptance_rules import RULE_SCHEMA
from hiveweave.services.tasks.workspace_policy import WORKSPACE_MODE_SCHEMA
from hiveweave.tools.workspace_policy_tools import DESCRIPTION as WORKSPACE_POLICY_DESCRIPTION, ManageWorkspacePolicyParams
from hiveweave.tools.workspace_files import WORKSPACE_FILE_DESCRIPTION, WorkspaceFileParams
from hiveweave.tools.acceptance_tools import DESCRIPTION as ACCEPTANCE_DESCRIPTION
from hiveweave.tools.org_tools import (
    DISMISS_AGENT_TOOL_DESCRIPTION,
    DismissAgentParams,
)
from hiveweave.tools.question import QUESTION_TOOL_DESCRIPTION, QuestionParams
from hiveweave.tools.review import execute_review, ReviewLLMCallback
from hiveweave.tools.tasks.submit import (
    SUBMIT_TASK_TOOL_DESCRIPTION,
    SubmitTaskParams,
)

log = structlog.get_logger(__name__)

# ── Constants (契约 02) ────────────────────────────────────

TOOL_OUTPUT_MAX_LINES = 2000
TOOL_OUTPUT_MAX_BYTES = 50_000
TOOL_OUTPUT_RETENTION_DAYS = 7
TOOL_OUTPUT_FILE_MAX_BYTES = 10 * 1024 * 1024  # 10MB

APPROVAL_TIMEOUT_S = 120

# Tool name regex for filename sanitization (non-alphanumeric → "_")
_SAFE_NAME_RE = re.compile(r"[^a-zA-Z0-9_-]")


def _schema_fields_from_pydantic(model: type[Any]) -> dict:
    """B6 契约单源化（缺口 19）：从 @tool 的 pydantic 参数模型派生
    ``TOOL_PARAM_SCHEMAS`` 条目的 ``{properties, required}``。

    手写层不再手写任何字段 —— pydantic 模型是参数契约的唯一 owner。本
    helper 复用 :meth:`ToolDef.to_llm_schema`（与「无手写条目」时的回退
    路径同一套派生，property 键取 camelCase 正名），并把 to_llm_schema
    丢掉的原始模型约束（``items`` / ``minimum`` / ``maximum``）从
    ``model_json_schema`` 合并回来 —— 切 owner 不许丢信息（B6 红线）。
    ``aliases`` 保留在条目里：``validate_tool_args`` 的别名解析消费它，
    ``get_tool_schema_for_llm`` 发给 LLM 前才剥除。``description`` 不经
    此 helper —— 一律由工具模块的 ``*_TOOL_DESCRIPTION`` 常量提供。
    """
    # ToolDef 只用 params_model 派生 schema；execute_fn 传 None 即可。
    td = ToolDef(
        name=model.__name__,
        description="",
        params_model=model,
        execute_fn=None,  # type: ignore[arg-type]
    )
    llm = td.to_llm_schema()
    raw_props = model.model_json_schema().get("properties", {})
    props: dict = {}
    # to_llm_schema 按 model_fields 顺序产出 property，一一对应；长度守卫
    # 防 base 实现未来跳字段时 zip 静默错位（导入期 loud-fail 优于错位）。
    if len(model.model_fields) != len(llm["properties"]):
        raise ValueError(
            f"_schema_fields_from_pydantic({model.__name__}): to_llm_schema "
            f"产出 {len(llm['properties'])} 个 property ≠ "
            f"{len(model.model_fields)} 个字段 —— base.ToolDef 派生面变了，"
            "先修对齐再单源化"
        )
    for (field_name, info), (public_name, prop) in zip(
        model.model_fields.items(), llm["properties"].items(), strict=True
    ):
        # json_schema_extra["llm_name"] = 模型侧显式正名：当别名里有
        # camelCase 拼写（timeoutMs/commitSha）时 base._llm_prop_name 会把
        # 键选成它，与手写层历史键（timeout/commit）漂移 —— 由模型自己声明。
        extra = info.json_schema_extra
        key = extra["llm_name"] if isinstance(extra, dict) and isinstance(
            extra.get("llm_name"), str
        ) else public_name
        # model_json_schema 默认按 Field.alias 键（camelCase），字段名兜底。
        raw = raw_props.get(field_name) or raw_props.get(key) or {}
        if "anyOf" in raw:  # Optional[X]：约束在非 null 分支里
            raw = next((b for b in raw["anyOf"] if b.get("type") != "null"), {})
        merged = dict(prop)
        # raw pydantic schema 是类型权威：base._json_type_from_py 对 PEP-604
        # 的 `X | None`（types.UnionType）有 unwrap 缺口，Optional 字段会错落
        # "string" 兜底 —— 手写层历来的 boolean/array/object 类型以此恢复。
        if raw.get("type"):
            merged["type"] = raw["type"]
        for constraint in ("items", "minimum", "maximum"):
            if constraint in raw and constraint not in merged:
                merged[constraint] = raw[constraint]
        props[key] = merged
    return {"properties": props, "required": list(llm.get("required") or [])}


# 四个先行工具的字段派生结果（每模型只算一次；条目按需取键）。
_BASH_FIELDS = _schema_fields_from_pydantic(BashParams)
_QUESTION_FIELDS = _schema_fields_from_pydantic(QuestionParams)
_DISMISS_FIELDS = _schema_fields_from_pydantic(DismissAgentParams)
_SUBMIT_FIELDS = _schema_fields_from_pydantic(SubmitTaskParams)
from hiveweave.tools.wait_tools import WAIT_ON_TOOL_DESCRIPTION, WaitOnParams
_WAIT_ON_FIELDS = _schema_fields_from_pydantic(WaitOnParams)


# ── Tool parameter schemas ──────────────────────────────────
# Centralized JSON Schema definitions for every tool. Used for:
# 1. Sending to LLM (so it knows correct parameter names — no more guessing)
# 2. Validating LLM args before execution (auto-generate helpful errors)
# 3. Accepting multiple parameter name aliases (Python arg_name in "aliases")
#
# Description style (DSH contract, not a lecture): what it does; invariants;
# failure markers; output shape; next action on the long path; what not to do.
# Cross-call workflow lives in role prompts. Hive wakes via
# [BASH|SUBAGENT DONE/FAILED] (+ [SUBAGENT DONE_TRUNCATED] = child cut off by
# the turn budget, output unverified) — do not document job_output.

TOOL_PARAM_SCHEMAS: dict[str, dict] = {
    "bash": {
        # B6 契约单源（缺口 19）：description = bash.py 常量，字段 = pydantic
        # 派生。条目本身保留以维持「手写层优先」的 LLM 可见面机制。
        "description": BASH_TOOL_DESCRIPTION,
        "properties": _BASH_FIELDS["properties"],
        "required": _BASH_FIELDS["required"],
    },
    "python_script": {
        "description": (
            "Run Python code in your workspace (first-class tool). "
            "Provide 'script' (source) or 'scriptPath' (workspace-relative "
            ".py file); either suffices. Runs in a fresh process using the "
            "project .venv interpreter when available. cwd = workspace. "
            "Runs from a temp file (no `-c` quoting issues). "
            "Check Exit code / error on every result (0 = ok). "
            "Long output truncated to head+tail. "
            "Use for data munging / one-off logic / scripted automation. "
            "Background/off-turn execution is NOT supported — for "
            "long-running work use bash(background=true). "
            f"Set timeout ms (5s–10min, default {TOOL_DEFAULT_TIMEOUT_MS['python_script']}) for heavy loops."
        ),
        "properties": {
            "script": {
                "type": "string",
                "aliases": ["code"],
                "description": "Python source to run (multi-line OK). Mutually exclusive with scriptPath; either suffices. If both given, script wins.",
            },
            "scriptPath": {
                "type": "string",
                "aliases": ["script_path", "path", "file"],
                "description": "Workspace-relative path to an existing .py file.",
            },
            "timeout": {
                "type": "integer",
                "aliases": ["timeout_ms", "timeoutMs"],
                "description": f"Timeout ms (5s–10min). Default {TOOL_DEFAULT_TIMEOUT_MS['python_script']} (2 min). Values 1-600 treated as seconds.",
            },
        },
        "required": [],
    },
    "browse": {
        "description": (
            "Drive Chromium via agent-browser CLI. Typical: "
            "goto URL → snapshot -i → click @eN → screenshot. "
            "Click reliability: if native click triggers no UI change "
            "(cross-instance flaky), use eval to run JS el.click() — "
            "the productized E12 fallback, e.g. "
            "browse eval \"document.querySelector('x').click();\". "
            "goto always resets viewport to 1280×900. Mobile: "
            "viewport 390 844 AFTER goto, then screenshot. "
            "After screenshot, pixels inject into the next turn. "
            "Browser console/page errors are auto-captured after each "
            "command — appended as a [console] section in the result and "
            "counted in the browse_e2e attestation's console_errors; read "
            "it before blaming the DOM probe. "
            "Do not assume screenshot.png at repo root or agent-browser/tmp. "
            "CEO looking at the product does not stamp. "
            "Stays in YOUR workspace. Milestone VERIFY / full-site MAIN QA "
            "(and CEO looking at MAIN): use browse_main."
        ),
        "properties": {
            "args": {
                "type": "array",
                "items": {"type": "string"},
                "description": 'CLI argv, e.g. ["goto","http://127.0.0.1:3000"], ["viewport","390","844"], ["snapshot","-i"], ["screenshot","evidence/bug.png"]. Chromium flags go BEFORE the subcommand via ["--args","<flags,comma-sep>",...] (cold-start; use after a ["restart"] for a hot-fixed page). If goto/eval keep timing out, call ["restart"] first.',
            },
            "command": {
                "type": "string",
                "aliases": ["cmd"],
                "description": "Alternative to args: space-separated subcommand string.",
            },
            "timeoutSec": {
                "type": "integer",
                "aliases": ["timeout_sec", "timeout"],
                "description": "Timeout in seconds (default 60, max 300).",
            },
            "taskId": {
                "type": "string",
                "aliases": ["task_id"],
                "description": "Bind browse_e2e to this task.",
            },
        },
        "required": [],
    },
    "assert_visual": {
        "description": (
            "Optional stamp: record a pixel-grounded UI assertion AFTER "
            "browse(screenshot). Creates a visual_check row if you want one — "
            "screenshots already inject into chat, this is not a seeing ritual."
        ),
        "properties": {
            "screenshotPath": {
                "type": "string",
                "aliases": ["screenshot_path", "path"],
                "description": (
                    "Path to the PNG produced by browse screenshot. Copy it "
                    "verbatim from the browse result text after 'Screenshot "
                    "saved at:' — do not guess the path."
                ),
            },
            "observed": {
                "type": "string",
                "description": (
                    "What you see in the image pixels (>=40 chars). "
                    "Not the file path."
                ),
            },
            "verdict": {
                "type": "string",
                "enum": ["pass", "fail"],
                "description": "pass if criterion met; else fail.",
            },
            "criteria": {
                "type": "string",
                "description": "Optional acceptance criterion this check covers.",
            },
            "taskId": {
                "type": "string",
                "aliases": ["task_id"],
                "description": "Optional task id to bind attestation.",
            },
        },
        "required": ["screenshotPath", "observed", "verdict"],
    },
    "look_at_image": {
        "description": (
            "Optional one-shot: ask a vision-capable model about a workspace "
            "image (dedicated vision slot, else management chat model). "
            "Does not replace screenshots already in chat. "
            "To inspect another agent's PNG, pass attestation_id."
        ),
        "properties": {
            "image_path": {
                "type": "string",
                "aliases": ["path", "file", "screenshot", "image"],
                "description": (
                    "Image path (PNG/JPEG/GIF/WebP/BMP), workspace-relative or "
                    "absolute under the workspace, ≤2MB. Optional if "
                    "attestation_id is set."
                ),
            },
            "attestation_id": {
                "type": "string",
                "aliases": ["attestationId", "att_id"],
                "description": (
                    "tool_attestations id whose artifact_hashes.screenshot_path "
                    "points at the PNG (cross-worktree). Prefer this over "
                    "copying another agent's absolute path."
                ),
            },
            "prompt": {
                "type": "string",
                "aliases": ["question", "query", "instruction"],
                "description": (
                    "What the vision model should look for and how to answer."
                ),
            },
        },
        "required": ["prompt"],
    },
    "generate_image": {
        "description": (
            "Generate a PNG via Seedream (text-to-image) under the workspace. "
            "Requires SOURCE_WRITE AND a configured image-gen model under "
            "Settings → 模型配置 → 生图模型配置; if not configured the call "
            "errors out. Always outputs PNG; pass output_path to control the "
            "save location."
        ),
        "properties": {
            "prompt": {
                "type": "string",
                "aliases": ["text", "description"],
                "description": "Text prompt describing the image to generate.",
            },
            "size": {
                "type": "string",
                "description": 'Output size: "2K", "4K", or WxH. Default 2K.',
            },
            "output_path": {
                "type": "string",
                "aliases": ["path", "file", "save_as"],
                "description": (
                    "Optional workspace-relative save path "
                    "(default .hiveweave/generated/...)."
                ),
            },
            "watermark": {
                "type": "boolean",
                "description": "Add AI watermark (default false).",
            },
        },
        "required": ["prompt"],
    },
    "game_run_case": {
        "description": (
            "H5/canvas game harness runner. FIRST browse(goto) the game URL "
            "WITH ?hw_test=1 so the harness exposes window.__HW_TEST__. Then "
            "probe → list → run(caseId). run() executes window.__HW_TEST__, "
            "screenshots canvas, returns codePass + detail + metrics + "
            "visionCriteria (structured fields shown verbatim on both pass "
            "and fail; no need to raw-eval __HW_TEST__.run() to read metrics); "
            "then assert_visual. No harness (probe=observe-only) → do not claim "
            "gameplay pass. Never attempt realtime AI play of action games."
        ),
        "properties": {
            "action": {
                "type": "string",
                "enum": ["probe", "list", "run"],
                "description": "probe | list | run",
            },
            "caseId": {
                "type": "string",
                "aliases": ["case_id", "id"],
                "description": "Required for action=run.",
            },
            "screenshotPath": {
                "type": "string",
                "aliases": ["screenshot_path"],
                "description": "Screenshot output path after run.",
            },
            "screenshotSelector": {
                "type": "string",
                "aliases": ["selector"],
                "description": "CSS selector (default canvas).",
            },
            "timeoutSec": {
                "type": "integer",
                "aliases": ["timeout_sec", "timeout"],
                "description": "Per-step timeout seconds (default 90).",
            },
            "taskId": {
                "type": "string",
                "aliases": ["task_id"],
                "description": "Optional task id for attestation.",
            },
        },
        "required": ["action"],
    },
    "run_command": {
        "description": (
            "Execute a command and return stdout/stderr, like bash but with "
            "an explicit cwd. Check `Exit code: N`. Prefer bash unless you "
            "need a working directory other than the workspace root."
        ),
        "properties": {
            "command": {"type": "string", "aliases": ["cmd", "run"]},
            "cwd": {"type": "string", "description": "Working directory (relative to workspace). Default: workspace root."},
            "timeout": {"type": "integer", "aliases": ["timeout_ms", "timeoutMs"],
                        "description": "Timeout in milliseconds. Default: 120000 (2 min). Max: 600000 (10 min). Values 1-600 are treated as seconds."},
            "taskId": {"type": "string", "aliases": ["task_id"],
                        "description": "Optional task id to bind test_run attestation."},
            "testEvidence": {"type": "boolean", "aliases": ["test_evidence"],
                        "description": "Declare this command as test evidence: ALWAYS issue a test_run attestation (exit 0 = green) regardless of command text. Use for custom validation scripts whose names don't match test_/verify_/check_ patterns. Command+output are recorded for reviewer inspection."},
        },
        "required": ["command"],
    },
    # F12（平台修复计划 2026-08-30）：跨仓补丁交付通道 — 正式渠道代替
    # 「写补丁文件放那儿」人肉通路。
    "deliver_patch": {
        "description": (
            "Deliver a cross-repo patch through the official channel. The "
            "sandbox forbids writing platform repos directly; this tool "
            "hands your patch (inline diff or file path) to an authorized "
            "party with reason and persists it under "
            ".hiveweave/patch-deliveries/ for review and application."
        ),
        "properties": {
            "diff": {
                "type": "string",
                "aliases": ["patch", "diff_content", "content"],
                "description": "The patch/diff content (unified diff) being delivered. Required if filePath is not provided.",
            },
            "filePath": {
                "type": "string",
                "aliases": ["patch_file", "file", "path"],
                "description": "Path (relative to your workspace) of an existing patch file to deliver.",
            },
            "targetRepo": {
                "type": "string",
                "aliases": ["target_repo", "target"],
                "description": "Which repo the patch targets (e.g. 'hiveweave-platform', 'project-<name>').",
            },
            "reason": {
                "type": "string",
                "description": "Why this change is needed and what it does.",
            },
        },
    },
    "read_file": {
        "description": (
            "Read a UTF-8 text file and return line-numbered content. "
            "Use offset/limit for a slice; do not dump a huge file in one call. "
            "Cross-tree READ channel: pass tree='<worktree id>' to read from "
            "another worktree of THIS project (read-only; receipt names the "
            "source tree)."
        ),
        "properties": {
            "filePath": {
                "type": "string",
                "aliases": ["path", "file_path", "file"],
                "description": (
                    "Path to read (relative to your workspace — or, with "
                    "tree=, relative to that worktree). Reviewers: "
                    ".hiveweave/worktrees/<shortId>/… is the assignee tree. "
                    "Do not use ../ for MAIN docs."
                ),
            },
            "offset": {"type": "integer", "aliases": ["startLine"],
                "description": "Starting line number (0-based, default: 0)."},
            "limit": {"type": "integer", "aliases": ["maxLines", "lineLimit"],
                "description": "Max lines to return (default: 2000)."},
            "tree": {
                "type": "string",
                "aliases": ["treeId", "tree_id", "worktree"],
                "description": (
                    "Optional. Another worktree's id in THIS project "
                    "(e.g. 'A461-b'): reads filePath from that tree "
                    "(read-only). "
                    # P1-11（TEST_DSH_94）：互斥条款必须写在**手写 schema** 里
                    # —— `@tool` 上的文字模型看不见，所以同一条款写了也白发。
                    "MUTUAL EXCLUSION: tree= accepts ONLY a normal project "
                    "file path. `.hiveweave/{reports,shared,drafts,handoffs}/*` "
                    "is looked up across trees automatically — do NOT pass "
                    "tree= for those. Counter-example that is rejected: "
                    "filePath='.hiveweave/reports/x.md' + tree='A730'. "
                    "Cross-tree paths are also rejected for writes and shell."
                ),
            },
        },
        "required": ["filePath"],
    },
    "write_file": {
        "description": (
            "Create or fully replace a UTF-8 text file. Prefer edit_file / "
            "apply_patch for a small change to an existing file."
        ),
        "properties": {
            "filePath": {
                "type": "string",
                "aliases": ["path", "file_path", "file"],
                "description": "Path to write (relative to workspace).",
            },
            "content": {
                "type": "string",
                "aliases": ["data", "text", "body"],
                "description": "Full UTF-8 text to write.",
            },
        },
        "required": ["filePath", "content"],
    },
    "list_files": {
        "description": (
            "List file and directory names at a path. recursive=true walks "
            "up to maxdepth 3 (clamped). Does not search contents — use "
            "grep; for a filename glob use search_files."
        ),
        "properties": {
            "dirPath": {
                "type": "string",
                "aliases": ["path", "directory", "dir"],
                "description": (
                    "Directory to list (relative to your workspace). "
                    "Reviewers: .hiveweave/worktrees/<shortId>/. "
                    "Do not use ../ for MAIN."
                ),
            },
            "recursive": {"type": "boolean", "description": "If true, list recursively. Default: false."},
            "maxdepth": {"type": "integer", "description": "Max depth when recursive (1-3). Default: 1. Values above 3 are clamped to 3."},
            "include_ignored": {"type": "boolean", "aliases": ["includeIgnored"],
                "description": "Also list .hiveweave subdirectories (e.g. worktrees when reviewing executor code). Default: false."},
        },
        "required": [],
    },
    "grep": {
        "description": (
            "Search file contents with a regex. Returns matching paths and "
            "lines. Use read_file on a match for surrounding context. For "
            "filename/glob search use search_files — not bash grep. "
            "Contract: pattern is a PURE regex passed to ripgrep as a plain "
            "argument — no shell layer, so no quoting applies: do NOT wrap "
            "it in quotes; escape metacharacters yourself (literal paren = "
            "'\\(', literal dot = '\\.'). include is ONE positive glob; "
            "'!' negation and comma lists are rejected — use {a,b} "
            "alternation."
        ),
        "properties": {
            "pattern": {
                "type": "string",
                "aliases": ["regex", "query", "search"],
                "description": (
                    "Pure regex, no shell quoting (literal '(' = '\\(' )."
                ),
            },
            "path": {
                "type": "string",
                "aliases": ["filePath", "file", "directory", "dir"],
                "description": (
                    "Directory or file to search (relative to your workspace). "
                    "Reviewers: .hiveweave/worktrees/<shortId>/."
                ),
            },
            "include": {
                "type": "string",
                "aliases": ["glob", "filter"],
                "description": (
                    "ONE positive glob (e.g. '*.py'). '!…' and comma lists "
                    "rejected — use {a,b} alternation."
                ),
            },
            "exclude": {
                "type": "string",
                "aliases": ["ignore", "skip"],
                "description": "Glob pattern to exclude (e.g. '*.test.py'). Empty means no exclusions.",
            },
            "head_limit": {"type": "integer", "aliases": ["headLimit", "maxResults", "limit"],
                "description": "Max results to return (default: 500)."},
            "context": {"type": "integer", "aliases": ["contextLines", "contextAround"],
                "description": "Number of context lines around each match (default: 0)."},
            "multiline": {"type": "boolean", "aliases": ["multiLine", "dotAll"]},
            "output_mode": {"type": "string", "aliases": ["mode", "format"],
                "description": "Output mode: 'content' shows matching lines, 'files_with_matches' lists only file names. Default: 'content'."},
            "case_insensitive": {"type": "boolean", "aliases": ["ignore_case", "i"],
                "description": "If true, perform case-insensitive matching. Default: false."},
            "include_ignored": {"type": "boolean", "aliases": ["includeIgnored"],
                "description": "Also search .hiveweave subdirectories (e.g. worktrees when reviewing executor code). Default: false."},
        },
        "required": ["pattern"],
    },
    "search_files": {
        "description": (
            "Find files whose names match a glob. Returns matching paths. "
            "For content search use grep."
        ),
        "properties": {
            "pattern": {"type": "string", "aliases": ["glob", "query", "search", "name"]},
            "directory": {"type": "string", "aliases": ["path", "dir"]},
        },
        "required": ["pattern"],
    },
    "edit_file": {
        "description": (
            "Edit an existing UTF-8 text file by replacing literal text. "
            "old_string must match exactly (whitespace included). When "
            "replace_all is false (default), it must appear exactly once — "
            "include enough context to make it unique. Empty new_string "
            "deletes the match. If exact match fails, a whitespace/"
            "indentation-tolerant fuzzy match is attempted before erroring. "
            "Read the file first. NOTE (P1-6): adding a path to .gitignore does "
            "NOT untrack a file that is already tracked -- ignore rules only "
            "apply to new adds. The platform de-tracks generated artifacts for "
            "you on repo ensure; do not try to fix tracking by editing "
            ".gitignore."
        ),
        "properties": {
            "filePath": {
                "type": "string",
                "aliases": ["path", "file_path", "file"],
                "description": "Path to edit (relative to workspace).",
            },
            "old_string": {
                "type": "string",
                "aliases": ["oldString", "old_str", "search", "find"],
                "description": "Literal text to replace. Must match exactly.",
            },
            "new_string": {
                "type": "string",
                "aliases": ["newString", "new_str", "replace", "replacement"],
                "description": "Literal replacement. Empty string deletes the match.",
            },
            "replace_all": {
                "type": "boolean",
                "aliases": ["replaceAll"],
                "description": "Replace all matches. Default false: old_string must appear exactly once.",
            },
        },
        "required": ["filePath", "old_string", "new_string"],
    },
    "apply_patch": {
        "description": (
            "Apply file patch operations (add/update/delete). Prefer this "
            "or edit_file for a small change; write_file fully replaces a file. "
            "Either pass patches[] (array of ops) or a single change as direct "
            "filePath + oldString/newString/content. Per-item `op` may be "
            "omitted: it is inferred as 'update' when oldString is given, "
            "else 'add'. Pass op='delete' explicitly to delete."
        ),
        "properties": {
            "patches": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        # TEST_DSH_54 #11：契约的模型可见面必须与代码强制面一致。
                        # `op` 在 pydantic 侧曾为必填、而此处未列 required，
                        # 模型照可见契约传 ⇒ 13 次 / 4 Agent 全撞
                        # 'patches.<N>.op': Field required。现 op 真的可选
                        #（patch.py::_infer_op 推断），此处如实说明 —— 不再
                        # 靠"标了 required"来对齐，那会造出新的不一致。
                        "op": {"type": "string", "description": "Optional. 'add' (create), 'update' (replace), 'delete'. Inferred from oldString/content when omitted."},
                        "filePath": {"type": "string", "description": "Path to the file (relative to workspace)"},
                        "oldString": {"type": "string", "description": "For update: literal text to find. Must match exactly."},
                        "newString": {"type": "string", "description": "For update: literal replacement. Empty string deletes the match."},
                        "content": {"type": "string", "description": "For add: full file content"},
                    },
                    # H6①：数组项的 `filePath` 在 pydantic 侧（PatchItem.file_path）
                    # 是必填、无默认值 ⇒ 模型可见面必须如实标注 required，与代码
                    # 强制面一致（同居 precedent：attest_doc_review.files）。
                    # 刻意**不含 `op`**：op 由 patch.py::_infer_op 推断、真的可选，
                    # 标进 required 就是新的不一致（既有测试钉死）。
                    "required": ["filePath"],
                },
                "description": "Array of patch operations",
            },
        },
        "required": [],
    },
    "websearch": {
        "description": (
            "Search the public web. Returns title, URL, and snippet."
        ),
        "properties": {
            "query": {"type": "string", "aliases": ["search", "q", "term"]},
            "numResults": {"type": "integer", "aliases": ["num_results", "limit", "count"],
                "description": "Number of results (1-8, default: 5)."},
        },
        "required": ["query"],
    },
    "calculate": {
        "description": (
            "Evaluate a math expression exactly. Do not compute non-trivial "
            "arithmetic by hand. '^' is power. Functions: sqrt sin cos tan "
            "log exp …; constants: pi e tau inf."
        ),
        "properties": {
            "expression": {"type": "string", "aliases": ["expr", "formula", "math", "calc"]},
        },
        "required": ["expression"],
    },
    "question": {
        # B6 契约单源（缺口 9/19）：question.py 的 QUESTION_TOOL_DESCRIPTION
        # 是唯一 owner —— 旧手写层曾以旧语义压制新语义，现同源。
        "description": QUESTION_TOOL_DESCRIPTION,
        "properties": _QUESTION_FIELDS["properties"],
        "required": _QUESTION_FIELDS["required"],
    },
    "wait_on": {
        "description": WAIT_ON_TOOL_DESCRIPTION,
        "properties": _WAIT_ON_FIELDS["properties"],
        "required": _WAIT_ON_FIELDS["required"],
    },
    "todowrite": {
        "description": (
            "Replace the agent's persisted todo list wholesale — pass ALL "
            "todos each call (unlisted old ones are dropped). Each item: "
            "content, status (pending/in_progress/completed/cancelled), "
            "priority (low/medium/high). Mark finished items completed rather "
            "than omitting them. Not the Task Ledger — durable records go in "
            "write_work_log."
        ),
        "properties": {
            "todos": {"type": "array", "aliases": ["tasks", "items", "list"],
                "description": "Full list; each item {content, status?, priority?}."},
        },
        "required": ["todos"],
    },
    "spawn_subagent": {
        "description": (
            "Delegate a self-contained task to a subagent in its own context "
            "(it does not see this conversation). It works in YOUR worktree "
            "with YOUR permissions and returns its result, not intermediate "
            "steps. Each spawn returns its own waiting_on entry — cover ALL "
            "pending entries (spawns + background bash) with ONE "
            "wait_on(refs=[...]) and stop (the platform settles the turn "
            "when you stop); do not poll. "
            "Dispatch independent children in the same turn rather than "
            "serializing them. Woken with [SUBAGENT DONE] / [SUBAGENT "
            "FAILED] / [SUBAGENT DONE_TRUNCATED] (the last means it ran out "
            "of turn budget before finishing — its work may not have landed, "
            "so verify before relying on it). Give a complete standalone "
            "prompt. subagent_type is "
            "REQUIRED: readonly | audit | write. Multiple write subagents "
            "share YOUR worktree: concurrent writes to the same files "
            "collide — partition files or run them sequentially. Do not "
            "nest this work inside the current LLM turn."
        ),
        "type": "object",
        "properties": {
            "subagent_type": {
                "type": "string",
                "enum": ["readonly", "audit", "write"],
                "aliases": ["type", "kind"],
                # TEST_DSH_64 #5：description 首行给字面示例 —— 真实缺参案例
                # 连 prompt 一起缺，体内精修文案（pydantic 拦截后的 err 文案）
                # 对缺参是死代码，只有 schema 描述先到位才救得回。⚠ 本字段与
                # tools/subagent.py SpawnSubagentParams.subagent_type 是双份，
                # 改一处必须同步另一处（两份不许漂移）。有意不加默认值：缺参
                # 案例同样缺 prompt，default 救不了；体内必填校验保留。
                "description": (
                    "必填: subagent_type='write'(实现类) | 'readonly'(侦察) | "
                    "'audit'(审计) —— 例如 {\"subagent_type\": \"write\", "
                    "\"prompt\": \"...\"}。readonly = read-only scout; "
                    "audit = run tests/browse + submit task (no attestation); "
                    "write = edit code + git_worktree (parent must have "
                    "SOURCE_WRITE). Missing or invalid value returns an "
                    "error without changing the parent's turn."
                ),
            },
            "prompt": {
                "type": "string",
                "description": (
                    "The complete, self-contained task. The child does not "
                    "share this conversation, so include files, goals, and "
                    "acceptance criteria."
                ),
                "aliases": ["task", "instructions", "work"],
            },
            "description": {
                "type": "string",
                "description": "Short (3-5 word) label for the waiting context.",
                "aliases": ["desc", "title"],
            },
            "timeout_s": {
                "type": "integer",
                "minimum": 0,
                "maximum": 480,
                "description": (
                    "Optional hard deadline in seconds. Omit or 0: no wall "
                    "clock (job_kill / stream idle / commit_turn). Does not "
                    "extend the parent turn."
                ),
            },
        },
        "required": ["subagent_type", "prompt"],
    },
    "job_kill": {
        "description": (
            "Cancel a live bg-bash-… or bg-sub-… job by job id only. "
            "Registered dev servers are NOT jobs — use stop_dev_server / "
            "lookup_dev_server. Allowed process cleanup: "
            "`taskkill //PID <literal> //T //F` (never //IM, never "
            "Stop-Process). Returns immediately; the job settles as killed "
            "once its work actually stops. Woken with [BASH FAILED] / "
            "[SUBAGENT FAILED] if a wait was armed."
        ),
        "type": "object",
        "properties": {
            "jobId": {
                "type": "string",
                "aliases": ["job_id", "id"],
                "description": (
                    "Job id returned when the background work started."
                ),
            },
        },
        "required": ["jobId"],
    },
    "send_message": {
        "description": (
            "Send a tool-visible message to agents (or recipient 'user'). "
            "Assistant text is private. Prefer ask_agent (needs reply) or "
            "notify_agent (FYI). To close an ask, pass replyTo=the original "
            "reply_contract_id. Then end the turn: stop issuing tool calls "
            "and let the platform settle it (park with wait_on(refs) first "
            "if you are waiting on something)."
        ),
        "properties": {
            "recipients": {"type": "array", "aliases": ["recipient", "to", "targets"],
                "description": "Recipients as 花名 / short_id / UUID / name (or the literal 'user' for the human)."},
            "message": {"type": "string", "aliases": ["content", "body", "text"]},
            "expectReport": {
                "type": "boolean",
                "aliases": ["expect_report"],
                "description": (
                    "True when the recipient must reply. Not inferred from "
                    "message wording — set this or use ask_agent."
                ),
            },
            "priority": {"type": "string", "aliases": ["level"]},
            "replyTo": {
                "type": "string",
                "aliases": ["reply_to", "replyContractId"],
                "description": (
                    "Original message's reply_contract_id. Required to close "
                    "an ask; do not pass a tool-result message id."
                ),
            },
        },
        "required": ["recipients", "message"],
    },
    "ask_agent": {
        "description": (
            "Ask agents and require a reply. Put the request AND what they "
            "must return in this one message. Do not also send_message a "
            "status-only follow-up. Prefer over "
            "send_message(expectReport=true). When answering an existing ask, "
            "pass replyTo=that message's reply_contract_id (not the "
            "tool-result message id) or a new obligation is created. To just "
            "close an ask WITHOUT opening a new reply obligation, use "
            "notify_agent (ask_agent forces a reply contract, so replying "
            "with it may open a fresh ask)."
        ),
        "properties": {
            "recipients": {"type": "array", "aliases": ["recipient", "to", "targets", "target"]},
            "message": {"type": "string", "aliases": ["content", "body", "text"]},
            "priority": {"type": "string", "aliases": ["level"]},
            "replyTo": {
                "type": "string",
                "aliases": ["reply_to", "replyContractId"],
                "description": (
                    "Original message's reply_contract_id. Required to close "
                    "an ask; do not pass a tool-result message id."
                ),
            },
        },
        "required": ["recipients", "message"],
    },
    "notify_agent": {
        "description": (
            "FYI notify — does not require a reply. When answering an "
            "existing ask, pass replyTo=that reply_contract_id to close it "
            "without opening a new one."
        ),
        "properties": {
            "recipients": {"type": "array", "aliases": ["recipient", "to", "targets", "target"]},
            "message": {"type": "string", "aliases": ["content", "body", "text"]},
            "priority": {"type": "string", "aliases": ["level"]},
            "replyTo": {
                "type": "string",
                "aliases": ["reply_to", "replyContractId"],
                "description": (
                    "Original message's reply_contract_id. Closes an ask "
                    "without creating a new reply obligation."
                ),
            },
        },
        "required": ["recipients", "message"],
    },
    "commit_turn": {
        "description": (
            "MANDATORY end-of-turn return value (TurnResult). Every turn is a "
            "function call — you MUST commit_turn before stopping. "
            "phase: in_progress|waiting|blocked|done_slice. "
            "waiting/blocked require waiting_on. kind is the ref type only: "
            "person-decision = ask_agent first then kind=agent "
            "(WAIT_WITHOUT_ASK still hard); their work = kind=task + id from "
            "the receipt (no status-ask). notify from that person still "
            "wakes/clears the agent wait. Do not "
            "update_task_status(blocked) for a person or this task's own id. "
            "Assistant text is NOT a return value."
        ),
        "properties": {
            "phase": {
                "type": "string",
                "enum": ["in_progress", "waiting", "blocked", "done_slice"],
                "description": (
                    "in_progress = keep working (no exit gate). waiting = "
                    "lawful wait on someone/something (needs waiting_on; can be "
                    "timer/user/external). blocked = stuck with no wait target "
                    "(if you CAN wait, use waiting, not blocked). done_slice = "
                    "this slice's obligations are cleared (triggers the exit "
                    "gate hard-check; not cleared → rejected)."
                ),
            },
            "summary": {
                "type": "string",
                "aliases": ["content", "message", "text"],
                "description": "1-2 sentences: what this turn did",
            },
            "waitingOn": {
                "type": "array",
                "aliases": ["waiting_on"],
                "description": (
                    "Required for waiting/blocked — omitting it makes "
                    "commit_turn fail with WAITING_ON_REQUIRED / "
                    "BLOCKED_WAITING_ON_REQUIRED (hard gate, not a warning). "
                    "kind is the ref type only. "
                    "agent = person's decision (ask_agent first; "
                    "WAIT_WITHOUT_ASK still hard; ref = 花名 or A100); "
                    "task = their work (copy the entire task id from the "
                    "receipt; no status-ask). A notify from that person still "
                    "wakes/clears the agent wait (no replyTo required). "
                    "fact = a fact-bus entry you named (e.g. merge_landed) "
                    "— woken with [FACT_OBSERVED] once that fact is "
                    "verified/published. "
                    "Do not scan language. Do not put this task or a person "
                    "in update_task_status dependsOnTaskIds. "
                    "Items: {kind: agent|task|user|timer|external|fact, ref: string, note?: string}"
                ),
            },
            "result": {
                "type": "object",
                "description": "Data plane (replies/tasks/artifacts). May be {}",
            },
            "extensions": {
                "type": "object",
                "description": "Forward-compatible extensions. May be {}",
            },
        },
        "required": ["phase", "summary"],
    },
    "defer_task_advance": {
        "description": (
            "Declare this turn cannot advance actionable tasks. Stops "
            "[TASK ADVANCE] nudges until the next wake. Requires a concrete "
            "reason. Does not replace the turn exit — after declaring, still "
            "stop issuing tool calls (park with wait_on(refs) first if you "
            "are waiting on something); the platform settles the turn when "
            "you stop."
        ),
        "properties": {
            "reason": {
                "type": "string",
                "aliases": ["why", "note", "summary"],
                "description": "为何此刻无法推进（具体 blocker）",
            },
        },
        "required": ["reason"],
    },
    "hire_agent": {
        "description": (
            "Hire and deploy an agent. Returns the new agent id. role is a "
            "display title (executors: module+job, not bare 前端工程师). "
            "permissionType optional — if omitted it is inferred from role "
            "(ceo/hr/qa/coordinator/executor); pass an explicit value only for "
            "non-standard roles. coordinator manages subordinates "
            "(dispatch_task/review_task); executor does hands-on work "
            "(claim_task/submit_task). Skills: \"#N\" from list_available_skills "
            "or a full slug — not raw tech names. parentId defaults to CEO, "
            "but an executor MUST attach under a coordinator (cannot report "
            "directly to CEO) — otherwise hire fails with the eligible "
            "coordinators to use."
        ),
        "properties": {
            "name": {"type": "string"},
            "role": {"type": "string", "description": "Chinese job title (display label — does NOT set permission; use permissionType). Optional when templateId supplies it. For executors MUST include owned module, e.g. 签到排行榜工程师 / 认证API工程师 — NOT bare 前端工程师."},
            "permissionType": {
                "type": "string",
                "enum": ["ceo", "hr", "qa", "coordinator", "executor"],
                "description": "Optional. ceo/hr/qa/coordinator/executor. Omitted → inferred from role. coordinator manages subordinates (dispatch_task/review_task); executor does hands-on work (claim_task/submit_task).",
            },
            "goal": {"type": "string"},
            "systemPrompt": {
                "type": "string",
                "aliases": ["system_prompt", "backstory"],
                "description": "2-4 sentence character narrative (also accepted as backstory).",
            },
            "skills": {
                "type": "array",
                "items": {"type": "string"},
                "description": (
                    "Skills to bind. Marketplace is optional: \"#N\" or the "
                    "full slug from list_available_skills (that store only). "
                    "If none match or bind fails, pass built-in discipline "
                    "slugs only. Discipline: full slug from the matching "
                    "table (e.g. self-review). NOT raw tech names."
                ),
            },
            "parentId": {"type": "string", "aliases": ["parent_id", "parent", "parentAgentId", "parent_agent_id"]},
            "templateId": {
                "type": "string",
                "aliases": ["template_id"],
                "description": (
                    "Optional. ID from list_agent_templates. Pre-fills empty "
                    "role/goal/backstory; explicitly passed args win. Unknown "
                    "id → error (query list_agent_templates first)."
                ),
            },
            "modelTier": {
                "type": "string",
                "enum": ["management", "qa", "executor", "expert"],
                "aliases": ["model_tier", "tier"],
                "description": (
                    "Optional model tier override. Defaults: coordinator/ceo → management, "
                    "qa → qa (falls back to management), executor → executor."
                ),
            },
        },
        # role 可省 —— templateId 预填（无模板且缺 role → 工具明确报错）
        "required": ["name"],
    },
    "read_charter": {
        "description": "Read the organization charter (mission, rules).",
        "properties": {},
        "required": [],
    },
    "save_charter": {
        "description": "Create or replace the organization charter.",
        "properties": {
            "content": {"type": "string", "aliases": ["charter", "body", "text"]},
            "title": {"type": "string", "aliases": ["name"]},
        },
        "required": ["content"],
    },
    "read_goals": {
        "description": "Read current organization goals.",
        "properties": {},
        "required": [],
    },
    "update_goals": {
        "description": "Update organization goals. At least one field must be set.",
        "properties": {
            "objective": {"type": "string"},
            "focus": {"type": "string"},
            "keyResults": {"type": "array", "aliases": ["key_results"]},
            "userInvolvement": {"type": "string", "aliases": ["user_involvement"]},
        },
        "required": [],
    },
    "read_memory": {
        "description": (
            "Read stored memory. Pass moduleId for one entry; omit to list "
            "all. One entry per moduleId (latest write wins)."
        ),
        "properties": {
            "moduleId": {"type": "string", "aliases": ["module_id", "id", "key"]},
        },
        "required": [],
    },
    "write_memory": {
        "description": (
            "Upsert memory under moduleId (same id overwrites). To keep "
            "history, use a distinct moduleId per entry."
        ),
        "properties": {
            "content": {"type": "string", "aliases": ["data", "body", "text", "memory"]},
            "moduleId": {"type": "string", "aliases": ["module_id", "id", "key"]},
            "tags": {"type": "array", "items": {"type": "string"}, "aliases": []},
        },
        "required": ["content"],
    },
    "consolidate_memories": {
        "description": (
            "Actively compact your own private memory now (instead of waiting "
            "for conversation compaction). force=true bypasses the threshold."
        ),
        "properties": {
            "force": {"type": "boolean", "aliases": ["now", "always"]},
        },
        "required": [],
    },
    "list_available_skills": {
        "description": (
            "List skills (built-in + marketplace). Marketplace rows are "
            "optional and tagged with their store (skills.sh vs SkillHub); "
            "pass \"#N\" or the full slug to hire_agent. Bind uses that "
            "store only — the two catalogs do not share ids."
        ),
        "properties": {
            "search": {"type": "string", "description": "Optional keyword to filter skills (e.g. 'react', 'testing', 'planning'). Case-insensitive."},
        },
        "required": [],
    },
    "read_skill": {
        "description": "Read a skill's SKILL.md by name or slug.",
        "properties": {
            "skill": {"type": "string", "aliases": ["name", "slug", "id"]},
        },
        "required": ["skill"],
    },
    "read_roster": {
        "description": "List agents with role and department.",
        "properties": {},
        "required": [],
    },
    "update_roster": {
        "description": "Update one agent's roster fields (position, department, status).",
        "properties": {
            "agentId": {"type": "string", "aliases": ["agent_id", "target", "id"]},
            "position": {"type": "string"},
            "department": {"type": "string"},
            "responsibilities": {"type": "string"},
            "status": {"type": "string"},
            "hire_date": {"type": "string", "aliases": ["hireDate"]},
        },
        "required": ["agentId"],
    },
    "view_org_chart": {
        "description": "Show the reporting tree.",
        "properties": {},
        "required": [],
    },
    "list_subordinates": {
        "description": "List your direct reports.",
        "properties": {},
        "required": [],
    },
    "list_alarms": {
        "description": "List all pending scheduled alarms.",
        "properties": {},
        "required": [],
    },
    "cancel_alarm": {
        "description": "Cancel a scheduled alarm by its ID.",
        "properties": {
            "alarmId": {"type": "string", "aliases": ["alarm_id", "id"]},
        },
        "required": ["alarmId"],
    },
    "schedule_alarm": {
        "description": (
            "Schedule a game-time alarm (optional repeat). Does not unblock "
            "a blocked task — that needs wakeAt on update_task_status."
        ),
        "properties": {
            "toAgentId": {"type": "string", "aliases": ["to_agent_id", "target"],
                "description": "Agent to deliver the alarm to. Defaults to self if omitted."},
            "purpose": {"type": "string", "aliases": ["message", "description"]},
            "fireInGameSeconds": {"type": "integer", "aliases": ["fire_in_game_seconds", "delay"],
                "description": "Delay in game-time seconds before the alarm fires."},
            "repeatIntervalSeconds": {"type": "integer", "aliases": ["repeat_interval_seconds", "interval"],
                "description": "If set, alarm repeats every N game-time seconds. Omit for one-shot."},
        },
        "required": ["purpose", "fireInGameSeconds"],
    },
    "read_work_logs": {
        "description": (
            "Read work logs. Pass agentId for one agent; omit to read your "
            "subordinates. Each row is type + summary."
        ),
        "properties": {
            "agentId": {"type": "string", "aliases": ["agent_id", "target"]},
            "limit": {"type": "integer", "aliases": ["count", "max"]},
        },
        "required": [],
    },
    "run_code_review": {
        "description": "LLM review of files for quality, correctness, and style. Returns findings — not a test_run attestation and does NOT satisfy a code_audit submit gate. For the audited diff gate (cumulative >20 lines edits) use request_code_audit.",
        "properties": {
            "filePaths": {"type": "array", "items": {"type": "string"},
                "aliases": ["files", "target", "path", "file", "module"]},
            "testFiles": {"type": "array", "items": {"type": "string"},
                "aliases": ["test_files"]},
        },
        "required": ["filePaths"],
    },
    "run_security_audit": {
        "description": "LLM review of files for security issues. Returns findings — not a test_run attestation.",
        "properties": {
            "filePaths": {"type": "array", "items": {"type": "string"},
                "aliases": ["files", "target", "path", "file", "module"]},
            "testFiles": {"type": "array", "items": {"type": "string"},
                "aliases": ["test_files"]},
        },
        "required": ["filePaths"],
    },
    "run_tests": {
        "description": (
            "LLM review of test files for coverage, test quality, and edge cases. "
            "Returns findings — it does NOT execute tests and produces NO test_run "
            "attestation. To actually run tests AND mint a test_run attestation for "
            "submit evidence, use bash(..., taskId=<task>), not this tool."
        ),
        "properties": {
            "filePaths": {"type": "array", "items": {"type": "string"},
                "aliases": ["files", "target", "path", "file", "module", "testPath"]},
            "testFiles": {"type": "array", "items": {"type": "string"},
                "aliases": ["test_files"]},
        },
        "required": ["filePaths"],
    },
    "run_perf_audit": {
        "description": "LLM review of files for performance issues. Returns suggestions — not a test_run attestation.",
        "properties": {
            "filePaths": {"type": "array", "items": {"type": "string"},
                "aliases": ["files", "target", "path", "file", "module"]},
            "testFiles": {"type": "array", "items": {"type": "string"},
                "aliases": ["test_files"]},
        },
        "required": ["filePaths"],
    },
    "run_full_review": {
        "description": "Run code, security, test, and performance reviews together. Returns findings — not a test_run attestation.",
        "properties": {
            "filePaths": {"type": "array", "items": {"type": "string"},
                "aliases": ["files", "target", "path", "file", "module"]},
            "testFiles": {"type": "array", "items": {"type": "string"},
                "aliases": ["test_files"]},
        },
        "required": ["filePaths"],
    },
    "delete_file": {
        "description": "Permanently delete a file at the specified path.",
        "properties": {
            "path": {"type": "string", "aliases": ["filePath", "file_path", "file"]},
        },
        "required": ["path"],
    },
    "create_directory": {
        "description": "Create a new directory at the specified path.",
        "properties": {
            "path": {"type": "string", "aliases": ["dirPath", "directory", "dir"]},
        },
        "required": ["path"],
    },
    "delete_directory": {
        "description": "Permanently delete a directory and all its contents.",
        "properties": {
            "path": {"type": "string", "aliases": ["dirPath", "directory", "dir"]},
        },
        "required": ["path"],
    },
    # — Agent management —
    "dismiss_agent": {
        # B6 契约单源（缺口 19）：org_tools.py 常量 + pydantic 派生。
        "description": DISMISS_AGENT_TOOL_DESCRIPTION,
        "properties": _DISMISS_FIELDS["properties"],
        "required": _DISMISS_FIELDS["required"],
    },
    "transfer_agent": {
        "description": "Reassign an agent to a new parent/supervisor in the hierarchy.",
        "properties": {
            "agentId": {"type": "string", "aliases": ["agent_id", "id"]},
            "newParentId": {"type": "string", "aliases": ["new_parent_id", "parentId", "parent_id", "target"]},
        },
        "required": ["agentId", "newParentId"],
    },
    "list_agent_templates": {
        "description": "List available agent templates for hiring.",
        "properties": {},
        "required": [],
    },
    "bind_skill": {
        "description": "Bind a skill slug (or \"#N\" from list_available_skills) to an agent.",
        "properties": {
            "agentId": {"type": "string", "aliases": ["agent_id", "id"]},
            "skill": {"type": "string", "aliases": ["slug", "name", "skillSlug"]},
        },
        "required": ["agentId", "skill"],
    },
    "unbind_skill": {
        "description": "Remove a skill from an agent.",
        "properties": {
            "agentId": {"type": "string", "aliases": ["agent_id", "id"]},
            "skill": {"type": "string", "aliases": ["slug", "name", "skillSlug"]},
        },
        "required": ["agentId", "skill"],
    },
    "bind_mcp": {
        "description": (
            "Bind a configured MCP server (see list_available_mcp) to an "
            "agent; its mcp__<server>__* tools become visible next turn. "
            "agentId defaults to yourself."
        ),
        "properties": {
            "agentId": {"type": "string", "aliases": ["agent_id", "id", "target"]},
            "serverName": {"type": "string", "aliases": ["server", "server_name", "mcpServer"]},
        },
        "required": ["serverName"],
    },
    "unbind_mcp": {
        "description": (
            "Remove an MCP server binding from an agent; its tools disappear "
            "next turn. agentId defaults to yourself."
        ),
        "properties": {
            "agentId": {"type": "string", "aliases": ["agent_id", "id", "target"]},
            "serverName": {"type": "string", "aliases": ["server", "server_name", "mcpServer"]},
        },
        "required": ["serverName"],
    },
    # — Messaging —
    "message_subordinate": {
        "description": (
            "Message ALL direct reports at once (recipient is ignored). "
            "FYI only — for a reply use ask_agent; for assigned work use "
            "dispatch_task."
        ),
        "properties": {
            "message": {"type": "string", "aliases": ["content", "body", "text"]},
            "recipient": {
                "type": "string",
                "aliases": ["to", "target", "agentId", "agent_id"],
                "description": "Ignored. Always broadcasts to every direct report.",
            },
        },
        "required": ["message"],
    },
    "message_superior": {
        "description": (
            "Message your parent (FYI). For finishing assigned work use "
            "submit_task. For a required reply use ask_agent."
        ),
        "properties": {
            "message": {"type": "string", "aliases": ["content", "body", "text"]},
        },
        "required": ["message"],
    },
    "message_peer": {
        "description": "Message one same-level peer (FYI). For a required reply use ask_agent.",
        "properties": {
            "recipient": {"type": "string", "aliases": ["to", "target", "agentId", "agent_id"]},
            "message": {"type": "string", "aliases": ["content", "body", "text"]},
        },
        "required": ["recipient", "message"],
    },
    "message_team": {
        "description": "Broadcast to every agent in the project except you (FYI).",
        "properties": {
            "message": {"type": "string", "aliases": ["content", "body", "text"]},
        },
        "required": ["message"],
    },
    "manage_workspace_policy": {
        "description": WORKSPACE_POLICY_DESCRIPTION,
        **_schema_fields_from_pydantic(ManageWorkspacePolicyParams),
    },
    "workspace_file": {
        "description": WORKSPACE_FILE_DESCRIPTION,
        **_schema_fields_from_pydantic(WorkspaceFileParams),
    },
    "manage_acceptance": {
        "description": ACCEPTANCE_DESCRIPTION,
        "properties": {
            "action": {"type": "string", "enum": ["list", "set", "clear", "revise"]},
            "scope": {"type": "string", "enum": ["project", "team"]},
            "submitGate": {"type": "string", "aliases": ["submit_gate"]},
            "taskId": {"type": "string", "aliases": ["task_id"]},
            "expectedDigest": {"type": "string", "aliases": ["expected_digest"]},
            "reason": {"type": "string"},
            "rules": {k: v for k, v in RULE_SCHEMA.items() if k != "aliases"},
        },
        "required": ["action"],
    },
    "dispatch_task": {
        "description": (
            "Assign work now: ledger + inbox. Always pass submitGate "
            "(docs|unit|module_visual|code_audit|code_audit+module_visual|"
            "code_audit+unit) — required for NEW tasks; ignored on taskId reuse "
            "(ledger policy stays). Unmet dependsOn → blocked, assignee recorded, "
            "NOT woken (also applied when reusing taskId). dependsOn = other "
            "task ids only (self-id rejected); waiting on a person is "
            "wait_on(refs=[{kind:agent,…}]) — then stop and let the "
            "platform settle. create_task alone "
            "does not wake. Milestone MAIN QA: milestoneVerify=true "
            "(coordinator/CEO). Same-assignee dups cannot be forced. "
            "milestoneVerify=true only applies when creating a NEW task "
            "(must omit taskId); it is rejected on taskId reuse. Note "
            "submitGate is still required by the arg schema even when "
            "reusing taskId — pass any allowed value."
        ),
        "properties": {
            "target": {"type": "string", "aliases": ["toAgentId", "to_agent_id", "recipient", "agentId", "subordinate", "agent_id"]},
            "task": {"type": "string", "aliases": ["description", "message", "content", "summary", "desc"]},
            "expectReport": {"type": "boolean", "aliases": ["expect_report"]},
            "taskId": {"type": "string", "aliases": ["task_id", "existing_task_id", "existingTaskId"],
                "description": "Optional: reuse an existing task instead of creating a new one"},
            "force": {
                "type": "boolean",
                "description": (
                    "Create despite a cross-assignee/structured duplicate. "
                    "TRIGGER: only when the previous attempt was rejected "
                    "with 'structured duplicate' / 'similar open task' / "
                    "cross-assignee — pass force=true as a PARAMETER. "
                    "FAILURE: a same-assignee duplicate CANNOT be forced — "
                    "cancel_task the old one instead. TYPICAL ERROR: writing "
                    "[force] into the title does nothing."
                ),
            },
            "parentTaskId": {"type": "string", "aliases": ["parent_task_id"]},
            "expectedModules": {
                "type": "array",
                "items": {"type": "string"},
                "aliases": ["expected_modules"],
            },
            "artifactRefs": {
                "type": "array",
                "items": {"type": "string"},
                "aliases": ["artifact_refs", "required_paths"],
                "description": "Paths the assignee must be able to read (checked in their worktree).",
            },
            "submitGate": {
                "type": "string",
                "aliases": ["submit_gate", "gate"],
                "description": (
                    "Always pass. Required for NEW tasks; ignored on taskId "
                    "reuse. docs | unit | module_visual | code_audit | "
                    "code_audit+module_visual | code_audit+unit."
                ),
            },
            "milestoneVerify": {
                "type": "boolean",
                "aliases": ["milestone_verify"],
                "description": (
                    "Coordinator/CEO: mint a MAIN-serialized VERIFY: "
                    "milestone QA task. Not per-leaf merge."
                ),
            },
            "allowEmptyCriteria": {
                "type": "boolean",
                "aliases": ["allow_empty_criteria"],
                "description": (
                    "Coordinator/CEO only, with milestoneVerify=true: explicit "
                    "approval to mint the VERIFY task with an EMPTY "
                    "acceptanceCriteria list. Recorded as an auditable event "
                    "(empty_criteria_approved) that is later required to "
                    "approve/close that task. Normal path: pass a real "
                    "acceptanceCriteria list."
                ),
            },
            "tags": {
                "type": "array",
                "items": {"type": "string"},
                "aliases": ["tag"],
                "description": (
                    "Tags for a NEW task (ignored on taskId reuse). Put the "
                    "task-level delivery plane here as `plane:<web|native-desktop|"
                    "game-engine|cli|library>` — on a non-web plane a visual "
                    "gate is downgraded instead of dispatching a browser E2E "
                    "gate that can never pass. A downgrade tag is appended "
                    "automatically."
                ),
            },
            "dependsOn": {
                "type": "array",
                "items": {"type": "string"},
                "aliases": ["depends_on"],
                "description": (
                    "Other task ids only (self-id rejected). Unmet → blocked "
                    "(assignee recorded, not woken). VERIFY titles skip "
                    "auto-block. People-waiting is wait_on(refs=[{kind:agent,…}]), "
                    "not this list."
                ),
            },
            "acceptanceRules": dict(RULE_SCHEMA),
            "workspaceMode": dict(WORKSPACE_MODE_SCHEMA),
            "acceptanceCriteria": {
                "type": "array",
                "items": {"type": "string"},
                "aliases": ["acceptance_criteria"],
                "description": (
                    "Per-item DoD the assignee must cover in evidence; "
                    "empty = free-text review only."
                ),
            },
            "verifiedFacts": {
                "type": "array",
                "items": {"type": "string"},
                "aliases": ["verified_facts"],
                "description": (
                    "已核事实：你亲自核验过的现场事实逐条列出，注入任务卡"
                    "（执行者免盲探索）。只写亲自确认过的。"
                ),
            },
        },
        "required": ["target", "task", "submitGate"],
    },
    "review": {
        "description": (
            "Run one review axis on filePaths. Select the axis with reviewType "
            "(default code_review). For ALL four axes in one call use "
            "run_full_review. Returns findings — not a test_run attestation "
            "and does NOT satisfy a code_audit submit gate."
        ),
        "properties": {
            "filePaths": {"type": "array", "items": {"type": "string"},
                "aliases": ["files", "target", "path", "file", "module"]},
            "reviewType": {"type": "string",
                "aliases": ["review_type", "type"],
                "description": "Review axis: 'code_review', 'security_audit', 'test_review', or 'perf_audit'. Default: code_review."},
        },
        "required": ["filePaths"],
    },
    "write_work_log": {
        "description": "Append a durable record of work just done. todowrite is only this-turn planning.",
        "properties": {
            "summary": {"type": "string", "aliases": ["message", "content", "description"]},
            "details": {"type": "string", "aliases": ["data", "extra"]},
            "type": {"type": "string", "aliases": ["logType", "log_type"]},
        },
        "required": ["summary"],
    },
    # — Git worktrees —
    # NOTE: git_worktree_create is intentionally excluded from executor tools.
    # Executors already work inside a worktree; allowing create causes nested
    # worktrees (D:\...\A005\.hiveweave\worktrees\A005\...). Only coordinator
    # can create worktrees (via hire_agent which auto-creates them).
    "git_worktree_list": {
        "description": "List all active git worktrees with their branch names and paths.",
        "properties": {},
        "required": [],
    },
    "git_worktree_merge": {
        "description": (
            "Merge a worktree branch into main and remove the worktree. "
            "Pass taskId to hit hw/<shortId>/t-<taskId[:8]>. On conflict: "
            "abort — rework the executor to rebase main in their worktree. "
            "Does not auto-spawn VERIFY. After a milestone is on MAIN, "
            "coordinators dispatch one QA task with milestoneVerify=true. "
            "Judge completion ONLY by the stable token in the receipt TEXT: "
            "outcome=merged | outcome=already_merged | "
            "outcome=nothing_to_merge. merged / already_merged mean the "
            "merge actually landed. nothing_to_merge means the branch has "
            "0 commits ahead — NO merge happened this call; verify the "
            "branch and worktree (git_worktree_list / git_worktree_status) "
            "before assuming the work landed. (Structured fields "
            "like already_up_to_date are stripped from what you see — "
            "never wait for them.)"
        ),
        "properties": {
            "branchName": {
                "type": "string",
                "aliases": ["branch_name", "branch", "name"],
                "description": (
                    "Branch to merge. Accepts EITHER the full branch name "
                    "(hw/<shortId>/<name>), OR the worktree directory alias "
                    "(e.g. 'A461-b'), OR the task name. An alias resolves to "
                    "the branch actually bound to that worktree via git "
                    "worktree list; a task name is matched (slug-normalised) "
                    "against the bound branch's task segment."
                ),
            },
            "targetBranch": {"type": "string", "aliases": ["target_branch", "target"]},
            "taskId": {
                "type": "string",
                "aliases": ["task_id"],
                "description": "Optional. Tries hw/<shortId>/t-<taskId[:8]> first.",
            },
            "dryRun": {"type": "boolean", "aliases": ["dry_run", "preflight", "check"],
                "description": "Preflight only: list missing items. No merge, no teardown. Default false."},
        },
        "required": ["branchName"],
    },
    "git_worktree_remove": {
        "description": "Remove a worktree and its branch without merging. Discards changes.",
        "properties": {
            "branchName": {"type": "string", "aliases": ["branch_name", "branch", "name"]},
        },
        "required": ["branchName"],
    },
    "git_worktree_status": {
        "description": (
            "Show branch, dirty flag, and HEAD for an agent worktree. "
            "Pass shortId to inspect a subordinate's worktree."
        ),
        "properties": {
            "shortId": {
                "type": "string",
                "aliases": ["short_id", "agentShortId", "target"],
            },
        },
        "required": [],
    },
    "git_worktree_sync": {
        "description": (
            "Sync MAIN's new commits into your worktree (MAIN → worktree). "
            "No-op (nothing merged, still a success) when the receipt TEXT "
            "says 'already up to date' — judge by that text, not by "
            "structured fields (merged/reason are stripped from what you "
            "see). Untracked files MAIN would overwrite are "
            "auto-moved to .hiveweave/merge-quarantine (recoverable — "
            "listed in the receipt and an inbox notice; the merge still "
            "completes). "
            "mode=merge (default): predicted content conflicts are rejected "
            "BEFORE anything runs (nothing is merged, HEAD unchanged) — "
            "commit or resolve them in your worktree, then retry. "
            "mode=materialize_conflict: merge anyway and leave the conflict "
            "in your worktree so you can resolve it by hand (receipt lists "
            "the conflicted files; checkpoint refuses until that merge is "
            "resolved or aborted). "
            "mode=abort: return the worktree to its pre-merge HEAD. "
            "Prefer this over bare `git merge main`."
        ),
        "properties": {
            "shortId": {
                "type": "string",
                "aliases": ["short_id", "agentShortId", "target"],
                "description": (
                    "Optional. Sync a subordinate's worktree; omit for "
                    "your own."
                ),
            },
            "mode": {
                "type": "string",
                "enum": ["merge", "materialize_conflict", "abort"],
                "aliases": ["mode", "syncMode", "sync_mode",
                            "materializeConflict",
                            "materialize_conflict"],
                "description": (
                    "merge (default) = conflict-safe sync; "
                    "materialize_conflict = keep the conflict in your "
                    "worktree to resolve by hand; abort = abandon an "
                    "in-progress merge."
                ),
            },
        },
        "required": [],
    },
    "git_worktree_checkpoint": {
        "description": (
            "Stage all changes and create a checkpoint commit in the active "
            "worktree. Receipt may include a WARNING about conflicts with "
            "main — resolve early by syncing MAIN into your tree with "
            "git_worktree_sync (or, to resolve the conflict by hand, "
            "git_worktree_sync with mode=materialize_conflict) to avoid "
            "submit-time rejection."
        ),
        "properties": {
            "message": {"type": "string", "aliases": ["commitMessage", "commit_message", "summary"]},
        },
        "required": ["message"],
    },
    # — Network + file ops —
    "webfetch": {
        "description": (
            "Fetch a URL and extract readable text. Optional prompt to "
            "answer from the page. SSRF-blocked."
        ),
        "properties": {
            "url": {"type": "string", "aliases": ["link", "href", "address"]},
            "prompt": {"type": "string", "aliases": ["query", "question", "instruction"]},
        },
        "required": ["url"],
    },
    "move_file": {
        "description": "Move or rename a file or directory to a new location.",
        "properties": {
            "source": {"type": "string", "aliases": ["from", "src", "sourcePath", "source_path"]},
            "destination": {"type": "string", "aliases": ["to", "dst", "destPath", "dest_path", "target"]},
        },
        "required": ["source", "destination"],
    },
    # — Task Ledger tools (Task 4) —
    "create_task": {
        "description": (
            "Write a Task Ledger row. Does not inbox/wake anyone. submitGate is "
            "REQUIRED (docs|unit|module_visual|code_audit|code_audit+*). "
            "Unassigned → created; with assigneeId → claimed unless dependsOn "
            "is unmet (blocked, not claimed). dependsOn = other task ids only "
            "(self-id rejected); waiting on a person is "
            "wait_on(refs=[{kind:agent,…}]). "
            "VERIFY titles stay created. "
            "Coordinator/CEO milestone MAIN QA: milestoneVerify=true. To wake, "
            "call dispatch_task (pass taskId to reuse)."
        ),
        "properties": {
            "title": {"type": "string", "aliases": ["name", "summary"]},
            "description": {"type": "string", "aliases": ["detail", "body"]},
            "priority": {"type": "integer", "aliases": ["level"],
                "description": "1=high, 2=normal (default), 3=low."},
            "dueAt": {"type": "integer", "aliases": ["due_at", "deadline"],
                "description": "Optional due time as epoch milliseconds."},
            "assigneeId": {"type": "string", "aliases": ["assignee_id", "assignee"]},
            "acceptanceRules": dict(RULE_SCHEMA),
            "workspaceMode": dict(WORKSPACE_MODE_SCHEMA),
            "acceptanceCriteria": {"type": "array", "items": {"type": "string"},
                "aliases": ["acceptance_criteria"]},
            "parentTaskId": {"type": "string", "aliases": ["parent_task_id", "parent"]},
            "dependsOn": {"type": "array", "items": {"type": "string"},
                "aliases": ["depends_on"],
                "description": "Other task ids only (self-id rejected). Unmet → blocked (not claimed/woken). VERIFY titles skip auto-block. People-waiting is wait_on(refs=[{kind:agent,…}]), not this list."},
            "expectedModules": {"type": "array", "items": {"type": "string"},
                "aliases": ["expected_modules"]},
            "tags": {
                "type": "array",
                "items": {"type": "string"},
                "aliases": ["tag"],
                "description": (
                    "Tags for the task. Put the task-level delivery plane here "
                    "as `plane:<web|native-desktop|game-engine|cli|library>` — "
                    "on a non-web plane a visual gate is downgraded instead of "
                    "requiring a browser E2E gate that can never pass. A "
                    "downgrade tag is appended automatically."
                ),
            },
            "verifiedFacts": {"type": "array", "items": {"type": "string"},
                "aliases": ["verified_facts"],
                "description": "已核事实：你亲自核验过的现场事实逐条列出，注入任务卡（执行者免盲探索）。只写亲自确认过的。"},
            "contractJson": {
                "type": "object",
                "aliases": ["contract_json", "contract"],
                "description": "Optional slice contract (ready gate + machine acceptance).",
            },
            "force": {
                "type": "boolean",
                "description": (
                    "Create despite a cross-assignee/structured duplicate. "
                    "TRIGGER: only when the previous attempt was rejected "
                    "with 'structured duplicate' / 'similar open task' / "
                    "cross-assignee — pass force=true as a PARAMETER. "
                    "FAILURE: a same-assignee duplicate CANNOT be forced — "
                    "cancel_task the old one instead. TYPICAL ERROR: writing "
                    "[force] into the title does nothing."
                ),
            },
            "submitGate": {
                "type": "string",
                "aliases": ["submit_gate", "gate"],
                "description": (
                    "Required. docs | unit | module_visual | code_audit | "
                    "code_audit+module_visual | code_audit+unit."
                ),
            },
            "milestoneVerify": {
                "type": "boolean",
                "aliases": ["milestone_verify"],
                "description": (
                    "Coordinator/CEO: mint a MAIN-serialized VERIFY: "
                    "milestone QA task."
                ),
            },
            "allowEmptyCriteria": {
                "type": "boolean",
                "aliases": ["allow_empty_criteria"],
                "description": (
                    "Coordinator/CEO only, with milestoneVerify=true: explicit "
                    "approval to mint the VERIFY task with an EMPTY "
                    "acceptanceCriteria list. Recorded as an auditable event "
                    "(empty_criteria_approved) that is later required to "
                    "approve/close that task. Normal path: pass "
                    "acceptanceCriteria."
                ),
            },
        },
        "required": ["title", "description", "submitGate"],
    },
    "claim_task": {
        "description": "Claim a created/unassigned task (created → claimed). Sets you as assignee. Claiming a VERIFY may be refused while a serialized VERIFY is in flight — check get_tasks verify_lock lines first.",
        "properties": {
            "taskId": {"type": "string", "aliases": ["task_id", "id"]},
        },
        "required": ["taskId"],
    },
    "update_task_status": {
        "description": (
            "Set status to running (start or unblock) or blocked. "
            "blocked requires dependsOnTaskIds, wakeAt, or "
            "waitKind='user'/'external' — a block with none is rejected. "
            "dependsOnTaskIds = other task ids only (self-id rejected). "
            "waitKind='user'/'external' = waiting on a person / the outside "
            "world: no auto-unblock path, the platform escalates to your org "
            "parent instead. Waiting for a person keeps the task "
            "running — park with wait_on(refs=[{kind:agent,…}]) and stop; "
            "the platform settles the turn. "
            "Status omitted defaults to running. "
            "blockedReason is a note only, never an unblock path. "
            "running/unblock is refused while depends_on are still unmet."
        ),
        "properties": {
            "taskId": {"type": "string", "aliases": ["task_id", "id"]},
            "status": {"type": "string",
                "description": "Target status: 'running' or 'blocked'. Defaults to 'running'.",
                "enum": ["running", "blocked"]},
            "blockedReason": {"type": "string",
                "aliases": ["blocked_reason", "reason"],
                "description": "Required when blocked. Human-readable note only — auto-unblock is declared via dependsOnTaskIds / wakeAt, never inferred from this text."},
            "dependsOnTaskIds": {"type": "array",
                "items": {"type": "string"},
                "aliases": ["depends_on_task_ids", "dependsOnTaskId",
                            "depends_on_task_id", "dependsOn"],
                "description": "Other task ids only (auto-unblock when all approved/closed). Self-id is rejected. People-waiting is wait_on(refs=[{kind:agent,…}]), not this list. Passing dependsOnTaskIds, wakeAt, or waitKind='user'/'external' is REQUIRED when blocking."},
            "waitKind": {"type": "string",
                "aliases": ["wait_kind"],
                "enum": ["dependency", "timer", "user", "external"],
                "description": "Structured wait kind. Inferred from dependsOnTaskIds (dependency) or wakeAt (timer) when omitted. Use 'user' for waiting on a person's decision, 'external' for waiting on the outside world — no auto-unblock path, the platform escalates these to your org parent. Never inferred from blockedReason text."},
            "wakeAt": {"type": "string",
                "aliases": ["wake_at"],
                "description": "Deadline for timer waits: ISO-8601 datetime (naive = UTC) or epoch milliseconds. Auto-unblocks at this time."},
        },
        "required": ["taskId"],
    },
    "remove_task_dependency": {
        "description": (
            "Remove a depends_on edge from a task you created (creator only; "
            "CEO exempt). For dead/cyclic dependencies that would otherwise "
            "leave the task permanently blocked — the platform cannot remove "
            "edges any other way. Idempotent: removing a non-existent edge "
            "succeeds as no-op. After removal the platform re-evaluates the "
            "task's blocked state and wakes the assignee when it unblocks."
        ),
        "properties": {
            "taskId": {"type": "string", "aliases": ["task_id", "id"],
                "description": "The task whose dependency edge is removed."},
            "dependencyTaskId": {"type": "string",
                "aliases": ["dependency_task_id", "dependsOnTaskId", "depends_on_task_id"],
                "description": "The dependency task id (full id or unique prefix) to remove from the task's depends_on."},
        },
        "required": ["taskId", "dependencyTaskId"],
    },
    "update_progress": {
        "description": "Set task progress 0-100. Does not change status.",
        "properties": {
            "taskId": {"type": "string", "aliases": ["task_id", "id"]},
            "progress": {"type": "integer", "aliases": ["percent"],
                "description": "Progress percentage (0-100)."},
        },
        "required": ["taskId", "progress"],
    },
    "submit_task": {
        # B6 契约单源（缺口 19）：submit.py 的 SUBMIT_TASK_TOOL_DESCRIPTION
        # 是唯一 owner（硬门 + 软失败处方在此常量里）；17 个字段全部由
        # SubmitTaskParams 派生 —— required 也随 pydantic（P0-4 后顶层
        # summary 亦可选：缺失时平台从 deliveryContract.summary 回填，
        # 两者皆缺才由门禁拒；taskId/testsPassed 交给真实门禁回执，
        # 不由参数层硬拦）。
        "description": SUBMIT_TASK_TOOL_DESCRIPTION,
        "properties": _SUBMIT_FIELDS["properties"],
        "required": _SUBMIT_FIELDS["required"],
    },
    "review_task": {
        "description": (
            "Review a submitted task: decision=approve|rework. approve needs "
            "fresh attestation kinds for this task's submitGate/policy — not "
            "bare testsPassed. Prefer consuming the assignee's hung evidence "
            "(unit→test_run, module_visual→browse_e2e, docs→doc_review, "
            "code_audit*→code_audit). CEO: do not self-test as QA or merge "
            "leaf trees (MAIN one-line fixes/diagnostics remain allowed). "
            "Auto-merge: when the approver is the merge owner and the branch "
            "merges cleanly, approve auto-merges into main (receipt says "
            "AUTO-MERGED); only call git_worktree_merge manually on fallback/"
            "conflict. Do NOT expect per-leaf VERIFY spawn. Milestone QA is "
            "dispatch_task(milestoneVerify=true) after MAIN is ready. If approve is rejected "
            "for missing evidence, do not retry — send back for the gate. "
            "VERIFY waive is CEO-only. You cannot approve your own "
            "deliverable (self-review is hard-blocked). A submitted "
            "evidence verdict=FAIL (VERIFY) auto-reroutes approve to "
            "rework — FAIL must be fixed, never silently closed. Receipt "
            "starts with VERDICT: APPROVE or VERDICT: REWORK — always read "
            "it; approve=release-only, rework=needs changes. rework MUST "
            "carry a prescription: file paths in feedback, or "
            "prescriptionKind when the fix is not path-shaped (missing "
            "evidence / wrong state / broken clause)."
        ),
        "properties": {
            "taskId": {"type": "string", "aliases": ["task_id", "id"]},
            "decision": {"type": "string",
                "description": "'approve' (release-only) or 'rework' (needs changes)",
                "aliases": ["verdict"]},
            "feedback": {"type": "string",
                "aliases": ["comment", "reason"]},
            "filesChanged": {
                "type": "array",
                "aliases": ["files_changed", "files"],
                "description": (
                    "Optional: paths YOU reviewed in the assignee worktree. "
                    "When provided, substitutes for the submission's empty/"
                    "wrong evidence.files_changed in the worktree proof gate "
                    "(e.g. pure-doc tasks) — instead of bouncing the task to "
                    "re-submit formality fields."
                ),
            },
            "prescriptionKind": {
                "type": "string",
                "enum": [
                    "path-change",
                    "missing-evidence",
                    "state-mismatch",
                    "clause-violation",
                    "param-invalid",
                ],
                "aliases": ["prescription_kind"],
                "description": (
                    "Required when decision='rework' AND your feedback cannot "
                    "name file paths (evidence/state/clause type rework). "
                    "'missing-evidence' = produce a specific attestation/"
                    "credential; 'state-mismatch' = a task/contract/slice "
                    "field is wrong; 'clause-violation' = breaks an "
                    "acceptance criterion; 'param-invalid' = bad input. "
                    "The kind is the machine-routable half of the "
                    "prescription, your feedback carries the detail. Rework "
                    "with no prescription at all (no kind, no path, no "
                    "filesChanged) is rejected."
                ),
            },
        },
        "required": ["taskId", "decision"],
    },
    "get_tasks": {
        "description": (
            "List Task Ledger rows. Optional status or assigneeId. "
            "Excludes archived. Output includes per-task verify_serial_lock / "
            "waiver / attestation_baseline / latest_audit_verdict hints — read "
            "them before claim/approve to avoid stalls."
        ),
        "properties": {
            "status": {"type": "string"},
            "assigneeId": {"type": "string",
                "aliases": ["assignee_id", "assignee"]},
        },
        "required": [],
    },
    "attest_doc_review": {
        "description": (
            "Machine-check document files (exist; optional minLines). "
            "Creates a doc_review attestation. source=auto prefers your "
            "worktree, else project main. Returns attestationId for "
            "submit_task / review_task. Tag docs_only so approve needs this "
            "kind, not test_run."
        ),
        "properties": {
            "taskId": {"type": "string", "aliases": ["task_id"]},
            "files": {
                "type": "array",
                "description": "Each {path, minLines?}. Paths relative to the chosen root.",
                # P2-1：补 items 形状 —— 只有 {"type":"array"} 时模型端看不到
                # 元素契约（`files: list[Any]` 让它「永不报错」），缺 path 的
                # 调用只能漏到服务层才炸。
                "items": {
                    "type": "object",
                    "properties": {
                        "path": {
                            "type": "string",
                            "description": "File path relative to the chosen root.",
                        },
                        "minLines": {
                            "type": "integer",
                            "description": "Optional minimum LF-line count.",
                        },
                    },
                    "required": ["path"],
                },
            },
            "source": {
                "type": "string",
                "enum": ["auto", "worktree", "main"],
                "aliases": ["workspaceSource", "workspace"],
                "description": "Where to read files. Default auto.",
            },
        },
        "required": ["files"],
    },
    "cancel_task": {
        "description": (
            "Archive a mistaken or obsolete task (coordinator). It leaves "
            "lists and obligations. Prefer unclaim+dispatch when the task "
            "is still needed."
        ),
        "properties": {
            "taskId": {"type": "string", "aliases": ["task_id", "id"]},
            "reason": {
                "type": "string",
                "aliases": ["feedback", "comment", "description", "message", "why", "note"],
                "description": "Why this task is cancelled (audit).",
            },
        },
        "required": ["taskId", "reason"],
    },
    "unclaim_task": {
        "description": (
            "Release a claimed task back to created and clear assignee "
            "(coordinator). Then dispatch_task to the right agent."
        ),
        "properties": {
            "taskId": {"type": "string", "aliases": ["task_id", "id"]},
        },
        "required": ["taskId"],
    },
    "reassign_task": {
        "description": (
            "Transfer assignee and obligation (coordinator/CEO). Messages "
            "alone create no obligation. Wakes the new assignee. A queued "
            "VERIFY stays queued until MAIN is free."
        ),
        "properties": {
            "taskId": {"type": "string", "aliases": ["task_id", "id"]},
            "assigneeId": {
                "type": "string",
                "aliases": ["assignee_id", "to"],
                "description": "New assignee (id, short_id, or 花名).",
            },
            "reason": {"type": "string"},
        },
        "required": ["taskId", "assigneeId"],
    },
    "waive_attestation": {
        "description": (
            "Waive the attestation gate for ONE task. Never all tasks. "
            "Pass reasonKind: tool_failure (tool/upstream failure such as "
            "audit LLM transient outage — you KEEP your approval right) or "
            "quality (real quality exemption — waiving agent cannot later "
            "approve unless small-team sole reviewer). "
            "Copy the entire taskId from the tool receipt; do not truncate. "
            "CEO: look at ledger.scope for that task first; may omit "
            "evidenceAttestationId after looking at that task. "
            "Coordinators must cite a real test_run / browse_e2e / "
            "visual_check / doc_review. Max 2 per task. "
            "Must be CEO-only for VERIFY and docs_only tasks (coordinators: "
            "use attest_doc_review for docs). Never waive a verdict=FAIL "
            "conclusion — waiver covers MISSING attestation only, not a "
            "failed result. reason must be ≥20 chars and state what was "
            "checked."
        ),
        "properties": {
            "taskId": {
                "type": "string",
                "aliases": ["task_id", "id"],
                "description": (
                    "Exactly one task id copied whole from the receipt. "
                    "Not a list, not all, do not truncate."
                ),
            },
            "reason": {"type": "string"},
            "reasonKind": {
                "type": "string",
                "aliases": ["reason_kind", "kind"],
                "description": (
                    "quality (default, real quality exemption — you lose "
                    "approval right) | tool_failure (tool/upstream failure "
                    "such as audit LLM outage — you keep approval right). "
                    "When unsure use quality. NOT for a credential that is "
                    "physically impossible to issue (e.g. code_audit on an "
                    "already-merged branch with no diff): submit already "
                    "records attestation_impossible(reason=tool_limited) and "
                    "consumes it itself — only use this tool to override that "
                    "fact by hand."
                ),
            },
            "evidenceAttestationId": {
                "type": "string",
                "aliases": ["evidence_attestation_id"],
                "description": (
                    "Coordinator: required execution attestation id. "
                    "CEO: optional after looking at this task."
                ),
            },
        },
        "required": ["taskId", "reason"],
    },
    "waive_merge": {
        "description": (
            "Last-resort waiver of merge-before-close (coordinator/CEO). "
            "Prefer git_worktree_merge. After this, close may proceed; "
            "evidence records merge_waived."
        ),
        "properties": {
            "taskId": {"type": "string", "aliases": ["task_id", "id"]},
            "reason": {"type": "string", "description": "Auditable reason (min 20 chars)."},
        },
        "required": ["taskId", "reason"],
    },
    "check_agent_status": {
        "description": (
            "Read-only: busy/idle, disposition, unread_wake. Call this "
            "before claiming someone is busy or nagging a silence. "
            "Pass agentId (花名/short_id/UUID); omit to list the project."
        ),
        "properties": {
            "agentId": {
                "type": "string",
                "aliases": ["agent_id", "name", "target"],
                "description": "花名, short_id, or UUID. Not a role title. Omit to list all.",
            },
        },
        "required": [],
    },
    "check_agent_progress": {
        "description": (
            "CEO read-only snapshot: disposition, open obligations, last "
            "output. Does not send messages or wake anyone."
        ),
        "properties": {
            "agentId": {
                "type": "string",
                "aliases": ["agent_id", "name", "target"],
                "description": "花名, short_id, or UUID.",
            },
        },
        "required": ["agentId"],
    },
    "list_available_mcp": {
        "description": (
            "List MCP servers configured for this project (name / "
            "transport / enabled). Read-only directory — binding is done "
            "in Settings or via the operator."
        ),
        "properties": {},
        "required": [],
    },
    "get_platform_state": {
        "description": (
            "Read-only platform ground truth (gates, ledger, org, runtime) "
            "tagged verified/claimed/unknown. ledger.mine = your actionable "
            "to-dos (empty mine ≠ org done). CEO/mid: read ledger.scope "
            "(includes blocked) before waive/complete. Also "
            "inbox.named_tasks. Trust this over peer chat when they conflict."
        ),
        "properties": {},
        "required": [],
    },
    "git_worktree_create": {
        "description": (
            "Always rejected for agents. Worktrees are created on "
            "hire/dispatch. After approve, git_worktree_merge."
        ),
        "properties": {
            "branchName": {
                "type": "string",
                "aliases": ["branch_name", "branch", "name", "taskName", "task_name", "task"],
            },
            "baseBranch": {
                "type": "string",
                "aliases": ["base_branch", "base"],
            },
        },
        "required": ["branchName"],
    },
    "start_dev_server": {
        "description": (
            "Start the project Vite/dev server on a non-reserved port "
            "(never 4000/5173/4173). Registers pid/cwd/port. Prefer this "
            "over bare npm run dev / vite / python -m app.server. If this "
            "project already has a live process on preferredPort, it is "
            "stopped first (kill-before-start). Another project's process "
            "on that port is never killed — a free port is chosen instead. "
            "If you hold an in-flight VERIFY task, the server is started "
            "against the MAIN project root (not your worktree) so milestone "
            "QA hits merged code. A custom `command` may contain `{port}`, "
            "replaced with the allocated project port. "
            "Stop with stop_dev_server. Extra env goes in the `env` param "
            "(object) — inline `VAR=x cmd` (bash) and `set VAR=x &&` (cmd.exe) "
            "FAIL here (sandboxed Windows spawn shell is pwsh; pass `env={...}` "
            "or use pwsh `$env:VAR='val'; ...`), and `.hiveweave/env.sh` is NOT "
            "sourced on sandboxed Windows hosts."
        ),
        "properties": {
            "command": {
                "type": "string",
                "description": "Optional override. Default: npx vite --host 0.0.0.0 --port <P> --strictPort.",
            },
            "preferredPort": {
                "type": "integer",
                "aliases": ["preferred_port"],
                "description": "Preferred project port. Must not be 4000/5173/4173.",
            },
            "cwd": {
                "type": "string",
                "description": "Working directory relative to workspace. Default: workspace root.",
            },
            "env": {
                "type": "object",
                "additionalProperties": {"type": "string"},
                "description": (
                    "Extra environment variables for the dev-server process "
                    "(e.g. {\"HALYARD_DATA_DIR\": \"D:/.../data\"}). The only "
                    "supported way to set project env for the spawned server."
                ),
            },
        },
        "required": [],
    },
    "run_smoke": {
        "description": (
            "Pre-submit delivery smoke check (自查通道，疏导设计). Boots the "
            "project service per the task's frozen service_smoke contract and "
            "runs the probe script (true protocol client, e.g. boto3) against "
            "it. Call BEFORE submit_task on milestone tasks — a broken "
            "delivery caught here costs 10 seconds, caught by the submit gate "
            "it costs a rejection, caught by the verifier it costs the whole "
            "round. Does NOT change task status."
        ),
        "properties": {
            "taskId": {
                "type": "string",
                "aliases": ["task_id"],
                "description": (
                    "Milestone task id (copy whole from get_tasks). The task "
                    "contract must contain a service_smoke clause."
                ),
            },
        },
        "required": ["taskId"],
    },
    "stop_dev_server": {
        "description": (
            "Stop this project's registered dev server on preferredPort. "
            "Optional pid must match a registry pid for this project. "
            "Uses taskkill /T /PID (never /IM or Stop-Process). Never "
            "kills HiveWeave ports 4000/5173/4173. For bg-bash-/bg-sub- "
            "jobs use job_kill instead."
        ),
        "properties": {
            "preferredPort": {
                "type": "integer",
                "aliases": ["preferred_port", "port"],
                "description": "Project port to stop. Must not be 4000/5173/4173.",
            },
            "pid": {
                "type": "integer",
                "description": (
                    "Optional. Must match a registered pid for this project."
                ),
            },
        },
        "required": ["preferredPort"],
    },
    "lookup_dev_server": {
        "description": (
            "List this project's registered dev servers. Pass preferredPort "
            "to filter one port; omit to list all."
        ),
        "properties": {
            "preferredPort": {
                "type": "integer",
                "aliases": ["preferred_port", "port"],
            },
        },
        "required": [],
    },
    # fixplan #8：交付状态**写者**。无参数 —— 状态是算出来的，不是声明的。
    "mark_delivery_complete": {
        "description": (
            "CEO only. Mark this project's delivery as complete. The platform "
            "re-verifies three ledger facts (open FAIL verdicts, approved-but-"
            "not-closed tasks, your own unread human inbox) and records the "
            "computed state. Takes NO arguments — the state is computed, not "
            "declared."
        ),
        "properties": {},
        "required": [],
    },
    "message_user": {
        "description": (
            "Send a message to the human operator. Assistant text is not "
            "delivered — only this tool is. CEO终验 uses this. "
            "Every such message carries a platform-computed delivery badge "
            "the user sees alongside your text (delivery_state in metadata). "
            "The badge shows the platform's **verified** delivery state and, "
            "once mark_delivery_complete has verified the ledger, the "
            "verification timestamp. Nothing is blocked and your text is never "
            "filtered or reworded — the badge is what the user sees."
        ),
        "properties": {
            "message": {"type": "string", "aliases": ["content", "body", "text"]},
            "priority": {"type": "string", "aliases": ["level"]},
            "images": {
                "type": "array",
                "items": {"type": "string"},
                "description": (
                    "Optional. Images shown to the user with the message "
                    "(效果图/截图). Each item is a data URL, an http(s):// "
                    "image URL, or a screenshot path under .hiveweave/reports/ "
                    "（可传 .hiveweave/reports/ 下的验收截图路径，平台自动内联 "
                    "— 无需自己转 base64）. Max 5 images, each up to ~2MB — "
                    "compress or split into more messages if larger."
                ),
            },
        },
        "required": ["message"],
    },
    "request_code_audit": {
        "description": (
            "One-shot LLM audit of your worktree diff. Required before "
            "submit_task when cumulative code edits exceed 20 lines. "
            "Returns VERDICT PASS/ISSUES. Issues carry a severity tag; the "
            "platform decides what blocks submit. The audit prompt includes "
            "the task's acceptance "
            "criteria — spec-mandated behavior is not a defect. If the LLM "
            "call fails (llm_failed) the platform auto-enqueues a background "
            "retry and notifies you in your inbox when it succeeds; wait for "
            "the notice instead of waive-hunting. Runs on a teammate's "
            "currently-used model when that model differs from yours; "
            "otherwise your own model. One extra LLM call."
        ),
        "properties": {
            "taskId": {
                "type": "string",
                "aliases": ["task_id", "id"],
                "description": "Optional. Omit to audit the current running task / whole worktree.",
            },
            "appealNotes": {
                "type": "string",
                "aliases": ["appeal_notes", "appeal"],
                "description": (
                    "Optional author appeal: if some diff behavior is "
                    "required by the task spec / acceptance criteria (quote "
                    "the spec text and why). Reference only — the audit "
                    "verifies independently and never auto-passes on appeal."
                ),
            },
            "authorId": {
                "type": "string",
                "aliases": ["author_id", "author"],
                "description": (
                    "Optional. Audit the AUTHOR's worktree diff and bind the "
                    "attestation to the author + their task (reviewer pool "
                    "qa/coordinator/ceo only). Use for platform-dispatched "
                    "SYSTEM AUDIT tasks — pass the submitter id from the task "
                    "payload. Omit to audit your own worktree."
                ),
            },
        },
        "required": [],
    },
}

TOOL_PARAM_SCHEMAS["bash_main"] = {
    **TOOL_PARAM_SCHEMAS["bash"],
    "properties": dict(TOOL_PARAM_SCHEMAS["bash"].get("properties") or {}),
    # B6 单源：描述常量住 bash.py，@tool 注册处引用同一份。
    "description": BASH_MAIN_TOOL_DESCRIPTION,
}
# DSH_33 P0: pwsh 一等工具 —— 与 bash 同参数面（command/timeout/background/
# taskId/testEvidence），描述换成 PowerShell 方言契约（单一真源在 bash.py 的
# PWSH_TOOL_DESCRIPTION，避免「bash 描述双副本」那种改一处漏一处）。
TOOL_PARAM_SCHEMAS["pwsh"] = {
    **TOOL_PARAM_SCHEMAS["bash"],
    "properties": {
        **dict(TOOL_PARAM_SCHEMAS["bash"].get("properties") or {}),
        "command": {
            "type": "string",
            "aliases": ["cmd", "run"],
            # B6 单源：方言入参契约住 bash.py 的 PWSH_COMMAND_DESCRIPTION。
            "description": PWSH_COMMAND_DESCRIPTION,
        },
    },
    "description": PWSH_TOOL_DESCRIPTION,
}
# T3.2: pwsh_main = MAIN 位（pwsh 宿主上顶替 bash_main 的第四格）。
# Windows 下 bash/bash_main 被宿主过滤移除，MAIN 里程碑测试 / QA 凭证签发
# 走 pwsh_main（同参数面，test_run 凭证链不受影响）。
TOOL_PARAM_SCHEMAS["pwsh_main"] = {
    **TOOL_PARAM_SCHEMAS["pwsh"],
    "properties": dict(TOOL_PARAM_SCHEMAS["pwsh"].get("properties") or {}),
    # B6 单源：描述常量住 bash.py，@tool 注册处引用同一份。
    "description": PWSH_MAIN_TOOL_DESCRIPTION,
}
TOOL_PARAM_SCHEMAS["browse_main"] = {
    **TOOL_PARAM_SCHEMAS["browse"],
    "properties": dict(TOOL_PARAM_SCHEMAS["browse"].get("properties") or {}),
    "description": (
        "Same as browse, but Chromium cwd is the PROJECT ROOT. QA: "
        "milestone VERIFY / full-site MAIN. CEO: look at the product "
        "(not a test duty). Module visual in your slice stays on browse. "
        "After screenshot, pixels inject into chat."
    ),
}
TOOL_PARAM_SCHEMAS["game_run_case_main"] = {
    **TOOL_PARAM_SCHEMAS["game_run_case"],
    "properties": dict(TOOL_PARAM_SCHEMAS["game_run_case"].get("properties") or {}),
    "description": (
        "Same as game_run_case, but Chromium cwd is the PROJECT ROOT. Use "
        "for milestone VERIFY / MAIN H5 QA. Slice harness stays on "
        "game_run_case."
    ),
}

# ── 专家会诊（P4 模型分级）────────────────────────────────────

TOOL_PARAM_SCHEMAS["consult_expert"] = {
    "description": (
        "Escalate a distilled, hard technical blocker to the 'expert' tier model "
        "(falls back to 'management' tier) for a single focused consultation. "
        "CEO / coordinators / QA lead only — use when stuck or after repeated rework."
    ),
    "properties": {
        "problem": {
            "type": "string",
            "description": "Distilled technical problem statement and exact error/symptom.",
        },
        "context": {
            "type": "string",
            "description": "Minimal relevant code snippets, failing test output, or prior attempts.",
        },
        "expectedOutput": {
            "type": "string",
            "aliases": ["expected_output"],
            "description": "Optional desired answer format (e.g., root cause + concrete patch plan).",
        },
    },
    "required": ["problem"],
}

# ── MAIN 临时 Verifier + 点对点打回闭环 ──────────────────────

TOOL_PARAM_SCHEMAS["run_verifier"] = {
    "description": (
        "Launch an independent, ephemeral MAIN Verifier (uses 'qa' model tier, "
        "read-only on business source code, zero standing org node). Verifies "
        "integrated MAIN directly against raw spec and acceptance criteria; on "
        "attributable defects it bounces directly to the responsible author, "
        "auto-merges their tested fix to MAIN, and re-verifies — WITHOUT waking "
        "you until final [VERIFIER PASS], [VERIFIER FAIL], or [VERIFIER ESCALATED]. "
        "CEO / coordinators only."
    ),
    "properties": {
        "scope": {
            "type": "string",
            "description": "Concise verification scope on MAIN (e.g. 'Milestone 1: S3 CRUD API + UI').",
        },
        "acceptanceCriteria": {
            "type": "array",
            "items": {"type": "string"},
            "aliases": ["acceptance_criteria"],
            "description": "Optional acceptance criteria checklist to verify on MAIN.",
        },
        "targetTaskIds": {
            "type": "array",
            "items": {"type": "string"},
            "aliases": ["target_task_ids"],
            "description": "Optional task IDs covered by this milestone (narrows author manifest).",
        },
        "gateKind": {
            "type": "string",
            "enum": ["auto", "unit", "module_visual"],
            "aliases": ["gate_kind"],
            "description": "Minimum verification gate: 'auto' (default), 'unit', or 'module_visual'.",
        },
        "maxFixRounds": {
            "type": "integer",
            "minimum": 0,
            "maximum": 4,
            "aliases": ["max_fix_rounds"],
            "description": "Maximum peer-to-peer author fix rounds before escalating (default 2, range 0-4).",
        },
    },
    "required": ["scope"],
}

TOOL_PARAM_SCHEMAS["reply_verifier"] = {
    "description": (
        "Reply to a [VERIFIER BOUNCE] after fixing the defect in your worktree. "
        "Pass a fresh green test_run attestationId; the platform deterministically "
        "auto-merges your clean worktree commits to MAIN and wakes the MAIN "
        "Verifier to re-verify without waking the coordinator/CEO. Set "
        "cannotFixReason to escalate immediately on spec ambiguity or wrong module."
    ),
    "properties": {
        "sessionId": {
            "type": "string",
            "aliases": ["session_id"],
            "description": "Verifier session ID copied verbatim from [VERIFIER BOUNCE].",
        },
        "summary": {
            "type": "string",
            "description": "Concise summary of the fix made in your worktree and how you verified it.",
        },
        "testAttestationId": {
            "type": "string",
            "aliases": ["test_attestation_id"],
            "description": "Fresh green test_run attestation_id produced in your worktree after the fix.",
        },
        "cannotFixReason": {
            "type": "string",
            "aliases": ["cannot_fix_reason"],
            "description": "Set only if this defect cannot be fixed unilaterally (escalates to coordinator/CEO).",
        },
    },
    "required": ["sessionId"],
}

# ── 团队开会（docs/spec/team-meeting.md）─────────────────────

TOOL_PARAM_SCHEMAS["start_team_meeting"] = {
    "description": (
        "Open a structured team meeting you chair (CEO/coordinator only). "
        "Attendees then speak in PARALLEL BLIND review — nobody sees "
        "colleagues' raw speeches, only your written direction between "
        "rounds. Topics are discussed one by one, max 3 rounds each, round "
        "3 must conclude. Returns immediately with status=assembling; the "
        "platform assembles attendees (busy ones join when idle, nothing is "
        "cancelled) and runs the rounds. Every attendee including you gets "
        "[MEETING RESULT] when all topics conclude. One active meeting per "
        "project."
    ),
    "properties": {
        "title": {
            "type": "string",
            "description": "One-line meeting title.",
        },
        "topics": {
            "type": "array",
            "aliases": ["topic_list", "agenda"],
            "description": (
                "1..8 concrete questions to decide, in discussion order."
            ),
        },
        "participantIds": {
            "type": "array",
            "aliases": ["participant_ids", "participants", "attendees"],
            "description": (
                "Agent ids to invite (cross-span ok; archived/foreign-"
                "project rejected). You attend as chair automatically."
            ),
        },
    },
    "required": ["title", "topics", "participantIds"],
}

TOOL_PARAM_SCHEMAS["speak_in_meeting"] = {
    "description": (
        "Meeting turns only: submit your speech for the current topic from "
        "your own role's angle. One speech per round; empty content is "
        "rejected and recorded as abstain. You cannot see other attendees' "
        "speeches. After recording, the turn ends."
    ),
    "properties": {
        "content": {
            "type": "string",
            "description": "Your statement for the current topic.",
        },
    },
    "required": ["content"],
}

TOOL_PARAM_SCHEMAS["continue_meeting_round"] = {
    "description": (
        "Chair-only, facilitation turns only: write the direction for the "
        "next round and reopen discussion (max 3 rounds; unavailable at "
        "round 3 — conclude_topic instead). Attendees next see only the "
        "topic, this direction, and already-concluded results."
    ),
    "properties": {
        "direction": {
            "type": "string",
            "aliases": ["next_round_direction", "guidance"],
            "description": (
                "What is unresolved, which positions conflict, what to "
                "address next round."
            ),
        },
    },
    "required": ["direction"],
}

TOOL_PARAM_SCHEMAS["conclude_topic"] = {
    "description": (
        "Chair-only, facilitation turns only: close the current topic with "
        "your conclusion (any round; round 3 MUST). Concluding the last "
        "topic ends the meeting and delivers [MEETING RESULT] to every "
        "attendee. The platform never writes conclusions for you."
    ),
    "properties": {
        "result": {
            "type": "string",
            "aliases": ["conclusion", "decision"],
            "description": "The decision everyone will receive.",
        },
    },
    "required": ["result"],
}


# B6 导入顺序补偿：本文件顶部为契约单源化 import 了 question/org_tools/
# tasks.submit，后者经 services.task shim 连带把 tools.tasks.query 提前
# 导入 —— query.py 的模块级 schema 同步（_expose_task_id/updated_since_to_gate）
# 在 executor 半初始化期 import 不到 TOOL_PARAM_SCHEMAS，会静默跳过且模块
# 缓存后不会重跑。这里在 TOOL_PARAM_SCHEMAS 完整成型后补跑一次（两函数
# 幂等：setdefault + if-not-in）。
def _resync_tasks_query_gate_schemas() -> None:
    try:
        from hiveweave.tools.tasks.query import (
            _expose_task_id_to_gate,
            _expose_updated_since_to_gate,
        )

        _expose_task_id_to_gate()
        _expose_updated_since_to_gate()
    except Exception as exc:  # noqa: BLE001 — 同步失败由别名棘轮测试兜底报警
        log.debug("tasks_query_gate_schema_resync_failed", error=str(exc))


_resync_tasks_query_gate_schemas()


def _resolve_alias_for_tool(arg_name: str, props: dict) -> str | None:
    """Check if arg_name is an alias for any known parameter in this tool.

    Returns the canonical parameter name, or None if unknown.
    """
    # Is it already a canonical name?
    if arg_name in props:
        return arg_name
    # Check aliases
    for prop_name, prop_schema in props.items():
        if arg_name in prop_schema.get("aliases", []):
            return prop_name
    return None


def _resolve_alias_via_pydantic(tool_name: str, arg_name: str) -> str | None:
    """兜底：用工具**自己的 pydantic 参数模型**解析别名，返回 schema 侧的正名。

    为什么需要它（report TEST_DSH_54 #11 的系统形态，2026-09-12）：
    参数别名有两张表 —— 手写的 `TOOL_PARAM_SCHEMAS`（模型可见面）与 pydantic
    模型上的 `json_schema_extra={"aliases": [...]}`（代码强制面）。实测有
    **73 处**别名只存在于后者，于是模型用它天然会说的名字（`dispatch_task` 的
    `to`、`get_tasks` 的 `state`、`submit_task` 的 `conclusion`/`blocking`）
    会被本函数上方判成 `Unknown parameters` 直接拒绝 —— 而代码本来是接受的。
    这正是 #11（`apply_patch.patches[].op`）与"三件套"纪律（`create_task.tags`）
    同一类病：**模型可见的契约 ≠ 代码强制的契约**。

    逐条手工同步两张表已经失败过三次，所以这里改机制：只要**该工具自己的
    pydantic 模型认这个名字**，本门禁就不该拒它。解析尽量落到 schema 侧的正名
    （`blocking` → pydantic 字段 `blocking_issues` → schema 属性 `blockingIssues`），
    保证下游拿到的仍是 schema 契约里的名字。

    安全边界：只对**该工具自身**的参数模型生效（无跨工具泄漏）；schema 里完全
    没有对应属性的名字仍然拒绝（那是真正的未知参数，fail loud）。
    """
    try:
        import hiveweave.tools  # noqa: F401 — 确保 registry 已装填
        from hiveweave.tools.base import _extract_aliases, get_tool_def

        td = get_tool_def(tool_name)
        params = getattr(td, "params_model", None) if td is not None else None
        if params is None:
            return None
        for field_name, field in params.model_fields.items():
            if arg_name == field_name or arg_name in _extract_aliases(field):
                return field_name
    except Exception:
        return None
    return None


def _resolve_alias_normalized(props: dict, arg_name: str) -> str | None:
    """最后兜底：按 camel↔snake 归一比较（`dir_path` ↔ `dirPath`）。

    模型在 camelCase / snake_case 之间摇摆是最常见的形态（同一字段这次写
    `dirPath`、下次写 `dir_path`），两张表不可能穷举。只接受**唯一**归一命中，
    避免把有歧义的名字猜错。归一到 schema 正名后交给 pydantic 是会通过的 ——
    schema 侧的正名本来就是 pydantic 接受的别名。
    """
    def _norm(s: str) -> str:
        return s.replace("_", "").lower()

    target = _norm(arg_name)
    hits = [p for p in props if _norm(p) == target]
    return hits[0] if len(hits) == 1 else None


def _canonical_for_arg(tool_name: str, key: str, props: dict) -> str | None:
    """三段解析（report TEST_DSH_54 #11 的机制修复）：

    1. schema 别名**精确**命中（既有行为，优先）；
    2. 该工具自己的 pydantic 模型认这个名字 ⇒ 取 pydantic 字段名；
    3. 把字段名映射回 schema 正名，精确不成再按 camel↔snake 归一。

    全不命中才判未知参数（保持 fail loud）。

    ⚠ 归一化**只作用于第 2 步拿到的 pydantic 字段名**，不作用于原始 key。
    审计 2026-09-12 实测：若对原始 key 无条件归一，`list_files` 会接受
    `dirpath` / `DIRPATH` 这类**连 pydantic 都不认**的拼写（pydantic 是静默
    丢弃它们的），门禁就比代码强制面更宽了 —— 与本修复的目的正好相反。
    """
    hit = _resolve_alias_for_tool(key, props)
    if hit is not None:
        return hit
    field_name = _resolve_alias_via_pydantic(tool_name, key)
    if not field_name:
        return None
    return _resolve_alias_for_tool(field_name, props) or _resolve_alias_normalized(
        props, field_name
    )


# 批E#3 任务3（审计 named rejection：'branchName': Field required）：
# legacy 路径参数缺漏/未知回执附带的**正确形状样例**（pi validation.ts 模式
# —— 拒绝必带处方：只说缺什么是结论，给可抄样例才是出口）。键 = 工具名。
LEGACY_PARAM_EXAMPLES: dict[str, str] = {
    "git_worktree_merge": (
        '{"branchName": "hw/A461/t-1a2b3c4d", "targetBranch": "main", '
        '"taskId": "<36-char task id>"}  — branchName accepts the full '
        'branch name, OR the worktree alias (e.g. "A461-b"), OR pass '
        'taskId to auto-resolve hw/<shortId>/t-<taskId[:8]>.'
    ),
}


def validate_tool_args(tool_name: str, args: dict) -> tuple[dict, str | None]:
    """Validate and normalize tool arguments against the schema.

    Returns (normalized_args, error_message).
    - normalized_args: args with aliases resolved to canonical names
    - error_message: None if valid, else a helpful message listing
      the tool's expected parameters and what was received
    """
    schema = TOOL_PARAM_SCHEMAS.get(tool_name)
    if schema is None:
        # Fall back to @tool Pydantic schema so legacy path also alias-resolves
        try:
            import hiveweave.tools  # noqa: F401
            from hiveweave.tools.base import get_tool_def

            td = get_tool_def(tool_name)
            if td is not None:
                schema = td.to_llm_schema()
        except Exception:
            schema = None
    if schema is None:
        # Unknown tool — pass through as-is
        return args, None

    props: dict = schema.get("properties", {})
    normalized: dict = {}
    missing: list[str] = []
    unknown: list[str] = []

    # Check required params & resolve aliases (per-tool, no cross-tool leakage)
    for req in schema.get("required", []):
        found = False
        for key, value in args.items():
            if value is None:
                continue
            canonical = _canonical_for_arg(tool_name, key, props)
            if canonical == req:
                normalized[req] = value
                found = True
                break
        if not found:
            missing.append(req)

    # Resolve remaining args through per-tool aliases
    for key, value in args.items():
        if key in normalized:  # already resolved as a required param
            continue
        canonical = _canonical_for_arg(tool_name, key, props)
        if canonical is not None:
            if canonical not in normalized:
                normalized[canonical] = value
        else:
            unknown.append(key)

    # Coerce types: wrap single string → array when schema expects array
    for key, value in list(normalized.items()):
        prop = props.get(key, {})
        if prop.get("type") == "array" and isinstance(value, str):
            normalized[key] = [value]
        elif prop.get("type") == "boolean" and isinstance(value, str):
            normalized[key] = value.lower() in ("true", "1", "yes")
        elif prop.get("type") == "integer" and isinstance(value, str):
            try:
                normalized[key] = int(value)
            except ValueError:
                pass

    if missing:
        expected = ", ".join(f"'{r}'" for r in missing)
        received = ", ".join(f"'{k}'" for k in args.keys()) if args else "(none)"
        example = LEGACY_PARAM_EXAMPLES.get(tool_name)
        example_seg = (
            f" Correct shape example (copy this): {example}" if example else ""
        )
        return normalized, (
            f"Missing required parameters: {expected}. "
            f"You passed: {received}. "
            f"Please retry with the correct parameter names."
            f"{example_seg}"
        )

    if unknown:
        known = ", ".join(f"'{p}'" for p in props.keys())
        unknown_str = ", ".join(f"'{u}'" for u in unknown)
        return normalized, (
            f"Unknown parameters: {unknown_str}. "
            f"Expected: {known}. "
            f"Please retry with correct parameter names."
        )

    return normalized, None


def get_tool_schema_for_llm(tool_name: str) -> dict:
    """Get a clean JSON Schema for sending to the LLM (no aliases, no internals).

    Prefer the hand-tuned ``TOOL_PARAM_SCHEMAS`` entry when present. Otherwise
    fall back to the ``@tool`` registry Pydantic model — never return a bare
    ``additionalProperties: true`` object for a registered tool (that caused
    waive_attestation/cancel_task to arrive with ``parameters: []``).
    """
    schema = TOOL_PARAM_SCHEMAS.get(tool_name)
    if schema is None:
        # Lazy import: avoid circular import at module load
        try:
            import hiveweave.tools  # noqa: F401 — populate registry
            from hiveweave.tools.base import get_tool_def
        except Exception:
            return {"type": "object", "additionalProperties": True}
        td = get_tool_def(tool_name)
        if td is None:
            return {"type": "object", "additionalProperties": True}
        llm = td.to_llm_schema()
        clean_fb: dict = {"type": "object", "properties": {}}
        for name, prop in (llm.get("properties") or {}).items():
            clean_fb["properties"][name] = {
                k: v for k, v in prop.items() if k != "aliases"
            }
        if llm.get("required"):
            clean_fb["required"] = list(llm["required"])
        return clean_fb

    # Deep copy and strip aliases
    clean: dict = {"type": "object"}
    if "description" in schema:
        clean["description"] = schema["description"]
    if "properties" in schema:
        clean["properties"] = {}
        for name, prop in schema["properties"].items():
            clean_prop = {k: v for k, v in prop.items() if k != "aliases"}
            clean["properties"][name] = clean_prop
    if "required" in schema and schema["required"]:
        clean["required"] = schema["required"]
    return clean


def get_tool_description(tool_name: str) -> str:
    """Human/LLM tool description: manual schema first, else @tool registry."""
    desc = TOOL_PARAM_SCHEMAS.get(tool_name, {}).get("description")
    if desc:
        return desc
    try:
        import hiveweave.tools  # noqa: F401
        from hiveweave.tools.base import get_tool_def

        td = get_tool_def(tool_name)
        if td and td.description:
            return td.description
    except Exception:
        pass
    return f"Execute the {tool_name} tool."


async def _emit_tool_execute_after(
    agent_id: str,
    tool_name: str,
    tool_args: dict[str, Any],
    result: dict[str, Any],
) -> None:
    """Fire TOOL_EXECUTE_AFTER lifecycle hooks — fail-open, never affects result.

    Emitted here (the single funnel both the registered pipeline and the
    legacy dispatch results flow through) because agent_id is in scope on
    both paths. Pre-execution failures (args/permission/ask) never emit —
    no tool actually ran.
    """
    try:
        from hiveweave.hooks import TOOL_EXECUTE_AFTER, hooks
        from hiveweave.hooks.handlers import register_builtin_handlers

        register_builtin_handlers()
        await hooks.run(
            TOOL_EXECUTE_AFTER,
            {
                "agent_id": agent_id,
                "tool_name": tool_name,
                "params": tool_args,
                "success": bool(result.get("success")),
                "output": str(result.get("output") or "")[:4000],
            },
            {},
        )
    except Exception as e:  # noqa: BLE001
        log.debug("tool_execute_after_hook_failed", error=str(e))


# 件1（R7 恶化项处置 2026-09-05）：失败→同 agent 同**调用身份**成功后回填解法。
# pending 键 (agent_id, tool_name, call_identity) → {"project_id", "sig", "ts"}；
# 进程级并发用 asyncio.Lock 保护（照 db/meta.py _init_lock 模式）。
# #11（2026-09-11）：键含 call_identity —— 旧键 (agent_id, tool_name) 让
# 「同工具的下一次成功」冒充「同一问题的解」，实测把 read_file 另一个参数
# 的摘要回填进了不存在的 docs/spec.md 条目（错解比无解更贵）。
_PENDING_SOLUTIONS: dict[tuple[str, str, str], dict[str, Any]] = {}
_PENDING_SOLUTIONS_LOCK = asyncio.Lock()
#: pending 兑现窗口 —— 超时视为该失败已被放弃/换路，丢弃防 dict 单调膨胀。
_PENDING_SOLUTIONS_TTL_S = 6 * 3600

# P1-2（审计 2026-09-05）：解法回填脱敏 —— tool_args 按键名脱敏后才写进
# scope='project' 共享 memories，否则 bash command/env 里的密钥（curl -H
# "Authorization: Bearer …"、export API_KEY 等）会经 known_signature_hint
# 广播给全员。键名命中（大小写不敏感）→ 值只落「<已隐藏，长度 N>」；
# 嵌套 dict/list 递归同规则。
_SENSITIVE_KEY_RE = re.compile(
    r"token|secret|password|passwd|authorization|auth|credential|api[-_]?key|env",
    re.IGNORECASE,
)


def _pending_solutions_key(
    agent_id: str, tool_name: str, tool_args: Any
) -> tuple[str, str, str]:
    """pending 身份键 —— 读写两侧**必须**走同一个函数（#11 单一漏斗）。

    键 = ``(agent_id, tool_name, call_identity(tool_name, tool_args))``。
    读写两处各写一次 ``call_identity(...)`` 是"两份实现"，任一侧改动
    （如原地排序 vs 深排序）都会让 pending **永不命中**，而症状是
    「回填静默失效」—— 没有任何报错。集中到此函数，两侧共用。
    """
    from hiveweave.services.failure_signature import call_identity

    return (agent_id or "", tool_name or "", call_identity(tool_name, tool_args))


def _redact_for_shared_solution(value: Any) -> Any:
    """按参数键名递归脱敏（供共享签名条目的解法摘要使用）。"""
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for k, v in value.items():
            if isinstance(k, str) and _SENSITIVE_KEY_RE.search(k):
                out[k] = f"<已隐藏，长度 {len(str(v))}>"
            else:
                out[k] = _redact_for_shared_solution(v)
        return out
    if isinstance(value, list):
        return [_redact_for_shared_solution(v) for v in value]
    return value


def _has_nonempty_param_value(value: Any) -> bool:
    """参数里是否至少有一个非空叶子值（P1-3：空参数解法=零信息量）。"""
    if isinstance(value, dict):
        return any(_has_nonempty_param_value(v) for v in value.values())
    if isinstance(value, list):
        return any(_has_nonempty_param_value(v) for v in value)
    if value is None:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    return True


async def _f10_pending_success_backfill(
    result: dict[str, Any],
    tool_name: str,
    tool_args: dict[str, Any],
    agent_id: str,
) -> None:
    """同 agent **同调用身份**失败后的首次成功 → 把成功参数摘要回填进条目。

    42 轮实测 18/18 hint 无效的根因：条目只有错误原文没有解法，且常由
    失败者自己刚写。回填 = 本次成功调用的参数摘要（≤200 字符，纯机械
    回填，无 LLM 总结；先按键名脱敏，见 _redact_for_shared_solution）。
    命中即清 pending；无 pending 的成功只花一次 dict 查询。

    **#11 调用身份（2026-09-11）**：pending 键从 ``(agent_id, tool_name)``
    改为 ``(agent_id, tool_name, call_identity(tool_name, tool_args))``。
    旧键把「同一工具的下一次成功」当成「同一问题的解」—— 实测
    ``read_file docs/spec.md``（不存在，写 pending）随后一次
    ``read_file {filePath: scripts/main.gd, offset: 440}``（成功）就把后者的
    参数摘要回填进了前者的条目，条目从"镜子"恶化成"错解"。身份 = 操作身份，
    由 ``call_identity`` 定义（详见其 docstring 的三条不变式）。

    **#11-(d) 无 key 时不清 pending（2026-09-11）**：参数为 ``{}`` 时
    ``call_identity`` 恒为 ``tool::{}`` —— 那是"占位身份"而非真实身份，
    用它 pop 会把别人的真 pending 顺手吃掉。此时**直接返回，什么都不动**。

    P1-3（审计）：空参数（{} / 全空值）不回填 ——「已验证解法: {}」会让
    _signature_has_solution 恢复对全员广播「先读它」，正是自指抑制闸要防
    的镜子条目换马甲；无实质参数即消费 pending 后直接弃。

    **回声语义降级（TEST_DSH_64 #2-3，2026-09-19）**：能走到回填的 success
    **参数恒等于失败参数**（同调用身份才 pop 得到 pending）——这是构造性
    事实：「同参重试成功」只说明环境/代码变了，不是「有人验证过这组参数
    是解法」（范畴错误）。故 status 标 ``retried_ok``、写「同参重试:」回声行
    （不复用「已验证解法:」前缀，机检不变式不破），文案改述事实；hint 的
    「已验证解法」携带门只认 verified，回声条目只拿中性提示。

    best-effort，绝不影响工具回执。
    """
    if not result or not result.get("success"):
        return
    try:
        # 无参数 ⇒ 没有身份可键（#11-(d)）：不动 pending。
        if not _has_nonempty_param_value(tool_args):
            return
        identity = _pending_solutions_key(agent_id, tool_name, tool_args)
        async with _PENDING_SOLUTIONS_LOCK:
            pending = _PENDING_SOLUTIONS.pop(identity, None)
        if not pending:
            return
        # 备注①（审计 2026-09-05）：pop 后补 TTL 检查 —— 超窗口的 pending
        # 不兑现（失败方早已换路，迟到的"解法"只会误导）。
        if time.time() - float(pending.get("ts") or 0) > _PENDING_SOLUTIONS_TTL_S:
            return
        try:
            summary = json.dumps(
                _redact_for_shared_solution(tool_args),
                ensure_ascii=False,
                default=str,
            )
        except Exception:  # noqa: BLE001 — 摘要失败降级 str()
            summary = str(_redact_for_shared_solution(tool_args))
        normalized = summary.strip()[:200]
        if normalized in ("{}", "[]", "null", '""', ""):
            return
        # 回声文案（TEST_DSH_64 #2-3）：改述构造性事实，不冒充「已验证解法」。
        solution = (
            "此前有 Agent 以完全相同参数重试成功（说明环境/代码已变化，"
            "非参数问题；同参原样重试可先再试一次）: "
            f"{normalized}"
        )
        from hiveweave.services.failure_signature import (
            SOLUTION_STATUS_RETRIED_OK,
            backfill_solution,
        )

        await backfill_solution(
            pending.get("sig") or "",
            tool_name,
            solution,
            project_id=pending.get("project_id"),
            # module_id 直定位（TEST_DSH_64 #2 修法第 2 步）：pending 存有
            # record_failure_signature 回传的本次条目键，回填按它精确落行。
            module_id=pending.get("module_id") or None,
            status=SOLUTION_STATUS_RETRIED_OK,
        )
    except Exception as e:  # noqa: BLE001
        log.debug("f10_pending_backfill_failed", error=str(e))


# F10（平台修复计划 2026-08-30）：失败签名广播 —— 撞到新失败签名写入项目
# 共享空间（供其他 Agent 前置检索）；命中已知签名的错误回执附 shared-fix 提示
# （让「先查共享空间」从文案变成行为）。
#
# TEST_DSH_47 #6（同签名即时去重）：首撞者按 39 P1-3 设计被抑制提示
# （正确 —— 条目是自己 2 秒前的错误原文），但 105s 后重撞同一堵墙时连
# 「自己刚撞过」都不说。进程内记 (agent_id, sig) → 上次时间戳/次数，
# 短窗内同签名复撞即附即时去重提示（「你 X 秒前刚撞过」）。
# TEST_DSH_62 P7 断链2（2026-09-18）：键**不含 run_id** —— shell 每次调用
# 都是独立 run，含 run_id 会让跨 run 复撞（同一 Agent 2h13m 撞 11 次 head）
# 每次都算首撞、零提示。误标由 600s 时间窗兜底（窗外视为新一轮，不提示）。
_LAST_SEEN_SIG: dict[str, dict[str, Any]] = {}
_LAST_SEEN_SIG_LOCK = threading.Lock()
#: 同签名复撞提示窗口 —— 窗内复撞视为"刚撞过"，窗外视为新一轮尝试。
_LAST_SEEN_SIG_WINDOW_S = 600
_LAST_SEEN_SIG_MAX_KEYS = 2000


def _note_self_repeat_hit(
    agent_id: str, tool_name: str, sig: str | None,
    *, repeat_count: int | None = None, solution_known: bool = False,
) -> str:
    """登记一次失败签名；短窗内同 agent 同签名复撞返回去重提示，否则 ""。

    键 = (agent_id, sig)：签名含上下文（工具/路径），天然按"同一堵墙"
    计数；agent_id 并键防跨 agent 误标。**不含 run_id**（TEST_DSH_62 P7
    断链2）：shell 每次调用是独立 run，TEST_DSH_47 #6 当初并上 run_id 是
    防"跨 run 误标"，但复撞判定本就有 600s 时间窗兜底 —— 窗外视为新一轮
    尝试、不提示，去掉 run_id 不会把久远 run 误标成"刚撞过"，却能让**窗口
    内**的跨 run 复撞（每次调用一个 run 的常态）真正触发「X 分钟前已撞过」。
    纯内存 best-effort（复撞发生在分钟级窗口，重启丢失无碍），容量有界。

    ``repeat_count``（T9，2026-09-29）：同参连击计数（execute 入口登记）。
    ≥ SELF_REPEAT_ESCALATE_AT 时提醒文案升级为强处方——同参连击 3+ 次
    说明 inbox 软提醒已被无视，该升级处置强度（见 T9 块注释）。

    ``solution_known``（P1-3，TEST_DSH_93）：共享池已有该签名的**已验证
    解法**（known_signature_notice 命中 solution 档）时为 True —— 尾句
    不再说「未必已有已验证解法，别等现成答案」（那是给模型错误事实：
    04:24:24 实测 SELF_REPEAT 与 SHARED_FIX 两条相反/互斥处方同批到达）。
    条目内键 ``first_ts``（P1-3）：本轮连撞的首撞时刻 —— 窗口断裂即新
    一轮（count 仍跨轮累计，#N 语义不变），供处方冲突消解做
    「回声成功 vs 首撞」时序（``_self_repeat_streak_started_at`` 读它）。
    """
    if not sig:
        return ""
    key = f"{agent_id}|{sig}"
    now = time.time()
    with _LAST_SEEN_SIG_LOCK:
        if len(_LAST_SEEN_SIG) >= _LAST_SEEN_SIG_MAX_KEYS:
            stale = sorted(
                _LAST_SEEN_SIG.items(), key=lambda kv: kv[1].get("ts", 0)
            )[: _LAST_SEEN_SIG_MAX_KEYS // 2]
            for k, _ in stale:
                _LAST_SEEN_SIG.pop(k, None)
        entry = _LAST_SEEN_SIG.get(key)
        if entry is None:
            _LAST_SEEN_SIG[key] = {
                "ts": now, "count": 1, "tool": tool_name, "first_ts": now,
            }
            return ""
        elapsed = now - float(entry.get("ts", now))
        count = int(entry.get("count", 1)) + 1
        updates: dict[str, Any] = {"ts": now, "count": count, "tool": tool_name}
        if elapsed > _LAST_SEEN_SIG_WINDOW_S:
            # 窗口断裂 = 新一轮连撞：首撞时刻重置（#N 累计语义不动）。
            updates["first_ts"] = now
        entry.update(updates)
    if elapsed > _LAST_SEEN_SIG_WINDOW_S:
        return ""
    if elapsed < 60:
        ago = f"{int(elapsed)} 秒前"
    else:
        ago = f"{elapsed / 60:.1f} 分钟前"
    if repeat_count is not None and repeat_count >= SELF_REPEAT_ESCALATE_AT:
        return (
            f"[SELF REPEAT #{count} via {tool_name}] "
            + self_repeat_prescription(repeat_count, tool_name)
        )
    # P1-3：尾句按 solution_known 分流 —— 已有已验证解法时指路照做，
    # 不再断言「未必已有解法」（与 SHARED_FIX 同批互斥 = 错误事实）。
    tail = (
        "共享池已有该签名的已验证解法（见 [shared fix] 通知）—— 直接照做，"
        "勿等新答案。"
        if solution_known
        else "共享池该签名未必已有已验证解法，别等现成答案。"
    )
    return (
        f"[SELF REPEAT #{count} via {tool_name}] 你 {ago}刚撞过同一失败"
        f"（{sig[:80]}）—— 同一写法原样重试无效，直接换路执行；{tail}"
    )


def _self_repeat_streak_started_at(agent_id: str, sig: str | None) -> float | None:
    """本轮连撞首撞时刻（秒）—— P1-3 处方冲突消解的时序锚（无记录 ⇒ None）。"""
    if not sig:
        return None
    with _LAST_SEEN_SIG_LOCK:
        entry = _LAST_SEEN_SIG.get(f"{agent_id}|{sig}")
        if not entry:
            return None
        first = float(entry.get("first_ts") or 0)
        return first or None


def _merge_conflicting_prescriptions(
    self_note: str,
    echo_text: str,
    *,
    echo_verified_ms: int | None,
    streak_started_s: float | None,
) -> str:
    """P1-3（TEST_DSH_93）：相反处方同批到达 ⇒ 合并为一条，按证据新近度定序。

    病灶（04:24:24 实锤）：SHARED_FIX 回声「同参重试曾成功，可先原样重试」
    与 SELF_REPEAT「同一写法原样重试不会通过」同回合投给同一 agent ——
    两条相反处方，模型只能掷硬币。消解规则（repair-plan 第 4 扥）：
    按「同签名最近一次验证成功」排序 —— 本轮连撞的失败证据永远比历史
    回声新（回声成功必然早于「刚刚又失败」），故动作处方以 SELF_REPEAT
    为准（不原样重试、换路）；回声降级为历史事实标注。唯一例外：回声的
    成功时刻**晚于本轮首撞**（墙在连撞中途被清过）⇒ 时序补充说明允许
    换路前至多一次同参重试。冲突必须显式标注，不许静默二选一。
    """
    lines = [self_note]
    lines.append(
        "[处方冲突消解] 同一失败签名本回合到达两条相反处方：共享回声"
        f"「{echo_text.strip()[:120]}」与上方「勿原样重试、直接换路」。"
        "按证据新近度排序：你本轮刚刚仍在失败（晚于任何历史成功）⇒ 动作"
        "以「不原样重试、直接换路」为准；回声仅说明该墙历史上被同参重试"
        "穿过，不构成现在的重试依据。"
    )
    if (
        echo_verified_ms is not None
        and streak_started_s is not None
        and echo_verified_ms > streak_started_s * 1000
    ):
        lines.append(
            "（时序补充：该同参成功发生在你本轮首撞**之后** —— 墙可能已清；"
            "换路前可至多同参重试一次，再失败立即换路。）"
        )
    return "\n".join(lines)


def reset_self_repeat_hits_for_tests() -> None:
    """测试用：清空复撞记忆。"""
    with _LAST_SEEN_SIG_LOCK:
        _LAST_SEEN_SIG.clear()


# ── T9（2026-09-29）：同参连续重复升级处置 ────────────────────
# 病灶（S15 朝露，101 run 长项目实测）：`[SELF_REPEAT]` inbox 提醒发了多轮
# 毫无效果——提醒与回执物理分离（health_notice 独立通道的设计取舍）在
# 「上下文被裁剪线洗掉新鲜工具输出」的结构病面前失效：模型每轮看到的世界
# 一样，于是每轮做一样的事。修法（重复侧升级，挂在同参重复检测点）：
# ① 连续同参 ≥3 次 → 回执文本从提醒升级为**强处方**（回执 = 模型下一轮
#   必读的东西，不再指望它去 inbox 翘课）；
# ② 第 N 次起（默认 5，env 可调）→ **直接拒绝执行**该调用（回执 = 强处方，
#   算一次平台拒绝、不消耗上游工具/LLM）。
# 「连续」口径：进程内 per-agent 单槽——同 agent 换了调用身份立即清零，
# 间隔超过 _SELF_REPEAT_STREAK_WINDOW_S 也清零（跨 wake 的合法重读不算连坐）。

#: 连续同参达到该次数即升级为强处方（< 拒绝阈值时仍执行，回执附处方）。
SELF_REPEAT_ESCALATE_AT = 3

#: 拒绝阈值 env（HIVEWEAVE_SELF_REPEAT_REFUSE_THRESHOLD）——默认 5。
_SELF_REPEAT_REFUSE_ENV = "HIVEWEAVE_SELF_REPEAT_REFUSE_THRESHOLD"
_SELF_REPEAT_REFUSE_DEFAULT = 5

#: 同参连击的记忆窗口：距上次同身份调用超过该秒数 ⇒ 视为新序列（清零）。
#: 对齐 _LAST_SEEN_SIG_WINDOW_S 的分钟级口径——S15 的死循环是分钟级连发，
#: 跨小时的合法重读不该被连坐。
_SELF_REPEAT_STREAK_WINDOW_S = 600

#: 豁免工具：commit_turn 是等待契约的合法连发（waiting → wake → 再 waiting），
#: 且已有专属治理（duplicate 信号 + doom limit 8 + 门禁），不进本机制。
_SELF_REPEAT_EXEMPT_TOOLS = frozenset({"commit_turn"})

# per-agent 单槽：{"identity": str, "count": int, "ts": float, "tool": str}
_SELF_REPEAT_STREAKS: dict[str, dict[str, Any]] = {}
_SELF_REPEAT_STREAKS_LOCK = threading.Lock()
_SELF_REPEAT_STREAKS_MAX_AGENTS = 2000


def _self_repeat_refuse_threshold() -> int:
    """拒绝阈值：env 覆盖，默认 5；clamp 到 ≥ ESCALATE_AT+1（保住处方带）。"""
    raw = os.environ.get(_SELF_REPEAT_REFUSE_ENV)
    if raw is None or not raw.strip():
        return _SELF_REPEAT_REFUSE_DEFAULT
    try:
        value = int(raw.strip())
    except ValueError:
        return _SELF_REPEAT_REFUSE_DEFAULT
    return max(value, SELF_REPEAT_ESCALATE_AT + 1)


def self_repeat_action(count: int) -> str:
    """按连续同参次数定处置：``"allow"`` / ``"escalate"`` / ``"refuse"``。"""
    if count >= _self_repeat_refuse_threshold():
        return "refuse"
    if count >= SELF_REPEAT_ESCALATE_AT:
        return "escalate"
    return "allow"


def self_repeat_prescription(count: int, tool_name: str, *, refused: bool = False) -> str:
    """强处方文案——事实 + 下一步（对齐提示词规范：失败现场处方）。"""
    head = (
        f"[SELF_REPEAT ESCALATED] 你已连续 {count} 次用完全相同的参数调用 "
        f"'{tool_name}' —— 该路径无效，重复不会产生新信息。"
    )
    tail = (
        "停下：换方法（换工具/换参数/换路径），或用 send_message 向上级"
        "说明卡点求助。禁止再次发起完全相同的调用。"
    )
    if refused:
        tail = (
            "本次调用已被平台拒绝执行（未运行，无新副作用）。停下：换方法"
            "（换工具/换参数/换路径），或用 send_message 向上级说明卡点求助。"
            "禁止再次发起完全相同的调用。"
        )
    return head + tail


def _note_same_identity_call(agent_id: str, tool_name: str, tool_args: Any) -> int:
    """登记一次调用，返回该 agent 当前**连续**同身份调用次数（本次计入，1 起）。

    身份 = ``call_identity(tool_name, tool_args)``（failure_signature 的同一份
    规范化，键序归一、值不洗白）。换身份立即清零；同身份但间隔超过
    _SELF_REPEAT_STREAK_WINDOW_S 也清零。豁免工具恒返 0（不计数）。
    纯内存 best-effort，容量有界（LRU 式砍半，同 _LAST_SEEN_SIG）。
    """
    if tool_name in _SELF_REPEAT_EXEMPT_TOOLS:
        return 0
    from hiveweave.services.failure_signature import call_identity

    identity = call_identity(tool_name, tool_args)
    key = agent_id or ""
    now = time.time()
    with _SELF_REPEAT_STREAKS_LOCK:
        if len(_SELF_REPEAT_STREAKS) >= _SELF_REPEAT_STREAKS_MAX_AGENTS:
            stale = sorted(
                _SELF_REPEAT_STREAKS.items(), key=lambda kv: kv[1].get("ts", 0)
            )[: _SELF_REPEAT_STREAKS_MAX_AGENTS // 2]
            for k, _ in stale:
                _SELF_REPEAT_STREAKS.pop(k, None)
        entry = _SELF_REPEAT_STREAKS.get(key)
        if (
            entry is not None
            and entry.get("identity") == identity
            and now - float(entry.get("ts", 0)) <= _SELF_REPEAT_STREAK_WINDOW_S
        ):
            entry["count"] = int(entry.get("count", 1)) + 1
            entry["ts"] = now
            entry["tool"] = tool_name
            return int(entry["count"])
        _SELF_REPEAT_STREAKS[key] = {
            "identity": identity, "count": 1, "ts": now, "tool": tool_name,
        }
        return 1


def reset_self_repeat_streaks_for_tests() -> None:
    """测试用：清空同参连击记忆。"""
    with _SELF_REPEAT_STREAKS_LOCK:
        _SELF_REPEAT_STREAKS.clear()


# ── 批29 N4（2026-10-09）：跨 run 累计拒绝击杀 ────────────────
# 病灶（第六轮 s24 磐石实测）：12:56-14:34 以**完全相同参数**轮询
# halyard/core/store.py 70 次（25 放行 + 45 拒绝）仍不终止——模型学会了
# 「等 10 分钟窗口衰减 → 原样重试」：T9 连击是 per-agent 单槽 + 600s 窗，
# 窗口一滑连击清零重计，拒绝永远只发生在「窗口内快连」的爆发段；而
# run 级 doom-loop 击杀（×3）只覆盖单 run，轮询分散在多 run 永不触发。
# 修法（最小侵入，与既有 ≥3/≥5 语义兼容）：
# ① per-(agent_id, args_hash) 维护**累计拒绝计数**——跨窗口保留，窗口只
#   控制 streak 的连续性判定与升级节奏，不控制累计总量（修「等衰减」绕过）；
# ② 累计拒绝 ≥ 阈值（env HIVEWEAVE_SELF_REPEAT_CUMULATIVE_KILL，默认 12）
#   ⇒ 击杀升级：回执从「本次拒绝」升为「此参数组合已死——禁止再用」，并
#   带 self_repeat_kill 标记——由 streaming 桥接 → _execute_tools →
#   tool_loop 复用 doom-loop 击杀路径做 **run 级**收口（status=error），
#   不再只是单调用拒绝。已死后同参调用**即视即杀**（不必再等 streak 攒到 5）
#   ——「禁止再用」必须可执行，否则击杀后下一个 run 又白送 4 次放行。
# 边界（如实登记）：纯内存 best-effort，**进程重启即失忆**（跨重启累计
# 需落 agent_events/memories，过重，本批拍板接受）；键含 args_hash 截断
# 为 sha256 前 16 位，容量有界（LRU 式砍半，同 _SELF_REPEAT_STREAKS）。

#: 跨 run 累计击杀阈值 env（HIVEWEAVE_SELF_REPEAT_CUMULATIVE_KILL）——默认 12。
_SELF_REPEAT_CUMULATIVE_KILL_ENV = "HIVEWEAVE_SELF_REPEAT_CUMULATIVE_KILL"
_SELF_REPEAT_CUMULATIVE_KILL_DEFAULT = 12

# per-(agent, args_hash)：
# {"count": int, "first_ts": float, "last_ts": float, "tool": str}
_SELF_REPEAT_CUMULATIVE: dict[str, dict[str, Any]] = {}
_SELF_REPEAT_CUMULATIVE_LOCK = threading.Lock()
_SELF_REPEAT_CUMULATIVE_MAX_KEYS = 4000


def _self_repeat_cumulative_kill_threshold() -> int:
    """累计击杀阈值：env 覆盖，默认 12；clamp 到 ≥1（击杀以发生过拒绝为前提）。"""
    raw = os.environ.get(_SELF_REPEAT_CUMULATIVE_KILL_ENV)
    if raw is None or not raw.strip():
        return _SELF_REPEAT_CUMULATIVE_KILL_DEFAULT
    try:
        value = int(raw.strip())
    except ValueError:
        return _SELF_REPEAT_CUMULATIVE_KILL_DEFAULT
    return max(value, 1)


def _self_repeat_cumulative_key(
    agent_id: str, tool_name: str, tool_args: Any
) -> str:
    """累计键 = ``agent_id|sha256(call_identity)[:16]``（有界，同连击身份口径）。"""
    from hiveweave.services.failure_signature import call_identity

    identity = call_identity(tool_name, tool_args)
    args_hash = hashlib.sha256(
        identity.encode("utf-8", errors="replace")
    ).hexdigest()[:16]
    return f"{agent_id or ''}|{args_hash}"


def _note_self_repeat_refusal(
    agent_id: str, tool_name: str, tool_args: Any
) -> int:
    """登记一次平台拒绝，返回该 (agent, args_hash) 的**累计**拒绝数（本次计入）。

    与 streak 的决定性差异：**跨窗口保留**——600s 窗滑动不清零重计，
    「等衰减后原样重试」在累计口径下仍递增。豁免工具恒返 0。
    """
    if tool_name in _SELF_REPEAT_EXEMPT_TOOLS:
        return 0
    key = _self_repeat_cumulative_key(agent_id, tool_name, tool_args)
    now = time.time()
    with _SELF_REPEAT_CUMULATIVE_LOCK:
        if len(_SELF_REPEAT_CUMULATIVE) >= _SELF_REPEAT_CUMULATIVE_MAX_KEYS:
            stale = sorted(
                _SELF_REPEAT_CUMULATIVE.items(),
                key=lambda kv: kv[1].get("last_ts", 0),
            )[: _SELF_REPEAT_CUMULATIVE_MAX_KEYS // 2]
            for k, _ in stale:
                _SELF_REPEAT_CUMULATIVE.pop(k, None)
        entry = _SELF_REPEAT_CUMULATIVE.get(key)
        if entry is None:
            _SELF_REPEAT_CUMULATIVE[key] = {
                "count": 1, "first_ts": now, "last_ts": now, "tool": tool_name,
            }
            return 1
        entry["count"] = int(entry.get("count", 1)) + 1
        entry["last_ts"] = now
        return int(entry["count"])


def _peek_self_repeat_cumulative(
    agent_id: str, tool_name: str, tool_args: Any
) -> int:
    """读当前累计拒绝数（不递增）——已死组合的「即视即杀」判定用。"""
    if tool_name in _SELF_REPEAT_EXEMPT_TOOLS:
        return 0
    key = _self_repeat_cumulative_key(agent_id, tool_name, tool_args)
    with _SELF_REPEAT_CUMULATIVE_LOCK:
        entry = _SELF_REPEAT_CUMULATIVE.get(key)
        return int(entry.get("count", 0)) if entry else 0


def self_repeat_kill_prescription(tool_name: str, cumulative: int) -> str:
    """击杀处方——比拒绝处方更强一级：参数组合已死，禁止再用。"""
    return (
        f"[SELF_REPEAT KILL] 此参数组合在本任务内已死：'{tool_name}' 已被"
        f"平台累计拒绝 {cumulative} 次（跨 run 累计）——**禁止再用**。"
        "必须换工具/换参数/换路径，或用 send_message 向上级上报此卡点。"
        "同参再次调用会被立即拒绝并终止当前 run。"
    )


def reset_self_repeat_cumulative_for_tests() -> None:
    """测试用：清空跨 run 累计拒绝记忆。"""
    with _SELF_REPEAT_CUMULATIVE_LOCK:
        _SELF_REPEAT_CUMULATIVE.clear()


def _append_self_repeat_prescription(
    result: dict[str, Any], tool_name: str, count: int
) -> dict[str, Any]:
    """把强处方追加进工具回执正文（升级带：3 ≤ count < 拒绝阈值）。

    处方只走 ``output``（回执正文 = 模型下一轮必读）；**绝不碰 ``error``**
    —— error 逐字等于真错误是批次 4 立下的回执纪律（AST 守卫
    test_no_result_error_concatenation_left_for_notices 钉死），T9 不豁免。
    output 为空（失败回执常态）时 content=output 直接呈现处方——真错误
    此前已连 seen 两次，第 3 次起新信息是处方而非重复报错原文（原错误
    仍在 inbox 提醒与 run ledger 的 error 字段里可考）。
    只动正文、不动 success/blocked 等事实位——本轮调用照常生效。
    """
    prescription = self_repeat_prescription(count, tool_name)
    out = dict(result)
    existing = out.get("output")
    out["output"] = (
        f"{existing}\n\n{prescription}" if existing else prescription
    )
    return out


async def _emit_unclassified_sample(
    sample: object, tool_name: str, agent_id: str
) -> None:
    """把「事实位归因判不出来」的样本落 ``agent_events``（fixplan #15）。

    为什么需要这一步：``finalize_tool_result`` 是**同步函数、拿不到 agent_id**，
    所以它只把样本挂在 ``out["unclassified_sample"]`` 上。**消费方就是这里** ——
    与 #13 的 ``llm/unknown_error_samples.flush_unknown_samples`` 对称
    （那边由 ``http_stream`` 的错误收口落库）。

    ⚠ 样本**必须从结果里 pop 掉**（见调用点）：它是内部诊断字段，混进模型可见的
    工具回执只会让模型困惑，还可能被它当成一个可用参数。
    ⚠ best-effort：绝不因它影响工具回执。
    """
    try:
        if not isinstance(sample, dict) or not sample:
            return
        from hiveweave.services.event_audit import event_audit

        await event_audit.log(
            agent_id=agent_id,
            project_id="",
            event_type="fact_position_unclassified_sample",
            payload={**sample, "tool": tool_name},
        )
    except Exception as e:  # noqa: BLE001 — 诊断旁支，绝不能挂掉工具回执
        log.warning("fact_position_sample_emit_failed", error=str(e)[:200])


async def _f10_result_hooks(
    result: dict[str, Any],
    tool_name: str,
    tool_args: dict[str, Any],
    agent_id: str,
    *,
    repeat_count: int | None = None,
) -> dict[str, Any]:
    if not isinstance(result, dict):
        return result
    # #15：先取走归因样本（无论成功/失败都取），再走其余 hook。
    # pop 而不是 get —— 见 `_emit_unclassified_sample` 的 docstring。
    _sample = result.pop("unclassified_sample", None)
    if _sample:
        await _emit_unclassified_sample(_sample, tool_name, agent_id)
    # T9（2026-09-29）升级带：3 ≤ 连续同参次数 < 拒绝阈值 → 回执正文追加
    # 强处方。成功路径也要追加——S15 死循环正是**成功**的 read_file 重复；
    # 置于 success 早退之前才能覆盖它。
    if (
        repeat_count is not None
        and SELF_REPEAT_ESCALATE_AT <= repeat_count < _self_repeat_refuse_threshold()
    ):
        result = _append_self_repeat_prescription(result, tool_name, repeat_count)
    if not result or result.get("success"):
        return result
    try:
        from hiveweave.db.meta import get_agent_project_id
        from hiveweave.services.failure_signature import (
            NOTICE_TIER_RETRY_ECHO,
            NOTICE_TIER_SOLUTION,
            known_signature_notice,
            note_distinct_hitter,
            record_failure_signature,
            signature_echo_verified_at,
        )

        project_id = await get_agent_project_id(agent_id) or None
        error = result.get("error") or ""
        if not error:
            return result
        # 归因一句话（供共享条目 / 前置提示使用）。判定顺序见
        # failure_signature.attribution_of —— 方言不兼容必须先于 blocked。
        from hiveweave.services.failure_signature import attribution_of

        _attr = attribution_of(result)
        rec = await record_failure_signature(
            project_id=project_id,
            agent_id=agent_id,
            tool_name=tool_name,
            error=error,
            attribution=_attr,
        )
        # 件1（R7 处置）：写入成功即记 pending —— 同 agent **同调用身份**
        # 随后一次成功执行时回填成功参数摘要作为解法
        # （_f10_pending_success_backfill）。
        # #11（2026-09-11）：键含 call_identity(tool_name, tool_args)。
        # 无实质参数（{} / 全空值）**不记 pending** —— 它的 call_identity 恒为
        # `tool::{}`（共享的占位身份），既不可能被自己精确兑现，又会让所有
        # 无参数失败互相覆盖。无参数失败本就无解法可回填（P1-3），不记最干净。
        if (
            isinstance(rec, dict)
            and rec.get("written")
            and project_id
            and _has_nonempty_param_value(tool_args)
        ):
            # ⚠ 复用**写侧带回的签名**（rec["sig"]，带 root 归一），不自己
            # 再算 signature_of(error) —— 那是不带 root 的另一份签名，回填
            # 时对不上写侧记忆行（#5 修复的「同一事实两处判」变体）。
            _sig_for_pending = rec.get("sig")
            if _sig_for_pending:
                _pending_key = _pending_solutions_key(
                    agent_id, tool_name, tool_args
                )
                async with _PENDING_SOLUTIONS_LOCK:
                    _now_s = time.time()
                    for _k in [
                        k
                        for k, v in _PENDING_SOLUTIONS.items()
                        if _now_s - v.get("ts", 0) > _PENDING_SOLUTIONS_TTL_S
                    ]:
                        _PENDING_SOLUTIONS.pop(_k, None)
                    _PENDING_SOLUTIONS[_pending_key] = {
                        "project_id": project_id,
                        "sig": _sig_for_pending,
                        # TEST_DSH_64 #2 修法第 2 步：pending 带上本次条目的
                        # module_id（record_failure_signature 回传值），回填
                        # 靠它直接定位条目，取代 sig[:48] 前缀扫描落行。
                        "module_id": rec.get("module_id"),
                        "ts": _now_s,
                    }
        # agent_id 传入供自指抑制留日志；条目无解法信息时不广播（镜子提示）
        # 39 审计 P1-3：首撞者不发自指提示——"先读它"只指向**别人**的条目
        # （首撞者刚写完条目，内容是自己 2 秒前的错误原文，读了零信息量）。
        # TEST_DSH_62 P7 断链3（2026-09-18）：删掉 `pre_source != agent_id`
        # 的按人自指门 —— 它与 hint 内部的**内容量门**
        # （_signature_has_solution：条目须带已验证解法行或实质根因）叠成
        # 真空：本人复撞自己首撞的条目、哪怕解法已被回填也拿不到任何提示。
        # 镜子条目（占位根因、无解法行）在 hint 侧就被拦下，按人门控不再
        # 需要；hint 现在自带解法原文，自指命中 = 直接拿到解法，不再是
        # "读自己 2 秒前写的镜子"。
        preexisting = bool(isinstance(rec, dict) and rec.get("preexisting"))
        # ── 提示改走独立通道（批次 4 附项，2026-09-11）────────────
        # 此前两类提示都 `result["error"] +=` —— 工具回执于是对"工具返回了
        # 什么"撒谎（DSH 设计笔记 2026-07-08-repeat-tool-guard.md:58 明确
        # 否决），且与真错误同格 ⇒ 被习得性跳读（R7 恶化项的机制）。
        # 现在走 platform_notice 独立投递；`error` 字段只保留真错误。
        # TEST_DSH_70 P2-1：**拆成两条、各带显式幂等键** —— 此前两类合并成
        # 一条正文（嵌 "#N" 与 "X 分钟前" 时变字段），inbox 落正文哈希键 ⇒
        # 47 条通知逐条字节不同、去重全失效（正文时变字段击败幂等键）。
        # 签名 id（复用写侧带回的 rec["sig"]，带 root 归一）是稳定身份。
        _rec_sig = (
            rec.get("sig") if isinstance(rec, dict) else None
        ) or ""
        _sig_id16 = (
            hashlib.sha256(_rec_sig.encode("utf-8", errors="replace")).hexdigest()[:16]
            if _rec_sig
            else ""
        )
        # tool_name 传参（TEST_DSH_64 #2-5 二元组门）：hint 的条目定位 =
        # (signature, tool_name) 元组精确等值 —— 没有工具名它宁可不广播，
        # 也不按签名子串乱串。
        notice = (
            await known_signature_notice(
                project_id, error, agent_id=agent_id, tool_name=tool_name
            )
            if preexisting
            else None
        )
        _tier = notice[1] if notice else None
        # TEST_DSH_47 #6：同签名即时去重 —— 首撞者被抑制 shared-fix
        # 提示是正确的，但复撞时至少要告诉它"自己刚撞过"。
        # （sig 同样复用写侧带回的那份 —— 本去重是进程内自比，换签名来源
        # 会自我不一致。键不含 run_id（P7 断链2），跨 run 复撞同样命中。）
        # solution_known（P1-3）：共享池已有已验证解法 ⇒ SELF_REPEAT 尾句
        # 指路照做，不再说「未必已有解法」（04:24:24 互斥处方实测病灶）。
        _self_note = _note_self_repeat_hit(
            agent_id, tool_name, _rec_sig or None, repeat_count=repeat_count,
            solution_known=(_tier == NOTICE_TIER_SOLUTION),
        )
        _bucket = int(time.time() // _LAST_SEEN_SIG_WINDOW_S)
        if notice and _self_note and _tier == NOTICE_TIER_RETRY_ECHO:
            # P1-3（TEST_DSH_93）：相反处方同批到达 ⇒ 合并为一条投递，
            # 不再同批下发两条（回声「可先重试」 vs 连撞「勿重试」）。
            # 时序证据（同签名最近验证成功 vs 本轮首撞）只在这条罕见
            # 路径上多查一次。
            _echo_ms = await signature_echo_verified_at(
                project_id, error, agent_id=agent_id, tool_name=tool_name
            )
            _started = _self_repeat_streak_started_at(agent_id, _rec_sig or None)
            await deliver_notice(
                agent_id,
                _merge_conflicting_prescriptions(
                    _self_note,
                    notice[0],
                    echo_verified_ms=_echo_ms,
                    streak_started_s=_started,
                ),
                kind=KIND_SELF_REPEAT,
                project_id=project_id,
                wake=False,
                idempotency_key=(
                    f"sigmerge|{agent_id}|{tool_name}|{_sig_id16}|{_bucket}"
                ),
            )
        else:
            if notice:
                # 节流（P2-1 ③）：同 (接收人, 签名, 工具, 档位) 未变 ⇒
                # inbox 幂等键不变 ⇒ 不重复广播；条目升级（回声 → 真解法）
                # 档位变化 ⇒ 新键 ⇒ 升级后的解法仍能广播一次。
                await deliver_notice(
                    agent_id,
                    notice[0],
                    kind=KIND_SHARED_FIX,
                    project_id=project_id,
                    wake=False,
                    idempotency_key=(
                        f"sigfix|{agent_id}|{tool_name}|{_sig_id16}|{_tier}"
                    ),
                )
            # 节流（P2-1 ③）：正文嵌 "#N / X 分钟前" 逐条不同，正文哈希键必然
            # 失效 ⇒ 显式键 + 600s 时间桶：同桶至多落一条，跨桶允许新提醒。
            if _self_note:
                await deliver_notice(
                    agent_id,
                    _self_note,
                    kind=KIND_SELF_REPEAT,
                    project_id=project_id,
                    wake=False,
                    idempotency_key=(
                        f"sigself|{agent_id}|{tool_name}|{_sig_id16}|{_bucket}"
                    ),
                )
        # #16-③ 组织级升级：撞到者并入 distinct_hitters，精确命中 3/5/8
        # 档时向**该 agent** 投递一条组织级信号（诊断「N 人各撞一遍却无
        # 任何反应」的 R7 恶化项）。与上面的提示同走独立通道。
        if project_id:
            org_text = await note_distinct_hitter(
                project_id=project_id,
                signature_key=(
                    rec.get("sig") if isinstance(rec, dict) else None
                ) or "",
                tool_name=tool_name,
                agent_id=agent_id,
            )
            if org_text:
                await deliver_notice(
                    agent_id,
                    org_text,
                    kind=KIND_ORG_ESCALATION,
                    project_id=project_id,
                    wake=False,
                )
    except Exception as e:  # noqa: BLE001
        log.debug("f10_failure_signature_hook_failed", error=str(e))
    return result


# ── ToolExecutor ───────────────────────────────────────────

class ToolExecutor:
    """Routes tool calls to implementations with permission gating +
    sandbox checks + output truncation.

    Usage:
        executor = ToolExecutor(permission_service, approval_service)
        result = await executor.execute(agent_id, "bash",
                                        {"command": "ls"}, workspace_path)
        # result: {"success": bool, "output": str, "error": str | None}
    """

    def __init__(
        self,
        permission_service: PermissionService,
        approval_service: ApprovalService,
        review_llm_callback: ReviewLLMCallback | None = None,
        oneshot_llm_callback: Any = None,
    ) -> None:
        self.permission = permission_service
        self.approval = approval_service
        self.review_llm_callback = review_llm_callback
        self.oneshot_llm_callback = oneshot_llm_callback
        # Service instances for high-level orchestration tools
        self._org = OrgService()
        self._inbox = InboxService()
        self._charter = CharterService()
        self._roster = RosterService()
        self._skills = SkillRegistryService()
        self._templates = TemplateService()

    # ── Public API ────────────────────────────────────────

    @staticmethod
    def _unknown_tool_error(name: str) -> str | None:
        """工具名不可达时返回带纠正建议的错误文案，可达返回 ``None``。

        可达 = ``@tool`` 注册表 ∪ ``LEGACY_DISPATCH_TOOLS``（_dispatch 分支）。
        """
        # 先导入 hiveweave.tools 触发注册表填充（@tool 装饰器在导入时执行）。
        import hiveweave.tools  # noqa: F401
        from hiveweave.tools.base import _TOOL_REGISTRY
        from hiveweave.tools.pipeline import (
            LEGACY_DISPATCH_TOOLS,
            build_unknown_tool_error,
        )

        known = set(_TOOL_REGISTRY) | set(LEGACY_DISPATCH_TOOLS)
        if name in known:
            return None
        return build_unknown_tool_error(name, known)

    async def _execute_mcp_tool(
        self,
        agent_id: str,
        public_name: str,
        tool_args: dict[str, Any],
    ) -> dict[str, Any]:
        """mcp__<server>__<raw> 分流执行（45 轮 #9 MCP 接线）。

        顺序对齐 DSH：可达性（表反解）→ 绑定 → 权限（通用 matrix：硬门
        与 denied/ask glob 在 evaluate_detailed 里已先行）→ call_tool。
        表 miss 时先按需重同步一次再判，server 降级给可操作文案。
        """
        from hiveweave.services import mcp_supervisor
        from hiveweave.services.mcp import mcp_service

        entry = mcp_supervisor.get_tool_entry(public_name)
        if entry is None:
            await mcp_supervisor.ensure_agent_tools_synced(agent_id)
            entry = mcp_supervisor.get_tool_entry(public_name)
        if entry is None:
            return self._error(
                f"Unknown MCP tool '{public_name}' — server not synced or "
                "degraded (tools invisible). Check the MCP server status "
                "and the agent's binding. "
                "RETRY[action=check_mcp_server_and_binding]"
            )
        if not await mcp_supervisor.agent_can_use(agent_id, public_name):
            return self._error(
                f"MCP tool '{public_name}' belongs to server "
                f"'{entry.server}', which is not bound to this agent. Bind "
                "it with the bind_mcp tool; if the server is not in "
                "list_available_mcp, the operator must configure it first. "
                "RETRY[action=use_bind_mcp_tool]"
            )
        decision, reason = await self.permission.evaluate_detailed(
            agent_id, public_name, tool_args
        )
        if decision == "deny":
            log.info(
                "mcp_tool_denied",
                agent_id=agent_id,
                tool=public_name,
                reason=(reason or "")[:200],
            )
            return self._error(
                f"[PERMISSION DENY] {reason or 'denied by policy'}"
            )
        if decision == "ask":
            # MCP 调用暂无审批通道（stdio/http 直连）：ask 规则按无人值守
            # 语义确定性拒绝并指路（对齐 command_guard unattended 处理）。
            return self._error(
                f"[ASK RULE] '{public_name}' is configured as ask — MCP "
                "tools have no approval channel. Remove the ask rule or "
                "deny explicitly. RETRY[action=adjust_ask_tools_config]"
            )
        try:
            output = await mcp_service.call_tool(
                entry.server, entry.raw_name, tool_args
            )
        except Exception as e:  # noqa: BLE001 — 下游错误转回执不炸父
            return self._error(
                f"MCP call failed on '{public_name}': "
                f"{type(e).__name__}: {e}"
            )
        return {"success": True, "output": output, "error": None}

    @staticmethod
    def audit_registered_tools() -> list[dict]:
        """F3 死工具对账：注册清单 ↔ 可调用实现。

        启动自检用。返回未接线/不可调用的工具名单（空 = 全部可用）：
        - ``@tool`` 注册表：execute_fn 缺失或不可调用 → 死工具
          （出现在工具表 = 对 Agent 的承诺，未接线 = 承诺不兑现）。
        - legacy 评审套件：必须仍由 ``_dispatch`` 兜底 —— 这里是静态对账
          注册集合本身（6 个 legacy 名是否都登记在 LEGACY_DISPATCH_TOOLS）；
          实际接线由 ``_dispatch`` 的分支覆盖验证。调用方（main.py 启动）
          把结果写入启动日志 —— 有「已注册但不可调用」即红线告警。
        """
        import hiveweave.tools  # noqa: F401
        from hiveweave.tools.base import _TOOL_REGISTRY
        from hiveweave.tools.pipeline import LEGACY_DISPATCH_TOOLS

        problems: list[dict] = []
        for name, td in _TOOL_REGISTRY.items():
            fn = getattr(td, "execute_fn", None)
            if fn is None or not callable(fn):
                problems.append({
                    "name": name,
                    "kind": "registered_no_impl",
                    "note": "registered in @tool registry but execute_fn missing",
                })
        legacy_handled = frozenset({
            "review", "run_code_review", "run_security_audit", "run_tests",
            "run_perf_audit", "run_full_review",
        })
        for name in sorted(LEGACY_DISPATCH_TOOLS):
            if name not in legacy_handled:
                problems.append({
                    "name": name,
                    "kind": "legacy_not_dispatched",
                    "note": "declared legacy tool but _dispatch has no branch",
                })
        return problems

    async def execute(
        self,
        agent_id: str,
        tool_name: str,
        tool_args: dict[str, Any],
        workspace_path: str,
        project_root: str | None = None,
    ) -> dict[str, Any]:
        """Execute a tool call. Returns {success, output, error}.

        workspace_path: agent write sandbox (worktree for executors).
        project_root: project directory for read sandbox (defaults to inferred).
        """
        # 1. Strip hiveweave__ prefix
        name = tool_name
        if name.startswith("hiveweave__"):
            name = name[len("hiveweave__"):]

        log.info("tool.execute", agent_id=agent_id, tool=name,
                 args_preview=str(tool_args)[:200])

        # ── T9（2026-09-29）：同参连续重复升级处置 ─────────────
        # 每个进入执行器的调用在此登记连击（单一漏斗，registered / legacy /
        # MCP 三条路径全覆盖）。达到拒绝阈值 ⇒ 不执行、直接回强处方（算一次
        # 平台拒绝：blocked=True + 从未派发 runner_failed，与护栏拒绝同形，
        # 供 stall 归因分流；不走 _f10_result_hooks——拒绝不是工具失败，
        # 不写共享签名池）。升级带（3 ≤ count < 拒绝阈值）照常执行，回执
        # 追加强处方——由各路径汇聚点的 _f10_result_hooks(repeat_count=…) 完成。
        # 批29 N4：跨 run 累计拒绝 ≥ 击杀阈值 ⇒ 升级为击杀回执（带
        # self_repeat_kill 标记，tool_loop 复用 doom-loop 击杀路径收口整个
        # run）；已死组合（累计已过阈值）同参调用**即视即杀**，不必再等
        # streak 攒到拒绝阈值——「等窗口衰减再原样重试」从此每 run 首撞即死。
        _cumulative_before = _peek_self_repeat_cumulative(agent_id, name, tool_args)
        _repeat_count = _note_same_identity_call(agent_id, name, tool_args)
        if (
            self_repeat_action(_repeat_count) == "refuse"
            or _cumulative_before >= _self_repeat_cumulative_kill_threshold()
        ):
            _cumulative = _note_self_repeat_refusal(agent_id, name, tool_args)
            if _cumulative >= _self_repeat_cumulative_kill_threshold():
                log.warning(
                    "self_repeat_cumulative_kill",
                    agent_id=agent_id, tool=name, cumulative=_cumulative,
                    threshold=_self_repeat_cumulative_kill_threshold(),
                )
                refusal = self._error(
                    self_repeat_kill_prescription(name, _cumulative)
                )
                refusal["blocked"] = True
                refusal["fact"] = "runner_failed"
                refusal["self_repeat_kill"] = True
                return refusal
            log.warning(
                "self_repeat_refused",
                agent_id=agent_id, tool=name, count=_repeat_count,
            )
            refusal = self._error(
                self_repeat_prescription(_repeat_count, name, refused=True)
            )
            refusal["blocked"] = True
            refusal["fact"] = "runner_failed"
            return refusal

        # ── 1.1 MCP 工具分流（45 轮 #9）──────────────────────
        # mcp__<server>__<raw> 名不在 @tool 注册表——必须先于未知工具
        # fast-fail 分流。绑定即用 + 通用门禁（硬门/denied/ask glob 与
        # 绑定校验在 _execute_mcp_tool 内，无 MCP 特殊权限分支）。
        if name.startswith("mcp__"):
            result = await self._execute_mcp_tool(agent_id, name, tool_args)
            result = await _f10_result_hooks(
                result, name, tool_args, agent_id, repeat_count=_repeat_count
            )
            if result.get("output"):
                result["output"] = self._maybe_save_large_output(
                    result["output"], agent_id, name, workspace_path
                )
            # 与 registered 路径同漏斗（审计 L2）：pending 兑现回填 +
            # TOOL_EXECUTE_AFTER 钩子，未来新 handler 不对 MCP 调用隐身
            await _f10_pending_success_backfill(
                result, name, tool_args, agent_id
            )
            await _emit_tool_execute_after(agent_id, name, tool_args, result)
            return result

        # ── 1.2 未知工具 fast-fail（必须早于权限评估）────────
        # DSH_33 实测：19 次模型幻觉工具名（self.bash / self.get_tasks …）
        # 全部走完 120s 审批超时才失败 —— 权限层对未注册名落 mode 兜底
        # "ask"，legacy _dispatch 的 Unknown tool 分支一次都没执行到。
        # 顺序即修复：可达性先于授权判定 —— 不存在的工具没有"是否允许"
        # 的问题（对齐 DSH：runner/lookup 失败先于 denial 归因）。
        unknown_error = self._unknown_tool_error(name)
        if unknown_error is not None:
            log.info("tool.unknown", agent_id=agent_id, tool=name)
            # tool_failed 归因（非 blocked）：blocked 语义专指护栏拒绝，
            # 未知工具是工具层查找失败，供 stall 检测走 tool_fail 计数。
            return self._error(unknown_error)

        # ── New pipeline path (Phase 2 migration) ──────────
        # Try the registered tool pipeline first. If the tool is registered
        # (via @tool decorator), it goes through Pydantic validation +
        # unified security checks + permission evaluation.
        # If the tool is NOT registered, fall through to the legacy path.
        from hiveweave.tools.file import infer_project_root
        from hiveweave.tools.pipeline import execute_registered_tool, ToolContext

        resolved_root = project_root or infer_project_root(workspace_path)

        # Build context for orchestration tools that need service access
        ctx = ToolContext(
            org=self._org,
            inbox=self._inbox,
            charter=self._charter,
            roster=self._roster,
            skills=self._skills,
            templates=self._templates,
            permission=self.permission,
            approval=self.approval,
            review_llm_callback=self.review_llm_callback,
            oneshot_llm_callback=self.oneshot_llm_callback,
            extra={"project_root": resolved_root},
        )

        registered_result = await execute_registered_tool(
            tool_name=name,
            raw_args=tool_args,
            agent_id=agent_id,
            workspace_path=workspace_path,
            permission=self.permission,
            approval=self.approval,
            ctx=ctx,
        )
        if registered_result is not None:
            # Tool was handled by the new pipeline — apply truncation and return
            if registered_result.get("output"):
                registered_result["output"] = self._maybe_save_large_output(
                    registered_result["output"], agent_id, name, workspace_path
                )
            registered_result = await _f10_result_hooks(
                registered_result, name, tool_args, agent_id,
                repeat_count=_repeat_count,
            )
            # 件1：工具成功返回汇聚点（registered 路径）—— pending 兑现回填
            await _f10_pending_success_backfill(
                registered_result, name, tool_args, agent_id
            )
            await _emit_tool_execute_after(
                agent_id, name, tool_args, registered_result
            )
            return registered_result

        # ── Legacy path (unregistered tools) ───────────────
        # 1.5. Validate & normalize args against schema — auto-correct
        # parameter name mistakes (e.g. LLM passes "query" → canonical "pattern")
        normalized_args, validation_error = validate_tool_args(name, tool_args)
        if validation_error:
            log.info("tool.args_invalid", agent_id=agent_id, tool=name,
                     error=validation_error[:200])
            _err = self._error(f"Parameter error in '{name}': {validation_error}")
            _err["fact"] = "bad_args"
            return _err
        tool_args = normalized_args

        # 2. Permission evaluation
        deny_reason: str | None = None
        try:
            if hasattr(self.permission, "evaluate_detailed"):
                decision, deny_reason = await self.permission.evaluate_detailed(
                    agent_id, name, tool_args
                )
            else:
                decision = await self.permission.evaluate(
                    agent_id, name, tool_args
                )
        except Exception as exc:  # noqa: BLE001
            log.error("permission.evaluate_failed", error=str(exc))
            # 同属「命令从未派发」——与本批五处 deny 对称置 runner_failed
            # （审计 [4]；否则 (0,0) 桶继续残留不可机器区分的失败）。
            _err = self._error(f"Error: Permission check failed: {exc}")
            _err["blocked"] = True
            _err["fact"] = "runner_failed"
            return _err

        if decision == "deny":
            # 如实提示：硬门 / 用户 deny / 工具表 原因 + 角色指引
            from hiveweave.services.policy import infer_role_family
            from hiveweave.tools.pipeline import build_deny_hint

            agent_info = await meta_db.get_agent_by_id(agent_id)
            family = infer_role_family(agent_info or {})
            deny_result = self._error(build_deny_hint(name, family, deny_reason))
            # H3: 权限拒绝是平台护栏，不是模型空转 —— 标记 blocked 供 stall 分流
            # s3-clone_06 P0-4：命令从未派发（runner 未执行）→ 一并置
            # runner_failed，否则落 (0,0) 桶与"未知失败"不可机器区分。
            deny_result["blocked"] = True
            deny_result["fact"] = "runner_failed"
            return deny_result

        if decision == "ask":
            # F5：同指纹最近已超时一次 → 同 run 内不再发起第二次；无人值守
            # 模式直接走替代方案（不再空等 120s）。
            from hiveweave.services.approval import (
                APPROVAL_TIMEOUT_HINT,
                UNATTENDED_DENY_HINT,
                approval_timeout_marked,
                is_unattended_mode,
            )

            _pid = None
            try:
                _agent_row = await meta_db.get_agent_by_id(agent_id)
                _pid = (_agent_row or {}).get("project_id")
            except Exception:
                _pid = None
            if approval_timeout_marked(agent_id, name, tool_args):
                _deny = self._error(
                    APPROVAL_TIMEOUT_HINT
                    + "\n[approval fingerprint re-try blocked] 同一审批请求在"
                    "本回合内已超时一次，不再重复等待。请改走可审计的替代方案。"
                )
                _deny["blocked"] = True
                _deny["fact"] = "runner_failed"
                return _deny
            if await is_unattended_mode(_pid):
                # 本分支没有发起过审批请求（直接走替代方案）⇒ 不得复用描述
                # 「超时 120s、未批准也未拒绝」的 APPROVAL_TIMEOUT_HINT ——
                # 那是给模型错误事实（TEST_DSH_55 报告 §3 第 6 条）。
                _deny = self._error(UNATTENDED_DENY_HINT)
                _deny["blocked"] = True
                _deny["fact"] = "runner_failed"
                return _deny
            # Request approval (120s timeout)
            try:
                await self.approval.request_permission(
                    agent_id=agent_id,
                    tool_name=name,
                    tool_args=tool_args,
                    description=f"Agent {agent_id} wants to use {name}",
                )
            except PermissionTimeout as exc:
                # H3: 平台拒绝（审批超时）≠ 模型空转 —— 与注册路径（pipeline）
                # 对齐标记 blocked 供 stall 分流；文案走降级路径（A-1 P0-3）。
                # P1-4：pinged 时附「已 ping / 无人在线」事实位（空串零成本）。
                from hiveweave.services.approval import (
                    APPROVAL_TIMEOUT_HINT,
                    approval_ping_fact_line,
                )

                deny_result = self._error(
                    APPROVAL_TIMEOUT_HINT + approval_ping_fact_line(exc)
                )
                deny_result["blocked"] = True
                deny_result["fact"] = "runner_failed"
                return deny_result
            except PermissionRejected as exc:
                deny_result = self._error(f"Permission rejected: {exc}")
                deny_result["blocked"] = True
                deny_result["fact"] = "runner_failed"
                return deny_result
            except Exception as exc:  # noqa: BLE001
                # 同上：审批通道自身异常也是「从未派发」→ 对称置位（审计 [4]）
                _err = self._error(f"Error: Approval request failed: {exc}")
                _err["blocked"] = True
                _err["fact"] = "runner_failed"
                return _err

        # 3. Dispatch to the tool implementation
        try:
            result = await self._dispatch(
                name, tool_args, agent_id, workspace_path
            )
        except Exception as exc:  # noqa: BLE001
            log.error("tool.dispatch_failed", tool=name, error=str(exc))
            # 批 2（I3+I4）：兜底不再裸 `self._error` 早返回（无 blocked/fact、
            # 绕过唯一漏斗 = L9-1）—— 走两处兜底的唯一实现统一盖戳，与
            # pipeline 同一次改动（拆开 = 位在但生产者不在）。
            from hiveweave.tools.fact_positions import dispatch_failure_result

            result = dispatch_failure_result(name, exc)
            # 样本/事件通道与正常路径对齐：unclassified_sample 由 hooks 落
            # agent_events（漏斗只放进 dict，不猜 agent_id）。
            result = await _f10_result_hooks(
                result, name, tool_args, agent_id, repeat_count=_repeat_count
            )
            await _emit_tool_execute_after(agent_id, name, tool_args, result)
            return result

        # 4. Normalize result shape — R7: 统一工具返回契约
        # 所有工具必须返回 {success, output, error} 三字段。此处作为单一保障点，
        # 为任何遗漏字段的工具补默认值（success=True / output="" / error=None），
        # 确保下游消费方（agent / conversation store）总能拿到一致结构。
        #
        # L3（2026-09-11）：**两条执行器的 normalize 尾共用同一漏斗**
        # （`tools/fact_positions.py::finalize_tool_result`）—— 事实位归因
        # 只有一处实现，新增护栏分支时无论走哪条执行器都无法绕过。
        # 此前 pipeline 与 executor 各写一份归一逻辑，事实位只能靠"对称"
        # 维持（executor.py:3007 的旧注释自己承认了这点），修一处必漏另一处。
        from hiveweave.tools.fact_positions import finalize_tool_result

        result = finalize_tool_result(name, result)

        # 5. Apply large-output truncation (layer 1)
        if result.get("output"):
            truncated = self._maybe_save_large_output(
                result["output"], agent_id, name, workspace_path
            )
            result["output"] = truncated

        result = await _f10_result_hooks(
            result, name, tool_args, agent_id, repeat_count=_repeat_count
        )

        # 件1：工具成功返回汇聚点（legacy 路径）—— pending 兑现回填
        await _f10_pending_success_backfill(result, name, tool_args, agent_id)

        await _emit_tool_execute_after(agent_id, name, tool_args, result)

        return result

    # ── Dispatch ─────────────────────────────────────────

    async def _dispatch(
        self,
        name: str,
        args: dict[str, Any],
        agent_id: str,
        workspace_path: str,
    ) -> dict[str, Any]:
        """Route to the specific tool implementation by name."""
        if name in (
            "review", "run_code_review", "run_security_audit", "run_tests",
            "run_perf_audit", "run_full_review",
        ):
            review_type_map = {
                "review": "full_review",
                "run_code_review": "code_review",
                "run_security_audit": "security_audit",
                "run_tests": "test_review",
                "run_perf_audit": "perf_audit",
                "run_full_review": "full_review",
            }
            review_type = review_type_map[name]
            file_paths = args.get("filePaths") or []
            test_files = args.get("testFiles") or []
            return await execute_review(
                review_type=review_type,
                file_paths=file_paths,
                test_files=test_files,
                workspace_path=workspace_path,
                call_llm=self.review_llm_callback,
            )

        # Unknown tool — contract 02 error handling. 正常已被 execute() 的
        # fast-fail 拦在权限评估之前；此处兜底 _dispatch 的直接调用者，
        # 文案同样带纠正路径（不留裸 "Unknown tool"）。
        return self._error(
            self._unknown_tool_error(name) or f"Unknown tool: {name}"
        )

    # SSRF 防护：禁止访问内网地址
    _SSRF_BLOCKED_HOSTS = frozenset({
        "localhost", "127.0.0.1", "0.0.0.0", "::1",
        "169.254.169.254",  # 云元数据
        "metadata.google.internal",
    })

    @staticmethod
    def _is_ssrf_blocked(host: str) -> bool:
        """Check if a host is an internal/blocked address."""
        host_lower = host.lower().rstrip(".")
        if host_lower in ToolExecutor._SSRF_BLOCKED_HOSTS:
            return True
        # Block private IP ranges
        try:
            import ipaddress
            ip = ipaddress.ip_address(host_lower)
            return ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved
        except ValueError:
            pass  # Not an IP, it's a hostname
        # Block common internal hostnames
        if host_lower.endswith(".internal") or host_lower.endswith(".local"):
            return True
        return False

    # ── Output truncation (layer 1) ──────────────────────

    def _maybe_save_large_output(
        self,
        output: str,
        agent_id: str,
        tool_name: str,
        workspace_path: str,
    ) -> str:
        """If output exceeds thresholds, save full to file and return preview.

        契约 02:
          - threshold: > 2000 lines OR > 50KB
          - file: .hiveweave/tool_outputs/<agent_id>_<ts>_<safe_tool>.txt
          - cap: 10MB per file
          - preview: head/tail with per-line + total char dual-cap
            (truncation is last-resort; tools must shrink upstream)
        """
        if not output:
            return output

        lines = output.split("\n")
        byte_len = len(output.encode("utf-8", errors="replace"))

        if len(lines) <= TOOL_OUTPUT_MAX_LINES \
                and byte_len <= TOOL_OUTPUT_MAX_BYTES:
            return output

        file_path = self._save_tool_output_file(
            output, agent_id, tool_name, workspace_path
        )

        from hiveweave.conversation.token_utils import build_tool_output_preview

        return build_tool_output_preview(output, file_path)

    @staticmethod
    def _save_tool_output_file(
        output: str,
        agent_id: str,
        tool_name: str,
        workspace_path: str,
    ) -> str:
        """Save the full output to a temp file; return the file path.

        R6: 文件名内嵌创建时间戳（{agent_id}_{ts}_{tool}.txt），写入时 mtime
        也同步记录创建时间。cleanup_tool_outputs 据此判断保留期。
        """
        base_dir = workspace_path or os.getcwd()
        out_dir = Path(base_dir) / ".hiveweave" / "tool_outputs"
        out_dir.mkdir(parents=True, exist_ok=True)

        timestamp = int(time.time() * 1000)
        safe_name = _SAFE_NAME_RE.sub("_", tool_name)
        filename = f"{agent_id}_{timestamp}_{safe_name}.txt"
        full_path = out_dir / filename

        encoded = output.encode("utf-8", errors="replace")
        if len(encoded) > TOOL_OUTPUT_FILE_MAX_BYTES:
            capped = encoded[:TOOL_OUTPUT_FILE_MAX_BYTES]
            capped += (
                f"\n\n... [file capped at "
                f"{TOOL_OUTPUT_FILE_MAX_BYTES} bytes]"
            ).encode("utf-8")
        else:
            capped = encoded

        try:
            full_path.write_bytes(capped)
        except OSError as exc:
            log.warning("tool_output.save_failed", error=str(exc))
            return f"<save failed: {exc}>"

        return str(full_path)

    @staticmethod
    def cleanup_tool_outputs(workspace_path: str | None = None) -> None:
        """Delete tool output files older than the retention period (7 days).

        R6: 清理机制 —— 在 main.py 的 lifespan 启动阶段对每个项目工作区调用
        本方法（见 main.py "tool_outputs_cleaned"）。用文件 mtime 判断创建时间，
        删除超过 TOOL_OUTPUT_RETENTION_DAYS（7 天）的临时文件。文件名中的时间戳
        仅用于可读性，实际保留期判断以 mtime 为准（对齐 Elixir/TS 7 天保留策略）。
        """
        base_dir = workspace_path or os.getcwd()
        out_dir = Path(base_dir) / ".hiveweave" / "tool_outputs"
        if not out_dir.exists():
            return

        now = time.time()
        retention_s = TOOL_OUTPUT_RETENTION_DAYS * 86400

        for entry in out_dir.iterdir():
            try:
                mtime = entry.stat().st_mtime
                if now - mtime > retention_s:
                    entry.unlink()
            except OSError:
                continue

    # ── Helpers ──────────────────────────────────────────

    @staticmethod
    def _error(message: str) -> dict[str, Any]:
        """Build an error result dict."""
        return {"success": False, "output": "", "error": message}
