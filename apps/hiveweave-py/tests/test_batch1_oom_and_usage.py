"""Batch 1 regressions: P0-1 Win32 Job memory cap, P0-2 MemoryError isolation, P1-5 incremental usage persistence."""
from __future__ import annotations

import asyncio
import ctypes
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from hiveweave.db import project as project_db


# ── P0-1: Win32 Job memory limit + PeakJobMemoryUsed ──────────────────


def test_config_default_sandbox_job_memory_limit_mb():
    from hiveweave.config import Settings

    s = Settings(_env_file=None)
    assert s.sandbox_job_memory_limit_mb == 4096


@pytest.mark.skipif(sys.platform != "win32", reason="Win32 Job Objects only")
def test_win32_job_sets_memory_limit_and_queries_peak():
    from hiveweave.services.acl_sandbox import spawn as sp

    if sp.win32job is None:
        pytest.skip("pywin32 not available")

    job = sp._make_kill_on_close_job(memory_limit_bytes=128 * 1024 * 1024)
    try:
        info = sp._JOBOBJECT_EXTENDED_LIMIT()
        ok = ctypes.windll.kernel32.QueryInformationJobObject(
            int(job),
            sp._JOB_INFO_CLASS,
            ctypes.byref(info),
            ctypes.sizeof(info),
            None,
        )
        assert ok
        assert info.BasicLimitInformation.LimitFlags & sp.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        assert info.BasicLimitInformation.LimitFlags & sp.JOB_OBJECT_LIMIT_JOB_MEMORY
        assert info.JobMemoryLimit == 128 * 1024 * 1024
        peak = sp._query_job_peak_memory(job)
        assert peak is not None and peak >= 0
    finally:
        job.Close()


# ── P0-2: MemoryError isolation, error_code & platform bug flags ─────


def test_memory_error_classified_as_local_and_platform_bug():
    from hiveweave.llm.streamer.core import _classify_stream_exception
    from hiveweave.llm.streamer.tool_exec import exception_fact_flags
    from hiveweave.tools.fact_positions import dispatch_failure_result

    code, msg, trip = _classify_stream_exception(MemoryError())
    assert code == "local_memory_error"
    assert msg == "MemoryError"
    assert trip is False

    flags = exception_fact_flags(MemoryError())
    assert flags["exception_type"] == "MemoryError"
    assert flags["is_platform_bug"] is True

    res = dispatch_failure_result("write_file", MemoryError())
    assert res["success"] is False
    assert res["exception_type"] == "MemoryError"
    assert res["is_platform_bug"] is True


@pytest.mark.asyncio
async def test_streamer_memory_error_skips_circuit_breaker_and_sets_error_code():
    from hiveweave.llm.streamer.core import Streamer

    cb = MagicMock()
    cb.register = AsyncMock()
    cb.check = AsyncMock(return_value=SimpleNamespace(allowed=True))
    cb.report_failure = AsyncMock()
    pf = MagicMock()
    pf.create = MagicMock(
        return_value=SimpleNamespace(
            provider_type="openai_compat",
            model_name="m1",
            base_url="http://localhost",
            api_key="k",
        )
    )

    streamer = Streamer(provider_factory_inst=pf, circuit_breaker_inst=cb)
    with patch.object(streamer, "_run_tool_loop", new=AsyncMock(side_effect=MemoryError())):
        res = await streamer.stream(
            agent_id="a1",
            messages=[{"role": "user", "content": "hi"}],
            model_config={"provider_type": "openai_compat", "model_id": "m1"},
            tools=[],
            on_delta=AsyncMock(),
            on_tool_call=AsyncMock(),
        )

    assert res["status"] == "error"
    assert res["error"] == "MemoryError"
    assert res["error_code"] == "local_memory_error"
    cb.report_failure.assert_not_awaited()


# ── P1-5: Incremental per-round usage persistence (zero double-count) ─


@pytest.mark.asyncio
async def test_incremental_usage_flusher_persists_per_round_without_double_count():
    from hiveweave.agents.helpers.usage_flush import IncrementalUsageFlusher
    from hiveweave.agents.recovery import _flush_pending_usage

    recorded: list[tuple[list[dict], int]] = []

    async def _fake_record_rounds(**kwargs):
        recorded.append((list(kwargs["rounds"]), int(kwargs.get("round_offset", 0))))

    agent = SimpleNamespace(
        id="agent-1",
        project_id="proj-1",
        _current_run_id="run-1",
        _current_task_id="task-1",
        _pending_usage=[],
        _run_saw_stream_chunk=False,
        _usage_flushed_run_id=None,
    )
    flusher = IncrementalUsageFlusher(
        agent, {"model_id": "m1", "provider_type": "openai_compat"}
    )
    agent._usage_flusher = flusher

    with patch("hiveweave.services.token_meter.token_meter.record_rounds", side_effect=_fake_record_rounds):
        flusher.on_usage({"input": 100, "output": 10, "cache_read": 0, "cache_creation": 0, "total": 110})
        assert agent._run_saw_stream_chunk is True
        await asyncio.gather(*list(flusher._tasks))
        flusher.on_usage({"input": 200, "output": 20, "cache_read": 0, "cache_creation": 0, "total": 220})
        await asyncio.gather(*list(flusher._tasks))

        assert len(recorded) == 2
        assert recorded[0] == ([{"input": 100, "output": 10, "cache_read": 0, "cache_creation": 0, "total": 110}], 0)
        assert recorded[1] == ([{"input": 200, "output": 20, "cache_read": 0, "cache_creation": 0, "total": 220}], 1)

        # Simulate interrupted recovery flush after rounds already persisted: must not double-count
        await _flush_pending_usage(agent, reason="safety_timeout")
        assert len(recorded) == 2
        assert agent._pending_usage == []


@pytest.mark.asyncio
async def test_token_meter_round_offset_prevents_subsequent_cold_start(tmp_path):
    from hiveweave.services.token_meter import TokenMeter

    ws = str((tmp_path / "proj").resolve())
    (tmp_path / "proj").mkdir()

    async def fake_pid(agent_id: str):
        return "p1"

    async def fake_ws(pid: str):
        return ws

    with patch("hiveweave.db.meta.get_agent_project_id", side_effect=fake_pid), patch(
        "hiveweave.db.meta.get_project_workspace", side_effect=fake_ws
    ):
        conn = await project_db.ensure_project_db(ws)
        with patch("hiveweave.services.token_meter._workspace_for_agent", new=AsyncMock(return_value=ws)):
            tm = TokenMeter()
            await tm.record_rounds(
                agent_id="a1",
                project_id="p1",
                run_id="r1",
                rounds=[{"input": 100, "output": 10, "cache_read": 0, "cache_creation": 0, "total": 110}],
                round_offset=1,
            )

        cur = await conn.execute("SELECT cold_start FROM llm_usage WHERE run_id='r1'")
        rows = await cur.fetchall()
        assert len(rows) == 1
        assert rows[0][0] == 0

    async with project_db._ensure_lock:
        c = project_db._cache.pop(ws, None)
    if c is not None:
        await c.close()
    project_db._agent_cache.pop("a1", None)
    project_db._write_locks.pop(ws, None)
