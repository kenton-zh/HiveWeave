import { motion, useReducedMotion } from "motion/react";
import { useRef, type KeyboardEvent, type ReactNode } from "react";
import { cn } from "../lib/utils";

/**
 * 分段页签容器（WAI-ARIA Tabs Pattern）：
 * - 暴露 role="tablist" + aria-orientation="horizontal" + aria-label；
 * - 键盘方向键（ArrowLeft / ArrowRight / Home / End）在可用 tab 间循环切换，
 *   配合 SegmentItem 的 roving tabIndex（活动项 0，非活动项 -1）。
 */
export function SegmentTabList({
  ariaLabel,
  className,
  children,
}: {
  ariaLabel: string;
  className?: string;
  children: ReactNode;
}) {
  const listRef = useRef<HTMLDivElement>(null);

  const handleKeyDown = (e: KeyboardEvent<HTMLDivElement>) => {
    if (
      e.key !== "ArrowRight" &&
      e.key !== "ArrowLeft" &&
      e.key !== "Home" &&
      e.key !== "End"
    ) {
      return;
    }
    const list = listRef.current;
    if (!list) return;

    const tabs = Array.from(
      list.querySelectorAll<HTMLButtonElement>('[role="tab"]:not([disabled])'),
    );
    if (tabs.length === 0) return;

    const currentIndex = tabs.findIndex(
      (tab) => tab === document.activeElement || tab === e.target,
    );
    if (currentIndex < 0) return;

    let nextIndex = currentIndex;
    if (e.key === "ArrowRight") {
      nextIndex = (currentIndex + 1) % tabs.length;
    } else if (e.key === "ArrowLeft") {
      nextIndex = (currentIndex - 1 + tabs.length) % tabs.length;
    } else if (e.key === "Home") {
      nextIndex = 0;
    } else if (e.key === "End") {
      nextIndex = tabs.length - 1;
    }

    e.preventDefault();
    const target = tabs[nextIndex];
    target.focus();
    target.click();
  };

  return (
    <div
      ref={listRef}
      role="tablist"
      aria-label={ariaLabel}
      aria-orientation="horizontal"
      onKeyDown={handleKeyDown}
      className={cn("hw-segment", className)}
    >
      {children}
    </div>
  );
}

/**
 * 分段页签按钮 + 滑动指示条（motion layoutId 共享布局动画，遵守 prefers-reduced-motion）。
 *
 * 用法契约：
 * - 同一页签组内的所有按钮传同一个 `pillId`，切换时白色 pill 滑动；
 * - 不同栏（左栏/右栏）使用不同 `pillId` 避免跨栏串联动画；
 * - 完整 ARIA tab 语义：type="button"、role="tab"、aria-selected、roving tabIndex。
 */
export function SegmentItem({
  active,
  pillId,
  onClick,
  disabled,
  id,
  ariaControls,
  title,
  tabIndex,
  className,
  testId,
  children,
}: {
  active: boolean;
  pillId: string;
  onClick: () => void;
  disabled?: boolean;
  id?: string;
  ariaControls?: string;
  title?: string;
  /** 仅当整组均无 active 项（如外部调试视图）时允许调用方将首项设为 0。 */
  tabIndex?: number;
  className?: string;
  testId?: string;
  children: ReactNode;
}) {
  const prefersReducedMotion = useReducedMotion();
  const resolvedTabIndex = tabIndex ?? (active ? 0 : -1);

  return (
    <button
      id={id}
      type="button"
      role="tab"
      aria-selected={active}
      aria-controls={ariaControls}
      tabIndex={disabled ? -1 : resolvedTabIndex}
      title={title}
      data-testid={testId}
      onClick={onClick}
      disabled={disabled}
      className={cn(
        "hw-segment-item inline-flex items-center justify-center gap-1 whitespace-nowrap shrink-0",
        active && "hw-segment-item-active",
        className,
      )}
    >
      {active &&
        (prefersReducedMotion ? (
          <span
            className="absolute inset-0 rounded-gm bg-white"
            aria-hidden="true"
          />
        ) : (
          <motion.span
            layoutId={pillId}
            // 只负责白底滑动；描边/阴影归 .hw-segment-item-active，避免双边框双阴影
            className="absolute inset-0 rounded-gm bg-white"
            transition={{ type: "spring", stiffness: 480, damping: 38 }}
            aria-hidden="true"
          />
        ))}
      <span className="relative z-10 inline-flex items-center gap-1">
        {children}
      </span>
    </button>
  );
}
