import { useEffect, useState } from "react";
import {
  Brain,
  Check,
  ChevronDown,
  Copy,
  FileText,
  Loader2,
  Scissors,
  X,
} from "lucide-react";
import type { ContextMarkerKind, ToolCall } from "./types";
import { toolCategories } from "./constants";
import { estimateTokens } from "./tokenEstimate";
import {
  extractToolFilePath,
  formatToolInputHint,
  toolResultFirstLine,
} from "./messageUtils";

/**
 * chat 事件行层（FE-13 · 前端设计规格 §10.1.4 内容四分层）。
 *
 * 四类内容的后两类落点 —— 从 MessageBubble.tsx 抽出为领域模块，让分层契约
 * 在代码结构上可读（气泡本体 = 用户消息 + Agent 业务回复两层，仍在
 * MessageBubble；工具调用 / 系统与协作事件 = 本文件的扁平事件行）：
 *
 * | 层               | 组件                              | 视觉权重             |
 * |------------------|-----------------------------------|----------------------|
 * | 工具调用         | ToolCallRow / FileToolChip        | 单行事件条，可展开   |
 * | 系统与协作事件   | ThinkingBlock / RoundBoundaryRow / ContextMarkerRow | 最轻，可折叠 |
 *
 * 不是删运行记录，而是让用户先读到有意义的信息、仍可追溯证据。
 */

/** DSH 风格思考行：单行 `思考 · 摘要`，点击展开全文。
 *
 * 与工具行同构的轻量折叠行，靠图标 + 淡紫语义标签 + 旋转箭头区分类型，
 * 避免与正文气泡竞争视觉层级。
 */
export function ThinkingBlock({ content }: { content: string }) {
  const [open, setOpen] = useState(false);
  const preview = content.replace(/\s+/g, " ").trim();
  const tokens = estimateTokens(content);
  return (
    <div
      className={`my-1 rounded-gm transition-colors duration-gm-btn ${
        open ? "bg-g-purple-bg/40 border border-g-purple/20" : "border border-transparent"
      }`}
    >
      <button
        type="button"
        onClick={() => setOpen(!open)}
        aria-expanded={open}
        className={`w-full flex items-center gap-2 text-left py-1.5 px-2 rounded-gm transition-colors duration-gm-btn ${
          open ? "hover:bg-g-purple-bg/70" : "hover:bg-g-bg-soft"
        }`}
      >
        <Brain
          className="w-3.5 h-3.5 shrink-0 text-g-purple"
          strokeWidth={2}
          aria-hidden="true"
        />
        <span className="inline-flex items-center rounded-gmSm bg-g-purple-bg px-1.5 py-0.5 text-[10px] font-semibold text-g-purple whitespace-nowrap shrink-0 leading-none">
          思考
        </span>
        {!open && (
          <span className="text-xs text-g-fg-3 truncate min-w-0">
            {preview}
          </span>
        )}
        <span className="ml-auto shrink-0 flex items-center gap-1.5">
          <span className="text-[11px] font-mono text-g-fg-4 num whitespace-nowrap">
            {tokens.toLocaleString()} tok
          </span>
          <ChevronDown
            className={`w-3.5 h-3.5 text-g-fg-4 transition-transform duration-gm-btn shrink-0 ${
              open ? "rotate-180" : ""
            }`}
            strokeWidth={2}
            aria-hidden="true"
          />
        </span>
      </button>
      {open && (
        <div className="px-3 pb-2.5 pt-1">
          <div className="border-l-2 border-g-purple/40 pl-3 text-xs text-g-fg-2 whitespace-pre-wrap break-words max-h-64 overflow-y-auto leading-relaxed font-mono select-text">
            {content}
          </div>
        </div>
      )}
    </div>
  );
}

