import { useCallback, useMemo, useState } from "react";
import {
  AlertTriangle,
  ChevronDown,
  ChevronRight,
  Clock,
  Search,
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
  ROLE_COLORS,
  computeOrgStats,
  computePodPulse,
  extractPods,
  filterExtractedPods,
  type AgentRuntimeSignals,
  type OrgNodeData,
  type OrgViewMode,
  type PodGroup,
  type StatusFilter,
} from "./layout";
import { OrgViewSwitch } from "./OrgViewSwitch";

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

// ── Shared Telemetry Badges ────────────────────────────────────

function AlarmPill({ alarm }: { alarm?: AgentAlarmInfo }) {
  const display = useAlarmDisplay(alarm);
  if (!display) return null;
  return (
    <span
      title={display.title}
      className="shrink-0 inline-flex items-center gap-0.5 text-[10px] font-medium px-1.5 py-0.5 rounded-gm bg-g-blue-bg text-g-blue leading-none tabular-nums"
    >
      <Clock className="w-2.5 h-2.5" />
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
      className={`shrink-0 inline-flex items-center gap-1 text-[10px] font-medium px-1.5 py-0.5 rounded-gm leading-none ${LIVE_PHASE_STYLE[live.phase]}`}
    >
      <span
        className={`w-1.5 h-1.5 rounded-full bg-current ${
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
  onApproval,
}: {
  node: OrgNodeData;
  signals: AgentRuntimeSignals;
  alarm?: AgentAlarmInfo;
  onApproval: (id: string) => void;
}) {
  const dot = deriveAgentDot({
    healthError: signals.healthError,
    isProcessing: signals.isProcessing,
    disposition: signals.disposition,
    lifecycle: node.status,
  });

  return (
    <div className="shrink-0 flex items-center gap-1.5">
      <LivePhaseBadge live={signals.live} />
      <AlarmPill alarm={alarm} />
      {signals.pendingCount > 0 && (
        <button
          type="button"
          onClick={(e) => {
            e.stopPropagation();
            onApproval(node.id);
          }}
          title={`${signals.pendingCount} 项待审批`}
          className="shrink-0 text-[10px] font-semibold px-1.5 py-0.5 rounded-gm bg-g-yellow-bg text-g-yellow hover:bg-g-yellow/20 leading-none tabular-nums transition-colors"
        >
          {signals.pendingCount}
        </button>
      )}
      {signals.hasUserPing && (
        <span
          title="有发给你的消息/提醒"
          className="w-1.5 h-1.5 rounded-full bg-g-red animate-pulse shrink-0"
        />
      )}
      <span
        title={dot.title}
        className={`w-2 h-2 rounded-full shrink-0 ${dot.dotClass}`}
      />
    </div>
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
  const accentColor = ROLE_COLORS[node.role] || "#d97706";
  const positionLabel = getPositionLabel(node.position, node.role);
  const hasError = !!signals.healthError;

  return (
    <div
      role="button"
      tabIndex={0}
      onClick={() => onSelect(node.id)}
      onKeyDown={(e) => {
        if (e.key === "Enter" || e.key === " ") {
          e.preventDefault();
          onSelect(node.id);
        }
      }}
      className={`group relative rounded-gmLg border bg-g-bg px-3.5 py-2.5 flex items-center gap-2.5 cursor-pointer transition-all duration-150 ${
        hasError
          ? "border-g-red/55 ring-2 ring-g-red/10 shadow-gm-sm"
          : isSelected
            ? "border-g-blue/60 bg-g-blue/[0.04] ring-2 ring-g-blue/10 shadow-gm-sm"
            : "border-g-border shadow-gm-sm hover:border-g-fg-4/60 hover:bg-g-bg-soft/40"
      }`}
    >
      <span
        className="w-7 h-7 shrink-0 rounded-gm flex items-center justify-center text-xs font-semibold"
        style={{ background: `${accentColor}18`, color: accentColor }}
      >
        {node.name.charAt(0)}
      </span>

      <div className="min-w-0 flex-1 flex items-center gap-2">
        <span className="text-[13px] font-semibold text-g-fg truncate">
          {node.name}
        </span>
        {positionLabel && (
          <span
            className="text-[10px] font-medium px-1.5 py-0.5 rounded-gm truncate max-w-[14rem]"
            style={{ background: `${accentColor}14`, color: accentColor }}
          >
            {positionLabel}
          </span>
        )}
        {hasError && (
          <span
            title={`模型/LLM 调用出错：${signals.healthError}`}
            className="shrink-0 text-g-red inline-flex items-center"
          >
            <AlertTriangle className="w-3.5 h-3.5" />
          </span>
        )}
      </div>

      <AgentTelemetry
        node={node}
        signals={signals}
        alarm={alarm}
        onApproval={onApproval}
      />
    </div>
  );
}

// ── Member Row (recursive for depth >= 3) ──────────────────────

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
      {members.map((member) => {
        const signals = getSignals(member);
        const isSelected = selectedAgentId === member.id;
        const accentColor = ROLE_COLORS[member.role] || "#6b7280";
        const positionLabel = getPositionLabel(member.position, member.role);
        const hasError = !!signals.healthError;

        return (
          <div key={member.id}>
            <div
              role="button"
              tabIndex={0}
              onClick={() => onSelect(member.id)}
              onKeyDown={(e) => {
                if (e.key === "Enter" || e.key === " ") {
                  e.preventDefault();
                  onSelect(member.id);
                }
              }}
              style={{ paddingLeft: `${12 + nestedDepth * 14}px` }}
              className={`pr-3 py-2 flex items-center gap-2 cursor-pointer border-t border-g-border/50 transition-colors ${
                hasError
                  ? "bg-g-red/[0.04] hover:bg-g-red/[0.07]"
                  : isSelected
                    ? "bg-g-blue/[0.07]"
                    : "hover:bg-g-bg-soft/80"
              }`}
            >
              {nestedDepth > 0 && (
                <span className="w-2 h-3 border-l border-b border-g-border rounded-bl-[3px] -mt-2 shrink-0" />
              )}

              <span
                className="w-5 h-5 shrink-0 rounded-gm flex items-center justify-center text-[10px] font-semibold"
                style={{ background: `${accentColor}16`, color: accentColor }}
              >
                {member.name.charAt(0)}
              </span>

              <div className="min-w-0 flex-1">
                <div className="flex items-center gap-1.5">
                  <span
                    className={`text-xs truncate ${
                      isSelected ? "font-semibold text-g-blue" : "font-medium text-g-fg"
                    }`}
                  >
                    {member.name}
                  </span>
                  {hasError && (
                    <span
                      title={`模型/LLM 调用出错：${signals.healthError}`}
                      className="shrink-0 text-g-red inline-flex items-center"
                    >
                      <AlertTriangle className="w-3 h-3" />
                    </span>
                  )}
                </div>
                {positionLabel && (
                  <div
                    title={positionLabel}
                    className="text-[11px] text-g-fg-3 truncate leading-tight mt-0.5"
                  >
                    {positionLabel}
                  </div>
                )}
              </div>

              <AgentTelemetry
                node={member}
                signals={signals}
                alarm={agentAlarms[member.id]}
                onApproval={onApproval}
              />
            </div>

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
        );
      })}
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
  const accentColor = ROLE_COLORS[lead.role] || "#4f46e5";
  const leadPosition = getPositionLabel(lead.position, lead.role);
  const leadSelected = selectedAgentId === lead.id;
  const hasMembers = pod.members.length > 0;
  const podHasError = pulse.error > 0;

  return (
    <div
      className={`rounded-gmLg border bg-g-bg shadow-gm-sm overflow-hidden flex flex-col transition-all duration-150 ${
        podHasError
          ? "border-g-red/50 ring-1 ring-g-red/10"
          : leadSelected
            ? "border-g-blue/55 ring-1 ring-g-blue/15"
            : "border-g-border hover:border-g-fg-4/55"
      }`}
    >
      {/* Top department accent stripe */}
      <div
        className="h-[2.5px] w-full shrink-0"
        style={{ background: podHasError ? "#e5484d" : accentColor, opacity: 0.78 }}
      />

      {/* Lead header row */}
      <div
        role="button"
        tabIndex={0}
        onClick={() => onSelect(lead.id)}
        onKeyDown={(e) => {
          if (e.key === "Enter" || e.key === " ") {
            e.preventDefault();
            onSelect(lead.id);
          }
        }}
        className={`px-3 py-2.5 flex items-center gap-2 cursor-pointer transition-colors ${
          leadSelected ? "bg-g-blue/[0.06]" : "bg-g-bg-soft/45 hover:bg-g-bg-soft"
        }`}
      >
        <span
          className="w-6 h-6 shrink-0 rounded-gm flex items-center justify-center text-[11px] font-semibold"
          style={{ background: `${accentColor}18`, color: accentColor }}
        >
          {lead.name.charAt(0)}
        </span>

        <div className="min-w-0 flex-1">
          <div className="flex items-center gap-1.5">
            <span
              className={`text-[13px] font-semibold truncate ${
                leadSelected ? "text-g-blue" : "text-g-fg"
              }`}
            >
              {lead.name}
            </span>
            {leadSignals.healthError && (
              <span
                title={`模型/LLM 调用出错：${leadSignals.healthError}`}
                className="shrink-0 text-g-red inline-flex items-center"
              >
                <AlertTriangle className="w-3.5 h-3.5" />
              </span>
            )}
          </div>
          {leadPosition && (
            <div
              title={leadPosition}
              className="text-[11px] text-g-fg-3 truncate leading-tight mt-0.5"
            >
              {leadPosition}
            </div>
          )}
        </div>

        <AgentTelemetry
          node={lead}
          signals={leadSignals}
          alarm={agentAlarms[lead.id]}
          onApproval={onApproval}
        />

        {hasMembers && (
          <button
            type="button"
            onClick={(e) => {
              e.stopPropagation();
              onToggleCollapse(pod.id);
            }}
            title={isCollapsed ? "展开小组成员" : "收起小组成员"}
            className="shrink-0 ml-0.5 px-1 py-0.5 rounded-gm text-[10px] font-medium text-g-fg-3 hover:text-g-fg hover:bg-g-bg-muted transition-colors inline-flex items-center gap-0.5 tabular-nums"
          >
            <span>{pod.totalCount - 1}</span>
            {isCollapsed ? (
              <ChevronRight className="w-3 h-3" />
            ) : (
              <ChevronDown className="w-3 h-3" />
            )}
          </button>
        )}
      </div>

      {/* Member list or collapsed summary */}
      {hasMembers && !isCollapsed && (
        <div className="bg-g-bg">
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
          className="px-3 py-1.5 border-t border-g-border/50 bg-g-bg-soft/30 hover:bg-g-bg-soft/70 text-[11px] text-g-fg-3 flex items-center justify-between transition-colors"
        >
          <span>已折叠 {pod.totalCount - 1} 名成员</span>
          <span className="flex items-center gap-2 tabular-nums">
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
    </div>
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
        className={`shrink-0 border-b border-g-border bg-g-bg/95 backdrop-blur-sm px-3.5 py-2 flex flex-wrap items-center justify-between gap-2 ${
          hasMeetingBadge ? "pt-11" : ""
        }`}
      >
        {/* Status filter pills */}
        <div className="flex flex-wrap items-center gap-1">
          {filterPills
            .filter((p) => !p.hidden)
            .map((pill) => {
              const active = statusFilter === pill.key;
              return (
                <button
                  key={pill.key}
                  type="button"
                  onClick={() =>
                    setStatusFilter((curr) =>
                      curr === pill.key && pill.key !== "all" ? "all" : pill.key,
                    )
                  }
                  className={`inline-flex items-center gap-1.5 px-2 py-1 rounded-gm text-[11px] font-medium transition-colors tabular-nums ${
                    active
                      ? pill.alert
                        ? "bg-g-red text-white shadow-gm-sm"
                        : "bg-g-fg text-white shadow-gm-sm"
                      : pill.alert
                        ? "bg-g-red/10 text-g-red border border-g-red/30 hover:bg-g-red/15"
                        : "text-g-fg-3 hover:text-g-fg hover:bg-g-bg-muted/80"
                  }`}
                >
                  {pill.dotClass && (
                    <span
                      className={`w-1.5 h-1.5 rounded-full shrink-0 ${
                        active ? "bg-white" : pill.dotClass
                      }`}
                    />
                  )}
                  <span>{pill.label}</span>
                  <span
                    className={`text-[10px] ${
                      active ? "text-white/80" : "text-g-fg-4"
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
            <Search className="w-3.5 h-3.5 text-g-fg-4 absolute left-2 pointer-events-none" />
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
              className="w-32 sm:w-40 pl-7 pr-6 py-1 text-xs bg-g-bg-soft border border-g-border rounded-gm text-g-fg placeholder-g-fg-4 focus:outline-none focus:bg-g-bg focus:border-g-blue/60 focus:ring-2 focus:ring-g-blue/15 transition-all"
            />
            {searchQuery && (
              <button
                type="button"
                onClick={() => setSearchQuery("")}
                title="清空搜索"
                className="absolute right-1.5 text-g-fg-4 hover:text-g-fg p-0.5 rounded"
              >
                <X className="w-3 h-3" />
              </button>
            )}
          </div>

          <OrgViewSwitch viewMode={viewMode} onChange={onViewModeChange} />
        </div>
      </div>

      {/* Scrollable Mission Control Body */}
      <div className="flex-1 overflow-y-auto px-3.5 py-3 space-y-3">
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
            <Users className="w-4 h-4 text-g-fg-4" />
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
              className="px-2.5 py-1 text-xs font-medium rounded-gm bg-g-bg border border-g-border text-g-fg-2 hover:text-g-fg hover:bg-g-bg-soft transition-colors"
            >
              重置筛选
            </button>
          </div>
        )}
      </div>
    </div>
  );
}
