import type { AgentLiveStatus } from "../../api";
import { deriveAgentDot, resolveAgentStatus } from "../../utils/agentStatus";
import { LIVE_PHASE_LABEL } from "../../utils/livePhase";
import { getPositionLabel } from "../../utils/role-styles";

// ── Shared Types & Role Palette ────────────────────────────────

/** export：OrgRail（折叠窄条）与 OrgTree 共用同一数据形状 */
export interface OrgNodeData {
  id: string;
  name: string;
  role: string;
  position: string;
  status: string;
  children?: OrgNodeData[];
}

export interface LayoutNode {
  id: string;
  name: string;
  role: string;
  position: string;
  status: string;
  x: number;
  y: number;
  w: number;
  /** True when direct leaf children are stacked vertically underneath this manager. */
  stackedChildren?: boolean;
  children?: LayoutNode[];
}

export interface LayoutParams {
  nodeH: number;
  hGap: number;
  vGap: number;
  minW: number;
  maxW: number;
  strokeWidth: number;
  stackIndent: number;
  stackTopGap: number;
  stackVGap: number;
}

export type OrgViewMode = "pods" | "graph";
export type StatusBucket = "error" | "active" | "waiting" | "idle";
export type StatusFilter = "all" | StatusBucket;

export interface AgentRuntimeSignals {
  healthError?: string | null;
  isProcessing: boolean;
  disposition?: string | null;
  live?: AgentLiveStatus;
  pendingCount: number;
  hasUserPing: boolean;
}

export interface PodGroup {
  id: string;
  lead: OrgNodeData;
  /** Direct children of the lead (preserving deeper descendants if any). */
  members: OrgNodeData[];
  /** Total headcount in this pod (lead + all descendants). */
  totalCount: number;
}

export interface ExtractedPods {
  commanders: OrgNodeData[];
  pods: PodGroup[];
}

export interface OrgStats {
  total: number;
  active: number;
  waiting: number;
  error: number;
  idle: number;
  pendingApprovals: number;
}

/** export：OrgRail 与 OrgTree 头像同色（角色色单一真值源，全系 ≥4.5:1 WCAG AA 对比度） */
export const DEFAULT_ROLE_COLOR = "#575e6c";

export const ROLE_COLORS: Record<string, string> = {
  ceo: "#a14d05",
  hr: "#be123c",
  architect: "#7e22ce",
  manager: "#4f46e5",
  coordinator: "#4f46e5",
  tech_lead: "#4f46e5",
  developer: "#0f7a3d",
  module_dev: "#0f7a3d",
  executor: "#0f7a3d",
  test_engineer: "#946200",
  qa: "#946200",
  qa_lead: "#946200",
  qa_engineer: "#946200",
  verifier: "#946200",
  code_reviewer: "#6d28d9",
  security_auditor: "#c0272d",
  web_perf_auditor: "#0e7490",
  devops: "#0f766e",
};

export type RoleIconKind =
  | "crown"
  | "users"
  | "compass"
  | "briefcase"
  | "code"
  | "flask"
  | "search"
  | "shield"
  | "gauge"
  | "terminal"
  | "user";

type RoleCategory =
  | "ceo"
  | "hr"
  | "security"
  | "reviewer"
  | "perf"
  | "architect"
  | "devops"
  | "lead"
  | "qa"
  | "dev"
  | "other";

