import { Radio, Users } from "lucide-react";
import { useCallback, useEffect, useState } from "react";
import {
  getCommunications,
  getOrgTree,
  getProjectAlarms,
  getProjectPendingApprovals,
  getUserPings,
} from "../api";
import { openAgentChat } from "../navigation/commands";
import { MEETING_ACTIVE_STATUSES, useAppStore, type AgentAlarmInfo } from "../store";
import { deriveHealthError } from "../utils/agentStatus";
import ApprovalDialog from "./ApprovalDialog";
import EmptyState from "./EmptyState";
import { OrgGraphView } from "./org/OrgGraphView";
import { OrgPodView } from "./org/OrgPodView";
import {
  ROLE_COLORS,
  sanitizeTree,
  type AgentRuntimeSignals,
  type OrgNodeData,
  type OrgViewMode,
} from "./org/layout";

// Re-export shared OrgRail contracts from OrgTree (keep existing imports intact)
export { ROLE_COLORS, sanitizeTree, type OrgNodeData };

const VIEW_MODE_STORAGE_KEY = "hw_org_view_mode_v2";

function readInitialViewMode(): OrgViewMode {
  try {
    const saved = localStorage.getItem(VIEW_MODE_STORAGE_KEY);
    if (saved === "pods" || saved === "graph") return saved;
  } catch {
    // ignore storage errors in restricted environments
  }
  return "graph";
}

function findCEO(nodes: OrgNodeData[]): OrgNodeData | null {
  for (const n of nodes) {
    if (n.role === "ceo") return n;
    if (n.children) {
      const found = findCEO(n.children);
      if (found) return found;
    }
  }
  return null;
}

