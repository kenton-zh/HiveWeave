"""GitWorktreeService lifecycle mixin (rollback / delete / list / info)."""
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
    QUARANTINE_DIR,
    WORKTREE_DIR,
    _RELOCATION_SUFFIXES,
    _WT_LIST_RE,
    _create_locks,
    _create_locks_guard,
)
from .conflict_markers import _reject_if_markers_landed, scan_conflict_markers
from .git_anchor import clear_gitdir_identity_if_gone, is_anchor_refusal
from hiveweave.services.acl_sandbox.service import unlock_git_lockdown


def _unlock_git_lockdown(project_root: str) -> None:
    """清理前解锁（best-effort）：`git worktree remove` 会删到被 R1 锁死的
    `<gitdir>/config.worktree` ⇒ 不解锁就 PermissionError。

    ⚠ 这里是**有意吞异常**，但**不静默**：解锁失败不该挡住清理（清理是
    清场路径，失败原因会由随后的 `worktree remove` 真实结果暴露出来，
    那才是判据）。故只记 debug 留痕，不 re-raise —— 本项目把"静默失效"
    当一等缺陷，`pass` 会让这一处无从排查（裸 except 棘轮实测抓到过一次）。
    """
    try:
        unlock_git_lockdown(project_root)
    except Exception as exc:  # noqa: BLE001 — 见 docstring：不挡住清理，但要留痕
        log.debug(
            "git_lockdown_unlock_failed", root=project_root, error=str(exc)
        )


from .git_cmd import _current_branch, _git, _resolve_base_branch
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


def _surface_husk_left(
    cleanup: Any, *, short_id: str, branch: str, event: str
) -> None:
    """0-2：把 ``delete()`` 的 ``removed=False`` 透出成**独立可 grep 的事件**。

    判据是**状态**不是文案：``removed`` 由本模块 ``delete()`` 在 remove/prune
    之后用 ``Path(path).exists()`` **无条件**实测得出（见该处的 ①' 后置条件）。
    ⇒ 事件名带**触发场景**（merge / close-gc / dismiss）+ 短号 + 路径 —— 这正是
    #21 现场缺的那一环：husk 的线索在深处，却与触发它的那次操作无从关联。

    **只透出，不改判定**（第 0 步口径）：不抛错、不改 ``success``、不改正常路径的
    agent 可见回执。⇒ 本函数**不返回任何值**：返回值没人消费就是本仓最忌的
    「写了事实位却没消费者」（#15 残余 E23 的同族）。

    ⚠ **保守方向选在"可疑"侧**（独立审计 Q5）：只有 ``removed is True`` 才静默。
    代价极不对称 —— 误报 = 一行日志，漏报 = 下一次主干被清空（已实测 3 次）。
    payload 带原始 ``removed`` 值（``False`` / ``None``），让「确认残留」与
    「判据缺失」在 grep 时仍可区分。
    """
    try:
        raw_removed = cleanup.get("removed") if isinstance(cleanup, dict) else None
        if raw_removed is True:
            return
        husk_path = (
            str(cleanup.get("path") or "") if isinstance(cleanup, dict) else ""
        )
        log.error(
            event,
            short_id=short_id,
            branch=branch,
            path=husk_path or "<unknown>",
            removed=raw_removed,
            hint="Worktree directory survived removal (locked husk). A later "
            "checkpoint run inside it would record the whole tree as deleted — "
            "reconcile retries, or move the holder aside.",
        )
    except Exception as exc:  # noqa: BLE001 — 纯观测件不得影响调用方判定
        # 审计 Q1：调用点大多包在 try 里，一旦本函数自己抛错，外层 `except`
        # 会把回执改写成 cleanup_failed（丢掉 preserved_branch 警告）⇒ 违反
        # "不改判定"。故自带兜底，绝不让异常穿出去。
        # ⚠ 键名**不能**叫 `event`：那是 structlog 的保留参数（第一个位置参数），
        # 写 `log.warning("x", event=...)` 会 `TypeError: got multiple values for
        # argument 'event'` —— 兜底自己抛错比不兜底更糟，本仓实测过一次。
        log.warning(
            "git_worktree.husk_surface_failed",
            surface_event=event,
            error=str(exc),
        )


