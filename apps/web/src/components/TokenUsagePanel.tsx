import { useState, useEffect, useMemo, useCallback } from "react";
import {
  ArrowDown,
  ArrowUp,
  ArrowUpDown,
  ArrowUpRight,
  ChevronRight,
  Coins,
  Cpu,
  Database,
  Layers,
  RefreshCw,
  Users,
} from "lucide-react";
import EmptyState from "./EmptyState";
import ErrorState from "./ErrorState";
import { CountingNumber } from "./animate-ui/primitives/texts/counting-number";
import {
  getProjectTokenUsage,
  getProjectTokenDaily,
  getOrgTree,
  tokenRequestTypeLabel,
} from "../api";
import type { TokenUsageEntry, TokenDailyEntry } from "../api";
import { useAppStore } from "../store";
import { getPositionLabel, getRoleStyle } from "../utils/role-styles";
import {
  aggregateAndSortAgents,
  aggregateTokenTotals,
  cacheHitPercent,
  computeAgentShareSegments,
  computeDailySummary,
  computeTokenComposition,
  formatDurationCompact,
  formatExactCount,
  formatHitPercent,
  formatTokenCount,
  splitTokenNum,
  type AgentSortKey,
  type AgentUsageGroup,
  type SortDirection,
  type TokenSegmentKey,
} from "./tokenUsageStats";

// ── Types & Org Metadata Extraction ─────────────────────────

interface AgentMeta {
  name: string;
  role: string;
  position: string;
  modelId: string;
}

interface OrgNodeLike {
  id: string;
  name: string;
  role?: string;
  position?: string;
  modelId?: string | null;
  model_id?: string | null;
  children?: OrgNodeLike[] | null;
}

interface OrgTreeResponse {
  tree?: OrgNodeLike[];
}

function flattenAgentMeta(tree: unknown): Map<string, AgentMeta> {
  const meta = new Map<string, AgentMeta>();
  const roots = Array.isArray(tree)
    ? (tree as OrgNodeLike[])
    : ((tree as OrgTreeResponse)?.tree ?? []);
  const visit = (n: OrgNodeLike) => {
    meta.set(n.id, {
      name: n.name,
      role: n.role || "",
      position: n.position || "",
      modelId: n.modelId || n.model_id || "",
    });
    if (Array.isArray(n.children)) n.children.forEach(visit);
  };
  roots.forEach(visit);
  return meta;
}

function usePrefersReducedMotion(): boolean {
  const [reduced, setReduced] = useState(() => {
    if (typeof window === "undefined" || typeof window.matchMedia !== "function") {
      return false;
    }
    return window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  });

  useEffect(() => {
    if (typeof window === "undefined" || typeof window.matchMedia !== "function") {
      return;
    }
    const mq = window.matchMedia("(prefers-reduced-motion: reduce)");
    const onChange = (e: MediaQueryListEvent) => setReduced(e.matches);
    mq.addEventListener?.("change", onChange);
    return () => mq.removeEventListener?.("change", onChange);
  }, []);

  return reduced;
}

// ── Visual Palette Maps (token-driven, WCAG AA safe) ────────

const COMPOSITION_STYLES: Record<
  TokenSegmentKey,
  { bar: string; swatch: string; badgeBg: string; text: string; marker: string }
> = {
  cache_read: {
    bar: "bg-g-green",
    swatch: "bg-g-green",
    badgeBg: "bg-g-green-bg",
    text: "text-g-green",
    marker: "●",
  },
  input: {
    bar: "bg-g-blue",
    swatch: "bg-g-blue",
    badgeBg: "bg-g-blue-bg",
    text: "text-g-blue",
    marker: "■",
  },
  cache_write: {
    bar: "bg-g-yellow",
    swatch: "bg-g-yellow",
    badgeBg: "bg-g-yellow-bg",
    text: "text-g-yellow",
    marker: "▲",
  },
  output: {
    bar: "bg-g-purple",
    swatch: "bg-g-purple",
    badgeBg: "bg-g-purple-bg",
    text: "text-g-purple",
    marker: "◆",
  },
};

const AGENT_SHARE_PALETTE = [
  { bar: "bg-g-purple", swatch: "bg-g-purple", marker: "●" },
  { bar: "bg-g-blue", swatch: "bg-g-blue", marker: "■" },
  { bar: "bg-g-green", swatch: "bg-g-green", marker: "◆" },
  { bar: "bg-g-yellow", swatch: "bg-g-yellow", marker: "▲" },
  { bar: "bg-g-red", swatch: "bg-g-red", marker: "✦" },
  { bar: "bg-g-fg-3", swatch: "bg-g-fg-3", marker: "○" },
] as const;

const SORT_OPTIONS: Array<{ key: AgentSortKey; label: string }> = [
  { key: "total", label: "总 Token" },
  { key: "hit_pct", label: "命中率" },
  { key: "output", label: "输出" },
  { key: "input", label: "未命中输入" },
  { key: "cache_read", label: "缓存读" },
  { key: "calls", label: "调用次数" },
];

// ── Loading Skeleton ────────────────────────────────────────

function TokenLoadingSkeleton() {
  return (
    <div
      role="status"
      aria-busy="true"
      aria-label="正在加载 Token 用量数据"
      className="space-y-4"
    >
      <div className="grid grid-cols-[repeat(auto-fit,minmax(175px,1fr))] gap-3">
        {[0, 1, 2, 3].map((i) => (
          <div
            key={i}
            className="rounded-gmLg border border-g-border bg-g-bg p-3 shadow-gm-sm space-y-2"
          >
            <div className="h-3 w-16 rounded-gmSm bg-g-bg-muted animate-pulse-soft motion-reduce:animate-none" />
            <div className="h-6 w-24 rounded-gmSm bg-g-bg-muted animate-pulse-soft motion-reduce:animate-none" />
            <div className="h-3 w-32 rounded-gmSm bg-g-bg-soft animate-pulse-soft motion-reduce:animate-none" />
          </div>
        ))}
      </div>
      <div className="grid grid-cols-[repeat(auto-fit,minmax(280px,1fr))] gap-3">
        {[0, 1].map((i) => (
          <div
            key={i}
            className="rounded-gmLg border border-g-border bg-g-bg p-4 shadow-gm-sm space-y-3"
          >
            <div className="h-3.5 w-28 rounded-gmSm bg-g-bg-muted animate-pulse-soft motion-reduce:animate-none" />
            <div className="h-3 w-full rounded-full bg-g-bg-muted animate-pulse-soft motion-reduce:animate-none" />
            <div className="grid grid-cols-2 gap-2">
              <div className="h-8 rounded-gm bg-g-bg-soft animate-pulse-soft motion-reduce:animate-none" />
              <div className="h-8 rounded-gm bg-g-bg-soft animate-pulse-soft motion-reduce:animate-none" />
            </div>
          </div>
        ))}
      </div>
      <div className="rounded-gmLg border border-g-border bg-g-bg p-4 shadow-gm-sm space-y-2">
        <div className="h-3.5 w-24 rounded-gmSm bg-g-bg-muted animate-pulse-soft motion-reduce:animate-none" />
        {[0, 1, 2].map((i) => (
          <div
            key={i}
            className="h-14 rounded-gm bg-g-bg-soft animate-pulse-soft motion-reduce:animate-none"
          />
        ))}
      </div>
      <span className="sr-only">正在加载 Token 用量数据</span>
    </div>
  );
}

