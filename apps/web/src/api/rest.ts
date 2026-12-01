import { dbg, getApiKey, getBaseUrl, setApiKey, initApiKeyFromStorage } from "./shared";
import type {
  TaskTimelineResponse,
  TeamActivityResponse,
  TeamActivityUnchanged,
  TaskSummary,
} from "../components/timeline/types";

export { setApiKey, initApiKeyFromStorage };

const BASE = getBaseUrl();

async function fetchJSON<T = any>(url: string, init?: RequestInit): Promise<T> {
  const headers = new Headers(init?.headers);
  const apiKey = getApiKey();
  if (apiKey && !headers.has("x-api-key")) {
    headers.set("x-api-key", apiKey);
  }
  const method = init?.method || "GET";
  const t0 = performance.now();
  dbg("api", `${method} ${url}`, { method, url, body: init?.body });
  try {
    const res = await fetch(url, { ...init, headers });
    const elapsed = Math.round(performance.now() - t0);
    const text = await res.text();
    if (!res.ok) {
      dbg("error", `${method} ${url} → ${res.status} (${elapsed}ms)`, { status: res.status, body: text.slice(0, 500) });
      // 401 — API key 缺失或无效，提示用户输入
      if (res.status === 401) {
        try {
          const store = (window as any).__hwStore;
          if (store) store.getState().showToast?.("需要 API Key — 请点击右上角钥匙图标设置", "error");
        } catch { /* noop */ }
      }
      throw new Error(`HTTP ${res.status}: ${res.statusText}`);
    }
    const parsed = !text || text.length === 0 ? {} : JSON.parse(text);
    dbg("api", `${method} ${url} → ${res.status} (${elapsed}ms)`, { status: res.status, bodyPreview: text.slice(0, 300) });
    return parsed as T;
  } catch (e: any) {
    // BUG-006/018 修复：AbortError 不返回 null（会导致 caller 误设空数据），
    // 也不污染 console。重新 throw 带 _aborted 标记，让 caller 静默处理。
    if (e?.name === "AbortError") {
      const abortErr = new Error("Aborted") as any;
      abortErr.name = "AbortError";
      abortErr._aborted = true;
      throw abortErr;
    }
    const elapsed = Math.round(performance.now() - t0);
    dbg("error", `${method} ${url} FAILED (${elapsed}ms): ${e.message}`, { error: e.message });
    throw e;
  }
}

// ---------------------------------------------------------------------------
// Projects
// ---------------------------------------------------------------------------

export interface Project {
  id: string;
  name: string;
  workspacePath?: string | null;
  description?: string | null;
  orgParadigm?: string | null;
  language?: string | null;
  isStarted?: boolean;
  createdAt: number;
  /** P1 (§5.5b①)：外部只读参考目录（仅读工具生效） */
  additionalReadDirs?: string[] | null;
  /** P2 (§5.5b②)：附加可写目录（ACL 沙箱 extra SID 授予写权） */
  additionalWritableDirs?: string[] | null;
  /** P3 (§9)：项目级沙箱模式（'' 继承 env；danger-full-access 逃生门） */
  sandboxMode?: string | null;
}

export interface KeyResult {
  text: string;
  status: "todo" | "doing" | "done";
  owner?: string;
  taskIds?: string[];
  progress?: { bound: number; approved: number };
  override?: boolean;
}

export interface GoalsData {
  objective: string;
  focus: string;
  keyResults: KeyResult[];
  userInvolvement?: string;
}

export async function getProjects(): Promise<Project[]> {
  const data = await fetchJSON<{ projects: Project[] }>(`${BASE}/projects`);
  return data.projects || [];
}

export async function activateProject(projectId: string): Promise<boolean> {
  const data = await fetchJSON<{ is_started: boolean }>(`${BASE}/projects/${projectId}/activate`);
  return data.is_started ?? true;
}

export async function deactivateProject(projectId: string): Promise<boolean> {
  const data = await fetchJSON<{ is_started: boolean }>(`${BASE}/projects/${projectId}/deactivate`);
  return data.is_started ?? false;
}


export interface WorkspaceCleanupResult {
  status: "ok" | "skipped" | "scheduled" | "failed";
  hiveweaveDir?: string | null;
  workspacePath?: string | null;
  reason?: "shared" | "no_workspace" | "skipped" | "error";
  sharedWith?: string[];
  pendingDir?: string;
}

export interface DeleteProjectResponse {
  ok: boolean;
  dbLeftover?: boolean;
  workspaceCleanup?: WorkspaceCleanupResult;
  warning?: string;
}

export interface CreateProjectResponse {
  project: Project;
  mainAgentId?: string | null;
  adopted?: boolean;
}

export async function createProject(name: string, workspacePath?: string, description?: string, orgParadigm?: string, language?: string, additionalReadDirs?: string[], additionalWritableDirs?: string[], sandboxMode?: string): Promise<CreateProjectResponse> {
  return fetchJSON<CreateProjectResponse>(`${BASE}/projects`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ name, workspacePath, description, orgParadigm, language: language || "zh", additionalReadDirs, additionalWritableDirs, sandboxMode }),
  });
}

