"""toolchain.* 探测项（LAZY — 只影响诊断展示，首访真跑并缓存）。"""
from __future__ import annotations

import shutil

from ..runner import run_command
from ..types import CapabilityLevel, CapabilityUnavailableError, ProbeResult


def _version_probe(
    name: str, argv: list[str], *, timeout_s: float
) -> ProbeResult:
    """git/node/npm 共用的版本探测模板：exit 0 → full，带版本号。"""
    proc = run_command(argv, timeout_s=timeout_s)
    version = (proc.stdout or "").strip().splitlines()
    version_text = version[0] if version else ""
    if proc.returncode != 0:
        raise CapabilityUnavailableError(
            f"{argv[0]} --version exited {proc.returncode}: "
            f"{(proc.stderr or '').strip()[:200]}",
            probe=name,
            reason="tool-exit-nonzero",
        )
    return ProbeResult(
        name=name,
        level=CapabilityLevel.FULL,
        detail=version_text,
        data={"version": version_text, "path": shutil.which(argv[0]) or ""},
    )


def probe_toolchain_git(*, timeout_s: float = 5.0, **_) -> ProbeResult:
    return _version_probe("toolchain.git", ["git", "--version"], timeout_s=timeout_s)


def probe_toolchain_node(*, timeout_s: float = 5.0, **_) -> ProbeResult:
    return _version_probe("toolchain.node", ["node", "--version"], timeout_s=timeout_s)


def probe_toolchain_npm(*, timeout_s: float = 5.0, **_) -> ProbeResult:
    return _version_probe("toolchain.npm", ["npm", "--version"], timeout_s=timeout_s)


def build_sandbox_toolchain_advisory() -> str:
    """生成一次性只读宿主工具链与受限令牌边界提示（绝不阻断启动）。"""
    import sys
    from hiveweave.config import settings

    bins = {name: bool(shutil.which(name)) for name in ("git", "node", "npm", "uv", "python")}
    present = [k for k, ok in bins.items() if ok]
    missing = [k for k, ok in bins.items() if not ok]
    parts = [f"Host tools detected: {', '.join(present) or 'none'}"]
    if missing:
        parts.append(f"missing: {', '.join(missing)}")
    if sys.platform == "win32" and getattr(settings, "acl_sandbox", True):
        parts.append(
            "Windows ACL sandbox notes: avoid bash.exe (.sh signal pipe Win32 error 5) "
            "and piped child-process runners; use native pwsh/python or "
            "`node --test --experimental-test-isolation=none` when needed."
        )
    return "[Host Env Advisory] " + "; ".join(parts) + "."


def probe_toolchain_sandbox_env(*, timeout_s: float = 5.0, **_) -> ProbeResult:
    """P2-11（TEST_DSH_96）：汇总当前可用工具链与受限沙箱注意事项（不阻断）。"""
    detail = build_sandbox_toolchain_advisory()
    return ProbeResult(
        name="toolchain.sandbox_env",
        level=CapabilityLevel.FULL,
        detail=detail,
        data={"advisory": detail},
    )
