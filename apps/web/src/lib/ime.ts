import type { KeyboardEvent as ReactKeyboardEvent } from "react";

/**
 * IME（输入法）组合态判定 —— 任何「Enter 直接提交」前的必检项。
 *
 * 中文 / 日文 / 韩文输入法下，Enter 是「确认候选词」而不是「提交」。
 * 只判 `key === "Enter"` 就落动作，会把还没上屏的拼音直接送出去
 * （`nihao` 尚未转成「你好」就触发保存/发送），且用户无从撤回。
 *
 * 四条判据：
 * 1. `isComposing` —— 标准属性，Chrome / Edge / Firefox 在组合态为 true。
 * 2. `keyCode === 229`（VK_PROCESSKEY）—— 部分环境下确认键的 keyCode 仍是 229。
 * 3. **compositionend 时间窗**（见下）—— Safari 的 compositionend 会早于
 *    confirming keydown 派发（WebKit bug 165004），Chromium 在韩文等输入法下
 *    也会补发第二次 `isComposing: false` 的 keydown；等 handler 跑起来时前两条
 *    都不成立。用「刚结束组合」的时间戳兜住这个窗口。
 * 4. 调用方自维护的 composition ref —— 优先级最高，供需要更严格时序的
 *    场景（如 `chat/useChatSend.ts` 的 composingRef）显式传入。
 *
 * 注意：`keyCode === 13` 的老式写法本来就免疫该问题，改成 `key === "Enter"`
 * 却不带本检查，等于**主动引入**缺陷。
 *
 * 参考：Modern Web Guidance · ime-safe-enter-submit（Strategy 1 + 2）
 */

/** 上一次 compositionend 的 timeStamp（相对 timeOrigin，非墙钟）。 */
let lastCompositionEndAt = Number.NEGATIVE_INFINITY;

/**
 * 允许「刚结束组合」的最大间隔。参考实现观察到 compositionend 与 confirming
 * keydown 常在同一按键序列内（≈5ms）；取 30ms 留主线程抖动余量，同时远小于
 * 人类「打完字 → 再按一次回车」的反应时间（>100ms），不会吞掉真实提交。
 */
const COMPOSITION_SETTLE_MS = 30;

// 幂等安装：Vite HMR 会重新执行模块，用 globalThis 标记避免监听器累积。
const INSTALL_FLAG = "__hwImeCompositionTrackerInstalled";

function installCompositionTracker(): void {
  if (typeof document === "undefined") return;
  const g = globalThis as unknown as Record<string, unknown>;
  if (g[INSTALL_FLAG]) return;
  g[INSTALL_FLAG] = true;
  // capture: true —— 保证先于任何 React 合成事件 handler 记下时间戳
  document.addEventListener(
    "compositionend",
    (e) => {
      lastCompositionEndAt = e.timeStamp;
    },
    true,
  );
}

installCompositionTracker();

export function isImeComposing(
  e: ReactKeyboardEvent | KeyboardEvent,
  composingRef?: { readonly current: boolean },
): boolean {
  if (composingRef?.current) return true;
  const native = "nativeEvent" in e ? e.nativeEvent : e;
  if (!native) return false;
  if (native.isComposing === true || native.keyCode === 229) return true;
  // 时序兜底。两个条件都不能省：
  // - `lastCompositionEndAt > -Infinity` 排除「从未组合过」；
  // - `timeStamp >= lastCompositionEndAt` 排除 timeStamp 为 0 的环境
  //   （jsdom / 合成事件缺省）拿负差值误命中。
  if (
    lastCompositionEndAt > Number.NEGATIVE_INFINITY &&
    native.timeStamp >= lastCompositionEndAt &&
    native.timeStamp - lastCompositionEndAt < COMPOSITION_SETTLE_MS
  ) {
    return true;
  }
  return false;
}
