import { useCallback, useMemo, useState } from "react";
import {
  AlertTriangle,
  Bell,
  Briefcase,
  ChevronDown,
  ChevronRight,
  ClipboardCheck,
  Clock,
  Code2,
  Compass,
  Crown,
  FileSearch,
  FlaskConical,
  Gauge,
  Search,
  Shield,
  Terminal,
  User,
  Users,
  X,
} from "lucide-react";
import type { AgentLiveStatus } from "../../api";
import type { AgentAlarmInfo } from "../../store";
import { deriveAgentDot } from "../../utils/agentStatus";
import { LIVE_PHASE_LABEL, LIVE_PHASE_STYLE } from "../../utils/livePhase";
import { getPositionLabel } from "../../utils/role-styles";
import { useAlarmDisplay } from "./alarm";
import {
  buildNodeAccessibleMeta,
  computeOrgStats,
  computePodPulse,
  extractPods,
  filterExtractedPods,
  getRoleIconKind,
  getShortStatusCue,
  resolveRoleColor,
  type AgentRuntimeSignals,
  type OrgNodeData,
  type OrgViewMode,
  type PodGroup,
  type StatusFilter,
  type StatusPillTone,
} from "./layout";
import {
  ORG_VIEW_PANEL_IDS,
  ORG_VIEW_TAB_IDS,
  OrgViewSwitch,
} from "./OrgViewSwitch";

interface OrgPodViewProps {
  roots: OrgNodeData[];
  selectedAgentId: string | null;
  getSignals: (node: OrgNodeData) => AgentRuntimeSignals;
  agentAlarms: Record<string, AgentAlarmInfo>;
  onSelect: (id: string) => void;
  onApproval: (id: string) => void;
  viewMode: OrgViewMode;
  onViewModeChange: (mode: OrgViewMode) => void;
  hasMeetingBadge?: boolean;
}

const STATUS_PILL_STYLE: Record<StatusPillTone, string> = {
  error: "bg-g-red-bg text-g-red",
  active: "bg-g-green-bg text-g-green",
  warning: "bg-g-yellow-bg text-g-yellow",
  info: "bg-g-blue-bg text-g-blue",
  purple: "bg-g-purple-bg text-g-purple",
  muted: "bg-g-bg-muted/80 text-g-fg-3",
};

function RoleGlyph({
  role,
  position,
  className,
}: {
  role: string;
  position?: string;
  className: string;
}) {
  switch (getRoleIconKind(role, position)) {
    case "crown":
      return <Crown className={className} aria-hidden="true" />;
    case "users":
      return <Users className={className} aria-hidden="true" />;
    case "compass":
      return <Compass className={className} aria-hidden="true" />;
    case "briefcase":
      return <Briefcase className={className} aria-hidden="true" />;
    case "code":
      return <Code2 className={className} aria-hidden="true" />;
    case "flask":
      return <FlaskConical className={className} aria-hidden="true" />;
    case "search":
      return <FileSearch className={className} aria-hidden="true" />;
    case "shield":
      return <Shield className={className} aria-hidden="true" />;
    case "gauge":
      return <Gauge className={className} aria-hidden="true" />;
    case "terminal":
      return <Terminal className={className} aria-hidden="true" />;
    default:
      return <User className={className} aria-hidden="true" />;
  }
}

// ── Shared Telemetry Badges (non-interactive; sit inside primary button) ──

function AlarmPill({ alarm }: { alarm?: AgentAlarmInfo }) {
  const display = useAlarmDisplay(alarm);
  if (!display) return null;
  return (
    <span
      title={display.title}
      className="shrink-0 whitespace-nowrap inline-flex items-center gap-0.5 text-[10px] font-medium px-1.5 py-0.5 rounded-gmSm bg-g-blue-bg text-g-blue leading-none tabular-nums"
    >
      <Clock className="w-2.5 h-2.5 shrink-0" aria-hidden="true" />
      {display.label}
    </span>
  );
}

