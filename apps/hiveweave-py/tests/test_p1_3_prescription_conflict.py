"""P1-3（TEST_DSH_93，2026-11-03）：相反处方不再同批下发。

病灶（报告 §P1-3，04:24:24 实锤）：SHARED_FIX 回声「同参重试曾成功，可先
原样重试一次」与 SELF_REPEAT「同一写法原样重试无效，直接换路」**同回合**
投给同一 agent —— 两条相反处方，模型只能掷硬币。

修法（repair-plan 第 4 批）：
- echo 档 × SELF_REPEAT 同批到达 ⇒ 合并为**一条**（sigmerge 键），按
  「同签名最近一次验证成功」排序：本轮连撞证据永远新于历史回声 ⇒ 动作
  以「不原样重试、换路」为准，回声降级为历史事实；唯一例外（回声成功
  晚于本轮首撞 ⇒ 墙可能已清）给时序补充。冲突显式标注，不静默二选一。
- solution 档 × SELF_REPEAT（处方不冲突，只有假句）⇒ 仍两条投递，但
  SELF_REPEAT 尾句不再说「未必已有已验证解法」。

阳性对照口径：回退合并分支（回到两条独立投递）⇒ 用例 ① 的「单条」断言
与「无 SHARED_FIX 同批」断言转红；去掉 solution_known 分流 ⇒ 用例 ④ 转红。
"""
from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from hiveweave.services import failure_signature as fsig
from hiveweave.tools import executor as exec_mod

_ERR = {
    "success": False,
    "output": "",
    "error": "Error: Command blocked: [unattended mode] something long enough",
}
_SIG = "SIG|STABLE|SIGNATURE|TEXT|THAT|IS|LONG|ENOUGH|XX"
_ARGS = {"a": 1}


def _hooks_context(delivered: list[dict], notice, echo_ms=None):
    """_f10_result_hooks 的标准 patch 组（同 test_dsh70_batch4_p2 手法）。"""
    import contextlib

    async def _fake_deliver(agent_id, text, *, kind, **kw):
        delivered.append(
            {"agent": agent_id, "text": text, "kind": kind, **kw}
        )
        return True

    async def _fake_record(**kw):
        return {
            "written": True,
            "preexisting": True,
            "preexisting_source": "agent-A",
            "sig": _SIG,
            "module_id": "mid-1",
        }

    async def _fake_org(**kw):
        return ""

    @contextlib.contextmanager
    def _ctx():
        with contextlib.ExitStack() as stack:
            stack.enter_context(
                patch("hiveweave.tools.executor.deliver_notice", _fake_deliver)
            )
            stack.enter_context(
                patch(
                    "hiveweave.db.meta.get_agent_project_id",
                    AsyncMock(return_value="proj-1"),
                )
            )
            stack.enter_context(
                patch.object(fsig, "record_failure_signature", _fake_record)
            )
            stack.enter_context(
                patch.object(fsig, "known_signature_notice", notice)
            )
            stack.enter_context(
                patch.object(fsig, "note_distinct_hitter", _fake_org)
            )
            stack.enter_context(
                patch.object(
                    fsig, "signature_echo_verified_at",
                    echo_ms if callable(echo_ms) else AsyncMock(return_value=echo_ms),
                )
            )
            stack.enter_context(
                patch.object(exec_mod, "_LAST_SEEN_SIG_WINDOW_S", 10 ** 9)
            )
            yield

    return _ctx()


async def _hit(n: int = 1, *, repeat_count: int | None = None):
    for _ in range(n):
        await exec_mod._f10_result_hooks(
            dict(_ERR), "bash", dict(_ARGS), "agent-A",
            repeat_count=repeat_count,
        )


@pytest.mark.asyncio
async def test_1_echo_vs_selfrepeat_merges_into_single_notice():
    """正：echo 档相反处方同批 ⇒ 只投一条 sigmerge，且冲突显式标注。"""

    async def _echo_notice(*a, **kw):
        return (
            "[shared fix] 同参重试曾成功：……可先原样重试一次；若再失败请换路执行。",
            fsig.NOTICE_TIER_RETRY_ECHO,
        )

    delivered: list[dict] = []
    with _hooks_context(delivered, _echo_notice, echo_ms=None):
        exec_mod.reset_self_repeat_hits_for_tests()
        await _hit(1)  # 首撞：登记 + 无 self note ⇒ 只广播 shared fix（旧语义）
        n_first = len(delivered)
        await _hit(1)  # 第二撞 = SELF_REPEAT 与回声相反处方同批

    assert n_first == 1 and delivered[0]["kind"] == "SHARED_FIX"
    # 阳性对照锚点：旧行为第二撞同批两条（sigfix + sigself）；合并后单条。
    assert len(delivered) == n_first + 1, (
        f"相反处方不得同批双发（第二撞 got {len(delivered) - n_first} 条）"
        "—— 04:24:24 病灶"
    )
    only = delivered[-1]
    assert only["kind"] == "SELF_REPEAT"
    assert only["idempotency_key"].startswith("sigmerge|")
    assert "[处方冲突消解]" in only["text"]
    assert "不原样重试、直接换路" in only["text"], "动作处方以连撞为准"
    assert "同参重试曾成功" in only["text"], "回声事实保留（降级为标注）"


