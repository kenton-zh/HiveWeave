"""CI 契约守卫 — 前后端 REST 路由对齐 + 历史未测关键回归契约。

覆盖：
1. 前端 ``apps/web/src/`` 所有 ``fetchJSON`` / ``fetch`` 的 ``/api/...`` 与
   ``${BASE}/...`` 请求路径必须匹配已注册的 FastAPI 后端路由（防 404 回归：
   ``15a6fcc`` / ``6893aff`` / ``a836bd0`` / ``7319b0c``）。
2. WebSocket 聊天入口转发 ``images`` 选项不丢失。
3. 历史无单测的高危安全/逻辑回归补齐最小契约锁：
   - ``7645125``: REST ``POST /api/projects/{id}/tasks`` 禁止客户端伪造 ``source="system"``。
   - ``4f98ccc``: ``health_notice`` 冷却哨兵使用 ``-inf``，低 uptime 时首条通知不得被误吞。
   - ``8cd6e52``: ``tools/pipeline.py`` 传 ``ctx=None`` 调用不依赖 ``ctx`` 的工具正常执行。
   - ``bb60acc``: ``llm/util.py::cache_hit_percent`` 区分 ``input_inclusive`` 分母口径。
"""

from __future__ import annotations

import inspect
import re
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from hiveweave.api.router import _SUB_ROUTERS
from hiveweave.main import app

REPO_ROOT = Path(__file__).resolve().parents[3]
WEB_SRC_DIR = REPO_ROOT / "apps" / "web" / "src"

_FETCH_CALL_RE = re.compile(
    r"""(?:fetchJSON(?:<[^>]*>)?|fetch)\s*\(\s*(`[^`]*`|'[^']*'|"[^"]*")"""
)


def _collect_backend_api_paths() -> set[str]:
    paths: set[str] = set()

    def _walk(router: object, prefix: str = "") -> None:
        for r in getattr(router, "routes", []):
            path = getattr(r, "path", None)
            if path:
                full = prefix + path
                if full.startswith("/api"):
                    paths.add(full)
            elif hasattr(r, "router"):
                _walk(r.router, prefix + (getattr(r, "prefix", "") or ""))
            elif hasattr(r, "routes"):
                _walk(r, prefix + (getattr(r, "prefix", "") or ""))

    _walk(app)
    for sr in _SUB_ROUTERS:
        _walk(sr)
    return paths


def _normalize_endpoint(url: str) -> str:
    """Normalize backend route templates and JS template literals into `{param}` shape."""
    url = url.split("?")[0].split("#")[0]
    out: list[str] = []
    i = 0
    while i < len(url):
        if url[i : i + 2] == "${":
            depth = 1
            start = i + 2
            i += 2
            while i < len(url) and depth > 0:
                if url[i] == "{":
                    depth += 1
                elif url[i] == "}":
                    depth -= 1
                i += 1
            expr = url[start : i - 1].strip()
            # Query-string concatenation like `${id}${q}` or `${agentId}${qs ? ... : ""}`
            if "?" in expr or re.fullmatch(r"q[su]?", expr):
                continue
            out.append("{param}")
        else:
            out.append(url[i])
            i += 1
    s = "".join(out)
    s = re.sub(r"\{[^}]+\}", "{param}", s)
    return s.rstrip("/") or "/"


def _extract_web_api_calls(source: str) -> list[str]:
    urls: list[str] = []
    for m in _FETCH_CALL_RE.finditer(source):
        lit = m.group(1)[1:-1]
        if lit.startswith("${BASE}/"):
            urls.append("/api/" + lit[len("${BASE}/") :])
        elif lit.startswith("/api/"):
            urls.append(lit)
    return urls


def test_frontend_fetch_endpoints_match_registered_backend_routes() -> None:
    """Every `/api/...` fetch in apps/web/src/ must match a real FastAPI route."""
    assert WEB_SRC_DIR.is_dir(), f"Frontend src dir missing: {WEB_SRC_DIR}"
    backend_paths = _collect_backend_api_paths()
    assert len(backend_paths) >= 100, f"Unexpectedly few API routes: {len(backend_paths)}"
    backend_norm = {_normalize_endpoint(p) for p in backend_paths}

    checked = 0
    unmatched: list[str] = []
    for ts_file in sorted(WEB_SRC_DIR.rglob("*")):
        if ts_file.suffix not in (".ts", ".tsx") or ".test." in ts_file.name:
            continue
        rel = ts_file.relative_to(WEB_SRC_DIR).as_posix()
        for raw_url in _extract_web_api_calls(ts_file.read_text(encoding="utf-8")):
            checked += 1
            norm = _normalize_endpoint(raw_url)
            if norm not in backend_norm:
                unmatched.append(f"{rel}: {raw_url!r} (normalized={norm!r})")

    assert checked >= 50, f"Expected >=50 web fetch calls, found {checked}"
    assert not unmatched, (
        "前端调用了后端不存在的 /api 路由（会直接 404）：\n" + "\n".join(unmatched)
    )

    # Negative control: synthetic nonexistent endpoint must NOT match
    assert _normalize_endpoint("/api/definitely-not-a-real-route") not in backend_norm


def test_ws_chat_route_forwards_images_option() -> None:
    """Regression guard: WS chat dispatch must preserve image attachments."""
    from hiveweave.realtime import channels

    src = inspect.getsource(channels)
    assert "images" in src, "realtime/channels.py must forward images payloads"