function LivePhaseBadge({ live }: { live?: AgentLiveStatus }) {
  if (!live || live.phase === "idle") return null;
  const elapsed = live.since_ms
    ? ` · ${Math.max(1, Math.floor((Date.now() - live.since_ms) / 1000))}s`
    : "";
  return (
    <span
      title={`${LIVE_PHASE_LABEL[live.phase]}${live.detail ? `：${live.detail}` : ""}${elapsed}`}
      className={`shrink-0 whitespace-nowrap inline-flex items-center gap-1 text-[10px] font-medium px-1.5 py-0.5 rounded-gmSm leading-none ${LIVE_PHASE_STYLE[live.phase]}`}
    >
      <span
        aria-hidden="true"
        className={`w-1.5 h-1.5 rounded-full bg-current shrink-0 ${
          live.phase === "llm" || live.phase === "subagent" ? "animate-pulse" : ""
        }`}
      />
      {LIVE_PHASE_LABEL[live.phase]}
    </span>
  );
}

function AgentTelemetry({
  node,
  signals,
  alarm,
}: {
  node: OrgNodeData;
  signals: AgentRuntimeSignals;
  alarm?: AgentAlarmInfo;
}) {
  const dot = deriveAgentDot({
    healthError: signals.healthError,
    isProcessing: signals.isProcessing,
    disposition: signals.disposition,
    lifecycle: node.status,
  });
  const statusCue = getShortStatusCue(node, signals);

  return (
    <div className="shrink-0 flex items-center gap-1.5">
      {signals.live ? (
        <LivePhaseBadge live={signals.live} />
      ) : (
        <span
          className={`shrink-0 whitespace-nowrap inline-flex items-center gap-1 text-[10px] font-medium px-1.5 py-0.5 rounded-gmSm leading-none ${STATUS_PILL_STYLE[statusCue.tone]}`}
        >
          <span
            aria-hidden="true"
            className={`w-1.5 h-1.5 rounded-full shrink-0 ${dot.dotClass}`}
          />
          {statusCue.label}
        </span>
      )}
      <AlarmPill alarm={alarm} />
      {signals.hasUserPing && (
        <Bell
          className="w-3 h-3 text-g-red animate-pulse shrink-0"
          aria-hidden="true"
        />
      )}
      {signals.live && (
        <span
          aria-hidden="true"
          className={`w-2 h-2 rounded-full shrink-0 ${dot.dotClass}`}
        />
      )}
    </div>
  );
}

function ApprovalActionButton({
  nodeName,
  count,
  onClick,
}: {
  nodeName: string;
  count: number;
  onClick: () => void;
}) {
  if (count <= 0) return null;
  return (
    <button
      type="button"
      onClick={onClick}
      aria-label={`${nodeName} 有 ${count} 项待审批，点击处理`}
      title={`${count} 项待审批，点击处理`}
      className="shrink-0 whitespace-nowrap inline-flex items-center gap-0.5 text-[10px] font-semibold px-1.5 py-1 rounded-gmSm bg-g-yellow-bg text-g-yellow border border-g-yellow/25 hover:bg-g-yellow/15 leading-none tabular-nums transition-colors duration-gm-btn"
    >
      <ClipboardCheck className="w-3 h-3 shrink-0" aria-hidden="true" />
      <span>{count}</span>
    </button>
  );
}

// ── Commander Strip (CEO / Root) ───────────────────────────────

