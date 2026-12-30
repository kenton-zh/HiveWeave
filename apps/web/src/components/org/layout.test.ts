import { describe, expect, it } from "vitest";
import {
  buildNodeAccessibleMeta,
  classifyAgentBucket,
  computeLayoutParams,
  computeOrgStats,
  extractPods,
  filterExtractedPods,
  findAncestorIds,
  getRoleIconKind,
  getShortStatusCue,
  layoutHybridTree,
  measureTree,
  resolveRoleColor,
  ROLE_COLORS,
  sanitizeTree,
  type AgentRuntimeSignals,
  type LayoutNode,
  type OrgNodeData,
} from "./layout";

function make24AgentOrg(): OrgNodeData {
  const mkLeaf = (id: string, name: string, position: string): OrgNodeData => ({
    id,
    name,
    role: "developer",
    position,
    status: "active",
  });
  const mkLead = (
    id: string,
    name: string,
    role: string,
    position: string,
    kids: OrgNodeData[],
  ): OrgNodeData => ({
    id,
    name,
    role,
    position,
    status: "active",
    children: kids,
  });

  return {
    id: "ceo",
    name: "归零",
    role: "ceo",
    position: "CEO",
    status: "active",
    children: [
      mkLead("qa", "验真", "qa_lead", "qa_lead", [
        mkLeaf("qa1", "明镜", "API 测试"),
        mkLeaf("qa2", "闪现", "控制流测试"),
        mkLeaf("qa3", "明晰", "API 契约测试"),
        mkLeaf("qa4", "知微", "控制台测试"),
      ]),
      mkLead("core", "磐石", "manager", "核心域经理", [
        mkLeaf("c1", "灵犀", "用户与认证"),
        mkLeaf("c2", "旭风", "频道与权限"),
        mkLeaf("c3", "墨痕", "帖子与回复"),
      ]),
      mkLead("plat", "河图", "manager", "平台架构经理", [
        mkLeaf("p1", "惊蛰", "种子与存储"),
        mkLeaf("p2", "微光", "权限体系"),
      ]),
      mkLead("content", "流火", "manager", "内容交互经理", [
        mkLeaf("t1", "青冥", "文件上传"),
        mkLeaf("t2", "星引", "搜索索引"),
        mkLeaf("t3", "星尘", "消息推送"),
      ]),
      mkLead("rt", "疾风", "manager", "实时通信经理", [
        mkLeaf("r1", "鸣钟", "WebSocket 广播"),
        mkLeaf("r2", "初竹", "命令系统"),
        mkLeaf("r3", "疾驰", "实时在线状态"),
      ]),
      mkLead("fe", "青梧", "manager", "控制台前端经理", [
        mkLeaf("f1", "织云", "控制台主视图"),
        mkLeaf("f2", "叠嶂", "控制台面板与表单工程师"),
      ]),
    ],
  };
}

function collectLayoutNodes(root: LayoutNode): LayoutNode[] {
  const out: LayoutNode[] = [];
  (function walk(n: LayoutNode) {
    out.push(n);
    n.children?.forEach(walk);
  })(root);
  return out;
}

function defaultSignals(): AgentRuntimeSignals {
  return {
    healthError: null,
    isProcessing: false,
    disposition: null,
    live: undefined,
    pendingCount: 0,
    hasUserPing: false,
  };
}

