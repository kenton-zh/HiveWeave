"""Streamer orchestrator — thin class composing mixins."""
from __future__ import annotations

import asyncio
import time
from typing import Any, Awaitable, Callable

import httpx
import structlog

from hiveweave.llm.circuit_breaker import CircuitBreaker, circuit_breaker
from hiveweave.llm.failover import RunFailover
from hiveweave.llm.provider import ProviderConfig, ProviderFactory, provider_factory
from hiveweave.llm.retry import UPSTREAM_BREAKER_MARKER, RetryHandler, main_ride_budget

from .constants import (
    DEFAULT_PLACEHOLDER,
    HARD_TOTAL_TIMEOUT_S,
    MAX_TOOL_ROUNDS,
    TURN_BUDGET_EXHAUSTED_ERROR_CODE,
    TURN_TOTAL_TIMEOUT_ERROR_CODE,
)
from .context import ContextMixin
from .errors import CircuitBreakerOpenError
from .http_stream import HttpStreamMixin
from .tool_exec import ToolExecMixin
from .tool_loop import ToolLoopMixin
from .types import DeltaCallback, ToolCallCallback

log = structlog.get_logger(__name__)

# P1-7②/P2-6（TEST_DSH_70 批3）：per-agent 最近一次模型身份（provider@model）。
# 平台刻意不自动切模型（见 stream() 内注释），但库外人工改配置后换缓存域的
# 首请求零命中是**必然**（TEST_DSH_70：换模型后 6/6 runs near_zero）——没有
# 显式锚点时，命中率解读会把这份 cold_start 误读成「平台改写了前缀」。
# 这里在 stream 入口检测模型身份变更并广播（结构化日志 + agent 可见事件各一条）。
_LAST_MODEL_BY_AGENT: dict[str, str] = {}


def _classify_stream_exception(exc: BaseException) -> tuple[str | None, str, bool]:
    """区分本地资源/内存异常与远端 provider 故障。

    返回 ``(error_code, display_message, trip_circuit_breaker)``：
    - ``MemoryError`` 等本地异常空串时兜底类名（不再变 ``Unknown LLM error``），
      设稳定 ``local_memory_error`` 且 **不** 污染 provider 熔断器。
    """
    err_msg = str(exc).strip() or type(exc).__name__
    err_code = getattr(exc, "error_code", None)
    if isinstance(exc, MemoryError):
        return (err_code or "local_memory_error", err_msg, False)
    return (err_code, err_msg, True)


def reset_model_cold_start_registry(agent_id: str | None = None) -> None:
    """清空 cold-start 检测基准（测试隔离用；None = 全量）。"""
    if agent_id is None:
        _LAST_MODEL_BY_AGENT.clear()
    else:
        _LAST_MODEL_BY_AGENT.pop(agent_id, None)


