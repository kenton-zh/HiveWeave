import { useEffect, useMemo, useState } from "react";
import { AlertTriangle, PanelLeftOpen, Users } from "lucide-react";
import { getOrgTree } from "../api";
import { useAppStore } from "../store";
import { openAgentChat } from "../navigation/commands";
import { deriveAgentDot, deriveHealthError } from "../utils/agentStatus";
import { sanitizeTree, type OrgNodeData } from "./OrgTree";
import {
  buildNodeAccessibleMeta,
  resolveRoleColor,
  type AgentRuntimeSignals,
} from "./org/layout";

/**
 * 组织图折叠后的窄条（2026-10-01「左栏太占地方」修复）。
 *
 * 左 Panel 收起（collapsedSize≈3.5% ≈ 40–56px）时替代页头+画布渲染：
 * 竖排头像 + 合成状态圆点（与组织图节点同一 deriveAgentDot 口径），
 * 点击或键盘激活选中成员并打开对话，顶部按钮展开恢复完整面板。
 *
 * ⚠ 数据：自己拉一份 org tree（orgTreeVersion / 项目切换时刷新）。
 * 组织图本体在此期间保持挂载但 display:none（App.tsx 折叠实现约定），
 * 其 approvals/闹钟轮询不中断；本窄条只读 store 的实时状态
 * （processing / disposition / health / live / approvals / pings），不新增轮询。
 */

type FlatRow = OrgNodeData & { depth: number };

function flatten(nodes: OrgNodeData[], depth = 0, out: FlatRow[] = []): FlatRow[] {
  for (const n of nodes) {
    out.push({ ...n, depth });
    if (n.children?.length) flatten(n.children, depth + 1, out);
  }
  return out;
}

