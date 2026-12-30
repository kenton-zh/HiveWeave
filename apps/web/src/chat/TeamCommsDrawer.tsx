import { ArrowDownLeft, ArrowUpRight, ChevronDown, MessagesSquare } from "lucide-react";
import type { AgentInfo, ChatMessage } from "./types";
import { getPositionLabel, getRoleStyle } from "../utils/role-styles";

const ROLE_DOTS: Record<string, string> = {
  ceo: "bg-g-yellow-vivid",
  hr: "bg-g-red-vivid",
  architect: "bg-g-purple-vivid",
  manager: "bg-g-blue-vivid",
  pm: "bg-g-blue-vivid",
  developer: "bg-g-green-vivid",
  module_dev: "bg-g-green-vivid",
  test_engineer: "bg-g-yellow-vivid",
  code_reviewer: "bg-g-blue-vivid",
  security_auditor: "bg-g-red-vivid",
  web_perf_auditor: "bg-g-blue-vivid",
  qa: "bg-g-yellow-vivid",
  devops: "bg-g-blue-vivid",
};

export function TeamCommsDrawer({
  agentId,
  agentInfo,
  userName,
  teamMessages,
  expanded,
  onToggleExpanded,
  expandedMessageId,
  onToggleMessage,
  badgePopToken,
  resolveAgentInfo,
}: {
  agentId: string;
  agentInfo: AgentInfo | null;
  userName?: string | null;
  teamMessages: ChatMessage[];
  expanded: boolean;
  onToggleExpanded: () => void;
  expandedMessageId: string | null;
  onToggleMessage: (id: string | null) => void;
  badgePopToken: number;
  resolveAgentInfo: (id: string) => { name: string; position?: string; role?: string };
}) {
  if (teamMessages.length === 0) return null;

  return (
    <section
      aria-label="团队沟通记录"
      className="shrink-0 border-t border-g-border bg-g-bg-soft overflow-hidden"
    >
      <button
        type="button"
        aria-expanded={expanded}
        aria-controls="hw-team-comms-list"
        aria-label={`团队沟通，共 ${teamMessages.length} 条消息`}
        onClick={onToggleExpanded}
        className="w-full px-4 py-2.5 flex items-center justify-between hover:bg-g-bg-muted/80 transition-colors duration-gm-btn"
      >
        <div className="flex items-center gap-2 min-w-0">
          <MessagesSquare
            className="w-3.5 h-3.5 text-g-fg-3 shrink-0"
            strokeWidth={2}
            aria-hidden="true"
          />
          <span className="text-xs font-semibold text-g-fg-2 whitespace-nowrap">团队沟通</span>
          <span
            className={`inline-flex items-center justify-center bg-g-blue text-white text-[10px] font-semibold px-1.5 py-0.5 rounded-full leading-none shadow-gm-sm num whitespace-nowrap${
              badgePopToken > 0 ? " hw-badge-pop" : ""
            }`}
            key={badgePopToken}
          >
            {teamMessages.length}
          </span>
        </div>
        <ChevronDown
          className={`w-3.5 h-3.5 text-g-fg-3 transition-transform duration-gm-btn shrink-0 ${
            expanded ? "rotate-180" : ""
          }`}
          strokeWidth={2.25}
          aria-hidden="true"
        />
      </button>
      {expanded && (
        <div
          id="hw-team-comms-list"
          className="hw-sec-in max-h-[35vh] overflow-y-auto overflow-x-hidden border-t border-g-border/70 py-1 divide-y divide-g-border/50"
        >
          {[...teamMessages]
            .sort((a, b) => b.timestamp - a.timestamp)
            .map((msg) => {
              const isTeamMsg = msg.role === "team";
              const isUserMsg = msg.role === "user" && !msg.isBackground;
              const isBgIncoming = msg.isBackground && msg.role === "user";

              let isIncoming: boolean;
              let counterpartId: string | null;

              if (isTeamMsg) {
                if (msg.teamToAgentId === agentId && msg.teamFromAgentId !== agentId) {
                  isIncoming = true;
                  counterpartId = msg.teamFromAgentId ?? null;
                } else if (msg.teamFromAgentId === agentId && msg.teamToAgentId !== agentId) {
                  isIncoming = false;
                  counterpartId = msg.teamToAgentId ?? null;
                } else {
                  isIncoming = msg.teamToAgentId === agentId;
                  counterpartId = isIncoming
                    ? (msg.teamFromAgentId ?? null)
                    : (msg.teamToAgentId ?? null);
                }
              } else if (isBgIncoming) {
                isIncoming = true;
                counterpartId = msg.teamFromAgentId ?? null;
              } else {
                isIncoming = true;
                counterpartId = null;
              }

              const info = isIncoming
                ? isUserMsg
                  ? { name: userName || "操作员", position: "操作员", role: "" }
                  : counterpartId
                    ? resolveAgentInfo(counterpartId)
                    : { name: "系统", role: "" }
                : counterpartId
                  ? resolveAgentInfo(counterpartId)
                  : agentInfo
                    ? {
                        name: agentInfo.name,
                        role: agentInfo.role,
                        position: agentInfo.position,
                      }
                    : { name: "未知", role: "" };

              const roleStyle = getRoleStyle(info.role || "");
              const positionLabel = getPositionLabel(info.position, info.role);
              const dotColor = ROLE_DOTS[info.role || ""] || "bg-g-fg-4";
              const directionTag = isIncoming ? "收到" : "发送";
              const preview = (msg.content || "").trim() || "（无正文）";
              const isExpanded = expandedMessageId === msg.id;
              const msgTime =
                Number.isFinite(msg.timestamp) && msg.timestamp >= 86_400_000
                  ? new Date(msg.timestamp).toLocaleTimeString("zh-CN", {
                      hour: "2-digit",
                      minute: "2-digit",
                    })
                  : null;

              return (
                <button
                  key={msg.id}
                  type="button"
                  aria-expanded={isExpanded}
                  onClick={() => onToggleMessage(isExpanded ? null : msg.id)}
                  className={
                    "w-full px-4 py-2 text-left hover:bg-g-bg-muted/70 transition-colors duration-gm-btn " +
                    (!msg.isRead ? "bg-g-blue-bg/40 " : "")
                  }
                >
                  <div className="flex items-center gap-1.5 mb-1 min-w-0">
                    <span
                      className={
                        "inline-flex items-center gap-0.5 text-[10px] font-semibold px-1.5 py-0.5 rounded-gmSm shrink-0 whitespace-nowrap leading-none " +
                        (isIncoming
                          ? "bg-g-green-bg text-g-green"
                          : "bg-g-blue-bg text-g-blue")
                      }
                    >
                      {isIncoming ? (
                        <ArrowDownLeft className="w-2.5 h-2.5 shrink-0" strokeWidth={2.5} aria-hidden="true" />
                      ) : (
                        <ArrowUpRight className="w-2.5 h-2.5 shrink-0" strokeWidth={2.5} aria-hidden="true" />
                      )}
                      {directionTag}
                    </span>
                    <span className={`w-1.5 h-1.5 rounded-full shrink-0 ${dotColor}`} aria-hidden="true" />
                    <span className="text-xs font-semibold text-g-fg truncate min-w-0">
                      {info.name}
                    </span>
                    {positionLabel && (
                      <span
                        className={`text-[10px] font-medium px-1.5 py-0.5 rounded-full shrink-0 whitespace-nowrap leading-none ${roleStyle.bg} ${roleStyle.text}`}
                      >
                        {positionLabel}
                      </span>
                    )}
                    {!msg.isRead && (
                      <span className="inline-flex items-center gap-1 text-[10px] text-g-blue font-semibold shrink-0 whitespace-nowrap">
                        <span className="w-1.5 h-1.5 rounded-full bg-g-blue" aria-hidden="true" />
                        未读
                      </span>
                    )}
                    {msgTime && (
                      <span className="ml-auto text-[10px] text-g-fg-4 shrink-0 whitespace-nowrap num">
                        {msgTime}
                      </span>
                    )}
                  </div>
                  <p
                    className={
                      "text-xs text-g-fg-3 leading-relaxed " +
                      (isExpanded ? "whitespace-pre-wrap break-words" : "truncate")
                    }
                  >
                    {preview}
                  </p>
                </button>
              );
            })}
        </div>
      )}
    </section>
  );
}
