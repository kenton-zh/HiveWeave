import { useMemo } from "react";
import {
  AlertCircle,
  CheckCircle2,
  Clock,
  Loader2,
  RotateCcw,
  X,
  Zap,
} from "lucide-react";
import {
  useQueueStore,
  entriesForAgent,
  normalizeProjectId,
  type DeliveryState,
  type PendingMessage,
} from "./queueStore";

/**
 * 待发消息队列面板（§8.3/§8.5）：内容 + 接收人 + 状态可见，可取消 / 失败可重试。
 * 数据唯一来自模块级 queueStore（projectId+agentId 键控），组件重挂不丢；
 * 「仅本地暂存(queued-local)」与「服务器已接收(accepted)」必须视觉可分。
 */

const STATE_META: Record<
  DeliveryState,
  { label: string; chip: string }
> = {
  "queued-local": {
    label: "仅本地暂存",
    chip: "bg-g-yellow-bg text-g-yellow border-g-yellow/35",
  },
  sending: {
    label: "发送中",
    chip: "bg-g-blue-bg text-g-blue border-g-blue/35",
  },
  accepted: {
    label: "服务器已接收",
    chip: "bg-g-green-bg text-g-green border-g-green/35",
  },
  failed: {
    label: "发送失败",
    chip: "bg-g-red-bg text-g-red border-g-red/35",
  },
};

function StateIcon({ state }: { state: DeliveryState }) {
  if (state === "sending") {
    return <Loader2 className="w-3 h-3 animate-spin shrink-0" strokeWidth={2.25} aria-hidden="true" />;
  }
  if (state === "accepted") {
    return <CheckCircle2 className="w-3 h-3 shrink-0" strokeWidth={2.25} aria-hidden="true" />;
  }
  if (state === "failed") {
    return <AlertCircle className="w-3 h-3 shrink-0" strokeWidth={2.25} aria-hidden="true" />;
  }
  return <Clock className="w-3 h-3 shrink-0" strokeWidth={2.25} aria-hidden="true" />;
}

function StateChip({ state }: { state: DeliveryState }) {
  const meta = STATE_META[state];
  return (
    <span
      data-testid="queue-state-chip"
      className={`inline-flex items-center gap-1 shrink-0 whitespace-nowrap text-[10px] font-medium px-2 py-0.5 rounded-full border leading-none ${meta.chip}`}
    >
      <StateIcon state={state} />
      <span>{meta.label}</span>
    </span>
  );
}

