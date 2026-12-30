import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { AgentRuntimeSignals, OrgNodeData } from "./layout";
import { OrgGraphView } from "./OrgGraphView";
import { OrgPodView } from "./OrgPodView";
import {
  ORG_VIEW_PANEL_IDS,
  ORG_VIEW_TAB_IDS,
  OrgViewSwitch,
} from "./OrgViewSwitch";
import OrgRail from "../OrgRail";
import OrgTree from "../OrgTree";
import { useAppStore } from "../../store";

const mockGetOrgTree = vi.fn();
const mockOpenAgentChat = vi.fn();

vi.mock("../../api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../../api")>();
  return {
    ...actual,
    getOrgTree: (...args: unknown[]) => mockGetOrgTree(...args),
    getCommunications: vi.fn().mockResolvedValue([]),
    getProjectPendingApprovals: vi.fn().mockResolvedValue({}),
    getUserPings: vi.fn().mockResolvedValue([]),
    getProjectAlarms: vi.fn().mockResolvedValue({
      alarms: [],
      currentGameSeconds: 0,
      realTimestamp: Date.now(),
    }),
  };
});

vi.mock("../../navigation/commands", () => ({
  openAgentChat: (...args: unknown[]) => mockOpenAgentChat(...args),
}));

// jsdom does not implement ResizeObserver
class ResizeObserverStub {
  observe() {}
  unobserve() {}
  disconnect() {}
}
if (typeof globalThis.ResizeObserver === "undefined") {
  globalThis.ResizeObserver = ResizeObserverStub as unknown as typeof ResizeObserver;
}

const SAMPLE_ROOTS: OrgNodeData[] = [
  {
    id: "ceo",
    name: "归零",
    role: "ceo",
    position: "CEO",
    status: "active",
    children: [
      {
        id: "fe",
        name: "青梧",
        role: "manager",
        position: "前端经理",
        status: "active",
        children: [
          {
            id: "dev1",
            name: "织云",
            role: "developer",
            position: "前端开发",
            status: "active",
          },
          {
            id: "dev2",
            name: "叠嶂",
            role: "developer",
            position: "交互工程师",
            status: "active",
          },
        ],
      },
    ],
  },
];

function makeSignals(
  overrides: Record<string, Partial<AgentRuntimeSignals>> = {},
): (node: OrgNodeData) => AgentRuntimeSignals {
  return (node) => ({
    healthError: null,
    isProcessing: false,
    disposition: null,
    live: undefined,
    pendingCount: 0,
    hasUserPing: false,
    ...overrides[node.id],
  });
}

describe("OrgViewSwitch WAI-ARIA tabs", () => {
  it("exposes tablist/tab semantics, roving tabIndex, and Arrow/Home/End navigation", () => {
    const onChange = vi.fn();
    const { rerender } = render(
      <OrgViewSwitch viewMode="graph" onChange={onChange} />,
    );

    const tablist = screen.getByRole("tablist", { name: "组织视图切换" });
    expect(tablist).toBeInTheDocument();

    const graphTab = screen.getByRole("tab", { name: "架构图" });
    const podsTab = screen.getByRole("tab", { name: "分组" });

    expect(graphTab).toHaveAttribute("aria-selected", "true");
    expect(graphTab).toHaveAttribute("tabIndex", "0");
    expect(graphTab).toHaveAttribute("aria-controls", ORG_VIEW_PANEL_IDS.graph);

    expect(podsTab).toHaveAttribute("aria-selected", "false");
    expect(podsTab).toHaveAttribute("tabIndex", "-1");
    expect(podsTab).toHaveAttribute("aria-controls", ORG_VIEW_PANEL_IDS.pods);

    fireEvent.keyDown(graphTab, { key: "ArrowRight" });
    expect(onChange).toHaveBeenLastCalledWith("pods");

    rerender(<OrgViewSwitch viewMode="pods" onChange={onChange} />);
    expect(screen.getByRole("tab", { name: "分组" })).toHaveAttribute("tabIndex", "0");
    expect(screen.getByRole("tab", { name: "架构图" })).toHaveAttribute("tabIndex", "-1");

    fireEvent.keyDown(screen.getByRole("tab", { name: "分组" }), { key: "Home" });
    expect(onChange).toHaveBeenLastCalledWith("graph");

    fireEvent.keyDown(screen.getByRole("tab", { name: "架构图" }), { key: "End" });
    expect(onChange).toHaveBeenLastCalledWith("pods");
  });
});

