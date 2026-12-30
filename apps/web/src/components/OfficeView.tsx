/**
 * OfficeView — Thin React host for the PixiJS Office Scene.
 *
 * Responsibilities:
 *   1. Mount the PixiJS canvas into a DOM ref.
 *   2. Bridge Zustand store state → OfficeScene.setSnapshot().
 *   3. Forward scene interactions (agent clicks) → Zustand actions.
 *   4. Handle ResizeObserver for responsive canvas sizing.
 *
 * Knows NOTHING about PixiJS rendering internals.
 */

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { getCommunications, getOrgTree } from "../api";
import { useAppStore } from "../store";
import { rememberAgentNames } from "../navigation/agentNames";
import { openAgentChat } from "../navigation/commands";
import { OfficeScene } from "./office/OfficeScene";
import { MAX_VISIBLE_AGENTS } from "./office/constants";
import { OnboardingHint } from "./OnboardingHint";
import type { OfficeAgent, OfficeInteraction, SceneSnapshot } from "./office/types";

// ── Helpers ───────────────────────────────────────────────────────

function flattenAgents(nodes: OfficeAgent[]): OfficeAgent[] {
  const result: OfficeAgent[] = [];
  const visit = (node: OfficeAgent) => {
    result.push(node);
    node.children?.forEach(visit);
  };
  nodes.forEach(visit);
  return result;
}

/** BUG-018 fix: Recursively sanitize org-tree data, removing malformed nodes. */
function sanitizeAgents(nodes: OfficeAgent[]): OfficeAgent[] {
  const out: OfficeAgent[] = [];
  for (const n of nodes) {
    if (!n || !n.id) continue;
    const cleaned: OfficeAgent = {
      id: n.id,
      name: n.name || "?",
      role: n.role || "unknown",
      status: n.status || "idle",
    };
    if (Array.isArray((n as any).children) && (n as any).children.length) {
      (cleaned as any).children = sanitizeAgents((n as any).children);
    }
    out.push(cleaned);
  }
  return out;
}

// ── Component ─────────────────────────────────────────────────────

