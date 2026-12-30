"""Tool attestations — hard evidence for submit_task / review gates (P0 Phase 3)."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import time
import uuid
from typing import Any

import structlog

import aiosqlite

from hiveweave.config import settings
from hiveweave.db import meta as meta_db
from hiveweave.db import project as project_db
from hiveweave.db.project import (
    ProjectDbError,
    ensure_project_db,
    get_workspace_write_lock,
)

log = structlog.get_logger(__name__)

# ── Locked writes（per-workspace 写锁纪律，TEST18 审计 S1）─────────────
from hiveweave.db.project import execute_by_project


async def _execute_rowcount(
    project_id: str, sql: str, params: list[Any] | None = None
) -> int:
    """同纪律单语句写 + 返回 rowcount（execute_by_project 不返回 rowcount）。"""
    workspace = await meta_db.get_project_workspace(project_id)
    if not workspace:
        raise ProjectDbError(f"Workspace not found for project {project_id}")
    lock = await get_workspace_write_lock(workspace)
    async with lock:
        conn = await ensure_project_db(workspace)
        try:
            cur = await conn.execute(sql, params or [])
            n = cur.rowcount or 0
            await conn.commit()
            await cur.close()
            return n
        except Exception:
            try:
                await conn.rollback()
            except Exception:
                pass
            raise


_migrated: set[tuple[str, int]] = set()


# ── Issue #5 (P2, audit): per-workspace git scope state cache ────────────
# `_diff_touches_scope` runs once per stale attestation row; probing
# `git ls-files` (and, for the directory heuristic, `git status --ignored`)
# every time is wasteful. Cache the normalized sets per workspace under a
# short TTL. A miss only costs one extra subprocess before the cache fills.
_scope_state_cache: dict[
    str, tuple[float, tuple[frozenset[str], frozenset[str]]]
] = {}
_SCOPE_STATE_TTL = 30.0

# Regenerable build/cache dirs. A directory-level scope entry that only
# contains these (e.g. `frontend/` with `node_modules/`) is still verifiable —
# ordinary build output must not force fail-closed rework on every module
# directory. Only *substantive* (non-build) untracked/ignored content under a
# directory makes that directory scope unverifiable.
_SCOPE_IGNORABLE_DIRS: frozenset[str] = frozenset({
    "node_modules", "__pycache__", ".git", "dist", "build", ".next",
    ".nuxt", ".turbo", ".venv", "venv", ".cache", "coverage",
    ".idea", ".vscode", "test-results", "playwright-report",
})


def _is_ignorable_path(path: str) -> bool:
    """True when *path* is under a build/cache dir that adds no verify scope.

    A path is ignorable if any of its segments is a known build/cache dir
    (e.g. ``frontend/node_modules/...``). ``git status --ignored`` collapses
    ignored dirs to ``DIR/`` and lists individual untracked files, so checking
    every "/"-separated segment covers both forms.
    """
    return any(seg in _SCOPE_IGNORABLE_DIRS for seg in path.split("/") if seg)


async def _scope_state(
    main_ws: str,
) -> tuple[frozenset[str], frozenset[str]] | None:
    """Return ``(tracked, substantive_unverifiable)`` for *main_ws*, cached.

    ``tracked``: normalized + casefolded tracked paths (``git ls-files``), which
    git can reflect in a diff.
    ``substantive_unverifiable``: normalized + casefolded paths git cannot
    reflect in a diff (untracked or ignored, via ``git status --ignored``),
    minus regenerable build/cache paths. Returns None when a git probe fails
    (caller must fail-closed).
    """
    now = time.monotonic()
    cached = _scope_state_cache.get(main_ws)
    if cached and now - cached[0] < _SCOPE_STATE_TTL:
        return cached[1]
    from hiveweave.services.git_worktree import _git
    from hiveweave.services.worktree_review import normalize_evidence_path

    ok, tracked_out = await _git(["ls-files"], main_ws)
    if not ok:
        return None
    tracked = frozenset(
        normalize_evidence_path(p).casefold().rstrip("/")
        for p in tracked_out.splitlines()
        if p.strip()
    )
    unverifiable: set[str] = set()
    ok2, ignored_out = await _git(
        ["status", "--ignored", "--porcelain"], main_ws
    )
    if not ok2:
        return None
    for line in ignored_out.splitlines():
        if len(line) < 4:
            continue
        code = line[:2]
        if code not in ("??", "!!"):
            continue
        p = line[3:].strip().strip('"')
        if not p:
            continue
        norm = normalize_evidence_path(p).casefold().rstrip("/")
        if not norm or _is_ignorable_path(norm):
            continue
        unverifiable.add(norm)
    result = (tracked, frozenset(unverifiable))
    _scope_state_cache[main_ws] = (now, result)
    return result


async def _diff_touches_scope(
    main_ws: str, ch: str, main_tip: str, scope_files: set[str]
) -> bool | None:
    """Return True if ``ch..main_tip`` touches any path in *scope_files*.

    Issue #5: baseline staleness should be judged by whether the newer
    commits actually touch the verification scope, not by raw tip distance.
    Returns None when the scope is empty or undecidable (caller keeps the
    stale reject — fail-closed), False when provably untouched, True when
    touched.

    A scope entry that lives in an area git cannot reflect in a diff —
    gitignored/untracked paths (e.g. ``.hiveweave/``, worktree-scoped evidence
    files whose prefix was normalized away) — can never match a
    ``git diff --name-only`` output. Treating such an entry as "untouched"
    would silently approve on a scope git cannot verify. We decide per-entry:
    an entry is *verifiable* iff it corresponds to a tracked path (probed with
    ``git ls-files``, case-insensitive-safe); a directory entry is additionally
    verifiable only if it has no *substantive* untracked/ignored content under
    it (build/cache dirs excluded). Any unverifiable entry left in play makes
    the whole result undecidable (None) unless a verifiable entry provably
    touches the diff.
    """
    if not scope_files or not main_tip or not ch:
        return None
    try:
        from hiveweave.services.git_worktree import _git
        from hiveweave.services.worktree_review import normalize_evidence_path

        state = await _scope_state(main_ws)
        if state is None:
            return None  # can't tell what's verifiable → fail-closed
        tracked, unverifiable_state = state

        verifiable: set[str] = set()
        unverifiable: set[str] = set()
        for s in scope_files:
            s_norm = s.casefold().rstrip("/")
            if not s_norm:
                continue
            is_tracked = any(
                t == s_norm or t.startswith(s_norm + "/")
                for t in tracked
            )
            if not is_tracked:
                unverifiable.add(s_norm)
                continue
            # Directory-level scope with substantive untracked/ignored content
            # under it cannot be fully validated by `git diff` (the parent may
            # have changed git-invisible files there) — keep it conservative
            # (undecidable) rather than risk a silent approve.
            if any(
                u == s_norm or u.startswith(s_norm + "/")
                for u in unverifiable_state
            ):
                unverifiable.add(s_norm)
            else:
                verifiable.add(s_norm)

        ok, out = await _git(
            ["diff", "--name-only", ch, main_tip],
            main_ws,
        )
        if not ok:
            return None
        changed = [normalize_evidence_path(p) for p in out.splitlines() if p.strip()]
        # Match (casefold already applied) treating a scope entry as touching
        # when it is a file OR a directory prefix of a changed path. Exact set
        # intersection would miss directory-level scope entries (e.g.
        # scope="frontend/" vs changed="frontend/Button.tsx") and wrongly
        # report "untouched", silently approving a real scope hit.
        changed_folded = {p.casefold().rstrip("/") for p in changed}
        for s_norm in verifiable:
            if any(
                c == s_norm or c.startswith(s_norm + "/")
                for c in changed_folded
            ):
                return True
        # No verifiable entry touched. If any unverifiable entry remains in
        # play we cannot prove the scope was untouched → fail-closed (checked
        # before the empty-diff shortcut, so an unverifiable scope stays
        # undecidable even when the tracked diff is empty).
        if unverifiable:
            return None
        if not changed:
            return False  # no changed files — nothing to re-run
        return False
    except Exception:
        return None

CREATE_SQL = """
CREATE TABLE IF NOT EXISTS tool_attestations (
    id TEXT PRIMARY KEY,
    tool_call_id TEXT,
    task_id TEXT,
    agent_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    command_or_url TEXT,
    exit_code INTEGER,
    workspace TEXT,
    commit_hash TEXT,
    stdout_hash TEXT,
    artifact_hashes TEXT,
    console_errors INTEGER,
    created_at INTEGER NOT NULL,
    expires_at INTEGER,
    project_id TEXT NOT NULL,
    waiver_kind TEXT
)
"""

# 40 轮报告第 4 步：code_audit commit/diff 级缓存表——同 agent + 同被审内容
# （diff 哈希）复用审计结论，不重烧 LLM。key 用 diff 内容哈希（不是 HEAD
# commit：HEAD 相同但工作区改动不同的两次审计不可互代——审计子代理[阻断]项）。
CREATE_AUDIT_CACHE_SQL = """
CREATE TABLE IF NOT EXISTS audit_cache (
    agent_id TEXT NOT NULL,
    diff_hash TEXT NOT NULL,
    verdict TEXT NOT NULL,
    exit_code INTEGER NOT NULL,
    attestation_id TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    top_issues TEXT,
    source_attestation_id TEXT,
    PRIMARY KEY (agent_id, diff_hash)
)
"""

# 审计 epic P0-1（42 轮报告）：缓存命中要能**回放原结论**——旧表只存
# verdict/exit_code，回执出现「ISSUES / 0 行 / 0 问题」自相矛盾，agent 误判
# 审计空转后盲目重审。补两列：
#   top_issues           — JSON 数组，原审计的 issue 行列表（复用时回放）
#   source_attestation_id — 原始审计凭证 id（回执明示「缓存复用自凭证 X」）
# 上面的 CREATE 已带全部新列（新库一步到位）；此处 ALTER 只服务存量库，
# 跟随仓库 ALTER 判存模式（列已存在时 ALTER 报错被吞，幂等）。
# 注意：新列必须同时进 CREATE 与本清单——跨测试共享 project id 时
# ensure_schema 的 _migrated 标记会跳过 ALTER，全新 tempdir 库若 CREATE
# 缺列会在 INSERT 时炸 "no column"（test_delivery_contract 实测）。
_ATTESTATION_COLUMN_MIGRATIONS: list[tuple[str, str, str]] = [
    # (table, column, column_def)
    ("audit_cache", "top_issues", "TEXT"),
    ("audit_cache", "source_attestation_id", "TEXT"),
    # 审计 epic P0-3：waiver 按原因分流（quality | tool_failure）。
    # tool_failure 豁免不影响发起人的审批权（42 轮实测 6/6 waive 全级联）。
    ("tool_attestations", "waiver_kind", "TEXT"),
]

# npm test, pytest, vitest, yarn/pnpm test, go test, cargo test, etc.
# 以及 CLI 脚本验证（井字棋实测暴露的盲区）：
#   python verify_ai.py / python test_game.py / python -m unittest / bash check_xx.sh
_TEST_COMMAND_RE = re.compile(
    r"(?:"
    r"\bnpm\s+(?:run\s+)?test\b|"
    r"\bnpx\s+vitest\b|"
    r"\bvitest\b|"
    r"\bpytest\b|"
    r"\bpython3?\s+-m\s+pytest\b|"
    r"\bpython3?\s+-m\s+unittest\b|"
    r"\byarn\s+(?:run\s+)?test\b|"
    r"\bpnpm\s+(?:run\s+)?test\b|"
    r"\bgo\s+test\b|"
    r"\bcargo\s+test\b|"
    r"\bmaven\s+test\b|"
    r"\bmvn\s+test\b|"
    r"\bgradle\s+test\b|"
    r"\bdotnet\s+test\b|"
    # F2（#18 审计，2026-09-16）：**node 官方测试入口**。此前漏了它 ⇒
    # `node --test` 跑绿也**不算 test_run**（除非显式 `testEvidence=true`）⇒
    # agent 从"spawn EPERM"撞到"缺凭证"，白烧轮次。`--test-only` 也认。
    r"\bnode\s+--test(?:-only)?\b|"
    r"\bnode\s+--run\s+test\b|"
    r"\bjest\b|"
    r"\bmocha\b|"
    r"\buv\s+run\s+pytest\b|"
    # python/node/bash 直接跑验证/测试脚本（test_*.py, *_test.py,
    # verify_*.py, check_*.py 及对应 .js/.mjs/.ts/.sh 变体）
    r"\b(?:python3?|uv\s+run\s+python3?|node|bash|sh)\s+"
    r"(?:[^\s;&|]*/)?(?:test_|verify_|check_)[^\s;&|]*\.(?:py|(?:[mc]?js)|ts|sh)\b|"
    r"\b(?:python3?|uv\s+run\s+python3?|node|bash|sh)\s+"
    r"[^\s;&|]*_test\.(?:py|(?:[mc]?js)|ts|sh)\b"
    r")",
    re.IGNORECASE,
)

DEFAULT_MAX_AGE_MS = 24 * 60 * 60 * 1000

# ── Task-id normalization (root cause: short-id prefixes stored verbatim) ──
# Agents routinely pass the 8-char prefix shown in get_tasks instead of the
# full UUID. Attestations wrote that value straight into tool_attestations.task_id,
# so every later exact-match against the full UUID failed (submit gate 49%
# failure, review evidence gate, MATCH-but-mismatch hints). All write + compare
# paths now normalize to the canonical full UUID.
_UUID_RE = re.compile(
    r"[0-9a-fA-F]{8}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{12}"
)

# A plausible short-id / dotted UUID reference: 8-32 hex chars **after
# dash-stripping** — short prefixes with or without the dash the platform's
# own 12-char slices carry (`str(uuid)[:12]` = "xxxxxxxx-xxx", A1 批2).
# Always test ``raw.replace("-", "")`` against this regex. Anything else is
# NOT a task id — skip the DB round-trip entirely (avoids hangs on non-task
# refs like "task-1"; their dash-stripped forms contain non-hex chars and
# correctly fail here, so synthetic ids are never corrupted).
_HEX_REF_RE = re.compile(r"^[0-9a-fA-F]{8,32}$")


def _norm_task_ref(s: str | None) -> str:
    """Lowercase + dash-strip a task id string (dash-insensitive equality)."""
    return (str(s or "").strip().lower()).replace("-", "")


def _is_full_uuid(s: str) -> bool:
    return bool(_UUID_RE.fullmatch(str(s or "").strip()))


async def canonical_task_id(project_id: str, task_id: str | None) -> str | None:
    """Resolve a task id (full UUID or 8-char short prefix) to the canonical
    full UUID (dash-stripped, lowercase).

    Fail-open: only canonicalize when the value is a real resolvable UUID
    (full or short-prefix). When it cannot be resolved to a UUID (task gone,
    ambiguous, or a non-UUID synthetic id), return the raw value unchanged —
    never dash-strip it (that would corrupt ids like "t-invalidate-3" into
    "tinvalidate3"). Never raises — attestation logic must not break on a
    weird reference.
    """
    if not task_id:
        return None
    raw = str(task_id).strip()
    if not raw:
        return None
    if _is_full_uuid(raw):
        return _norm_task_ref(raw)
    # Not a UUID-shaped reference (short prefix or full UUID) — return the raw
    # value unchanged WITHOUT a DB round-trip. Guard prevents hangs when a
    # non-task ref (e.g. "task-1") flows through a canonicalization call.
    # A1 批2: dash-strip BEFORE the shape test so the platform's own 12-char
    # slices ("xxxxxxxx-xxx", minted by the legacy platform_state ledger and
    # still present in historical rows) reach the DB resolution + full-id
    # equality below instead of failing open as raw here (evidence-gate
    # deadlock). Non-UUID refs stay raw: their dash-stripped forms are not
    # hex ("t-invalidate-3" → "tinvalidate3") and correctly fail the test.
    if not _HEX_REF_RE.fullmatch(raw.replace("-", "")):
        return raw
    try:
        from hiveweave.services.task import TaskService

        resolved = await TaskService().require_task_id(project_id, raw)
        if resolved:
            return _norm_task_ref(resolved)
    except Exception:
        pass
    return raw


async def _task_ids_equal(project_id: str, a: str | None, b: str | None) -> bool:
    """Equality that treats short-id prefixes and full UUIDs as the same task."""
    ca = await canonical_task_id(project_id, a)
    cb = await canonical_task_id(project_id, b)
    if ca is not None and cb is not None:
        return ca == cb
    return _norm_task_ref(a) == _norm_task_ref(b)


async def require_canonical_task_id(
    project_id: str, task_id: str | None
) -> str | None:
    """Resolve a task reference to the canonical id for attestation writes.

    Write-side (fail-closed) counterpart of :func:`canonical_task_id`:

    - empty → ``None``;
    - full UUID → canonical form (lowercase, dash-stripped), no DB call;
    - UUID-shaped short prefix (8-31 hex after dash-strip, dashed or not) →
      resolved via ``TaskService.require_task_id``; failure → ``ValueError``
      whose receipt carries the copy-the-full-id prescription (A1 批2 ——
      带横线 12 字符切片曾原样透传入库，判等侧解析不开 ⇒ 证据门死锁);
    - non-UUID synthetic ids ("task-1") → raw passthrough (legacy semantics,
      never dash-stripped).

    Every attest-class write path funnels through
    :meth:`AttestationService.create`, which gates here — so
    attest_doc_review / waive / impossible / soft-fail share one judge.
    """
    if not task_id:
        return None
    raw = str(task_id).strip()
    if not raw:
        return None
    if _is_full_uuid(raw):
        return _norm_task_ref(raw)
    if not _HEX_REF_RE.fullmatch(raw.replace("-", "")):
        return raw
    from hiveweave.services.task import TaskService

    resolved = None
    resolve_err = None
    try:
        resolved = await TaskService().require_task_id(project_id, raw)
    except Exception as e:  # noqa: BLE001 — 拒绝回执要带真实解析错误
        resolve_err = str(e)
    if not resolved:
        raise ValueError(
            f"attestation task_id unresolvable — '{raw}' is neither a full id "
            "nor a resolvable short prefix in this project. Copy the FULL id "
            "from the task ledger (get_tasks / get_platform_state ledger) — "
            "do not truncate — and retry with the full id."
            + (f" ({resolve_err})" if resolve_err else "")
        )
    return _norm_task_ref(resolved)


class AmbiguousAttestationId(ValueError):
    """Prefix lookup hit 2+ tool_attestations rows; do not guess."""


def _git_dir_present(path: str) -> bool:
    from pathlib import Path

    git = Path(path) / ".git"
    return git.exists()


async def _agent_worktree_cwd(project_id: str, agent_id: str) -> str | None:
    """Resolve the agent's current worktree (workspace_path, then GitWorktreeService)."""
    if not agent_id:
        return None
    try:
        agent = await meta_db.get_agent_by_id(agent_id)
    except Exception:
        agent = None
    ws = str((agent or {}).get("workspace_path") or "").strip()
    if ws and _git_dir_present(ws):
        return ws
    short = str((agent or {}).get("short_id") or "").strip()
    try:
        project_ws = await meta_db.get_project_workspace(project_id)
    except Exception:
        project_ws = None
    if project_ws and short:
        try:
            from hiveweave.services.git_worktree import GitWorktreeService

            path = GitWorktreeService().get_worktree_path(project_ws, short)
            if path and _git_dir_present(path):
                return path
        except Exception:
            pass
    if ws:
        return ws
    return None


