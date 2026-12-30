"""Streaming finalize / broadcast / streamer callbacks.

Extracted from agent.py — behavior-preserving mechanical split (P1).
Module-level functions take ``agent`` as first arg; Agent methods are thin wrappers.
"""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any

import structlog

from hiveweave.db import meta as meta_db
from hiveweave.agents.constants import TOOL_RESULT_STREAM_EXCERPT
from hiveweave.agents.helpers.tools_def import _short_hash

log = structlog.get_logger(__name__)


def _fact_value(raw: object, agent_id: str, tool_name: str) -> str | None:
    """工具归因结论的值域闸（P1-2）。

    只接受 ``FACT_KINDS`` 里的枚举；None 原样返回；其余丢弃并留 warning。
    列消费方按枚举分组统计，拼错的值混进去会让「未分类」重新变成噪声。
    """
    if raw is None:
        return None
    from hiveweave.tools.result import FACT_KINDS

    if isinstance(raw, str) and raw in FACT_KINDS:
        return raw
    log.warning(
        "tool_fact_invalid",
        agent_id=agent_id,
        tool=tool_name,
        fact=str(raw)[:40],
    )
    return None


async def finalize_streaming_turn(
    agent: Any,
    *,
    msg_id: str | None = None,
    content: str | None = None,
    thinking: object | None = None,
    tool_calls_json: str | None = None,
    metadata: dict | None = None,
    allow_agent_wide_fallback: bool = True,
) -> bool:
    """Close this turn's streaming placeholder — never leave a DB orphan.

    ``update_message`` can return False without raising (no DB / no row).
    Callers used to clear ``_streaming_msg_id`` anyway → true orphans.
    This helper only drops the in-memory pointer after a confirmed clear.
    """
    target_id = agent._streaming_msg_id if msg_id is None else msg_id
    attrs: dict = {}
    if content is not None:
        attrs["content"] = content
    if thinking is not None:
        attrs["thinking"] = thinking
    if tool_calls_json is not None:
        attrs["tool_calls"] = tool_calls_json
    if metadata is not None:
        attrs["metadata"] = metadata

    # Never agent-wide-clear if a newer turn already owns another placeholder
    fallback = allow_agent_wide_fallback
    if (
        fallback
        and target_id is not None
        and agent._streaming_msg_id is not None
        and agent._streaming_msg_id != target_id
    ):
        fallback = False

    cleared = await agent._chat_msg.finalize_streaming_message(
        agent.id,
        target_id,
        attrs or None,
        allow_agent_wide_fallback=fallback,
    )
    if cleared and agent._streaming_msg_id == target_id:
        agent._streaming_msg_id = None
    return cleared


def broadcast_status(agent: Any, status: str, extra: dict | None = None) -> None:
    """广播状态变更（通过回调，不直接依赖 WebSocket）。"""
    if agent._on_status_change is not None:
        try:
            result = agent._on_status_change(
                agent.id, status, extra or {}
            )
            # 如果回调返回协程，不需要 await（fire-and-forget）
            if asyncio.iscoroutine(result):
                from hiveweave.util.async_tasks import spawn_background_task

                spawn_background_task(result, name=f"agent-{agent.id}-status-cb")
        except Exception:
            pass


def broadcast_stream_event(agent: Any, event: dict) -> None:
    """广播流事件（通过回调，不直接依赖 WebSocket）。"""
    etype = event.get("type", "?")
    has_cb = agent._on_stream_event is not None
    log.debug(
        "agent_broadcast_stream",
        agent_id=agent.id,
        event_type=etype,
        has_callback=has_cb,
    )
    if agent._on_stream_event is not None:
        try:
            result = agent._on_stream_event(agent.id, event)
            if asyncio.iscoroutine(result):
                from hiveweave.util.async_tasks import spawn_background_task

                spawn_background_task(result, name=f"agent-{agent.id}-stream-cb")
        except Exception as e:
            log.warning(
                "agent_broadcast_failed", agent_id=agent.id, error=str(e)
            )


