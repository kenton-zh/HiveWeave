import { describe, expect, it } from "vitest";
import { buildFlow, withLiveStates, type FlowActivity } from "./flowData";

type EventRow = NonNullable<FlowActivity["task_events"]>[number];

function event(ts: number, type: string, overrides: Partial<EventRow> = {}): EventRow {
  return { id: String(ts), ts, type, task_id: "t", title: "事件", ...overrides };
}

const activity: FlowActivity = {
  agents: [
    { id: "lead", name: "主编", role: "coordinator" },
    { id: "a", name: "作者", parent_id: "lead" },
    { id: "b", name: "编辑", parent_id: "lead" },
  ],
  task_segments: [
    { task_id: "t", title: "第一章", assignee_id: "b", reviewer_id: "lead",
      status: "reviewing", started_at: 14, ended_at: null, ongoing: true,
      workspace_mode: "shared", acceptance_status: "PENDING_REVIEW" },
  ],
  active_assignments: [
    { task_id: "t", task_title: "第一章", agent_id: "b", kind: "waiting", since: 14 },
    { task_id: "t", task_title: "第一章", agent_id: "lead", kind: "waiting", since: 14 },
  ],
  task_events: [
    event(17, "task.approved", { agent_id: "lead", detail: { assignee_id: "b" },
      acceptance_status: "PASSED" }),
    event(10, "task.claimed", { agent_id: "lead", detail: { creator_id: "lead", assignee_id: "a" } }),
    event(11, "task.running", { agent_id: "a" }),
    event(12, "task.reassigned", { agent_id: "lead", from_agent_id: "a", to_agent_id: "b" }),
    event(13, "task.submitted", { agent_id: "b", detail: { reviewer_id: "lead" } }),
    event(14, "task.reviewing", { agent_id: "lead" }),
    event(15, "task.running", { from_status: "reviewing", reason_code: "review_rework",
      agent_id: "lead", detail: { assignee_id: "b" } }),
    event(16, "task.acceptance_updated", { agent_id: "b", detail: { reviewer_id: "lead" } }),
    event(18, "task.closed"),
  ],
  window: { since: 1, until: 1000 }, changed: true, max_event_ts: 18,
  truncated: false, has_more_earlier: false,
};

describe("工作流事实", () => {
  it("按发生时的参与人映射改派、审批和原子返工，未记录的关闭人留空", () => {
    const { events } = buildFlow(activity, []);
    expect(events.map(e => [e.type, e.fromId, e.toId])).toEqual([
      ["dispatch", "lead", "a"], ["start", "a", null], ["handoff", "a", "b"],
      ["submit", "b", "lead"], ["review", "lead", null], ["rework", "lead", "b"],
      ["submit", "b", "lead"], ["approve", "lead", "b"], ["close", null, null],
    ]);
    expect(events[0].title).toBe("第一章");
    expect(events[0].acceptanceStatus).toBeNull();
    expect(events[7].acceptanceStatus).toBe("PASSED");
  });

  it("缺失历史收件人时不会借用当前持有人，未知事件也不会成为流转", () => {
    const { events } = buildFlow({ ...activity, task_events: [
      event(11, "task.submitted", { agent_id: "a" }),
      event(12, "task.approved", { agent_id: "lead" }),
      event(13, "task.extended"),
      event(14, "task.claimed", { from_status: "created", agent_id: "a" }),
    ] }, []);
    expect(events.map(e => [e.fromId, e.toId])).toEqual([["a", null], ["lead", null], ["a", null]]);
  });

  it("合并真实通信并剔除任务回声、重复消息和非成员连线", () => {
    const comm = { id: "m", from_agent_id: "lead", to_agent_id: "a",
      task_id: "t", created_at: 25, message_type: "normal" };
    const { events } = buildFlow(activity, [
      comm, comm, { ...comm, id: "echo", message_type: "task_event" },
      { ...comm, id: "dispatch", message_type: "task", created_at: 10 },
      { ...comm, id: "stale", to_agent_id: "elsewhere" },
      { ...comm, id: "system", message_type: "system" },
    ]);
    expect(events).toHaveLength(10);
    expect(events.at(-1)).toMatchObject({ fromId: "lead", toId: "a", at: 25, type: "message", taskId: "t" });
  });

  it("提交给上级和退回给作者的收件箱通知不会被画成反向派单", () => {
    const inbox = [
      {id: "report", from_agent_id: "b", to_agent_id: "lead", message_type: "task", created_at: 18, task_id: "t"},
      {id: "return", from_agent_id: "lead", to_agent_id: "b", message_type: "task", created_at: 20, task_id: "t"},
    ];
    expect(buildFlow(activity, inbox).events).toEqual(buildFlow(activity, []).events);
    expect(buildFlow({...activity, task_events: []}, inbox).events).toEqual([]);
  });

  it("按管理者实际交接的接收人绘制文件交接", () => {
    const {events} = buildFlow({...activity, task_events: [
      event(21, "task.workspace_handoff", {from_agent_id: "lead", to_agent_id: "b"}),
    ]}, []);
    expect(events[0]).toMatchObject({type:"handoff", label:"文件交接", fromId:"lead", toId:"b"});
  });

  it("代码批准、合入主分支、关单分别记录，合并人不会向执行者重复派单", () => {
    const { events } = buildFlow({ ...activity, task_events: [
      event(21, "task.approved", {agent_id: "lead", detail: {assignee_id: "a"}}),
      event(22, "task.merged", {agent_id: "lead", detail: {assignee_id: "a"}, workspace_mode: "isolated"}),
      event(23, "task.closed"),
    ] }, []);
    expect(events.map(e => e.type)).toEqual(["approve", "merge", "close"]);
    expect(events[1]).toMatchObject({fromId: "lead", toId: null, taskId: "t", workspaceMode: "isolated"});
  });

  it("大批量通信只保留最新的 100 个事件", () => {
    const messages = Array.from({ length: 140 }, (_, i) => ({
      id: String(i), fromAgentId: "a", toAgentId: "b", type: "normal", createdAt: i + 100,
    }));
    const { events } = buildFlow(activity, messages);
    expect(events).toHaveLength(100);
    expect(events[0].at).toBe(140);
    expect(events.at(-1)?.at).toBe(239);
  });

  it("任务待评审和当下正在运行的工具独立，历史任务不冒充运行状态", () => {
    const { agents } = buildFlow(activity, []);
    expect(agents.b).toMatchObject({ taskId: "t", taskTitle: "第一章", phase: "waiting",
      workspaceMode: "shared", acceptanceStatus: "PENDING_REVIEW" });
    expect(agents.a).toMatchObject({ taskId: null, phase: "idle" });
    const updated = withLiveStates(agents, {
      b: { agent_id: "b", status: "active", phase: "tool", detail: "read_file", since_ms: 20 },
    }, ["a"]);
    expect(updated.b).toMatchObject({ detail: "read_file", phase: "tool", taskStatus: "reviewing", since: 20 });
    expect(updated.a.phase).toBe("working");
    expect(agents.b.phase).toBe("waiting");
  });
});
