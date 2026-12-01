"""Management slimming P4 tests: 4-tier model routing, QA tier fix, and consult_expert."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from hiveweave.services.model import ModelService
from hiveweave.services.policy import tool_hard_deny
from hiveweave.tools.expert import ConsultExpertParams, consult_expert_tool


def _model(mid: str, name: str, tier: str | None = None) -> dict:
    return {
        "id": mid,
        "name": name,
        "model_id": name,
        "base_url": "https://api.example.com/v1",
        "api_key": "sk-test",
        "provider_type": "openai",
        "is_active": 1,
        "tier": tier,
    }


@pytest.mark.asyncio
async def test_qa_and_expert_tiers_fall_back_to_management_never_executor():
    ms = ModelService()
    mgmt = _model("uuid-mgmt", "strong-mgmt")
    exe = _model("uuid-exec", "cheap-exec")

    settings_map = {
        "model_tier_management_primary": "uuid-mgmt",
        "model_tier_executor_primary": "uuid-exec",
    }

    async def fake_get_setting(key: str):
        return settings_map.get(key)

    async def fake_get_model(mid: str):
        return {"uuid-mgmt": mgmt, "uuid-exec": exe}.get(mid)

    with (
        patch("hiveweave.services.settings.SettingsService.get", side_effect=fake_get_setting),
        patch.object(ms, "get", side_effect=fake_get_model),
        patch.object(ms, "list_active_full", new=AsyncMock(return_value=[mgmt, exe])),
    ):
        qa_m = await ms.resolve_model(tier="qa")
        exp_m = await ms.resolve_model(tier="expert")
        exec_m = await ms.resolve_model(tier="executor")

    assert qa_m is not None and qa_m["id"] == "uuid-mgmt"
    assert exp_m is not None and exp_m["id"] == "uuid-mgmt"
    assert exec_m is not None and exec_m["id"] == "uuid-exec"


@pytest.mark.asyncio
async def test_qa_and_expert_tiers_use_dedicated_slot_when_configured():
    ms = ModelService()
    mgmt = _model("uuid-mgmt", "strong-mgmt")
    qa = _model("uuid-qa", "strict-qa")
    exp = _model("uuid-exp", "ultra-expert")

    settings_map = {
        "model_tier_management_primary": "uuid-mgmt",
        "model_tier_qa_primary": "uuid-qa",
        "model_tier_expert_primary": "uuid-exp",
    }

    async def fake_get_setting(key: str):
        return settings_map.get(key)

    async def fake_get_model(mid: str):
        return {"uuid-mgmt": mgmt, "uuid-qa": qa, "uuid-exp": exp}.get(mid)

    with (
        patch("hiveweave.services.settings.SettingsService.get", side_effect=fake_get_setting),
        patch.object(ms, "get", side_effect=fake_get_model),
        patch.object(ms, "list_active_full", new=AsyncMock(return_value=[mgmt, qa, exp])),
    ):
        assert (await ms.resolve_model(tier="qa"))["id"] == "uuid-qa"
        assert (await ms.resolve_model(tier="expert"))["id"] == "uuid-exp"


def test_consult_expert_policy_allows_ceo_and_coordinator_denies_executor():
    ceo = {"role": "ceo", "permission_type": "coordinator", "name": "归零"}
    mid = {"role": "技术负责人", "permission_type": "coordinator", "name": "锚点"}
    qa_lead = {"role": "qa_lead", "permission_type": "coordinator", "name": "验真"}
    exe = {"role": "后端工程师", "permission_type": "executor", "name": "青鸦"}

    assert tool_hard_deny(ceo, "consult_expert") is None
    assert tool_hard_deny(mid, "consult_expert") is None
    assert tool_hard_deny(qa_lead, "consult_expert") is None
    assert tool_hard_deny(exe, "consult_expert") is not None


@pytest.mark.asyncio
async def test_consult_expert_tool_routes_to_expert_tier_and_records_usage():
    exp_model = _model("uuid-exp", "opus-expert")
    mock_record = AsyncMock()
    mock_stream = AsyncMock(
        return_value={"text": "Root cause: race in router dispatch.", "thinking": "", "usage": {}}
    )
    fake_provider = MagicMock()

    with (
        patch("hiveweave.tools.org_tools.get_project_id", new=AsyncMock(return_value="proj-p4")),
        patch("hiveweave.services.model.ModelService.resolve_model", new=AsyncMock(return_value=exp_model)) as m_res,
        patch("hiveweave.llm.provider.provider_factory.create", return_value=fake_provider),
        patch("hiveweave.llm.streamer.oneshot.stream_oneshot_with_retry", mock_stream),
        patch("hiveweave.llm.streamer.oneshot.record_oneshot_usage", mock_record),
    ):
        res = await consult_expert_tool(
            ConsultExpertParams(
                problem="WebSocket broadcast drops events under 30 clients",
                context="Tried lock per channel, still races on disconnect.",
                expected_output="Exact fix pattern",
            ),
            agent_id="coord-1",
            workspace="/ws",
        )

    assert res.success, res.error
    assert "opus-expert" in res.output
    assert "Root cause" in res.output
    m_res.assert_awaited_once_with(tier="expert")
    mock_record.assert_awaited_once()
    assert mock_record.await_args.kwargs["request_type"] == "expert_consult"
