import { useEffect, useState } from "react";
import { getAgentTodos, type AgentTodos } from "../api";

interface Props {
  agentId: string;
}

const statusLabels: Record<string, { icon: string; color: string }> = {
  completed: { icon: "✅", color: "text-g-green" },
  in_progress: { icon: "🔄", color: "text-g-yellow" },
  pending: { icon: "⬜", color: "text-g-fg-3" },
  cancelled: { icon: "❌", color: "text-g-red" },
};

export default function TodoBar({ agentId }: Props) {
  const [todos, setTodos] = useState<AgentTodos | null>(null);
  const [collapsed, setCollapsed] = useState(false);

  useEffect(() => {
    let mounted = true;
    async function poll() {
      try {
        const data = await getAgentTodos(agentId);
        if (mounted) setTodos(data);
      } catch { /* ignore */ }
    }
    void poll();
    // BUG-005 修复：3s → 5s → 15s，减少 polling 频率（4 req/min）
    const timer = setInterval(() => { void poll(); }, 15000);
    return () => { mounted = false; clearInterval(timer); };
  }, [agentId]);

  if (!todos || todos.todos.length === 0) return null;

  const done = todos.todos.filter((t) => t.status === "completed").length;
  const total = todos.todos.length;

  return (
    <div className="border-b border-g-border bg-g-bg shrink-0">
      <button
        onClick={() => setCollapsed(!collapsed)}
        className="w-full flex items-center gap-2 px-6 py-2 text-xs hover:bg-g-bg-soft transition-colors"
      >
        <span className="text-g-fg-3 transition-transform duration-200" style={{ transform: collapsed ? "rotate(-90deg)" : "rotate(0deg)" }}>
          <svg className="w-3 h-3" fill="none" viewBox="0 0 24 24" stroke="currentColor">
            <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M19 9l-7 7-7-7" />
          </svg>
        </span>
        <span className="text-g-fg-3 font-medium">📋 任务清单</span>
        <span className="text-g-fg-4">{done}/{total} 完成</span>
        {/* Mini progress bar */}
        <span className="w-16 h-1 bg-g-bg-muted rounded-full overflow-hidden shrink-0">
          <span
            className="block h-full bg-gradient-to-r from-g-blue to-g-green-vivid rounded-full transition-all duration-500"
            style={{ width: `${total > 0 ? Math.round((done / total) * 100) : 0}%` }}
          />
        </span>
        {done === total && total > 0 && (
          <span className="text-g-green text-[10px] px-1.5 py-0.5 bg-g-green-bg border border-g-green rounded-gm">全部完成</span>
        )}
      </button>

      {!collapsed && (
        <div className="px-6 pb-2 space-y-0.5">
          {todos.todos.map((todo, i) => {
            const s = statusLabels[todo.status] || statusLabels.pending;
            return (
              <div key={i} className={`flex items-center gap-2 text-xs py-1 px-2 -mx-2 rounded-gm hover:bg-g-bg-soft transition-colors ${(todo.status as string) === "cancelled" ? "line-through opacity-50" : ""}`}>
                <span className="w-4 text-center">{s.icon}</span>
                <span className={s.color}>{todo.content}</span>
              </div>
            );
          })}
        </div>
      )}
    </div>
  );
}