function classifyRoleCategory(role: string, position?: string): RoleCategory {
  const r = (role || "").trim().toLowerCase();
  if (r === "ceo") return "ceo";
  if (r === "hr" || r.includes("人力")) return "hr";
  if (r === "security_auditor") return "security";
  if (r === "code_reviewer") return "reviewer";
  if (r === "web_perf_auditor") return "perf";
  if (r === "architect") return "architect";
  if (r === "devops") return "devops";
  if (r === "qa" || r === "qa_lead" || r === "qa_engineer" || r === "test_engineer" || r === "verifier") {
    return "qa";
  }
  if (r === "manager" || r === "coordinator" || r === "tech_lead") return "lead";
  if (r === "developer" || r === "module_dev" || r === "executor") return "dev";

  const hay = `${role || ""} ${position || ""}`.toLowerCase();
  if (/\bceo\b/.test(hay)) return "ceo";
  if (/\bhr\b|人力/.test(hay)) return "hr";
  if (/security|安全/.test(hay)) return "security";
  if (/review|审查/.test(hay)) return "reviewer";
  if (/perf|性能/.test(hay)) return "perf";
  if (/architect|架构/.test(hay)) return "architect";
  if (/devops|\bsre\b|运维/.test(hay)) return "devops";
  if (/负责人|经理|主管|总监|\blead\b|\bmanager\b|\bcoordinator\b/.test(hay)) return "lead";
  if (/\bqa\b|测试|验收|verifier|\btest\b/.test(hay)) return "qa";
  if (/工程|开发|前端|后端|engineer|developer|\bdev\b|executor/.test(hay)) return "dev";
  return "other";
}

const CATEGORY_COLOR: Record<RoleCategory, string> = {
  ceo: ROLE_COLORS.ceo,
  hr: ROLE_COLORS.hr,
  security: ROLE_COLORS.security_auditor,
  reviewer: ROLE_COLORS.code_reviewer,
  perf: ROLE_COLORS.web_perf_auditor,
  architect: ROLE_COLORS.architect,
  devops: ROLE_COLORS.devops,
  lead: ROLE_COLORS.manager,
  qa: ROLE_COLORS.qa,
  dev: ROLE_COLORS.developer,
  other: DEFAULT_ROLE_COLOR,
};

const CATEGORY_ICON: Record<RoleCategory, RoleIconKind> = {
  ceo: "crown",
  hr: "users",
  security: "shield",
  reviewer: "search",
  perf: "gauge",
  architect: "compass",
  devops: "terminal",
  lead: "briefcase",
  qa: "flask",
  dev: "code",
  other: "user",
};

/** Resolve an AA-compliant role accent color from role key or position title. */
export function resolveRoleColor(role: string, position?: string): string {
  const exact = ROLE_COLORS[(role || "").trim().toLowerCase()];
  if (exact) return exact;
  return CATEGORY_COLOR[classifyRoleCategory(role, position)];
}

/** Map role key / position to a semantic icon kind so roles never rely on color alone. */
export function getRoleIconKind(role: string, position?: string): RoleIconKind {
  return CATEGORY_ICON[classifyRoleCategory(role, position)];
}

export type StatusPillTone = "error" | "active" | "warning" | "info" | "purple" | "muted";

export interface ShortStatusCue {
  label: string;
  tone: StatusPillTone;
  /** True when the state warrants an explicit text pill even in dense cards. */
  prominent: boolean;
}

/**
 * Derive a concise non-color-only status cue strictly from `resolveAgentStatus`
 * so Graph, Pod, and Rail views share the exact single source of truth.
 */
export function getShortStatusCue(
  node: Pick<OrgNodeData, "status">,
  sig: Pick<AgentRuntimeSignals, "healthError" | "isProcessing" | "disposition">,
): ShortStatusCue {
  const r = resolveAgentStatus({
    healthError: sig.healthError,
    isProcessing: sig.isProcessing,
    disposition: sig.disposition,
    lifecycle: node.status,
  });

  if (r.layer === "health") {
    return { label: "异常", tone: "error", prominent: true };
  }
  if (r.layer === "processing") {
    return { label: "运行中", tone: "active", prominent: true };
  }
  if (r.layer === "disposition") {
    switch (r.key) {
      case "waiting_human":
        return { label: "待你处理", tone: "warning", prominent: true };
      case "waiting_agent":
        return { label: "等协作", tone: "info", prominent: true };
      case "waiting_timer":
        return { label: "定时等", tone: "info", prominent: true };
      case "blocked":
        return { label: "阻塞", tone: "error", prominent: true };
      case "complete":
        return { label: "已交付", tone: "info", prominent: true };
      default:
        return { label: r.key, tone: "muted", prominent: false };
    }
  }
  switch (r.key) {
    case "promoted":
      return { label: "已晋升", tone: "info", prominent: true };
    case "receiving":
      return { label: "接收中", tone: "warning", prominent: true };
    case "merging":
      return { label: "合并中", tone: "purple", prominent: true };
    case "dissolving":
      return { label: "解散中", tone: "error", prominent: true };
    case "archived":
      return { label: "已归档", tone: "error", prominent: true };
    default:
      return { label: "空闲", tone: "muted", prominent: false };
  }
}

