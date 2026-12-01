"""GitWorktreeService merge mixin."""
from __future__ import annotations

import asyncio
import os
import re
import shutil
import time
from pathlib import Path
from typing import Any, List, TYPE_CHECKING

import structlog

from .constants import (
    CHECKPOINT_PREFIX,
    GENERATED_FILES,
    GIT_TIMEOUT,
    WORKTREE_DIR,
    _RELOCATION_SUFFIXES,
    _WT_LIST_RE,
    _create_locks,
    _create_locks_guard,
    WT_HUSK_REPAIR_REFUSED,
    WT_HUSK_REPAIR_REGAINED,
    WT_HUSK_REPAIR_RM_LOCKED,
    WT_HUSK_REPAIR_ADD_FAILED,
)
from .conflict_markers import _reject_if_markers_landed, scan_conflict_markers
from .git_identity import agent_identity_args
from .git_cmd import (
    _current_branch,
    _current_branch_strict,
    _git,
    _resolve_base_branch,
    _target_tip_short,
    git_worktree_add_recorded,
    merge_in_progress,
    unmerged_paths,
)
from .merge_support import (
    _auto_checkpoint_dirty_target,
    _merge_failure_result,
    classify_main_dirt,
    parse_untracked_overwrite,
    quarantine_untracked_on_target,
    restore_regenerable_dirt_or_reject,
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
)
from .reconcile import _try_reattach_worktree

log = structlog.get_logger(__name__)


def _quarantine_stamps(workspace_path: str) -> set[str]:
    """Snapshot of existing merge-quarantine stamp dirs (TEST_DSH_32 P8).

    P1-1 审计修复：merge 隔离区实际是 ``.hiveweave/merge-quarantine/<stamp>``
    （merge_support.quarantine_untracked_on_target 写入），此前误监听
    ``QUARANTINE_DIR``（worktree 整体搬迁隔离区）→ 差集永远为空 →
    ``[MERGE QUARANTINE]`` inbox 从未发出（P0-2 静默隔离的根因之一）。
    """
    root = Path(workspace_path) / ".hiveweave" / "merge-quarantine"
    if not root.exists():
        return set()
    return {p.name for p in root.iterdir() if p.is_dir()}


async def _new_quarantine_events(
    workspace_path: str, before: set[str]
) -> list[dict]:
    """Quarantine dirs created during this merge call, with their files."""
    events: list[dict] = []
    root = Path(workspace_path) / ".hiveweave" / "merge-quarantine"
    for name in sorted(_quarantine_stamps(workspace_path) - before):
        d = root / name
        files = [
            str(p.relative_to(d)).replace("\\", "/")
            for p in sorted(d.rglob("*")) if p.is_file()
        ]
        events.append({"stamp": name, "dest": str(d), "files": files})
    return events


async def _attach_quarantine_events(
    workspace_path: str, before: set[str], result: dict
) -> dict:
    """TEST_DSH_32 P8：任何返回路径（成功或失败）都透出本次隔离事件。

    隔离后重试又失败的路径（如先 untracked 隔离、重试撞真冲突）此前
    会把已搬进隔离区的文件静默丢掉——统一在返回前补附（审计 P3-5）。
    """
    try:
        q_events = await _new_quarantine_events(workspace_path, before)
        if q_events:
            result.setdefault("quarantined", q_events)
            qf = [f for e in q_events for f in e["files"]]
            base = result.get("message") or ""
            result["message"] = (
                f"{base}\n[QUARANTINE] {len(qf)} uncommitted file(s) on "
                "target were moved to merge-quarantine: "
                + ", ".join(qf[:12])
                + " — see the [MERGE QUARANTINE] inbox notice."
            ).strip()
    except Exception as e:
        log.debug("attach_quarantine_events_failed", error=str(e))
    return result


def _release_note(preserved: dict) -> str:
    """合并后分支未释放的**如实**说明（P0-2 复审：每条承诺都要有承接者）。

    旧文案统一写 "reconcile will retry later"，但 reconcile 显式跳过
    「被活跃 worktree 检出的分支」—— assignee_busy / detach_failed 这两种
    恰恰就是「还检着」，承诺不成立。真实回收点：下一次 re-task（把树切走）
    或 dismiss。
    """
    reason = str(preserved.get("reason") or "unmerged")
    branch = preserved.get("branch")
    if reason == "assignee_busy":
        return (
            f" NOTE: task branch {branch} kept — assignee still has "
            "in-flight tasks; it is released when the tree takes its "
            "next task."
        )
    if reason == "detach_failed":
        return (
            f" WARNING: task branch {branch} kept — worktree dirty/locked; "
            "it is released when the tree takes its next task (re-task)."
        )
    return (
        f" WARNING: task branch {branch} kept ({reason}); "
        "reconcile TTL will retry once no worktree checks it out."
    )


async def _publish_merge_landed(
    workspace_path: str, short_id: str, *, branch: str, target: str, hash_: str
) -> None:
    """merge 成功必须留下**事实**（P1-3 ②，2026-09-21）。

    病灶：`grep -rn "fact_bus.publish(" src/` = **1**（只有 `fs_errors.py:57`），
    而 merge 的**三个成功返回点**（`service_merge.py` 的三处）**一处都没发**
    —— 尽管 `fact_bus.py` 的 docstring 把 `merge_landed` 当例子。
    后果：等待 `merge_landed` 的 agent（`kind="fact"` 契约）永远等不到
    ⇒ 只能干等到 TTL（与 P1-3 ① 的僵尸等待同族）。

    ⚠⚠ **必须带 `project_id`**：`fact_bus._persist` 第一行就是
    ``if not fact.project_id: return`` ⇒ 不带它时事实**只活在内存环里**
    （进程内等待者仍会被唤醒，但**永不落库**、重启即丢）。
    实测（TEST_DSH_66，2026-09-22）：`git_worktree_merge` **47 步全 completed**、
    `task.merged` **9 次**，而项目库 `facts` 表 **0 行** —— 就是漏了它。

    best-effort：总线/落库故障不影响 merge 结果本身（与 `fs_errors` 同款）；
    但**project 查不到要 log.warning**（否则与"根本没发生 merge"同形）。
    """
    try:
        from hiveweave.db import meta as meta_db
        from hiveweave.services import fact_bus

        project_id = await meta_db.get_project_id_by_workspace(workspace_path)
        if not project_id:
            log.warning(
                "merge_landed_project_unresolved",
                workspace=workspace_path,
                short_id=short_id,
            )
            return
        fact_bus.publish(
            "merge_landed",
            short_id,
            {"branch": branch, "target": target, "hash": hash_ or ""},
            project_id=project_id,
        )
    except Exception as e:  # noqa: BLE001 — 事实缺失不该把 merge 判失败
        log.debug("merge_landed_publish_failed", short_id=short_id, error=str(e))