async def _commit_is_worktree_head_or_ancestor(
    project_id: str, agent_id: str, commit_hash: str
) -> bool:
    """True iff *commit_hash* is HEAD or an ancestor of HEAD in the agent's tree.

    Fail-closed: missing cwd, git errors, or empty hash → False.
    """
    ch = str(commit_hash or "").strip()
    if not ch or not agent_id:
        return False
    cwd = await _agent_worktree_cwd(project_id, agent_id)
    if not cwd:
        return False
    try:
        from hiveweave.services.git_worktree import _git

        ok, head = await _git(["rev-parse", "HEAD"], cwd)
        if not ok:
            return False
        head = (head or "").strip()
        if not head:
            return False
        ch_l, head_l = ch.lower(), head.lower()
        if ch_l == head_l:
            return True
        # Unique git abbreviations are decided by merge-base, not string
        # prefix (unrelated commits can share 7+ hex chars).
        ok_anc, _ = await _git(["merge-base", "--is-ancestor", ch, "HEAD"], cwd)
        return bool(ok_anc)
    except Exception:
        return False


async def _code_audit_attestation_stale(
    project_id: str, agent_id: str, ch: str
) -> tuple[bool, str]:
    """(is_stale, reason) for a same-task code_audit attestation commit.

    Stale only on positive proof: the author worktree still resolves HEAD and
    git proves the audit commit is neither HEAD nor an ancestor (audit ran,
    code kept moving → re-audit). When the worktree is gone (e.g. GC'd after
    merge), fall back to the project repo: a commit merged into MAIN remains
    valid evidence; anything git cannot prove (unknown revision, repo error)
    is allowed rather than rejected.
    """
    if not ch:
        return False, ""
    if await _commit_is_worktree_head_or_ancestor(project_id, agent_id, ch):
        return False, ""
    try:
        project_ws = await meta_db.get_project_workspace(project_id)
    except Exception:
        project_ws = None
    if not project_ws or not _git_dir_present(project_ws):
        return False, ""
    try:
        from hiveweave.services.git_worktree import _git

        ok, _ = await _git(["cat-file", "-e", f"{ch}^{{commit}}"], project_ws)
        if not ok:
            return False, ""
        ok_anc, _ = await _git(
            ["merge-base", "--is-ancestor", ch, "HEAD"], project_ws
        )
        if ok_anc:
            return False, ""
    except Exception:
        return False, ""
    return (
        True,
        f"code_audit attestation is stale: audit commit "
        f"{ch[:12]} is not current worktree HEAD/ancestor; "
        "re-run request_code_audit on the current state",
    )


async def check_attestation_reuse_binding(
    project_id: str,
    row: dict[str, Any],
    *,
    expected_task_id: str | None,
    expected_agent_id: str | None,
) -> tuple[bool, str]:
    """Task-binding matrix for explicit attestation ids (submit / waive).

    Same task: allow, except code_audit attestations provably stale (audit
    commit is neither the author's worktree HEAD/ancestor nor merged into the
    project repo → audit ran, code kept moving → re-audit). Cross-agent
    pooling is a separate check in verify_ids.
    Same agent, different task: allow if unexpired/exit already checked; when
    ``commit_hash`` is present it must be the agent's worktree HEAD or an
    ancestor (git fail → reject that dimension). Missing hash skips commit.
    Different agent, different task: reject.
    """
    row_task = row.get("task_id") or ""
    if not expected_task_id or not row_task:
        return True, ""
    if await _task_ids_equal(project_id, expected_task_id, str(row_task)):
        if row.get("kind") == "code_audit":
            ch = str(row.get("commit_hash") or "").strip()
            if ch:
                stale, reason = await _code_audit_attestation_stale(
                    project_id, str(row.get("agent_id") or ""), ch
                )
                if stale:
                    return False, reason
        return True, ""
    row_agent = str(row.get("agent_id") or "")
    same_agent = bool(expected_agent_id) and row_agent == str(expected_agent_id)
    aid = str(row.get("id") or "")
    if not same_agent:
        # I12(P2-2) 批 4：凭证 id 与 task id **分列** —— 旧文案把凭证 id 塞进
        # 「task_id mismatch:」后面的唯一 <id> 槽，读起来像 task id（模型拿
        # 到后无法区分该拿哪个去纠正）。三个具名值各自独立可 grep：
        # attestation_id=（凭证 id）· attestation_task_id=（凭证绑定的 task）
        # · task_id=（本次提交/豁免的 task）。
        return (
            False,
            "Attestation task_id mismatch: "
            f"attestation_id={aid} attestation_task_id={row_task} "
            f"task_id={expected_task_id} "
            "(different agent and different task)",
        )
    ch = str(row.get("commit_hash") or "").strip()
    if not ch:
        return True, ""
    if await _commit_is_worktree_head_or_ancestor(project_id, row_agent, ch):
        return True, ""
    return (
        False,
        f"Attestation commit is not the agent's current worktree HEAD "
        f"or an ancestor: {aid} commit={ch[:12]}",
    )


async def _conn(project_id: str) -> aiosqlite.Connection:
    """Resolve project_id to per-project DB connection.

    失败时 raise ProjectDbError（workspace 不存在或被驱逐）。
    """
    workspace = await meta_db.get_project_workspace(project_id)
    if not workspace:
        raise ProjectDbError(
            f"Workspace not found for project {project_id} (project not registered)"
        )
    return await ensure_project_db(workspace)