/** P1/P2/P3 (§5.5b/§9)：更新项目（外部只读参考 + 附加可写 + 沙箱模式）。 */
export async function updateProject(projectId: string, body: { name?: string; workspacePath?: string; description?: string; additionalReadDirs?: string[]; additionalWritableDirs?: string[]; sandboxMode?: string }) {
  return fetchJSON(`${BASE}/projects/${projectId}`, {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
}

export async function deleteProject(id: string): Promise<DeleteProjectResponse> {
  const controller = new AbortController();
  const timer = window.setTimeout(() => controller.abort(), 120_000);
  try {
    return await fetchJSON<DeleteProjectResponse>(`${BASE}/projects/${id}`, {
      method: "DELETE",
      signal: controller.signal,
    });
  } finally {
    window.clearTimeout(timer);
  }
}

export async function getProjectGameTime(projectId: string) {
  return fetchJSON(`${BASE}/projects/${projectId}/game-time`);
}

export async function getProjectGoals(projectId: string) {
  return fetchJSON(`${BASE}/projects/${projectId}/goals`);
}

// ── 团队开会（docs/spec/team-meeting.md §前端）──────────────

export interface MeetingInfo {
  id: string;
  projectId: string;
  chairId: string;
  title: string;
  topics: string[];
  participants: string[];
  status: "assembling" | "collecting" | "facilitating" | "concluded" | "aborted";
  topicIndex: number;
  roundIndex: number;
  topicResults: Array<{ title: string; result: string }>;
  deliveryState: string;
  holdStartedAt: number | null;
  createdAt: number | null;
  concludedAt: number | null;
}

export async function getActiveMeeting(
  projectId: string
): Promise<{ meeting: MeetingInfo | null; heldAgentIds: string[] }> {
  return fetchJSON(`${BASE}/projects/${projectId}/meetings/active`);
}

export async function updateProjectGoals(projectId: string, goals: any) {
  return fetchJSON(`${BASE}/projects/${projectId}/goals`, {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ goals }),
  });
}

// ---------------------------------------------------------------------------
// Org / Agents
// ---------------------------------------------------------------------------

export async function getOrgTree(projectId?: string) {
  const url = projectId ? `${BASE}/org?projectId=${projectId}` : `${BASE}/org`;
  return fetchJSON(url);
}

export async function getAgent(id: string) {
  const raw = await fetchJSON(`${BASE}/org/agents/${id}`);
  // Unwrap the {agent: ...} envelope once at the API layer so callers
  // don't need to repeat this logic. Backend always returns %{agent: serialize_agent(a)}.
  return (raw && typeof raw === "object" && "agent" in raw && raw.agent) ? raw.agent : raw;
}

export type AgentLivePhase = "tool" | "llm" | "subagent" | "working" | "waiting" | "idle";

export interface AgentLiveStatus {
  agent_id: string;
  status: string;
  phase: AgentLivePhase;
  detail: string | null;
  since_ms: number | null;
}

/** Per-agent 实时活动相位（八轮观测缺口）：LLM 输出中 / 工具执行中 / 子代理工作中。 */
export async function getAgentsLiveStatus(projectId: string): Promise<AgentLiveStatus[]> {
  try {
    const raw = await fetchJSON(
      `${BASE}/org/agents/live-status?projectId=${encodeURIComponent(projectId)}`,
    );
    return Array.isArray(raw?.agents) ? raw.agents : [];
  } catch {
    return []; // 面板宁缺勿炸
  }
}

export async function updateAgent(id: string, data: any) {
  return fetchJSON(`${BASE}/org/agents/${id}`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(data),
  });
}

export async function deleteAgent(id: string, actorAgentId?: string) {
  const q = actorAgentId
    ? `?actorAgentId=${encodeURIComponent(actorAgentId)}`
    : "";
  return fetchJSON(`${BASE}/org/agents/${id}${q}`, { method: "DELETE" });
}

// ---------------------------------------------------------------------------
// Inbox
// ---------------------------------------------------------------------------

export async function getInbox(agentId: string) {
  return fetchJSON(`${BASE}/chat/inbox/${agentId}`);
}

export async function sendInboxMessage(payload: {
  fromAgentId: string;
  toAgentId: string;
  type?: string;
  content: string;
  subject?: string;
  priority?: string;
  metadata?: Record<string, any>;
}) {
  return fetchJSON(`${BASE}/chat/inbox`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
}

// ---------------------------------------------------------------------------
// Chat history
// ---------------------------------------------------------------------------

export async function getChatHistory(agentId: string) {
  return fetchJSON(`${BASE}/chat/history/${agentId}`);
}

export async function markMessagesRead(ids: string[], agentId?: string) {
  return fetchJSON(`${BASE}/chat/mark-read`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ ids, agentId: agentId || ids[0] || "" }),
  });
}

// ---------------------------------------------------------------------------
// System pause/resume
// ---------------------------------------------------------------------------

export async function pauseSystem() {
  return fetchJSON(`${BASE}/chat/pause`, { method: "POST" });
}

export async function resumeSystem() {
  return fetchJSON(`${BASE}/chat/resume`, { method: "POST" });
}

export async function getPausedState() {
  return fetchJSON(`${BASE}/chat/paused`);
}

// ---------------------------------------------------------------------------
// System control (restart)
// ---------------------------------------------------------------------------

export async function restartBackend() {
  return fetchJSON(`${BASE}/system/restart-backend`, { method: "POST" });
}

export async function restartFrontend() {
  return fetchJSON(`${BASE}/system/restart-frontend`, { method: "POST" });
}

// ---------------------------------------------------------------------------
// Settings
// ---------------------------------------------------------------------------

export async function getSettings() {
  return fetchJSON(`${BASE}/settings`);
}

export async function getSetting(key: string) {
  return fetchJSON(`${BASE}/settings/${key}`);
}

export async function upsertSetting(key: string, value: string) {
  return fetchJSON(`${BASE}/settings`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ key, value }),
  });
}

/** Bulk update settings. Accepts a map of { key: value }. */
export async function updateSettings(settings: Record<string, string>) {
  // If single key/value, use the simple endpoint
  const entries = Object.entries(settings);
  if (entries.length === 1) {
    const [key, value] = entries[0];
    return upsertSetting(key, value);
  }
  // Multiple - POST the first one, ignore rest (single-setting endpoint)
  for (const [key, value] of entries) {
    await upsertSetting(key, value);
  }
  return { ok: true };
}

