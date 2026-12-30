"""Regression suite for mattermost-clone_03 P0-2, P0-3b, P0-5, P0-6 & P1-4 fixes.

Covers:
1. P0-2 (`dev_server_tools.py` + `executor.py`):
   - `_confined()` forwards `params.env` via `env_extra` to `spawn_confined`
   - `start_dev_server` descriptions accurately report `pwsh` on Windows (no `cmd.exe` lie)
2. P0-5 (`python_script.py`):
   - Workspace root is prepended to `PYTHONPATH` in both native and confined paths
   - Non-zero & timeout exits stamp `fact="command_failed"` and survive `finalize_tool_result`
3. P0-3b (`command_guard.py`):
   - Pure fd-duplication & null redirections stripped structurally at normalization layer
   - `/IM`, indirect PIDs, protected PIDs, and redirects to real files stay strictly blocked
4. P0-6 (`bash.py` + `acl_sandbox/integration.py`):
   - Verbatim m03 PowerShell hashtable (`id=$p.id`) & quoted string (`"HEAD=$(git ...)"`) pass R2 gate
   - Verbatim m03 `Set-Content -Path ... -Value '{"login_id":"ada","password":"..."}'` passes sensitive guard
   - `acl_node_test_remedy` attaches `--experimental-test-isolation=none` remedy on `unknown_acl`/`spawn EPERM`
5. P1-4 (`bash.py` + `fact_positions.py`):
   - Shell timeouts (`execute_bash`, `execute_run_command`) declare `fact="command_failed"` end-to-end
   - `sealed_by` wired for ACL git lockdown (incl. git `Permission denied` & post-restart) and `eval_seal`
   - Non-shell business/gate rejections no longer spam `ERROR` `fact_position_missing_at_finalize`
"""

from __future__ import annotations

import os
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from structlog.testing import capture_logs


# ════════════════════════════════════════════════════════════════════
# 1. P0-2: start_dev_server forwards env in _confined + pwsh docs
# ════════════════════════════════════════════════════════════════════


