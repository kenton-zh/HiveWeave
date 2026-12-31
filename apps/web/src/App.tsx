import { SkeletonList, OfficeSkeleton } from "./components/Skeleton";
import { useState, useRef, useEffect, useCallback, useId, Suspense } from "react";
import { flushSync } from "react-dom";
import { Panel, PanelGroup, PanelResizeHandle, type ImperativePanelHandle } from "react-resizable-panels";
import OrgTree from "./components/OrgTree";
import OrgRail from "./components/OrgRail";
import ChatPanel from "./components/ChatPanel";
import ProjectTimeBadge from "./components/ProjectTimeBadge";
import ToastContainer from "./components/Toast";
import TokenUsagePanel from "./components/TokenUsagePanel";
import ErrorBoundary from "./components/ErrorBoundary";
import { useLiveStatusPoll } from "./hooks/useLiveStatusPoll";
import AssistantBall from "./components/AssistantBall";
import PendingPanel from "./components/pending/PendingPanel";
import { lazyRetry, resolveLeftPanel, OFFICE_UI_ENABLED } from "./mainPanel";

// 办公室关闭时 OfficeWorkspace 永不渲染 ⇒ 其 chunk（gamewindow/OfficeView/pixi.js
// ~1MB）不进主流程；开启时才按需拉取。PendingPanel 静态引入（顶栏徽标常驻所需）。
const OfficeWorkspace = lazyRetry(() => import("./components/OfficeWorkspace"));

// Lazy-loaded: only fetched when the user navigates to them.
// OfficeView alone pulls in pixi.js (~1MB); dialogs are interaction-only.
// TokenUsagePanel is small — static import. A rejected React.lazy() promise
// stays rejected for the session, which is the stuck English "Loading..." on Token.
const WorkLogPanel = lazyRetry(() => import("./components/WorkLogPanel"));
const AgentDetailPanel = lazyRetry(() => import("./components/AgentDetailPanel"));
const MonitorPanel = lazyRetry(() => import("./components/MonitorPanel"));
const DebugPanel = lazyRetry(() => import("./components/DebugPanel"));
const FolderPicker = lazyRetry(() => import("./components/FolderPicker"));
const OfficeView = lazyRetry(() => import("./components/OfficeView"));
const ModelConfigPage = lazyRetry(() => import("./components/ModelConfigPage"));
const ApiKeyDialog = lazyRetry(() => import("./components/ApiKeyDialog"));
const SettingsPanel = lazyRetry(() => import("./components/SettingsPanel"));
const GoalsPanel = lazyRetry(() => import("./components/GoalsPanel"));
const QuestionDialog = lazyRetry(() => import("./components/QuestionDialog"));
const NewProjectDialog = lazyRetry(() => import("./components/NewProjectDialog"));
const TimelineView = lazyRetry(() => import("./components/timeline/TimelineView"));
const WorkFlowView = lazyRetry(() => import("./components/flow/WorkFlowView"));
const TaskTimelinePanel = lazyRetry(() => import("./components/timeline/TaskTimelinePanel"));
import { useAppStore } from "./store";
import { getProjects, createProject, deleteProject, leaveAgentChannel, subscribeAgentStatus, getSettings, updateSettings, initApiKeyFromStorage, restartBackend, restartFrontend, updateProject, getSocket } from "./api";
import ProjectRunControls from "./components/ProjectRunControls";
import EmptyState from "./components/EmptyState";
import ConfirmDialog from "./components/ConfirmDialog";
import { SegmentItem, SegmentTabList } from "./components/SegmentTabs";
import { HeaderMenu, HeaderMenuItem, HeaderMenuSection } from "./components/HeaderMenu";
import Modal from "./components/Modal";
import { isImeComposing } from "./lib/ime";
import { useMediaQuery } from "./hooks/useMediaQuery";
import {
  AlertTriangle,
  ChevronDown,
  ClipboardCheck,
  FolderCog,
  FolderKanban,
  FolderPlus,
  KeyRound,
  MoreHorizontal,
  PanelLeftClose,
  Plug,
  Plus,
  RefreshCw,
  RotateCw,
  Settings,
  SlidersHorizontal,
  Terminal,
  Trash2,
  UserRound,
  Users,
  X,
} from "lucide-react";
import type { DeleteProjectResponse, Project } from "./api";

type NonDebugRightTab = "chat" | "agent" | "logs" | "goals" | "monitor" | "task";

