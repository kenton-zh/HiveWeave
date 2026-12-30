"""start_dev_server / stop_dev_server / lookup_dev_server — project process registry."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import Any

import structlog
from pydantic import BaseModel, ConfigDict, Field

from hiveweave.tools.base import tool
from hiveweave.util.win_subprocess import STDOUT
from hiveweave.tools.result import ToolResult
from hiveweave.tools.helpers import get_project_id
from hiveweave.util.tree_label import cwd_display
from hiveweave.services.process_registry import (
    ProcessRecord,
    allocate_project_port,
    check_command_reserved_ports,
    hydrate_registry,
    is_pid_alive,
    is_reserved_port,
    lookup_by_port,
    lookup_by_project,
    pick_observed_listen_port,
    prune_dead_processes,
    register,
    spawn_project_process,
    stop_process_by_port,
    terminate_spawned,
)

# Tail bytes to attach on failure (enough for vite/webpack error output)
_LOG_TAIL_BYTES = 4096

log = structlog.get_logger(__name__)


def _dev_server_log_path(workspace: str, port: int) -> Path:
    """Deterministic log path: <workspace>/.hiveweave/logs/dev-server-<port>.log"""
    log_dir = Path(workspace) / ".hiveweave" / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    return log_dir / f"dev-server-{port}.log"


def _with_stale(records: list[ProcessRecord]) -> list[dict]:
    """Attach ``stale: true`` to records whose cwd no longer exists.

    Mark only — entries are kept in the registry (a process may still be
    alive or the dir may come back).
    """
    out: list[dict] = []
    for r in records:
        d = r.to_dict()
        d["stale"] = bool(r.cwd) and not Path(r.cwd).is_dir()
        d["pid_alive"] = is_pid_alive(r.pid)
        out.append(d)
    return out


def _read_log_tail(log_path: Path, max_bytes: int = _LOG_TAIL_BYTES) -> str:
    """Read the last ``max_bytes`` of a log file (best-effort)."""
    try:
        if not log_path.exists():
            return ""
        size = log_path.stat().st_size
        with open(log_path, "r", encoding="utf-8", errors="replace") as f:
            if size > max_bytes:
                f.seek(size - max_bytes)
                f.readline()  # skip partial line
            return f.read().strip()
    except Exception:
        return ""


def _early_exit_receipt(
    exit_code: int, cmd: str, log_path: Path, stamp: dict[str, Any] | None = None
) -> ToolResult:
    """健康窗口内进程已退出 ⇒ 回执按**事实**区分成败（fixplan #4）。

    旧行为：一律 ``err("Dev server exited (code=N)")`` —— 一次性命令
    ``exit=0`` 也报 failed ⇒ agent 无法从回执判断成败（须额外探针确认，
    多花一轮），反向风险是误信 failed 而重试 ⇒ **重复副作用**。

    新行为（正反两侧事实都如实说，两侧都不谎报）：

    - ``exit_code=0`` ⇒ ``ok(exit_code=0, server_listening=False)``——
      命令**成功**跑完了；但服务没起来（没进 LISTEN）。「长驻服务秒退」
      不会被误报成"服务器在跑"：正文明说 it is NOT running now。
    - ``exit_code≠0`` ⇒ ``err(fact="command_failed", exit_code=N)``——
      对齐 bash.py 的事实位语义：命令**执行了且失败**（不是
      ``runner_failed`` 的"从未执行"），stall/重试判断不被骗。

    两种回执都带 ``exit_code`` 与日志尾。

    ``stamp``（F3，2026-09-17）：执行面戳。这是**两条回执都有值**的场景
    —— 进程确实被 spawn 出来过（只是很快退了），所以「有没有沙箱」这条
    观测在这两条路上都是**适用且已判定**的。原先不传 ⇒ 这两条出口在
    `run_steps.enforcement` 上恒 NULL，把"适用"说成了"不适用"。
    """
    tail = _read_log_tail(log_path)
    suffix = f"\n--- log tail ({log_path.name}) ---\n{tail[-2000:]}" if tail else ""
    _st = dict(stamp or {})
    if exit_code == 0:
        return ToolResult.ok(
            "Command completed successfully (exit_code=0) but exited "
            "immediately without listening on any port. If you intended to "
            f"start a long-running dev server, it is NOT running now. "
            f"Command was: {cmd}{suffix}",
            exit_code=0,
            server_listening=False,
            **_st,
        )
    return ToolResult.err(
        f"Dev server command failed (exit_code={exit_code}). "
        f"Command was: {cmd}{suffix}",
        fact="command_failed",
        exit_code=exit_code,
        **_st,
    )


def _early_exit_receipt_or_none(
    proc: Any, cmd: str, log_path: Path, stamp: dict[str, Any] | None,
    log_file: Any,
) -> ToolResult | None:
    """健康探测里的早退分支（批E#3 抽出可测接缝）。

    Returns ``None`` when the process is still running（调用方继续探测）；
    否则关闭日志并返回回执：

    - 退出码**已知** ⇒ :func:`_early_exit_receipt` 按事实区分成败；
    - 退出码**不可知** ⇒ **不进** 成败回执（那会把未知谎报成 ``0``=成功
      或 ``N``=失败），单开 ``outcome_unknown`` 出口：可能已产生副作用，
      不许盲目重试。

    ⚠ 存活位与退出码是**两个正交事实**（DSH defensive-patterns）：真
    Popen 用 ``poll() is not None`` 判退出即可；受限 shim 的 ``poll()``
    在「已退出但码不可知」时也回 ``None`` ⇒ 还要看 ``is_exited()``
    （shim 提供的存活位），否则"退了但拿不到码"会被当"仍在跑"空转。
    """

    def _unknown_code_receipt() -> ToolResult:
        """退出码不可知时的如实出口（两分支共用一段文案）。"""
        tail = _read_log_tail(log_path)
        msg = (
            "Dev server command exited immediately, but its exit "
            f"code could not be determined. Command was: {cmd}"
        )
        if tail:
            msg += f"\n--- log tail ({log_path.name}) ---\n{tail[-2000:]}"
        return ToolResult.err(msg, fact="outcome_unknown", **dict(stamp or {}))

    if proc.poll() is None:
        # 真 Popen：= 仍在跑。受限 shim：还可能是"已退出但码不可知"。
        is_exited = getattr(proc, "is_exited", None)
        if not callable(is_exited):
            return None
        try:
            exited = bool(is_exited())
        except Exception:  # noqa: BLE001 — 探测失败按"仍在跑"处理
            return None
        if not exited:
            return None
        log_file.close()
        return _unknown_code_receipt()
    log_file.close()
    rc = getattr(proc, "returncode", None)
    if rc is None:
        return _unknown_code_receipt()
    return _early_exit_receipt(rc, cmd, log_path, stamp)


class StartDevServerParams(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    command: str | None = Field(
        default=None,
        description="Optional override command. Default: npx vite --host 0.0.0.0 --port <P> --strictPort",
    )
    preferred_port: int = Field(
        default=3000,
        alias="preferredPort",
        description="Preferred project port (must not be 4000/5173/4173).",
    )
    cwd: str | None = Field(
        default=None,
        description="Working directory relative to workspace (default: workspace root).",
    )
    env: dict[str, str] | None = Field(
        default=None,
        alias="env",
        description=(
            "Extra environment variables for the dev-server process, e.g. "
            '{\"HALYARD_DATA_DIR\": \"D:/proj/.hiveweave/worktrees/A318/data\"}. '
            "This is the ONLY supported way to set project env — do NOT use a "
            "`VAR=x cmd` prefix (bash syntax) or `set VAR=x &&` (cmd.exe syntax; "
            "sandboxed Windows spawn runs pwsh where `set` is Set-Variable), and "
            "do NOT rely on .hiveweave/env.sh (not sourced on sandboxed Windows "
            "hosts)."
        ),
    )


class LookupDevServerParams(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    preferred_port: int | None = Field(
        default=None,
        alias="preferredPort",
        description=(
            "Optional port filter. Omit to list this project's servers."
        ),
        json_schema_extra={"aliases": ["preferredPort", "preferred_port", "port"]},
    )


class StopDevServerParams(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    preferred_port: int = Field(
        alias="preferredPort",
        description=(
            "Project port to stop (must not be 4000/5173/4173)."
        ),
        json_schema_extra={"aliases": ["preferredPort", "preferred_port", "port"]},
    )
    pid: int | None = Field(
        default=None,
        description=(
            "Optional. Must match a registered pid for this project."
        ),
    )


async def _agent_active_verify_task(
    project_id: str, agent_id: str
) -> str | None:
    """Return the agent's in-flight (claimed/running) VERIFY task id, if any.

    Milestone VERIFY must validate MAIN: when an agent with an active VERIFY
    starts a dev server, the server must run against the project root, not its
    worktree (worktree code is stale for milestone QA). Cheap: called only on
    dev-server start; obligations re-read from DB each time.
    """
    try:
        from hiveweave.services.task import TaskService

        ts = TaskService()
        obligations = await ts.get_actionable_obligations(project_id, agent_id)
    except Exception:
        return None
    for t in obligations or []:
        if (
            t.get("assignee_id") == agent_id
            and t.get("status") in ("claimed", "running", "rework")
            and TaskService._is_verify_task(t)
        ):
            return str(t.get("id"))
    return None


@tool(
    "start_dev_server",
    "Start the project's Vite/dev server on a non-reserved port (never 5173/4000). "
    "Registers pid/cwd/port for URL lookup. Prefer this over bare `npm run dev` / `vite`. "
    "The spawned child process inherits only a whitelisted environment — pass "
    "project-specific variables via the `env` param (object), e.g. "
    "env={\"HALYARD_DATA_DIR\": \"D:/.../data\"}. Do NOT use a `VAR=x cmd` "
    "prefix (bash syntax) or `set VAR=x &&` (cmd.exe syntax) — on sandboxed "
    "Windows the spawn shell is pwsh (where `set` is Set-Variable, not an env "
    "var; pass `env={...}` or use pwsh `$env:VAR='val'; ...`), and do NOT rely "
    "on `.hiveweave/env.sh` (not sourced on sandboxed Windows hosts). "
    "On failure the result includes the log tail; the full log lives at "
    ".hiveweave/logs/dev-server-<port>.log (readable). "
    "VERIFY agents: when you hold an in-flight VERIFY task, this resolves to the MAIN "
    "project root (never your worktree) so milestone QA runs against merged code.",
    requires_workspace=True,
    security_level="shell",
)
async def start_dev_server_tool(
    params: StartDevServerParams, agent_id: str, workspace: str
) -> ToolResult:
    project_id = await get_project_id(agent_id)
    if not project_id:
        return ToolResult.err(f"Agent {agent_id} has no project")

    # VERIFY 取证必须在 MAIN 跑：agent 持有在途 VERIFY 任务时，把工作区解析到
    # 项目 MAIN 根，而不是其 worktree（worktree 代码对里程碑 QA 是陈旧的）。
    verify_main_note = ""
    verify_task_id = await _agent_active_verify_task(project_id, agent_id)
    if verify_task_id:
        from hiveweave.services.worktree_review import project_main_workspace

        try:
            main_ws = await project_main_workspace(project_id)
        except Exception as e:
            main_ws = None
            log.warning(
                "dev_server_verify_main_resolve_failed",
                project_id=project_id,
                error=str(e),
            )
        if main_ws:
            workspace = main_ws
            verify_main_note = (
                f"VERIFY {verify_task_id[:8]}: dev server resolved to MAIN "
                f"project root {cwd_display(workspace)}; "
                f"worktree code is stale for QA."
            )

    if is_reserved_port(params.preferred_port):
        # L6（2026-09-11）：保留端口 = 调用方参数错（换 3000+ 即可），
        # 标 blocked+runner_failed 会让 agent 收到「不是你的 bug」并原地重撞。
        return ToolResult.err(
            f"Port {params.preferred_port} is reserved for HiveWeave. "
            "Use preferredPort=3000 (or another free project port).",
            fact="bad_args",
        )

    work_cwd = workspace
    if params.cwd:
        from hiveweave.tools.file import _resolve_safe_detail

        full, hint = _resolve_safe_detail(workspace, params.cwd)
        if hint is not None:
            # L6：幽灵 worktree 前缀 = 模型写错路径。
            return ToolResult.err(f"Error: {hint}", fact="bad_args")
        if full is None:
            return ToolResult.blocked_err("cwd must stay inside workspace")
        work_cwd = full
    if not Path(work_cwd).is_dir():
        # 保持 blocked/runner_failed：cwd 不存在站在 agent 视角是平台没把
        # worktree 建好（与「模型写错路径」不同，见 L19 的判据）。
        return ToolResult.blocked_err(
            f"Working directory does not exist: "
            f"{cwd_display(work_cwd, params.cwd)}",
            fact="runner_failed",
        )

    if params.command:
        err = check_command_reserved_ports(params.command)
        if err:
            # L6：同上 —— 命令里写了保留端口，改命令即可。
            return ToolResult.err(err, fact="bad_args")

    # 阻塞调用（netstat 快照 / taskkill）统一下放线程池，避免卡住事件循环
    await asyncio.to_thread(prune_dead_processes)
    preferred = params.preferred_port
    own_live_pref = [
        r for r in await asyncio.to_thread(lookup_by_port, preferred)
        if r.project_id == project_id and is_pid_alive(r.pid)
    ]
    if own_live_pref:
        # Kill-before-start: reuse this project's port. Never kill others.
        await asyncio.to_thread(stop_process_by_port, project_id, preferred)

    port = await asyncio.to_thread(allocate_project_port, project_id, preferred)
    other_on_port = [
        r for r in await asyncio.to_thread(lookup_by_port, port)
        if r.project_id != project_id and is_pid_alive(r.pid)
    ]
    if other_on_port:
        port = await asyncio.to_thread(
            allocate_project_port, project_id, port + 1
        )
    await asyncio.to_thread(prune_dead_processes)
    own_on_port = [
        r for r in await asyncio.to_thread(lookup_by_port, port)
        if r.project_id == project_id and is_pid_alive(r.pid)
    ]
    if own_on_port:
        await asyncio.to_thread(stop_process_by_port, project_id, port)

    if params.command:
        # Inject allocated port if command has placeholder
        cmd = params.command.replace("{port}", str(port))
    else:
        cmd = (
            f"npx vite --host 0.0.0.0 --port {port} --strictPort"
        )

    # Detect package manager script
    pkg = Path(work_cwd) / "package.json"
    if not params.command and pkg.exists():
        cmd = f"npx vite --host 0.0.0.0 --port {port} --strictPort"

    # P0-2a: capture dev server output to a log file (was DEVNULL — black hole).
    log_path = _dev_server_log_path(workspace, port)
    log_file = open(log_path, "a", encoding="utf-8", errors="replace")  # noqa: SIM115
    log_file.write(
        f"\n{'='*60}\n"
        f"[hiveweave] start_dev_server pid=? port={port} "
        f"cmd={cmd!r} cwd={work_cwd} at={time.strftime('%Y-%m-%d %H:%M:%S')}\n"
        f"{'='*60}\n"
    )
    log_file.flush()

    from hiveweave.services.eval_seal import (
        is_eval_sealed,
        sealed_bash_deny_for_workspace,
    )

    if is_eval_sealed(workspace) and not params.command and cmd.startswith("npx "):
        cmd = "npx --offline " + cmd[4:]
    seal_reason = sealed_bash_deny_for_workspace(workspace, cmd)
    if seal_reason:
        log_file.close()
        return ToolResult.blocked_err(
            f"Error: {seal_reason}", sealed_by="eval_seal"
        )

    # ── #1（P0）：**受限 agent 的 spawn 必须进沙箱** ────────────────────
    # 此前本工具直接 `spawn_project_process` ⇒ 以**平台身份、无沙箱**执行任意
    # `params.command`。实证（TEST_DSH_56）：叶子用 start_dev_server 成功写出
    # 项目之外，而同一越界动作经 pwsh 被 ACL 拒绝 —— 干净对照。
    # 根因：沙箱路由是**每个工具自己的约定** ⇒ 修法是**唯一入口**：判定、路由、
    # 盖戳都由 `entry.spawn_agent_command` 做（同一个 dev-server 功能的两条路
    # 从此共用同一份判定，不再各自 `if acl_sandbox_active()`）。
    from hiveweave.services.acl_sandbox.entry import spawn_agent_command
    from hiveweave.services.acl_sandbox.errors import SandboxUnavailableError
    from hiveweave.services.acl_sandbox.integration import build_confined_argv
    from hiveweave.services.acl_sandbox.service import spawn_confined

    def _native_spawn():
        # env 只在显式传入时转发（旧测试桩签名无 env；None 传下去也无意义）
        return spawn_project_process(
            cmd,
            cwd=work_cwd,
            project_id=project_id,
            preferred_port=port,
            stdout=log_file,
            stderr=STDOUT,
            **({"env": params.env} if params.env else {}),
        )

    async def _confined(ctx):
        # P2-9①（TEST_DSH_70 批3）：受限 dev server 的 stdout/stderr **滚动
        # 落盘**到与原生路径同一个日志文件 —— 此前受限路径的输出全在内存
        # 滚动缓冲（job.output() 零调用方），磁盘 0 字节 ⇒ 「零输出」与
        # 「健康」不可区分，_read_log_tail 回执尾/agent 只读诊断全落空。
        # P0-2（mattermost-clone_03）：转发 params.env → env_extra，与
        # `_native_spawn` 对齐（底层 `_build_sandbox_env` 已支持 `env_extra`）。
        return await spawn_confined(
            argv=build_confined_argv(cmd),
            long_running=True,
            long_running_log_path=str(log_path),
            **(
                {"env_extra": {str(k): str(v) for k, v in params.env.items()}}
                if params.env
                else {}
            ),
            **ctx.confined_kwargs(),
        )

    # ── 执行面戳的落点（F3，2026-09-17）────────────────────────────────
    # ⚠ `spawn_agent_command` 已在 `routed` 上盖了戳，但本函数**每一条出口都
    # 新构造 ToolResult**（`ToolResult.err(...)` / `.ok(...)`），戳若不显式
    # 带过去就在类型转换处消失 ⇒ `streaming.py` 取 None ⇒
    # `run_steps.enforcement` 恒 NULL（实证：58/59/60/61 共 4863 行零落库）。
    # 与 bash.py 的差别：那边出口返回**裸 dict** 并在 `_shell_tool_result`
    # 统一收口，戳自然随 extra 走；这边是 ToolResult 类型出口，需要显式注入。
    # ⇒ 解包后提取一次（键名以 `SPAWN_STAMP_KEYS` 为准，缺键不补默认值），
    #   再在每个出口 `**stamp` 展开。新增出口时**必须**带上它。
    _stamp: dict[str, Any] = {}

    # ── 批20 修复2：boundary 必须是真实 worktree/git 根 ─────────────────
    # work_cwd 可以是 worktree 内子目录（如 src/halyard）；resolve_policy
    # 把 boundary_root 取为 workspace_path，而 worktree 的 .git gitdir 指针
    # 只在树根 —— 子目录当边界 ⇒ gitdir 指针身份校验 isfile 为假 fail-closed
    # （树其实是活的）⇒ 误拒。上溯到树根（优先 agent 绑定的 workspace），
    # workdir 仍是 work_cwd（进程 cwd 不变）。
    from hiveweave.services.acl_sandbox.policy import resolve_boundary_root

    sandbox_boundary = resolve_boundary_root(workspace, work_cwd)

    try:
        routed = await spawn_agent_command(
            entry="dev_server",
            agent_id=agent_id or "unknown",
            workspace_path=sandbox_boundary,
            workdir=work_cwd,
            project_id=project_id,
            confined=_confined,
            native=_native_spawn,
        )
        if routed.native:
            # 判定为原生（非 Windows / 配置关 / 项目级逃生门）⇒ 回落既有的
            # 平台身份 spawn。⚠ 这与"沙箱**不可用**"是两回事，后者走下面的
            # SandboxUnavailableError = fail-closed。
            proc, spawn_err, meta = routed.result
        else:
            sres = routed.result
            # ⚠ **复用** bash.py 的 Popen-like shim，不复制第二份：同一个 shim
            # 出现两次就会各自演化（本条的根因正是"同一功能两条路各写一份"）。
            from hiveweave.tools.bash import _ConfinedDevProc

            proc = _ConfinedDevProc(sres["job"])
            spawn_err = None
            meta = {"command": cmd, "cwd": work_cwd, "pid": proc.pid}
        # 戳从 `routed.stamp()` 取，**不从 `routed.result` 里捞**（审计必修 M1）。
        #
        # 为什么必须换：`routed.result` 的形状**逐分支不同** —— 受限侧是含
        # `job` 的 dict（戳在里面），原生侧是 `(proc, err, meta)` 三元组。而
        # `entry._with_stamp`（entry.py:160-169）对非 dict **原样返回**，所以
        # 「戳在 result 里」只在受限侧成立 ⇒ 按 dict 判定就等于：**原生分支
        # 永远没有戳**，该出口照旧报不出「这次有没有沙箱」。
        #
        # 这**不是**既有事实、也不在"本批之外"：`_with_stamp` 的 docstring
        # 逐字写着「原生侧的戳只有本层能盖」——盖的落点就是 `RoutedSpawn` 上
        # 的 `decision`（entry.py:72），它与 result 的形状**无关**。
        # 原先那句"原生侧本就没有戳"是**读错了设计意图**（本仓形态：把
        # 「读不到事实位的容器」当成「事实位不存在」）。
        #
        # 语义仍守住「缺键不补默认值」：`stamp()` 在原生侧自动不带
        # `enforcement_boundary`（policy.py:134）—— 「没有边界」本身就是要
        # 被看见的事实，不补假边界。
        _stamp = routed.stamp()
        if spawn_err or proc is None:
            log_file.close()
            tail = _read_log_tail(log_path)
            msg = spawn_err or "Failed to start"
            if tail:
                msg += f"\n--- log tail ({log_path.name}) ---\n{tail[-2000:]}"
            return ToolResult.err(msg, **_stamp)
        cmd = meta.get("command") or cmd
    except SandboxUnavailableError as e:
        # ── 中间验收（计划 §三 #1 修法第 2 段）：**fail-closed** ──────────────
        # 沙箱不可用时**直接干净拒绝**，绝不静默降级为原生 spawn ——
        # 「以为在沙箱里、其实在沙箱外」是本条最坏的形态（比明确的拒绝糟得多）。
        # 对齐 bash.py 的同款分支（`return e.to_tool_dict()`）。
        log_file.close()
        log.warning(
            "start_dev_server_sandbox_unavailable",
            error=str(e),
            command=cmd[:120],
            cwd=work_cwd[:120],
        )
        # 本工具的函数契约是 `ToolResult` ⇒ 用**类型化**出口。
        # （用 `to_tool_dict()` 会返回裸 dict，调用方按 ToolResult 用即
        #  `AttributeError: 'dict' object has no attribute 'success'`。）
        # ⚠ F3：此处**不带**决策面 `_stamp` —— 异常是从 `spawn_agent_command`
        # 里抛出的（受限分支拿不到结果 ⇒ `entry` 自己 raise），`_stamp`
        # 必为空；而该出口的语义是「判定说 confined、受限实现起不来」，
        # 它要表达的是 fail-closed 拒绝，不是一次成功的执行面观测。
        # 硬塞一个决策面戳会把「拒绝」说成「路由成功」，方向错了。
        # ⚠ F5（2026-09-17）：但**执行面事实必须带** —— 异常上带着
        # `executed=False`（命令从未启动），这是这条出口唯一能给出的
        # "发生了什么"的答案；丢掉它就只剩"被拒绝了"这个结论。
        #
        # ⚠⚠ 第二轮审计必修（2026-09-17）：**`fact` 不能无条件跟着
        # `to_tool_result` 的硬编码走**。本分支是**绝大多数**异常的落点 ——
        # `service.py:1105-1107` 把一切意外异常（含真代码 bug）都包成
        # `SandboxUnavailableError` ⇒ 而 `errors.py` 把 `fact` **写死**成
        # `runner_failed` ⇒ 「不把真 bug 判成平台故障」在这条路上**同样**
        # 没有落地。
        #
        # 而且下面 `except Exception` 分支对本情形**根本不可达** —— 异常在
        # 上一层就被 `except SandboxUnavailableError` 接走了。审计实测：
        # 只修下面那条分支时，真 bug 场景回执里 `fact='runner_failed'` 照旧。
        #
        # 修法：经 `errors.to_tool_result(platform_side=...)` 显式表态 ——
        # 判据在 `errors.is_platform_side`（异常链里有没有平台侧的亲笔签名）。
        from hiveweave.services.acl_sandbox.errors import is_platform_side
        from hiveweave.tools.bash import _executed_stamp

        return e.to_tool_result(
            platform_side=is_platform_side(e), **_executed_stamp(e)
        )
    except Exception as e:
        # ⚠⚠ F5（2026-09-17 审计必修 HIGH）：**「沙箱起不来」在这条路上走的是
        # 这个分支，不是上面那个** —— `build_confined_argv` 抛的是
        # `PwshUnavailableError`（`integration.py:22`，继承 `RuntimeError`），
        # 而它与 `SandboxUnavailableError`（`errors.py:6`，同继承 `RuntimeError`）
        # 是**兄弟关系、互不继承** ⇒ 上面的 `except SandboxUnavailableError`
        # **接不住它**，异常坠到这里。
        #
        # 区别的根源：`bash.py` / `python_script.py` 的 `_confined` 自己把
        # pwsh 缺失**捕获**并转成普通 dict（那是 F5 的主路径）；而本文件的
        # `_confined`（:378-383）直接把 `build_confined_argv(cmd)` 写在
        # `spawn_confined(...)` 的实参里、**没有包 try** ⇒ 异常冒到
        # `spawn_agent_command`，被 `entry.py` 打上 `executed=False` 后重抛。
        #
        # 实证（审计探针 J2）：这条出口原先 `executed = None`、`fact = None`
        # ⇒ **两个事实位全丢** —— F3 与 F5 在此**都没生效**：
        #     {'success': False, 'error': '…', 'blocked': False}
        #      executed = None | fact = None
        #
        # 修法：与上面那条出口同口径，从异常上取执行事实。
        # ⚠ 补 `fact="runner_failed"` **只在确属平台侧时**
        # （判据 = `errors.is_platform_side`，判据只有一份）。
        # ⚠ 不硬塞 `_stamp`（此刻必为 `{}`，理由同上条出口注释）。
        from hiveweave.services.acl_sandbox.errors import is_platform_side
        from hiveweave.tools.bash import _executed_stamp

        _ex_stamp = _executed_stamp(e)
        log_file.close()
        tail = _read_log_tail(log_path)
        msg = f"Failed to start: {e}"
        if tail:
            msg += f"\n--- log tail ({log_path.name}) ---\n{tail[-2000:]}"
        _extra: dict[str, Any] = dict(_stamp)
        _extra.update(_ex_stamp)
        # ⚠ `fact` 走**打卡位参数**（不走 extra）—— 它是类型化的四格事实位，
        # `ToolResult.__post_init__` 会校验合法值；塞进 extra 只会在 `to_dict`
        # 里并被派生循环覆盖，等于绕过那道校验。
        from hiveweave.tools.result import FactKind

        _fact: FactKind | None = "runner_failed" if is_platform_side(e) else None
        return ToolResult.err(msg, fact=_fact, **_extra)

    # Health: process alive + a non-reserved port eventually listens.
    # Prefer the allocated port; if the app ignores PORT (app.server),
    # register the observed LISTEN port instead of killing the process.
    listening_port: int | None = None
    for _ in range(15):
        await asyncio.sleep(0.4)
        early = _early_exit_receipt_or_none(
            proc, cmd, log_path, _stamp, log_file
        )
        if early is not None:
            return early
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection("127.0.0.1", port),
                timeout=0.5,
            )
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass
            del reader
            listening_port = port
            break
        except Exception:
            observed = await asyncio.to_thread(
                pick_observed_listen_port, proc.pid, port
            )
            if observed:
                listening_port = observed
                break
            continue

    if listening_port is None:
        await asyncio.to_thread(terminate_spawned, proc)
        log_file.close()
        tail = _read_log_tail(log_path)
        msg = (
            f"Dev server pid={proc.pid} started but no non-reserved LISTEN "
            f"port was observed (tried {port}). Command was: {cmd}"
        )
        if tail:
            msg += f"\n--- log tail ({log_path.name}) ---\n{tail[-2000:]}"
        return ToolResult.err(msg, **_stamp)
    port = listening_port

    # Server is listening — detach the log file (process keeps the fd).
    # Do NOT close: the child process owns the fd via inheritance.
    # (On Windows the file stays readable; on POSIX the fd lives with the child.)

    commit = ""
    try:
        # #19：改走**接信任锚**的 git 入口（原先是裸 `hidden_run(["git", …])`）。
        # ⚠ 顺带去掉 `asyncio.to_thread` —— `_git` 本身是 async（`_git_sync` 才是
        # 同步孪生体），不再需要把阻塞调用丢线程池。
        from hiveweave.services.git_worktree.git_cmd import _git as _anchored_git

        # ⚠ **不传 project_root**（审计必修 2）：`workspace` 可能是 worktree，
        # 传它会撞 `AnchorRefusal` ⇒ 拒跑 ⇒ commit 静默变空。
        _ok, _out = await _anchored_git(
            ["rev-parse", "--short", "HEAD"], workspace, timeout=5,
        )
        if _ok:
            commit = (_out or "").strip()
    except Exception:
        pass

    try:
        rec = await asyncio.to_thread(
            register,
            ProcessRecord(
                project_id=project_id,
                port=port,
                pid=proc.pid,
                cwd=work_cwd,
                command=cmd,
                commit=commit,
            ),
        )
    except Exception as e:
        await asyncio.to_thread(terminate_spawned, proc)
        return ToolResult.err(f"Failed to register dev server: {e}", **_stamp)
    note = (
        f"Dev server started on http://localhost:{port}/ "
        f"(pid={proc.pid}, {cwd_display(work_cwd, params.cwd)}, listening=ok). "
        f"Log: {log_path}. "
        f"Do NOT use ports 5173/4000 — those are HiveWeave."
    )
    if verify_main_note:
        note = f"{note}\n{verify_main_note}"
    return ToolResult.ok(
        note,
        port=port,
        pid=proc.pid,
        cwd=work_cwd,
        command=cmd,
        url=f"http://localhost:{port}/",
        log_path=str(log_path),
        registry=rec.to_dict(),
        project_servers=[r.to_dict() for r in lookup_by_project(project_id)],
        **_stamp,
    )


@tool(
    "lookup_dev_server",
    "List this project's registered dev servers. Pass preferredPort to "
    "filter one port; omit to list all.",
    requires_workspace=False,
    security_level="read",
)
async def lookup_dev_server_tool(
    params: LookupDevServerParams, agent_id: str, workspace: str
) -> ToolResult:
    await asyncio.to_thread(hydrate_registry)
    project_id = await get_project_id(agent_id)
    if not project_id:
        return ToolResult.err("No project")
    if params.preferred_port and not is_reserved_port(params.preferred_port):
        hits = [
            r for r in await asyncio.to_thread(
                lookup_by_port, params.preferred_port
            )
            if r.project_id == project_id
        ]
        if hits:
            return ToolResult.ok(
                f"Found {len(hits)} registration(s) on port {params.preferred_port}",
                servers=_with_stale(hits),
            )
        return ToolResult.ok(
            f"No registry entry for port {params.preferred_port}",
            servers=[],
        )
    servers = await asyncio.to_thread(lookup_by_project, project_id)
    return ToolResult.ok(
        f"{len(servers)} registered server(s) for this project",
        servers=_with_stale(servers),
    )


@tool(
    "stop_dev_server",
    "Stop this project's registered dev server on preferredPort. "
    "Optional pid must match a registry pid for this project. "
    "Uses taskkill /T /PID (never /IM or Stop-Process). Never kills "
    "HiveWeave ports 4000/5173/4173. For bg-bash-/bg-sub- jobs use job_kill.",
    requires_workspace=False,
    security_level="shell",
)
async def stop_dev_server_tool(
    params: StopDevServerParams, agent_id: str, workspace: str
) -> ToolResult:
    project_id = await get_project_id(agent_id)
    if not project_id:
        return ToolResult.err(f"Agent {agent_id} has no project")

    port = int(params.preferred_port)
    if is_reserved_port(port):
        return ToolResult.blocked_err(
            f"Port {port} is reserved for HiveWeave. "
            "Use stop_dev_server on a project port (3000+), never 4000/5173/4173."
        )

    await asyncio.to_thread(hydrate_registry)
    await asyncio.to_thread(prune_dead_processes)

    if params.pid is not None:
        matches = [
            r for r in await asyncio.to_thread(lookup_by_project, project_id)
            if r.pid == int(params.pid)
        ]
        if not matches:
            return ToolResult.err(
                f"pid={params.pid} is not a registered server for this project. "
                "Use lookup_dev_server. job_kill is only for bg-bash-/bg-sub- jobs."
            )
        rec = matches[0]
        if rec.port != port:
            return ToolResult.err(
                f"pid={params.pid} is registered on port {rec.port}, "
                f"not preferredPort={port}."
            )

    result = await asyncio.to_thread(stop_process_by_port, project_id, port)
    failed = result.get("failed") or []
    stopped = result.get("stopped") or []
    if failed and not stopped:
        err = failed[0].get("error") or "stop failed"
        if "reserved" in str(err).lower():
            return ToolResult.blocked_err(str(err))
        return ToolResult.err(str(err), **result)
    if not stopped:
        return ToolResult.ok(
            f"No registered server on port {port} for this project. "
            "Use lookup_dev_server to list servers.",
            port=port,
            **result,
        )
    status = stopped[0].get("status") or "stopped"
    pid = stopped[0].get("pid")
    return ToolResult.ok(
        f"Stopped project server on port {port} (pid={pid}, status={status}).",
        port=port,
        pid=pid,
        **result,
    )