class AttestationService:
    """CRUD + verify for tool_attestations rows."""

    async def ensure_schema(self, project_id: str) -> None:
        """建 tool_attestations / audit_cache 表并补齐列迁移。

        标记键为 **(workspace, 连接世代)** 而非 project_id —— project_id 只是
        槽位，库才是载体：同一 project 名下的库被整代重建后，按 project_id
        记忆的旧标记会继续命中，于是 `CREATE TABLE` 与列迁移被跳过、下游炸
        `no such column/table`（与 `inbox.py` 的 TEST_DSH_52_A 事故同形；本文件
        :279 的注释自陈过这个跳过）。机制见
        :func:`db.project.schema_marker_key_for_project`。
        """
        key = await project_db.schema_marker_key_for_project(project_id)
        if key in _migrated:
            return
        # project 不存在（ProjectDbError）时静默跳过 schema 创建 —
        # 调用方可能在 project 尚未完全初始化时调用
        try:
            await execute_by_project(project_id, CREATE_SQL)
        except ProjectDbError:
            return
        try:
            await execute_by_project(
                project_id,
                "CREATE INDEX IF NOT EXISTS idx_tool_attestations_task "
                "ON tool_attestations(task_id, kind)",
            )
            await execute_by_project(project_id, CREATE_AUDIT_CACHE_SQL)
        except Exception as exc:
            # 具名：索引与 audit_cache 缺失只影响查询性能 / 审计结论复用，
            # 不影响 attestation 写入正确性，所以吞掉但不留无名 catch
            # （DSH AGENTS.md:122）。
            log.debug(
                "attestation_index_or_cache_create_failed", error=str(exc)
            )
        # 列级迁移（审计 P1-3 修复）：只吞 duplicate-column（幂等判存）；
        # 其他异常（锁/IO）不落 _migrated——进程内下次调用重试，且不向上抛
        # （沿用本函数外层容错语义）。旧行为 except Exception: pass + 无条件
        # 标记迁移，会让首次锁失败后 waiver_kind 写入/查询持续炸。
        migration_pending = False
        for table, column, col_def in _ATTESTATION_COLUMN_MIGRATIONS:
            try:
                await execute_by_project(
                    project_id,
                    f"ALTER TABLE {table} ADD COLUMN {column} {col_def}",
                )
            except sqlite3.OperationalError as exc:
                if "duplicate column" in str(exc).lower():
                    continue  # 列已存在 — 正常幂等路径
                migration_pending = True
                log.warning(
                    "attestation_column_migration_failed",
                    table=table,
                    column=column,
                    error=str(exc),
                )
            except Exception as exc:  # noqa: BLE001 — 非 OperationalError 同样重试
                migration_pending = True
                log.warning(
                    "attestation_column_migration_failed",
                    table=table,
                    column=column,
                    error=str(exc),
                )
        if not migration_pending:
            _migrated.add(key)

    async def audit_cache_lookup(
        self, project_id: str, *, agent_id: str, diff_hash: str
    ) -> dict[str, Any] | None:
        """40 轮报告第 4 步：同 agent + 同 diff 哈希 → 复用审计结论。

        被审内容 = worktree diff（含未提交改动），diff 哈希相同即被审内容
        相同。Fail-open：任何失败返回 None（退化为正常 LLM 审计）。
        审计 epic P0-1：同时返回 top_issues（JSON 数组）与
        source_attestation_id（原审计凭证），供命中路径回放原结论。
        """
        dh = str(diff_hash or "").strip()
        if not dh or not agent_id:
            return None
        await self.ensure_schema(project_id)
        try:
            conn = await _conn(project_id)
        except ProjectDbError:
            return None
        if conn is None:
            return None
        try:
            cur = await conn.execute(
                "SELECT verdict, exit_code, attestation_id, created_at, "
                "top_issues, source_attestation_id "
                "FROM audit_cache WHERE agent_id = ? AND diff_hash = ? "
                "ORDER BY created_at DESC LIMIT 1",
                [agent_id, dh],
            )
            row = await cur.fetchone()
            await cur.close()
            return dict(row) if row else None
        except Exception:
            return None

    async def audit_cache_store(
        self,
        project_id: str,
        *,
        agent_id: str,
        diff_hash: str,
        verdict: str,
        exit_code: int,
        attestation_id: str,
        top_issues: list[str] | None = None,
        source_attestation_id: str | None = None,
    ) -> None:
        """写入审计缓存（best-effort，失败不影响审计主流程）。

        ``top_issues`` 以 JSON 数组落库（原审计 issue 行，复用时回放）；
        ``source_attestation_id`` 记录结论的原始凭证，回执可溯源。
        """
        dh = str(diff_hash or "").strip()
        if not dh or not agent_id:
            return
        await self.ensure_schema(project_id)
        try:
            conn = await _conn(project_id)
        except ProjectDbError:
            return
        if conn is None:
            return
        try:
            await conn.execute(
                "INSERT OR REPLACE INTO audit_cache "
                "(agent_id, diff_hash, verdict, exit_code, attestation_id, "
                "created_at, top_issues, source_attestation_id) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    agent_id,
                    dh,
                    verdict,
                    int(exit_code),
                    str(attestation_id),
                    int(time.time() * 1000),
                    (
                        json.dumps(list(top_issues), ensure_ascii=False)
                        if top_issues is not None
                        else None
                    ),
                    str(source_attestation_id) if source_attestation_id else None,
                ],
            )
            await conn.commit()
        except Exception:
            pass

    async def create(
        self,
        project_id: str,
        *,
        agent_id: str,
        kind: str,
        tool_call_id: str | None = None,
        task_id: str | None = None,
        command_or_url: str | None = None,
        exit_code: int | None = None,
        workspace: str | None = None,
        commit_hash: str | None = None,
        stdout_hash: str | None = None,
        stdout: str | None = None,
        artifact_hashes: list | dict | None = None,
        console_errors: int | None = None,
        ttl_ms: int | None = None,
        # alias kept for callers that still pass commit=
        commit: str | None = None,
        # waiver 原因分流（审计 epic P0-3）：quality | tool_failure，
        # 仅 WAIVER_KIND 行使用；None = 历史 quality 语义。
        waiver_kind: str | None = None,
    ) -> str:
        await self.ensure_schema(project_id)
        now = int(time.time() * 1000)
        max_age = ttl_ms or int(
            getattr(settings, "attestation_max_age_ms", None) or DEFAULT_MAX_AGE_MS
        )
        att_id = str(uuid.uuid4())
        if stdout_hash is None and stdout is not None:
            stdout_hash = hash_stdout(stdout)

        # 40 轮第 4 步（凭证 task_id 写入侧校验）+ A1 批2：所有 UUID 形态的
        # 截短 id（含平台旧切片铸造的带横线 "xxxxxxxx-xxx" 形态）必须在落库
        # 前归一成完整 id——门禁按 task_id 比对凭证归属，截短值会「凭证属于
        # 别的任务」误判（41 实测 4 次）。解析失败（任务不存在/歧义）→
        # fail-closed 拒绝写入，回执附「复制完整 id 重试」处方；非 UUID 形态
        # （合成 id 如 "task-1"）保持原样（canonical 既有语义）。守门单点在
        # require_canonical_task_id，attest 类工具入口共用同一判据。
        if task_id:
            task_id = await require_canonical_task_id(project_id, task_id)
        art = None
        if artifact_hashes is not None:
            art = (
                json.dumps(artifact_hashes)
                if not isinstance(artifact_hashes, str)
                else artifact_hashes
            )
        ch = commit_hash if commit_hash is not None else commit
        # task_id 已在上面的 require_canonical_task_id 守门处归一成 canonical
        # 完整 id（或合成 id 原样透传）——后续精确判等门（submit verify /
        # review evidence / core-interaction）不再撞创建时传入的短前缀。
        await execute_by_project(
            project_id,
            "INSERT INTO tool_attestations "
            "(id, tool_call_id, task_id, agent_id, kind, command_or_url, "
            "exit_code, workspace, commit_hash, stdout_hash, artifact_hashes, "
            "console_errors, created_at, expires_at, project_id, waiver_kind) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                att_id,
                tool_call_id or str(uuid.uuid4()),
                task_id,
                agent_id,
                kind,
                command_or_url,
                exit_code,
                workspace,
                ch,
                stdout_hash,
                art,
                console_errors,
                now,
                now + max_age,
                project_id,
                waiver_kind,
            ],
        )
        log.info(
            "attestation_created",
            id=att_id,
            kind=kind,
            agent_id=agent_id,
            task_id=task_id,
            waiver_kind=waiver_kind,
        )
        return att_id

    async def get(self, project_id: str, attestation_id: str) -> dict | None:
        await self.ensure_schema(project_id)
        # project 不存在（ProjectDbError）时返回 None（无 attestation）
        try:
            conn = await _conn(project_id)
        except ProjectDbError:
            return None
        raw = str(attestation_id or "").strip()
        if not raw:
            return None
        cur = await conn.execute(
            "SELECT * FROM tool_attestations WHERE id = ? AND project_id = ?",
            [raw, project_id],
        )
        row = await cur.fetchone()
        await cur.close()
        if row:
            return dict(row)
        # Unique prefix among this project's rows (8-32 hex after dash-strip —
        # models truncate attestation ids the same way they truncate task ids,
        # dashed 12-char slices included; the LIKE clauses below already try
        # both dashed and undashed forms). Exact-first above: an 8-char
        # primary key is never LIKE-matched.
        if not _HEX_REF_RE.fullmatch(raw.replace("-", "")):
            return None
        like = raw.lower() + "%"
        cur = await conn.execute(
            "SELECT * FROM tool_attestations WHERE project_id = ? "
            "AND (LOWER(id) LIKE ? OR LOWER(REPLACE(id, '-', '')) LIKE ?) "
            "LIMIT 3",
            [project_id, like, like],
        )
        rows = await cur.fetchall()
        await cur.close()
        if not rows:
            return None
        if len(rows) > 1:
            raise AmbiguousAttestationId(
                f"Attestation id {raw!r} is ambiguous "
                f"({len(rows)} matches). Pass the full id."
            )
        return dict(rows[0])

    async def verify_ids(
        self,
        project_id: str,
        attestation_ids: list[str],
        *,
        expected_agent_id: str | None = None,
        expected_kinds: list[str] | frozenset[str] | None = None,
        task_id: str | None = None,
        max_age_ms: int | None = None,
        report: dict[str, Any] | None = None,
    ) -> tuple[bool, str]:
        """Verify attestations exist, not expired, and match constraints.

        Returns (ok, error_str). error_str empty on success.

        **P2-4 判据语义（勿改回）**：``expected_kinds`` 是**集合包含**语义 ——
        「所需 kind 齐全（AND）」是唯一硬判；**多给的 kind 不是错误**。
        旧实现对每个入参 id 要求 ``kind in expected``（等价于要求
        「给定集合 ⊆ 所需集合」= 集合**相等**），于是「本已含所需 kind、只是
        夹带一个 surplus」被整体拒 —— 实测 20/27 次误拒属此类（标本：
        ``code_audit_visual`` 任务多带一个 ``test_run`` ⇒
        `Attestation kind 'test_run' not in expected ['browse_e2e', 'code_audit']`）。

        ``report``：调用方传入的 dict，函数**就地填充**结构化事实
        （``expectedKinds`` / ``givenKinds`` / ``ignoredKinds``）供门禁回执透出
        —— 回执不要靠解析 error 文案去还原这些字段。
        **必须每次传入全新的 dict**（函数只写键、不清空：复用同一个 dict 会在
        早退路径上读到上一次的值）。
        """
        if report is not None:
            report.clear()
        if not attestation_ids:
            return False, "No attestation_ids provided"
        await self.ensure_schema(project_id)
        now = int(time.time() * 1000)
        max_age = max_age_ms or int(
            getattr(settings, "attestation_max_age_ms", None) or DEFAULT_MAX_AGE_MS
        )
        kinds_ok = set(expected_kinds) if expected_kinds else None
        seen_kinds: set[str] = set()
        ignored_kinds: list[str] = []
        if report is not None:
            report["expectedKinds"] = sorted(kinds_ok) if kinds_ok else []
            report["givenKinds"] = []
            report["ignoredKinds"] = []

        for aid in attestation_ids:
            if not aid:
                continue
            try:
                row = await self.get(project_id, aid)
            except AmbiguousAttestationId as e:
                return False, str(e)
            if not row:
                return False, f"Attestation not found: {aid}"
            # P2-4：surplus kind —— **不是错误**，忽略该行（连同它的其余校验：
            # 它不解锁任何门，也不该有能力把整次提交打回。旧实现连
            # 「surplus + 已过期 / 换人 / exit≠0」都会整体拒）。
            # 留痕：忽略是静默的，但必须可事后审计（aid 不记就查不出是谁挂的）。
            kind = row.get("kind") or ""
            if kinds_ok is not None and kind not in kinds_ok:
                if kind and kind not in ignored_kinds:
                    ignored_kinds.append(kind)
                log.info(
                    "attestation_surplus_kind_ignored",
                    project_id=project_id,
                    attestation_id=aid,
                    kind=kind,
                    expected=sorted(kinds_ok),
                )
                if report is not None:
                    report["ignoredKinds"] = sorted(ignored_kinds)
                continue
            exp = row.get("expires_at")
            created = row.get("created_at") or 0
            if exp is not None and int(exp) <= now:
                return False, f"Attestation expired: {aid}"
            if created and (now - int(created)) > max_age:
                return False, f"Attestation too old: {aid}"
            if expected_agent_id and row.get("agent_id") != expected_agent_id:
                # P2-4 task-level pooling: accept attestations from ANY agent
                # on the same task (delegated/wrapped tasks need this — the
                # executor may differ from the original attestation creator).
                # Only enforce agent match for agent-scoped attestations
                # (no task_id on the row).
                row_task = row.get("task_id") or ""
                if not (
                    task_id
                    and row_task
                    and await _task_ids_equal(project_id, task_id, row_task)
                ):
                    return (
                        False,
                        f"Attestation agent mismatch: {aid} "
                        f"(expected {expected_agent_id}, "
                        f"got {row.get('agent_id') or ''})",
                    )
            bind_ok, bind_err = await check_attestation_reuse_binding(
                project_id,
                row,
                expected_task_id=task_id,
                expected_agent_id=expected_agent_id,
            )
            if not bind_ok:
                return False, bind_err
            if not row.get("stdout_hash"):
                return False, f"Attestation missing stdout_hash: {aid}"
            # visual_check / test_run / browse_e2e with exit≠0 must NOT unlock
            # gates (failed runs are still recorded for audit — TEST6 P0-3).
            if kind in (VISUAL_CHECK_KIND, "test_run", BROWSE_E2E_KIND, CODE_AUDIT_KIND):
                ec = row.get("exit_code")
                if ec is not None and int(ec) != 0:
                    return (
                        False,
                        f"{kind} {aid} has exit_code={ec}; "
                        f"only pass (exit_code=0) unlocks submit/approve",
                    )
            seen_kinds.add(kind)
            if report is not None:
                report["givenKinds"] = sorted(seen_kinds)

        # ALL required kinds must be present (AND), not just any one (OR).
        # P2-4：这是**唯一**硬判 —— surplus 已被忽略（上面 continue），
        # 不再有「多给也拒」的第二道判据。
        if kinds_ok is not None and not kinds_ok.issubset(seen_kinds):
            missing = sorted(kinds_ok - seen_kinds)
            # P2-4：把被忽略的 surplus 拼进失败文案 —— 否则「id 都给了却缺
            # kind」会显示 `got none`，读者以为 id 丢了（review/api/acceptance
            # 三个入口不传 report，只拿得到这个字符串）。
            _ign = f" (ignored surplus kinds: {sorted(ignored_kinds)})" if ignored_kinds else ""
            return (
                False,
                f"Missing required attestation kind(s) {missing}; "
                f"got {sorted(seen_kinds) or 'none'}{_ign}",
            )
        return True, ""

    async def find_recent_for_agent(
        self,
        project_id: str,
        *,
        agent_id: str,
        task_id: str | None = None,
        kinds: list[str] | frozenset[str] | None = None,
        max_age_ms: int | None = None,
        limit: int = 8,
    ) -> list[str]:
        """Return recent valid attestation ids for auto-attach on submit_task.

        Prefers rows matching task_id; falls back to agent-scoped attestations
        with null/empty task_id. Excludes waiver kind.
        """
        await self.ensure_schema(project_id)
        try:
            conn = await _conn(project_id)
        except ProjectDbError:
            return []
        now = int(time.time() * 1000)
        max_age = max_age_ms or int(
            getattr(settings, "attestation_max_age_ms", None) or DEFAULT_MAX_AGE_MS
        )
        min_created = now - max_age
        kinds_list = list(kinds) if kinds else None
        params: list[Any] = [project_id, agent_id, WAIVER_KIND, now, min_created]
        kind_clause = ""
        if kinds_list:
            placeholders = ", ".join("?" * len(kinds_list))
            kind_clause = f" AND kind IN ({placeholders})"
            params.extend(kinds_list)
        params.append(limit)
        cur = await conn.execute(
            "SELECT id, task_id, kind, created_at, exit_code FROM tool_attestations "
            "WHERE project_id = ? AND agent_id = ? AND kind != ? "
            "AND (expires_at IS NULL OR expires_at > ?) "
            f"AND created_at >= ?{kind_clause} "
            "AND stdout_hash IS NOT NULL AND TRIM(stdout_hash) != '' "
            "AND (exit_code IS NULL OR exit_code = 0) "
            "ORDER BY created_at DESC LIMIT ?",
            params,
        )
        rows = await cur.fetchall()
        await cur.close()
        if not rows:
            return []
        # Normalize task_id so legacy short-id rows and canonical storage both
        # match the (possibly dotted/short) caller reference. canonical_task_id
        # returns the raw ref unchanged for non-UUID ids (e.g. "task-1"), so we
        # always dash-strip/lowercase the result — otherwise a dashed non-UUID
        # ref would never equal its own normalized row task_id.
        canonical_tid = (
            _norm_task_ref(
                (await canonical_task_id(project_id, task_id)) or task_id
            )
            if task_id
            else None
        )
        matched: list[str] = []
        fallback: list[str] = []
        for r in rows:
            rid = r["id"]
            tid = r["task_id"] or ""
            if canonical_tid and _norm_task_ref(tid) == canonical_tid:
                matched.append(rid)
            elif not tid:
                fallback.append(rid)
            elif not task_id:
                matched.append(rid)
        return (matched or fallback)[: max(1, min(limit, 4))]


