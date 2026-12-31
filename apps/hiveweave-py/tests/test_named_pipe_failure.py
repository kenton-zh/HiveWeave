"""雾港来信 S235/S308/S322：shell 进程、管道对象、目标程序各自的事实。"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest

from hiveweave.services.acl_sandbox import service
from hiveweave.services.acl_sandbox.policy import R_CONFINED, R_NATIVE_CONFIG_OFF, make_decision
from hiveweave.tools import bash
from hiveweave.tools.fact_positions import classify_denied_by, finalize_tool_result
from hiveweave.tools.result import DENIED_BY_KINDS


PIPE = r"\\.\pipe\LOCAL\dotnet_a795d3e74cfc44f9bf38de2f83db11de"


def _denied(path):
    return f"Access to the path '{path}' is denied."


def _failed_launch(exe):
    return (
        "ResourceUnavailable: \r\nLine |\r\n"
        f"     | Program '{exe}' failed to run: {_denied(PIPE)}At line:2 char:1\r\n"
    )


@pytest.mark.parametrize("path", [PIPE, r"\\?\PIPE\other", r"\\host\Pipe\job"])
def test_pipe_object_does_not_depend_on_workspace(path):
    assert classify_denied_by(_denied(path), 1) == "named_pipe"
    assert "named_pipe" in DENIED_BY_KINDS
    assert classify_denied_by(_denied(path), 0) is None
    assert classify_denied_by(_denied(path), None) is None


def test_real_files_and_mixed_diagnostics(tmp_path):
    root = tmp_path / "work"
    inside = _denied(root / "pipe" / "dotnet_job")
    outside = _denied(tmp_path / "pipe" / "dotnet_job")
    pipe = _failed_launch("git.exe")
    for message, expected in (
        (inside, "no_write_sid"),
        (outside, "outside_boundary"),
        (pipe + outside, "unknown_acl"),
        (inside + "\n" + pipe, "unknown_acl"),
        (r"ResourceUnavailable: Access is denied.", "unknown_acl"),
    ):
        assert classify_denied_by(message, 1, boundary_root=str(root)) == expected


async def _receipt(tmp_path, tool, command, *, stderr, code, confined, project_id=None):
    # 只替换 spawn；从汇合点经 execute_bash/run_command、ToolResult 走正式出口。
    result = dict(
        exit_code=code, executed=True, stdout="prior command output", stderr=stderr,
        timed_out=False, enforcement="confined" if confined else "native",
    )
    if confined:
        result = service._maybe_append_rejection_hint(str(tmp_path), str(tmp_path), result)
    decision = make_decision(R_CONFINED if confined else R_NATIVE_CONFIG_OFF)
    with (
        patch("hiveweave.services.acl_sandbox.policy.resolve_spawn_decision",
              new=AsyncMock(return_value=decision)),
        patch("hiveweave.services.acl_sandbox.entry.spawn_agent_command",
              new=AsyncMock(return_value=SimpleNamespace(result=result))),
        patch("hiveweave.tools.helpers.get_project_id", new=AsyncMock(return_value=project_id)),
        patch.object(bash, "resolve_project_main_cwd",
                     new=AsyncMock(return_value=(str(tmp_path), ""))),
    ):
        params = bash.RunCommandParams if tool == bash.run_command_tool else bash.BashParams
        receipt = await tool(params(command=command), "agent", str(tmp_path))
    return finalize_tool_result(tool.__name__.removesuffix("_tool"), receipt)


@pytest.mark.asyncio
@pytest.mark.parametrize("tool,exe,command,confined", [
    (bash.pwsh_tool, "node.exe", "node --test --experimental-test-isolation=none tests/ 2>&1 | Select-Object -First 40", True),
    (bash.pwsh_main_tool, "git.exe", "git -C . log; git -C . ls-files | Select-Object -First 40", True),
    (bash.pwsh_main_tool, "node.exe", 'node --test --experimental-test-isolation=none "tests/*.test.mjs" 2>&1 | Select-Object -First 40', False),
    (bash.run_command_tool, "git.exe", "git ls-files", False),
])
async def test_shell_started_but_pipe_does_not_prove_test_outcome(
    tmp_path, tool, exe, command, confined,
):
    receipt = await _receipt(tmp_path, tool, command, stderr=_failed_launch(exe),
                             code=1, confined=confined)
    assert receipt["success"] is False
    assert receipt["enforcement"] == ("confined" if confined else "native")
    assert receipt["executed"] is True
    assert receipt["exit_code"] == 1
    assert receipt["denied_by"] == "named_pipe"
    assert receipt["blocked_by_environment"] is True
    assert receipt["fact"] == "outcome_unknown"
    assert receipt["command_failed"] is receipt["runner_failed"] is False
    assert receipt["remedy"] == service._HINT_BY_DENIED_BY["named_pipe"]


@pytest.mark.asyncio
async def test_out_of_tree_file_still_reports_boundary_refusal(tmp_path):
    receipt = await _receipt(
        tmp_path, bash.pwsh_tool, "Set-Content ../outside.txt blocked",
        stderr=_denied(tmp_path.parent / "outside.txt"), code=1, confined=True,
    )
    assert receipt["success"] is False
    assert receipt["denied_by"] == "outside_boundary"
    assert receipt["blocked_by_environment"] is True
    assert receipt.get("remedy") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("code,stderr", [
    (1, "Error: Cannot find module 'tests'"),
    (1, "AssertionError: ERR_ASSERTION"),
    (0, ""),
])
async def test_direct_execution_keeps_program_result(tmp_path, code, stderr):
    receipt = await _receipt(
        tmp_path, bash.pwsh_tool, 'node --test --experimental-test-isolation=none "tests/*.test.mjs"',
        stderr=stderr, code=code, confined=True,
    )
    assert receipt["executed"] is True
    assert receipt["exit_code"] == code
    assert receipt["success"] is (code == 0)
    assert receipt.get("denied_by") is None
    assert receipt.get("blocked_by_environment") is None
    assert receipt.get("fact") == ("command_failed" if code else None)


@pytest.mark.asyncio
async def test_pipe_failure_reaches_ledger_and_never_stamps_a_passing_test(tmp_path):
    from hiveweave.agents import streaming
    from hiveweave.db import project
    from hiveweave.services.attestation import attestation_service
    from hiveweave.services.run_ledger import RunLedger

    conn = await project.ensure_project_db(str(tmp_path))
    command = "node --test tests/check.test.mjs"
    with (
        patch.object(project, "get_project_db_for_agent", new=AsyncMock(return_value=conn)),
        patch.object(streaming.meta_db, "get_project_workspace",
                     new=AsyncMock(return_value=str(tmp_path))),
        patch.object(streaming, "broadcast_stream_event"),
        patch.object(bash, "_resolve_test_attestation_task_id",
                     new=AsyncMock(return_value=(None, ""))),
    ):
        receipt = await _receipt(
            tmp_path, bash.pwsh_tool, command + " | Select-Object -First 1",
            stderr=_failed_launch("node.exe"),
            code=1, confined=True, project_id="project",
        )
        direct = await _receipt(
            tmp_path, bash.pwsh_tool, command, stderr="",
            code=0, confined=True, project_id="project",
        )
        for result, expected in [(receipt, False), (direct, True)]:
            valid, _ = await attestation_service.verify_ids(
                "project", [result["attestation_id"]], expected_kinds=["test_run"],
            )
            assert valid is expected
        agent = SimpleNamespace(
            id="agent", project_id="project", _current_run_id="run", _run_step_counter=0,
            _get_workspace_path=AsyncMock(return_value=str(tmp_path)), _stop_heartbeat=Mock(),
            _tool_executor=SimpleNamespace(execute=AsyncMock(return_value=receipt)),
            _run_ledger=RunLedger(),
        )
        await streaming.on_tool_call(agent, "pwsh", "{}", "call")
        row = await project.query_one(
            "agent", "SELECT status, started, executed, exit_code, denied_by, "
            "blocked_by_environment, fact, outcome_unknown, runner_failed, command_failed "
            "FROM run_steps WHERE run_id = ?", ["run"],
        )
    assert tuple(row) == (
        "failed", 1, 1, 1, "named_pipe", 1, "outcome_unknown", 1, 0, 0,
    )
