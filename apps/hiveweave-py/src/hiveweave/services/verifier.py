"""MAIN 临时 Verifier 会话服务（去常驻 qa_lead + 点对点打回闭环）。

职责边界：
- 持久化状态机（per-project DB ``verifier_sessions`` 表）：
  ``verifying`` ↔ ``waiting_author`` → ``passed`` / ``failed`` / ``escalated`` / ``cancelled``
- 瞬态身份与项目级串行锁：同项目同一时刻仅允许 1 个活跃 MAIN Verifier
- 参照系防污染：平台直接从 MAIN 磁盘读取原始 spec 锚点 + DB 派生 Author Manifest
- 纯状态 PASS 门禁：核验 MAIN 绿灯凭证归属、新鲜度与 HEAD commit 匹配
- 点对点唤醒同步、超时收割（game_time tick）与服务重启恢复（lifespan）
- 终局交付阻断判定（供 ``mark_delivery_complete`` 消费）
"""

from __future__ import annotations

import asyncio
import json
import os
import time
import uuid
from pathlib import Path
from typing import Any

import structlog

from hiveweave.db import meta as meta_db
from hiveweave.db import project as project_db

log = structlog.get_logger(__name__)

# ── 常量与状态枚举 ──────────────────────────────────────────

VERIFIER_AGENT_PREFIX = "verifier-"

ACTIVE_VERIFIER_STATUSES: frozenset[str] = frozenset({
    "verifying",
    "waiting_author",
    "merging",
})
TERMINAL_VERIFIER_STATUSES: frozenset[str] = frozenset({
    "passed",
    "failed",
    "escalated",
    "cancelled",
})
VALID_GATE_KINDS: frozenset[str] = frozenset({
    "auto",
    "unit",
    "module_visual",
})

DEFAULT_MAX_FIX_ROUNDS = 2
MAX_ALLOWED_FIX_ROUNDS = 4
DEFAULT_BOUNCE_TIMEOUT_S = 900  # 15 min

# 交付阻断码（供 tools/misc_tools.py::_delivery_blockers 复用）
POLICY_VERIFIER_IN_FLIGHT = "VERIFIER_IN_FLIGHT"
POLICY_VERIFIER_UNRESOLVED_FAIL = "VERIFIER_UNRESOLVED_FAIL"
POLICY_VERIFIER_REQUIRED = "VERIFIER_REQUIRED"

_SPEC_CANDIDATE_FILES: tuple[str, ...] = (
    "instruction.md",
    "INSTRUCTION.md",
    "REFERENCE.md",
    "SPEC.md",
    "docs/spec.md",
)
_SPEC_PER_FILE_MAX_CHARS = 8_000
_SPEC_TOTAL_MAX_CHARS = 16_000

# ── 进程内唤醒总线（零轮询挂起与瞬间复测恢复）──────────────

_SESSION_WAKE_EVENTS: dict[str, asyncio.Event] = {}
_SESSION_RESUME_PAYLOADS: dict[str, dict[str, Any]] = {}


def make_verifier_agent_id(session_id: str) -> str:
    """为临时 Verifier 生成瞬态身份 ID（不落 agents 表）。"""
    clean = str(session_id or "").replace("-", "").strip()[:12]
    return f"{VERIFIER_AGENT_PREFIX}{clean}"


def is_verifier_agent_id(agent_id: str | None) -> bool:
    """判断 agent_id 是否为 MAIN 临时 Verifier 瞬态身份。"""
    aid = str(agent_id or "").strip()
    return aid.startswith(VERIFIER_AGENT_PREFIX) and len(aid) > len(VERIFIER_AGENT_PREFIX)


def synthetic_verifier_agent(
    agent_id: str,
    project_id: str,
    workspace_path: str | None = None,
) -> dict[str, Any]:
    """构造临时 Verifier 的虚拟 agent 记录（供权限/策略/工具链统一消费）。"""
    return {
        "id": agent_id,
        "project_id": project_id,
        "name": "MAIN Verifier",
        "short_id": agent_id[:12],
        "role": "verifier",
        "role_family": "verifier",
        "permission_type": "verifier",
        "permission_mode": "readonly",
        "status": "active",
        "workspace_path": workspace_path or "",
    }


def get_bounce_timeout_ms() -> int:
    """点对点打回单轮超时（毫秒），默认 15 分钟。"""
    raw = os.getenv("HIVEWEAVE_VERIFIER_BOUNCE_TIMEOUT_S", "").strip()
    if raw:
        try:
            sec = max(30, int(raw))
            return sec * 1000
        except ValueError:
            log.warning(
                "verifier_invalid_bounce_timeout_env",
                raw=raw,
                fallback_s=DEFAULT_BOUNCE_TIMEOUT_S,
            )
    return DEFAULT_BOUNCE_TIMEOUT_S * 1000


