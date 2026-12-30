#!/usr/bin/env python3
"""Fast local CI quality-gate runner matching .github/workflows/ci.yml.

Runs static analysis, dual-platform typechecks, AST/schema/wiring/API/platform
CI guards, and frontend lint/test/build in one command.

Usage:
    python scripts/ci_check.py                  # Full fast CI (~35s)
    python scripts/ci_check.py --backend-only   # Python ruff, mypy (win32+linux), guards
    python scripts/ci_check.py --frontend-only  # Web eslint, vitest, tsc+vite build
    python scripts/ci_check.py --full-pytest    # Also run full xdist backend test suite
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
BACKEND_DIR = REPO_ROOT / "apps" / "hiveweave-py"

CI_GUARD_TESTS: tuple[str, ...] = (
    "tests/test_ci_db_invariants.py",
    "tests/test_ci_tool_wiring_invariants.py",
    "tests/test_ci_api_contract.py",
    "tests/test_ci_platform_guards.py",
    "tests/test_ci_repo_hygiene.py",
    "tests/test_spawn_funnel_guard.py",
    "tests/test_commit_license_guard.py",
    "tests/test_silent_except_ratchet.py",
    "tests/test_text_judge_ratchet.py",
    "tests/test_schema_ddl_migration_sync.py",
    "tests/test_tool_schema_coverage.py",
    "tests/test_tool_contract_single_source_b6.py",
    "tests/test_prompts_only_name_real_tools.py",
    "tests/test_prompt_sync_tripwires_b5.py",
    "tests/test_git_callsites_anchored.py",
    "tests/test_git_spawn_hardening_guard.py",
)


def _prepare_env() -> dict[str, str]:
    """Ensure portable Node 22 is prepended on Windows if system node != v22."""
    env = os.environ.copy()
    if sys.platform == "win32":
        local_app_data = env.get("LOCALAPPDATA", "")
        if local_app_data:
            portable_node = Path(local_app_data) / "Programs" / "node-v22.20.0-win-x64"
            if portable_node.is_dir():
                env["PATH"] = f"{portable_node}{os.pathsep}{env.get('PATH', '')}"
    return env


def _resolve_cmd(cmd: list[str], env: dict[str, str]) -> list[str]:
    """Resolve executable on Windows (e.g. pnpm.cmd) so shell=False works reliably."""
    exe = cmd[0]
    found = shutil.which(exe, path=env.get("PATH"))
    if found:
        return [found, *cmd[1:]]
    return cmd


def _run_step(
    label: str,
    cmd: list[str],
    *,
    cwd: Path,
    env: dict[str, str],
) -> tuple[str, bool, float]:
    print(f"\n=== [CI] {label} ===", flush=True)
    resolved = _resolve_cmd(cmd, env)
    t0 = time.monotonic()
    proc = subprocess.run(resolved, cwd=str(cwd), env=env, check=False)
    elapsed = time.monotonic() - t0
    ok = proc.returncode == 0
    status = "PASS" if ok else f"FAIL (exit {proc.returncode})"
    print(f"--- [{status}] {label} ({elapsed:.1f}s) ---", flush=True)
    return label, ok, elapsed


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run HiveWeave local CI checks.")
    parser.add_argument("--backend-only", action="store_true", help="Run only Python backend gates")
    parser.add_argument("--frontend-only", action="store_true", help="Run only Web frontend gates")
    parser.add_argument(
        "--full-pytest",
        action="store_true",
        help="Also run the full backend xdist pytest suite (pre-push)",
    )
    args = parser.parse_args(argv)

    run_backend = not args.frontend_only
    run_frontend = not args.backend_only
    env = _prepare_env()

    results: list[tuple[str, bool, float]] = []
    t_total = time.monotonic()

    if run_backend:
        results.append(
            _run_step(
                "Python Ruff Lint",
                ["uv", "run", "ruff", "check", "src/hiveweave/"],
                cwd=BACKEND_DIR,
                env=env,
            )
        )
        results.append(
            _run_step(
                "Python Mypy (win32)",
                ["uv", "run", "mypy", "src/hiveweave/", "--ignore-missing-imports", "--platform", "win32"],
                cwd=BACKEND_DIR,
                env=env,
            )
        )
        results.append(
            _run_step(
                "Python Mypy (linux)",
                ["uv", "run", "mypy", "src/hiveweave/", "--ignore-missing-imports", "--platform", "linux"],
                cwd=BACKEND_DIR,
                env=env,
            )
        )
        results.append(
            _run_step(
                "Commit-License AST Guard",
                ["uv", "run", "python", str(REPO_ROOT / "scripts" / "verify_commit_license.py")],
                cwd=BACKEND_DIR,
                env=env,
            )
        )
        results.append(
            _run_step(
                "Provider Presets Invariants",
                ["uv", "run", "python", str(REPO_ROOT / "scripts" / "check_provider_presets.py")],
                cwd=BACKEND_DIR,
                env=env,
            )
        )
        results.append(
            _run_step(
                f"Python CI Static/AST/Contract Guards ({len(CI_GUARD_TESTS)} suites)",
                ["uv", "run", "pytest", *CI_GUARD_TESTS, "-q", "-p", "no:randomly"],
                cwd=BACKEND_DIR,
                env=env,
            )
        )
        if args.full_pytest:
            results.append(
                _run_step(
                    "Full Backend Pytest Suite (xdist -n 8)",
                    [
                        "uv",
                        "run",
                        "pytest",
                        "tests/",
                        "-q",
                        "-p",
                        "no:randomly",
                        "-n",
                        "8",
                        "--dist",
                        "loadfile",
                    ],
                    cwd=BACKEND_DIR,
                    env=env,
                )
            )

    if run_frontend:
        results.append(
            _run_step(
                "Frontend ESLint (+ custom HiveWeave AST rules)",
                ["pnpm", "--filter", "@hiveweave/web", "lint"],
                cwd=REPO_ROOT,
                env=env,
            )
        )
        results.append(
            _run_step(
                "Frontend Vitest Suite",
                ["pnpm", "--filter", "@hiveweave/web", "test"],
                cwd=REPO_ROOT,
                env=env,
            )
        )
        results.append(
            _run_step(
                "Frontend Typecheck & Build (tsc -b && vite build)",
                ["pnpm", "--filter", "@hiveweave/web", "build"],
                cwd=REPO_ROOT,
                env=env,
            )
        )

    total_elapsed = time.monotonic() - t_total
    failed = [r for r in results if not r[1]]

    print("\n================ CI SUMMARY ================")
    for label, ok, elapsed in results:
        mark = "PASS" if ok else "FAIL"
        print(f"  [{mark}] {label:<56} {elapsed:5.1f}s")
    print(f"Total: {len(results) - len(failed)}/{len(results)} passed in {total_elapsed:.1f}s")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