def is_test_command(cmd: str) -> bool:
    """True if command looks like a test runner invocation."""
    if not cmd or not str(cmd).strip():
        return False
    return bool(_TEST_COMMAND_RE.search(str(cmd)))


def hash_stdout(s: str) -> str:
    """SHA-256 hex truncated to 16 chars."""
    return hashlib.sha256((s or "").encode("utf-8")).hexdigest()[:16]


def screenshot_path_from_artifact_hashes(
    raw: str | dict | list | None,
) -> str | None:
    """Extract ``screenshot_path`` from ``tool_attestations.artifact_hashes``.

    The column is existing JSON (file-hash dicts, lists, or a string dump).
    Screenshot abs paths are stored as a sibling ``screenshot_path`` key —
    no extra column. Returns None when missing or unparseable.
    """
    data: Any = raw
    if data is None or data == "":
        return None
    if isinstance(data, (bytes, bytearray)):
        try:
            data = data.decode("utf-8")
        except UnicodeDecodeError:
            return None
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except (json.JSONDecodeError, TypeError):
            return None
    if not isinstance(data, dict):
        return None
    path = data.get("screenshot_path") or data.get("screenshotPath")
    if path is None:
        return None
    s = str(path).strip()
    return s or None


# ── Attestation waiver（coordinator 豁免通道）────────────────────
#
# 背景（井字棋实测 #2）：attestation 门禁为 UI/browse 任务设计，纯 CLI 任务
# 没有可 browse 的界面，bash 验证脚本又不一定命中 is_test_command → submit
# 被硬拒。CEO 在 charter 里"口头豁免"无效——工具层不读 charter。
# 这里提供正式的豁免通道：coordinator 显式 waive（落库、可审计、24h 过期），
# 保留硬闸门的防假装完成功能，同时给 CLI/脚本类任务一个留痕出口。

WAIVER_KIND = "waiver"
# 审计 epic P0-3：waiver 按原因分流。
WAIVER_KIND_QUALITY = "quality"          # 真实质量类豁免（默认）
WAIVER_KIND_TOOL_FAILURE = "tool_failure"  # 工具/上游失败类豁免


def normalize_waiver_kind(raw: str | None) -> str:
    """waiver 原因类归一化：仅精确 "tool_failure" 归 tool_failure，余归 quality。

    历史行 / 未知值一律按 quality（旧连坐语义）处理——分流只放行显式声明的
    工具失败类，默认收紧。
    """
    return (
        WAIVER_KIND_TOOL_FAILURE
        if str(raw or "").strip() == WAIVER_KIND_TOOL_FAILURE
        else WAIVER_KIND_QUALITY
    )


DOC_REVIEW_KIND = "doc_review"
# Pixel-grounded UI assertion (assert_visual). Path-only screenshots do not count.
VISUAL_CHECK_KIND = "visual_check"
# Issued by browse tool on successful CLI runs (including screenshot).
BROWSE_E2E_KIND = "browse_e2e"

CODE_AUDIT_KIND = "code_audit"

# ── attestation_impossible（结构化事实位，报告 Layer 6 第 4 行）──────────
#
# 报告判据：「凭证在物理上无法签发」与「质量不够所以豁免」是两件事，却共用
# waive_attestation 一个入口 —— 豁免一旦发生就不留结构性事实位，下一个人读到
# 的是「CEO 关了闸」。此处把前者做成**平台自己检测、由门禁自己消化**的事实：
# 命中时门禁不再要求该 kind，也不再教人手动豁免。
#
# 事实落点：tool_attestations 表的一种 kind（"attestation_impossible"）。
# 结构化字段按既有标记约定写进 command_or_url（同 [verdict=...]），完整
# JSON 写 stdout；同一事实另盖进 tasks.evidence（key 见
# ATTESTATION_IMPOSSIBLE_EVIDENCE_KEY）。两处均可事后审计。
ATTESTATION_IMPOSSIBLE_KIND = "attestation_impossible"
# reason 枚举（当前唯一值）：tool_limited = 工具/物理限制导致结构上无法签发，
# 既不是质量问题，也不是人为豁免。
ATTESTATION_IMPOSSIBLE_REASON_TOOL_LIMITED = "tool_limited"
ATTESTATION_IMPOSSIBLE_EVIDENCE_KEY = "attestation_impossible"

# ── code_audit_soft_fail（持久软失败事实位，F1 同构修复）────────────────
#
# Layer 6 第 4 行安全修复的**另一半**。approve/HTTP 侧的
# ``drop_code_audit_kind_if_soft`` 原先还信任 ``evidence["code_audit_soft_fail"]``
# ——而 HTTP 路径的 evidence 是**客户端原文**，任何调用方自带
# ``{"code_audit_soft_fail": {"reason": "llm_failed"}}`` 即可跳过 code_audit 门。
#
# 现与 ``attestation_impossible`` 同构：平台在 submit 判定软失败时**平台签发**
# 一条 ``tool_attestations`` 事实行（:func:`record_code_audit_soft_fail`），
# approve 侧只认这条落库行（:func:`resolve_soft_fail_kind`）。同一条事实也另
# 盖进 ``tasks.evidence``（UI/兼容用），但 evidence **不再是门禁判据**。
# 结构化字段写进 ``command_or_url``：``[reason=<X>] [need=code_audit]``。
CODE_AUDIT_SOFT_FAIL_KIND = "code_audit_soft_fail"
# 软失败 reason 枚举（与 code_audit._SOFT_FAIL_ATTEMPT_REASONS 对齐）——
# 仅记录进事实行供审计，不作为门禁判据（判据是「有没有平台落库行」）。
CODE_AUDIT_SOFT_FAIL_REASONS = frozenset({"llm_failed", "no_model", "no_callback"})

# 返修（rework）时必须退役的「平台门禁放宽事实位」kind 清单（F2）：这些事实
# 只对一个 submit/review 轮次有效——返修后若补了真代码，陈旧事实不得继续让
# code_audit 免检。见 :func:`invalidate_gate_facts`。
GATE_FACT_KINDS: tuple[str, ...] = (
    ATTESTATION_IMPOSSIBLE_KIND,
    CODE_AUDIT_SOFT_FAIL_KIND,
)

# Tag tokens that hard-select docs_only policy (narrow — avoid loose "docs").
_DOCS_TAGS = frozenset({"docs_only", "doc_review"})
_UI_TAGS = frozenset({"ui_browser_e2e", "ui", "e2e", "browser", "module_visual"})
_TEST_TAGS = frozenset({"generic_tests", "tests", "test_run", "unit"})
_AUDIT_TAGS = frozenset({"code_audit"})

# Dispatch/create structured gate → policy_id. Tools refuse if missing.
SUBMIT_GATE_TO_POLICY: dict[str, str] = {
    "docs": "docs_only",
    "unit": "generic_tests",
    "module_visual": "ui_browser_e2e",
    "code_audit": "code_audit",
    "code_audit+module_visual": "code_audit_visual",
    "code_audit+unit": "code_audit_unit",
}

_SUBMIT_GATE_ALIASES = {
    "code_audit+visual": "code_audit+module_visual",
    "audit+visual": "code_audit+module_visual",
    "audit+unit": "code_audit+unit",
    "visual": "module_visual",
}


def normalize_submit_gate(raw: str | None) -> str | None:
    """Return canonical submitGate or None if empty."""
    g = (raw or "").strip().lower().replace(" ", "")
    if not g:
        return None
    g = _SUBMIT_GATE_ALIASES.get(g, g)
    return g


def policy_from_submit_gate(raw: str | None) -> str:
    """Map required submitGate enum to policy_id. Raises ValueError if missing/unknown."""
    g = normalize_submit_gate(raw)
    if not g:
        raise ValueError(
            "submitGate is required. Use one of: "
            + ", ".join(sorted(SUBMIT_GATE_TO_POLICY))
        )
    policy = SUBMIT_GATE_TO_POLICY.get(g)
    if not policy:
        raise ValueError(
            f"unknown submitGate {raw!r}. Use one of: "
            + ", ".join(sorted(SUBMIT_GATE_TO_POLICY))
        )
    return policy


async def create_doc_review(
    project_id: str,
    *,
    agent_id: str,
    task_id: str | None,
    files: list[dict[str, Any]],
    workspace: str,
    commit_hash: str | None = None,
) -> tuple[str, dict[str, Any]]:
    """Create a ``doc_review`` attestation after verifying files on disk.

    Each entry in ``files`` is ``{path, min_lines?}``. Paths are relative to
    ``workspace`` (usually project root / main). Returns ``(attestation_id,
    report)`` where report lists checked paths and content hashes.

    Raises ``ValueError`` if any required file is missing or too short.
    """
    if not files:
        raise ValueError("doc_review requires at least one file entry")
    from pathlib import Path

    root = Path(workspace)
    if not root.is_dir():
        raise ValueError(f"Workspace not found: {workspace}")

    checked: list[dict[str, Any]] = []
    for _i, entry in enumerate(files):
        # P2-1：报错必须**点名第几条**（`files[0].path`）—— 旧的
        # `Unsafe or empty path: ''` 既不说哪条、也不说字段名，agent 无从自纠。
        if not isinstance(entry, dict):
            raise ValueError(f"files[{_i}] 必须是 {{path, minLines?}} 对象：{entry!r}")
        rel = (entry.get("path") or entry.get("file") or "").strip().replace(
            "\\", "/"
        )
        if not rel or rel.startswith("/") or ".." in rel.split("/"):
            # ⚠ 保留原措辞 + **追加**定位：`test_dogfood_p1_fixes.py` 的
            # escape/missing 两条用例按 `Unsafe|escapes|not found` 匹配旧文案
            #（施工单只核了「Unsafe or empty path」一处零 pin，另三处是 pinned）。
            raise ValueError(
                f"Unsafe or empty path: {rel!r} (files[{_i}].path)"
            )
        root_resolved = root.resolve()
        full = (root / rel).resolve()
        try:
            full.relative_to(root_resolved)
        except ValueError as e:
            raise ValueError(
                f"Path escapes workspace: {rel} (files[{_i}].path)"
            ) from e
        if not full.is_file():
            raise ValueError(
                f"File not found on workspace: {rel} (files[{_i}].path)"
            )
        raw = full.read_bytes()
        # Normalize newlines so CRLF/LF checkouts share the same hash (TEST13 P2-3)
        raw_norm = raw.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
        text = raw_norm.decode("utf-8", errors="replace")
        lines = text.count("\n") + (1 if text and not text.endswith("\n") else 0)
        # ⚠ 第二个分支（camelCase）只服务**直调**本函数的调用方 ——
        # 工具路径经 `DocReviewFile.model_dump()` 后键已统一为 `min_lines`，
        # 那条分支在工具路径上永不为真。别当冗余清掉（会打红直调用例）。
        min_lines = entry.get("min_lines") or entry.get("minLines")
        if min_lines is not None and lines < int(min_lines):
            raise ValueError(
                f"{rel}: {lines} lines < min_lines={min_lines} (files[{_i}].path)"
            )
        digest = hashlib.sha256(raw_norm).hexdigest()
        checked.append(
            {
                "path": rel,
                "sha256": digest,
                "bytes": len(raw_norm),
                "lines": lines,
            }
        )

    stdout_blob = json.dumps(
        {"kind": DOC_REVIEW_KIND, "files": checked},
        ensure_ascii=False,
        sort_keys=True,
    )
    att_id = await attestation_service.create(
        project_id,
        agent_id=agent_id,
        kind=DOC_REVIEW_KIND,
        task_id=task_id,
        command_or_url=f"doc_review:{len(checked)} files",
        workspace=workspace,
        commit_hash=commit_hash,
        stdout=stdout_blob,
        artifact_hashes={c["path"]: c["sha256"] for c in checked},
        exit_code=0,
    )
    return att_id, {"files": checked, "attestation_id": att_id}


