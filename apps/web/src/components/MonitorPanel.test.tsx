import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import MonitorPanel from "./MonitorPanel";
import * as api from "../api";
import type { AgentTraces } from "../api";
import { useAppStore } from "../store";

vi.mock("../api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api")>();
  return {
    ...actual,
    getAgentTraces: vi.fn(),
  };
});

const SAMPLE_TRACES: AgentTraces = {
  turns: [
    {
      id: "turn-1",
      turn_index: 1,
      summary: "实现登录模块",
      message_count: 3,
      tool_call_count: 0,
      approx_tokens: 420,
      created_at: 1735520000000,
      raw_messages: [
        { role: "user", content: "请实现登录接口" },
        {
          role: "assistant",
          content: "好的，已完成实现。",
          reasoning_content: "先检查现有认证模块和路由结构。",
        },
      ],
    },
    {
      id: "turn-2",
      turn_index: 2,
      summary: "执行工具检查",
      message_count: 5,
      tool_call_count: 2,
      approx_tokens: 1850,
      created_at: 1735520060000,
      raw_messages: [
        {
          role: "user",
          content: "[VERIFIER FAIL] job=v-1 verdict=FAIL scope=登录测试失败",
        },
        {
          role: "assistant",
          content: "我来检查测试失败原因。",
          tool_calls: [
            {
              function: {
                name: "read_file",
                arguments: JSON.stringify({ path: "src/auth.ts" }),
              },
            },
          ],
        },
        {
          role: "tool",
          content: "export function login() { return true; }",
        },
      ],
    },
  ],
  events: [
    {
      id: "ev-1",
      agent_id: "ag-1",
      event_type: "llm_round",
      created_at: 1735520065000,
      payload: {
        input_tokens: 1200,
        output_tokens: 300,
        cache_read_tokens: 800,
        model: "claude-sonnet-4",
        finish_reason: "tool_calls",
        msg_count: 4,
        tool_count: 1,
        duration_ms: 1450,
      },
    },
    {
      id: "ev-2",
      agent_id: "ag-1",
      event_type: "chat_done",
      created_at: 1735520070000,
      payload: {
        duration_ms: 2100,
        tokens: 1500,
      },
    },
    {
      id: "ev-3",
      agent_id: "ag-1",
      event_type: "llm_fail",
      created_at: 1735520080000,
      payload: {
        error: "Rate limit exceeded (429)",
      },
    },
  ],
};