// ── KPI Summary Card ────────────────────────────────────────

function KpiCard({
  icon,
  iconBg,
  label,
  num,
  fallbackValue,
  accent,
  exactTitle,
  badge,
  footer,
  progressPct,
  progressLabel,
}: {
  icon: React.ReactNode;
  iconBg: string;
  label: string;
  num?: { value: number; decimals: number; suffix: string } | null;
  fallbackValue?: string;
  accent: string;
  exactTitle?: string;
  badge?: React.ReactNode;
  footer?: React.ReactNode;
  progressPct?: number | null;
  progressLabel?: string;
}) {
  const reducedMotion = usePrefersReducedMotion();

  return (
    <div
      className="rounded-gmLg border border-g-border bg-g-bg p-3 shadow-gm-sm flex flex-col justify-between gap-2 min-w-0"
      title={exactTitle}
    >
      <div className="flex items-center justify-between gap-2 min-w-0">
        <div className="flex items-center gap-2 min-w-0">
          <span
            className={`w-6 h-6 rounded-gmSm flex items-center justify-center shrink-0 ${iconBg}`}
            aria-hidden="true"
          >
            {icon}
          </span>
          <span className="text-[11px] font-medium text-g-fg-3 truncate">{label}</span>
        </div>
        {badge ? <div className="shrink-0">{badge}</div> : null}
      </div>

      <div className={`text-xl font-semibold leading-tight font-mono tabular-nums ${accent}`}>
        {num ? (
          <>
            <CountingNumber
              number={num.value}
              decimalPlaces={num.decimals}
              initiallyStable={reducedMotion}
            />
            {num.suffix}
          </>
        ) : (
          (fallbackValue ?? "—")
        )}
      </div>

      {progressPct != null && (
        <div className="space-y-1">
          <div
            className="h-1.5 w-full rounded-full bg-g-bg-muted overflow-hidden"
            role="progressbar"
            aria-valuenow={progressPct}
            aria-valuemin={0}
            aria-valuemax={100}
            aria-label={progressLabel || label}
          >
            <div
              className="h-full rounded-full bg-g-blue"
              style={{ width: `${Math.max(0, Math.min(100, progressPct))}%` }}
            />
          </div>
        </div>
      )}

      {footer ? (
        <div className="text-[11px] text-g-fg-4 leading-snug">{footer}</div>
      ) : null}
    </div>
  );
}

// ── Proportional Stacked Breakdown: Token Composition ───────