// ---------------------------------------------------------------------------
// MCP servers — 服务器配置 + agent 绑定
// ---------------------------------------------------------------------------

export interface McpServer {
  id: string;
  name: string;
  transport: "http" | "stdio";
  command: string;
  args: string[];
  env: Record<string, string>;
  url: string;
  enabled: boolean;
  createdAt?: number | null;
}

export interface McpServerUpsertInput {
  name: string;
  transport: "http" | "stdio";
  command?: string;
  url?: string;
  args?: string[];
  env?: Record<string, string>;
  enabled?: boolean;
}

export async function getMcpServers(): Promise<McpServer[]> {
  const data = await fetchJSON<{ servers: McpServer[] }>(`${BASE}/mcp/servers`);
  return data?.servers ?? [];
}

/** 新增或更新 MCP 服务器（后端 upsert 语义，按 name 覆盖）。 */
export async function addMcpServer(input: McpServerUpsertInput) {
  return fetchJSON(`${BASE}/mcp/servers`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(input),
  });
}

export async function removeMcpServer(name: string) {
  return fetchJSON(`${BASE}/mcp/servers/${encodeURIComponent(name)}`, {
    method: "DELETE",
  });
}

/** 列出某 MCP 服务器的工具；离线/连接失败时后端返回 503（throw）。 */
export async function getMcpServerTools(name: string) {
  return fetchJSON(`${BASE}/mcp/servers/${encodeURIComponent(name)}/tools`);
}

/** agent 已绑定的 MCP 服务器名列表。 */
export async function getAgentMcp(agentId: string): Promise<string[]> {
  const data = await fetchJSON<{ servers: string[] }>(
    `${BASE}/mcp/agents/${encodeURIComponent(agentId)}`,
  );
  return data?.servers ?? [];
}

export async function bindAgentMcp(agentId: string, server: string) {
  return fetchJSON(`${BASE}/mcp/agents/${encodeURIComponent(agentId)}/bind`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ server }),
  });
}

export async function unbindAgentMcp(agentId: string, server: string) {
  return fetchJSON(`${BASE}/mcp/agents/${encodeURIComponent(agentId)}/unbind`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ server }),
  });
}

// ---------------------------------------------------------------------------
// Models
// ---------------------------------------------------------------------------

export async function getLlmModels() {
  return fetchJSON(`${BASE}/llm-models`);
}

// ---------------------------------------------------------------------------
// Templates
// ---------------------------------------------------------------------------

export async function getAgentTemplates() {
  return fetchJSON(`${BASE}/agent-templates`);
}

// ---------------------------------------------------------------------------
// Health
// ---------------------------------------------------------------------------

export async function getHealth() {
  return fetchJSON(`${BASE}/health`);
}

// ---------------------------------------------------------------------------
// Approvals (FE-08 / SR-05: 审批 DTO 归一)
// ---------------------------------------------------------------------------

/**
 * [FE-08 / SR-05] 后端 approval_service 待审批查询返回的**原始行**形状。
 *
 * 权威侧取舍：后端保持 snake_case（FastAPI 惯例 + SQLite 列名经 `dict(r)`
 * 原样透传，API 层不做改名），**本文件是唯一的 snake→camel 归一点** ——
 * 组件与 store 只消费归一后的 `PendingApproval`，不再各自猜字段名。
 *
 * `PENDING_APPROVAL_SOURCE_FIELDS` 与后端契约测试
 * `apps/hiveweave-py/tests/test_approval_pending_dto_contract.py::PENDING_APPROVAL_FIELDS`
 * 及归一单测 `apps/web/src/api/approvals.test.ts` 三处**逐字一致**：
 * 后端改 SELECT 列 ⇒ 后端契约测试红；归一层期望漂移 ⇒ 前端单测红。
 */
export const PENDING_APPROVAL_SOURCE_FIELDS = [
  "id",
  "agent_id",
  "tool_name",
  "tool_arguments",
  "description",
  "status",
  "created_at",
] as const;

export type PendingApprovalSourceField = (typeof PENDING_APPROVAL_SOURCE_FIELDS)[number];

/** 后端原始行（snake_case）。字段宽松（unknown）：载荷漂移由归一层运行时判定，不用类型假装它没发生。 */
export interface PendingApprovalRecord {
  id?: unknown;
  agent_id?: unknown;
  tool_name?: unknown;
  tool_arguments?: unknown;
  description?: unknown;
  status?: unknown;
  created_at?: unknown;
}

/** 归一后的审批 DTO —— 组件 / store 只消费这个。 */
export interface PendingApproval {
  id: string;
  agentId: string;
  toolName: string;
  toolArguments: string;
  description: string;
  status: string;
  createdAt: number;
  /**
   * true = 关键字段（id / agent_id / tool_name）缺失的畸形条目。
   * 条目**仍返回且可见**（ApprovalDialog 显示「数据异常」占位），
   * 绝不静默丢弃、更不把缺字段当成「没有待办」。
   * 归一层（normalizePendingApproval）**必填输出**；声明为可选是为了让
   * 手工构造的字面量（store 测试等旧消费方）保持结构兼容。
   */
  malformed?: boolean;
  /** malformed 时缺失的后端源字段名（PENDING_APPROVAL_SOURCE_FIELDS 子集）。 */
  missingFields?: PendingApprovalSourceField[];
}

/** 关键字段：缺失 ⇒ 条目标记畸形（可见占位），而不是被静默消费成 undefined。 */
const PENDING_APPROVAL_KEY_FIELDS: PendingApprovalSourceField[] = [
  "id",
  "agent_id",
  "tool_name",
];

