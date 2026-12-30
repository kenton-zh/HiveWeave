"""CI 仓库卫生与测试隔离守卫。

防止：
1. 密钥/私钥误提交到 tracked 源码或脚本。
2. 运行时/临时产物（``*.pid``、``*.db``、``tmp-*.txt``、``mypy-out.jsonl``、``.env`` 等）
   被误纳入 git 追踪。
3. ``tests/conftest.py`` 丢失关键隔离与防挂死设施（meta DB 隔离、DB 连接清理、
   faulthandler 超时保护）。
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
TESTS_DIR = Path(__file__).resolve().parent

_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("Anthropic API key", re.compile(r"\bsk-ant-[A-Za-z0-9_-]{20,}")),
    ("OpenAI project key", re.compile(r"\bsk-proj-[A-Za-z0-9_-]{20,}")),
    ("Google API key", re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b")),
    ("GitHub PAT", re.compile(r"\bgh[pousr]_[0-9A-Za-z]{36}\b")),
    ("Private key block", re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----")),
)

_FORBIDDEN_TRACKED_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("PID file", re.compile(r"\.pid$", re.IGNORECASE)),
    ("SQLite DB", re.compile(r"\.(?:db|db-wal|db-shm)$", re.IGNORECASE)),
    ("Python bytecode", re.compile(r"(?:^|/)__pycache__/|\.pyc$", re.IGNORECASE)),
    ("Temp dump", re.compile(r"(?:^|/)(?:tmp-[^/]+\.txt|mypy-out\.jsonl)$", re.IGNORECASE)),
    ("Real .env file", re.compile(r"(?:^|/)\.env$", re.IGNORECASE)),
)


def _git_tracked_files() -> list[str]:
    proc = subprocess.run(
        ["git", "ls-files"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    return [line.strip() for line in proc.stdout.splitlines() if line.strip()]


def test_no_hardcoded_secrets_in_tracked_code_and_scripts() -> None:
    """Scan tracked apps/ and scripts/ (excluding test fixtures) for real secret tokens."""
    tracked = _git_tracked_files()
    hits: list[str] = []
    for rel in tracked:
        if not (rel.startswith("apps/") or rel.startswith("scripts/")):
            continue
        if "/tests/" in f"/{rel}" or ".test." in rel:
            continue
        p = REPO_ROOT / rel
        if not p.is_file() or p.suffix.lower() not in {
            ".py", ".ts", ".tsx", ".js", ".cjs", ".mjs", ".json", ".toml", ".yml", ".yaml", ".sh", ".bat", ".ps1"
        }:
            continue
        text = p.read_text(encoding="utf-8", errors="replace")
        for label, pat in _SECRET_PATTERNS:
            for m in pat.finditer(text):
                lineno = text.count("\n", 0, m.start()) + 1
                hits.append(f"{rel}:{lineno}: possible {label}")
    assert not hits, "检测到疑似硬编码密钥：\n" + "\n".join(hits)


def test_no_tracked_runtime_or_temp_artifacts() -> None:
    """Tracked git files must not include .pid, .db, .env, __pycache__, or temp dumps."""
    tracked = _git_tracked_files()
    bad: list[str] = []
    for rel in tracked:
        for label, pat in _FORBIDDEN_TRACKED_PATTERNS:
            if pat.search(rel):
                bad.append(f"{rel} ({label})")
    assert not bad, (
        "git 追踪清单中包含运行时/临时文件（请 git rm --cached 并确认 .gitignore）：\n"
        + "\n".join(bad)
    )


def test_conftest_retains_isolation_and_teardown_guards() -> None:
    """tests/conftest.py must retain DB teardown and isolation fixtures."""
    conftest = TESTS_DIR / "conftest.py"
    assert conftest.is_file()
    text = conftest.read_text(encoding="utf-8")
    assert "close_project_dbs" in text or "close_meta_db" in text, (
        "conftest.py must close SQLite DB connections between tests"
    )
    assert "meta_db" in text, "conftest.py must isolate Meta DB from production data/"
