"""Turn completion / exit-gate handling.

Extracted from agent.py — behavior-preserving mechanical split (P1b).
Module-level functions take ``agent`` as first arg; Agent methods are thin wrappers.

MUST NOT top-level import hiveweave.agents.trigger — lazy import inside functions only.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, cast

import structlog

from hiveweave.agents.constants import (
    STALL_BREAK_WINDOW_MS,
    STALL_BREAK_PARK_THRESHOLD,
    STALL_BREAK_RECENT_OK_MS,
    TOOL_RESULT_PERSIST_EXCERPT,
)
from hiveweave.agents.helpers.stall import (
    _stall_break_ledger,
    _turn_has_substantial_progress,
    _recent_successful_run_ms,
)

log = structlog.get_logger(__name__)

# 早收口尾注去重的长度卫兵：预算/截断告警类尾注典型为短文本（≤300 字）。
# 更长的差量视为正常旁白（如第二条旁白恰好以前一条开头），不折叠——
# 防止把合法旁白误截成"尾注"。
_FINAL_TAIL_NOTE_MAX = 300

# result_summary 的语义是「一句话摘要」，不是本轮全文的前 200 字。
# 收口路径的 content 以末轮旁白为主体（09-08 结构化收口后更是只含末轮
# + 尾注），取前 200 字会把多段旁白连堆在一起。改取**末条**旁白 —— 最
# 近一句才代表 run 结束时的状态。
RESULT_SUMMARY_MAX = 200

#: 平台尾注的结构形状：段首 ``[TAG]`` 标签（如 [TURN BUDGET] / [HiveWeave
#: runtime]）。按形状识别而非文案匹配；仅当没有任何 agent 旁白时才回落到它。
_PLATFORM_NOTE_TAG_MAX = 40


def _is_platform_note(paragraph: str) -> bool:
    if not paragraph.startswith("["):
        return False
    end = paragraph.find("]")
    return 0 < end <= _PLATFORM_NOTE_TAG_MAX


def build_run_result_summary(content: str, max_chars: int = RESULT_SUMMARY_MAX) -> str:
    """从一轮 content 提取单句 run 摘要（取末条旁白，非全文头部）。

    content 在续跑/早收口路径是「各轮旁白 + 平台尾注」的拼接（段间 \\n\\n）。
    取最后一段非空 agent 旁白；若全是平台尾注则取最后一段尾注（仍带信息，
    如预算耗尽原因）。超长时从**尾部**截断保留末尾语义。
    """
    if not content:
        return ""
    paragraphs = [p.strip() for p in content.split("\n\n")]
    paragraphs = [p for p in paragraphs if p]
    if not paragraphs:
        return ""
    narration = [p for p in paragraphs if not _is_platform_note(p)]
    tail = (narration or paragraphs)[-1]
    tail = " ".join(tail.split())
    if len(tail) <= max_chars:
        return tail
    return "…" + tail[-(max_chars - 1):]


def build_display_segments(
    tool_turn_messages: list | None,
    final_content: str,
    tool_history: list | None,
) -> list[dict]:
    """把一个 turn 的 tool_turn_messages 展平为有序展示块序列。

    供前端 Chat 主栏做 DSH 风格整轮渲染（旁白→工具→旁白→…按时间序）。
    - assistant(reasoning_content/thinking) → thinking 块（原位保留——
      流式期间的 thinking_delta 段在 done 后 reload 不再丢失，对齐 DSH
      持久化 reasoning 块的做法）
    - assistant(content) → text 块
    - assistant(tool_calls) → 每个调用一个 tool_call 块
    - tool 结果 → 按 tool_call_id 回填到对应块（result 截断 + ok/error）
    - 轮次边界 → 元素带 round 标注（tool_loop _acc）时在轮与轮之间产出
      round_boundary 段（首轮前不产），终稿与 live draft 同构
    - final_content 兜底：若末尾 text 块与之不同则追加（部分提前收口
      路径 final 不在 tool_turn_messages 里）
    """
    segs: list[dict] = []
    ok_map: dict[str, bool] = {}
    # 轮次边界（round_boundary，2026-09-05）：tool_loop 给 tool_turn_acc
    # 元素标注产出轮号（round 字段，0 起号，round_start 同口径）。轮号在
    # 相邻元素间前进且 >=1 时产出边界段，终稿 segments 自此带轮次结构，
    # 与前端 live draft（beginStreamRound 插 round_boundary）同 kind 同
    # 渲染 —— done reload 不再丢轮次分隔。首轮（0）与无标注元素（legacy
    # 数据 / 平台收口尾注）不产边界。
    last_round: int | None = None
    for e in tool_history or []:
        if isinstance(e, dict) and e.get("id"):
            ok_map[str(e["id"])] = bool(e.get("ok", True))

    def _attach_result(tc_id: str | None, text: str) -> None:
        if not tc_id:
            return
        for seg in reversed(segs):
            if seg["type"] == "tool_call" and seg.get("id") == tc_id:
                seg["result"] = text[:TOOL_RESULT_PERSIST_EXCERPT]
                seg["status"] = "ok" if ok_map.get(tc_id, True) else "error"
                return

    for m in tool_turn_messages or []:
        if not isinstance(m, dict):
            continue
        rnd = m.get("round")
        if isinstance(rnd, int) and rnd != last_round:
            if last_round is not None and rnd >= 1:
                segs.append({"type": "round_boundary", "round": rnd})
            last_round = rnd
        role = m.get("role")
        if role == "assistant":
            # DSH 整轮视图：每轮 reasoning 作为 thinking 块原位保留，
            # 流式期间前端可见的思考段在 done reload 后不丢失。
            reasoning = m.get("reasoning_content") or m.get("thinking")
            if reasoning:
                segs.append({"type": "thinking", "content": str(reasoning)})
            content = m.get("content")
            if content:
                segs.append({"type": "text", "content": content})
            for tc in m.get("tool_calls") or []:
                fn = tc.get("function") or {}
                raw_args = fn.get("arguments") or "{}"
                try:
                    args = (
                        json.loads(raw_args)
                        if isinstance(raw_args, str)
                        else (raw_args or {})
                    )
                except Exception:
                    args = {"_raw": str(raw_args)[:500]}
                segs.append({
                    "type": "tool_call",
                    "tool": fn.get("name", "?"),
                    "id": tc.get("id"),
                    "input": args,
                    "status": "running",
                })
        elif role == "tool":
            _attach_result(
                m.get("tool_call_id"), str(m.get("content") or "")
            )

    for seg in segs:
        if seg["type"] == "tool_call" and seg.get("status") == "running":
            seg["status"] = (
                "ok" if ok_map.get(str(seg.get("id")), True) else "error"
            )

    # 提前收口路径的末段去重（两种形状，按结构识别、零文案猜测）：
    # ①旧 blob 形状：final == 全部 text 段拼接 + 短尾注 → 只保留尾注差量；
    # ②结构化收口形状（09-08，tool_loop 结构化 content）：final text 段 =
    #   上一 text 段（末轮旁白）+ 短尾注 → 上一段原样保留，末段折叠为
    #   尾注差量（不折叠会把末轮旁白显示两遍）。长差量 = 真实新内容 →
    #   原样保留（前段已在，信息无损失）。
    text_idx = [i for i, s in enumerate(segs) if s["type"] == "text"]
    if text_idx and final_content:
        last_i = text_idx[-1]
        last_text = segs[last_i]["content"]
        folded = False
        if final_content == last_text:
            joined_prev = "".join(segs[i]["content"] for i in text_idx[:-1])
            if joined_prev and last_text.startswith(joined_prev):
                # ①旧 blob 形状：final = 前段拼接 + 尾注
                tail = last_text[len(joined_prev):]
                if not tail.strip():
                    segs.pop(last_i)
                    folded = True
                elif len(tail) <= _FINAL_TAIL_NOTE_MAX:
                    segs[last_i] = {"type": "text", "content": tail}
                    folded = True
            # ②结构化收口形状：末段 = 上一 text 段 + 短尾注
            if not folded and len(text_idx) >= 2:
                prev_text = segs[text_idx[-2]]["content"]
                if (
                    isinstance(prev_text, str)
                    and prev_text
                    and last_text.startswith(prev_text)
                ):
                    tail = last_text[len(prev_text):]
                    if not tail.strip():
                        segs.pop(last_i)
                        folded = True
                    elif len(tail.strip()) <= _FINAL_TAIL_NOTE_MAX:
                        segs[last_i] = {
                            "type": "text",
                            "content": tail.strip(),
                        }
                        folded = True
            # 长差量/形状不成立 → 原样保留
        elif final_content != last_text:
            joined_prev = "".join(segs[i]["content"] for i in text_idx[:-1])
            joined_all = joined_prev + last_text
            if joined_all and final_content.startswith(joined_all):
                # final = 已有全部段落拼接 + 差量：只追加差量（任意长度），
                # 总拼接仍与 content 列逐字一致，且零复述。
                tail = final_content[len(joined_all):]
                if tail.strip():
                    segs.append({"type": "text", "content": tail})
            else:
                segs.append({"type": "text", "content": final_content})
    elif final_content and not text_idx:
        segs.append({"type": "text", "content": final_content})
    return segs


@dataclass
class ExitGateFacts:
    """出口门禁上下文装配结果（批 C 第1步②提取）。

    纯读事实集：run 收口权威判定（handle_completion）与 run 关闭前的同 run
    补步评估（build_gate_supplement_hint）共用同一装配，保证两处判据同源。
    逃逸阀（escape valve）带副作用，不进本装配 —— 只在 handle_completion
    收口路径执行，事后回写 ``unreplied_asks``。
    """

    agent_id: str
    project_id: str
    tool_calls: list
    pending_msgs: list[dict] = field(default_factory=list)
    unreplied_asks: list[dict] = field(default_factory=list)
    outbound_ask_refs: set[str] = field(default_factory=set)
    messaged_refs: set[str] = field(default_factory=set)
    name_by_id: dict[str, str] = field(default_factory=dict)
    open_obligations: list[dict] = field(default_factory=list)
    delegated_in_flight: list[dict] = field(default_factory=list)
    tasks_advanced: set[str] = field(default_factory=set)
    gate_resolved: set[str] = field(default_factory=set)
    worktree_uncommitted: bool = False
    ceo_project_pending: list[str] = field(default_factory=list)

    def to_context(self) -> Any:
        """组装 evaluate_turn_exit 的 ExitContext（字段口径不变）。"""
        from hiveweave.services.turn_exit import ExitContext

        # 窄集 pin（test_completion_gate_feeds_narrow_resolved_set）：
        # ExitContext.tasks_advanced 必须喂 _task_ids_gate_resolved_this_turn
        # 的结果（义务解除窄集），不得换回宽集。
        gate_resolved = self.gate_resolved
        return ExitContext(
            agent_id=self.agent_id,
            project_id=self.project_id,
            tool_calls=self.tool_calls,
            pending_inbox_msgs=self.pending_msgs,
            unreplied_asks=self.unreplied_asks,
            open_task_obligations=self.open_obligations,
            delegated_in_flight=self.delegated_in_flight,
            tasks_advanced=gate_resolved,
            messaged_refs=self.messaged_refs,
            outbound_ask_refs=self.outbound_ask_refs,
            name_by_id=self.name_by_id,
            worktree_uncommitted=self.worktree_uncommitted,
            ceo_project_pending=self.ceo_project_pending,
        )


async def gather_exit_gate_facts(agent: Any, tool_calls: list) -> ExitGateFacts:
    """装配出口门禁所需的全部事实（纯读，无副作用）。

    从 handle_completion 原地提取（批 C 第1步②），行为逐行保留。逃逸阀
    （UNREPLIED_ASKS 连败降级，带 waive/mark_read 副作用）不在此函数内 ——
    仍由 handle_completion 在收口路径执行。
    """
    from hiveweave.db import meta as meta_db
    from hiveweave.services.turn_exit import collect_unreplied_asks

    # UNREPLIED / ACK scope = ids shown this turn only (pending_inbox_msg_ids).
    # Mid-turn arrivals are NOT injected into the live streamer — merging them
    # into obligations or ACK would silently drop messages the model never saw.
    pending_msgs: list[dict] = []
    if agent.pending_inbox_msg_ids:
        all_pending = await agent._inbox.get_pending_messages(agent.id)
        id_set = set(agent.pending_inbox_msg_ids)
        pending_msgs = [m for m in all_pending if m["id"] in id_set]

    name_by_id: dict[str, str] = {}
    exempt_senders: set[str] = set()
    from hiveweave.services.wake_policy import is_user_sender

    for m in pending_msgs:
        fid = m.get("from_agent_id") or ""
        if not fid:
            continue
        ag = await meta_db.get_agent_by_id(fid)
        if fid not in name_by_id:
            name_by_id[fid] = ag.get("name", fid[:8]) if ag else fid[:8]
        # 豁免边界（结构化判定，不猜文案）：
        # - user/system 发送方：回复通道是 assistant 输出本身
        # - 发送方已归档/不存在：回复义务随其消亡，不得死锁退出门禁
        if (
            is_user_sender(fid)
            or fid == "system"
            or ag is None
            or (ag.get("status") or "") == "archived"
        ):
            exempt_senders.add(fid)

    # 本 turn 成功送达的收件人（inbox 落库 = send_message 成功的 DB 证据）
    # turn_started_ms 只用于 reply 窗口扫描，不用于 mid-turn 并入/ACK
    # （mid-turn 到达本 turn 未展示，不得进义务或 ACK —— 见上方 pending_msgs 范围）。
    sent_to: set[str] = set()
    replied_contracts: set[str] = set()
    turn_started_ms = int((agent.current_job or {}).get("started_at") or 0)
    import time as _time

    since_30min = int(_time.time() * 1000) - 30 * 60 * 1000
    if turn_started_ms:
        try:
            # TEST10 修复: 判定窗口从「本 turn 开始后」扩展到「最老待回复
            # 消息到达之后」。此前 sent_to / replied_contracts 都只扫本
            # turn —— agent 在上一 turn 回复了 ask（无论是否带 reply_to）
            # 都不算数，合约/回复义务跨 turn 永远关闭不了 → gate 死锁。
            reply_window_ms = turn_started_ms
            expect_ts = [
                m.get("created_at")
                for m in pending_msgs
                if m.get("expect_report")
            ]
            expect_ts = [
                t for t in expect_ts if isinstance(t, (int, float)) and t
            ]
            if expect_ts:
                reply_window_ms = min(
                    reply_window_ms,
                    cast(int, min([cast(int, t) for t in expect_ts])),
                )
            sent_to = set(
                await agent._inbox.get_sent_recipients_since(
                    agent.id, reply_window_ms
                )
            )
            replied_contracts = await agent._inbox.get_replied_contracts_since(
                agent.id, reply_window_ms
            )
        except Exception as e:
            log.debug("reply_gate_sent_lookup_failed", error=str(e))
    # T29-①（S16，WAIT_WITHOUT_ASK 送达确认仍被拒的根因之一）：30 分钟
    # 送达证据查询此前嵌在 `if turn_started_ms:` 内 —— current_job 缺
    # started_at 时整份送达证据被丢成空集。该窗口不依赖 job 元数据，
    # 必须无条件查（独立 try，不拖垮 reply 窗口分支）。
    try:
        sent_30min = await agent._inbox.get_sent_recipients_since(
            agent.id, since_30min
        )
        sent_to = set(sent_to) | set(sent_30min)
    except Exception as e:
        log.debug("reply_gate_sent_30min_lookup_failed", error=str(e))

    unreplied_asks = collect_unreplied_asks(
        pending_msgs,
        tool_calls,
        name_by_id,
        extra_replied_to=sent_to,
        exempt_senders=exempt_senders,
        replied_contracts=replied_contracts,
    )

    # TEST11 #1a: evidence for WAIT_WITHOUT_ASK
    outbound_ask_refs: set[str] = set()
    try:
        outbound_ask_refs = await agent._inbox.get_outstanding_ask_recipients(
            agent.id
        )
    except Exception as e:
        log.debug("outbound_ask_refs_failed", error=str(e))
    # T29-①（S16 根因之二）：送达证据必须按 **id + 花名 + short_id** 三形态
    # 富化，且覆盖**全部**送达收件人。此前只给「恰为 pending 发件人」的
    # 少数 id 补了花名 —— 模型按回执可见形态（短号/花名，AGENTS 铁律
    # 「copy public ids whole from tool receipts」）写 waiting_on ref 时，
    # inbox 落库的 UUID 证据匹配不上 ⇒ 真送达被 WAIT_WITHOUT_ASK 误拒。
    # 口径对齐 commit_turn 预检（turn_exit.enrich_id_set：id+花名+短号）。
    short_by_id: dict[str, str] = {}

    async def _display_aliases(aid: str) -> tuple[str, str]:
        """(name, short_id) for an agent id; ("", "") on lookup failure."""
        if aid in name_by_id and aid in short_by_id:
            return name_by_id[aid], short_by_id[aid]
        try:
            ag = await meta_db.get_agent_by_id(aid)
        except Exception:
            return name_by_id.get(aid, ""), short_by_id.get(aid, "")
        name = (ag or {}).get("name") or ""
        short = str((ag or {}).get("short_id") or "")
        if name:
            name_by_id[aid] = name
        if short:
            short_by_id[aid] = short
        return name, short

    messaged_refs = set(sent_to)
    for aid in list(sent_to):
        name, short = await _display_aliases(aid)
        if name:
            messaged_refs.add(name)
        if short:
            messaged_refs.add(short)
    for aid in list(outbound_ask_refs):
        name, short = await _display_aliases(aid)
        if name:
            outbound_ask_refs.add(name)
        if short:
            outbound_ask_refs.add(short)

    open_obligations: list[dict] = []
    delegated_in_flight: list[dict] = []
    try:
        from hiveweave.services.task import TaskService

        ts = TaskService()
        # ADR-001 R4（硬性改造）：完成闸的义务清单消费闭式单一判定源
        # get_open_work_obligations（assignee 负空间：blocked 及未来新增
        # 状态计入——白名单 get_actionable_obligations 漏掉它们会让
        # done_slice 在名下仅 blocked 任务时被放行）。
        open_obligations = await ts.get_open_work_obligations(
            agent.project_id, agent.id
        )
        try:
            delegated_in_flight = await ts.list_delegated_in_flight(
                agent.project_id, agent.id
            )
        except Exception as e:
            log.debug(
                "turn_exit_delegated_in_flight_failed",
                agent_id=agent.id,
                error=str(e),
            )
    except Exception as e:
        log.warning(
            "turn_exit_obligations_failed",
            agent_id=agent.id,
            error=str(e),
        )

    tasks_advanced = agent._task_ids_advanced_this_turn(tool_calls)
    # ADR-001 补丁（DSH_22 场景A 逃逸口）：完成闸只认"义务已解除"窄集。
    # 宽集把同轮 claim/拨 running 当"已推进"→ exit backstop 豁免 assignee
    # 义务 → 持 running 任务合法 complete。宽集继续喂 fingerprint /
    # stall forgive / telemetry（活动量语义），闸语义 = 义务解除。
    gate_resolved = agent._task_ids_gate_resolved_this_turn(tool_calls)
    worktree_uncommitted = False
    try:
        from hiveweave.services.turn_exit import agent_worktree_has_uncommitted

        worktree_uncommitted = await agent_worktree_has_uncommitted(
            agent.id, agent.project_id
        )
    except Exception as e:
        log.debug("turn_exit_worktree_check_failed", error=str(e))

    # P0-2: CEO done_slice 项目级义务（backstop 与 commit_turn 预检同口径）。
    # 仅在 pending TurnResult 为 done_slice 时查询；非 CEO 在函数内短路。
    ceo_project_pending: list[str] = []
    try:
        from hiveweave.services.turn_session import get_pending_turn_result

        _pending_raw = get_pending_turn_result(agent.id)
        if _pending_raw and _pending_raw.get("phase") == "done_slice":
            from hiveweave.services.turn_exit import (
                ceo_project_pending_obligations,
            )

            ceo_project_pending = await ceo_project_pending_obligations(
                agent.project_id, agent.id
            )
    except Exception as e:
        log.debug("turn_exit_ceo_project_pending_failed", error=str(e))

    return ExitGateFacts(
        agent_id=agent.id,
        project_id=agent.project_id,
        tool_calls=tool_calls,
        pending_msgs=pending_msgs,
        unreplied_asks=unreplied_asks,
        outbound_ask_refs=outbound_ask_refs,
        messaged_refs=messaged_refs,
        name_by_id=name_by_id,
        open_obligations=open_obligations,
        delegated_in_flight=delegated_in_flight,
        tasks_advanced=tasks_advanced,
        gate_resolved=gate_resolved,
        worktree_uncommitted=worktree_uncommitted,
        ceo_project_pending=ceo_project_pending,
    )


async def build_gate_supplement_hint(agent: Any, tool_calls: list) -> str | None:
    """出口门禁同 run 补步判据（批 C 第1步②，DSH 纪律的落地）。

    上游依据：DSH ``docs/agent-lifecycle.md:51`` "retry in the open step:
    prepare and reconcile the same rendered assembly without repeating
    pre-step or users"；``agent.ts:402`` 第一尝试后只在同一 session 追加
    user 消息继续当前 step。等价映射到本仓：我们无独立 step 边界，等价物
    是「run 关闭前的 tool loop 继续」—— 违规在当前 run 关闭【前】判定
    （tool loop 末轮收尾文本出口，``tool_loop.exit_gate_check`` 接缝），
    可修复时返回注入 hint（等价 session.append('user/message')：一条 user
    消息进当前对话），模型在同一 run 内补齐 commit_turn/收尾工具调用。

    返回 None = 不补步：无违规 / 不可修复（park 类）/ 补步预算
    （``_TURN_GATE_MAX``，单 run 内）耗尽。纯读无副作用（评估走
    ``emit_telemetry=False``）；run 收口后的权威判定仍由 handle_completion
    完成 —— 收口时仍违规即显式记录关闭，不再跨 run 重触。
    """
    from hiveweave.services.turn_exit import evaluate_turn_exit

    if getattr(agent, "_turn_gate_count", 0) >= getattr(
        agent, "_TURN_GATE_MAX", 1
    ):
        return None
    try:
        facts = await gather_exit_gate_facts(agent, tool_calls)
    except Exception as e:
        log.warning(
            "gate_supplement_facts_failed",
            agent_id=getattr(agent, "id", "?"),
            error=str(e),
        )
        return None
    decision = evaluate_turn_exit(facts.to_context(), emit_telemetry=False)
    if decision.ok or not decision.should_repair:
        return None
    agent._turn_gate_count = getattr(agent, "_turn_gate_count", 0) + 1
    log.info(
        "turn_gate_supplement",
        agent_id=agent.id,
        violations=decision.violations,
        gate_round=agent._turn_gate_count,
    )
    try:
        from hiveweave.services.telemetry import telemetry

        telemetry.turn_exit_gate(
            agent.id,
            decision.violations,
            "supplement",
            gate_round=agent._turn_gate_count,
        )
    except Exception:
        pass
    return decision.hint


async def handle_completion(
    agent: Any,
    result: dict,
    message: str,
    opts: dict,
) -> None:
    """正常完成处理。

    对齐 Elixir agent.ex:553 handle_info({ref, {:ok, ...}})。

    流程:
    1. 取消安全定时器
    2. 保存消息到 chat_messages + conversation store
    3. 标记 inbox 已读
    4. 状态 → idle
    5. 自检 re-trigger
    """
    content = result.get("content", "")
    thinking = result.get("thinking")
    tool_calls = result.get("tool_calls", [])

    # T16 一期（auto 回合出口模式）判定。legacy 下三个 _t16 分支全部短路，
    # 函数其余部分逐行保持原行为。
    # P0-3（2026-11-03）：auto 模式下 tool_loop **已武装**流级截止
    # （stream_cut_deadline = HARD-GRACE）⇒ ``budget_exhausted`` 是常态出口，
    # 不再是死分支；_t16_budget_stop 必须保留（删掉 = 删掉自动续跑入口）。
    from hiveweave.config import turn_exit_mode

    _auto_exit = turn_exit_mode() == "auto"
    _t16_budget_stop = _auto_exit and bool(result.get("budget_exhausted"))
    # N3 批28-1 施工2：平台 abort（abort_stream 掐流，streamer 归类
    # aborted 而非 error）⇒ run 走 interrupted 语义（对齐 pi：abort 是
    # 人为掐，不是失败）。与 _t16_budget_stop 同族：保留产出、interrupt_run、
    # 不做门禁收口；差异：**不自动续跑** —— 后续处置（重醒/改派/放弃）归
    # abort 发起方（批28-2 检测器），延续唤醒会跟检测器的处置打架。
    _stream_aborted = bool(result.get("aborted"))

    # E5: 成功一轮（收到正常 LLM 完成结果）即清除断流降级标志 —— 与
    # _run_id/ledger 写库解耦（审计修正：挂在 complete_run 成功副作用后，
    # 无 run 或 DB 抖动会把脏旗永远留在 registry 里，误拦后续合法收口）。
    from hiveweave.agents.recovery import clear_degraded

    clear_degraded(agent.id)

    # ── Durable Run Ledger: mark run completed ──
    _run_id = getattr(agent, "_current_run_id", None)
    if _run_id:
        try:
            summary = build_run_result_summary(content or "")
            await agent._run_ledger.complete_run(
                agent_id=agent.id,
                run_id=_run_id,
                result_summary=summary,
            )
        except Exception as e:
            log.debug("run_ledger.complete_run_failed", error=str(e))
    tool_turn_messages = result.get("tool_turn_messages", [])

    log.info(
        "llm_completion",
        agent_id=agent.id,
        content_len=len(content),
        tool_calls=len(tool_calls),
        rounds=result.get("rounds", 0),
        usage=result.get("usage"),
    )

    # 1. 先写 work_log（在 update_message 之前，确保监控有数据）
    # BUG-026 修复：自动写 work_log，确保前端 Logs tab 有内容。
    # 放在 update_message 之前——update_message 可能因类型问题崩溃
    # （如 thinking 意外为 dict），work_log 不应被其连累。
    try:
        summary_src = content if content else message
        summary = (summary_src or "").strip().replace("\n", " ")[:140]
        if not summary:
            summary = "(empty response)"
        log_type = "completion" if content else "discussion"
        details: dict | None = None
        if tool_calls:
            names = sorted({
                tc.get("function", {}).get("name", "?")
                for tc in tool_calls
                if isinstance(tc, dict)
            })
            details = {
                "tool_calls": names,
                "rounds": result.get("rounds", 0),
            }
        await agent._work_log.write_work_log(
            agent.project_id, agent.id, None, log_type, summary,
            details=details,
        )
    except Exception as e:
        log.warning("auto_work_log_failed", agent_id=agent.id, error=str(e))

    # 2. 保存 assistant 消息到 chat_messages
    # 更新先前保存的 streaming placeholder，而非插入新消息。
    # 用 try/except 包裹——保存失败不应导致整个 completion 崩溃。
    # 失败了就降级保存一条简单消息 + 注入对话反馈，让 AI 知道格式有问题。
    is_trigger = opts.get("trigger", False)
    _save_failed = False
    _save_error_msg = ""
    try:
        tool_calls_json = (
            json.dumps(tool_calls, ensure_ascii=False) if tool_calls else "[]"
        )
        # 整轮块序列（旁白/工具按时间序 + 工具结果摘要）→ metadata.segments，
        # 前端 done 后 reload 仍按流式期间的完整时间线渲染。
        display_segments = build_display_segments(
            tool_turn_messages, content, tool_calls
        )
        save_metadata = (
            {"segments": display_segments} if display_segments else None
        )
        if agent._streaming_msg_id:
            cleared = await agent._finalize_streaming_turn(
                content=content,
                thinking=thinking if thinking is not None else None,
                tool_calls_json=tool_calls_json,
                metadata=save_metadata,
            )
            if not cleared:
                _save_failed = True
                _save_error_msg = "finalize_streaming_turn failed"
        else:
            await agent._chat_msg.save_message(
                {
                    "agent_id": agent.id,
                    "role": "assistant",
                    "content": content,
                    "thinking": thinking,
                    "tool_calls": tool_calls_json,
                    "is_streaming": False,
                    "is_background": True if is_trigger else False,
                    **({"metadata": save_metadata} if save_metadata else {}),
                }
            )
    except Exception as e:
        _save_failed = True
        _save_error_msg = str(e)
        log.error("completion_save_failed",
                  agent_id=agent.id, error=_save_error_msg)
        try:
            await agent._finalize_streaming_turn(
                content=content[:500] if content else "(empty)",
            )
        except Exception:
            pass  # 尽力了

    # 3. 追加到 conversation store
    # user message + tool turn messages (assistant+tool pairs) + final assistant
    # 用户发图（opts.images，内部格式）随本轮 user turn 持久化 —— 后续轮的
    # 历史仍能看到用户像素；前缀缓存纪律：images 只出现在本轮新增 user turn，
    # 不改写历史。in-flight 工具截图仍不落库（下轮可重截图）。
    user_turn: dict = {"role": "user", "content": message}
    _user_images = (opts or {}).get("images")
    if _user_images:
        user_turn["images"] = _user_images
    turn_messages: list[dict] = [user_turn]
    # P1-1a (m03): persist the exact trailing turn-hint user message(s) sent
    # between user_turn and tool_turn_messages into conversation_turns (UI
    # chat_messages stays untouched) so Run N+1 sees a byte-identical
    # append-only dialog prefix and avoids 69.91% cross-run KV invalidation.
    _turn_hints = getattr(agent, "_last_turn_hint_messages", None)
    if isinstance(_turn_hints, list) and _turn_hints:
        turn_messages.extend(
            dict(h) for h in _turn_hints if isinstance(h, dict)
        )
    if hasattr(agent, "_last_turn_hint_messages"):
        agent._last_turn_hint_messages = []
    # 如果消息保存失败，注入错误反馈让 AI 意识到问题
    if _save_failed:
        turn_messages.append({
            "role": "tool",
            "tool_call_id": "_save_message",
            "content": (
                f"SYSTEM ERROR: Your last response was produced successfully "
                f"(content length: {len(content)}, tool calls: {len(tool_calls)}), "
                f"but saving it to the database failed with: {_save_error_msg}. "
                f"This is a platform bug (type mismatch in message field), NOT your fault. "
                f"The user can still see your response in the conversation history. "
                f"Continue your work as normal."
            ),
        })
    # 落 conversation store 前剥除展示侧信道轮号（tool_loop _acc 标注的
    # "round"）—— 未知键随 assistant 消息回传 LLM 会被严格网关 400
    # （同 F8 tool 消息白名单的理由）。
    from hiveweave.llm.streamer.tool_loop import strip_round_annotations

    turn_messages.extend(
        strip_round_annotations(tool_turn_messages)
    )
    # Do not persist base64 tool screenshots into conversation history —
    # keeping multi-MB PNGs in SQLite bloats DB/context; next turn can
    # re-screenshot if needed. keep_user=True preserves user-uploaded images
    # and pure-text turn hints intact.
    from hiveweave.services.vision import messages_without_images

    # ⭐ P1-2：把**主前缀**（System 1 = identity，与主请求逐字相同）与**真实 tools**
    # 交给对话存储 —— 压缩请求据此与主请求共享前缀，provider 前缀缓存才可能命中
    # （否则第 0 个 token 即偏离 ⇒ `cache_read=0`）。
    # ⚠ 必须用**同一个来源**（`_get_identity_prompt()`，即 `_build_messages` 里 System 1
    #   的取值）而不是重建一份措辞 —— byte-for-byte 才有缓存意义。
    await agent._conversation.append_turn(
        agent.id, agent.project_id,
        messages_without_images(turn_messages, keep_user=True),
        prefix_messages=[
            {"role": "system", "content": agent._get_identity_prompt()}
        ],
        tools=await agent._get_tool_definitions(),
    )

    # 3. Turn exit gates — validate only; scheduler decides continue/park
    from hiveweave.services.turn_exit import evaluate_turn_exit
    from hiveweave.services.turn_session import pop_pending_turn_result

    # 批 C 第1步②：门禁事实装配提取为 gather_exit_gate_facts —— 与
    # build_gate_supplement_hint（run 关闭前的同 run 补步评估，经 tool loop
    # 的 exit_gate_check 接缝进入）共用同一装配，两处判据同源。
    # T16 auto：平台程序化 commit —— 模型自然停止未提交时按平台推断合成
    # TurnResult（wait 契约=waiting；否则 done_slice；summary=末段
    # assistant 文本/最后工具结果），再走既有门禁判定与收口结构。
    # 预算掐断不合成（run 标 interrupted，不做门禁收口）。
    # N3 批28-1 施工2：平台掐断同样不合成（run 标 interrupted）。
    if _auto_exit and not _t16_budget_stop and not _stream_aborted:
        try:
            from hiveweave.services.turn_exit_auto import (
                ensure_platform_turn_result,
            )

            await ensure_platform_turn_result(
                agent,
                content,
                tool_turn_messages,
                refine_summary=True,
            )
        except Exception as e:
            log.warning(
                "t16_platform_commit_failed",
                agent_id=agent.id,
                error=str(e),
            )
    facts = await gather_exit_gate_facts(agent, tool_calls)
    unreplied_asks = facts.unreplied_asks
    open_obligations = facts.open_obligations
    tasks_advanced = facts.tasks_advanced

    # ── P1 escape valve(TEST10): 连续 N 次被 UNREPLIED_ASKS 阻塞后强制降级 ──
    # 防止 ask 合约因 LLM 不理解 reply_to 参数而永久死锁。
    _ESCAPE_VALVE_THRESHOLD = 5
    if unreplied_asks:
        agent._unreplied_asks_streak += 1
        # TEST10 修复: streak 此前只存在内存、随 run 结束清零，跨 run 永远
        # 到不了阈值。这里叠加 DB 证据（近 30 分钟 commit_turn 被
        # UNREPLIED_ASKS 拒绝的累计次数），实现跨 run 累计。
        db_streak = await agent._count_recent_ask_gate_rejections()
        effective_streak = max(agent._unreplied_asks_streak, db_streak)
        if effective_streak >= _ESCAPE_VALVE_THRESHOLD:
            # Close reply contracts (not just mark_read) — P1a pre_check
            # is contract-based; mark_read alone left commit_turn hard-rejecting.
            force_ids = [m["id"] for m in unreplied_asks if m.get("id")]
            waive_items = [
                {
                    "contract_id": m.get("reply_contract_id"),
                    "to_agent_id": m.get("from_agent_id"),
                }
                for m in unreplied_asks
                if m.get("reply_contract_id") and m.get("from_agent_id")
            ]
            waived = 0
            if waive_items:
                try:
                    waived = await agent._inbox.waive_reply_contracts(
                        agent.id,
                        waive_items,
                        reason="escape_valve",
                    )
                except Exception as e:
                    log.debug("escape_valve_waive_failed", error=str(e))
            if force_ids:
                try:
                    await agent._inbox.mark_read_by_ids(agent.id, force_ids)
                except Exception:
                    pass
            log.warning(
                "unreplied_asks_escape_valve",
                agent_id=agent.id,
                streak=effective_streak,
                db_streak=db_streak,
                force_closed=len(force_ids),
                contracts_waived=waived,
                senders=[m.get("from_name", "?") for m in unreplied_asks[:5]],
            )
            senders = [
                m.get("from_name") or m.get("from_agent_id", "?")[:12]
                for m in unreplied_asks[:5]
            ]
            await agent._persist_gate_notice(
                "REPLY CONTRACT ESCAPE VALVE",
                (
                    f"连续 {effective_streak} 次被 UNREPLIED_ASKS 阻塞后，"
                    f"平台已强制关闭 {waived} 个 reply contract / "
                    f"{len(force_ids)} 条消息。"
                    f"发件人: {', '.join(senders) or '(none)'}。"
                ),
                footer=(
                    "这不是你成功回复了——是平台防止死锁的降级。"
                    "下次收到 ask/expect_report 请用 send_message/ask_agent "
                    + (
                        "正确指向发件人，然后停止输出（平台自动收口）。"
                        if _auto_exit
                        else "正确指向发件人后再 commit_turn。"
                    )
                ),
            )
            unreplied_asks = []
            agent._unreplied_asks_streak = 0
    else:
        agent._unreplied_asks_streak = 0

    # 逃逸阀可能清空 unreplied_asks —— 回写事实集再组装 ExitContext，
    # 保证收口判定与补步评估（build_gate_supplement_hint）同一口径。
    facts.unreplied_asks = unreplied_asks
    exit_decision = evaluate_turn_exit(facts.to_context())

    # 批24 修复3：空唤醒断路器记账 —— trigger 唤醒 + 零工具调用 + 收口
    # 干净（exit ok ⇒ 无未回 ask / 无未声明义务）+ 名下无 open obligations
    # ⇒ 空唤醒连击 +1（达 HIVEWEAVE_IDLE_WAKE_BREAKER 阈值置抑制位，唤醒
    # 入口 chat() 拦截）；任一不满足 ⇒ 连击清零。只记账，不改收口流程；
    # stub 假 agent（tests）缺属性时按空串/缺省处理，不抛。
    # （complete-disposition 的 complete_no_reminder 早退不经过这里 ——
    # 那条路径连 LLM 都不启动，本就不烧 token。）
    try:
        from hiveweave.agents.agent import idle_wake_record_turn

        _wake_is_trigger = bool((opts or {}).get("trigger"))
        _turn_empty = (
            _wake_is_trigger
            and not tool_calls
            and not open_obligations
            and not tasks_advanced
            and exit_decision.ok
        )
        idle_wake_record_turn(
            str(getattr(agent, "id", "") or ""), empty=_turn_empty
        )
    except Exception as e:  # noqa: BLE001 — 断路器记账绝不影响收口
        log.debug("idle_wake_breaker_record_failed", error=str(e))

    # T16 auto：消费 5 连停强挂标记（auto 门禁接缝置位）。pop 即清 ——
    # 无论本次收口走哪条分支，标记都不跨 run 存活（chat() 入口另有兜底清）。
    _t16_force_block = None
    if _auto_exit:
        from hiveweave.services.turn_session import pop_force_exit_block

        _t16_force_block = pop_force_exit_block(agent.id)

    continue_slice = False
    budget_exhausted = bool(result.get("budget_exhausted"))
    # NEW-1 / TEST18: phase is only set on exit_decision.ok; public tail
    # elif (phase == "in_progress") must not UnboundLocalError on park/exhaust.
    phase: str | None = None
    # M4 (slack-clone_01): turn-exit gate 已判定停泊（不自动续跑语义）。
    # 供 8b stall 补偿唤醒排除——两套机制互不知情会削弱 gate-park 保证。
    _gate_parked = False

    # Progress fingerprint for no-progress circuit breaker
    fp = agent._compute_progress_fingerprint(
        open_obligations, tool_calls, tasks_advanced
    )
    if agent._progress_fingerprint == fp:
        agent._no_progress_streak += 1
    else:
        agent._no_progress_streak = 0
        agent._progress_fingerprint = fp

    if _t16_budget_stop:
        # T16 auto：预算墙 = interrupted（原 T16 兜底）。保留已累积文本与
        # 工具产出（tool_loop 已落），run 标 interrupted，延续唤醒在下方
        # 第 9 节武装（+10min，幂等 per-run）。不开门禁 blocked/park，
        # 不 ACK pending inbox（延续唤醒回来仍可见同一批消息）。
        # P0-3（2026-11-03）：本分支是 auto 的**常规**软着陆出口（流内
        # budget_cut / 轮边界软着陆都会到这里），不是 dead branch。
        pop_pending_turn_result(agent.id)
        agent._turn_gate_count = 0
        agent.disposition = "runnable"
        _run_id_b = getattr(agent, "_current_run_id", None)
        if _run_id_b:
            try:
                await agent._run_ledger.interrupt_run(
                    agent.id,
                    _run_id_b,
                    reason="t16_budget_deadline",
                    result_summary=build_run_result_summary(content or ""),
                )
            except Exception as e:
                log.debug(
                    "t16_budget_interrupt_run_failed", error=str(e)
                )
        log.info(
            "t16_budget_interrupt",
            agent_id=agent.id,
            run_id=_run_id_b,
        )
    elif _stream_aborted:
        # N3 批28-1 施工2：平台 abort_stream 掐流 ⇒ run 标 interrupted
        # （非 error —— pi 语义：abort 是人为掐，不是失败）。保留已累积
        # 文本与工具产出（tool_loop 已落）；不 ACK pending inbox（abort
        # 常因失联/失控，inbox 保留未读，下次唤醒仍可见）；不自动续跑
        #（与 _t16_budget_stop 的差异：延续唤醒归 abort 发起方安排）。
        pop_pending_turn_result(agent.id)
        agent._turn_gate_count = 0
        agent.disposition = "runnable"
        _run_id_ab = getattr(agent, "_current_run_id", None)
        if _run_id_ab:
            try:
                await agent._run_ledger.interrupt_run(
                    agent.id,
                    _run_id_ab,
                    reason="stream_aborted",
                    result_summary=build_run_result_summary(content or ""),
                )
            except Exception as e:
                log.debug(
                    "stream_aborted_interrupt_run_failed", error=str(e)
                )
        log.info(
            "stream_aborted_interrupt",
            agent_id=agent.id,
            run_id=_run_id_ab,
            abort_reason=result.get("abort_reason"),
        )
    elif not exit_decision.ok:
        unreplied_ids = {m["id"] for m in unreplied_asks}
        if agent.pending_inbox_msg_ids:
            no_reply_ids = [
                mid
                for mid in agent.pending_inbox_msg_ids
                if mid not in unreplied_ids
            ]
            if no_reply_ids:
                await agent._inbox.mark_read_by_ids(agent.id, no_reply_ids)

        if exit_decision.should_park or (
            "OPEN_TASKS_UNDECLARED" in exit_decision.violations
            and not exit_decision.should_repair
        ):
            # Ledger mismatch → park on real books, do not re-run LLM
            _gate_parked = True
            pop_pending_turn_result(agent.id)
            agent._turn_gate_count = 0
            agent.disposition = exit_decision.disposition or "runnable"
            if open_obligations:
                agent.disposition = "runnable"
            # Persist WHY for next wake (no auto-retrigger)
            # T16 补漏（上下文审计）：auto 下 exit_decision.hint 是 legacy
            # commit_turn 处方墙 —— 通知体必须按模式分流。
            from hiveweave.services.turn_exit_auto import build_auto_block_hint

            _notice_body = (
                build_auto_block_hint(list(exit_decision.violations))
                if _auto_exit
                else (exit_decision.hint or f"gates={exit_decision.violations}")
            )
            _park_footer = (
                (
                    "系统已按真实账本停泊，本轮不再自动续跑。"
                    "下一外部事件到来时请按上述 GATE 推进，"
                    "或 wait_on 登记等待后直接停止（平台自动收口）。"
                )
                if _auto_exit
                else (
                    "系统已按真实账本停泊，本轮不再自动续跑。"
                    "下一外部事件到来时请按上述 GATE 推进，"
                    "或用 phase=waiting/blocked/in_progress 正确声明状态。"
                )
            )
            await agent._persist_gate_notice(
                "TURN EXIT PARKED",
                _notice_body,
                footer=_park_footer,
            )
            log.warning(
                "turn_exit_parked",
                agent_id=agent.id,
                violations=exit_decision.violations,
                disposition=agent.disposition,
            )
            try:
                from hiveweave.services.telemetry import telemetry

                telemetry.turn_exit_gate(
                    agent.id,
                    exit_decision.violations,
                    "park",
                    gate_round=agent._turn_gate_count,
                )
            except Exception:
                pass
            if agent.pending_inbox_msg_ids and not unreplied_asks:
                await agent._inbox.mark_read_by_ids(
                    agent.id, agent.pending_inbox_msg_ids
                )
            agent.pending_inbox_msg_ids = None
        else:
            # 批 C 第1步②：可修复违规的修复已前移为 run 关闭前的「同 run
            # 补步」（build_gate_supplement_hint，经 tool_loop 的
            # exit_gate_check 接缝注入，预算 _TURN_GATE_MAX/run）。走到这里
            # = 补步预算耗尽（或本轮经 stall/budget 出口无补步窗口）仍违规
            # ⇒ 显式记录后关闭 run，不再跨 run 重触（原
            # repair → _retrigger_for_turn_gate 重开整轮路径退役；DSH:
            # retry in the open step，回合关闭后不重跑）。
            _supplement_used = agent._turn_gate_count
            # P3-2：两种形态分开说 —— 窗口开过且耗尽 vs 窗口从未打开
            # （本轮经 stall/budget/empty 出口，未经补步门）。
            if _supplement_used:
                _gate_footer_head = (
                    f"同 run 补步预算已用尽（本轮已补步 {_supplement_used} 次），"
                    "违规未能在 run 内闭合。"
                )
            else:
                _gate_footer_head = (
                    "本轮无补步窗口（预算墙/断流/空响应出口未经补步门），"
                    "违规未闭合。"
                )
            if unreplied_asks:
                await agent._escalate_unreplied(unreplied_asks)
            if agent.pending_inbox_msg_ids:
                await agent._inbox.mark_read_by_ids(
                    agent.id, agent.pending_inbox_msg_ids
                )
            pop_pending_turn_result(agent.id)
            agent._turn_gate_count = 0
            agent._reply_reminder_count = 0
            agent.disposition = "blocked"
            from hiveweave.services.turn_exit_auto import build_auto_block_hint

            await agent._persist_gate_notice(
                "TURN EXIT BLOCKED — GATE UNRESOLVED",
                # T16 补漏（上下文审计）：auto 下不用 legacy 处方墙作通知体。
                build_auto_block_hint(list(exit_decision.violations))
                if _auto_exit
                else (exit_decision.hint or f"gates={exit_decision.violations}"),
                footer=(
                    f"{_gate_footer_head}"
                    "disposition=blocked。"
                    "上级可能已收到升级。下次唤醒时请先处理上述 GATE，"
                    + (
                        "处理完直接停止输出（平台自动收口）。"
                        if _auto_exit
                        else "再 commit_turn。"
                    )
                ),
            )
            log.warning(
                "turn_exit_gate_unresolved",
                agent_id=agent.id,
                violations=exit_decision.violations,
                supplement_used=_supplement_used,
            )
            try:
                from hiveweave.services.telemetry import telemetry

                telemetry.turn_exit_gate(
                    agent.id,
                    exit_decision.violations,
                    "exhausted",
                    gate_round=_supplement_used,
                )
            except Exception:
                pass
            if _t16_force_block:
                # T16 auto：5 连停强挂 —— 通知 creator（上级 agent）。
                # CEO（无 parent）的 blocked 状态与门禁公告在 UI 已可见。
                await agent._escalate_gate_exhaustion(
                    exit_decision.violations, _t16_force_block
                )
            agent.pending_inbox_msg_ids = None
    else:
        # ACK only what this turn latched/showed — never mid-turn arrivals.
        ack_ids: list[str] = list(agent.pending_inbox_msg_ids or [])
        if ack_ids:
            await agent._inbox.mark_read_by_ids(agent.id, ack_ids)
        agent.pending_inbox_msg_ids = None
        agent._turn_gate_count = 0
        agent._reply_reminder_count = 0
        # Do NOT reset _task_reminder_count here — that would defeat the
        # agent.turn.after nudge cap and allow infinite [TASK ADVANCE] loops.
        pop_pending_turn_result(agent.id)
        # T16 auto：平台生成 commit 落 work_log —— 与 commit_turn 工具接受
        # 时的 turn_result 记录同结构（UI Logs 契约不变），仅 phase 前缀带
        # /AUTO 标记来源。
        if _auto_exit and exit_decision.turn_result is not None:
            _tr = exit_decision.turn_result
            _tr_ext = getattr(_tr, "extensions", None)
            if isinstance(_tr_ext, dict) and _tr_ext.get("platform_commit"):
                try:
                    await agent._work_log.write_work_log(
                        agent.project_id,
                        agent.id,
                        None,
                        "turn_result",
                        f"[{_tr.phase}/AUTO] {_tr.summary}"[:140],
                        details=_tr.to_persist_dict(),
                    )
                except Exception as e:
                    log.debug(
                        "t16_platform_commit_worklog_failed", error=str(e)
                    )
        agent.disposition = exit_decision.disposition or "runnable"

        # Empty done_slice/waiting streak — consecutive hollow exits park hard (TEST4)
        # Also covers phase="waiting": CEO repeatedly get_tasks→commit_turn(waiting)
        # with no substantive work should be detected as empty, not just done_slice.
        phase = (
            exit_decision.turn_result.phase
            if exit_decision.turn_result
            else None
        )
        if phase in ("done_slice", "waiting") and agent._is_empty_done_slice_turn(
            tool_calls
        ):
            agent._empty_done_slice_streak += 1
        else:
            agent._empty_done_slice_streak = 0

        # P1: persist / clear Wait Contracts from accepted TurnResult
        try:
            from hiveweave.services.wait_contract import wait_contract_service

            tr = exit_decision.turn_result
            if tr and tr.phase in ("waiting", "blocked") and tr.waiting_on:
                await wait_contract_service.replace_waits(
                    agent.project_id,
                    agent.id,
                    tr.waiting_on,
                    phase=tr.phase,
                    obligations=open_obligations,
                )
            else:
                await wait_contract_service.clear_waits(
                    agent.project_id, agent.id
                )
        except Exception as e:
            log.warning(
                "wait_contract_persist_failed",
                agent_id=agent.id,
                error=str(e),
            )

        # No-progress fault
        if agent._no_progress_streak >= 2 and open_obligations:
            agent.disposition = "blocked"
            log.warning(
                "faulted_no_progress",
                agent_id=agent.id,
                streak=agent._no_progress_streak,
                fingerprint=fp[:16] if fp else None,
            )
            try:
                from hiveweave.services.telemetry import telemetry

                telemetry.agent_no_progress(
                    agent.id, streak=agent._no_progress_streak
                )
            except Exception:
                pass
        elif agent._empty_done_slice_streak >= 2:
            # Two hollow done_slices → stay complete, no auto-resume
            agent.disposition = "complete"
            continue_slice = False
            log.info(
                "empty_done_slice_parked",
                agent_id=agent.id,
                streak=agent._empty_done_slice_streak,
            )
        else:
            # At most one more slice if obligations remain AND fingerprint moved
            # and phase was in_progress (declaration only — scheduler decides)
            if (
                phase == "in_progress"
                and open_obligations
                and agent._no_progress_streak == 0
                and agent._slice_budget > 0
            ):
                continue_slice = True
                agent._slice_budget -= 1

        log.info(
            "turn_exit_ok",
            agent_id=agent.id,
            phase=phase,
            disposition=agent.disposition,
            continue_slice=continue_slice,
            slice_budget=agent._slice_budget,
            empty_done_slice_streak=agent._empty_done_slice_streak,
        )
        try:
            from hiveweave.services.telemetry import telemetry

            telemetry.turn_exit_gate(
                agent.id,
                [],
                "ok",
                gate_round=agent._turn_gate_count,
            )
        except Exception:
            pass

    # 成功完成 → 清除 resume 冷却 + 重置连续错误计数 + 解除 give-up latch
    agent._resume_cooldown_until = 0.0
    agent._consecutive_errors = 0
    agent._stream_timeout_streak = 0
    agent._rate_limit_streak = 0
    agent._clear_resume_suppressed(reason="turn_ok")
    # TEST21 M5: recovered → resume task-stall nudges
    try:
        from hiveweave.services.task import TaskService

        await TaskService().clear_owner_parked_for_agent(
            agent.project_id, agent.id
        )
    except Exception as e:
        log.debug("clear_owner_parked_on_ok_failed", error=str(e))

    # 3.5 持久化裁剪旧工具输出 — 仅当本 run 内 tool loop 实际改写过请求前缀
    # （溢出 prune / hard trim / working-set 摘要，见 streamer/context.py）。
    # 每个 run 结束都裁剪会改写历史中段 → 下一 run 首请求前缀从改写点全 miss
    # （星轨 A206 命中率 91% vs 稳态 99% 的根因，2026-08-23）。改写点处前缀
    # 缓存已断，此时回写 DB 不额外扩大失配（仅有保护窗边界一带的有界 miss），
    # 且保证下一 run 读到的历史与本 run 末尾请求使用的前缀一致。
    if result.get("context_rewritten"):
        try:
            await agent._conversation.prune_persisted(agent.id, agent.project_id)
        except Exception as e:
            log.warning("prune_persisted_failed", agent_id=agent.id, error=str(e))

    # 4. 发送 done 事件（前端 streamChat 等待此事件停止 loading）
    # 必须早于 _go_idle：_go_idle → _reset_to_idle 会广播 status=idle，
    # 前端据此把 agent 从 processingAgents 摘掉，进而拆掉被动流订阅的
    # handler。done 是前端触发「按 metadata.segments 权威重载」的唯一
    # 入口，若 idle 先到，done 落到已删除的 handler 上被丢弃，气泡就停在
    # 流式中途的 DB 快照（content 只含最后一轮、无 segments/thinking/
    # tool_calls）——整轮思考与旁白在收口瞬间凭空消失。
    # 此处安全：步骤 2 已把 content/thinking/tool_calls/metadata 一次性
    # 落库，done 之后 _go_idle 的 finalize 仅为残留兜底。
    agent._cancel_safety_timer()
    agent._broadcast_stream_event({
        "type": "done",
        "content": content,
        "agentId": agent.id,
        "disposition": agent.disposition,
    })

    # 5. 状态 → idle（残留 streaming 再 finalize 一次）
    await agent._go_idle()

    # 5.5 广播健康事件 — 成功完成一轮 LLM 调用 → health="ok"
    agent._broadcast_agent_health("ok")

    # 6. Process queued user messages (sent while agent was busy)
    await agent._drain_message_queue()

    # 7. Lifecycle hook agent.turn.after (task-advance nudge, etc.)
    turn_after_hint: str | None = None
    try:
        from hiveweave.hooks import AGENT_TURN_AFTER, hooks

        hook_out: dict = {"hint": None, "skip_reason": None}
        from hiveweave.services.turn_session import is_task_advance_deferred

        await hooks.run(
            AGENT_TURN_AFTER,
            {
                "agent_id": agent.id,
                "project_id": agent.project_id,
                "tool_calls": tool_calls,
                "open_obligations": open_obligations,
                "tasks_advanced": list(tasks_advanced),
                "phase": (
                    exit_decision.turn_result.phase
                    if exit_decision.turn_result
                    else None
                ),
                "disposition": agent.disposition,
                "exit_ok": exit_decision.ok,
                # 批 C 第1步②：门禁修复 = run 内补步（已发生在 tool loop 中），
                # 收口后不再有 repairing 态 —— 恒 False（task-advance nudge
                # 不再需要为「重触修复轮」让位）。
                "gate_repairing": False,
                "continue_slice": continue_slice,
                "deferred": is_task_advance_deferred(agent.id),
                "reminder_count": agent._task_reminder_count,
                "reminder_max": agent._TASK_REMINDER_MAX,
            },
            hook_out,
        )
        raw_hint = hook_out.get("hint")
        if isinstance(raw_hint, str) and raw_hint.strip():
            turn_after_hint = raw_hint.strip()
        elif hook_out.get("skip_reason") in (
            "no_obligations",
            "all_advanced",
            "deferred",
        ):
            agent._task_reminder_count = 0
    except Exception as e:
        log.warning(
            "agent_turn_after_hook_failed",
            agent_id=agent.id,
            error=str(e),
        )

    # 8. P0-3: Cross-turn stall break ledger — 2nd STALL BREAK parks + escalates
    # TEST21 M6: forgive breaks on turns with substantial progress; before
    # parking re-check recent successful run; escalation messages state
    # facts only (no reassign/dismiss prescription).
    _stall_parked = False
    _stall_resume_refs: list[str] = []  # P1-3: stall 补偿唤醒候选（开放义务）
    if result.get("stall_break"):
        import time as _time

        now_ms = int(_time.time() * 1000)
        agent._last_stall_break_ms = now_ms
        # 批 D 第 2 步任务 3：stall 收口归因落 run 层（事实位）。
        # 病灶：tool_loop 收口时算出的 stall_reason 只进日志/返回值，
        # agent_runs 无此列 —— 「为什么反复被停泊」跨 run 不可机检。
        # 落库与收口判定**同一处**消费：宽免/停泊两条路的日志都带归因，
        # 第 3 步验收机检直接读 agent_runs.stall_reason。
        _stall_reason = str(result.get("stall_reason") or "") or None
        _stall_run_id = getattr(agent, "_current_run_id", None)
        if _stall_reason and _stall_run_id:
            try:
                await agent._run_ledger.set_run_fact(
                    agent.id, _stall_run_id, stall_reason=_stall_reason
                )
            except Exception as e:
                log.debug("stall_reason_persist_failed", error=str(e))
        had_progress = _turn_has_substantial_progress(
            tool_calls, tasks_advanced
        )
        if had_progress:
            log.info(
                "stall_break_forgiven",
                agent_id=agent.id,
                reason="substantial_progress",
                stall_reason=_stall_reason,
            )
            try:
                from hiveweave.services.telemetry import telemetry

                telemetry.stall_break_forgiven(agent.id, reason="progress")
            except Exception:
                pass
        else:
            breaks = _stall_break_ledger.setdefault(agent.id, [])
            # Prune old entries outside the window
            breaks[:] = [
                t for t in breaks if now_ms - t < STALL_BREAK_WINDOW_MS
            ]
            breaks.append(now_ms)
            if len(breaks) >= STALL_BREAK_PARK_THRESHOLD:
                recent_ok = await _recent_successful_run_ms(
                    agent.id, exclude_after_ms=now_ms
                )
                recent_ok_alive = (
                    recent_ok is not None
                    and now_ms - recent_ok < STALL_BREAK_RECENT_OK_MS
                )
                if recent_ok_alive:
                    log.info(
                        "stall_break_park_deferred",
                        agent_id=agent.id,
                        reason="recent_successful_run",
                        recent_ok_ms=recent_ok,
                        break_count=len(breaks),
                    )
                    try:
                        from hiveweave.services.telemetry import telemetry

                        telemetry.stall_break_forgiven(
                            agent.id, reason="recent_ok_run"
                        )
                    except Exception:
                        pass
                    # Drop the just-appended break so we don't immediately
                    # re-trip on the next empty spin after a real run.
                    if breaks:
                        breaks.pop()
                else:
                    _stall_parked = True
                    agent.disposition = "blocked"
                    log.warning(
                        "stall_break_parked",
                        agent_id=agent.id,
                        break_count=len(breaks),
                        window_ms=STALL_BREAK_WINDOW_MS,
                        stall_reason=_stall_reason,
                    )
                    try:
                        from hiveweave.services.telemetry import telemetry

                        telemetry.stall_break_parked(agent.id)
                    except Exception:
                        pass
                    # TEST21 M5: mute task-stall while parked
                    try:
                        from hiveweave.services.task import TaskService

                        ts = TaskService()
                        open_ids = [
                            str(t["id"])
                            for t in (
                                await ts.list_tasks(
                                    agent.project_id, assignee_id=agent.id
                                )
                                or []
                            )
                            if t.get("status")
                            in (
                                "created",
                                "claimed",
                                "running",
                                "submitted",
                                "reviewing",
                                "rework",
                                "blocked",
                                "approved",
                            )
                            and t.get("id")
                        ]
                        if open_ids:
                            await ts.set_owner_parked(
                                agent.project_id, open_ids, parked=True
                            )
                    except Exception as e:
                        log.debug(
                            "stall_break_owner_parked_failed",
                            error=str(e),
                        )
                    # Escalate to org parent — facts only, no prescription
                    try:
                        from hiveweave.db import meta as _meta_db
                        from hiveweave.services.inbox import InboxService

                        agent_row = await _meta_db.get_agent_by_id(agent.id)
                        parent_id = (agent_row or {}).get("parent_id")
                        if parent_id:
                            agent_name = (
                                (agent_row or {}).get("name") or agent.id[:12]
                            )
                            recent_note = (
                                f"last successful run at {recent_ok}"
                                if recent_ok
                                else "no recent successful run on record"
                            )
                            pending_ids: list[str] = []
                            try:
                                from hiveweave.services.task import TaskService

                                for t in (
                                    await TaskService().list_tasks(
                                        agent.project_id,
                                        assignee_id=agent.id,
                                    )
                                    or []
                                ):
                                    if t.get("status") in (
                                        "created",
                                        "claimed",
                                        "running",
                                        "submitted",
                                        "reviewing",
                                        "rework",
                                        "blocked",
                                    ):
                                        pending_ids.append(
                                            str(t.get("id") or "")[:8]
                                        )
                            except Exception:
                                pass
                            task_blob = (
                                ", ".join(pending_ids[:12]) or "(none)"
                            )
                            await InboxService().send_message(
                                from_agent_id="system",
                                to_agent_id=parent_id,
                                message=(
                                    f"[AGENT STUCK] {agent_name} "
                                    f"({agent.id[:12]}) hit STALL BREAK "
                                    f"{len(breaks)} times in "
                                    f"{STALL_BREAK_WINDOW_MS // 60000}min. "
                                    f"Agent parked (disposition=blocked). "
                                    f"{recent_note}. "
                                    f"Open tasks: {task_blob}. "
                                    f"Assess activity before acting — "
                                    f"signal may be stale."
                                ),
                                message_type="escalation",
                                priority="urgent",
                                wake=True,
                            )
                            from hiveweave.agents.trigger import (
                                trigger_subordinate,
                            )

                            await trigger_subordinate(parent_id)
                    except Exception as e:
                        log.warning(
                            "stall_break_escalate_failed",
                            agent_id=agent.id,
                            error=str(e),
                        )
                    # Clear the ledger after parking
                    _stall_break_ledger.pop(agent.id, None)

    # 8b. P1-3 (slack-clone_01): stall_break 未停泊 → 收集开放义务短号，
    # 交给 section 9 补偿唤醒。缺口：首轮 stall 后 agent 直接 idle，运行/
    # 认领任务冻结到 20min task-stall 催办（A020 M6 卡 30min）。
    # M4: gate 已停泊（_gate_parked，不自动续跑语义）时不补偿唤醒——
    # 两套安全机制互不知情会削弱 gate-park 的「不自动续跑」保证。
    if result.get("stall_break") and not _stall_parked and not _gate_parked:
        try:
            from hiveweave.services.task import TaskService

            # TEST_DSH_24：补偿范围扩 claimed——dispatch=claim 的总包与
            # 刚认领未拨 running 的任务（视界 M1 事故：断流后 claimed 任务
            # 无任何补偿，纯等 10min watchdog）。认领即义务（ADR-001 闭式
            # 同口径），断流必有人推。
            # 审计（2026-08-25）：统一改用 ADR-001 闭式判定
            # get_open_work_obligations（与 recovery.handle_error 的断流
            # 补偿同源）——assignee 车道按负空间覆盖 claimed/running/rework/
            # blocked 等持有义务状态（created/submitted/reviewing 经
            # reviewer/creator 重叠车道返回，本过滤按 assignee 收敛），
            # stall 收口后凡名下还有 assignee 义务就给补偿续跑，不再只认
            # running/claimed（审石 E4 claimed 停摆案例）。
            _stall_resume_refs = [
                str(t.get("id") or "")[:8]
                for t in (
                    await TaskService().get_open_work_obligations(
                        agent.project_id, agent.id
                    )
                    or []
                )
                if t.get("assignee_id") == agent.id and t.get("id")
            ]
        except Exception as e:
            log.debug(
                "interrupted_resume_scan_failed",
                agent_id=agent.id,
                error=str(e),
            )

    # 9. One progress slice OR hook nudge — never unlimited
    # 批 C 第1步②：原「gate repair → _retrigger_for_turn_gate 重开整轮」
    # 分支已退役 —— 门禁修复前移为 run 内补步（build_gate_supplement_hint），
    # 收口仍违规走上面的显式记录分支，不再为补一句 commit_turn 开新 run。
    if _stall_parked:
        pass  # Parked — do not retrigger
    elif _stream_aborted:
        # N3 批28-1 施工2：平台掐断的 run 不自动续跑 —— abort 发起方
        #（批28-2 检测器）拥有后续处置权，本地 retrigger 会与其打架。
        pass
    elif _stall_resume_refs:
        # P1-3: 补偿唤醒优先于通用 retrigger 分支 —— 用卡死的同一上下文立刻
        # 重入只会再 stall；延迟唤醒 + 引导先核实状态再续跑/收口。
        from hiveweave.agents.recovery import mark_degraded

        mark_degraded(agent.id)  # E5: stall 打断 → 置位降级标志
        # turn_exit_gate 未决时第 7 节会把 disposition 置 "blocked"；既已进入
        # 45s 补偿唤醒分支（未触发 stall_parked/gate_parked），必须恢复为
        # "runnable"，否则 _arm_interrupted_resume._fire 会因 disposition 在
        # _parked 集合里静默丢弃唤醒，导致 agent 永久失联（s3-clone_27 实锤）。
        agent.disposition = "runnable"
        agent._arm_interrupted_resume(_stall_resume_refs)
    elif budget_exhausted:
        if _auto_exit:
            # T16：延续唤醒兜底（+10min，幂等键 per-run）—— interrupted run
            # 的续跑来源。legacy 的「预算墙权威收口、不再重触」语义保持原样。
            # 【dead branch】T16 增补（09-30）：auto 回合无墙钟预算 ⇒
            # 本子分支不可达（_arm_budget_continue 同 marked dead）。
            agent._arm_budget_continue()
            log.info(
                "t16_budget_continue_scheduled",
                agent_id=agent.id,
                delay_s=getattr(agent, "_BUDGET_CONTINUE_DELAY_S", 600.0),
            )
            try:
                from hiveweave.services.telemetry import telemetry

                telemetry.turn_exit_gate(
                    agent.id,
                    [],
                    "t16_budget_interrupted",
                    gate_round=0,
                )
            except Exception:
                pass
            # 不 return：落到 I10 收口评估（auto 预算停 exit_decision 必
            # not-ok，maybe_wake_sole_advancer 天然跳过；若 ok 则唤醒唯一
            # 可推进者亦与延续唤醒同向）。
        # 预算墙是权威收口（DSH: budget stop）。模型在 run 内已收到
        # [TURN BUDGET] pacing/soft 提示 + soft 续命的 commit 窗口；仍未
        # commit_turn 就收口 ⇒ 上面门禁分支已显式记录，不再开新 run 补一句
        # commit_turn（下一外部唤醒时模型按持久化 hint 先补提交）。
        log.info(
            "turn_budget_closed_no_retrigger",
            agent_id=agent.id,
            supplement_used=agent._turn_gate_count,
        )
        try:
            from hiveweave.services.telemetry import telemetry

            telemetry.turn_exit_gate(
                agent.id,
                [],
                "budget_closed",
                gate_round=agent._turn_gate_count,
            )
        except Exception:
            pass
    elif continue_slice:
        # ADR-002 切片续跑：门禁已 ok、仍有义务且本轮有进展 → 下一片以
        # 新 run 续跑。这是设计内切片（source=turn_continue），不是门禁
        # 修复 —— 门禁修复不再产生任何新 run。
        # T16 三期：收尾话术按模式分流（auto 下 commit_turn 已下架）。
        if _auto_exit:
            _slice_finish = (
                "Continue once more, then stop when done (the platform "
                "auto-closes the turn); if waiting on someone/a task, "
                'wait_on(refs=[{"kind": "task|agent|fact|user", '
                '"ref": "<id>"}]) first (commit_turn is delisted).'
            )
        else:
            _slice_finish = (
                "Continue once more, then commit_turn "
                "(prefer waiting/done_slice when idle on the user)."
            )
        await agent._retrigger_slice_continue(
            "[TURN CONTINUE] You still have actionable obligations and made "
            f"progress this slice. {_slice_finish}",
        )
    elif (
        phase == "in_progress"
        and open_obligations
        and agent._no_progress_streak == 0
        and bool(tool_calls)
    ):
        # TEST6 evening P2-5: slice budget spent but still productive —
        # arm deferred wake (scheduler), do not burn same-turn slices.
        agent._arm_productive_continue()
    elif turn_after_hint:
        agent._task_reminder_count += 1
        await agent._retrigger_for_open_tasks(turn_after_hint)
    else:
        await agent._maybe_self_retrigger()

    # I10 批9：run 正常完成的收口点 —— 评估「下一个该谁动」。
    # 病灶（s3-clone_13）：最后一个 run 正常完成后组织空转 14.9 分钟，
    # 唯一兜底是 silence_watchdog（阈值即空转粒度）。判据纯状态
    # （tasks 非终态 + agent_waits 未满足 + 各 agent 活跃度，见
    # services/idle_wakeup.py）：存在唯一可推进者 ⇒ 直接唤醒；
    # 无待办 ⇒ 恒不触发（防循环第一道闸）；同 agent 连唤有上限
    # （DSH maxConsecutiveWakes 同型）。gate 停泊 / stall 停泊不是
    # 正常完成（exit_decision.ok=False / disposition=blocked），不评估。
    if exit_decision.ok and not _stall_parked:
        try:
            from hiveweave.services.idle_wakeup import maybe_wake_sole_advancer

            await maybe_wake_sole_advancer(
                agent.project_id,
                exclude_agent_ids=frozenset({agent.id}),
                source="run_completion",
            )
        except Exception as e:
            # 批 9 审计 P3-1：主路径系统性失效必须可见，debug 不够。
            log.warning("idle_wakeup_run_completion_failed", error=str(e))