async def create_waiver(
    project_id: str,
    *,
    task_id: str,
    waived_by: str,
    reason: str,
    ttl_ms: int | None = None,
    kind: str = "quality",
) -> str:
    """Coordinator 豁免某任务的 attestation 门禁。返回 waiver attestation id。

    ``kind`` 按原因分流（审计 epic P0-3）：
      - "quality"（默认）：真实质量类豁免——发起人失审批权（第三方隔离）。
      - "tool_failure"：工具/上游失败类豁免（如审计 LLM 暂态不可用）——
        发起人**保留**审批权（waive.py 按此分流排除名单）。
    """
    reason = (reason or "").strip()
    if not reason:
        raise ValueError("waiver reason is required (auditability)")
    kind_norm = normalize_waiver_kind(kind)
    return await attestation_service.create(
        project_id,
        agent_id=waived_by,
        kind=WAIVER_KIND,
        task_id=task_id,
        command_or_url=f"waive_attestation: {reason[:450]}",
        stdout=reason,  # 只存 hash，作为审计指纹
        ttl_ms=ttl_ms,
        waiver_kind=kind_norm,
    )


async def has_valid_waiver(project_id: str, task_id: str | None) -> bool:
    """任务是否有未过期的 waiver。"""
    return (await get_valid_waiver(project_id, task_id)) is not None


async def get_valid_waiver(
    project_id: str, task_id: str | None
) -> dict[str, Any] | None:
    """Return the latest unexpired waiver row (incl. agent_id), or None."""
    if not task_id:
        return None
    await attestation_service.ensure_schema(project_id)
    try:
        conn = await _conn(project_id)
    except ProjectDbError:
        return None
    # Normalize the lookup key to the same canonical form `create()` stored
    # (full UUID, dash-stripped) so lookups never miss on dotted vs short ids.
    tid = await canonical_task_id(project_id, task_id) or str(task_id)
    now = int(time.time() * 1000)
    cur = await conn.execute(
        "SELECT id, agent_id, task_id, kind, created_at, expires_at, "
        "command_or_url, stdout_hash, waiver_kind "
        "FROM tool_attestations "
        "WHERE project_id = ? AND task_id = ? AND kind = ? "
        "AND (expires_at IS NULL OR expires_at > ?) "
        "ORDER BY created_at DESC LIMIT 1",
        [project_id, tid, WAIVER_KIND, now],
    )
    row = await cur.fetchone()
    await cur.close()
    if not row:
        return None
    keys = row.keys() if hasattr(row, "keys") else []
    return {k: row[k] for k in keys}


async def count_waivers(project_id: str, task_id: str | None) -> int:
    """Total waiver rows ever issued for a task (including expired)."""
    if not task_id:
        return 0
    await attestation_service.ensure_schema(project_id)
    try:
        conn = await _conn(project_id)
    except ProjectDbError:
        return 0
    tid = await canonical_task_id(project_id, task_id) or str(task_id)
    cur = await conn.execute(
        "SELECT COUNT(*) AS c FROM tool_attestations "
        "WHERE project_id = ? AND task_id = ? AND kind = ?",
        [project_id, tid, WAIVER_KIND],
    )
    row = await cur.fetchone()
    await cur.close()
    if not row:
        return 0
    try:
        return int(row["c"] if "c" in row.keys() else 0)
    except Exception:
        return 0


async def invalidate_gate_facts(project_id: str, task_id: str | None) -> int:
    """Retire a task's unexpired platform gate-relaxation facts (set expires_at=now).

    Covers :data:`GATE_FACT_KINDS` （``attestation_impossible`` /
    ``code_audit_soft_fail``）——这些事实是 submit 门禁**自己消化**掉的必需
    kind 的凭据，只对一个 submit/review 轮次有效。

    **F2 修复**：陈旧的 ``attestation_impossible`` 事实会活过返修——先以
    「无 diff」正当落一条事实行，任务被返修、补了真代码，approve 时仍读到旧行
    ⇒ code_audit 继续免检。返修即退役本任务的事实行，新轮次从干净状态开始。

    可观测（不静默删）：只 ``UPDATE expires_at = now``，行保留供审计；退役数
    >0 时落 ``gate_facts_invalidated_on_rework`` 日志。只影响 ``task_id``
    绑定的行，不动其它任务。

    **接线**：由 :func:`invalidate_valid_waivers` 在返修时调用——该函数是
    ``services.tasks.review._force_rework``（两条返修路径的唯一汇聚点）必然
    调用的钩子，因此 tool / HTTP(api/tasks) / verify_merge 等所有返修入口都被
    覆盖；单独另开一个调用点会漏掉非 tool 路径。

    Returns the number of fact rows retired.
    """
    if not task_id:
        return 0
    await attestation_service.ensure_schema(project_id)
    tid = await canonical_task_id(project_id, task_id) or str(task_id)
    now = int(time.time() * 1000)
    placeholders = ", ".join("?" * len(GATE_FACT_KINDS))
    try:
        retired = await _execute_rowcount(
            project_id,
            "UPDATE tool_attestations SET expires_at = ? "
            "WHERE project_id = ? AND task_id = ? "
            f"AND kind IN ({placeholders}) "
            "AND (expires_at IS NULL OR expires_at > ?)",
            [now, project_id, tid, *GATE_FACT_KINDS, now],
        )
    except ProjectDbError:
        return 0
    if retired > 0:
        log.info(
            "gate_facts_invalidated_on_rework",
            project_id=project_id,
            task_id=task_id,
            retired=retired,
            kinds=list(GATE_FACT_KINDS),
        )
    return retired


async def invalidate_valid_waivers(project_id: str, task_id: str | None) -> int:
    """Invalidate all unexpired waivers for a task (set expires_at=now).

    Called on rework so waived_by third-party isolation does not persist
    across review rounds — a new submit/review cycle starts fresh.
    Lifetime count (count_waivers) is preserved for the MAX_WAIVERS_PER_TASK
    cap; only the active waiver is retired. Rows are kept for audit.

    返修同时退役该任务的**平台门禁放宽事实位**（F2，见
    :func:`invalidate_gate_facts`）——它们与 waiver 同属「一次提交/审批轮次」
    的放宽，不得活过返修。挂在本函数上是因为它是返修汇聚点
    (``_force_rework``) 的既有钩子，能覆盖全部返修入口。

    Returns the number of waivers retired (fact rows are reported separately
    via the ``gate_facts_invalidated_on_rework`` log).
    """
    if not task_id:
        return 0
    await attestation_service.ensure_schema(project_id)
    tid = await canonical_task_id(project_id, task_id) or str(task_id)
    now = int(time.time() * 1000)
    try:
        retired = await _execute_rowcount(
            project_id,
            "UPDATE tool_attestations SET expires_at = ? "
            "WHERE project_id = ? AND task_id = ? AND kind = ? "
            "AND (expires_at IS NULL OR expires_at > ?)",
            [now, project_id, tid, WAIVER_KIND, now],
        )
    except ProjectDbError:
        return 0
    if retired > 0:
        log.info(
            "waiver_invalidated_on_rework",
            project_id=project_id,
            task_id=task_id,
            retired=retired,
        )
    # F2：返修退役平台门禁放宽事实位（attestation_impossible /
    # code_audit_soft_fail）。best-effort：失败不改变 waiver 退役结果，但要
    # 留日志（不得静默）。
    try:
        await invalidate_gate_facts(project_id, task_id)
    except Exception as e:  # noqa: BLE001 — 观测面，不阻断返修收尾
        log.warning(
            "gate_fact_invalidate_failed",
            project_id=project_id,
            task_id=task_id,
            error=str(e),
        )
    return retired


async def _worktree_has_no_auditable_diff(worktree: str) -> bool | None:
    """True 仅当能**证明**该 worktree 没有任何可审内容；None = 无法判定。

    证据 = ``git status --porcelain`` 为空（无未提交/未跟踪）**且**
    ``git diff --name-only <base>...HEAD`` 为空（分支相对基准无自有提交，
    即任务已 merge 回基准）。任一 git 探测失败（ok=False）→ None
    （fail-closed，调用方保持原门禁）。
    """
    if not worktree:
        return None
    try:
        from hiveweave.services.git_worktree import _git, _resolve_base_branch
    except Exception:  # noqa: BLE001 — 取不到 git 辅助即不可判
        return None
    try:
        ok_status, status_out = await _git(["status", "--porcelain"], worktree)
    except Exception:  # noqa: BLE001
        return None
    if not ok_status:
        return None
    if (status_out or "").strip():
        return False
    try:
        base = await _resolve_base_branch(worktree)
    except Exception:  # noqa: BLE001
        base = None
    if not base:
        return None
    try:
        ok_diff, diff_out = await _git(
            ["diff", "--name-only", f"{base}...HEAD"], worktree
        )
    except Exception:  # noqa: BLE001
        return None
    if not ok_diff:
        return None
    return not (diff_out or "").strip()


async def detect_attestation_impossible(
    project_id: str,
    agent_id: str,
    task_id: str | None,
    needed: frozenset[str] | None,
) -> dict[str, Any] | None:
    """检测「要求的凭证物理上无法签发」，返回结构化事实，否则 None。

    当前可证的场景：policy 要求 code_audit，但 agent 的 worktree 相对基准
    分支**没有任何 diff**（任务已 merge / 已回到基准）——此时
    request_code_audit 结构上不可能审出内容、发不出 PASS 凭证。这不是
    「质量不够所以豁免」，所以不该走 waive_attestation。

    判定 fail-closed（保守优先）：worktree 无法定位、git 探测失败、
    ``task_id`` 缺失、上一轮同任务的 code_audit 前科（ISSUES 回滚前科 /
    已有 PASS），或**前科查询/比对异常**时一律返回 None —— 保持原门禁与人工
    豁免路径不变。
    """
    if not needed or CODE_AUDIT_KIND not in needed or not agent_id or not task_id:
        return None
    try:
        from hiveweave.services.worktree_review import agent_worktree_path

        worktree = await agent_worktree_path(agent_id)
    except Exception:  # noqa: BLE001
        return None
    if not worktree:
        return None
    no_diff = await _worktree_has_no_auditable_diff(worktree)
    if no_diff is not True:
        return None

    # 前科守卫：同任务上一轮 code_audit 为 ISSUES 时不得自动消化——这正是
    # run_code_audit 空 diff 分支的 ROLLED_BACK 保护，不能借本事实位绕过；
    # 已有 PASS（未过期）时门禁本就不缺该 kind，也不该记一条伪事实。
    #
    # **fail-closed（审计 ②-1 修复）**：查询「前科」或判定同任务时的任何异常
    # 都视为「前科不可判」⇒ 整体 return None（不产生事实位 = 不放行），而
    # 不是把异常当成「无前科」继续放行——后者与 docstring 自称的 fail-closed
    # 相反。``find_latest_attestation_by_kind`` 正常路径查询失败返回 None
    # （不抛），因此走到 except 只可能是真正的意外异常。
    prior = None
    try:
        prior = await find_latest_attestation_by_kind(
            project_id,
            agent_id=agent_id,
            kind=CODE_AUDIT_KIND,
            max_age_ms=DEFAULT_MAX_AGE_MS,
        )
        if prior is not None:
            same_task = await _task_ids_equal(
                project_id, task_id, prior.get("task_id")
            )
            if same_task and parse_audit_verdict(prior) in ("ISSUES", "PASS"):
                return None
    except Exception:  # noqa: BLE001 — 前科不可判即不放行（fail-closed）
        return None

    return {
        "reason": ATTESTATION_IMPOSSIBLE_REASON_TOOL_LIMITED,
        "need": CODE_AUDIT_KIND,
        "detail": "no_auditable_diff",
        "detected_at": int(time.time() * 1000),
    }


async def record_attestation_impossible(
    project_id: str,
    *,
    agent_id: str,
    task_id: str,
    info: dict[str, Any],
) -> str:
    """把「凭证物理无法签发」写成 tool_attestations 事实行（平台签发、可审计）。

    结构化字段按标记约定写进 ``command_or_url``，完整 JSON 写 stdout；
    审计查询：``SELECT * FROM tool_attestations WHERE
    kind='attestation_impossible'``（谁 / 何时 / 何任务 / 何原因 / 由谁消化）。
    exit_code 留 NULL —— 这行不是执行结论（既非 PASS 也非 FAIL），不应被
    任何执行凭证校验当成通过凭证。
    """
    reason = str(
        info.get("reason") or ATTESTATION_IMPOSSIBLE_REASON_TOOL_LIMITED
    )
    need = str(info.get("need") or CODE_AUDIT_KIND)
    detail = str(info.get("detail") or "")
    payload = json.dumps(
        {
            "kind": ATTESTATION_IMPOSSIBLE_KIND,
            "reason": reason,
            "need": need,
            "detail": detail,
            "task_id": task_id,
            "agent_id": agent_id,
            "detected_at": info.get("detected_at"),
            "consumed_by": "submit_gate",
        },
        ensure_ascii=False,
        sort_keys=True,
    )
    return await attestation_service.create(
        project_id,
        agent_id=agent_id,
        kind=ATTESTATION_IMPOSSIBLE_KIND,
        task_id=task_id,
        command_or_url=f"[reason={reason}] [need={need}] [detail={detail}]",
        stdout=payload,
        exit_code=None,
    )