describe("MonitorPanel", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    useAppStore.setState({
      selectedProjectId: "proj-1",
      processingAgents: [],
      agentHealth: {},
      agentDispositions: {},
      agentActiveModel: {},
      liveMap: {},
      pendingApprovals: {},
    });
  });

  it("renders accessible loading skeleton initially", () => {
    vi.mocked(api.getAgentTraces).mockReturnValue(new Promise(() => {}));
    render(<MonitorPanel agentId="ag-1" />);
    const status = screen.getByRole("status", { name: "正在加载监控数据" });
    expect(status).toHaveAttribute("aria-busy", "true");
  });

  it("renders ErrorState with retry button on fetch failure", async () => {
    vi.mocked(api.getAgentTraces).mockRejectedValue(new Error("trace timeout"));
    render(<MonitorPanel agentId="ag-1" />);

    expect(await screen.findByText("监控数据加载失败")).toBeInTheDocument();
    expect(screen.getByText("trace timeout")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "重试" })).toBeInTheDocument();
  });

  it("renders runtime health overview, filters turns & events, expands thinking without emojis", async () => {
    useAppStore.setState({
      processingAgents: ["ag-1"],
      agentActiveModel: {
        "ag-1": {
          modelName: "claude-sonnet-4",
          modelId: "claude-sonnet-4",
          source: "tier_resolved",
          at: Date.now(),
        },
      },
      liveMap: {
        "ag-1": {
          agent_id: "ag-1",
          status: "active",
          phase: "tool",
          detail: "read_file",
          since_ms: Date.now(),
        },
      },
    });
    vi.mocked(api.getAgentTraces).mockResolvedValue(SAMPLE_TRACES);

    const { container } = render(<MonitorPanel agentId="ag-1" />);

    await waitFor(() => {
      expect(screen.getByText("工具执行中")).toBeInTheDocument();
    });

    // Live model chip & alert counter visible
    expect(screen.getByText("claude-sonnet-4")).toBeInTheDocument();
    expect(screen.getByText("1 告警")).toBeInTheDocument();

    // Auto-refresh button has aria-pressed and toggling does NOT trigger loading skeleton
    const autoBtn = screen.getByRole("button", { name: "切换每 10 秒自动刷新" });
    expect(autoBtn).toHaveAttribute("aria-pressed", "false");
    fireEvent.click(autoBtn);
    expect(autoBtn).toHaveAttribute("aria-pressed", "true");
    expect(screen.queryByRole("status", { name: "正在加载监控数据" })).not.toBeInTheDocument();

    // Filter turns to "含工具"
    const toolsFilterBtn = screen.getByRole("button", { name: /含工具/ });
    fireEvent.click(toolsFilterBtn);
    expect(toolsFilterBtn).toHaveAttribute("aria-pressed", "true");
    expect(screen.getByText("#2")).toBeInTheDocument();
    expect(screen.queryByText("#1")).not.toBeInTheDocument();

    // Reset filter and expand turn #1 to toggle collapsible thinking
    fireEvent.click(screen.getByRole("button", { name: /^全部\s*2$/ }));
    const turn1Btn = screen.getByRole("button", { name: /#1/ });
    fireEvent.click(turn1Btn);
    expect(turn1Btn).toHaveAttribute("aria-expanded", "true");

    const thinkBtn = screen.getByRole("button", { name: /思考过程/ });
    expect(thinkBtn).toHaveAttribute("aria-expanded", "false");
    fireEvent.click(thinkBtn);
    expect(thinkBtn).toHaveAttribute("aria-expanded", "true");
    expect(screen.getByText("先检查现有认证模块和路由结构。")).toBeInTheDocument();

    // Expand turn #2 to check tool badge has no emoji
    fireEvent.click(screen.getByRole("button", { name: /#2/ }));
    expect(screen.getByText("read_file")).toBeInTheDocument();
    expect(container.textContent).not.toContain("🔧");
    expect(container.textContent).not.toContain("💭");

    // Switch to Events tab and filter Alerts
    const eventsTab = screen.getByRole("tab", { name: /事件明细/ });
    fireEvent.click(eventsTab);
    expect(eventsTab).toHaveAttribute("aria-selected", "true");
    expect(screen.getByText("LLM 失败")).toBeInTheDocument();
    expect(screen.getByText("Rate limit exceeded (429)")).toBeInTheDocument();

    const alertEventFilter = screen.getByRole("button", { name: /^告警\s*1$/ });
    fireEvent.click(alertEventFilter);
    expect(screen.getByText("LLM 失败")).toBeInTheDocument();
    expect(screen.queryByText("对话完成")).not.toBeInTheDocument();
  });

  it("surfaces health alert state and empty state cleanly", async () => {
    useAppStore.setState({
      agentHealth: {
        "ag-err": {
          health: "error",
          message: "API key invalid",
          at: Date.now(),
          projectId: "proj-1",
        },
      },
    });
    vi.mocked(api.getAgentTraces).mockResolvedValue({ turns: [], events: [] });

    render(<MonitorPanel agentId="ag-err" />);

    expect(await screen.findByText("运行异常")).toBeInTheDocument();
    expect(screen.getByText(/API key invalid/)).toBeInTheDocument();
    expect(screen.getByText("暂无对话轮次数据")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "刷新检查" })).toBeInTheDocument();
  });
});
