"""ACL 沙箱 ↔ 工具/平台接线共享助手（spec §5.7 六入口，P1）。

把「受限 shell 命令行」「项目根解析」集中在此，bash.py / game_time.py 只做
薄接线。shell 方言适配 = P1 最大工作量（S1：Git Bash 受限下不可用，
受限 shell = pwsh 优先 + cmd 兜底）。

⚠ 「是否启用」**已不在此处判定**（#1 治本，2026-09-14）：判定 = `policy.py`
的 `resolve_spawn_decision()`（唯一判定点），路由 = `entry.py` 的
`spawn_agent_command()`；本模块的 `acl_sandbox_active()` 退化为布尔视图。
"""

from __future__ import annotations

import os
import shutil

import structlog

log = structlog.get_logger(__name__)


class PwshUnavailableError(RuntimeError):
    """``dialect="pwsh"`` 但 PATH 上无 pwsh —— 调用方应回执可操作错误。"""


def acl_sandbox_active() -> bool:
    """沙箱是否整体生效（**布尔视图**，兼容入口）。

    ⚠ #1 治本后本函数**不是判定点**，只是 `policy.sandbox_disabled_reason()`
    的布尔视图。工具侧不应再调用它 —— 判定走 `policy.resolve_spawn_decision()`
    （唯一判定点），路由走 `entry.spawn_agent_command()`。二者存在的意义见
    `policy.py` 模块头「执行面判定」注释：把判定留给调用方，就会重新长出
    「同一信号被五处各自解释」的病（`python_script` 拒 / 其余四条跑）。

    三值语义（批次 E）：``acl_sandbox=False`` 或 ``mode="off"`` → off；
    ``mode="on"`` → 强制开；``mode="auto"``（默认）→ Windows 即开；
    非 Windows → 一律 False。
    """
    from hiveweave.services.acl_sandbox.policy import sandbox_disabled_reason

    return sandbox_disabled_reason() is None


def _quote_windows_arg(arg: str) -> str:
    """单个 argv 元素的 Windows 引号（CommandLineToArgvW / list2cmdline 规则）。

    含空格/引号/反斜杠即整体加引号，并按标准算法转义：
    - 引号前的反斜杠翻倍再补一个（``\\"`` → 字面引号）；
    - 行尾反斜杠翻倍（避免与闭合引号合成转义）；
    - 其余反斜杠原样（2n 段不再被目标进程减半）。

    这正是 E10 修剥引号根因的核心：每个参数独立引用，用户输入里的
    引号/空格/UNC 反斜杠不再被整串命令行的外层解析误剥。
    """
    if arg == "":
        return '""'
    if not any(c.isspace() for c in arg) and '"' not in arg and "\\" not in arg:
        return arg
    out: list[str] = ['"']
    i = 0
    n = len(arg)
    while i < n:
        backslashes = 0
        while i < n and arg[i] == "\\":
            backslashes += 1
            i += 1
        if i == n:
            # 行尾反斜杠：翻倍（闭合引号前不参与转义）
            out.append("\\" * (backslashes * 2))
        elif arg[i] == '"':
            out.append("\\" * (backslashes * 2 + 1))
            out.append('"')
            i += 1
        else:
            out.append("\\" * backslashes)
            out.append(arg[i])
            i += 1
    out.append('"')
    return "".join(out)


def quote_windows_argv(argv: list[str]) -> str:
    """argv 数组 → CreateProcessAsUserW 可直收的命令行（逐元素独立引用）。"""
    return " ".join(_quote_windows_arg(a) for a in argv)