function CommanderCard({
  node,
  isSelected,
  signals,
  alarm,
  onSelect,
  onApproval,
}: {
  node: OrgNodeData;
  isSelected: boolean;
  signals: AgentRuntimeSignals;
  alarm?: AgentAlarmInfo;
  onSelect: (id: string) => void;
  onApproval: (id: string) => void;
}) {
  const accentColor = resolveRoleColor(node.role, node.position);
  const positionLabel = getPositionLabel(node.position, node.role);
  const hasError = !!signals.healthError;
  const alarmDisplay = useAlarmDisplay(alarm);
  const accessible = buildNodeAccessibleMeta(node, signals, alarmDisplay?.label);

  return (
    <div
      data-selected={isSelected ? "true" : undefined}
      className={`group relative rounded-gmLg border bg-g-bg overflow-hidden transition-colors duration-gm-btn ${
        hasError
          ? "border-g-red/55 ring-2 ring-g-red/10 shadow-gm-sm"
          : isSelected
            ? "border-g-blue/60 bg-g-blue/[0.04] ring-2 ring-g-blue/15 shadow-gm-sm"
            : "border-g-border shadow-gm-sm hover:border-g-border-strong"
      }`}
    >
      <div
        aria-hidden="true"
        className="h-[2px] w-full"
        style={{ background: hasError ? "#c0272d" : isSelected ? "#4f46e5" : accentColor, opacity: 0.8 }}
      />
      <div className="flex items-center">
        <button
          type="button"
          onClick={() => onSelect(node.id)}
          aria-pressed={isSelected}
          aria-current={isSelected ? "true" : undefined}
          aria-label={accessible.ariaLabel}
          title={accessible.tooltip}
          className="flex-1 min-w-0 px-3 py-2.5 flex items-center gap-2.5 text-left hover:bg-g-bg-soft/45 transition-colors duration-gm-btn focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-g-blue"
        >
          <span
            aria-hidden="true"
            className="w-7 h-7 shrink-0 rounded-gm flex items-center justify-center text-xs font-semibold"
            style={{
              background: `${accentColor}16`,
              color: accentColor,
              boxShadow: `inset 0 0 0 1px ${accentColor}26`,
            }}
          >
            {node.name.charAt(0)}
          </span>

          <div className="min-w-0 flex-1 flex items-center gap-2">
            <span
              className={`text-[13px] font-semibold truncate ${
                isSelected ? "text-g-blue" : "text-g-fg"
              }`}
            >
              {node.name}
            </span>
            {positionLabel && (
              <span
                className="inline-flex items-center gap-1 text-[10px] font-medium px-1.5 py-0.5 rounded-gmSm min-w-0 max-w-[14rem] leading-none"
                style={{ background: `${accentColor}14`, color: accentColor }}
              >
                <RoleGlyph role={node.role} position={node.position} className="w-2.5 h-2.5 shrink-0" />
                <span className="truncate whitespace-nowrap">{positionLabel}</span>
              </span>
            )}
            {hasError && (
              <AlertTriangle
                className="w-3.5 h-3.5 shrink-0 text-g-red"
                aria-hidden="true"
              />
            )}
          </div>

          <AgentTelemetry node={node} signals={signals} alarm={alarm} />
        </button>

        {signals.pendingCount > 0 && (
          <div className="shrink-0 pr-3 flex items-center">
            <ApprovalActionButton
              nodeName={node.name}
              count={signals.pendingCount}
              onClick={() => onApproval(node.id)}
            />
          </div>
        )}
      </div>
    </div>
  );
}

// ── Member Row (recursive for depth >= 3) ──────────────────────