function TokenCompositionCard({
  input,
  cacheRead,
  cacheWrite,
  output,
  billedTotal,
}: {
  input: number;
  cacheRead: number;
  cacheWrite: number;
  output: number;
  billedTotal: number;
}) {
  const [activeKey, setActiveKey] = useState<TokenSegmentKey | null>(null);

  const billedComposition = useMemo(
    () =>
      computeTokenComposition({
        input,
        cacheRead: 0,
        cacheWrite,
        output,
      }),
    [input, cacheWrite, output],
  );

  const fullComposition = useMemo(
    () =>
      computeTokenComposition({
        input,
        cacheRead,
        cacheWrite,
        output,
      }),
    [input, cacheRead, cacheWrite, output],
  );

  // Only billed segments (excluding cache_read) for the billed breakdown bar so
  // high cache-read volume doesn't crush uncached input vs output into 1px slivers.
  const billedSegments = useMemo(
    () => billedComposition.segments.filter((s) => s.key !== "cache_read" && s.tokens > 0),
    [billedComposition.segments],
  );

  const activeFullSegment = fullComposition.segments.find((s) => s.key === activeKey) ?? null;

  return (
    <section
      aria-label="Token 构成占比"
      className="rounded-gmLg border border-g-border bg-g-bg p-4 shadow-gm-sm flex flex-col gap-3 min-w-0"
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-2 min-w-0">
          <Layers className="w-4 h-4 text-g-blue shrink-0" aria-hidden="true" />
          <h3 className="text-xs font-semibold text-g-fg whitespace-nowrap">
            记账构成与缓存占比
          </h3>
        </div>
        <span className="text-[11px] font-mono tabular-nums text-g-fg-3">
          {activeFullSegment
            ? `${activeFullSegment.label}: ${formatTokenCount(activeFullSegment.tokens)} (${activeFullSegment.percent}%)`
            : `记账 ${formatTokenCount(billedTotal)} · 全量 ${formatTokenCount(fullComposition.grandTotal)}`}
        </span>
      </div>

      {/* Bar 1: Billed Token Composition (Input vs Output vs Cache Write) */}
      {billedSegments.length > 0 && (
        <div className="space-y-1">
          <div className="flex items-center justify-between text-[11px] text-g-fg-3">
            <span>记账分布（未命中输入 / 输出{cacheWrite > 0 ? " / 缓存写" : ""}）</span>
            <span className="font-mono tabular-nums text-g-fg-2">
              {formatTokenCount(billedComposition.grandTotal)}
            </span>
          </div>
          <div
            className="flex h-3 w-full rounded-full bg-g-bg-muted overflow-hidden gap-[1px]"
            role="group"
            aria-label="记账 Token 构成堆叠条"
          >
            {billedSegments.map((seg) => {
              const st = COMPOSITION_STYLES[seg.key];
              const isDimmed = activeKey != null && activeKey !== seg.key;
              return (
                <button
                  key={seg.key}
                  type="button"
                  onMouseEnter={() => setActiveKey(seg.key)}
                  onMouseLeave={() => setActiveKey(null)}
                  onFocus={() => setActiveKey(seg.key)}
                  onBlur={() => setActiveKey(null)}
                  aria-label={`${seg.label}：${formatExactCount(seg.tokens)} tokens，占记账 ${seg.percent}%`}
                  title={`${seg.label}：${formatExactCount(seg.tokens)} tokens (${seg.percent}%)`}
                  style={{ flexGrow: seg.tokens, flexBasis: "4px" }}
                  className={`h-full min-w-[4px] ${st.bar} transition-opacity duration-gm-btn focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-g-blue ${
                    isDimmed ? "opacity-35" : "opacity-100"
                  }`}
                />
              );
            })}
          </div>
        </div>
      )}

      {/* Bar 2: Prompt Cache Traffic (Cache Read vs Uncached Input) */}
      {cacheRead > 0 && (
        <div className="space-y-1">
          <div className="flex items-center justify-between text-[11px] text-g-fg-3">
            <span>全量处理（含前缀缓存读）</span>
            <span className="font-mono tabular-nums text-g-green">
              缓存读 {formatTokenCount(cacheRead)}
            </span>
          </div>
          <div
            className="flex h-2 w-full rounded-full bg-g-bg-muted overflow-hidden gap-[1px]"
            role="group"
            aria-label="全量 Token（含缓存读）堆叠条"
          >
            {fullComposition.segments
              .filter((s) => s.tokens > 0)
              .map((seg) => {
                const st = COMPOSITION_STYLES[seg.key];
                const isDimmed = activeKey != null && activeKey !== seg.key;
                return (
                  <button
                    key={`full-${seg.key}`}
                    type="button"
                    onMouseEnter={() => setActiveKey(seg.key)}
                    onMouseLeave={() => setActiveKey(null)}
                    onFocus={() => setActiveKey(seg.key)}
                    onBlur={() => setActiveKey(null)}
                    aria-label={`全量 ${seg.label}：${formatExactCount(seg.tokens)} tokens，占全量 ${seg.percent}%`}
                    title={`${seg.label}：${formatExactCount(seg.tokens)} tokens（占全量 ${seg.percent}%）`}
                    style={{ flexGrow: seg.tokens, flexBasis: "4px" }}
                    className={`h-full min-w-[4px] ${st.bar} transition-opacity duration-gm-btn focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-g-blue ${
                      isDimmed ? "opacity-35" : "opacity-100"
                    }`}
                  />
                );
              })}
          </div>
        </div>
      )}

      {/* Accessible Legend & Numeric Fallback Grid (never color-only) */}
      <div className="grid grid-cols-2 gap-2">
        {fullComposition.segments.map((seg) => {
          const st = COMPOSITION_STYLES[seg.key];
          const isActive = activeKey === seg.key;
          const billedMatch = billedComposition.segments.find((b) => b.key === seg.key);
          const pctLabel =
            seg.key === "cache_read"
              ? `占全量 ${seg.percent}%`
              : `占记账 ${billedMatch?.percent ?? 0}%`;

          return (
            <button
              key={seg.key}
              type="button"
              onMouseEnter={() => setActiveKey(seg.key)}
              onMouseLeave={() => setActiveKey(null)}
              onFocus={() => setActiveKey(seg.key)}
              onBlur={() => setActiveKey(null)}
              className={`flex items-center justify-between gap-2 rounded-gm border px-2 py-2 text-left transition-colors duration-gm-btn focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-g-blue/50 ${
                isActive
                  ? "border-g-blue/40 bg-g-bg-soft"
                  : "border-g-border bg-g-bg-soft/40 hover:bg-g-bg-soft"
              }`}
            >
              <div className="flex items-center gap-2 min-w-0">
                <span
                  className={`inline-flex items-center justify-center w-4 h-4 rounded-gmSm text-[9px] shrink-0 ${st.badgeBg} ${st.text}`}
                  aria-hidden="true"
                >
                  {st.marker}
                </span>
                <div className="min-w-0">
                  <div className="text-[11px] font-medium text-g-fg truncate">
                    {seg.label}
                  </div>
                  <div className="text-[10px] font-mono tabular-nums text-g-fg-4 whitespace-nowrap">
                    {pctLabel}
                  </div>
                </div>
              </div>
              <span
                className={`text-xs font-mono tabular-nums font-semibold shrink-0 ${st.text}`}
                title={`${formatExactCount(seg.tokens)} tokens`}
              >
                {formatTokenCount(seg.tokens)}
              </span>
            </button>
          );
        })}
      </div>
    </section>
  );
}

// ── Proportional Stacked Breakdown: Per-Agent Share ─────────