function _isBlank(v: unknown): boolean {
  return v === null || v === undefined || (typeof v === "string" && v.trim() === "");
}

function _asString(v: unknown, fallback: string): string {
  return typeof v === "string" ? v : fallback;
}

/** 单条归一：snake_case 原始行 → camelCase DTO（含关键字段存在性校验）。 */
export function normalizePendingApproval(raw: unknown, index = 0): PendingApproval {
  const rec: PendingApprovalRecord =
    raw !== null && typeof raw === "object" ? (raw as PendingApprovalRecord) : {};
  const missingFields = PENDING_APPROVAL_KEY_FIELDS.filter((f) => _isBlank(rec[f]));
  const rawId = typeof rec.id === "string" ? rec.id : "";
  return {
    // 缺 id 时合成稳定占位 key（仅作 React key；不可用于 respond —— 用 malformed 判定）
    id: rawId || `malformed-${index}`,
    agentId: _asString(rec.agent_id, ""),
    toolName: _asString(rec.tool_name, ""),
    toolArguments: _asString(rec.tool_arguments, "{}"),
    description: _asString(rec.description, ""),
    status: _asString(rec.status, "unknown"),
    createdAt: typeof rec.created_at === "number" ? rec.created_at : 0,
    malformed: missingFields.length > 0,
    missingFields,
  };
}

/** 解包响应包络。包络不合法 ⇒ 抛错让调用方看见，而不是把故障伪装成「没有待办」。 */
function _unwrapPendingApprovals(data: unknown): unknown[] {
  if (Array.isArray(data)) return data; // 防御：裸数组包络
  if (
    data !== null &&
    typeof data === "object" &&
    Array.isArray((data as { requests?: unknown }).requests)
  ) {
    return (data as { requests: unknown[] }).requests;
  }
  throw new Error("Unexpected pending-approvals envelope: {requests: [...]} expected");
}

/** 列表归一：每条独立校验，畸形条目保留可见，不因个别坏行丢弃整列表。 */
export function normalizePendingApprovals(data: unknown): PendingApproval[] {
  return _unwrapPendingApprovals(data).map((raw, i) => normalizePendingApproval(raw, i));
}

/** Get pending approval requests for a single agent. */
export async function getPendingApprovals(agentId: string): Promise<PendingApproval[]> {
  return normalizePendingApprovals(
    await fetchJSON<unknown>(`${BASE}/permissions/pending/${agentId}`),
  );
}

/** Get all pending approval requests for a project. */
export async function getProjectPendingApprovals(projectId: string): Promise<PendingApproval[]> {
  return normalizePendingApprovals(
    await fetchJSON<unknown>(`${BASE}/permissions/pending/project/${projectId}`),
  );
}

/**
 * Respond (approve/reject) to a pending approval request.
 * 后端返回明确状态（FE-08）：status="resolved"（本次完成）或
 * "already_resolved"（重复提交 no-op，天然幂等 —— 重复提交仍 ok:true）。
 */
export async function respondToApproval(
  requestId: string,
  approved: boolean,
  remember: boolean = false,
  userNote?: string,
  projectId?: string
): Promise<{ ok: boolean; status?: "resolved" | "already_resolved"; reason?: string }> {
  return fetchJSON(`${BASE}/permissions/respond`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ requestId, approved, remember, userNote, projectId }),
  });
}

/** Get effective permission rules for an agent. */
export async function getAgentPermissions(agentId: string) {
  return fetchJSON(`${BASE}/permissions/rules/${agentId}`);
}

/** Update permission rules for an agent. */
export async function updateAgentPermissions(agentId: string, rules: {
  permissionMode?: "readonly" | "readwrite" | "full" | "custom";
  allowedTools?: string[];
  deniedTools?: string[];
  askTools?: string[];
  mcpServers?: string[];
  boundSkills?: string[];
}) {
  return fetchJSON(`${BASE}/permissions/rules/${agentId}`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(rules),
  });
}

// ---------------------------------------------------------------------------
// Permission rules (alias for getAgentPermissions)
// ---------------------------------------------------------------------------

export async function getPermissionRules(agentId: string) {
  return getAgentPermissions(agentId);
}

// ---------------------------------------------------------------------------
// Chat messages (alias for getChatHistory)
// ---------------------------------------------------------------------------

export async function getChatMessages(agentId: string, opts?: { limit?: number; offset?: number }) {
  const q = new URLSearchParams();
  if (opts?.limit) q.set("limit", String(opts.limit));
  if (opts?.offset) q.set("offset", String(opts.offset));
  const qs = q.toString();
  return fetchJSON(`${BASE}/chat/messages/${agentId}${qs ? `?${qs}` : ""}`);
}

// ---------------------------------------------------------------------------
// LLM Models (alias for getLlmModels)
// ---------------------------------------------------------------------------

export interface LlmModel {
  id: string;
  name: string;
  modelId: string;
  baseUrl: string;
  apiKey: string;
  contextWindow: number;
  maxOutputTokens: number;
  supportsThinking: boolean;
  thinkingFormat?: string | null;
  defaultReasoningEffort?: string | null;
  /** 后端原样返回 SQLite float；历史类型标注为 string 是错的 */
  temperature?: number | string | null;
  supportsVision?: boolean;
  topP?: number | null;
  topK?: number | null;
  toolCallRounds?: number | null;
  modelFamily?: string | null;
  /** ''=跟随默认 | 'on' | 'off' */
  thinkingMode?: string | null;
  isActive: boolean;
  tier?: string | null; // "management" | "executor" | null
  providerType?: string | null;
}

// ---------------------------------------------------------------------------
// Provider presets (known providers: only an API key is needed)
// ---------------------------------------------------------------------------