async def _get_latest_fact(
    project_id: str, task_id: str | None, kind: str
) -> dict[str, Any] | None:
    """最近一条未过期的平台事实行（按 *kind*），读不到 → None。

    内部复用（``get_attestation_impossible`` / ``get_code_audit_soft_fail``）。
    本身**不作放行判定** —— 消费方 ``resolve_*_kind`` 才把 None 解释为
    「拿不到事实 ⇒ 不放行」（fail-closed 方向）。
    """
    if not task_id:
        return None
    await attestation_service.ensure_schema(project_id)
    try:
        conn = await _conn(project_id)
    except ProjectDbError:
        return None
    tid = await canonical_task_id(project_id, task_id) or str(task_id)
    now = int(time.time() * 1000)
    cur = await conn.execute(
        "SELECT id, agent_id, task_id, command_or_url, created_at, expires_at "
        "FROM tool_attestations "
        "WHERE project_id = ? AND task_id = ? AND kind = ? "
        "AND (expires_at IS NULL OR expires_at > ?) "
        "ORDER BY created_at DESC LIMIT 1",
        [project_id, tid, kind, now],
    )
    row = await cur.fetchone()
    await cur.close()
    if not row:
        return None
    keys = row.keys() if hasattr(row, "keys") else []
    return {k: row[k] for k in keys}


async def get_attestation_impossible(
    project_id: str, task_id: str | None
) -> dict[str, Any] | None:
    """读取本任务已落库的 attestation_impossible 事实（可观测 / 审计用）。

    只读，查询失败 → None。返回最近一条未过期事实行的关键列。

    **fail-open 方向说明（勿误判为缺陷）**：本函数在查询失败时返回 None，是
    「读不到」的中性表达——它本身不作放行/拦截判定。它的**放行判据**消费方
    ``resolve_impossible_kind`` 恰好把 None 解释为「拿不到事实 ⇒ 不放行」，
    对门禁是正确的 fail-closed 方向。不要把这里的 fail-open 改成抛异常或
    「查不到就放行」。反过来，任何**直接**基于本函数返回值放行的新代码都须
    自证拿到的是平台落库行。
    """
    return await _get_latest_fact(project_id, task_id, ATTESTATION_IMPOSSIBLE_KIND)


async def get_code_audit_soft_fail(
    project_id: str, task_id: str | None
) -> dict[str, Any] | None:
    """读取本任务已落库的 code_audit 软失败事实（可观测 / 审计用）。

    与 :func:`get_attestation_impossible` 同向：只读、查询失败 → None；
    None 是「读不到」的中性表达，放行判定在 :func:`resolve_soft_fail_kind`。
    """
    return await _get_latest_fact(project_id, task_id, CODE_AUDIT_SOFT_FAIL_KIND)


async def record_code_audit_soft_fail(
    project_id: str,
    *,
    agent_id: str,
    task_id: str,
    reason: str,
) -> str:
    """把「平台判定的 code_audit 软失败」写成 tool_attestations 事实行。

    镜像 :func:`record_attestation_impossible`：由**平台**（submit 门禁，判据
    是进程内审计尝试记录，非客户端输入）签发；结构化字段写进
    ``command_or_url``（``[reason=<X>] [need=code_audit]``），完整 JSON 写
    stdout。approve 侧由 :func:`resolve_soft_fail_kind` 服务端复核该行。

    exit_code 留 NULL —— 这行不是执行结论（既非 PASS 也非 FAIL），不应被任何
    执行凭证校验当成通过凭证。

    审计查询：``SELECT * FROM tool_attestations WHERE
    kind='code_audit_soft_fail'``（谁 / 何时 / 何任务 / 何原因）。
    """
    r = str(reason or "").strip() or "llm_failed"
    payload = json.dumps(
        {
            "kind": CODE_AUDIT_SOFT_FAIL_KIND,
            "reason": r,
            "need": CODE_AUDIT_KIND,
            "task_id": task_id,
            "agent_id": agent_id,
            "consumed_by": "submit_gate",
        },
        ensure_ascii=False,
        sort_keys=True,
    )
    return await attestation_service.create(
        project_id,
        agent_id=agent_id,
        kind=CODE_AUDIT_SOFT_FAIL_KIND,
        task_id=task_id,
        command_or_url=f"[reason={r}] [need={CODE_AUDIT_KIND}]",
        stdout=payload,
        exit_code=None,
    )


def evidence_has_attestation_impossible(evidence: dict | None) -> bool:
    """True 当 evidence 带着「凭证物理无法签发」事实位。

    ⚠️ ``evidence`` 可能是客户端原文（HTTP submit body），**不得**作为门禁
    放行判据；门禁侧改用 :func:`resolve_impossible_kind` 做服务端复核。
    """
    if not isinstance(evidence, dict):
        return False
    stamp = evidence.get(ATTESTATION_IMPOSSIBLE_EVIDENCE_KEY)
    if not isinstance(stamp, dict):
        return False
    return bool(str(stamp.get("need") or "").strip())


def drop_impossible_attestation_kinds(
    needed: frozenset[str] | None, evidence: dict | None
) -> tuple[frozenset[str] | None, bool]:
    """**仅解析** evidence 里的 attestation_impossible 事实位（非门禁判据）。

    返回 ``(needed, dropped)``；无事实位 / need 不在 needed 里则原样返回。

    ⚠️ 安全警示（Layer 6 第 4 行安全修复）：``evidence`` 在 HTTP 路径是
    **客户端原文**（``api/tasks.py`` 的 ``TaskSubmit.evidence``），任何能调
    submit/approve 的调用方都能伪造 ``{"attestation_impossible":
    {"need": "code_audit"}}`` 骗过门禁。因此本函数**不得**再作为任何门禁的
    放行判据使用——门禁侧一律改走服务端复核 :func:`resolve_impossible_kind`
    （读 ``tool_attestations`` 平台落库行）。此处保留为纯解析工具（含回归
    测试的可观测面），不参与放行。
    """
    if not needed or evidence is None or not evidence_has_attestation_impossible(evidence):
        return needed, False
    stamp = evidence.get(ATTESTATION_IMPOSSIBLE_EVIDENCE_KEY) or {}
    need = str(stamp.get("need") or "").strip()
    if not need or need not in needed:
        return needed, False
    return frozenset(k for k in needed if k != need), True


# 平台事实行写进 ``command_or_url`` 的 ``[need=<kind>]`` 标记（同
# [verdict=...] / [reason=...] 约定）。attestation_impossible 与
# code_audit_soft_fail 两种事实行共用同一标记格式。
_FACT_NEED_RE = re.compile(r"\[need=([^\]]+)\]")


async def _resolve_fact_need(
    project_id: str, task_id: str | None, kind: str
) -> str | None:
    """从平台落库事实行（*kind*）的 ``[need=<kind>]`` 解析出 need。

    解析不出 / 无行 / 查询失败 ⇒ None。**fail-closed（放行判据方向）**：
    None 一律表示「不剔除、保持原门禁」。本函数是「能否剔除某必需 kind」的
    唯一判据来源，禁止把 None 当成已放行。
    """
    if not task_id:
        return None
    try:
        row = await _get_latest_fact(project_id, task_id, kind)
    except Exception:  # noqa: BLE001 — 拿不到事实即不放行（fail-closed）
        return None
    if not row:
        return None
    m = _FACT_NEED_RE.search(str(row.get("command_or_url") or ""))
    if not m:
        return None
    need = m.group(1).strip()
    return need or None


async def resolve_impossible_kind(
    project_id: str, task_id: str | None
) -> str | None:
    """服务端复核：本任务是否已有平台落库的「某 kind 物理无法签发」事实。

    读 :func:`get_attestation_impossible`（``tool_attestations`` 事实行，由
    submit 门禁的 :func:`record_attestation_impossible` **平台签发**），从该行
    ``command_or_url`` 的 ``[need=<kind>]`` 解析出 kind 返回；解析不出 /
    无行 / 查询失败 ⇒ ``None``。

    **fail-closed（放行判据方向）**：本函数是「能否剔除某必需 kind」的**唯一
    判据**，所以「查不到就不放行」——``None`` 一律表示**不剔除、保持原门禁**。
    ``get_attestation_impossible`` 查询失败返回 None（同一方向），对 *观测*
    是中性表达，在这里恰好构成正确的 fail-closed：拿不到平台事实 = 不放行。
    这不是缺陷，禁止改成「查不到就当作已放行」。
    """
    return await _resolve_fact_need(
        project_id, task_id, ATTESTATION_IMPOSSIBLE_KIND
    )


async def resolve_soft_fail_kind(
    project_id: str, task_id: str | None
) -> str | None:
    """服务端复核：本任务是否已有平台签发的 code_audit 软失败事实行。

    读 :func:`get_code_audit_soft_fail`（``tool_attestations`` 事实行，由
    submit 门禁的 :func:`record_code_audit_soft_fail` **平台签发** —— 判据是
    进程内审计尝试记录，非客户端输入），从 ``command_or_url`` 的
    ``[need=<kind>]`` 解析出 kind 返回；解析不出 / 无行 / 查询失败 ⇒ ``None``。

    **fail-closed**：``None`` = 不剔除、保持原门禁。调用方
    （``drop_code_audit_kind_if_soft``）还要求返回值**恰等于** ``CODE_AUDIT_KIND``
    才剔除（F3：不把「剔哪个 kind」交给行内容）。
    """
    return await _resolve_fact_need(
        project_id, task_id, CODE_AUDIT_SOFT_FAIL_KIND
    )


# Max waiver rows per task (lifetime). Escape hatch must stay narrower than
# the front door (TEST6 P0-2: 9/9 approves via waive).
MAX_WAIVERS_PER_TASK = 2

# Execution evidence kinds that may unlock a waiver (not read_file / free text).
WAIVER_EVIDENCE_KINDS = frozenset(
    {"test_run", BROWSE_E2E_KIND, VISUAL_CHECK_KIND, DOC_REVIEW_KIND}
)


async def find_core_interaction_attestation(
    project_id: str,
    task_id: str,
    agent_id: str | None = None,
    *,
    max_age_ms: int | None = None,
) -> str | None:
    """Return a fresh browse_e2e attestation id tagged core_interaction=1.

    TEST6 P0-1: UI VERIFY gate must consume attestation, not only a boolean.
    Marker lives in command_or_url as ``[core_interaction=1]`` (see browse_tools).
    """
    if not task_id:
        return None
    await attestation_service.ensure_schema(project_id)
    try:
        conn = await _conn(project_id)
    except ProjectDbError:
        return None
    now = int(time.time() * 1000)
    max_age = max_age_ms or int(
        getattr(settings, "attestation_max_age_ms", None) or DEFAULT_MAX_AGE_MS
    )
    min_created = now - max_age
    # Canonicalize so we match the (now canonical) stored task_id; also try the
    # raw reference for legacy short-id rows.
    canonical_tid = await canonical_task_id(project_id, task_id) or task_id
    refs = [canonical_tid, _norm_task_ref(task_id)]
    agent_clause = ""
    params: list[Any] = [
        project_id,
        *refs,
        BROWSE_E2E_KIND,
        now,
        min_created,
        "%[core_interaction=1]%",
    ]
    if agent_id:
        agent_clause = "AND agent_id = ? "
        params.append(agent_id)
    task_clause = " AND task_id IN ({}) ".format(
        ",".join("?" for _ in refs)
    )
    cur = await conn.execute(
        "SELECT id FROM tool_attestations "
        "WHERE project_id = ? "
        f"{task_clause}"
        "AND kind = ? "
        "AND (expires_at IS NULL OR expires_at > ?) "
        "AND created_at >= ? "
        "AND command_or_url LIKE ? "
        f"{agent_clause}"
        "ORDER BY created_at DESC LIMIT 1",
        params,
    )
    row = await cur.fetchone()
    await cur.close()
    if not row:
        return None
    return str(row["id"] if "id" in row.keys() else "") or None


def count_reported_test_failures(test_output: str | None) -> int | None:
    """Parse machine test-runner failure counts from stdout (not NL intent).

    Recognizes vitest/jest/pytest common ``N failed`` / ``failed=N`` forms.
    Returns None when no failure counter is present.

    When multiple counters appear (e.g. ``Suites: 0 failed`` then
    ``Tests: 3 failed``), take the **max** — first-match would under-count
    and skip the VERIFY failuresAcknowledged gate.
    """
    import re

    text = test_output or ""
    if not text.strip():
        return None
    counts: list[int] = []
    for pat in (
        r"\b(\d+)\s+failed\b",
        r"=+\s*(\d+)\s+failed\b",
        r"\b(?:failed|failures)\s*[:=]\s*(\d+)\b",
    ):
        for m in re.finditer(pat, text, re.IGNORECASE):
            counts.append(int(m.group(1)))
    if not counts:
        return None
    return max(counts)


MAX_FAILURE_ACKS_REQUIRED = 20


def required_failure_acks(fail_n: int) -> int:
    """How many failuresAcknowledged entries VERIFY submit must supply."""
    return min(max(0, int(fail_n)), MAX_FAILURE_ACKS_REQUIRED)


def resolve_task_policy(
    title: str | None = None,
    tags: list[str] | None = None,
    description: str | None = None,
) -> str:
    """Infer attestation policy from **structured tags** (not free-text title).

    Returns: ``ui_browser_e2e`` | ``docs_only`` | ``generic_tests`` |
    ``coordinator_review``.

    Language-agnostic: only tag tokens select a policy. Free-text title /
    description are ignored for gating (HARD RULE: no NL intent scrape).
    """
    del title, description  # unused — keep signature for call-site compat
    tags_l = {str(t).strip().lower() for t in (tags or []) if t}
    if tags_l & _DOCS_TAGS:
        return "docs_only"
    audit = bool(tags_l & _AUDIT_TAGS)
    ui = bool(tags_l & _UI_TAGS)
    tests = bool(tags_l & _TEST_TAGS)
    if audit and ui:
        return "code_audit_visual"
    if audit and tests:
        return "code_audit_unit"
    if audit:
        return "code_audit"
    if ui:
        return "ui_browser_e2e"
    if tests:
        return "generic_tests"
    return "coordinator_review"


