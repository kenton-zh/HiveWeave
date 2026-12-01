"""Unified tool execution pipeline.

All registered tools go through this pipeline:
1. Registry lookup
2. Pydantic parameter validation + alias normalization
3. Permission evaluation (deny/ask/allow)
4. Security checks (auto-injected based on ``security_level``)
5. Tool execution
6. Result normalization (ToolResult → dict, forward-compat dict wrapping)

The pipeline replaces the 450-line ``_dispatch`` if-elif chain in
``executor.py``. Tools registered via ``@tool`` are automatically routed;
unregistered tools fall through to the legacy ``_dispatch`` path.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any
import difflib
import inspect
import structlog

from .base import _TOOL_REGISTRY, ToolDef
from .result import ToolResult

from hiveweave.services.policy import COORDINATOR_WRITE_PREFIXES

log = structlog.get_logger()

# BUG-9: these tools must land in the agent's write worktree, never project root.
# P0-2（TEST_DSH_93）：shell 三件也必须在列 —— 事故里 A720 的 4 个直推提交
# 是 `git add -A` + `git commit` 经 pwsh 打在 MAIN 上的；只守 write_file /
# apply_patch 等于给写隔离开了个正门旁边的侧门。
# ⚠ 显式要 MAIN 的通道是 `bash_main` / `pwsh_main`（不在本集合），不受影响。
_WRITE_REQUIRE_WORKTREE_TOOLS = frozenset({
    "write_file",
    "edit_file",
    "apply_patch",
    "create_directory",
    "delete_file",
    "delete_directory",
    "move_file",
    "bash",
    "pwsh",
    "run_command",
})



# 拒绝时应向 coordinator/HR 展示写白名单的源码写工具
_SOURCE_WRITE_TOOLS = frozenset({
    "write_file", "edit_file", "apply_patch", "delete_file",
    "move_file", "create_directory", "delete_directory",
})


def build_deny_hint(
    tool_name: str, family: str, hard_reason: str | None = None
) -> str:
    """Build a truthful permission-deny hint for the agent model.

    旧文案把 coordinator 一概定性为 'read-only role'，与 policy 不符：
    coordinator/HR 实际拥有受限写白名单（docs/、.hiveweave/shared/ 等）。
    hard_reason 为 policy 硬门的真实拒绝原因（此前只写日志、不返回模型）。
    """
    base = (
        f"Permission denied: {hard_reason}"
        if hard_reason
        else f"Permission denied: {tool_name} is blocked for this agent."
    )
    scope = (
        ", ".join(COORDINATOR_WRITE_PREFIXES)
        + ", charter.md/goals.md/spec.md"
    )
    if family == "ceo":
        if tool_name in _SOURCE_WRITE_TOOLS:
            return (
                f"{base} CEO has SOURCE_WRITE (write anywhere on MAIN) + "
                "DOC_WRITE — this denial usually comes from operator-"
                "configured denied/ask rules, not a role-capability gap. "
                "Large code changes still belong to mid-level coordinators "
                "(dispatch_task)."
            )
        return (
            f"{base} This tool is outside CEO capabilities "
            "(org design, docs, milestone dispatch/review, final "
            "verification; no staffing/MCP-bind/test-run). "
            "Delegate hands-on code work to your mid-level coordinators."
        )
    if family == "coordinator":
        if tool_name in _SOURCE_WRITE_TOOLS:
            return (
                f"{base} 中层 builder 有 SOURCE_WRITE —— 被拒通常是路径越界："
                f"请在你自己的 worktree（.hiveweave/worktrees/<你的shortId>）"
                f"内改代码；协调文档可写 {scope}。"
            )
        return (
            f"{base} This tool is outside coordinator capabilities "
            "(dispatch/review/merge + writing code in your own worktree). "
            " staffing 走 HR（send_message 提需求）。"
        )
    if family == "hr":
        if tool_name in _SOURCE_WRITE_TOOLS:
            return f"{base} HR agents may write only to: {scope}."
        return (
            f"{base} This tool is outside HR capabilities "
            f"(staffing/org management, docs writes)."
        )
    return base


@dataclass
class ToolContext:
    """Service container passed to tools that need access to shared services.

    Not all tools need this — simple tools (read_file, bash, etc.) don't
    use it. The pipeline inspects the tool function's signature and only
    passes ``ctx`` if the function accepts it.
    """

    org: Any = None
    inbox: Any = None
    charter: Any = None
    roster: Any = None
    skills: Any = None
    templates: Any = None
    dispatch: Any = None
    task_service: Any = None
    alarm_service: Any = None
    review_llm_callback: Any = None
    oneshot_llm_callback: Any = None
    permission: Any = None
    approval: Any = None
    extra: dict[str, Any] = field(default_factory=dict)


LEGACY_DISPATCH_TOOLS = frozenset({
    "review",
    "run_code_review",
    "run_security_audit",
    "run_tests",
    "run_perf_audit",
    "run_full_review",
})
"""未注册但由 ``ToolExecutor._dispatch`` 兜住的 legacy 评审套件。