function AgentShareCard({
  groups,
  agentMeta,
}: {
  groups: AgentUsageGroup[];
  agentMeta: Map<string, AgentMeta>;
}) {
  const [activeAgentKey, setActiveAgentKey] = useState<string | null>(null);

  const segments = useMemo(
    () =>
      computeAgentShareSegments(
        groups,
        (agentId) => {
          const m = agentMeta.get(agentId);
          return {
            label: m?.name || agentId.slice(0, 8),
            role: m ? getPositionLabel(m.position, m.role) : undefined,
          };
        },
        5,
      ),
    [groups, agentMeta],
  );

  if (segments.length === 0) return null;

  const activeSeg = segments.find((s) => s.key === activeAgentKey) ?? segments[0];

  return (
    <section
      aria-label="成员 Token 消耗占比"
      className="rounded-gmLg border border-g-border bg-g-bg p-4 shadow-gm-sm flex flex-col gap-3 min-w-0"
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-2 min-w-0">
          <Users className="w-4 h-4 text-g-purple shrink-0" aria-hidden="true" />
          <h3 className="text-xs font-semibold text-g-fg whitespace-nowrap">
            成员消耗分布
          </h3>
        </div>
        {activeSeg && (
          <span className="text-[11px] font-mono tabular-nums text-g-fg-3 truncate max-w-[220px]">
            {activeSeg.label} · {formatTokenCount(activeSeg.tokens)} ({activeSeg.percent}%)
          </span>
        )}
      </div>

      {/* 100% Stacked Bar */}
      <div
        className="flex h-3 w-full rounded-full bg-g-bg-muted overflow-hidden gap-[1px]"
        role="group"
        aria-label="成员消耗占比堆叠条"
      >
        {segments.map((seg, idx) => {
          const pal = AGENT_SHARE_PALETTE[idx % AGENT_SHARE_PALETTE.length];
          const isDimmed = activeAgentKey != null && activeAgentKey !== seg.key;
          return (
            <button
              key={seg.key}
              type="button"
              onMouseEnter={() => setActiveAgentKey(seg.key)}
              onMouseLeave={() => setActiveAgentKey(null)}
              onFocus={() => setActiveAgentKey(seg.key)}
              onBlur={() => setActiveAgentKey(null)}
              aria-label={`${seg.label}：${formatExactCount(seg.tokens)} tokens，占比 ${seg.percent}%`}
              title={`${seg.label}：${formatExactCount(seg.tokens)} tokens (${seg.percent}%)`}
              style={{ flexGrow: seg.tokens, flexBasis: "4px" }}
              className={`h-full min-w-[4px] ${pal.bar} transition-opacity duration-gm-btn focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-g-blue ${
                isDimmed ? "opacity-35" : "opacity-100"
              }`}
            />
          );
        })}
      </div>

      {/* Ranked Legend List (text + numeric fallback) */}
      <div className="space-y-1">
        {segments.map((seg, idx) => {
          const pal = AGENT_SHARE_PALETTE[idx % AGENT_SHARE_PALETTE.length];
          const isActive = activeAgentKey === seg.key;
          return (
            <button
              key={seg.key}
              type="button"
              onMouseEnter={() => setActiveAgentKey(seg.key)}
              onMouseLeave={() => setActiveAgentKey(null)}
              onFocus={() => setActiveAgentKey(seg.key)}
              onBlur={() => setActiveAgentKey(null)}
              className={`w-full flex items-center justify-between gap-2 rounded-gmSm px-2 py-1 text-left transition-colors duration-gm-btn focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-g-blue/50 ${
                isActive ? "bg-g-bg-soft" : "hover:bg-g-bg-soft/60"
              }`}
            >
              <div className="flex items-center gap-2 min-w-0">
                <span
                  className={`w-2 h-2 rounded-full shrink-0 ${pal.swatch}`}
                  aria-hidden="true"
                />
                <span className="text-[10px] font-mono tabular-nums text-g-fg-4 w-4 shrink-0">
                  {seg.isOther ? "—" : `#${idx + 1}`}
                </span>
                <span className="text-xs font-medium text-g-fg truncate">
                  {seg.label}
                </span>
                {seg.role && (
                  <span
                    className="text-[10px] text-g-fg-4 truncate max-w-[96px]"
                    title={seg.role}
                  >
                    {seg.role}
                  </span>
                )}
              </div>
              <div className="flex items-center gap-2 shrink-0 font-mono tabular-nums">
                <span
                  className="text-xs font-medium text-g-fg"
                  title={`${formatExactCount(seg.tokens)} tokens`}
                >
                  {formatTokenCount(seg.tokens)}
                </span>
                <span className="text-[11px] text-g-fg-3 w-10 text-right">
                  {seg.percent}%
                </span>
              </div>
            </button>
          );
        })}
      </div>
    </section>
  );
}

// ── Daily Stacked Bar Chart (Accessible Hover + Keyboard Focus) ─

function DailyBarChart({ entries }: { entries: TokenDailyEntry[] }) {
  const [selectedDay, setSelectedDay] = useState<string | null>(null);
  const summary = useMemo(() => computeDailySummary(entries), [entries]);

  if (!entries.length) {
    return (
      <div className="py-6 text-center text-xs text-g-fg-4">
        近 30 天暂无按日汇总记录
      </div>
    );
  }

  const max = Math.max(summary.maxTokens, 1);
  const inspected =
    entries.find((e) => e.day === selectedDay) ??
    summary.peakEntry ??
    entries[entries.length - 1];

  const inspectedHit = inspected
    ? cacheHitPercent(
        inspected.input_tokens,
        inspected.cache_read_tokens,
        inspected.cache_creation_tokens,
      )
    : null;

  // Thin X-axis tick labels when many days exist so labels never overlap
  const labelStride = entries.length > 16 ? 5 : entries.length > 8 ? 2 : 1;

  return (
    <div className="space-y-3">
      {/* Header + Selected Day Inspection Strip */}
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex flex-wrap items-center gap-2">
          <h3 className="text-xs font-semibold text-g-fg">每日 Token 趋势（近 30 天）</h3>
          <span className="inline-flex items-center rounded-gmSm bg-g-bg-soft border border-g-border px-1.5 py-0.5 text-[10px] font-mono tabular-nums text-g-fg-3 whitespace-nowrap">
            活跃 {summary.activeDays} 天
          </span>
          {summary.avgDailyTokens > 0 && (
            <span className="inline-flex items-center rounded-gmSm bg-g-bg-soft border border-g-border px-1.5 py-0.5 text-[10px] font-mono tabular-nums text-g-fg-3 whitespace-nowrap">
              日均 {formatTokenCount(summary.avgDailyTokens)}
            </span>
          )}
        </div>

        {/* Legend (never color-only) */}
        <div className="flex items-center gap-3 text-[10px] text-g-fg-3">
          <span className="inline-flex items-center gap-1 whitespace-nowrap">
            <span className="w-2 h-2 rounded-sm bg-g-blue" aria-hidden="true" />
            未命中输入
          </span>
          <span className="inline-flex items-center gap-1 whitespace-nowrap">
            <span className="w-2 h-2 rounded-sm bg-g-purple" aria-hidden="true" />
            输出
          </span>
        </div>
      </div>

      {/* Focused / Hovered Day Readout */}
      {inspected && (
        <div
          aria-live="polite"
          className="flex flex-wrap items-center justify-between gap-2 rounded-gm bg-g-bg-soft/80 border border-g-border px-3 py-2 text-[11px]"
        >
          <div className="flex items-center gap-2 font-mono tabular-nums">
            <span className="font-semibold text-g-fg">{inspected.day}</span>
            <span className="text-g-purple font-semibold">
              记账 {formatTokenCount(inspected.total_tokens)}
            </span>
          </div>
          <div className="flex flex-wrap items-center gap-2 font-mono tabular-nums text-g-fg-3">
            <span>输入 {formatTokenCount(inspected.input_tokens)}</span>
            <span>输出 {formatTokenCount(inspected.output_tokens)}</span>
            <span>缓存读 {formatTokenCount(inspected.cache_read_tokens)}</span>
            <span>命中 {formatHitPercent(inspectedHit)}</span>
            <span>{inspected.llm_calls} 次</span>
          </div>
        </div>
      )}

      {/* Stacked Bars with Y-axis Reference Ticks */}
      <div className="flex gap-2 items-stretch">
        <div
          className="flex flex-col justify-between pb-5 text-[10px] font-mono tabular-nums text-g-fg-4 shrink-0 text-right w-11"
          aria-hidden="true"
        >
          <span>{formatTokenCount(max)}</span>
          <span>{formatTokenCount(Math.round(max / 2))}</span>
          <span>0</span>
        </div>

        <div className="relative flex-1 min-w-0">
          {/* Subtle horizontal guide lines */}
          <div
            className="pointer-events-none absolute inset-x-0 top-0 bottom-5 flex flex-col justify-between"
            aria-hidden="true"
          >
            <div className="border-t border-dashed border-g-border/70" />
            <div className="border-t border-dashed border-g-border/70" />
            <div className="border-t border-g-border" />
          </div>

          <div
            className="relative flex items-end gap-1 h-28"
            role="group"
            aria-label="每日 Token 柱状图"
          >
            {entries.map((e, idx) => {
              const totalH = Math.max(4, Math.round((e.total_tokens / max) * 88));
              const denom = Math.max(e.input_tokens + e.output_tokens + (e.cache_creation_tokens || 0), 1);
              const outPct = Math.round((e.output_tokens / denom) * 100);
              const inPct = Math.max(0, 100 - outPct);
              const isSelected = inspected?.day === e.day;
              const showTick =
                idx === 0 || idx === entries.length - 1 || idx % labelStride === 0;

              return (
                <button
                  key={e.day}
                  type="button"
                  onMouseEnter={() => setSelectedDay(e.day)}
                  onFocus={() => setSelectedDay(e.day)}
                  onClick={() => setSelectedDay(e.day)}
                  aria-pressed={isSelected}
                  aria-label={`${e.day}：记账 ${formatExactCount(e.total_tokens)} tokens，输入 ${formatExactCount(e.input_tokens)}，输出 ${formatExactCount(e.output_tokens)}，调用 ${e.llm_calls} 次`}
                  className="flex-1 min-w-[6px] h-full flex flex-col items-center justify-end gap-1 group focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-g-blue/60 rounded-gmSm"
                >
                  {entries.length <= 6 && (
                    <span className="text-[10px] font-mono tabular-nums text-g-fg-3 leading-none">
                      {formatTokenCount(e.total_tokens)}
                    </span>
                  )}
                  <div
                    className={`w-full max-w-[36px] rounded-t-[4px] overflow-hidden flex flex-col justify-end transition-opacity duration-gm-btn ${
                      isSelected ? "ring-1 ring-g-blue ring-offset-1 opacity-100" : "opacity-85 group-hover:opacity-100"
                    }`}
                    style={{ height: `${totalH}px` }}
                  >
                    {outPct > 0 && (
                      <div
                        className="w-full bg-g-purple"
                        style={{ height: `${outPct}%`, minHeight: e.output_tokens > 0 ? "2px" : "0px" }}
                      />
                    )}
                    {inPct > 0 && (
                      <div
                        className="w-full bg-g-blue"
                        style={{ height: `${inPct}%`, minHeight: e.input_tokens > 0 ? "2px" : "0px" }}
                      />
                    )}
                  </div>
                  <span
                    className={`text-[10px] font-mono tabular-nums leading-none h-4 flex items-center whitespace-nowrap ${
                      isSelected ? "text-g-fg font-semibold" : "text-g-fg-4"
                    }`}
                  >
                    {showTick ? e.day.slice(5) : ""}
                  </span>
                </button>
              );
            })}
          </div>
        </div>
      </div>
    </div>
  );
}