function QueueRow({
  msg,
  agentName,
  onRetry,
  onCancel,
}: {
  msg: PendingMessage;
  agentName?: string;
  onRetry: (id: string) => void;
  onCancel: (id: string) => void;
}) {
  const preview =
    msg.text.trim() ||
    (msg.attachments.length ? `（图片 ×${msg.attachments.length}）` : "（空消息）");
  const cancellable =
    msg.state === "queued-local" || msg.state === "accepted" || msg.state === "failed";
  const targetLabel = agentName || msg.agentId.slice(0, 8) + "…";
  return (
    <li
      data-testid="queue-item"
      className="flex items-start gap-2 rounded-gm border border-g-border/80 bg-white px-2.5 py-2 transition-colors duration-gm-btn hover:border-g-border-strong"
    >
      <div className="min-w-0 flex-1">
        <div className="flex items-center gap-1.5 flex-wrap">
          {msg.mode === "interrupt" && (
            <span className="inline-flex items-center gap-0.5 shrink-0 whitespace-nowrap text-[10px] font-semibold px-1.5 py-0.5 rounded-full bg-g-purple-bg text-g-purple border border-g-purple/30 leading-none">
              <Zap className="w-2.5 h-2.5 shrink-0" strokeWidth={2.25} aria-hidden="true" />
              插话
            </span>
          )}
          <span className="text-xs font-medium text-g-fg-2 shrink-0 whitespace-nowrap">
            → {targetLabel}
          </span>
          <StateChip state={msg.state} />
        </div>
        <p className="text-xs text-g-fg-2 mt-1 line-clamp-2 whitespace-pre-wrap break-words leading-relaxed">
          {preview}
        </p>
        {msg.state === "failed" && msg.errorMessage && (
          <p className="text-[11px] text-g-red mt-1 flex items-center gap-1">
            <AlertCircle className="w-3 h-3 shrink-0" strokeWidth={2} aria-hidden="true" />
            <span>{msg.errorMessage}</span>
          </p>
        )}
      </div>
      <div className="shrink-0 flex items-center gap-1.5 pt-0.5">
        {msg.state === "failed" && (
          <button
            type="button"
            data-testid="queue-retry"
            onClick={() => onRetry(msg.clientMessageId)}
            className="inline-flex items-center gap-1 whitespace-nowrap text-[11px] font-medium px-2 py-1 rounded-gmSm border border-g-blue/40 bg-g-blue-bg/60 text-g-blue hover:bg-g-blue-bg transition-colors duration-gm-btn"
            title="重新发送这条消息"
          >
            <RotateCcw className="w-3 h-3 shrink-0" strokeWidth={2} aria-hidden="true" />
            <span>重试</span>
          </button>
        )}
        {cancellable && (
          <button
            type="button"
            data-testid="queue-cancel"
            onClick={() => onCancel(msg.clientMessageId)}
            className="inline-flex items-center gap-1 whitespace-nowrap text-[11px] font-medium px-2 py-1 rounded-gmSm border border-g-border bg-white text-g-fg-3 hover:text-g-red hover:border-g-red/40 hover:bg-g-red-bg/40 transition-colors duration-gm-btn"
            title={
              msg.state === "accepted"
                ? "仅移除这条记录，不会撤回已送达的消息"
                : "取消这条未发送的消息"
            }
          >
            <X className="w-3 h-3 shrink-0" strokeWidth={2} aria-hidden="true" />
            <span>{msg.state === "accepted" ? "移除记录" : "取消"}</span>
          </button>
        )}
      </div>
    </li>
  );
}

export function PendingQueuePanel({
  projectId,
  agentId,
  agentName,
  onRetry,
  onCancel,
}: {
  projectId: string | null;
  agentId: string | null;
  agentName?: string;
  onRetry: (clientMessageId: string) => void;
  onCancel: (clientMessageId: string) => void;
}) {
  const entries = useQueueStore((s) => s.entries);
  const pid = normalizeProjectId(projectId);
  const list = useMemo(
    () => entriesForAgent(entries, pid, agentId),
    [entries, pid, agentId],
  );
  if (!agentId || list.length === 0) return null;

  const pendingCount = list.filter((m) => m.state === "queued-local").length;

  return (
    <section
      data-testid="pending-queue-panel"
      aria-label="待发消息队列"
      className="mb-2 rounded-gmLg border border-g-border bg-g-bg-soft px-3 py-2.5 shadow-gm-sm hw-msg-in"
    >
      <div className="flex items-center justify-between gap-2 flex-wrap">
        <div className="flex items-center gap-1.5 text-xs font-semibold text-g-fg-2">
          <Clock className="w-3.5 h-3.5 text-g-yellow shrink-0" strokeWidth={2} aria-hidden="true" />
          <span className="whitespace-nowrap">待发消息</span>
          <span className="inline-flex items-center justify-center rounded-full bg-g-bg-muted px-1.5 py-0.5 text-[10px] font-semibold text-g-fg-3 num leading-none">
            {list.length}
          </span>
        </div>
        {pendingCount > 0 && (
          <span
            role="status"
            aria-atomic="true"
            className="text-[11px] text-g-fg-3 num"
          >
            {pendingCount} 条将在当前回复完成后自动发送
          </span>
        )}
      </div>
      <ul className="mt-2 space-y-1.5">
        {list.map((m) => (
          <QueueRow
            key={m.clientMessageId}
            msg={m}
            agentName={agentName}
            onRetry={onRetry}
            onCancel={onCancel}
          />
        ))}
      </ul>
    </section>
  );
}

export default PendingQueuePanel;
