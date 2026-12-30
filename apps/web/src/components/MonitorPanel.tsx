import { useState, useEffect, useCallback, useMemo } from "react";
import {
  Activity,
  AlertTriangle,
  ArrowRightLeft,
  Bot,
  Brain,
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  Clock,
  Coins,
  Cpu,
  MessageSquare,
  Play,
  Radio,
  RefreshCw,
  ShieldAlert,
  ShieldCheck,
  Terminal,
  TrendingUp,
  User,
  Wrench,
  Zap,
} from "lucide-react";
import EmptyState from "./EmptyState";
import ErrorState from "./ErrorState";
import { getAgentTraces } from "../api";
import type { TraceTurn, TraceEvent, RawTraceMessage } from "../api";
import { useAppStore } from "../store";
import { deriveHealthError, resolveAgentStatus } from "../utils/agentStatus";
import {
  formatDurationCompact,
  formatExactCount,
  formatTokenCount,
} from "./tokenUsageStats";

// ── Helpers ──────────────────────────────────────────────────

function formatTime(ms: number | undefined | null): string {
  if (!ms) return "";
  const d = new Date(ms);
  return (
    d.toLocaleTimeString("zh-CN", { hour12: false }) +
    "." +
    String(d.getMilliseconds()).padStart(3, "0")
  );
}

function formatClockShort(ms: number | undefined | null): string {
  if (!ms) return "";
  return new Date(ms).toLocaleTimeString("zh-CN", { hour12: false });
}

function isAlertEvent(eventType: string): boolean {
  return (
    eventType === "llm_fail" ||
    eventType === "crash" ||
    eventType === "circuit_open" ||
    eventType === "stream_fail" ||
    eventType.startsWith("llm_error.")
  );
}

function isSessionEvent(eventType: string): boolean {
  return eventType === "chat_start" || eventType === "chat_done";
}

function extractToolHint(name: string, args: string | object): string {
  try {
    const a = typeof args === "string" ? JSON.parse(args) : args;
    const pick = (...keys: string[]): string => {
      for (const k of keys) {
        const v = (a as Record<string, unknown>)?.[k];
        if (typeof v === "string" && v.trim()) return v.trim().slice(0, 60);
      }
      return "";
    };
    switch (name) {
      case "read_file":
      case "write_file":
      case "edit_file":
        return pick("path", "file_path");
      case "list_files":
        return pick("path");
      case "grep":
      case "search_files":
        return pick("pattern", "query");
      case "bash":
      case "run_command":
        return pick("command", "cmd");
      case "message_agent":
      case "send_inbox":
        return pick("to_agent_id", "agent_name");
      case "create_agent":
      case "hire_agent":
        return pick("role", "name");
      case "websearch":
        return pick("query");
      default:
        return "";
    }
  } catch {
    return "";
  }
}

interface TurnIntentSummary {
  badgeLabel: string;
  badgeClass: string;
  isAlert: boolean;
  preview: string;
}

/**
 * Derive a readable, scannable intent badge + preview from the raw user turn
 * without losing any real message content when expanded.
 */
