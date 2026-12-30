import { useEffect, useState } from "react";
import { HelpCircle, X } from "lucide-react";

/**
 * OnboardingHint —— 新手引导（FE-19 · 前端设计规格 §8.8）。
 *
 * **只教三件事**（§8.8 铁律：⛔ 不要求用户点十几步才能开始使用）：
 *   ① 在哪看项目是否运行（顶栏 ProjectRunControls 的「上班 / 下班」）；
 *   ② 怎么选成员发消息（点场景小人 / 组织树成员 → 聊天窗）；
 *   ③ 在哪看待我处理的决定与交付（场景 HUD「待我处理」入口）。
 *
 * 行为契约：
 * - 首次进入自动出现一次；「跳过引导」与「完成」都算已读，写 localStorage
 *   持久记忆，之后不再自动弹出；
 * - 关闭后左下角保留一个小入口（帮助入口），可随时重开；
 * - 非模态：卡片是场景左下角的浮层，不遮全屏、不囚禁焦点、不打断操作。
 */

export const ONBOARDING_STORAGE_KEY = "hiveweave_onboarding_done";

/** 引导是否已被跳过/完成（存储异常一律视为未读过，宁可多提示一次）。 */
export function isOnboardingDismissed(): boolean {
  try {
    return localStorage.getItem(ONBOARDING_STORAGE_KEY) === "1";
  } catch {
    return false;
  }
}

export function dismissOnboarding(): void {
  try {
    localStorage.setItem(ONBOARDING_STORAGE_KEY, "1");
  } catch {
    /* 隐私模式 / 存储不可用：本次会话内由组件状态兜底 */
  }
}

/** 三步文案（§8.8 ①②③，一步一件事，不展开教程）。 */
export const ONBOARDING_STEPS: ReadonlyArray<{ title: string; body: string }> = [
  {
    title: "项目在运行吗？",
    body: "看顶栏的「上班 / 下班」按钮：绿点亮起表示项目运行中，成员正在推进工作；灰点表示已下班，暂停期间不会派发新任务。",
  },
  {
    title: "怎么给成员发消息？",
    body: "点击办公室场景里的成员（或在左侧组织树选择成员），打开对话后直接输入消息发送即可。",
  },
  {
    title: "待我处理的事在哪看？",
    body: "成员的提问、授权请求和交付验收会集中在顶栏「待我处理」入口，点开即可逐条处理，不会遗漏。",
  },
];

export function OnboardingHint({
  onOpenChange,
}: {
  /** 开合回调：宿主（OfficeView）据此时刻周边氛围提示，避免重叠。 */
  onOpenChange?: (open: boolean) => void;
}) {
  const [open, setOpen] = useState(() => !isOnboardingDismissed());
  const [step, setStep] = useState(0);

  useEffect(() => {
    onOpenChange?.(open);
  }, [open, onOpenChange]);

  const close = () => {
    dismissOnboarding();
    setOpen(false);
  };
  const reopen = () => {
    setStep(0);
    setOpen(true);
  };

  if (!open) {
    // 关闭态 = 帮助重开入口（§8.8「可重新打开」）：一枚轻量小药丸。
    return (
      <button
        type="button"
        data-testid="onboarding-reopen"
        onClick={reopen}
        title="新手引导"
        aria-label="打开新手引导"
        className="inline-flex items-center gap-2 rounded-full bg-white/85 backdrop-blur-sm border border-g-border px-3 py-1 shadow-gm-sm text-xs font-medium text-g-fg-2 hover:bg-white hover:text-g-fg hover:border-g-border-strong transition-colors duration-gm-btn"
      >
        <HelpCircle className="w-3.5 h-3.5 text-g-blue shrink-0" aria-hidden="true" />
        <span>新手引导</span>
      </button>
    );
  }

  const current = ONBOARDING_STEPS[step];
  const isLast = step === ONBOARDING_STEPS.length - 1;
  return (
    <div
      data-testid="onboarding-card"
      role="region"
      aria-label="新手引导"
      className="absolute bottom-0 left-0 z-20 w-[20rem] max-w-[calc(100vw-2rem)] rounded-gmLg border border-g-border bg-g-bg shadow-gm-md p-4"
    >
      <div className="flex items-center gap-2 mb-2">
        <span className="text-xs font-semibold text-g-fg">新手引导</span>
        <span className="text-[11px] text-g-fg-3 font-mono tabular-nums">
          {step + 1} / {ONBOARDING_STEPS.length}
        </span>
        {/* 进度点：位置感一眼可见，三步引导不需要进度条 */}
        <span className="flex items-center gap-1 ml-1" aria-hidden="true">
          {ONBOARDING_STEPS.map((_, i) => (
            <span
              key={i}
              className={`w-1.5 h-1.5 rounded-full transition-colors duration-gm-btn ${
                i === step ? "bg-g-blue" : "bg-g-border-strong"
              }`}
            />
          ))}
        </span>
        <button
          type="button"
          onClick={close}
          aria-label="关闭新手引导"
          title="关闭"
          className="ml-auto w-6 h-6 rounded-gm flex items-center justify-center text-g-fg-3 hover:text-g-fg hover:bg-g-bg-muted transition-colors duration-gm-btn shrink-0"
        >
          <X className="w-3.5 h-3.5" aria-hidden="true" />
        </button>
      </div>
      <div key={step}>
        <p className="text-sm font-semibold text-g-fg mb-1">{current.title}</p>
        <p className="text-xs text-g-fg-2 leading-relaxed">{current.body}</p>
      </div>
      <div className="flex items-center gap-2 mt-3">
        <button
          type="button"
          onClick={close}
          data-testid="onboarding-skip"
          className="text-xs text-g-fg-3 hover:text-g-fg transition-colors duration-gm-btn px-1 py-1"
        >
          跳过引导
        </button>
        <span className="flex-1" />
        {step > 0 && (
          <button
            type="button"
            onClick={() => setStep(step - 1)}
            className="text-xs font-medium px-3 py-1 rounded-gm border border-g-border-strong text-g-fg-2 hover:text-g-fg hover:bg-g-bg-soft transition-colors duration-gm-btn"
          >
            上一步
          </button>
        )}
        {isLast ? (
          <button
            type="button"
            onClick={close}
            data-testid="onboarding-finish"
            className="text-xs font-medium px-3 py-1 rounded-gm bg-g-blue text-white hover:bg-indigo-700 transition-colors duration-gm-btn"
          >
            完成
          </button>
        ) : (
          <button
            type="button"
            onClick={() => setStep(step + 1)}
            data-testid="onboarding-next"
            className="text-xs font-medium px-3 py-1 rounded-gm bg-g-blue text-white hover:bg-indigo-700 transition-colors duration-gm-btn"
          >
            下一步
          </button>
        )}
      </div>
    </div>
  );
}

export default OnboardingHint;