export function ToolStatusIcon({ status }: { status?: ToolCall["status"] }) {
  if (status === "running" || !status) {
    return (
      <span
        className="inline-flex items-center justify-center w-4 h-4 rounded-full bg-g-blue-bg text-g-blue shrink-0"
        role="img"
        aria-label="执行中"
      >
        <Loader2 className="w-3 h-3 animate-spin" strokeWidth={2.25} aria-hidden="true" />
      </span>
    );
  }
  if (status === "error") {
    return (
      <span
        className="inline-flex items-center justify-center w-4 h-4 rounded-full bg-g-red-bg text-g-red shrink-0"
        role="img"
        aria-label="失败"
      >
        <X className="w-3 h-3" strokeWidth={2.5} aria-hidden="true" />
      </span>
    );
  }
  return (
    <span
      className="inline-flex items-center justify-center w-4 h-4 rounded-full bg-g-green-bg text-g-green shrink-0"
      role="img"
      aria-label="成功"
    >
      <Check className="w-3 h-3" strokeWidth={2.5} aria-hidden="true" />
    </span>
  );
}

// 结果二次截断兜底：后端流式 500 / 落库 2000 已截，此处再防
// legacy/异常大 payload 撑爆 DOM（阈值与后端 TOOL_RESULT_PERSIST_EXCERPT 对齐）。
const RESULT_RENDER_MAX = 2000;

/** 复制成功的短暂反馈时长（ms）；期间图标换成对勾。 */
const COPIED_FEEDBACK_MS = 1500;

/**
 * P1 文件卡片（2026-09-06）：write_file / read_file / edit_file / apply_patch
 * 类工具调用渲染为文件 chip（图标 + 文件名 + 单行摘要 + 状态 + 复制路径），
 * 替换原 JSON `<pre>` 直出。摘要 = result 首个非空行（成功=「Updated x
 * (+2 lines)」类首行；失败=error 首行，红色）。「打开」按钮不做 —— 前端
 * 没有现成的打开本地文件机制，不为此造新 IPC 面，只留复制。
 */
export function FileToolChip({ call, path }: { call: ToolCall; path: string }) {
  const [copied, setCopied] = useState(false);
  useEffect(() => {
    if (!copied) return;
    const t = window.setTimeout(() => setCopied(false), COPIED_FEEDBACK_MS);
    return () => window.clearTimeout(t);
  }, [copied]);
  const fileName = path.split(/[\\/]/).pop() || path;
  const summary = toolResultFirstLine(call.result);
  const isError = call.status === "error";
  const copy = () => {
    // 无剪贴板环境（jsdom / 非安全上下文）与权限拒绝一律静默。
    // 注意 ?. 必须链到 .then：clipboard 缺失时 writeText 短路为 undefined，
    // 对 undefined 调 .then 会抛 TypeError。
    navigator.clipboard?.writeText(path)?.then(
      () => setCopied(true),
      () => {},
    );
  };
  return (
    // 可达性：整行是展示性 chip，唯一交互是复制按钮（见下），行本身不带点击。
    <div
      className={`my-1 flex items-center gap-2 py-1.5 px-2.5 rounded-gm border transition-colors duration-gm-btn ${
        isError
          ? "bg-g-red-bg/50 border-g-red/25"
          : "bg-g-bg-soft/80 border-g-border/80 hover:border-g-border-strong"
      }`}
      data-file-chip=""
    >
      <FileText
        className={`w-3.5 h-3.5 shrink-0 ${isError ? "text-g-red" : "text-g-fg-3"}`}
        strokeWidth={2}
        aria-hidden="true"
      />
      <span
        className="font-mono text-xs font-medium text-g-fg shrink-0 whitespace-nowrap"
        title={path}
      >
        {fileName}
      </span>
      {summary && (
        <>
          <span className="text-g-fg-4 text-xs shrink-0" aria-hidden="true">
            ·
          </span>
          <span
            className={`text-xs truncate min-w-0 ${isError ? "text-g-red" : "text-g-fg-3"}`}
            title={call.result}
          >
            {summary}
          </span>
        </>
      )}
      <span className="ml-auto shrink-0 flex items-center gap-1.5">
        <button
          type="button"
          aria-label={copied ? "已复制文件路径" : "复制文件路径"}
          title={copied ? "已复制路径" : "复制路径"}
          onClick={copy}
          className="inline-flex items-center justify-center w-6 h-6 rounded-gmSm text-g-fg-3 hover:text-g-fg hover:bg-white border border-transparent hover:border-g-border transition-colors duration-gm-btn"
        >
          {copied ? (
            <Check className="w-3.5 h-3.5 text-g-green" strokeWidth={2.5} aria-hidden="true" />
          ) : (
            <Copy className="w-3.5 h-3.5" strokeWidth={2} aria-hidden="true" />
          )}
        </button>
        <ToolStatusIcon status={call.status} />
      </span>
    </div>
  );
}