/** Build consistent screen-reader label + hover summary for an org member. */
export function buildNodeAccessibleMeta(
  node: Pick<OrgNodeData, "name" | "role" | "position" | "status">,
  sig: AgentRuntimeSignals,
  alarmLabel?: string,
): { ariaLabel: string; tooltip: string } {
  const positionLabel = getPositionLabel(node.position, node.role);
  const dot = deriveAgentDot({
    healthError: sig.healthError,
    isProcessing: sig.isProcessing,
    disposition: sig.disposition,
    lifecycle: node.status,
  });

  const parts: string[] = [node.name];
  if (positionLabel) parts.push(positionLabel);
  parts.push(`状态：${dot.title}`);
  if (sig.live && sig.live.phase !== "idle") {
    const phaseLabel = LIVE_PHASE_LABEL[sig.live.phase];
    parts.push(
      sig.live.detail ? `阶段：${phaseLabel}（${sig.live.detail}）` : `阶段：${phaseLabel}`,
    );
  }
  if (alarmLabel) parts.push(`闹钟：${alarmLabel}`);
  if (sig.pendingCount > 0) parts.push(`${sig.pendingCount} 项待审批`);
  if (sig.hasUserPing) parts.push("有发给你的提醒");

  const tooltipLines: string[] = [
    positionLabel ? `${node.name} · ${positionLabel}` : node.name,
    `状态：${dot.title}`,
  ];
  if (sig.live && sig.live.phase !== "idle") {
    const phaseLabel = LIVE_PHASE_LABEL[sig.live.phase];
    tooltipLines.push(
      sig.live.detail ? `活动：${phaseLabel} — ${sig.live.detail}` : `活动：${phaseLabel}`,
    );
  }
  if (alarmLabel) tooltipLines.push(`闹钟：${alarmLabel}`);
  if (sig.pendingCount > 0) tooltipLines.push(`待审批：${sig.pendingCount} 项`);
  if (sig.hasUserPing) tooltipLines.push("提醒：有发给你的消息");

  return {
    ariaLabel: parts.join("，"),
    tooltip: tooltipLines.join("\n"),
  };
}

/** Return the ancestor-to-target ID set along the reporting chain for `targetId`. */
export function findAncestorIds(
  roots: OrgNodeData[],
  targetId: string | null,
): Set<string> {
  const path = new Set<string>();
  if (!targetId) return path;

  function dfs(node: OrgNodeData): boolean {
    if (node.id === targetId) {
      path.add(node.id);
      return true;
    }
    if (node.children) {
      for (const child of node.children) {
        if (dfs(child)) {
          path.add(node.id);
          return true;
        }
      }
    }
    return false;
  }

  for (const root of roots) {
    if (dfs(root)) break;
  }
  return path;
}

// ── Tree Sanitization & Analysis ───────────────────────────────

export function countNodes(node: OrgNodeData): number {
  let n = 1;
  if (node.children) for (const c of node.children) n += countNodes(c);
  return n;
}

/** BUG-018 fix: Recursively sanitize org-tree data, removing nodes with
 *  missing/empty ids and ensuring all required fields have defaults.
 *  Prevents blank node cards caused by malformed agent records.
 *  export：OrgRail 共用（单一清洗口径，不各写一份） */