# info() porcelain hint: first N paths, never dump the full status blob.
_INFO_UNCOMMITTED_FILES_LIMIT = 12


def _porcelain_uncommitted_paths(
    st: str, *, limit: int = _INFO_UNCOMMITTED_FILES_LIMIT
) -> list[str]:
    """Parse ``git status --porcelain`` into a short path list.

    ``_git`` strips the whole stdout, so the first record may have lost a
    leading XY blank (``" M x"`` → ``"M x"``). Restore it the same way
    ``_split_status_z`` does. Rename/copy lines report the destination.
    """
    if not (st or "").strip():
        return []
    paths: list[str] = []
    for idx, line in enumerate((st or "").splitlines()):
        if not line.strip():
            continue
        rec = line
        if (
            idx == 0
            and len(rec) >= 3
            and rec[0] not in (" ", "?", "!")
            and rec[1] == " "
            and rec[2] != " "
        ):
            rec = " " + rec
        if len(rec) < 4:
            continue
        path = rec[3:]
        if " -> " in path:
            path = path.split(" -> ", 1)[-1]
        if len(path) >= 2 and path[0] == '"' and path[-1] == '"':
            path = path[1:-1]
        path = path.replace("\\", "/")
        if path and path not in paths:
            paths.append(path)
        if len(paths) >= limit:
            break
    return paths