describe("OrgGraphView keyboard operability & ARIA semantics", () => {
  it("renders focusable node buttons, sibling expand/approval buttons, and distinct zoom controls", () => {
    const onSelect = vi.fn();
    const onApproval = vi.fn();

    render(
      <OrgGraphView
        roots={SAMPLE_ROOTS}
        selectedProjectId="p1"
        selectedAgentId="fe"
        getSignals={makeSignals({
          fe: { isProcessing: true, pendingCount: 2 },
          dev2: { healthError: "HTTP 500" },
        })}
        agentAlarms={{}}
        onSelect={onSelect}
        onApproval={onApproval}
        viewMode="graph"
        onViewModeChange={vi.fn()}
      />,
    );

    // Tabpanel wired to OrgViewSwitch tab
    const panel = screen.getByRole("tabpanel");
    expect(panel).toHaveAttribute("id", ORG_VIEW_PANEL_IDS.graph);
    expect(panel).toHaveAttribute("aria-labelledby", ORG_VIEW_TAB_IDS.graph);

    // Every org node is a real focusable button with aria-pressed & rich label
    const feBtn = screen.getByRole("button", { name: /青梧，前端经理，状态：运行中/ });
    expect(feBtn).toHaveAttribute("aria-pressed", "true");
    expect(feBtn).toHaveAttribute("aria-current", "true");

    const ceoBtn = screen.getByRole("button", { name: /归零，CEO/ });
    expect(ceoBtn).toHaveAttribute("aria-pressed", "false");
    fireEvent.click(ceoBtn);
    expect(onSelect).toHaveBeenCalledWith("ceo");

    // No nested buttons inside node buttons
    expect(feBtn.querySelector("button")).toBeNull();

    // Expand/collapse button is an independent button with aria-expanded
    const toggleBtn = screen.getByRole("button", { name: "收起 青梧 的下属" });
    expect(toggleBtn).toHaveAttribute("aria-expanded", "true");
    onSelect.mockClear();
    fireEvent.click(toggleBtn);
    expect(onSelect).not.toHaveBeenCalled();
    expect(
      screen.getByRole("button", { name: "展开 青梧 的 2 名下属" }),
    ).toHaveAttribute("aria-expanded", "false");

    // Pending approval badge is a real button independent of node selection
    const approvalBtn = screen.getByRole("button", {
      name: "青梧 有 2 项待审批，点击处理",
    });
    fireEvent.click(approvalBtn);
    expect(onApproval).toHaveBeenCalledWith("fe");
    expect(onSelect).not.toHaveBeenCalled();

    // Zoom controls are distinct (no duplicate Fit buttons)
    expect(screen.getByRole("button", { name: "缩小画布" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /重置为 100%/ })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "放大画布" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "适应画布" })).toBeInTheDocument();

    // Status filter pills expose aria-pressed
    const allFilter = screen.getByRole("button", { name: /全部/ });
    expect(allFilter).toHaveAttribute("aria-pressed", "true");
  });
});

describe("OrgPodView keyboard operability & non-nested controls", () => {
  it("exposes native buttons without nesting, pod collapse ARIA, and status text labels", () => {
    const onSelect = vi.fn();
    const onApproval = vi.fn();

    render(
      <OrgPodView
        roots={SAMPLE_ROOTS}
        selectedAgentId="dev1"
        getSignals={makeSignals({
          ceo: { disposition: "waiting_human", pendingCount: 1 },
          dev1: { isProcessing: true },
        })}
        agentAlarms={{}}
        onSelect={onSelect}
        onApproval={onApproval}
        viewMode="pods"
        onViewModeChange={vi.fn()}
      />,
    );

    const panel = screen.getByRole("tabpanel");
    expect(panel).toHaveAttribute("id", ORG_VIEW_PANEL_IDS.pods);
    expect(panel).toHaveAttribute("aria-labelledby", ORG_VIEW_TAB_IDS.pods);

    // Commander button + independent approval button (not nested)
    const ceoBtn = screen.getByRole("button", { name: /归零，CEO，状态：等待你处理/ });
    expect(ceoBtn.querySelector("button")).toBeNull();
    const ceoApprovalBtn = screen.getByRole("button", {
      name: "归零 有 1 项待审批，点击处理",
    });
    fireEvent.click(ceoApprovalBtn);
    expect(onApproval).toHaveBeenCalledWith("ceo");
    expect(onSelect).not.toHaveBeenCalled();

    // Selected member button reflects aria-pressed & aria-current
    const dev1Btn = screen.getByRole("button", { name: /织云，前端开发，状态：运行中/ });
    expect(dev1Btn).toHaveAttribute("aria-pressed", "true");
    expect(dev1Btn).toHaveAttribute("aria-current", "true");

    // Non-color-only status text is visibly rendered inside the pod tabpanel
    expect(within(panel).getByText("待你处理")).toBeInTheDocument();
    expect(within(panel).getByText("运行中")).toBeInTheDocument();

    // Pod collapse control uses aria-expanded + aria-controls
    const collapseBtn = screen.getByRole("button", {
      name: "收起 青梧 的 2 名小组成员",
    });
    expect(collapseBtn).toHaveAttribute("aria-expanded", "true");
    expect(collapseBtn).toHaveAttribute("aria-controls", "org-pod-members-fe");

    fireEvent.click(collapseBtn);
    expect(
      screen.getByRole("button", { name: "展开 青梧 的 2 名小组成员" }),
    ).toHaveAttribute("aria-expanded", "false");
    expect(screen.getByText("已折叠 2 名成员")).toBeInTheDocument();
  });
});

