import { useEffect, useRef, useState, type ReactNode, type RefObject } from "react";
import { createPortal } from "react-dom";
import { cn } from "../lib/utils";

/**
 * 共享模态原语（无障碍加固：dialog 语义、焦点陷阱、初始聚焦、卸载还原）。
 *
 * - role="dialog" + aria-modal="true" + aria-labelledby/aria-label + aria-describedby；
 * - 焦点陷阱（Tab/Shift+Tab 在面板内循环）+ 挂载聚焦（支持 initialFocusRef）+ 卸载还原（支持 returnFocusRef 兜底）；
 * - Escape 关闭（尊重 IME 组合态与嵌套模态栈）、仅当按下与抬起都在遮罩上时关闭；
 * - 走 body portal，避免祖先 transform/filter 困住 fixed 遮罩。
 */
const FOCUSABLE =
  'a[href],button:not([disabled]),textarea:not([disabled]),input:not([disabled]),select:not([disabled]),[tabindex]:not([tabindex="-1"])';

// 模块级模态栈：多个 Modal 叠加时，只有最上层响应 Escape/Tab。
const MODAL_STACK: symbol[] = [];

function isElementFocusableVisible(el: HTMLElement): boolean {
  if (el.hasAttribute("hidden") || el.getAttribute("aria-hidden") === "true") {
    return false;
  }
  if (el.closest('[hidden],[inert],[aria-hidden="true"]')) {
    return false;
  }
  const style = window.getComputedStyle(el);
  if (style.display === "none" || style.visibility === "hidden") {
    return false;
  }
  return true;
}

export default function Modal({
  onClose,
  labelledBy,
  describedBy,
  ariaLabel,
  initialFocusRef,
  returnFocusRef,
  className,
  overlayClassName,
  overlayTestId,
  children,
}: {
  onClose?: () => void;
  /** 标题元素 id（推荐）；与 ariaLabel 二选一。 */
  labelledBy?: string;
  /** 正文/说明元素 id，用于 aria-describedby 关联读屏播报。 */
  describedBy?: string;
  ariaLabel?: string;
  /** 指定挂载后优先获得焦点的元素（如危险确认框优先聚焦「取消」）。 */
  initialFocusRef?: RefObject<HTMLElement | null>;
  /** 原触发元素在关闭时已卸载（例如弹出菜单项）时的焦点还原目标。 */
  returnFocusRef?: RefObject<HTMLElement | null>;
  /** 面板类名（宽度/内边距等）。 */
  className?: string;
  /** 遮罩类名（z-index / 背景 / 布局对齐）。 */
  overlayClassName?: string;
  overlayTestId?: string;
  children: ReactNode;
}) {
  const panelRef = useRef<HTMLDivElement>(null);
  const restoreRef = useRef<HTMLElement | null>(null);
  const returnFallbackRef = useRef<RefObject<HTMLElement | null> | undefined>(returnFocusRef);
  const mouseDownInsidePanelRef = useRef(false);
  const [modalId] = useState(() => Symbol("modal"));

  useEffect(() => {
    returnFallbackRef.current = returnFocusRef;
  }, [returnFocusRef]);

  // 入栈/出栈（栈顶 = 最上层模态）
  useEffect(() => {
    MODAL_STACK.push(modalId);
    return () => {
      const i = MODAL_STACK.lastIndexOf(modalId);
      if (i >= 0) MODAL_STACK.splice(i, 1);
    };
  }, [modalId]);

  // 挂载聚焦 + 卸载还原焦点到打开者（或回落到 returnFocusRef）
  useEffect(() => {
    restoreRef.current =
      document.activeElement instanceof HTMLElement ? document.activeElement : null;
    const panel = panelRef.current;
    const preferred = initialFocusRef?.current;
    if (preferred && isElementFocusableVisible(preferred)) {
      preferred.focus();
    } else {
      const first = panel
        ? Array.from(panel.querySelectorAll<HTMLElement>(FOCUSABLE)).find(isElementFocusableVisible)
        : null;
      (first ?? panel)?.focus();
    }
    return () => {
      if (restoreRef.current?.isConnected && restoreRef.current !== document.body) {
        restoreRef.current.focus();
      } else if (returnFallbackRef.current?.current?.isConnected) {
        returnFallbackRef.current.current.focus();
      }
    };
    // initialFocusRef 是稳定的 ref 对象，仅在挂载/卸载时执行一次
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (MODAL_STACK[MODAL_STACK.length - 1] !== modalId) return; // 只处理最上层
      if (e.defaultPrevented) return; // 内层控件已处理（如地址栏 Esc 还原）
      if (e.key === "Escape") {
        // 组合态下 Esc 是「取消候选词」，不是关闭对话框
        if (e.isComposing || e.keyCode === 229) return;
        e.stopPropagation();
        onClose?.();
        return;
      }
      if (e.key !== "Tab") return;
      const panel = panelRef.current;
      if (!panel) return;
      const items = Array.from(panel.querySelectorAll<HTMLElement>(FOCUSABLE)).filter(
        (el) => isElementFocusableVisible(el) || el === document.activeElement,
      );
      if (items.length === 0) {
        e.preventDefault();
        panel.focus();
        return;
      }
      const first = items[0];
      const last = items[items.length - 1];
      const active = document.activeElement;
      if (e.shiftKey) {
        if (active === first || active === panel || !panel.contains(active)) {
          e.preventDefault();
          last.focus();
        }
      } else if (active === last || !panel.contains(active)) {
        e.preventDefault();
        first.focus();
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onClose, modalId]);

  return createPortal(
    <div
      data-testid={overlayTestId}
      className={cn(
        // 遮罩先压暗、面板后浮现（hw-modal-* 见 index.css：160ms / 220ms）。
        "fixed inset-0 z-50 flex items-center justify-center bg-black/50 backdrop-blur-[2px] hw-modal-overlay",
        overlayClassName,
      )}
      onMouseDown={(e) => {
        mouseDownInsidePanelRef.current = e.target !== e.currentTarget;
      }}
      onClick={(e) => {
        const startedInside = mouseDownInsidePanelRef.current;
        mouseDownInsidePanelRef.current = false;
        if (e.target === e.currentTarget && !startedInside) {
          onClose?.();
        }
      }}
    >
      <div
        ref={panelRef}
        role="dialog"
        aria-modal="true"
        aria-labelledby={labelledBy}
        aria-describedby={describedBy}
        aria-label={labelledBy ? undefined : ariaLabel}
        tabIndex={-1}
        className={cn(
          "bg-g-bg border border-g-border rounded-gmLg shadow-gm-lg focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-g-blue/40 hw-modal-panel",
          className,
        )}
      >
        {children}
      </div>
    </div>,
    document.body,
  );
}
