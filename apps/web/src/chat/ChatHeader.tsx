import { Users } from "lucide-react";
import type { AgentInfo } from "./types";
import type { AgentLivePhase } from "../api";
import { getPositionLabel, getRoleStyle } from "../utils/role-styles";
import { resolveAgentStatus } from "../utils/agentStatus";
import { livePhaseLabel } from "../utils/livePhase";
import { roleLabels, statusLabels } from "./constants";

export interface ActiveMeetingBanner {
  meetingId: string;
  status: string;
  title?: string;
  topicIndex?: number;
  roundIndex?: number;
}

const AVATAR_BG: Record<string, string> = {
  ceo: "bg-g-yellow",
  hr: "bg-g-red",
  architect: "bg-g-purple",
  manager: "bg-g-blue",
  pm: "bg-g-blue",
  developer: "bg-g-green",
  module_dev: "bg-g-green",
  test_engineer: "bg-g-yellow",
  code_reviewer: "bg-g-purple",
  security_auditor: "bg-g-red",
  web_perf_auditor: "bg-g-blue",
  qa: "bg-g-yellow",
  devops: "bg-g-green",
};

function statusPillClasses(colorClass: string): string {
  if (colorClass === "text-g-green") {
    return "bg-g-green-bg text-g-green border-g-green/25";
  }
  if (colorClass === "text-g-yellow") {
    return "bg-g-yellow-bg text-g-yellow border-g-yellow/35";
  }
  if (colorClass === "text-g-red") {
    return "bg-g-red-bg text-g-red border-g-red/30";
  }
  if (colorClass === "text-g-blue") {
    return "bg-g-blue-bg text-g-blue border-g-blue/25";
  }
  if (colorClass === "text-g-purple") {
    return "bg-g-purple-bg text-g-purple border-g-purple/25";
  }
  return "bg-g-bg-soft text-g-fg-3 border-g-border";
}

