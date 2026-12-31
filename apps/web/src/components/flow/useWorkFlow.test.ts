import { act, renderHook, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { getCommunications, getTeamActivity } from "../../api";
import { useAppStore } from "../../store";
import type { FlowActivity } from "./flowData";
import { useWorkFlow } from "./useWorkFlow";

vi.mock("../../api", () => ({ getTeamActivity: vi.fn(), getCommunications: vi.fn() }));

function snapshot(id: string): FlowActivity {
  return {
    agents: [{ id, name: id }],
    task_segments: [], active_assignments: [],
    task_events: [{ id, ts: Date.now(), task_id: "t", agent_id: id, title: "开始执行", type: "task.running" }],
    max_event_ts: Date.now(), window: { since: 1, until: Date.now() },
    changed: true, truncated: false, has_more_earlier: false,
  };
}

describe("实时工作流", () => {
  beforeEach(() => {
    useAppStore.setState({ selectedProjectId: "a", liveMap: {}, processingAgents: [], timelineVersion: 0 });
    vi.mocked(getCommunications).mockResolvedValue([]);
    vi.mocked(getTeamActivity).mockResolvedValue(snapshot("a"));
  });
  afterEach(() => {
    vi.resetAllMocks();
    vi.useRealTimers();
  });

  it("切项目时立即移除旧图，旧请求迟到也不能覆盖新项目", async () => {
    let finish!: (response: FlowActivity) => void;
    vi.mocked(getTeamActivity)
      .mockResolvedValueOnce(snapshot("a"))
      .mockImplementationOnce(() => new Promise(resolve => { finish = resolve; }))
      .mockResolvedValueOnce(snapshot("b"));
    const { result, rerender } = renderHook((id: string | null) => useWorkFlow(id), { initialProps: "a" });
    await waitFor(() => expect(result.current.events[0]?.fromId).toBe("a"));
    act(() => result.current.refresh());
    rerender("b");
    expect(result.current.events).toEqual([]);
    await waitFor(() => expect(result.current.events[0]?.fromId).toBe("b"));
    await act(async () => finish(snapshot("a")));
    expect(Object.keys(result.current.agents)).toEqual(["b"]);
  });

  it("在途失效只合并补拉一次，工具状态面板更新不重拉账本", async () => {
    let finish!: (response: FlowActivity) => void;
    vi.mocked(getTeamActivity)
      .mockImplementationOnce(() => new Promise(resolve => { finish = resolve; }))
      .mockResolvedValueOnce(snapshot("b"));
    const { result } = renderHook(() => useWorkFlow("a"));
    act(() => {
      useAppStore.setState({ timelineVersion: 1 });
      useAppStore.setState({ timelineVersion: 2 });
    });
    expect(getTeamActivity).toHaveBeenCalledTimes(1);
    await act(async () => finish(snapshot("a")));
    await waitFor(() => expect(result.current.events[0]?.fromId).toBe("b"));
    const events = result.current.events;
    act(() => useAppStore.getState().setLiveMap({
      b: { agent_id: "b", status: "active", phase: "tool", detail: "write_file", since_ms: 51 },
    }));
    expect(result.current.agents.b.phase).toBe("tool");
    expect(result.current.events).toBe(events);
    expect(getTeamActivity).toHaveBeenCalledTimes(2);
    expect(getCommunications).toHaveBeenCalledTimes(1);
  });

  it("暂时断线保留最后一次快照，手动刷新能恢复，消息不可用不影响任务", async () => {
    vi.mocked(getTeamActivity)
      .mockResolvedValueOnce(snapshot("a"))
      .mockRejectedValueOnce(new Error("offline"))
      .mockResolvedValueOnce(snapshot("b"));
    vi.mocked(getCommunications).mockRejectedValue(new Error("inbox unavailable"));
    const { result } = renderHook(() => useWorkFlow("a"));
    await waitFor(() => expect(result.current.events[0]?.fromId).toBe("a"));
    act(() => result.current.refresh());
    await waitFor(() => expect(result.current.error).not.toBeNull());
    expect(result.current.events[0].fromId).toBe("a");
    act(() => result.current.refresh());
    await waitFor(() => expect(result.current.events[0]?.fromId).toBe("b"));
    expect(result.current.error).toBeNull();
  });

  it("无项目不请求，静默时兜底刷新，卸载后解除订阅", async () => {
    vi.useFakeTimers();
    const empty = renderHook(() => useWorkFlow(null));
    expect(empty.result.current.loading).toBe(false);
    empty.unmount();
    expect(getTeamActivity).not.toHaveBeenCalled();
    const { unmount } = renderHook(() => useWorkFlow("a"));
    await act(async () => { await vi.advanceTimersByTimeAsync(30_000); });
    expect(getTeamActivity).toHaveBeenCalledTimes(2);
    unmount();
    useAppStore.getState().bumpSocketReconnect();
    await vi.advanceTimersByTimeAsync(30_000);
    expect(getTeamActivity).toHaveBeenCalledTimes(2);
  });
});