export default function OfficeView() {
  const hostRef = useRef<HTMLDivElement>(null);
  const sceneRef = useRef<OfficeScene | null>(null);

  // ── Zustand selectors ──────────────────────────────────────────
  const selectedProjectId = useAppStore((s) => s.selectedProjectId);
  const selectedAgentId = useAppStore((s) => s.selectedAgentId);
  const setSelectedAgent = useAppStore((s) => s.setSelectedAgent);
  const setRightPanelTab = useAppStore((s) => s.setRightPanelTab);
  const orgTreeVersion = useAppStore((s) => s.orgTreeVersion);
  const processingAgents = useAppStore((s) => s.processingAgents);
  const activeCommunications = useAppStore((s) => s.activeCommunications);
  const setActiveCommunications = useAppStore((s) => s.setActiveCommunications);
  const userPingAgentIds = useAppStore((s) => s.userPingAgentIds);
  const projects = useAppStore((s) => s.projects);

  /** 当前项目显示名 —— 渲染在前台招牌上（弧面弯曲）。 */
  const projectName = useMemo(
    () => projects.find((p) => p.id === selectedProjectId)?.name ?? null,
    [projects, selectedProjectId],
  );

  // ── Local state (from API) ─────────────────────────────────────
  const [roots, setRoots] = useState<OfficeAgent[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  // FE-19：新手引导卡片开启中 → 藏起同角的氛围提示，避免左下角两块浮层打架
  const [hintOpen, setHintOpen] = useState(false);

  // ── Derived data ───────────────────────────────────────────────
  const agents = useMemo(() => flattenAgents(roots), [roots]);

  const communicatingIds = useMemo(() => {
    const ids = new Set<string>();
    activeCommunications.forEach((comm) => {
      if (comm.fromAgentId) ids.add(comm.fromAgentId);
      if (comm.toAgentId) ids.add(comm.toAgentId);
    });
    return ids;
  }, [activeCommunications]);

  // ── Interaction handler (PixiJS → React) ───────────────────────
  const handleInteraction = useCallback((event: OfficeInteraction) => {
    if (event.type === "select-agent") {
      setSelectedAgent(event.agentId);
      setRightPanelTab("chat");
      // FE-01（UX-01）：点人 = 显式「打开/聚焦」命令，必须在点击处直接发。
      // 只靠 selectedAgentId 变化的 effect 感知不到同 ID 重复点击（状态没变），
      // 「点甲→关聊天→再点甲」就得靠这条命令重开聊天。
      openAgentChat(event.agentId);
    }
  }, [setSelectedAgent, setRightPanelTab]);

  // ── Scene lifecycle (mount / resize / destroy) ─────────────────
  useEffect(() => {
    const host = hostRef.current;
    if (!host) return;
    let disposed = false;

    const scene = new OfficeScene(handleInteraction);
    sceneRef.current = scene;

    scene.mount(host).then(() => {
      if (disposed) return;
      const observer = new ResizeObserver(([entry]) => {
        scene.resize(entry.contentRect.width, entry.contentRect.height);
      });
      observer.observe(host);
      (scene as any).__observer = observer;
    }).catch((err) => {
      if (!disposed) {
        console.error("[OfficeView] Scene mount failed:", err);
        setError(`Office scene init error: ${err?.message || err}`);
      }
    });

    return () => {
      disposed = true;
      (scene as any).__observer?.disconnect?.();
      scene.destroy();
      sceneRef.current = null;
    };
  }, [handleInteraction]);

  // ── Load org tree for selected project ─────────────────────────
  useEffect(() => {
    let mounted = true;
    async function loadOffice() {
      if (!selectedProjectId) {
        setRoots([]);
        setLoading(false);
        return;
      }
      // BUG-001 修复：fetch 期间保留旧 roots（stale-but-populated > empty flash），
      // 只标记 loading 让 UI 可以选择显示遮罩而非清空。
      setLoading(true);
      try {
        const data = await getOrgTree(selectedProjectId);
        let parsed: any[];
        if (Array.isArray(data)) {
          parsed = data;
        } else if (data?.tree && Array.isArray(data.tree)) {
          parsed = data.tree;
        } else if (data?.id) {
          parsed = [data];
        } else {
          parsed = [];
        }
        if (mounted) {
          setRoots(sanitizeAgents(parsed));
          setError(null);
        }
      } catch (err: any) {
        // BUG-018 修复：AbortError 静默忽略，不清空 roots
        if (err?.name === "AbortError" || err?._aborted) return;
        if (mounted) setError(err instanceof Error ? err.message : "Failed to load office");
      } finally {
        if (mounted) setLoading(false);
      }
    }
    void loadOffice();
    return () => { mounted = false; };
  }, [selectedProjectId, orgTreeVersion]);

  // ── Poll communications for talking indicators ─────────────────
  useEffect(() => {
    if (!selectedProjectId) return;
    let mounted = true;
    const poll = async () => {
      try {
        const comms = await getCommunications({ projectId: selectedProjectId });
        if (mounted) setActiveCommunications(comms);
      } catch {
        // Office renders fine without transient comm events
      }
    };
    void poll();
    // BUG-005 fix: jittered interval to avoid lockstep polling
    const jitter = () => 3000 + Math.random() * 800 - 400;
    let timer: ReturnType<typeof setTimeout>;
    function schedule() { timer = setTimeout(() => { void poll().finally(schedule); }, jitter()); }
    schedule();
    return () => {
      mounted = false;
      clearTimeout(timer);
    };
  }, [selectedProjectId, setActiveCommunications]);

  // ── Push snapshot into scene every render ──────────────────────
  useEffect(() => {
    const snapshot: SceneSnapshot = {
      agents,
      selectedAgentId,
      communicatingIds,
      processingIds: new Set(processingAgents),
      userPingIds: new Set(userPingAgentIds),
      projectName,
    };
    sceneRef.current?.setSnapshot(snapshot);
  }, [agents, selectedAgentId, communicatingIds, processingAgents, userPingAgentIds, projectName]);

  // FE-07：成员名展示缓存 —— 窗口标题/固定角标要把 agentId 翻译成人名
  // （纯展示用途，见 navigation/agentNames.ts 的边界说明）
  useEffect(() => {
    rememberAgentNames(agents);
  }, [agents]);

  // ── Render ─────────────────────────────────────────────────────
  return (
    <div className="relative h-full w-full overflow-hidden bg-g-bg-soft">
      <div ref={hostRef} className="h-full w-full" />
      {error && (
        <div className="absolute top-4 left-4 rounded-gmLg border border-g-red bg-g-red-bg/95 backdrop-blur-sm px-3.5 py-2.5 text-xs text-g-red z-10 shadow-gm-md flex items-center gap-2">
          <svg className="w-4 h-4 text-g-red shrink-0" fill="none" viewBox="0 0 24 24" stroke="currentColor" strokeWidth={2}>
            <path strokeLinecap="round" strokeLinejoin="round" d="M12 9v4m0 4h.01M10.29 3.86L1.82 18a2 2 0 001.71 3h16.94a2 2 0 001.71-3L13.71 3.86a2 2 0 00-3.42 0z" />
          </svg>
          {error}
        </div>
      )}
      {!error && (
        <div className="absolute top-2 right-2 z-10 flex items-center gap-1.5 rounded-full bg-white/75 backdrop-blur-sm border border-g-border px-2.5 py-1 shadow-gm-sm">
          <span className={`w-1.5 h-1.5 rounded-full ${processingAgents.length > 0 ? "bg-g-green-vivid animate-pulse" : "bg-g-fg-4"}`} />
          <span className="text-[10px] text-g-fg-3 font-mono">
            PixiJS v8 · {agents.length} agents · {processingAgents.length} active
            {/* 超过席位的 agent 会被 OfficeScene 静默 slice 掉（不上场、无提示）。
                规则网格上限见 office/constants.ts 的 DESKS —— 这里把"丢了几个人"说出来。 */}
            {agents.length > MAX_VISIBLE_AGENTS && (
              <span className="text-g-yellow" title={`席位只有 ${MAX_VISIBLE_AGENTS} 个（规则网格上限），超出的不会出现在场景里`}>
                {" "}· ⚠ {agents.length - MAX_VISIBLE_AGENTS} 人无座
              </span>
            )}
          </span>
        </div>
      )}
      {!error && !loading && agents.length > 0 && (
        <div className="absolute bottom-2 left-2 z-10 flex items-center gap-1.5">
          {/* FE-19 新手引导（§8.8）挂载点：场景左下角。关闭态收成一枚
              「? 新手引导」小药丸 = 帮助重开入口；卡片非模态、不挡场景操作。 */}
          <OnboardingHint onOpenChange={setHintOpen} />
          {!hintOpen && (
            <div className="rounded-full bg-white/65 backdrop-blur-sm border border-g-border px-2.5 py-1 shadow-gm-sm pointer-events-none">
              <span className="text-[10px] text-g-fg-4">点击小人打开对话</span>
            </div>
          )}
        </div>
      )}
      {!error && loading && agents.length === 0 && (
        <div className="absolute inset-0 z-10 flex items-center justify-center pointer-events-none">
          <div className="flex items-center gap-2.5 rounded-gmLg bg-white/80 backdrop-blur-sm border border-g-border px-4 py-3 shadow-gm-md">
            <svg className="w-4 h-4 text-g-blue animate-spin" fill="none" viewBox="0 0 24 24">
              <circle className="opacity-25" cx="12" cy="12" r="10" stroke="currentColor" strokeWidth="4" />
              <path className="opacity-75" fill="currentColor" d="M4 12a8 8 0 018-8V0C5.373 0 0 5.373 0 12h4z" />
            </svg>
            <span className="text-xs text-g-fg-3">正在加载办公室…</span>
          </div>
        </div>
      )}
    </div>
  );
}