def register_wake_waiter(session_id: str) -> asyncio.Event:
    ev = asyncio.Event()
    _SESSION_WAKE_EVENTS[session_id] = ev
    return ev


def signal_session_wake(session_id: str, payload: dict[str, Any]) -> bool:
    """投递唤醒负载并触发运行中 Verifier 的 Event；无活跃 waiter 返回 False。"""
    _SESSION_RESUME_PAYLOADS[session_id] = dict(payload)
    ev = _SESSION_WAKE_EVENTS.get(session_id)
    if ev is not None:
        ev.set()
        return True
    return False


def pop_resume_payload(session_id: str) -> dict[str, Any] | None:
    return _SESSION_RESUME_PAYLOADS.pop(session_id, None)


def clear_wake_waiter(session_id: str) -> None:
    _SESSION_WAKE_EVENTS.pop(session_id, None)
    _SESSION_RESUME_PAYLOADS.pop(session_id, None)


# ── JSON 解码辅助 ──────────────────────────────────────────

def _loads_json(raw: Any, default: Any) -> Any:
    if raw is None:
        return default
    if isinstance(raw, (list, dict)):
        return raw
    try:
        return json.loads(str(raw))
    except (TypeError, ValueError):
        return default


def _hydrate_row(row: dict[str, Any] | None) -> dict[str, Any] | None:
    if not row:
        return None
    d = dict(row)
    d["acceptance_criteria"] = _loads_json(d.get("acceptance_criteria_json"), [])
    d["target_task_ids"] = _loads_json(d.get("target_task_ids_json"), [])
    d["author_manifest"] = _loads_json(d.get("author_manifest_json"), [])
    d["active_bounce"] = _loads_json(d.get("active_bounce_json"), None)
    d["history"] = _loads_json(d.get("history_json"), [])
    d["attestation_ids"] = _loads_json(d.get("attestation_ids_json"), [])
    return d


# ── DB 幂等表保障与读写 ────────────────────────────────────

_VERIFIER_TABLE_DDL = """
CREATE TABLE IF NOT EXISTS verifier_sessions (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL,
    caller_id TEXT NOT NULL,
    job_id TEXT,
    status TEXT NOT NULL,
    gate_kind TEXT NOT NULL DEFAULT 'auto',
    scope TEXT NOT NULL,
    acceptance_criteria_json TEXT,
    target_task_ids_json TEXT,
    author_manifest_json TEXT,
    baseline_commit_sha TEXT,
    verified_commit_sha TEXT,
    round_num INTEGER NOT NULL DEFAULT 0,
    max_fix_rounds INTEGER NOT NULL DEFAULT 2,
    active_author_id TEXT,
    active_bounce_json TEXT,
    history_json TEXT NOT NULL DEFAULT '[]',
    verdict TEXT,
    verdict_summary TEXT,
    attestation_ids_json TEXT,
    bounce_deadline_at INTEGER,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    completed_at INTEGER
)
"""

_VERIFIER_INDEX_DDL = (
    "CREATE INDEX IF NOT EXISTS idx_verifier_sessions_status "
    "ON verifier_sessions(project_id, status, updated_at DESC)"
)


async def ensure_verifier_table(project_id: str) -> None:
    """确保老项目 DB 连接也具备 verifier_sessions 表（幂等）。"""
    await project_db.execute_by_project(project_id, _VERIFIER_TABLE_DDL)
    await project_db.execute_by_project(project_id, _VERIFIER_INDEX_DDL)


async def get_session(project_id: str, session_id: str) -> dict[str, Any] | None:
    await ensure_verifier_table(project_id)
    rows = await project_db.query_by_project(
        project_id,
        "SELECT * FROM verifier_sessions WHERE id = ? LIMIT 1",
        [session_id],
    )
    return _hydrate_row(rows[0]) if rows else None


async def get_active_session(project_id: str) -> dict[str, Any] | None:
    await ensure_verifier_table(project_id)
    rows = await project_db.query_by_project(
        project_id,
        "SELECT * FROM verifier_sessions "
        "WHERE project_id = ? AND status IN ('verifying', 'waiting_author', 'merging') "
        "ORDER BY created_at DESC LIMIT 1",
        [project_id],
    )
    return _hydrate_row(rows[0]) if rows else None


async def get_latest_session(project_id: str) -> dict[str, Any] | None:
    await ensure_verifier_table(project_id)
    rows = await project_db.query_by_project(
        project_id,
        "SELECT * FROM verifier_sessions "
        "WHERE project_id = ? ORDER BY created_at DESC LIMIT 1",
        [project_id],
    )
    return _hydrate_row(rows[0]) if rows else None