/**
 * DSH 风格工具行：单行 `● tool_name · 参数 ✓`，点击展开入参与结果。
 *
 * 状态由语义类别圆点 + 图标形状（执行中/成功/失败）共同承载，不单靠颜色；
 * 展开态使用统一浅底托盘将标题行与入参/结果收拢为一个可读单元。
 *
 * FE-13（§10.1.4）：默认收起；`live`（流式中）且本工具 `running` 时
 * **自动展开**参数，结果一到（status 翻 ok/error）自动收回。用户手动
 * 点过行头后以用户意图为准（pinned），自动开合不再干预。
 */
export function ToolCallRow({ call, live }: { call: ToolCall; live?: boolean }) {
  const [showDetail, setShowDetail] = useState(false);
  // 用户手动开合过 → 自动开合退出，交给用户（本行实例生命周期内有效）。
  const [userToggled, setUserToggled] = useState(false);
  // P1 文件卡片：文件类工具（write_file/read_file/edit_file/apply_patch）且
  // 能从 input 提取到路径 → 文件 chip 替换整行（含 JSON <pre> 展开）；
  // 提取不到路径（apply_patch 空 patches 等）回落标准行，其他工具保持现状。
  // 注意分支在 useState 之后 —— 保持 hooks 顺序无条件。
  const filePath = extractToolFilePath(call.tool, call.input);
  if (filePath) {
    return <FileToolChip call={call} path={filePath} />;
  }
  const hint = formatToolInputHint(call.tool, call.input);
  const cat = toolCategories[call.tool];
  const catDot = cat ? cat.color.replace("text-", "bg-") : "bg-g-fg-4";
  const hasDetail = (call.input && Object.keys(call.input).length > 0) || !!call.result;
  const autoOpen = !!live && call.status === "running";
  const open = userToggled ? showDetail : autoOpen || showDetail;
  const isError = call.status === "error";
  const resultText =
    call.result && call.result.length > RESULT_RENDER_MAX
      ? call.result.slice(0, RESULT_RENDER_MAX) + "\n…（结果已截断）"
      : call.result;
  return (
    <div
      className={`my-1 rounded-gm border transition-colors duration-gm-btn ${
        open
          ? isError
            ? "bg-g-red-bg/40 border-g-red/30"
            : "bg-g-bg-soft/90 border-g-border"
          : isError
            ? "bg-g-red-bg/30 border-g-red/20"
            : "border-transparent"
      }`}
      data-tool-row={call.tool}
    >
      <button
        type="button"
        onClick={() => {
          if (!hasDetail) return;
          setUserToggled(true);
          setShowDetail(!open);
        }}
        aria-expanded={hasDetail ? open : undefined}
        disabled={!hasDetail}
        className={`w-full flex items-center gap-2 text-left py-1.5 px-2 rounded-gm transition-colors duration-gm-btn ${
          hasDetail ? "hover:bg-g-bg-soft" : "cursor-default"
        }`}
      >
        <span className={`w-2 h-2 rounded-full shrink-0 ${catDot}`} aria-hidden="true" />
        <span className="font-mono text-xs font-medium text-g-fg shrink-0 whitespace-nowrap">
          {call.tool}
        </span>
        {hint && (
          <>
            <span className="text-g-fg-4 text-xs shrink-0" aria-hidden="true">
              ·
            </span>
            <span className="text-g-fg-3 text-xs truncate min-w-0">{hint}</span>
          </>
        )}
        <span className="ml-auto shrink-0 flex items-center gap-1.5">
          {hasDetail && (
            <ChevronDown
              className={`w-3.5 h-3.5 text-g-fg-4 transition-transform duration-gm-btn shrink-0 ${
                open ? "rotate-180" : ""
              }`}
              strokeWidth={2}
              aria-hidden="true"
            />
          )}
          <ToolStatusIcon status={call.status} />
        </span>
      </button>
      {open && hasDetail && (
        <div className="px-2.5 pb-2.5 pt-1 space-y-2 border-t border-g-border/70">
          {call.input && Object.keys(call.input).length > 0 && (
            <div>
              <div className="text-[10px] font-semibold text-g-fg-4 uppercase tracking-wider mb-1">
                参数
              </div>
              <pre className="rounded-gmSm border border-g-border/80 bg-white px-2.5 py-2 text-[11px] text-g-fg-2 whitespace-pre-wrap break-all font-mono leading-relaxed max-h-56 overflow-y-auto select-text">
                {JSON.stringify(call.input, null, 2)}
              </pre>
            </div>
          )}
          {resultText && (
            <div>
              <div
                className={`text-[10px] font-semibold uppercase tracking-wider mb-1 ${
                  isError ? "text-g-red" : "text-g-fg-4"
                }`}
              >
                {isError ? "错误输出" : "返回结果"}
              </div>
              <pre
                className={`rounded-gmSm border px-2.5 py-2 text-[11px] whitespace-pre-wrap break-all font-mono leading-relaxed max-h-56 overflow-y-auto select-text ${
                  isError
                    ? "border-g-red/30 bg-white text-g-red"
                    : "border-g-border/80 bg-white text-g-fg-2"
                }`}
              >
                {resultText}
              </pre>
            </div>
          )}
        </div>
      )}
    </div>
  );
}

