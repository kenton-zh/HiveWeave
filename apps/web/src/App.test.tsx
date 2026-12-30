import type { ReactNode } from "react";
import { render, screen, fireEvent, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

// Mock child heavy panels and network calls so App shell behaviors test deterministically
const restartBackendMock = vi.fn();
const restartFrontendMock = vi.fn();
const updateProjectMock = vi.fn();
const getProjectsMock = vi.fn();
const getSettingsMock = vi.fn();
const getProjectGameTimeMock = vi.fn();

vi.mock("react-resizable-panels", () => ({
  PanelGroup: ({ children, className }: { children: ReactNode; className?: string }) => (
    <div className={className}>{children}</div>
  ),
  Panel: ({ children, className }: { children: ReactNode; className?: string }) => (
    <div className={className}>{children}</div>
  ),
  PanelResizeHandle: ({ className }: { className?: string }) => <div className={className} />,
}));

vi.mock("./api", () => ({
  getProjects: (...args: unknown[]) => getProjectsMock(...args),
  createProject: vi.fn(),
  deleteProject: vi.fn(),
  leaveAgentChannel: vi.fn(),
  subscribeAgentStatus: vi.fn(() => new AbortController()),
  getSettings: (...args: unknown[]) => getSettingsMock(...args),
  updateSettings: vi.fn(async () => ({})),
  initApiKeyFromStorage: vi.fn(),
  restartBackend: (...args: unknown[]) => restartBackendMock(...args),
  restartFrontend: (...args: unknown[]) => restartFrontendMock(...args),
  updateProject: (...args: unknown[]) => updateProjectMock(...args),
  getSocket: vi.fn(() => ({ onOpen: vi.fn(), establishedConnections: 1 })),
  getProjectGameTime: (...args: unknown[]) => getProjectGameTimeMock(...args),
  activateProject: vi.fn(),
  deactivateProject: vi.fn(),
}));

vi.mock("./hooks/useLiveStatusPoll", () => ({
  useLiveStatusPoll: vi.fn(),
}));

vi.mock("./hooks/useMediaQuery", () => ({
  useMediaQuery: vi.fn(() => false),
}));

vi.mock("./components/OrgTree", () => ({
  default: () => <div data-testid="mock-org-tree">OrgTree</div>,
}));
vi.mock("./components/OrgRail", () => ({
  default: () => <div data-testid="mock-org-rail">OrgRail</div>,
}));
vi.mock("./components/ChatPanel", () => ({
  default: ({ hidden }: { hidden?: boolean }) => (
    <div data-testid="mock-chat-panel" hidden={hidden}>ChatPanel</div>
  ),
}));
vi.mock("./components/TokenUsagePanel", () => ({
  default: () => <div data-testid="mock-token-panel">TokenUsagePanel</div>,
}));
vi.mock("./components/AssistantBall", () => ({
  default: () => null,
}));
vi.mock("./components/pending/PendingPanel", () => ({
  default: () => null,
}));
vi.mock("./components/Toast", () => ({
  default: () => null,
}));
vi.mock("./components/GoalsPanel", () => ({
  default: () => <div data-testid="mock-goals-panel">GoalsPanel</div>,
}));
vi.mock("./components/DebugPanel", () => ({
  default: () => <div data-testid="mock-debug-panel">DebugPanel</div>,
}));
vi.mock("./components/QuestionDialog", () => ({
  default: () => null,
}));

import App from "./App";
import { useAppStore } from "./store";

const PROJECTS = [
  { id: "p-1", name: "阿尔法项目", isStarted: true, createdAt: 1 },
  { id: "p-2", name: "贝塔项目", isStarted: false, createdAt: 2 },
];

describe("App 主工作台外壳（顶栏分层 / 页签无障碍 / 切换与重启护栏 / 项目设置）", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    getProjectsMock.mockResolvedValue(PROJECTS);
    getSettingsMock.mockResolvedValue({});
    getProjectGameTimeMock.mockResolvedValue({ formatted: "Day 1 09:30", gameSeconds: 120600 });
    restartBackendMock.mockResolvedValue(undefined);
    restartFrontendMock.mockResolvedValue(undefined);
    updateProjectMock.mockResolvedValue({});

    useAppStore.setState({
      projects: PROJECTS,
      selectedProjectId: "p-1",
      selectedAgentId: "agent-ceo",
      selectedTaskId: null,
      activeView: "tree",
      rightPanelTab: "chat",
      processingAgents: [],
      chatSessions: {},
      toasts: [],
    });
  });

  it("顶栏归拢「设置」菜单与「高级与维护」溢出菜单；重启后端走 ConfirmDialog 而非原生 confirm", async () => {
    const confirmSpy = vi.spyOn(window, "confirm");
    render(<App />);

    // 设置菜单聚合：模型配置 / API Key / 系统与 MCP / 当前项目设置
    const settingsBtn = screen.getByTestId("settings-menu-trigger");
    fireEvent.click(settingsBtn);
    expect(screen.getByTestId("settings-menu")).toBeInTheDocument();
    expect(screen.getByTestId("menu-model-config")).toBeInTheDocument();
    expect(screen.getByTestId("menu-api-key")).toBeInTheDocument();
    expect(screen.getByTestId("menu-mcp-settings")).toBeInTheDocument();
    expect(screen.getByTestId("menu-project-settings")).toBeInTheDocument();

    // 打开高级菜单自动关闭设置菜单
    const advBtn = screen.getByTestId("advanced-menu-trigger");
    fireEvent.click(advBtn);
    expect(screen.queryByTestId("settings-menu")).not.toBeInTheDocument();
    expect(screen.getByTestId("advanced-menu")).toBeInTheDocument();

    // 点击「重启后端服务」→ 弹出 ConfirmDialog（不调用原生 window.confirm）
    fireEvent.click(screen.getByTestId("menu-restart-backend"));
    expect(confirmSpy).not.toHaveBeenCalled();

    const dialog = await screen.findByRole("dialog", { name: "重启后端服务" });
    expect(dialog).toHaveAttribute("aria-modal", "true");
    // 确认按钮触发后端重启
    fireEvent.click(screen.getByRole("button", { name: "确认重启" }));
    await waitFor(() => expect(restartBackendMock).toHaveBeenCalledTimes(1));
    confirmSpy.mockRestore();
  });

  it("右栏页签按成员/项目分组且移除平铺「调试」，可从高级菜单开关调试视图", async () => {
    render(<App />);

    const rightTablist = screen.getByRole("tablist", { name: "工作面板页签" });
    const tabs = Array.from(rightTablist.querySelectorAll('[role="tab"]')).map((el) =>
      el.textContent?.trim(),
    );
    // 成员页签在前，项目目标在后，不再包含「调试」
    expect(tabs).toEqual(["对话", "详情", "日志", "监控", "目标"]);

    // 键盘方向键切换右栏页签
    const chatTab = screen.getByRole("tab", { name: "对话" });
    chatTab.focus();
    fireEvent.keyDown(chatTab, { key: "End" });
    expect(screen.getByRole("tab", { name: "目标" })).toHaveAttribute("aria-selected", "true");

    // 从高级菜单打开调试视图，右栏显示上下文退出栏
    fireEvent.click(screen.getByTestId("advanced-menu-trigger"));
    fireEvent.click(screen.getByTestId("menu-debug-toggle"));
    expect(await screen.findByTestId("debug-mode-indicator")).toBeInTheDocument();
    expect(await screen.findByTestId("mock-debug-panel")).toBeInTheDocument();

    // 点「退出」回到之前的目标页签
    fireEvent.click(screen.getByRole("button", { name: "退出调试视图" }));
    expect(screen.queryByTestId("debug-mode-indicator")).not.toBeInTheDocument();
    expect(screen.getByRole("tab", { name: "目标" })).toHaveAttribute("aria-selected", "true");
  });

  it("成员运行中切换项目时弹出温和确认护栏，取消保留当前项目，确认后切换", async () => {
    useAppStore.setState({ processingAgents: ["agent-ceo"] });
    render(<App />);

    fireEvent.click(screen.getByTestId("project-trigger"));
    fireEvent.click(screen.getByRole("menuitem", { name: /贝塔项目/ }));

    const dialog = await screen.findByRole("dialog", { name: "切换项目" });
    expect(dialog).toHaveTextContent("1 位成员正在运行中");
    // 点「留在这里」不切换
    fireEvent.click(screen.getByRole("button", { name: "留在这里" }));
    expect(useAppStore.getState().selectedProjectId).toBe("p-1");

    // 再次切换并确认
    fireEvent.click(screen.getByTestId("project-trigger"));
    fireEvent.click(screen.getByRole("menuitem", { name: /贝塔项目/ }));
    await screen.findByRole("dialog", { name: "切换项目" });
    fireEvent.click(screen.getByRole("button", { name: "确认切换" }));
    expect(useAppStore.getState().selectedProjectId).toBe("p-2");
  });

  it("项目设置弹窗具备完整 dialog 语义、表单 label 关联、沙箱风险提示与 Escape 关闭", async () => {
    render(<App />);

    fireEvent.click(screen.getByTestId("settings-menu-trigger"));
    fireEvent.click(screen.getByTestId("menu-project-settings"));

    const dialog = await screen.findByRole("dialog", { name: "项目目录与权限设置" });
    expect(dialog).toHaveAttribute("aria-modal", "true");
    expect(screen.getByLabelText("只读参考目录")).toBeInTheDocument();
    expect(screen.getByLabelText("附加可写目录")).toBeInTheDocument();

    const sandboxSelect = screen.getByLabelText("目录访问策略（沙箱模式）");
    fireEvent.change(sandboxSelect, { target: { value: "danger-full-access" } });
    expect(screen.getByRole("status")).toHaveTextContent(/请仅在完全信任的工作区使用/);

    fireEvent.keyDown(window, { key: "Escape" });
    expect(screen.queryByRole("dialog", { name: "项目目录与权限设置" })).not.toBeInTheDocument();
  });
});