def broadcast_agent_health(agent: Any, health: str, message: str = "") -> None:
    """广播 agent 健康事件（LLM 调用出错 / 恢复）。

    前端契约（经 publish_stream_event 发到 lobby + agent:{id} 频道）::

        {"type": "agent_health", "agentId": ..., "projectId": ...,
         "health": "error" | "ok", "message": "<错误摘要，截断 200 字符；ok 时为空串>",
         "at": <毫秒时间戳>}

    "agent_health" 不属于 _DELTA_ONLY_TYPES，因此会分发到 lobby。
    广播失败静默吞掉 —— 绝不能因广播异常搞挂 agent。
    """
    try:
        broadcast_stream_event(agent, {
            "type": "agent_health",
            "agentId": agent.id,
            "projectId": agent.project_id,
            "health": health,
            "message": message[:200],
            "at": int(time.time() * 1000),
        })
    except Exception as e:
        log.warning(
            "agent_health_broadcast_failed",
            agent_id=agent.id,
            error=str(e),
        )


async def on_delta(agent: Any, event: dict) -> None:
    """SSE delta 回调 — 转发给流事件回调 + 实时落库。

    每次 text_delta 都立即写入 DB streaming placeholder，确保：
    1. 前端长时间看不到新消息时（agent 多轮工具调用，
       placeholder 一直空），不会误判为 [对话被中断]
    2. 后端崩溃/重启时，部分输出已持久化

    文本累积器是 turn 级：round_start 不再清空。此前每轮把 DB content
    清零重写，重连/刷新后从 DB 恢复只能看到「当前轮」文本，用户已看到的
    前几轮叙述整段消失（表现为「回答变成一句话」）。前端 beginStreamRound
    现为 no-op（整轮时间线口径），DB 快照与直播 draft 对齐后，任何时刻
    从 DB 恢复都不会回退已见内容；finalize 仍按全量 segments 重写。
    """
    # P0-3: 任何 streamer 事件都算流式活动（僵尸判定信号）。
    # 本地 thinking 心跳不经此回调（agent._heartbeat 直接广播），
    # 不会掩盖「HTTP 挂死零事件」的真卡死。
    agent._last_stream_activity_at = time.time() * 1000
    if event.get("type") == "llm_queue":
        # Semaphore wait ping: keep zombie sweep alive, do not feed or
        # stop the thinking heartbeat (tokens have not started).
        return
    # 第一个 delta 到达 → 停止心跳（LLM 开始产出内容了）
    agent._stop_heartbeat()
    broadcast_stream_event(agent, event)

    # 工具循环新一轮 → BUG-7 按轮次累加 LLM 调用。
    # 注意：round_start 不清空 _streaming_text_acc / DB content ——
    # turn 级累计（见 docstring）。
    if event.get("type") == "round_start":
        _run_id = getattr(agent, "_current_run_id", None)
        if _run_id:
            try:
                await agent._run_ledger.increment_llm_calls(agent.id, _run_id)
                # N3 批28-2 施工2：LLM 轮开始 ⇒ 续约 run lease（收割活跃流
                # 的公平性前提 —— 续约停止 = 流死/协程死，才轮到 sweep 收割）。
                await agent._run_ledger.renew_lease(agent.id, _run_id)
            except Exception:
                pass
        # 轮次结构标记已下线（2026-09-05 渲染统一）：此前这里往 DB content
        # 插「—— 第 N 轮 ——」文本，与前端 live draft 的伪 text 段、终稿
        # metadata.segments 三种形态并存。现统一为 round_boundary 段——
        # live 由前端 beginStreamRound 插入、终稿由 build_display_segments
        # 按 tool_turn_acc 轮号标注产出；DB content 回归纯文本兜底（重连
        # 恢复走完整流重放或 segments，不再依赖 content 里的标记行）。
        return

    if event.get("type") == "text_delta" and agent._streaming_msg_id:
        acc = getattr(agent, "_streaming_text_acc", "")
        acc += event.get("content", "")
        agent._streaming_text_acc = acc
        # Save every chunk (not batch) — long tool-call sequences
        # produce few text deltas, and DB writes are cheap.
        try:
            await agent._chat_msg.update_message(
                agent.id, agent._streaming_msg_id,
                {"content": acc},
            )
        except Exception:
            pass  # Best-effort