async def has_passed_session(project_id: str) -> bool:
    await ensure_verifier_table(project_id)
    rows = await project_db.query_by_project(
        project_id,
        "SELECT 1 AS ok FROM verifier_sessions "
        "WHERE project_id = ? AND status = 'passed' LIMIT 1",
        [project_id],
    )
    return bool(rows)


async def create_session(
    *,
    project_id: str,
    caller_id: str,
    scope: str,
    gate_kind: str = "auto",
    acceptance_criteria: list[str] | None = None,
    target_task_ids: list[str] | None = None,
    author_manifest: list[dict[str, Any]] | None = None,
    baseline_commit_sha: str | None = None,
    max_fix_rounds: int = DEFAULT_MAX_FIX_ROUNDS,
) -> tuple[dict[str, Any] | None, str | None]:
    """原子校验 MAIN 单实例串行锁并创建 verifier_sessions 行。"""
    await ensure_verifier_table(project_id)
    existing = await get_active_session(project_id)
    if existing:
        return None, (
            f"项目当前已有活跃的 MAIN Verifier 会话（session_id={existing['id']}, "
            f"status={existing['status']}, round={existing['round_num']}/"
            f"{existing['max_fix_rounds']}）。MAIN 验收串行执行，请等待当前会话"
            "结束（收到 [VERIFIER PASS/FAIL/ESCALATED]），不要并发启动第二个 Verifier。"
        )

    session_id = str(uuid.uuid4())
    now_ms = int(time.time() * 1000)
    clamped_rounds = max(0, min(int(max_fix_rounds), MAX_ALLOWED_FIX_ROUNDS))
    norm_gate = gate_kind if gate_kind in VALID_GATE_KINDS else "auto"

    await project_db.execute_by_project(
        project_id,
        "INSERT INTO verifier_sessions ("
        "id, project_id, caller_id, job_id, status, gate_kind, scope, "
        "acceptance_criteria_json, target_task_ids_json, author_manifest_json, "
        "baseline_commit_sha, verified_commit_sha, round_num, max_fix_rounds, "
        "active_author_id, active_bounce_json, history_json, verdict, "
        "verdict_summary, attestation_ids_json, bounce_deadline_at, "
        "created_at, updated_at, completed_at"
        ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        [
            session_id,
            project_id,
            caller_id,
            None,
            "verifying",
            norm_gate,
            scope.strip(),
            json.dumps(list(acceptance_criteria or []), ensure_ascii=False),
            json.dumps(list(target_task_ids or []), ensure_ascii=False),
            json.dumps(list(author_manifest or []), ensure_ascii=False),
            baseline_commit_sha,
            None,
            0,
            clamped_rounds,
            None,
            None,
            "[]",
            None,
            None,
            "[]",
            None,
            now_ms,
            now_ms,
            None,
        ],
    )
    created = await get_session(project_id, session_id)
    return created, None


async def set_session_job_id(project_id: str, session_id: str, job_id: str) -> None:
    now_ms = int(time.time() * 1000)
    await project_db.execute_by_project(
        project_id,
        "UPDATE verifier_sessions SET job_id = ?, updated_at = ? WHERE id = ?",
        [job_id, now_ms, session_id],
    )


async def record_bounce(
    project_id: str,
    session_id: str,
    *,
    author_id: str,
    author_name: str,
    bounce_packet: dict[str, Any],
    bounce_deadline_at: int,
) -> dict[str, Any] | None:
    """推进 round_num 并转入 waiting_author。"""
    session = await get_session(project_id, session_id)
    if not session:
        return None
    now_ms = int(time.time() * 1000)
    new_round = int(session.get("round_num") or 0) + 1
    history = list(session.get("history") or [])
    history.append({
        "round": new_round,
        "event": "bounce",
        "author_id": author_id,
        "author_name": author_name,
        "symptoms": str(bounce_packet.get("symptoms") or "")[:400],
        "repro_cmd": str(bounce_packet.get("repro_cmd") or "")[:400],
        "fail_attestation_id": bounce_packet.get("fail_attestation_id") or "",
        "at": now_ms,
    })
    await project_db.execute_by_project(
        project_id,
        "UPDATE verifier_sessions SET "
        "status = 'waiting_author', round_num = ?, active_author_id = ?, "
        "active_bounce_json = ?, history_json = ?, bounce_deadline_at = ?, "
        "updated_at = ? WHERE id = ?",
        [
            new_round,
            author_id,
            json.dumps(bounce_packet, ensure_ascii=False),
            json.dumps(history, ensure_ascii=False),
            bounce_deadline_at,
            now_ms,
            session_id,
        ],
    )
    return await get_session(project_id, session_id)