// ── Per-Agent Breakdown Row (Zero Horizontal Clipping at Narrow Widths) ──

function AgentBreakdownItem({
  group,
  rank,
  meta,
  activeModelName,
  isOpen,
  onToggle,
}: {
  group: AgentUsageGroup;
  rank: number;
  meta: AgentMeta | undefined;
  activeModelName: string | undefined;
  isOpen: boolean;
  onToggle: () => void;
}) {
  const a = group.summary;
  const name = meta?.name || a.agent_id.slice(0, 8);
  const roleLabel = meta ? getPositionLabel(meta.position, meta.role) : "";
  const roleStyle = getRoleStyle(meta?.role || "");
  const modelDisplay = activeModelName || meta?.modelId || "";
  const detailId = `token-detail-${a.agent_id}`;

  const hitBadgeClass =
    group.hitPct == null
      ? "bg-g-bg-muted text-g-fg-3"
      : group.hitPct >= 80
        ? "bg-g-green-bg text-g-green"
        : group.hitPct >= 40
          ? "bg-g-blue-bg text-g-blue"
          : "bg-g-yellow-bg text-g-yellow";

  const billedSum = Math.max(a.input_tokens + a.output_tokens + a.cache_creation_tokens, 1);
  const inBarPct = Math.round((a.input_tokens / billedSum) * 100);
  const outBarPct = Math.max(0, 100 - inBarPct);

  return (
    <div
      className={`border-b border-g-border/70 last:border-b-0 transition-colors duration-gm-btn ${
        isOpen ? "bg-g-bg-soft/60" : "hover:bg-g-bg-soft/40"
      }`}
    >
      <div className="px-3 py-3 space-y-2">
        {/* Top Row: Rank + Expand + Name + Resilient Role/Model Pills + Total Tokens */}
        <div className="flex items-start justify-between gap-2 min-w-0">
          <div className="flex items-start gap-2 min-w-0 flex-1">
            <button
              type="button"
              onClick={onToggle}
              aria-label={isOpen ? `收起 ${name} 的来源明细` : `展开 ${name} 的来源明细`}
              aria-expanded={isOpen}
              aria-controls={isOpen ? detailId : undefined}
              className="mt-0.5 shrink-0 w-5 h-5 rounded-gmSm flex items-center justify-center text-g-fg-3 hover:text-g-blue hover:bg-g-blue-bg/60 transition-colors duration-gm-btn focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-g-blue/50"
            >
              <ChevronRight
                className={`w-3.5 h-3.5 transition-transform duration-gm-btn ${
                  isOpen ? "rotate-90" : ""
                }`}
                aria-hidden="true"
              />
            </button>

            <div className="min-w-0 flex-1 space-y-1">
              <div className="flex flex-wrap items-center gap-1 min-w-0">
                <span className="text-[10px] font-mono tabular-nums text-g-fg-4 shrink-0">
                  #{rank}
                </span>
                <span
                  className="text-xs font-semibold text-g-fg truncate max-w-[160px]"
                  title={`${name} (${a.agent_id})`}
                >
                  {name}
                </span>
                {roleLabel && (
                  <span
                    className={`inline-flex items-center max-w-[150px] whitespace-nowrap truncate rounded-gmSm px-2 py-0.5 text-[10px] font-medium ${roleStyle.bg} ${roleStyle.text}`}
                    title={roleLabel}
                  >
                    {roleLabel}
                  </span>
                )}
                {modelDisplay && (
                  <span
                    className="inline-flex items-center gap-1 max-w-[140px] rounded-gmSm bg-g-bg-muted px-2 py-0.5 text-[10px] font-mono text-g-fg-3"
                    title={`模型: ${modelDisplay}`}
                  >
                    <Cpu className="w-3 h-3 shrink-0" aria-hidden="true" />
                    <span className="truncate">{modelDisplay}</span>
                  </span>
                )}
              </div>

              {/* Proportional Magnitude Bar (share of project total + input/output split) */}
              <div className="flex items-center gap-2">
                <div
                  className="flex-1 h-1.5 rounded-full bg-g-bg-muted overflow-hidden"
                  aria-hidden="true"
                >
                  <div
                    className="h-full flex overflow-hidden rounded-full"
                    style={{ width: `${Math.max(group.sharePct, a.total_tokens > 0 ? 3 : 0)}%` }}
                  >
                    <div className="h-full bg-g-blue" style={{ width: `${inBarPct}%` }} />
                    <div className="h-full bg-g-purple" style={{ width: `${outBarPct}%` }} />
                  </div>
                </div>
                <span className="text-[10px] font-mono tabular-nums text-g-fg-4 shrink-0">
                  占 {group.sharePct}%
                </span>
              </div>
            </div>
          </div>

          {/* Right Total Tokens + Hit Rate Pill */}
          <div className="flex flex-col items-end gap-1 shrink-0">
            <span
              className="text-sm font-mono tabular-nums font-semibold text-g-purple leading-none"
              title={`记账总 Token: ${formatExactCount(a.total_tokens)}`}
            >
              {formatTokenCount(a.total_tokens)}
            </span>
            <span
              className={`inline-flex items-center whitespace-nowrap rounded-gmSm px-1.5 py-0.5 text-[10px] font-mono tabular-nums font-medium ${hitBadgeClass}`}
              title={`缓存命中率 ${formatHitPercent(group.hitPct)}`}
            >
              命中 {formatHitPercent(group.hitPct)}
            </span>
          </div>
        </div>

        {/* Intrinsic Responsive Metric Grid — 2x2 at 440px, 4x1 when wide; zero overflow */}
        <div className="pl-6 grid grid-cols-[repeat(auto-fit,minmax(120px,1fr))] gap-2 text-[11px]">
          <div
            className="flex items-baseline justify-between gap-1 rounded-gmSm bg-g-bg-soft/70 px-2 py-1"
            title={`未命中输入: ${formatExactCount(a.input_tokens)} tokens`}
          >
            <span className="text-g-fg-4 shrink-0">新输入</span>
            <span className="font-mono tabular-nums text-g-blue font-medium">
              {formatTokenCount(a.input_tokens)}
            </span>
          </div>
          <div
            className="flex items-baseline justify-between gap-1 rounded-gmSm bg-g-bg-soft/70 px-2 py-1"
            title={`模型输出: ${formatExactCount(a.output_tokens)} tokens`}
          >
            <span className="text-g-fg-4 shrink-0">输出</span>
            <span className="font-mono tabular-nums text-g-purple font-medium">
              {formatTokenCount(a.output_tokens)}
            </span>
          </div>
          <div
            className="flex items-baseline justify-between gap-1 rounded-gmSm bg-g-bg-soft/70 px-2 py-1"
            title={`缓存命中读: ${formatExactCount(a.cache_read_tokens)} tokens`}
          >
            <span className="text-g-fg-4 shrink-0">缓存读</span>
            <span className="font-mono tabular-nums text-g-green font-medium">
              {formatTokenCount(a.cache_read_tokens)}
            </span>
          </div>
          <div
            className="flex items-baseline justify-between gap-1 rounded-gmSm bg-g-bg-soft/70 px-2 py-1"
            title={`LLM 调用次数: ${formatExactCount(a.llm_calls)}${
              a.duration_ms > 0 ? ` · 累计耗时 ${formatDurationCompact(a.duration_ms)}` : ""
            }`}
          >
            <span className="text-g-fg-4 shrink-0">调用</span>
            <span className="font-mono tabular-nums text-g-fg font-medium">
              {a.llm_calls} 次
            </span>
          </div>
        </div>
      </div>

      {/* Expanded Source Breakdown (主对话 / 子代理 / 对话压缩 / 记忆压缩) */}
      {isOpen && (
        <div
          id={detailId}
          className="hw-sec-in border-t border-g-border/60 bg-g-bg-soft/90 px-3 py-2 pl-8 space-y-2"
        >
          <div className="text-[10px] font-medium text-g-fg-3">
            按请求来源拆分（{group.rows.length} 项）
          </div>
          <div className="space-y-2">
            {group.rows.map((r, idx) => {
              const rowHit = cacheHitPercent(
                r.input_tokens,
                r.cache_read_tokens,
                r.cache_creation_tokens,
              );
              const rowShare =
                a.total_tokens > 0
                  ? Math.round((r.total_tokens / a.total_tokens) * 100)
                  : 0;
              return (
                <div
                  key={`${r.agent_id}-${r.request_type}-${idx}`}
                  className="rounded-gm border border-g-border/80 bg-g-bg px-3 py-2 space-y-1"
                >
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <div className="flex items-center gap-2 min-w-0">
                      <span className="inline-flex items-center whitespace-nowrap rounded-gmSm bg-g-bg-muted px-1.5 py-0.5 text-[10px] font-medium text-g-fg-2">
                        {tokenRequestTypeLabel(r.request_type)}
                      </span>
                      <span className="text-[10px] font-mono tabular-nums text-g-fg-4">
                        占本成员 {rowShare}%
                      </span>
                    </div>
                    <div className="flex items-center gap-2 font-mono tabular-nums text-[11px]">
                      <span className="font-semibold text-g-purple">
                        {formatTokenCount(r.total_tokens)}
                      </span>
                      <span className="text-g-fg-3">命中 {formatHitPercent(rowHit)}</span>
                    </div>
                  </div>
                  <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-[10px] font-mono tabular-nums text-g-fg-3">
                    <span>调用 {r.llm_calls}</span>
                    <span>新输入 {formatTokenCount(r.input_tokens)}</span>
                    <span>输出 {formatTokenCount(r.output_tokens)}</span>
                    <span>缓存读 {formatTokenCount(r.cache_read_tokens)}</span>
                    {r.cache_creation_tokens > 0 && (
                      <span>缓存写 {formatTokenCount(r.cache_creation_tokens)}</span>
                    )}
                    {r.duration_ms > 0 && (
                      <span>耗时 {formatDurationCompact(r.duration_ms)}</span>
                    )}
                  </div>
                </div>
              );
            })}
          </div>
        </div>
      )}
    </div>
  );
}