function summarizeTurnIntent(turn: TraceTurn): TurnIntentSummary {
  const messages = turn.raw_messages || [];
  const userMsg = messages.find(
    (m) => m.role === "user" && !(m as { is_background?: boolean }).is_background,
  );
  const raw = (userMsg?.content || turn.summary || "").replace(/\s+/g, " ").trim();

  if (!raw) {
    return {
      badgeLabel: "空轮次",
      badgeClass: "bg-g-bg-muted text-g-fg-3",
      isAlert: false,
      preview: "(无用户输入内容)",
    };
  }

  if (raw.startsWith("[VERIFIER FAIL]") || raw.includes("verdict=FAIL")) {
    return {
      badgeLabel: "验证未通过",
      badgeClass: "bg-g-red-bg text-g-red",
      isAlert: true,
      preview: raw.slice(0, 140),
    };
  }

  if (raw.startsWith("## Messages")) {
    const cleaned = raw
      .replace(/^##\s*Messages\s*\([^)]*\)\s*[—-]\s*JSON lines[^{]*/i, "")
      .trim();
    return {
      badgeLabel: "协作消息",
      badgeClass: "bg-g-blue-bg text-g-blue",
      isAlert: false,
      preview: (cleaned || raw).slice(0, 140),
    };
  }

  if (raw.startsWith("## Goals Workbook")) {
    const cleaned = raw.replace(/^##\s*Goals Workbook\s*\([^)]*\)\s*/i, "").trim();
    return {
      badgeLabel: "目标更新",
      badgeClass: "bg-g-purple-bg text-g-purple",
      isAlert: false,
      preview: (cleaned || raw).slice(0, 140),
    };
  }

  if (raw.startsWith("## ")) {
    const cleaned = raw.replace(/^##\s*/, "");
    return {
      badgeLabel: "系统事件",
      badgeClass: "bg-g-bg-muted text-g-fg-2",
      isAlert: false,
      preview: cleaned.slice(0, 140),
    };
  }

  return {
    badgeLabel: "对话",
    badgeClass: "bg-g-bg-muted text-g-fg-2",
    isAlert: false,
    preview: raw.slice(0, 140),
  };
}

// ── Runtime Health Badge Derivation ─────────────────────────

interface HealthBannerState {
  tone: "alert" | "active" | "waiting" | "idle";
  label: string;
  detail?: string;
}

const LIVE_PHASE_LABELS: Record<string, string> = {
  llm: "LLM 生成中",
  tool: "工具执行中",
  subagent: "子代理运行",
  working: "运行中",
  waiting: "等待响应",
};

const DISPOSITION_LABELS: Record<string, string> = {
  waiting_human: "等待人工处理",
  waiting_agent: "等待同事回复",
  waiting_timer: "等待定时唤醒",
  blocked: "当前阻塞",
  complete: "本轮已交付",
};

function deriveRuntimeBanner(input: {
  healthError: string | null;
  isProcessing: boolean;
  disposition?: string;
  livePhase?: string;
  liveDetail?: string | null;
  pendingApprovalCount: number;
  recentAlertCount: number;
}): HealthBannerState {
  const resolved = resolveAgentStatus({
    healthError: input.healthError,
    isProcessing: input.isProcessing,
    disposition: input.disposition,
    lifecycle: "idle",
  });

  if (resolved.layer === "health") {
    return { tone: "alert", label: "运行异常", detail: resolved.message };
  }
  if (resolved.layer === "processing") {
    const phaseLabel =
      (input.livePhase && LIVE_PHASE_LABELS[input.livePhase]) || "运行中";
    return {
      tone: "active",
      label: phaseLabel,
      detail: input.liveDetail || undefined,
    };
  }
  if (
    input.livePhase &&
    (input.livePhase === "llm" ||
      input.livePhase === "tool" ||
      input.livePhase === "subagent" ||
      input.livePhase === "working")
  ) {
    return {
      tone: "active",
      label: LIVE_PHASE_LABELS[input.livePhase] || "运行中",
      detail: input.liveDetail || undefined,
    };
  }
  if (input.pendingApprovalCount > 0) {
    return {
      tone: "waiting",
      label: "等待审批",
      detail: `${input.pendingApprovalCount} 项待确认`,
    };
  }
  if (resolved.layer === "disposition") {
    if (resolved.key === "blocked") {
      return { tone: "alert", label: "阻塞中" };
    }
    return {
      tone: resolved.key === "complete" ? "idle" : "waiting",
      label: DISPOSITION_LABELS[resolved.key] || resolved.key,
    };
  }
  if (input.recentAlertCount > 0) {
    return {
      tone: "alert",
      label: "存在近期告警",
      detail: `${input.recentAlertCount} 条错误记录`,
    };
  }
  return { tone: "idle", label: "空闲就绪" };
}

const BANNER_STYLES: Record<
  HealthBannerState["tone"],
  { bg: string; border: string; text: string; Icon: typeof Activity }
> = {
  active: {
    bg: "bg-g-green-bg",
    border: "border-g-green/25",
    text: "text-g-green",
    Icon: Activity,
  },
  waiting: {
    bg: "bg-g-yellow-bg",
    border: "border-g-yellow/25",
    text: "text-g-yellow",
    Icon: Clock,
  },
  alert: {
    bg: "bg-g-red-bg",
    border: "border-g-red/25",
    text: "text-g-red",
    Icon: AlertTriangle,
  },
  idle: {
    bg: "bg-g-blue-bg",
    border: "border-g-blue/20",
    text: "text-g-blue",
    Icon: CheckCircle2,
  },
};

// ── Sub-components ──────────────────────────────────────────

function MonitorLoadingSkeleton() {
  return (
    <div
      role="status"
      aria-busy="true"
      aria-label="正在加载监控数据"
      className="h-full p-3 space-y-3 bg-g-bg-soft/40"
    >
      <div className="rounded-gmLg border border-g-border bg-g-bg p-3 space-y-2">
        <div className="h-5 w-36 rounded-gmSm bg-g-bg-muted animate-pulse-soft motion-reduce:animate-none" />
        <div className="grid grid-cols-[repeat(auto-fit,minmax(135px,1fr))] gap-2">
          {[0, 1, 2, 3].map((i) => (
            <div
              key={i}
              className="h-12 rounded-gm bg-g-bg-soft animate-pulse-soft motion-reduce:animate-none"
            />
          ))}
        </div>
      </div>
      <div className="space-y-2">
        {[0, 1, 2].map((i) => (
          <div
            key={i}
            className="h-20 rounded-gmLg border border-g-border bg-g-bg p-3 space-y-2"
          >
            <div className="h-3 w-24 rounded-gmSm bg-g-bg-muted animate-pulse-soft motion-reduce:animate-none" />
            <div className="h-3.5 w-3/4 rounded-gmSm bg-g-bg-soft animate-pulse-soft motion-reduce:animate-none" />
          </div>
        ))}
      </div>
      <span className="sr-only">正在加载监控数据</span>
    </div>
  );
}

function TokenBar({
  input,
  output,
  compact = false,
}: {
  input: number;
  output: number;
  compact?: boolean;
}) {
  const total = input + output;
  const inPct = total > 0 ? Math.round((input / total) * 100) : 50;
  const outPct = 100 - inPct;

  return (
    <div
      className="flex items-center gap-2 text-[10px] font-mono tabular-nums min-w-0"
      title={`输入 ${formatExactCount(input)} (${inPct}%) · 输出 ${formatExactCount(output)} (${outPct}%)`}
    >
      <span className="text-g-blue whitespace-nowrap shrink-0">
        入 {formatTokenCount(input)}
      </span>
      <div
        className={`flex-1 ${compact ? "min-w-[40px]" : "min-w-[56px]"} h-1.5 bg-g-bg-muted rounded-full overflow-hidden flex`}
        role="img"
        aria-label={`输入占 ${inPct}%，输出占 ${outPct}%`}
      >
        {input > 0 && (
          <div
            className="bg-g-blue h-full"
            style={{ width: `${inPct}%`, minWidth: "3px" }}
          />
        )}
        {output > 0 && (
          <div
            className="bg-g-green h-full"
            style={{ width: `${outPct}%`, minWidth: "3px" }}
          />
        )}
      </div>
      <span className="text-g-green whitespace-nowrap shrink-0">
        出 {formatTokenCount(output)}
      </span>
    </div>
  );
}

function ToolBadge({ name }: { name: string }) {
  return (
    <span className="inline-flex items-center gap-1 whitespace-nowrap text-[10px] font-mono text-g-yellow bg-g-yellow-bg border border-g-yellow/20 px-1.5 py-0.5 rounded-gmSm shrink-0">
      <Wrench className="w-2.5 h-2.5 shrink-0" aria-hidden="true" />
      <span>{name}</span>
    </span>
  );
}

function MessageView({ msg }: { msg: RawTraceMessage }) {
  const [showThinking, setShowThinking] = useState(false);
  const role = msg.role;
  const content = msg.content || "";
  const thinking = msg.reasoning_content || msg.thinking || "";
  const toolCalls: Array<{
    name?: string;
    arguments?: string | object;
    function?: { name?: string; arguments?: string | object };
  }> = msg.tool_calls || [];

  if (role === "system") return null;

  if (role === "tool") {
    const preview = content.length > 220 ? content.slice(0, 220) + "…" : content;
    return (
      <div className="ml-3 pl-3 py-1 border-l-2 border-g-yellow/35 bg-g-bg-soft/60 rounded-r-gmSm text-[11px] font-mono text-g-fg-3">
        <div className="inline-flex items-center gap-1 text-[10px] font-medium text-g-yellow mb-0.5">
          <Terminal className="w-3 h-3 shrink-0" aria-hidden="true" />
          <span>工具返回</span>
        </div>
        <div className="whitespace-pre-wrap break-all text-g-fg-2 leading-relaxed">
          {preview || "(空返回)"}
        </div>
      </div>
    );
  }

  const isAssistant = role === "assistant";
  const RoleIcon = isAssistant ? Bot : User;

  return (
    <div
      className={`rounded-gm border p-2.5 space-y-1.5 ${
        isAssistant
          ? "border-g-border bg-g-bg"
          : "border-g-blue/20 bg-g-blue-bg/35"
      }`}
    >
      <div className="flex items-center gap-1.5">
        <span
          className={`inline-flex items-center gap-1 whitespace-nowrap rounded-gmSm px-1.5 py-0.5 text-[10px] font-medium ${
            isAssistant
              ? "bg-g-bg-muted text-g-fg-2"
              : "bg-g-blue-bg text-g-blue"
          }`}
        >
          <RoleIcon className="w-2.5 h-2.5 shrink-0" aria-hidden="true" />
          <span>{isAssistant ? "助手" : "输入"}</span>
        </span>
        {msg.created_at ? (
          <span className="text-[10px] font-mono tabular-nums text-g-fg-4 ml-auto">
            {formatTime(msg.created_at)}
          </span>
        ) : null}
      </div>

      {/* Collapsible Thinking Block (accessible button, no emoji) */}
      {thinking && (
        <div>
          <button
            type="button"
            onClick={() => setShowThinking((prev) => !prev)}
            aria-expanded={showThinking}
            className="inline-flex items-center gap-1 rounded-gmSm px-1.5 py-0.5 text-[10px] font-medium text-g-purple bg-g-purple-bg/70 hover:bg-g-purple-bg transition-colors duration-gm-btn focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-g-blue/50"
          >
            <ChevronRight
              className={`w-3 h-3 shrink-0 transition-transform duration-gm-btn ${
                showThinking ? "rotate-90" : ""
              }`}
              aria-hidden="true"
            />
            <Brain className="w-3 h-3 shrink-0" aria-hidden="true" />
            <span>思考过程</span>
            <span className="font-mono tabular-nums text-g-fg-3">
              ({formatExactCount(thinking.length)} 字)
            </span>
          </button>
          {showThinking && (
            <div className="hw-sec-in mt-1.5 ml-2 pl-2.5 border-l-2 border-g-purple/40 text-[11px] text-g-fg-2 whitespace-pre-wrap break-words max-h-40 overflow-y-auto leading-relaxed">
              {thinking}
            </div>
          )}
        </div>
      )}

      {/* Content */}
      {content && (
        <div className="text-xs text-g-fg whitespace-pre-wrap break-words leading-relaxed">
          {content}
        </div>
      )}

      {/* Tool Calls */}
      {toolCalls.length > 0 && (
        <div className="flex flex-col gap-1 pt-0.5">
          {toolCalls.map((tc, i) => {
            const name = tc.function?.name || tc.name || "unknown";
            const hint = extractToolHint(
              name,
              tc.function?.arguments || tc.arguments || "{}",
            );
            return (
              <div key={i} className="flex items-center gap-1.5 min-w-0">
                <ToolBadge name={name} />
                {hint && (
                  <span
                    className="text-[10px] font-mono text-g-fg-4 truncate min-w-0"
                    title={hint}
                  >
                    {hint}
                  </span>
                )}
              </div>
            );
          })}
        </div>
      )}
    </div>
  );
}

// ── Turn Card ────────────────────────────────────────────────

function TurnCard({
  turn,
  events,
  expanded,
  onToggle,
}: {
  turn: TraceTurn;
  events: TraceEvent[];
  expanded: boolean;
  onToggle: () => void;
}) {
  const messages = turn.raw_messages || [];

  const turnEvents = useMemo(() => {
    if (!turn.created_at) return [];
    const tStart = turn.created_at - 5000;
    const tEnd = turn.created_at + 600000;
    return events.filter(
      (e) =>
        e.event_type === "llm_round" &&
        e.created_at >= tStart &&
        e.created_at <= tEnd,
    );
  }, [events, turn.created_at]);

  const totalInput = turnEvents.reduce(
    (s, e) => s + (e.payload?.input_tokens || 0),
    0,
  );
  const totalOutput = turnEvents.reduce(
    (s, e) => s + (e.payload?.output_tokens || 0),
    0,
  );

  const intent = useMemo(() => summarizeTurnIntent(turn), [turn]);
  const timeText = formatTime(turn.created_at);
  const detailId = `monitor-turn-${turn.id}`;

  return (
    <article
      className={`rounded-gmLg border bg-g-bg shadow-gm-sm transition-colors duration-gm-btn overflow-hidden ${
        intent.isAlert
          ? "border-g-red/35 hover:border-g-red/50"
          : "border-g-border hover:border-g-border-strong"
      }`}
    >
      <button
        type="button"
        onClick={onToggle}
        aria-expanded={expanded}
        aria-controls={expanded ? detailId : undefined}
        className="w-full p-3 text-left hover:bg-g-bg-soft/60 transition-colors duration-gm-btn space-y-2 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-g-blue/50"
      >
        {/* Top Metadata Row: Turn Index + Resilient Badges + Time + Chevron */}
        <div className="flex items-center justify-between gap-2 min-w-0">
          <div className="flex flex-wrap items-center gap-1.5 min-w-0">
            <span className="inline-flex items-center whitespace-nowrap rounded-gmSm bg-g-bg-muted px-1.5 py-0.5 text-[10px] font-mono tabular-nums font-semibold text-g-fg-2 shrink-0">
              #{turn.turn_index}
            </span>
            <span
              className={`inline-flex items-center gap-1 whitespace-nowrap rounded-gmSm px-1.5 py-0.5 text-[10px] font-medium shrink-0 ${intent.badgeClass}`}
            >
              {intent.isAlert && (
                <AlertTriangle className="w-2.5 h-2.5 shrink-0" aria-hidden="true" />
              )}
              <span>{intent.badgeLabel}</span>
            </span>
            <span className="inline-flex items-center gap-1 whitespace-nowrap text-[10px] font-mono tabular-nums text-g-fg-3 shrink-0">
              <MessageSquare className="w-2.5 h-2.5 shrink-0" aria-hidden="true" />
              <span>{turn.message_count} 消息</span>
            </span>
            {turn.tool_call_count > 0 && (
              <span className="inline-flex items-center gap-1 whitespace-nowrap rounded-gmSm bg-g-yellow-bg text-g-yellow px-1.5 py-0.5 text-[10px] font-mono tabular-nums font-medium shrink-0">
                <Wrench className="w-2.5 h-2.5 shrink-0" aria-hidden="true" />
                <span>{turn.tool_call_count} 工具</span>
              </span>
            )}
            <span className="inline-flex items-center whitespace-nowrap text-[10px] font-mono tabular-nums text-g-fg-4 shrink-0">
              ~{formatTokenCount(turn.approx_tokens)} tok
            </span>
          </div>

          <div className="flex items-center gap-1.5 shrink-0">
            {timeText && (
              <span className="text-[10px] font-mono tabular-nums text-g-fg-4 whitespace-nowrap">
                {timeText}
              </span>
            )}
            <ChevronDown
              className={`w-4 h-4 text-g-fg-4 transition-transform duration-gm-btn shrink-0 ${
                expanded ? "rotate-180" : ""
              }`}
              aria-hidden="true"
            />
          </div>
        </div>

        {/* Intent Excerpt */}
        <div className="text-xs text-g-fg leading-snug line-clamp-2 break-words">
          {intent.preview}
        </div>

        {/* Token Bar when real LLM round token stats exist */}
        {totalInput + totalOutput > 0 && (
          <div className="pt-0.5">
            <TokenBar input={totalInput} output={totalOutput} compact />
          </div>
        )}
      </button>

      {expanded && (
        <div
          id={detailId}
          className="hw-sec-in px-3 pb-3 pt-2 border-t border-g-border bg-g-bg-soft/40 space-y-2"
        >
          {turnEvents.length > 0 && (
            <div className="rounded-gm border border-g-border bg-g-bg p-2.5 space-y-1.5">
              <div className="flex flex-wrap items-center justify-between gap-2 text-[10px] font-mono tabular-nums text-g-fg-3">
                <span className="font-semibold text-g-fg">
                  关联 {turnEvents.length} 次 LLM 调用
                </span>
                <span>
                  合计 入 {formatTokenCount(totalInput)} · 出 {formatTokenCount(totalOutput)}
                </span>
              </div>
              <div className="space-y-1">
                {turnEvents.map((ev, i) => (
                  <div
                    key={ev.id}
                    className="flex flex-wrap items-center gap-x-2 gap-y-1 text-[10px] font-mono tabular-nums text-g-fg-3"
                  >
                    <span className="text-g-blue font-semibold w-6">R{i}</span>
                    <span>入 {formatTokenCount(ev.payload?.input_tokens)}</span>
                    <span>出 {formatTokenCount(ev.payload?.output_tokens)}</span>
                    {ev.payload?.model && (
                      <span className="inline-flex items-center rounded-gmSm bg-g-bg-muted px-1.5 py-0.5 text-g-fg-2 max-w-[150px] truncate">
                        {ev.payload.model}
                      </span>
                    )}
                    {ev.payload?.finish_reason && (
                      <span className="text-g-fg-4">
                        finish:{ev.payload.finish_reason}
                      </span>
                    )}
                  </div>
                ))}
              </div>
            </div>
          )}

          <div className="space-y-2">
            {messages.map((msg, i) => (
              <MessageView key={i} msg={msg} />
            ))}
          </div>
        </div>
      )}
    </article>
  );
}

// ── Event Row (LLM Round / Session / Alert Detail) ──────────

function describeEventType(eventType: string): {
  label: string;
  pillClass: string;
  borderClass: string;
  Icon: typeof Zap;
} {
  if (eventType === "llm_round") {
    return {
      label: "LLM 调用",
      pillClass: "bg-g-blue-bg text-g-blue",
      borderClass: "border-g-border",
      Icon: Zap,
    };
  }
  if (eventType === "chat_start") {
    return {
      label: "对话开始",
      pillClass: "bg-g-blue-bg text-g-blue",
      borderClass: "border-g-border",
      Icon: Play,
    };
  }
  if (eventType === "chat_done") {
    return {
      label: "对话完成",
      pillClass: "bg-g-green-bg text-g-green",
      borderClass: "border-g-border",
      Icon: CheckCircle2,
    };
  }
  if (eventType === "llm_failover_switched") {
    return {
      label: "模型切换",
      pillClass: "bg-g-yellow-bg text-g-yellow",
      borderClass: "border-g-yellow/35",
      Icon: ArrowRightLeft,
    };
  }
  if (eventType === "circuit_close") {
    return {
      label: "熔断恢复",
      pillClass: "bg-g-green-bg text-g-green",
      borderClass: "border-g-green/30",
      Icon: ShieldCheck,
    };
  }
  if (isAlertEvent(eventType)) {
    const labelMap: Record<string, string> = {
      llm_fail: "LLM 失败",
      crash: "进程异常",
      circuit_open: "熔断触发",
      stream_fail: "流式中断",
    };
    return {
      label: labelMap[eventType] || "运行告警",
      pillClass: "bg-g-red-bg text-g-red",
      borderClass: "border-g-red/35",
      Icon: AlertTriangle,
    };
  }
  return {
    label: eventType,
    pillClass: "bg-g-bg-muted text-g-fg-2",
    borderClass: "border-g-border",
    Icon: Activity,
  };
}

function EventRow({ event }: { event: TraceEvent }) {
  const p = event.payload || {};
  const isRound = event.event_type === "llm_round";
  const meta = describeEventType(event.event_type);
  const EventIcon = meta.Icon;
  const timeText = formatTime(event.created_at);
  const errDetail =
    typeof p.error === "string"
      ? p.error
      : typeof p.reason === "string"
        ? p.reason
        : typeof p.message === "string"
          ? p.message
          : "";

  return (
    <div
      className={`rounded-gmLg border bg-g-bg shadow-gm-sm p-3 space-y-2 ${meta.borderClass}`}
    >
      <div className="flex flex-wrap items-center justify-between gap-2 min-w-0">
        <div className="flex flex-wrap items-center gap-2 min-w-0">
          <span
            className={`inline-flex items-center gap-1 whitespace-nowrap rounded-gmSm px-2 py-0.5 text-[10px] font-semibold shrink-0 ${meta.pillClass}`}
          >
            <EventIcon className="w-3 h-3 shrink-0" aria-hidden="true" />
            <span>{meta.label}</span>
          </span>

          {event.event_type === "chat_done" && (
            <div className="flex flex-wrap items-center gap-2 text-[11px] font-mono tabular-nums text-g-fg-3">
              {p.duration_ms != null && (
                <span className="inline-flex items-center gap-1 whitespace-nowrap">
                  <Clock className="w-3 h-3 shrink-0" aria-hidden="true" />
                  {formatDurationCompact(Number(p.duration_ms))}
                </span>
              )}
              {p.tokens != null && (
                <span className="whitespace-nowrap">
                  {formatTokenCount(Number(p.tokens))} tok
                </span>
              )}
            </div>
          )}

          {p.model && (
            <span
              className="inline-flex items-center gap-1 max-w-[160px] rounded-gmSm bg-g-bg-muted px-1.5 py-0.5 text-[10px] font-mono text-g-fg-2"
              title={`模型: ${String(p.model)}`}
            >
              <Cpu className="w-2.5 h-2.5 shrink-0" aria-hidden="true" />
              <span className="truncate">{String(p.model)}</span>
            </span>
          )}
        </div>

        {timeText && (
          <span className="text-[10px] font-mono tabular-nums text-g-fg-4 shrink-0">
            {timeText}
          </span>
        )}
      </div>

      {isRound && (
        <>
          <TokenBar input={p.input_tokens || 0} output={p.output_tokens || 0} />
          <div className="flex flex-wrap items-center gap-1.5 text-[10px] font-mono tabular-nums text-g-fg-3">
            {p.cache_read_tokens != null && p.cache_read_tokens > 0 && (
              <span className="rounded-gmSm bg-g-green-bg text-g-green px-1.5 py-0.5 whitespace-nowrap">
                缓存读 {formatTokenCount(p.cache_read_tokens)}
              </span>
            )}
            {p.finish_reason && (
              <span className="rounded-gmSm bg-g-bg-soft border border-g-border px-1.5 py-0.5 whitespace-nowrap">
                finish: {String(p.finish_reason)}
              </span>
            )}
            {p.msg_count != null && (
              <span className="rounded-gmSm bg-g-bg-soft border border-g-border px-1.5 py-0.5 whitespace-nowrap">
                msgs: {p.msg_count}
              </span>
            )}
            {p.tool_count != null && (
              <span className="rounded-gmSm bg-g-bg-soft border border-g-border px-1.5 py-0.5 whitespace-nowrap">
                tools: {p.tool_count}
              </span>
            )}
            {p.duration_ms != null && (
              <span className="rounded-gmSm bg-g-bg-soft border border-g-border px-1.5 py-0.5 whitespace-nowrap">
                耗时 {formatDurationCompact(Number(p.duration_ms))}
              </span>
            )}
          </div>
        </>
      )}

      {errDetail && (
        <div className="rounded-gmSm bg-g-red-bg/50 border border-g-red/20 px-2 py-1 text-[11px] font-mono text-g-red break-words">
          {errDetail}
        </div>
      )}
    </div>
  );
}

// ── Main Panel ───────────────────────────────────────────────

type TurnFilter = "all" | "with_tools" | "alerts";
type EventFilter = "all" | "llm" | "alerts" | "session";

export default function MonitorPanel({ agentId }: { agentId: string }) {
  const [traces, setTraces] = useState<{ turns: TraceTurn[]; events: TraceEvent[] }>({
    turns: [],
    events: [],
  });
  const [loading, setLoading] = useState(true);
  const [refreshing, setRefreshing] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [lastUpdatedAt, setLastUpdatedAt] = useState<number | null>(null);
  const [subTab, setSubTab] = useState<"turns" | "events">("turns");
  const [turnFilter, setTurnFilter] = useState<TurnFilter>("all");
  const [eventFilter, setEventFilter] = useState<EventFilter>("all");
  const [autoRefresh, setAutoRefresh] = useState(false);
  const [expandedTurnIds, setExpandedTurnIds] = useState<Set<string>>(new Set());

  // Read-only live runtime signals from store (gracefully empty in standalone tests)
  const liveStatus = useAppStore((s) => s.liveMap[agentId]);
  const healthInfo = useAppStore((s) => s.agentHealth[agentId]);
  const selectedProjectId = useAppStore((s) => s.selectedProjectId);
  const isProcessing = useAppStore((s) => s.processingAgents.includes(agentId));
  const disposition = useAppStore((s) => s.agentDispositions[agentId]);
  const activeModel = useAppStore((s) => s.agentActiveModel[agentId]);
  const pendingApprovals = useAppStore((s) => s.pendingApprovals[agentId]);

  const fetchTraces = useCallback(
    async (isInitial = false) => {
      if (isInitial) setLoading(true);
      else setRefreshing(true);
      try {
        const data = await getAgentTraces(agentId);
        setTraces(data);
        setError(null);
        setLastUpdatedAt(Date.now());
      } catch (e: unknown) {
        const msg = e instanceof Error ? e.message : "加载失败";
        setError(msg || "加载失败");
      } finally {
        setLoading(false);
        setRefreshing(false);
      }
    },
    [agentId],
  );

  useEffect(() => {
    let mounted = true;

    const doInitialFetch = async () => {
      setLoading(true);
      try {
        const data = await getAgentTraces(agentId);
        if (!mounted) return;
        setTraces(data);
        setError(null);
        setLastUpdatedAt(Date.now());
      } catch (e: unknown) {
        if (!mounted) return;
        const msg = e instanceof Error ? e.message : "加载失败";
        setError(msg || "加载失败");
      } finally {
        if (mounted) {
          setLoading(false);
          setRefreshing(false);
        }
      }
    };

    void doInitialFetch();

    return () => {
      mounted = false;
    };
  }, [agentId]);

  useEffect(() => {
    if (!autoRefresh) return;
    const interval = setInterval(() => {
      void fetchTraces(false);
    }, 10000);
    return () => clearInterval(interval);
  }, [autoRefresh, fetchTraces]);

  // Derived trace telemetry (pure render derivation, no redundant effects)
  const telemetry = useMemo(() => {
    const llmRounds = traces.events.filter((e) => e.event_type === "llm_round");
    const alertEvents = traces.events.filter(
      (e) =>
        isAlertEvent(e.event_type) || e.event_type === "llm_failover_switched",
    );
    const sessionEvents = traces.events.filter((e) =>
      isSessionEvent(e.event_type),
    );
    const chatDones = traces.events.filter((e) => e.event_type === "chat_done");

    const totalInput = llmRounds.reduce(
      (s, e) => s + (e.payload?.input_tokens || 0),
      0,
    );
    const totalOutput = llmRounds.reduce(
      (s, e) => s + (e.payload?.output_tokens || 0),
      0,
    );
    const totalTokens = totalInput + totalOutput;
    const totalDuration = chatDones.reduce(
      (s, e) => s + (e.payload?.duration_ms || 0),
      0,
    );
    const totalToolCalls = traces.turns.reduce(
      (s, t) => s + (t.tool_call_count || 0),
      0,
    );
    const totalApproxTokens = traces.turns.reduce(
      (s, t) => s + (t.approx_tokens || 0),
      0,
    );

    const toolTurnsCount = traces.turns.filter(
      (t) => (t.tool_call_count || 0) > 0,
    ).length;
    const alertTurnsCount = traces.turns.filter(
      (t) => summarizeTurnIntent(t).isAlert,
    ).length;

    return {
      llmRounds,
      alertEvents,
      sessionEvents,
      chatDones,
      totalInput,
      totalOutput,
      totalTokens,
      totalDuration,
      totalToolCalls,
      totalApproxTokens,
      toolTurnsCount,
      alertTurnsCount,
    };
  }, [traces]);

  const healthError = deriveHealthError(healthInfo, selectedProjectId);
  const pendingApprovalCount = pendingApprovals?.length ?? 0;

  const runtimeBanner = useMemo(
    () =>
      deriveRuntimeBanner({
        healthError,
        isProcessing,
        disposition,
        livePhase: liveStatus?.phase,
        liveDetail: liveStatus?.detail,
        pendingApprovalCount,
        recentAlertCount: telemetry.alertEvents.length,
      }),
    [
      healthError,
      isProcessing,
      disposition,
      liveStatus?.phase,
      liveStatus?.detail,
      pendingApprovalCount,
      telemetry.alertEvents.length,
    ],
  );

  const bannerStyle = BANNER_STYLES[runtimeBanner.tone];
  const BannerIcon = bannerStyle.Icon;

  const visibleTurns = useMemo(() => {
    const ordered = [...traces.turns].reverse();
    if (turnFilter === "with_tools") {
      return ordered.filter((t) => (t.tool_call_count || 0) > 0);
    }
    if (turnFilter === "alerts") {
      return ordered.filter((t) => summarizeTurnIntent(t).isAlert);
    }
    return ordered;
  }, [traces.turns, turnFilter]);

  const visibleEvents = useMemo(() => {
    const ordered = [...traces.events].reverse();
    if (eventFilter === "llm") {
      return ordered.filter((e) => e.event_type === "llm_round");
    }
    if (eventFilter === "alerts") {
      return ordered.filter(
        (e) =>
          isAlertEvent(e.event_type) || e.event_type === "llm_failover_switched",
      );
    }
    if (eventFilter === "session") {
      return ordered.filter((e) => isSessionEvent(e.event_type));
    }
    return ordered;
  }, [traces.events, eventFilter]);

  const allVisibleExpanded =
    visibleTurns.length > 0 &&
    visibleTurns.every((t) => expandedTurnIds.has(t.id));

  const toggleExpandAllTurns = () => {
    if (allVisibleExpanded) {
      setExpandedTurnIds(new Set());
    } else {
      setExpandedTurnIds(new Set(visibleTurns.map((t) => t.id)));
    }
  };

  if (loading) {
    return <MonitorLoadingSkeleton />;
  }

  if (error) {
    return (
      <div className="h-full bg-g-bg p-4">
        <ErrorState
          title="监控数据加载失败"
          detail={error}
          onRetry={() => void fetchTraces(true)}
        />
      </div>
    );
  }

  return (
    <div className="h-full flex flex-col bg-g-bg">
      {/* Top Runtime Health Overview Strip */}
      <div className="px-3 py-3 border-b border-g-border bg-g-bg-soft/60 space-y-3 shrink-0">
        {/* Row 1: Runtime Status Pill + Model/Approval Badges + Refresh Controls */}
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex flex-wrap items-center gap-2 min-w-0">
            <span
              role="status"
              aria-live="polite"
              className={`inline-flex items-center gap-1 whitespace-nowrap rounded-gmSm border px-2 py-1 text-[11px] font-semibold ${bannerStyle.bg} ${bannerStyle.border} ${bannerStyle.text}`}
              title={runtimeBanner.detail || runtimeBanner.label}
            >
              <BannerIcon className="w-3.5 h-3.5 shrink-0" aria-hidden="true" />
              <span>{runtimeBanner.label}</span>
              {runtimeBanner.detail && (
                <span className="font-normal max-w-[140px] truncate">
                  · {runtimeBanner.detail}
                </span>
              )}
            </span>

            {activeModel?.modelName && (
              <span
                className="inline-flex items-center gap-1 max-w-[160px] rounded-gmSm border border-g-border bg-g-bg px-2 py-1 text-[10px] font-mono text-g-fg-2"
                title={`当前模型: ${activeModel.modelName}`}
              >
                <Cpu className="w-3 h-3 text-g-fg-3 shrink-0" aria-hidden="true" />
                <span className="truncate">{activeModel.modelName}</span>
              </span>
            )}

            {pendingApprovalCount > 0 && (
              <span className="inline-flex items-center gap-1 whitespace-nowrap rounded-gmSm bg-g-yellow-bg text-g-yellow border border-g-yellow/25 px-2 py-1 text-[10px] font-mono tabular-nums font-medium">
                <ShieldAlert className="w-3 h-3 shrink-0" aria-hidden="true" />
                <span>{pendingApprovalCount} 待审批</span>
              </span>
            )}
          </div>

          {/* Controls */}
          <div className="flex items-center gap-1.5 shrink-0">
            {lastUpdatedAt && (
              <span className="hidden sm:inline text-[10px] font-mono tabular-nums text-g-fg-4">
                {formatClockShort(lastUpdatedAt)}
              </span>
            )}

            <button
              type="button"
              onClick={() => setAutoRefresh((prev) => !prev)}
              aria-pressed={autoRefresh}
              aria-label="切换每 10 秒自动刷新"
              className={`inline-flex items-center gap-1 whitespace-nowrap rounded-gmSm border px-2 py-1 text-[11px] font-medium transition-colors duration-gm-btn focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-g-blue/50 ${
                autoRefresh
                  ? "border-g-green/35 bg-g-green-bg text-g-green"
                  : "border-g-border bg-g-bg text-g-fg-3 hover:text-g-fg hover:bg-g-bg-soft"
              }`}
            >
              <Radio
                className={`w-3 h-3 shrink-0 ${
                  autoRefresh ? "animate-pulse-soft motion-reduce:animate-none" : ""
                }`}
                aria-hidden="true"
              />
              <span>{autoRefresh ? "自动 10s" : "自动"}</span>
            </button>

            <button
              type="button"
              onClick={() => void fetchTraces(false)}
              disabled={refreshing}
              aria-label="立即刷新监控数据"
              className="inline-flex items-center gap-1 whitespace-nowrap rounded-gmSm border border-g-border bg-g-bg px-2 py-1 text-[11px] font-medium text-g-blue hover:bg-g-blue-bg/60 hover:border-g-blue/30 active:scale-[0.97] disabled:opacity-50 transition-colors duration-gm-btn focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-g-blue/50"
            >
              <RefreshCw
                className={`w-3 h-3 shrink-0 ${
                  refreshing ? "animate-spin motion-reduce:animate-none" : ""
                }`}
                aria-hidden="true"
              />
              <span>刷新</span>
            </button>
          </div>
        </div>

        {/* Row 2: Scannable 4-Metric Health & Telemetry Counters (Intrinsic Panel Grid) */}
        <div className="grid grid-cols-[repeat(auto-fit,minmax(135px,1fr))] gap-2">
          <div className="rounded-gm border border-g-border bg-g-bg px-3 py-2 min-w-0">
            <div className="flex items-center gap-1 text-[10px] text-g-fg-3">
              <MessageSquare className="w-3 h-3 shrink-0" aria-hidden="true" />
              <span className="truncate">对话轮次</span>
            </div>
            <div className="mt-1 flex items-baseline justify-between gap-1 font-mono tabular-nums">
              <span className="text-sm font-semibold text-g-fg">
                {traces.turns.length}
              </span>
              <span className="text-[10px] text-g-fg-4 truncate">
                {telemetry.totalToolCalls} 工具
              </span>
            </div>
          </div>

          <div className="rounded-gm border border-g-border bg-g-bg px-3 py-2 min-w-0">
            <div className="flex items-center gap-1 text-[10px] text-g-fg-3">
              <Zap className="w-3 h-3 text-g-blue shrink-0" aria-hidden="true" />
              <span className="truncate">LLM 调用</span>
            </div>
            <div className="mt-1 flex items-baseline justify-between gap-1 font-mono tabular-nums">
              <span className="text-sm font-semibold text-g-blue">
                {telemetry.llmRounds.length}
              </span>
              <span className="text-[10px] text-g-fg-4 truncate">
                完成 {telemetry.chatDones.length}
              </span>
            </div>
          </div>

          <div
            className="rounded-gm border border-g-border bg-g-bg px-3 py-2 min-w-0"
            title={
              telemetry.totalTokens > 0
                ? `实测输入 ${formatExactCount(telemetry.totalInput)} · 输出 ${formatExactCount(telemetry.totalOutput)}`
                : `基于轮次上下文估算 ${formatExactCount(telemetry.totalApproxTokens)} tokens`
            }
          >
            <div className="flex items-center gap-1 text-[10px] text-g-fg-3">
              <Coins className="w-3 h-3 text-g-purple shrink-0" aria-hidden="true" />
              <span className="truncate">
                {telemetry.totalTokens > 0 ? "Token 流量" : "上下文估算"}
              </span>
            </div>
            <div className="mt-1 flex items-baseline justify-between gap-1 font-mono tabular-nums">
              <span className="text-sm font-semibold text-g-fg">
                {telemetry.totalTokens > 0
                  ? formatTokenCount(telemetry.totalTokens)
                  : `~${formatTokenCount(telemetry.totalApproxTokens)}`}
              </span>
              <span className="text-[10px] text-g-fg-4 truncate">
                {telemetry.totalTokens > 0
                  ? `入${formatTokenCount(telemetry.totalInput)}`
                  : "est."}
              </span>
            </div>
          </div>

          <div
            className={`rounded-gm border px-3 py-2 min-w-0 ${
              telemetry.alertEvents.length > 0
                ? "border-g-red/30 bg-g-red-bg/40"
                : "border-g-border bg-g-bg"
            }`}
          >
            <div className="flex items-center gap-1 text-[10px] text-g-fg-3">
              {telemetry.alertEvents.length > 0 ? (
                <AlertTriangle
                  className="w-3 h-3 text-g-red shrink-0"
                  aria-hidden="true"
                />
              ) : (
                <Clock className="w-3 h-3 text-g-green shrink-0" aria-hidden="true" />
              )}
              <span className="truncate">耗时 / 告警</span>
            </div>
            <div className="mt-1 flex items-baseline justify-between gap-1 font-mono tabular-nums">
              <span
                className={`text-sm font-semibold ${
                  telemetry.alertEvents.length > 0 ? "text-g-red" : "text-g-fg"
                }`}
              >
                {telemetry.alertEvents.length > 0
                  ? `${telemetry.alertEvents.length} 告警`
                  : formatDurationCompact(telemetry.totalDuration)}
              </span>
              <span
                className={`text-[10px] truncate ${
                  telemetry.alertEvents.length > 0 ? "text-g-fg-3" : "text-g-green"
                }`}
              >
                {telemetry.alertEvents.length > 0
                  ? formatDurationCompact(telemetry.totalDuration)
                  : "0 告警"}
              </span>
            </div>
          </div>
        </div>

        {/* Row 3: Real Token In/Out Visual Ratio Bar when LLM rounds exist */}
        {telemetry.totalTokens > 0 && (
          <TokenBar
            input={telemetry.totalInput}
            output={telemetry.totalOutput}
          />
        )}
      </div>

      {/* Sub-tabs + Filter Chips Bar */}
      <div className="px-3 py-2 border-b border-g-border bg-g-bg flex flex-wrap items-center justify-between gap-2 shrink-0">
        <div
          role="tablist"
          aria-label="监控视图切换"
          onKeyDown={(e) => {
            if (e.key === "ArrowRight" || e.key === "ArrowLeft") {
              e.preventDefault();
              setSubTab((prev) => (prev === "turns" ? "events" : "turns"));
            } else if (e.key === "Home") {
              e.preventDefault();
              setSubTab("turns");
            } else if (e.key === "End") {
              e.preventDefault();
              setSubTab("events");
            }
          }}
          className="inline-flex bg-g-bg-muted rounded-gm p-0.5 gap-0.5"
        >
          <button
            type="button"
            role="tab"
            aria-selected={subTab === "turns"}
            onClick={() => setSubTab("turns")}
            className={`px-3 py-1 text-[11px] rounded-gmSm font-mono tabular-nums transition-colors duration-gm-tab focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-g-blue/50 ${
              subTab === "turns"
                ? "bg-g-bg text-g-fg shadow-gm-sm font-semibold"
                : "text-g-fg-3 hover:text-g-fg"
            }`}
          >
            对话轮次 ({traces.turns.length})
          </button>
          <button
            type="button"
            role="tab"
            aria-selected={subTab === "events"}
            onClick={() => setSubTab("events")}
            className={`px-3 py-1 text-[11px] rounded-gmSm font-mono tabular-nums transition-colors duration-gm-tab focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-g-blue/50 ${
              subTab === "events"
                ? "bg-g-bg text-g-fg shadow-gm-sm font-semibold"
                : "text-g-fg-3 hover:text-g-fg"
            }`}
          >
            事件明细 ({traces.events.length})
          </button>
        </div>

        {subTab === "turns" ? (
          <div
            role="group"
            aria-label="轮次筛选"
            className="flex flex-wrap items-center gap-1"
          >
            {(
              [
                { id: "all", label: "全部", count: traces.turns.length },
                { id: "with_tools", label: "含工具", count: telemetry.toolTurnsCount },
                ...(telemetry.alertTurnsCount > 0
                  ? [
                      {
                        id: "alerts" as const,
                        label: "异常",
                        count: telemetry.alertTurnsCount,
                      },
                    ]
                  : []),
              ] as Array<{ id: TurnFilter; label: string; count: number }>
            ).map((f) => {
              const active = turnFilter === f.id;
              return (
                <button
                  key={f.id}
                  type="button"
                  onClick={() => setTurnFilter(f.id)}
                  aria-pressed={active}
                  className={`inline-flex items-center gap-1 whitespace-nowrap rounded-gmSm border px-2 py-0.5 text-[10px] font-medium transition-colors duration-gm-btn focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-g-blue/50 ${
                    active
                      ? f.id === "alerts"
                        ? "border-g-red/35 bg-g-red-bg text-g-red"
                        : "border-g-blue/35 bg-g-blue-bg text-g-blue"
                      : "border-g-border bg-g-bg text-g-fg-3 hover:text-g-fg"
                  }`}
                >
                  <span>{f.label}</span>
                  <span className="font-mono tabular-nums">{f.count}</span>
                </button>
              );
            })}

            {visibleTurns.length > 0 && (
              <button
                type="button"
                onClick={toggleExpandAllTurns}
                aria-label={allVisibleExpanded ? "收起全部对话轮次" : "展开全部对话轮次"}
                className="ml-1 text-[10px] font-medium text-g-blue hover:bg-g-blue-bg/60 px-2 py-0.5 rounded-gmSm whitespace-nowrap transition-colors duration-gm-btn focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-g-blue/50"
              >
                {allVisibleExpanded ? "全部收起" : "全部展开"}
              </button>
            )}
          </div>
        ) : (
          <div
            role="group"
            aria-label="事件类型筛选"
            className="flex flex-wrap items-center gap-1"
          >
            {(
              [
                { id: "all", label: "全部", count: traces.events.length },
                { id: "llm", label: "LLM", count: telemetry.llmRounds.length },
                { id: "alerts", label: "告警", count: telemetry.alertEvents.length },
                { id: "session", label: "会话", count: telemetry.sessionEvents.length },
              ] as Array<{ id: EventFilter; label: string; count: number }>
            ).map((f) => {
              const active = eventFilter === f.id;
              return (
                <button
                  key={f.id}
                  type="button"
                  onClick={() => setEventFilter(f.id)}
                  aria-pressed={active}
                  className={`inline-flex items-center gap-1 whitespace-nowrap rounded-gmSm border px-2 py-0.5 text-[10px] font-medium transition-colors duration-gm-btn focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-g-blue/50 ${
                    active
                      ? f.id === "alerts"
                        ? "border-g-red/35 bg-g-red-bg text-g-red"
                        : "border-g-blue/35 bg-g-blue-bg text-g-blue"
                      : f.id === "alerts" && f.count > 0
                        ? "border-g-red/25 bg-g-red-bg/40 text-g-red hover:bg-g-red-bg/70"
                        : "border-g-border bg-g-bg text-g-fg-3 hover:text-g-fg"
                  }`}
                >
                  <span>{f.label}</span>
                  <span className="font-mono tabular-nums">{f.count}</span>
                </button>
              );
            })}
          </div>
        )}
      </div>

      {/* Main Scrollable Content (pb-16 prevents overlap with floating assistant button) */}
      <div className="flex-1 overflow-y-auto p-3 pb-16 space-y-2 bg-g-bg-soft/30">
        {subTab === "turns" ? (
          traces.turns.length === 0 ? (
            <EmptyState
              icon={<TrendingUp />}
              title="暂无对话轮次数据"
              description="Agent 开始对话后，这里会显示每轮的消息、工具调用与 Token 流量；若项目尚未启动，请先上班"
              action={{
                label: "刷新检查",
                onClick: () => void fetchTraces(false),
                variant: "secondary",
              }}
            />
          ) : visibleTurns.length === 0 ? (
            <EmptyState
              icon={<TrendingUp />}
              title="当前筛选下无匹配轮次"
              description="没有符合当前筛选条件的对话轮次，可以切换回全部查看"
              action={{
                label: "显示全部轮次",
                onClick: () => setTurnFilter("all"),
                variant: "secondary",
              }}
            />
          ) : (
            visibleTurns.map((turn) => (
              <TurnCard
                key={turn.id}
                turn={turn}
                events={traces.events}
                expanded={expandedTurnIds.has(turn.id)}
                onToggle={() =>
                  setExpandedTurnIds((prev) => {
                    const next = new Set(prev);
                    if (next.has(turn.id)) next.delete(turn.id);
                    else next.add(turn.id);
                    return next;
                  })
                }
              />
            ))
          )
        ) : traces.events.length === 0 ? (
          <EmptyState
            icon={<Zap />}
            title="暂无运行事件记录"
            description="近 24 小时内的 LLM 调用、会话完成与运行告警都会按时间倒序记录在这里"
            action={{
              label: "刷新检查",
              onClick: () => void fetchTraces(false),
              variant: "secondary",
            }}
          />
        ) : visibleEvents.length === 0 ? (
          <EmptyState
            icon={<Activity />}
            title="当前筛选下无匹配事件"
            description="切换至「全部」可查看完整的运行事件流"
            action={{
              label: "显示全部事件",
              onClick: () => setEventFilter("all"),
              variant: "secondary",
            }}
          />
        ) : (
          visibleEvents.map((event) => <EventRow key={event.id} event={event} />)
        )}
      </div>
    </div>
  );
}