class MergeMixin:
    """merge / merge_by_branch / branch resolution."""

    if TYPE_CHECKING:
        # Provided by the LifecycleMixin composed into GitWorktreeService.
        # Declared here so mypy can resolve the cross-mixin reference.
        delete: Any

    async def _resolve_agent_branch(self, workspace_path: str, short_id: str,
                                    task_name: str | None,
                                    task_id: str | None) -> str:
        """解析 agent 分支名 — 事实优先, 入参兜底。

        1. worktree 还在 → 实际检出分支 (legacy slug / t- 新名通吃,
           根治 task_name 重算与首次命名脱钩导致的 merge 解析问题)
        2. 有 task_id → 稳定命名 t-<id8>
        3. 只有 task_name → legacy slug 命名 (向后兼容旧调用方)
        """
        path = await self._resolve_effective_worktree_path(
            workspace_path, short_id
        )
        if _has_git(path):
            actual = await _current_branch(path)
            if actual:
                return actual
        if task_id:
            return compute_branch_name(short_id, task_id)
        return _branch_name(short_id, task_name or "task")

    @staticmethod
    async def _resolve_effective_worktree_path(
        workspace_path: str, short_id: str
    ) -> str:
        """Single source: actual worktree dir for merge/checkpoint/rollback/…

        Prefer DB ``workspace_path`` when it is a legal binding for this
        short_id (canonical **or** ``-b/-c/-d`` relocate), has ``.git``,
        and resolves under this project's ``.hiveweave/worktrees/``.
        Only then fall back to the canonical path. Preferring canonical when
        both exist re-created the TEST_YLGY A015 split: heal wrote to
        ``A015-b`` while checkpoint/merge stared at locked ``A015``.
        """
        canonical = _worktree_path(workspace_path, short_id)
        try:
            from hiveweave.services.org import OrgService

            org = OrgService()
            agents = await org.list_agents()
            for a in agents:
                if (a.get("short_id") or "") != short_id:
                    continue
                db_path = (a.get("workspace_path") or "").strip()
                if not db_path or not _has_git(db_path):
                    break
                basename = Path(db_path).name
                if not _is_bound_worktree_basename(basename, short_id):
                    break
                if not _worktree_binding_under_project(db_path, workspace_path):
                    log.warning(
                        "git_worktree.resolve_effective_path_outside_project",
                        short_id=short_id,
                        workspace=workspace_path,
                        db_path=db_path,
                    )
                    break
                if db_path != canonical:
                    log.info(
                        "git_worktree.resolve_effective_path_db",
                        short_id=short_id,
                        canonical=canonical,
                        actual=db_path,
                    )
                return db_path
        except Exception:
            pass
        return canonical

    async def _auto_repair_husk(
        self,
        workspace_path: str,
        short_id: str,
        path: str,
        branch: str,
    ) -> tuple[str | None, dict]:
        """Husk（目录无 .git）自动修复：停进程 → 删空壳 → 重新注册 worktree。

        2026-08-11 A023 事故：D3 预条件检测到 husk 只报 "Trigger worktree
        repair"，但 agent 侧无 repair 工具，团队只能手动 ``git worktree
        add`` 绕圈（CEO 反复撞 husk 40 分钟）。分支存在时这里直接重建到
        规范路径 —— 与磐石手动做的事等价，但平台自动完成。

        **TEST_DSH_70 P2-4（「修不了就别宣称在修」）**：修复失败返回
        ``(具名恢复码 + 可操作文案, 诊断)``——失败不再是泛化 "Device busy"：
        - **具名恢复码**（``WT_HUSK_REPAIR_*``，constants.py）：可 grep、
          可断言，回执与日志同名，杜绝"auto-repair failed 持续 ≥90min
          却每次看起来像在修"的观测黑洞；
        - **持锁者探针**：删除失败时列出平台注册表内仍存活的持锁嫌疑
          （pid/port/cwd），让"杀谁"变成可执行动作；
        - **锁死契约接线**：本路径会 rmtree 绑定目录并 ``git worktree add``
          （写 ``.git/worktrees/<name>/`` 元数据）——按 AGENTS.md git/ACL
          锁死契约，先 ``unlock_git_lockdown`` 再动手。

        Returns ``(None, {"code": None})`` on success, or
        ``(error message with named recovery code, diagnostics)`` on failure.
        """
        diagnostics: dict = {"code": None, "holders": []}
        # 文件系统审计 F2：repair 会 rmtree —— path 必须是本项目
        # .hiveweave/worktrees/ 下的绑定目录（DB workspace_path 损坏时
        # _resolve_effective_worktree_path 可能返回任意路径；husk 无 .git
        # 绕过了 DB 分支的 binding 校验，这里必须兜底）。
        if not _worktree_binding_under_project(path, workspace_path):
            diagnostics["code"] = WT_HUSK_REPAIR_REFUSED
            log.warning(
                "git_worktree.merge_husk_repair_refused",
                short_id=short_id, path=path,
                recovery_code=WT_HUSK_REPAIR_REFUSED,
            )
            return (
                f"[{WT_HUSK_REPAIR_REFUSED}] {path} is not a binding under this "
                f"project's .hiveweave/worktrees/ — refusing to delete it. "
                f"Fix the agent's workspace_path first.",
                diagnostics,
            )
        try:
            from hiveweave.services.process_registry import (
                stop_processes_for_worktree,
            )

            stop_processes_for_worktree(path)
        except Exception:
            pass
        # AGENTS.md git/ACL 锁死契约：删/移 .git 附近路径前必须解锁（本路径
        # 随后还会 git worktree add 写 .git/worktrees/ 元数据）。与
        # service_lifecycle 的两处 worktree remove 接线同款（best-effort，
        # 失败只留痕——真实判据是下面的目录状态与 git 退出状态）。
        try:
            from hiveweave.services.acl_sandbox.service import unlock_git_lockdown

            unlock_git_lockdown(workspace_path)
        except Exception as exc:  # noqa: BLE001 — 解锁失败不挡修复，留痕即可
            log.debug(
                "git_worktree.merge_husk_repair_unlock_failed",
                root=workspace_path, error=str(exc),
            )
        shutil.rmtree(path, ignore_errors=True)
        # 并发窗口二次 stat：stop 进程期间可能已有并发 add 复活该目录
        if Path(path).exists() and _has_git(path):
            diagnostics["code"] = WT_HUSK_REPAIR_REGAINED
            log.info(
                "git_worktree.merge_husk_repair_regained",
                short_id=short_id, path=path,
                recovery_code=WT_HUSK_REPAIR_REGAINED,
            )
            return (
                f"[{WT_HUSK_REPAIR_REGAINED}] {path} regained .git during repair "
                f"(concurrent worktree add) — it is a live tree now, "
                f"retry the merge.",
                diagnostics,
            )
        if Path(path).exists():
            # 持锁者探针（P2-4）：泛化 "Device busy" 换成"谁还活着"。
            try:
                from hiveweave.services.process_registry import (
                    probe_processes_for_worktree,
                )

                diagnostics["holders"] = probe_processes_for_worktree(path)
            except Exception as exc:  # noqa: BLE001 — 探针 best-effort
                log.debug(
                    "git_worktree.merge_husk_probe_failed", error=str(exc)
                )
            diagnostics["code"] = WT_HUSK_REPAIR_RM_LOCKED
            holder_txt = ""
            if diagnostics["holders"]:
                holder_txt = " Registered holders still alive: " + "; ".join(
                    f"pid={h['pid']} port={h['port']} cwd={h['cwd']}"
                    for h in diagnostics["holders"][:5]
                )
            log.error(
                "git_worktree.merge_husk_repair_rm_locked",
                short_id=short_id, path=path,
                recovery_code=WT_HUSK_REPAIR_RM_LOCKED,
                holders=diagnostics["holders"],
            )
            return (
                f"[{WT_HUSK_REPAIR_RM_LOCKED}] could not remove husk directory "
                f"{path} (locked by a process — Device busy). This merge-side "
                f"auto-repair did NOT succeed and stops here — background "
                f"reconcile keeps retrying the removal, but the tree stays "
                f"corrupted until the holder is gone."
                f"{holder_txt} Kill the holding process (or move the directory "
                f"aside manually), then retry.",
                diagnostics,
            )
        # 批26-B（A673 add→record 单点）：husk 重建的 add 走唯一出口，
        # 成功后 gitdir 身份指纹必被重录 —— 否则同路径重建（新 inode）后
        # 旧指纹仍在，修完 husk 平台反而对该树永久拒跑（A673 现场）。
        ok, out = await git_worktree_add_recorded(
            workspace_path, path, [path.replace("\\", "/"), branch]
        )
        if not ok:
            diagnostics["code"] = WT_HUSK_REPAIR_ADD_FAILED
            log.error(
                "git_worktree.merge_husk_repair_add_failed",
                short_id=short_id, path=path, branch=branch,
                recovery_code=WT_HUSK_REPAIR_ADD_FAILED,
                error=(out or "").strip()[:200],
            )
            return (
                f"[{WT_HUSK_REPAIR_ADD_FAILED}] git worktree add {path} {branch} "
                f"failed: {out.strip()[:200]}",
                diagnostics,
            )
        log.info(
            "git_worktree.merge_husk_auto_repaired",
            short_id=short_id,
            path=path,
            branch=branch,
        )
        return None, diagnostics

    async def _validate_merge_preconditions(
        self, workspace_path: str, short_id: str, branch: str,
        target_branch: str = "main",
    ) -> dict | None:
        """D3 precondition gate: validate worktree health before merge.

        Prevents the TEST16 D3 scenario where a husk worktree (no branch,
        no .git) gets "merged" via file copy, producing orphan commits.

        Checks 1-3 only apply when the worktree directory EXISTS on disk.
        If the directory is absent the branch may still be mergeable from
        the main repo (e.g. worktree removed but branch preserved).

        Returns None if all preconditions pass (caller should proceed),
        or a dict result to return early (error or no-op success).
        """
        # P0-1: resolve effective path (DB fallback for relocated worktrees)
        path = await self._resolve_effective_worktree_path(
            workspace_path, short_id
        )

        # Checks 1-3: only relevant when the worktree directory exists.
        # A missing directory is NOT an error — the branch can still be
        # merged from the main repo (worktree deleted, branch preserved).
        if Path(path).is_dir():
            # 0. **半合并态**（③ 2026-09-16）：这棵 worktree 正在 merge 中
            #    （`git_worktree_sync mode=materialize_conflict` 合法产生的状态）
            #    ⇒ 必须挡在这里，两条理由都是实测出来的：
            #    ① 本函数下方 Step 1 的 pre-merge checkpoint 会跑 `add -A` +
            #       `commit` ⇒ 未解决路径被当作"已解决"提交，**MERGE_HEAD 随之
            #       消失** ⇒ 树看起来干净，本批两处新闸门（sync 的 mid-merge 拒绝、
            #       checkpoint 的 mid-merge 拒绝）**同时失效**，且冲突标记进了
            #       一次正常提交（探针实证：`rev-list --parents -n1 HEAD` 由 2 词
            #       变 3 词 = 生成了合并提交）。
            #    ② merge 会照常报 merged=True 并随后释放任务分支（P0-2 后
            #       树保留、只 detach + branch -d）⇒ agent 正在手工解的冲突
            #       会随 detach 变成游离改动，且全程无一处回执提及。
            if await merge_in_progress(path, workspace_path):
                conflicts = await unmerged_paths(path, workspace_path)
                log.warning(
                    "git_worktree.merge_refused_mid_merge",
                    short_id=short_id, branch=branch, files=len(conflicts),
                )
                return {
                    "success": False,
                    "reason": "merge_in_progress",
                    "error_code": "merge_in_progress",
                    "conflicts": conflicts,
                    "message": (
                        f"Merge refused: worktree for {short_id} ({branch}) is "
                        "mid-merge. Committing now would discard the "
                        "in-progress resolution and destroy the merge state "
                        f"(conflicted file(s): "
                        f"{', '.join(conflicts[:12]) or 'git did not list them'}). "
                        "Finish it first: resolve the conflicts, `git add` "
                        "them and commit, then merge. To throw the merge away "
                        "instead, call git_worktree_sync with mode=abort."
                    ),
                }

            # 1. Source directory must have .git (file or dir)
            if not _has_git(path):
                log.warning(
                    "git_worktree.merge_precondition_no_git",
                    short_id=short_id, path=path, branch=branch,
                )
                # 2026-08-11 A023 事故：husk 自动修复（分支存在时重建到规范
                # 路径），修复成功重跑本函数继续校验；失败返回具名恢复码 +
                # 持锁者探针结果（P2-4：修不了就别宣称在修）。
                repair_err, repair_diag = await self._auto_repair_husk(
                    workspace_path, short_id, path, branch
                )
                if repair_err is None:
                    log.info(
                        "git_worktree.merge_precondition_husk_repaired",
                        short_id=short_id, path=path, branch=branch,
                    )
                    return await self._validate_merge_preconditions(
                        workspace_path, short_id, branch, target_branch
                    )
                return {
                    "success": False,
                    "reason": "precondition_failed",
                    "error_code": "merge_husk_unrepaired",
                    "recovery_code": repair_diag.get("code"),
                    "holders": repair_diag.get("holders") or [],
                    "message": (
                        f"Merge precondition failed: worktree directory for "
                        f"{short_id} has no .git (husk detected at {path}). "
                        f"Auto-repair attempted but {repair_err} The worktree "
                        f"is corrupted; reconcile will also retry husk "
                        f"cleanup. Move the directory aside or kill the "
                        f"holding process, then retry."
                    ),
                    "branch": branch,
                }

            # 2. Source directory must be a registered worktree
            ok_wl, wl_out = await _git(["worktree", "list"], workspace_path)
            if ok_wl:
                norm_path = os.path.normcase(str(Path(path)))
                registered = any(
                    os.path.normcase(line.split()[0]) == norm_path
                    for line in (wl_out or "").splitlines()
                    if line.strip()
                )
                if not registered:
                    reattached = await _try_reattach_worktree(
                        workspace_path, short_id, path
                    )
                    if reattached:
                        log.info(
                            "git_worktree.merge_precondition_reattached",
                            short_id=short_id, path=path, branch=branch,
                        )
                    else:
                        log.warning(
                            "git_worktree.merge_precondition_not_registered",
                            short_id=short_id, path=path, branch=branch,
                        )
                        return {
                            "success": False,
                            "reason": "precondition_failed",
                            "error_code": "merge_worktree_unregistered",
                            "message": (
                                f"Merge precondition failed: worktree directory "
                                f"for {short_id} ({path}) is not registered in "
                                f"'git worktree list' and auto-reattach failed. "
                                f"Nothing is registered, so this cannot be "
                                f"merged. Fix: run `git_worktree_status` (read "
                                f"`head_state`), `git_worktree_checkpoint` to save "
                                f"any uncommitted work, then ask the platform to "
                                f"re-provision the worktree — do NOT run raw "
                                f"`git worktree repair` yourself (agents have no "
                                f"shell-level git access here)."
                            ),
                            "branch": branch,
                        }

            # 3. Source must have a registered branch (not detached HEAD)
            #    ⚠ A673 读侧单列：信任锚拒跑 ≠ detached HEAD —— `_current_branch`
            #    把两者都折叠成 None，指纹失配曾被伪装成「无分支可合并」。
            #    `_current_branch_strict` 把锚拒单列出来，单独成档（fail-closed）。
            actual_branch, anchor_refusal = await _current_branch_strict(
                path, workspace_path
            )
            if anchor_refusal:
                log.warning(
                    "git_worktree.merge_precondition_anchor_refused",
                    short_id=short_id, path=path, branch=branch,
                    reason=anchor_refusal[:200],
                )
                return {
                    "success": False,
                    "reason": "anchor_refused",
                    "error_code": "merge_anchor_refused",
                    "anchor_refused": True,
                    "message": (
                        f"Merge precondition failed: 信任锚拒绝在 worktree "
                        f"{path} 上执行 git，无法读取分支状态 —— 这不是 "
                        f"detached HEAD、也不是 worktree 丢失。{anchor_refusal}"
                    ),
                    "branch": branch,
                }
            if not actual_branch:
                # ⭐ P0-2（2026-11-05）：detached 先**自修**再报错。
                # 旧文案让 agent「Trigger worktree repair」，而它根本没有这个
                # 工具（实测 6 处处方里 3 处可达，全部指向不存在的动作）。
                # 自修口径：分支 ref 还在 ⇒ attach；ref 已删 ⇒ 在**当前 HEAD**
                # 建分支（游离提交不能丢，绝不能从 base 重建）。
                _ra = await self.reattach_if_detached(path, branch=branch)
                if _ra.get("reattached"):
                    log.info(
                        "git_worktree.merge_precondition_auto_reattached",
                        short_id=short_id, branch=_ra.get("branch"),
                    )
                    actual_branch = _ra.get("branch")
                else:
                    log.warning(
                        "git_worktree.merge_precondition_detached_head",
                        short_id=short_id, path=path, branch=branch,
                        reattach_reason=_ra.get("reason"),
                    )
                    return {
                        "success": False,
                        "reason": "precondition_failed",
                        "error_code": "merge_detached_head",
                        "head_state": "detached",
                        "head_sha": _ra.get("head_sha"),
                        "message": (
                            f"Merge precondition failed: worktree for {short_id} "
                            f"({path}) is in detached HEAD state and auto-reattach "
                            f"did not succeed ({_ra.get('reason')}). "
                            "Do this: run `git_worktree_status` to read `head_state`, "
                            "take a `git_worktree_checkpoint` if you have uncommitted "
                            "work, then retry the merge."
                        ),
                        "branch": branch,
                    }

        # 4. Source must be ahead of target — ahead == 0 is a no-op success
        ok_ahead, ahead_out = await _git(
            ["rev-list", "--count", f"{target_branch}..{branch}"],
            workspace_path,
        )
        if ok_ahead and (ahead_out or "").strip() == "0":
            log.info(
                "git_worktree.merge_precondition_noop",
                short_id=short_id, branch=branch, target=target_branch,
            )
            return {
                "success": True,
                "merged": False,
                "already_up_to_date": True,
                # TEST_DSH_62 P5/L8：merge 回执文本带稳定 outcome token
                # （merged / already_merged / nothing_to_merge 三语义），
                # 模型唯一可见通道是文本——不加结构化字段。
                # T22-①（S16）：回执只陈述事实，禁称 COMPLETE —— 0 commit
                # ahead = 没有任何合并发生。此前「The merge is COMPLETE」
                # 让 CEO 误以为已合并、executor 以为 CEO 已 merge，45 分钟
                # 双等死锁。事实 + 核查处方（prompt-authoring §3）。
                "message": (
                    f"outcome=nothing_to_merge: branch {branch} has 0 "
                    f"commits ahead of {target_branch} — nothing to merge. "
                    f"当前分支相对 {target_branch} 零提交"
                    "（nothing to merge）——没有发生任何合并。"
                    "若你预期合并已发生：检查分支名与 worktree 状态"
                    "（git_worktree_list / git_worktree_status），"
                    "或向任务相关方确认。"
                    # 批25 修复2b：补下一步精确处方 —— 最常见根因是改动
                    # 还没落提交（0 ahead），checkpoint 后重试即可。
                    "下一步：改动若尚未提交，先在该 worktree 里 "
                    "git_worktree_checkpoint 生成提交，再重试 merge；"
                    "若工作不在本分支，核对分支归属后再合并正确分支。"
                ),
                "branch": branch,
                "ahead": 0,
                "short_id": short_id,
            }

        return None

    async def preflight_merge(
        self,
        workspace_path: str,
        short_id: str,
        branch: str,
        target_branch: str = "main",
    ) -> dict:
        """只读 merge 预检（dry-run）— 列出全部缺失前置条件，零改动。

        与 ``_validate_merge_preconditions`` 的区别：不自动修复 husk、
        不清理 regenerable 脏文件、不提交 —— 纯检查。merge() 失败时
        ``_aggregate_merge_blockers`` 复用同一份检查聚合补报。

        Returns ``{"success": bool, "dry_run": True, "missing": [{code,
        message}], "already_up_to_date": bool, "branch": str}``。
        """
        missing: list[dict] = []
        path = await self._resolve_effective_worktree_path(
            workspace_path, short_id
        )
        if Path(path).is_dir():
            if not _has_git(path):
                missing.append({
                    "code": "worktree_husk",
                    "message": (
                        f"worktree 目录 {path} 无 .git（husk）—— 平台会尝试自动重建；"
                        f"若仍失败，用 `git_worktree_status` 看 head_state，"
                        f"`git_worktree_checkpoint` 保存未提交工作后重试 merge"
                    ),
                })
            else:
                ok_wl, wl_out = await _git(["worktree", "list"], workspace_path)
                if ok_wl:
                    norm_path = os.path.normcase(str(Path(path)))
                    registered = any(
                        os.path.normcase(line.split()[0]) == norm_path
                        for line in (wl_out or "").splitlines()
                        if line.strip()
                    )
                    if not registered:
                        missing.append({
                            "code": "worktree_unregistered",
                            "message": (
                                f"worktree 目录 {path} 未在 'git worktree "
                                f"list' 注册 — 需 repair（重建 + 重新挂接）"
                            ),
                        })
                    else:
                        # A673 读侧单列：锚拒（gitdir 指纹失配等）此前在这里被
                        # `_current_branch` 的 None 折叠成 worktree_detached。
                        actual, anchor_refusal = await _current_branch_strict(
                            path, workspace_path
                        )
                        if anchor_refusal:
                            missing.append({
                                "code": "anchor_refused",
                                # 拒因文本自带 [anchor_refused] 标记与 TOFU 处方
                                "message": anchor_refusal,
                            })
                        elif not actual:
                            missing.append({
                                "code": "worktree_detached",
                                "message": (
                                    f"worktree {path} 处于 detached HEAD "
                                    f"— 无分支可合并，需 repair 后重试"
                                ),
                            })
        dirt = await classify_main_dirt(workspace_path)
        if dirt["hard_blockers"]:
            # P1-4 author 事实位：MAIN 上未提交的 tracked 改动默认视为
            # 人工/外部编辑（Agent 产出应经 worktree+merge）——文案引导
            # 通知用户确认，禁止 Agent 用 stash 吞掉用户未保存的工作。
            _dirty = dirt["hard_blockers"][:8]
            _author_hint = (
                "（疑似人工/外部编辑 —— 请通知用户确认后再合，勿 stash/"
                "删除吞掉未保存工作）"
                if dirt.get("user_suspect")
                else ""
            )
            missing.append({
                "code": "main_dirty",
                "message": (
                    "MAIN 有未提交变更（merge 会硬拒）"
                    + _author_hint
                    + "：" + ", ".join(_dirty)
                ),
            })
        ok_b, b_out = await _git(["branch", "--list", branch], workspace_path)
        branch_exists = bool(ok_b) and any(
            (ln.strip()[2:].strip() if ln.strip().startswith(("* ", "+ "))
             else ln.strip()) == branch
            for ln in (b_out or "").splitlines()
            if ln.strip()
        )
        if not branch_exists:
            missing.append({
                "code": "branch_missing",
                "message": f"分支 {branch} 不存在（可能已合并拆除）",
            })
        ahead = 0
        ok_ahead, ahead_out = await _git(
            ["rev-list", "--count", f"{target_branch}..{branch}"],
            workspace_path,
        )
        if ok_ahead:
            try:
                ahead = int((ahead_out or "0").strip() or "0")
            except ValueError:
                ahead = 0
        return {
            "success": not missing,
            "dry_run": True,
            "missing": missing,
            "already_up_to_date": ahead == 0 and not missing,
            "branch": branch,
        }

    async def _aggregate_merge_blockers(
        self,
        workspace_path: str,
        short_id: str,
        branch: str,
        target_branch: str,
        base: dict,
        *,
        skip_codes: set[str],
    ) -> dict:
        """merge 失败时聚合补报其余缺失前置条件（撞门前一次性可见）。

        ``base`` 是已命中的失败 dict（首个错误文案原样保留）；缺失项里
        与 base 同源（已被首错覆盖）的 code 经 ``skip_codes`` 过滤。
        """
        try:
            report = await self.preflight_merge(
                workspace_path, short_id, branch, target_branch
            )
            extras = [
                i for i in report.get("missing", []) if i["code"] not in skip_codes
            ]
            if extras:
                base = dict(base)
                msg = str(base.get("message") or "")
                base["message"] = (
                    msg
                    + "\n\n[additional blockers]\n"
                    + "\n".join(
                        f"- [{i['code']}] {i['message']}" for i in extras
                    )
                )
        except Exception as e:
            log.debug("merge_aggregate_blockers_failed", error=str(e))
        return base

    async def merge(self, workspace_path: str, short_id: str,
                    task_name: str | None = None,
                    target_branch: str = "main", *,
                    task_id: str | None = None) -> dict:
        """Merge agent branch into target (git merge --no-edit --no-ff), then cleanup.

        用 --no-edit (非 ff-only)。成功后的清理口径（P0-2 生命周期改造）：
        **只释放任务分支、保留工作树**（release_task_branch）—— 树是
        agent 级资源，下个任务还要用；契约 09 原来的「成功后 remove
        worktree+分支」已废止（它正是 husk / rebuild 拔河的来源）。
        冲突时 abort, worktree 保留 — executor 在自己的 worktree 里合 main 解冲突.

        F13b（修复计划 2026-08-30）：强制 --no-ff —— 短功能分支若被
        fast-forward 合入则不产生 merge commit；删除 ref 后 merge 幂等
        判据（git log --grep ^Merge branch 'X'）无法识别「已合入」，FF
        盲区会让再次 merge 落入错误通道（边界审计 P1）。--no-ff 保证
        每次实际合入留 merge commit，幂等判据闭环。

        task_name: DEPRECATED — 不再用于命名; 分支以 worktree 实际检出
        为准 (legacy slug 分支通吃), 仅作无 worktree 时的 legacy 兜底。

        Returns ``{success, merged, hash, branch, files?}`` or
        ``{success: False, message, conflicts?, branch, files?}``.
        """
        branch = await self._resolve_agent_branch(
            workspace_path, short_id, task_name, task_id
        )

        # TEST_DSH_32 P8：跟踪本次 merge 新建的隔离目录（静默搬移 → 必发通知）
        _q_before = _quarantine_stamps(workspace_path)

        # D3 precondition validation: reject husk/corrupted worktrees early
        precond = await self._validate_merge_preconditions(
            workspace_path, short_id, branch, target_branch
        )
        if precond is not None:
            return await self._aggregate_merge_blockers(
                workspace_path, short_id, branch, target_branch, precond,
                skip_codes={
                    "worktree_husk", "worktree_unregistered", "worktree_detached",
                    "anchor_refused",
                },
            )

        ok, _ = await _git(["checkout", target_branch], workspace_path)
        if not ok:
            return {"success": False,
                    "message": f"Failed to checkout {target_branch}",
                    "branch": branch}

        # Dirty main → split by regenerability (TEST6 P1-C; shared with
        # merge_by_branch via merge_support.restore_regenerable_dirt_or_reject).
        reject = await restore_regenerable_dirt_or_reject(
            workspace_path, branch=branch, short_id=short_id
        )
        if reject is not None:
            return await self._aggregate_merge_blockers(
                workspace_path, short_id, branch, target_branch, reject,
                skip_codes={"main_dirty"},
            )

        # Capture files covered by this branch before merge mutates history
        ok_f, files_out = await _git(
            ["diff", "--name-only", f"{target_branch}...{branch}"],
            workspace_path,
        )
        branch_files = [
            f.strip() for f in (files_out or "").split("\n") if f.strip()
        ] if ok_f else []

        ok, merge_out = await _git(["merge", branch, "--no-edit", "--no-ff"], workspace_path)
        if not ok:
            fail = await _merge_failure_result(
                workspace_path=workspace_path,
                branch=branch,
                target_branch=target_branch,
                merge_out=merge_out or "",
                branch_files=branch_files,
                short_id=short_id,
                auto_quarantine=True,
            )
            if fail is None:
                # Quarantined untracked — retry once
                ok, merge_out = await _git(
                    ["merge", branch, "--no-edit", "--no-ff"], workspace_path
                )
                if not ok:
                    fail = await _merge_failure_result(
                        workspace_path=workspace_path,
                        branch=branch,
                        target_branch=target_branch,
                        merge_out=merge_out or "",
                        branch_files=branch_files,
                        short_id=short_id,
                        auto_quarantine=False,
                    )
                    assert fail is not None
                    # 隔离后重试失败：隔离事件也必须透出（审计 P3-5）
                    return await _attach_quarantine_events(
                        workspace_path, _q_before, fail
                    )
            else:
                return await _attach_quarantine_events(
                    workspace_path, _q_before, fail
                )

        ok, head = await _git(["rev-parse", "--short", "HEAD"], workspace_path)

        # Marker gate BEFORE cleanup — abort must keep the source branch
        # (audit T1#1: delete-then-scan left delivery only in reflog).
        marker_reject = await _reject_if_markers_landed(
            workspace_path,
            short_id=short_id,
            branch=branch,
            target_branch=target_branch,
            branch_files=branch_files,
        )
        if marker_reject is not None:
            return marker_reject

        # P0-2（TEST_DSH_93，2026-11-03 生命周期改造）：合并只释放**任务
        # 分支**，保留工作树 —— 树的路径是 agent 级
        # （worktrees/<short_id>），下个任务还要用；按任务删树会造成
        # 「重建 ↔ close-GC/heal」拔河（14 次 rebuild / 8 棵树变 husk）。
        # 分支释放顺序（先 detach 再 -d）见 release_task_branch。
        cleanup_note = ""
        try:
            release = await self.release_task_branch(
                workspace_path, short_id, branch=branch
            )
            preserved = (release or {}).get("preserved_branch")
            if preserved:
                log.warning(
                    "git_worktree.merge_cleanup_preserved_branch",
                    short_id=short_id,
                    branch=preserved.get("branch"),
                    reason=preserved.get("reason"),
                )
                cleanup_note = _release_note(preserved)
            else:
                cleanup_note = (
                    " NOTE: task branch released — worktree retained for "
                    "the agent's next task."
                )
        except Exception as cleanup_err:
            log.warning(
                "git_worktree.merge_cleanup_failed",
                short_id=short_id,
                branch=branch,
                error=str(cleanup_err),
            )
            cleanup_note = (
                f" WARNING: merge succeeded but worktree cleanup failed "
                f"({cleanup_err}); reconcile will retry later."
            )

        already = "already up to date" in (merge_out or "").lower()
        log.info("git_worktree.merge", short_id=short_id,
                 target=target_branch, hash=head if ok else "",
                 already_up_to_date=already)
        await _publish_merge_landed(
            workspace_path, short_id,
            branch=branch, target=target_branch, hash_=head if ok else "",
        )
        result = {
            "success": True,
            "merged": True,
            "hash": head if ok else "",
            "branch": branch,
            "files": branch_files,
            "short_id": short_id,
            # outcome token（TEST_DSH_62 P5/L8）：真合并必须可 grep 区分于
            # already_merged / nothing_to_merge，供 run_steps.result_excerpt。
            "message": (
                f"outcome=merged: Branch {branch} merged into {target_branch}"
                + (f" (merge commit {head})" if ok and head else "")
                + "."
            ),
        }
        if already:
            result["already_up_to_date"] = True
            result["message"] = (
                f"outcome=merged: Branch {branch} already on {target_branch} "
                f"(no new commits) — treated as merged. "
                "The merge is COMPLETE — do not call git_worktree_merge "
                "again; the task auto-closes after the grace period."
            )
        if cleanup_note:
            result["cleanup_warning"] = cleanup_note.strip()
            base = result.get("message") or "Worktree merged"
            result["message"] = f"{base}{cleanup_note}"
        # TEST_DSH_32 P8：隔离不静默——本次 merge 搬移的 MAIN 未提交文件
        # 必须随结果透出（工具层据此发通知），杜绝「悄悄搬进隔离区」。
        return await _attach_quarantine_events(workspace_path, _q_before, result)
    async def merge_by_branch(self, workspace_path: str, branch: str,
                              target_branch: str = "main") -> dict:
        """Merge a specific branch by full name (Bug G fix + Bug L enhancement).

        Enhanced merge flow:
        1. Rebase worktree branch onto latest target_branch (reduces conflicts)
        2. Attempt git merge
        3. On conflict: try semantic merge for package.json, report conflict files
        4. Post-merge verification: check key files exist
        5. Release the task branch on success — the worktree is kept
           (agent-scoped resource; next task re-tasks in place)

        Returns ``{success, merged, hash, message?, conflicts?}`` or
        ``{success: False, message, conflicts?}``.
        """
        import json as _json
        from pathlib import Path as _Path

        # TEST_DSH_32 P8：跟踪本次 merge 新建的隔离目录（静默搬移 → 必发通知）
        _q_before = _quarantine_stamps(workspace_path)

        # D3 precondition validation: reject husk/corrupted worktrees early
        parts = branch.split("/", 2)
        short_id = parts[1] if len(parts) >= 2 else ""
        if short_id:
            precond = await self._validate_merge_preconditions(
                workspace_path, short_id, branch, target_branch
            )
            if precond is not None:
                return await self._aggregate_merge_blockers(
                    workspace_path, short_id, branch, target_branch, precond,
                    skip_codes={
                        "worktree_husk", "worktree_unregistered",
                        "worktree_detached", "anchor_refused",
                    },
                )

        # F13b（平台修复计划 2026-08-30）：merge 幂等重入 —— 「已合入并清理
        # 的分支再次 merge」必须是成功态，不再走错误的冲突通道。判据：
        # main 的提交历史已经包含该分支（git merge-base --is-ancestor）——
        # 分支可能已被上个 merge 删除/清理（r4：两个 Agent 各踩一次
        # "No worktree branch found → not a merge conflict" 澄清文案）。
        # 注意：precondition 的 "ahead==0" 已经覆盖「分支还在但无新提交」；
        # 本判据覆盖「分支已删但合并已发生」的尾声。
        _branch_ref_exists, _ref_out = await _git(
            ["rev-parse", "--verify", f"refs/heads/{branch}"],
            workspace_path,
        )
        # ref 已删除时 `--is-ancestor` 直接 128；改为按合并历史判定「同名分支
        # 曾经存在且已合入」—— 用 --merged 不可能（ref 没了），退而看 merge
        # 提交消息（git 对合入的 `branch -d` 分支会在 main 留下 merge commit，
        # 消息形如 "Merge branch '<branch>'"）。
        if _branch_ref_exists:
            ok_anc, _anc_out = await _git(
                ["merge-base", "--is-ancestor", branch, target_branch],
                workspace_path,
            )
        else:
            # N1（2026-09-24 审计，P1）：`git log --grep` 在**无任何匹配**时同样
            # 返回 rc=0 且输出为空，而 `_git` 以 returncode==0 判成功 ⇒
            # **绝不能单独用 rc 判「已合并」**。此前这里 `if not ok_anc:` 只在
            # rc≠0 时才兜底，于是任意不存在的 `hw/...`（`hw/A462` /
            # `hw/Z999/anything` / 退化形态 `hw/`、`hw//`）都假成功
            # `already_merged`，并**继续走义务结算**（审计实测 settle_awaits=1
            # —— 一次假成功还替调用者清掉了 merge 义务）。这些输入经工具层
            # `hw/` 前缀**透传**直达本函数，绕开了工具层已修的
            # `_resolve_short_id_merge`，所以根因必须在这里一并封掉。
            #
            # 判据 = 输出里确实解析出**一条 merge commit 行**（`<sha> <subject>`），
            # 与工具层 `_resolve_short_id_merge`（F1）同一纪律、同一正则。
            # `--fixed-strings`：分支名含正则元字符（. [ ] + 等）时只作字面
            # 匹配 —— 既不误命中别的分支的 merge 消息（false-positive 会跳过
            # 真实 merge、丢工作），也不会因 `[` 不配对让 grep 报错。
            ok_log, log_out = await _git(
                ["log", "-1", "--oneline", "--merges", "--fixed-strings",
                 f"--grep=Merge branch '{branch}'"],
                workspace_path,
            )
            ok_anc = bool(
                ok_log and re.match(r"^[0-9a-f]{7,}\s", (log_out or "").strip())
            )
            if not ok_anc:
                # 兜底仅覆盖 legacy slug / 同名 tag 等「ref 查不到但确实是祖先」
                # 的边角：`--is-ancestor` 的 rc **本身就是答案**（0=祖先），
                # 分支不存在时返回 128 ⇒ 不会创造假成功。
                ok_anc, _anc_out = await _git(
                    ["merge-base", "--is-ancestor", branch, target_branch],
                    workspace_path,
                )
        if ok_anc:
            log.info(
                "git_worktree.merge_idempotent_already_merged",
                branch=branch, target=target_branch,
            )
            await _publish_merge_landed(
                workspace_path, short_id, branch=branch, target=target_branch,
                hash_=await _target_tip_short(workspace_path, target_branch),
            )
            return {
                "success": True,
                "merged": True,
                "already_merged": True,
                "hash": await _target_tip_short(workspace_path, target_branch),
                "branch": branch,
                "short_id": short_id,
                "already_up_to_date": True,
                # outcome token + 与工具层短路（misc_tools 分支零匹配的
                # already-merged 回执）同一句文案：两处「已合并」变体收敛，
                # 仅靠 token/文本一致即可对账。
                "message": (
                    f"outcome=already_merged: Branch {branch} was already "
                    f"merged into {target_branch} by a prior merge — "
                    "idempotent success. Nothing to do; the worktree branch "
                    "was cleaned up. Do not call git_worktree_merge again "
                    "for this branch."
                ),
            }

        # Step 0: Fetch latest target_branch
        ok, _ = await _git(["checkout", target_branch], workspace_path)
        if not ok:
            return {"success": False,
                    "message": f"Failed to checkout {target_branch}"}

        # Dirty main → split by regenerability (TEST6 P1-C; was a hard
        # reject here until the audit found merge_by_branch uncovered —
        # 4 of 5 git_worktree_merge tool paths resolve through here).
        reject = await restore_regenerable_dirt_or_reject(
            workspace_path, branch=branch, short_id=short_id
        )
        if reject is not None:
            if short_id:
                return await self._aggregate_merge_blockers(
                    workspace_path, short_id, branch, target_branch, reject,
                    skip_codes={"main_dirty"},
                )
            return reject

        # Step 1: Rebase worktree branch onto target_branch to minimize conflicts
        wt_path = ""
        if short_id:
            wt_path = await self._resolve_effective_worktree_path(
                workspace_path, short_id
            )

        if wt_path and _Path(wt_path).is_dir():
            # Checkpoint worktree state before rebase — skip vacuum empty commits
            # (TEST6 evening P3-7: empty pre-merge-checkpoint polluted main tip).
            await _git(["add", "-A"], wt_path, project_root=workspace_path)
            ok_diff, diff_out = await _git(
                ["diff", "--cached", "--quiet"], wt_path,
                project_root=workspace_path
            )
            # diff --quiet: exit 0 = no staged changes; exit 1 = dirty
            has_staged = not ok_diff
            if has_staged:
                await _git(
                    [*await agent_identity_args(short_id),
                     "commit", "-m", "pre-merge-checkpoint"],
                    wt_path,
                    project_root=workspace_path,
                )
            else:
                log.info(
                    "git_worktree.pre_merge_checkpoint_skipped_empty",
                    branch=branch,
                )
            # Rebase onto target_branch
            ok_reb, reb_out = await _git(
                ["rebase", target_branch], wt_path, project_root=workspace_path)
            if not ok_reb:
                # Rebase conflict — abort rebase, continue with 3-way merge
                await _git(["rebase", "--abort"], wt_path, project_root=workspace_path)
                log.warning("git_worktree.rebase_failed",
                            branch=branch, output=reb_out[:200])

        # Capture files covered by this branch before merge
        ok_f, files_out = await _git(
            ["diff", "--name-only", f"{target_branch}...{branch}"],
            workspace_path,
        )
        branch_files = [
            f.strip() for f in (files_out or "").split("\n") if f.strip()
        ] if ok_f else []

        # Step 2: Merge with target_branch
        ok, merge_out = await _git(["merge", branch, "--no-edit", "--no-ff"], workspace_path)

        if not ok:
            # Step 3a: Untracked on MAIN — quarantine + retry (NOT executor rework)
            untracked = parse_untracked_overwrite(merge_out or "")
            if untracked:
                await _git(["merge", "--abort"], workspace_path)
                moved = await quarantine_untracked_on_target(
                    workspace_path, untracked
                )
                if moved:
                    ok, merge_out = await _git(
                        ["merge", branch, "--no-edit", "--no-ff"], workspace_path
                    )
                if not ok:
                    still = parse_untracked_overwrite(merge_out or "")
                    if still or not moved:
                        # Still untracked (or quarantine moved nothing) —
                        # do NOT fall through as content-conflict / fake rework.
                        await _git(["merge", "--abort"], workspace_path)
                        from hiveweave.services.worktree_review import (
                            format_untracked_on_target_message,
                        )

                        return await _attach_quarantine_events(
                            workspace_path,
                            _q_before,
                            {
                                "success": False,
                                "reason": "untracked_on_target",
                                "message": format_untracked_on_target_message(
                                    branch=branch,
                                    target=target_branch,
                                    untracked=still or untracked,
                                ),
                                "untracked": still or untracked,
                                "conflicts": [],
                                "branch": branch,
                                "files": branch_files,
                                "short_id": short_id,
                            },
                        )
                    # Quarantine worked but retry failed for another reason
                    # (e.g. real content conflict) — fall through to 3b.

            if not ok:
                # Step 3b: Content conflict — try semantic merge for package.json
                ok_diff, diff_out = await _git(
                    ["diff", "--name-only", "--diff-filter=U"], workspace_path
                )
                conflict_files = [
                    f.strip()
                    for f in (diff_out or "").split("\n")
                    if f.strip()
                ]

                resolved = []
                pkg_path = _Path(workspace_path) / "package.json"
                if "package.json" in conflict_files and pkg_path.exists():
                    try:
                        ok_ours, ours_raw = await _git(
                            ["show", f"{target_branch}:package.json"],
                            workspace_path,
                        )
                        ok_theirs, theirs_raw = await _git(
                            ["show", f"{branch}:package.json"], workspace_path
                        )
                        if ok_ours and ok_theirs:
                            ours = _json.loads(ours_raw)
                            theirs = _json.loads(theirs_raw)
                            for dep_key in (
                                "dependencies",
                                "devDependencies",
                                "peerDependencies",
                                "scripts",
                            ):
                                if dep_key in ours or dep_key in theirs:
                                    merged_deps = ours.get(dep_key, {})
                                    merged_deps.update(theirs.get(dep_key, {}))
                                    ours[dep_key] = merged_deps
                            pkg_path.write_text(
                                _json.dumps(
                                    ours, indent=2, ensure_ascii=False
                                )
                                + "\n",
                                encoding="utf-8",
                            )
                            await _git(["add", "package.json"], workspace_path)
                            resolved.append("package.json")
                    except Exception as e:
                        log.warning(
                            "git_worktree.package_merge_failed",
                            branch=branch,
                            error=str(e),
                        )

                if resolved:
                    ok_commit, _ = await _git(
                        ["commit", "--no-edit"], workspace_path
                    )
                    if ok_commit:
                        ok = True
                        log.info(
                            "git_worktree.semantic_merge_resolved",
                            branch=branch,
                            resolved_files=resolved,
                        )

                if not ok:
                    fail2 = await _merge_failure_result(
                        workspace_path=workspace_path,
                        branch=branch,
                        target_branch=target_branch,
                        merge_out=merge_out or "",
                        branch_files=branch_files,
                        short_id=short_id,
                        auto_quarantine=False,
                    )
                    assert fail2 is not None
                    if conflict_files and fail2.get("reason") != "untracked_on_target":
                        from hiveweave.services.worktree_review import (
                            format_merge_conflict_message,
                        )

                        fail2 = {
                            **fail2,
                            "reason": "merge_conflict",
                            "error_code": "merge_conflict",
                            "conflicts": conflict_files,
                            "message": format_merge_conflict_message(
                                branch=branch,
                                target=target_branch,
                                conflicts=conflict_files,
                            ),
                        }
                    # 失败路径同样透出隔离事件（审计 P3-5）
                    return await _attach_quarantine_events(
                        workspace_path, _q_before, fail2
                    )

        # Step 4: Post-merge verification
        verification_errors = []
        pkg_path = _Path(workspace_path) / "package.json"
        if pkg_path.exists():
            try:
                pkg = _json.loads(pkg_path.read_text(encoding="utf-8"))
                if not pkg.get("scripts"):
                    verification_errors.append("package.json missing scripts")
                if not pkg.get("dependencies") and not pkg.get("devDependencies"):
                    verification_errors.append("package.json missing dependencies")
            except Exception:
                verification_errors.append("package.json is invalid JSON")

        if verification_errors:
            log.warning("git_worktree.merge_verification_failed",
                        branch=branch, errors=verification_errors)
            # Don't rollback — warn but allow (agent can fix)

        ok_head, head = await _git(
            ["rev-parse", "--short", "HEAD"], workspace_path
        )

        # Marker gate BEFORE cleanup (same as merge — audit T1#1)
        marker_reject = await _reject_if_markers_landed(
            workspace_path,
            short_id=short_id or "",
            branch=branch,
            target_branch=target_branch,
            branch_files=branch_files,
        )
        if marker_reject is not None:
            return marker_reject

        # Step 5: 只释放任务分支，保留工作树（P0-2 生命周期改造，同 merge）
        # 显式传已合并的分支全名 — release 走 branch -d 安全链。
        cleanup_note = ""
        if short_id:
            try:
                release = await self.release_task_branch(
                    workspace_path, short_id, branch=branch
                )
                preserved = (release or {}).get("preserved_branch")
                if preserved:
                    log.warning(
                        "git_worktree.merge_by_branch_cleanup_preserved",
                        short_id=short_id,
                        branch=preserved.get("branch"),
                        reason=preserved.get("reason"),
                    )
                    cleanup_note = _release_note(preserved)
                else:
                    cleanup_note = (
                        " NOTE: task branch released — worktree retained "
                        "for the agent's next task."
                    )
            except Exception as cleanup_err:
                log.warning(
                    "git_worktree.merge_by_branch_cleanup_failed",
                    short_id=short_id,
                    branch=branch,
                    error=str(cleanup_err),
                )
                cleanup_note = (
                    f" WARNING: merge succeeded but worktree cleanup failed "
                    f"({cleanup_err}); reconcile will retry later."
                )

        already = "already up to date" in (merge_out or "").lower()
        log.info("git_worktree.merge_by_branch", branch=branch,
                 target=target_branch, hash=head if ok_head else "",
                 warnings=verification_errors, already_up_to_date=already)
        await _publish_merge_landed(
            workspace_path, short_id, branch=branch, target=target_branch,
            hash_=head if ok_head else "",
        )
        result = {
            "success": True,
            "merged": True,
            "hash": head if ok_head else "",
            "branch": branch,
            "files": branch_files,
            "short_id": short_id,
            # outcome token（TEST_DSH_62 P5/L8）：真合并必须可 grep 区分于
            # already_merged / nothing_to_merge，供 run_steps.result_excerpt。
            "message": (
                f"outcome=merged: Branch {branch} merged into {target_branch}"
                + (f" (merge commit {head})" if ok_head and head else "")
                + "."
            ),
        }
        if already:
            result["already_up_to_date"] = True
            result["message"] = (
                f"outcome=merged: Branch {branch} already on {target_branch} "
                f"(no new commits) — treated as merged. "
                "The merge is COMPLETE — do not call git_worktree_merge "
                "again; the task auto-closes after the grace period."
            )
        if cleanup_note:
            result["cleanup_warning"] = cleanup_note.strip()
            base = result.get("message") or "Worktree merged"
            result["message"] = f"{base}{cleanup_note}"
        if verification_errors:
            result["verification_warnings"] = verification_errors
        # TEST_DSH_32 P8：隔离不静默（merge_by_branch 同样透出）
        return await _attach_quarantine_events(workspace_path, _q_before, result)