function OrgTree() {
  // Store
  const orgTreeVersion = useAppStore((s) => s.orgTreeVersion);
  const selectedProjectId = useAppStore((s) => s.selectedProjectId);
  const setActiveCommunications = useAppStore((s) => s.setActiveCommunications);
  const setAllPendingApprovals = useAppStore((s) => s.setAllPendingApprovals);
  const setUserPingAgentIds = useAppStore((s) => s.setUserPingAgentIds);
  const setAgentAlarms = useAppStore((s) => s.setAgentAlarms);
  const selectedAgentId = useAppStore((s) => s.selectedAgentId);
  const setSelectedAgent = useAppStore((s) => s.setSelectedAgent);
  const pendingApprovals = useAppStore((s) => s.pendingApprovals);
  const userPingAgentIds = useAppStore((s) => s.userPingAgentIds);
  const processingAgents = useAppStore((s) => s.processingAgents);
  const agentAlarms = useAppStore((s) => s.agentAlarms);
  const agentHealth = useAppStore((s) => s.agentHealth);
  const agentDispositions = useAppStore((s) => s.agentDispositions);
  const activeMeeting = useAppStore((s) => s.activeMeeting);
  const liveMap = useAppStore((s) => s.liveMap);

  const meetingBadge =
    activeMeeting &&
    MEETING_ACTIVE_STATUSES.has(activeMeeting.status) &&
    (!activeMeeting.projectId || activeMeeting.projectId === selectedProjectId)
      ? activeMeeting
      : null;

  // Local state
  const [roots, setRoots] = useState<OrgNodeData[]>([]);
  const [approvalAgentId, setApprovalAgentId] = useState<string | null>(null);
  const [viewMode, setViewMode] = useState<OrgViewMode>(readInitialViewMode);

  const handleViewModeChange = useCallback((mode: OrgViewMode) => {
    setViewMode(mode);
    try {
      localStorage.setItem(VIEW_MODE_STORAGE_KEY, mode);
    } catch {
      // ignore storage errors
    }
  }, []);

  // ── Data fetching ──

  useEffect(() => {
    let mounted = true;
    async function fetchTree() {
      if (!selectedProjectId) {
        setRoots([]);
        return;
      }
      try {
        const data = await getOrgTree(selectedProjectId);
        if (!mounted) return;
        let parsed: OrgNodeData[];
        if (Array.isArray(data)) {
          parsed = data.filter((n: any) => n && n.id);
        } else if (data && typeof data === "object" && "tree" in data) {
          parsed = (data.tree as any[]).filter((n: any) => n && n.id);
        } else if (data && typeof data === "object" && "id" in data) {
          parsed = [data as OrgNodeData];
        } else {
          parsed = [];
        }
        const sanitized = sanitizeTree(parsed);
        setRoots(sanitized);
        if (sanitized.length > 0 && !selectedAgentId) {
          const ceo = findCEO(sanitized);
          if (ceo) setSelectedAgent(ceo.id);
        }
      } catch (err: any) {
        if (err?.name === "AbortError" || err?._aborted) return;
        console.error("Failed to fetch org tree:", err);
        if (mounted) setRoots([]);
      }
    }
    void fetchTree();
    return () => {
      mounted = false;
    };
  }, [orgTreeVersion, selectedProjectId]);

  // Combined polling: communications + approvals + user pings + alarms
  // Always active regardless of active viewMode ("pods" vs "graph").
  useEffect(() => {
    useAppStore.getState().clearAgentHealth();
    if (!selectedProjectId) {
      setAgentAlarms({});
      return;
    }
    const projectId = selectedProjectId;
    let mounted = true;

    async function pollComms() {
      try {
        const comms = await getCommunications({ projectId });
        if (mounted) setActiveCommunications(comms);
        const approvals = await getProjectPendingApprovals(projectId);
        if (mounted) setAllPendingApprovals(approvals);
      } catch {
        /* ignore transient network errors */
      }
    }

    async function pollPings() {
      try {
        const pings = await getUserPings({ projectId });
        if (!mounted || !Array.isArray(pings)) return;
        const ids = new Set<string>();
        for (const p of pings) {
          if (Array.isArray(p.agentIds)) p.agentIds.forEach((id) => ids.add(id));
          else if (p.agentId) ids.add(p.agentId);
        }
        setUserPingAgentIds([...ids]);
      } catch {
        /* ignore */
      }
    }

    async function pollAlarms() {
      try {
        const data = await getProjectAlarms(projectId);
        if (!mounted) return;
        const map: Record<string, AgentAlarmInfo> = {};
        for (const a of data.alarms) {
          const ex = map[a.toAgentId];
          if (!ex || a.fireAtGameSeconds < ex.fireAtGameSeconds) {
            map[a.toAgentId] = {
              purpose: a.purpose,
              fireAtGameSeconds: a.fireAtGameSeconds,
              currentGameSeconds: data.currentGameSeconds,
              sampledAt: data.realTimestamp,
            };
          }
        }
        setAgentAlarms(map);
      } catch {
        /* ignore */
      }
    }

    const jitter = () => 15000 + Math.random() * 2000 - 1000;

    void pollComms();
    const t1 = setTimeout(() => { void pollPings(); }, 200);
    const t2 = setTimeout(() => { void pollAlarms(); }, 400);

    let commsTimer: ReturnType<typeof setTimeout>;
    let pingsTimer: ReturnType<typeof setTimeout>;
    let alarmsTimer: ReturnType<typeof setTimeout>;

    function scheduleComms() {
      commsTimer = setTimeout(() => {
        void pollComms();
        scheduleComms();
      }, jitter());
    }
    function schedulePings() {
      pingsTimer = setTimeout(() => {
        void pollPings();
        schedulePings();
      }, jitter());
    }
    function scheduleAlarms() {
      alarmsTimer = setTimeout(() => {
        void pollAlarms();
        scheduleAlarms();
      }, jitter());
    }

    scheduleComms();
    schedulePings();
    scheduleAlarms();

    return () => {
      mounted = false;
      clearTimeout(t1);
      clearTimeout(t2);
      clearTimeout(commsTimer);
      clearTimeout(pingsTimer);
      clearTimeout(alarmsTimer);
    };
  }, [selectedProjectId]);

  const handleSelect = useCallback(
    (id: string) => {
      setSelectedAgent(id);
      openAgentChat(id);
    },
    [setSelectedAgent],
  );

  const getSignals = useCallback(
    (node: OrgNodeData): AgentRuntimeSignals => {
      const liveEntry = liveMap[node.id];
      return {
        healthError: deriveHealthError(agentHealth[node.id], selectedProjectId),
        isProcessing: processingAgents.includes(node.id),
        disposition: agentDispositions[node.id],
        live: liveEntry?.phase && liveEntry.phase !== "idle" ? liveEntry : undefined,
        pendingCount: (pendingApprovals[node.id] || []).length,
        hasUserPing:
          Array.isArray(userPingAgentIds) && userPingAgentIds.includes(node.id),
      };
    },
    [
      liveMap,
      agentHealth,
      selectedProjectId,
      processingAgents,
      agentDispositions,
      pendingApprovals,
      userPingAgentIds,
    ],
  );

  return (
    <div className="w-full h-full relative overflow-hidden">
      {roots.length === 0 ? (
        <EmptyState
          icon={<Users aria-hidden="true" />}
          title="暂无组织成员"
          description="创建项目并点「上班」启动后，CEO 与团队成员会出现在这里"
        />
      ) : viewMode === "pods" ? (
        <OrgPodView
          roots={roots}
          selectedAgentId={selectedAgentId}
          getSignals={getSignals}
          agentAlarms={agentAlarms}
          onSelect={handleSelect}
          onApproval={setApprovalAgentId}
          viewMode={viewMode}
          onViewModeChange={handleViewModeChange}
          hasMeetingBadge={!!meetingBadge}
        />
      ) : (
        <OrgGraphView
          roots={roots}
          selectedProjectId={selectedProjectId}
          selectedAgentId={selectedAgentId}
          getSignals={getSignals}
          agentAlarms={agentAlarms}
          onSelect={handleSelect}
          onApproval={setApprovalAgentId}
          viewMode={viewMode}
          onViewModeChange={handleViewModeChange}
          hasMeetingBadge={!!meetingBadge}
        />
      )}

      {/* 团队开会徽标（docs/spec/team-meeting.md §前端：OrgTree 集合中 vs 开会中） */}
      {meetingBadge && (
        <div
          data-testid="org-meeting-badge"
          role="status"
          aria-live="polite"
          className="absolute top-2.5 left-1/2 -translate-x-1/2 z-30 max-w-[calc(100%-24px)] px-3 py-1 rounded-full bg-g-yellow-bg border border-g-yellow/50 text-xs text-g-yellow shadow-gm-sm flex items-center gap-1.5 pointer-events-none"
        >
          <Radio className="w-3.5 h-3.5 shrink-0" aria-hidden="true" />
          <span
            aria-hidden="true"
            className="w-1.5 h-1.5 rounded-full bg-g-yellow-vivid hw-status-live shrink-0"
          />
          <span className="font-semibold shrink-0 whitespace-nowrap">
            {meetingBadge.status === "assembling" ? "会议集合中" : "开会中"}
          </span>
          {meetingBadge.title ? (
            <span className="min-w-0 max-w-[14rem] truncate">{meetingBadge.title}</span>
          ) : null}
          {meetingBadge.status !== "assembling" && (
            <span className="shrink-0 whitespace-nowrap tabular-nums">
              议题 {(meetingBadge.topicIndex || 0) + 1} · 第 {meetingBadge.roundIndex || 1}/3 轮
            </span>
          )}
        </div>
      )}

      {approvalAgentId && (
        <ApprovalDialog
          agentId={approvalAgentId}
          onClose={() => setApprovalAgentId(null)}
        />
      )}
    </div>
  );
}

export default OrgTree;