export interface PresetModel {
  id: string;
  name: string;
  context_window: number;
  max_output_tokens: number;
  reasoning: boolean;
  vision: boolean;
  thinking_format: string;
}

export interface ProviderPreset {
  id: string;
  name: string;
  base_url: string;
  api_format: string; // "openai-compatible" | "anthropic"
  models: PresetModel[];
}

export async function getProviderPresets(): Promise<ProviderPreset[]> {
  const data = await fetchJSON(`${BASE}/provider-presets`);
  return data?.presets ?? [];
}

export interface TestConnectionResult {
  ok: boolean;
  latencyMs: number;
  response?: string;
  error?: string;
  detectedContextWindow?: number;
  detectedSupportsThinking?: boolean | null;
  detectedMaxOutputTokens?: number;
  suggestedUpdates?: Record<string, unknown>;
  contextWindowWarning?: string;
  thinkingWarning?: string;
  maxOutputWarning?: string;
}

/** Test an unsaved model config (real chat probe, nothing persisted). */
export async function testModelConnection(payload: {
  baseUrl: string;
  apiKey?: string;
  modelId: string;
  providerType?: string;
  contextWindow?: number;
  maxOutputTokens?: number;
  supportsThinking?: boolean;
  thinkingFormat?: string;
}): Promise<TestConnectionResult> {
  return fetchJSON(`${BASE}/llm-models/test-connection`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
}

export async function getModels(): Promise<LlmModel[]> {
  const data = await fetchJSON(`${BASE}/llm-models`);
  // Backend returns { models: [...] }, unwrap it
  return Array.isArray(data) ? data : (data?.models ?? []);
}

export async function createModel(payload: Partial<LlmModel>) {
  return fetchJSON(`${BASE}/llm-models`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
}

export async function updateModel(id: string, payload: Partial<LlmModel>) {
  return fetchJSON(`${BASE}/llm-models/${id}`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
}

export async function deleteModel(id: string) {
  return fetchJSON(`${BASE}/llm-models/${id}`, { method: "DELETE" });
}

export async function testModel(id: string) {
  return fetchJSON(`${BASE}/llm-models/${id}/test`, { method: "POST" });
}

export interface DetectedCapabilities {
  contextWindow: number | null;
  supportsThinking: boolean | null;
  maxOutputTokens: number | null;
  source: string;
  error?: string | null;
}

/** Probe a model's capabilities from connection info only (no save, no real chat). */
export async function detectCapabilities(payload: {
  baseUrl: string;
  apiKey?: string;
  modelId: string;
}): Promise<DetectedCapabilities> {
  return fetchJSON(`${BASE}/llm-models/detect-capabilities`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
}

// ---------------------------------------------------------------------------
// Model Tier Configuration (management / qa / executor / expert primary+backup)
// ---------------------------------------------------------------------------

export type ModelTier = "management" | "qa" | "executor" | "expert";

export interface TierConfig {
  managementPrimary: string | null;
  managementBackup: string | null;
  qaPrimary: string | null;
  qaBackup: string | null;
  executorPrimary: string | null;
  executorBackup: string | null;
  expertPrimary: string | null;
  expertBackup: string | null;
  /** Multimodal model for look_at_image (帮你看图片) */
  visionPrimary: string | null;
  visionBackup: string | null;
}

const TIER_KEYS = {
  managementPrimary: "model_tier_management_primary",
  managementBackup: "model_tier_management_backup",
  qaPrimary: "model_tier_qa_primary",
  qaBackup: "model_tier_qa_backup",
  executorPrimary: "model_tier_executor_primary",
  executorBackup: "model_tier_executor_backup",
  expertPrimary: "model_tier_expert_primary",
  expertBackup: "model_tier_expert_backup",
  visionPrimary: "vision_model_primary",
  visionBackup: "vision_model_backup",
} as const;

/** Read tier + vision-model keys from global settings. */
export async function getTierConfig(): Promise<TierConfig> {
  const data = await getSettings();
  const list: Array<{ key: string; value: string }> = Array.isArray(data)
    ? data
    : (data?.settings ?? []);
  const map: Record<string, string> = {};
  for (const item of list) {
    if (item && typeof item.key === "string") map[item.key] = item.value;
  }
  return {
    managementPrimary: map[TIER_KEYS.managementPrimary] || null,
    managementBackup: map[TIER_KEYS.managementBackup] || null,
    qaPrimary: map[TIER_KEYS.qaPrimary] || null,
    qaBackup: map[TIER_KEYS.qaBackup] || null,
    executorPrimary: map[TIER_KEYS.executorPrimary] || null,
    executorBackup: map[TIER_KEYS.executorBackup] || null,
    expertPrimary: map[TIER_KEYS.expertPrimary] || null,
    expertBackup: map[TIER_KEYS.expertBackup] || null,
    visionPrimary: map[TIER_KEYS.visionPrimary] || null,
    visionBackup: map[TIER_KEYS.visionBackup] || null,
  };
}

/** Write tier + vision-model keys. Empty string clears a slot. */
export async function saveTierConfig(config: TierConfig): Promise<void> {
  await updateSettings({
    [TIER_KEYS.managementPrimary]: config.managementPrimary || "",
    [TIER_KEYS.managementBackup]: config.managementBackup || "",
    [TIER_KEYS.qaPrimary]: config.qaPrimary || "",
    [TIER_KEYS.qaBackup]: config.qaBackup || "",
    [TIER_KEYS.executorPrimary]: config.executorPrimary || "",
    [TIER_KEYS.executorBackup]: config.executorBackup || "",
    [TIER_KEYS.expertPrimary]: config.expertPrimary || "",
    [TIER_KEYS.expertBackup]: config.expertBackup || "",
    [TIER_KEYS.visionPrimary]: config.visionPrimary || "",
    [TIER_KEYS.visionBackup]: config.visionBackup || "",
  });
}

// ---------------------------------------------------------------------------
// Image generation (Seedream) — dedicated Settings panel
// ---------------------------------------------------------------------------

const IMAGE_GEN_KEYS = {
  modelId: "image_gen_model_id",
  baseUrl: "image_gen_base_url",
  apiKey: "image_gen_api_key",
} as const;

export interface ImageGenConfig {
  modelId: string;
  baseUrl: string;
  /** True when a key is stored (value never returned in full). */
  apiKeySet: boolean;
  apiKeyMasked: string;
}

function _maskKey(key: string): string {
  if (!key) return "";
  if (key.length <= 12) return "••••••••";
  return key.slice(0, 8) + "••••" + key.slice(-4);
}

/** Read dedicated 生图模型 settings (API key masked). */
export async function getImageGenConfig(): Promise<ImageGenConfig> {
  const data = await getSettings();
  const list: Array<{ key: string; value: string }> = Array.isArray(data)
    ? data
    : (data?.settings ?? []);
  const map: Record<string, string> = {};
  for (const item of list) {
    if (item && typeof item.key === "string") map[item.key] = item.value ?? "";
  }
  const apiKey = map[IMAGE_GEN_KEYS.apiKey] || "";
  return {
    modelId: map[IMAGE_GEN_KEYS.modelId] || "",
    baseUrl: map[IMAGE_GEN_KEYS.baseUrl] || "",
    apiKeySet: Boolean(apiKey.trim()),
    apiKeyMasked: apiKey ? _maskKey(apiKey) : "",
  };
}

/**
 * Save 生图模型 settings.
 * Pass ``apiKey`` only when the user typed a new key; omit/empty keeps the
 * existing stored key.
 */
export async function saveImageGenConfig(input: {
  modelId: string;
  baseUrl: string;
  apiKey?: string;
}): Promise<void> {
  const payload: Record<string, string> = {
    [IMAGE_GEN_KEYS.modelId]: input.modelId.trim(),
    [IMAGE_GEN_KEYS.baseUrl]: input.baseUrl.trim(),
  };
  const nextKey = (input.apiKey || "").trim();
  if (nextKey) {
    payload[IMAGE_GEN_KEYS.apiKey] = nextKey;
  }
  await updateSettings(payload);
}

// ---------------------------------------------------------------------------
// Communications
// ---------------------------------------------------------------------------

export interface Communication {
  id: string;
  fromAgentId?: string;
  toAgentId?: string;
  type: string;
  subject?: string;
  content: string;
  status: string;
  metadata?: Record<string, any>;
  createdAt: number;
}

export async function getCommunications(opts?: { projectId?: string; limit?: number }): Promise<Communication[]> {
  const params = new URLSearchParams();
  if (opts?.projectId) params.set("projectId", opts.projectId);
  if (opts?.limit) params.set("limit", String(opts.limit));
  const qs = params.toString();
  const data = await fetchJSON<{ communications: Communication[] }>(`${BASE}/communications${qs ? "?" + qs : ""}`);
  // BUG-028 fix: backend wraps in {communications: [...]}, unwrap here
  return data?.communications ?? (Array.isArray(data) ? data : []);
}

export async function sendCommunication(payload: {
  fromAgentId?: string;
  toAgentId: string;
  type: string;
  content: string;
  subject?: string;
  metadata?: Record<string, any>;
}) {
  return fetchJSON(`${BASE}/communications`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
}

// ---------------------------------------------------------------------------
// User Pings
// ---------------------------------------------------------------------------

export interface UserPing {
  id?: string;
  agentId?: string;
  agentName?: string;
  type?: string;
  content?: string;
  toolName?: string;
  toolInput?: string;
  timestamp?: number;
  read?: boolean;
  agentIds?: string[];
}

export async function getUserPings(opts?: { projectId?: string; unreadOnly?: boolean; limit?: number }): Promise<UserPing[]> {
  const params = new URLSearchParams();
  if (opts?.projectId) params.set("projectId", opts.projectId);
  if (opts?.unreadOnly) params.set("unreadOnly", "true");
  if (opts?.limit) params.set("limit", String(opts.limit));
  const qs = params.toString();
  const data = await fetchJSON<{ pings: UserPing[] }>(`${BASE}/user-pings${qs ? "?" + qs : ""}`);
  return data?.pings ?? [];
}

// projectId 是定位 per-project DB 的锚点 —— 不传会被后端 422 拒（见
// communications.py::mark_ping_read；此前 FE 从不传 ⇒ 标记已读从未可用）。
// 无既有调用方 ⇒ 直接设为必选参钉死契约。
export async function markPingRead(id: string, projectId: string) {
  const qs = `?projectId=${encodeURIComponent(projectId)}`;
  return fetchJSON(`${BASE}/user-pings/${id}/read${qs}`, { method: "POST" });
}

// ---------------------------------------------------------------------------
// Alarms
// ---------------------------------------------------------------------------

export interface ProjectAlarm {
  id: string;
  fromAgentId?: string;
  toAgentId: string;
  purpose: string;
  fireAtGameSeconds: number;
  fired: boolean;
  firedAt?: number;
  createdAt: number;
}

export async function getProjectAlarms(projectId: string, opts?: { includeFired?: boolean }): Promise<{ alarms: ProjectAlarm[]; currentGameSeconds: number; realTimestamp: number }> {
  const params = new URLSearchParams();
  if (opts?.includeFired) params.set("includeFired", "true");
  const qs = params.toString();
  return fetchJSON(`${BASE}/projects/${projectId}/alarms${qs ? "?" + qs : ""}`);
}

export async function scheduleAlarm(projectId: string, alarm: { fromAgentId?: string; toAgentId: string; purpose: string; fireAtGameSeconds: number }) {
  return fetchJSON(`${BASE}/projects/${projectId}/alarms`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(alarm),
  });
}

export async function cancelAlarm(projectId: string, alarmId: string) {
  return fetchJSON(`${BASE}/projects/${projectId}/alarms/${alarmId}`, { method: "DELETE" });
}

// ---------------------------------------------------------------------------
// Todos
// ---------------------------------------------------------------------------

export interface AgentTodos {
  agentId: string;
  todos: Array<{
    id: string;
    content: string;
    status: "pending" | "in_progress" | "completed";
    createdAt: number;
    updatedAt: number;
  }>;
}

export async function getAgentTodos(agentId: string): Promise<AgentTodos> {
  return fetchJSON(`${BASE}/chat/todos/${agentId}`);
}

export async function executeTodoWrite(agentId: string, todos: AgentTodos["todos"]) {
  return fetchJSON(`${BASE}/chat/todos/${agentId}`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ todos }),
  });
}

// ---------------------------------------------------------------------------
// Work Logs
// ---------------------------------------------------------------------------

export interface WorkLog {
  id: string;
  agentId?: string;
  type: string;
  summary: string;
  details?: string;
  metadata?: Record<string, any>;
  createdAt: number;
}

export async function getWorkLogs(agentId: string, limit: number = 50): Promise<WorkLog[]> {
  const data = await fetchJSON<{ logs: any[]; agentId?: string }>(`${BASE}/logs/${agentId}?limit=${limit}`);
  const rows = data?.logs ?? (Array.isArray(data) ? data : []);
  return rows.map((r: any) => ({
    id: r.id,
    agentId: r.agentId ?? r.agent_id,
    type: r.type ?? r.action ?? "discussion",
    summary: r.summary ?? "",
    details: typeof r.details === "string" ? r.details : (r.details ? JSON.stringify(r.details) : undefined),
    metadata: r.metadata,
    createdAt: r.createdAt ?? r.created_at ?? 0,
  }));
}

// ---------------------------------------------------------------------------
// Questions (Q&A)
// ---------------------------------------------------------------------------

export interface PendingQuestion {
  id: string;
  agentId: string;
  agentName?: string;
  question: string;
  context?: string;
  options?: string[];
  status: "pending" | "answered" | "timeout" | "cancelled" | "expired";
  answer?: string;
  createdAt: number;
  answeredAt?: number;
}

export async function getQuestions(opts?: { agentId?: string; projectId?: string; status?: string }): Promise<PendingQuestion[]> {
  const params = new URLSearchParams();
  if (opts?.agentId) params.set("agentId", opts.agentId);
  if (opts?.projectId) params.set("projectId", opts.projectId);
  if (opts?.status) params.set("status", opts.status);
  const qs = params.toString();
  // 后端返回 { questions: PendingQuestion[] }，这里解包成数组
  const data = await fetchJSON<{ questions: PendingQuestion[] }>(`${BASE}/chat/questions${qs ? "?" + qs : ""}`);
  return data.questions ?? [];
}

export async function answerQuestion(id: string, answer: string, agentId: string) {
  return fetchJSON(`${BASE}/chat/questions/${id}/answer`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ answer, agentId }),
  });
}

