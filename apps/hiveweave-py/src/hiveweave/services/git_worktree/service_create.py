"""GitWorktreeService create / checkpoint mixin."""
from __future__ import annotations

import asyncio
import os
import shutil
import time
from pathlib import Path
from typing import Any, List, TYPE_CHECKING

import structlog

from .constants import (
    CHECKPOINT_PREFIX,
    GENERATED_FILES,
    GIT_TIMEOUT,
    GITIGNORE_GENERATED_ENTRIES,
    detect_engine_gitignore_entries,
    QUARANTINE_DIR,
    TRACKED_WS_DIRS,
    WORKTREE_DIR,
    _RELOCATION_SUFFIXES,
    _WT_LIST_RE,
    _create_locks,
    _create_locks_guard,
    is_generated_path,
    is_regenerable_path,
    WT_STALE_PATH_RELOCATED,
)
from .conflict_markers import _reject_if_markers_landed, scan_conflict_markers
from .git_cmd import (
    _current_branch,
    _git,
    _resolve_base_branch,
    git_worktree_add_recorded,
    merge_in_progress,
    unmerged_paths,
)
from .git_anchor import platform_worktree_gitdir, verify_gitdir_identity


def _anchor_gitdir(project_root: str, worktree_path: str) -> str:
    """已收敛到 `git_anchor.platform_worktree_gitdir`（单点，批26-B / A673）。

    派生规则只有一份（与 `resolve_anchor` 同源）：add→record / remove→clear
    两个 choke point 都以它派生 gitdir，散落的私有副本曾被证明是漏录的温床。
    """
    return platform_worktree_gitdir(project_root, worktree_path)


async def _worktree_registration(
    workspace_path: str, path: str
) -> tuple[str, str] | None:
    """`path` 的还是不是在册工作树。``None`` = 在册（可以提交）。

    返回 ``(verdict, reason)``，verdict ∈ ``{"husk", "unverifiable"}`` ——
    **两档该做的动作不同**（审计 1-2 第 4 条）：`husk` = 残留目录，交给
    reconcile 清；`unverifiable` = 多半是信任锚在拒绝（可证篡改），要上报。
    合成一句会丢掉这个区别。

    判据两条，先便宜后权威：
      ① `_has_git(path)` —— husk 常连 `.git` 指针一起没了（rmtree 先删文件）；
      ② `git worktree list --porcelain` 里有没有这个 realpath —— **权威判据**
         （目录与 `.git` 指针都在、只是**注册**被删的情况，只有它认得出）。

    `cwd` 用 **`path` 自己**（不是 workspace_path）：判据问的是"这个目录在不在册"，
    从它自己问最自然，也保住调用方"checkpoint 的 git 操作都发生在被检那棵树里"
    这条既有不变量（`test_worktree_relocate_binding` 有断言看着它）。
    ⚠ 代价（有意识接受）：`path` 是 husk 时 ① 已先行拒掉；而「`.git` 指针在、
    注册没了」那种 husk 会先撞上信任锚的 `AnchorRefusal` ⇒ 归到 `unverifiable`
    而不是 `husk`（结论一样是拒绝，只是原因档不同）。

    ⚠ **查不了 ⇒ fail-closed**：放行等于把"拒绝"降级成"照做"。代价不对称 ——
    误拒 = agent 存不下工作（loud、可恢复）；误放行 = 主干被清空（不可逆，
    TEST_DSH_58/59 已实测 3 次）。
    """
    if not _has_git(path):
        return ("husk", "目录里没有 .git（husk：内容与注册都已消失）")
    ok, out = await _git(["worktree", "list", "--porcelain"], path,
                         project_root=workspace_path)
    if not ok:
        return ("unverifiable",
                "无法核对 worktree 注册（`git worktree list` 失败）："
                f"{(out or '').strip()[:200]}")
    want = os.path.normcase(os.path.realpath(path))
    for line in (out or "").splitlines():
        if not line.startswith("worktree "):
            continue
        listed = line[len("worktree "):].strip()
        try:
            if os.path.normcase(os.path.realpath(listed)) == want:
                return None
        except OSError:  # pragma: no cover — realpath 只对非法路径抛
            continue
    return ("husk", "不在 `git worktree list` 里（注册已被删除）")

from .git_identity import (
    PLATFORM_EMAIL,
    PLATFORM_NAME,
    agent_identity_args,
)
from .merge_support import (
    _auto_checkpoint_dirty_target,
    _merge_failure_result,
    parse_untracked_overwrite,
    quarantine_untracked_on_target,
)
from .naming import _branch_name, _slugify, compute_branch_name
from .paths import (
    _force_clear_path,
    _has_git,
    _is_bound_worktree_basename,
    _worktree_binding_under_project,
    _worktree_path,
)
from .porcelain import (
    _porcelain_non_hiveweave_dirty,
    _porcelain_tracked_dirty,
    _target_worktree_is_dirty,
)

log = structlog.get_logger(__name__)
from .reconcile import _log_worktree_rebuild_event


def _lockfile_rename_note(files: list[str], short_id: str) -> str:
    """TEST_DSH_70 P1-4：改名保留通道接上 lockfile 路的回执附注（纯函数）。

    checkpoint 把 ``GENERATED_FILES``（lockfile）从提交里剥离；旧回执的
    「改名保留为证据」建议只挂在 regen_stripped（tsbuildinfo 等）上，
    lockfile 路从未被提及 —— 报告定案「改名保留通道没接 lockfile 路」。
    本附注补上：改名保留的完整做法 + 诚实声明（平台不重生成有效
    lockfile，钉的权威是 MAIN 上已提交的 blob，语义修复须本机
    ``npm install`` / ``pnpm install``；后端不起 node）。
    剥离清单里含 lockfile 才返回文本，否则空串（不打扰普通剥离）。
    """
    renamed_lockfiles = [
        f for f in files or []
        if f.replace("\\", "/").rsplit("/", 1)[-1] in GENERATED_FILES
    ]
    if not renamed_lockfiles:
        return ""
    return (
        f" NOTE: lockfile(s) {', '.join(renamed_lockfiles[:3])} were "
        f"stripped from this commit. To keep one as evidence, rename it "
        f"with your short_id prefix (e.g. {short_id}-lockfile-evidence.txt) "
        f"and checkpoint again — renaming only preserves the evidence copy; "
        f"the platform does NOT regenerate a valid lockfile. The committed "
        f"blob on MAIN is the pinned authority; run `npm install` / `pnpm "
        f"install` locally if you need a semantically fresh one."
    )


class CreateMixin:
    """ensure_git_repo / create / checkpoint."""

    if TYPE_CHECKING:
        # Provided by the MergeMixin composed into GitWorktreeService.
        # Declared here so mypy can resolve the cross-mixin reference.
        _resolve_effective_worktree_path: Any

    async def ensure_git_repo(self, workspace_path: str) -> dict:
        """Ensure workspace is a git repo. Auto-init + master→main if needed.

        初始化时自动 commit 现有项目文件到 main 分支，这样 worktree
        创建时能继承完整代码。.gitignore 排除 node_modules/.hiveweave 私有区。

        Returns ``{success, initialized}`` or ``{success: False, message}``.
        """
        # ⭐ P2-2 跟进（P1-1，2026-09-22 审计）：物化**项目根**的
        # `.hiveweave/shared/`（团队网盘根）。
        # 为什么必须在这里、且**放在分支之前**：`_materialize_shared_dir` 原先
        # **只被 worktree 路径调用** ⇒ 存量/收养项目里 `<proj>/.hiveweave/shared`
        # 可能根本不存在；而 `_ensure_standing_grants` 对缺失目录是**刻意跳过**
        # （fail-soft，有守卫），MAIN 边界又**没有** `.hiveweave` 写权、无法自建
        # ⇒ **"谁都能写网盘"在那一格上不成立**（真令牌拟真实测：MAIN 边界
        # `mkdir .hiveweave\shared` exit=1、写文件 exit=1）。
        # ⚠ 放在**分支之前**是刻意的：`ensure_git_repo` 有两条路（存量/收养 走
        # 上方 early return、新建 走下方 init）—— 放分支前**一次覆盖两条**，
        # 避免"逐点替换清单"式漏点。幂等 + best-effort（内部 try 兜住）。
        await self._materialize_shared_dir(workspace_path)
        if _has_git(workspace_path):
            # Existing repo — still patch .gitignore idempotently (TEST6 P1-A),
            # and migrate legacy ignore rules (workspace tracking) if found.
            await self._migrate_legacy_hiveweave_ignore(workspace_path)
            await self._ensure_gitignore_entries(workspace_path)
            # P1-6 问题 B：**独立于** ignore 补写 —— ignore 对已 tracked 的文件无效，
            # 且 `_ensure_gitignore_entries` 在「条目齐全」时会提前 return（而
            # 「条目齐全 + 生成物已 tracked」恰恰是最常见的存量形态）。
            await self._untrack_generated_paths(workspace_path)
            # 收养仓库也要补兜底身份（审计 2026-09-15 ③）：本分支不写 config，
            # 而 `.git/config` 之后会被「锁死档」锁住 ⇒ 这里是**收养路径上最后的
            # 可写窗口**。只在 `user.name` 完全解析不到时才写（幂等，不动既有身份）。
            await self._seed_platform_identity(workspace_path)
            return {"success": True, "initialized": False}

        ok, _ = await _git(["--version"], workspace_path)
        if not ok:
            return {"success": False, "message": "Git is not installed or not on PATH."}

        ok, _ = await _git(["init"], workspace_path)
        if not ok:
            return {"success": False, "message": "Failed to initialize git repository."}
        # 身份指纹（R4）：在**创建点**记录项目 `.git` 的身份（早于任何 agent 命令）
        from .git_anchor import record_gitdir_identity

        record_gitdir_identity(os.path.join(workspace_path, ".git"))
        await self._seed_platform_identity(workspace_path)

        # Rename master → main (ignore failure — may already be main/trunk)
        await _git(["branch", "-m", "master", "main"], workspace_path)

        # Ensure git identity (needed for commits)
        await _git(["config", "user.email", "hiveweave@agent.local"], workspace_path)
        await _git(["config", "user.name", "HiveWeave Agent"], workspace_path)

        # 创建 .gitignore — 排除不应进入 worktree 的文件
        # (node_modules 每个 worktree 独立安装; .hiveweave 是平台私有目录;
        #  *.db 是数据库; dist/build 是构建产物; .env 是密钥)
        gitignore_path = Path(workspace_path) / ".gitignore"
        if not gitignore_path.exists():
            gitignore_content = """\
# HiveWeave 平台目录: 私有资产不入库 (worktrees/tool_outputs/logs/data.db 等)。
# shared/reports/drafts/handoffs 四目录为 agent 共享工作区, 反选入库 —
# 契约跨 worktree 可见可合并 (merge 可见冲突, 见 .gitattributes)。
.hiveweave/*
!.hiveweave/shared/
!.hiveweave/reports/
!.hiveweave/drafts/
!.hiveweave/handoffs/

# 依赖 (每个 worktree 独立安装)
node_modules/
.venv/
venv/

# 数据库
*.db
*.db-shm
*.db-wal

# 构建产物
dist/
build/
.next/
.nuxt/
.turbo/

# 密钥
.env
.env.*
!.env.example

# 缓存
__pycache__/
*.pyc
.cache/
coverage/

# 生成物 (tsc/vite/vitest 可再生输出 — TEST6 P1)
*.tsbuildinfo
test_output*.json
test-results/
playwright-report/

# 平台审计产物 (B-2: .audit 首轮审计遗留 untracked 噪音 + 不被 Remove-Item -Recurse 撞权限超时)
.audit/

# IDE
.idea/
.vscode/
"""
            gitignore_path.write_text(gitignore_content, encoding="utf-8")

        # 无论模板是新写的还是已存在的，都在这里补一次「平台保证条目 + 引擎
        # 种子」（审计 M2）。收养项目常见形态是**磁盘上已有 project.godot +
        # .godot/**（可能已被引擎生成）**；若只在新写模板的分支里不补，紧接着
        # 的 `git add -A` 就会把 `.godot/**` **正式入库** —— 正是 51 号的形态，
        # 而一旦入库，ignore 规则对它就永久无效（git 硬语义：ignore 只作用于
        # untracked 文件）。`_ensure_gitignore_entries` 写 `.git/info/exclude`，
        # 对 untracked 生效，所以必须**在下面的 add -A 之前**调用。
        await self._ensure_gitignore_entries(workspace_path)

