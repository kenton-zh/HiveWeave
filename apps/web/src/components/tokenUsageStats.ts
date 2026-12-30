/** Prompt-side token stats, formatting, proportional composition, and agent sorting. */

import type { TokenDailyEntry, TokenUsageEntry } from "../api";

export function billedPromptTokens(
  input: number,
  cacheRead: number = 0,
  cacheWrite: number = 0,
): number {
  return (input || 0) + (cacheRead || 0) + (cacheWrite || 0);
}

/** Rounded cache-hit share of prompt-side input; null when nothing was billed. */
export function cacheHitPercent(
  input: number,
  cacheRead: number = 0,
  cacheWrite: number = 0,
): number | null {
  const denom = billedPromptTokens(input, cacheRead, cacheWrite);
  if (denom <= 0) return null;
  return Math.round(((cacheRead || 0) / denom) * 100);
}

export function formatHitPercent(pct: number | null | undefined): string {
  return pct == null ? "—" : `${pct}%`;
}

/** Compact readable token count (1.23M / 45.2k / 980). */
export function formatTokenCount(n: number | undefined | null): string {
  if (n == null || !Number.isFinite(n)) return "—";
  if (n >= 1_000_000) return `${(n / 1_000_000).toFixed(2)}M`;
  if (n >= 1_000) return `${(n / 1_000).toFixed(1)}k`;
  return String(Math.round(n));
}

/** Exact thousand-separated count for accessible tooltips and descriptions. */
export function formatExactCount(n: number | undefined | null): string {
  if (n == null || !Number.isFinite(n)) return "—";
  return Math.round(n).toLocaleString("en-US");
}

/** Split token count into numeric value + decimals + suffix for CountingNumber. */
export function splitTokenNum(
  n: number | undefined | null,
): { value: number; decimals: number; suffix: string } | null {
  if (n == null || !Number.isFinite(n)) return null;
  if (n >= 1_000_000) return { value: n / 1_000_000, decimals: 2, suffix: "M" };
  if (n >= 1_000) return { value: n / 1_000, decimals: 1, suffix: "k" };
  return { value: Math.round(n), decimals: 0, suffix: "" };
}

/** Compact latency/duration label (0s / 420ms / 3.2s / 1m 12s). */
export function formatDurationCompact(ms: number | undefined | null): string {
  if (ms == null || !Number.isFinite(ms) || ms < 0) return "—";
  if (ms === 0) return "0s";
  if (ms < 1_000) return `${Math.round(ms)}ms`;
  if (ms < 60_000) return `${(ms / 1_000).toFixed(1)}s`;
  const totalSeconds = Math.round(ms / 1_000);
  const mins = Math.floor(totalSeconds / 60);
  const secs = totalSeconds % 60;
  return `${mins}m ${secs}s`;
}

export interface TokenProjectTotals {
  llm_calls: number;
  input: number;
  output: number;
  cache_read: number;
  cache_creation: number;
  total: number;
  duration_ms: number;
  billed: number;
  hitPct: number | null;
  /** Output share of billed total_tokens (0..100 rounded int); null when total is 0. */
  outputSharePct: number | null;
}

export function aggregateTokenTotals(entries: TokenUsageEntry[]): TokenProjectTotals {
  const acc = entries.reduce(
    (sum, e) => {
      sum.llm_calls += e.llm_calls || 0;
      sum.input += e.input_tokens || 0;
      sum.output += e.output_tokens || 0;
      sum.cache_read += e.cache_read_tokens || 0;
      sum.cache_creation += e.cache_creation_tokens || 0;
      sum.total += e.total_tokens || 0;
      sum.duration_ms += e.duration_ms || 0;
      return sum;
    },
    {
      llm_calls: 0,
      input: 0,
      output: 0,
      cache_read: 0,
      cache_creation: 0,
      total: 0,
      duration_ms: 0,
    },
  );
  return {
    ...acc,
    billed: billedPromptTokens(acc.input, acc.cache_read, acc.cache_creation),
    hitPct: cacheHitPercent(acc.input, acc.cache_read, acc.cache_creation),
    outputSharePct: acc.total > 0 ? Math.round((acc.output / acc.total) * 100) : null,
  };
}

