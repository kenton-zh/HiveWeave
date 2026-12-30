import { useId, useRef, type RefObject } from "react";
import { AlertTriangle, Info } from "lucide-react";
import Modal from "./Modal";

interface Props {
  title: string;
  message: string;
  confirmLabel?: string;
  cancelLabel?: string;
  /** 危险操作（红）；向后兼容旧布尔 prop，等价于 variant="danger"。 */
  danger?: boolean;
  /** 视觉语义档位：danger（红/不可逆）| warning（琥珀/需留意）| info（蓝/常规）。 */
  variant?: "danger" | "warning" | "info";
  /** 原触发按钮（如弹出菜单关闭后的按钮），关闭后还原键盘焦点。 */
  returnFocusRef?: RefObject<HTMLElement | null>;
  onConfirm: () => void;
  onCancel: () => void;
}

/**
 * 统一确认对话框 —— 替代浏览器原生 window.confirm()。
 *
 * - 完整 dialog 语义（aria-labelledby + aria-describedby）、焦点陷阱、Escape 关闭与焦点还原由 Modal 提供；
 * - 危险/警告确认默认优先聚焦「取消」，防止误按 Enter 触发破坏性操作。
 */
export default function ConfirmDialog({
  title,
  message,
  confirmLabel = "确定",
  cancelLabel = "取消",
  danger = false,
  variant,
  returnFocusRef,
  onConfirm,
  onCancel,
}: Props) {
  const titleId = useId();
  const messageId = useId();
  const cancelBtnRef = useRef<HTMLButtonElement>(null);
  const confirmBtnRef = useRef<HTMLButtonElement>(null);

  const resolvedVariant = variant ?? (danger ? "danger" : "info");
  const isRisky = resolvedVariant === "danger" || resolvedVariant === "warning";

  const confirmBtnClass =
    resolvedVariant === "danger"
      ? "bg-g-red text-white hover:bg-red-700"
      : resolvedVariant === "warning"
        ? "bg-g-yellow text-white hover:bg-amber-800"
        : "bg-g-blue text-white hover:bg-indigo-700";

  return (
    <Modal
      onClose={onCancel}
      labelledBy={titleId}
      describedBy={messageId}
      initialFocusRef={isRisky ? cancelBtnRef : confirmBtnRef}
      returnFocusRef={returnFocusRef}
      overlayClassName="z-[60]"
      className="w-full max-w-md mx-4 p-6"
    >
      <div className="flex items-start gap-3">
        {resolvedVariant === "danger" && (
          <div className="w-9 h-9 rounded-gm bg-g-red-bg border border-g-red/20 flex items-center justify-center shrink-0 mt-0.5">
            <AlertTriangle className="w-5 h-5 text-g-red" aria-hidden="true" />
          </div>
        )}
        {resolvedVariant === "warning" && (
          <div className="w-9 h-9 rounded-gm bg-g-yellow-bg border border-g-yellow/25 flex items-center justify-center shrink-0 mt-0.5">
            <AlertTriangle className="w-5 h-5 text-g-yellow" aria-hidden="true" />
          </div>
        )}
        {resolvedVariant === "info" && (
          <div className="w-9 h-9 rounded-gm bg-g-blue-bg border border-g-blue/20 flex items-center justify-center shrink-0 mt-0.5">
            <Info className="w-5 h-5 text-g-blue" aria-hidden="true" />
          </div>
        )}
        <div className="min-w-0 flex-1">
          <h3 id={titleId} className="text-base font-semibold text-g-fg leading-snug">
            {title}
          </h3>
          <p id={messageId} className="mt-2 text-sm text-g-fg-2 leading-relaxed">
            {message}
          </p>
        </div>
      </div>

      <div className="flex items-center justify-end gap-2 mt-6">
        <button
          ref={cancelBtnRef}
          type="button"
          onClick={onCancel}
          className="px-4 py-2 text-sm font-medium text-g-fg-2 bg-g-bg hover:text-g-fg border border-g-border-strong rounded-gm hover:bg-g-bg-soft active:scale-[0.98] transition-colors duration-gm-btn"
        >
          {cancelLabel}
        </button>
        <button
          ref={confirmBtnRef}
          type="button"
          onClick={onConfirm}
          className={`px-4 py-2 text-sm font-medium rounded-gm shadow-gm-sm active:scale-[0.98] transition-colors duration-gm-btn ${confirmBtnClass}`}
        >
          {confirmLabel}
        </button>
      </div>
    </Modal>
  );
}