// ---------------------------------------------------------------------------
// Filesystem browse
// ---------------------------------------------------------------------------

export interface BrowseResult {
  path: string;
  parent: string | null;
  currentPath?: string;
  parentPath?: string | null;
  entries: Array<{
    name: string;
    path: string;
    fullPath?: string;
    isDir: boolean;
    is_dir?: boolean;
    size?: number;
    modified?: number;
  }>;
  drives?: string[];
  isRoot?: boolean;
  /** 后端遍历时因 stat 失败被降级为 size=0 的条目数（前端会提示列表不完整） */
  skipped?: number;
  /** 后端遍历中途出错、返回的是**不完整**列表（entries 仍保留已读到的部分） */
  partial?: boolean;
  error?: string;
}

export async function browseDirectory(path?: string): Promise<BrowseResult> {
  const params = new URLSearchParams();
  if (path) params.set("path", path);
  const qs = params.toString();
  return fetchJSON(`${BASE}/fs/browse${qs ? "?" + qs : ""}`);
}

export interface PickFolderNativeResult {
  /** 后端**能否**弹系统原生选择器（false ⇒ 应回退网页版目录浏览器）。 */
  available: boolean;
  /** 已有一个系统选择窗口在等待 —— 调用方应提示用户，不要再叠网页版。 */
  busy?: boolean;
  /** 用户选中的**绝对路径**；null = 用户取消。 */
  path: string | null;
  reason?: string | null;
}