function MemberRow({
  member,
  nestedDepth,
  isSelected,
  signals,
  alarm,
  onSelect,
  onApproval,
}: {
  member: OrgNodeData;
  nestedDepth: number;
  isSelected: boolean;
  signals: AgentRuntimeSignals;
  alarm?: AgentAlarmInfo;
  onSelect: (id: string) => void;
  onApproval: (id: string) => void;
}) {
  const accentColor = resolveRoleColor(member.role, member.position);
  const positionLabel = getPositionLabel(member.position, member.role);
  const hasError = !!signals.healthError;
  const alarmDisplay = useAlarmDisplay(alarm);
  const accessible = buildNodeAccessibleMeta(member, signals, alarmDisplay?.label);

  return (
    <div
      data-selected={isSelected ? "true" : undefined}
      className={`flex items-center border-t border-g-border/60 transition-colors duration-gm-btn ${
        hasError
          ? "bg-g-red/[0.04] hover:bg-g-red/[0.07]"
          : isSelected
            ? "bg-g-blue/[0.07]"
            : "hover:bg-g-bg-soft/80"
      }`}
    >
      <button
        type="button"
        onClick={() => onSelect(member.id)}
        aria-pressed={isSelected}
        aria-current={isSelected ? "true" : undefined}
        aria-label={accessible.ariaLabel}
        title={accessible.tooltip}
        style={{ paddingLeft: `${12 + nestedDepth * 14}px` }}
        className="flex-1 min-w-0 pr-2.5 py-2 flex items-center gap-2 text-left focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-g-blue"
      >
        {nestedDepth > 0 && (
          <span
            aria-hidden="true"
            className="w-2 h-3 border-l border-b border-g-border-strong rounded-bl-[3px] -mt-2 shrink-0"
          />
        )}

        <span
          aria-hidden="true"
          className="w-5 h-5 shrink-0 rounded-gmSm flex items-center justify-center text-[10px] font-semibold"
          style={{
            background: `${accentColor}14`,
            color: accentColor,
            boxShadow: `inset 0 0 0 1px ${accentColor}24`,
          }}
        >
          {member.name.charAt(0)}
        </span>

        <div className="min-w-0 flex-1">
          <div className="flex items-center gap-1.5 min-w-0">
            <span
              className={`text-xs truncate ${
                isSelected ? "font-semibold text-g-blue" : "font-medium text-g-fg"
              }`}
            >
              {member.name}
            </span>
            {hasError && (
              <AlertTriangle
                className="w-3 h-3 shrink-0 text-g-red"
                aria-hidden="true"
              />
            )}
          </div>
          {positionLabel && (
            <div className="flex items-center gap-1 text-[11px] text-g-fg-3 leading-tight mt-0.5 min-w-0">
              <RoleGlyph role={member.role} position={member.position} className="w-2.5 h-2.5 shrink-0" />
              <span className="truncate">{positionLabel}</span>
            </div>
          )}
        </div>

        <AgentTelemetry node={member} signals={signals} alarm={alarm} />
      </button>

      {signals.pendingCount > 0 && (
        <div className="shrink-0 pr-3 flex items-center">
          <ApprovalActionButton
            nodeName={member.name}
            count={signals.pendingCount}
            onClick={() => onApproval(member.id)}
          />
        </div>
      )}
    </div>
  );
}

function MemberRows({
  members,
  nestedDepth,
  selectedAgentId,
  getSignals,
  agentAlarms,
  onSelect,
  onApproval,
}: {
  members: OrgNodeData[];
  nestedDepth: number;
  selectedAgentId: string | null;
  getSignals: (node: OrgNodeData) => AgentRuntimeSignals;
  agentAlarms: Record<string, AgentAlarmInfo>;
  onSelect: (id: string) => void;
  onApproval: (id: string) => void;
}) {
  return (
    <>
      {members.map((member) => (
        <div key={member.id}>
          <MemberRow
            member={member}
            nestedDepth={nestedDepth}
            isSelected={selectedAgentId === member.id}
            signals={getSignals(member)}
            alarm={agentAlarms[member.id]}
            onSelect={onSelect}
            onApproval={onApproval}
          />

          {member.children?.length ? (
            <MemberRows
              members={member.children}
              nestedDepth={nestedDepth + 1}
              selectedAgentId={selectedAgentId}
              getSignals={getSignals}
              agentAlarms={agentAlarms}
              onSelect={onSelect}
              onApproval={onApproval}
            />
          ) : null}
        </div>
      ))}
    </>
  );
}

// ── Pod Card (Department Lead + Team) ──────────────────────────

