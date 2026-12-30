import { ChevronsDownUp, ChevronsUpDown, Search, X } from "lucide-react";
import { AnimatePresence, motion } from "motion/react";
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
  ROLE_COLORS,
  classifyAgentBucket,
  computeLayoutParams,
  computeOrgStats,
  layoutHybridTree,
  measureTree,
  type AgentRuntimeSignals,
  type LayoutNode,
  type OrgNodeData,
  type OrgViewMode,
  type StatusFilter,
} from "./layout";
import { OrgConnectors } from "./OrgConnectors";
import { OrgViewSwitch } from "./OrgViewSwitch";

const INNER_PAD = 48;

// ── Node Card (Architectural Hybrid Graph) ─────────────────────

function TreeNodeCard({
  node,
  isRoot,
  isSelected,
  isDimmed,
  isSpotlighted,
  hiddenChildCount,
  onSelect,
  onApproval,
  onToggle,
  expanded,
  signals,
  nodeH,
  alarm,
}: {
  node: LayoutNode;
  isRoot: boolean;
  isSelected: boolean;
  isDimmed: boolean;
  isSpotlighted: boolean;
  hiddenChildCount: number;
  onSelect: (id: string) => void;
  onApproval: (id: string) => void;
  onToggle: () => void;
  expanded: boolean;
  signals: AgentRuntimeSignals;
  nodeH: number;
  alarm?: AgentAlarmInfo;
}) {
  const compact = nodeH < 50;
  const hasError = !!signals.healthError;
  const dot = deriveAgentDot({
    healthError: signals.healthError,
    isProcessing: signals.isProcessing,
    disposition: signals.disposition,
    lifecycle: node.status,
  });
  const hasChildren = !!node.children?.length;
  const positionLabel = getPositionLabel(node.position, node.role);
  const accentColor = ROLE_COLORS[node.role] || "#6b7280";
  const alarmDisplay = useAlarmDisplay(alarm);
  const live = signals.live;

  const borderColor = hasError
    ? "rgba(229,72,77,.62)"
    : isSelected
      ? "rgba(79,70,229,.65)"
      : isSpotlighted
        ? "rgba(79,70,229,.50)"
        : isRoot
          ? "rgba(217,119,6,.42)"
          : signals.isProcessing
            ? "rgba(24,154,82,.38)"
            : "rgba(214,219,230,.95)";

  const boxShadow = hasError
    ? "0 0 0 3px rgba(229,72,77,.14), 0 4px 14px -2px rgba(229,72,77,.22)"
    : isSelected
      ? "0 0 0 3px rgba(79,70,229,.14), 0 8px 20px -4px rgba(79,70,229,.18)"
      : isSpotlighted
        ? "0 0 0 3px rgba(79,70,229,.10), 0 6px 16px -4px rgba(23,25,35,.12)"
        : isRoot
          ? "0 1px 2px rgba(23,25,35,.04), 0 6px 18px -6px rgba(217,119,6,.16)"
          : "0 1px 2px rgba(23,25,35,.04), 0 2px 6px -2px rgba(23,25,35,.05)";

  return (
    <motion.div
      onClick={(e) => {
        e.stopPropagation();
        onSelect(node.id);
      }}
      data-interactive="true"
      className="absolute cursor-pointer rounded-[11px] overflow-hidden hw-org-node group"
      initial={{ x: node.x, y: node.y, opacity: 0 }}
      animate={{ x: node.x, y: node.y, opacity: isDimmed ? 0.22 : 1 }}
      exit={{ opacity: 0, pointerEvents: "none" }}
      transition={{
        x: { type: "spring", stiffness: 340, damping: 34 },
        y: { type: "spring", stiffness: 340, damping: 34 },
        opacity: { duration: 0.18 },
      }}
      style={{
        left: 0,
        top: 0,
        width: node.w,
        minHeight: nodeH,
        border: `1px solid ${borderColor}`,
        background: isSelected
          ? "linear-gradient(180deg, rgba(246,247,255,1) 0%, rgba(239,241,255,1) 100%)"
          : isRoot
            ? "linear-gradient(180deg, rgba(255,254,250,1) 0%, rgba(255,255,255,1) 100%)"
            : "rgba(255,255,255,0.98)",
        boxShadow,
        textRendering: "optimizeLegibility",
        WebkitFontSmoothing: "antialiased",
      }}
    >
      {/* Row 1: role avatar + name + expand/count + status dot */}
      <div
        className={`flex items-center ${
          compact ? "gap-1 px-2 pt-1.5" : "gap-1.5 px-2.5 pt-1.5"
        }`}
      >
        <span
          className={`shrink-0 rounded-[6px] flex items-center justify-center font-semibold ${
            compact ? "w-4 h-4 text-[10px]" : "w-[19px] h-[19px] text-[10px]"
          }`}
          style={{ background: `${accentColor}16`, color: accentColor }}
        >
          {node.name.charAt(0)}
        </span>
        <span
          className={`font-semibold truncate ${
            compact ? "text-[11px]" : "text-xs"
          } ${isSelected ? "text-g-blue" : "text-g-fg"}`}
        >
          {node.name}
        </span>
        {hasError && (
          <span
            className="shrink-0 text-g-red flex items-center"
            title={`模型/LLM 调用出错：${signals.healthError}`}
          >
            <svg
              className={compact ? "w-2.5 h-2.5" : "w-3 h-3"}
              fill="none"
              viewBox="0 0 24 24"
              stroke="currentColor"
              strokeWidth={2}
            >
              <path
                strokeLinecap="round"
                strokeLinejoin="round"
                d="M12 9v3.75m-9.303 3.376c-.866 1.5.217 3.374 1.948 3.374h14.71c1.73 0 2.813-1.874 1.948-3.374L13.949 3.378c-.866-1.5-3.032-1.5-3.898 0L2.697 16.126zM12 15.75h.007v.008H12v-.008z"
              />
            </svg>
          </span>
        )}
        {hasChildren && (
          <button
            type="button"
            onClick={(e) => {
              e.stopPropagation();
              onToggle();
            }}
            title={expanded ? "收起下属" : `展开 ${hiddenChildCount} 名下属`}
            className="text-g-fg-4 hover:text-g-fg hover:bg-g-bg-muted/80 rounded px-0.5 py-0.5 cursor-pointer shrink-0 flex items-center gap-0.5 transition-colors"
          >
            {!expanded && hiddenChildCount > 0 && (
              <span className="text-[9px] font-semibold tabular-nums leading-none">
                +{hiddenChildCount}
              </span>
            )}
            <svg
              className={compact ? "w-2.5 h-2.5" : "w-3 h-3"}
              fill="none"
              viewBox="0 0 24 24"
              stroke="currentColor"
              strokeWidth={2.75}
            >
              <path
                strokeLinecap="round"
                strokeLinejoin="round"
                d={expanded ? "M19 9l-7 7-7-7" : "M9 5l7 7-7 7"}
              />
            </svg>
          </button>
        )}
        <span className="flex-1" />
        {signals.hasUserPing && (
          <span
            className={`${
              compact ? "w-1.5 h-1.5" : "w-1.5 h-1.5"
            } bg-g-red rounded-full animate-pulse shrink-0`}
          />
        )}
        <span
          title={dot.title}
          className={`rounded-full shrink-0 ${
            compact ? "w-1.5 h-1.5" : "w-2 h-2"
          } ${dot.dotClass}`}
        />
      </div>

      {/* Row 2: position badge + live phase + alarm + pending */}
      <div
        className={`flex items-center ${
          compact ? "gap-1 px-2 pb-1.5 pt-0.5" : "gap-1 px-2.5 pb-1.5 pt-1"
        }`}
      >
        {positionLabel ? (
          <span
            title={positionLabel}
            className={`font-medium rounded-gm truncate ${
              compact ? "text-[10px] px-1" : "text-[10px] px-1.5 py-px"
            }`}
            style={{
              background: `${accentColor}12`,
              color: accentColor,
            }}
          >
            {positionLabel}
          </span>
        ) : (
          <span />
        )}
        {live && (
          <span
            title={`${LIVE_PHASE_LABEL[live.phase]}${
              live.detail ? `：${live.detail}` : ""
            }${
              live.since_ms
                ? ` · ${Math.max(1, Math.floor((Date.now() - live.since_ms) / 1000))}s`
                : ""
            }`}
            className={`shrink-0 font-medium rounded-gm leading-none flex items-center gap-0.5 ${
              compact ? "text-[10px] px-1" : "text-[10px] px-1.5 py-px"
            } ${LIVE_PHASE_STYLE[live.phase]}`}
          >
            <span
              className={`rounded-full bg-current ${
                compact ? "w-1 h-1" : "w-1.5 h-1.5"
              } ${live.phase === "llm" || live.phase === "subagent" ? "animate-pulse" : ""}`}
            />
            {LIVE_PHASE_LABEL[live.phase]}
          </span>
        )}
        <span className="flex-1" />
        {alarmDisplay && (
          <span
            title={alarmDisplay.title}
            className={`shrink-0 font-medium bg-g-blue-bg text-g-blue rounded-gm leading-none flex items-center gap-0.5 ${
              compact ? "text-[10px] px-1 py-px" : "text-[10px] px-1 py-0.5"
            }`}
          >
            <svg
              className={compact ? "w-1.5 h-1.5" : "w-2 h-2"}
              fill="none"
              viewBox="0 0 24 24"
              stroke="currentColor"
              strokeWidth={2.5}
            >
              <path
                strokeLinecap="round"
                strokeLinejoin="round"
                d="M12 8v4l3 3m6-3a9 9 0 11-18 0 9 9 0 0118 0z"
              />
            </svg>
            {alarmDisplay.label}
          </span>
        )}
        {signals.pendingCount > 0 && (
          <span
            onClick={(e) => {
              e.stopPropagation();
              onApproval(node.id);
            }}
            className={`shrink-0 font-semibold bg-g-yellow-bg text-g-yellow rounded-gm cursor-pointer hover:bg-g-yellow/20 leading-none ${
              compact ? "text-[10px] px-1 py-px" : "text-[10px] px-1.5 py-0.5"
            }`}
          >
            {signals.pendingCount}
          </span>
        )}
      </div>
    </motion.div>
  );
}