/**
 * 让**后端**弹系统原生文件夹选择器，返回绝对路径。
 *
 * 为什么走后端（2026-09-23）：浏览器沙箱下 Web 页面拿不到用户所选目录的绝对路径 ——
 * `<input webkitdirectory>` 不上报路径，File System Access API（`showDirectoryPicker`）
 * 只给 `FileSystemDirectoryHandle`（没有 `.path`）。而后端本机进程能直接调系统对话框，
 * 于是「网页端 + 系统原生外观 + 绝对路径」三者可以同时成立。
 *
 * 该请求会一直挂到用户选完/取消（后端线程阻塞），浏览器侧不需要设超时。
 */
export async function pickFolderNative(): Promise<PickFolderNativeResult> {
  return fetchJSON(`${BASE}/fs/pick-folder`, { method: "POST" });
}

// ---------------------------------------------------------------------------
// Debug / Monitoring — Agent LLM Traces
// ---------------------------------------------------------------------------

export interface TraceTurn {
  id: string;
  turn_index: number;
  raw_messages: RawTraceMessage[];
  approx_tokens: number;
  tool_call_count: number;
  summary: string;
  message_count: number;
  created_at: number;
}

export interface RawTraceMessage {
  role: string;
  content?: string | null;
  tool_calls?: any[];
  tool_call_id?: string;
  reasoning_content?: string;
  thinking?: string;
  created_at?: number;
}

