import { describe, expect, it } from "vitest";
import type { TokenDailyEntry, TokenUsageEntry } from "../api";
import {
  aggregateAndSortAgents,
  aggregateTokenTotals,
  billedPromptTokens,
  cacheHitPercent,
  computeAgentShareSegments,
  computeDailySummary,
  computeTokenComposition,
  formatDurationCompact,
  formatExactCount,
  formatHitPercent,
  formatTokenCount,
  splitTokenNum,
} from "./tokenUsageStats";

function makeEntry(overrides: Partial<TokenUsageEntry> = {}): TokenUsageEntry {
  return {
    agent_id: "agent-1",
    request_type: "main",
    llm_calls: 1,
    input_tokens: 100,
    output_tokens: 50,
    cache_read_tokens: 900,
    cache_creation_tokens: 0,
    total_tokens: 150,
    duration_ms: 1200,
    ...overrides,
  };
}

describe("tokenUsageStats", () => {
  it("matches DSH cacheHitPercent: cache / (uncached + cacheRead + cacheWrite)", () => {
    expect(billedPromptTokens(10, 90, 0)).toBe(100);
    expect(cacheHitPercent(10, 90, 0)).toBe(90);
    expect(cacheHitPercent(100, 2000, 0)).toBe(95);
    expect(cacheHitPercent(0, 90, 0)).toBe(100);
    expect(cacheHitPercent(0, 0, 0)).toBeNull();
    expect(formatHitPercent(90)).toBe("90%");
    expect(formatHitPercent(null)).toBe("—");
  });

  it("counts Anthropic cache writes in the denominator", () => {
    expect(billedPromptTokens(100, 2000, 50)).toBe(2150);
    expect(cacheHitPercent(100, 2000, 50)).toBe(93);
  });

  it("formats compact tokens, exact counts, split numbers, and durations consistently", () => {
    expect(formatTokenCount(null)).toBe("—");
    expect(formatTokenCount(950)).toBe("950");
    expect(formatTokenCount(12_340)).toBe("12.3k");
    expect(formatTokenCount(2_345_678)).toBe("2.35M");

    expect(formatExactCount(null)).toBe("—");
    expect(formatExactCount(12_345)).toBe("12,345");

    expect(splitTokenNum(null)).toBeNull();
    expect(splitTokenNum(842)).toEqual({ value: 842, decimals: 0, suffix: "" });
    expect(splitTokenNum(15_400)).toEqual({ value: 15.4, decimals: 1, suffix: "k" });
    expect(splitTokenNum(3_500_000)).toEqual({ value: 3.5, decimals: 2, suffix: "M" });

    expect(formatDurationCompact(null)).toBe("—");
    expect(formatDurationCompact(0)).toBe("0s");
    expect(formatDurationCompact(450)).toBe("450ms");
    expect(formatDurationCompact(3_450)).toBe("3.5s");
    expect(formatDurationCompact(125_000)).toBe("2m 5s");
  });

  it("aggregates project totals without fabricating missing metrics", () => {
    const totals = aggregateTokenTotals([
      makeEntry({
        agent_id: "a1",
        llm_calls: 4,
        input_tokens: 1_000,
        output_tokens: 500,
        cache_read_tokens: 9_000,
        cache_creation_tokens: 0,
        total_tokens: 1_500,
        duration_ms: 2_000,
      }),
      makeEntry({
        agent_id: "a2",
        llm_calls: 2,
        input_tokens: 500,
        output_tokens: 500,
        cache_read_tokens: 0,
        cache_creation_tokens: 0,
        total_tokens: 1_000,
        duration_ms: 1_000,
      }),
    ]);

    expect(totals.llm_calls).toBe(6);
    expect(totals.input).toBe(1_500);
    expect(totals.output).toBe(1_000);
    expect(totals.cache_read).toBe(9_000);
    expect(totals.total).toBe(2_500);
    expect(totals.duration_ms).toBe(3_000);
    expect(totals.billed).toBe(10_500);
    expect(totals.hitPct).toBe(86);
    expect(totals.outputSharePct).toBe(40);
  });

  it("computes proportional token composition including optional cache_write", () => {
    const withoutWrite = computeTokenComposition({
      input: 300,
      cacheRead: 500,
      cacheWrite: 0,
      output: 200,
    });
    expect(withoutWrite.grandTotal).toBe(1000);
    expect(withoutWrite.segments.map((s) => s.key)).toEqual([
      "cache_read",
      "input",
      "output",
    ]);
    expect(withoutWrite.segments.map((s) => s.percent)).toEqual([50, 30, 20]);

    const withWrite = computeTokenComposition({
      input: 200,
      cacheRead: 500,
      cacheWrite: 100,
      output: 200,
    });
    expect(withWrite.segments.map((s) => s.key)).toEqual([
      "cache_read",
      "input",
      "cache_write",
      "output",
    ]);
    expect(withWrite.segments.find((s) => s.key === "cache_write")?.percent).toBe(10);
  });

  it("groups entries per agent and sorts reliably by total, hit_pct, output, and calls", () => {
    const entries: TokenUsageEntry[] = [
      makeEntry({
        agent_id: "a1",
        request_type: "main",
        llm_calls: 2,
        input_tokens: 100,
        output_tokens: 200,
        cache_read_tokens: 900,
        total_tokens: 300,
      }),
      makeEntry({
        agent_id: "a1",
        request_type: "compaction_conversation",
        llm_calls: 1,
        input_tokens: 100,
        output_tokens: 50,
        cache_read_tokens: 0,
        total_tokens: 150,
      }),
      makeEntry({
        agent_id: "a2",
        request_type: "main",
        llm_calls: 10,
        input_tokens: 500,
        output_tokens: 500,
        cache_read_tokens: 500,
        total_tokens: 1_000,
      }),
      makeEntry({
        agent_id: "a3",
        request_type: "main",
        llm_calls: 1,
        input_tokens: 0,
        output_tokens: 50,
        cache_read_tokens: 0,
        total_tokens: 50,
      }),
    ];

    const byTotal = aggregateAndSortAgents(entries, "total", "desc");
    expect(byTotal.map((g) => g.agent_id)).toEqual(["a2", "a1", "a3"]);
    expect(byTotal[1].summary.total_tokens).toBe(450);
    expect(byTotal[1].rows).toHaveLength(2);
    expect(byTotal[0].sharePct).toBe(66.7);

    // hit_pct: a1 has 900/(200+900)=82%, a2 has 500/(500+500)=50%, a3 has null -> always last
    const byHitDesc = aggregateAndSortAgents(entries, "hit_pct", "desc");
    expect(byHitDesc.map((g) => g.agent_id)).toEqual(["a1", "a2", "a3"]);

    const byHitAsc = aggregateAndSortAgents(entries, "hit_pct", "asc");
    expect(byHitAsc.map((g) => g.agent_id)).toEqual(["a2", "a1", "a3"]);

    const byOutputAsc = aggregateAndSortAgents(entries, "output", "asc");
    expect(byOutputAsc.map((g) => g.agent_id)).toEqual(["a3", "a1", "a2"]);
  });

  it("caps per-agent share stacked bar slices and groups tail into other", () => {
    const entries = Array.from({ length: 8 }, (_, idx) =>
      makeEntry({
        agent_id: `a-${idx + 1}`,
        total_tokens: (8 - idx) * 100,
      }),
    );
    const groups = aggregateAndSortAgents(entries, "calls", "asc");
    const shares = computeAgentShareSegments(
      groups,
      (id) => ({ label: `Agent ${id}` }),
      5,
    );

    expect(shares).toHaveLength(6);
    expect(shares[0].key).toBe("a-1");
    expect(shares[5].isOther).toBe(true);
    expect(shares[5].otherCount).toBe(3);
    expect(shares[5].tokens).toBe(300 + 200 + 100);
  });

  it("computes daily summary stats strictly from provided daily entries", () => {
    const daily: TokenDailyEntry[] = [
      {
        day: "2026-12-28",
        llm_calls: 0,
        input_tokens: 0,
        output_tokens: 0,
        cache_read_tokens: 0,
        cache_creation_tokens: 0,
        total_tokens: 0,
      },
      {
        day: "2026-12-29",
        llm_calls: 10,
        input_tokens: 1_000,
        output_tokens: 500,
        cache_read_tokens: 4_000,
        cache_creation_tokens: 0,
        total_tokens: 1_500,
      },
      {
        day: "2026-12-30",
        llm_calls: 25,
        input_tokens: 3_000,
        output_tokens: 1_500,
        cache_read_tokens: 12_000,
        cache_creation_tokens: 0,
        total_tokens: 4_500,
      },
    ];

    const summary = computeDailySummary(daily);
    expect(summary.maxTokens).toBe(4_500);
    expect(summary.peakEntry?.day).toBe("2026-12-30");
    expect(summary.activeDays).toBe(2);
    expect(summary.totalTokens).toBe(6_000);
    expect(summary.totalCalls).toBe(35);
    expect(summary.avgDailyTokens).toBe(3_000);
  });
});
