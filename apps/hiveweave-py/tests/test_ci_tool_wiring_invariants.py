"""CI 静态与契约守卫 — 工具注册表、角色权限、沙箱边界与 LLM 线格式纯度。

防止历史多类高发故障：
1. 幽灵工具名漂移（``3d46624`` / ``95232b1``）：角色工具集、``TOOL_PARAM_SCHEMAS``、
   ``DOOM_LOOP_TOOL_LIMITS``、``DOOM_LOOP_READONLY_TOOLS``、``TOOL_CAPABILITY``、
   ``EXEMPT_TOOLS`` 中禁止出现未注册的工具名。
2. 工具注册后漏进所有角色白名单（曾导致 ``run_smoke`` / ``remove_task_dependency`` /
   ``deliver_patch`` 虽已注册却对全员不可见）：每个 ``@tool`` 必须至少对一个角色
   预设或 ``MEETING_RUNNER_TOOLS`` 可达。
3. 能力硬门漏映射（42 轮 P1）：直接在 CI 运行 ``assert_all_tools_mapped()``。
4. 角色预设 ↔ 硬门一致性：验证典型 ceo / hr / coordinator / qa / executor 的可见工具集。
5. ACL 沙箱 ``ENTRY_BOUNDARY`` 完备性：所有命令/脚本/dev-server 入口皆已登记。
6. LLM 线格式纯度（``c81bbba`` / ``740a2fc``）：参数化测试全部 5 个 ``FORMAT_HANDLERS``，
   确保内部事实位（``fact`` / ``denied_by`` / ``runner_failed`` 等）永不泄漏到线格式 JSON。
"""

from __future__ import annotations

import json
from typing import Any

import pytest

import hiveweave.tools  # noqa: F401 — ensure all @tool decorators execute
from hiveweave.llm.provider import FORMAT_HANDLERS, ApiFormat
from hiveweave.llm.streamer.doom_loop import (
    DOOM_LOOP_READONLY_TOOLS,
    DOOM_LOOP_TOOL_LIMITS,
)
from hiveweave.services.acl_sandbox.policy import ENTRY_BOUNDARY
from hiveweave.services.permission import (
    ALL_TOOLS,
    CEO_TOOLS,
    COORDINATOR_BUILDER_TOOLS,
    COORDINATOR_ONLY_TOOLS,
    EXECUTOR_BASE_TOOLS,
    HR_TOOLS,
    READONLY_TOOLS,
    READWRITE_TOOLS,
    permission_service,
)
from hiveweave.services.policy import MEETING_RUNNER_TOOLS, TOOL_CAPABILITY
from hiveweave.services.tool_capability_check import (
    EXEMPT_TOOLS,
    assert_all_tools_mapped,
)
from hiveweave.tools.base import list_tool_names
from hiveweave.tools.executor import TOOL_PARAM_SCHEMAS

# Legacy 6-suite review/test tools implemented directly in ToolExecutor._dispatch
_LEGACY_REVIEW_TOOLS = frozenset({
    "run_code_review",
    "run_security_audit",
    "run_perf_audit",
    "run_full_review",
    "run_tests",
    "review",
})

# Internal metadata keys that may live on in-memory tool result dicts / messages
# but must NEVER be serialized onto the wire payload sent to an LLM provider.
_INTERNAL_FACT_KEYS = frozenset({
    "fact",
    "denied_by",
    "runner_failed",
    "command_failed",
    "timeout_kind",
    "timeout_ms",
    "blocked",
    "blocked_by_environment",
    "execution_mode",
    "enforcement",
    "enforcement_level",
    "enforcement_reason",
    "enforcement_boundary",
    "git_hardened",
})


def _known_tool_names() -> frozenset[str]:
    return frozenset(list_tool_names()) | _LEGACY_REVIEW_TOOLS