describe("OrgRail collapsed navigation accessibility", () => {
  beforeEach(() => {
    mockGetOrgTree.mockReset();
    mockOpenAgentChat.mockReset();
    useAppStore.setState({
      selectedProjectId: "p1",
      orgTreeVersion: 1,
      selectedAgentId: "ceo",
      processingAgents: ["fe"],
      agentDispositions: {},
      agentHealth: {},
      pendingApprovals: { fe: [{ id: "a1" } as any] },
      userPingAgentIds: [],
      liveMap: {},
    });
  });

  it("renders accessible expand button and member buttons with full aria-labels", async () => {
    mockGetOrgTree.mockResolvedValue({ tree: SAMPLE_ROOTS });
    const onExpand = vi.fn();

    render(<OrgRail onExpand={onExpand} />);

    const expandBtn = screen.getByRole("button", { name: "展开组织图" });
    expect(expandBtn).toHaveAttribute("type", "button");
    fireEvent.click(expandBtn);
    expect(onExpand).toHaveBeenCalledTimes(1);

    expect(
      screen.getByRole("navigation", { name: "组织成员快速导航" }),
    ).toBeInTheDocument();

    const ceoBtn = await waitFor(() =>
      screen.getByRole("button", { name: /归零，CEO/ }),
    );
    expect(ceoBtn).toHaveAttribute("aria-pressed", "true");
    expect(ceoBtn).toHaveAttribute("aria-current", "true");

    const feBtn = screen.getByRole("button", {
      name: /青梧，前端经理，状态：运行中，1 项待审批/,
    });
    expect(feBtn).toHaveAttribute("aria-pressed", "false");
    fireEvent.click(feBtn);
    expect(useAppStore.getState().selectedAgentId).toBe("fe");
    expect(mockOpenAgentChat).toHaveBeenCalledWith("fe");
  });
});

describe("OrgTree view switching and meeting status semantics", () => {
  beforeEach(() => {
    mockGetOrgTree.mockReset();
    mockOpenAgentChat.mockReset();
    localStorage.removeItem("hw_org_view_mode_v2");
    useAppStore.setState({
      selectedProjectId: "p1",
      orgTreeVersion: 1,
      selectedAgentId: "ceo",
      processingAgents: [],
      agentDispositions: {},
      agentHealth: {},
      pendingApprovals: {},
      userPingAgentIds: [],
      liveMap: {},
      activeMeeting: {
        id: "m1",
        projectId: "p1",
        status: "collecting",
        title: "架构评审",
        topicIndex: 0,
        roundIndex: 2,
      } as any,
    });
  });

  it("switches from Graph to Pods via keyboard ArrowRight and announces meeting status", async () => {
    mockGetOrgTree.mockResolvedValue({ tree: SAMPLE_ROOTS });
    render(<OrgTree />);

    const graphTab = await waitFor(() =>
      screen.getByRole("tab", { name: "架构图" }),
    );
    expect(graphTab).toHaveAttribute("aria-selected", "true");

    const meetingBadge = screen.getByTestId("org-meeting-badge");
    expect(meetingBadge).toHaveAttribute("role", "status");
    expect(meetingBadge).toHaveTextContent("开会中");
    expect(meetingBadge).toHaveTextContent("架构评审");

    fireEvent.keyDown(graphTab, { key: "ArrowRight" });
    expect(screen.getByRole("tab", { name: "分组" })).toHaveAttribute(
      "aria-selected",
      "true",
    );
    expect(screen.getByRole("tabpanel")).toHaveAttribute(
      "id",
      ORG_VIEW_PANEL_IDS.pods,
    );
  });
});