export interface TraceEvent {
  id: string;
  agent_id: string;
  event_type: string;
  payload: Record<string, any>;
  created_at: number;
}

export interface AgentTraces {
  turns: TraceTurn[];
  events: TraceEvent[];
}

export async function getAgentTraces(agentId: string): Promise<AgentTraces> {
  return fetchJSON(`${BASE}/debug/agents/${agentId}/traces`);
}

// ---------------------------------------------------------------------------
// Timeline — 团队活动可视化（v4 §4 两个聚合端点 + 任务列表）
// ---------------------------------------------------------------------------

/** 端点 1：单任务全链路事件流（含归档任务）。 */
export async function getTaskTimeline(
  projectId: string,
  taskId: string,
  limit: number = 500,
): Promise<TaskTimelineResponse> {
  return fetchJSON(
    `${BASE}/projects/${projectId}/timeline/tasks/${encodeURIComponent(taskId)}?limit=${limit}`,
  );
}

export interface TeamActivityQuery {
  /** 窗口起点（现实毫秒，必填） */
  since_ms: number;
  /** 窗口终点（现实毫秒，必填） */
  until_ms: number;
  /** 全局事件预算，默认 2000（上限 5000） */
  limit?: number;
  /** 向前翻页游标：只取 created_at < cursor_ts 的事件 */
  cursor_ts?: number;
  /** 上次响应里的 max_event_ts；无变化时后端短路返回 changed:false */
  if_changed_since?: number;
}

/**
 * 端点 2：团队活动聚合（泳道数据源）。
 * if_changed_since 短路时返回最小响应（无 agents/task_segments）。
 */
export async function getTeamActivity(
  projectId: string,
  query: TeamActivityQuery,
): Promise<TeamActivityResponse | TeamActivityUnchanged> {
  const params = new URLSearchParams();
  params.set("since_ms", String(query.since_ms));
  params.set("until_ms", String(query.until_ms));
  if (query.limit != null) params.set("limit", String(query.limit));
  if (query.cursor_ts != null) params.set("cursor_ts", String(query.cursor_ts));
  if (query.if_changed_since != null) {
    params.set("if_changed_since", String(query.if_changed_since));
  }
  return fetchJSON(
    `${BASE}/projects/${projectId}/timeline/activity?${params.toString()}`,
  );
}

/** 任务列表（TaskPicker 用；后端排除已归档，归档任务走 task_id 直达）。 */
export async function listTasks(
  projectId: string,
  opts?: { status?: string; assignee?: string },
): Promise<TaskSummary[]> {
  const params = new URLSearchParams();
  if (opts?.status) params.set("status", opts.status);
  if (opts?.assignee) params.set("assignee", opts.assignee);
  const qs = params.toString();
  const data = await fetchJSON<{ tasks: TaskSummary[] }>(
    `${BASE}/projects/${projectId}/tasks${qs ? "?" + qs : ""}`,
  );
  return data?.tasks ?? [];
}

// ---------------------------------------------------------------------------
// Token usage — LLM token 计量（F5）
// ---------------------------------------------------------------------------

/** 单条 token 用量（按 agent × request_type 拆分）。 */
export interface TokenUsageEntry {
  agent_id: string;
  request_type: string;
  llm_calls: number;
  input_tokens: number;
  output_tokens: number;
  cache_read_tokens: number;
  cache_creation_tokens: number;
  total_tokens: number;
  duration_ms: number;
}

/** 单 agent 汇总口径。 */
export interface TokenUsageSummary {
  llm_calls: number;
  input_tokens: number;
  output_tokens: number;
  cache_read_tokens: number;
  cache_creation_tokens: number;
  total_tokens: number;
  duration_ms: number;
}

/** 按天然日分组的汇总行。 */
export interface TokenDailyEntry {
  day: string;
  llm_calls: number;
  input_tokens: number;
  output_tokens: number;
  cache_read_tokens: number;
  cache_creation_tokens: number;
  total_tokens: number;
}

const REQUEST_TYPE_LABEL: Record<string, string> = {
  main: "主对话",
  subagent: "子代理",
  compaction_conversation: "对话压缩",
  compaction_memory: "记忆压缩",
};

/** 展示用标签；未知类型原样返回。 */
export function tokenRequestTypeLabel(t: string): string {
  return REQUEST_TYPE_LABEL[t] ?? t;
}

/** 项目内按 agent × request_type 的 token 汇总。 */
export async function getProjectTokenUsage(
  projectId: string,
): Promise<{ entries: TokenUsageEntry[] }> {
  return fetchJSON(
    `${BASE}/projects/${projectId}/token-usage`,
  );
}

/** 项目内按天然日的 token 汇总（近 N 天）。 */
export async function getProjectTokenDaily(
  projectId: string,
  days: number = 30,
): Promise<{ entries: TokenDailyEntry[] }> {
  return fetchJSON(
    `${BASE}/projects/${projectId}/token-usage/daily?days=${days}`,
  );
}

/** 平台级跨项目聚合（按 agent）。 */
export async function getPlatformTokenUsage(): Promise<{
  entries: Array<TokenUsageEntry & { project_id: string; project_name?: string }>;
}> {
  return fetchJSON(`${BASE}/token-usage/platform`);
}