def test_no_phantom_tool_names_in_registries_and_allowlists() -> None:
    """Zero phantom/stale tool names in permission presets, doom loop, schemas, or policy."""
    known = _known_tool_names()
    tables: dict[str, set[str] | frozenset[str]] = {
        "CEO_TOOLS": CEO_TOOLS,
        "HR_TOOLS": HR_TOOLS,
        "COORDINATOR_BUILDER_TOOLS": COORDINATOR_BUILDER_TOOLS,
        "COORDINATOR_ONLY_TOOLS": COORDINATOR_ONLY_TOOLS,
        "EXECUTOR_BASE_TOOLS": EXECUTOR_BASE_TOOLS,
        "READONLY_TOOLS": READONLY_TOOLS,
        "READWRITE_TOOLS": READWRITE_TOOLS,
        "ALL_TOOLS": ALL_TOOLS,
        "TOOL_PARAM_SCHEMAS": set(TOOL_PARAM_SCHEMAS.keys()),
        "DOOM_LOOP_TOOL_LIMITS": set(DOOM_LOOP_TOOL_LIMITS.keys()),
        "DOOM_LOOP_READONLY_TOOLS": DOOM_LOOP_READONLY_TOOLS,
        "TOOL_CAPABILITY": set(TOOL_CAPABILITY.keys()),
        "EXEMPT_TOOLS": EXEMPT_TOOLS,
    }
    phantoms: list[str] = []
    for table_name, names in tables.items():
        unknown = sorted(set(names) - known)
        if unknown:
            phantoms.append(f"{table_name}: {unknown}")
    assert not phantoms, (
        "发现未注册的幽灵工具名（工具改名/删除后残留）：\n" + "\n".join(phantoms)
    )


def test_every_registered_tool_is_reachable_by_some_role_or_meeting_runner() -> None:
    """Every @tool must be exposed in at least one role preset or MEETING_RUNNER_TOOLS."""
    registered = set(list_tool_names())
    reachable = (
        set(CEO_TOOLS)
        | set(HR_TOOLS)
        | set(COORDINATOR_BUILDER_TOOLS)
        | set(COORDINATOR_ONLY_TOOLS)
        | set(EXECUTOR_BASE_TOOLS)
        | set(READWRITE_TOOLS)
        | set(ALL_TOOLS)
        | set(MEETING_RUNNER_TOOLS)
    )
    orphans = sorted(registered - reachable)
    assert not orphans, (
        "发现已注册 @tool 未进入任何角色工具白名单（对所有 agent 不可见/被权限拒绝）："
        f"{orphans}"
    )


def test_tool_capability_mapping_complete_in_ci() -> None:
    """Run startup capability coverage check in CI (prevents unmapped hard-gate bypass)."""
    assert_all_tools_mapped()


def test_canonical_role_presets_consistent_with_hard_gates() -> None:
    """Verify canonical role families expose expected tools and respect hard gates."""
    ceo = {"id": "a-ceo", "role": "ceo", "permission_type": "ceo", "permission_mode": "full"}
    hr = {"id": "a-hr", "role": "hr", "permission_type": "hr", "permission_mode": "readonly"}
    coord = {
        "id": "a-coord",
        "role": "qa_lead",
        "permission_type": "coordinator",
        "permission_mode": "readwrite",
    }
    qa = {
        "id": "a-qa",
        "role": "qa_engineer",
        "permission_type": "executor",
        "permission_mode": "readwrite",
    }
    executor = {
        "id": "a-exec",
        "role": "developer",
        "permission_type": "executor",
        "permission_mode": "readwrite",
    }

    ceo_vis = set(permission_service.get_tools_for_agent(ceo))
    hr_vis = set(permission_service.get_tools_for_agent(hr))
    coord_vis = set(permission_service.get_tools_for_agent(coord))
    qa_vis = set(permission_service.get_tools_for_agent(qa))
    exec_vis = set(permission_service.get_tools_for_agent(executor))

    # run_smoke: TEST_RUN gate -> visible to qa_lead/coord, qa, executor; hidden from ceo/hr
    assert "run_smoke" in coord_vis
    assert "run_smoke" in qa_vis
    assert "run_smoke" in exec_vis
    assert "run_smoke" not in ceo_vis
    assert "run_smoke" not in hr_vis

    # remove_task_dependency: DISPATCH gate -> visible to ceo & coord; hidden from executor/hr
    assert "remove_task_dependency" in ceo_vis
    assert "remove_task_dependency" in coord_vis
    assert "remove_task_dependency" not in exec_vis
    assert "remove_task_dependency" not in hr_vis

    # deliver_patch: visible to coord & executor
    assert "deliver_patch" in coord_vis
    assert "deliver_patch" in exec_vis

    # mark_delivery_complete: DOC_WRITE -> CEO-exclusive
    assert "mark_delivery_complete" in ceo_vis
    for other_vis in (hr_vis, coord_vis, qa_vis, exec_vis):
        assert "mark_delivery_complete" not in other_vis

    # HR must never receive shell/code execution tools
    for forbidden_hr in ("bash", "pwsh", "python_script", "run_command", "run_tests"):
        assert forbidden_hr not in hr_vis

    # QA must retain write_file & edit_file (Echo incident regression guard)
    assert "write_file" in qa_vis
    assert "edit_file" in qa_vis


