import type { ReactNode } from "react";

interface EmptyStateProps {
  /** lucide 等线性图标（20px 档），不用 emoji —— 跨平台字形不一致且与
   * 克制调性冲突（P2-1）。 */
  icon?: ReactNode;
  title: string;
  description?: string;
  /** 关键：可点的引导动作 —— 「暂无」之后用户该做什么（10 处空状态
   * 此前 0 处有 CTA，P2-1）。
   * variant：`primary` 用于「这一屏只有这一个前进路径」的关键入口（品牌色实心）；
   * 其余保持 `secondary`（描边），避免多面板同时抢视线。 */
  action?: { label: string; onClick: () => void; variant?: "primary" | "secondary" };
}

/** 关键入口：品牌色实心 —— 这一屏只有它一条前进路径时用。 */
const CTA_PRIMARY =
  "mt-3 px-4 py-2 text-xs font-medium rounded-gm bg-g-blue text-white " +
  "shadow-gm-sm hover:bg-indigo-700 hover:shadow-gm-md " +
  "active:scale-[0.97] transition-all";

/** 次要入口：描边。此前是 border-g-border + text-fg-2，在白面板上几乎不可见
 *  （对比不足，CTA 形同隐形）—— 边框与文字各提一档，保留层级但不丢可见性。 */
const CTA_SECONDARY =
  "mt-3 px-3 py-1.5 text-xs font-medium rounded-gm border border-g-border-strong " +
  "bg-g-bg text-g-fg shadow-gm-sm hover:border-g-blue/40 hover:shadow-gm-md " +
  "active:scale-[0.97] transition-all";

/** 一级面板统一空状态（P2-1）：图标 + 标题 + 副说明 + 引导动作。
 * 10 处各写各的（灰字一行 / 三行 emoji）由此收敛。 */
export default function EmptyState({ icon, title, description, action }: EmptyStateProps) {
  return (
    <div
      data-testid="empty-state"
      className="h-full flex flex-col items-center justify-center gap-1.5 py-10 text-center animate-fade-in"
    >
      {icon ? (
        <div className="text-g-fg-4 mb-1 [&>svg]:w-7 [&>svg]:h-7">{icon}</div>
      ) : null}
      <div className="text-sm font-medium text-g-fg-2">{title}</div>
      {description ? (
        <div className="text-xs text-g-fg-3 max-w-[36ch]">{description}</div>
      ) : null}
      {action ? (
        <button
          type="button"
          onClick={action.onClick}
          className={action.variant === "primary" ? CTA_PRIMARY : CTA_SECONDARY}
        >
          {action.label}
        </button>
      ) : null}
    </div>
  );
}