export function ChatHeader({
  agentInfo,
  isAgentProcessing,
  disposition,
  livePhase,
  activeMeeting,
  showMeetingBar,
  barTopicCount,
}: {
  agentInfo: AgentInfo | null;
  isAgentProcessing: boolean;
  disposition?: string;
  livePhase?: AgentLivePhase;
  activeMeeting: ActiveMeetingBanner | null;
  showMeetingBar: boolean;
  barTopicCount: number | null;
}) {
  const statusInfo = statusLabels[agentInfo?.status || "idle"] || {
    text: agentInfo?.status || "未知",
    color: "text-g-fg-3",
  };
  const liveLabelText = livePhaseLabel(livePhase);
  // 与 OrgTree 圆点共用 resolveAgentStatus 单一真源（processing 先于 disposition）。
  const resolved = resolveAgentStatus({
    isProcessing: isAgentProcessing && agentInfo?.status === "active",
    disposition,
    lifecycle: agentInfo?.status || "idle",
  });
  let runtimeStatusInfo: { text: string; color: string };
  if (resolved.layer === "processing") {
    runtimeStatusInfo = { text: "实现中", color: "text-g-green" };
  } else if (resolved.layer === "lifecycle" && resolved.key === "active") {
    runtimeStatusInfo = liveLabelText
      ? { text: liveLabelText, color: "text-g-green" }
      : { text: "空闲", color: "text-g-fg-3" };
  } else if (resolved.layer === "disposition" || resolved.layer === "lifecycle") {
    runtimeStatusInfo = statusLabels[resolved.key] ?? statusInfo;
  } else {
    runtimeStatusInfo = statusInfo;
  }

  const dotClass = isAgentProcessing
    ? "bg-g-green-vivid hw-status-live"
    : agentInfo?.status === "idle" || agentInfo?.status === "inactive"
      ? "bg-g-fg-4"
      : agentInfo?.status === "promoted"
        ? "bg-g-blue-vivid"
        : agentInfo?.status === "receiving"
          ? "bg-g-yellow-vivid animate-pulse"
          : agentInfo?.status === "merging"
            ? "bg-g-purple-vivid animate-pulse"
            : agentInfo?.status === "dissolving" || agentInfo?.status === "archived"
              ? "bg-g-red-vivid"
              : runtimeStatusInfo.color === "text-g-yellow"
                ? "bg-g-yellow-vivid"
                : runtimeStatusInfo.color === "text-g-red"
                  ? "bg-g-red-vivid"
                  : runtimeStatusInfo.color === "text-g-blue"
                    ? "bg-g-blue-vivid"
                    : runtimeStatusInfo.color === "text-g-green"
                      ? "bg-g-green-vivid"
                      : "bg-g-fg-4";

  const roleStyle = getRoleStyle(agentInfo?.role || "");
  const positionText = agentInfo
    ? getPositionLabel(agentInfo.position, agentInfo.role) ||
      roleLabels[agentInfo.role] ||
      agentInfo.role
    : "";

  return (
    <>
      {showMeetingBar && activeMeeting && (
        <div
          data-testid="meeting-status-bar"
          role="status"
          aria-atomic="true"
          className="px-4 py-2 border-b border-g-yellow/25 bg-g-yellow-bg text-xs text-g-yellow flex items-center gap-2 shrink-0"
        >
          <span className="inline-flex items-center gap-1 font-semibold shrink-0 whitespace-nowrap">
            <Users className="w-3.5 h-3.5 shrink-0" strokeWidth={2} aria-hidden="true" />
            开会中
          </span>
          {activeMeeting.title ? (
            <span className="truncate min-w-0 text-g-fg-2">{activeMeeting.title}</span>
          ) : null}
          <span className="ml-auto shrink-0 whitespace-nowrap rounded-full bg-white/75 border border-g-yellow/30 px-2 py-0.5 text-[11px] font-medium text-g-yellow num leading-none">
            {activeMeeting.status === "assembling"
              ? "集合中…"
              : `议题 ${(activeMeeting.topicIndex || 0) + 1}${barTopicCount ? `/${barTopicCount}` : ""} · 第 ${activeMeeting.roundIndex || 1}/3 轮`}
          </span>
        </div>
      )}
      {agentInfo && (
        <header className="px-4 py-3 border-b border-g-border shrink-0 bg-white">
          <div className="flex items-center gap-3 min-w-0">
            <div
              className={`w-9 h-9 rounded-gm flex items-center justify-center shrink-0 text-sm font-semibold text-white shadow-gm-sm ${
                AVATAR_BG[agentInfo.role] || "bg-g-fg-3"
              }`}
              aria-hidden="true"
            >
              {agentInfo.name.charAt(0)}
            </div>
            <div className="min-w-0 flex-1">
              <div className="flex items-center gap-2 min-w-0">
                <h2 className="text-sm font-semibold text-g-fg truncate min-w-0">
                  {agentInfo.name}
                </h2>
                {positionText && (
                  <span
                    className={`inline-flex items-center whitespace-nowrap shrink-0 rounded-full px-2 py-0.5 text-[10px] font-medium leading-none ${roleStyle.bg} ${roleStyle.text}`}
                  >
                    {positionText}
                  </span>
                )}
              </div>
              <div className="mt-1 flex items-center gap-2 min-w-0">
                <span
                  className={`inline-flex items-center gap-1.5 whitespace-nowrap shrink-0 rounded-full border px-2 py-0.5 text-[11px] font-medium leading-none ${statusPillClasses(runtimeStatusInfo.color)}`}
                >
                  <span
                    className={`w-1.5 h-1.5 rounded-full shrink-0 ${dotClass}`}
                    aria-hidden="true"
                  />
                  <span>{runtimeStatusInfo.text}</span>
                </span>
                {agentInfo.position && roleLabels[agentInfo.role] && (
                  <span className="text-[11px] text-g-fg-4 truncate min-w-0">
                    {roleLabels[agentInfo.role]}
                  </span>
                )}
              </div>
            </div>
          </div>
        </header>
      )}
    </>
  );
}