export function sanitizeTree(nodes: OrgNodeData[]): OrgNodeData[] {
  const out: OrgNodeData[] = [];
  for (const n of nodes) {
    if (!n || !n.id) continue;
    const cleaned: OrgNodeData = {
      id: n.id,
      name: n.name || "?",
      role: n.role || "unknown",
      position: n.position || "",
      status: n.status || "idle",
    };
    if (Array.isArray(n.children) && n.children.length) {
      cleaned.children = sanitizeTree(n.children);
    }
    out.push(cleaned);
  }
  return out;
}

function shouldStackDirectChildren(node: OrgNodeData, depth: number): boolean {
  if (depth < 1) return false;
  const kids = node.children;
  if (!kids || kids.length < 2) return false;
  return kids.every((c) => !c.children?.length);
}

/** Count horizontal columns this subtree will occupy under hybrid layout. */
function getEffectiveHorizontalBreadth(node: OrgNodeData, depth = 0): number {
  const kids = node.children;
  if (!kids?.length) return 1;
  if (shouldStackDirectChildren(node, depth)) return 1;
  return kids.reduce((sum, c) => sum + getEffectiveHorizontalBreadth(c, depth + 1), 0);
}

function getMaxDepth(node: OrgNodeData, d = 0): number {
  if (!node.children?.length) return d;
  return Math.max(...node.children.map((c) => getMaxDepth(c, d + 1)));
}

// ── Hybrid Compact Tree Layout (for Graph View) ────────────────

export function computeLayoutParams(roots: OrgNodeData[]): LayoutParams {
  const total = roots.reduce((s, r) => s + countNodes(r), 0);
  const maxDepth = Math.max(0, ...roots.map((r) => getMaxDepth(r)));
  const effBreadth = Math.max(
    1,
    ...roots.map((r) => getEffectiveHorizontalBreadth(r, 0)),
  );

  let nodeH = 60;
  let hGap = 24;
  let vGap = 40;
  let minW = 152;
  let maxW = 240;
  let strokeWidth = 1.5;
  let stackIndent = 20;
  let stackTopGap = 12;
  let stackVGap = 10;

  if (effBreadth > 9 || total > 45) {
    nodeH = 50;
    hGap = Math.max(12, 18 - Math.max(0, effBreadth - 9) * 2);
    vGap = Math.max(24, 34 - Math.max(0, maxDepth - 3) * 3);
    minW = 124;
    maxW = 196;
    strokeWidth = 1.25;
    stackIndent = 16;
    stackTopGap = 8;
    stackVGap = 6;
  } else if (effBreadth > 5 || total > 18) {
    nodeH = 56;
    hGap = 18;
    vGap = 32;
    minW = 140;
    maxW = 220;
    strokeWidth = 1.35;
    stackIndent = 18;
    stackTopGap = 10;
    stackVGap = 8;
  }

  return {
    nodeH,
    hGap,
    vGap,
    minW,
    maxW,
    strokeWidth,
    stackIndent,
    stackTopGap,
    stackVGap,
  };
}

/** Estimate card width from name + position text. */
export function estimateWidth(node: OrgNodeData, minW: number, maxW: number): number {
  let nameW = 0;
  for (const ch of node.name) nameW += /[\u4e00-\u9fff]/.test(ch) ? 13 : 7.5;
  const posLabel = getPositionLabel(node.position, node.role);
  let posW = 0;
  for (const ch of posLabel.slice(0, 12)) posW += /[\u4e00-\u9fff]/.test(ch) ? 10.5 : 6;
  const row1W = nameW + (node.children?.length ? 26 : 0) + 64;
  const row2W = posW + 64;
  return Math.max(minW, Math.min(maxW, Math.ceil(Math.max(row1W, row2W))));
}

function shiftNode(n: LayoutNode, dx: number): LayoutNode {
  return {
    ...n,
    x: n.x + dx,
    children: n.children?.map((c) => shiftNode(c, dx)),
  };
}

/**
 * Hybrid org layout:
 * - Upper tiers & subtrees with grandchildren spread horizontally (symmetric centering).
 * - When a manager at depth >= 1 has >= 2 direct leaf children (no grandchildren),
 *   stack those leaves vertically underneath with a left vertical rail, cutting horizontal
 *   width by ~60%+ on 20-30 agent orgs while preserving crisp readability.
 */
