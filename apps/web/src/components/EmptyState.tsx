import type { ReactNode } from "react";

interface EmptyStateProps {
  /** lucide 等线性图标（24px 档），不用 emoji —— 跨平台字形一致且契合工作台风格。 */
  icon?: ReactNode;
  title: string;
  description?: string;
  /** 可点击的引导动作：
   * variant：`primary` 用于当前屏唯一前进路径（品牌色实心）；
   * 其余保持 `secondary`（高对比描边）。 */
  action?: { label: string; onClick: () => void; variant?: "primary" | "secondary" };
}

/** 关键入口：品牌色实心 —— 这一屏只有它一条前进路径时用。 */
const CTA_PRIMARY =
  "mt-4 inline-flex items-center justify-center gap-2 px-4 py-2 text-xs font-medium rounded-gm bg-g-blue text-white " +
  "shadow-gm-sm hover:bg-indigo-700 hover:shadow-gm-md " +
  "active:scale-[0.98] transition-colors duration-gm-btn";

/** 次要入口：高对比描边。 */
const CTA_SECONDARY =
  "mt-4 inline-flex items-center justify-center gap-2 px-3 py-2 text-xs font-medium rounded-gm border border-g-border-strong " +
  "bg-g-bg text-g-fg shadow-gm-sm hover:border-g-blue/40 hover:bg-g-bg-soft " +
  "active:scale-[0.98] transition-colors duration-gm-btn";

/** 一级面板统一空状态：图标徽章 + 标题 + 副说明 + 引导动作。 */
export default function EmptyState({ icon, title, description, action }: EmptyStateProps) {
  return (
    <div
      data-testid="empty-state"
      className="h-full flex flex-col items-center justify-center gap-2 px-6 py-8 text-center animate-fade-in"
    >
      {icon ? (
        <div
          className="w-12 h-12 rounded-gmLg bg-g-bg-soft border border-g-border flex items-center justify-center text-g-fg-3 mb-2 [&>svg]:w-6 [&>svg]:h-6 shrink-0"
          aria-hidden="true"
        >
          {icon}
        </div>
      ) : null}
      <div className="text-sm font-semibold text-g-fg">{title}</div>
      {description ? (
        <p className="text-xs text-g-fg-3 leading-relaxed max-w-[38ch]">{description}</p>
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