# ── merge → 任务结转：同分支 running 任务自动置 submitted ─────
# 里程碑主任务死锁（owner 自营任务 merge 完成但永不 submit）根因：
# merge 成功路径只处理 approved/verifying（VERIFY spawn），running 任务
# 无结转钩子。分支↔任务可精确反查（稳定命名 hw/<sid>/t-<taskid8>），
# 且 running → submitted 是唯一合法转换（tasks/constants.py），天然保守。

_TASK_BRANCH_RE = re.compile(r"^hw/([^/]+)/t-([0-9a-fA-F]{8})$")


async def auto_submit_running_task_after_merge(
    project_id: str,
    workspace_path: str,
    *,
    branch: str,
    short_id: str | None = None,
    merged_by: str,
    merge_commit: str | None = None,
    already_on_main: bool = False,
) -> tuple[int, list[str]]:
    """merge 成功（或分支已合入 main）后，同分支的 running 任务自动 submit。

    - 仅处理稳定命名分支 ``hw/<sid>/t-<taskid8>``（legacy slug 分支无法
      可靠反查任务，跳过）。
    - 候选任务：id 前 8 位 == 分支前缀 + status == "running" + assignee ==
      分支 owner。非 running 不动（created/claimed 无合法 → submitted 转换）。
    - ``already_on_main=False`` 时先跑 ``git branch --merged`` 确认分支已
      合入 main，避免未合入误提交。
    - submit 走 TaskService.submit_task（自带 reviewer pinning + review
      obligation 激活），任何失败只记日志，绝不回滚/中断 merge。

    Returns ``(submitted 数, 任务标题列表)``。
    """
    m = _TASK_BRANCH_RE.match(branch or "")
    if not m:
        return 0, []
    branch_sid = m.group(1)
    prefix8 = m.group(2).lower()
    if short_id and short_id.upper() != branch_sid.upper():
        log.info(
            "git_worktree.auto_submit_branch_sid_wins",
            branch=branch, short_id=short_id, branch_sid=branch_sid,
        )

    if not already_on_main:
        base = await _resolve_base_branch(workspace_path) or "main"
        ok, out = await _git(
            ["branch", "--merged", base, "--list", branch], workspace_path
        )
        merged = ok and any(
            line.strip() == branch
            for line in (out or "").splitlines()
            if line.strip()
        )
        if not merged:
            return 0, []

    try:
        from hiveweave.services.org import OrgService

        agents = await OrgService().list_agents(project_id)
        owner_id = next(
            (
                a.get("id")
                for a in agents
                if (a.get("short_id") or "").upper() == branch_sid.upper()
            ),
            None,
        )
    except Exception as e:
        log.warning("git_worktree.auto_submit_owner_resolve_failed",
                    branch=branch, error=str(e))
        return 0, []
    if not owner_id:
        log.info("git_worktree.auto_submit_owner_missing",
                 branch=branch, short_id=branch_sid)
        return 0, []

    try:
        from hiveweave.services.task import TaskService

        ts = TaskService()
        tasks = await ts.list_tasks(project_id)
    except Exception as e:
        log.warning("git_worktree.auto_submit_task_query_failed",
                    branch=branch, error=str(e))
        return 0, []

    candidates = [
        t
        for t in tasks
        if str(t.get("id") or "").lower().startswith(prefix8)
        and t.get("status") == "running"
        and str(t.get("assignee_id") or "") == str(owner_id)
    ]
    if not candidates:
        return 0, []

    # E8: merge 后整体性检查槽——软件实例静态扫描，merge 成功路径统一入口
    # （semantic：合成的整体不允许从未被整体性地看过一眼就放行）。FAIL 时
    # auto-submit evidence 前置 verdict=FAIL + blocking_issues，由 E2 强制
    # 路由转到 rework；扫描本身只进回执，绝不中断/回滚 merge。
    integrity = None
    try:
        from hiveweave.services.git_worktree.integrity import (
            run_integrity_checks,
        )

        integrity = await run_integrity_checks(workspace_path, branch)
    except Exception as e:
        log.debug(
            "git_worktree.integrity_scan_failed", branch=branch, error=str(e)
        )

    now_ms = int(time.time() * 1000)
    submitted: list[str] = []
    submitted_ids: list[str] = []
    for t in candidates:
        tid = t.get("id")
        if not tid:
            continue
        evidence = {
            "merged_by": merged_by,
            "merge_commit": merge_commit,
            "merged_at": now_ms,
            "auto_submitted_by_merge": True,
        }
        if integrity is not None:
            if integrity.skipped:
                # 未扫描：不写 verdict/integrity 字段（VERIFY 候选会被 E1
                # 硬拒——fail-safe，宁可拒勿假 PASS；非 VERIFY 正常提交）。
                pass
            elif not integrity.passed:
                # E8 整体性 FAIL → FAIL verdict + blocking_issues，E2 强制
                # rework（对非 VERIFY 实现任务同样生效——integrity_check=fail）。
                evidence["verdict"] = "FAIL"
                evidence["blocking_issues"] = list(integrity.issues)
                evidence["integrity_check"] = "fail"
            else:
                # 通过：VERIFY 候选需带 verdict（E1 schema），非 VERIFY
                # 只记回执不写终验语义字段（审计修正：避免污染证据链）。
                evidence["integrity_check"] = "pass"
                if bool(ts._is_verify_task(t)):
                    evidence["verdict"] = "PASS"
        try:
            await ts.submit_task(project_id, tid, evidence)
        except Exception as e:
            log.warning(
                "git_worktree.auto_submit_task_failed",
                task_id=tid, branch=branch, error=str(e),
            )
            continue
        submitted.append(str(t.get("title") or tid))
        submitted_ids.append(str(tid)[:8])
    if submitted:
        log.info(
            "git_worktree.auto_submitted_running_tasks",
            project_id=project_id, branch=branch, count=len(submitted),
            task_ids=submitted_ids,
        )
    return len(submitted), submitted