/**
 * 轮次分隔线（round_boundary 段）：多轮 tool-loop 的轮与轮之间。
 * live（draft 的 beginStreamRound）与持久化（metadata.segments 的
 * build_display_segments）产同 kind 段 —— 此处同一分支渲染，done reload
 * 不再丢轮次分隔。样式弱化（轮次是节奏信息，非边界警告）：居中细线 +
 * 小字「第 N 轮」，round 0 起号故显示 N+1。
 */
export function RoundBoundaryRow({ round }: { round?: number }) {
  const label = typeof round === "number" ? `第 ${round + 1} 轮` : "新一轮";
  return (
    <div className="my-3 flex items-center gap-2" role="separator" aria-label={label}>
      <span className="h-px flex-1 bg-g-border" aria-hidden="true" />
      <span className="rounded-full bg-g-bg-soft border border-g-border px-2 py-0.5 text-[10px] font-medium text-g-fg-3 shrink-0 whitespace-nowrap select-none num">
        {label}
      </span>
      <span className="h-px flex-1 bg-g-border" aria-hidden="true" />
    </div>
  );
}

/**
 * 上下文边界分界线（后端压缩/裁剪落地后发出的标记）。
 *
 * 存在理由：conversation_turns（模型真实上下文）会被压缩重写，而
 * chat_messages（本面板数据源）只追加。没有这条线，用户会看到模型
 * 早已忘记的历史并以为它还记得。DSH 用 compaction node 画同样的线。
 */
export function ContextMarkerRow({ kind, content }: { kind: ContextMarkerKind; content: string }) {
  const isCompaction = kind === "compaction";
  const label = isCompaction ? "上下文已压缩" : "旧工具输出已移除";
  return (
    // role="note" 而非 separator：separator 语义是"无内容分隔符"，屏幕
    // 阅读器会跳过下方解释文字（恰是最需要传达的信息）。容器不设
    // aria-label，否则会覆盖内部文本；视觉分隔线整体 aria-hidden。
    <div className="my-4 hw-msg-in" role="note">
      <div className="flex items-center gap-3">
        <span
          className="h-px flex-1 bg-gradient-to-r from-transparent to-g-yellow/40"
          aria-hidden="true"
        />
        <span className="inline-flex items-center gap-1.5 rounded-full border border-g-yellow/35 bg-g-yellow-bg px-3 py-1 shrink-0 whitespace-nowrap">
          <Scissors className="w-3 h-3 text-g-yellow shrink-0" strokeWidth={2} aria-hidden="true" />
          <span className="text-[11px] font-semibold text-g-yellow">{label}</span>
        </span>
        <span
          className="h-px flex-1 bg-gradient-to-l from-transparent to-g-yellow/40"
          aria-hidden="true"
        />
      </div>
      <p className="mt-1.5 text-center text-xs leading-relaxed text-g-fg-3">{content}</p>
    </div>
  );
}
