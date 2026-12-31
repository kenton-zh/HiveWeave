import type { AgentLivePhase, AgentLiveStatus } from "../../api";
import type { ActiveAssignment, TaskSegment, TeamActivityResponse, TimelineEvent } from "../timeline/types";

type FlowSegment = TaskSegment;
type LedgerEvent = TimelineEvent;
export type FlowActivity = TeamActivityResponse;

export interface FlowAgent {
  id: string;
  name: string;
  role: string;
  parentId: string | null;
  status: string;
  phase: AgentLivePhase;
  detail: string | null;
  since: number | null;
  taskId: string | null;
  taskTitle: string | null;
  taskStatus: string | null;
  workspaceMode: string | null;
  acceptanceStatus: string | null;
}

export interface FlowEvent {
  id: string;
  at: number;
  type: "dispatch" | "handoff" | "submit" | "review" | "approve" | "merge" | "rework" | "close" | "message" | "start" | "block";
  fromId: string | null;
  toId: string | null;
  taskId: string | null;
  title: string;
  label: string;
  detail: string;
  workspaceMode: string | null;
  acceptanceStatus: string | null;
}

export interface FlowSnapshot {
  agents: Record<string, FlowAgent>;
  events: FlowEvent[];
}

function text(value: unknown) {
  return typeof value === "string" && value.trim() ? value : null;
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

// A segment carries today's assignee and reviewer. Only a ledger event can
// attribute a past transfer, especially after reassignment or rework.
function transfer(row: LedgerEvent): Pick<FlowEvent, "type" | "label" | "fromId" | "toId"> | null {
  const actor = text(row.agent_id);
  const owner = text(row.detail?.assignee_id);
  const reviewer = text(row.detail?.reviewer_id);
  const route = (type: FlowEvent["type"], label: string, fromId = actor, toId: string | null = null) =>
    ({ type, label, fromId, toId: fromId === toId ? null : toId });

  switch (row.type) {
    case "task.claimed":
    case "task.created":
      if (!row.from_status && owner) {
        return route("dispatch", "派单", text(row.detail?.creator_id) ?? actor, owner);
      }
      if (row.type === "task.claimed") return route("start", "认领");
      return row.from_status ? null : route("dispatch", "建单");
    case "task.workspace_handoff":
      return route("handoff", "文件交接", text(row.from_agent_id), text(row.to_agent_id));
    case "task.reassigned":
    case "handoff.created":
      return route("handoff", row.type === "task.reassigned" ? "改派" : "交接",
        text(row.from_agent_id), text(row.to_agent_id));
    case "task.running":
      if (row.reason_code === "review_rework" || row.from_status === "reviewing" || row.from_status === "approved") {
        return route("rework", "打回", actor, owner);
      }
      return route("start", row.from_status === "blocked" ? "解除阻塞" : "开始", actor ?? owner);
    case "task.rework": return route("rework", "打回", actor, owner);
    case "task.acceptance_updated":
    case "task.submitted":
      return route("submit", row.type === "task.submitted" ? "提交" : "重提", actor ?? owner, reviewer);
    case "task.reviewing": return route("review", "评审", actor ?? reviewer);
    case "task.verifying": return route("review", "验证");
    case "task.approved": return route("approve", "通过", actor, owner);
    case "task.merged": return route("merge", "合入主分支");
    case "task.blocked": return route("block", "阻塞", actor ?? owner);
    case "task.closed": return route("close", "关闭");
    default: return null;
  }
}

function ledgerEvent(row: LedgerEvent, segment?: FlowSegment): FlowEvent | null {
  if (!text(row?.id) || !text(row.task_id) || !Number.isFinite(row.ts) || row.ts <= 0) return null;
  const movement = transfer(row);
  if (!movement) return null;
  return {
    ...movement,
    id: "task:" + row.id,
    at: row.ts,
    taskId: row.task_id,
    title: text(row.task_title) ?? text(segment?.title) ?? row.title,
    detail: text(row.detail?.detail) ?? row.title,
    workspaceMode: text(row.workspace_mode) ?? text(segment?.workspace_mode),
    acceptanceStatus: text(row.acceptance_status) ?? text(row.detail?.acceptance_status),
  };
}

function communication(row: unknown, agents: Record<string, FlowAgent>, tasks: Map<string, FlowSegment>): FlowEvent | null {
  if (!isRecord(row)) return null;
  const id = text(row.id);
  const at = row.created_at ?? row.createdAt;
  const fromId = text(row.from_agent_id ?? row.fromAgentId);
  const toId = text(row.to_agent_id ?? row.toAgentId);
  const kind = text(row.message_type ?? row.type);
  // Inbox "task" covers dispatch, submission and return notifications alike.
  // Only the task ledger records which transition actually happened.
  if (!id || typeof at !== "number" || !Number.isFinite(at) || at <= 0 ||
      !fromId || !toId || fromId === toId || !Object.hasOwn(agents, fromId) || !Object.hasOwn(agents, toId) ||
      kind === "task" || kind === "task_event" || kind === "system") return null;
  const taskId = text(row.task_id ?? row.taskId);
  const task = taskId ? tasks.get(taskId) : undefined;
  const label = kind === "escalation" ? "上报" : "通信";
  return {
    id: "inbox:" + id, at, type: "message",
    fromId, toId, taskId, title: text(task?.title) ?? text(row.subject) ?? "团队通信",
    label, detail: label, workspaceMode: text(task?.workspace_mode), acceptanceStatus: null,
  };
}

function currentWork(orders: ActiveAssignment[]) {
  const active = new Map<string, ActiveAssignment>();
  for (const order of orders) {
    const previous = active.get(order.agent_id);
    if (!previous || (order.kind === previous.kind ? order.since > previous.since : order.kind === "busy")) {
      active.set(order.agent_id, order);
    }
  }
  return active;
}

export function buildFlow(activity: FlowActivity, messages: readonly unknown[]): FlowSnapshot {
  const tasks = new Map(activity.task_segments.map(s => [s.task_id, s]));
  const active = currentWork(activity.active_assignments);
  const agents: Record<string, FlowAgent> = Object.create(null);
  for (const row of activity.agents) {
    const work = active.get(row.id);
    const task = work ? tasks.get(work.task_id) : undefined;
    agents[row.id] = {
      id: row.id, name: row.name, role: row.role ?? "", parentId: row.parent_id ?? null,
      status: row.status ?? "", phase: work?.kind === "waiting" ? "waiting" : "idle",
      since: work?.since ?? null, detail: null, taskId: work?.task_id ?? null,
      taskTitle: work?.task_title ?? null, taskStatus: task?.status ?? null,
      workspaceMode: text(task?.workspace_mode), acceptanceStatus: text(task?.acceptance_status),
    };
  }

  const events = new Map<string, FlowEvent>();
  for (const row of activity.task_events ?? []) {
    const event = ledgerEvent(row, tasks.get(row?.task_id));
    if (event) events.set(event.id, event);
  }
  for (const row of messages) {
    const event = communication(row, agents, tasks);
    if (!event || event.at < activity.window.since) continue;
    events.set(event.id, event);
  }
  return { agents, events: [...events.values()].sort((a, b) => a.at - b.at).slice(-100) };
}

export function withLiveStates(
  agents: Record<string, FlowAgent>,
  liveMap: Record<string, AgentLiveStatus>,
  processingAgents: readonly string[],
): Record<string, FlowAgent> {
  const processing = new Set(processingAgents);
  return Object.fromEntries(Object.entries(agents).map(([id, agent]) => {
    const live = liveMap[id];
    const phase = live?.phase ?? (processing.has(id) ? "working" : agent.phase);
    return [id, { ...agent, phase, detail: live?.detail ?? null, since: live?.since_ms ?? agent.since }];
  }));
}