POLICY_REQUIRED_KINDS: dict[str, frozenset[str] | None] = {
    # Document VERIFY/spec tasks: machine-checkable file presence + hash
    "docs_only": frozenset({DOC_REVIEW_KIND}),
    # UI: live browse evidence. Screenshots inject into chat; visual_check /
    # assert_visual is optional stamp, not a seeing ritual.
    "ui_browser_e2e": frozenset({BROWSE_E2E_KIND}),
    # unit submitGate: leaf must hang a passing test_run (not mid-level 取证)
    "generic_tests": frozenset({"test_run"}),
    "coordinator_review": None,
    "code_audit": frozenset({CODE_AUDIT_KIND}),
    "code_audit_visual": frozenset(
        {CODE_AUDIT_KIND, BROWSE_E2E_KIND}
    ),
    "code_audit_unit": frozenset({CODE_AUDIT_KIND, "test_run"}),
}


def ledger_policy_id(task: dict[str, Any], *, tags: list | None = None) -> str:
    """Policy from the task row only — ignore hung ``evidence.policy_id``."""
    pid = str(task.get("policy_id") or "").strip()
    if pid:
        return pid
    raw_tags = tags
    if raw_tags is None:
        raw_tags = task.get("tags") or []
        if isinstance(raw_tags, str):
            try:
                raw_tags = json.loads(raw_tags)
            except Exception:
                raw_tags = []
    return resolve_task_policy(
        title=task.get("title") or "",
        tags=raw_tags if isinstance(raw_tags, list) else [],
        description=task.get("description") or "",
    )


def required_attestation_kinds(policy_id: str) -> frozenset[str] | None:
    """Kinds required at submit/approve for ``policy_id``, or None (soft).

    Unknown ``policy_id`` fail-closes (non-empty impossible kind) so a forged
    or stale id cannot skip the gate. Empty/missing still falls through via
    ``ledger_policy_id`` → ``resolve_task_policy``.
    """
    if not policy_id:
        return None
    if policy_id not in POLICY_REQUIRED_KINDS:
        return frozenset({"_unknown_policy"})
    return POLICY_REQUIRED_KINDS[policy_id]


def policy_required_kinds_label(policy_id: str) -> str:
    """T4.3: policy → 人可读的「提交时所需证据 kind」清单标签。

    供 ``get_tasks`` / ``get_platform_state`` 每行透出（``evidence=``），
    把 submitGate 契约前置到任务列表可见 —— 而不是等提交被拒才看到。
    soft policy（无 kind 要求）返回空串（行上不显示）。
    T42：经 ``strip_code_audit_kind_for_gate`` 与门禁同源 —— flag off 时
    code_audit kind 不是可达契约，标签不得展示。
    """
    from hiveweave.services.code_audit import strip_code_audit_kind_for_gate

    kinds = strip_code_audit_kind_for_gate(
        required_attestation_kinds(policy_id or "")
    )
    if kinds is None:
        return ""
    return ",".join(sorted(kinds))


# ── P0-2: Reviewer-side execution evidence ──────────────────────────────
# The submitter's attestation proves THEY ran tests. The reviewer must
# ALSO execute independently — "12-second approve" without running a single
# command is the root cause of P0-1's CHANGELOG loss going undetected.
REVIEWER_KIND = "test_run"

REVIEWER_REQUIRED_KINDS: dict[str, frozenset[str] | None] = {
    # UI: reviewer (or consume agent) unlocks with ANY one of these —
    # find_reviewer_attestation is OR. Submit-side requires browse_e2e
    # (they drove the browser); visual_check is optional extra.
    # CEO look-only browse does not stamp browse_e2e. Approve stays
    # consume-only because review.py sets reviewer_must_hold from TEST_RUN
    # (CEO has none) — belt if a stamp row still exists.
    "ui_browser_e2e": frozenset(
        {REVIEWER_KIND, BROWSE_E2E_KIND, VISUAL_CHECK_KIND}
    ),
    # Code review: reviewer must personally hold a fresh test_run
    # (P0-1 anti rubber-stamp). Not browse/visual.
    "generic_tests": frozenset({REVIEWER_KIND}),
    "coordinator_review": frozenset({REVIEWER_KIND}),
    # Docs: doc_review by reviewer is sufficient (or waiver)
    "docs_only": None,
    "code_audit": frozenset({CODE_AUDIT_KIND}),
    "code_audit_visual": frozenset(
        {CODE_AUDIT_KIND, BROWSE_E2E_KIND, VISUAL_CHECK_KIND}
    ),
    "code_audit_unit": frozenset({REVIEWER_KIND}),
}


def reviewer_required_kinds(policy_id: str) -> frozenset[str] | None:
    """Kinds the REVIEWER must personally hold to approve, or None (exempt).

    T42/P1-6：与 ``required_attestation_kinds`` / ``submit`` 侧同源，统一经
    ``strip_code_audit_kind_for_gate`` 处理——``submit_audit_gate == 'off'`` 时
    不再因 ``code_audit`` 门卡死 approve（仅留其他必需凭证，全剥空则视作空集豁免）。
    """
    from hiveweave.services.code_audit import strip_code_audit_kind_for_gate

    return strip_code_audit_kind_for_gate(REVIEWER_REQUIRED_KINDS.get(policy_id))


async def ancestor_task_ids(
    project_id: str, task_id: str, *, max_depth: int = 8
) -> list[str]:
    """Walk parent_task_id chain (excluding ``task_id`` itself). Fail-open → []."""
    out: list[str] = []
    seen: set[str] = {str(task_id)}
    cur_id: str | None = str(task_id)
    try:
        from hiveweave.services.task import TaskService

        ts = TaskService()
        for _ in range(max_depth):
            row = await ts.get_task(project_id, cur_id)  # type: ignore[arg-type]
            if not row:
                break
            parent = row.get("parent_task_id")
            if not parent:
                break
            pid = str(parent)
            if pid in seen:
                break
            seen.add(pid)
            out.append(pid)
            cur_id = pid
    except Exception:
        return out
    return out


async def find_reviewer_attestation(
    project_id: str,
    task_id: str,
    reviewer_id: str,
    kinds: frozenset[str],
    *,
    consume_agent_ids: list[str] | None = None,
    extra_task_ids: list[str] | None = None,
    reviewer_must_hold: bool = True,
) -> bool:
    """Check if reviewer (or allowed consume agents) has fresh attestation.

    P0-2: mirrors the submitter gate but for the approving agent.
    Soft unblock (facts): ``consume_agent_ids`` lets CEO/reviewer accept a
    same-task subordinate (typically assignee) fresh successful test_run —
    not a structured next-action command.

    TEST6 audit S1: ``extra_task_ids`` (ancestor chain) expands the match
    set so CEO can consume subordinate evidence bound to a parent task.
    ``reviewer_must_hold=False`` (CEO without TEST_RUN) skips the reviewer's
    own row and only accepts consume agents — CEO's lawful path is review
    of subordinate evidence, not self-produced tests.

    Returns True if at least one valid attestation exists.
    """
    from hiveweave.db import meta as meta_db
    from hiveweave.db.project import ensure_project_db

    ws = await meta_db.get_project_workspace(project_id)
    if not ws:
        return False
    db = await ensure_project_db(ws)
    if not db:
        return False
    now_ms = int(time.time() * 1000)
    agent_ids: list[str] = []
    if reviewer_must_hold:
        agent_ids.append(reviewer_id)
    for aid in consume_agent_ids or []:
        a = str(aid or "").strip()
        if a and a not in agent_ids:
            agent_ids.append(a)
    if not agent_ids:
        return False
    task_ids: list[str] = [str(task_id)]
    for tid in extra_task_ids or []:
        t = str(tid or "").strip()
        if t and t not in task_ids:
            task_ids.append(t)
    try:
        agent_ph = ",".join("?" for _ in agent_ids)
        cur = await db.execute(
            "SELECT kind, exit_code, agent_id, task_id FROM tool_attestations "
            f"WHERE agent_id IN ({agent_ph}) "
            "AND (expires_at IS NULL OR expires_at > ?) "
            "AND kind != 'waiver'",
            [*agent_ids, now_ms],
        )
        _rows = await cur.fetchall()
        await cur.close()
        # Normalize task binding: match by canonical id so legacy rows whose
        # task_id was stored as a short-id prefix still satisfy the gate.
        canonical_task_set: set[str] = set()
        for tid in task_ids:
            c = await canonical_task_id(project_id, tid)
            if c:
                canonical_task_set.add(c)
        for row in _rows:
            kind = row["kind"] if "kind" in row.keys() else ""
            if kind not in kinds:
                continue
            if "exit_code" in row.keys():
                ec = row["exit_code"]
                if ec is not None and int(ec) != 0:
                    continue
            row_task = row["task_id"] if "task_id" in row.keys() else None
            if row_task:
                rc = await canonical_task_id(project_id, row_task)
                if rc and rc not in canonical_task_set:
                    continue
            elif task_ids:
                # Unbound attestation does not satisfy a task-scoped gate.
                continue
            return True
    except Exception:
        pass
    return False


async def list_reviewer_attestations_diag(
    project_id: str,
    reviewer_id: str,
    *,
    kinds: frozenset[str] | None = None,
    limit: int = 8,
) -> list[dict[str, Any]]:
    """Fresh attestations held by reviewer (any task_id) for reject diagnostics.

    TEST6 audit S6: when approve fails on task binding, surface what the
    reviewer actually holds so the mismatch is discoverable in one message.
    """
    from hiveweave.db import meta as meta_db
    from hiveweave.db.project import ensure_project_db

    ws = await meta_db.get_project_workspace(project_id)
    if not ws:
        return []
    db = await ensure_project_db(ws)
    if not db:
        return []
    now_ms = int(time.time() * 1000)
    try:
        cur = await db.execute(
            "SELECT id, kind, task_id, exit_code, created_at FROM tool_attestations "
            "WHERE agent_id = ? "
            "AND (expires_at IS NULL OR expires_at > ?) "
            "AND kind != 'waiver' "
            "ORDER BY created_at DESC LIMIT ?",
            [reviewer_id, now_ms, max(1, int(limit))],
        )
        rows = await cur.fetchall()
        await cur.close()
    except Exception:
        return []
    out: list[dict[str, Any]] = []
    for row in rows or []:
        kind = row["kind"] if "kind" in row.keys() else ""
        if kinds is not None and kind not in kinds:
            continue
        ec = row["exit_code"] if "exit_code" in row.keys() else None
        if ec is not None and int(ec) != 0:
            continue
        out.append({
            "id": row["id"] if "id" in row.keys() else "",
            "kind": kind,
            "task_id": (
                await canonical_task_id(
                    project_id, row["task_id"] if "task_id" in row.keys() else None
                )
                if "task_id" in row.keys() and row["task_id"]
                else None
            ),
        })
    return out


def _task_refs_match(a: str, b: str) -> bool:
    """Dash/case-insensitive equals OR short-id prefix relationship.

    The platform's short id is the 8-char UUID prefix agents copy from
    get_tasks. A legacy attestation row stores exactly that prefix, so a
    naive `_norm_task_ref` equality (full-UUID only) would label a genuinely
    same-task row as ``mismatch`` — the self-contradictory hint the audit
    found. Match when equal or when one is a prefix of the other.
    """
    na = _norm_task_ref(a)
    nb = _norm_task_ref(b)
    if not na or not nb:
        return False
    if na == nb:
        return True
    # short-id prefix relationship (8+ chars each)
    if len(na) >= 8 and len(nb) >= 8:
        return na.startswith(nb) or nb.startswith(na)
    return False


def format_attestation_mismatch_hint(
    held: list[dict[str, Any]], *, target_task_id: str
) -> str:
    """Human-readable mismatch list for approve reject messages."""
    if not held:
        return (
            "You hold no fresh successful attestation (any task). "
            "Consume the assignee's hung attestations for this task, or "
            "review_task(rework) so the leaf can produce the submitGate kinds. "
            "Do not run full-site tests yourself to unlock a leaf gate."
        )
    lines = [
        "You hold fresh attestation(s) that do not match this task:"
    ]
    for h in held[:6]:
        bound = h.get("task_id") or "(unbound)"
        hid = str(h.get("id") or "")
        kind = h.get("kind") or "?"
        match = (
            "MATCH"
            if _task_refs_match(bound, target_task_id)
            else "mismatch"
        )
        lines.append(
            f"  - {kind} id={hid} bound_task={bound} ({match}) "
            "(full ids — copy directly)"
        )
    lines.append(
        f"Target task={target_task_id} — consume assignee evidence "
        f"on this task, or review_task(rework) for the leaf to attach the "
        f"submitGate kinds. Do not re-run tests yourself to unlock approve."
    )
    return "\n".join(lines)


def _task_umbrella_flag(task: dict[str, Any]) -> bool:
    """True when a structured milestoneVerify / milestone_verify flag is set.

    Does not scrape titles. Checks task fields, evidence JSON, and tags.
    """
    if task.get("milestone_verify") or task.get("milestoneVerify"):
        return True
    ev = task.get("evidence") or {}
    if isinstance(ev, str):
        try:
            ev = json.loads(ev)
        except Exception:
            ev = {}
    if isinstance(ev, dict) and (
        ev.get("milestone_verify") or ev.get("milestoneVerify")
    ):
        return True
    tags = task.get("tags") or []
    if isinstance(tags, str):
        try:
            tags = json.loads(tags)
        except Exception:
            tags = []
    if isinstance(tags, list):
        tokens = {str(t).strip().lower().replace("-", "_") for t in tags if t}
        if tokens & {"milestone_verify", "milestoneverify"}:
            return True
    return False


async def _task_has_children(project_id: str, task_id: str | None) -> bool:
    if not task_id:
        return False
    try:
        from hiveweave.services.tasks.db import _query

        rows = await _query(
            project_id,
            "SELECT 1 FROM tasks WHERE parent_task_id = ? "
            "AND COALESCE(is_archived, 0) = 0 LIMIT 1",
            [str(task_id)],
        )
        return bool(rows)
    except Exception:
        return False