# P1-1: .gitattributes — lockfile union merge strategy + EOL 钉住（P1-4）。
        # package-lock.json conflicts are 100% predictable (every executor
        # runs npm install); union merge avoids the textual conflict markers.
        # ⚠ TEST_DSH_70 P1-4（诚实化）：平台**没有** post-merge 自动重生成
        # lockfile 的实现，也不该由后端起 node —— union 只保证合并不炸，
        # 语义修复靠 agent 本机 npm/pnpm install。钉住的权威是 blob。
        gitattributes_path = Path(workspace_path) / ".gitattributes"
        if not gitattributes_path.exists():
            gitattributes_content = """\
# HiveWeave P1-1: generated files use union merge (no content conflicts).
# NOTE (TEST_DSH_70 P1-4): the platform does NOT auto-regenerate lockfiles
# post-merge — union only avoids conflict markers; the committed blob is
# the pinned authority. If you need a semantically fresh lockfile, run
# `npm install` / `pnpm install` yourself (the backend will not spawn node).
package-lock.json merge=union
pnpm-lock.yaml merge=union
yarn.lock merge=union

# ── P1-4: EOL 钉住（-text = 不做任何 EOL 归一/改写）──────────────
# Git-for-Windows 的 autocrlf（system gitconfig）会在 checkout 时把文本
# 文件改写成 CRLF —— 实测 CRLF 链 ≈70′ + 1 轮终验作废。只钉「内容敏感、
# 不该被 EOL 改写」的关键产物，文本源码不全锁（最小防污染面）。
# lockfiles：与平台 GENERATED_FILES 判定源同集 —— 换行即全量 diff、
# 且是钉依赖树的权威 blob。
package-lock.json -text
pnpm-lock.yaml -text
yarn.lock -text
Pipfile.lock -text
poetry.lock -text
composer.lock -text
Gemfile.lock -text
# 二进制产物（误被当文本做 EOL 转换 = 文件损坏）：
*.png -text
*.jpg -text
*.jpeg -text
*.gif -text
*.ico -text
*.webp -text
*.avif -text
*.pdf -text
*.zip -text
*.gz -text
*.7z -text
*.woff -text
*.woff2 -text
*.ttf -text
*.otf -text
*.eot -text
# 图纸/设计稿类（导出格式为二进制或含哈希校验，EOL 改写即失效）：
*.drawio -text
*.excalidraw -text
*.sketch -text
*.fig -text
*.psd -text
*.ai -text

# HiveWeave workspace shared docs: shared/ 契约用 binary (双方改动即冲突,
# 拒绝静默拼接成自相矛盾的规格); drafts/handoffs 是 append-only 日志,
# union 合并. reports/ 是 agent 产物, 走默认文本合并.
# `**` 让嵌套子目录 (shared/sub/contract.md) 也命中 — 单 `*` 只匹配直接子级.
.hiveweave/shared/**/*.md merge=binary
.hiveweave/drafts/**/*.md merge=union
.hiveweave/handoffs/**/*.md merge=union
"""
            gitattributes_path.write_text(gitattributes_content, encoding="utf-8")

        # 把现有项目文件 commit 到 main 分支
        await _git(["add", "-A"], workspace_path)
        ok, out = await _git(
            ["commit", "-m", "initial: project files imported by HiveWeave"],
            workspace_path,
        )
        if not ok:
            # 没有文件可 commit (空目录) — 用空提交兜底
            ok, _ = await _git(
                ["commit", "--allow-empty", "-m", "root: initialized by HiveWeave"],
                workspace_path,
            )
            if not ok:
                return {"success": False, "message": "Failed to create initial commit."}

        log.info("git_worktree.init_repo", workspace=workspace_path)
        return {"success": True, "initialized": True}

    async def _migrate_legacy_hiveweave_ignore(self, workspace_path: str) -> None:
        """Upgrade legacy ignore rules so shared workspace dirs become tracked.

        旧模板忽略整个 ``.hiveweave/`` (审计前), 新模板反选 shared/reports/
        drafts/handoffs 四目录入库。存量仓库的 `.gitignore` 是 tracked 文件,
        直接改会 dirty main 且触发 merge dirty gate; 所以迁移必须落成一次
        git 提交: 检查 → 重写 → ``git add`` + ``git commit`` (维护提交)。
        幂等: 无旧规则时 no-op。失败不致命 — 只记日志, 下次启动重试。
        """
        if not _has_git(workspace_path):
            return
        gi_path = Path(workspace_path) / ".gitignore"
        if not gi_path.exists():
            gi_path = Path(workspace_path) / ".git" / "info" / "exclude"
            if not gi_path.exists():
                return
        try:
            content = gi_path.read_text(encoding="utf-8", errors="replace")
        except OSError as e:
            log.warning("git_worktree.ignore_migrate_read_failed",
                        workspace=workspace_path, error=str(e))
            return
        lines = content.splitlines()
        has_legacy = any(ln.strip() == ".hiveweave/" for ln in lines)
        has_new = any(ln.strip() == ".hiveweave/*" for ln in lines) and any(
            ln.strip().startswith("!.hiveweave/") for ln in lines
        )
        if not has_legacy or has_new:
            return
        # Step 1: check nothing under .hiveweave is already tracked (lifting
        # the ignore must not silently fold pre-existing tracked helper files).
        ok_ls, ls_out = await _git(
            ["ls-files", ".hiveweave"], workspace_path
        )
        if ok_ls and (ls_out or "").strip():
            log.warning(
                "git_worktree.ignore_migrate_aborted_tracked_files",
                workspace=workspace_path,
                count=len([l for l in ls_out.splitlines() if l.strip()]),
            )
            return
        # P1-4：用户/外部 dirty 避让 —— 维护提交会与未保存的人工编辑赛跑
        # （report 实测：平台 05:55:47 自动提交 82d84a6 与用户手工编辑争同一
        # .gitignore，Agent stash 吞掉用户工作）。检测到 MAIN tracked dirty
        # 时跳过本次迁移，留到工作区干净后再试（幂等 no-op，下次启动重试）。
        ok_mig_st, mig_st_out = await _git(
            ["-c", "core.quotepath=false", "status", "--porcelain", "-z"],
            workspace_path,
        )
        if ok_mig_st:
            from .porcelain import _porcelain_tracked_dirty_paths

            migrate_dirty = _porcelain_tracked_dirty_paths(mig_st_out)
            # 只对 .gitignore/.gitattributes 自身 dirty 避让（迁移正写入的文件）；
            # 其它无关 dirty 不推迟迁移 —— 迁移提交 pathspec 只碰这两个文件，
            # 不会 sweep 用户其它未保存编辑。
            if migrate_dirty and any(
                p in (".gitignore", ".gitattributes") for p in migrate_dirty
            ):
                log.warning(
                    "git_worktree.ignore_migrate_deferred_user_dirty",
                    workspace=workspace_path,
                    paths=migrate_dirty[:5],
                    reason="human/external edits to the files being migrated",
                )
                return
        new_block = (
            "# HiveWeave 平台目录: 私有资产不入库 (worktrees/tool_outputs/)\n"
            "# logs/data.db 等)。shared/reports/drafts/handoffs 四目录为 agent\n"
            "# 共享工作区, 反选入库 — 契约跨 worktree 可见可合并。\n"
            ".hiveweave/*\n"
            "!.hiveweave/shared/\n"
            "!.hiveweave/reports/\n"
            "!.hiveweave/drafts/\n"
            "!.hiveweave/handoffs/\n"
        )
        out: list[str] = []
        for ln in lines:
            if ln.strip() == ".hiveweave/":
                out.extend(new_block.rstrip("\n").splitlines())
            else:
                out.append(ln)
        # .gitattributes may be absent in legacy repos — build the shared-docs
        # merge block and fold it into the same maintenance commit. Originals
        # are captured up front: the failed-add/failed-commit rollback must
        # restore them from memory (see _rollback_migration_files).
        attr_path = Path(workspace_path) / ".gitattributes"
        attr_block = (
            "\n# HiveWeave workspace shared docs: contracts use binary merge "
            "(conflicts visible, no silent splicing).\n"
            ".hiveweave/shared/**/*.md merge=binary\n"
            ".hiveweave/drafts/**/*.md merge=union\n"
            ".hiveweave/handoffs/**/*.md merge=union\n"
        )
        attr_existed = attr_path.exists()
        attr_original: str | None = None
        patched_attr = False
        attr_lines: list[str] = []
        try:
            if attr_existed:
                attr_original = attr_path.read_text(
                    encoding="utf-8", errors="replace"
                )
                attr_lines = attr_original.splitlines()
                if not any(
                    ".hiveweave/shared" in ln and "merge=binary" in ln
                    for ln in attr_lines
                ):
                    attr_lines.extend(attr_block.rstrip("\n").splitlines())
                    patched_attr = True
            else:
                attr_lines = attr_block.rstrip("\n").splitlines()
                patched_attr = True
        except OSError as e:
            log.warning("git_worktree.ignore_migrate_attr_read_failed",
                        workspace=workspace_path, error=str(e))
        try:
            gi_path.write_text("\n".join(out) + "\n", encoding="utf-8")
            if patched_attr:
                attr_path.write_text("\n".join(attr_lines) + "\n", encoding="utf-8")
            # Identity first: legacy repos may lack user.name/email — the
            # commit must not fail on that (audit P1: failure left .gitignore
            # rewritten-but-uncommitted and migration permanently stuck).
            id_args = ["-c", "user.name=HiveWeave Agent",
                       "-c", "user.email=hiveweave@agent.local"]
            # Pathspec commit: only the files we actually touched go into the
            # maintenance commit — never sweep unrelated dirty working files.
            # (.git/info/exclude fallback is untracked and needs no commit.)
            add_paths: list[str] = []
            if gi_path.name == ".gitignore":
                add_paths.append(".gitignore")
            if patched_attr:
                add_paths.append(".gitattributes")
            if not add_paths:
                log.info("git_worktree.ignore_migrate_nothing_committable",
                         workspace=workspace_path)
                return
            ok_add, add_out = await _git(
                id_args + ["add", "--"] + add_paths, workspace_path,
            )
            if not ok_add:
                await self._rollback_migration_files(
                    workspace_path, gi_path, content, attr_path,
                    attr_existed, attr_original,
                )
                log.warning(
                    "git_worktree.ignore_migrate_add_failed_rolled_back",
                    workspace=workspace_path, out=(add_out or "")[:200])
                return
            commit_ok, commit_out = await _git(
                id_args + ["commit", "-m",
                           "maintenance: track hiveweave shared workspace dirs"],
                workspace_path,
            )
            if commit_ok:
                log.info("git_worktree.ignore_migrated",
                         workspace=workspace_path)
                await self._quarantine_legacy_shared_wt_copies(workspace_path)
            elif "nothing to commit" in (commit_out or ""):
                pass
            else:
                # Roll back disk + index so the next startup retries —
                # otherwise the rewritten .gitignore is never committed and
                # main becomes permanently dirty (audit P1: the old single
                # `checkout HEAD -- <both>` pathspec failed wholesale when
                # .gitattributes was brand-new, restoring nothing).
                await self._rollback_migration_files(
                    workspace_path, gi_path, content, attr_path,
                    attr_existed, attr_original,
                )
                log.warning(
                    "git_worktree.ignore_migrate_commit_failed_rolled_back",
                    workspace=workspace_path, out=commit_out[:200])
        except OSError as e:
            log.warning("git_worktree.ignore_migrate_failed",
                        workspace=workspace_path, error=str(e))

    async def _rollback_migration_files(
        self,
        workspace_path: str,
        gi_path: Path,
        gi_original: str,
        attr_path: Path,
        attr_existed: bool,
        attr_original: str | None,
    ) -> None:
        """Restore .gitignore/.gitattributes (+ index) after a failed migration.

        P1-2 (audit): a single ``checkout HEAD -- <both>`` fails wholesale
        when .gitattributes is new (not in HEAD) — pathspec error, NOTHING
        restored, main left permanently dirty, and the migration no-ops on
        every future startup (the rewritten rules no longer contain the
        legacy ``.hiveweave/`` marker). Restore each file from the
        pre-migration in-memory original instead: files absent from HEAD are
        simply deleted; the ``.git/info/exclude`` fallback is rewritten (it
        is not a git path at all). Anything the failed add/commit staged is
        un-staged per path so the index does not linger dirty.
        """
        for rel in (".gitignore", ".gitattributes"):
            if not (Path(workspace_path) / rel).exists():
                continue
            ok_ls, ls_out = await _git(["ls-files", "--", rel], workspace_path)
            if ok_ls and (ls_out or "").strip():
                await _git(["reset", "--quiet", "HEAD", "--", rel],
                           workspace_path)
        try:
            gi_path.write_text(gi_original, encoding="utf-8")
        except OSError as e:
            log.warning("git_worktree.ignore_migrate_rollback_gi_failed",
                        workspace=workspace_path, error=str(e))
        try:
            if attr_existed and attr_original is not None:
                attr_path.write_text(attr_original, encoding="utf-8")
            elif attr_existed:
                # Original unreadable (OSError earlier) — fall back to HEAD.
                ok_e, _ = await _git(
                    ["cat-file", "-e", "HEAD:.gitattributes"], workspace_path
                )
                if ok_e:
                    await _git(
                        ["checkout", "HEAD", "--", ".gitattributes"],
                        workspace_path,
                    )
            else:
                attr_path.unlink(missing_ok=True)
        except OSError as e:
            log.warning("git_worktree.ignore_migrate_rollback_attr_failed",
                        workspace=workspace_path, error=str(e))

    async def _quarantine_legacy_shared_wt_copies(self, workspace_path: str) -> None:
        """Move pre-migration `.hiveweave/shared` copies inside EXISTING
        worktrees into the merge-quarantine dir.

        Before PR-A, every worktree got a plain file copy of shared/ (the old
        sync — untracked, never committed). After migration these untracked
        copies would make ``git merge main`` fail on the agent side*
        (untracked working tree files would be overwritten) with no
        quarantine path — deadlock. Preserve them, don't delete: content may
        be an agent's uncommitted contract edit.
        """
        if not _has_git(workspace_path):
            return
        ok_wt, wt_out = await _git(
            ["worktree", "list", "--porcelain"], workspace_path
        )
        if not ok_wt:
            return  # fall back to graceful no-op; merge-side gate still safe
        main_resolved = str(Path(workspace_path).resolve())
        wt_paths: list[str] = []
        for fld in (wt_out or "").split("\n\n"):
            lines = fld.splitlines()
            path_line = next((ln for ln in lines if ln.startswith("worktree ")),
                             None)
            if not path_line:
                continue
            wt = path_line[len("worktree "):].strip()
            if str(Path(wt).resolve()).lower() == main_resolved.lower():
                continue  # main checkout, not a linked worktree
            wt_paths.append(wt)
        for wt in wt_paths:
            await self._quarantine_legacy_shared_in_one(wt)

    async def _quarantine_legacy_shared_in_one(self, wt: str) -> None:
        """Move untracked legacy shared copies out of a single worktree.

        Only files that are NOT tracked in the worktree branch move — a
        tracked file is either the checkout of the real contract or the
        agent's committed edit; both are fine where they are. Untracked
        copies are moved (preserved, not deleted) under
        ``.hiveweave/merge-quarantine/legacy-sync-<stamp>/`` so the next
        ``git merge main`` does not fail with untracked overwrite.

        Detection uses ``git ls-files --others`` WITHOUT ``--exclude-standard``:
        legacy worktree branches still carry the OLD ``.gitignore`` that
        ignores all of ``.hiveweave/``, so the sync copies are IGNORED files
        — ``status --porcelain`` never lists them and the scan was a silent
        no-op (audit P1: the copies survived, then ``git merge main``
        silently overwrote them on fast-forward AND 3-way merge, losing the
        very agent contract edits this guard exists to preserve).
        ``ls-files --others`` lists ignored untracked files too, and never
        emits directory records.
        """
        hw = Path(wt) / ".hiveweave"
        if not hw.is_dir():
            return
        for tracked in TRACKED_WS_DIRS:
            if not (Path(wt) / tracked).is_dir():
                continue
            ok_ls, ls_out = await _git(
                ["ls-files", "-z", "--others", "--", tracked], wt,
            )
            if not ok_ls:
                continue
            untracked = [p for p in (ls_out or "").split("\x00") if p.strip()]
            if not untracked:
                continue
            stamp = f"legacy-sync-{int(time.time())}"
            qroot = Path(wt) / ".hiveweave" / "merge-quarantine" / stamp
            moved = 0
            for rel in untracked:
                src = Path(wt) / rel.replace("\\", "/")
                if not src.is_file():
                    continue
                dst = qroot / rel
                try:
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    shutil.move(str(src), str(dst))
                    moved += 1
                except OSError as e:
                    log.warning(
                        "git_worktree.legacy_shared_quarantine_failed",
                        wt=wt, rel=rel, error=str(e))
            if moved:
                log.info(
                    "git_worktree.legacy_shared_quarantined",
                    wt=wt, sub=tracked, moved=moved, stamp=stamp,
                    files=[p for p in untracked if p.strip()][:10],
                )

    async def _ensure_gitignore_entries(self, workspace_path: str) -> None:
        """TEST6 P1-A: add GITIGNORE_GENERATED_ENTRIES to the repo-local
        exclude file (``.git/info/exclude``), idempotently.

        Deliberately NOT the tracked ``.gitignore``: patching a tracked file
        would itself dirty main and trip the merge dirty gate. info/exclude
        is untracked, shared by all worktrees, and has identical semantics.
        """
        exclude = Path(workspace_path) / ".git" / "info" / "exclude"
        try:
            existing = ""
            if exclude.exists():
                existing = exclude.read_text(
                    encoding="utf-8", errors="replace"
                )
            existing_lines = {
                ln.strip() for ln in existing.splitlines() if ln.strip()
            }
            # 平台保证条目 + 按引擎探测的种子（fixlist #7）：后者只在目录里
            # 出现相应引擎标记文件时才生效，新项目/收养项目走同一条幂等路径，
            # 所以 agent 写出 project.godot 之后的第一次 ensure 就会补上。
            entries = (
                GITIGNORE_GENERATED_ENTRIES
                + detect_engine_gitignore_entries(workspace_path)
            )
            missing = [e for e in entries if e not in existing_lines]
            if not missing:
                return
            with open(exclude, "a", encoding="utf-8") as f:
                f.write(
                    "\n# HiveWeave generated artifacts (auto-appended)\n"
                    + "\n".join(missing)
                    + "\n"
                )
            log.info(
                "git_worktree.exclude_patched",
                workspace=workspace_path,
                added=missing,
            )
        except OSError as e:
            log.warning(
                "git_worktree.exclude_patch_failed",
                workspace=workspace_path,
                error=str(e),
            )

    async def _untrack_generated_paths(self, workspace_path: str) -> None:
        """P1-6 问题 B：让**已 tracked** 的生成物脱离跟踪。

        为什么必须做：`.git/info/exclude`（以及 `GITIGNORE_GENERATED_ENTRIES`）
        对**已 tracked** 的文件**无效** —— 只拦「新 add」（`constants.py:115` 逐字记着）。
        所以「补了 ignore 行」≠「生成物不再进版本库」；已在库里的必须显式去跟踪。

        ⚠ **只准碰 `is_generated_path()` 命中项**：否则会把 `.hiveweave/shared/`
        这类共享契约目录一起 `rm --cached` —— 那是另一条绝对不许碰的边界
        （`test_checkpoint_dirty_contract` 等守着它）。
        ⚠ 失败只告警不抛：本步是**卫生工作**，不是安全不变量，不能让它阻断建仓
        （与 ignore 补写同容忍度）。
        """
        from .constants import is_generated_path  # 惰性：不与 constants 的导入顺序耦合

        ok, out = await _git(["ls-files", "-z"], workspace_path)
        if not ok or not out:
            return
        targets = [p for p in out.split("\0") if p and is_generated_path(p)]
        if not targets:
            return
        # P1-6 问题 B：`-f --ignore-unmatch` 必须有 —— 缺它时路径集合里只要有一个
        # 已不存在的项，整条 git rm 就失败（rc=128），连存在的项也去不掉。
        ok_rm, rm_out = await _git(
            ["rm", "--cached", "-f", "--ignore-unmatch", "--quiet", "--"] + targets,
            workspace_path,
        )
        if not ok_rm:
            log.warning(
                "git_worktree.untrack_generated_failed",
                workspace=workspace_path,
                error=rm_out,
            )
            return
        log.info(
            "git_worktree.untracked_generated",
            workspace=workspace_path,
            count=len(targets),
        )

    def get_worktree_path(self, workspace_path: str, short_id: str) -> str | None:
        """Get the worktree path for an agent, or None if not found."""
        path = _worktree_path(workspace_path, short_id)
        return path if _has_git(path) else None

    # ── 1. CREATE ────────────────────────────────────────────

    async def create(self, workspace_path: str, short_id: str,
                     task_name: str | None = None,
                     base_branch: str = "main", *,
                     task_id: str | None = None) -> dict:
        """Allocate an isolated worktree + branch for a subordinate agent.

        task_name: DEPRECATED — 保留兼容旧调用方, 不再参与分支命名
        (P0 命名稳定化, 见 compute_branch_name)。

        Returns ``{success, path, branch}`` or ``{success: False, message}``.
        """
        lock_key = f"{Path(workspace_path).resolve()}::{short_id}"
        async with _create_locks_guard:
            lock = _create_locks.get(lock_key)
            if lock is None:
                lock = asyncio.Lock()
                _create_locks[lock_key] = lock
        async with lock:
            result = await self._create_unlocked(
                workspace_path, short_id, task_name, base_branch, task_id=task_id
            )
        # P1 (§7.1)：worktree standing ACE 后台铺设（幂等；沙箱 off 时 no-op）。
        # 首命令不再背传播成本。删→同路径重建走 verify-then-skip 兜底。
        if result.get("success") and result.get("path"):
            # Per-agent git 身份（同步写，先于 agent 首个 checkpoint）。
            await self._retire_worktree_config_carrier(
                workspace_path, result["path"], short_id
            )
            # 身份指纹（R4/A673 收口）：**记录**只发生在 add→record 单点
            # （`git_worktree_add_recorded`，本函数内所有 add——含重建/迁移
            # 分支——都走它）。此处只做**后置校验**，不再无条件重录：
            # 重录会把「同路径被替换的假仓」在幂等路径（树已存在、无 add）
            # 上 TOFU 洗白（旧代码 `record_gitdir_identity` 无条件记，一并封掉）。
            # 失配 ⇒ loud error；恢复走 git_anchor docstring「运维逃生门」
            # （删 <data_root>/git-anchor/<hash>.id，TOFU 重采纳）。
            gid = _anchor_gitdir(workspace_path, result["path"])
            mismatch = verify_gitdir_identity(gid)
            if mismatch:
                log.error(
                    "git_worktree.create_identity_mismatch",
                    short_id=short_id,
                    git_dir=gid,
                    reason=mismatch,
                )
            self._schedule_sandbox_grant(workspace_path, result["path"], short_id)
        return result

    async def _seed_platform_identity(self, workspace_path: str) -> None:
        """兜底身份：仓库**完全没有** user.name 时补平台身份（收养仓库）。

        ⚠ **必须在这里做**（`git init` 之后、`.git/config` 被「锁死档」封住之前）：
        锁死后连平台主体都没有 DELETE/DC ⇒ `git config <写>` 会失败。
        没有它，agent 自己在 worktree 里 `git commit` 会以
        "Please tell me who you are" 硬失败。
        """
        ok_chk, cur = await _git(["config", "user.name"], workspace_path)
        if ok_chk and (cur or "").strip():
            return
        await _git(["config", "user.name", PLATFORM_NAME], workspace_path)
        await _git(["config", "user.email", PLATFORM_EMAIL], workspace_path)
        log.info("git_worktree.platform_identity_seeded",
                 workspace=workspace_path)

    async def _retire_worktree_config_carrier(
        self, workspace_path: str, worktree_path: str, short_id: str
    ) -> None:
        """退休 worktree-local config 载体（fixqueue #2 残余 R3）。

        **原来**这里做的是 `config extensions.worktreeConfig true` +
        `config --worktree user.name/email` —— 代价是 git 从此会读
        `<proj>/.git/config.worktree` 与 `<gitdir>/config.worktree`，而后者在
        agent 可写面内（worktree gitdir 必须可写：index/index.lock），且
        `filter.<n>.clean` / `merge.<n>.driver` 是动态键名、`GIT_CONFIG_*` 覆盖不到
        ⇒ 实测平台进程会执行 agent 写的驱动。

        **现在**：把 repo 级 `extensions.worktreeConfig` 置 **false**（自愈存量项目；
        ⚠ 必须写 repo config —— 命令行 `-c extensions.worktreeConfig=false` 实测无效），
        于是那两个载体整体失效、不再依赖 ACL；per-agent 身份改由
        `git_identity.agent_identity_args()` 在**提交命令行**注入（见 checkpoint /
        pre-merge checkpoint），可见性与「作者=花名」不变。

        fail-quiet：这步失败不阻塞 worktree 创建（旧实现同哲学）；但会记 warning，
        且**不再**有任何东西把扩展打开。
        """
        try:
            from .git_identity import retire_worktree_config

            if not await retire_worktree_config(workspace_path):
                log.warning(
                    "git_worktree.worktree_config_carrier_retire_failed",
                    short_id=short_id, root=workspace_path,
                )
                return
        except Exception:
            log.warning("git_worktree.worktree_config_carrier_retire_error",
                        short_id=short_id)

    def _schedule_sandbox_grant(
        self, project_root: str, worktree_path: str, short_id: str
    ) -> None:
        """后台铺 worktree 根的能力 SID ACE（§4.4/§7.1，fail-quiet）。"""
        try:
            from hiveweave.services.acl_sandbox.service import ensure_standing_grants

            async def _bg() -> None:
                try:
                    await ensure_standing_grants(
                        workspace_path=worktree_path,
                        project_workspace_path=project_root,
                        agent_id=short_id,
                    )
                    # P0（2026-09-05）开工自检（fail-soft）：私有 TEMP 锚点
                    # 写+删探针 + OWNER_RIGHTS 死岛修复；失败只告警不阻断
                    # 建树（见 acl_sandbox/temppatch.probe_private_temp）。
                    from hiveweave.services.acl_sandbox.temppatch import (
                        probe_private_temp,
                    )

                    await probe_private_temp(
                        workspace_path=worktree_path,
                        agent_id=short_id,
                        project_workspace_path=project_root,
                    )
                except Exception as e:  # 铺授失败只告警，verify-then-skip 兜底
                    log.warning(
                        "acl_sandbox_worktree_grant_failed",
                        worktree=worktree_path, error=str(e),
                    )

            asyncio.create_task(_bg())
        except Exception as e:
            log.warning(
                "acl_sandbox_worktree_grant_spawn_failed",
                worktree=worktree_path, error=str(e),
            )

    async def _materialize_shared_dir(self, path: str) -> None:
        """P1-1: 物化 ``.hiveweave/shared/`` —— 空目录 git 不跟踪，worktree
        checkout 里不会物化，agent list_files 探路误报"不在树内"（report
        P1-1：两次被当"真不在树内"）。放一个 ``.keep.md`` 让 git 可跟踪：
        首个 checkpoint 后该目录在全部 worktree 常驻。best-effort 不阻塞创建。
        """
        try:
            from .constants import SHARED_DIR

            _sd = Path(path) / SHARED_DIR
            _sd.mkdir(parents=True, exist_ok=True)
            _keep = _sd / ".keep.md"
            if not _keep.exists():
                _keep.write_text(
                    "# HiveWeave shared workspace\n\n"
                    "Team-visible channel (read/write). Write: write_file to "
                    "this dir → checkpoint → merge; members see it after "
                    "their next worktree merge. Never put secrets here.\n",
                    encoding="utf-8",
                )
        except Exception:
            pass  # best-effort: don't fail worktree creation

    async def reattach_if_detached(
        self, path: str, *, branch: str,
    ) -> dict:
        """P0-2：detached 自修（实现见 `merge_support.reattach_if_detached`）。

        单独留一个方法，是为了让 merge 前置能经由 `self` 调用（组合类同时
        继承 CreateMixin / MergeMixin），不把两个 mixin 硬绑成导入依赖。
        """
        from .merge_support import reattach_if_detached as _impl

        return await _impl(path, branch=branch)

    async def _retask_worktree(
        self,
        path: str,
        target: str,
        *,
        base_branch: str,
        short_id: str,
        current: str | None,
    ) -> dict:
        """把已存在的树切到本任务的分支（agent 生命周期下的「接下一个任务」）。

        规则：
        - **只拒脏树的 tracked 改动**（untracked 留着 — 它们是上一任务的
          产物/证据，不随分支切换丢失；被误 commit 的风险由 merge 门禁管）；
        - 目标分支已存在（上一次尝试留下）⇒ attach，不 reset；
        - 否则从 ``base_branch`` 新建 —— 起点就是 MAIN 的当前 HEAD。
        """
        ok, out = await _git(
            ["status", "--porcelain", "--untracked-files=no"], path
        )
        if not ok:
            return {
                "success": False,
                "path": path,
                "message": f"re-task failed: cannot read status: {out}",
            }
        if (out or "").strip():
            where = (
                "detached HEAD (merged worktree)"
                if current is None
                else f"branch {current}"
            )
            return {
                "success": False,
                "path": path,
                "message": (
                    f"re-task refused: {where} has uncommitted tracked "
                    f"changes ({short_id}, {len(out.splitlines())} path(s)). "
                    "Discard them (or ask your coordinator to recover them) "
                    "before taking the next task — the platform will not "
                    "stash/reset your work, and commits made on a detached "
                    "HEAD would be orphaned."
                ),
            }

        exists, _ = await _git(
            ["rev-parse", "--verify", f"refs/heads/{target}"], path
        )
        if exists:
            ok, err = await _git(["checkout", target], path)
        else:
            ok, err = await _git(["checkout", "-b", target, base_branch], path)
        if not ok:
            return {
                "success": False,
                "path": path,
                "message": (
                    f"re-task failed: cannot switch {current or 'detached'} "
                    f"→ {target}: {err}"
                ),
            }
        log.info(
            "git_worktree.retasked",
            short_id=short_id,
            path=path,
            previous=current,
            branch=target,
            base=base_branch,
        )
        return {"success": True, "path": path, "branch": target}

    async def _create_unlocked(
        self,
        workspace_path: str,
        short_id: str,
        task_name: str | None = None,
        base_branch: str = "main",
        *,
        task_id: str | None = None,
    ) -> dict:
        repo = await self.ensure_git_repo(workspace_path)
        if not repo["success"]:
            return repo

        wt_root = Path(workspace_path) / WORKTREE_DIR
        wt_root.mkdir(parents=True, exist_ok=True)

        path = _worktree_path(workspace_path, short_id)
        branch = compute_branch_name(short_id, task_id)

        # Already exists and valid — idempotent.
        # P0 幂等脱钩修复: 返回 worktree 实际检出的分支, 不按当前入参
        # 新算 (新算名与检出分支可能不同: task_id 变化 / legacy slug 分支)。
        if _has_git(path):
            actual = await _current_branch(path)
            # P0-2（TEST_DSH_93，2026-11-03 生命周期改造）：树跟 Agent 走 ⇒
            # 同一棵树要接下一个任务。合并后树处于 detached（base HEAD）或
            # 仍停在已合并的旧分支上；此时必须**原地换分支**，否则下个任务
            # 会把提交打在已合并分支上（旧实现靠「合并即删树」绕过这个问题，
            # 代价是 husk / rebuild 拔河）。
            # 只在有 task_id 时换（legacy hw/<sid>/work 保持原语义）；树脏
            # 就拒绝，不静默 stash / reset。
            # 只在两种情况下换分支：
            # ① 有 task_id（任务级分支命名）；
            # ② 无 task_id 但树处于 detached（合并后的稳定态）—— 老代码把
            #    detached 当异常，返回 compute_branch_name() 这个**不存在的**
            #    分支名，调用方拿去 merge 会一路撞 worktree_detached。
            #    此时切回稳定的 hw/<sid>/work，恢复 legacy 契约。
            # 无 task_id 且已检在某条真实分支上 ⇒ 原样返回（不抢在执行任务）。
            if actual != branch and (task_id or actual is None):
                switched = await self._retask_worktree(
                    path,
                    branch,
                    base_branch=base_branch,
                    short_id=short_id,
                    current=actual,
                )
                if not switched.get("success"):
                    return switched
                actual = branch
            await self._materialize_shared_dir(path)
            return {
                "success": True,
                "path": path,
                "branch": actual or branch,
                "message": (
                    "worktree already exists. "
                    "Evidence files: prefix with short_id "
                    f"(e.g. {short_id}-verify.txt), never bare shared names."
                ),
                "cleared_error": True,
            }


        # Stale cleanup. Two failure modes we must handle before add:
        # 1) Path exists but is not a valid worktree (partial delete) →
        #    `worktree add` fails with "'<path>' already exists".
        # 2) Path is gone but git still has a registered worktree entry →
        #    add fails with "is a missing but registered worktree" until prune.
        # Always prune when the target is not a valid worktree.
        relocated = False  # P0-3: flag for caller to notify agent
        relocated_from: str | None = None  # TEST_DSH_70 P2-4 迁移回写

        def _note_relocation(result: dict) -> dict:
            """迁移回写（TEST_DSH_70 P2-4）：relocated 事实位进成功回执。

            此前 ``relocated`` 只置位不消费（"flag for caller to notify agent"
            是假宣称——org_tools 的 hire 路径等**不走 ensure.py 重定位通知**的
            调用方什么都收不到）。迁移不是修复：原树锁死废弃、新路径生效，
            这个事实必须跟着回执走（事件侧回写见 ``_log_worktree_rebuild_event``
            的 ``original_deprecated``）。
            """
            if not relocated:
                return result
            out = {
                **result,
                "relocated": True,
                "previous_path": relocated_from,
                "recovery_code": WT_STALE_PATH_RELOCATED,
            }
            out["message"] = (
                f"{result.get('message') or 'Worktree ready.'} "
                f"[{WT_STALE_PATH_RELOCATED}] original tree {relocated_from} "
                f"was locked/unrecoverable and is DEPRECATED — the live tree "
                f"is now {path}. Do not write to the old path; the platform "
                f"may clean it up."
            )
            return out

        if Path(path).exists():
            # P0-3: stop dev servers that may lock files (WinError 32 root cause)
            try:
                from hiveweave.services.process_registry import (
                    stop_processes_for_worktree,
                )

                stop_processes_for_worktree(path)
            except Exception:
                pass

            if not _force_clear_path(path):
                # P0-3: try git worktree repair + second clear attempt
                # (correct action for stale metadata, per postmortem §P0-3)
                await _git(["worktree", "repair", path], workspace_path)
                if not _force_clear_path(path):
                    # Last resort: alternate directory name (disk truly corrupted).
                    # P0-3: this is NOT silent — relocated flag notifies agent.
                    original_path = path
                    for suffix in _RELOCATION_SUFFIXES:
                        alt = path + suffix
                        # L5: if alt already exists as a valid worktree, reuse it
                        # (idempotent — prevents -c/-d proliferation when -b is healthy)
                        if _has_git(alt):
                            log.info(
                                "git_worktree.stale_path_reuse_existing",
                                original=path,
                                reuse=alt,
                            )
                            path = alt
                            relocated = True
                            relocated_from = original_path
                            await _log_worktree_rebuild_event(
                                workspace_path,
                                short_id,
                                reason="stale_path_reuse_existing",
                                original=original_path,
                                path=alt,
                                original_deprecated=True,
                            )
                            break
                        if not Path(alt).exists():
                            log.warning(
                                "git_worktree.stale_path_fallback",
                                original=path,
                                fallback=alt,
                            )
                            path = alt
                            relocated = True
                            relocated_from = original_path
                            await _log_worktree_rebuild_event(
                                workspace_path,
                                short_id,
                                reason="stale_path_fallback",
                                original=original_path,
                                path=alt,
                                original_deprecated=True,
                            )
                            break
                    else:
                        return {
                            "success": False,
                            "message": (
                                f"Failed to create worktree: stale path locked "
                                f"and could not be cleared: {path}"
                            ),
                        }
        await _git(["worktree", "prune"], workspace_path)

        fwd_path = path.replace("\\", "/")

        # If the agent branch already exists (worktree dir deleted but branch
        # kept), attach to it — do NOT -B reset, or we wipe executor commits.
        ok_list, branch_list = await _git(
            ["branch", "--list", branch], workspace_path
        )
        branch_exists = bool(
            ok_list and any(
                ln.strip().lstrip("* ").strip() == branch
                for ln in branch_list.splitlines()
                if ln.strip()
            )
        )
        if branch_exists:
            # 批26-B（A673）：create 路径全部 add 走唯一出口，成功即重录指纹。
            ok, out = await git_worktree_add_recorded(
                workspace_path, path, [fwd_path, branch]
            )
            if ok:
                log.info("git_worktree.create", short_id=short_id,
                         branch=branch, base="existing-branch")
                await self._materialize_shared_dir(path)
                return _note_relocation({
                    "success": True,
                    "path": path,
                    "branch": branch,
                    "message": (
                        f"Worktree ready. Name evidence files with {short_id}- "
                        f"prefix to avoid merge collisions."
                    ),
                })
            last_error = out
            # Path-exists race: clear husk and retry attach once
            err_l = (out or "").lower()
            if "already exists" in err_l:
                _force_clear_path(path)
                await _git(["worktree", "prune"], workspace_path)
                ok2, out2 = await git_worktree_add_recorded(
                    workspace_path, path, [fwd_path, branch]
                )
                if ok2:
                    log.info(
                        "git_worktree.create_retry_after_path_exists",
                        short_id=short_id,
                        branch=branch,
                    )
                    await self._materialize_shared_dir(path)
                    return _note_relocation({
                        "success": True,
                        "path": path,
                        "branch": branch,
                        "message": (
                            f"Worktree ready. Name evidence files with "
                            f"{short_id}- prefix to avoid merge collisions."
                        ),
                    })
                last_error = out2 or out
            # Fall through: branch may be checked out elsewhere; try -B paths
        else:
            last_error = ""

        # 3-level fallback: origin/<base> → <base> → HEAD
        # HEAD 作为最终兜底（当前分支），避免在只有 main 的仓库上尝试不存在的 master
        # Use -b (create) when branch was absent; -B only as last resort after
        # attach failed (e.g. branch locked by another worktree).
        flag = "-B" if branch_exists else "-b"
        # 批26-B（A673）：add_args 不含前导 ["worktree", "add"] —— 单点出口补。
        attempts = [
            [fwd_path, flag, branch, f"origin/{base_branch}"],
            [fwd_path, flag, branch, base_branch],
            [fwd_path, flag, branch, "HEAD"],
        ]
        for args in attempts:
            ok, out = await git_worktree_add_recorded(workspace_path, path, args)
            if ok:
                log.info("git_worktree.create", short_id=short_id,
                         branch=branch, base=base_branch)
                await self._materialize_shared_dir(path)
                return _note_relocation({
                    "success": True,
                    "path": path,
                    "branch": branch,
                    "message": (
                        f"Worktree ready. Name evidence files with {short_id}- "
                        f"prefix to avoid merge collisions."
                    ),
                })
            last_error = out
            # 检出超时 ≠ 参数不对：换 base 重试只会把整棵检出（实测 3-5 min、
            # WORKTREE_ADD_TIMEOUT=1800s）再付一次，三次尝试最坏 1.5h（审计 E）。
            # 而且 Windows 上 proc.kill 杀不掉 git 子进程树，git 往往仍在写盘、
            # 树最终是完好的 —— 直接落到下方 `_has_git(path)` 的 heal 判据。
            if "timed out after" in (out or ""):
                break
            # branch_exists detection can miss (format/race); -b then fails with
            # "a branch named X already exists" — or path husk left → clear + attach.
            err_l = (out or "").lower()
            if "already exists" in err_l:
                _force_clear_path(path)
                await _git(["worktree", "prune"], workspace_path)
                ok_att, out_att = await git_worktree_add_recorded(
                    workspace_path, path, [fwd_path, branch]
                )
                if ok_att:
                    log.info(
                        "git_worktree.create_attached_after_exists",
                        short_id=short_id,
                        branch=branch,
                    )
                    await self._materialize_shared_dir(path)
                    return _note_relocation({
                        "success": True,
                        "path": path,
                        "branch": branch,
                        "message": (
                            f"Worktree ready (attached existing branch). "
                            f"Name evidence files with {short_id}- prefix."
                        ),
                    })
                last_error = out_att or out

        # Final heal: another path may have created a valid tree during races
        if _has_git(path):
            actual = await _current_branch(path)
            await self._materialize_shared_dir(path)
            log.info(
                "git_worktree.create_healed_existing",
                short_id=short_id,
                branch=actual or branch,
                prior_error=last_error,
            )
            return _note_relocation({
                "success": True,
                "path": path,
                "branch": actual or branch,
                "message": "worktree healthy after create race",
                "cleared_error": True,
            })

        log.error("git_worktree.create_failed", short_id=short_id,
                  path=path, branch=branch, error=last_error)
        return {"success": False, "message": f"Failed to create worktree: {last_error}"}
    # ── 2. CHECKPOINT ────────────────────────────────────────

    async def checkpoint(self, workspace_path: str, short_id: str,
                         message: str) -> dict:
        """Snapshot current state (git add -A + commit). No empty commits.

        Returns ``{success, hash, count}`` or ``{success: False, message}``.

        ⚠ **入口必须校验「这棵树还在不在册」**（1-2，2026-09-16）。原来只查
        `Path(path).is_dir()`，而 #21 的现场正是**目录还在、内容与注册都没了**
        的 husk（合并后回收 worktree 被 Windows 文件锁挡住留下的残留）：
        门禁照常要求 checkpoint ⇒ 平台在 husk 里 `git add -A`。
        （`git add -A` 那一侧已由信任锚补 `--work-tree` 挡住"cwd 被当工作树根"，
        见 `git_anchor`；本处补的是"目录**看似**存在但不是工作树"这一层 ——
        它必须 **fail loud**，因为静默 no-op 会让 agent 以为工作存下来了。）
        """
        path = await self._resolve_effective_worktree_path(
            workspace_path, short_id
        )
        if not Path(path).is_dir():
            return {"success": False,
                    **self._empty_volume_fields(),
                    "message": f"Worktree for {short_id} does not exist."}
        registration = await _worktree_registration(workspace_path, path)
        if registration is not None:
            verdict, reason = registration
            log.error(
                "git_worktree.checkpoint_refused_unregistered_worktree",
                short_id=short_id,
                path=path,
                verdict=verdict,
                reason=reason,
            )
            if verdict == "husk":
                tail = (
                    "Likely a leftover husk (worktree removed but the "
                    "directory was locked). Nothing was committed — reconcile "
                    "cleans husks automatically (every agent start + a 6-min "
                    "tick), or you can wait/block this turn instead of "
                    "retrying the checkpoint."
                )
            else:
                tail = (
                    "The registration could not be verified — most often the "
                    "git trust anchor refusing a tampered worktree. Nothing "
                    "was committed. Report it rather than retrying."
                )
            return {
                "success": False,
                **self._empty_volume_fields(),
                "message": (
                    f"Checkpoint refused: {path} is not a registered git "
                    f"worktree ({reason}). A checkpoint there would have "
                    f"recorded every tracked file as deleted. {tail}"
                ),
            }

        # ⚠ **半合并态不得被 checkpoint 静默提交**（③，2026-09-16）。
        # `mode=materialize_conflict` 让"worktree 正处于 merge 中"第一次成为
        # **合法可达**状态（此前平台从不制造它 —— 两个方向失败即 abort）。
        # 而 `git add -A` 对一条未解决路径 = **标记为已解决**，随后的 commit 会把
        # 冲突标记（<<<<<<< / ======= / >>>>>>>）当成正常改动提交进去 ⇒
        # "半成品"从此变成一次看似正常的提交，后面所有基于 git 状态的判定
        # （behind/merged/评审）全部读到假的"干净"。⇒ fail loud，并给两条出路。
        if await merge_in_progress(path, workspace_path):
            conflicts = await unmerged_paths(path, workspace_path)
            log.warning(
                "git_worktree.checkpoint_refused_mid_merge",
                short_id=short_id,
                path=path,
                files=len(conflicts),
            )
            return {
                "success": False,
                **self._empty_volume_fields(),
                "message": (
                    f"Checkpoint refused: this worktree is mid-merge "
                    f"(conflicted file(s): "
                    f"{', '.join(conflicts[:12]) or 'git did not list them'}). "
                    "Staging now would mark every conflicted path as resolved "
                    "and commit the conflict markers as if they were finished "
                    "work. Nothing was committed. Two exits: (1) resolve the "
                    "conflicts, then `git add <files>` and commit; "
                    "(2) call git_worktree_sync with mode=abort to return to "
                    "the pre-merge HEAD."
                ),
            }

        ok, add_out = await _git(["add", "-A"], path, project_root=workspace_path)
        if not ok:
            # P1-2: 失败必须透传 git 原始输出（此前丢 stderr 只回"Failed to
            # stage files"，agent 只能盲试 —— platform-issue-report P1-2 的
            # 19.1 分钟自救马拉松根因）。
            add_detail = (add_out or "").strip()
            detail = f" | git: {add_detail[:400]}" if add_detail else ""
            return {
                "success": False,
                **self._empty_volume_fields(),
                "message": f"Failed to stage files{detail}",
            }

        # P1-1: strip GENERATED_FILES from staging (lockfiles cause predictable
        # merge conflicts; TEST_DSH_70 P1-4 诚实化：平台不自动重生成 —— 合并
        # 后语义修复靠 agent 本机 npm/pnpm install，钉的权威是 blob).
        # TEST6 P1-B: regenerable artifacts (tsbuildinfo / test_output*.json)
        # are stripped too — and de-tracked when already tracked, so they stop
        # dirtying every future checkout (merge-blocking main dirt).
        regen_stripped: list[str] = []
        gen_stripped: list[str] = []
        # P1-2: 平台私有时运行时目录（.hiveweave/* 中非 TRACKED_WS_DIRS）绝不
        # 提交 —— npm 缓存等 untracked 运行时目录曾导致 git add -A 失败，
        # 触发 agent 19 分钟自救马拉松（platform-issue-report P1-2）。
        runtime_stripped: list[str] = []
        _keep_prefixes = tuple(f"{d}/" for d in TRACKED_WS_DIRS)
        try:
            ok_st, staged_out = await _git(
                ["diff", "--cached", "--name-only"], path
            )
            if ok_st and staged_out:
                for ln in staged_out.splitlines():
                    fname = ln.strip()
                    if not fname:
                        continue
                    # Match by basename (lockfile at any depth)
                    basename = fname.rsplit("/", 1)[-1] if "/" in fname else fname
                    if basename in GENERATED_FILES:
                        gen_stripped.append(fname)
                    elif is_regenerable_path(fname):
                        regen_stripped.append(fname)
                    elif fname.startswith(".hiveweave/") and not any(
                        fname.startswith(kp) for kp in _keep_prefixes
                    ):
                        runtime_stripped.append(fname)
                if gen_stripped:
                    await _git(
                        ["reset", "HEAD", "--"] + gen_stripped, path
                    )
                    log.info(
                        "checkpoint_generated_files_stripped",
                        short_id=short_id,
                        files=gen_stripped[:10],
                    )
                if regen_stripped:
                    # De-track: stage the removal so the merge lands
                    # "untracked + gitignored" on main, not just unstaged.
                    await _git(
                        # P1-6 问题 B（2026-09-21，git 层实测）：缺 `-f --ignore-unmatch` 时，
                        # 只要路径里有**一个不存在**的项，整条 `git rm` 就失败（rc=128：
                        # `fatal: pathspec '...' did not match any files`）—— 连已存在的项也没去掉。
                        # 实测：加 `-f --ignore-unmatch` 后同一组输入 rc=0。
                        ["rm", "--cached", "-f", "--ignore-unmatch", "--quiet", "--"] + regen_stripped,
                        path,
                    )
                    log.info(
                        "checkpoint_regenerable_detracked",
                        short_id=short_id,
                        files=regen_stripped[:10],
                    )
                if runtime_stripped:
                    ok_rst, _ = await _git(
                        ["reset", "HEAD", "--"] + runtime_stripped, path
                    )
                    if not ok_rst:
                        # 兜底：reset 失败则 runtime 文件仍会进提交 —— 摘出
                        # 清单避免回执"声称已排除"而实际已提交（口径失真）；
                        # runtime_note 在函数后续 `if runtime_stripped:` 一并置空。
                        log.warning(
                            "checkpoint_platform_dirs_reset_failed",
                            short_id=short_id,
                            files=runtime_stripped[:10],
                        )
                        runtime_stripped = []
                    else:
                        log.info(
                            "checkpoint_platform_dirs_stripped",
                            short_id=short_id,
                            files=runtime_stripped[:10],
                        )
        except Exception:
            pass  # best-effort: don't fail checkpoint on strip

        # T1.2: 剥离说明进返回 message（此前只写 log.info，Agent 看不到）。
        # 措辞对齐 dirty 门禁新口径（T1.1）：生成物不再计入 dirty。
        # TEST_DSH_70 P1-4（诚实化）：不再宣称合并后平台会自动重生成 ——
        # 平台没有该实现；钉的权威是 MAIN 上的 blob，需要新 lockfile 由
        # agent 本机 npm/pnpm install 重生成（后端不起 node）。
        generated_note = ""
        if gen_stripped:
            generated_note = (
                f" NOTE: {len(gen_stripped)} generated file(s) stripped by "
                f"policy (never committed — the committed blob on MAIN "
                f"remains the pinned authority; the dirty gate no longer "
                f"counts them): "
                f"{', '.join(gen_stripped[:5])}"
                f"{'...' if len(gen_stripped) > 5 else ''}."
            )

        # Regenerable files get their own note — the generic ignored-files
        # warning below advises `git add -f`, which for this class just gets
        # stripped again next checkpoint (audit: dead-loop advice).
        regen_note = ""
        if regen_stripped:
            regen_note = (
                f" NOTE: {len(regen_stripped)} regenerable artifact(s) "
                f"de-tracked by design (never committed): "
                f"{', '.join(regen_stripped[:5])}"
                f"{'...' if len(regen_stripped) > 5 else ''}. To keep one "
                f"as evidence, rename it with your short_id prefix (e.g. "
                f"{short_id}-evidence.txt) and checkpoint again."
            )

        # TEST_DSH_70 P1-4：改名保留通道接上 lockfile 路 —— lockfile 剥离走
        # gen_stripped（GENERATED_FILES 优先判定），「改名保留为证据」建议
        # 此前只挂 regen_stripped ⇒ lockfile 路从未被提及。两张剥离清单都查；
        # 注意在两个 if 之外赋值（gen_stripped 可以单独非空）。
        lockfile_note = _lockfile_rename_note(
            gen_stripped + regen_stripped, short_id
        )

        # P1-2: 平台运行时目录剥离也进返回 message（agent 可见，避免改
        # .gitignore 自救 —— report 歪招典藏①）。
        runtime_note = ""
        if runtime_stripped:
            runtime_note = (
                f" NOTE: {len(runtime_stripped)} platform runtime path(s) "
                f"under .hiveweave/ excluded from this commit (platform "
                f"private; never commit them): "
                f"{', '.join(runtime_stripped[:5])}"
                f"{'...' if len(runtime_stripped) > 5 else ''}."
            )

        # P1 fix(TEST10): 检测被 .gitignore 屏蔽的产物文件
        # 如果 worktree 中有文件被 ignore，checkpoint 不会包含它们，
        # merge 后产物会静默丢失。主动警告 agent。
        ignored_warning = ""
        try:
            # 列出所有未跟踪+被忽略的文件
            ok_ign, ign_out = await _git(
                ["status", "--porcelain", "--ignored", "-u"], path
            )
            if ok_ign and ign_out:
                ignored_files = [
                    ln[3:].strip() for ln in ign_out.split("\n")
                    if ln.startswith("!!")
                ]
                # 只关注可能是产物的文件（排除 .pyc/__pycache__/.hiveweave 等）
                # 生成物走上面的 regen_note（`git add -f` 建议对它们是死循环）
                # ↓ 用单一判定源：lockfile 属于 `GENERATED_FILES`，若继续只读
                #   `is_regenerable_path` 则 lockfile 会被当成“人为忽略的源码”而建议
                #   `git add -f`，而 checkpoint 必剥离它 ⇒ 死循环。
                _NOISE = (".pyc", "__pycache__", ".hiveweave/", "node_modules/",
                          ".venv/", ".git/")
                product_ignored = [
                    f for f in ignored_files
                    if not any(n in f for n in _NOISE)
                    and not is_generated_path(f)
                ]
                if product_ignored:
                    ignored_warning = (
                        f" WARNING: {len(product_ignored)} file(s) are "
                        f".gitignore'd and will NOT be committed: "
                        f"{', '.join(product_ignored[:5])}"
                        f"{'...' if len(product_ignored) > 5 else ''}. "
                        f"Fix .gitignore or use `git add -f` to force-include."
                    )
                    log.warning(
                        "checkpoint_ignored_files",
                        short_id=short_id,
                        files=product_ignored[:10],
                    )
        except Exception:
            pass  # best-effort: don't fail checkpoint on ignore check

        # No changes → return current HEAD, count=0
        ok, status = await _git(["status", "--porcelain"], path, project_root=workspace_path)
        if ok and status == "":
            ok2, head = await _git(["rev-parse", "--short", "HEAD"], path, project_root=workspace_path)
            conflict_warning = await self._conflict_warning(path, workspace_path)
            return {"success": True, "hash": head if ok2 else "",
                    "count": 0,
                    **self._empty_volume_fields(),
                    "message": "no changes to commit" + ignored_warning
                               + generated_note + regen_note + lockfile_note
                               + conflict_warning}

        # T1.2/P0-1: 剥离后暂存区为空 = 剩余变更全是生成物/被忽略 —— 这是
        # 「按策略无事可提交」，不是失败。此前落到 git commit「nothing to
        # commit」→「Failed to create checkpoint commit」无原因失败（死锁
        # 的 checkpoint 侧）。
        ok_cached, cached_out = await _git(
            ["diff", "--cached", "--name-only"], path
        )
        if ok_cached and not (cached_out or "").strip():
            ok2, head = await _git(["rev-parse", "--short", "HEAD"], path, project_root=workspace_path)
            conflict_warning = await self._conflict_warning(path, workspace_path)
            return {
                "success": True,
                "hash": head if ok2 else "",
                "count": 0,
                **self._empty_volume_fields(),
                "message": (
                    "no committable changes"
                    + ignored_warning + generated_note + regen_note
                    + lockfile_note + runtime_note + conflict_warning
                ).strip(),
            }

        # ── 体积留痕（09-16 第 0 步 0-1）：**只观测，不拦门** ─────────────
        # 提交前取「父树体积」与「暂存区分类计数」，提交后取「新树体积」——
        # 三者的差才是"这次存档到底动了多少"。既有观测量 `count` 做不到这件事
        # （它数的是近 7 天 checkpoint 提交数）。
        _tree_before = await self._tree_file_count(path, "HEAD", workspace_path)
        _vol = await self._staged_change_volume(path, workspace_path)

        commit_msg = f"{CHECKPOINT_PREFIX} {message}"
        ok, commit_out = await _git(
            [*await agent_identity_args(short_id), "commit", "-m", commit_msg],
            path, project_root=workspace_path,
        )
        if not ok:
            # T1.2: 失败带 git commit 的 stderr/stdout（此前无原因失败），
            # 剥离清单非空时附上，便于区分「没东西可提交」与「真失败」。
            fail_detail = (commit_out or "").strip()
            stripped_all = gen_stripped + regen_stripped
            if stripped_all:
                stripped_note = (
                    "stripped-by-policy: " + ", ".join(stripped_all[:10])
                )
                fail_detail = (
                    f"{fail_detail} | {stripped_note}" if fail_detail
                    else stripped_note
                )
            return {
                "success": False,
                **self._empty_volume_fields(_tree_before),
                "message": (
                    "Failed to create checkpoint commit"
                    + (f": {fail_detail}" if fail_detail else "")
                ),
            }

        # 冲突预警在 commit 之后算: 本次存档新引入的变更参与预演(审计 P2-1),
        # 否则新写出的冲突要滞后一轮才暴露。
        conflict_warning = await self._conflict_warning(path, workspace_path)
        ok, head = await _git(["rev-parse", "--short", "HEAD"], path, project_root=workspace_path)
        count = await self._count_checkpoints(path)

        # ── 体积留痕的收口（09-16 第 0 步 0-1）──────────────────────────
        _tree_after = await self._tree_file_count(path, "HEAD", workspace_path)
        _deleted_share = (
            round(_vol["deleted"] / _tree_before, 3) if _tree_before else 0.0
        )
        # 触发条件（**留痕，不拦门**）：① 结果树为空 且 父树非空（= 清空全树）；
        # ② 单次删除量 ≥ 父树 50%。
        # ⚠ 有意**不做成 gate**：项目里确有"故意删干净再重建"的正常动作，拦门会误伤
        #   （见 fixplan「★ 下一步执行顺序」的「明确不做」）。这里只求"事后能看见"，
        #   把"要不要拦"留给 1-4 单独评估。
        _volume_alarm = bool(
            (_tree_after == 0 and (_tree_before or 0) > 0)
            or _deleted_share >= 0.5
        )
        _volume_note = ""
        if _volume_alarm:
            _volume_note = (
                f" WARNING: this checkpoint removed {_vol['deleted']} of "
                f"{_tree_before} tracked file(s) (tree {_tree_before} -> "
                f"{_tree_after}). If you did not intend that, check that you are "
                f"operating inside your OWN registered worktree — in a leftover "
                f"or empty directory git sees every tracked file as deleted."
            )
            log.warning(
                "git_worktree.checkpoint_volume_alarm",
                short_id=short_id,
                hash=head if ok else "",
                staged_deleted=_vol["deleted"],
                tree_files_before=_tree_before,
                tree_files_after=_tree_after,
                deleted_share=_deleted_share,
                note="单次存档大幅缩小了树（不拦门，仅留痕，供事后定位）",
            )
        # 键集合**派生**自 `_empty_volume_fields()`（唯一来源）—— 不在这里重写一遍，
        # 否则"成功路径"与各早退路径就会有**两份键清单**，单边加键不会被任何守卫发现
        # （审计 P2：同一事实两处判）。日志行也展开同一份，保证"日志字段 == 回执字段"。
        _volume_fields = {
            **self._empty_volume_fields(_tree_before),
            "staged_total": _vol["total"],
            "staged_added": _vol["added"],
            "staged_modified": _vol["modified"],
            "staged_deleted": _vol["deleted"],
            "tree_files_after": _tree_after,
            "deleted_share": _deleted_share,
            "volume_alarm": _volume_alarm,
        }
        log.info("git_worktree.checkpoint", short_id=short_id,
                 hash=head if ok else "", count=count, **_volume_fields)
        return {"success": True, "hash": head if ok else "", "count": count,
                **_volume_fields,
                "message": (ignored_warning + generated_note + regen_note
                            + lockfile_note + runtime_note + _volume_note
                            + conflict_warning) or None}

    async def _conflict_warning(self, path: str,
                               workspace_path: str) -> str:
        """checkpoint 回执的冲突预警文案(只提示, 绝不拦截——checkpoint 语义
        = 过程存档/回滚保险, 预警 fail-quiet)。"""
        try:
            from .conflict_predict import predict_merge_conflicts

            pred = await predict_merge_conflicts(
                path, project_root=workspace_path
            )
            if pred.status == "conflict":
                return (
                    f" WARNING: main 已领先 {pred.behind} 个提交, 且合并时将"
                    f"冲突: "
                    + (", ".join(pred.conflicts[:5])
                       if pred.conflicts else "(文件清单解析失败)")
                    + ("…" if len(pred.conflicts) > 5 else "")
                    + "。建议尽快用 `git_worktree_sync` 把 MAIN 并进你的树"
                      "（默认先拒绝可预判冲突、不留半成品；要就地手工解则 "
                      "mode=materialize_conflict）。"
                )
            if pred.degraded and pred.behind > 0 and pred.ahead > 0:
                return (
                    f" NOTE: main 已领先 {pred.behind} 个提交(本机 git 过旧,"
                    f"无法预演冲突)。建议用 `git_worktree_sync` 同步后再继续。"
                )
        except Exception:
            pass  # fail-quiet: 预警绝不影响存档
        return ""

    async def _count_checkpoints(self, path: str) -> int:
        """Count checkpoint commits in the last 7 days."""
        ok, log_out = await _git(
            ["log", "--oneline", f"--grep={CHECKPOINT_PREFIX}",
             "--since=7 days ago"],
            path,
        )
        if ok and log_out:
            return len([ln for ln in log_out.split("\n") if ln.strip()])
        return 1

    # ── 体积留痕（09-16 第 0 步 0-1）：**只观测，不拦** ──────────────
    #
    # 为什么必须有这两个：本函数的既有观测量 `count` = `_count_checkpoints()`
    # = **近 7 天的 checkpoint 提交数**，与本次变更量**无关**。实测后果：
    # A088（TEST_DSH_59）那次 `count=5` 的提交**删掉了 12 个 tracked 文件**
    # （A087 是 `count=18` 删 17 个）⇒ **那行日志无法区分"正常提交"与"清空全树"**。
    # 所以"体积"必须从**树**现算，不能从 checkpoint 计数推。

    @staticmethod
    def _empty_volume_fields(tree_files: int | None = None) -> dict:
        """未产生提交时的体积字段。

        **键集合与成功路径完全一致** —— 否则调用方读新字段会 KeyError，
        而"有的返回有、有的没有"正是本项目最忌讳的静默失效形态。
        本路径**不额外跑 git**（``tree_files=None``），因为它是最热的一条
        （每次"无变更"的 checkpoint 都走这里）。
        """
        return {
            "staged_total": 0,
            "staged_added": 0,
            "staged_modified": 0,
            "staged_deleted": 0,
            "tree_files_before": tree_files,
            "tree_files_after": tree_files,
            "deleted_share": 0.0,
            "volume_alarm": False,
        }

    async def _tree_file_count(
        self, path: str, rev: str, workspace_path: str | None = None
    ) -> int | None:
        """``<rev>`` 树里的 tracked 文件数（= 那棵树的"体积"）。

        失败返回 ``None`` —— 观测旁支，**绝不**影响存档（与 `_conflict_warning`
        同一条纪律：预警 fail-quiet）。
        """
        ok, out = await _git(
            ["ls-tree", "-r", "--name-only", rev],
            path,
            project_root=workspace_path,
        )
        if not ok:
            return None
        return len([ln for ln in (out or "").splitlines() if ln.strip()])

    async def _staged_change_volume(
        self, path: str, workspace_path: str | None = None
    ) -> dict[str, int]:
        """暂存区按 ``--name-status`` 分类计数：``added``/``modified``/``deleted``/``total``。

        ``R``（重命名）/``C``（复制）**一律计入 modified**：它们不是净删除，
        算进 deleted 会虚报事故；而"清空全树"必然表现为**大量 ``D``** ——
        这正是我们要能看见的那一档。
        """
        vol = {"added": 0, "modified": 0, "deleted": 0, "total": 0}
        ok, out = await _git(
            ["diff", "--cached", "--name-status"],
            path,
            project_root=workspace_path,
        )
        if not ok or not out:
            return vol
        for raw in out.splitlines():
            line = raw.strip()
            if not line:
                continue
            status = line.split("\t", 1)[0].strip().upper()[:1]
            vol["total"] += 1
            if status == "A":
                vol["added"] += 1
            elif status == "D":
                vol["deleted"] += 1
            else:
                vol["modified"] += 1
        return vol

    # ── 3. MERGE ─────────────────────────────────────────────