export type TokenSegmentKey = "cache_read" | "input" | "cache_write" | "output";

export interface TokenCompositionSegment {
  key: TokenSegmentKey;
  label: string;
  shortLabel: string;
  tokens: number;
  percent: number;
}

/**
 * Compute proportional breakdown across total processed token traffic
 * (prompt cache read + uncached input + cache write + output).
 */
export function computeTokenComposition(totals: {
  input: number;
  cacheRead: number;
  cacheWrite?: number;
  output: number;
}): { grandTotal: number; segments: TokenCompositionSegment[] } {
  const input = Math.max(0, totals.input || 0);
  const cacheRead = Math.max(0, totals.cacheRead || 0);
  const cacheWrite = Math.max(0, totals.cacheWrite || 0);
  const output = Math.max(0, totals.output || 0);
  const grandTotal = input + cacheRead + cacheWrite + output;

  const pct = (v: number) =>
    grandTotal > 0 ? Math.round((v / grandTotal) * 1000) / 10 : 0;

  const segments: TokenCompositionSegment[] = [
    {
      key: "cache_read",
      label: "缓存命中（读）",
      shortLabel: "缓存读",
      tokens: cacheRead,
      percent: pct(cacheRead),
    },
    {
      key: "input",
      label: "未命中输入",
      shortLabel: "新输入",
      tokens: input,
      percent: pct(input),
    },
    {
      key: "output",
      label: "模型输出",
      shortLabel: "输出",
      tokens: output,
      percent: pct(output),
    },
  ];

  if (cacheWrite > 0) {
    segments.splice(2, 0, {
      key: "cache_write",
      label: "缓存写入",
      shortLabel: "缓存写",
      tokens: cacheWrite,
      percent: pct(cacheWrite),
    });
  }

  return { grandTotal, segments };
}

export type AgentSortKey =
  | "total"
  | "hit_pct"
  | "output"
  | "input"
  | "cache_read"
  | "calls";

export type SortDirection = "asc" | "desc";

export interface AgentUsageGroup {
  agent_id: string;
  summary: TokenUsageEntry;
  rows: TokenUsageEntry[];
  hitPct: number | null;
  /** Share of project total_tokens (0..100, 1 decimal). */
  sharePct: number;
}

export function aggregateAndSortAgents(
  entries: TokenUsageEntry[],
  sortKey: AgentSortKey = "total",
  direction: SortDirection = "desc",
): AgentUsageGroup[] {
  const map = new Map<string, { summary: TokenUsageEntry; rows: TokenUsageEntry[] }>();
  let projectTotal = 0;

  for (const e of entries) {
    projectTotal += e.total_tokens || 0;
    let g = map.get(e.agent_id);
    if (!g) {
      g = {
        summary: {
          agent_id: e.agent_id,
          request_type: e.request_type,
          llm_calls: e.llm_calls || 0,
          input_tokens: e.input_tokens || 0,
          output_tokens: e.output_tokens || 0,
          cache_read_tokens: e.cache_read_tokens || 0,
          cache_creation_tokens: e.cache_creation_tokens || 0,
          total_tokens: e.total_tokens || 0,
          duration_ms: e.duration_ms || 0,
        },
        rows: [],
      };
      map.set(e.agent_id, g);
    } else {
      const s = g.summary;
      s.llm_calls += e.llm_calls || 0;
      s.input_tokens += e.input_tokens || 0;
      s.output_tokens += e.output_tokens || 0;
      s.cache_read_tokens += e.cache_read_tokens || 0;
      s.cache_creation_tokens += e.cache_creation_tokens || 0;
      s.total_tokens += e.total_tokens || 0;
      s.duration_ms += e.duration_ms || 0;
    }
    g.rows.push(e);
  }

  const groups: AgentUsageGroup[] = [...map.entries()].map(([agent_id, g]) => {
    g.rows.sort((a, b) => (b.total_tokens || 0) - (a.total_tokens || 0));
    const s = g.summary;
    const hitPct = cacheHitPercent(
      s.input_tokens,
      s.cache_read_tokens,
      s.cache_creation_tokens,
    );
    const sharePct =
      projectTotal > 0 ? Math.round((s.total_tokens / projectTotal) * 1000) / 10 : 0;
    return { agent_id, summary: s, rows: g.rows, hitPct, sharePct };
  });

  const dir = direction === "asc" ? 1 : -1;

  const metricOf = (g: AgentUsageGroup): number | null => {
    switch (sortKey) {
      case "total":
        return g.summary.total_tokens;
      case "output":
        return g.summary.output_tokens;
      case "input":
        return g.summary.input_tokens;
      case "cache_read":
        return g.summary.cache_read_tokens;
      case "calls":
        return g.summary.llm_calls;
      case "hit_pct":
        return g.hitPct;
    }
  };

  return groups.sort((a, b) => {
    const va = metricOf(a);
    const vb = metricOf(b);
    if (va == null && vb == null) {
      return (
        b.summary.total_tokens - a.summary.total_tokens ||
        a.agent_id.localeCompare(b.agent_id)
      );
    }
    if (va == null) return 1;
    if (vb == null) return -1;
    if (va !== vb) return (va - vb) * dir;
    return (
      b.summary.total_tokens - a.summary.total_tokens ||
      a.agent_id.localeCompare(b.agent_id)
    );
  });
}