function App() {
  const selectedAgentId = useAppStore((s) => s.selectedAgentId);
  const setSelectedAgent = useAppStore((s) => s.setSelectedAgent);
  const clearChatSessions = useAppStore((s) => s.clearChatSessions);
  const refreshOrgTree = useAppStore((s) => s.refreshOrgTree);
  const userName = useAppStore((s) => s.userName);
  const setUserName = useAppStore((s) => s.setUserName);
  const projects = useAppStore((s) => s.projects);
  const setProjects = useAppStore((s) => s.setProjects);
  const selectedProjectId = useAppStore((s) => s.selectedProjectId);
  const setSelectedProjectId = useAppStore((s) => s.setSelectedProjectId);
  // per-agent 活动相位轮询（App 根挂载一次；OrgTree 徽章 + ChatPanel 头部共用）
  useLiveStatusPoll(selectedProjectId);
  const socketReconnectVersion = useAppStore((s) => s.socketReconnectVersion);
  const activeView = useAppStore((s) => s.activeView);
  const setActiveView = useAppStore((s) => s.setActiveView);

  /** 左栏视图切换 —— 走 View Transitions（same-document-transitions）。
   *  flushSync 保证 startViewTransition 快照前 DOM 已更新；不支持该 API 的浏览器直接 setState。 */
  const switchView = useCallback(
    (view: "tree" | "flow" | "office" | "timeline" | "token") => {
      const apply = () => setActiveView(view);
      if (typeof document.startViewTransition !== "function") {
        apply();
        return;
      }
      const transition = document.startViewTransition(() => {
        flushSync(apply);
      });
      transition.ready.catch(() => {});
      transition.finished.catch(() => {});
      transition.updateCallbackDone.catch(() => {});
    },
    [setActiveView],
  );
  const rightPanelTab = useAppStore((s) => s.rightPanelTab);
  // 主界面形态：office = 办公室主界面（ADR-011 §D2）｜ workbench = 两栏工作台（组织图 + 对话/详情）。
  // OFFICE_UI_ENABLED=false（办公室暂时关闭）⇒ 强制 workbench，右下角无切换入口。
  const [workspaceMode, setWorkspaceMode] = useState<"office" | "workbench">(
    OFFICE_UI_ENABLED ? "office" : "workbench"
  );
  // ≤767px：两栏改上下堆叠（组织图在上、对话/详情在下），避免左栏被压到不可用宽度
  const isNarrow = useMediaQuery("(max-width: 767px)");
  // 顶栏「待我处理」抽屉（办公室关闭后由工作台承接，计数徽标 + 面板开合）
  const [pendingOpen, setPendingOpen] = useState(false);
  const [pendingTotal, setPendingTotal] = useState(0);
  const setRightPanelTab = useAppStore((s) => s.setRightPanelTab);
  const selectedTaskId = useAppStore((s) => s.selectedTaskId);

  const setProcessingAgents = useAppStore((s) => s.setProcessingAgents);
  const updateProcessingAgent = useAppStore((s) => s.updateProcessingAgent);
  const showToast = useAppStore((s) => s.showToast);

  const [editingName, setEditingName] = useState(false);
  const [nameDraft, setNameDraft] = useState(userName);
  const nameInputRef = useRef<HTMLInputElement>(null);

  // Header menus & dialog states
  const [showProjectMenu, setShowProjectMenu] = useState(false);
  const [showSettingsMenu, setShowSettingsMenu] = useState(false);
  const [showAdvancedMenu, setShowAdvancedMenu] = useState(false);
  const [showFolderPicker, setShowFolderPicker] = useState(false);
  const [folderPickerInitialPath] = useState<string | undefined>(() => {
    if (typeof window === "undefined") return undefined;
    const params = new URLSearchParams(window.location.search);
    return params.get("folderPath") ?? undefined;
  });
  const [showModelConfig, setShowModelConfig] = useState(false);
  const [showApiKeyDialog, setShowApiKeyDialog] = useState(false);
  const [showMcpPanel, setShowMcpPanel] = useState(false);
  const [showNewProjectDialog, setShowNewProjectDialog] = useState(false);
  const [newProjectCEO, setNewProjectCEO] = useState<string | null>(null);
  const [confirmDelete, setConfirmDelete] = useState<{ id: string; name: string } | null>(null);
  const [confirmRestart, setConfirmRestart] = useState<"backend" | "frontend" | null>(null);
  const [confirmSwitchProject, setConfirmSwitchProject] = useState<{
    id: string;
    name: string;
    activeAgentCount: number;
    hasStreaming: boolean;
  } | null>(null);

  // 项目设置 —— 外部只读参考目录 / 附加可写目录 / 沙箱策略
  const [showProjectSettings, setShowProjectSettings] = useState(false);
  const [readDirsDraft, setReadDirsDraft] = useState("");
  const [savingReadDirs, setSavingReadDirs] = useState(false);
  const [writableDirsDraft, setWritableDirsDraft] = useState("");
  const [sandboxModeDraft, setSandboxModeDraft] = useState("");
  const [projectSettingsError, setProjectSettingsError] = useState<string | null>(null);

  const projectMenuRef = useRef<HTMLDivElement>(null);
  const projectTriggerRef = useRef<HTMLButtonElement>(null);
  const projectListRef = useRef<HTMLDivElement>(null);
  const settingsTriggerRef = useRef<HTMLButtonElement>(null);
  const advancedTriggerRef = useRef<HTMLButtonElement>(null);
  const lastNonDebugTabRef = useRef<NonDebugRightTab>("chat");

  const projectMenuId = useId();
  const projectSettingsTitleId = useId();
  const projectSettingsDescId = useId();
  const readDirsFieldId = useId();
  const writableDirsFieldId = useId();
  const sandboxModeFieldId = useId();

  const [deletingProjectId, setDeletingProjectId] = useState<string | null>(null);
  const [queuedDeleteIds, setQueuedDeleteIds] = useState<string[]>([]);
  const deleteQueueRef = useRef<Array<{ id: string; name: string }>>([]);
  const deleteRunningRef = useRef(false);

  // 记录最近一次非调试页签，退出调试视图时平滑回到原位置
  useEffect(() => {
    if (rightPanelTab !== "debug") {
      lastNonDebugTabRef.current = rightPanelTab;
    }
  }, [rightPanelTab]);

  // Restore API key from localStorage on mount
  useEffect(() => {
    initApiKeyFromStorage();
  }, []);

  // Load projects on mount
  useEffect(() => {
    async function load() {
      try {
        deleteQueueRef.current = [];
        deleteRunningRef.current = false;
        setDeletingProjectId(null);
        setQueuedDeleteIds([]);

        const list = await getProjects();
        setProjects(list);
        const current = useAppStore.getState().selectedProjectId;
        if (list.length === 0) {
          setSelectedProjectId(null);
          setSelectedAgent(null);
        } else {
          const exists = current && list.some((p) => p.id === current);
          if (!exists) {
            setSelectedProjectId(list[0].id);
          }
        }
      } catch (err) {
        console.error("Failed to load projects:", err);
      }
    }
    void load();
  }, [setProjects, setSelectedAgent, setSelectedProjectId]);

  // WebSocket 重连后重新获取项目列表（同步 isStarted 等状态）
  useEffect(() => {
    if (socketReconnectVersion === 0) return; // 跳过初始值
    getProjects().then(setProjects).catch(() => {});
  }, [socketReconnectVersion, setProjects]);

  // Close project menu on outside click or Escape
  useEffect(() => {
    if (!showProjectMenu) return;
    function handleClick(e: MouseEvent) {
      if (projectMenuRef.current && !projectMenuRef.current.contains(e.target as Node)) {
        setShowProjectMenu(false);
      }
    }
    function handleKeyDown(e: KeyboardEvent) {
      if (e.key === "Escape") {
        e.preventDefault();
        setShowProjectMenu(false);
        projectTriggerRef.current?.focus();
      }
    }
    document.addEventListener("mousedown", handleClick);
    document.addEventListener("keydown", handleKeyDown);
    return () => {
      document.removeEventListener("mousedown", handleClick);
      document.removeEventListener("keydown", handleKeyDown);
    };
  }, [showProjectMenu]);

  // Open the project menu with the selected project scrolled into view
  useEffect(() => {
    if (!showProjectMenu) return;
    const selected = projectListRef.current?.querySelector('[data-selected="true"]');
    if (selected && typeof selected.scrollIntoView === "function") {
      selected.scrollIntoView({ block: "nearest" });
    }
  }, [showProjectMenu]);

  useEffect(() => {
    if (!deletingProjectId && queuedDeleteIds.length === 0) return;
    const timer = window.setTimeout(() => {
      if (!deleteRunningRef.current) return;
      console.warn("[App] Delete UI state timed out — resetting");
      deleteQueueRef.current = [];
      deleteRunningRef.current = false;
      setDeletingProjectId(null);
      setQueuedDeleteIds([]);
    }, 125_000);
    return () => window.clearTimeout(timer);
  }, [deletingProjectId, queuedDeleteIds.length]);

  // WebSocket 重连信号 — socket 层无条件触发，不依赖 lobby 快照内容变化。
  useEffect(() => {
    const g = globalThis as any;
    if (g.__hw_socketReconnectHooked) return;
    let socket: ReturnType<typeof getSocket>;
    try {
      socket = getSocket();
    } catch {
      return; // 构造失败不置位，下次 effect 重试注册
    }
    g.__hw_socketReconnectHooked = true;
    // establishedConnections 在 open 回调前自增：首连=1，重连≥2。
    socket.onOpen(() => {
      if ((socket as any).establishedConnections > 1) {
        useAppStore.getState().bumpSocketReconnect();
      }
    });
  }, []);

  // Subscribe to real-time agent processing status
  useEffect(() => {
    let lastSnapshotKey = "";
    const controller = subscribeAgentStatus(
      (agentIds) => {
        const key = agentIds.slice().sort().join(",");
        if (key === lastSnapshotKey) return;
        lastSnapshotKey = key;
        setProcessingAgents(agentIds);
      },
      (agentId, processing, disposition) => {
        updateProcessingAgent(agentId, processing);
        if (disposition) {
          useAppStore.getState().setAgentDisposition(agentId, disposition);
        }
      },
      (event) => {
        useAppStore.getState().addActivity(event as any);
      },
      () => refreshOrgTree(),
      (projectId: string) => useAppStore.getState().bumpGoalsVersion(projectId),
      () => useAppStore.getState().bumpQuestionVersion(),
      (signal) => useAppStore.getState().notifyTaskEvent(signal.project_id, signal.task_id),
    );
    return () => controller.abort();
  }, [refreshOrgTree, setProcessingAgents, updateProcessingAgent]);

  useEffect(() => {
    getSettings().then((settings) => {
      if (settings.operatorName) {
        setUserName(settings.operatorName);
      }
    }).catch(() => {});
  }, [setUserName]);

  const currentProject = projects.find((p) => p.id === selectedProjectId);

  const closeAllHeaderOverlays = useCallback(() => {
    setShowProjectMenu(false);
    setShowSettingsMenu(false);
    setShowAdvancedMenu(false);
    setPendingOpen(false);
  }, []);

  // 打开项目设置 —— 编辑外部只读参考 / 附加可写目录 / 沙箱模式
  const openProjectSettings = () => {
    if (!currentProject) return;
    setReadDirsDraft((currentProject.additionalReadDirs ?? []).join(", "));
    setWritableDirsDraft((currentProject.additionalWritableDirs ?? []).join(", "));
    setSandboxModeDraft((currentProject.sandboxMode ?? "").trim());
    setProjectSettingsError(null);
    setShowProjectSettings(true);
    closeAllHeaderOverlays();
  };

  const saveProjectDirs = async () => {
    if (!selectedProjectId) return;
    setSavingReadDirs(true);
    setProjectSettingsError(null);
    try {
      const readDirs = readDirsDraft
        .split(/[,，\n]/)
        .map((d) => d.trim())
        .filter(Boolean);
      const writableDirs = writableDirsDraft
        .split(/[,，\n]/)
        .map((d) => d.trim())
        .filter(Boolean);
      await updateProject(selectedProjectId, {
        additionalReadDirs: readDirs,
        additionalWritableDirs: writableDirs,
        sandboxMode: sandboxModeDraft.trim(),
      });
      const list = await getProjects();
      setProjects(list);
      setShowProjectSettings(false);
      showToast("项目目录与权限设置已保存", "success");
    } catch (err) {
      console.error("Save project dirs failed:", err);
      const msg = err instanceof Error ? err.message : "请检查路径格式或稍后重试";
      setProjectSettingsError(`保存失败：${msg}`);
      showToast("项目设置保存失败", "error");
    } finally {
      setSavingReadDirs(false);
    }
  };

  const performSwitchProject = useCallback(
    (id: string, targetName?: string) => {
      const st = useAppStore.getState();
      if (st.selectedAgentId) {
        try { leaveAgentChannel(st.selectedAgentId); } catch { /* noop */ }
      }
      useAppStore.setState({
        selectedProjectId: id,
        selectedAgentId: null,
        selectedTaskId: null,
        chatSessions: {},
        processingAgents: [],
        orgTreeVersion: st.orgTreeVersion + 1,
      });
      setRightPanelTab("chat");
      setShowProjectMenu(false);
      if (targetName) {
        showToast(`已切换到项目「${targetName}」`, "info");
      }
    },
    [setRightPanelTab, showToast],
  );

  const handleSwitchProject = (id: string) => {
    if (id === selectedProjectId) {
      setShowProjectMenu(false);
      return;
    }
    const st = useAppStore.getState();
    const target = st.projects.find((p) => p.id === id);
    const activeAgentCount = st.processingAgents.length;
    const hasStreaming = Object.values(st.chatSessions).some((msgs) =>
      msgs.some((m) => m.isStreaming),
    );
    if (activeAgentCount > 0 || hasStreaming) {
      setShowProjectMenu(false);
      setConfirmSwitchProject({
        id,
        name: target?.name ?? "目标项目",
        activeAgentCount,
        hasStreaming,
      });
      return;
    }
    performSwitchProject(id, target?.name);
  };

  const handleCreateProjectFromFolder = async (folderPath: string) => {
    const normalizedPath = folderPath.replace(/\\/g, "/");
    const existing = projects.find(
      (p) => p.workspacePath?.replace(/\\/g, "/") === normalizedPath
    );
    if (existing) {
      setSelectedProjectId(existing.id);
      setSelectedAgent(null);
      clearChatSessions();
      refreshOrgTree();
      setShowProjectMenu(false);
      showToast(`该目录已有项目「${existing.name}」，已切换到该项目`, "info");
      return;
    }

    const name = folderPath.split(/[\\/]/).filter(Boolean).pop() || "新建项目";
    try {
      const { project, mainAgentId, adopted } = await createProject(name, folderPath, undefined, undefined, "zh");
      const updated = await getProjects();
      setProjects(updated);
      setSelectedProjectId(project.id);
      clearChatSessions();
      refreshOrgTree();
      setShowProjectMenu(false);
      if (adopted) {
        showToast("该目录已含平台数据，已导入项目（团队与历史保留）", "success");
        setSelectedAgent(null);
        setNewProjectCEO(null);
      } else if (mainAgentId) {
        setNewProjectCEO(mainAgentId);
        setSelectedAgent(mainAgentId);
        setTimeout(() => {
          setShowNewProjectDialog(true);
        }, 500);
      }
    } catch (err) {
      console.error("Failed to create project:", err);
      const msg = err instanceof Error ? err.message : String(err);
      showToast(`创建项目失败：${msg}`, "error");
    }
  };

  const detachDeletedProject = (id: string, remaining: Project[]) => {
    const st = useAppStore.getState();
    if (st.selectedProjectId !== id) return;
    const next = remaining[0]?.id ?? null;
    if (st.selectedAgentId) {
      try { leaveAgentChannel(st.selectedAgentId); } catch { /* noop */ }
    }
    useAppStore.setState({
      selectedProjectId: next,
      selectedAgentId: null,
      selectedTaskId: null,
      chatSessions: {},
      processingAgents: [],
      orgTreeVersion: st.orgTreeVersion + 1,
      ...(st.rightPanelTab === "task" ? { rightPanelTab: "chat" as const } : {}),
    });
    setShowNewProjectDialog(false);
    setNewProjectCEO(null);
  };

  const showDeleteCleanupToasts = (result: DeleteProjectResponse | undefined) => {
    if (!result) return;
    const wc = result.workspaceCleanup;
    if (wc?.status === "skipped" && wc.reason === "shared") {
      const peers = wc.sharedWith?.length ? wc.sharedWith.join("、") : "其他项目";
      showToast(`工作区 .hiveweave 已保留（与 ${peers} 共享路径）`, "info");
    }
    if (wc?.status === "scheduled") {
      showToast("平台数据目录正在后台清理，请稍候", "info");
    }
    if (wc?.status === "failed") {
      const suffix = wc.pendingDir ? `：${wc.pendingDir}` : "";
      showToast(`工作区清理未完成${suffix}`, "error");
    }
    if (result.dbLeftover) {
      showToast("部分数据库文件可能仍残留在磁盘上", "error");
    }
    if (result.warning) {
      showToast(result.warning, "warning");
    }
  };

  const runDeleteQueue = async () => {
    if (deleteRunningRef.current) return;
    deleteRunningRef.current = true;
    try {
      while (deleteQueueRef.current.length > 0) {
        const item = deleteQueueRef.current.shift()!;
        setDeletingProjectId(item.id);
        try {
          const deleteResult = await deleteProject(item.id);
          showToast(`项目「${item.name}」已删除`, "success");
          showDeleteCleanupToasts(deleteResult);
        } catch (err) {
          const msg = err instanceof Error ? err.message : "未知错误";
          console.error("Failed to delete project:", err);
          if (msg.includes("404") || msg.toLowerCase().includes("abort")) {
            showToast(`项目「${item.name}」已删除`, "success");
          } else {
            showToast(`删除项目「${item.name}」失败：${msg}`, "error");
          }
        }
        try {
          const updated = await getProjects();
          setProjects(updated);
          detachDeletedProject(item.id, updated);
        } catch (err) {
          console.error("Failed to refresh projects after delete:", err);
          detachDeletedProject(item.id, useAppStore.getState().projects);
        } finally {
          setQueuedDeleteIds((prev) => prev.filter((id) => id !== item.id));
        }
      }
    } finally {
      setDeletingProjectId(null);
      setQueuedDeleteIds([]);
      deleteRunningRef.current = false;
    }
  };

  const handleDeleteProject = (id: string) => {
    const currentProjects = useAppStore.getState().projects;
    const proj = currentProjects.find((p) => p.id === id);
    if (!proj) return;
    if (deleteQueueRef.current.some((item) => item.id === id)) return;
    setConfirmDelete({ id, name: proj.name });
    setShowProjectMenu(false);
  };

  const handleConfirmDelete = () => {
    if (!confirmDelete) return;
    const { id, name } = confirmDelete;
    setConfirmDelete(null);
    const currentProjects = useAppStore.getState().projects;
    const remaining = currentProjects.filter((p) => p.id !== id);
    setProjects(remaining);
    detachDeletedProject(id, remaining);

    deleteQueueRef.current.push({ id, name });
    setQueuedDeleteIds((prev) => [...prev, id]);
    void runDeleteQueue();
  };

  const startEditName = () => {
    setNameDraft(userName);
    setEditingName(true);
    setTimeout(() => nameInputRef.current?.focus(), 0);
  };

  const saveName = () => {
    const trimmed = nameDraft.trim();
    if (trimmed) {
      setUserName(trimmed);
      updateSettings({ operatorName: trimmed }).catch((err) => {
        console.warn("Failed to sync operator name to backend:", err);
      });
    }
    setEditingName(false);
  };

  const doRestart = async (target: "backend" | "frontend") => {
    try {
      if (target === "backend") {
        await restartBackend();
        showToast("后端服务正在重启，请稍候重连…", "info");
      } else {
        await restartFrontend();
        showToast("前端开发服务器正在重启…", "info");
      }
    } catch {
      showToast(target === "backend" ? "后端重启失败，请检查本地进程" : "前端重启失败，请检查本地进程", "error");
    }
  };

  const leftPanel = resolveLeftPanel(activeView, selectedProjectId);
  const leftActiveTabId =
    leftPanel === "token-empty" ? "hw-left-tab-token" : `hw-left-tab-${leftPanel}`;

  // ── 左栏折叠（组织图收成 OrgRail 窄条）────────────────
  const leftPanelRef = useRef<ImperativePanelHandle>(null);
  const [leftCollapsed, setLeftCollapsed] = useState(false);
  useEffect(() => {
    const p = leftPanelRef.current;
    if (p) setLeftCollapsed(p.isCollapsed());
  }, []);

  // 合并栏的 "chat" 页签只在选中成员时存在：无成员时残留的 chat tab 归一为 "goals"。
  const effectiveRightTab =
    rightPanelTab === "chat" && !selectedAgentId ? "goals" : rightPanelTab;

  const exitDebugTab = () => {
    const fallback = lastNonDebugTabRef.current;
    if (
      !selectedAgentId &&
      (fallback === "chat" || fallback === "agent" || fallback === "logs" || fallback === "monitor")
    ) {
      setRightPanelTab("goals");
      return;
    }
    if (fallback === "task" && !selectedTaskId) {
      setRightPanelTab(selectedAgentId ? "chat" : "goals");
      return;
    }
    setRightPanelTab(fallback);
  };

  const toggleDebugTab = () => {
    setShowAdvancedMenu(false);
    if (effectiveRightTab === "debug") {
      exitDebugTab();
    } else {
      setRightPanelTab("debug");
    }
  };

  // 合并栏详情面板块（agent/logs/monitor/debug；goals 与 task 在外层链处理）。
  const detailPanels = (
    <ErrorBoundary key={effectiveRightTab} label="右栏面板">
      <Suspense fallback={<SkeletonList rows={5} />}>
        {effectiveRightTab === "agent" && selectedAgentId && (
          <div key="panel-agent" className="hw-tab-in h-full">
            <AgentDetailPanel agentId={selectedAgentId} />
          </div>
        )}
        {effectiveRightTab === "monitor" && selectedAgentId && (
          <div key="panel-monitor" className="hw-tab-in h-full">
            <MonitorPanel agentId={selectedAgentId} />
          </div>
        )}
        {effectiveRightTab === "debug" && (
          <div key="panel-debug" className="hw-tab-in h-full">
            <DebugPanel />
          </div>
        )}
        {effectiveRightTab === "logs" && selectedAgentId && (
          <div key="panel-logs" className="hw-tab-in h-full">
            <WorkLogPanel agentId={selectedAgentId} />
          </div>
        )}
      </Suspense>
    </ErrorBoundary>
  );

  return (
    <div className="h-screen flex flex-col bg-g-bg-soft">
      {/* Top Bar — 品牌标识 + 当前组织与工作日时钟 ｜ 运行开关与待办 ｜ 设置与维护 */}
      <header className="h-14 border-b border-g-border flex items-center gap-2 sm:gap-3 px-3 sm:px-4 bg-white shrink-0 relative z-30">
        {/* Zone 1: Brand Emblem & Organization / Workday Cluster */}
        <div className="flex items-center gap-2 sm:gap-3 min-w-0">
          <div className="flex items-center gap-2 shrink-0 select-none">
            <div
              className="w-8 h-8 rounded-gm bg-gradient-to-br from-g-blue to-g-purple flex items-center justify-center shrink-0 shadow-gm-sm"
              aria-hidden="true"
            >
              <svg className="w-5 h-5 text-white" viewBox="0 0 24 24" fill="none">
                <path
                  d="M12 2.75L19.5 7.1V15.8L12 20.15L4.5 15.8V7.1L12 2.75Z"
                  stroke="currentColor"
                  strokeWidth="1.7"
                  strokeLinejoin="round"
                  opacity="0.92"
                />
                <path
                  d="M12 7.2V11.5M12 11.5L8.2 13.8M12 11.5L15.8 13.8"
                  stroke="currentColor"
                  strokeWidth="1.6"
                  strokeLinecap="round"
                />
                <circle cx="12" cy="7.2" r="1.5" fill="currentColor" />
                <circle cx="8.2" cy="13.8" r="1.5" fill="currentColor" />
                <circle cx="15.8" cy="13.8" r="1.5" fill="currentColor" />
              </svg>
            </div>
            <div className="hidden sm:flex flex-col leading-none">
              <h1 className="text-[14px] font-semibold text-g-fg tracking-tight">
                HiveWeave
              </h1>
              <span className="text-[10px] font-medium text-g-fg-3 tracking-wide mt-0.5">
                自治组织工作台
              </span>
            </div>
          </div>

          <span className="hidden sm:block h-5 w-px bg-g-border shrink-0" aria-hidden="true" />

          {/* Project Selector */}
          <div className="relative min-w-0" ref={projectMenuRef}>
            <button
              ref={projectTriggerRef}
              type="button"
              data-testid="project-trigger"
              aria-haspopup="menu"
              aria-expanded={showProjectMenu}
              aria-controls={showProjectMenu ? projectMenuId : undefined}
              aria-label={
                currentProject
                  ? `当前项目：${currentProject.name}，点击切换或管理项目`
                  : "选择或新建项目"
              }
              title={currentProject ? `切换项目（当前：${currentProject.name}）` : "选择或新建项目"}
              onClick={() => {
                const next = !showProjectMenu;
                closeAllHeaderOverlays();
                setShowProjectMenu(next);
              }}
              className={`inline-flex items-center gap-2 h-8 px-3 rounded-gm bg-white border transition-colors duration-gm-btn text-xs font-medium text-g-fg shadow-gm-sm hover:shadow-gm active:scale-[0.98] ${
                showProjectMenu
                  ? "border-g-blue/50 ring-2 ring-g-blue/15"
                  : "border-g-border hover:border-g-border-strong"
              }`}
            >
              {currentProject ? (
                <span
                  className={`w-2 h-2 rounded-full shrink-0 ${
                    currentProject.isStarted ? "bg-g-green-vivid" : "bg-g-fg-4"
                  }`}
                  aria-hidden="true"
                />
              ) : (
                <FolderKanban className="w-4 h-4 text-g-fg-3 shrink-0" aria-hidden="true" />
              )}
              <span className="max-w-[112px] md:max-w-[160px] truncate">
                {currentProject?.name || "选择项目"}
              </span>
              <ChevronDown
                className={`w-3.5 h-3.5 text-g-fg-3 shrink-0 transition-transform duration-gm-btn ${
                  showProjectMenu ? "rotate-180" : ""
                }`}
                aria-hidden="true"
              />
            </button>

            {(deletingProjectId || queuedDeleteIds.length > 0) && (
              <div
                role="status"
                aria-live="polite"
                className="absolute top-full left-0 mt-2 w-60 px-3 py-2 text-xs text-g-fg-2 bg-white border border-g-border rounded-gm shadow-gm-md z-50 animate-slide-down"
              >
                正在删除项目，请稍候…
                {queuedDeleteIds.length > 1 ? `（队列 ${queuedDeleteIds.length} 个）` : ""}
              </div>
            )}

            {showProjectMenu && (
              <div
                id={projectMenuId}
                role="menu"
                aria-label="项目列表"
                data-testid="project-menu"
                className="absolute top-full left-0 mt-2 w-64 max-h-[calc(100vh-5rem)] flex flex-col bg-white border border-g-border rounded-gmLg shadow-gm-pop z-50 p-1 animate-scale-in origin-top-left"
              >
                <div className="flex items-center justify-between px-3 py-1 text-[11px] font-medium text-g-fg-3 select-none">
                  <span>工作区项目</span>
                  <span className="font-mono tabular-nums">{projects.length}</span>
                </div>
                <div ref={projectListRef} className="overflow-y-auto min-h-0">
                  {projects.length === 0 ? (
                    <div className="px-3 py-4 text-xs text-g-fg-3 text-center">
                      暂无项目，点击下方新建
                    </div>
                  ) : (
                    projects.map((p) => {
                      const isSelected = p.id === selectedProjectId;
                      const isDeleting =
                        deletingProjectId === p.id || queuedDeleteIds.includes(p.id);
                      return (
                        <div
                          key={p.id}
                          data-selected={isSelected}
                          className={`flex items-center justify-between gap-2 px-2 py-1 rounded-gm transition-colors duration-gm-btn ${
                            isSelected ? "bg-g-blue-bg text-g-blue" : "text-g-fg hover:bg-g-bg-soft"
                          }`}
                        >
                          <button
                            type="button"
                            role="menuitem"
                            onClick={() => handleSwitchProject(p.id)}
                            className="flex-1 min-w-0 flex items-center gap-2 py-1 px-1 text-left text-xs font-medium rounded-gm"
                          >
                            <span
                              className={`w-2 h-2 rounded-full shrink-0 ${
                                p.isStarted ? "bg-g-green-vivid" : "bg-g-fg-4"
                              }`}
                              aria-hidden="true"
                            />
                            <span className="truncate flex-1">{p.name}</span>
                            <span
                              className={`text-[10px] px-2 py-0.5 rounded-gmSm whitespace-nowrap shrink-0 ${
                                p.isStarted
                                  ? "bg-g-green-bg text-g-green"
                                  : "bg-g-bg-muted text-g-fg-3"
                              }`}
                            >
                              {p.isStarted ? "上班中" : "已下班"}
                            </span>
                          </button>
                          <button
                            type="button"
                            disabled={isDeleting}
                            onClick={(e) => {
                              e.stopPropagation();
                              handleDeleteProject(p.id);
                            }}
                            aria-label={isDeleting ? `正在删除项目 ${p.name}` : `删除项目 ${p.name}`}
                            title={isDeleting ? "删除中…" : "删除项目"}
                            className="text-g-fg-3 hover:text-g-red hover:bg-g-red-bg rounded-gm p-1 transition-colors duration-gm-btn disabled:opacity-40 disabled:cursor-not-allowed shrink-0"
                          >
                            <Trash2 className="w-3.5 h-3.5" aria-hidden="true" />
                          </button>
                        </div>
                      );
                    })
                  )}
                </div>

                <div className="border-t border-g-border mt-1 pt-1 shrink-0">
                  {selectedProjectId && (
                    <button
                      type="button"
                      role="menuitem"
                      onClick={openProjectSettings}
                      className="w-full flex items-center gap-2 px-3 py-2 text-xs font-medium text-g-fg-2 hover:text-g-blue hover:bg-g-blue-bg/60 rounded-gm transition-colors duration-gm-btn"
                    >
                      <FolderCog className="w-4 h-4 shrink-0" aria-hidden="true" />
                      <span>项目目录与权限</span>
                    </button>
                  )}
                  <button
                    type="button"
                    role="menuitem"
                    onClick={() => {
                      setShowProjectMenu(false);
                      setShowFolderPicker(true);
                    }}
                    className="w-full flex items-center gap-2 px-3 py-2 text-xs font-medium text-g-fg-2 hover:text-g-blue hover:bg-g-blue-bg/60 rounded-gm transition-colors duration-gm-btn"
                  >
                    <Plus className="w-4 h-4 shrink-0" aria-hidden="true" />
                    <span>新建项目</span>
                  </button>
                </div>
              </div>
            )}
          </div>

          {/* Workday Simulated Clock */}
          <ProjectTimeBadge projectId={selectedProjectId} />
        </div>

        {/* Zone 2: Right Actions — Workday Controls | Settings & Maintenance | Operator */}
        <div className="ml-auto flex items-center gap-2 shrink-0">
          {/* 项目运行开关（FE-05/UX-06）：上班 / 下班核心工作日主操作 */}
          <ProjectRunControls />

          {/* 待我处理：工作台形态由顶栏承接（办公室形态走 OfficeWorkspace 自带 HUD 入口） */}
          {workspaceMode === "workbench" && (
            <div className="relative">
              <button
                type="button"
                data-testid="pending-trigger"
                aria-expanded={pendingOpen}
                aria-haspopup="dialog"
                aria-label={pendingTotal > 0 ? `待我处理（${pendingTotal} 项）` : "待我处理"}
                onClick={() => {
                  const next = !pendingOpen;
                  closeAllHeaderOverlays();
                  setPendingOpen(next);
                }}
                className={`inline-flex items-center gap-2 h-8 px-3 text-xs font-medium rounded-gm border transition-colors duration-gm-btn active:scale-[0.98] whitespace-nowrap ${
                  pendingOpen
                    ? "text-g-blue border-g-blue/40 bg-g-blue-bg shadow-gm-sm"
                    : "text-g-fg-2 bg-white border-g-border shadow-gm-sm hover:text-g-blue hover:border-g-blue/40 hover:shadow-gm"
                }`}
                title="查看等待你处理的提问、授权、验收与提醒"
              >
                <ClipboardCheck className="w-4 h-4 shrink-0" aria-hidden="true" />
                <span className="hidden lg:inline">待我处理</span>
                {pendingTotal > 0 && (
                  <span
                    data-testid="pending-hud-badge"
                    className="min-w-[1.1rem] px-1 py-px text-center text-[10px] leading-4 font-semibold font-mono tabular-nums rounded-full bg-g-red text-white"
                  >
                    {pendingTotal > 99 ? "99+" : pendingTotal}
                  </span>
                )}
              </button>
              <PendingPanel
                open={pendingOpen}
                onClose={() => setPendingOpen(false)}
                onTotalChange={setPendingTotal}
                overlayClassName="fixed right-3 top-[3.75rem] z-40 w-[380px] max-w-[calc(100vw-1.5rem)] max-h-[calc(100vh-4.75rem)]"
              />
            </div>
          )}

          <span className="h-5 w-px bg-g-border shrink-0" aria-hidden="true" />

          {/* Unified Labeled Settings Menu (模型配置 / API Key / 系统与 MCP / 项目设置) */}
          <HeaderMenu
            open={showSettingsMenu}
            onOpenChange={(next) => {
              if (next) closeAllHeaderOverlays();
              setShowSettingsMenu(next);
            }}
            triggerRef={settingsTriggerRef}
            menuLabel="配置与设置"
            menuTestId="settings-menu"
            trigger={(triggerProps) => (
              <button
                {...triggerProps}
                type="button"
                data-testid="settings-menu-trigger"
                aria-label="配置与设置"
                title="模型配置、API Key 与系统设置"
                className={`inline-flex items-center gap-2 h-8 px-3 text-xs font-medium rounded-gm border transition-colors duration-gm-btn active:scale-[0.98] whitespace-nowrap ${
                  showSettingsMenu
                    ? "text-g-blue border-g-blue/40 bg-g-blue-bg shadow-gm-sm"
                    : "text-g-fg-2 bg-white border-g-border shadow-gm-sm hover:text-g-blue hover:border-g-blue/40 hover:shadow-gm"
                }`}
              >
                <Settings className="w-4 h-4 shrink-0" aria-hidden="true" />
                <span className="hidden sm:inline">设置</span>
                <ChevronDown
                  className={`w-3.5 h-3.5 text-g-fg-3 shrink-0 transition-transform duration-gm-btn ${
                    showSettingsMenu ? "rotate-180" : ""
                  }`}
                  aria-hidden="true"
                />
              </button>
            )}
          >
            <HeaderMenuSection title="模型与接入">
              <HeaderMenuItem
                icon={<SlidersHorizontal />}
                label="模型配置"
                description="管理模型清单与角色层级路由"
                testId="menu-model-config"
                onClick={() => {
                  setShowSettingsMenu(false);
                  setShowModelConfig(true);
                }}
              />
              <HeaderMenuItem
                icon={<KeyRound />}
                label="API Key 管理"
                description="配置各模型提供商的访问密钥"
                testId="menu-api-key"
                onClick={() => {
                  setShowSettingsMenu(false);
                  setShowApiKeyDialog(true);
                }}
              />
            </HeaderMenuSection>
            <div className="border-t border-g-border my-1" role="separator" />
            <HeaderMenuSection title="运行与项目">
              <HeaderMenuItem
                icon={<Plug />}
                label="系统与 MCP 设置"
                description="无人值守模式与外部工具服务"
                testId="menu-mcp-settings"
                onClick={() => {
                  setShowSettingsMenu(false);
                  setShowMcpPanel(true);
                }}
              />
              {selectedProjectId && (
                <HeaderMenuItem
                  icon={<FolderCog />}
                  label="当前项目设置"
                  description="只读参考目录、可写目录与沙箱策略"
                  testId="menu-project-settings"
                  onClick={openProjectSettings}
                />
              )}
            </HeaderMenuSection>
          </HeaderMenu>

          {/* Secondary / Advanced Maintenance Overflow Menu (调试面板 / 重启服务) */}
          <HeaderMenu
            open={showAdvancedMenu}
            onOpenChange={(next) => {
              if (next) closeAllHeaderOverlays();
              setShowAdvancedMenu(next);
            }}
            triggerRef={advancedTriggerRef}
            menuLabel="高级与维护"
            menuTestId="advanced-menu"
            trigger={(triggerProps) => (
              <button
                {...triggerProps}
                type="button"
                data-testid="advanced-menu-trigger"
                aria-label="高级与维护"
                title="高级与维护（调试面板 / 重启服务）"
                className={`relative inline-flex items-center justify-center w-8 h-8 rounded-gm border transition-colors duration-gm-btn active:scale-[0.98] ${
                  showAdvancedMenu || effectiveRightTab === "debug"
                    ? "text-g-blue border-g-blue/40 bg-g-blue-bg"
                    : "text-g-fg-2 bg-white border-g-border hover:text-g-fg hover:border-g-border-strong"
                }`}
              >
                <MoreHorizontal className="w-4 h-4" aria-hidden="true" />
                {effectiveRightTab === "debug" && (
                  <span
                    className="absolute -top-0.5 -right-0.5 w-2 h-2 rounded-full bg-g-yellow ring-2 ring-white"
                    aria-hidden="true"
                  />
                )}
              </button>
            )}
          >
            <HeaderMenuSection title="开发诊断">
              <HeaderMenuItem
                icon={<Terminal />}
                label="调试面板"
                description="查看接口请求、WebSocket 事件与状态日志"
                active={effectiveRightTab === "debug"}
                badge={
                  effectiveRightTab === "debug" ? (
                    <span className="text-[10px] font-medium px-2 py-0.5 rounded-gmSm bg-g-blue text-white shrink-0">
                      已打开
                    </span>
                  ) : undefined
                }
                testId="menu-debug-toggle"
                onClick={toggleDebugTab}
              />
            </HeaderMenuSection>
            <div className="border-t border-g-border my-1" role="separator" />
            <HeaderMenuSection title="服务维护">
              <HeaderMenuItem
                icon={<RotateCw />}
                label="重启后端服务"
                description="重启后端 API 服务并自动重连"
                danger
                testId="menu-restart-backend"
                onClick={() => {
                  setShowAdvancedMenu(false);
                  setConfirmRestart("backend");
                }}
              />
              <HeaderMenuItem
                icon={<RefreshCw />}
                label="重启前端服务"
                description="重启本地前端开发服务器"
                danger
                testId="menu-restart-frontend"
                onClick={() => {
                  setShowAdvancedMenu(false);
                  setConfirmRestart("frontend");
                }}
              />
            </HeaderMenuSection>
          </HeaderMenu>

          {/* Editable Operator Name */}
          {editingName ? (
            <input
              ref={nameInputRef}
              aria-label="操作者名称"
              value={nameDraft}
              onChange={(e) => setNameDraft(e.target.value)}
              onKeyDown={(e) => {
                // IME 组合态下 Enter/Escape 属于输入法，不落业务动作
                if (isImeComposing(e)) return;
                if (e.key === "Enter") saveName();
                if (e.key === "Escape") setEditingName(false);
              }}
              onBlur={saveName}
              className="w-24 h-8 px-2 text-xs bg-white border border-g-blue rounded-gm text-g-fg focus:outline-none focus:ring-2 focus:ring-g-blue/25 transition-colors duration-gm-btn"
            />
          ) : (
            <button
              type="button"
              onClick={startEditName}
              aria-label={`操作者名称：${userName}，点击修改`}
              title="点击修改你的称呼"
              className="inline-flex items-center gap-2 h-8 px-2 text-xs font-medium text-g-fg-2 hover:text-g-fg hover:bg-g-bg-muted rounded-gm transition-colors duration-gm-btn active:scale-[0.98] whitespace-nowrap"
            >
              <UserRound className="w-4 h-4 text-g-fg-3 shrink-0" aria-hidden="true" />
              <span className="hidden sm:inline max-w-[72px] truncate">{userName}</span>
            </button>
          )}
        </div>
      </header>

      {/* 主界面形态：办公室（OFFICE_UI_ENABLED=true 时默认）/ 工作台（组织图 + Chat 两栏）。
          办公室暂时关闭（OFFICE_UI_ENABLED=false）⇒ 恒为工作台，OfficeWorkspace chunk
          不渲染、不加载（pixi.js ~1MB 不进主流程）。 */}
      {OFFICE_UI_ENABLED && workspaceMode === "office" ? (
        <Suspense fallback={<OfficeSkeleton />}>
          <OfficeWorkspace onExitToWorkbench={() => setWorkspaceMode("workbench")} />
        </Suspense>
      ) : (
      <>
      {/* Main Content — floating panels on a cool-neutral workbench */}
      <PanelGroup
        direction={isNarrow ? "vertical" : "horizontal"}
        autoSaveId={isNarrow ? "hw-main-columns-v" : "hw-main-columns-v2"}
        className="flex-1 overflow-hidden"
      >
        {/* Left Panel - Org Tree / Timeline / Token；collapsible：一键收成 OrgRail 窄条 */}
        <Panel
          id="left"
          ref={leftPanelRef}
          defaultSize={32}
          minSize={18}
          collapsible
          collapsedSize={3.5}
          onResize={(size) => setLeftCollapsed(size < 4)}
          className={`min-w-0 pt-3 pb-3 ${leftCollapsed ? "" : "pl-3"}`}
        >
        <div className="hw-cq h-full flex flex-col bg-white rounded-gmLg border border-g-border shadow-gm-sm overflow-hidden min-w-0">
          <div className={`px-3 py-2 border-b border-g-border bg-white flex items-center gap-2 ${leftCollapsed ? "hidden" : ""}`}>
            <SegmentTabList ariaLabel="左栏工作区视图">
              <SegmentItem
                id="hw-left-tab-tree"
                ariaControls="hw-left-tabpanel"
                active={leftPanel === "tree"}
                pillId="hw-seg-left"
                onClick={() => switchView("tree")}
              >
                组织图
              </SegmentItem>
              {OFFICE_UI_ENABLED && (
                <SegmentItem
                  id="hw-left-tab-office"
                  ariaControls="hw-left-tabpanel"
                  active={activeView === "office"}
                  pillId="hw-seg-left"
                  onClick={() => switchView("office")}
                >
                  办公室
                </SegmentItem>
              )}
              <SegmentItem
                id="hw-left-tab-flow"
                ariaControls="hw-left-tabpanel"
                active={activeView === "flow"}
                pillId="hw-seg-left"
                onClick={() => switchView("flow")}
              >
                流转
              </SegmentItem>
              <SegmentItem
                id="hw-left-tab-timeline"
                ariaControls="hw-left-tabpanel"
                active={activeView === "timeline"}
                pillId="hw-seg-left"
                onClick={() => switchView("timeline")}
              >
                时间线
              </SegmentItem>
              {selectedProjectId && (
                <SegmentItem
                  id="hw-left-tab-token"
                  ariaControls="hw-left-tabpanel"
                  active={activeView === "token"}
                  pillId="hw-seg-left"
                  onClick={() => switchView("token")}
                >
                  Token
                </SegmentItem>
              )}
            </SegmentTabList>

            {/* 宽容器下左栏保留一份便捷开关；≤640px 由 .hw-panel-run 自动隐藏（顶栏常驻） */}
            <div className="ml-auto flex items-center gap-2 shrink-0">
              <ProjectRunControls className="hw-panel-run shrink-0" />
              <button
                type="button"
                onClick={() => leftPanelRef.current?.collapse()}
                title="收起侧栏（组织图切换为窄条，可随时展开）"
                aria-label="收起侧栏"
                className="shrink-0 p-1 rounded-gm text-g-fg-3 hover:text-g-fg hover:bg-g-bg-muted transition-colors duration-gm-btn"
              >
                <PanelLeftClose className="w-4 h-4" aria-hidden="true" />
              </button>
            </div>
          </div>
          <div
            id="hw-left-tabpanel"
            role="tabpanel"
            aria-labelledby={leftActiveTabId}
            className={`flex-1 overflow-hidden bg-app-tint ${leftCollapsed ? "hidden" : ""}`}
          >
            <div key={activeView} className="hw-tab-in hw-vt-view h-full">
              {leftPanel === "tree" ? (
                <OrgTree />
              ) : leftPanel === "flow" ? (
                <ErrorBoundary label="任务流转">
                  <Suspense fallback={<SkeletonList rows={6} />}>
                    <WorkFlowView projectId={selectedProjectId} key={selectedProjectId} />
                  </Suspense>
                </ErrorBoundary>
              ) : leftPanel === "timeline" ? (
                <ErrorBoundary label="时间线">
                  <Suspense fallback={<SkeletonList rows={6} />}>
                    <TimelineView />
                  </Suspense>
                </ErrorBoundary>
              ) : leftPanel === "token" && selectedProjectId ? (
                <TokenUsagePanel key={selectedProjectId} projectId={selectedProjectId} />
              ) : leftPanel === "token-empty" ? (
                <EmptyState
                  icon={<FolderPlus />}
                  title="尚未选择项目"
                  description="请先新建或选择一个项目，即可查看该项目的 Token 用量统计。"
                  action={{
                    label: "新建项目",
                    onClick: () => setShowFolderPicker(true),
                    variant: "primary",
                  }}
                />
              ) : (
                <ErrorBoundary label="办公室">
                  <Suspense fallback={<OfficeSkeleton />}>
                    <OfficeView />
                  </Suspense>
                </ErrorBoundary>
              )}
            </div>
          </div>
          {/* 折叠态：窄条头像列表（页头/视图此时 display:none 保持挂载） */}
          {leftCollapsed && <OrgRail onExpand={() => leftPanelRef.current?.expand()} />}
        </div>
        </Panel>

        <PanelResizeHandle className="w-2 self-stretch my-3 rounded-gm transition-colors hover:bg-g-blue-bg/70 data-[resize-handle-state=drag]:bg-g-blue/30" />

        {/* Right Panel — 成员上下文页签（对话/详情/日志/监控）与项目级页签（目标/任务）分区呈现，
            调试面板收进顶栏「高级与维护」溢出菜单，避免 7 个平铺页签争抢注意力。 */}
        <Panel id="work" defaultSize={68} minSize={40} className="min-w-0 pt-3 pr-3 pb-3">
        <div className="hw-cq h-full flex flex-col bg-white rounded-gmLg border border-g-border shadow-gm-sm overflow-hidden min-w-0">
          {/* Tab bar */}
          <div className="px-3 py-2 border-b border-g-border bg-white flex items-center justify-between gap-2">
            {/* pillId 统一 "hw-seg-right"：与左栏隔离，避免跨栏串联动画 */}
            <SegmentTabList ariaLabel="工作面板页签" className="overflow-x-auto max-w-full">
              {selectedAgentId && (
                <>
                  <SegmentItem
                    id="hw-right-tab-chat"
                    ariaControls="hw-right-tabpanel"
                    active={effectiveRightTab === "chat"}
                    tabIndex={effectiveRightTab === "debug" ? 0 : undefined}
                    pillId="hw-seg-right"
                    onClick={() => setRightPanelTab("chat")}
                  >
                    对话
                  </SegmentItem>
                  <SegmentItem
                    id="hw-right-tab-agent"
                    ariaControls="hw-right-tabpanel"
                    active={effectiveRightTab === "agent"}
                    pillId="hw-seg-right"
                    onClick={() => setRightPanelTab("agent")}
                  >
                    详情
                  </SegmentItem>
                  <SegmentItem
                    id="hw-right-tab-logs"
                    ariaControls="hw-right-tabpanel"
                    active={effectiveRightTab === "logs"}
                    pillId="hw-seg-right"
                    onClick={() => setRightPanelTab("logs")}
                  >
                    日志
                  </SegmentItem>
                  <SegmentItem
                    id="hw-right-tab-monitor"
                    ariaControls="hw-right-tabpanel"
                    active={effectiveRightTab === "monitor"}
                    pillId="hw-seg-right"
                    onClick={() => setRightPanelTab("monitor")}
                  >
                    监控
                  </SegmentItem>
                  <span
                    role="presentation"
                    aria-hidden="true"
                    className="w-px h-4 bg-g-border-strong/70 mx-1 self-center shrink-0"
                  />
                </>
              )}
              <SegmentItem
                id="hw-right-tab-goals"
                ariaControls="hw-right-tabpanel"
                active={effectiveRightTab === "goals"}
                tabIndex={effectiveRightTab === "debug" && !selectedAgentId ? 0 : undefined}
                pillId="hw-seg-right"
                onClick={() => setRightPanelTab("goals")}
              >
                目标
              </SegmentItem>
              {selectedTaskId && (
                <SegmentItem
                  id="hw-right-tab-task"
                  ariaControls="hw-right-tabpanel"
                  active={effectiveRightTab === "task"}
                  pillId="hw-seg-right"
                  onClick={() => setRightPanelTab("task")}
                >
                  任务
                </SegmentItem>
              )}
            </SegmentTabList>

            {effectiveRightTab === "debug" && (
              <div className="flex items-center gap-2 shrink-0" data-testid="debug-mode-indicator">
                <span className="inline-flex items-center gap-1 px-2 py-1 rounded-gmSm bg-g-yellow-bg border border-g-yellow/25 text-[11px] font-medium text-g-yellow whitespace-nowrap">
                  <Terminal className="w-3.5 h-3.5 shrink-0" aria-hidden="true" />
                  调试视图
                </span>
                <button
                  type="button"
                  onClick={exitDebugTab}
                  aria-label="退出调试视图"
                  className="inline-flex items-center gap-1 px-2 py-1 rounded-gm text-xs font-medium text-g-fg-2 hover:text-g-fg hover:bg-g-bg-muted transition-colors duration-gm-btn whitespace-nowrap"
                >
                  <X className="w-3.5 h-3.5 shrink-0" aria-hidden="true" />
                  <span>退出</span>
                </button>
              </div>
            )}
          </div>

          {/* Tab content —— ChatPanel 跨页签常驻（hidden 只切可见性，不打断通道生命周期）。 */}
          <div
            id="hw-right-tabpanel"
            role="tabpanel"
            aria-labelledby={
              effectiveRightTab !== "debug" ? `hw-right-tab-${effectiveRightTab}` : undefined
            }
            aria-label={effectiveRightTab === "debug" ? "调试面板" : undefined}
            className="flex-1 overflow-hidden"
          >
            {selectedAgentId && (
              <ChatPanel key="panel-chat" agentId={selectedAgentId} hidden={rightPanelTab !== "chat"} />
            )}
            {effectiveRightTab !== "chat" && (
              effectiveRightTab === "task" && selectedTaskId ? (
                <ErrorBoundary label="任务">
                  <Suspense fallback={<SkeletonList rows={6} />}>
                    <div key="panel-task" className="hw-tab-in h-full">
                      <TaskTimelinePanel />
                    </div>
                  </Suspense>
                </ErrorBoundary>
              ) : effectiveRightTab === "goals" ? (
                <ErrorBoundary key="panel-goals" label="目标工作簿">
                  <div className="hw-tab-in h-full">
                    {selectedProjectId ? (
                      <Suspense fallback={<SkeletonList rows={5} />}>
                        <GoalsPanel projectId={selectedProjectId} />
                      </Suspense>
                    ) : (
                      <EmptyState
                        icon={<FolderPlus />}
                        title="尚未选择项目"
                        description="新建项目 → 点击顶栏「上班」启动组织 → 与 CEO 对话，团队成员会自动出现在左侧组织图中。"
                        action={{
                          label: "新建项目",
                          onClick: () => setShowFolderPicker(true),
                          variant: "primary",
                        }}
                      />
                    )}
                  </div>
                </ErrorBoundary>
              ) : effectiveRightTab === "debug" ? (
                // 调试面板不依赖成员，无选中成员时也应可看
                detailPanels
              ) : !selectedAgentId ? (
                <EmptyState
                  icon={<Users />}
                  title="尚未选中成员"
                  description="在左侧组织图中点击任意成员节点，即可查看其对话、详情、工作日志与运行监控。"
                />
              ) : (
                detailPanels
              )
            )}
          </div>
        </div>
        </Panel>
      </PanelGroup>
      </>
      )}

      {/* 工作台模式下的回办公室入口（办公室模式内已有 HUD 入口；办公室关闭时隐藏） */}
      {OFFICE_UI_ENABLED && workspaceMode === "workbench" && (
        <button
          type="button"
          onClick={() => setWorkspaceMode("office")}
          className="fixed bottom-5 right-5 z-40 px-3 py-2 rounded-full bg-g-win-header text-g-win-header-fg text-xs font-medium shadow-gm-md hover:bg-g-win-header-hover transition-colors duration-gm-btn"
          title="切回办公室主界面"
        >
          办公室
        </button>
      )}

      {/* Lazy-loaded dialogs — wrapped in Suspense, fallback=null since they're overlays */}
      <ErrorBoundary label="对话框" fallback={null}>
      <Suspense fallback={null}>
        {showFolderPicker && (
          <FolderPicker
            initialPath={folderPickerInitialPath}
            onSelect={(path) => {
              void handleCreateProjectFromFolder(path);
              setShowFolderPicker(false);
            }}
            onCancel={() => setShowFolderPicker(false)}
          />
        )}

        {showModelConfig && (
          <ModelConfigPage onClose={() => setShowModelConfig(false)} />
        )}

        {showApiKeyDialog && (
          <ApiKeyDialog onClose={() => setShowApiKeyDialog(false)} />
        )}

        {showMcpPanel && (
          <SettingsPanel onClose={() => setShowMcpPanel(false)} />
        )}

        {confirmDelete && (
          <ConfirmDialog
            title="删除项目"
            message={`确定永久删除项目「${confirmDelete.name}」吗？该操作不可撤销，相关组织数据将被清除。`}
            confirmLabel="确认删除"
            cancelLabel="保留项目"
            danger
            returnFocusRef={projectTriggerRef}
            onConfirm={handleConfirmDelete}
            onCancel={() => setConfirmDelete(null)}
          />
        )}

        {confirmSwitchProject && (
          <ConfirmDialog
            title="切换项目"
            message={
              confirmSwitchProject.activeAgentCount > 0
                ? `当前项目「${currentProject?.name ?? "当前项目"}」有 ${confirmSwitchProject.activeAgentCount} 位成员正在运行中，切换到「${confirmSwitchProject.name}」会重置当前对话视图（后台任务不受影响）。确定切换吗？`
                : `当前项目「${currentProject?.name ?? "当前项目"}」有对话正在生成中，切换到「${confirmSwitchProject.name}」会重置当前对话视图。确定切换吗？`
            }
            confirmLabel="确认切换"
            cancelLabel="留在这里"
            variant="warning"
            returnFocusRef={projectTriggerRef}
            onConfirm={() => {
              const next = confirmSwitchProject;
              setConfirmSwitchProject(null);
              performSwitchProject(next.id, next.name);
            }}
            onCancel={() => setConfirmSwitchProject(null)}
          />
        )}

        {confirmRestart && (
          <ConfirmDialog
            title={confirmRestart === "backend" ? "重启后端服务" : "重启前端服务"}
            message={
              confirmRestart === "backend"
                ? "将结束并重新启动后端服务进程，进行中的成员响应与连接会短暂中断，完成后自动重连。确定继续吗？"
                : "将结束并重新启动本地前端开发服务器，页面会短暂断开并在数秒后恢复。确定继续吗？"
            }
            confirmLabel="确认重启"
            cancelLabel="取消"
            danger
            returnFocusRef={advancedTriggerRef}
            onConfirm={() => {
              const target = confirmRestart;
              setConfirmRestart(null);
              void doRestart(target);
            }}
            onCancel={() => setConfirmRestart(null)}
          />
        )}

        {showProjectSettings && (
          <Modal
            onClose={() => setShowProjectSettings(false)}
            labelledBy={projectSettingsTitleId}
            describedBy={projectSettingsDescId}
            returnFocusRef={projectTriggerRef}
            className="w-full max-w-[min(30rem,calc(100vw-2rem))] p-6 shadow-gm-pop"
          >
            <div className="flex items-start justify-between gap-3">
              <div className="min-w-0">
                <h3 id={projectSettingsTitleId} className="text-base font-semibold text-g-fg leading-snug">
                  项目目录与权限设置
                </h3>
                <p id={projectSettingsDescId} className="text-xs text-g-fg-3 mt-1 truncate">
                  当前项目：{currentProject?.name ?? "未命名项目"}
                </p>
              </div>
              <button
                type="button"
                aria-label="关闭项目设置"
                onClick={() => setShowProjectSettings(false)}
                className="text-g-fg-3 hover:text-g-fg hover:bg-g-bg-muted rounded-gm p-1 transition-colors duration-gm-btn shrink-0"
              >
                <X className="w-4 h-4" aria-hidden="true" />
              </button>
            </div>

            {projectSettingsError && (
              <div
                role="alert"
                className="mt-4 flex items-start gap-2 px-3 py-2 rounded-gm bg-g-red-bg border border-g-red/20 text-xs text-g-red"
              >
                <AlertTriangle className="w-4 h-4 shrink-0 mt-0.5" aria-hidden="true" />
                <span className="break-words">{projectSettingsError}</span>
              </div>
            )}

            <div className="mt-4 space-y-4">
              <div>
                <label
                  htmlFor={readDirsFieldId}
                  className="block text-xs font-medium text-g-fg mb-1"
                >
                  只读参考目录
                </label>
                <p className="text-[11px] text-g-fg-3 mb-2 leading-relaxed">
                  允许成员读取这些外部目录（逗号或换行分隔），不授予写入权限。
                </p>
                <textarea
                  id={readDirsFieldId}
                  value={readDirsDraft}
                  onChange={(e) => {
                    setReadDirsDraft(e.target.value);
                    if (projectSettingsError) setProjectSettingsError(null);
                  }}
                  rows={3}
                  placeholder={"D:\\参考资料\nD:\\共享组件库"}
                  className="gm-input text-xs resize-y"
                />
              </div>

              <div>
                <label
                  htmlFor={writableDirsFieldId}
                  className="block text-xs font-medium text-g-fg mb-1"
                >
                  附加可写目录
                </label>
                <p className="text-[11px] text-g-fg-3 mb-2 leading-relaxed">
                  仅在目录沙箱启用时生效（逗号或换行分隔），系统目录与项目 .hiveweave 目录始终受保护。
                </p>
                <textarea
                  id={writableDirsFieldId}
                  value={writableDirsDraft}
                  onChange={(e) => {
                    setWritableDirsDraft(e.target.value);
                    if (projectSettingsError) setProjectSettingsError(null);
                  }}
                  rows={3}
                  placeholder={"D:\\素材库\nD:\\共享可写目录"}
                  className="gm-input text-xs resize-y"
                />
              </div>

              <div>
                <label
                  htmlFor={sandboxModeFieldId}
                  className="block text-xs font-medium text-g-fg mb-1"
                >
                  目录访问策略（沙箱模式）
                </label>
                <p className="text-[11px] text-g-fg-3 mb-2 leading-relaxed">
                  默认继承环境配置启用沙箱限制；仅对完全信任的本地项目放开全部目录权限。
                </p>
                <select
                  id={sandboxModeFieldId}
                  value={sandboxModeDraft}
                  onChange={(e) => {
                    setSandboxModeDraft(e.target.value);
                    if (projectSettingsError) setProjectSettingsError(null);
                  }}
                  className="gm-input text-xs"
                >
                  <option value="">继承环境默认（推荐，启用目录沙箱）</option>
                  <option value="danger-full-access">完全信任模式（跳过目录沙箱，谨慎开启）</option>
                </select>
                {sandboxModeDraft === "danger-full-access" && (
                  <div
                    role="status"
                    className="mt-2 flex items-start gap-2 px-3 py-2 rounded-gm bg-g-yellow-bg border border-g-yellow/25 text-[11px] text-g-yellow leading-relaxed"
                  >
                    <AlertTriangle className="w-3.5 h-3.5 shrink-0 mt-0.5" aria-hidden="true" />
                    <span>当前已选择跳过目录沙箱，项目成员将直接访问宿主目录，请仅在完全信任的工作区使用。</span>
                  </div>
                )}
              </div>
            </div>

            <div className="flex justify-end gap-2 mt-6">
              <button
                type="button"
                onClick={() => setShowProjectSettings(false)}
                className="px-4 py-2 text-xs font-medium text-g-fg-2 bg-g-bg border border-g-border-strong hover:text-g-fg hover:bg-g-bg-soft rounded-gm transition-colors duration-gm-btn"
              >
                取消
              </button>
              <button
                type="button"
                disabled={savingReadDirs}
                onClick={() => { void saveProjectDirs(); }}
                className="px-4 py-2 text-xs font-medium text-white bg-g-blue hover:bg-indigo-700 rounded-gm shadow-gm-sm transition-colors duration-gm-btn disabled:opacity-50 disabled:cursor-not-allowed"
              >
                {savingReadDirs ? "保存中…" : "保存设置"}
              </button>
            </div>
          </Modal>
        )}

        <QuestionDialog />
        {showNewProjectDialog && newProjectCEO && (
          <NewProjectDialog
            ceoAgentId={newProjectCEO}
            onClose={() => {
              setShowNewProjectDialog(false);
              setNewProjectCEO(null);
            }}
          />
        )}
      </Suspense>
      </ErrorBoundary>
      <AssistantBall />
      <ToastContainer />
    </div>
  );
}

export default App;
