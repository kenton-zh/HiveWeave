import { useId, type RefObject } from "react";
import {
  AlertTriangle,
  Check,
  CornerDownRight,
  ImagePlus,
  ListPlus,
  Loader2,
  RotateCcw,
  SendHorizontal,
  Square,
  X,
} from "lucide-react";
import {
  composerSendLabel,
  ENQUEUE_HINT,
  INSERT_HINT,
  STOP_LABEL,
} from "./constants";
import { hasSendableContent } from "./queueStore";
import { PendingQueuePanel } from "./PendingQueuePanel";
import type { StopPhase } from "./stopRegistry";

/** 停止按钮相位样式（文案表 STOP_LABEL 在 chat/constants，与测试同源）。 */
const STOP_CLASS: Record<StopPhase, string> = {
  none: "bg-white border-g-border text-g-fg-2 hover:text-g-red hover:border-g-red/40 hover:bg-g-red-bg/50 disabled:opacity-40",
  stopping: "bg-g-yellow-bg border-g-yellow/40 text-g-yellow",
  uncertain: "bg-g-red-bg border-g-red/40 text-g-red hover:bg-g-red-bg",
  stopped: "bg-g-green-bg border-g-green/40 text-g-green",
};

function StopPhaseIcon({ phase }: { phase: StopPhase }) {
  if (phase === "stopping") {
    return <Loader2 className="w-3.5 h-3.5 animate-spin shrink-0" strokeWidth={2.25} aria-hidden="true" />;
  }
  if (phase === "uncertain") {
    return <RotateCcw className="w-3.5 h-3.5 shrink-0" strokeWidth={2.25} aria-hidden="true" />;
  }
  if (phase === "stopped") {
    return <Check className="w-3.5 h-3.5 shrink-0" strokeWidth={2.5} aria-hidden="true" />;
  }
  return <Square className="w-3 h-3 fill-current shrink-0" strokeWidth={2} aria-hidden="true" />;
}