@pytest.mark.asyncio
async def test_2_echo_success_after_streak_start_allows_one_retry():
    """正：回声成功晚于本轮首撞 ⇒ 时序补充「可至多重试一次」。"""

    async def _echo_notice(*a, **kw):
        return ("[shared fix] echo", fsig.NOTICE_TIER_RETRY_ECHO)

    delivered: list[dict] = []
    # 回声成功时刻 = **查询时刻**（晚于首撞）：证明「后发生的成功」能放宽一次
    # 重试。固定成 context 进入前的时间会让两条时间戳落在同一毫秒内或更早，
    # 测的是竞态而不是语义（2026-11-03 复核实测过一次红）。
    import time as _t

    echo_now = AsyncMock(side_effect=lambda *a, **kw: int(_t.time() * 1000) + 1)

    with _hooks_context(delivered, _echo_notice, echo_ms=echo_now):
        exec_mod.reset_self_repeat_hits_for_tests()
        await _hit(2)
    assert delivered, "前置：合并通知已发出"
    assert "首撞**之后**" in delivered[-1]["text"]
    assert "至多同参重试一次" in delivered[-1]["text"]

    # 反：回声成功早于首撞（1 小时前）⇒ 无时序补充，换路优先
    delivered2: list[dict] = []
    with _hooks_context(
        delivered2, _echo_notice, echo_ms=int((_t.time() - 3600) * 1000)
    ):
        exec_mod.reset_self_repeat_hits_for_tests()
        await _hit(2)
    assert "首撞**之后**" not in delivered2[-1]["text"]
    assert "不原样重试、直接换路" in delivered2[-1]["text"]


@pytest.mark.asyncio
async def test_3_escalated_selfrepeat_still_merges_with_echo():
    """正：升级档（同参连击 ≥3）与 echo 同批 ⇒ 合并且强处方保留。"""

    async def _echo_notice(*a, **kw):
        return ("[shared fix] echo", fsig.NOTICE_TIER_RETRY_ECHO)

    delivered: list[dict] = []
    with _hooks_context(delivered, _echo_notice, echo_ms=None):
        exec_mod.reset_self_repeat_hits_for_tests()
        await _hit(1)
        n_first = len(delivered)
        await exec_mod._f10_result_hooks(
            dict(_ERR), "bash", dict(_ARGS), "agent-A", repeat_count=3
        )
    assert n_first == 1 and len(delivered) == 2, "升级撞批次只追加合并单条"
    assert "SELF_REPEAT ESCALATED" in delivered[-1]["text"]
    assert "[处方冲突消解]" in delivered[-1]["text"]


@pytest.mark.asyncio
async def test_4_solution_tier_keeps_both_but_fixes_false_tail():
    """正：solution 档与 SELF_REPEAT 处方不冲突 ⇒ 仍两条，但尾句指路解法。"""

    async def _sol_notice(*a, **kw):
        return (
            "[shared fix] 团队已有该失败签名的已验证解法: 换参数 X",
            fsig.NOTICE_TIER_SOLUTION,
        )

    delivered: list[dict] = []
    with _hooks_context(delivered, _sol_notice):
        exec_mod.reset_self_repeat_hits_for_tests()
        await _hit(3)

    fixes = [d for d in delivered if d["kind"] == "SHARED_FIX"]
    selves = [d for d in delivered if d["kind"] == "SELF_REPEAT"]
    assert len(fixes) == 3 and len(selves) == 2, (
        "solution 档不合并（处方同向：勿重试）—— 与 dsh70 计数语义一致"
    )
    for s in selves:
        assert "已验证解法（见 [shared fix] 通知）" in s["text"]
        assert "未必已有已验证解法" not in s["text"], (
            "已有解法时断言「未必已有」= 与同批 SHARED_FIX 互斥的错误事实"
        )