class Streamer(
    ToolLoopMixin,
    HttpStreamMixin,
    ToolExecMixin,
    ContextMixin,
):
    """LLM 流式调用 + tool loop。

    用法::

        streamer = Streamer()
        result = await streamer.stream(
            agent_id="agent-123",
            messages=[{"role":"user","content":"你好"}],
            model_config={"base_url":"...","api_key":"...","model_id":"..."},
            tools=[...],
            on_delta=lambda evt: websocket.send(evt),
            on_tool_call=lambda name, args, tid: tool_executor.execute(name, args),
        )

    返回::

        {
            "status": "ok" | "empty" | "error",
            "content": "最终文本",
            "thinking": "推理内容",
            "tool_calls": [...],  # 工具调用历史
            "tool_turn_messages": [...],  # 所有 assistant+tool 消息
            "rounds": N,
            "usage": {"input":..,"output":..,"total":..},
            "error": "错误信息" | None,
        }
    """

    def __init__(
        self,
        provider_factory_inst: ProviderFactory | None = None,
        circuit_breaker_inst: CircuitBreaker | None = None,
        retry_handler: RetryHandler | None = None,
        max_tool_rounds: int = MAX_TOOL_ROUNDS,
    ) -> None:
        self._provider_factory = provider_factory_inst or provider_factory
        self._circuit_breaker = circuit_breaker_inst or circuit_breaker
        # T33（2026-09-29 设计更新）：主链路默认**波次级无界骑乘**
        # （main_ride_budget() → None）；env HIVEWEAVE_LLM_RETRY_MAX_RETRIES
        # >0 = 有界紧急刹车。测试注入 retry_handler 时尊重注入值。
        self._retry_handler = retry_handler or RetryHandler(
            max_retries=main_ride_budget()
        )
        # T34：per-run（per-实例）故障转移状态机 —— 实例由 agent 每 turn
        # 新建 ⇒ 状态随 run 结束丢弃，「run 结束/下回合恢复主模型」免清理。
        # 状态机方法（_failover_state / _effective_provider）住在
        # HttpStreamMixin 上（测试会裸构造 mixin 直调 _stream_single_round）。
        self._failover = RunFailover()
        self.max_tool_rounds = max_tool_rounds
        # 初值；每次 stream() 入口重置（同一实例可能因 empty 重试/failover
        # 被连续调用，跨 attempt 不得携带脏标志）
        self._context_rewrote = False
        # N3 批28-1 施工2：本 run 的 ledger run_id（agent 侧传入）——
        # abort 注册表用它做陈旧判废（老 run 的 abort 不掐新 run 的流）。
        # 每次 stream() 入口重置（同上理由）；旁路调用不传 = None。
        self._run_id: str | None = None

    # ── 主入口 ──────────────────────────────────────────────

    async def stream(
        self,
        agent_id: str,
        messages: list[dict],
        model_config: dict,
        tools: list[dict] | None = None,
        on_delta: DeltaCallback | None = None,
        on_tool_call: ToolCallCallback | None = None,
        max_tool_rounds: int | None = None,
        steer_queue: asyncio.Queue | None = None,
        skip_providers: set[str] | None = None,
        usage_sink: Callable[[dict], None] | None = None,
        exit_gate_check: Callable[[list[dict]], Awaitable[str | None]] | None = None,
        run_id: str | None = None,
    ) -> dict:
        """流式调用 LLM，执行 tool loop，返回最终结果。

        Args:
            agent_id: Agent ID（用于日志/遥测）
            messages: 初始消息列表（含 system + history + user）
            model_config: 模型配置 dict（base_url, api_key, model_id, ...）
            tools: 可用工具列表 [{type:"function", function:{name, description, parameters}}]
            on_delta: SSE delta 回调（text_delta/thinking_delta 等事件）
            on_tool_call: 工具执行回调，返回 {role:"tool", content, tool_call_id}
            max_tool_rounds: 本轮调用的 tool loop 上限。若提供则覆盖构造器
                默认值（来自 agent 的 DEFAULT_MAX_TOOL_ROUNDS = 600）。
                未提供时回退到 self.max_tool_rounds。
            exit_gate_check: 出口门禁同 run 补步回调（批 C 第1步②）。模型产出
                收尾文本但未 commit_turn、run 关闭前调用一次；返回 hint 则在
                同一 run 注入 user 消息续跑，返回 None 按原样收口。见
                _run_tool_loop 文档。
            run_id: 本 run 的 ledger run_id（N3 批28-1 施工2）—— 登记进
                abort 注册表供 abort_stream 陈旧判废；不传 = 按 agent 掐。

        Returns:
            结果 dict（见类文档字符串）
        """
        start_time = time.monotonic()
        # 每次 stream() 调用重置：empty 重试 / 同层 failover 会复用同一实例
        # 连续调用 stream()，上一 attempt 的改写标志不得泄漏到下一 attempt。
        self._context_rewrote = False
        self._run_id = run_id
        # T34：先登记主模型（幂等），再把生效配置换成已切换的备用模型 ——
        # 同一 run 内 agent 主循环因 transport 错误重开 stream() 时，转移态
        # 跨调用续用（不回跳主模型）；下回合新实例自然恢复主模型。
        _fo = self._failover_state()
        _fo.bind_primary(model_config, agent_id=agent_id)
        model_config = _fo.effective_config(model_config)
        provider = self._provider_factory.create(model_config)
        provider_name = model_config.get("name") or "primary"
        # #22（2026-09-16）：**错误 result 必须带「这次用的哪个 provider/model」**。
        # 现场：58/59 因 `RegionError`（HTTP 403「This model is not available in
        # your country.」）停摆，而 agent_events 的 payload 只有
        # `{error, error_type}` ⇒ 事后无法回答"是**哪个模型**被 region 拦"
        # （对比 `llm_unknown_error_sample` 是带 provider/model 的）。
        # 在**这里**盖一次即可覆盖全部 7 个错误出口（`_error_result` /
        # `http_stream` 的 4 处 / `tool_loop` 的 2 处）—— 逐个去改会立刻长出
        # "某条出口忘了带"的静默缺口（本仓在事实位白名单上栽过两次）。
        # ⚠ 只盖 `status == "error"` 的结果 ⇒ 正常流**逐字节不变**（缓存前缀纪律）。
        _llm_identity = {
            "provider": provider_name,
            "model": (
                getattr(provider, "model_name", "")
                or model_config.get("model_id")
                or ""
            ),
        }

        def _stamp_error_identity(res: Any) -> Any:
            if isinstance(res, dict) and res.get("status") == "error":
                for _k, _v in _llm_identity.items():
                    if _v:
                        res.setdefault(_k, _v)
            return res
        # E6: fallback 递归防环 —— 已尝试过的 provider 不再回跳（A→B→A 停）。
        tried = set(skip_providers or ())
        tried.add(provider_name)

        # 优先用调用方传入的 max_tool_rounds，未提供时回退到实例默认值
        effective_max_rounds = max_tool_rounds if max_tool_rounds else self.max_tool_rounds

        log.info(
            "stream_start",
            agent_id=agent_id,
            provider=provider.provider_type,
            model=provider.model_name,
            msg_count=len(messages),
            tool_count=len(tools or []),
        )

        # 熔断器注册（不再注册 fallback —— 自动模型切换已整体移除）。
        await self._circuit_breaker.register(provider_name)

        # P1-7②/P2-6（TEST_DSH_70 批3）：换模型 cold-start 广播。best-effort，
        # 绝不影响主流式链路。
        try:
            await self._broadcast_model_cold_start(agent_id, _llm_identity)
        except Exception as _cs_err:  # noqa: BLE001 — 观测信号不阻断流式
            log.debug("model_cold_start_broadcast_failed", error=str(_cs_err))

        # 熔断器检查。按 DSH 纪律移除全部自动 provider/模型切换，理由：
        # 1) 换 model = 换缓存域，前缀缓存整条作废（TEST_DSH_29 实测长闲置
        #    请求 100% 零命中，占全价 input token 的 90%）；
        # 2) 切换会在无核算的情况下静默改变模型身份，掩盖真实故障。
        # 熔断打开直接返回 error result（error_status=503），由重试 /
        # park / 容量治理接手。
        cb_result = await self._circuit_breaker.check(provider_name)
        if not cb_result.allowed:
            # B+（TEST_DSH_63）：快败文案必须带 UPSTREAM_BREAKER_MARKER +
            # provider 名 + 剩余冷却秒 —— 组4 run 级恢复与日志回归靠这个
            # token 识别「熔断快败」。MagicMock breaker 下该调用返回 Mock，
            # 仅进文案不作数值消费，不影响既有 mock 契约测试。
            cooldown_left_s = self._circuit_breaker.cooldown_left_s(provider_name)
            return self._breaker_open_error(
                provider_name, start_time, tried, cooldown_left_s
            )

        # 广播 start 事件
        await self._fire_delta(on_delta, {"type": "start"})

        try:
            # Turn budget（写死启用，见 constants.py 顶部说明）：外层
            # wait_for 是最终兜底 — 循环内闸口应先优雅收口。
            loop_coro = self._run_tool_loop(
                agent_id=agent_id,
                provider=provider,
                provider_name=provider_name,
                messages=list(messages),
                tools=tools,
                on_delta=on_delta,
                on_tool_call=on_tool_call,
                max_tool_rounds=effective_max_rounds,
                steer_queue=steer_queue,
                usage_sink=usage_sink,
                exit_gate_check=exit_gate_check,
            )
            result = await asyncio.wait_for(
                loop_coro,
                timeout=HARD_TOTAL_TIMEOUT_S + 30.0,
            )
            # 熔断器成功/失败上报已移至 _stream_single_round 按轮次精确上报（C10）
            result["duration_ms"] = int((time.monotonic() - start_time) * 1000)
            # 前缀改写信号：completion 据此决定是否把等价裁剪回写 DB。
            result["context_rewritten"] = self._context_rewrote
            return _stamp_error_identity(result)
        except TimeoutError:
            # Ultimate safety net — loop should have exited gracefully first.
            log.error(
                "stream_hard_timeout",
                agent_id=agent_id,
                timeout_s=HARD_TOTAL_TIMEOUT_S,
                timeout_kind="turn",  # F7：与工具自身超时（'command'）区分
            )
            try:
                from hiveweave.services.telemetry import telemetry
                telemetry.stream_total_timeout(agent_id)
            except Exception:
                pass
            await self._fire_delta(on_delta, {
                "type": "error",
                "content": (
                    f"回合预算耗尽（turn budget，{HARD_TOTAL_TIMEOUT_S}s 墙）"
                ),
            })
            # P0-2（qoder 双项目报告）：总超时归因为**上游级失败** —— 喂
            # 熔断器 / T34 连败计数 / T33 骑乘账（best-effort，不抛；详见
            # http_stream._feed_turn_total_timeout_gates）。此前本分支只返回
            # 裸 error result，下游 with_retry 看不见异常 ⇒ 不进重试、不上
            # 报熔断器、不触发 failover（实测 13,125 次调用仅 5 次）。
            # 防重复计数边界：轮级失败仍在 _run_round_chain 上报（C10），
            # 此处只补「整轮兜底超时」这一次独立失败。
            await self._feed_turn_total_timeout_gates(
                agent_id=agent_id,
                provider_name=provider_name,
                from_model=str(
                    getattr(provider, "model_name", "") or provider_name
                ),
                error_message=(
                    f"回合预算耗尽（turn budget，{HARD_TOTAL_TIMEOUT_S}s 墙）"
                ),
                error_code=TURN_BUDGET_EXHAUSTED_ERROR_CODE,
            )
            result = self._error_result("回合预算耗尽", start_time)
            # F7 补出口（TEST_DSH_50/51：真超时+悬挂上 timeout_kind 实测
            # 50% / 0%）。这条是**整轮兜底**超时（外层 wait_for），与工具
            # 自身声明的超时（tool_exec.py 的 `Command timed out after Ns`
            # → timeout_kind='command'）是两类，必须能机检区分。
            # 之前该分支只返回裸 error result，run_steps.timeout_kind 恒 NULL
            # → 「超时不可分类」这件事在 4 个 600s 硬杀 run 上原样残留。
            # 取值 `turn` 为本次新增，schema.py 的 F7 注释已同步。
            #
            # **落点边界（交付后审计指出）**：这两键在 turn 级 result 上，
            # 目前没有消费方会把它写进 run_steps —— `agents/streaming.py:284`
            # 读的是**工具执行结果**，不是本 result。`run_steps.timeout_kind
            # = 'turn'` 的真正落点是 `run_ledger.py` 的孤儿步骤清扫。
            # 这里置位是为了日志可分类 + 给上层留判断入口，不代表步骤级已覆盖。
            result["timeout_kind"] = "turn"
            result["timeout_ms"] = int((HARD_TOTAL_TIMEOUT_S + 30.0) * 1000)
            # P0-2：稳定错误码随行（timeout_kind 之外的机检通道，与熔断器
            # last_error_code 同源；timeout_kind='turn' 语义不动）。
            # P0-3：归因用**平台预算**码（不是上游总超时码）。旧码保留在
            # 常量里供历史行/熔断器口径兼容（见 constants.py 注释）。
            result["error_code"] = TURN_BUDGET_EXHAUSTED_ERROR_CODE
            return _stamp_error_identity(result)
        except Exception as e:
            err_code, err_msg, trip_breaker = _classify_stream_exception(e)
            if trip_breaker:
                await self._circuit_breaker.report_failure(
                    provider_name, error_code=err_code
                )
            log.exception(
                "stream_error",
                agent_id=agent_id,
                error=err_msg,
                error_code=err_code,
                exc_type=type(e).__name__,
            )
            await self._fire_delta(on_delta, {
                "type": "error", "content": err_msg
            })
            return _stamp_error_identity(
                self._error_result(err_msg, start_time, error_code=err_code)
            )
        finally:
            await self._fire_delta(on_delta, {"type": "done"})

    @staticmethod
    async def _broadcast_model_cold_start(agent_id: str, identity: dict) -> None:
        """检测 per-agent 模型身份变更并广播 cold-start 信号（P1-7②/P2-6）。

        换模型 = 换缓存域（provider 侧前缀缓存按模型键隔离）⇒ 换模型后的
        首请求 ``cache_read≈0`` 是必然，不是平台改写了前缀。此事实此前无
        锚点：探针只把它记成一次 ``model_changed`` 漂移，事后命中率归因
        （TEST_DSH_70：换模型后 6/6 runs near_zero）无从对照。修法 = 变更
        边界上广播两条信号（至少结构化日志 + agent 可见事件一条）：

        - 结构化日志 ``llm_model_changed_cold_start``（prev/new 模型身份）；
        - agent 可见事件：chat 上下文标记（``role=system``、``is_read=True``
          —— 不产生 wake/token 成本，UI 可画「模型从此处切换」分界）。

        身份键 = ``provider@model``（与错误回执 ``_llm_identity`` 同源）。
        首次见到某 agent（基准为空）不算变更 —— 后端重启本身已使 provider
        缓存失效，探针的 ``no_baseline`` 桶已覆盖该场景。
        """
        if not agent_id:
            return
        model_key = f"{identity.get('provider', '')}@{identity.get('model', '')}"
        if model_key == "@":
            return
        prev = _LAST_MODEL_BY_AGENT.get(agent_id)
        _LAST_MODEL_BY_AGENT[agent_id] = model_key
        if prev is None or prev == model_key:
            return
        log.warning(
            "llm_model_changed_cold_start",
            agent_id=agent_id,
            prev_model=prev,
            new_model=model_key,
            note=(
                "cache domain switched; first requests expected cold start "
                "(cache_read≈0) — not a platform-side prefix rewrite"
            ),
        )
        from hiveweave.services.chat_message import ChatMessageService

        await ChatMessageService().save_message({
            "agent_id": agent_id,
            "role": "system",
            "content": (
                f"模型已切换（{prev} → {model_key}）— 缓存域已更换，"
                "接下来首个请求预期冷启动（cache_read≈0），属预期行为。"
            ),
            "is_read": True,
            "metadata": {
                "source": "system",
                "context_marker": "model_switch",
                "prev_model": prev,
                "new_model": model_key,
            },
        })

    @staticmethod
    async def _read_error_body(response: httpx.Response) -> str:
        """读取错误响应体（限制 500 字符）。"""
        try:
            body = await response.aread()
            return body.decode("utf-8", errors="replace")[:500]
        except Exception:
            return "(streaming body)"

    @staticmethod
    def _strip_placeholder(text: str) -> str:
        """剥离开头的占位文本（不计为真实 LLM 输出）。

        Bug-5 修复: 用 while 循环剥除所有重复出现的占位符（防御旧消息历史
        中可能存在的累积占位符）。
        """
        if not text:
            return text
        while text.startswith(DEFAULT_PLACEHOLDER):
            text = text[len(DEFAULT_PLACEHOLDER):]
        return text

    @staticmethod
    async def _fire_delta(on_delta: DeltaCallback | None, event: dict) -> None:
        """触发 delta 回调（支持同步/异步）。"""
        if on_delta is None:
            return
        result = on_delta(event)
        if asyncio.iscoroutine(result):
            await result

    @staticmethod
    def _breaker_open_error(
        provider_name: str,
        start_time: float,
        tried: set[str],
        cooldown_left_s: int = 0,
    ) -> dict:
        """E6: 熔断打开且无有效 fallback → 503 error result（不进重试裸抛）。

        让 agent 层的 is_retryable 判定（429+5xx）接住，走既有同 tier
        failover；failover 无解 → 正常 handle_error → 配额风暴交 E7。

        B+（TEST_DSH_63）：文案必须含 ``UPSTREAM_BREAKER_MARKER`` + provider
        名 + 剩余冷却秒数 —— 这是开启期快败的识别 token（跨组契约，组4
        run 级恢复与日志回归都匹配它），不许改措辞时顺手删掉。
        """
        msg = (
            f"Circuit breaker open for provider '{provider_name}' "
            f"and no fallback available (tried={sorted(tried)}) "
            f"[{UPSTREAM_BREAKER_MARKER} cooldown_left_s={cooldown_left_s}]"
        )
        return Streamer._error_result(
            msg, start_time, error_status=503, error_headers={}
        )

    @staticmethod
    def _error_result(
        message: str,
        start_time: float,
        error_status: int | None = None,
        error_headers: dict[str, str] | None = None,
        error_code: str | None = None,
    ) -> dict:
        """构建错误结果 dict。

        L4（2026-09-11）：**不再携带 ``usage_rounds``**。原键恒为 ``[]`` 且注释
        自称「错误路径无成功轮次数据」—— 那是**越界断言**：整轮硬超时时轮次
        早已跑完，数据就在调用方的 ``usage_sink`` 里。该键的存在正是「两个
        权威源」分叉的根（R11 实测 7/7 终止 run 零账）。
        现在 usage **只经 sink** 推送，本函数不参与记账，也不许声明「没有」。
        """
        return {
            "status": "error",
            "content": "",
            "thinking": "",
            "tool_calls": [],
            "tool_turn_messages": [],
            "rounds": 0,
            "usage": None,
            "error": message,
            "duration_ms": int((time.monotonic() - start_time) * 1000),
            **(
                {"error_status": error_status}
                if error_status is not None
                else {}
            ),
            **({"error_headers": error_headers} if error_headers else {}),
            **({"error_code": error_code} if error_code else {}),
        }