def build_confined_argv(command: str, *, dialect: str = "bash") -> list[str]:
    """把命令包装成受限 shell 的 argv 数组（E10 argv 化）。

    - ``dialect="bash"``（默认）：pwsh 优先，**verbatim** 交给 pwsh ——
      P1-3（B 结构解）词典翻译层（``_normalize_for_pwsh``）退役：bash 命令
      在受限模式以 PowerShell 语义原样执行；unix-only 命令由
      ``tools/bash._pwsh_dialect_gate`` 在执行前拒绝并给 pwsh 等价（不再
      静默错译/混血参数）。无 pwsh 时 cmd 兜底（``/s /c`` + ``_normalize_command``）。
    - ``dialect="pwsh"``：命令**已是 PowerShell 方言**（pwsh 工具），不做
      unix→pwsh 转译（转译会破坏合法 pwsh 语法，DSH_33 P0）；但**仍做可移植性
      别名规范化**（`python3`→`python`、`pip3`→`pip`，`skip_cmd_mapping=True`
      ⇒ 不映射 unix 动词）—— 与 `tools/bash._run_native` 的 pwsh 分支同语义
      （P1-8a：此前两个 pwsh 分支都不调归一化，是四处分支里唯二的例外）。
    - 两分支都注入 ``PWSH_ENCODING_PREAMBLE``（UTF-8 钉），防中文乱码（P1-3）。

    与 ``build_confined_command`` 的区别：返回 argv 数组，由 spawn 侧用
    ``quote_windows_argv`` 逐元素引用 → 避免整串转发时外壳二次剥引号。
    """
    pwsh = shutil.which("pwsh")
    from hiveweave.tools.bash import PWSH_ENCODING_PREAMBLE  # 惰性，避免循环导入

    if dialect == "pwsh":
        if not pwsh:
            raise PwshUnavailableError(
                "pwsh (PowerShell 7+) not found on PATH — the pwsh tool "
                "requires it. Use the bash tool instead."
            )
        from hiveweave.tools.bash import _normalize_command  # 惰性，避免循环导入

        return [pwsh, "-NoProfile", "-NonInteractive", "-Command",
                f"{PWSH_ENCODING_PREAMBLE}{_normalize_command(command, skip_cmd_mapping=True)}"]
    if pwsh:
        # P1-8a：这里过去也是**裸串直传**（与 pwsh 分支同病）。`dialect="bash"` 的
        # 「verbatim 交给 pwsh」指的是**不做方言转译**（不映射 unix 动词、不改写
        # pipe/flag），而 `python3`→`python` 是**可移植性别名**，不属于转译 ⇒ 必须做。
        # ⚠ `run_command` 在 pwsh 宿主仍暴露且走本分支（`tools_filter` 只隐藏
        # bash/bash_main），不接上则默认受限模式下 `python3` 仍原样落 pwsh。
        from hiveweave.tools.bash import _normalize_command  # 惰性，避免循环导入

        return [pwsh, "-NoProfile", "-NonInteractive", "-Command",
                f"{PWSH_ENCODING_PREAMBLE}{_normalize_command(command, skip_cmd_mapping=True)}"]
    cmd = os.environ.get("COMSPEC", "cmd.exe")
    from hiveweave.tools.bash import _normalize_command  # 惰性，避免循环导入

    return [cmd, "/s", "/c", _normalize_command(command)]


def build_confined_command(command: str) -> str:
    """把 bash 语法命令包装成受限 shell 的命令行（CreateProcessAsUserW 直收）。

    E10 后为 argv 化结果的字符串形态（逐元素引用），保留给仅接受字符串的
    调用方（sentinel / game_time）；新调用方优先用 ``build_confined_argv``。
    """
    return quote_windows_argv(build_confined_argv(command))


NAMED_PIPE_REMEDY = (
    "Windows 命名管道访问被拒。外层 shell 已运行，管道中的程序可能还没启动，"
    "无法据此判断测试结果。先核对前序操作的副作用，再单独执行失败的程序，"
    "去掉输出管道（如 | Select-Object），直接查看退出码和输出。"
)


NODE_TEST_ACL_REMEDY = (
    "Windows ACL sandbox blocks piped child-process spawns in `node --test`. "
    "Re-run in single-process mode: "
    "`node --test --experimental-test-isolation=none <files>` "
    "(or `--test-isolation=none` on Node 23+ if you get `bad option`)."
)


