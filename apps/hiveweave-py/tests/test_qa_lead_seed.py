"""默认组织瘦身与 legacy QA 主管（qa_lead）剧本兼容测试。

新契约（2026-12-27）：
- 项目创建仅 seed CEO（归零），不再默认 seed HR（天线）与常驻 QA 主管（验真）；
  里程碑验收改为按需调用 `run_verifier` 拉起 MAIN 临时 Verifier + 点对点打回闭环。
- 老项目存量 / 手工招聘的 `qa_lead` 仍完全向后兼容：身份提示词仍为 coordinator 剧本 +
  QA_LEAD_BLOCK（并与 MAIN 临时 Verifier 共用 BLACKBOX_VERIFY_DISCIPLINE 单源常量）。
"""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from hiveweave.api.projects import _seed_default_agents
from hiveweave.services.model import ModelService
from hiveweave.services.org import OrgService


@pytest.mark.asyncio
async def test_seed_creates_only_ceo_without_standing_hr_or_qa_lead():
    mgmt_row = {"id": "uuid-mgmt", "name": "官方DS", "model_id": "m"}
    exec_row = {"id": "uuid-exec", "name": "ARK Coding", "model_id": "e"}

    async def fake_resolve(*, tier, skip_model_ids=None, prefer_latest=False):
        return mgmt_row if tier == "management" else exec_row

    created: list[dict] = []

    async def fake_create(attrs, bootstrap=False):
        created.append(attrs)
        assert bootstrap is True, "种子创建必须跳过 hire invariants"
        return {"id": f"id-{attrs['role']}", "model_id": attrs.get("model_id")}

    fake_cursor = AsyncMock()
    fake_cursor.fetchall = AsyncMock(return_value=[])
    fake_conn = AsyncMock()
    fake_conn.execute = AsyncMock(return_value=fake_cursor)
    fake_conn.commit = AsyncMock()

    with (
        patch(
            "hiveweave.api.projects.project_db.get_project_db_by_project_id",
            new=AsyncMock(return_value=fake_conn),
        ),
        patch.object(OrgService, "list_agents", new=AsyncMock(return_value=[])),
        patch.object(ModelService, "resolve_model", side_effect=fake_resolve),
        patch.object(ModelService, "list_active", new=AsyncMock(return_value=[])),
        patch.object(OrgService, "create_agent", side_effect=fake_create),
    ):
        ids = await _seed_default_agents("proj-qa")

    by_role = {a["role"]: a for a in created}
    assert set(by_role.keys()) == {"ceo"}, f"新项目应仅 seed CEO，实得: {list(by_role)}"
    assert ids == ["id-ceo"]
    assert "hr" not in by_role, "P3 管理层瘦身：新项目不再默认 seed 独立 HR Agent"
    assert "qa_lead" not in by_role, "去常驻 qa_lead：新项目不再默认 seed 验真，改用 run_verifier"
    assert by_role["ceo"]["name"] == "归零"


def test_qa_lead_prompt_block_injected_for_qa_role_only():
    from hiveweave.prompts.identity import build_identity_prompt
    from hiveweave.prompts.qa_lead import QA_LEAD_BLOCK

    qa_prompt = build_identity_prompt(
        role="qa_lead", role_type="coordinator",
        permission_type="coordinator", name="验真",
        goal="契约驱动验收", backstory="",
    )
    assert "契约驱动验收" in qa_prompt
    assert QA_LEAD_BLOCK in qa_prompt
    assert "禁止直调内部函数" in qa_prompt

    # 非 qa_lead 的 coordinator 不带该块
    other = build_identity_prompt(
        role="后端架构师", role_type="coordinator",
        permission_type="coordinator", name="某架构", goal="", backstory="",
    )
    assert QA_LEAD_BLOCK not in other


def test_qa_lead_block_calibration_markers():
    """45 轮验真剧本校准：六轮实战的七处补句必须都在。"""
    from hiveweave.prompts.qa_lead import QA_LEAD_BLOCK

    for marker in (
        "approve 仅用于判定通过并放行",      # a1 verdict 语义（41 轮 37 次改判）
        "文件级主张现场复验",                # a2 假 FAIL 防线（42 轮 P0-2）
        "不要在 QA 间来回改派",              # a3 停摆处置（40 轮踢皮球 3.8h）
        "不要\n  绕行",                      # a4 门禁拒绝纪律（40 轮绕行）
        "没有 .md 手写通道",                 # a5 证据归档正路（45 轮 #7）
        "三组负样本自检冒烟门",              # a6 负样本演练固化（39 轮）
        "验收方式选型",                      # a7 test_run 优先（41 轮 L9 相乘）
    ):
        assert marker in QA_LEAD_BLOCK, marker
