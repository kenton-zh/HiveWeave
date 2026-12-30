import type { ReactNode } from "react";
import { AlertCircle, RotateCw } from "lucide-react";

interface ErrorStateProps {
  title?: string;
  /** 失败详情（err.message 等）；原文展示，不参与任何判定。 */
  detail?: string;
  onRetry?: () => void;
  retryLabel?: string;
  /** 额外动作（如「查看模型配置」） */
  extra?: ReactNode;
}

/** 统一错误态：矢量告警图标 + 标题 + 可读详情 + 重试动作，自带 role="alert"。 */
export default function ErrorState({
  title = "加载失败",
  detail,
  onRetry,
  retryLabel = "重试",
  extra,
}: ErrorStateProps) {
  return (
    <div
      role="alert"
      aria-live="assertive"
      data-testid="error-state"
      className="h-full flex flex-col items-center justify-center gap-2 px-6 py-8 text-center animate-fade-in"
    >
      <div
        className="w-12 h-12 rounded-gmLg bg-g-red-bg border border-g-red/20 text-g-red flex items-center justify-center mb-2 shrink-0"
        aria-hidden="true"
      >
        <AlertCircle className="w-6 h-6" />
      </div>
      <div className="text-sm font-semibold text-g-fg">{title}</div>
      {detail ? (
        <p className="text-xs text-g-fg-3 leading-relaxed max-w-[44ch] break-words">
          {detail}
        </p>
      ) : null}
      {(onRetry || extra) && (
        <div className="flex items-center justify-center gap-2 mt-3">
          {onRetry ? (
            <button
              type="button"
              onClick={onRetry}
              className="inline-flex items-center gap-2 px-4 py-2 text-xs font-medium rounded-gm bg-g-blue text-white shadow-gm-sm hover:bg-indigo-700 active:scale-[0.98] transition-colors duration-gm-btn"
            >
              <RotateCw className="w-3.5 h-3.5 shrink-0" aria-hidden="true" />
              {retryLabel}
            </button>
          ) : null}
          {extra}
        </div>
      )}
    </div>
  );
}
