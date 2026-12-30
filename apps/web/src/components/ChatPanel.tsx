import { useState, useRef, useEffect, useMemo, useCallback } from "react";
import {
  ArrowDown,
  Loader2,
  MessageSquare,
  MessagesSquare,
  RefreshCw,
  ShieldAlert,
} from "lucide-react";
import { getAgent, getActiveMeeting } from "../api";
import { useAppStore, MEETING_ACTIVE_STATUSES } from "../store";
import ApprovalDialog from "./ApprovalDialog";
import TodoBar from "./TodoBar";
import { getDirectedAgentId, nextBadgePopToken } from "../chat/messageUtils";
import {
  MessageBubble,
  ChatMotionStyles,
  getMessageSpeakerGroup,
} from "../chat/MessageBubble";
import { ChatHeader } from "../chat/ChatHeader";
import { TeamCommsDrawer } from "../chat/TeamCommsDrawer";
import { ChatComposer } from "../chat/ChatComposer";
import { useStreamDraft } from "../chat/useStreamDraft";
import { useChatMessages } from "../chat/useChatMessages";
import { useChatSend } from "../chat/useChatSend";
import { useAgentChannelLifecycle } from "../chat/useAgentChannelLifecycle";
import { consumeReloadLossNotice } from "../chat/queueStore";
import { confirmStopped, useStopPhase } from "../chat/stopRegistry";