export function layoutHybridTree(
  node: OrgNodeData,
  depth: number,
  p: LayoutParams,
): { root: LayoutNode; width: number } {
  const myW = estimateWidth(node, p.minW, p.maxW);
  const y = depth * (p.nodeH + p.vGap);

  if (!node.children?.length) {
    return {
      root: {
        id: node.id,
        name: node.name,
        role: node.role,
        position: node.position,
        status: node.status,
        x: 0,
        y,
        w: myW,
      },
      width: myW,
    };
  }

  if (shouldStackDirectChildren(node, depth)) {
    const stacked: LayoutNode[] = [];
    let maxRight = myW;
    for (let i = 0; i < node.children.length; i++) {
      const c = node.children[i];
      const cw = estimateWidth(c, p.minW, p.maxW);
      const cy = y + p.nodeH + p.stackTopGap + i * (p.nodeH + p.stackVGap);
      stacked.push({
        id: c.id,
        name: c.name,
        role: c.role,
        position: c.position,
        status: c.status,
        x: p.stackIndent,
        y: cy,
        w: cw,
      });
      maxRight = Math.max(maxRight, p.stackIndent + cw);
    }

    return {
      root: {
        id: node.id,
        name: node.name,
        role: node.role,
        position: node.position,
        status: node.status,
        x: 0,
        y,
        w: myW,
        stackedChildren: true,
        children: stacked,
      },
      width: maxRight,
    };
  }

  const childResults = node.children.map((c) => layoutHybridTree(c, depth + 1, p));

  let cx = 0;
  const placed: LayoutNode[] = [];
  for (const child of childResults) {
    placed.push(shiftNode(child.root, cx));
    cx += child.width + p.hGap;
  }

  let bboxLeft = Infinity;
  let bboxRight = -Infinity;
  function scanBbox(n: LayoutNode) {
    bboxLeft = Math.min(bboxLeft, n.x);
    bboxRight = Math.max(bboxRight, n.x + n.w);
    n.children?.forEach(scanBbox);
  }
  placed.forEach(scanBbox);

  const childrenCenter = (bboxLeft + bboxRight) / 2;
  const parentX = childrenCenter - myW / 2;

  const overallLeft = Math.min(parentX, bboxLeft);
  const overallRight = Math.max(parentX + myW, bboxRight);
  const overallW = overallRight - overallLeft;

  const dx = -overallLeft;
  const shiftedChildren = placed.map((c) => shiftNode(c, dx));
  const shiftedParentX = parentX + dx;

  return {
    root: {
      id: node.id,
      name: node.name,
      role: node.role,
      position: node.position,
      status: node.status,
      x: shiftedParentX,
      y,
      w: myW,
      children: shiftedChildren,
    },
    width: overallW,
  };
}

/** Compute the actual bounding box width/height of a laid-out tree. */
export function measureTree(root: LayoutNode, nodeH: number): { w: number; h: number } {
  let minX = Infinity;
  let maxX = -Infinity;
  let maxY = -Infinity;
  function scan(n: LayoutNode) {
    minX = Math.min(minX, n.x);
    maxX = Math.max(maxX, n.x + n.w);
    maxY = Math.max(maxY, n.y + nodeH);
    n.children?.forEach(scan);
  }
  scan(root);
  return { w: maxX - minX, h: maxY };
}

// ── Pod Mission Control Extraction, Status & Filtering ─────────

const ACTIVE_PHASES = new Set(["llm", "tool", "subagent", "working"]);
const WAITING_DISPOSITIONS = new Set(["waiting_human", "waiting_agent", "waiting_timer"]);

/**
 * Classify an agent into one of the 4 high-signal operational buckets,
 * anchored on `resolveAgentStatus` (single source of truth).
 */