describe("layoutHybridTree", () => {
  it("stacks direct leaf children vertically under mid-level leads with zero overlap", () => {
    const org = make24AgentOrg();
    const params = computeLayoutParams([org]);
    const { root } = layoutHybridTree(org, 0, params);

    // Every lead under CEO has >= 2 leaf children -> stackedChildren must be true
    expect(root.stackedChildren).toBeFalsy();
    for (const lead of root.children ?? []) {
      expect(lead.stackedChildren).toBe(true);
      const kids = lead.children ?? [];
      expect(kids.length).toBeGreaterThanOrEqual(2);
      for (let i = 0; i < kids.length; i++) {
        expect(kids[i].x).toBe(lead.x + params.stackIndent);
        if (i > 0) {
          expect(kids[i].y).toBeGreaterThanOrEqual(kids[i - 1].y + params.nodeH);
        }
      }
    }

    // Measure bounding box: should be dramatically narrower than flat 17-leaf horizontal row
    const { w, h } = measureTree(root, params.nodeH);
    expect(w).toBeLessThan(1600);
    expect(h).toBeGreaterThan(250);

    // Verify strict zero bounding-box overlap across all 24 nodes
    const all = collectLayoutNodes(root);
    expect(all).toHaveLength(24);
    for (let i = 0; i < all.length; i++) {
      for (let j = i + 1; j < all.length; j++) {
        const a = all[i];
        const b = all[j];
        const overlapX = a.x < b.x + b.w && a.x + a.w > b.x;
        const overlapY = a.y < b.y + params.nodeH && a.y + params.nodeH > b.y;
        expect(overlapX && overlapY, `overlap between ${a.id} and ${b.id}`).toBe(false);
      }
    }
  });

  it("keeps managers with grandchildren in horizontal layout without overlap", () => {
    const deepOrg: OrgNodeData = {
      id: "ceo",
      name: "归零",
      role: "ceo",
      position: "CEO",
      status: "active",
      children: [
        {
          id: "vp",
          name: "玄策",
          role: "manager",
          position: "工程总监",
          status: "active",
          children: [
            {
              id: "lead1",
              name: "磐石",
              role: "manager",
              position: "后端组长",
              status: "active",
              children: [
                { id: "d1", name: "甲", role: "developer", position: "后端", status: "active" },
                { id: "d2", name: "乙", role: "developer", position: "后端", status: "active" },
              ],
            },
            {
              id: "solo",
              name: "孤星",
              role: "developer",
              position: "专项",
              status: "active",
            },
          ],
        },
      ],
    };

    const params = computeLayoutParams([deepOrg]);
    const { root } = layoutHybridTree(deepOrg, 0, params);
    const vp = root.children![0];
    expect(vp.stackedChildren).toBeFalsy(); // has grandchild under lead1
    expect(vp.children![0].stackedChildren).toBe(true); // lead1 has 2 leaf children

    const all = collectLayoutNodes(root);
    for (let i = 0; i < all.length; i++) {
      for (let j = i + 1; j < all.length; j++) {
        const a = all[i];
        const b = all[j];
        const overlapX = a.x < b.x + b.w && a.x + a.w > b.x;
        const overlapY = a.y < b.y + params.nodeH && a.y + params.nodeH > b.y;
        expect(overlapX && overlapY).toBe(false);
      }
    }
  });
});