function ChatPanel({ agentId, hidden }: { agentId: string | null; hidden?: boolean }) {
  const [isStreaming, setIsStreaming] = useState(false);
  const [thinkingElapsed, setThinkingElapsed] = useState<number | null>(null);
  const [showScrollToBottom, setShowScrollToBottom] = useState(false);
  // 刷新丢失一次性提示（§8.5 第 7 条）：上一页面会话有未发完的排队消息时，
  // 模块级 queueStore 的 sessionStorage 标记会告知 —— 不做静默丢失。
  const [reloadLostNotice] = useState(() => consumeReloadLossNotice());
  const activeAgentIdRef = useRef<string | null>(agentId);
  activeAgentIdRef.current = agentId;

  const userName = useAppStore((s) => s.userName);
  const agentDispositions = useAppStore((s) => s.agentDispositions);
  const disposition = agentId ? agentDispositions[agentId] : undefined;

  const { streamDraft, streamDraftRef, updateStreamDraft } = useStreamDraft();

  const {
    agentInfo,
    teamCommsExpanded,
    setTeamCommsExpanded,
    expandedMessageId,
    setExpandedMessageId,
    loadMessagesFromDb,
    messagesEndRef,
    scrollContainerRef,
    stickToBottomRef,
    handleMessagesScroll,
    loadingOlder,
    isAgentProcessing,
    directMessages,
    teamMessages,
    hasTeamComms,
    setMessages,
    refreshOrgTree,
  } = useChatMessages({
    agentId,
    streamDraft,
    streamDraftRef,
    updateStreamDraft,
    isStreaming,
    setIsStreaming,
    setThinkingElapsed,
    activeAgentIdRef,
  });

  useEffect(() => {
    setShowScrollToBottom(false);
  }, [agentId]);

  const onStreamScroll = useCallback(() => {
    handleMessagesScroll();
    const el = scrollContainerRef.current;
    if (!el) return;
    const distFromBottom = el.scrollHeight - el.scrollTop - el.clientHeight;
    setShowScrollToBottom(distFromBottom > 120);
  }, [handleMessagesScroll, scrollContainerRef]);

  const scrollToBottom = useCallback(() => {
    stickToBottomRef.current = true;
    setShowScrollToBottom(false);
    const reduced =
      typeof window !== "undefined" &&
      window.matchMedia?.("(prefers-reduced-motion: reduce)").matches;
    messagesEndRef.current?.scrollIntoView({ behavior: reduced ? "auto" : "smooth" });
  }, [messagesEndRef, stickToBottomRef]);

  const lastTeamCountRef = useRef<number | null>(null);
  const lastBadgeAgentRef = useRef<string | null>(null);
  const [badgePopToken, setBadgePopToken] = useState(0);
  useEffect(() => {
    let token = badgePopToken;
    if (lastBadgeAgentRef.current !== agentId) {
      lastBadgeAgentRef.current = agentId;
      lastTeamCountRef.current = null;
      token = 0;
    }
    const next = nextBadgePopToken(lastTeamCountRef.current, teamMessages.length, token);
    lastTeamCountRef.current = next.lastSeen;
    if (next.token !== badgePopToken) setBadgePopToken(next.token);
  }, [agentId, teamMessages.length, badgePopToken]);

  const sendApi = useChatSend({
    agentId,
    activeAgentIdRef,
    streamDraftRef,
    updateStreamDraft,
    isStreaming,
    setIsStreaming,
    isAgentProcessing,
    loadMessagesFromDb,
    setMessages,
    refreshOrgTree,
    thinkingElapsed,
    setThinkingElapsed,
    stickToBottomRef,
  });

  useAgentChannelLifecycle({
    agentId,
    streamAbortRef: sendApi.streamAbortRef,
    abortControllerRef: sendApi.abortControllerRef,
    responseTimeoutRef: sendApi.responseTimeoutRef,
    isStreaming,
    updateStreamDraft,
    setIsStreaming,
    setRetryInfo: sendApi.setRetryInfo,
  });

  // 停止确认（§14.5）：「已停止」只来自后端侧信号。
  const stopPhase = useStopPhase(agentId);
  useEffect(() => {
    if (!agentId) return;
    if (stopPhase !== "stopping" && stopPhase !== "uncertain") return;
    if (isStreaming || isAgentProcessing) return;
    confirmStopped(agentId);
  }, [agentId, stopPhase, isStreaming, isAgentProcessing]);

  // #11 兜底对账：WS 重连及 10s 低频对账（保留原守卫）。
  useEffect(() => {
    if (!agentId || hidden) return;
    const reconcile = () => {
      if (hidden || document.hidden) return;
      if (isStreaming) return;
      if (useAppStore.getState().processingAgents.includes(agentId)) return;
      if (!stickToBottomRef.current) return;
      void loadMessagesFromDb(agentId);
    };
    const onWsReconnected = () => {
      if (agentId) reconcile();
    };
    window.addEventListener("hw-ws-reconnected", onWsReconnected);
    const i = setInterval(reconcile, 10_000);
    return () => {
      window.removeEventListener("hw-ws-reconnected", onWsReconnected);
      clearInterval(i);
    };
  }, [agentId, hidden, isStreaming, loadMessagesFromDb, stickToBottomRef]);

  const [agentInfoCache, setAgentInfoCache] = useState<
    Record<string, { name: string; position?: string; role?: string }>
  >({});

  const counterpartIds = useMemo(() => {
    const ids = new Set<string>();
    for (const msg of directMessages) {
      if (
        msg.fromAgentId &&
        msg.fromAgentId !== "system" &&
        msg.fromAgentId !== "用户"
      )
        ids.add(msg.fromAgentId);
    }
    for (const msg of teamMessages) {
      if (msg.teamFromAgentId && msg.teamFromAgentId !== "system" && msg.teamFromAgentId !== "用户")
        ids.add(msg.teamFromAgentId);
      if (msg.teamToAgentId && msg.teamToAgentId !== "system" && msg.teamToAgentId !== "用户")
        ids.add(msg.teamToAgentId);
      const targetId = getDirectedAgentId(msg, agentInfo?.parentId);
      if (targetId && targetId !== "system" && targetId !== "用户") ids.add(targetId);
    }
    return ids;
  }, [directMessages, teamMessages, agentInfo]);

  useEffect(() => {
    if (agentInfo && agentId && agentInfo.id === agentId) {
      const next = {
        name: agentInfo.name,
        position: agentInfo.position,
        role: agentInfo.role,
      };
      setAgentInfoCache((prev) => {
        const cur = prev[agentId];
        if (
          cur &&
          cur.name === next.name &&
          cur.role === next.role &&
          cur.position === next.position
        ) {
          return prev;
        }
        return { ...prev, [agentId]: next };
      });
    }
    setAgentInfoCache((currentCache) => {
      const idsToFetch: string[] = [];
      for (const id of counterpartIds) {
        if (!currentCache[id]) idsToFetch.push(id);
      }
      if (idsToFetch.length === 0) return currentCache;
      for (const id of idsToFetch) {
        getAgent(id)
          .then((raw) => {
            const data =
              raw && typeof raw === "object" && "agent" in raw && (raw as any).agent
                ? (raw as any).agent
                : raw;
            if (data?.name && (!data.id || data.id === id)) {
              setAgentInfoCache((prev) => ({
                ...prev,
                [id]: { name: data.name, position: data.position, role: data.role },
              }));
            }
          })
          .catch(() => {});
      }
      return currentCache;
    });
  }, [counterpartIds, agentInfo, agentId]);

  const livePhase = useAppStore(
    (s) => (agentId ? s.liveMap[agentId]?.phase : undefined),
  );

  // ── 团队开会状态条（docs/spec/team-meeting.md §前端）──────────
  const activeMeeting = useAppStore((s) => s.activeMeeting);
  const selectedProjectId = useAppStore((s) => s.selectedProjectId);
  const [meetingTopicCount, setMeetingTopicCount] = useState<{
    id: string;
    count: number;
  } | null>(null);
  useEffect(() => {
    if (!selectedProjectId) return;
    let cancelled = false;
    getActiveMeeting(selectedProjectId)
      .then((res) => {
        if (cancelled || !res.meeting) return;
        setMeetingTopicCount({
          id: res.meeting.id,
          count: (res.meeting.topics || []).length,
        });
        useAppStore.getState().setActiveMeeting({
          meetingId: res.meeting.id,
          projectId: selectedProjectId,
          status: res.meeting.status,
          topicIndex: res.meeting.topicIndex,
          roundIndex: res.meeting.roundIndex,
          title: res.meeting.title,
          seq: 0,
          updatedAt: Date.now(),
        });
      })
      .catch(() => {});
    return () => {
      cancelled = true;
    };
  }, [selectedProjectId]);

  if (!agentId) {
    return (
      <div className="h-full flex items-center justify-center bg-g-bg px-6">
        <ChatMotionStyles />
        <div className="text-center hw-msg-in max-w-xs">
          <div className="w-14 h-14 mx-auto mb-4 rounded-gmLg bg-g-blue-bg border border-g-blue/20 flex items-center justify-center shadow-gm-sm">
            <MessageSquare className="w-7 h-7 text-g-blue" strokeWidth={1.75} aria-hidden="true" />
          </div>
          <p className="text-g-fg text-sm font-semibold">选择一位成员开始对话</p>
          <p className="text-g-fg-3 text-xs mt-1.5 leading-relaxed">
            在左侧组织架构中点击成员节点，即可查看对话流并下达指令
          </p>
        </div>
      </div>
    );
  }

  const resolveAgentInfo = (id: string) => {
    if (!id) return { name: "系统", role: "" };
    if (agentInfoCache[id]) return agentInfoCache[id];
    if (agentInfo && id === agentId)
      return { name: agentInfo.name, position: agentInfo.position, role: agentInfo.role };
    if (id === "system") return { name: "系统通知" };
    return { name: id.slice(0, 8) + "…", role: "" };
  };

  const {
    input,
    setInput,
    images,
    retryInfo,
    showApprovalDialog,
    setShowApprovalDialog,
    pendingApprovalTool,
    setPendingApprovalTool,
    fileInputRef,
    textareaRef,
    onCompositionStart,
    onCompositionEnd,
    handlePaste,
    handleFileInput,
    removeImage,
    handleSend,
    handleInsert,
    handleStop,
    handleKeyDown,
    retryQueued,
    cancelQueued,
  } = sendApi;

  const showMeetingBar =
    activeMeeting !== null &&
    MEETING_ACTIVE_STATUSES.has(activeMeeting.status) &&
    (!activeMeeting.projectId || activeMeeting.projectId === selectedProjectId);
  const barTopicCount =
    meetingTopicCount && activeMeeting && meetingTopicCount.id === activeMeeting.meetingId
      ? meetingTopicCount.count
      : null;

  return (
    <div className="h-full flex flex-col bg-white" style={hidden ? { display: "none" } : undefined}>
      <ChatMotionStyles />
      <ChatHeader
        agentInfo={agentInfo}
        isAgentProcessing={isAgentProcessing}
        disposition={disposition}
        livePhase={livePhase}
        activeMeeting={activeMeeting}
        showMeetingBar={showMeetingBar}
        barTopicCount={barTopicCount}
      />

      <TodoBar agentId={agentId} />

      <div className="relative flex-1 min-h-0 flex flex-col bg-g-bg-soft/45">
        <div
          ref={scrollContainerRef}
          onScroll={onStreamScroll}
          className="flex-1 min-h-0 overflow-y-auto px-4 py-4"
        >
          {directMessages.length === 0 && !hasTeamComms && (
            <div className="flex flex-col items-center justify-center text-center mt-12 px-4">
              <div className="w-10 h-10 rounded-gmLg bg-white border border-g-border shadow-gm-sm flex items-center justify-center mb-3">
                <MessagesSquare className="w-5 h-5 text-g-fg-3" strokeWidth={1.75} aria-hidden="true" />
              </div>
              <p className="text-sm font-medium text-g-fg-2">
                {agentInfo ? `与 ${agentInfo.name} 开始对话` : "发送消息开始对话"}
              </p>
              <p className="text-xs text-g-fg-4 mt-1">
                在下方输入框输入任务或粘贴截图，按 Enter 立即发送
              </p>
            </div>
          )}
          {loadingOlder && (
            <div className="flex justify-center py-2" role="status">
              <span className="inline-flex items-center gap-1.5 rounded-full bg-white border border-g-border px-3 py-1 text-xs text-g-fg-3 shadow-gm-sm">
                <Loader2 className="w-3 h-3 animate-spin text-g-blue" strokeWidth={2.25} aria-hidden="true" />
                加载更早消息…
              </span>
            </div>
          )}
          {directMessages.map((msg, idx) => {
            const prev = idx > 0 ? directMessages[idx - 1] : null;
            const grouped =
              prev !== null &&
              getMessageSpeakerGroup(prev) === getMessageSpeakerGroup(msg);
            return (
              <MessageBubble
                key={msg.id}
                msg={msg}
                isFirst={idx === 0}
                grouped={grouped}
                isStreaming={
                  !!msg.isStreaming || (isStreaming && streamDraft?.assistantId === msg.id)
                }
                thinkingElapsed={
                  isStreaming && streamDraft?.assistantId === msg.id ? thinkingElapsed : null
                }
                streamStartedAt={
                  isStreaming && streamDraft?.assistantId === msg.id
                    ? streamDraft.startedAt
                    : undefined
                }
                sourceName={
                  msg.fromAgentId && msg.fromAgentId !== "system" && msg.fromAgentId !== "用户"
                    ? resolveAgentInfo(msg.fromAgentId).name
                    : undefined
                }
                agentName={agentInfo && agentInfo.id === agentId ? agentInfo.name : undefined}
              />
            );
          })}
          {pendingApprovalTool && isStreaming && (
            <div className="flex justify-start mt-3 hw-msg-in" role="status">
              <div className="max-w-[85%] rounded-gmLg px-3 py-2 bg-g-yellow-bg border border-g-yellow/40 shadow-gm-sm">
                <div className="flex items-center gap-2">
                  <ShieldAlert
                    className="w-4 h-4 text-g-yellow shrink-0"
                    strokeWidth={2}
                    aria-hidden="true"
                  />
                  <span className="text-xs font-medium text-g-yellow">
                    等待审批：{pendingApprovalTool.replace(/^hiveweave__/, "").replace(/_/g, " ")}
                  </span>
                </div>
              </div>
            </div>
          )}
          {retryInfo && isStreaming && (
            <div className="flex justify-start mt-3 hw-msg-in" role="status">
              <div className="max-w-[85%] rounded-gmLg px-3 py-2 bg-white border border-g-yellow/40 shadow-gm-sm">
                <div className="flex items-center gap-2 flex-wrap">
                  <RefreshCw
                    className="w-3.5 h-3.5 text-g-yellow animate-spin shrink-0"
                    strokeWidth={2}
                    aria-hidden="true"
                  />
                  <span className="text-xs font-medium text-g-yellow whitespace-nowrap num">
                    重试中 {retryInfo.attempt}/{retryInfo.maxRetries}
                  </span>
                  {retryInfo.reason && (
                    <span className="text-xs text-g-fg-3 truncate min-w-0">
                      {retryInfo.reason}
                    </span>
                  )}
                </div>
              </div>
            </div>
          )}
          <div ref={messagesEndRef} />
        </div>

        {showScrollToBottom && (
          <div className="pointer-events-none absolute inset-x-0 bottom-3 flex justify-center z-10">
            <button
              type="button"
              data-testid="scroll-to-bottom"
              aria-label="滚动到最新消息"
              onClick={scrollToBottom}
              className="pointer-events-auto hw-msg-in inline-flex items-center gap-1.5 rounded-full bg-white border border-g-border-strong px-3 py-1.5 text-xs font-medium text-g-fg-2 shadow-gm-md hover:text-g-blue hover:border-g-blue/40 transition-colors duration-gm-btn"
            >
              <ArrowDown className="w-3.5 h-3.5 shrink-0" strokeWidth={2.25} aria-hidden="true" />
              <span className="whitespace-nowrap">
                {isStreaming ? "查看最新输出" : "回到底部"}
              </span>
            </button>
          </div>
        )}
      </div>

      {hasTeamComms && (
        <TeamCommsDrawer
          agentId={agentId}
          agentInfo={agentInfo}
          userName={userName}
          teamMessages={teamMessages}
          expanded={teamCommsExpanded}
          onToggleExpanded={() => {
            setTeamCommsExpanded(!teamCommsExpanded);
            if (teamCommsExpanded) setExpandedMessageId(null);
          }}
          expandedMessageId={expandedMessageId}
          onToggleMessage={setExpandedMessageId}
          badgePopToken={badgePopToken}
          resolveAgentInfo={resolveAgentInfo}
        />
      )}

      <ChatComposer
        projectId={selectedProjectId}
        agentId={agentId}
        agentName={agentInfo?.name}
        input={input}
        onInputChange={setInput}
        images={images}
        onRemoveImage={removeImage}
        onFileInput={handleFileInput}
        onPaste={handlePaste}
        onKeyDown={handleKeyDown}
        onCompositionStart={onCompositionStart}
        onCompositionEnd={onCompositionEnd}
        fileInputRef={fileInputRef}
        textareaRef={textareaRef}
        isStreaming={isStreaming}
        isAgentProcessing={isAgentProcessing}
        stopPhase={stopPhase}
        onSend={handleSend}
        onInsert={handleInsert}
        onStop={handleStop}
        onRetryQueued={retryQueued}
        onCancelQueued={cancelQueued}
        reloadLostNotice={reloadLostNotice}
      />

      {showApprovalDialog && agentId && (
        <ApprovalDialog
          agentId={agentId}
          onClose={() => {
            setShowApprovalDialog(false);
            setPendingApprovalTool(null);
          }}
        />
      )}
    </div>
  );
}

export default ChatPanel;