// ── Zoom Controls ──────────────────────────────────────────────

function ZoomControls({
  scale,
  onZoomIn,
  onZoomOut,
  onFit,
}: {
  scale: number;
  onZoomIn: () => void;
  onZoomOut: () => void;
  onFit: () => void;
}) {
  return (
    <div
      data-interactive="true"
      onPointerDown={(e) => e.stopPropagation()}
      className="absolute bottom-3 right-3 flex items-center gap-0.5 glass rounded-gm border border-g-border/80 p-0.5 z-20 shadow-gm-md"
    >
      {[
        { label: "−", onClick: onZoomOut, title: "缩小" },
        null,
        {
          label: `${Math.round(scale * 100)}%`,
          onClick: onFit,
          title: "当前缩放（点击适应屏幕）",
          isText: true,
        },
        null,
        { label: "+", onClick: onZoomIn, title: "放大" },
        null,
        { label: "⊡", onClick: onFit, title: "适应屏幕" },
      ].map((btn, i) =>
        btn === null ? (
          <div key={i} className="w-px h-4 bg-g-border" />
        ) : (
          <button
            key={i}
            type="button"
            onClick={btn.onClick}
            title={btn.title}
            className={`rounded-gm text-g-fg-3 hover:text-g-fg hover:bg-g-bg-soft transition-colors flex items-center justify-center ${
              "isText" in btn && btn.isText
                ? "text-[10px] px-1.5 py-1 min-w-[40px] font-mono"
                : "w-7 h-7 text-sm"
            }`}
          >
            {btn.label}
          </button>
        ),
      )}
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
}: OrgGraphViewProps) {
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

  const stats = useMemo(() => computeOrgStats(roots, getSignals), [roots, getSignals]);
  const params = useMemo(() => computeLayoutParams(roots), [roots]);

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

  const computeFitTransform = useCallback(() => {
    const el = containerRef.current;
    if (!el || !bounds) return null;
    const vw = el.clientWidth;
    const vh = el.clientHeight;
    if (vw === 0 || vh === 0) return null;
    const padX = 44;
    const padTop = 64; // clear floating glass HUD
    const padBottom = 52;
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
  }, [bounds]);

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
      setIsCameraGliding(true);
      setTransform({
        scale: targetScale,
        tx: vw / 2 - (INNER_PAD + cx) * targetScale,
        ty: vh / 2 - (INNER_PAD + cy) * targetScale,
      });
      setTimeout(() => setIsCameraGliding(false), 260);
    },
    [transform.scale, params.nodeH],
  );

  const treeW = layoutData.maxW;
  const treeH = layoutData.maxH;
  useLayoutEffect(() => {
    if (!roots.length) return;
    const rafId = requestAnimationFrame(() => {
      const t = computeFitTransform();
      if (t) setTransform(t);
    });
    return () => cancelAnimationFrame(rafId);
  }, [roots.length, selectedProjectId, treeW, treeH, allLeadsCollapsed]); // eslint-disable-line react-hooks/exhaustive-deps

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
        const t = computeFitTransform();
        if (t) setTransform(t);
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
    const t = computeFitTransform();
    if (t) {
      setIsCameraGliding(true);
      setTransform(t);
      setTimeout(() => setIsCameraGliding(false), 240);
    }
  }, [computeFitTransform]);

  const zoomIn = useCallback(() => {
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
    (childId: string): "error" | "selected" | "active" | "normal" => {
      const n = nodeById.get(childId);
      if (!n) return "normal";
      const sig = getSignals(n);
      if (sig.healthError) return "error";
      if (selectedAgentId === childId) return "selected";
      if (sig.isProcessing || (sig.live?.phase && sig.live.phase !== "idle" && sig.live.phase !== "waiting")) {
        return "active";
      }
      return "normal";
    },
    [nodeById, getSignals, selectedAgentId],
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
      className={`w-full h-full overflow-hidden relative select-none hw-tab-in ${
        isDragging ? "cursor-grabbing" : "cursor-grab"
      }`}
      style={{
        touchAction: "none",
        backgroundColor: "#fafbfd",
        backgroundImage: "radial-gradient(rgba(148, 163, 184, 0.28) 1px, transparent 1px)",
        backgroundSize: "20px 20px",
      }}
      onPointerDown={handlePointerDown}
      onPointerMove={handlePointerMove}
      onPointerUp={handlePointerUp}
    >
      {/* Floating top-left glass Spotlight HUD */}
      <div
        data-interactive="true"
        onPointerDown={(e) => e.stopPropagation()}
        className="absolute top-2.5 left-3 z-20 flex items-center gap-0.5 glass rounded-full border border-g-border/80 px-1.5 py-1 shadow-gm-sm"
      >
        {hudPills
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
                title={
                  pill.key === "all"
                    ? "显示全部成员"
                    : `聚光高亮「${pill.label}」成员（保留架构连线）`
                }
                className={`inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-[11px] font-medium transition-colors tabular-nums ${
                  active
                    ? pill.alert
                      ? "bg-g-red text-white shadow-sm"
                      : "bg-g-fg text-white shadow-sm"
                    : pill.alert
                      ? "bg-g-red/10 text-g-red hover:bg-g-red/15"
                      : "text-g-fg-3 hover:text-g-fg hover:bg-g-bg-muted/70"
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
                <span className={active ? "text-white/80 text-[10px]" : "text-g-fg-4 text-[10px]"}>
                  {pill.count}
                </span>
              </button>
            );
          })}
      </div>

      {/* Floating top-right glass Find + Fold + Switch HUD */}
      <div
        data-interactive="true"
        onPointerDown={(e) => e.stopPropagation()}
        className="absolute top-2.5 right-3 z-20 flex items-center gap-1.5"
      >
        {/* Instant Spotlight Search (Enter jumps camera to first match) */}
        <div className="relative flex items-center glass rounded-full border border-g-border/80 shadow-gm-sm">
          <Search className="w-3 h-3 text-g-fg-4 absolute left-2.5 pointer-events-none" />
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
            className="w-28 focus:w-40 pl-7 pr-6 py-1 text-[11px] bg-transparent rounded-full text-g-fg placeholder-g-fg-4 focus:outline-none transition-all duration-150"
          />
          {searchQuery && (
            <button
              type="button"
              onClick={() => setSearchQuery("")}
              title="清空"
              className="absolute right-2 text-g-fg-4 hover:text-g-fg"
            >
              <X className="w-3 h-3" />
            </button>
          )}
        </div>

        {/* Fold / unfold all mid-level leaf columns */}
        {collapsibleLeadIds.length > 0 && (
          <button
            type="button"
            onClick={toggleAllLeads}
            title={allLeadsCollapsed ? "展开所有下属成员" : "折叠下属，只看管理骨架"}
            className="glass rounded-full border border-g-border/80 shadow-gm-sm px-2 py-1 text-[11px] text-g-fg-3 hover:text-g-fg hover:bg-white/90 transition-colors inline-flex items-center gap-1"
          >
            {allLeadsCollapsed ? (
              <ChevronsUpDown className="w-3.5 h-3.5" />
            ) : (
              <ChevronsDownUp className="w-3.5 h-3.5" />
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

      {/* Main pan/zoom canvas */}
      <div
        className="absolute"
        style={{
          transform: `translate3d(${Math.round(transform.tx)}px, ${Math.round(
            transform.ty,
          )}px, 0) scale(${transform.scale})`,
          transformOrigin: "0 0",
          transition: isCameraGliding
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
                  />
                );
              })}
            </AnimatePresence>
          </div>
        </div>
      </div>

      {/* Spotlight empty-match toast */}
      {isSpotlightActive && matchedIds && matchedIds.size === 0 && (
        <div
          data-interactive="true"
          onPointerDown={(e) => e.stopPropagation()}
          className="absolute bottom-3 left-3 z-20 glass rounded-full border border-g-border/80 shadow-gm-md px-3 py-1.5 text-xs text-g-fg-3 flex items-center gap-2"
        >
          <span>无匹配成员</span>
          <button
            type="button"
            onClick={() => {
              setSearchQuery("");
              setStatusFilter("all");
            }}
            className="text-g-blue hover:underline font-medium"
          >
            重置
          </button>
        </div>
      )}

      <ZoomControls
        scale={transform.scale}
        onZoomIn={zoomIn}
        onZoomOut={zoomOut}
        onFit={fitToView}
      />
    </div>
  );
}