async def on_tool_call(
    agent: Any, tool_name: str, arguments: str, tool_call_id: str
) -> dict:
    """工具执行回调 — 桥接 Streamer 和 ToolExecutor。

    Streamer 期望返回: {"role": "tool", "content": "...", "tool_call_id": "..."}
    ToolExecutor 返回: {"success": bool, "output": str, "error": str | None}
    """
    # 解析参数
    try:
        tool_args = json.loads(arguments) if arguments else {}
    except json.JSONDecodeError:
        tool_args = {}

    workspace = await agent._get_workspace_path()
    project_ws = await meta_db.get_project_workspace(agent.project_id) or workspace

    # 工具调用开始 → 停止心跳（agent 已进入工具执行阶段）
    agent._stop_heartbeat()

    # 广播工具调用开始
    broadcast_stream_event(
        agent,
        {
            "type": "tool_call_start",
            "tool_name": tool_name,
            "arguments": arguments,
            "tool_call_id": tool_call_id,
        },
    )

    # ── Durable Run Ledger: record step start ──
    step_id = None
    _run_id = getattr(agent, "_current_run_id", None)
    if _run_id:
        args_hash = _short_hash(arguments) if arguments else None
        # P2-1: 参数原文摘录截断落库 —— 超时命令此前只留 hash 事后不可考
        # （report P2-1/P2-3：120s 超时 ×2 命令内容无法还原）。
        _args_raw = arguments or ""
        args_excerpt = (
            (_args_raw[:200] + "…[truncated]" if len(_args_raw) > 200 else _args_raw)
            or None
        )
        # P2 fix(TEST10): 预分配 index 再 await，避免并行工具调用竞态
        # （多个并行 call 同时读 counter → 同 index）。先自增再落库。
        current_index = agent._run_step_counter
        agent._run_step_counter += 1
        try:
            step_id = await agent._run_ledger.record_step_start(
                agent_id=agent.id,
                run_id=_run_id,
                step_index=current_index,
                step_type="tool_call",
                tool_name=tool_name,
                tool_call_id=tool_call_id,
                tool_args_hash=args_hash,
                tool_args_excerpt=args_excerpt,
            )
            # BUG-7: increment tool counter at step start (covers interrupt path)
            await agent._run_ledger.increment_tool_calls(agent.id, _run_id)
            # N3 批28-2 施工2：工具步开始 ⇒ 续约 run lease（长工具轮不给
            # lease sweep 误收活跃 run 的窗口；单步 ≤10min，续约下限 15min
            # 已给足余量）。
            await agent._run_ledger.renew_lease(agent.id, _run_id)
        except Exception as e:
            log.debug("run_ledger.step_start_failed", error=str(e))

    # 执行工具
    #
    # report TEST_DSH_54 #2（2026-09-12）：在**进入 execute() 前一刻**落
    # "已开始"事实位。上面 record_step_start 只写了 INSERT（status='running'），
    # 而它在此处之前发生 —— 所以单看一行 running，无法区分
    # 「从未派发」与「执行中被整轮超时掐死」。少了这个输入，孤儿清扫只能
    # 一律记 outcome_unknown（"结果未知，先核实外部状态"），把 116 个从未
    # 执行的步骤也拖进副作用警告里（实测 submit_task×7 / update_task_status×12）。
    # 置位后：started=1 ⇒ 结果未知（可能已有副作用）；started=0 ⇒ 从未执行
    # ⇒ 必然无副作用 ⇒ 可直接重试。
    if step_id:
        await agent._run_ledger.mark_step_started(agent.id, step_id)

    try:
        result = await agent._tool_executor.execute(
            agent_id=agent.id,
            tool_name=tool_name,
            tool_args=tool_args,
            workspace_path=workspace,
            project_root=project_ws,
        )
    except Exception as exc:
        # 真根因修复（2026-09-13 TEST_DSH_55 P0-3，逐条见
        # docs/platform-issue-research/verify-2026-09-13/issue-3.md §2.4）：
        # execute() 过去**没有防护栏** —— 工具层任一未预期异常（实测主因是
        # finalize_tool_result 里 assert_fact_complete 的硬抛 AssertionError，
        # 55/115）会直接砸穿本函数，使下面的 record_step_end 被跳过 ⇒ 该行
        # 永久滞留 status='running' ⇒ 数分钟后被 sweep 一律改判
        # outcome_unknown（实测 115 步，其中 ≥48% 结果其实已知）。
        # 现在：先把这次「结果未知」写进账本（**不标 runner_failed**，理由见
        # 下方入参处的注释），
        # 再**原样抛出**（裸 raise 保留 traceback）—— 上层 tool_exec 的
        # [Tool Error] 路径与模型可见内容保持不变，不改变既有语义。
        if step_id:
            # 批 D 第 2 步任务 1：异常出口的结构化事实位。判定单一实现在
            # llm/streamer/tool_exec.is_platform_bug_exception（懒 import 防环）。
            # ⚠ 事实位计算包在**独立** try 里：它失败绝不能连带跳过下面的
            # record_step_end（那会把该行滞留 running → 被 sweep 误判
            # outcome_unknown —— P0-3 修的正是这个）。
            _exc_flags: dict = {}
            try:
                from hiveweave.llm.streamer.tool_exec import (
                    exception_fact_flags,
                )

                _exc_flags = exception_fact_flags(exc)
            except Exception as e:  # noqa: BLE001 — 事实位是旁支，宁缺勿假
                # 独立审计 P2-2：静默 = 「这行为什么没有 exception_type」
                # 无从排查。留 debug 摘要（不刷屏但可捞）。
                log.debug("exception_fact_flags_failed",
                          agent_id=agent.id,
                          error=str(e)[:200])
                _exc_flags = {}
            try:
                await agent._run_ledger.record_step_end(
                    agent_id=agent.id,
                    step_id=step_id,
                    status="failed",
                    result_hash=None,
                    result_size=0,
                    error=(
                        f"{type(exc).__name__}: {exc} —— 工具层异常，"
                        "结果未知（可能已执行，勿直接重试）"
                    ),
                    result_excerpt=f"{type(exc).__name__}: {exc}",
                    exception_type=_exc_flags.get("exception_type"),
                    is_platform_bug=_exc_flags.get("is_platform_bug"),
                    # ⚠ **不标 runner_failed**（审计 P0-3 第 1 条）：该格语义是
                    # 「命令从未执行」⇒ 下游读成「无副作用、可直接重试」。而本
                    # except 的触发点**在执行之后** ⇒ 命令可能已经执行过，标它
                    # 就是把「可能已有副作用」误报成「必然无副作用」——正是本批
                    # 要防的**副作用双发**。留 None（未确定）比标错安全。
                )
            except Exception as ledger_exc:
                log.debug("run_ledger.step_end_failed", error=str(ledger_exc))
        raise

    # ── Durable Run Ledger: record step end ──
    if step_id:
        # F5（2026-09-17）fail-loud：沙箱**判定成立**、而执行函数**自己声明了
        # 进程没启动**（`executed=False`，如 pwsh 缺失）。这类调用此前会被记成
        # `enforcement="confined"` ⇒ 读者以为"它在沙箱里跑过"。降级为 NULL 是
        # 修正，但**降级本身不产生可捞的信号**（NULL 与"非 spawn 工具"同形）
        # ⇒ 必须同时留一条日志，否则这个状态又变成沉默的默认值。
        if result.get("executed") is False:
            log.warning(
                "tool_not_started_despite_confined",
                tool=tool_name,
                enforcement=result.get("enforcement"),
                error=result.get("error"),
            )
        try:
            result_content = result.get("output") or ""
            # F4（平台修复计划 2026-08-30）：正交事实位落库 —— 工具层能确定
            # 时透传（runner_failed / command_failed / injection_applied），
            # F7：超时分类（timeout_kind / timeout_ms）。None = 未确定，不写。
            await agent._run_ledger.record_step_end(
                agent_id=agent.id,
                step_id=step_id,
                status="completed" if result.get("success") else "failed",
                result_hash=_short_hash(result_content[:1000]) if result_content else None,
                result_size=len(result_content),
                error=result.get("error"),
                result_excerpt=result_content or result.get("error"),
                runner_failed=result.get("runner_failed"),
                command_failed=result.get("command_failed"),
                injection_applied=result.get("injection_applied"),
                timeout_kind=result.get("timeout_kind"),
                timeout_ms=result.get("timeout_ms"),
                # #1 治本：执行面（confined/native）落库。spawn 类工具由
                # `acl_sandbox.entry.spawn_agent_command` 无条件盖戳（含原生
                # 分支）；非 spawn 工具没有该键 ⇒ None ⇒ 列留 NULL（不适用）。
                #
                # ⚠ F5（2026-09-17）：**戳说「在沙箱里」而进程从未启动** ——
                # `PwshUnavailableError` 那条出口返回普通 dict（非 None）⇒
                # 仍然盖上 `enforcement="confined"`，而命令**根本没启动**
                # （`exit_code=None`）。回执说"被约束"、事实是"没有进程、没有
                # 边界"，`run_steps.enforcement` 的列契约（"这次调用有没有被
                # 沙箱约束"）因此被答错。
                # ⇒ 执行面事实 `executed is False` 时**不落** enforcement
                #（NULL = 未判定/不适用，与列契约一致 —— 不回填成 native，
                # 那会把"没有进程"说成"确认无沙箱"），并 fail-loud 记一条，
                # 让"沙箱判定成立但没跑起来"在数据里可被捞出来。
                enforcement=(
                    None if result.get("executed") is False
                    else result.get("enforcement")
                ),
                # P0-3：拒绝成因（闭合枚举）/ 环境拒绝位 / 封条来源。
                # 非 spawn 工具、且未发生拒绝时这些键不存在 ⇒ None ⇒ 列留 NULL。
                denied_by=result.get("denied_by"),
                blocked_by_environment=result.get("blocked_by_environment"),
                sealed_by=result.get("sealed_by"),
                # 批 D 第 2 步：命令执行三正交位（P2-20）。值由 bash/pwsh
                # 构造点声明（exit_code 真值 / output_empty 按剥后缀前的
                # body / truncated 按 1MB 帽）；非 shell 工具缺键 ⇒ None ⇒
                # 列留 NULL（未判定，不臆断）。三列**互相独立**，绝不嵌套
                # （DSH defensive-patterns:7-9：「Surface each independent
                # fact (timedOut, signal, exitCode) on its own」）。
                exit_code=result.get("exit_code"),
                output_empty=result.get("output_empty"),
                truncated=result.get("truncated"),
                # 0-3：git 加固事实位（`HIVEWEAVE_GIT_HARDENED` 的消费者）。
                # 工具层给不出（None）⇒ 列留 NULL = 不适用/未判定，不回填 0。
                git_hardened=result.get("git_hardened"),
                exception_type=result.get("exception_type"),
                is_platform_bug=result.get("is_platform_bug"),
                # F5（2026-09-17 审计必修）：**执行面事实独立落库**。
                #
                # ⚠ 上一版只把「executed is False ⇒ enforcement 落 NULL」，
                # 却**没把 executed 本身传下去** ⇒ 落库面只有一根 enforcement
                # 列，于三种语义完全不同的情况**在数据里同形**（都是 NULL）：
                #   ① executed=False 判定成立但进程没起来 ← 要捞的正是这个
                #   ② 非 spawn 工具（write_file 等）—— 不适用
                #   ③ executed=None 未判定
                # ⇒ 「宣告了沙箱却根本没跑」不可查 —— **这正是 F5 的病本身**
                #（两个正交事实挤进一个字段），不能修了内存、又留在数据里。
                # 故本列与 `enforcement` **并列上报**，各答一个问题：
                #   enforcement = 打算走哪条路（判定）
                #   executed    = 命令到底有没有启动（执行）
                # 缺键 ⇒ None ⇒ NULL（不适用/未判定），**不回填成 1**。
                executed=result.get("executed"),
                # I1（2026-09-27）卷余量三正交位 —— **这是它们唯一的落库消费者**
                #（独立审计 ①-2 实测：工具出口把键带上来还不够，这里不读 ⇒
                # `record_step_end(disk_* = None)` ⇒ COALESCE 保留 NULL ⇒
                # 三列在生产里**恒 NULL**，本批功能等于零）。
                # 三列互相独立、绝不嵌套：**写了多少 ≠ 是否触顶 ≠ 树有没有回收**。
                # 缺键 ⇒ None ⇒ NULL（不适用/未监控），**不回填 0** ——
                # 0 是「观测到否」，与「没观测」不同形（P0-2 同族纪律）。
                disk_bytes_written=result.get("disk_bytes_written"),
                disk_limit_hit=result.get("disk_limit_hit"),
                proc_tree_reaped=result.get("proc_tree_reaped"),
                # P1-2：归因结论透传。值域外的一律丢弃并留痕 —— 不许把
                # 拼错的 FactKind 写进列里（下游按枚举消费）。
                fact=_fact_value(result.get("fact"), agent.id, tool_name),
            )
        except Exception as e:
            log.debug("run_ledger.step_end_failed", error=str(e))

    # 转换格式
    content = result.get("output") or ""
    if result.get("error") and not content:
        content = f"Error: {result['error']}"

    # 广播工具调用结束（result 摘要随事件推送，前端折叠行展开用）
    broadcast_stream_event(
        agent,
        {
            "type": "tool_call_end",
            "tool_name": tool_name,
            "tool_call_id": tool_call_id,
            "success": result.get("success", False),
            "result": (content or "")[:TOOL_RESULT_STREAM_EXCERPT],
        },
    )

    return {
        "role": "tool",
        "content": content,
        "tool_call_id": tool_call_id,
        # success / duplicate / end_turn 透传给 streamer：
        # - success: 失败调用
        # - duplicate: 同参已执行过无新效果（doom 加速）
        # - end_turn: commit_turn 已接受 → 硬断本轮工具循环（BUG-3）
        # - blocked: 平台护栏/沙箱/权限拒绝（H3 stall 分流）——必须透传，
        #   否则 tool_exec 的 blocked_ids 永远为空（2026-08-13 审计 P0）。
        # - runner_failed / command_failed / timeout_kind / timeout_ms：
        #   F4/F7 事实位（修复计划 2026-08-30）——必须透传给 tool_exec，
        #   否则 F8 advisory 归因拿不到「是墙的问题还是自己的问题」。
        #   这些键不会进入发给 LLM 的消息体 —— provider 组包时白名单剥离。
        # - self_repeat_kill: 批29 N4 跨 run 累计自重复击杀 —— 透传给
        #   tool_exec/tool_loop，复用 doom-loop 击杀路径收口整个 run。
        "success": result.get("success", False),
        "duplicate": result.get("duplicate", False),
        "end_turn": bool(result.get("end_turn")),
        "blocked": bool(result.get("blocked")),
        "self_repeat_kill": bool(result.get("self_repeat_kill")),
        "runner_failed": result.get("runner_failed"),
        "command_failed": result.get("command_failed"),
        "timeout_kind": result.get("timeout_kind"),
        "timeout_ms": result.get("timeout_ms"),
        # 批 D 第 2 步：命令三正交位透传给 tool_exec（与 F4 同理：不进
        # LLM 消息体，provider 组包白名单剥离；观测/回扫消费）。
        "exit_code": result.get("exit_code"),
        "output_empty": result.get("output_empty"),
        "truncated": result.get("truncated"),
        # Multimodal screenshot pixels (browse / assert_visual)
        "images": result.get("images"),
    }