describe("Pod extraction, classification & filtering", () => {
  it("extracts CEO commander and 6 department pods with accurate totals", () => {
    const org = make24AgentOrg();
    const extracted = extractPods([org]);
    expect(extracted.commanders.map((c) => c.id)).toEqual(["ceo"]);
    expect(extracted.pods).toHaveLength(6);
    expect(extracted.pods[0].lead.name).toBe("验真");
    expect(extracted.pods[0].totalCount).toBe(5);
    expect(extracted.pods[5].lead.name).toBe("青梧");
    expect(extracted.pods[5].totalCount).toBe(3);
  });

  it("classifies status buckets consistently with resolveAgentStatus priority", () => {
    const activeNode = { status: "active" };
    expect(
      classifyAgentBucket(activeNode, {
        ...defaultSignals(),
        healthError: "HTTP 500",
        isProcessing: true,
      }),
    ).toBe("error");
    expect(
      classifyAgentBucket(activeNode, {
        ...defaultSignals(),
        isProcessing: true,
        disposition: "waiting_agent",
      }),
    ).toBe("active");
    expect(
      classifyAgentBucket(activeNode, {
        ...defaultSignals(),
        disposition: "waiting_human",
      }),
    ).toBe("waiting");
    expect(
      classifyAgentBucket(activeNode, {
        ...defaultSignals(),
        disposition: "blocked",
      }),
    ).toBe("error");
    expect(classifyAgentBucket(activeNode, defaultSignals())).toBe("idle");
  });

  it("computes org stats and filters pods by status and search query", () => {
    const org = make24AgentOrg();
    const signalsById: Record<string, Partial<AgentRuntimeSignals>> = {
      ceo: {
        isProcessing: true,
        live: { agent_id: "ceo", status: "active", phase: "llm", detail: "", since_ms: 0 },
      },
      qa: { disposition: "waiting_agent" },
      f2: { healthError: "model timeout", pendingCount: 2 },
      c1: {
        isProcessing: true,
        live: { agent_id: "c1", status: "active", phase: "tool", detail: "pytest", since_ms: 0 },
      },
    };
    const getSignals = (n: OrgNodeData): AgentRuntimeSignals => ({
      ...defaultSignals(),
      ...signalsById[n.id],
    });

    const stats = computeOrgStats([org], getSignals);
    expect(stats.total).toBe(24);
    expect(stats.active).toBe(2);
    expect(stats.waiting).toBe(1);
    expect(stats.error).toBe(1);
    expect(stats.idle).toBe(20);
    expect(stats.pendingApprovals).toBe(2);

    const extracted = extractPods([org]);

    // Filter by error: only 青梧 pod with 叠嶂 should remain
    const onlyErrors = filterExtractedPods(extracted, "", "error", getSignals);
    expect(onlyErrors.commanders).toHaveLength(0);
    expect(onlyErrors.pods).toHaveLength(1);
    expect(onlyErrors.pods[0].lead.id).toBe("fe");
    expect(onlyErrors.pods[0].members.map((m) => m.id)).toEqual(["f2"]);

    // Search by lead name (no status filter): retains full department members
    const searchLead = filterExtractedPods(extracted, "河图", "all", getSignals);
    expect(searchLead.pods).toHaveLength(1);
    expect(searchLead.pods[0].members.map((m) => m.id)).toEqual(["p1", "p2"]);

    // Search by member position: narrows to matching member under their lead
    const searchRole = filterExtractedPods(extracted, "表单工程师", "all", getSignals);
    expect(searchRole.pods).toHaveLength(1);
    expect(searchRole.pods[0].lead.id).toBe("fe");
    expect(searchRole.pods[0].members.map((m) => m.id)).toEqual(["f2"]);
  });

  it("sanitizeTree drops malformed entries and applies defaults", () => {
    const cleaned = sanitizeTree([
      null as any,
      { id: "", name: "bad", role: "", position: "", status: "" },
      { id: "ok", name: "", role: "", position: "", status: "" },
    ]);
    expect(cleaned).toEqual([
      { id: "ok", name: "?", role: "unknown", position: "", status: "idle" },
    ]);
  });

  it("findAncestorIds returns the complete reporting chain from root to selected node", () => {
    const org = make24AgentOrg();
    expect([...findAncestorIds([org], "f2")].sort()).toEqual(["ceo", "f2", "fe"]);
    expect([...findAncestorIds([org], "ceo")]).toEqual(["ceo"]);
    expect(findAncestorIds([org], "nonexistent").size).toBe(0);
    expect(findAncestorIds([org], null).size).toBe(0);
  });

  it("getShortStatusCue and buildNodeAccessibleMeta reflect resolveAgentStatus single source of truth", () => {
    const node: OrgNodeData = {
      id: "dev1",
      name: "叠嶂",
      role: "developer",
      position: "前端工程师",
      status: "active",
    };

    expect(
      getShortStatusCue(node, { ...defaultSignals(), healthError: "HTTP 500", isProcessing: true }),
    ).toEqual({ label: "异常", tone: "error", prominent: true });

    expect(
      getShortStatusCue(node, { ...defaultSignals(), isProcessing: true, disposition: "waiting_human" }),
    ).toEqual({ label: "运行中", tone: "active", prominent: true });

    expect(
      getShortStatusCue(node, { ...defaultSignals(), disposition: "waiting_human" }),
    ).toEqual({ label: "待你处理", tone: "warning", prominent: true });

    expect(getShortStatusCue(node, defaultSignals())).toEqual({
      label: "空闲",
      tone: "muted",
      prominent: false,
    });

    const meta = buildNodeAccessibleMeta(
      node,
      {
        ...defaultSignals(),
        isProcessing: true,
        pendingCount: 2,
        hasUserPing: true,
        live: { agent_id: "dev1", status: "active", phase: "tool", detail: "vitest", since_ms: 0 },
      },
      "3分10秒",
    );
    expect(meta.ariaLabel).toContain("叠嶂");
    expect(meta.ariaLabel).toContain("前端工程师");
    expect(meta.ariaLabel).toContain("运行中");
    expect(meta.ariaLabel).toContain("工具");
    expect(meta.ariaLabel).toContain("3分10秒");
    expect(meta.ariaLabel).toContain("2 项待审批");
    expect(meta.ariaLabel).toContain("有发给你的提醒");

    expect(getRoleIconKind("ceo")).toBe("crown");
    expect(getRoleIconKind("security_auditor")).toBe("shield");
    expect(getRoleIconKind("unknown_role")).toBe("user");
    expect(resolveRoleColor("coordinator", "后端技术负责人")).toBe(ROLE_COLORS.manager);
    expect(getRoleIconKind("unknown", "独立验收 QA 工程师")).toBe("flask");
    expect(resolveRoleColor("unknown", "独立验收 QA 工程师")).toBe(ROLE_COLORS.qa);
    expect(resolveRoleColor("unknown", "权限系统工程师")).toBe(ROLE_COLORS.developer);
    expect(getRoleIconKind("unknown", "权限系统工程师")).toBe("code");
  });
});
