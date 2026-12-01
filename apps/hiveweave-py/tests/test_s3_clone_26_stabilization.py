"""Targeted regression tests for s3-clone_26 stabilization batch (P0-1/2/4/5/6/8, P1-1/2)."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from hiveweave.conversation.compaction import (
    Compaction,
    _call_compactor_llm,
)
from hiveweave.conversation.token_utils import (
    EFFECTIVE_CONTEXT_CAP,
    calculate_history_budget,
    estimate_tokens_for_messages,
    resolve_effective_context_window,
)
from hiveweave.db import project as project_db
from hiveweave.llm.provider import (
    AnthropicHandler,
    OpenAIHandler,
    provider_factory,
)
from hiveweave.llm.streamer.constants import CONTEXT_TRIM_RETAIN_RATIO
from hiveweave.services.git_worktree.ensure import agent_gets_write_worktree
from hiveweave.services.org_span import validate_dispatch_span
from hiveweave.services.policy import infer_role_family, is_qa_lead_role
from hiveweave.services.skill_registry import SkillRegistryService
from hiveweave.tools.file import (
    _check_hiveweave_dir,
    list_files,
    read_file,
    write_file,
)
from hiveweave.tools.grep import execute_grep
from hiveweave.tools.patch import apply_patch
from hiveweave.tools.subagent import _record_subagent_step


# ── P0-1: Connection pool LRU refresh & active pin / write-lock protection ──


@pytest.mark.asyncio
async def test_p0_1_active_pinned_and_hot_agent_db_never_evicted(tmp_path: Path, monkeypatch):
    """Hot agent DB (via get_project_db_for_agent) and pinned workspaces survive LRU churn."""
    await project_db.close_all()
    monkeypatch.setattr(project_db, "MAX_CACHED_CONNECTIONS", 3)

    ws_hot = tmp_path / "ws_hot"
    ws_pin = tmp_path / "ws_pin"
    ws_hot.mkdir()
    ws_pin.mkdir()

    hot_conn = await project_db.ensure_project_db(str(ws_hot))
    pin_conn = await project_db.ensure_project_db(str(ws_pin))
    project_db.pin_workspace(str(ws_pin))

    # Register agent in _agent_cache pointing to ws_hot
    project_db._agent_cache["agent-hot"] = str(ws_hot.resolve())

    # Open 2 cold workspaces, refreshing ws_hot via get_project_db_for_agent between them
    cold_ws = []
    for i in range(4):
        w = tmp_path / f"ws_cold_{i}"
        w.mkdir()
        cold_ws.append(w)
        # Touch hot agent so ws_hot moves to MRU end
        got = await project_db.get_project_db_for_agent("agent-hot")
        assert got is hot_conn
        await project_db.ensure_project_db(str(w))

    # Neither ws_pin nor ws_hot may have been closed
    cur_pin = await pin_conn.execute("SELECT 1")
    assert (await cur_pin.fetchone())[0] == 1
    await cur_pin.close()

    cur_hot = await hot_conn.execute("SELECT 1")
    assert (await cur_hot.fetchone())[0] == 1
    await cur_hot.close()

    project_db.unpin_workspace(str(ws_pin))
    await project_db.close_all()


@pytest.mark.asyncio
async def test_p0_1_write_locked_db_skipped_during_lru_evict(tmp_path: Path, monkeypatch):
    """A workspace currently holding its write lock must not be closed by LRU eviction."""
    await project_db.close_all()
    monkeypatch.setattr(project_db, "MAX_CACHED_CONNECTIONS", 2)

    ws1 = tmp_path / "ws_locked"
    ws2 = tmp_path / "ws_2"
    ws3 = tmp_path / "ws_3"
    for w in (ws1, ws2, ws3):
        w.mkdir()

    c1 = await project_db.ensure_project_db(str(ws1))
    lock1 = await project_db.get_workspace_write_lock(str(ws1))
    async with lock1:
        await project_db.ensure_project_db(str(ws2))
        await project_db.ensure_project_db(str(ws3))
        # c1 must still be open and usable while write lock is held
        cur = await c1.execute("SELECT 1")
        assert (await cur.fetchone())[0] == 1
        await cur.close()

    await project_db.close_all()


# ── P0-2: Compaction _trim_to_budget index bug & SSE streaming path ──


def test_p0_2_trim_to_budget_respects_protected_tail_not_start_index():
    """Reproduces s3-clone_26 闸门 (607 msgs, protected_start=602): must trim down to budget."""
    msgs: list[dict] = []
    # 300 old turns (~600 msgs) of ~600 tokens each -> ~360k tokens
    big_chunk = "x" * 2400  # ~600 tokens
    for i in range(300):
        msgs.append({"role": "user", "content": f"old user {i} {big_chunk}"})
        msgs.append({"role": "assistant", "content": f"old asst {i} {big_chunk}"})
    # Fresh protected tail with tool call + tool result (last 5 msgs)
    msgs.append({"role": "user", "content": "fresh prompt"})
    msgs.append({
        "role": "assistant",
        "content": "",
        "tool_calls": [{"id": "tc1", "function": {"name": "read_file", "arguments": "{}"}}],
    })
    msgs.append({"role": "tool", "tool_call_id": "tc1", "content": "fresh tool output 1"})
    msgs.append({
        "role": "assistant",
        "content": "",
        "tool_calls": [{"id": "tc2", "function": {"name": "read_file", "arguments": "{}"}}],
    })
    msgs.append({"role": "tool", "tool_call_id": "tc2", "content": "fresh tool output 2"})

    assert len(msgs) == 605
    budget = 20_000
    trimmed = Compaction._trim_to_budget(msgs, budget)
    assert estimate_tokens_for_messages(trimmed) <= budget
    # Fresh tail preserved intact
    assert trimmed[-1]["content"] == "fresh tool output 2"
    assert trimmed[-3]["content"] == "fresh tool output 1"
    assert len(trimmed) < 50


@pytest.mark.asyncio
async def test_p0_2_compactor_streams_sse_and_records_usage():
    """Production AsyncClient.stream path consumes SSE deltas and usage cleanly."""

    class _FakeStreamResp:
        status_code = 200
        headers = {"content-type": "text/event-stream"}

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def aiter_lines(self):
            yield 'data: {"choices":[{"delta":{"content":"Goal: "}}]}'
            yield 'data: {"choices":[{"delta":{"content":"ship S3"}}]}'
            yield (
                'data: {"choices":[{"delta":{},"finish_reason":"stop"}],'
                '"usage":{"prompt_tokens":1000,"completion_tokens":50,'
                '"prompt_tokens_details":{"cached_tokens":800}}}'
            )
            yield "data: [DONE]"

    class _FakeStreamClient:
        def __init__(self):
            self.captured_body = None

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        def stream(self, method, url, *, json=None, headers=None):
            self.captured_body = json
            return _FakeStreamResp()

    fake = _FakeStreamClient()
    model = {
        "id": "m1",
        "model_id": "deepseek-v4.1-flash",
        "api_format": "openai-compatible",
        "base_url": "https://opencode.ai/inference/go/openai/v1",
        "api_key": "sk-test",
        "context_window": 1_000_000,
        "max_output_tokens": 128_000,
    }
    recorded = []

    async def _fake_record(**kwargs):
        recorded.append(kwargs)

    with (
        patch("httpx.AsyncClient", return_value=fake),
        patch("hiveweave.services.token_meter.token_meter.record_compaction", side_effect=_fake_record),
    ):
        out = await _call_compactor_llm(model, "summarize", agent_id="agent-z")

    assert out == "Goal: ship S3"
    assert fake.captured_body["stream"] is True
    assert fake.captured_body["prompt_cache_key"] == "agent-z"
    assert len(recorded) == 1
    assert recorded[0]["cache_read_tokens"] == 800
    assert recorded[0]["output_tokens"] == 50


# ── P1-1: Unlock 1M context window, 0.70 hysteresis & prompt_cache_key ──


def test_p1_1_1m_context_window_not_silently_capped(monkeypatch):
    monkeypatch.delenv("HIVEWEAVE_EFFECTIVE_CONTEXT_WINDOW", raising=False)
    assert EFFECTIVE_CONTEXT_CAP == 0
    assert resolve_effective_context_window(1_000_000) == 1_000_000
    assert calculate_history_budget([], 1_000_000) == 980_000
    assert CONTEXT_TRIM_RETAIN_RATIO == pytest.approx(0.70)

    # Explicit env override still respected
    monkeypatch.setenv("HIVEWEAVE_EFFECTIVE_CONTEXT_WINDOW", "256000")
    assert resolve_effective_context_window(1_000_000) == 256_000


def test_p1_1_prompt_cache_key_openai_only(monkeypatch):
    monkeypatch.delenv("HIVEWEAVE_PROMPT_CACHE_KEY", raising=False)
    oai = OpenAIHandler().build_body(
        [{"role": "user", "content": "hi"}],
        "deepseek-v4.1-flash",
        prompt_cache_key="agent-123",
    )
    assert oai["prompt_cache_key"] == "agent-123"

    anth = AnthropicHandler().build_body(
        [{"role": "user", "content": "hi"}],
        "claude-sonnet-4",
        prompt_cache_key="agent-123",
    )
    assert "prompt_cache_key" not in anth

    monkeypatch.setenv("HIVEWEAVE_PROMPT_CACHE_KEY", "0")
    oai_off = OpenAIHandler().build_body(
        [{"role": "user", "content": "hi"}],
        "deepseek-v4.1-flash",
        prompt_cache_key="agent-123",
    )
    assert "prompt_cache_key" not in oai_off


# ── P0-4 & P0-6: Cross-tree tool_outputs/merge-quarantine & reports stale view ──


@pytest.mark.asyncio
async def test_p0_4_worktree_can_read_grep_list_main_tool_outputs_and_quarantine(tmp_path: Path):
    root = tmp_path / "proj"
    wt = root / ".hiveweave" / "worktrees" / "A767"
    (root / ".hiveweave" / "tool_outputs").mkdir(parents=True)
    (root / ".hiveweave" / "merge-quarantine").mkdir(parents=True)
    wt.mkdir(parents=True)

    out_file = root / ".hiveweave" / "tool_outputs" / "bash_123.txt"
    out_file.write_text("line1\nNEEDLE_TOKEN_42\nline3\n", encoding="utf-8")
    q_file = root / ".hiveweave" / "merge-quarantine" / "conflict.txt"
    q_file.write_text("quarantined note\n", encoding="utf-8")

    # Read-only check allows read, blocks write
    assert _check_hiveweave_dir(str(out_file), str(root), write=False) is False
    assert _check_hiveweave_dir(str(out_file), str(root), write=True) is True
    assert _check_hiveweave_dir(str(q_file), str(root), write=False) is False
    assert _check_hiveweave_dir(str(q_file), str(root), write=True) is True

    # From worktree A767: grep tool_outputs succeeds
    g = await execute_grep(
        "NEEDLE_TOKEN_42",
        ".hiveweave/tool_outputs",
        None,
        workspace_path=str(wt),
        project_root=str(root),
    )
    assert g["success"] is True, g
    assert "NEEDLE_TOKEN_42" in g["output"]

    # From worktree A767: list_files merge-quarantine succeeds
    lf = await list_files(
        ".hiveweave/merge-quarantine",
        workspace_path=str(wt),
        project_root=str(root),
    )
    assert lf["success"] is True, lf
    assert "conflict.txt" in lf["output"]

    # From worktree A767: read_file tool_outputs succeeds
    rf = await read_file(
        ".hiveweave/tool_outputs/bash_123.txt",
        None,
        None,
        workspace_path=str(wt),
        project_root=str(root),
    )
    assert rf["success"] is True, rf
    assert "NEEDLE_TOKEN_42" in rf["output"]

    # Writing to tool_outputs remains blocked
    wf = await write_file(".hiveweave/tool_outputs/evil.txt", "nope", str(root))
    assert wf["success"] is False


@pytest.mark.asyncio
async def test_p0_6_reports_edit_after_read_in_worktree_no_false_stale_view(tmp_path: Path):
    """When MAIN has an older copy and worktree has a newer local edit, read_file -> apply_patch succeeds."""
    root = tmp_path / "proj"
    wt = root / ".hiveweave" / "worktrees" / "A768"
    (root / ".hiveweave" / "reports" / "t1").mkdir(parents=True)
    (wt / ".hiveweave" / "reports" / "t1").mkdir(parents=True)

    main_rep = root / ".hiveweave" / "reports" / "t1" / "evidence.md"
    main_rep.write_text("status: old\n", encoding="utf-8")
    # Make MAIN strictly older
    old_ts = time.time() - 60
    os.utime(main_rep, (old_ts, old_ts))

    # Agent writes newer version to worktree, then reads it, then patches it
    wr = await write_file(".hiveweave/reports/t1/evidence.md", "status: draft\n", str(wt))
    assert wr["success"] is True

    # Simulate external/previous version cache drift on wt file, then re-read
    wt_rep = wt / ".hiveweave" / "reports" / "t1" / "evidence.md"
    wt_rep.write_text("status: draft-v2\n", encoding="utf-8")

    rd = await read_file(
        ".hiveweave/reports/t1/evidence.md",
        None,
        None,
        workspace_path=str(wt),
        project_root=str(root),
    )
    assert rd["success"] is True
    assert "draft-v2" in rd["output"]

    patch_res = await apply_patch(
        [{
            "op": "update",
            "filePath": ".hiveweave/reports/t1/evidence.md",
            "oldString": "status: draft-v2",
            "newString": "status: verified",
        }],
        workspace_path=str(wt),
    )
    assert patch_res["success"] is True, patch_res
    assert "status: verified" in wt_rep.read_text(encoding="utf-8")


# ── P0-5: qa_lead no isolated write worktree & peer VERIFY dispatch allowed ──


def test_p0_5_qa_lead_keeps_coordinator_family_without_write_worktree():
    qa_lead = {"role": "qa_lead", "permission_type": "coordinator", "name": "验真"}
    assert is_qa_lead_role(qa_lead["role"]) is True
    assert infer_role_family(qa_lead) == "coordinator"
    assert agent_gets_write_worktree(qa_lead) is False

    tech_lead = {"role": "tech_lead", "permission_type": "coordinator", "name": "铆钉"}
    assert is_qa_lead_role(tech_lead["role"]) is False
    assert agent_gets_write_worktree(tech_lead) is True


@pytest.mark.asyncio
async def test_p0_5_peer_verify_dispatch_to_qa_lead_allowed_but_normal_task_blocked():
    agents = {
        "ceo": {"id": "ceo", "name": "归零", "role": "ceo", "parent_id": None, "status": "active"},
        "tl": {"id": "tl", "name": "铆钉", "role": "tech_lead", "parent_id": "ceo", "status": "active"},
        "qa": {"id": "qa", "name": "验真", "role": "qa_lead", "parent_id": "ceo", "status": "active"},
        "other": {"id": "other", "name": "前端主管", "role": "frontend_lead", "parent_id": "ceo", "status": "active"},
    }
    org = MagicMock()
    org.get_agent = AsyncMock(side_effect=lambda aid: agents.get(aid))

    # Peer VERIFY to qa_lead -> allowed
    err_ok = await validate_dispatch_span("tl", "qa", org, allow_peer_qa_verify=True)
    assert err_ok is None

    # Normal non-VERIFY peer dispatch to qa_lead -> still blocked
    err_non_verify = await validate_dispatch_span("tl", "qa", org, allow_peer_qa_verify=False)
    assert err_non_verify is not None and "拒绝跨级派活" in err_non_verify

    # Peer VERIFY to non-qa_lead coordinator -> still blocked
    err_other = await validate_dispatch_span("tl", "other", org, allow_peer_qa_verify=True)
    assert err_other is not None and "拒绝跨级派活" in err_other


# ── P0-8 & P1-2: subagent result_size & bind_skill idempotency ──


@pytest.mark.asyncio
async def test_p0_8_record_subagent_step_records_non_empty_result_size():
    parent = MagicMock(id="agent-parent", _current_run_id="run-1", _run_step_counter=3)
    end_calls = []

    async def _fake_start(*args, **kwargs):
        return "step-1"

    async def _fake_started(*args, **kwargs):
        return None

    async def _fake_end(*args, **kwargs):
        end_calls.append(kwargs)

    with (
        patch("hiveweave.tools.subagent._rl.record_step_start", side_effect=_fake_start),
        patch("hiveweave.tools.subagent._rl.mark_step_started", side_effect=_fake_started),
        patch("hiveweave.tools.subagent._rl.record_step_end", side_effect=_fake_end),
    ):
        await _record_subagent_step(
            parent,
            status="completed",
            run_id="run-1",
            counter=3,
            summary="Found 3 matching files in halyard/server.py",
        )

    assert len(end_calls) == 1
    assert end_calls[0]["result_size"] == len("Found 3 matching files in halyard/server.py")
    assert "halyard/server.py" in end_calls[0]["result_excerpt"]


@pytest.mark.asyncio
async def test_p1_2_bind_skill_is_idempotent_when_already_bound():
    reg = SkillRegistryService()
    with (
        patch("hiveweave.db.meta.get_agent_by_id", new=AsyncMock(return_value={"id": "a1"})),
        patch.object(reg, "_get_builtin_skill", return_value={"slug": "test-driven-development"}),
        patch.object(reg, "get_bound_skills", new=AsyncMock(return_value=["test-driven-development"])),
    ):
        res = await reg.bind_skill("a1", "test-driven-development")

    assert res["ok"] is True
    assert res["already_bound"] is True
    assert res["skill"] == "test-driven-development"
