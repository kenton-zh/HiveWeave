import { memo, useMemo, useState } from "react";
import {
  AlertCircle,
  AlertTriangle,
  BellRing,
  Bot,
  CheckCircle2,
  ChevronDown,
  Info,
  Mail,
  Paperclip,
  Terminal,
} from "lucide-react";
import type { AttachmentRef, ChatMessage } from "./types";
import { CHAT_MOTION_CSS } from "./constants";
import { collectFileAttachments, collectMessageImages } from "./messageUtils";
import {
  digestPreview,
  digestRoleLabel,
  digestStatusLabel,
  parseSystemDigest,
  type DigestEntry,
  type SystemDigest,
} from "./systemDigest";
import { estimateMessageTokens } from "./tokenEstimate";
import { MarkdownText } from "./MarkdownText";
import { ImageGallery } from "./ImageGallery";
import {
  ContextMarkerRow,
  RoundBoundaryRow,
  ThinkingBlock,
  ToolCallRow,
} from "./EventRows";

/**
 * 消息气泡（FE-13 · 前端设计规格 §10.1.4 内容四分层）。
 *
 * 四类内容在此汇聚，分层落点：
 * - 用户消息 / Agent 业务回复 → 本文件的气泡本体（MarkdownText 安全红线沿用）；
 * - 工具调用 / 系统与协作事件 → `chat/EventRows.tsx` 的扁平事件行
 *   （ToolCallRow / FileToolChip / ThinkingBlock / RoundBoundaryRow /
 *   ContextMarkerRow），轻量可追溯，不与对话等重。
 *
 * 滚动契约（§10.1.7）不受分层影响：本组件是纯展示，贴底跟随 / 上翻不拉回
 * / 流式不重挂载全部由 useChatMessages 的 stickToBottom + memo 保证。
 */

/** 用于区分相邻消息是否属于同一发言方，控制轮次间距 vs 同组间距。 */
export function getMessageSpeakerGroup(msg: ChatMessage): string {
  if (msg._contextMarker || msg.role === "system") return "system";
  if (
    msg.role === "user" &&
    (msg.source === "agent" || msg.source === "system" || msg.source === "watchdog")
  ) {
    return `inbound:${msg.source}:${msg.fromAgentId || ""}`;
  }
  return msg.role;
}

/** 仅对真实纪元时间戳格式化 HH:mm（避开单元测试占位值如 timestamp: 1）。 */
function formatBubbleTime(ts: number): string | null {
  if (!Number.isFinite(ts) || ts < 86_400_000) return null;
  return new Date(ts).toLocaleTimeString("zh-CN", {
    hour: "2-digit",
    minute: "2-digit",
  });
}

/**
 * 消息附件里的 file 附件 chip（AttachmentRef kind==="file"）：展示名 + 大小，
 * 纯展示不设交互（urlOrId 可能是不透明存储 id，复制/打开都无意义）。
 */
function FileAttachmentChip({ att, onUserSide }: { att: AttachmentRef; onUserSide: boolean }) {
  const size =
    typeof att.bytes === "number" && att.bytes > 0 ? formatBytes(att.bytes) : undefined;
  return (
    <span
      className={`inline-flex max-w-[16rem] items-center gap-1.5 rounded-gm px-2 py-1 text-[11px] ${
        onUserSide
          ? "bg-white/15 text-white ring-1 ring-white/30"
          : "border border-g-border bg-g-bg-soft text-g-fg-2"
      }`}
      title={att.mediaType ? `${att.name} · ${att.mediaType}` : att.name}
    >
      <Paperclip className="w-3 h-3 shrink-0" strokeWidth={2} aria-hidden="true" />
      <span className="truncate min-w-0">{att.name}</span>
      {size && (
        <span
          className={`shrink-0 whitespace-nowrap num ${
            onUserSide ? "text-white" : "text-g-fg-4"
          }`}
        >
          {size}
        </span>
      )}
    </span>
  );
}