async def record_author_merge(
    project_id: str,
    session_id: str,
    *,
    author_id: str,
    author_name: str,
    summary: str,
    test_attestation_id: str,
    merge_sha: str | None,
    diff_stat: str,
) -> dict[str, Any] | None:
    """记录作者修复与自动合并结果，并将状态切回 verifying。"""
    session = await get_session(project_id, session_id)
    if not session:
        return None
    now_ms = int(time.time() * 1000)
    history = list(session.get("history") or [])
    history.append({
        "round": int(session.get("round_num") or 0),
        "event": "author_fix_merged",
        "author_id": author_id,
        "author_name": author_name,
        "summary": summary[:600],
        "test_attestation_id": test_attestation_id,
        "merge_sha": merge_sha or "",
        "diff_stat": diff_stat[:600],
        "at": now_ms,
    })
    await project_db.execute_by_project(
        project_id,
        "UPDATE verifier_sessions SET "
        "status = 'verifying', active_author_id = NULL, "
        "active_bounce_json = NULL, bounce_deadline_at = NULL, "
        "history_json = ?, updated_at = ? WHERE id = ?",
        [
            json.dumps(history, ensure_ascii=False),
            now_ms,
            session_id,
        ],
    )
    return await get_session(project_id, session_id)


async def finalize_session(
    project_id: str,
    session_id: str,
    *,
    status: str,
    verdict: str | None,
    summary: str,
    attestation_ids: list[str] | None = None,
    verified_commit_sha: str | None = None,
    extra_history: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """将 verifier session 收口到终态（passed / failed / escalated / cancelled）。"""
    if status not in TERMINAL_VERIFIER_STATUSES:
        raise ValueError(f"invalid terminal verifier status: {status!r}")
    session = await get_session(project_id, session_id)
    if not session:
        return None
    now_ms = int(time.time() * 1000)
    history = list(session.get("history") or [])
    if extra_history:
        history.append({"round": int(session.get("round_num") or 0), **extra_history, "at": now_ms})
    await project_db.execute_by_project(
        project_id,
        "UPDATE verifier_sessions SET "
        "status = ?, verdict = ?, verdict_summary = ?, "
        "attestation_ids_json = ?, verified_commit_sha = ?, "
        "active_author_id = NULL, active_bounce_json = NULL, "
        "bounce_deadline_at = NULL, history_json = ?, "
        "updated_at = ?, completed_at = ? WHERE id = ?",
        [
            status,
            verdict,
            summary[:4000],
            json.dumps(list(attestation_ids or []), ensure_ascii=False),
            verified_commit_sha,
            json.dumps(history, ensure_ascii=False),
            now_ms,
            now_ms,
            session_id,
        ],
    )
    return await get_session(project_id, session_id)


# ── Git / Spec 锚点 / Author Manifest 构建 ─────────────────

async def get_main_head_sha(main_ws: str) -> str | None:
    """通过信任锚 _git 读取 MAIN 当前 HEAD SHA。"""
    if not main_ws:
        return None
    try:
        from hiveweave.services.git_worktree.git_cmd import _git

        ok, out = await _git(["rev-parse", "HEAD"], main_ws, timeout=5)
        if ok and out:
            return out.strip()[:40] or None
    except Exception as e:
        log.debug("verifier_main_head_failed", workspace=main_ws, error=str(e))
    return None


async def get_commit_diff_stat(
    main_ws: str, base_sha: str | None, head_sha: str | None
) -> str:
    """读取两次提交之间的精简 diff --stat（用于复测增量上下文）。"""
    if not main_ws or not base_sha or not head_sha or base_sha == head_sha:
        return ""
    try:
        from hiveweave.services.git_worktree.git_cmd import _git

        ok, out = await _git(
            ["diff", "--stat", f"{base_sha}..{head_sha}"], main_ws, timeout=10
        )
        if ok and out:
            return out.strip()[:1200]
    except Exception as exc:
        log.debug(
            "verifier_commit_diff_stat_failed",
            base_sha=base_sha,
            head_sha=head_sha,
            error=str(exc),
        )
    return ""


async def load_raw_spec_anchors(main_ws: str, project_id: str) -> str:
    """平台直接从 MAIN 读取原始权威规格（禁止只靠实现者/调用方二手转述）。"""
    sections: list[str] = []
    budget = _SPEC_TOTAL_MAX_CHARS

    if main_ws and os.path.isdir(main_ws):
        root = Path(main_ws)
        for rel in _SPEC_CANDIDATE_FILES:
            if budget <= 0:
                break
            fpath = root / rel
            if not fpath.is_file():
                continue
            try:
                raw = fpath.read_text(encoding="utf-8", errors="replace").strip()
            except OSError:
                continue
            if not raw:
                continue
            cap = min(_SPEC_PER_FILE_MAX_CHARS, budget)
            if len(raw) > cap:
                excerpt = (
                    raw[:cap]
                    + f"\n... [truncated; full spec at `{rel}` — use read_file for details]"
                )
            else:
                excerpt = raw
            sections.append(f"### Raw Spec: `{rel}`\n{excerpt}")
            budget -= len(excerpt)

    # 补充项目章程与目标摘要（DB 真值）
    try:
        charter_rows = await project_db.query_by_project(
            project_id,
            "SELECT content FROM agent_charters WHERE project_id = ? "
            "ORDER BY version DESC LIMIT 1",
            [project_id],
        )
        if charter_rows:
            c_row = dict(charter_rows[0])
            if c_row.get("content") and budget > 500:
                c_text = str(c_row["content"]).strip()
                cap = min(2_500, budget)
                sections.append(
                    "### Project Charter (Excerpt)\n"
                    + (c_text[:cap] + ("\n... [truncated]" if len(c_text) > cap else ""))
                )
    except Exception as exc:
        log.warning(
            "verifier_load_charter_anchor_failed",
            project_id=project_id,
            error=str(exc),
        )

    if not sections:
        return (
            "(No instruction.md / REFERENCE.md found on MAIN — inspect `docs/` "
            "and repository files directly with `list_files` / `read_file`.)"
        )
    return "\n\n".join(sections)


async def build_author_manifest(
    project_id: str,
    target_task_ids: list[str] | None = None,
) -> list[dict[str, Any]]:
    """构建当前项目可点对点打回的代码作者清单（含其修改过的文件与任务）。"""
    from hiveweave.services.policy import Capability, has_capability, infer_role_family

    agents = await project_db.query_by_project(
        project_id,
        "SELECT id, name, short_id, role, permission_type, status, workspace_path "
        "FROM agents WHERE project_id = ? AND status = 'active'",
        [project_id],
    )
    by_id: dict[str, dict[str, Any]] = {}
    for raw_a in agents or []:
        a = dict(raw_a)
        if infer_role_family(a) == "ceo":
            continue
        if not has_capability(a, Capability.SOURCE_WRITE):
            continue
        aid = str(a["id"])
        by_id[aid] = {
            "agent_id": aid,
            "short_id": str(a.get("short_id") or ""),
            "name": str(a.get("name") or aid[:8]),
            "role": str(a.get("role") or ""),
            "task_ids": [],
            "task_titles": [],
            "files_changed": [],
        }

    if not by_id:
        return []

    task_rows = await project_db.query_by_project(
        project_id,
        "SELECT id, title, assignee_id, implementer_id, status, evidence "
        "FROM tasks WHERE project_id = ? AND is_archived = 0 "
        "AND status IN ('closed', 'approved', 'verifying', 'submitted', 'running') "
        "ORDER BY updated_at DESC LIMIT 80",
        [project_id],
    )
    target_set = {str(t).strip() for t in (target_task_ids or []) if str(t).strip()}

    for raw_t in task_rows or []:
        t = dict(raw_t)
        tid = str(t.get("id") or "")
        if target_set and tid not in target_set:
            continue
        owner_id = str(t.get("implementer_id") or t.get("assignee_id") or "")
        entry = by_id.get(owner_id)
        if entry is None:
            continue
        if tid and tid not in entry["task_ids"]:
            entry["task_ids"].append(tid)
            entry["task_titles"].append(str(t.get("title") or "")[:80])
        ev = _loads_json(t.get("evidence"), {})
        if isinstance(ev, dict):
            files = ev.get("files_changed") or ev.get("filesChanged") or []
            if isinstance(files, list):
                for f in files:
                    fs = str(f or "").strip()
                    if fs and fs not in entry["files_changed"]:
                        entry["files_changed"].append(fs)

    # 限制每人展示的文件数防提示词膨胀
    manifest = list(by_id.values())
    for item in manifest:
        item["files_changed"] = item["files_changed"][:25]
        item["task_ids"] = item["task_ids"][:10]
        item["task_titles"] = item["task_titles"][:10]
    return manifest


async def resolve_bounce_author(
    project_id: str,
    author_ref: str,
    author_manifest: list[dict[str, Any]] | None = None,
) -> tuple[dict[str, Any] | None, str | None]:
    """按 agent_id / short_id / 花名 解析打回目标，并硬校验其具备 SOURCE_WRITE 且非 CEO。"""
    ref = str(author_ref or "").strip()
    if not ref:
        return None, "verifier_bounce 必须指定 author（花名 / short_id / agent_id）。"

    from hiveweave.services.policy import Capability, has_capability, infer_role_family

    rows = await project_db.query_by_project(
        project_id,
        "SELECT id, name, short_id, role, permission_type, status, workspace_path "
        "FROM agents WHERE project_id = ? AND status = 'active'",
        [project_id],
    )
    ref_l = ref.lower()
    matched: dict[str, Any] | None = None
    for raw_a in rows or []:
        a = dict(raw_a)
        aid = str(a.get("id") or "")
        sid = str(a.get("short_id") or "")
        name = str(a.get("name") or "")
        if ref == aid or ref_l == sid.lower() or ref == name or ref_l == name.lower():
            matched = a
            break
        if len(ref) >= 6 and aid.lower().startswith(ref_l):
            matched = a
            break

    if not matched:
        choices = [
            f"{m.get('name')}({m.get('short_id') or m.get('agent_id', '')[:8]})"
            for m in (author_manifest or [])
        ]
        return None, (
            f"无法解析打回目标 author={ref!r}（未找到活跃成员）。"
            f"可选作者：{', '.join(choices) if choices else '(无活跃代码作者，请 verifier_finish(FAIL) 升级给统筹者)'}"
        )

    if infer_role_family(matched) == "ceo":
        return None, (
            f"拒绝打回给 CEO（{matched.get('name')}）：点对点打回只面向代码实现者；"
            "若需管理决策请调用 verifier_finish(verdict='FAIL') 升级。"
        )
    if not has_capability(matched, Capability.SOURCE_WRITE):
        return None, (
            f"拒绝打回给「{matched.get('name')}」：该角色不具备代码写权限（SOURCE_WRITE）。"
            "请打回给对应的模块工程师，或调用 verifier_finish(verdict='FAIL') 升级。"
        )
    return matched, None


# ── PASS 凭证状态门禁（零文本匹配）──────────────────────────

async def validate_verifier_pass(
    project_id: str,
    *,
    verifier_agent_id: str,
    main_ws: str,
    gate_kind: str,
    attestation_ids: list[str],
) -> tuple[bool, str, str | None]:
    """核验 Verifier 的 PASS 声明是否绑定了当前 MAIN HEAD 的真实绿灯凭证。

    返回 ``(ok, error_or_empty, main_head_sha)``。
    """
    aids = [str(a).strip() for a in (attestation_ids or []) if str(a).strip()]
    if not aids:
        return (
            False,
            "拒绝 PASS：attestationIds 为空。请先在 MAIN 执行真实测试/浏览器验证"
            "拿到绿灯 [attestation_id=...] 后再调用 verifier_finish(verdict='PASS')。",
            None,
        )

    main_head = await get_main_head_sha(main_ws)

    from hiveweave.services.attestation import attestation_service

    await attestation_service.ensure_schema(project_id)
    rows = await project_db.query_by_project(
        project_id,
        f"SELECT id, agent_id, kind, exit_code, commit_hash, workspace, console_errors "
        f"FROM tool_attestations WHERE id IN ({','.join('?' for _ in aids)})",
        aids,
    )
    by_id = {str(r["id"]): dict(r) for r in (rows or [])}
    missing = [a for a in aids if a not in by_id]
    if missing:
        return (
            False,
            f"拒绝 PASS：找不到以下凭证 ID：{missing}。请从本轮工具回执中整段复制真实 attestation_id。",
            main_head,
        )

    valid_kinds: set[str] = set()
    for aid in aids:
        row = by_id[aid]
        kind = str(row.get("kind") or "")
        row_agent = str(row.get("agent_id") or "")
        # 允许本 Verifier 签发的凭证，或平台 smoke 探针凭证
        if row_agent != verifier_agent_id and kind != "service_smoke":
            return (
                False,
                f"拒绝 PASS：凭证 {aid} 归属 {row_agent!r} 而非本 Verifier（{verifier_agent_id}）。"
                "独立验收必须由本 Verifier 在 MAIN 亲自执行取证，不能复用实现者旧凭证。",
                main_head,
            )
        exit_code = row.get("exit_code")
        if exit_code is not None and int(exit_code) != 0:
            return (
                False,
                f"拒绝 PASS：凭证 {aid}（kind={kind}）exit_code={exit_code} 非 0，不是绿灯证据。",
                main_head,
            )
        if kind == "browse_e2e" and int(row.get("console_errors") or 0) > 0:
            return (
                False,
                f"拒绝 PASS：浏览器凭证 {aid} 仍有 {row.get('console_errors')} 条 console/pageerror。",
                main_head,
            )
        # 新鲜度：若 MAIN HEAD 与凭证 commit 均存在，必须命中当前 MAIN HEAD
        row_commit = str(row.get("commit_hash") or "").strip()
        if main_head and row_commit and not (
            main_head.startswith(row_commit) or row_commit.startswith(main_head)
        ):
            return (
                False,
                f"拒绝 PASS：凭证 {aid} 对应旧提交 {row_commit[:12]}，而当前 MAIN HEAD 为 "
                f"{main_head[:12]}（可能刚合入作者修复）。请在最新 MAIN 上重新跑验真。",
                main_head,
            )
        valid_kinds.add(kind)

    # 按 gate_kind 校验最低凭证种类
    if gate_kind == "unit" and not (valid_kinds & {"test_run", "service_smoke"}):
        return (
            False,
            f"拒绝 PASS：gateKind='unit' 要求至少 1 条绿灯 test_run/service_smoke 凭证，"
            f"当前仅有 {sorted(valid_kinds)}。",
            main_head,
        )
    if gate_kind == "module_visual" and not (valid_kinds & {"browse_e2e", "visual_check"}):
        return (
            False,
            f"拒绝 PASS：gateKind='module_visual' 要求至少 1 条 browse_e2e 或 visual_check "
            f"真实浏览器凭证，当前仅有 {sorted(valid_kinds)}。",
            main_head,
        )
    if not (valid_kinds & {"test_run", "browse_e2e", "visual_check", "service_smoke"}):
        return (
            False,
            f"拒绝 PASS：未包含可执行验收凭证（test_run / browse_e2e / visual_check / service_smoke），"
            f"当前仅有 {sorted(valid_kinds)}。",
            main_head,
        )

    # 额外调用 attestation_service 检查过期/完整性（不传 expected_agent_id 因上文已逐条严查）
    ok, err = await attestation_service.verify_ids(
        project_id,
        aids,
        expected_kinds=None,
    )
    if not ok:
        return False, f"拒绝 PASS：凭证完整性校验失败：{err}", main_head

    return True, "", main_head


# ── 超时收割 & 重启自愈 ────────────────────────────────────

async def _notify_caller_escalation(
    project_id: str,
    session: dict[str, Any],
    reason: str,
) -> None:
    """无活跃内存协程时（重启/超时兜底），直接向 caller_id 投递升级唤醒消息。"""
    caller_id = str(session.get("caller_id") or "")
    if not caller_id:
        return
    job_id = str(session.get("job_id") or f"ver-{session['id'][:12]}")
    merged = [
        h.get("merge_sha")
        for h in (session.get("history") or [])
        if isinstance(h, dict) and h.get("merge_sha")
    ]
    body = (
        f"[VERIFIER ESCALATED] session={session['id']} job={job_id}\n"
        f"Scope: {session.get('scope')}\n"
        f"Reason: {reason}\n"
        f"Rounds used: {session.get('round_num')}/{session.get('max_fix_rounds')}\n"
        f"Baseline MAIN commit: {(session.get('baseline_commit_sha') or 'unknown')[:12]}\n"
        f"Auto-merged fix commits: {[str(s)[:12] for s in merged]}\n"
        "Next: inspect MAIN / author status, intervene or re-run `run_verifier`."
    )
    try:
        from hiveweave.services.offturn import deliver

        await deliver(
            caller_id,
            job_id,
            body,
            ok=False,
            wake=True,
            kind="verifier",
        )
    except Exception as e:
        log.warning(
            "verifier_escalation_deliver_failed",
            project_id=project_id,
            session_id=session.get("id"),
            error=str(e),
        )


async def reap_expired_verifier_bounces(project_id: str) -> int:
    """game_time 周期调用：收割超时的点对点打回，自动升级叫醒 caller_id。"""
    try:
        await ensure_verifier_table(project_id)
    except Exception:
        return 0
    now_ms = int(time.time() * 1000)
    rows = await project_db.query_by_project(
        project_id,
        "SELECT * FROM verifier_sessions "
        "WHERE project_id = ? AND status = 'waiting_author' "
        "AND bounce_deadline_at IS NOT NULL AND bounce_deadline_at <= ?",
        [project_id, now_ms],
    )
    reaped = 0
    for r in rows or []:
        session = _hydrate_row(r)
        if not session:
            continue
        sid = str(session["id"])
        author_id = str(session.get("active_author_id") or "unknown")
        reason = (
            f"作者 {author_id[:12]} 在点对点打回第 {session.get('round_num')} 轮"
            "超过时限未调用 reply_verifier，自动升级交还统筹者处理。"
        )
        updated = await finalize_session(
            project_id,
            sid,
            status="escalated",
            verdict="FAIL",
            summary=reason,
            extra_history={"event": "bounce_timeout", "author_id": author_id},
        )
        reaped += 1
        woken = signal_session_wake(sid, {"action": "timeout_escalated", "reason": reason})
        if not woken and updated:
            await _notify_caller_escalation(project_id, updated, reason)
    return reaped


async def recover_verifier_sessions(project_id: str) -> int:
    """启动 lifespan 恢复：清理崩溃中断的 verifying/merging 会话与已过期打回。"""
    recovered = await reap_expired_verifier_bounces(project_id)
    try:
        rows = await project_db.query_by_project(
            project_id,
            "SELECT * FROM verifier_sessions "
            "WHERE project_id = ? AND status IN ('verifying', 'merging')",
            [project_id],
        )
    except Exception:
        return recovered

    for r in rows or []:
        session = _hydrate_row(r)
        if not session:
            continue
        sid = str(session["id"])
        reason = (
            f"后端重启中断了进行中的 MAIN Verifier 会话（原状态={session['status']}）。"
            "已安全收口为 failed，请确认 MAIN 状态后按需重新调用 run_verifier。"
        )
        updated = await finalize_session(
            project_id,
            sid,
            status="failed",
            verdict="FAIL",
            summary=reason,
            extra_history={"event": "restart_interrupted"},
        )
        recovered += 1
        if updated:
            await _notify_caller_escalation(project_id, updated, reason)
    return recovered


# ── 交付门禁判据（供 mark_delivery_complete 消费）────────────

async def delivery_verifier_blockers(project_id: str) -> list[dict[str, str]]:
    """计算项目级 MAIN Verifier 交付阻断项（纯状态查询，零文本匹配）。

    三条判据：
    1. ``VERIFIER_IN_FLIGHT``：仍有进行中的 verifier session；
    2. ``VERIFIER_UNRESOLVED_FAIL``：最近一次 verifier 终态为 FAIL/escalated
       且之后没有更新的 passed 会话；
    3. ``VERIFIER_REQUIRED``：存在已关闭的代码类任务（policy_id 属代码闸而非
       docs_only/NULL），但既无 passed verifier session、也无旧版 closed VERIFY
       任务、也无项目级/任务级有效 waiver ⇒ 要求至少跑过一次 ``run_verifier``。
    """
    blockers: list[dict[str, str]] = []
    try:
        await ensure_verifier_table(project_id)
    except Exception:
        return blockers

    active = await get_active_session(project_id)
    if active:
        blockers.append({
            "code": POLICY_VERIFIER_IN_FLIGHT,
            "message": (
                f"仍有进行中的 MAIN Verifier 验收会话（session={active['id'][:8]}, "
                f"status={active['status']}, round={active['round_num']}/"
                f"{active['max_fix_rounds']}），请等待验收收口"
            ),
        })
        return blockers

    latest = await get_latest_session(project_id)
    if latest and latest.get("status") in ("failed", "escalated"):
        blockers.append({
            "code": POLICY_VERIFIER_UNRESOLVED_FAIL,
            "message": (
                f"最近一次 MAIN Verifier 验收未通过（session={latest['id'][:8]}, "
                f"status={latest['status']}），请修复问题后重跑 run_verifier"
            ),
        })
        return blockers

    if latest and latest.get("status") == "passed":
        return blockers

    # 从未跑过 MAIN Verifier：检查是否存在已关闭的代码类任务（显式代码 policy_id）
    try:
        from hiveweave.services.attestation import SUBMIT_GATE_TO_POLICY

        code_policies = sorted(
            {p for p in SUBMIT_GATE_TO_POLICY.values() if p != "docs_only"}
        )
        placeholders = ",".join("?" for _ in code_policies)
        code_rows = await project_db.query_by_project(
            project_id,
            f"SELECT COUNT(*) AS c FROM tasks "
            f"WHERE project_id = ? AND is_archived = 0 AND status = 'closed' "
            f"AND (kind IS NULL OR kind != 'verify') "
            f"AND policy_id IN ({placeholders})",
            [project_id, *code_policies],
        )
        code_count = int((dict(code_rows[0]).get("c") if code_rows else 0) or 0)
        if code_count <= 0:
            return blockers

        # 兼容旧路径：已有 closed 的传统 VERIFY 任务或有效 waiver 时放行
        verify_rows = await project_db.query_by_project(
            project_id,
            "SELECT COUNT(*) AS c FROM tasks "
            "WHERE project_id = ? AND is_archived = 0 AND kind = 'verify' "
            "AND status = 'closed'",
            [project_id],
        )
        if int((dict(verify_rows[0]).get("c") if verify_rows else 0) or 0) > 0:
            return blockers

        waiver_rows = await project_db.query_by_project(
            project_id,
            "SELECT COUNT(*) AS c FROM tool_attestations "
            "WHERE project_id = ? AND kind = 'waiver'",
            [project_id],
        )
        if int((dict(waiver_rows[0]).get("c") if waiver_rows else 0) or 0) > 0:
            return blockers

        blockers.append({
            "code": POLICY_VERIFIER_REQUIRED,
            "message": (
                f"本项目已有 {code_count} 个已闭环代码任务，但尚未通过 MAIN 独立验收——"
                "请先调用 run_verifier 完成一次 MAIN 验收（通过后再标记交付完成）"
            ),
        })
    except Exception as e:
        log.debug("delivery_verifier_required_check_failed", error=str(e))

    return blockers