export default function OrgRail({ onExpand }: { onExpand: () => void }) {
  const selectedProjectId = useAppStore((s) => s.selectedProjectId);
  const orgTreeVersion = useAppStore((s) => s.orgTreeVersion);
  const selectedAgentId = useAppStore((s) => s.selectedAgentId);
  const setSelectedAgent = useAppStore((s) => s.setSelectedAgent);
  const processingAgents = useAppStore((s) => s.processingAgents);
  const agentDispositions = useAppStore((s) => s.agentDispositions);
  const agentHealth = useAppStore((s) => s.agentHealth);
  const pendingApprovals = useAppStore((s) => s.pendingApprovals);
  const userPingAgentIds = useAppStore((s) => s.userPingAgentIds);
  const liveMap = useAppStore((s) => s.liveMap);
  const [rows, setRows] = useState<FlatRow[]>([]);

  useEffect(() => {
    let mounted = true;
    if (!selectedProjectId) {
      setRows([]);
      return;
    }
    void (async () => {
      try {
        const data = await getOrgTree(selectedProjectId);
        if (!mounted) return;
        let parsed: OrgNodeData[];
        if (Array.isArray(data)) {
          parsed = data;
        } else if (data && typeof data === "object" && "tree" in data) {
          parsed = (data as { tree: OrgNodeData[] }).tree ?? [];
        } else if (data && typeof data === "object" && "id" in data) {
          parsed = [data as OrgNodeData];
        } else {
          parsed = [];
        }
        setRows(flatten(sanitizeTree(parsed)));
      } catch (err) {
        // 与 OrgTree 同口径 fail-visible：窄条空白时至少留痕可排查（审计 L1）
        console.error("Failed to fetch org tree (rail):", err);
        if (mounted) setRows([]);
      }
    })();
    return () => {
      mounted = false;
    };
  }, [selectedProjectId, orgTreeVersion]);

  const processingSet = useMemo(() => new Set(processingAgents), [processingAgents]);
  const pingSet = useMemo(
    () => new Set(Array.isArray(userPingAgentIds) ? userPingAgentIds : []),
    [userPingAgentIds],
  );

  return (
    <div
      className="h-full flex flex-col items-center py-2 gap-1.5 min-w-0 bg-g-bg"
      data-testid="org-rail"
    >
      <button
        type="button"
        onClick={onExpand}
        title="展开组织图"
        aria-label="展开组织图"
        className="shrink-0 p-1.5 rounded-gm text-g-fg-3 hover:text-g-fg hover:bg-g-bg-muted active:scale-95 transition-transform duration-gm-btn"
      >
        <PanelLeftOpen className="w-4 h-4" aria-hidden="true" />
      </button>

      {rows.length > 0 && (
        <div
          className="shrink-0 w-6 flex flex-col items-center gap-1 pb-1 border-b border-g-border"
          title={`共 ${rows.length} 名成员`}
        >
          <span className="text-[10px] font-medium text-g-fg-3 tabular-nums leading-none">
            {rows.length}
          </span>
        </div>
      )}

      <nav
        aria-label="组织成员快速导航"
        className="flex-1 w-full overflow-y-auto flex flex-col items-center gap-1.5 py-1 pb-2"
      >
        {rows.length === 0 ? (
          <div
            className="mt-2 text-g-fg-4 flex flex-col items-center"
            title="暂无组织成员"
          >
            <Users className="w-3.5 h-3.5" aria-hidden="true" />
          </div>
        ) : (
          rows.map((r) => {
            const healthError = deriveHealthError(agentHealth[r.id], selectedProjectId);
            const liveEntry = liveMap[r.id];
            const signals: AgentRuntimeSignals = {
              healthError,
              isProcessing: processingSet.has(r.id),
              disposition: agentDispositions[r.id],
              live: liveEntry?.phase && liveEntry.phase !== "idle" ? liveEntry : undefined,
              pendingCount: (pendingApprovals[r.id] || []).length,
              hasUserPing: pingSet.has(r.id),
            };
            const dot = deriveAgentDot({
              healthError: signals.healthError,
              isProcessing: signals.isProcessing,
              disposition: signals.disposition,
              lifecycle: r.status,
            });
            const accessible = buildNodeAccessibleMeta(r, signals);
            const color = resolveRoleColor(r.role, r.position);
            const selected = selectedAgentId === r.id;
            const hasAttention = signals.pendingCount > 0 || signals.hasUserPing;

            return (
              <button
                key={r.id}
                type="button"
                onClick={() => {
                  setSelectedAgent(r.id);
                  openAgentChat(r.id);
                }}
                aria-pressed={selected}
                aria-current={selected ? "true" : undefined}
                aria-label={accessible.ariaLabel}
                title={accessible.tooltip}
                // 缩进封顶 2 层：窄条只有 ~40–56px，确保 28px 头像与焦点环永不裁剪
                style={{ marginLeft: Math.min(r.depth, 2) * 3 }}
                className={`relative shrink-0 rounded-full transition-transform duration-gm-btn active:scale-95 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-g-blue focus-visible:ring-offset-1 ${
                  selected
                    ? "ring-2 ring-g-blue ring-offset-1 ring-offset-g-bg shadow-gm-sm"
                    : "hover:ring-2 hover:ring-g-border-strong"
                }`}
              >
                <span
                  aria-hidden="true"
                  className="w-7 h-7 rounded-full flex items-center justify-center text-[11px] font-semibold"
                  style={{
                    background: `${color}16`,
                    color,
                    boxShadow: `inset 0 0 0 1px ${color}28`,
                  }}
                >
                  {r.name.charAt(0)}
                </span>

                {/* Top-right attention / health cue */}
                {healthError ? (
                  <span
                    aria-hidden="true"
                    className="absolute -top-0.5 -right-0.5 w-3.5 h-3.5 rounded-full bg-g-red text-white ring-[1.5px] ring-white flex items-center justify-center"
                  >
                    <AlertTriangle className="w-2 h-2" />
                  </span>
                ) : hasAttention ? (
                  <span
                    aria-hidden="true"
                    className={`absolute -top-0.5 -right-0.5 w-2 h-2 rounded-full ring-[1.5px] ring-white ${
                      signals.hasUserPing ? "bg-g-red animate-pulse" : "bg-g-yellow-vivid"
                    }`}
                  />
                ) : null}

                {/* Bottom-right live status dot (single source of truth) */}
                <span
                  aria-hidden="true"
                  className={`absolute -bottom-0.5 -right-0.5 w-2 h-2 rounded-full ring-[1.5px] ring-white ${dot.dotClass}`}
                />
              </button>
            );
          })
        )}
      </nav>
    </div>
  );
}