def test_acl_sandbox_entry_boundary_covers_all_exec_entries() -> None:
    """Every execution entry point must declare its sandbox boundary in ENTRY_BOUNDARY."""
    expected_entries = {
        "bash",
        "bash_main",
        "run_command",
        "dev_server",
        "alarm",
        "python_script",
    }
    missing = sorted(expected_entries - set(ENTRY_BOUNDARY.keys()))
    assert not missing, f"ENTRY_BOUNDARY missing exec entries: {missing}"


def _collect_dict_keys(obj: Any) -> set[str]:
    keys: set[str] = set()
    if isinstance(obj, dict):
        for k, v in obj.items():
            keys.add(str(k))
            keys.update(_collect_dict_keys(v))
    elif isinstance(obj, list):
        for item in obj:
            keys.update(_collect_dict_keys(item))
    return keys


@pytest.mark.parametrize("api_format", list(FORMAT_HANDLERS.keys()))
def test_llm_wire_payload_strips_internal_fact_keys(api_format: ApiFormat) -> None:
    """No internal fact/enforcement keys may leak into wire payloads for any LLM format."""
    handler = FORMAT_HANDLERS[api_format]
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": "You are a helpful assistant."},
        {"role": "user", "content": "Run a command."},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "call_1",
                    "type": "function",
                    "function": {"name": "bash", "arguments": '{"command":"echo hi"}'},
                }
            ],
        },
        {
            "role": "tool",
            "tool_call_id": "call_1",
            "name": "bash",
            "content": "Permission denied: blocked",
            # Internal fact/platform metadata keys that must be stripped before wire send
            "fact": "runner_failed",
            "denied_by": "policy",
            "runner_failed": True,
            "command_failed": False,
            "timeout_kind": "wait",
            "timeout_ms": 120000,
            "blocked": True,
            "blocked_by_environment": False,
            "execution_mode": "confined",
            "enforcement": "confined",
            "enforcement_level": "partial",
            "enforcement_reason": "sandbox_enabled",
            "enforcement_boundary": "/tmp/ws",
            "git_hardened": True,
        },
    ]

    body = handler.build_body(
        messages,
        model_id="test-model",
        stream=True,
        temperature=0.5,
        max_tokens=1024,
    )
    # Ensure body is JSON-serializable and contains zero leaked internal fact keys
    serialized = json.dumps(body, ensure_ascii=False)
    parsed = json.loads(serialized)
    leaked = sorted(_collect_dict_keys(parsed) & _INTERNAL_FACT_KEYS)
    assert not leaked, (
        f"FormatHandler {api_format.value} leaked internal fact keys onto wire JSON: {leaked}"
    )