可达性 = 注册表 ∪ 本集合。新增 legacy 分支必须同步登记，否则会被
未知工具 fast-fail 拦下（这正是我们要的失败模式：漏登记立刻显形，
而不是静默走 120s 审批再报 "Unknown tool"）。
"""

_HALLUCINATED_TOOL_PREFIXES = (
    "self.", "this.", "agent.", "hive.", "hiveweave.", "tools.", "functions.",
)
"""模型幻觉前缀 —— 把工具当成自身方法调用（``self.bash``）。

DSH_33 实测 19 次全部形如 ``self.<真实工具名>``：名字本身是对的，只是多
了个前缀。剥前缀即可给出确切纠正路径，不必让模型去猜。
"""


_TOOL_NAME_FUZZY_CUTOFF = 0.75
"""拼写纠正的相似度下限（difflib）。0.75 实测可救 ``bahs``→``bash``、
``get_task``→``get_tasks``；再低会开始给无关名字乱配。"""


def suggest_tool_name(tool_name: str, known: set[str]) -> tuple[str, str] | None:
    """未知工具名 → ``(建议名, 归因)``，无把握时返回 ``None``。

    归因 ``"prefix"`` = 幻觉前缀（``self.bash`` → ``bash``，名字本身没错）；
    ``"typo"`` = 近似拼写。两者给模型的纠正话术不同，不能混为一谈。
    """
    lowered = tool_name.lower()
    for prefix in _HALLUCINATED_TOOL_PREFIXES:
        if lowered.startswith(prefix):
            stripped = tool_name[len(prefix):]
            if stripped in known:
                return stripped, "prefix"
            if stripped.lower() in known:
                return stripped.lower(), "prefix"
            break
    bare = tool_name.rsplit(".", 1)[-1]
    for candidate in (tool_name, bare):
        matches = difflib.get_close_matches(
            candidate, sorted(known), n=1, cutoff=_TOOL_NAME_FUZZY_CUTOFF
        )
        if matches:
            return matches[0], "typo"
    return None


def build_unknown_tool_error(tool_name: str, known: set[str]) -> str:
    """未知工具的回执 —— 必须带「正确路径」，不能只报裸 unknown tool。

    对齐 DSH ``ToolNotFoundError(toolName, reachableFrom)``（core/tools/
    src/index.ts:494）：模型读到裸 "unknown tool" 会以为部署坏了，于是
    重试或改道，而不是纠正自己的调用方式。
    """
    # 不加 "[Tool Error] " 前缀：agents/streaming.py 回传时已拼 "Error: "，
    # 与同层 "Parameter error in '...'" 的无前缀风格一致。
    base = f"Unknown tool '{tool_name}'."
    suggested = suggest_tool_name(tool_name, known)
    if suggested is None:
        return (
            f"{base} 该名字没有注册在本平台的任何工具上。请只调用本次对话里"
            "声明给你的工具名（可用 get_platform_state 查看你当前的能力范围），"
            "不要自造工具名或调用别的 agent 的工具。"
        )
    name, kind = suggested
    if kind == "prefix":
        return (
            f"{base} Did you mean '{name}'? "
            f"直接用不带 self. 前缀的工具名 '{name}' 调用 —— 工具是平台提供的"
            "调用项，不是你的方法，不要写成 self./this./agent. 形式。"
        )
    return f"{base} Did you mean '{name}'? 请用准确的工具名 '{name}' 重新调用。"


async def _refuse_project_root_write(
    agent_id: str,
    workspace_path: str,
    tool_name: str,
    ctx: ToolContext | None,
) -> str | None:
    """Return an error if a write-eligible agent is about to write on project root.

    TEST6 evening audit P0-2: VERIFY-only / idle writers are intentionally
    routed to MAIN (no personal tree). They must be allowed to write
    throwaway verify scripts on project root — the refuse gate only applies
    when the agent still *needs* a write worktree for code tasks.

    P0-2（TEST_DSH_93，2026-11-03）：旧判据只看「有没有在途写任务」——
    任务一进 submitted/approved，`_assignee_needs_write_worktree` 就转
    False ⇒ 树坏掉的执行者被放行写 MAIN（事故：A720 直推 4 个提交）。
    判据改为**绑定优先**：
      - `agents.workspace_path` 非空（哪怕指向已删/已成 husk 的树）⇒
        平台认为它该在自己的树里工作；此刻 workspace 解析成项目根就是
        「树不可用」⇒ fail-closed，不看任务状态；
      - 无绑定 + 无在途写任务 ⇒ 才是 TEST6 的 VERIFY-only/idle 豁免；
      - 判据抛异常 ⇒ 拒绝（证明不了是 VERIFY-only，就不放行）。
    """
    from pathlib import Path

    try:
        from hiveweave.services.git_worktree import (
            agent_gets_write_worktree,
            _assignee_needs_write_worktree,
        )
        from hiveweave.tools.file import infer_project_root

        # ctx=None 只出现在直接调用（测试/遗留路径）；生产唯一入口
        # `executor.execute` 必带 ToolContext。没有组织服务时无法证明，
        # 也不该把「没有上下文」误判成「树坏了」。
        if ctx is None:
            return None
        agent = None
        if ctx.org is not None:
            agent = await ctx.org.get_agent(agent_id)
        if not agent:
            # P0-2 复审修正：读不到组织表 = 证明不了「他不需要写树」。
            # 旧实现 return None（放行）—— 平台读不到状态就开门，正是
            # A720 那类事故的同一侧。
            return (
                f"Refusing {tool_name} on project root: cannot resolve agent "
                f"{agent_id!r} or its write-worktree state. Fail-closed — "
                "do not write to main; retry after the platform can verify "
                "your workspace binding."
            )
        if not agent_gets_write_worktree(agent):
            return None  # CEO/HR stay on project root by design

        root = Path(infer_project_root(workspace_path)).resolve()
        ws = Path(workspace_path).resolve()
        if ws != root:
            return None

        short = (agent.get("short_id") or "?").strip()
        bound = str(agent.get("workspace_path") or "").strip()

        def _refuse(reason: str) -> str:
            return (
                f"Refusing {tool_name} on project root for write-worktree "
                f"agent {short}: {reason}. Your workspace must be "
                f".hiveweave/worktrees/{short}/ — do NOT write to main. "
                "If your tree is being rebuilt, retry after heal; if the "
                "binding is gone, report it to your coordinator. "
                "Read-only diagnostics on MAIN: use bash_main / pwsh_main "
                "(the explicit MAIN channel) — they are not affected."
            )

        if bound:
            # 有绑定却在项目根：树不可用（husk / 已删 / 指针失效）。
            # 不看任务状态 —— 事故正是「任务已 submitted ⇒ 判无需树」放行的。
            try:
                bound_is_root = Path(bound).resolve() == root
            except OSError:
                bound_is_root = False
            if bound_is_root:
                return _refuse(
                    f"binding points at the project root itself ({bound!r}) "
                    "instead of a worktree — this is a binding bug, not a "
                    "tree to heal; report it to your coordinator"
                )
            return _refuse(
                f"worktree binding {bound!r} exists but resolved workspace "
                "is the project root (tree missing, husk, or pointer broken)"
            )

        # 无绑定：只有「确实不需要写树」才豁免（TEST6 契约）
        project_id = (agent.get("project_id") or "").strip()
        if not project_id and ctx is not None:
            project_id = str(getattr(ctx, "project_id", "") or "")
        if not (short and project_id):
            return _refuse("cannot resolve agent/project to prove verify-only")
        try:
            from hiveweave.db import meta as meta_db

            proj_ws = await meta_db.get_project_workspace(project_id) or ""
            if proj_ws and not await _assignee_needs_write_worktree(
                proj_ws, short
            ):
                return None
        except Exception as e:
            # P0-2：证明不了「不需要写树」就必须拒绝 —— 旧的 fail-open
            # 把异常当成豁免，正是隔离崩坏的另一半。
            log.debug(
                "refuse_root_write_verify_check_failed",
                error=str(e),
            )
            return _refuse("cannot verify that no write worktree is needed")

        return _refuse("agent has in-flight write tasks but no bound worktree")
    except Exception as e:
        log.warning(
            "refuse_project_root_write_check_failed",
            agent_id=agent_id, tool=tool_name, error=str(e),
        )
        # 外层同样 fail-closed：判据自身失败不能当成豁免（旧实现 return None）
        return (
            f"Refusing {tool_name} on project root: write-guard check failed "
            f"({type(e).__name__}). Fail-closed — workspace state is unknown; "
            "do not write to main."
        )


def format_invalid_args_detail(violations: list[dict[str, Any]] | None) -> str:
    """把**结构化**违规清单渲染进模型可见的 `error` 文本（H6②）。

    口径（见 `execute_registered_tool` 内注释）：落库 / 进模型可见面的只有
    `error` 文本；`invalidArgs` 目前只供进程内消费方。本函数是两者之间的桥：
    按方括号路径（如 `patches[0].filePath`）逐条点名，让模型知道**哪一条**
    数组项错了，而不是只看到 pydantic 原生单句（点号形态 `patches.0.filePath`）。

    只呈现违规清单里既有的 `path` / `message` —— 不做任何 expected-vs-provided
    的取值比对。无违规时返回 `''`（既有文案一字不动）。
    """
    if not violations:
        return ""
    listed = "; ".join(
        f"{v.get('path', '<unknown>')}: {v.get('message', '')}".rstrip()
        for v in violations
    )
    return f" Invalid items: {listed}."


async def execute_registered_tool(
    tool_name: str,
    raw_args: dict[str, Any],
    agent_id: str,
    workspace_path: str,
    permission: Any,
    approval: Any,
    ctx: ToolContext | None = None,
) -> dict[str, Any] | None:
    """Execute a registered tool through the unified pipeline.

    Returns ``None`` if the tool is not in the registry (caller should
    fall back to the legacy ``_dispatch`` path).
    """
    # 1. Lookup
    tool_def = _TOOL_REGISTRY.get(tool_name)
    if tool_def is None:
        return None  # Not registered — fall back to legacy dispatch

    # 2. Parameter validation + alias normalization (Pydantic)
    params, error, violations = tool_def.validate_detailed(raw_args)
    if error:
        log.info(
            "pipeline.args_invalid",
            agent_id=agent_id,
            tool=tool_name,
            error=error[:200],
        )
        # Include received args keys + expected required fields so the LLM
        # can self-correct (empty [] usually means schema was missing upstream).
        received_keys = list(raw_args.keys()) if raw_args else []
        expected = ""
        try:
            schema = tool_def.to_llm_schema()
            req = schema.get("required") or []
            props = list((schema.get("properties") or {}).keys())
            if req:
                expected = f" Required: {req}."
            elif props:
                expected = f" Expected parameters: {props}."
        except Exception:
            pass
        # H6②：把逐项违规（方括号路径 + message）追加进 `error` 文本，让模型
        # 能看到**具体哪条**数组项错了，而不是只有 pydantic 的原生单句；既有
        # 句子与 expected/received 一字不动（其他测试按子串断言）。
        # 批E#3（pi validation.ts 模式）：工具声明了 ``param_example`` 时，
        # 回执直接附**可抄的正确形状 JSON 样例** —— 「缺 filePath」类拒绝
        # 必须同时给「正确形状长什么样」（审计 P1：agent 每次都拿到缺参
        # 结论，拿不到形状 ⇒ 同形错误反复重撞）。
        example = getattr(tool_def, "param_example", None)
        example_seg = (
            f"\n\nCorrect shape example (copy this):\n{example}"
            if example
            else ""
        )
        return ToolResult.err(
            f"Parameter error in '{tool_name}': {error}.{expected} "
            f"You provided these parameters: {received_keys}. "
            f"Check the parameter names and make sure all required fields are included."
            f"{format_invalid_args_detail(violations)}{example_seg}",
            fact="bad_args",
            # P2-1：结构化违规清单（`path` 为方括号形态，如 files[0].path）。
            # ⚠ 口径：**落库/进模型可见面的只有 `error` 文本**（点号形态
            # `files.0.path`，见 streaming 的 excerpt 取 result_content/error）；
            # `invalidArgs` 目前只供进程内消费方与测试断言，别按「已入库」用它做统计。
            # 空数组 = 无结构化违规（含非 ValidationError 的异常分支）。
            invalidArgs=violations,
        ).to_dict()

    # 3. Permission evaluation
    deny_reason: str | None = None
    try:
        if hasattr(permission, "evaluate_detailed"):
            decision, deny_reason = await permission.evaluate_detailed(
                agent_id, tool_name, raw_args
            )
        else:
            decision = await permission.evaluate(agent_id, tool_name, raw_args)
    except Exception as exc:  # noqa: BLE001
        log.error("pipeline.permission_failed", error=str(exc))
        return ToolResult.err(f"Error: Permission check failed: {exc}").to_dict()

    if decision == "deny":
        # 如实提示：硬门 / 用户 deny / 工具表 原因 + 角色指引
        try:
            from hiveweave.db import meta as meta_db
            from hiveweave.services.policy import infer_role_family

            agent_info = await meta_db.get_agent_by_id(agent_id)
            family = infer_role_family(agent_info or {})
        except Exception:
            family = ""

        return ToolResult.blocked_err(
            build_deny_hint(tool_name, family, deny_reason),
            fact="runner_failed",
        ).to_dict()

    if decision == "ask":
        from hiveweave.services.approval import (
            APPROVAL_TIMEOUT_HINT,
            APPROVAL_TIMEOUT_S,
            UNATTENDED_DENY_HINT,
            PermissionRejected,
            PermissionTimeout,
            approval_ping_fact_line,
            approval_timeout_marked,
            is_unattended_mode,
        )
        from hiveweave.db import meta as meta_db

        # F5：同指纹最近已超时一次 → 同 run 内不再发起第二次（「不要重试」
        # 机制化），直接返回超时语义，不再空等 120s。
        _pid = None
        try:
            _row = await meta_db.query_one(
                "SELECT project_id FROM agents WHERE id = ?", [agent_id]
            )
            _pid = _row["project_id"] if _row else None
        except Exception:
            _pid = None
        if approval_timeout_marked(agent_id, tool_name, raw_args):
            return (
                ToolResult.blocked_err(
                    APPROVAL_TIMEOUT_HINT
                    + "\n[approval fingerprint re-try blocked] 同一审批请求在"
                    "本回合内已超时一次，不再重复等待。请改走可审计的替代方案。",
                    fact="runner_failed",
                    timeout_kind="wait",
                    timeout_ms=APPROVAL_TIMEOUT_S * 1000,
                )
                .to_dict()
            )
        # 无人值守模式：审批通道直接走替代方案（不再等 120s 空转）。
        if await is_unattended_mode(_pid):
            # 本分支没有发起过审批请求（直接走替代方案）⇒ 不得复用描述
            # 「超时 120s」的 APPROVAL_TIMEOUT_HINT（报告 §3 第 6 条）。
            return (
                ToolResult.blocked_err(
                    UNATTENDED_DENY_HINT,
                    fact="runner_failed",
                    # ⚠ 不得带超时字段（审计 audit-6 第 1 条）：本分支**没有等过**，
                    # 带 `timeout_kind="wait"` + `timeout_ms=120000` 会与文案
                    # 「本条未经 120s 超时」自相矛盾，且该字段机读落 run_steps 后
                    # 会让超时统计多计一次**不存在的 120s 等待**。
                )
                .to_dict()
            )

        try:
            await approval.request_permission(
                agent_id=agent_id,
                tool_name=tool_name,
                tool_args=raw_args,
                description=f"Agent {agent_id} wants to use {tool_name}",
            )
        except PermissionTimeout as exc:
            # F7：wait 超时事实位落库（审批 120s 空等是可机检的超时事件）
            # P1-4（TEST_DSH_93）：pinged 时附「已 ping / 无人在线」事实位
            # （与 executor ask 路径 / command_guard 同一 helper）。
            return ToolResult.blocked_err(
                APPROVAL_TIMEOUT_HINT + approval_ping_fact_line(exc),
                fact="runner_failed",
                timeout_kind="wait",
                timeout_ms=APPROVAL_TIMEOUT_S * 1000,
            ).to_dict()
        except PermissionRejected as exc:
            return ToolResult.blocked_err(
                f"Permission rejected: {exc}", fact="runner_failed"
            ).to_dict()
        except Exception as exc:  # noqa: BLE001
            return ToolResult.err(f"Error: Approval request failed: {exc}").to_dict()

    # BUG-9: writers must not silently dump files on project root when their
    # worktree is missing — refuse and point them at ensure/heal。
    #
    # ⚠️ 事实位归属（2026-09-11 TEST_DSH_52_B 实测，L19）：这一拒**是模型错误**，
    #   不能置 blocked / runner_failed —— 两者的语义都是「不是你的问题」：
    #   · blocked（result.py docstring）："the platform refused to execute —
    #     **not a model mistake** — so stall detection must not treat it as
    #     model spinning"；
    #   · runner_failed → 归因文案「命令未执行（执行器/方言/权限/审批）」。
    #   实测后果：agent 把文件写到 project root 被拒后，收到「不是你的 bug」的
    #   信号 → 同一 run 连撞 2 次（青崖 11:20:39）→ 还被 R7 记成「同人复撞」。
    #   改判「普通工具失败」后，stall 归因落到 tool_failed（= 你自己的问题），
    #   与拒绝文案给出的出路（写进自己的 worktree）方向一致。
    #   （注意：bash 层的「cwd 不存在 / 沙箱越界」**不适用**同一判断 ——
    #   那里可能是平台没把 worktree 建好，站在 agent 视角仍是平台前提缺失。）
    if tool_name in _WRITE_REQUIRE_WORKTREE_TOOLS:
        refuse = await _refuse_project_root_write(
            agent_id, workspace_path, tool_name, ctx
        )
        if refuse:
            return ToolResult.err(refuse).to_dict()

    # 4. Security checks (auto-injected based on security_level)
    if tool_def.security_level == "file_op":
        project_root = None
        if ctx is not None:
            project_root = ctx.extra.get("project_root")
        # P1 (§5.5b①)：读工具白名单需在 pipeline 层一并放行外部只读目录
        # （否则在 file.py 之前就被 `path must be within project` 拦下）。
        from .file import fetch_additional_read_dirs, infer_project_root

        extra_read_dirs = await fetch_additional_read_dirs(
            project_root or infer_project_root(workspace_path)
        )
        security_error = _check_file_security(
            params, workspace_path, tool_name=tool_name, project_root=project_root,
            extra_read_dirs=extra_read_dirs,
        )
        if security_error:
            return ToolResult.blocked_err(security_error).to_dict()
    elif tool_def.security_level == "shell":
        security_error = await _check_shell_security(
            params, agent_id=agent_id, tool_name=tool_name
        )
        if security_error:
            # F4 补接线（TEST_DSH_50/51：runner_failed 实测仅 38.5% / 20%）。
            # schema.py 里 F4 的定义域明写「命令未执行（… / **权限** / 审批 / …）」；
            # shell 预检拒绝（self-destructive / .hiveweave 目标 / 平台进程 kill /
            # ask→deny）全部是「命令从未执行」，必须置 runner_failed，
            # 否则这些签名在 run_steps.runner_failed 上恒 0，stall 归因缺事实位
            # （实测漏网：`Command blocked - cannot access .hiveweave` 50 ×3 / 51 ×2）。
            # 注意：**只加在 shell 分支**——file 分支的 security_level 不是 "shell"，
            # 文件工具没有 runner/command 之分，不该借这个位（见上方 elif）。
            return ToolResult.blocked_err(
                security_error, fact="runner_failed"
            ).to_dict()

    # 5. Execute tool
    try:
        # Check if the tool function accepts a ctx parameter
        sig = inspect.signature(tool_def.execute_fn)
        accepts_ctx = "ctx" in sig.parameters
        if accepts_ctx and ctx is not None:
            result = await tool_def.execute_fn(params, agent_id, workspace_path, ctx=ctx)
        else:
            result = await tool_def.execute_fn(params, agent_id, workspace_path)
    except Exception as exc:  # noqa: BLE001
        log.error("pipeline.execute_failed", tool=tool_name, error=str(exc))
        # 批 2（I3+I4）：兜底不再裸 `ToolResult.err` 早返回（无 blocked/fact、
        # 绕过下方唯一漏斗 = L9-1）—— 与 executor 兜底共用同一实现统一盖戳
        # （两处必须同一次改动，拆开 = 位在但生产者不在）。
        from hiveweave.tools.fact_positions import dispatch_failure_result

        return dispatch_failure_result(tool_name, exc)

    # 6. Normalize result shape — **单一漏斗**（L3，2026-09-11）
    #
    # 收口点必须是**共享函数**而非各处自建 ToolResult：blocked 结果的事实位
    # 归因（按签名表判、判不出 fail loud）只有一处实现，新增护栏分支时
    # 无法绕过。见 tools/fact_positions.py::finalize_tool_result。
    #
    # ⚠️ 不能只挂 `_emit_tool_execute_after`（executor.py:2446）：它明写
    # pre-execution 失败不 emit，而事实位构造点里 17 处正好是 pre-execution。
    from hiveweave.tools.fact_positions import finalize_tool_result

    return finalize_tool_result(tool_name, result)


# ── Security helpers ─────────────────────────────────────


def _check_file_security(
    params: Any,
    workspace_path: str,
    tool_name: str = "",
    project_root: str | None = None,
    extra_read_dirs: list[str] | None = None,
) -> str | None:
    """Unified file operation security check.

    Checks path traversal, .hiveweave protection, and sensitive file patterns.
    Returns an error message string, or ``None`` if the path is safe.

    Read tools (read_file / list_files / search_files / …) may resolve
    anywhere under the project root; write tools stay inside workspace_path.
    """
    from .file import (
        READ_PATH_TOOLS,
        _check_hiveweave_dir,
        _is_sensitive,
        _resolve_for_read_detail,
        _resolve_safe_detail,
        infer_project_root,
    )

    allow_project_read = tool_name in READ_PATH_TOOLS
    root = project_root or infer_project_root(workspace_path)

    def _resolve_detail(path: str) -> tuple[str | None, str | None]:
        if allow_project_read:
            return _resolve_for_read_detail(
                workspace_path, path, root, extra_read_dirs
            )
        return _resolve_safe_detail(workspace_path, path)

    # Extract file path from params — try common field names
    file_path = (
        getattr(params, "file_path", None)
        or getattr(params, "filePath", None)
        or getattr(params, "path", None)
        or getattr(params, "dirPath", None)
        or getattr(params, "dir_path", None)
        or getattr(params, "directory", None)
        or getattr(params, "source_path", None)
        or getattr(params, "destination_path", None)
    )

    # For patch operations, check each patch's file_path
    patches = getattr(params, "patches", None)
    if patches and not file_path:
        for patch in patches:
            patch_path = (
                getattr(patch, "file_path", None)
                or getattr(patch, "filePath", None)
            )
            if patch_path:
                err = _check_single_file(
                    patch_path,
                    workspace_path,
                    _resolve_detail,
                    _check_hiveweave_dir,
                    _is_sensitive,
                    hiveweave_root=root if allow_project_read else workspace_path,
                    allow_project_read=allow_project_read,
                    write=not allow_project_read,
                )
                if err:
                    return err
        return None

    # move_file: both source and destination must pass write sandbox
    src = getattr(params, "source_path", None)
    dst = getattr(params, "destination_path", None)
    if src and dst and tool_name == "move_file":
        for p in (src, dst):
            err = _check_single_file(
                p,
                workspace_path,
                _resolve_detail,
                _check_hiveweave_dir,
                _is_sensitive,
                hiveweave_root=workspace_path,
                allow_project_read=False,
                write=True,
            )
            if err:
                return err
        return None

    if not file_path:
        return None  # No file path to check

    return _check_single_file(
        file_path,
        workspace_path,
        _resolve_detail,
        _check_hiveweave_dir,
        _is_sensitive,
        hiveweave_root=root if allow_project_read else workspace_path,
        allow_project_read=allow_project_read,
        write=not allow_project_read,
    )


def _check_single_file(
    file_path: str,
    workspace_path: str,
    _resolve,
    _check_hiveweave_dir,
    _is_sensitive,
    hiveweave_root: str | None = None,
    allow_project_read: bool = False,
    write: bool = False,
) -> str | None:
    """Check a single file path for security violations.

    ``write`` 决定 .hiveweave 拒绝的理由分类（read_denied / write_denied）——
    report TEST_DSH_54 #5/#8：一个纯 `read_file` 曾被描述成 "cannot modify"，
    Agent 无法从错误里判断"该换哪条路"还是"这条路本来就该被放行"，于是
    18 次失败里有 11 次是反复换路径试探。拒绝文案必须说清**哪种操作被拒**，
    并直接给出可用通道。
    """
    resolved, hint = _resolve(file_path)
    if hint is not None:
        return f"Error: {hint}"
    if resolved is None:
        scope = "project" if allow_project_read else "workspace"
        return f"Error: Sandbox violation - path must be within {scope}: {file_path}"
    hw_base = hiveweave_root or workspace_path
    if _check_hiveweave_dir(resolved, hw_base, write=write):
        # Allow listing .hiveweave root (read-only, shows subdirs)
        # but block write operations to protected areas
        from pathlib import Path

        from .file import HIVEWEAVE_DIR

        if Path(resolved).name == HIVEWEAVE_DIR and not write:
            return None  # list_files on .hiveweave is allowed
        if write:
            return (
                "Error: Access denied (write_denied) - cannot modify this "
                ".hiveweave path. Platform-managed: data.db, tool_outputs/, "
                "merge-quarantine/ (read-only). Resolve quarantined merges with "
                "the git_worktree_* tools instead of editing them directly."
            )
        return (
            "Error: Access denied (read_denied) - cannot read this .hiveweave "
            "subdirectory. Readable: shared/, reports/, drafts/, worktrees/, "
            "handoffs/, sandbox-temp/, merge-quarantine/. Platform-managed "
            "state is available via get_platform_state."
        )
    if _is_sensitive(file_path):
        return f"Error: Access denied - '{file_path}' is a sensitive file"
    return None


async def _check_shell_security(
    params: Any, agent_id: str, tool_name: str
) -> str | None:
    """Shell command security check.

    Checks self-destructive patterns, .hiveweave ops, and platform kill guards.

    T2.2: ask 判定的归属按 tool_name 分流 —— bash/bash_main/pwsh/run_command
    四个 funnel 的执行器内部会再次求值并弹在线审批（单一审批点在执行器，
    避免本预检与执行器对同一命令重复弹窗）；其余 shell 工具（如
    start_dev_server，执行器内无护栏）在预检层直接走在线审批。
    """
    from hiveweave.services.process_registry import check_platform_process_kill

    from .bash import check_self_destructive, _check_hiveweave_command

    # 执行器内部已做完整校验并解析 ask 的 funnel 工具（T3.2 含 pwsh_main，
    # 漏了会对同一 ask 命令弹两次审批 —— 审计 P1-2）
    _GUARD_RESOLVED_IN_EXECUTOR = frozenset({
        "bash", "bash_main", "pwsh", "pwsh_main", "run_command",
    })

    command = getattr(params, "command", None) or getattr(params, "cmd", None)
    if not command:
        return None

    # check_self_destructive returns (bool, str) tuple — must unpack, not truthy-check
    # (False, "") is truthy as a non-empty tuple, which would block ALL commands
    blocked, _reason = check_self_destructive(command)
    if blocked:
        return "Error: Command blocked - self-destructive pattern detected"

    plat_err = check_platform_process_kill(command)
    if plat_err:
        return f"Error: {plat_err}"

    if _check_hiveweave_command(command):
        return "Error: Command blocked - cannot access .hiveweave system directory"

    # slack-clone_01 P0: 与 bash.py 同一套命令模式护栏，预检早失败
    # （排在 .hiveweave 目标型护栏之后：多重命中时报更具体的原因，同 bash.py）
    from hiveweave.services.command_guard import evaluate_command, resolve_ask_with_approval

    verdict = evaluate_command(command)
    if verdict.action == "ask":
        if tool_name in _GUARD_RESOLVED_IN_EXECUTOR:
            # 执行器内解析（在线审批）—— 预检放行，不在此拦截
            return None
        verdict = await resolve_ask_with_approval(
            verdict,
            agent_id=agent_id,
            tool_name=tool_name,
            tool_args={"command": str(command)[:200]},
        )
        if not verdict.blocked:
            return None
    if verdict.blocked:
        return f"Error: Command blocked: {verdict.reason}"

    return None