class TestDevServerConfinedEnvAndDocs:
    """P0-2: confined dev server must forward params.env and stop claiming cmd.exe."""

    @pytest.mark.asyncio
    async def test_confined_forwards_env_extra(self, tmp_path: Path):
        from hiveweave.services.acl_sandbox.policy import R_CONFINED, make_decision
        from hiveweave.tools.dev_server_tools import (
            StartDevServerParams,
            start_dev_server_tool,
        )

        class _Job:
            pid = 9191

            def terminate(self) -> None:
                pass

            def is_exited(self) -> bool:
                return False

        confined = AsyncMock(return_value={"job": _Job()})
        native = MagicMock()

        with (
            patch(
                "hiveweave.services.acl_sandbox.policy.resolve_spawn_decision",
                new=AsyncMock(return_value=make_decision(R_CONFINED)),
            ),
            patch(
                "hiveweave.tools.dev_server_tools.get_project_id",
                new=AsyncMock(return_value="proj-m03"),
            ),
            patch(
                "hiveweave.tools.dev_server_tools._agent_active_verify_task",
                new=AsyncMock(return_value=None),
            ),
            patch("hiveweave.tools.dev_server_tools.prune_dead_processes"),
            patch(
                "hiveweave.tools.dev_server_tools.lookup_by_port",
                return_value=[],
            ),
            patch("hiveweave.tools.dev_server_tools.stop_process_by_port"),
            patch(
                "hiveweave.tools.dev_server_tools.allocate_project_port",
                return_value=8123,
            ),
            patch(
                "hiveweave.services.eval_seal.is_eval_sealed",
                return_value=False,
            ),
            patch(
                "hiveweave.services.eval_seal.sealed_bash_deny_for_workspace",
                return_value=None,
            ),
            patch(
                "hiveweave.services.acl_sandbox.service.spawn_confined",
                new=confined,
            ),
            patch(
                "hiveweave.services.acl_sandbox.integration.resolve_project_root",
                new=AsyncMock(return_value=str(tmp_path)),
            ),
            patch(
                "hiveweave.services.acl_sandbox.integration.build_confined_argv",
                side_effect=lambda c: ["pwsh", "-NoProfile", "-Command", c],
            ),
            patch(
                "hiveweave.tools.dev_server_tools.spawn_project_process",
                new=native,
            ),
            patch(
                "hiveweave.tools.dev_server_tools.asyncio.sleep",
                new=AsyncMock(return_value=None),
            ),
            patch(
                "hiveweave.tools.dev_server_tools.pick_observed_listen_port",
                return_value=8123,
            ),
            patch("hiveweave.tools.dev_server_tools.register"),
        ):
            params = StartDevServerParams.model_validate(
                {
                    "command": "python -m tidewater",
                    "preferredPort": 8123,
                    "env": {
                        "TIDEWATER_PORT": "8123",
                        "TIDEWATER_HOST": "127.0.0.1",
                    },
                }
            )
            res = await start_dev_server_tool(params, "agent-m03", str(tmp_path))

        assert res.success is True, res.error
        assert native.call_count == 0
        assert confined.await_count == 1
        kwargs = confined.await_args.kwargs
        assert kwargs.get("env_extra") == {
            "TIDEWATER_PORT": "8123",
            "TIDEWATER_HOST": "127.0.0.1",
        }

    @pytest.mark.asyncio
    async def test_confined_omits_env_extra_when_env_not_set(self, tmp_path: Path):
        from hiveweave.services.acl_sandbox.policy import R_CONFINED, make_decision
        from hiveweave.tools.dev_server_tools import (
            StartDevServerParams,
            start_dev_server_tool,
        )

        class _Job:
            pid = 9192

            def terminate(self) -> None:
                pass

            def is_exited(self) -> bool:
                return False

        confined = AsyncMock(return_value={"job": _Job()})
        with (
            patch(
                "hiveweave.services.acl_sandbox.policy.resolve_spawn_decision",
                new=AsyncMock(return_value=make_decision(R_CONFINED)),
            ),
            patch(
                "hiveweave.tools.dev_server_tools.get_project_id",
                new=AsyncMock(return_value="proj-m03"),
            ),
            patch(
                "hiveweave.tools.dev_server_tools._agent_active_verify_task",
                new=AsyncMock(return_value=None),
            ),
            patch("hiveweave.tools.dev_server_tools.prune_dead_processes"),
            patch(
                "hiveweave.tools.dev_server_tools.lookup_by_port",
                return_value=[],
            ),
            patch("hiveweave.tools.dev_server_tools.stop_process_by_port"),
            patch(
                "hiveweave.tools.dev_server_tools.allocate_project_port",
                return_value=8124,
            ),
            patch(
                "hiveweave.services.eval_seal.is_eval_sealed",
                return_value=False,
            ),
            patch(
                "hiveweave.services.eval_seal.sealed_bash_deny_for_workspace",
                return_value=None,
            ),
            patch(
                "hiveweave.services.acl_sandbox.service.spawn_confined",
                new=confined,
            ),
            patch(
                "hiveweave.services.acl_sandbox.integration.resolve_project_root",
                new=AsyncMock(return_value=str(tmp_path)),
            ),
            patch(
                "hiveweave.services.acl_sandbox.integration.build_confined_argv",
                side_effect=lambda c: ["pwsh", "-NoProfile", "-Command", c],
            ),
            patch(
                "hiveweave.tools.dev_server_tools.asyncio.sleep",
                new=AsyncMock(return_value=None),
            ),
            patch(
                "hiveweave.tools.dev_server_tools.pick_observed_listen_port",
                return_value=8124,
            ),
            patch("hiveweave.tools.dev_server_tools.register"),
        ):
            params = StartDevServerParams.model_validate({"preferredPort": 8124})
            await start_dev_server_tool(params, "agent-m03", str(tmp_path))

        assert confined.await_count == 1
        assert "env_extra" not in confined.await_args.kwargs

    def test_start_dev_server_descriptions_accurately_report_pwsh(self):
        import hiveweave.tools  # noqa: F401
        from hiveweave.tools.base import get_tool_def
        from hiveweave.tools.dev_server_tools import StartDevServerParams
        from hiveweave.tools.executor import TOOL_PARAM_SCHEMAS, get_tool_description

        tool_def = get_tool_def("start_dev_server")
        assert tool_def is not None
        llm_desc = get_tool_description("start_dev_server")
        schema_desc = TOOL_PARAM_SCHEMAS["start_dev_server"]["description"]
        env_desc = StartDevServerParams.model_fields["env"].description or ""

        for text in (tool_def.description, llm_desc, schema_desc):
            assert "is cmd.exe on windows" not in text.lower(), text
            assert "pwsh" in text.lower(), text
        assert "pwsh" in env_desc.lower(), env_desc