class LifecycleMixin:
    """rollback / quarantine / delete / list / info."""

    if TYPE_CHECKING:
        # Provided by the CreateMixin / MergeMixin composed into
        # GitWorktreeService. Declared here so mypy can resolve the
        # cross-mixin references.
        _resolve_effective_worktree_path: Any
        checkpoint: Any

    async def rollback(self, workspace_path: str, short_id: str,
                       commit_hash: str | None = None) -> dict:
        """Reset worktree to a previous checkpoint (or latest checkpoint).

        契约 09 安全加固: rollback 前先 checkpoint 存档当前状态 (源码未做).

        Returns ``{success, hash, message}`` or ``{success: False, message}``.
        """
        path = await self._resolve_effective_worktree_path(
            workspace_path, short_id
        )
        if not Path(path).is_dir():
            return {"success": False,
                    "message": f"Worktree for {short_id} does not exist."}

        # Safety: snapshot current state before discarding (契约 09 安全加固)
        #
        # ⚠ **必须看回执**（1-2 审计 2026-09-16，实测）：原来这里丢弃返回值，
        # 于是在 **husk**（目录还在、注册没了）上会继续往下走 ——
        # `git log --grep=checkpoint:` 取到的是**主干上的** checkpoint 提交、
        # 再 `git reset --hard` 到它（cwd=husk，锚把工作树钉成项目根）
        # ⇒ **主干 tip 与主干工作区被改写**（审计实测：main tip 969f80ac→65384be7、
        # 工作区文件被删）。这是与 checkpoint 同形、同族的落点，只差一行短路。
        cp = await self.checkpoint(workspace_path, short_id, "pre-rollback-snapshot")
        if not cp.get("success"):
            return {
                "success": False,
                "message": (
                    "Rollback refused: the pre-rollback snapshot failed, and "
                    "continuing would reset the wrong tree "
                    f"({cp.get('message') or 'checkpoint failed'})"
                ),
            }

        target = commit_hash
        if not target:
            ok, h = await _git(
                ["log", "--format=%H", f"--grep={CHECKPOINT_PREFIX}", "-1"],
                path,
            )
            target = h if (ok and h) else None

        if not target:
            return {"success": False,
                    "message": f"No checkpoints found for {short_id}."}

        ok, _ = await _git(["reset", "--hard", target], path,
                            project_root=workspace_path)
        if not ok:
            return {"success": False,
                    "message": f"Rollback failed for {short_id}"}

        ok, head = await _git(["rev-parse", "--short", "HEAD"], path,
                               project_root=workspace_path)
        ok2, msg = await _git(["log", "-1", "--format=%s"], path,
                           project_root=workspace_path)
        log.info("git_worktree.rollback", short_id=short_id,
                 hash=head if ok else "", target=target)
        return {"success": True,
                "hash": head if ok else "",
                "message": msg if ok2 else ""}

    # ── 5. DELETE (remove) ──────────────────────────────────

    async def quarantine_for_review(
        self, workspace_path: str, short_id: str
    ) -> dict:
        """Move a worktree aside instead of deleting it (BUG-2).

        Used when dismiss happens while submitted/reviewing tasks still need
        evidence from this tree. Git registration is pruned; the directory is
        relocated under ``.hiveweave/worktrees/_quarantine/<sid>-<ts>/``.
        Branch is preserved (not deleted).
        """
        path = await self._resolve_effective_worktree_path(
            workspace_path, short_id
        )
        fwd_path = path.replace("\\", "/")
        branch = None
        if _has_git(path):
            branch = await _current_branch(path)
        if not branch:
            branch = compute_branch_name(short_id)

        # Detach from git's worktree list without deleting the branch
        _unlock_git_lockdown(workspace_path)
        ok, _ = await _git(["worktree", "remove", fwd_path], workspace_path)
        if not ok:
            ok, _ = await _git(
                ["worktree", "remove", fwd_path, "--force"], workspace_path
            )
        if not ok and Path(path).exists():
            # Still on disk — just prune registration; we'll move the dir
            await _git(["worktree", "prune"], workspace_path)
        # 批26-B（remove→clear 单点）：remove/prune 后 gitdir 确已消失 ⇒ 清旧
        # 指纹，同路径重建不再被旧 `.id` 卡死（A673 的洞的另一面）。gitdir 仍在
        # （husk）时不清 —— 防 TOFU 窗口，见 `git_anchor.clear_gitdir_identity_if_gone`。
        clear_gitdir_identity_if_gone(workspace_path, path)

        q_root = Path(workspace_path) / QUARANTINE_DIR
        q_root.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y%m%d-%H%M%S")
        dest = q_root / f"{short_id}-{stamp}"
        if Path(path).exists():
            try:
                shutil.move(str(path), str(dest))
            except OSError as e:
                log.warning(
                    "git_worktree.quarantine_move_failed",
                    short_id=short_id,
                    path=path,
                    dest=str(dest),
                    error=str(e),
                )
                # Fall back to leaving the tree in place (still reviewable)
                dest = Path(path)
        else:
            dest = Path(path)

        log.info(
            "git_worktree.quarantined_for_review",
            short_id=short_id,
            branch=branch,
            quarantine=str(dest),
        )
        return {
            "success": True,
            "quarantined": True,
            "path": str(dest),
            "branch": branch,
            "short_id": short_id,
        }

    async def delete(self, workspace_path: str, short_id: str,
                     task_name: str | None = None, *,
                     task_id: str | None = None,
                     branch: str | None = None,
                     discard: bool = False) -> dict:
        """Discard agent's worktree (rejected/obsolete work) — 删除安全链 (P0).

        Orca 式生命周期语义:
        ① ``git worktree remove`` — 先不带 --force, 失败再 --force,
           仍失败 rmtree 兜底 + prune;
        ② 分支默认 ``git branch -d`` — git 自己拒删未合并分支; 拒删时
           **不强删**, preserved_branch={branch, head, reason} 透出;
        ③ 仅显式 ``discard=True`` (确认丢弃被拒工作的场景) 才 CAS 强删:
           ``update-ref -d refs/heads/<b> <expectedHead>`` — 分支在
           rev-parse 之后移动则 CAS 失败, 放弃并透出。

        task_name: DEPRECATED — 仅为旧调用方保留, 只作 legacy slug 分支
        的兜底解析, 不参与新命名。

        Always returns ``{success: True, removed: bool, path, branch,
        preserved_branch}`` (best-effort). ⚠ ``success=True`` ≠ 目录已消失:
        ``removed=False`` 表示 rmtree 之后目录仍在（锁定 husk），调用方**必须**
        读它并透出 —— 否则「工作树已回收」就是假陈述（见 #21 成因链）。
        """
        path = await self._resolve_effective_worktree_path(
            workspace_path, short_id
        )
        fwd_path = path.replace("\\", "/")

        # 分支解析必须在 worktree 删除之前 — 检出分支信息随目录一起消失
        target = branch
        if not target and _has_git(path):
            target = await _current_branch(path)
        if not target and task_id:
            target = compute_branch_name(short_id, task_id)
        if not target and task_name:
            target = _branch_name(short_id, task_name)  # legacy slug 兼容
        if not target:
            target = compute_branch_name(short_id)  # 稳定 /work 名兜底

        # ⓪ Off-turn bash/subagent jobs writing this tree — join then cancel
        # so [BASH FAILED]/[SUBAGENT FAILED] still lands.
        try:
            from hiveweave.services.offturn import reap_offturn_for_worktree

            await reap_offturn_for_worktree(path)
        except Exception as off_err:
            log.warning(
                "git_worktree.delete_offturn_reap_failed",
                short_id=short_id,
                error=str(off_err),
            )

        # ⓪ P0-3: stop registered dev servers locking files in this worktree
        # (WinError 32 root cause — node holds node_modules open handles)
        try:
            from hiveweave.services.process_registry import (
                stop_processes_for_worktree,
            )

            kill_report = stop_processes_for_worktree(path)
            if kill_report.get("stopped"):
                log.info(
                    "git_worktree.delete_processes_stopped",
                    short_id=short_id,
                    stopped=kill_report["stopped"],
                )
            if kill_report.get("failed"):
                log.warning(
                    "git_worktree.delete_processes_stop_failed",
                    short_id=short_id,
                    failed=kill_report["failed"],
                )
        except Exception as proc_err:
            log.warning(
                "git_worktree.delete_process_cleanup_error",
                short_id=short_id,
                error=str(proc_err),
            )

        # ① worktree 移除链: remove → remove --force → rmtree + prune
        _unlock_git_lockdown(workspace_path)
        ok, _ = await _git(["worktree", "remove", fwd_path], workspace_path)
        if not ok:
            ok, _ = await _git(
                ["worktree", "remove", fwd_path, "--force"], workspace_path
            )
        if not ok:
            # Worktree may not be registered — delete directory manually.
            # P1-6：去掉 ignore_errors=True 的静默语义 —— 失败显式捕获留异常
            # 明细；删没删净由下方 ①' 后置条件实测（removed=False 透出），
            # 此处只补「为什么没删掉」的归因线索。锁死解锁已在上方 ① 前做。
            # 先 stat：remove 报失败但目录实际已消失时，不再记假警告。
            if Path(path).exists():
                try:
                    shutil.rmtree(path)
                except OSError as exc:
                    log.warning(
                        "git_worktree.delete_manual_rmtree_failed",
                        short_id=short_id,
                        path=path,
                        error=str(exc),
                    )
            await _git(["worktree", "prune"], workspace_path)

        # ①' **后置条件：目录到底还在不在**（0-2，独立审计 Q7③ 修正）。
        # 原实现只在「两级 remove 都失败」的分支里量一次 ⇒ 若 `git worktree
        # remove` 报成功（rc=0）却把目录留下（本仓已实证过 git 的删除失败只在
        # stderr、rc 仍为 0 的形态），`removed` 会是 True，**所有新老消费者
        # 都不会报** —— 观测面本身就是残缺的。改成无条件测量：`removed` 从此是
        # 「目录是否真的消失」这一事实位，而不是「走到了哪条分支」的副产品。
        # 本处**不改任何控制流**（原来失败的路径仍然走同一条链），只让事实位变真。
        removed = True
        if Path(path).exists():
            # 2026-08-11 A023 事故：Windows 文件锁下删除静默失败 → husk 永久残留。
            # 必须透出（removed=False），由调用方/reconcile 重试，而不是假装删除成功。
            log.error(
                "git_worktree.delete_dir_remove_failed",
                short_id=short_id,
                path=str(path),
                hint="Directory locked (Device busy). Reconcile will retry; "
                "kill the holding process or move it aside if persistent.",
            )
            removed = False

        # 批26-B（remove→clear 单点）：gitdir 确已消失 ⇒ 清旧指纹 —— 这是 A673
        # 的洞的另一面：remove 只删 `<proj>/.git/worktrees/<name>`，同路径重建
        # （新 inode）后旧 `.id` 仍在 ⇒ 平台对新树永久拒跑。gitdir 仍在（husk）
        # 时不清（防 TOFU 窗口），见 `git_anchor.clear_gitdir_identity_if_gone`。
        clear_gitdir_identity_if_gone(workspace_path, path)

        # ②/③ 分支处置 (分支不存在时 _dispose_branch 直接返回 None)
        preserved = await self._dispose_branch(workspace_path, target, discard)

        log.info("git_worktree.delete", short_id=short_id, branch=target,
                 preserved=preserved is not None, discard=discard)
        return {
            "success": True,
            # 0-2：removed=True 只代表「worktree 注册/分支已处置」，目录可能仍在
            # （Windows 文件锁下 rmtree 静默失败 ⇒ husk）。调用方要读它。
            "removed": removed,
            "path": str(path),
            "branch": target,
            "preserved_branch": preserved,
        }

    async def release_task_branch(
        self,
        workspace_path: str,
        short_id: str,
        branch: str | None = None,
        *,
        base_branch: str | None = None,
    ) -> dict:
        """合并后只释放**任务分支**，保留工作树（P0-2 生命周期改造）。

        为什么不再用 ``delete()``：树的路径是 agent 级
        （``worktrees/<short_id>``），分支才是任务级（``hw/<sid>/t-<id8>``）。
        merge 后删树 = 用任务级回收清 agent 级资源 —— 下个任务必然重建，
        重建又和 close-GC / heal 抢（TEST_DSH_93：8 棵树变 husk、14 次
        rebuild、每 6 分钟拔河）。树跟 Agent 走，合并只回收分支。

        顺序（不能颠）：树还检在该分支上时 ``git branch -d`` 必被 git 以
        "checked out" 拒绝，旧代码会把这种拒删**误报成 unmerged**
        （``_dispose_branch`` 的 reason 只有 unmerged）。所以先
        ``checkout --detach <base>`` 让出分支，再删。detach 失败（树脏 /
        锁）⇒ 不删分支，透出 ``detach_failed``，由 reconcile 下轮重试。

        Returns: ``{success, released, kept_worktree, detached, branch,
        preserved_branch, reason}``
        """
        path = await self._resolve_effective_worktree_path(
            workspace_path, short_id
        )
        target = branch
        kept = Path(path).exists()
        if not target and _has_git(path):
            target = await _current_branch(path)
        if not target:
            return {
                "success": True,
                "released": False,
                "kept_worktree": kept,
                "detached": False,
                "branch": None,
                "preserved_branch": None,
            }

        detached = False
        if _has_git(path):
            actual = await _current_branch(path)
            if actual == target:
                # P0-2 复审修正（在途任务不得被 detach）：merge 经常发生在
                # 任务仍 running 时（auto_submit_running_task_after_merge
                # 是常态）。此时 detach 会把 agent 后续提交变成**游离 HEAD
                # 上的孤儿**（无 ref 指向），下一次 merge 还会以
                # worktree_detached 直接拒（service_merge.py:538-554）。
                # 忙 ⇒ 分支留着不动，等下一次 re-task 把树切走后，该分支
                # 才变成「未被检出」，由 reconcile 的 merged-branch TTL 回收。
                try:
                    from .reconcile import _assignee_has_open_tasks

                    busy = await _assignee_has_open_tasks(
                        workspace_path, short_id
                    )
                except Exception as e:
                    log.debug(
                        "git_worktree.release_busy_probe_failed",
                        short_id=short_id, error=str(e),
                    )
                    busy = True  # 证明不了空闲 ⇒ 不动（宁留分支，不造孤儿）

                if busy:
                    log.info(
                        "git_worktree.release_skipped_assignee_busy",
                        short_id=short_id,
                        branch=target,
                    )
                    return {
                        "success": True,
                        "released": False,
                        "kept_worktree": kept,
                        "detached": False,
                        "branch": target,
                        "preserved_branch": {
                            "branch": target,
                            "reason": "assignee_busy",
                        },
                    }

                # P2-10（TEST_DSH_96 + s3-clone_25）：活跃 agent 的长生命周期工作分支
                # （hw/<sid> 或 hw/<sid>/work）不急删，避免下次提交落入 detached HEAD
                # 触发 branch_gone_unmerged_head。
                if target == f"hw/{short_id}" or target.endswith("/work"):
                    _active = False
                    try:
                        from .reconcile import _open_project_db_raw, _project_db_if_exists

                        _conn = await _project_db_if_exists(workspace_path)
                        _close_raw = False
                        if _conn is None:
                            _conn = await _open_project_db_raw(workspace_path)
                            _close_raw = _conn is not None
                        if _conn is not None:
                            try:
                                _cur = await _conn.execute(
                                    "SELECT 1 FROM agents WHERE short_id = ? "
                                    "AND LOWER(COALESCE(status, '')) = 'active' LIMIT 1",
                                    [short_id],
                                )
                                _active = (await _cur.fetchone()) is not None
                                await _cur.close()
                            finally:
                                if _close_raw:
                                    await _conn.close()
                    except Exception:
                        _active = False
                    if _active:
                        log.info(
                            "git_worktree.release_skipped_active_agent",
                            short_id=short_id,
                            branch=target,
                        )
                        return {
                            "success": True,
                            "released": False,
                            "kept_worktree": kept,
                            "detached": False,
                            "branch": target,
                            "preserved_branch": {
                                "branch": target,
                                "reason": "active_work_branch",
                            },
                        }

                base = base_branch or await _resolve_base_branch(workspace_path)
                # 未合并或工作区存在源码/已跟踪脏改动（排除 .hiveweave 运行目录）时不 detach
                _dirty = False
                _unmerged_head = False
                ok_st, st_out = await _git(["status", "--porcelain"], path)
                if ok_st and st_out:
                    _dirty_lines = [
                        ln
                        for ln in st_out.splitlines()
                        if ln.strip()
                        and not ln[3:].strip().strip('"').startswith(".hiveweave/")
                        and ln[3:].strip().strip('"') != ".hiveweave"
                    ]
                    _dirty = bool(_dirty_lines)
                if not _dirty and base:
                    ok_anc, _ = await _git(
                        ["merge-base", "--is-ancestor", "HEAD", base], path
                    )
                    if not ok_anc:
                        _unmerged_head = True
                if _dirty or _unmerged_head:
                    log.warning(
                        "git_worktree.release_skipped_unmerged_or_dirty",
                        short_id=short_id,
                        branch=target,
                        dirty=_dirty,
                        unmerged_head=_unmerged_head,
                    )
                    return {
                        "success": True,
                        "released": False,
                        "kept_worktree": kept,
                        "detached": False,
                        "branch": target,
                        "preserved_branch": {
                            "branch": target,
                            "reason": "worktree_unmerged_or_dirty",
                        },
                    }
                if not base:
                    # 诊断（复审 ②）：detach 到 HEAD 是合法兜底，但树会停在
                    # 旧分支 tip 上；没有 base 说明仓库既无 main 也无 master，
                    # 必须留痕，不能让「已释放」看起来像正常路径。
                    log.warning(
                        "git_worktree.release_base_unresolved",
                        short_id=short_id, branch=target,
                    )
                ok, _ = await _git(
                    ["checkout", "--detach", base or "HEAD"], path
                )
                detached = bool(ok)
                if not ok:
                    log.warning(
                        "git_worktree.release_detach_failed",
                        short_id=short_id,
                        branch=target,
                        path=str(path),
                        hint="worktree dirty/locked — branch kept for retry",
                    )
                    return {
                        "success": True,
                        "released": False,
                        "kept_worktree": kept,
                        "detached": False,
                        "branch": target,
                        "preserved_branch": {
                            "branch": target,
                            "reason": "detach_failed",
                        },
                    }

        preserved = await self._dispose_branch(workspace_path, target, False)
        log.info(
            "git_worktree.branch_released",
            short_id=short_id,
            branch=target,
            preserved=preserved is not None,
            kept_worktree=kept,
            detached=detached,
        )
        return {
            "success": True,
            "released": preserved is None,
            "kept_worktree": kept,
            "detached": detached,
            "branch": target,
            "preserved_branch": preserved,
        }

    async def _dispose_branch(self, workspace_path: str, branch: str,
                              discard: bool) -> dict | None:
        """分支处置: 默认 -d 安全删, discard=True 走 CAS 强删。

        返回 None = 分支已删除/不存在; 否则 preserved_branch dict 透出。
        """
        if not await self._branch_exists(workspace_path, branch):
            return None
        if discard:
            return await self._discard_branch(workspace_path, branch)

        ok, out = await _git(["branch", "-d", branch], workspace_path)
        if ok:
            return None
        # git 拒删 (未完全合并/被占用) — 不强删, 透出给调用方决策
        ok_h, head = await _git(["rev-parse", "--short", branch], workspace_path)
        preserved: dict = {
            "branch": branch,
            "head": head.strip() if ok_h else "",
            "reason": "unmerged",
        }
        detail = (out or "").splitlines()
        if detail:
            preserved["detail"] = detail[0]
        log.warning("git_worktree.branch_preserved", branch=branch,
                    reason=detail[0] if detail else "branch -d refused")
        return preserved

    async def _discard_branch(self, workspace_path: str,
                              branch: str) -> dict | None:
        """CAS 强删: ``update-ref -d refs/heads/<b> <expectedHead>``。

        先 rev-parse 拿 expected head; CAS 失败说明分支已移动 —
        绝不盲删, 放弃并透出。
        """
        ok_h, head = await _git(["rev-parse", branch], workspace_path)
        if not ok_h or not head.strip():
            return None  # 分支已不存在
        expected = head.strip()
        ok, out = await _git(
            ["update-ref", "-d", f"refs/heads/{branch}", expected],
            workspace_path,
        )
        if ok:
            log.info("git_worktree.branch_discarded", branch=branch,
                     head=expected[:7])
            return None
        log.warning("git_worktree.discard_cas_failed", branch=branch,
                    expected=expected[:7], error=(out or "")[:200])
        return {
            "branch": branch,
            "head": expected[:7],
            "reason": "cas_failed",
            "detail": (out.splitlines()[0] if out else "ref moved"),
        }

    async def _branch_exists(self, workspace_path: str, branch: str) -> bool:
        # --format 不带 * / + 前缀 (检出标记), 精确匹配整行即可
        ok, out = await _git(
            ["branch", "--list", branch, "--format=%(refname:short)"],
            workspace_path,
        )
        return bool(
            ok and any(ln.strip() == branch
                       for ln in out.splitlines() if ln.strip())
        )

    # ── 6. LIST ─────────────────────────────────────────────

    async def list(self, workspace_path: str) -> dict:
        """List all HiveWeave-managed worktrees.

        Returns ``{success, entries: [...]}``. Filters to only those under
        ``.hiveweave/worktrees/``.
        """
        ok, raw = await _git(["worktree", "list"], workspace_path)
        if not ok:
            return {"success": True, "entries": []}

        entries: list[dict] = []
        for line in raw.split("\n"):
            line = line.strip()
            if not line:
                continue
            m = _WT_LIST_RE.match(line)
            if not m:
                continue
            wt_path = m.group(1).strip()
            wt_fwd = wt_path.replace("\\", "/")
            if WORKTREE_DIR in wt_fwd:
                entries.append({
                    "short_id": Path(wt_path).name,
                    "path": wt_path,
                    "branch": (m.group(3) or "").strip(),
                    "head": m.group(2)[:7],
                    "active": Path(wt_path).exists(),
                })
        return {"success": True, "entries": entries}

    # ── 7. INFO (status) ────────────────────────────────────

    async def info(self, workspace_path: str, short_id: str) -> dict:
        """Detailed status of one agent's worktree.

        Returns ``{success, status: {...} | None}``.

        TEST6 audit S9: includes mechanical merge facts
        (``tip_is_ancestor_of_main``, ``commits_ahead``, ``base_branch``)
        so agents never claim "delivered to main" from memory.

        Porcelain hints (callers distinguish dirty vs git-error):
        ``uncommitted_files`` (≤12 paths) and ``git_status_error``.
        ``has_uncommitted`` stays True when ``git status`` fails (fail-closed).

        批26-B（A673 读侧单列）：信任锚拒跑（gitdir 指纹失配等）**不再**吞成
        ``{success: True, status: None}``（那会被工具层渲染成 found=false）——
        单列返回 ``{success: False, anchor_refused: True, status: None,
        message: <拒因+TOFU 处方>}``。判定用 `git_anchor.is_anchor_refusal`。
        """
        path = await self._resolve_effective_worktree_path(
            workspace_path, short_id
        )
        if not Path(path).is_dir():
            return {"success": True, "status": None}

        ok, head = await _git(["rev-parse", "--short", "HEAD"], path,
                               project_root=workspace_path)
        if not ok:
            if is_anchor_refusal(head):
                # A673 读侧单列：锚拒 ≠ 「worktree 不存在」。吞成 status=None
                # 曾让 git_worktree_status 渲染 found=false（还配误导文案）。
                log.warning(
                    "git_worktree.info_anchor_refused",
                    short_id=short_id, path=path, reason=(head or "")[:200],
                )
                return {
                    "success": False,
                    "anchor_refused": True,
                    "status": None,
                    "message": (
                        f"{head}\n"
                        "（worktree status 因此不可用：这不是 found=false —— "
                        "目录与注册可能都还在，也不要按「已拆除/无分支」处理；"
                        "先按处方恢复锚。）"
                    ),
                }
            return {"success": True, "status": None}

        ok2, branch = await _git(["rev-parse", "--abbrev-ref", "HEAD"], path,
                                 project_root=workspace_path)
        ok3, st = await _git(["status", "--porcelain"], path,
                             project_root=workspace_path)
        git_status_error = not ok3
        if ok3:
            uncommitted_files = _porcelain_uncommitted_paths(st)
            has_uncommitted = bool(st)
        else:
            uncommitted_files = []
            has_uncommitted = True

        checkpoints = await self._checkpoint_list(path)

        base = await _resolve_base_branch(workspace_path)
        tip_is_ancestor: bool | None = None
        commits_ahead: int | None = None
        if base:
            ok_anc, _ = await _git(
                ["merge-base", "--is-ancestor", "HEAD", base], path
            )
            tip_is_ancestor = bool(ok_anc)
            try:
                from hiveweave.services.worktree_review import (
                    worktree_commits_ahead,
                )

                commits_ahead = await worktree_commits_ahead(
                    workspace_path, path, target_branch=base
                )
            except Exception:
                commits_ahead = None

        return {"success": True, "status": {
            "short_id": short_id,
            "path": path,
            "branch": branch if ok2 else "",
            "active": True,
            "has_uncommitted": has_uncommitted,
            "uncommitted_files": uncommitted_files,
            "git_status_error": git_status_error,
            "head": head,
            "checkpoints": checkpoints,
            "base_branch": base or None,
            "tip_is_ancestor_of_main": tip_is_ancestor,
            "commits_ahead": commits_ahead,
        }}

    async def _checkpoint_list(self, path: str) -> List[dict]:
        """Get recent checkpoints (limit 20) with hash/date/message."""
        ok, raw = await _git(
            ["log", "--format=%h|%ad|%s", "--date=short",
             f"--grep={CHECKPOINT_PREFIX}", "-20"],
            path,
        )
        if not ok or not raw:
            return []

        entries: list[dict] = []
        for line in raw.split("\n"):
            parts = line.split("|", 2)
            if len(parts) != 3:
                continue
            h, date, msg = parts
            # Strip the "checkpoint: " prefix from the displayed message
            if msg.startswith(f"{CHECKPOINT_PREFIX} "):
                msg = msg[len(CHECKPOINT_PREFIX) + 1:]
            entries.append({"hash": h, "date": date, "message": msg})
        return entries