export interface AgentShareSegment {
  key: string;
  label: string;
  role?: string;
  tokens: number;
  percent: number;
  isOther?: boolean;
  otherCount?: number;
}

/**
 * Compute top-N per-agent share segments (always ranked by total_tokens desc)
 * so stacked visual breakdown remains readable even with many agents.
 */
export function computeAgentShareSegments(
  groups: AgentUsageGroup[],
  resolveMeta: (agentId: string) => { label: string; role?: string },
  maxIndividual: number = 5,
): AgentShareSegment[] {
  const ranked = [...groups]
    .filter((g) => g.summary.total_tokens > 0)
    .sort((a, b) => b.summary.total_tokens - a.summary.total_tokens);

  const grandTotal = ranked.reduce((sum, g) => sum + g.summary.total_tokens, 0);
  if (grandTotal <= 0) return [];

  const pct = (v: number) => Math.round((v / grandTotal) * 1000) / 10;

  const limit = Math.max(1, maxIndividual);
  const head = ranked.length > limit + 1 ? ranked.slice(0, limit) : ranked;
  const tail = ranked.length > limit + 1 ? ranked.slice(limit) : [];

  const segments: AgentShareSegment[] = head.map((g) => {
    const meta = resolveMeta(g.agent_id);
    return {
      key: g.agent_id,
      label: meta.label,
      role: meta.role,
      tokens: g.summary.total_tokens,
      percent: pct(g.summary.total_tokens),
    };
  });

  if (tail.length > 0) {
    const otherTokens = tail.reduce((sum, g) => sum + g.summary.total_tokens, 0);
    segments.push({
      key: "__other__",
      label: `其他 ${tail.length} 位`,
      tokens: otherTokens,
      percent: pct(otherTokens),
      isOther: true,
      otherCount: tail.length,
    });
  }

  return segments;
}

export interface DailyTokenSummary {
  maxTokens: number;
  peakEntry: TokenDailyEntry | null;
  totalTokens: number;
  totalCalls: number;
  activeDays: number;
  avgDailyTokens: number;
}

export function computeDailySummary(daily: TokenDailyEntry[]): DailyTokenSummary {
  if (daily.length === 0) {
    return {
      maxTokens: 0,
      peakEntry: null,
      totalTokens: 0,
      totalCalls: 0,
      activeDays: 0,
      avgDailyTokens: 0,
    };
  }
  let maxTokens = 0;
  let peakEntry: TokenDailyEntry | null = null;
  let totalTokens = 0;
  let totalCalls = 0;
  let activeDays = 0;

  for (const d of daily) {
    const tok = d.total_tokens || 0;
    totalTokens += tok;
    totalCalls += d.llm_calls || 0;
    if (tok > 0 || (d.llm_calls || 0) > 0) activeDays += 1;
    if (tok > maxTokens || !peakEntry) {
      maxTokens = tok;
      peakEntry = d;
    }
  }

  return {
    maxTokens,
    peakEntry,
    totalTokens,
    totalCalls,
    activeDays,
    avgDailyTokens: activeDays > 0 ? Math.round(totalTokens / activeDays) : 0,
  };
}