# ════════════════════════════════════════════════════════════════════
# 2. P0-5: python_script PYTHONPATH + fact="command_failed"
# ════════════════════════════════════════════════════════════════════


class TestPythonScriptPythonpathAndFacts:
    """P0-5: workspace root on PYTHONPATH + command_failed fact on non-zero/timeout."""

    def test_prepend_pythonpath_helper(self, tmp_path: Path):
        from hiveweave.tools.python_script import _prepend_pythonpath

        ws = str(tmp_path.resolve())
        assert _prepend_pythonpath(str(tmp_path), None) == ws
        assert _prepend_pythonpath(str(tmp_path), "") == ws
        other = str((tmp_path / "extra").resolve())
        combined = _prepend_pythonpath(str(tmp_path), other)
        assert combined == f"{ws}{os.pathsep}{other}"
        # Idempotent: does not duplicate workspace
        assert _prepend_pythonpath(str(tmp_path), combined) == combined

    @pytest.mark.asyncio
    async def test_native_script_imports_workspace_package_and_preserves_pythonpath(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        from hiveweave.services.acl_sandbox.policy import (
            R_NATIVE_CONFIG_OFF,
            make_decision,
        )
        from hiveweave.tools.python_script import (
            PythonScriptParams,
            python_script_execute,
        )

        pkg = tmp_path / "tidewater_pkg"
        pkg.mkdir()
        (pkg / "__init__.py").write_text("VALUE = 'ok-from-ws'\n", encoding="utf-8")
        extra_dir = tmp_path / "extra_lib"
        extra_dir.mkdir()
        (extra_dir / "extra_mod.py").write_text("TAG = 'from-extra'\n", encoding="utf-8")
        monkeypatch.setenv("PYTHONPATH", str(extra_dir))

        with (
            patch(
                "hiveweave.services.acl_sandbox.policy.resolve_spawn_decision",
                new=AsyncMock(return_value=make_decision(R_NATIVE_CONFIG_OFF)),
            ),
            patch(
                "hiveweave.tools.helpers.get_project_id",
                new=AsyncMock(return_value="proj-py"),
            ),
        ):
            res = await python_script_execute(
                PythonScriptParams(
                    script=(
                        "import tidewater_pkg, extra_mod\n"
                        "print(tidewater_pkg.VALUE, extra_mod.TAG)\n"
                    )
                ),
                "agent-py",
                str(tmp_path),
            )
        assert res.success is True, res.error
        assert "ok-from-ws from-extra" in res.output

    @pytest.mark.asyncio
    async def test_confined_script_forwards_workspace_pythonpath(self, tmp_path: Path):
        from hiveweave.services.acl_sandbox.policy import R_CONFINED, make_decision
        from hiveweave.tools.python_script import (
            PythonScriptParams,
            python_script_execute,
        )

        confined = AsyncMock(
            return_value={
                "stdout": "ok\n",
                "stderr": "",
                "exit_code": 0,
                "timed_out": False,
                "error": None,
            }
        )
        with (
            patch(
                "hiveweave.services.acl_sandbox.policy.resolve_spawn_decision",
                new=AsyncMock(return_value=make_decision(R_CONFINED)),
            ),
            patch(
                "hiveweave.services.acl_sandbox.service.spawn_confined",
                new=confined,
            ),
            patch(
                "hiveweave.services.acl_sandbox.integration.build_confined_argv",
                return_value=["pwsh", "-Command", "python x.py"],
            ),
            patch(
                "hiveweave.tools.helpers.get_project_id",
                new=AsyncMock(return_value="proj-py"),
            ),
        ):
            res = await python_script_execute(
                PythonScriptParams(script="print('ok')"),
                "agent-py",
                str(tmp_path),
            )
        assert res.success is True
        env_extra = confined.await_args.kwargs.get("env_extra") or {}
        pp = env_extra.get("PYTHONPATH", "")
        assert pp.split(os.pathsep)[0] == str(tmp_path.resolve())

    @pytest.mark.asyncio
    async def test_nonzero_and_timeout_stamp_command_failed_through_finalize(
        self, tmp_path: Path
    ):
        from hiveweave.services.acl_sandbox.policy import R_CONFINED, make_decision
        from hiveweave.tools.fact_positions import finalize_tool_result
        from hiveweave.tools.python_script import (
            PythonScriptParams,
            python_script_execute,
        )

        async def _run(mock_res: dict):
            with (
                patch(
                    "hiveweave.services.acl_sandbox.policy.resolve_spawn_decision",
                    new=AsyncMock(return_value=make_decision(R_CONFINED)),
                ),
                patch(
                    "hiveweave.services.acl_sandbox.service.spawn_confined",
                    new=AsyncMock(return_value=mock_res),
                ),
                patch(
                    "hiveweave.services.acl_sandbox.integration.build_confined_argv",
                    return_value=["pwsh", "-Command", "python x.py"],
                ),
                patch(
                    "hiveweave.tools.helpers.get_project_id",
                    new=AsyncMock(return_value="proj-py"),
                ),
            ):
                return await python_script_execute(
                    PythonScriptParams(script="raise ValueError('boom')"),
                    "agent-py",
                    str(tmp_path),
                )

        with capture_logs() as logs:
            tr_fail = await _run(
                {
                    "stdout": "",
                    "stderr": "ValueError: boom",
                    "exit_code": 1,
                    "timed_out": False,
                    "error": None,
                }
            )
            fin_fail = finalize_tool_result("python_script", tr_fail)

            tr_to = await _run(
                {
                    "stdout": "",
                    "stderr": "",
                    "exit_code": None,
                    "timed_out": True,
                    "error": None,
                }
            )
            fin_to = finalize_tool_result("python_script", tr_to)

        assert tr_fail.fact == "command_failed"
        assert fin_fail["fact"] == "command_failed"
        assert fin_fail["command_failed"] is True
        assert fin_fail["runner_failed"] is False

        assert tr_to.fact == "command_failed"
        assert fin_to["fact"] == "command_failed"
        assert fin_to["timeout_kind"] == "command"

        assert not [
            e for e in logs if e.get("event") == "fact_position_missing_at_finalize"
        ], logs


# ════════════════════════════════════════════════════════════════════
# 3. P0-3b: command_guard structural redirection stripping
# ════════════════════════════════════════════════════════════════════


class TestCommandGuardStructuralRedirectionStripping:
    """P0-3b: strip pure fd-dup & null redirections before predicate evaluation."""

    @pytest.mark.parametrize(
        "cmd",
        [
            "taskkill /PID 1234 /F 2>&1",
            "taskkill /PID 1234 /F 1>&2",
            "taskkill /PID 1234 /F >&1",
            "taskkill /PID 1234 /F >&2",
            "taskkill /PID 1234 /F *>&1",
            "taskkill /PID 1234 /F 2>nul",
            "taskkill /PID 1234 /F >nul",
            "taskkill /PID 1234 /F 2>/dev/null",
            "taskkill /PID 1234 /F >/dev/null",
            "taskkill /PID 1234 /F 2>$null",
            "taskkill /PID 1234 /F >$null",
            "taskkill /PID 1234 /F *>$null",
            "taskkill /PID 1234 /F 2> nul",
            "taskkill /PID 1234 /F > /dev/null",
            "taskkill /PID 1234 /F 2> $null",
        ],
    )
    def test_exact_pid_taskkill_with_pure_redirections_allowed(self, cmd: str):
        from hiveweave.services.command_guard import evaluate_command

        v = evaluate_command(cmd, protected=set())
        assert v.blocked is False, (cmd, v)

    @pytest.mark.parametrize(
        "cmd",
        [
            "taskkill /F /IM python.exe 2>&1",
            "taskkill /F /IM python.exe 2>$null",
            "taskkill /PID 1234 /F > out.txt",
            "taskkill /PID 1234 /F 2>err.log",
            "taskkill /PID 1234 /F >> C:/tmp/log.txt",
            'taskkill /PID 1234 /F "2>&1"',
        ],
    )
    def test_im_and_real_file_redirects_remain_blocked(self, cmd: str):
        from hiveweave.services.command_guard import evaluate_command

        v = evaluate_command(cmd, protected=set())
        assert v.blocked is True, (cmd, v)

    @pytest.mark.parametrize(
        "cmd",
        [
            "taskkill /PID $P /F 2>&1",
            "taskkill /PID $null /F",
            "kill $MYPID 2>/dev/null",
        ],
    )
    def test_indirect_pid_with_redirection_still_blocked(self, cmd: str):
        from hiveweave.services.command_guard import evaluate_command

        v = evaluate_command(cmd, protected=set())
        assert v.blocked is True
        assert v.rule == "__indirect_pid__"

    def test_protected_pid_and_other_predicates_with_redirections(self, tmp_path: Path):
        from hiveweave.services.command_guard import (
            evaluate_command,
            resolve_delete_landing,
        )

        # Protected PID stays blocked even with 2>&1 / 2>/dev/null
        v_prot = evaluate_command("taskkill /PID 4000 /F 2>&1", protected={4000})
        assert v_prot.blocked is True and v_prot.rule == "__protected_pid__"

        v_kprot = evaluate_command("kill 4000 2>/dev/null", protected={4000})
        assert v_kprot.blocked is True and v_kprot.rule == "__protected_pid__"

        # rm -rf / kill -9 predicates still catch dangerous flags with redirections
        v_rm = evaluate_command("rm -rf build 2>&1")
        assert v_rm.blocked is True and v_rm.rule == "rm"

        v_k9 = evaluate_command("kill -9 1234 2>&1", protected=set())
        assert v_k9.blocked is True and v_k9.rule == "kill"

        # resolve_delete_landing ignores pure null redirections (doesn't misread /dev/null as out-of-tree!)
        root = str(tmp_path)
        sub = tmp_path / "scratch"
        sub.mkdir()
        assert (
            resolve_delete_landing(
                f"rm -rf {sub} 2> /dev/null", boundary_root=root, cwd=root
            )
            is None
        )


# ════════════════════════════════════════════════════════════════════
# 4. P0-6: R2 dialect FP, sensitive-file FP, and Node --test ACL remedy
# ════════════════════════════════════════════════════════════════════

_M03_MOYU_PS_CMD = """\
$base='http://127.0.0.1:4331/api/v4'
function Login($u,$p){ $r=Invoke-WebRequest -UseBasicParsing -Method POST "$base/users/login" -ContentType 'application/json' -Body (@{login_id=$u;password=$p}|ConvertTo-Json); $t=$r.Headers['Token']; if($t -is [array]){$t=$t[0]}; return $t }
$found=@{files=@(); override=@(); code=@()}
foreach($t in $teams){
  foreach($id in $pj.order){
    $p = $pj.posts.$id
    if($p.metadata.files){ $found.files += [pscustomobject]@{ch=$c.name; id=$p.id; files=($p.metadata.files | ForEach-Object { "$($_.id)|$($_.name)" }) -join ';'} }
    if($p.message -match '```'){ $found.code += "$($c.name):$($p.id)" }
  }
}
"FILES=" + ($found.files | ConvertTo-Json -Compress -Depth 4)
"HEAD=" + $found.code
"""

_M03_TINGLAN_PS_CMD = (
    'git status --short; '
    '"HEAD=$(git rev-parse --short HEAD) main=$(git rev-parse --short main)"; '
    'git merge-base --is-ancestor HEAD main; '
    '"HEAD in main: $LASTEXITCODE"'
)

_M03_BAILU_SET_CONTENT_CMD = (
    'Set-Content -Path "$env:TEMP\\m1-login.json" '
    '-Value \'{"login_id":"ada","password":"ada-tidewater-1"}\' '
    '-Encoding ascii; curl.exe -s -i -m 8 -X POST '
    '-H "Content-Type: application/json" '
    '--data-binary "@$env:TEMP\\m1-login.json" '
    'http://127.0.0.1:8137/api/v4/users/login | Select-Object -First 25'
)


class TestBashDialectSensitiveAndNodeAclRemedy:
    """P0-6: eliminate R2 & sensitive-file false positives and provide Node ACL remedy."""

    @pytest.mark.parametrize(
        "cmd",
        [
            _M03_MOYU_PS_CMD,
            _M03_TINGLAN_PS_CMD,
            "@{login_id=$u; id=$p.id; head=1; sort='asc'}",
            "$h = @{\n  id = 42\n  head = 'abc'\n  cut = 'none'\n}",
            '"HEAD in main: $LASTEXITCODE"',
            "'grep is not run inside single quotes $(head -3 f)'",
        ],
    )
    def test_r2_false_positives_eliminated(self, cmd: str):
        from hiveweave.tools.bash import detect_untranslated_unix

        assert detect_untranslated_unix(cmd) is None, cmd

    @pytest.mark.parametrize(
        "cmd",
        [
            "if ($true) {\n  head -5 f.txt\n}",
            "@{id=1}; head -5 f.txt",
            '"x=$(head -3 f.txt)"',
            "FOO=bar python -m pytest -q",
            '"/usr/bin/sed" -i s/a/b/ f.txt',
        ],
    )
    def test_r2_true_positives_remain_blocked(self, cmd: str):
        from hiveweave.tools.bash import detect_untranslated_unix

        assert detect_untranslated_unix(cmd) is not None, cmd

    @pytest.mark.parametrize(
        "cmd",
        [
            _M03_BAILU_SET_CONTENT_CMD,
            'Set-Content "$env:TEMP\\m1-login.json" \'{"login_id":"ada","password":"ada-tidewater-1"}\'',
            'echo \'{"password":"secret"}\' > "$env:TEMP\\payload.json"',
            'Out-File -FilePath "$env:TEMP\\body.json" -InputObject \'{"api_key":"dummy"}\'',
        ],
    )
    def test_sensitive_guard_allows_json_payloads_to_normal_files(self, cmd: str):
        from hiveweave.tools.bash import _validate_command_safety

        blocked, reason = _validate_command_safety(cmd)
        assert blocked is False, (cmd, reason)

    @pytest.mark.parametrize(
        "cmd",
        [
            'Set-Content -Path .env -Value "FOO=bar"',
            'Set-Content .env "FOO=bar"',
            'Out-File -FilePath config/credentials.yaml -InputObject "k: v"',
            "cat .env",
            "echo ok && cat .env",
            'echo "x" > .env',
            "Remove-Item -Recurse -Force D:/proj/.env",
        ],
    )
    def test_sensitive_guard_still_blocks_real_sensitive_file_paths(self, cmd: str):
        from hiveweave.tools.bash import _validate_command_safety

        blocked, reason = _validate_command_safety(cmd)
        assert blocked is True, cmd
        assert "sensitive" in reason.lower(), reason

    def test_acl_node_test_remedy_unit(self):
        from hiveweave.services.acl_sandbox.integration import acl_node_test_remedy

        # Fires on unknown_acl for node --test / node.exe --test / npm test
        for cmd in (
            "node --test tests/console/unit/m4-logic.test.mjs",
            "node.exe --test t.mjs",
            "node --version; node --test t.mjs",
            "npm test",
        ):
            rem = acl_node_test_remedy(cmd, denied_by="unknown_acl")
            assert rem is not None and "--experimental-test-isolation=none" in rem
            assert "--test-isolation=none" in rem

        # Fires on spawn EPERM even without denied_by
        rem2 = acl_node_test_remedy(
            "node --test t.mjs", error_text="Error: spawn EPERM"
        )
        assert rem2 is not None and "--experimental-test-isolation=none" in rem2

        # Does NOT fire on file-lock unlink EPERM, non-node runners, or --test-mode
        assert (
            acl_node_test_remedy(
                "node --test t.mjs",
                denied_by="unknown_acl",
                error_text="EPERM: operation not permitted, unlink 'node_modules/.cache/x'",
            )
            is None
        )
        assert acl_node_test_remedy("pytest -q", denied_by="unknown_acl") is None
        assert (
            acl_node_test_remedy("node app.js --test-mode", denied_by="unknown_acl")
            is None
        )

    @pytest.mark.asyncio
    async def test_node_test_unknown_acl_surfaces_remedy_through_bash_tool(
        self, tmp_path: Path
    ):
        from hiveweave.services.acl_sandbox.policy import R_CONFINED, make_decision
        from hiveweave.tools.bash import BashParams, PWSH_TOOL_DESCRIPTION, pwsh_tool

        assert "--experimental-test-isolation=none" in PWSH_TOOL_DESCRIPTION

        fake_res = {
            "output": "✖ tests/m1.test.mjs\nError: EPERM",
            "stdout": "✖ tests/m1.test.mjs\nError: EPERM",
            "stderr": "",
            "exit_code": 1,
            "timed_out": False,
            "error": None,
            "denied_by": "unknown_acl",
            "blocked_by_environment": True,
        }
        with (
            patch(
                "hiveweave.services.acl_sandbox.policy.resolve_spawn_decision",
                new=AsyncMock(return_value=make_decision(R_CONFINED)),
            ),
            patch(
                "hiveweave.tools.bash._run_sandboxed",
                new=AsyncMock(return_value=fake_res),
            ),
            patch(
                "hiveweave.tools.helpers.get_project_id",
                new=AsyncMock(return_value=None),
            ),
        ):
            tr = await pwsh_tool(
                BashParams(command="node --test tests/m1.test.mjs"),
                "agent-fe",
                str(tmp_path),
            )
        d = tr.to_dict()
        assert d["success"] is False
        assert d["denied_by"] == "unknown_acl"
        assert "--experimental-test-isolation=none" in (d.get("remedy") or "")
        assert "--experimental-test-isolation=none" in (d.get("error") or "")


# ════════════════════════════════════════════════════════════════════
# 5. P1-4: Shell timeout fact, sealed_by wiring & clean non-shell logs
# ════════════════════════════════════════════════════════════════════


class TestShellTimeoutSealedByAndNonShellLogs:
    """P1-4: timeout fact, sealed_by wiring, and no ERROR spam on non-shell rejects."""

    @pytest.mark.asyncio
    async def test_bash_and_run_command_timeout_declare_command_failed(
        self, tmp_path: Path
    ):
        from hiveweave.services.acl_sandbox.policy import (
            R_NATIVE_CONFIG_OFF,
            make_decision,
        )
        from hiveweave.tools.bash import (
            BashParams,
            RunCommandParams,
            bash_tool,
            run_command_tool,
        )
        from hiveweave.tools.fact_positions import finalize_tool_result

        timeout_res = {
            "output": "",
            "stdout": "",
            "stderr": "",
            "exit_code": None,
            "timed_out": True,
            "error": None,
        }
        with (
            patch(
                "hiveweave.services.acl_sandbox.policy.resolve_spawn_decision",
                new=AsyncMock(return_value=make_decision(R_NATIVE_CONFIG_OFF)),
            ),
            patch(
                "hiveweave.tools.bash._run_sandboxed",
                new=AsyncMock(return_value=timeout_res),
            ),
            patch(
                "hiveweave.tools.helpers.get_project_id",
                new=AsyncMock(return_value=None),
            ),
            capture_logs() as logs,
        ):
            tr_bash = await bash_tool(
                BashParams(command="pytest tests/ -q", timeout=30000),
                "agent-to",
                str(tmp_path),
            )
            fin_bash = finalize_tool_result("pwsh", tr_bash)

            tr_rc = await run_command_tool(
                RunCommandParams(command="pytest tests/ -q", cwd="", timeout=30000),
                "agent-to",
                str(tmp_path),
            )
            fin_rc = finalize_tool_result("run_command", tr_rc)

        for name, tr, fin in (
            ("bash", tr_bash, fin_bash),
            ("run_command", tr_rc, fin_rc),
        ):
            assert tr.fact == "command_failed", name
            d = tr.to_dict()
            assert d["fact"] == "command_failed", (name, d)
            assert d["command_failed"] is True, (name, d)
            assert d["runner_failed"] is False, (name, d)
            assert d["timeout_kind"] == "command", (name, d)
            assert fin["fact"] == "command_failed", (name, fin)

        assert not [
            e for e in logs if e.get("event") == "fact_position_missing_at_finalize"
        ], logs

    def test_extract_denied_paths_handles_git_and_python_permission_denied(self):
        from hiveweave.tools.fact_positions import extract_denied_paths

        git_cfg = "error: could not lock config file D:/proj/.git/config: Permission denied"
        assert extract_denied_paths(git_cfg) == ["D:/proj/.git/config"]

        git_wt = (
            "fatal: could not create leading directories of "
            "'.hiveweave/worktrees/A821/.git': Permission denied"
        )
        assert extract_denied_paths(git_wt) == [".hiveweave/worktrees/A821/.git"]

        py_perm = "PermissionError: [Errno 13] Permission denied: 'D:\\proj\\.git\\config'"
        assert extract_denied_paths(py_perm) == ["D:\\proj\\.git\\config"]

        # Warning noise lines must remain excluded
        warn = "warning: could not open directory 'pytest-cache-files-x/': Permission denied"
        assert extract_denied_paths(warn) == []

    def test_sealed_by_wired_for_acl_lockdown_and_eval_seal(self):
        from hiveweave.services.acl_sandbox import service as S
        from hiveweave.tools.fact_positions import finalize_tool_result
        from hiveweave.tools.result import SEALED_BY_PREFIX, ToolResult

        # 1. eval_seal via funnel (both full seal and public_web_only mode)
        fin_eval = finalize_tool_result(
            "websearch",
            ToolResult.blocked_err(
                "Eval sealed: 'websearch' is disabled for a Harbor-comparable trial."
            ),
        )
        assert fin_eval["sealed_by"] == "eval_seal"

        fin_eval_public_web = finalize_tool_result(
            "websearch",
            ToolResult.blocked_err(
                "Eval sealed (public_web_only): 'websearch' is disabled — "
                "no public web search or fetch allowed."
            ),
        )
        assert fin_eval_public_web["sealed_by"] == "eval_seal"

        fin_eval_browse_egress = finalize_tool_result(
            "browse",
            ToolResult.blocked_err(
                "Eval sealed (public_web_only): browser navigation to external host "
                "'github.com' is disabled. Localhost / loopback URLs remain allowed."
            ),
        )
        assert fin_eval_browse_egress["sealed_by"] == "eval_seal"

        # 2. ACL lockdown via recorded boundary seal
        root = r"D:\proj\m03_seal_test"

        class _P:
            boundary_root = root
            project_root = root

        S._remember_sealed(_P(), [f"seal:{root}\\.git\\config"])
        fin_recorded = finalize_tool_result(
            "pwsh",
            {
                "success": False,
                "fact": "command_failed",
                "exit_code": 1,
                "enforcement": "confined",
                "enforcement_boundary": root,
                "error": f"error: could not lock config file {root}\\.git\\config: Permission denied",
            },
        )
        assert fin_recorded["denied_by"] == "sealed_git"
        assert fin_recorded["sealed_by"] == f"{SEALED_BY_PREFIX}{root}\\.git\\config"

        # 3. Post-restart recovery when in-memory _sealed_by_boundary has no entry
        fresh_root = r"D:\proj\m03_restarted_repo"
        fin_restart = finalize_tool_result(
            "pwsh",
            {
                "success": False,
                "fact": "command_failed",
                "exit_code": 1,
                "enforcement": "confined",
                "enforcement_boundary": fresh_root,
                "denied_by": "no_write_sid",
                "error": (
                    f"Set-Content: Access to the path "
                    f"'{fresh_root}\\.git\\hooks\\pre-commit' is denied."
                ),
            },
        )
        assert fin_restart["denied_by"] == "sealed_git"
        assert fin_restart["sealed_by"] == (
            f"{SEALED_BY_PREFIX}{fresh_root}\\.git\\hooks\\pre-commit"
        )

        # 4. Non-git confined denial must NOT fabricate sealed_by
        fin_regular = finalize_tool_result(
            "pwsh",
            {
                "success": False,
                "fact": "command_failed",
                "exit_code": 1,
                "enforcement": "confined",
                "enforcement_boundary": fresh_root,
                "denied_by": "no_write_sid",
                "error": f"Access to the path '{fresh_root}\\src\\app.py' is denied.",
            },
        )
        assert "sealed_by" not in fin_regular

    def test_non_shell_business_rejections_do_not_log_error_while_shell_still_does(
        self,
    ):
        from hiveweave.tools.fact_positions import finalize_tool_result
        from hiveweave.tools.result import ToolResult

        with capture_logs() as non_shell_logs:
            out_review = finalize_tool_result(
                "review_task",
                ToolResult.err("Approve blocked: implementer/assignee has no worktree path."),
            )
            out_submit = finalize_tool_result(
                "submit_task",
                ToolResult.err("submit_task attestation gate failed (unit): missing test_run"),
            )
            out_dispatch = finalize_tool_result(
                "dispatch_task",
                ToolResult.err("拒绝跨级派活：只能联系直属下属。"),
            )
            out_browse = finalize_tool_result(
                "browse",
                ToolResult.err("ERR_CONNECTION_REFUSED"),
            )

        assert out_review["fact"] == "outcome_unknown"
        assert out_submit["denied_by"] == "attestation_mismatch"
        assert out_dispatch["denied_by"] == "cross_level"
        assert out_browse["fact"] == "outcome_unknown"
        assert out_browse.get("unclassified_sample"), "observability sample preserved"

        error_events = [e for e in non_shell_logs if e.get("log_level") == "error"]
        assert not error_events, f"Non-shell rejections must not emit ERROR logs: {error_events}"

        # Contrast: real shell tool missing fact MUST still fail loud at ERROR level
        with capture_logs() as shell_logs:
            out_shell = finalize_tool_result(
                "pwsh", {"success": False, "error": "unexpected missing fact"}
            )
        assert out_shell["fact"] == "outcome_unknown"
        assert any(
            e.get("event") == "fact_position_missing_at_finalize"
            and e.get("log_level") == "error"
            for e in shell_logs
        ), shell_logs