function formatBytes(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

type InboundSource = "agent" | "system" | "watchdog";

/** 来源徽章 —— 图标 + 文案双通道编码，不依赖纯色区分。 */
function SourceBadge({ source }: { source: InboundSource }) {
  if (source === "watchdog") {
    return (
      <span className="inline-flex items-center gap-1 whitespace-nowrap shrink-0 text-[10px] font-semibold px-2 py-0.5 rounded-full bg-g-yellow-bg text-g-yellow border border-g-yellow/35 leading-none">
        <BellRing className="w-3 h-3 shrink-0" strokeWidth={2.25} aria-hidden="true" />
        <span>看门狗</span>
      </span>
    );
  }
  if (source === "agent") {
    return (
      <span className="inline-flex items-center gap-1 whitespace-nowrap shrink-0 text-[10px] font-semibold px-2 py-0.5 rounded-full bg-g-blue-bg text-g-blue border border-g-blue/30 leading-none">
        <Mail className="w-3 h-3 shrink-0" strokeWidth={2.25} aria-hidden="true" />
        <span>成员来信</span>
      </span>
    );
  }
  return (
    <span className="inline-flex items-center gap-1 whitespace-nowrap shrink-0 text-[10px] font-semibold px-2 py-0.5 rounded-full bg-g-bg-muted text-g-fg-2 border border-g-border-strong leading-none">
      <Terminal className="w-3 h-3 shrink-0" strokeWidth={2.25} aria-hidden="true" />
      <span>系统</span>
    </span>
  );
}

/** 来源视觉表面：语义浅底 + 细边框（无粗 side-tab 色条），与 AI 回复白底及用户靛蓝气泡形成三层清晰区分。 */
const SOURCE_SURFACES: Record<
  InboundSource,
  { card: string; headerHover: string; divider: string; sectionDot: string }
> = {
  watchdog: {
    card: "bg-g-yellow-bg/65 border-g-yellow/35",
    headerHover: "hover:bg-g-yellow-bg",
    divider: "border-g-yellow/25",
    sectionDot: "bg-g-yellow",
  },
  agent: {
    card: "bg-g-blue-bg/50 border-g-blue/25",
    headerHover: "hover:bg-g-blue-bg/85",
    divider: "border-g-blue/20",
    sectionDot: "bg-g-blue",
  },
  system: {
    card: "bg-g-bg-soft border-g-border",
    headerHover: "hover:bg-g-bg-muted/80",
    divider: "border-g-border",
    sectionDot: "bg-g-fg-3",
  },
};

/** digest 条目渲染卡：来源 + 义务标记一行头（弹性折行、单枚标签不折断），正文真换行。 */
function DigestEntryCard({ entry }: { entry: DigestEntry }) {
  return (
    <div className="rounded-gm border border-g-border/90 bg-white px-3 py-2 shadow-gm-sm">
      <div className="flex flex-wrap items-center gap-1.5 mb-1.5">
        {entry.from && (
          <span className="text-xs font-semibold text-g-fg truncate max-w-[12rem]">
            {entry.from}
          </span>
        )}
        {entry.urgent && (
          <span className="inline-flex items-center whitespace-nowrap shrink-0 text-[10px] font-semibold px-2 py-0.5 rounded-full bg-g-red-bg text-g-red border border-g-red/35 leading-none">
            紧急
          </span>
        )}
        {entry.replyRequired && (
          <span className="inline-flex items-center whitespace-nowrap shrink-0 text-[10px] font-medium px-2 py-0.5 rounded-full bg-g-blue-bg text-g-blue border border-g-blue/30 leading-none">
            需回复
          </span>
        )}
        {entry.reportRequired && (
          <span className="inline-flex items-center whitespace-nowrap shrink-0 text-[10px] font-medium px-2 py-0.5 rounded-full bg-g-blue-bg text-g-blue border border-g-blue/30 leading-none">
            需汇报
          </span>
        )}
        {entry.status && (
          <span className="inline-flex items-center whitespace-nowrap shrink-0 text-[10px] font-medium px-2 py-0.5 rounded-full bg-g-bg-muted text-g-fg-2 border border-g-border leading-none">
            {digestStatusLabel(entry.status)}
          </span>
        )}
        {entry.youAre && (
          <span className="inline-flex items-center whitespace-nowrap shrink-0 text-[10px] font-medium px-2 py-0.5 rounded-full bg-g-purple-bg text-g-purple border border-g-purple/30 leading-none">
            {digestRoleLabel(entry.youAre)}
          </span>
        )}
        {entry.taskId && (
          <span
            className="text-[11px] font-mono text-g-fg-4 ml-auto shrink-0 whitespace-nowrap num"
            title={`任务 ${entry.taskId}`}
          >
            #{entry.taskId}
          </span>
        )}
      </div>
      {entry.content ? (
        <div className="text-xs text-g-fg-2 leading-relaxed whitespace-pre-wrap break-words select-text">
          {entry.content}
        </div>
      ) : (
        <div className="text-xs text-g-fg-4">（无正文）</div>
      )}
    </div>
  );
}

/** 展开态的 digest 结构化渲染；解析失败时调用方回退原文。 */
function DigestBody({ digest, sectionDot }: { digest: SystemDigest; sectionDot: string }) {
  return (
    <div className="space-y-3 max-h-[40vh] overflow-y-auto pr-0.5">
      {digest.sections.map((section, i) => (
        <section key={i}>
          <h4
            className="text-xs font-semibold text-g-fg-2 mb-2 flex items-center gap-2"
            title={section.title}
          >
            <span
              className={`w-1.5 h-1.5 rounded-full shrink-0 ${sectionDot}`}
              aria-hidden="true"
            />
            <span className="min-w-0 truncate">{section.title}</span>
            {section.entries.length > 0 && (
              <span className="text-[10px] font-medium text-g-fg-3 bg-white/80 border border-g-border rounded-full px-1.5 py-0.5 shrink-0 whitespace-nowrap num leading-none">
                {section.entries.length} 条
              </span>
            )}
          </h4>
          {section.entries.length > 0 && (
            <div className="space-y-2">
              {section.entries.map((e, j) => (
                <DigestEntryCard key={j} entry={e} />
              ))}
            </div>
          )}
          {section.notes.length > 0 && (
            <p
              className={`text-[11px] text-g-fg-3 leading-relaxed ${
                section.entries.length > 0 ? "mt-2" : ""
              }`}
            >
              {section.notes.join(" ")}
            </p>
          )}
        </section>
      ))}
    </div>
  );
}

/** 非真人入站消息（agent 来信 / 系统注入 / 看门狗唤醒 digest）。
 *
 * 采用原生 button 折叠头 + article 卡片容器：既满足 Compact Control Semantics
 * （键盘/读屏可达），也让展开区正文天然支持自由选中复制。
 * 系统注入的「## 标题 + JSON lines」digest 解析成结构化卡片，解析失败回退原文。
 */
function InboundLetter({
  msg,
  sourceName,
  spacingClass,
}: {
  msg: ChatMessage;
  sourceName?: string;
  spacingClass: string;
}) {
  const [open, setOpen] = useState(false);
  const source: InboundSource =
    msg.source === "agent" || msg.source === "watchdog" ? msg.source : "system";
  const surface = SOURCE_SURFACES[source];
  const time = new Date(msg.timestamp).toLocaleTimeString("zh-CN", {
    hour: "2-digit",
    minute: "2-digit",
  });
  const digest = useMemo(() => parseSystemDigest(msg.content), [msg.content]);
  const preview = digest
    ? digestPreview(digest)
    : (msg.content || "（无正文）")
        .replace(/\s+/g, " ")
        .replace(/(^|\s)#+\s*/g, "$1")
        .replace(/(^|\s)[-•]\s+/g, "$1")
        .trim();
  const titleLabel =
    sourceName ||
    (source === "watchdog"
      ? "看门狗唤醒"
      : source === "agent"
        ? "成员来信"
        : "系统消息");
  return (
    <div className={`flex justify-end ${spacingClass} hw-msg-in`}>
      <article
        data-inbound-source={source}
        className={`w-full max-w-[90%] rounded-gmLg rounded-tr-gmSm border overflow-hidden shadow-gm-sm ${surface.card}`}
      >
        <button
          type="button"
          aria-expanded={open}
          onClick={() => setOpen(!open)}
          className={`w-full flex items-center gap-2 px-3 py-2 text-left min-w-0 transition-colors duration-gm-btn ${surface.headerHover}`}
        >
          <SourceBadge source={source} />
          <span className="text-xs font-semibold text-g-fg shrink-0 truncate max-w-[10rem]">
            {titleLabel}
          </span>
          {!open && (
            <span className="text-xs text-g-fg-3 truncate min-w-0">
              {preview.slice(0, 72)}
              {preview.length > 72 ? "…" : ""}
            </span>
          )}
          <span className="text-[11px] text-g-fg-3 ml-auto shrink-0 flex items-center gap-1.5 whitespace-nowrap num">
            <span>{time}</span>
            <ChevronDown
              className={`w-3.5 h-3.5 text-g-fg-3 transition-transform duration-gm-btn shrink-0 ${
                open ? "rotate-180" : ""
              }`}
              strokeWidth={2}
              aria-hidden="true"
            />
          </span>
        </button>
        {open && (
          <div className={`px-3 py-2.5 border-t select-text ${surface.divider}`}>
            {digest ? (
              <DigestBody digest={digest} sectionDot={surface.sectionDot} />
            ) : (
              <div className="rounded-gm border border-g-border/80 bg-white px-3 py-2 text-xs text-g-fg-2 leading-relaxed whitespace-pre-wrap break-words max-h-[40vh] overflow-y-auto">
                {msg.content || "（无正文）"}
              </div>
            )}
          </div>
        )}
      </article>
    </div>
  );
}

/** 清理历史系统提示可能携带的前导警告符号，改由统一 lucide 图标呈现。 */
const LEADING_WARN_RE = /^\u26A0\uFE0F?\s*/;

function MessageBubbleInner({
  msg,
  isStreaming,
  thinkingElapsed,
  sourceName,
  agentName,
  streamStartedAt,
  grouped,
  isFirst,
}: {
  msg: ChatMessage;
  isStreaming?: boolean;
  thinkingElapsed?: number | null;
  sourceName?: string;
  agentName?: string;
  /** 本轮流开始时间（仅流式中的目标气泡有值）——实时 tok/s 用。 */
  streamStartedAt?: number;
  /** 是否与前一条消息同属一个发言组（控制 8px 组内间距 vs 16px 轮次间距）。 */
  grouped?: boolean;
  /** 是否为对话流首条消息。 */
  isFirst?: boolean;
}) {
  const spacingClass = isFirst ? "mt-0" : grouped ? "mt-2" : "mt-4";

  // 上下文边界标记优先于普通 system 气泡：它是分界线，不是消息。
  if (msg._contextMarker) {
    return <ContextMarkerRow kind={msg._contextMarker} content={msg.content} />;
  }

  if (msg.role === "system") {
    const isWarn = LEADING_WARN_RE.test(msg.content) || msg.id.endsWith("-orphan");
    const cleanText = msg.content.replace(LEADING_WARN_RE, "");
    return (
      <div className={`flex justify-center ${isFirst ? "my-2" : "my-4"} hw-msg-in`} role="status">
        <div
          className={`inline-flex items-start gap-2 max-w-[92%] rounded-gmLg px-3 py-2 border text-xs leading-relaxed shadow-gm-sm ${
            isWarn
              ? "bg-g-yellow-bg/80 border-g-yellow/35 text-g-yellow"
              : "bg-g-bg-soft border-g-border text-g-fg-3"
          }`}
        >
          {isWarn ? (
            <AlertTriangle className="w-3.5 h-3.5 shrink-0 mt-0.5" strokeWidth={2} aria-hidden="true" />
          ) : (
            <Info className="w-3.5 h-3.5 shrink-0 mt-0.5" strokeWidth={2} aria-hidden="true" />
          )}
          <p className="whitespace-pre-wrap">{cleanText}</p>
        </div>
      </div>
    );
  }

  // 非真人入站（agent 来信 / 系统注入 / 看门狗 digest）→ 信件卡片
  const isInboundMail =
    msg.role === "user" &&
    (msg.source === "agent" || msg.source === "system" || msg.source === "watchdog");
  if (isInboundMail) {
    return <InboundLetter msg={msg} sourceName={sourceName} spacingClass={spacingClass} />;
  }

  const segments = msg._segments || [];
  const hasSegments = segments.length > 0;
  // 「直播中」判据（FE-13 工具行自动展开用）：ChatPanel 传入的 isStreaming
  // prop（= msg.isStreaming || 本轮 draft 命中）与消息行自带标记任一命中。
  // 持久化消息两者皆无 ⇒ 工具行永远默认收起。
  const liveNow = !!isStreaming || !!msg.isStreaming;
  // segments 已含 thinking 时跳过 _thinking，避免双渲染。
  const segmentsHaveThinking = segments.some((s) => s.type === "thinking" && s.content);
  const thinking = msg._thinking || "";

  const isUser = msg.role === "user";
  const isEmpty =
    !msg.content && !thinking && !hasSegments && (!msg.toolCalls || msg.toolCalls.length === 0);

  // P1 附件区：msg.images 与 attachments 里 kind==="image" 合并为一个 gallery，file 附件出 chip。
  const galleryImages = collectMessageImages(msg);
  const fileAtts = collectFileAttachments(msg);

  // 生成统计：tokens 用与后端一致的 char-ratio 估算；速率流式期间实时
  // （draft.startedAt 起算），完成后用冻结的 _genStats.ms 做分母。
  const genTokens = !isUser ? estimateMessageTokens(msg) : 0;
  let genRate: number | null = null;
  if (!isUser && genTokens > 0) {
    if (isStreaming && streamStartedAt) {
      const elapsedS = Math.max(0.5, (Date.now() - streamStartedAt) / 1000);
      genRate = genTokens / elapsedS;
    } else if (msg._genStats && msg._genStats.ms > 0) {
      genRate = genTokens / (msg._genStats.ms / 1000);
    }
  }

  const timeLabel = formatBubbleTime(msg.timestamp);

  return (
    <div className={`flex flex-col ${isUser ? "items-end" : "items-start"} ${spacingClass} hw-msg-in`}>
      <div
        className={
          isUser
            ? "max-w-[85%] rounded-gmLg rounded-br-gmSm px-4 py-2.5 text-[14px] leading-relaxed text-white shadow-gm-sm"
            : "w-full max-w-[92%] rounded-gmLg rounded-tl-gmSm border border-g-border bg-white px-4 py-3 text-[14px] leading-relaxed text-g-fg shadow-gm-sm"
        }
        style={
          isUser
            ? { background: "linear-gradient(135deg, #5b54e8 0%, #4f46e5 55%, #4338ca 100%)" }
            : undefined
        }
      >
        {!isUser && (
          <div className="flex items-center gap-2 mb-2 pb-2 border-b border-g-border/70 min-w-0">
            <span
              className="w-5 h-5 rounded-gmSm flex items-center justify-center bg-g-green-bg border border-g-green/25 text-g-green shrink-0"
              aria-hidden="true"
            >
              <Bot className="w-3.5 h-3.5" strokeWidth={2.25} />
            </span>
            <span className="text-xs font-semibold text-g-fg truncate min-w-0">
              {agentName || "回复"}
            </span>
            {isStreaming && !isEmpty && (
              <span className="inline-flex items-center gap-1 rounded-full bg-g-green-bg border border-g-green/25 px-2 py-0.5 text-[10px] font-medium text-g-green shrink-0 whitespace-nowrap leading-none">
                <span className="w-1.5 h-1.5 rounded-full bg-g-green-vivid hw-status-live" aria-hidden="true" />
                生成中
              </span>
            )}
            <span className="ml-auto flex items-center gap-2 shrink-0">
              {genTokens > 0 && (
                <span className="text-[11px] text-g-fg-4 font-mono whitespace-nowrap num">
                  ~{genTokens.toLocaleString()} tok
                  {genRate != null && ` · ${genRate.toFixed(1)} tok/s`}
                </span>
              )}
              {timeLabel && (
                <span className="text-[11px] text-g-fg-4 whitespace-nowrap num">
                  {timeLabel}
                </span>
              )}
            </span>
          </div>
        )}
        {hasSegments ? (
          <div className="space-y-1">
            {!isUser && thinking && !segmentsHaveThinking && <ThinkingBlock content={thinking} />}
            {segments.map((seg, i) => {
              if (seg.type === "round_boundary") {
                return <RoundBoundaryRow key={`round-${seg.round ?? i}`} round={seg.round} />;
              }
              if (seg.type === "thinking" && seg.content) {
                return <ThinkingBlock key={`think-${i}`} content={seg.content} />;
              }
              if (seg.type === "text" && seg.content) {
                // P1 安全门：markdown 仅限 assistant text 段，用户原文按字面渲染。
                if (!isUser) {
                  return <MarkdownText key={`text-${i}`} content={seg.content} />;
                }
                return (
                  <p key={`text-${i}`} className="whitespace-pre-wrap my-1">
                    {seg.content}
                  </p>
                );
              }
              if (seg.type === "tool_call" && seg.tool) {
                return (
                  <ToolCallRow key={seg.tool.id ?? `tool-${i}`} call={seg.tool} live={liveNow} />
                );
              }
              return null;
            })}
          </div>
        ) : (
          <>
            {!isUser && thinking && <ThinkingBlock content={thinking} />}
            {msg.content && <p className="whitespace-pre-wrap">{msg.content}</p>}
            {!isUser && msg.toolCalls && msg.toolCalls.length > 0 && (
              <div className="mt-2 space-y-1">
                {msg.toolCalls.map((tc, i) => (
                  <ToolCallRow key={tc.id ?? i} call={tc} live={liveNow} />
                ))}
              </div>
            )}
          </>
        )}

        {!isUser && isStreaming && hasSegments && (
          <span
            className="inline-block w-[3px] h-4 rounded-full bg-g-blue ml-1 align-middle hw-stream-cursor"
            aria-hidden="true"
          />
        )}

        {/* fixplan #8：交付状态徽章（后端挂 metadata.delivery_state）。 */}
        {!isUser && msg.deliveryBadge && (
          <div
            data-testid="delivery-badge"
            className={
              "mt-2 inline-flex items-center gap-1.5 rounded-full border px-2.5 py-1 text-[11px] font-medium " +
              (msg.deliveryBadge.state === "complete"
                ? "bg-g-green-bg border-g-green/30 text-g-green"
                : "bg-g-yellow-bg border-g-yellow/35 text-g-yellow")
            }
            title={(msg.deliveryBadge.blockers || []).join("\n")}
          >
            {msg.deliveryBadge.state === "complete" ? (
              <CheckCircle2 className="w-3.5 h-3.5 shrink-0" strokeWidth={2} aria-hidden="true" />
            ) : (
              <AlertCircle className="w-3.5 h-3.5 shrink-0" strokeWidth={2} aria-hidden="true" />
            )}
            <span>
              {msg.deliveryBadge.state === "complete"
                ? `交付状态：已核验完成${
                    msg.deliveryBadge.deliveredAt
                      ? `（${msg.deliveryBadge.deliveredAt}）`
                      : ""
                  }`
                : `交付状态：未标记完工${
                    (msg.deliveryBadge.blockers || []).length > 0
                      ? `（${(msg.deliveryBadge.blockers || []).length} 项待收口）`
                      : ""
                  }`}
            </span>
          </div>
        )}

        {/* P1 附件区：正文（含光标）之后 —— 图片合并 gallery，file 附件出 chip。 */}
        {galleryImages.length > 0 && (
          <ImageGallery images={galleryImages} align={isUser ? "end" : "start"} />
        )}
        {fileAtts.length > 0 && (
          <div className="mt-2 flex flex-wrap gap-1.5">
            {fileAtts.map((att, i) => (
              <FileAttachmentChip key={`${att.urlOrId}:${i}`} att={att} onUserSide={isUser} />
            ))}
          </div>
        )}

        {!isUser && isEmpty && isStreaming && (
          <div className="flex items-center gap-2.5 py-1" role="status">
            {thinkingElapsed != null ? (
              <>
                <span className="flex gap-1.5" aria-hidden="true">
                  {[0, 160, 320].map((d) => (
                    <span
                      key={d}
                      className="w-2 h-2 rounded-full bg-g-blue hw-typing-dot"
                      style={{ animationDelay: `${d}ms` }}
                    />
                  ))}
                </span>
                <span className="text-xs font-medium hw-thinking-shimmer num">
                  思考中{thinkingElapsed > 0 ? ` · ${Math.floor(thinkingElapsed)}s` : ""}…
                </span>
              </>
            ) : (
              <span className="flex gap-1.5" aria-label="正在生成回复">
                {[0, 160, 320].map((d) => (
                  <span
                    key={d}
                    className="w-2 h-2 rounded-full bg-g-fg-4 hw-typing-dot"
                    style={{ animationDelay: `${d}ms` }}
                  />
                ))}
              </span>
            )}
          </div>
        )}
      </div>
      {isUser && timeLabel && (
        <span className="mt-1 px-1 text-[11px] text-g-fg-4 num select-none">
          {timeLabel}
        </span>
      )}
    </div>
  );
}

export const MessageBubble = memo(MessageBubbleInner);

export function ChatMotionStyles() {
  return <style>{CHAT_MOTION_CSS}</style>;
}