function PodCard({
  pod,
  isCollapsed,
  onToggleCollapse,
  selectedAgentId,
  getSignals,
  agentAlarms,
  onSelect,
  onApproval,
}: {
  pod: PodGroup;
  isCollapsed: boolean;
  onToggleCollapse: (podId: string) => void;
  selectedAgentId: string | null;
  getSignals: (node: OrgNodeData) => AgentRuntimeSignals;
  agentAlarms: Record<string, AgentAlarmInfo>;
  onSelect: (id: string) => void;
  onApproval: (id: string) => void;
}) {
  const lead = pod.lead;
  const leadSignals = getSignals(lead);
  const pulse = computePodPulse(pod, getSignals);
  const accentColor = resolveRoleColor(lead.role, lead.position);
  const leadPosition = getPositionLabel(lead.position, lead.role);
  const leadSelected = selectedAgentId === lead.id;
  const hasMembers = pod.members.length > 0;
  const podHasError = pulse.error > 0;
  const leadAlarm = agentAlarms[lead.id];
  const leadAlarmDisplay = useAlarmDisplay(leadAlarm);
  const leadAccessible = buildNodeAccessibleMeta(
    lead,
    leadSignals,
    leadAlarmDisplay?.label,
  );
  const podBodyId = `org-pod-members-${pod.id}`;
  const memberCount = pod.totalCount - 1;

  return (
    <section
      aria-label={`${lead.name} 部门小组`}
      className={`rounded-gmLg border bg-g-bg shadow-gm-sm overflow-hidden flex flex-col transition-colors duration-gm-btn ${
        podHasError
          ? "border-g-red/50 ring-1 ring-g-red/10"
          : leadSelected
            ? "border-g-blue/55 ring-1 ring-g-blue/15"
            : "border-g-border hover:border-g-border-strong"
      }`}
    >
      {/* Top department accent stripe */}
      <div
        aria-hidden="true"
        className="h-[2px] w-full shrink-0"
        style={{ background: podHasError ? "#c0272d" : accentColor, opacity: 0.8 }}
      />

      {/* Lead header row (primary lead button + sibling trailing actions) */}
      <div
        data-selected={leadSelected ? "true" : undefined}
        className={`flex items-center transition-colors duration-gm-btn ${
          leadSelected ? "bg-g-blue/[0.06]" : "bg-g-bg-soft/50 hover:bg-g-bg-soft"
        }`}
      >
        <button
          type="button"
          onClick={() => onSelect(lead.id)}
          aria-pressed={leadSelected}
          aria-current={leadSelected ? "true" : undefined}
          aria-label={leadAccessible.ariaLabel}
          title={leadAccessible.tooltip}
          className="flex-1 min-w-0 px-3 py-2.5 flex items-center gap-2 text-left focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-g-blue"
        >
          <span
            aria-hidden="true"
            className="w-6 h-6 shrink-0 rounded-gm flex items-center justify-center text-[11px] font-semibold"
            style={{
              background: `${accentColor}16`,
              color: accentColor,
              boxShadow: `inset 0 0 0 1px ${accentColor}26`,
            }}
          >
            {lead.name.charAt(0)}
          </span>

          <div className="min-w-0 flex-1">
            <div className="flex items-center gap-1.5 min-w-0">
              <span
                className={`text-[13px] font-semibold truncate ${
                  leadSelected ? "text-g-blue" : "text-g-fg"
                }`}
              >
                {lead.name}
              </span>
              {leadSignals.healthError && (
                <AlertTriangle
                  className="w-3.5 h-3.5 shrink-0 text-g-red"
                  aria-hidden="true"
                />
              )}
            </div>
            {leadPosition && (
              <div className="flex items-center gap-1 text-[11px] text-g-fg-3 leading-tight mt-0.5 min-w-0">
                <RoleGlyph role={lead.role} position={lead.position} className="w-2.5 h-2.5 shrink-0" />
                <span className="truncate">{leadPosition}</span>
              </div>
            )}
          </div>

          <AgentTelemetry node={lead} signals={leadSignals} alarm={leadAlarm} />
        </button>

        {(leadSignals.pendingCount > 0 || hasMembers) && (
          <div className="shrink-0 pr-2.5 flex items-center gap-1">
            <ApprovalActionButton
              nodeName={lead.name}
              count={leadSignals.pendingCount}
              onClick={() => onApproval(lead.id)}
            />

            {hasMembers && (
              <button
                type="button"
                onClick={() => onToggleCollapse(pod.id)}
                aria-expanded={!isCollapsed}
                aria-controls={podBodyId}
                aria-label={
                  isCollapsed
                    ? `展开 ${lead.name} 的 ${memberCount} 名小组成员`
                    : `收起 ${lead.name} 的 ${memberCount} 名小组成员`
                }
                title={isCollapsed ? "展开小组成员" : "收起小组成员"}
                className="shrink-0 px-1.5 py-1 rounded-gmSm text-[10px] font-medium text-g-fg-3 hover:text-g-fg hover:bg-g-bg-muted transition-colors duration-gm-btn inline-flex items-center gap-0.5 tabular-nums whitespace-nowrap"
              >
                <span>{memberCount}</span>
                {isCollapsed ? (
                  <ChevronRight className="w-3 h-3 shrink-0" aria-hidden="true" />
                ) : (
                  <ChevronDown className="w-3 h-3 shrink-0" aria-hidden="true" />
                )}
              </button>
            )}
          </div>
        )}
      </div>

      {/* Member list or collapsed summary */}
      {hasMembers && !isCollapsed && (
        <div id={podBodyId} className="bg-g-bg">
          <MemberRows
            members={pod.members}
            nestedDepth={0}
            selectedAgentId={selectedAgentId}
            getSignals={getSignals}
            agentAlarms={agentAlarms}
            onSelect={onSelect}
            onApproval={onApproval}
          />
        </div>
      )}

      {hasMembers && isCollapsed && (
        <button
          type="button"
          onClick={() => onToggleCollapse(pod.id)}
          aria-expanded={false}
          aria-controls={podBodyId}
          className="px-3 py-2 border-t border-g-border/60 bg-g-bg-soft/35 hover:bg-g-bg-soft/80 text-[11px] text-g-fg-3 flex items-center justify-between gap-2 transition-colors duration-gm-btn focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-g-blue"
        >
          <span className="whitespace-nowrap">已折叠 {memberCount} 名成员</span>
          <span className="flex items-center gap-2 tabular-nums whitespace-nowrap">
            {pulse.active > 0 && (
              <span className="text-g-green font-medium">运行 {pulse.active}</span>
            )}
            {pulse.waiting > 0 && (
              <span className="text-g-blue font-medium">等待 {pulse.waiting}</span>
            )}
            {pulse.error > 0 && (
              <span className="text-g-red font-semibold">异常 {pulse.error}</span>
            )}
          </span>
        </button>
      )}
    </section>
  );
}

