import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import TokenUsagePanel from "./TokenUsagePanel";
import * as api from "../api";
import type { TokenDailyEntry, TokenUsageEntry } from "../api";

vi.mock("../api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api")>();
  return {
    ...actual,
    getProjectTokenUsage: vi.fn(),
    getProjectTokenDaily: vi.fn(),
    getOrgTree: vi.fn(),
  };
});

const SAMPLE_ENTRIES: TokenUsageEntry[] = [
  {
    agent_id: "ag-ceo",
    request_type: "main",
    llm_calls: 40,
    input_tokens: 20_000,
    output_tokens: 10_000,
    cache_read_tokens: 180_000,
    cache_creation_tokens: 0,
    total_tokens: 30_000,
    duration_ms: 45_000,
  },
  {
    agent_id: "ag-ceo",
    request_type: "compaction_conversation",
    llm_calls: 2,
    input_tokens: 2_000,
    output_tokens: 1_000,
    cache_read_tokens: 0,
    cache_creation_tokens: 0,
    total_tokens: 3_000,
    duration_ms: 3_000,
  },
  {
    agent_id: "ag-dev",
    request_type: "main",
    llm_calls: 80,
    input_tokens: 40_000,
    output_tokens: 20_000,
    cache_read_tokens: 940_000,
    cache_creation_tokens: 0,
    total_tokens: 60_000,
    duration_ms: 90_000,
  },
];

const SAMPLE_DAILY: TokenDailyEntry[] = [
  {
    day: "2026-12-29",
    llm_calls: 42,
    input_tokens: 22_000,
    output_tokens: 11_000,
    cache_read_tokens: 180_000,
    cache_creation_tokens: 0,
    total_tokens: 33_000,
  },
  {
    day: "2026-12-30",
    llm_calls: 80,
    input_tokens: 40_000,
    output_tokens: 20_000,
    cache_read_tokens: 940_000,
    cache_creation_tokens: 0,
    total_tokens: 60_000,
  },
];

const SAMPLE_ORG = {
  tree: [
    {
      id: "ag-ceo",
      name: "归零",
      role: "ceo",
      position: "CEO",
      modelId: "claude-sonnet-4",
      children: [
        {
          id: "ag-dev",
          name: "磐石",
          role: "developer",
          position: "后端技术负责人 (服务端)",
          modelId: "gpt-5.4",
        },
      ],
    },
  ],
};

describe("TokenUsagePanel", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("renders accessible loading skeleton before data resolves", () => {
    vi.mocked(api.getProjectTokenUsage).mockReturnValue(new Promise(() => {}));
    vi.mocked(api.getProjectTokenDaily).mockReturnValue(new Promise(() => {}));
    vi.mocked(api.getOrgTree).mockReturnValue(new Promise(() => {}));

    render(<TokenUsagePanel projectId="proj-1" />);
    const status = screen.getByRole("status", { name: "正在加载 Token 用量数据" });
    expect(status).toHaveAttribute("aria-busy", "true");
  });

  it("renders empty state with retry action when project has no usage", async () => {
    vi.mocked(api.getProjectTokenUsage).mockResolvedValue({ entries: [] });
    vi.mocked(api.getProjectTokenDaily).mockResolvedValue({ entries: [] });
    vi.mocked(api.getOrgTree).mockResolvedValue({ tree: [] });

    render(<TokenUsagePanel projectId="proj-empty" />);

    expect(await screen.findByText("暂无 Token 用量数据")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "重新加载" })).toBeInTheDocument();
  });

  it("renders error state with retry action when request fails", async () => {
    vi.mocked(api.getProjectTokenUsage).mockRejectedValue(new Error("network down"));
    vi.mocked(api.getProjectTokenDaily).mockResolvedValue({ entries: [] });
    vi.mocked(api.getOrgTree).mockResolvedValue({ tree: [] });

    render(<TokenUsagePanel projectId="proj-err" />);

    expect(await screen.findByText("用量数据加载失败")).toBeInTheDocument();
    expect(screen.getByText("network down")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "重试" })).toBeInTheDocument();
  });

  it("renders KPI cards, stacked breakdowns, sorting controls, and expandable source breakdown", async () => {
    vi.mocked(api.getProjectTokenUsage).mockResolvedValue({ entries: SAMPLE_ENTRIES });
    vi.mocked(api.getProjectTokenDaily).mockResolvedValue({ entries: SAMPLE_DAILY });
    vi.mocked(api.getOrgTree).mockResolvedValue(SAMPLE_ORG);

    render(<TokenUsagePanel projectId="proj-1" />);

    await waitFor(() => {
      expect(screen.getByText("记账总 Token")).toBeInTheDocument();
    });

    // Top KPI cards + cache hit progress bar
    expect(screen.getByText("缓存命中率")).toBeInTheDocument();
    expect(screen.getAllByText("模型输出").length).toBeGreaterThanOrEqual(1);
    expect(screen.getByText("追踪成员与调用")).toBeInTheDocument();
    expect(screen.getByRole("progressbar", { name: "Prompt 缓存命中率" })).toBeInTheDocument();

    // Proportional stacked bars
    expect(screen.getByRole("group", { name: "记账 Token 构成堆叠条" })).toBeInTheDocument();
    expect(screen.getByRole("group", { name: "成员消耗占比堆叠条" })).toBeInTheDocument();

    // Daily trend bar keyboard/click selection
    const day29Btn = screen.getByRole("button", { name: /2026-12-29/ });
    fireEvent.click(day29Btn);
    expect(day29Btn).toHaveAttribute("aria-pressed", "true");

    // Sorting controls toggle direction and metric, and reorder rows
    const hitSortBtn = screen.getByRole("button", { name: /按命中率/ });
    expect(hitSortBtn).toHaveAttribute("aria-pressed", "false");
    fireEvent.click(hitSortBtn);
    expect(hitSortBtn).toHaveAttribute("aria-pressed", "true");
    // Toggle ascending direction
    fireEvent.click(hitSortBtn);
    expect(hitSortBtn).toHaveAttribute("aria-label", expect.stringContaining("升序"));

    // Expand agent source breakdown (main + compaction_conversation)
    const expandCeoBtn = screen.getByRole("button", { name: "展开 归零 的来源明细" });
    expect(expandCeoBtn).toHaveAttribute("aria-expanded", "false");
    fireEvent.click(expandCeoBtn);
    expect(expandCeoBtn).toHaveAttribute("aria-expanded", "true");
    expect(screen.getByText("主对话")).toBeInTheDocument();
    expect(screen.getByText("对话压缩")).toBeInTheDocument();
  });
});