async def task_is_umbrella(project_id: str, task: dict[str, Any]) -> bool:
    """Umbrella/parent: structured milestoneVerify flag, or root with children."""
    if _task_umbrella_flag(task):
        return True
    if task.get("parent_task_id"):
        return False
    return await _task_has_children(project_id, task.get("id"))


def should_hint_umbrella_gate(
    policy_id: str,
    needed: frozenset[str] | None,
    err: str,
) -> bool:
    """True when the reject is a leaf code_audit(_unit) gate (or missing audit)."""
    pid = (policy_id or "").strip()
    if pid in ("code_audit_unit", "code_audit", "code_audit_visual"):
        return True
    if needed and CODE_AUDIT_KIND in needed:
        return True
    return "code_audit" in (err or "").lower()


def format_umbrella_gate_hint(policy_id: str, err: str) -> str:
    """≤10-line receipt: parent/milestone path, not leaf code_audit_unit + CEO waive."""
    return (
        f"attestation gate failed ({policy_id}): {err}\n"
        "This is an umbrella/parent (has children) or a milestone QA task.\n"
        "Use submitGate=docs for the package, or dispatch_task(..., "
        "milestoneVerify=true) for MAIN QA.\n"
        "Do not copy a leaf code_audit_unit gate onto the parent.\n"
        "Do not ask CEO for a leaf ticket."
    )


async def check_task_attestations(
    project_id: str,
    task: dict[str, Any],
    attestation_ids: list[str] | None,
    *,
    expected_agent_id: str | None = None,
) -> str | None:
    """Validate attestation_ids against the task policy when kinds are required.

    Returns an error string, or None when the gate passes / is soft.
    """
    tags = task.get("tags") or []
    if isinstance(tags, str):
        try:
            tags = json.loads(tags)
        except Exception:
            tags = []
    evidence = task.get("evidence") or {}
    if isinstance(evidence, str):
        try:
            evidence = json.loads(evidence)
        except Exception:
            evidence = {}
    policy_id = ledger_policy_id(
        task, tags=tags if isinstance(tags, list) else None
    )
    # T42：flag off ⇒ 任务级 submitGate 政策里的 code_audit kind 结构性剥离
    # （与 submit preflight 同源同判据，S19 收口）。
    from hiveweave.services.code_audit import (
        drop_code_audit_kind_if_soft,
        strip_code_audit_kind_for_gate,
    )

    needed = strip_code_audit_kind_for_gate(required_attestation_kinds(policy_id))

    # 报告 Layer 6 第 4 行（安全修复）：此处原先在漏斗之外再用
    # ``drop_impossible_attestation_kinds(needed, evidence)`` 消费「物理无法
    # 签发」事实位，但本函数的 ``evidence`` 取自 ``task.evidence`` —— HTTP
    # ``POST /tasks/{id}/submit`` 会把**客户端原文**（``TaskSubmit.evidence``）
    # 原样写进 task.evidence，故该路径同样可被伪造。现由漏斗内部做服务端
    # 复核（``resolve_impossible_kind`` 读 tool_attestations 平台落库事实行）：
    # 只有库里确有事实行才剔除 kind。evidence 仅继续供 soft-fail 盖章
    # （同类既有缺陷，本次不修）。
    needed, _ = await drop_code_audit_kind_if_soft(
        needed,
        project_id,
        agent_id=expected_agent_id or str(task.get("assignee_id") or "") or None,
        task_id=task.get("id"),
        evidence=evidence if isinstance(evidence, dict) else None,
    )
    if not needed:
        return None
    if await has_valid_waiver(project_id, task.get("id")):
        return None
    aids = list(attestation_ids or [])
    if isinstance(evidence, dict) and not aids:
        aids = list(evidence.get("attestation_ids") or [])
    ok, err = await attestation_service.verify_ids(
        project_id,
        [str(x) for x in aids],
        expected_agent_id=expected_agent_id,
        expected_kinds=needed,
        task_id=task.get("id"),
    )
    if ok:
        return None
    if should_hint_umbrella_gate(policy_id, needed, err) and await task_is_umbrella(
        project_id, task
    ):
        return format_umbrella_gate_hint(policy_id, err)
    return (
        f"attestation gate failed ({policy_id}): {err}. "
        f"For docs_only: call attest_doc_review(taskId, files=[...]) then "
        f"submit/approve with those attestationIds; or coordinator "
        f"waive_attestation as last resort."
    )


async def check_verify_baseline(
    project_id: str,
    task: dict,
    *,
    max_behind: int = 0,
) -> str | None:
    """Hard gate: VERIFY attestations must be on target/main tip.

    TEST6 evening P1-3: reject approve when all fresh attestations for this
    VERIFY task are pinned to a stale commit (personal worktree baseline).

    Returns error string or None if OK / not applicable.
    """
    # TEST19 教训: 不认 agent 自由 tag "verify"。
    # #11: 判定统一走 is_verify_task（读 `kind` 字段，与标题无关）。
    from hiveweave.services.tasks.verify import is_verify_task

    is_verify = is_verify_task(task)
    if not is_verify:
        return None

    ev = task.get("evidence") or {}
    if isinstance(ev, str):
        try:
            ev = json.loads(ev)
        except Exception:
            ev = {}
    if not isinstance(ev, dict):
        ev = {}

    target = str(
        ev.get("target_merge_commit")
        or ev.get("merge_commit")
        or ev.get("merge_commit_hash")
        or ""
    ).strip()

    from hiveweave.services.worktree_review import project_main_workspace
    from hiveweave.services.git_worktree import _git

    main_ws = await project_main_workspace(project_id)
    main_tip = ""
    if main_ws:
        ok, out = await _git(["rev-parse", "HEAD"], main_ws)
        if ok:
            main_tip = (out or "").strip()

    if not target and main_tip:
        target = main_tip
    if not target:
        return None  # no baseline recorded — cannot hard-fail

    tid = str(task.get("id") or "")
    if not tid:
        return None

    await attestation_service.ensure_schema(project_id)
    try:
        conn = await _conn(project_id)
    except ProjectDbError:
        return None
    now = int(time.time() * 1000)
    # `create()` stores task_id in canonical (dash-stripped, lowercase) form;
    # query with the same canonical key so the VERIFY baseline gate never
    # misses on the dotted id the task ledger carries (attestation short-id
    # normalization audit — otherwise this gate is silently disabled).
    canonical_tid = (await canonical_task_id(project_id, tid)) or tid
    cur = await conn.execute(
        "SELECT id, kind, commit_hash, exit_code FROM tool_attestations "
        "WHERE project_id = ? AND task_id = ? "
        "AND kind IN ('test_run', 'browse_e2e', 'visual_check', 'doc_review') "
        "AND (expires_at IS NULL OR expires_at > ?) "
        "AND (exit_code IS NULL OR exit_code = 0) "
        "ORDER BY created_at DESC LIMIT 20",
        [project_id, canonical_tid, now],
    )
    rows = await cur.fetchall()
    await cur.close()
    if not rows:
        return None  # other gates handle missing attestations

    def _short(h: str) -> str:
        return (h or "")[:12]

    accepted: list[str] = []
    stale: list[str] = []
    allowed = {target.lower()}
    if main_tip:
        allowed.add(main_tip.lower())
        # Also accept short prefixes
        allowed.add(main_tip[:12].lower())
    allowed.add(target[:12].lower())

    # Issue #5: scope-aware baseline — the attestation commit may be behind
    # main tip because *unrelated* merges landed (e.g. a frontend merge landed
    # while this VERIFY targets backend). If the diff between the attestation
    # commit and main tip does NOT touch the verification scope (the files the
    # parent task changed), the baseline is still valid — forcing rework would
    # be pure waste. Compute the scope up-front. Extraction failure → empty
    # scope → _diff_touches_scope returns None → caller keeps stale (fail-closed).
    scope_files: set[str] = set()
    parent_id = str(task.get("parent_task_id") or "").strip()
    if parent_id:
        try:
            from hiveweave.services.task import TaskService
            from hiveweave.services.worktree_review import normalize_files_changed

            parent = await TaskService().get_task(project_id, parent_id)
            if parent:
                pev = parent.get("evidence") or {}
                if isinstance(pev, str):
                    try:
                        pev = json.loads(pev)
                    except Exception:
                        pev = {}
                if isinstance(pev, dict):
                    raw = pev.get("files_changed") or pev.get("filesChanged") or []
                    # Guard against a non-list (e.g. a bare str) leaking in —
                    # normalize_files_changed would iterate a str char-by-char
                    # and produce junk single-char scope entries that never
                    # match a diff path → wrongly "untouched". Treat as empty.
                    if isinstance(raw, list):
                        scope_files = set(normalize_files_changed(raw))
        except Exception:
            scope_files = set()

    for row in rows:
        ch = ""
        if hasattr(row, "keys"):
            ch = str(row["commit_hash"] or "").strip()
        else:
            ch = str(row[2] or "").strip()
        if not ch:
            stale.append("(missing commit_hash)")
            continue
        ch_l = ch.lower()
        ok_match = ch_l in allowed or any(
            a.startswith(ch_l) or ch_l.startswith(a) for a in allowed if len(a) >= 7
        )
        # Ancestor window: attestation commit is an ancestor of main tip
        # (verified on an older tip that fast-forwarded) — allow if
        # max_behind permits AND the merge commit is itself an ancestor of
        # the attestation commit (i.e. the test actually ran on code that
        # includes the merge — TEST18 P0-2). Without the target-side check,
        # a pre-merge worktree base (ancestor of main, behind ≤ max_behind)
        # would pass while never having run the merged code.
        if not ok_match and main_ws and main_tip and max_behind >= 0:
            try:
                ok_anc, _ = await _git(
                    ["merge-base", "--is-ancestor", ch, main_tip],
                    main_ws,
                )
                if ok_anc and target:
                    # Tightening: merge commit must be an ancestor of (or
                    # equal to) the attestation commit — attestation ran on
                    # code containing the merge.
                    ok_target_anc, _ = await _git(
                        ["merge-base", "--is-ancestor", target, ch],
                        main_ws,
                    )
                    if not ok_target_anc:
                        stale.append(_short(ch))
                        continue
                if ok_anc:
                    # Count how far behind
                    ok_cnt, cnt_out = await _git(
                        ["rev-list", "--count", f"{ch}..{main_tip}"],
                        main_ws,
                    )
                    behind = int((cnt_out or "0").strip() or "0") if ok_cnt else 999
                    if behind <= max_behind:
                        ok_match = True
                    elif max_behind >= 0:
                        # Issue #5: beyond the distance window — accept only if
                        # the attestation commit → main tip diff does NOT touch
                        # the verification scope (unrelated merges don't force
                        # rework). Fail-open judge → conservative (keep stale).
                        touched = await _diff_touches_scope(
                            main_ws, ch, main_tip, scope_files
                        )
                        if touched is False:
                            ok_match = True
            except Exception:
                pass
        if ok_match:
            accepted.append(_short(ch))
        else:
            stale.append(_short(ch))

    if accepted:
        return None

    return (
        f"Cannot approve VERIFY: attestation baseline stale. "
        f"target_merge_commit={_short(target)} main_tip={_short(main_tip)}; "
        f"attestation commits={stale or ['(none)']}. "
        f"Re-run tests on MAIN (project root) at the current tip, then approve."
    )


# ── code_audit ledger support ────────────────────────────────────────────
# code_audit freshness = "an audit ran recently"（PASS 或 ISSUES 都算已审计）。
# find_recent_for_agent 会过滤 exit_code=0 + 要求 stdout_hash，不适用于
# 审计凭证（ISSUES 审计可能 exit_code!=0）——这里提供按 kind 的专用查询。

_AUDIT_VERDICT_RE = re.compile(
    r"\bverdict\s*[=:]\s*(?:[\"'])?(pass|ok|clean|issues|fail|failed)"
    r"(?:[\"'])?",
    re.IGNORECASE,
)


async def find_latest_attestation_by_kind(
    project_id: str,
    *,
    agent_id: str,
    kind: str,
    max_age_ms: int | None = None,
) -> dict[str, Any] | None:
    """Most recent attestation row of *kind* for *agent_id* (any verdict).

    Unlike ``find_recent_for_agent``, does NOT require exit_code=0 or a
    stdout_hash — audit freshness means "an audit ran recently", and both
    PASS and ISSUES verdicts count as audited. Default freshness window 1h.
    Fail-open: returns None on any lookup failure.
    """
    if not agent_id or not kind:
        return None
    await attestation_service.ensure_schema(project_id)
    try:
        conn = await _conn(project_id)
    except ProjectDbError:
        return None
    now = int(time.time() * 1000)
    max_age = max_age_ms or 60 * 60 * 1000
    cur = await conn.execute(
        "SELECT * FROM tool_attestations "
        "WHERE project_id = ? AND agent_id = ? AND kind = ? "
        "AND created_at >= ? "
        "ORDER BY created_at DESC LIMIT 1",
        [project_id, agent_id, kind, now - max_age],
    )
    row = await cur.fetchone()
    await cur.close()
    return dict(row) if row else None


def parse_audit_verdict(row: dict[str, Any] | None) -> str | None:
    """'PASS' | 'ISSUES' | None from a code_audit attestation row.

    Verdict marker lives in ``command_or_url`` as ``[verdict=PASS|ISSUES]``
    (same marker convention as ``[core_interaction=1]``); falls back to
    ``exit_code`` (0 → PASS, else → ISSUES). None when undeterminable.
    """
    if not row:
        return None
    m = _AUDIT_VERDICT_RE.search(str(row.get("command_or_url") or ""))
    if m:
        return "PASS" if m.group(1).lower() in ("pass", "ok", "clean") else "ISSUES"
    ec = row.get("exit_code")
    if ec is not None:
        try:
            return "PASS" if int(ec) == 0 else "ISSUES"
        except (ValueError, TypeError):
            return None
    return None


attestation_service = AttestationService()