export function classifyAgentBucket(
  node: Pick<OrgNodeData, "status">,
  sig: Pick<AgentRuntimeSignals, "healthError" | "isProcessing" | "disposition" | "live">,
): StatusBucket {
  const resolved = resolveAgentStatus({
    healthError: sig.healthError,
    isProcessing: sig.isProcessing,
    disposition: sig.disposition,
    lifecycle: node.status,
  });

  if (resolved.layer === "health") return "error";
  if (resolved.layer === "disposition" && resolved.key === "blocked") return "error";
  if (resolved.layer === "processing") return "active";
  if (sig.live?.phase && ACTIVE_PHASES.has(sig.live.phase)) return "active";
  if (resolved.layer === "disposition" && WAITING_DISPOSITIONS.has(resolved.key)) return "waiting";
  if (sig.live?.phase === "waiting") return "waiting";
  return "idle";
}

export function extractPods(roots: OrgNodeData[]): ExtractedPods {
  const commanders: OrgNodeData[] = [];
  const pods: PodGroup[] = [];

  for (const root of roots) {
    commanders.push(root);
    if (root.children?.length) {
      for (const child of root.children) {
        pods.push({
          id: child.id,
          lead: child,
          members: child.children ?? [],
          totalCount: countNodes(child),
        });
      }
    }
  }

  return { commanders, pods };
}

export function computeOrgStats(
  roots: OrgNodeData[],
  getSignals: (node: OrgNodeData) => AgentRuntimeSignals,
): OrgStats {
  const stats: OrgStats = {
    total: 0,
    active: 0,
    waiting: 0,
    error: 0,
    idle: 0,
    pendingApprovals: 0,
  };

  function walk(node: OrgNodeData) {
    const sig = getSignals(node);
    const bucket = classifyAgentBucket(node, sig);
    stats.total += 1;
    stats[bucket] += 1;
    stats.pendingApprovals += sig.pendingCount;
    node.children?.forEach(walk);
  }

  roots.forEach(walk);
  return stats;
}

export function computePodPulse(
  pod: PodGroup,
  getSignals: (node: OrgNodeData) => AgentRuntimeSignals,
): OrgStats {
  return computeOrgStats([pod.lead], getSignals);
}

function matchesSearch(node: OrgNodeData, q: string): boolean {
  if (!q) return true;
  const hay = [
    node.name,
    node.position,
    node.role,
    getPositionLabel(node.position, node.role),
  ]
    .join(" ")
    .toLowerCase();
  return hay.includes(q);
}

export function filterExtractedPods(
  extracted: ExtractedPods,
  rawQuery: string,
  filter: StatusFilter,
  getSignals: (node: OrgNodeData) => AgentRuntimeSignals,
): ExtractedPods {
  const q = rawQuery.trim().toLowerCase();
  if (!q && filter === "all") return extracted;

  const matchesNode = (node: OrgNodeData): boolean => {
    if (filter !== "all" && classifyAgentBucket(node, getSignals(node)) !== filter) {
      return false;
    }
    return matchesSearch(node, q);
  };

  function filterMembers(nodes: OrgNodeData[]): OrgNodeData[] {
    const out: OrgNodeData[] = [];
    for (const n of nodes) {
      const childMatches = n.children?.length ? filterMembers(n.children) : [];
      if (matchesNode(n) || childMatches.length > 0) {
        out.push({
          ...n,
          children: childMatches.length > 0 ? childMatches : undefined,
        });
      }
    }
    return out;
  }

  const commanders = extracted.commanders.filter(matchesNode);
  const pods: PodGroup[] = [];

  for (const pod of extracted.pods) {
    const leadMatched = matchesNode(pod.lead);
    const matchedMembers = filterMembers(pod.members);

    if (leadMatched || matchedMembers.length > 0) {
      // If user searched purely by department lead name/role (no status filter),
      // keep all members of that pod visible so the whole team is inspectable.
      const membersToShow =
        filter === "all" && q && leadMatched && matchedMembers.length === 0
          ? pod.members
          : matchedMembers;

      pods.push({
        id: pod.id,
        lead: pod.lead,
        members: membersToShow,
        totalCount: 1 + membersToShow.reduce((sum, m) => sum + countNodes(m), 0),
      });
    }
  }

  return { commanders, pods };
}
