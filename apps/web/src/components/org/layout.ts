import type { AgentLiveStatus } from "../../api";
import { resolveAgentStatus } from "../../utils/agentStatus";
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

/** export：OrgRail 与 OrgTree 头像同色（角色色单一真值源） */
export const ROLE_COLORS: Record<string, string> = {
  ceo: "#d97706",
  hr: "#e11d48",
  architect: "#9333ea",
  manager: "#4f46e5",
  developer: "#0f7a3d",
  module_dev: "#0f7a3d",
  test_engineer: "#946200",
  qa: "#946200",
  qa_lead: "#946200",
  code_reviewer: "#7c3aed",
  security_auditor: "#c0272d",
  web_perf_auditor: "#0891b2",
  devops: "#0d9488",
};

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

  let nodeH = 54;
  let hGap = 20;
  let vGap = 36;
  let minW = 128;
  let maxW = 224;
  let strokeWidth = 1.5;
  let stackIndent = 18;
  let stackTopGap = 10;
  let stackVGap = 8;

  if (effBreadth > 9 || total > 45) {
    nodeH = 46;
    hGap = Math.max(10, 18 - Math.max(0, effBreadth - 9) * 2);
    vGap = Math.max(20, 34 - Math.max(0, maxDepth - 3) * 3);
    minW = 112;
    maxW = 184;
    strokeWidth = 1.1;
    stackIndent = 15;
    stackTopGap = 8;
    stackVGap = 6;
  } else if (effBreadth > 5 || total > 18) {
    nodeH = 50;
    hGap = 16;
    vGap = 30;
    minW = 124;
    maxW = 208;
    strokeWidth = 1.25;
    stackIndent = 16;
    stackTopGap = 9;
    stackVGap = 7;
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
  let w = 0;
  for (const ch of node.name) w += /[\u4e00-\u9fff]/.test(ch) ? 13 : 7.5;
  if (node.position) w += 48;
  if (node.children?.length) w += 20; // expand/collapse chevron
  // +62: role avatar (18) + gaps (12) + status dot (8) + horizontal padding (16) + slack
  return Math.max(minW, Math.min(maxW, Math.ceil(w + 62)));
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