def test_5_streak_first_ts_tracking():
    """正：first_ts 随本轮连撞记录、窗口断裂重置（#N 累计语义不动）。"""
    exec_mod.reset_self_repeat_hits_for_tests()
    assert exec_mod._note_self_repeat_hit("agent-A", "bash", _SIG) == ""
    started = exec_mod._self_repeat_streak_started_at("agent-A", _SIG)
    assert started is not None
    note = exec_mod._note_self_repeat_hit("agent-A", "bash", _SIG)
    assert "SELF REPEAT #2" in note
    assert exec_mod._self_repeat_streak_started_at("agent-A", _SIG) == started, (
        "窗口内复撞不重置首撞时刻"
    )
    # 窗口断裂（elapsed > window 强制为真）⇒ 新一轮：first_ts 重置、count 累计
    with patch.object(exec_mod, "_LAST_SEEN_SIG_WINDOW_S", -1):
        assert exec_mod._note_self_repeat_hit("agent-A", "bash", _SIG) == ""
    new_started = exec_mod._self_repeat_streak_started_at("agent-A", _SIG)
    assert new_started is not None and new_started > started
    with patch.object(exec_mod, "_LAST_SEEN_SIG_WINDOW_S", 10 ** 9):
        note = exec_mod._note_self_repeat_hit("agent-A", "bash", _SIG)
    assert "SELF REPEAT #4" in note, "count 跨轮累计（#N 语义不变）"


@pytest.mark.asyncio
async def test_7_echo_evidence_is_success_metadata_not_updated_at():
    """正（实现层）：成功时刻取 metadata.solved_at_ms / retried_at_ms。

    病（2026-11-03 复核）：本函数原先读记忆行 ``updated_at``，而该行在**每次
    失败命中**时都会被 record_failure_signature 的 save_memory 刷新 ⇒
    「成功时刻」实为「这次失败的时刻」⇒ 合并通知稳定输出「墙可能已清，可至多
    同参重试一次」的反向处方。本用例把 updated_at 钉在未来（9999999999），
    只有真读成功元数据才能通过 —— 回退成 updated_at ⇒ 三档全红。
    """
    from unittest.mock import AsyncMock as _AM

    from hiveweave.services import memory as mem_mod

    def _entry(status: str, **extra):
        meta = {
            "signature": _SIG,
            "tool_name": "bash",
            "solution_status": status,
            **extra,
        }
        if status == fsig.SOLUTION_STATUS_VERIFIED:
            content = "已验证解法: 换参数 X"
        elif status == fsig.SOLUTION_STATUS_RETRIED_OK:
            content = "同参重试: 曾以相同参数成功"
        else:
            content = "只有失败命中，没有任何成功证据"
        return {
            "type": "failure_signature",
            "content": content,
            "metadata": meta,
            "updated_at": 9_999_999_999,  # 刚被失败命中刷新
            "created_at": 1,
        }

    cases = [
        (fsig.SOLUTION_STATUS_VERIFIED, {"solved_at_ms": 111}, 111),
        (fsig.SOLUTION_STATUS_RETRIED_OK, {"retried_at_ms": 222}, 222),
        (fsig.SOLUTION_STATUS_NONE, {}, None),
    ]
    for status, extra, expected in cases:
        with (
            patch.object(fsig, "signature_of", lambda *a, **k: _SIG),
            patch.object(fsig, "_project_root_of", _AM(return_value="root")),
            patch.object(
                mem_mod.MemoryService,
                "get_project_memories",
                _AM(return_value=[_entry(status, **extra)]),
            ),
        ):
            got = await fsig.signature_echo_verified_at(
                "proj-1", _ERR["error"], agent_id="agent-A", tool_name="bash"
            )
        assert got == expected, f"{status}: got={got} expected={expected}"


@pytest.mark.asyncio
async def test_6_no_conflict_paths_unchanged():
    """反：单侧存在时保持旧投递形状（无合并、无尾句改写）。"""

    async def _no_notice(*a, **kw):
        return None

    delivered: list[dict] = []
    with _hooks_context(delivered, _no_notice):
        exec_mod.reset_self_repeat_hits_for_tests()
        await _hit(2)
    assert len(delivered) == 1 and delivered[0]["kind"] == "SELF_REPEAT"
    assert delivered[0]["idempotency_key"].startswith("sigself|")
    assert "未必已有已验证解法" in delivered[0]["text"], (
        "共享池确无解法时保留原尾句（默认分流不回归）"
    )

