import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { getCommunications, getTeamActivity } from "../../api";
import { useAppStore } from "../../store";
import { buildFlow, withLiveStates, type FlowSnapshot } from "./flowData";

const DAY = 86_400_000;
const EMPTY: FlowSnapshot = { agents: {}, events: [] };

interface Result {
  projectId: string;
  snapshot: FlowSnapshot;
  error: string | null;
}

export function useWorkFlow(projectId: string | null) {
  const [result, setResult] = useState<Result | null>(null);
  const reload = useRef<(() => void) | null>(null);
  const refresh = useCallback(() => reload.current?.(), []);
  const live = useAppStore(s => s.liveMap);
  const processing = useAppStore(s => s.processingAgents);

  useEffect(() => {
    if (!projectId) {
      setResult(null);
      return;
    }
    let disposed = false;
    let running = false;
    let queued: "full" | "signal" | null = null;
    let lastInbox = 0;
    let messages: readonly unknown[] = [];

    async function request(mode: "full" | "signal") {
      if (disposed || !projectId) return;
      // A WS signal arriving after the REST read began may describe a newer
      // transaction. Collapse bursts into one trailing read, never drop it.
      if (running) {
        if (queued !== "full") queued = mode;
        return;
      }
      running = true;
      const now = Date.now();
      try {
        const [activity, inbox] = await Promise.all([
          getTeamActivity(projectId, { since_ms: now - DAY, until_ms: now, limit: 1000 }),
          mode === "full" || now - lastInbox >= 10_000
            ? getCommunications({ projectId, limit: 50 }).catch(() => null)
            : null,
        ]);
        if (disposed) return;
        if (!("agents" in activity)) throw new Error("Missing team activity");
        if (Array.isArray(inbox)) {
          lastInbox = now;
          messages = inbox;
        }
        setResult({ projectId, snapshot: buildFlow(activity, messages), error: null });
      } catch {
        if (disposed) return;
        setResult(previous => ({
          projectId,
          snapshot: previous?.projectId === projectId ? previous.snapshot : EMPTY,
          error: "暂时无法更新团队动态，请重试。",
        }));
      } finally {
        running = false;
        if (queued && !disposed) {
          const next = queued;
          queued = null;
          void request(next);
        }
      }
    }

    const full = () => { void request("full"); };
    reload.current = full;
    const unsubscribe = useAppStore.subscribe((state, prev) => {
      if (document.hidden) return;
      if (state.socketReconnectVersion !== prev.socketReconnectVersion) full();
      else if (state.timelineVersion !== prev.timelineVersion || state.orgTreeVersion !== prev.orgTreeVersion) {
        void request("signal");
      }
    });
    const onVisible = () => { if (!document.hidden) full(); };
    const timer = window.setInterval(onVisible, 30_000);
    document.addEventListener("visibilitychange", onVisible);
    full();

    return () => {
      disposed = true;
      reload.current = null;
      unsubscribe();
      window.clearInterval(timer);
      document.removeEventListener("visibilitychange", onVisible);
    };
  }, [projectId]);

  const current = result?.projectId === projectId ? result : null;
  const snapshot = current?.snapshot ?? EMPTY;
  const agents = useMemo(() => withLiveStates(snapshot.agents, live, processing), [snapshot.agents, live, processing]);
  return {
    agents,
    events: snapshot.events,
    loading: !!projectId && !current,
    error: current?.error ?? null,
    refresh,
  };
}
