import {
  AlertTriangle,
  Bell,
  Briefcase,
  ChevronDown,
  ChevronRight,
  ChevronsDownUp,
  ChevronsUpDown,
  ClipboardCheck,
  Clock,
  Code2,
  Compass,
  Crown,
  FileSearch,
  FlaskConical,
  Gauge,
  Maximize2,
  Minus,
  Plus,
  Search,
  Shield,
  Terminal,
  User,
  Users,
  X,
} from "lucide-react";
import { AnimatePresence, motion, useReducedMotion } from "motion/react";
import {
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import type { AgentAlarmInfo } from "../../store";
import { isImeComposing } from "../../lib/ime";
import { deriveAgentDot } from "../../utils/agentStatus";
import { LIVE_PHASE_LABEL, LIVE_PHASE_STYLE } from "../../utils/livePhase";
import { getPositionLabel } from "../../utils/role-styles";
import { useAlarmDisplay } from "./alarm";
import {
  buildNodeAccessibleMeta,
  classifyAgentBucket,
  computeLayoutParams,
  computeOrgStats,
  findAncestorIds,
  getRoleIconKind,
  getShortStatusCue,
  layoutHybridTree,
  measureTree,
  resolveRoleColor,
  type AgentRuntimeSignals,
  type LayoutNode,
  type OrgNodeData,
  type OrgViewMode,
  type StatusFilter,
  type StatusPillTone,
} from "./layout";
import { OrgConnectors, type ConnectorTone } from "./OrgConnectors";
import {
  ORG_VIEW_PANEL_IDS,
  ORG_VIEW_TAB_IDS,
  OrgViewSwitch,
} from "./OrgViewSwitch";

const INNER_PAD = 48;

const STATUS_PILL_STYLE: Record<StatusPillTone, string> = {
  error: "bg-g-red-bg text-g-red",
  active: "bg-g-green-bg text-g-green",
  warning: "bg-g-yellow-bg text-g-yellow",
  info: "bg-g-blue-bg text-g-blue",
  purple: "bg-g-purple-bg text-g-purple",
  muted: "bg-g-bg-muted text-g-fg-3",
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

// ── Node Card (Architectural Hybrid Graph) ─────────────────────

function TreeNodeCard({
  node,
  isRoot,
  isSelected,
  isDimmed,
  isSpotlighted,
  hiddenChildCount,
  onSelect,
  onFocusNode,
  onApproval,
  onToggle,
  expanded,
  signals,
  nodeH,
  alarm,
  prefersReducedMotion,
}: {
  node: LayoutNode;
  isRoot: boolean;
  isSelected: boolean;
  isDimmed: boolean;
  isSpotlighted: boolean;
  hiddenChildCount: number;
  onSelect: (id: string) => void;
  onFocusNode: (node: LayoutNode) => void;
  onApproval: (id: string) => void;
  onToggle: () => void;
  expanded: boolean;
  signals: AgentRuntimeSignals;
  nodeH: number;
  alarm?: AgentAlarmInfo;
  prefersReducedMotion: boolean;
}) {
  const compact = nodeH <= 50;
  const hasError = !!signals.healthError;
  const dot = deriveAgentDot({
    healthError: signals.healthError,
    isProcessing: signals.isProcessing,
    disposition: signals.disposition,
    lifecycle: node.status,
  });
  const statusCue = getShortStatusCue(node, signals);
  const hasChildren = !!node.children?.length;
  const positionLabel = getPositionLabel(node.position, node.role);
  const accentColor = resolveRoleColor(node.role, node.position);
  const alarmDisplay = useAlarmDisplay(alarm);
  const live = signals.live;
  const accessible = buildNodeAccessibleMeta(node, signals, alarmDisplay?.label);

  const borderColor = hasError
    ? "rgba(192,39,45,.58)"
    : isSelected
      ? "rgba(79,70,229,.70)"
      : isSpotlighted
        ? "rgba(79,70,229,.48)"
        : isRoot
          ? "rgba(161,77,5,.38)"
          : signals.isProcessing
            ? "rgba(15,122,61,.40)"
            : "rgba(211,215,225,.95)";

  const boxShadow = hasError
    ? "0 0 0 3px rgba(192,39,45,.12), 0 4px 12px -2px rgba(192,39,45,.18)"
    : isSelected
      ? "0 0 0 3px rgba(79,70,229,.16), 0 8px 20px -4px rgba(79,70,229,.18)"
      : isSpotlighted
        ? "0 0 0 3px rgba(79,70,229,.10), 0 6px 16px -4px rgba(23,25,35,.12)"
        : isRoot
          ? "0 1px 2px rgba(23,25,35,.05), 0 6px 16px -6px rgba(161,77,5,.16)"
          : "0 1px 2px rgba(23,25,35,.04), 0 2px 6px -2px rgba(23,25,35,.05)";

  const topAccentColor = hasError
    ? "#c0272d"
    : isSelected
      ? "#4f46e5"
      : isRoot || hasChildren
        ? accentColor
        : null;

  return (
    <motion.div
      data-interactive="true"
      data-selected={isSelected ? "true" : undefined}
      className="absolute rounded-[11px] hw-org-node group"
      initial={
        prefersReducedMotion
          ? { x: node.x, y: node.y, opacity: isDimmed ? 0.24 : 1 }
          : { x: node.x, y: node.y, opacity: 0 }
      }
      animate={{ x: node.x, y: node.y, opacity: isDimmed ? 0.24 : 1 }}
      exit={{ opacity: 0, pointerEvents: "none" }}
      transition={
        prefersReducedMotion
          ? { duration: 0 }
          : {
              x: { type: "spring", stiffness: 340, damping: 34 },
              y: { type: "spring", stiffness: 340, damping: 34 },
              opacity: { duration: 0.18 },
            }
      }
      style={{
        left: 0,
        top: 0,
        width: node.w,
        minHeight: nodeH,
        border: `1px solid ${borderColor}`,
        background: isSelected
          ? "linear-gradient(180deg, rgba(246,247,255,1) 0%, rgba(239,241,255,1) 100%)"
          : isRoot
            ? "linear-gradient(180deg, rgba(255,253,248,1) 0%, rgba(255,255,255,1) 100%)"
            : "rgba(255,255,255,0.98)",
        boxShadow,
        textRendering: "optimizeLegibility",
        WebkitFontSmoothing: "antialiased",
      }}
    >
      {/* Full-card semantic primary button (avoids nested interactive elements) */}
      <button
        type="button"
        onClick={(e) => {
          e.stopPropagation();
          onSelect(node.id);
        }}
        onFocus={() => onFocusNode(node)}
        aria-pressed={isSelected}
        aria-current={isSelected ? "true" : undefined}
        aria-label={accessible.ariaLabel}
        title={accessible.tooltip}
        className="absolute inset-0 w-full h-full rounded-[10px] cursor-pointer focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-g-blue focus-visible:ring-offset-2"
      />

      {/* Clipped decorative hairline accent */}
      {topAccentColor && (
        <div
          aria-hidden="true"
          className="pointer-events-none absolute inset-x-0 top-0 h-[2px] rounded-t-[10px] overflow-hidden"
          style={{
            background: topAccentColor,
            opacity: hasError || isSelected ? 0.9 : 0.65,
          }}
        />
      )}

      {/* Visual card body (clicks pass through to full-card button; sibling controls opt in) */}
      <div className="relative pointer-events-none flex flex-col justify-between h-full">
        {/* Row 1: role avatar + name + error + expand/count + attention/status */}
        <div
          className={`flex items-center ${
            compact ? "gap-1 px-2 pt-1.5" : "gap-1.5 px-2.5 pt-2"
          }`}
        >
          <span
            aria-hidden="true"
            className={`shrink-0 rounded-gmSm flex items-center justify-center font-semibold ${
              compact ? "w-4 h-4 text-[10px]" : "w-5 h-5 text-[10px]"
            }`}
            style={{
              background: `${accentColor}14`,
              color: accentColor,
              boxShadow: `inset 0 0 0 1px ${accentColor}26`,
            }}
          >
            {node.name.charAt(0)}
          </span>
          <span
            className={`min-w-0 font-semibold truncate ${
              compact ? "text-[11px]" : "text-xs"
            } ${isSelected ? "text-g-blue" : "text-g-fg"}`}
          >
            {node.name}
          </span>
          {hasError && (
            <AlertTriangle
              className={`${compact ? "w-3 h-3" : "w-3.5 h-3.5"} shrink-0 text-g-red`}
              aria-hidden="true"
            />
          )}
          {hasChildren && (
            <button
              type="button"
              onPointerDown={(e) => e.stopPropagation()}
              onClick={(e) => {
                e.stopPropagation();
                onToggle();
              }}
              aria-expanded={expanded}
              aria-label={
                expanded
                  ? `收起 ${node.name} 的下属`
                  : `展开 ${node.name} 的 ${hiddenChildCount} 名下属`
              }
              title={expanded ? "收起下属" : `展开 ${hiddenChildCount} 名下属`}
              className="pointer-events-auto relative z-10 text-g-fg-3 hover:text-g-fg hover:bg-g-bg-muted rounded-gmSm px-1 py-0.5 cursor-pointer shrink-0 inline-flex items-center gap-0.5 transition-colors duration-gm-btn focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-g-blue"
            >
              {!expanded && hiddenChildCount > 0 && (
                <span className="text-[10px] font-semibold tabular-nums leading-none whitespace-nowrap">
                  +{hiddenChildCount}
                </span>
              )}
              {expanded ? (
                <ChevronDown
                  className={compact ? "w-3 h-3" : "w-3.5 h-3.5"}
                  aria-hidden="true"
                />
              ) : (
                <ChevronRight
                  className={compact ? "w-3 h-3" : "w-3.5 h-3.5"}
                  aria-hidden="true"
                />
              )}
            </button>
          )}
          <span className="flex-1" />
          {signals.hasUserPing && (
            <Bell
              className="w-3 h-3 text-g-red animate-pulse shrink-0"
              aria-hidden="true"
            />
          )}
          <span
            aria-hidden="true"
            className={`rounded-full shrink-0 ${
              compact ? "w-1.5 h-1.5" : "w-2 h-2"
            } ${dot.dotClass}`}
          />
        </div>

        {/* Row 2: role pill (icon + label) + live phase / status cue + alarm + pending */}
        <div
          className={`flex items-center min-w-0 ${
            compact ? "gap-1 px-2 pb-1.5 pt-0.5" : "gap-1.5 px-2.5 pb-2 pt-1"
          }`}
        >
          {positionLabel ? (
            <span
              className={`inline-flex items-center gap-1 font-medium rounded-gmSm min-w-0 leading-none ${
                compact ? "text-[10px] px-1 py-0.5" : "text-[10px] px-1.5 py-0.5"
              }`}
              style={{
                background: `${accentColor}12`,
                color: accentColor,
              }}
            >
              <RoleGlyph
                role={node.role}
                position={node.position}
                className="w-2.5 h-2.5 shrink-0"
              />
              <span className="truncate whitespace-nowrap">{positionLabel}</span>
            </span>
          ) : (
            <span />
          )}

          {live ? (
            <span
              className={`shrink-0 whitespace-nowrap font-medium rounded-gmSm leading-none inline-flex items-center gap-1 ${
                compact ? "text-[10px] px-1 py-0.5" : "text-[10px] px-1.5 py-0.5"
              } ${LIVE_PHASE_STYLE[live.phase]}`}
            >
              <span
                aria-hidden="true"
                className={`rounded-full bg-current shrink-0 ${
                  compact ? "w-1 h-1" : "w-1.5 h-1.5"
                } ${live.phase === "llm" || live.phase === "subagent" ? "animate-pulse" : ""}`}
              />
              {LIVE_PHASE_LABEL[live.phase]}
            </span>
          ) : statusCue.prominent ? (
            <span
              className={`shrink-0 whitespace-nowrap font-medium rounded-gmSm leading-none inline-flex items-center gap-0.5 ${
                compact ? "text-[10px] px-1 py-0.5" : "text-[10px] px-1.5 py-0.5"
              } ${STATUS_PILL_STYLE[statusCue.tone]}`}
            >
              {statusCue.label}
            </span>
          ) : null}

          <span className="flex-1" />

          {alarmDisplay && (
            <span
              className={`shrink-0 whitespace-nowrap font-medium bg-g-blue-bg text-g-blue rounded-gmSm leading-none inline-flex items-center gap-0.5 tabular-nums ${
                compact ? "text-[10px] px-1 py-0.5" : "text-[10px] px-1.5 py-0.5"
              }`}
            >
              <Clock className="w-2.5 h-2.5 shrink-0" aria-hidden="true" />
              {alarmDisplay.label}
            </span>
          )}

          {signals.pendingCount > 0 && (
            <button
              type="button"
              onPointerDown={(e) => e.stopPropagation()}
              onClick={(e) => {
                e.stopPropagation();
                onApproval(node.id);
              }}
              aria-label={`${node.name} 有 ${signals.pendingCount} 项待审批，点击处理`}
              title={`${signals.pendingCount} 项待审批，点击处理`}
              className={`pointer-events-auto relative z-10 shrink-0 whitespace-nowrap font-semibold bg-g-yellow-bg text-g-yellow border border-g-yellow/25 hover:bg-g-yellow/15 rounded-gmSm cursor-pointer leading-none inline-flex items-center gap-0.5 tabular-nums transition-colors duration-gm-btn focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-g-blue ${
                compact ? "text-[10px] px-1 py-0.5" : "text-[10px] px-1.5 py-0.5"
              }`}
            >
              <ClipboardCheck className="w-2.5 h-2.5 shrink-0" aria-hidden="true" />
              {signals.pendingCount}
            </button>
          )}
        </div>
      </div>
    </motion.div>
  );
}

// ── Zoom Controls ──────────────────────────────────────────────

function ZoomControls({
  scale,
  onZoomIn,
  onZoomOut,
  onResetZoom,
  onFit,
}: {
  scale: number;
  onZoomIn: () => void;
  onZoomOut: () => void;
  onResetZoom: () => void;
  onFit: () => void;
}) {
  const pct = Math.round(scale * 100);
  return (
    <div
      data-interactive="true"
      role="group"
      aria-label="画布缩放控制"
      onPointerDown={(e) => e.stopPropagation()}
      className="absolute bottom-3 right-3 flex items-center gap-0.5 glass rounded-gm border border-g-border/80 p-1 z-20 shadow-gm-md"
    >
      <button
        type="button"
        onClick={onZoomOut}
        title="缩小画布"
        aria-label="缩小画布"
        className="w-7 h-7 rounded-gmSm text-g-fg-3 hover:text-g-fg hover:bg-g-bg-soft active:scale-95 transition-transform duration-gm-btn flex items-center justify-center"
      >
        <Minus className="w-3.5 h-3.5" aria-hidden="true" />
      </button>
      <div className="w-px h-4 bg-g-border" aria-hidden="true" />
      <button
        type="button"
        onClick={onResetZoom}
        title="重置缩放为 100%"
        aria-label={`当前缩放 ${pct}%，点击重置为 100%`}
        className="h-7 min-w-[44px] px-1.5 rounded-gmSm text-[11px] font-mono tabular-nums whitespace-nowrap text-g-fg-2 hover:text-g-fg hover:bg-g-bg-soft active:scale-95 transition-transform duration-gm-btn flex items-center justify-center"
      >
        {pct}%
      </button>
      <div className="w-px h-4 bg-g-border" aria-hidden="true" />
      <button
        type="button"
        onClick={onZoomIn}
        title="放大画布"
        aria-label="放大画布"
        className="w-7 h-7 rounded-gmSm text-g-fg-3 hover:text-g-fg hover:bg-g-bg-soft active:scale-95 transition-transform duration-gm-btn flex items-center justify-center"
      >
        <Plus className="w-3.5 h-3.5" aria-hidden="true" />
      </button>
      <div className="w-px h-4 bg-g-border" aria-hidden="true" />
      <button
        type="button"
        onClick={onFit}
        title="适应画布"
        aria-label="适应画布"
        className="w-7 h-7 rounded-gmSm text-g-fg-3 hover:text-g-fg hover:bg-g-bg-soft active:scale-95 transition-transform duration-gm-btn flex items-center justify-center"
      >
        <Maximize2 className="w-3.5 h-3.5" aria-hidden="true" />
      </button>
    </div>
  );
}

// ── Spotlight Hybrid Org Graph Canvas ──────────────────────────

interface OrgGraphViewProps {
  roots: OrgNodeData[];
  selectedProjectId: string | null;
  selectedAgentId: string | null;
  getSignals: (node: OrgNodeData) => AgentRuntimeSignals;
  agentAlarms: Record<string, AgentAlarmInfo>;
  onSelect: (id: string) => void;
  onApproval: (id: string) => void;
  viewMode: OrgViewMode;
  onViewModeChange: (mode: OrgViewMode) => void;
  hasMeetingBadge?: boolean;
}

function countDescendants(node: LayoutNode): number {
  if (!node.children?.length) return 0;
  let sum = 0;
  for (const c of node.children) {
    sum += 1 + countDescendants(c);
  }
  return sum;
}

export function OrgGraphView({
  roots,
  selectedProjectId,
  selectedAgentId,
  getSignals,
  agentAlarms,
  onSelect,
  onApproval,
  viewMode,
  onViewModeChange,
  hasMeetingBadge,
}: OrgGraphViewProps) {
  const prefersReducedMotion = !!useReducedMotion();
  const [collapsed, setCollapsed] = useState<Set<string>>(() => new Set());
  const [statusFilter, setStatusFilter] = useState<StatusFilter>("all");
  const [searchQuery, setSearchQuery] = useState("");
  const [transform, setTransform] = useState({ scale: 1, tx: 0, ty: 0 });
  const [isDragging, setIsDragging] = useState(false);
  const [isCameraGliding, setIsCameraGliding] = useState(false);
  const dragRef = useRef<{
    startX: number;
    startY: number;
    startTx: number;
    startTy: number;
  } | null>(null);
  const containerRef = useRef<HTMLDivElement>(null);
  const hudRef = useRef<HTMLDivElement>(null);
  const userNavigatedRef = useRef(false);
  const glideTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);

  const stats = useMemo(() => computeOrgStats(roots, getSignals), [roots, getSignals]);
  const params = useMemo(() => computeLayoutParams(roots), [roots]);

  const selectedChainIds = useMemo(
    () => findAncestorIds(roots, selectedAgentId),
    [roots, selectedAgentId],
  );

  const layoutData = useMemo(() => {
    if (!roots.length) return { centeredRoots: [] as LayoutNode[], maxW: 0, maxH: 0 };
    const results = roots.map((r) => layoutHybridTree(r, 0, params));
    const laidOutRoots = results.map((l) => l.root);

    const normalized = laidOutRoots.map((r) => {
      let minX = Infinity;
      (function scanMin(n: LayoutNode) {
        minX = Math.min(minX, n.x);
        n.children?.forEach(scanMin);
      })(r);
      if (Math.abs(minX) < 0.5) return r;
      function shift(n: LayoutNode): LayoutNode {
        return { ...n, x: n.x - minX, children: n.children?.map(shift) };
      }
      return shift(r);
    });

    const measures = normalized.map((r) => measureTree(r, params.nodeH));
    const maxW = Math.max(...measures.map((m) => m.w));
    const maxH = Math.max(...measures.map((m) => m.h));

    const centered = normalized.map((r, i) => {
      const off = (maxW - measures[i].w) / 2;
      if (Math.abs(off) < 0.5) return r;
      function shift(n: LayoutNode): LayoutNode {
        return { ...n, x: n.x + off, children: n.children?.map(shift) };
      }
      return shift(r);
    });

    return { centeredRoots: centered, maxW, maxH };
  }, [roots, params]);

  // All mid-level leads (nodes at depth >= 1 that have children) for 1-click collapse/expand
  const collapsibleLeadIds = useMemo(() => {
    const ids: string[] = [];
    function walk(n: LayoutNode, depth: number) {
      if (depth >= 1 && n.children?.length) ids.push(n.id);
      n.children?.forEach((c) => walk(c, depth + 1));
    }
    layoutData.centeredRoots.forEach((r) => walk(r, 0));
    return ids;
  }, [layoutData.centeredRoots]);

  const allLeadsCollapsed =
    collapsibleLeadIds.length > 0 &&
    collapsibleLeadIds.every((id) => collapsed.has(id));

  const toggleAllLeads = useCallback(() => {
    userNavigatedRef.current = false;
    setCollapsed((prev) => {
      if (allLeadsCollapsed) return new Set();
      const next = new Set(prev);
      for (const id of collapsibleLeadIds) next.add(id);
      return next;
    });
  }, [allLeadsCollapsed, collapsibleLeadIds]);

  const rootIds = useMemo(
    () => new Set(layoutData.centeredRoots.map((r) => r.id)),
    [layoutData.centeredRoots],
  );

  // Spotlight matching across the full tree (status filter + search query)
  const isSpotlightActive = statusFilter !== "all" || searchQuery.trim().length > 0;
  const matchedIds = useMemo(() => {
    if (!isSpotlightActive) return null;
    const q = searchQuery.trim().toLowerCase();
    const hits = new Set<string>();
    function walk(n: LayoutNode) {
      const sig = getSignals(n);
      const statusOk =
        statusFilter === "all" || classifyAgentBucket(n, sig) === statusFilter;
      const textOk =
        !q ||
        [n.name, n.position, n.role, getPositionLabel(n.position, n.role)]
          .join(" ")
          .toLowerCase()
          .includes(q);
      if (statusOk && textOk) hits.add(n.id);
      n.children?.forEach(walk);
    }
    layoutData.centeredRoots.forEach(walk);
    return hits;
  }, [isSpotlightActive, statusFilter, searchQuery, layoutData.centeredRoots, getSignals]);

  // Visible nodes (when spotlighting via search/filter, auto-expand collapsed leads so hits are visible)
  const visible = useMemo(() => {
    const out: LayoutNode[] = [];
    function walk(n: LayoutNode) {
      out.push(n);
      if (n.children && (isSpotlightActive || !collapsed.has(n.id))) {
        n.children.forEach(walk);
      }
    }
    layoutData.centeredRoots.forEach(walk);
    return out;
  }, [layoutData.centeredRoots, collapsed, isSpotlightActive]);

  const connectors = useMemo(() => {
    const out: { parent: LayoutNode; children: LayoutNode[] }[] = [];
    function walk(n: LayoutNode) {
      if (n.children && (isSpotlightActive || !collapsed.has(n.id))) {
        out.push({ parent: n, children: n.children });
        n.children.forEach(walk);
      }
    }
    layoutData.centeredRoots.forEach(walk);
    return out;
  }, [layoutData.centeredRoots, collapsed, isSpotlightActive]);

  const bounds = useMemo(() => {
    if (!visible.length) return null;
    let x1 = Infinity;
    let y1 = Infinity;
    let x2 = -Infinity;
    let y2 = -Infinity;
    for (const n of visible) {
      x1 = Math.min(x1, n.x);
      y1 = Math.min(y1, n.y);
      x2 = Math.max(x2, n.x + n.w);
      y2 = Math.max(y2, n.y + params.nodeH);
    }
    return { x1, y1, x2, y2 };
  }, [visible, params.nodeH]);

  const triggerCameraGlide = useCallback(() => {
    if (prefersReducedMotion) return;
    if (glideTimerRef.current) clearTimeout(glideTimerRef.current);
    setIsCameraGliding(true);
    glideTimerRef.current = setTimeout(() => {
      setIsCameraGliding(false);
      glideTimerRef.current = null;
    }, 240);
  }, [prefersReducedMotion]);

  useEffect(() => {
    return () => {
      if (glideTimerRef.current) clearTimeout(glideTimerRef.current);
    };
  }, []);

  const getSafeTopClearance = useCallback(() => {
    const hudH = hudRef.current?.offsetHeight ?? 44;
    const baseTop = hasMeetingBadge ? 44 : 10;
    return baseTop + hudH + 16;
  }, [hasMeetingBadge]);

  const computeFitTransform = useCallback(() => {
    const el = containerRef.current;
    if (!el || !bounds) return null;
    const vw = el.clientWidth;
    const vh = el.clientHeight;
    if (vw === 0 || vh === 0) return null;
    const padX = 36;
    const padTop = getSafeTopClearance();
    const padBottom = 56;
    const bw = bounds.x2 - bounds.x1;
    const bh = bounds.y2 - bounds.y1;
    if (bw <= 0 || bh <= 0) return null;

    const scale = Math.max(
      0.55,
      Math.min((vw - padX * 2) / bw, (vh - padTop - padBottom) / bh, 1.35),
    );
    const cx = (bounds.x1 + bounds.x2) / 2;
    const cy = (bounds.y1 + bounds.y2) / 2;
    const centerY = padTop + (vh - padTop - padBottom) / 2;

    return {
      scale,
      tx: vw / 2 - (INNER_PAD + cx) * scale,
      ty: centerY - (INNER_PAD + cy) * scale,
    };
  }, [bounds, getSafeTopClearance]);

  /** Smoothly fly camera to center a specific LayoutNode (used by Search Enter). */
  const focusNode = useCallback(
    (node: LayoutNode) => {
      const el = containerRef.current;
      if (!el) return;
      const vw = el.clientWidth;
      const vh = el.clientHeight;
      if (vw === 0 || vh === 0) return;
      const targetScale = Math.max(transform.scale, 1.05);
      const cx = node.x + node.w / 2;
      const cy = node.y + params.nodeH / 2;
      triggerCameraGlide();
      setTransform({
        scale: targetScale,
        tx: vw / 2 - (INNER_PAD + cx) * targetScale,
        ty: vh / 2 - (INNER_PAD + cy) * targetScale,
      });
    },
    [transform.scale, params.nodeH, triggerCameraGlide],
  );

  /** WCAG 2.2 AA Focus Not Obscured: pan only if focused node is outside safe viewport. */
  const ensureNodeInView = useCallback(
    (node: LayoutNode) => {
      const el = containerRef.current;
      if (!el) return;
      const vw = el.clientWidth;
      const vh = el.clientHeight;
      if (vw === 0 || vh === 0) return;
      const safeTop = getSafeTopClearance();
      const safeBottom = vh - 56;
      const safeLeft = 16;
      const safeRight = vw - 16;

      setTransform((prev) => {
        const sx1 = prev.tx + (INNER_PAD + node.x) * prev.scale;
        const sy1 = prev.ty + (INNER_PAD + node.y) * prev.scale;
        const sx2 = sx1 + node.w * prev.scale;
        const sy2 = sy1 + params.nodeH * prev.scale;

        let dx = 0;
        let dy = 0;
        if (sx1 < safeLeft) dx = safeLeft - sx1;
        else if (sx2 > safeRight) dx = safeRight - sx2;
        if (sy1 < safeTop) dy = safeTop - sy1;
        else if (sy2 > safeBottom) dy = safeBottom - sy2;

        if (dx === 0 && dy === 0) return prev;
        triggerCameraGlide();
        return {
          ...prev,
          tx: prev.tx + dx,
          ty: prev.ty + dy,
        };
      });
    },
    [getSafeTopClearance, params.nodeH, triggerCameraGlide],
  );

  // Reset manual-pan memory when switching projects
  useEffect(() => {
    userNavigatedRef.current = false;
  }, [selectedProjectId]);

  const treeW = layoutData.maxW;
  const treeH = layoutData.maxH;
  useLayoutEffect(() => {
    if (!roots.length || userNavigatedRef.current) return;
    const rafId = requestAnimationFrame(() => {
      const t = computeFitTransform();
      if (t) setTransform(t);
    });
    return () => cancelAnimationFrame(rafId);
  }, [roots.length, selectedProjectId, treeW, treeH, allLeadsCollapsed, hasMeetingBadge]); // eslint-disable-line react-hooks/exhaustive-deps

  useEffect(() => {
    const el = containerRef.current;
    if (!el) return;
    let prevW = el.clientWidth;
    let prevH = el.clientHeight;
    const ro = new ResizeObserver(() => {
      const w = el.clientWidth;
      const h = el.clientHeight;
      if (Math.abs(w - prevW) > 2 || Math.abs(h - prevH) > 2) {
        prevW = w;
        prevH = h;
        if (!userNavigatedRef.current) {
          const t = computeFitTransform();
          if (t) setTransform(t);
        }
      }
    });
    ro.observe(el);
    return () => ro.disconnect();
  }, [computeFitTransform]);

  useEffect(() => {
    const el = containerRef.current;
    if (!el) return;
    const onWheel = (e: WheelEvent) => {
      e.preventDefault();
      userNavigatedRef.current = true;
      const rect = el.getBoundingClientRect();
      const cx = e.clientX - rect.left;
      const cy = e.clientY - rect.top;

      setTransform((prev) => {
        const wx = (cx - prev.tx) / prev.scale - INNER_PAD;
        const wy = (cy - prev.ty) / prev.scale - INNER_PAD;
        const factor = e.deltaY > 0 ? 0.92 : 1.08;
        const ns = Math.max(0.35, Math.min(2.8, prev.scale * factor));
        return {
          scale: ns,
          tx: cx - (INNER_PAD + wx) * ns,
          ty: cy - (INNER_PAD + wy) * ns,
        };
      });
    };
    el.addEventListener("wheel", onWheel, { passive: false });
    return () => el.removeEventListener("wheel", onWheel);
  }, []);

  const handlePointerDown = useCallback(
    (e: React.PointerEvent) => {
      if ((e.target as HTMLElement).closest("[data-interactive]")) return;
      setIsCameraGliding(false);
      setIsDragging(true);
      dragRef.current = {
        startX: e.clientX,
        startY: e.clientY,
        startTx: transform.tx,
        startTy: transform.ty,
      };
      (e.currentTarget as HTMLElement).setPointerCapture(e.pointerId);
    },
    [transform.tx, transform.ty],
  );

  const handlePointerMove = useCallback((e: React.PointerEvent) => {
    const d = dragRef.current;
    if (!d) return;
    if (Math.abs(e.clientX - d.startX) > 3 || Math.abs(e.clientY - d.startY) > 3) {
      userNavigatedRef.current = true;
    }
    setTransform((prev) => ({
      ...prev,
      tx: d.startTx + (e.clientX - d.startX),
      ty: d.startTy + (e.clientY - d.startY),
    }));
  }, []);

  const handlePointerUp = useCallback(() => {
    dragRef.current = null;
    setIsDragging(false);
  }, []);

  const fitToView = useCallback(() => {
    userNavigatedRef.current = false;
    const t = computeFitTransform();
    if (t) {
      triggerCameraGlide();
      setTransform(t);
    }
  }, [computeFitTransform, triggerCameraGlide]);

  const resetZoom = useCallback(() => {
    userNavigatedRef.current = true;
    triggerCameraGlide();
    setTransform((p) => {
      const el = containerRef.current;
      if (!el) return { ...p, scale: 1 };
      const cx = el.clientWidth / 2;
      const cy = el.clientHeight / 2;
      const wx = (cx - p.tx) / p.scale - INNER_PAD;
      const wy = (cy - p.ty) / p.scale - INNER_PAD;
      return {
        scale: 1,
        tx: cx - (INNER_PAD + wx),
        ty: cy - (INNER_PAD + wy),
      };
    });
  }, [triggerCameraGlide]);

  const zoomIn = useCallback(() => {
    userNavigatedRef.current = true;
    setTransform((p) => {
      const el = containerRef.current;
      if (!el) return p;
      const cx = el.clientWidth / 2;
      const cy = el.clientHeight / 2;
      const wx = (cx - p.tx) / p.scale - INNER_PAD;
      const wy = (cy - p.ty) / p.scale - INNER_PAD;
      const ns = Math.min(2.8, p.scale * 1.25);
      return {
        scale: ns,
        tx: cx - (INNER_PAD + wx) * ns,
        ty: cy - (INNER_PAD + wy) * ns,
      };
    });
  }, []);

  const zoomOut = useCallback(() => {
    userNavigatedRef.current = true;
    setTransform((p) => {
      const el = containerRef.current;
      if (!el) return p;
      const cx = el.clientWidth / 2;
      const cy = el.clientHeight / 2;
      const wx = (cx - p.tx) / p.scale - INNER_PAD;
      const wy = (cy - p.ty) / p.scale - INNER_PAD;
      const ns = Math.max(0.35, p.scale * 0.8);
      return {
        scale: ns,
        tx: cx - (INNER_PAD + wx) * ns,
        ty: cy - (INNER_PAD + wy) * ns,
      };
    });
  }, []);

  const nodeById = useMemo(() => {
    const map = new Map<string, LayoutNode>();
    for (const n of visible) map.set(n.id, n);
    return map;
  }, [visible]);

  const getEdgeTone = useCallback(
    (childId: string): ConnectorTone => {
      const n = nodeById.get(childId);
      if (!n) return "normal";
      const sig = getSignals(n);
      if (sig.healthError) return "error";
      if (selectedChainIds.has(childId)) return "selected";
      if (
        sig.isProcessing ||
        (sig.live?.phase && sig.live.phase !== "idle" && sig.live.phase !== "waiting")
      ) {
        return "active";
      }
      return "normal";
    },
    [nodeById, getSignals, selectedChainIds],
  );

  const hudPills: Array<{
    key: StatusFilter;
    label: string;
    count: number;
    dotClass?: string;
    alert?: boolean;
    hidden?: boolean;
  }> = [
    { key: "all", label: "全部", count: stats.total },
    { key: "active", label: "运行", count: stats.active, dotClass: "bg-g-green-vivid" },
    { key: "waiting", label: "等待", count: stats.waiting, dotClass: "bg-g-blue-vivid" },
    {
      key: "error",
      label: "异常",
      count: stats.error,
      dotClass: "bg-g-red",
      alert: stats.error > 0,
      hidden: stats.error === 0 && statusFilter !== "error",
    },
  ];

  return (
    <div
      ref={containerRef}
      className={`w-full h-full overflow-hidden relative select-none hw-tab-in bg-app-tint ${
        isDragging ? "cursor-grabbing" : "cursor-grab"
      }`}
      style={{ touchAction: "none" }}
      onPointerDown={handlePointerDown}
      onPointerMove={handlePointerMove}
      onPointerUp={handlePointerUp}
    >
      {/* Unified responsive floating HUD (reflows cleanly without overlapping on narrow panes) */}
      <div
        ref={hudRef}
        className={`absolute inset-x-3 z-20 flex flex-wrap items-center justify-between gap-2 pointer-events-none ${
          hasMeetingBadge ? "top-11" : "top-2.5"
        }`}
      >
        {/* Status filter pills */}
        <div
          data-interactive="true"
          role="group"
          aria-label="成员状态筛选"
          onPointerDown={(e) => e.stopPropagation()}
          className="pointer-events-auto flex flex-wrap items-center gap-0.5 glass rounded-full border border-g-border/80 px-1.5 py-1 shadow-gm-sm"
        >
          {hudPills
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
                  title={
                    pill.key === "all"
                      ? "显示全部成员"
                      : `聚光高亮「${pill.label}」成员（保留架构连线）`
                  }
                  className={`inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-[11px] font-medium whitespace-nowrap transition-colors duration-gm-btn tabular-nums ${
                    active
                      ? pill.alert
                        ? "bg-g-red text-white shadow-gm-sm"
                        : "bg-g-fg text-white shadow-gm-sm"
                      : pill.alert
                        ? "bg-g-red-bg text-g-red hover:bg-g-red/15"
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

        {/* Search + Fold + ViewSwitch cluster */}
        <div
          data-interactive="true"
          onPointerDown={(e) => e.stopPropagation()}
          className="pointer-events-auto flex flex-wrap items-center gap-1.5 ml-auto"
        >
          {/* Instant Spotlight Search (Enter jumps camera to first match) */}
          <div className="relative flex items-center glass rounded-full border border-g-border/80 shadow-gm-sm focus-within:border-g-blue focus-within:ring-2 focus-within:ring-g-blue/20 focus-within:bg-g-bg transition-colors duration-gm-btn">
            <Search
              className="w-3.5 h-3.5 text-g-fg-4 absolute left-2.5 pointer-events-none"
              aria-hidden="true"
            />
            <input
              type="text"
              value={searchQuery}
              onChange={(e) => setSearchQuery(e.target.value)}
              onKeyDown={(e) => {
                if (isImeComposing(e)) return;
                if (e.key === "Escape" && searchQuery) {
                  setSearchQuery("");
                } else if (e.key === "Enter" && matchedIds && matchedIds.size > 0) {
                  const firstHit = visible.find((n) => matchedIds.has(n.id));
                  if (firstHit) {
                    focusNode(firstHit);
                    onSelect(firstHit.id);
                  }
                }
              }}
              placeholder="定位成员…"
              aria-label="在架构图中定位成员"
              className="w-32 sm:w-36 pl-7 pr-6 py-1 text-[11px] bg-transparent rounded-full text-g-fg placeholder-g-fg-4 focus:outline-none"
            />
            {searchQuery && (
              <button
                type="button"
                onClick={() => setSearchQuery("")}
                title="清空搜索"
                aria-label="清空搜索"
                className="absolute right-1.5 p-0.5 rounded-full text-g-fg-4 hover:text-g-fg hover:bg-g-bg-muted/80 transition-colors duration-gm-btn"
              >
                <X className="w-3 h-3" aria-hidden="true" />
              </button>
            )}
          </div>

          {/* Fold / unfold all mid-level leaf columns */}
          {collapsibleLeadIds.length > 0 && (
            <button
              type="button"
              onClick={toggleAllLeads}
              aria-pressed={allLeadsCollapsed}
              aria-label={allLeadsCollapsed ? "展开所有下属成员" : "折叠下属，只看管理骨架"}
              title={allLeadsCollapsed ? "展开所有下属成员" : "折叠下属，只看管理骨架"}
              className={`glass rounded-full border shadow-gm-sm px-2.5 py-1 text-[11px] font-medium whitespace-nowrap transition-colors duration-gm-btn inline-flex items-center gap-1 ${
                allLeadsCollapsed
                  ? "border-g-blue/50 text-g-blue bg-g-blue-bg/90"
                  : "border-g-border/80 text-g-fg-3 hover:text-g-fg hover:bg-g-bg"
              }`}
            >
              {allLeadsCollapsed ? (
                <ChevronsUpDown className="w-3.5 h-3.5 shrink-0" aria-hidden="true" />
              ) : (
                <ChevronsDownUp className="w-3.5 h-3.5 shrink-0" aria-hidden="true" />
              )}
              <span className="hidden sm:inline">
                {allLeadsCollapsed ? "展开全员" : "只看骨架"}
              </span>
            </button>
          )}

          <OrgViewSwitch
            viewMode={viewMode}
            onChange={onViewModeChange}
            className="glass shadow-gm-sm"
          />
        </div>
      </div>

      {/* Screen reader status summary when spotlight filtering */}
      <span className="sr-only" role="status" aria-live="polite" aria-atomic="true">
        {isSpotlightActive && matchedIds
          ? `已筛选出 ${matchedIds.size} 名成员，共 ${stats.total} 名`
          : ""}
      </span>

      {/* Main pan/zoom canvas */}
      <div
        role="tabpanel"
        id={ORG_VIEW_PANEL_IDS.graph}
        aria-labelledby={ORG_VIEW_TAB_IDS.graph}
        className="w-full h-full relative"
      >
        <div
          className="absolute"
          style={{
            transform: `translate3d(${Math.round(transform.tx)}px, ${Math.round(
              transform.ty,
            )}px, 0) scale(${transform.scale})`,
            transformOrigin: "0 0",
            transition:
              isCameraGliding && !prefersReducedMotion
                ? "transform 220ms cubic-bezier(0.22, 1, 0.36, 1)"
                : undefined,
          }}
        >
          <div
            className="relative"
            style={{
              width: Math.max(layoutData.maxW + INNER_PAD * 2, 400),
              height: Math.max(layoutData.maxH + INNER_PAD * 2, 300),
              padding: INNER_PAD,
            }}
          >
            <div
              className="relative"
              style={{ width: layoutData.maxW, height: layoutData.maxH }}
            >
              <div
                key={`${params.nodeH}|${visible.map((n) => `${n.id}:${n.x}:${n.y}`).join(",")}`}
                className="hw-org-lines"
              >
                {connectors.map(({ parent, children }) => {
                  const anyHit =
                    !matchedIds ||
                    matchedIds.has(parent.id) ||
                    children.some((c) => matchedIds.has(c.id));
                  return (
                    <OrgConnectors
                      key={parent.id}
                      parent={parent}
                      children={children}
                      nodeH={params.nodeH}
                      strokeWidth={params.strokeWidth}
                      getEdgeTone={getEdgeTone}
                      dimmed={isSpotlightActive && !anyHit}
                    />
                  );
                })}
              </div>

              <AnimatePresence initial={false}>
                {visible.map((n) => {
                  const isHit = !matchedIds || matchedIds.has(n.id);
                  return (
                    <TreeNodeCard
                      key={n.id}
                      node={n}
                      isRoot={rootIds.has(n.id)}
                      isSelected={selectedAgentId === n.id}
                      isDimmed={isSpotlightActive && !isHit}
                      isSpotlighted={isSpotlightActive && isHit}
                      hiddenChildCount={countDescendants(n)}
                      onSelect={onSelect}
                      onFocusNode={ensureNodeInView}
                      onApproval={onApproval}
                      signals={getSignals(n)}
                      onToggle={() => {
                        setCollapsed((prev) => {
                          const next = new Set(prev);
                          if (next.has(n.id)) next.delete(n.id);
                          else next.add(n.id);
                          return next;
                        });
                      }}
                      expanded={isSpotlightActive || !collapsed.has(n.id)}
                      nodeH={params.nodeH}
                      alarm={agentAlarms[n.id]}
                      prefersReducedMotion={prefersReducedMotion}
                    />
                  );
                })}
              </AnimatePresence>
            </div>
          </div>
        </div>
      </div>

      {/* Spotlight empty-match toast */}
      {isSpotlightActive && matchedIds && matchedIds.size === 0 && (
        <div
          data-interactive="true"
          role="status"
          onPointerDown={(e) => e.stopPropagation()}
          className="absolute bottom-3 left-3 z-20 glass rounded-full border border-g-border/80 shadow-gm-md px-3 py-1.5 text-xs text-g-fg-2 flex items-center gap-2"
        >
          <span>无匹配成员</span>
          <button
            type="button"
            onClick={() => {
              setSearchQuery("");
              setStatusFilter("all");
            }}
            className="text-g-blue hover:underline font-medium whitespace-nowrap"
          >
            重置筛选
          </button>
        </div>
      )}

      <ZoomControls
        scale={transform.scale}
        onZoomIn={zoomIn}
        onZoomOut={zoomOut}
        onResetZoom={resetZoom}
        onFit={fitToView}
      />
    </div>
  );
}