def acl_node_test_remedy(
    command: str,
    *,
    denied_by: str | None = None,
    error_text: str = "",
) -> str | None:
    """P0-6（mattermost-clone_03）：`node --test` 撞 Windows ACL 沙箱边界时的结构化处方。

    7/7 控制台代理曾在 `node --test` 撞 `unknown_acl`/`spawn EPERM` 后各自摸索
    `--experimental-test-isolation=none`。本助手在命中 `node --test`（或
    `npm/pnpm/yarn test`）且出现 `denied_by == "unknown_acl"` 或 `spawn EPERM`
    证据时返回可执行处方；文件锁型 `unlink` EPERM（无 spawn 证据）不命中。
    """
    import re as _re

    if not command:
        return None
    is_node_test = (
        _re.search(
            r"\bnode(?:\.exe)?\b[^\n|;&]*\s--?test(?![\w-])"
            r"|\b(?:npm|pnpm|yarn)\s+(?:run\s+)?test\b",
            command,
            _re.IGNORECASE,
        )
        is not None
    )
    if not is_node_test:
        return None
    text = error_text or ""
    low = text.lower()
    has_spawn_eperm = (
        _re.search(
            r"spawn\w*[\s\S]{0,80}?eperm"
            r"|eperm[\s\S]{0,80}?(?:spawn|child_process)"
            r"|operation\s+not\s+permitted[\s\S]{0,80}?spawn",
            text,
            _re.IGNORECASE,
        )
        is not None
    )
    if has_spawn_eperm:
        return NODE_TEST_ACL_REMEDY
    if denied_by == "unknown_acl" and "unlink" not in low:
        return NODE_TEST_ACL_REMEDY
    return None


async def resolve_project_root(project_id: str | None) -> str | None:
    """项目根 workspace（git/cache SID 派生源，§4.8/§8）。

    解析失败（无 project_id / 查询异常 / 未绑定）返回 None 并打告警 ——
    调用方应 fail-closed 而非静默把 worktree 当项目根（否则会建 per-worktree
    缓存且 git SID 授错目标）。
    """
    if not project_id:
        return None
    try:
        from hiveweave.services.worktree_review import project_main_workspace

        root = await project_main_workspace(project_id)
        if not root:
            log.warning(
                "acl_sandbox_project_root_unresolved",
                project_id=project_id,
                reason="no workspace binding",
            )
        return root
    except Exception as e:
        log.warning(
            "acl_sandbox_project_root_resolve_failed",
            project_id=project_id,
            error=str(e),
        )
        return None


async def project_sandbox_mode(project_id: str | None) -> str:
    """P3 (§9)：项目级 sandbox_mode —— ``danger-full-access`` = 逃生门（跳过沙箱）。

    无 project_id / 查询失败 / 未配置 → 返回 ``""``（继承 env，即默认启用）。
    """
    if not project_id:
        return ""
    try:
        from hiveweave.db import meta as meta_db

        row = await meta_db.query_one(
            "SELECT sandbox_mode FROM projects WHERE id = ?", [project_id]
        )
        if row is None:
            return ""
        return str(row["sandbox_mode"] or "").strip().lower()
    except Exception:
        return ""


async def fetch_additional_writable_dirs(project_root: str) -> list[str]:
    """P2 (§5.5b②)：项目级配置的附加可写目录（projects.additional_writable_dirs）。

    大小写不敏感匹配 workspace_path（Windows）。无配置/查询失败 → 空列表。
    调用方（spawn_confined）把结果作为 extra SID 组装进受限令牌 —— 空列表 =
    现状行为（不额外授予任何外部写）。
    """
    import json as _json
    import os as _os

    try:
        from hiveweave.db import meta as meta_db

        rows = await meta_db.query(
            "SELECT workspace_path, additional_writable_dirs FROM projects"
        )
        target = _os.path.normcase(_os.path.normpath(project_root))
        for r in rows:
            ws = r["workspace_path"] or ""
            if _os.path.normcase(_os.path.normpath(ws)) != target:
                continue
            raw = r["additional_writable_dirs"] or "[]"
            try:
                parsed = _json.loads(raw)
            except (ValueError, TypeError):
                return []
            return [str(d) for d in parsed if str(d).strip()]
    except Exception:
        return []
    return []