export function ChatComposer({
  projectId,
  agentId,
  agentName,
  input,
  onInputChange,
  images,
  onRemoveImage,
  onFileInput,
  onPaste,
  onKeyDown,
  onCompositionStart,
  onCompositionEnd,
  fileInputRef,
  textareaRef,
  isStreaming,
  isAgentProcessing,
  stopPhase,
  onSend,
  onInsert,
  onStop,
  onRetryQueued,
  onCancelQueued,
  reloadLostNotice,
}: {
  projectId: string | null;
  agentId: string;
  agentName?: string;
  input: string;
  onInputChange: (value: string) => void;
  images: string[];
  onRemoveImage: (index: number) => void;
  onFileInput: (e: React.ChangeEvent<HTMLInputElement>) => void;
  onPaste: (e: React.ClipboardEvent) => void;
  onKeyDown: (e: React.KeyboardEvent<HTMLTextAreaElement>) => void;
  onCompositionStart: () => void;
  onCompositionEnd: () => void;
  fileInputRef: RefObject<HTMLInputElement | null>;
  textareaRef: RefObject<HTMLTextAreaElement | null>;
  isStreaming: boolean;
  isAgentProcessing: boolean;
  stopPhase: StopPhase;
  onSend: () => void;
  onInsert: () => void;
  onStop: () => void;
  onRetryQueued: (clientMessageId: string) => void;
  onCancelQueued: (clientMessageId: string) => void;
  reloadLostNotice: boolean;
}) {
  const inputId = useId();
  const hintId = useId();
  const busy = isStreaming || isAgentProcessing;
  const canSend = hasSendableContent(input, images);
  const stopLabel = STOP_LABEL[stopPhase];
  const stopIdle =
    !isStreaming && !isAgentProcessing && stopPhase !== "uncertain" && stopPhase !== "stopped";
  const attachDisabled = images.length >= 5 || isStreaming;

  return (
    <div className="px-4 py-3 border-t border-g-border bg-white shrink-0">
      {reloadLostNotice && (
        <p
          data-testid="queue-reload-lost"
          role="status"
          className="flex items-center gap-1.5 w-fit text-xs text-g-yellow bg-g-yellow-bg border border-g-yellow/35 rounded-gm px-3 py-1.5 mb-2"
        >
          <AlertTriangle className="w-3.5 h-3.5 text-g-yellow shrink-0" strokeWidth={2} aria-hidden="true" />
          <span>页面刷新，未发送的排队消息已丢失</span>
        </p>
      )}
      <PendingQueuePanel
        projectId={projectId}
        agentId={agentId}
        agentName={agentName}
        onRetry={onRetryQueued}
        onCancel={onCancelQueued}
      />
      <input
        type="file"
        ref={fileInputRef}
        onChange={onFileInput}
        accept="image/*"
        multiple
        className="hidden"
        aria-hidden="true"
        tabIndex={-1}
      />
      <div className="rounded-gmLg border border-g-border bg-g-bg-soft/80 shadow-gm-sm transition-colors duration-gm-btn focus-within:bg-white focus-within:border-g-blue focus-within:ring-2 focus-within:ring-g-blue/20">
        {images.length > 0 && (
          <div className="flex items-center gap-2 px-3 pt-3 pb-1 flex-wrap border-b border-g-border/60">
            {images.map((url, i) => (
              <div key={i} className="relative hw-msg-in">
                <img
                  src={url}
                  className="h-14 w-14 object-cover rounded-gm border border-g-border bg-white shadow-gm-sm"
                  alt={`待发送图片 ${i + 1}`}
                />
                <button
                  type="button"
                  aria-label={`移除图片 ${i + 1}`}
                  title="移除图片"
                  onClick={() => onRemoveImage(i)}
                  className="absolute -top-1.5 -right-1.5 w-5 h-5 bg-g-fg text-white rounded-full flex items-center justify-center shadow-gm-sm hover:bg-g-red transition-colors duration-gm-btn"
                >
                  <X className="w-3 h-3" strokeWidth={2.5} aria-hidden="true" />
                </button>
              </div>
            ))}
            <span className="ml-auto self-end pb-1 text-[11px] text-g-fg-3 num whitespace-nowrap">
              {images.length}/5 张图片
            </span>
          </div>
        )}
        <div className="px-3 pt-3 pb-1">
          <label htmlFor={inputId} className="sr-only">
            {agentName ? `向 ${agentName} 发送消息` : "输入对话消息"}
          </label>
          <textarea
            id={inputId}
            ref={textareaRef}
            value={input}
            onChange={(e) => onInputChange(e.target.value)}
            onKeyDown={onKeyDown}
            onPaste={onPaste}
            onCompositionStart={onCompositionStart}
            onCompositionEnd={onCompositionEnd}
            aria-describedby={hintId}
            rows={1}
            placeholder={agentName ? `向 ${agentName} 发送消息…` : "输入消息…"}
            className="w-full bg-transparent border-0 p-0 text-sm text-g-fg leading-relaxed resize-none focus:outline-none overflow-y-auto min-h-[40px] max-h-[200px] placeholder:text-g-fg-4"
          />
        </div>
        <div className="flex items-center justify-between gap-2 px-3 pb-2 pt-1 flex-wrap">
          <div className="flex items-center gap-2 min-w-0">
            <button
              type="button"
              onClick={() => fileInputRef.current?.click()}
              disabled={attachDisabled}
              aria-label="添加图片"
              title="添加图片（最多 5 张，支持粘贴）"
              className="inline-flex items-center justify-center w-8 h-8 rounded-gm text-g-fg-3 hover:text-g-blue hover:bg-g-bg-muted/80 disabled:opacity-40 disabled:cursor-not-allowed transition-colors duration-gm-btn shrink-0"
            >
              <ImagePlus className="w-4 h-4" strokeWidth={1.85} aria-hidden="true" />
            </button>
            <span
              id={hintId}
              className="inline-flex items-center gap-1.5 text-[11px] text-g-fg-3 select-none whitespace-nowrap"
            >
              <kbd className="rounded-gmSm border border-g-border bg-white px-1.5 py-0.5 font-sans text-[10px] font-medium text-g-fg-3 leading-none">
                Enter
              </kbd>
              <span>{busy ? "入队" : "发送"}</span>
              <span aria-hidden="true">·</span>
              <kbd className="rounded-gmSm border border-g-border bg-white px-1.5 py-0.5 font-sans text-[10px] font-medium text-g-fg-3 leading-none">
                Shift+Enter
              </kbd>
              <span>换行</span>
            </span>
          </div>
          <div className="flex items-center gap-2 shrink-0 ml-auto">
            {busy && (
              <button
                type="button"
                onClick={onInsert}
                disabled={!canSend}
                className="inline-flex items-center gap-1.5 whitespace-nowrap px-3 py-1.5 bg-white border border-g-blue/40 text-g-blue hover:bg-g-blue-bg/60 rounded-gm text-xs font-medium shadow-gm-sm transition-colors duration-gm-btn active:scale-[0.98] disabled:opacity-40 disabled:cursor-not-allowed"
                title={INSERT_HINT}
              >
                <CornerDownRight className="w-3.5 h-3.5 shrink-0" strokeWidth={2} aria-hidden="true" />
                <span>插话</span>
              </button>
            )}
            {/* FE-13 微文案（§10.1.5）：忙线点击发送实际入队（useChatSend），
                主操作文案如实显示「加入队列」并说明生效时机。 */}
            <button
              type="button"
              onClick={onSend}
              disabled={!canSend}
              title={busy ? ENQUEUE_HINT : "发送消息（Enter）"}
              className="inline-flex items-center gap-1.5 whitespace-nowrap px-3.5 py-1.5 bg-g-blue hover:bg-indigo-700 text-white rounded-gm text-xs font-medium shadow-gm-sm transition-colors duration-gm-btn active:scale-[0.98] disabled:opacity-40 disabled:cursor-not-allowed disabled:shadow-none"
            >
              {busy ? (
                <ListPlus className="w-3.5 h-3.5 shrink-0" strokeWidth={2} aria-hidden="true" />
              ) : (
                <SendHorizontal className="w-3.5 h-3.5 shrink-0" strokeWidth={2} aria-hidden="true" />
              )}
              <span>{composerSendLabel(busy)}</span>
            </button>
            <button
              type="button"
              onClick={onStop}
              disabled={stopIdle || stopPhase === "stopping" || stopPhase === "stopped"}
              data-testid="stop-button"
              className={
                "inline-flex items-center gap-1.5 whitespace-nowrap px-3 py-1.5 rounded-gm text-xs font-medium shadow-gm-sm transition-colors duration-gm-btn active:scale-[0.98] disabled:cursor-not-allowed disabled:shadow-none border " +
                STOP_CLASS[stopPhase]
              }
              title={
                stopPhase === "uncertain"
                  ? "上一次停止请求未获后端确认，点击重试"
                  : "停止当前执行轮次"
              }
            >
              <StopPhaseIcon phase={stopPhase} />
              <span>{stopLabel}</span>
            </button>
          </div>
        </div>
      </div>
    </div>
  );
}