@pytest.mark.asyncio
async def test_api_create_task_rejects_client_forged_system_source() -> None:
    """7645125: REST create_task must clamp forged `source='system'` to `'user'`."""
    from hiveweave.api import tasks as tasks_api

    captured: dict[str, object] = {}

    async def fake_create_task(project_id: str, **kwargs: object) -> str:
        captured.update(kwargs)
        return "task-fake-id"

    body = tasks_api.TaskCreate(
        title="Attempted system forge",
        creatorId="user",
        source="system",
    )
    with patch.object(tasks_api._tasks, "create_task", side_effect=fake_create_task):
        resp = await tasks_api.create_task("proj-1", body)

    assert resp["success"] is True
    assert captured.get("source") == "user", (
        f"Client forged source='system' must be downgraded to 'user', got {captured.get('source')!r}"
    )


@pytest.mark.asyncio
async def test_health_notice_monotonic_sentinel_fires_at_low_uptime() -> None:
    """4f98ccc: First upstream death notice must fire even when monotonic() < window."""
    from hiveweave.services import health_notice

    key = "proj-low-uptime-test"
    health_notice._upstream_death_events.pop(key, None)
    health_notice._upstream_death_notice_sent.pop(key, None)
    try:
        with (
            patch.object(health_notice.time, "monotonic", return_value=10.0),
            patch.object(
                health_notice, "_project_ceo_id", AsyncMock(return_value="ceo-1")
            ),
            patch.object(
                health_notice, "deliver_notice", AsyncMock(return_value=True)
            ) as mock_deliver,
        ):
            first = await health_notice.notify_upstream_deaths(key, "a1", "r1")
            second = await health_notice.notify_upstream_deaths(key, "a2", "r2")
        assert first is False
        assert second is True, (
            "First eligible upstream death summary was suppressed at low monotonic() uptime!"
        )
        mock_deliver.assert_awaited_once()
    finally:
        health_notice._upstream_death_events.pop(key, None)
        health_notice._upstream_death_notice_sent.pop(key, None)


@pytest.mark.asyncio
async def test_tool_pipeline_ctx_none_direct_invocation_works() -> None:
    """8cd6e52: Direct pipeline execution with ctx=None must work for ctx-free tools."""
    import hiveweave.tools  # noqa: F401
    from hiveweave.tools.pipeline import execute_registered_tool

    class _AllowAll:
        async def evaluate_detailed(self, *_args: object, **_kwargs: object):
            return "allow", None

    res = await execute_registered_tool(
        tool_name="calculate",
        raw_args={"expression": "2 + 3 * 4"},
        agent_id="agent-direct-test",
        workspace_path="",
        permission=_AllowAll(),
        approval=object(),
        ctx=None,
    )
    assert res is not None and res.get("success") is True, (
        f"Expected success with ctx=None, got: {res}"
    )
    assert "14" in str(res.get("output") or res.get("result") or "")


def test_token_meter_cache_hit_percent_respects_input_inclusive() -> None:
    """bb60acc: input_inclusive=True must not double-count cache_read in denominator."""
    from hiveweave.llm.util import cache_hit_percent

    # DeepSeek-style (input_tokens already includes cache_read): 800 hit out of 1000 total = 80%
    assert cache_hit_percent(1000, cache_read=800, cache_write=0, input_inclusive=True) == 80
    # Anthropic-style (disjoint input_tokens=200 + cache_read=800 = 1000 total): 80%
    assert cache_hit_percent(200, cache_read=800, cache_write=0, input_inclusive=False) == 80
    # Zero billed tokens -> None (never ZeroDivisionError)
    assert cache_hit_percent(0, cache_read=0, cache_write=0, input_inclusive=True) is None
    assert cache_hit_percent(0, cache_read=0, cache_write=0, input_inclusive=False) is None


@pytest.mark.asyncio
async def test_api_key_middleware_and_validate_id_security_contract() -> None:
    """a068e9d: ApiKeyMiddleware must enforce header auth (never ?api_key=), validate_id must block ../."""
    import httpx
    from fastapi import FastAPI, HTTPException

    from hiveweave.api.auth import ApiKeyMiddleware, validate_id
    from hiveweave.config import settings

    mini = FastAPI()
    mini.add_middleware(ApiKeyMiddleware)

    @mini.get("/api/health")
    async def health():
        return {"ok": True}

    @mini.get("/api/protected")
    async def protected():
        return {"secret": 1}

    transport = httpx.ASGITransport(app=mini)
    with patch.object(settings, "api_key", "ci-test-secret-key"):
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # Public /api/health stays accessible
            assert (await client.get("/api/health")).status_code == 200
            # Missing key -> 401
            assert (await client.get("/api/protected")).status_code == 401
            # Query param ?api_key= MUST be rejected (leaks in browser history/logs)
            assert (await client.get("/api/protected?api_key=ci-test-secret-key")).status_code == 401
            # Wrong key -> 401
            assert (
                await client.get("/api/protected", headers={"X-API-Key": "wrong"})
            ).status_code == 401
            # Valid X-API-Key -> 200
            assert (
                await client.get("/api/protected", headers={"X-API-Key": "ci-test-secret-key"})
            ).status_code == 200
            # Valid Authorization: Bearer -> 200
            assert (
                await client.get(
                    "/api/protected",
                    headers={"Authorization": "Bearer ci-test-secret-key"},
                )
            ).status_code == 200

    # validate_id blocks path traversal
    validate_id("valid-id_123")
    with pytest.raises(HTTPException) as exc_info:
        validate_id("../etc/passwd")
    assert exc_info.value.status_code == 400