// ── Data Fetcher ────────────────────────────────────────────

function fetchTokenData(projectId: string) {
  return Promise.all([
    getProjectTokenUsage(projectId),
    getProjectTokenDaily(projectId, 30),
    getOrgTree(projectId).catch(() => null),
  ]).then(([u, d, tree]) => ({
    entries: u.entries ?? [],
    daily: d.entries ?? [],
    meta: flattenAgentMeta(tree),
  }));
}

// ── Main Panel ──────────────────────────────────────────────

export default function TokenUsagePanel({ projectId }: { projectId: string }) {
  const [entries, setEntries] = useState<TokenUsageEntry[]>([]);
  const [daily, setDaily] = useState<TokenDailyEntry[]>([]);
  const [agentMeta, setAgentMeta] = useState<Map<string, AgentMeta>>(new Map());
  const [loading, setLoading] = useState(true);
  const [refreshing, setRefreshing] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [sortKey, setSortKey] = useState<AgentSortKey>("total");
  const [sortDir, setSortDir] = useState<SortDirection>("desc");
  const [expanded, setExpanded] = useState<Set<string>>(new Set());

  const agentActiveModel = useAppStore((s) => s.agentActiveModel);

  const loadData = useCallback(
    (isInitial: boolean, signal?: AbortSignal) => {
      if (isInitial) {
        setLoading(true);
      } else {
        setRefreshing(true);
      }
      setError(null);
      return fetchTokenData(projectId)
        .then((data) => {
          if (signal?.aborted) return;
          setEntries(data.entries);
          setDaily(data.daily);
          setAgentMeta(data.meta);
        })
        .catch((e) => {
          if (signal?.aborted || e?.name === "AbortError") return;
          setError(e?.message ?? "加载失败");
        })
        .finally(() => {
          if (signal?.aborted) return;
          setLoading(false);
          setRefreshing(false);
        });
    },
    [projectId],
  );

  useEffect(() => {
    const ac = new AbortController();
    void loadData(true, ac.signal);
    return () => ac.abort();
  }, [loadData]);

  const totals = useMemo(() => aggregateTokenTotals(entries), [entries]);

  const grouped = useMemo(
    () => aggregateAndSortAgents(entries, sortKey, sortDir),
    [entries, sortKey, sortDir],
  );

  const handleSortChange = (nextKey: AgentSortKey) => {
    if (sortKey === nextKey) {
      setSortDir((prev) => (prev === "desc" ? "asc" : "desc"));
    } else {
      setSortKey(nextKey);
      setSortDir("desc");
    }
  };

  const toggleAgent = (agentId: string) =>
    setExpanded((prev) => {
      const next = new Set(prev);
      if (next.has(agentId)) next.delete(agentId);
      else next.add(agentId);
      return next;
    });

  const allExpanded = grouped.length > 0 && expanded.size === grouped.length;
  const toggleExpandAll = () => {
    if (allExpanded) {
      setExpanded(new Set());
    } else {
      setExpanded(new Set(grouped.map((g) => g.agent_id)));
    }
  };

  const noData = !loading && !error && entries.length === 0;

  return (
    <div className="h-full overflow-y-auto p-4 pb-16 space-y-4 bg-g-bg-soft/40">
      {/* Header */}
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-2 min-w-0">
          <span
            className="w-7 h-7 rounded-gm bg-g-purple-bg text-g-purple flex items-center justify-center shrink-0"
            aria-hidden="true"
          >
            <Coins className="w-4 h-4" />
          </span>
          <div className="min-w-0">
            <h2 className="text-sm font-semibold text-g-fg leading-tight">Token 用量</h2>
            {!loading && !error && entries.length > 0 && (
              <p
                role="status"
                aria-live="polite"
                className="text-[11px] font-mono tabular-nums text-g-fg-4"
              >
                {grouped.length} 位活跃成员 · {formatExactCount(totals.llm_calls)} 次调用
              </p>
            )}
          </div>
        </div>

        <button
          type="button"
          onClick={() => void loadData(entries.length === 0)}
          disabled={loading || refreshing}
          aria-label="刷新 Token 用量数据"
          className="inline-flex items-center gap-1 px-3 py-1 text-xs font-medium rounded-gm border border-g-border bg-g-bg text-g-blue hover:bg-g-blue-bg/60 hover:border-g-blue/30 active:scale-[0.97] disabled:opacity-50 transition-colors duration-gm-btn focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-g-blue/50"
        >
          <RefreshCw
            className={`w-3.5 h-3.5 shrink-0 ${
              refreshing ? "animate-spin motion-reduce:animate-none" : ""
            }`}
            aria-hidden="true"
          />
          <span>{refreshing ? "刷新中" : "刷新"}</span>
        </button>
      </div>

      {loading && <TokenLoadingSkeleton />}

      {!loading && error && (
        <ErrorState
          title="用量数据加载失败"
          detail={error}
          onRetry={() => void loadData(true)}
        />
      )}

      {noData && (
        <EmptyState
          icon={<Coins />}
          title="暂无 Token 用量数据"
          description="Agent 产生对话或压缩后会自动记录；若持续为空，请到设置里检查模型配置"
          action={{
            label: "重新加载",
            onClick: () => void loadData(true),
            variant: "secondary",
          }}
        />
      )}

      {!loading && !error && entries.length > 0 && (
        <>
          {/* Top KPI Summary Cards (Intrinsic Container Grid — 2x2 at 440px, 4x1 when wide) */}
          <div className="grid grid-cols-[repeat(auto-fit,minmax(175px,1fr))] gap-3">
            <KpiCard
              icon={<Coins className="w-3.5 h-3.5" />}
              iconBg="bg-g-purple-bg text-g-purple"
              label="记账总 Token"
              num={splitTokenNum(totals.total)}
              accent="text-g-purple"
              exactTitle={`记账总 Token: ${formatExactCount(totals.total)}（未命中 + 输出 + 缓存写，不含缓存读）`}
              footer={
                <span className="font-mono tabular-nums">
                  输入 {formatTokenCount(totals.input)} · 输出 {formatTokenCount(totals.output)}
                  {totals.cache_creation > 0
                    ? ` · 写 ${formatTokenCount(totals.cache_creation)}`
                    : ""}
                </span>
              }
            />

            <KpiCard
              icon={<Database className="w-3.5 h-3.5" />}
              iconBg="bg-g-blue-bg text-g-blue"
              label="缓存命中率"
              num={
                totals.hitPct == null
                  ? null
                  : { value: totals.hitPct, decimals: 0, suffix: "%" }
              }
              fallbackValue={formatHitPercent(totals.hitPct)}
              accent="text-g-blue"
              exactTitle={`缓存读 ${formatExactCount(totals.cache_read)} ÷ Prompt 总计 ${formatExactCount(totals.billed)}`}
              badge={
                <span className="inline-flex items-center rounded-gmSm bg-g-green-bg text-g-green px-1.5 py-0.5 text-[10px] font-mono tabular-nums font-medium whitespace-nowrap">
                  读 {formatTokenCount(totals.cache_read)}
                </span>
              }
              progressPct={totals.hitPct}
              progressLabel="Prompt 缓存命中率"
              footer={
                <span className="font-mono tabular-nums">
                  未命中 {formatTokenCount(totals.input)} · 缓存读不进记账
                </span>
              }
            />

            <KpiCard
              icon={<ArrowUpRight className="w-3.5 h-3.5" />}
              iconBg="bg-g-green-bg text-g-green"
              label="模型输出"
              num={splitTokenNum(totals.output)}
              accent="text-g-green"
              exactTitle={`模型输出: ${formatExactCount(totals.output)} tokens`}
              badge={
                totals.outputSharePct != null ? (
                  <span className="inline-flex items-center rounded-gmSm bg-g-bg-muted text-g-fg-2 px-1.5 py-0.5 text-[10px] font-mono tabular-nums whitespace-nowrap">
                    占记账 {totals.outputSharePct}%
                  </span>
                ) : null
              }
              footer={
                <span className="font-mono tabular-nums">
                  模型生成内容 · 均次 {formatTokenCount(
                    totals.llm_calls > 0 ? Math.round(totals.output / totals.llm_calls) : 0,
                  )}
                </span>
              }
            />

            <KpiCard
              icon={<Users className="w-3.5 h-3.5" />}
              iconBg="bg-g-bg-muted text-g-fg-2"
              label="追踪成员与调用"
              num={{ value: grouped.length, decimals: 0, suffix: " 位" }}
              accent="text-g-fg"
              exactTitle={`已产生用量成员 ${grouped.length} 位${
                agentMeta.size > 0 ? ` / 组织共 ${agentMeta.size} 位` : ""
              } · 累计调用 ${formatExactCount(totals.llm_calls)} 次`}
              badge={
                agentMeta.size > 0 ? (
                  <span className="inline-flex items-center rounded-gmSm bg-g-bg-muted text-g-fg-3 px-1.5 py-0.5 text-[10px] font-mono tabular-nums whitespace-nowrap">
                    共 {agentMeta.size} 位
                  </span>
                ) : null
              }
              footer={
                <span className="font-mono tabular-nums">
                  {formatExactCount(totals.llm_calls)} 次调用
                  {totals.duration_ms > 0
                    ? ` · ${formatDurationCompact(totals.duration_ms)}`
                    : ""}
                </span>
              }
            />
          </div>

          {/* Proportional Stacked Breakdown Cards (Stacks vertically at 440px, side-by-side when wide) */}
          <div className="grid grid-cols-[repeat(auto-fit,minmax(280px,1fr))] gap-3">
            <TokenCompositionCard
              input={totals.input}
              cacheRead={totals.cache_read}
              cacheWrite={totals.cache_creation}
              output={totals.output}
              billedTotal={totals.total}
            />
            <AgentShareCard groups={grouped} agentMeta={agentMeta} />
          </div>

          {/* Daily Trend Card */}
          <section
            aria-label="每日 Token 趋势"
            className="rounded-gmLg border border-g-border bg-g-bg p-4 shadow-gm-sm"
          >
            <DailyBarChart entries={daily} />
          </section>

          {/* Per-Agent Breakdown (Sortable, Expandable, Zero Horizontal Overflow) */}
          <section
            aria-label="按 Agent 汇总明细"
            className="rounded-gmLg border border-g-border bg-g-bg shadow-gm-sm overflow-hidden"
          >
            <div className="px-3 py-3 border-b border-g-border space-y-2">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div className="flex items-center gap-2 min-w-0">
                  <h3 className="text-xs font-semibold text-g-fg whitespace-nowrap">
                    按 Agent 明细
                  </h3>
                  <span className="inline-flex items-center rounded-gmSm bg-g-bg-muted px-1.5 py-0.5 text-[10px] font-mono tabular-nums text-g-fg-3 whitespace-nowrap">
                    {grouped.length} 位
                  </span>
                </div>
                {grouped.length > 0 && (
                  <button
                    type="button"
                    onClick={toggleExpandAll}
                    aria-label={allExpanded ? "收起全部成员明细" : "展开全部成员明细"}
                    className="text-[11px] font-medium text-g-blue hover:bg-g-blue-bg/60 px-2 py-1 rounded-gmSm transition-colors duration-gm-btn focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-g-blue/50"
                  >
                    {allExpanded ? "全部收起" : "全部展开"}
                  </button>
                )}
              </div>

              {/* Sort Controls (keyboard operable, aria-pressed + sort direction) */}
              <div
                className="flex flex-wrap items-center gap-1"
                role="group"
                aria-label="成员排序方式"
              >
                <span className="text-[10px] text-g-fg-4 mr-1 whitespace-nowrap">排序:</span>
                {SORT_OPTIONS.map((opt) => {
                  const active = sortKey === opt.key;
                  const SortIcon = !active
                    ? ArrowUpDown
                    : sortDir === "desc"
                      ? ArrowDown
                      : ArrowUp;
                  return (
                    <button
                      key={opt.key}
                      type="button"
                      onClick={() => handleSortChange(opt.key)}
                      aria-pressed={active}
                      aria-label={`按${opt.label}${
                        active
                          ? sortDir === "desc"
                            ? "降序排列（点击切换升序）"
                            : "升序排列（点击切换降序）"
                          : "排序"
                      }`}
                      className={`inline-flex items-center gap-1 whitespace-nowrap rounded-gmSm border px-2 py-1 text-[11px] font-medium transition-colors duration-gm-btn focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-g-blue/50 ${
                        active
                          ? "border-g-blue/35 bg-g-blue-bg text-g-blue"
                          : "border-g-border bg-g-bg text-g-fg-3 hover:text-g-fg hover:bg-g-bg-soft"
                      }`}
                    >
                      <span>{opt.label}</span>
                      <SortIcon className="w-3 h-3 shrink-0" aria-hidden="true" />
                    </button>
                  );
                })}
              </div>
            </div>

            <div>
              {grouped.map((g, idx) => (
                <AgentBreakdownItem
                  key={g.agent_id}
                  group={g}
                  rank={idx + 1}
                  meta={agentMeta.get(g.agent_id)}
                  activeModelName={agentActiveModel[g.agent_id]?.modelName}
                  isOpen={expanded.has(g.agent_id)}
                  onToggle={() => toggleAgent(g.agent_id)}
                />
              ))}
            </div>
          </section>
        </>
      )}
    </div>
  );
}
