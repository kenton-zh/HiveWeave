import {
  useEffect,
  useId,
  useRef,
  type KeyboardEvent,
  type ReactNode,
  type RefObject,
} from "react";
import { cn } from "../lib/utils";

/**
 * 顶栏弹出菜单原语（用于「设置」「高级与维护」等操作菜单）。
 *
 * - 触发按钮声明 aria-haspopup="menu" / aria-expanded / aria-controls；
 * - 面板声明 role="menu"，支持 ArrowDown / ArrowUp / Home / End 游标与 Escape 关闭并还原焦点；
 * - 点击外部自动收起。
 */
export function HeaderMenu({
  open,
  onOpenChange,
  triggerRef,
  trigger,
  menuLabel,
  align = "right",
  menuClassName,
  menuTestId,
  children,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  triggerRef: RefObject<HTMLButtonElement | null>;
  trigger: (props: {
    ref: RefObject<HTMLButtonElement | null>;
    "aria-haspopup": "menu";
    "aria-expanded": boolean;
    "aria-controls": string | undefined;
    onClick: () => void;
    onKeyDown: (e: KeyboardEvent<HTMLButtonElement>) => void;
  }) => ReactNode;
  menuLabel: string;
  align?: "left" | "right";
  menuClassName?: string;
  menuTestId?: string;
  children: ReactNode;
}) {
  const containerRef = useRef<HTMLDivElement>(null);
  const menuRef = useRef<HTMLDivElement>(null);
  const menuId = useId();
  const focusFirstOnOpenRef = useRef(false);

  // 点击外部收起
  useEffect(() => {
    if (!open) return;
    const onMouseDown = (e: MouseEvent) => {
      if (containerRef.current && !containerRef.current.contains(e.target as Node)) {
        onOpenChange(false);
      }
    };
    document.addEventListener("mousedown", onMouseDown);
    return () => document.removeEventListener("mousedown", onMouseDown);
  }, [open, onOpenChange]);

  // 键盘展开时自动聚焦第一项
  useEffect(() => {
    if (!open || !focusFirstOnOpenRef.current) return;
    focusFirstOnOpenRef.current = false;
    const first = menuRef.current?.querySelector<HTMLElement>(
      '[role="menuitem"]:not([disabled])',
    );
    first?.focus();
  }, [open]);

  const handleTriggerKeyDown = (e: KeyboardEvent<HTMLButtonElement>) => {
    if (e.key === "ArrowDown" || e.key === "ArrowUp") {
      e.preventDefault();
      focusFirstOnOpenRef.current = true;
      if (!open) {
        onOpenChange(true);
      } else {
        const items = menuRef.current?.querySelectorAll<HTMLElement>(
          '[role="menuitem"]:not([disabled])',
        );
        if (items && items.length > 0) {
          (e.key === "ArrowUp" ? items[items.length - 1] : items[0]).focus();
        }
      }
    } else if (e.key === "Escape" && open) {
      e.preventDefault();
      onOpenChange(false);
    }
  };

  const handleMenuKeyDown = (e: KeyboardEvent<HTMLDivElement>) => {
    if (e.key === "Escape") {
      e.preventDefault();
      e.stopPropagation();
      onOpenChange(false);
      triggerRef.current?.focus();
      return;
    }
    if (e.key === "Tab") {
      onOpenChange(false);
      return;
    }
    if (
      e.key !== "ArrowDown" &&
      e.key !== "ArrowUp" &&
      e.key !== "Home" &&
      e.key !== "End"
    ) {
      return;
    }
    const items = Array.from(
      menuRef.current?.querySelectorAll<HTMLElement>(
        '[role="menuitem"]:not([disabled])',
      ) ?? [],
    );
    if (items.length === 0) return;

    e.preventDefault();
    const idx = items.findIndex((el) => el === document.activeElement);
    if (e.key === "Home") {
      items[0].focus();
    } else if (e.key === "End") {
      items[items.length - 1].focus();
    } else if (e.key === "ArrowDown") {
      items[(idx + 1) % items.length].focus();
    } else if (e.key === "ArrowUp") {
      items[(idx - 1 + items.length) % items.length].focus();
    }
  };

  return (
    <div ref={containerRef} className="relative">
      {trigger({
        ref: triggerRef,
        "aria-haspopup": "menu",
        "aria-expanded": open,
        "aria-controls": open ? menuId : undefined,
        onClick: () => onOpenChange(!open),
        onKeyDown: handleTriggerKeyDown,
      })}

      {open && (
        <div
          ref={menuRef}
          id={menuId}
          role="menu"
          aria-label={menuLabel}
          data-testid={menuTestId}
          onKeyDown={handleMenuKeyDown}
          className={cn(
            "absolute top-full mt-2 w-64 bg-g-bg border border-g-border rounded-gmLg shadow-gm-pop z-50 p-1 animate-scale-in",
            align === "right" ? "right-0 origin-top-right" : "left-0 origin-top-left",
            menuClassName,
          )}
        >
          {children}
        </div>
      )}
    </div>
  );
}

export function HeaderMenuItem({
  icon,
  label,
  description,
  active,
  danger,
  badge,
  onClick,
  testId,
}: {
  icon: ReactNode;
  label: string;
  description?: string;
  active?: boolean;
  danger?: boolean;
  badge?: ReactNode;
  onClick: () => void;
  testId?: string;
}) {
  return (
    <button
      type="button"
      role="menuitem"
      data-testid={testId}
      onClick={onClick}
      className={cn(
        "w-full flex items-start gap-3 px-3 py-2 text-left rounded-gm transition-colors duration-gm-btn",
        danger
          ? "text-g-fg hover:bg-g-red-bg hover:text-g-red focus-visible:bg-g-red-bg focus-visible:text-g-red"
          : active
            ? "bg-g-blue-bg text-g-blue"
            : "text-g-fg hover:bg-g-bg-soft focus-visible:bg-g-bg-soft",
      )}
    >
      <span
        className={cn(
          "mt-0.5 shrink-0 [&>svg]:w-4 [&>svg]:h-4",
          danger ? "text-g-red" : active ? "text-g-blue" : "text-g-fg-3",
        )}
        aria-hidden="true"
      >
        {icon}
      </span>
      <span className="min-w-0 flex-1">
        <span className="flex items-center justify-between gap-2 text-xs font-medium leading-5">
          <span className="truncate">{label}</span>
          {badge}
        </span>
        {description && (
          <span className="block text-[11px] text-g-fg-3 leading-4 mt-0.5">
            {description}
          </span>
        )}
      </span>
    </button>
  );
}

export function HeaderMenuSection({
  title,
  children,
}: {
  title?: string;
  children: ReactNode;
}) {
  return (
    <div role="group" aria-label={title} className="py-1">
      {title && (
        <div className="px-3 py-1 text-[11px] font-medium text-g-fg-3 select-none">
          {title}
        </div>
      )}
      {children}
    </div>
  );
}