// ── Main Pod Mission Control View ──────────────────────────────

export function OrgPodView({
  roots,
  selectedAgentId,
  getSignals,
  agentAlarms,
  onSelect,
  onApproval,
  viewMode,
  onViewModeChange,
  hasMeetingBadge,
}: OrgPodViewProps) {
  const [searchQuery, setSearchQuery] = useState("");
  const [statusFilter, setStatusFilter] = useState<StatusFilter>("all");
  const [collapsedPods, setCollapsedPods] = useState<Set<string>>(() => new Set());

  const stats = useMemo(() => computeOrgStats(roots, getSignals), [roots, getSignals]);
  const extracted = useMemo(() => extractPods(roots), [roots]);
  const filtered = useMemo(
    () => filterExtractedPods(extracted, searchQuery, statusFilter, getSignals),
    [extracted, searchQuery, statusFilter, getSignals],
  );

  const togglePod = useCallback((podId: string) => {
    setCollapsedPods((prev) => {
      const next = new Set(prev);
      if (next.has(podId)) next.delete(podId);
      else next.add(podId);
      return next;
    });
  }, []);

  const isFiltering = searchQuery.trim().length > 0 || statusFilter !== "all";
  const matchedCount = useMemo(() => {
    let sum = filtered.commanders.length;
    for (const pod of filtered.pods) sum += pod.totalCount;
    return sum;
  }, [filtered]);

  const noMatches =
    isFiltering && filtered.commanders.length === 0 && filtered.pods.length === 0;

  const filterPills: Array<{
    key: StatusFilter;
    label: string;
    count: number;
    dotClass?: string;
    alert?: boolean;
    hidden?: boolean;
  }> = [
    { key: "all", label: "全部", count: stats.total },
    {
      key: "active",
      label: "运行中",
      count: stats.active,
      dotClass: "bg-g-green-vivid",
    },
    {
      key: "waiting",
      label: "等待",
      count: stats.waiting,
      dotClass: "bg-g-blue-vivid",
    },
    {
      key: "error",
      label: "异常",
      count: stats.error,
      dotClass: "bg-g-red",
      alert: stats.error > 0,
      hidden: stats.error === 0 && statusFilter !== "error",
    },
    {
      key: "idle",
      label: "空闲",
      count: stats.idle,
      dotClass: "bg-g-fg-4/70",
    },
  ];

  return (
    <div className="w-full h-full flex flex-col bg-g-bg-soft/45 overflow-hidden select-none hw-tab-in">
      {/* Top command toolbar: pulse filters + search + view switcher */}
      <div
        className={`shrink-0 border-b border-g-border bg-g-bg/95 backdrop-blur-sm px-3 py-2 flex flex-wrap items-center justify-between gap-2 ${
          hasMeetingBadge ? "pt-11" : ""
        }`}
      >
        {/* Status filter pills */}
        <div
          role="group"
          aria-label="成员状态筛选"
          className="flex flex-wrap items-center gap-1"
        >
          {filterPills
            .filter((p) => !p.hidden)
            .map((pill) => {
              const active = statusFilter === pill.key;
              return (
                <button
                  key={pill.key}
                  type="button"
                  aria-pressed={active}
                  onClick={() =>
                    setStatusFilter((curr) =>
                      curr === pill.key && pill.key !== "all" ? "all" : pill.key,
                    )
                  }
                  className={`inline-flex items-center gap-1.5 px-2 py-1 rounded-gm text-[11px] font-medium whitespace-nowrap transition-colors duration-gm-btn tabular-nums ${
                    active
                      ? pill.alert
                        ? "bg-g-red text-white shadow-gm-sm"
                        : "bg-g-fg text-white shadow-gm-sm"
                      : pill.alert
                        ? "bg-g-red-bg text-g-red border border-g-red/30 hover:bg-g-red/15"
                        : "text-g-fg-3 hover:text-g-fg hover:bg-g-bg-muted/80"
                  }`}
                >
                  {pill.alert ? (
                    <AlertTriangle className="w-3 h-3 shrink-0" aria-hidden="true" />
                  ) : pill.dotClass ? (
                    <span
                      aria-hidden="true"
                      className={`w-1.5 h-1.5 rounded-full shrink-0 ${
                        active ? "bg-white" : pill.dotClass
                      }`}
                    />
                  ) : null}
                  <span>{pill.label}</span>
                  <span
                    className={`text-[10px] ${
                      active ? "text-white" : "text-g-fg-4"
                    }`}
                  >
                    {pill.count}
                  </span>
                </button>
              );
            })}
        </div>

        {/* Right: instant search + view toggle */}
        <div className="flex items-center gap-2 ml-auto">
          <div className="relative flex items-center">
            <Search
              className="w-3.5 h-3.5 text-g-fg-4 absolute left-2 pointer-events-none"
              aria-hidden="true"
            />
            <input
              type="text"
              value={searchQuery}
              onChange={(e) => setSearchQuery(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === "Escape" && searchQuery) {
                  setSearchQuery("");
                }
              }}
              placeholder="搜索花名/职责…"
              aria-label="搜索组织成员"
              className="w-32 sm:w-40 pl-7 pr-6 py-1 text-xs bg-g-bg-soft border border-g-border rounded-gm text-g-fg placeholder-g-fg-4 focus:outline-none focus:bg-g-bg focus:border-g-blue focus:ring-2 focus:ring-g-blue/20 transition-colors duration-gm-btn"
            />
            {searchQuery && (
              <button
                type="button"
                onClick={() => setSearchQuery("")}
                title="清空搜索"
                aria-label="清空搜索"
                className="absolute right-1.5 text-g-fg-4 hover:text-g-fg p-0.5 rounded-gmSm transition-colors duration-gm-btn"
              >
                <X className="w-3 h-3" aria-hidden="true" />
              </button>
            )}
          </div>

          <OrgViewSwitch viewMode={viewMode} onChange={onViewModeChange} />
        </div>
      </div>

      {/* Screen reader status summary when filtering */}
      <span className="sr-only" role="status" aria-live="polite" aria-atomic="true">
        {isFiltering ? `已筛选出 ${matchedCount} 名成员，共 ${stats.total} 名` : ""}
      </span>

      {/* Scrollable Mission Control Body */}
      <div
        role="tabpanel"
        id={ORG_VIEW_PANEL_IDS.pods}
        aria-labelledby={ORG_VIEW_TAB_IDS.pods}
        className="flex-1 overflow-y-auto px-3 py-3 space-y-3"
      >
        {/* CEO / Top Commanders */}
        {filtered.commanders.length > 0 && (
          <div className="space-y-2">
            {filtered.commanders.map((commander) => (
              <CommanderCard
                key={commander.id}
                node={commander}
                isSelected={selectedAgentId === commander.id}
                signals={getSignals(commander)}
                alarm={agentAlarms[commander.id]}
                onSelect={onSelect}
                onApproval={onApproval}
              />
            ))}
          </div>
        )}

        {/* Department Pod Cards */}
        {filtered.pods.length > 0 && (
          <div
            className="grid gap-3 items-start"
            style={{
              gridTemplateColumns: "repeat(auto-fill, minmax(248px, 1fr))",
            }}
          >
            {filtered.pods.map((pod) => (
              <PodCard
                key={pod.id}
                pod={pod}
                isCollapsed={!isFiltering && collapsedPods.has(pod.id)}
                onToggleCollapse={togglePod}
                selectedAgentId={selectedAgentId}
                getSignals={getSignals}
                agentAlarms={agentAlarms}
                onSelect={onSelect}
                onApproval={onApproval}
              />
            ))}
          </div>
        )}

        {/* Solo commander without pods yet */}
        {!isFiltering && extracted.commanders.length > 0 && extracted.pods.length === 0 && (
          <div className="rounded-gmLg border border-dashed border-g-border bg-g-bg/60 px-4 py-6 text-center text-xs text-g-fg-3 flex flex-col items-center gap-1.5">
            <Users className="w-4 h-4 text-g-fg-4" aria-hidden="true" />
            <span>暂无下属小组，招募团队成员后将自动按部门分组呈现</span>
          </div>
        )}

        {/* No filter matches */}
        {noMatches && (
          <div className="rounded-gmLg border border-dashed border-g-border bg-g-bg/70 px-4 py-8 text-center flex flex-col items-center gap-2">
            <span className="text-xs text-g-fg-3">没有匹配当前筛选条件的成员</span>
            <button
              type="button"
              onClick={() => {
                setSearchQuery("");
                setStatusFilter("all");
              }}
              className="px-3 py-1 text-xs font-medium rounded-gm bg-g-bg border border-g-border text-g-fg-2 hover:text-g-fg hover:bg-g-bg-soft transition-colors duration-gm-btn"
            >
              重置筛选
            </button>
          </div>
        )}
      </div>
    </div>
  );
}
