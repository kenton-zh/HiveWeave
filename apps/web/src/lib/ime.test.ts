import { describe, expect, it } from "vitest";
import type { KeyboardEvent as ReactKeyboardEvent } from "react";
import { isImeComposing } from "./ime";

/**
 * ⚠ 用例顺序敏感：`lastCompositionEndAt` 是模块级状态（埋点式设计，调用方
 * 无需各自维护 ref）。每个用例都显式用一次 `compositionEnd(t)` 设定基线，
 * 不依赖上一个用例的残留。
 */

function keydown(opts: {
  key?: string;
  isComposing?: boolean;
  keyCode?: number;
  timeStamp?: number;
}): KeyboardEvent {
  const ev = new KeyboardEvent("keydown", { key: opts.key ?? "Enter" });
  // jsdom 的 KeyboardEventInit 不含 isComposing/keyCode/timeStamp，逐个钉住
  Object.defineProperty(ev, "isComposing", {
    value: opts.isComposing ?? false,
    configurable: true,
  });
  Object.defineProperty(ev, "keyCode", { value: opts.keyCode ?? 13, configurable: true });
  if (opts.timeStamp != null) {
    Object.defineProperty(ev, "timeStamp", { value: opts.timeStamp, configurable: true });
  }
  return ev;
}

function compositionEnd(timeStamp: number): void {
  const ev = new CompositionEvent("compositionend");
  Object.defineProperty(ev, "timeStamp", { value: timeStamp, configurable: true });
  document.dispatchEvent(ev);
}

/** React 合成事件的最小形状：实现只读取 nativeEvent。
 *  断言集中在 nativeEvent 分支，其余字段不参与，故整体断言为合成事件类型。 */
function asReactEvent(native: KeyboardEvent): ReactKeyboardEvent {
  return { nativeEvent: native } as unknown as ReactKeyboardEvent;
}

describe("isImeComposing", () => {
  it("无组合痕迹的普通 Enter → 放行", () => {
    compositionEnd(0);
    expect(isImeComposing(keydown({ timeStamp: 10_000 }))).toBe(false);
  });

  it("isComposing=true → 拦截（标准判据）", () => {
    compositionEnd(0);
    expect(isImeComposing(keydown({ isComposing: true, timeStamp: 20_000 }))).toBe(true);
  });

  it("keyCode=229 → 拦截（Safari VK_PROCESSKEY 兜底）", () => {
    compositionEnd(0);
    expect(isImeComposing(keydown({ keyCode: 229, timeStamp: 30_000 }))).toBe(true);
  });

  it("调用方显式 ref 为 true → 拦截（优先级最高）", () => {
    compositionEnd(0);
    expect(isImeComposing(keydown({ timeStamp: 40_000 }), { current: true })).toBe(true);
  });

  it("compositionend 后 5ms 内的 Enter → 拦截（确认键时序兜底）", () => {
    compositionEnd(50_000);
    expect(isImeComposing(keydown({ timeStamp: 50_005 }))).toBe(true);
  });

  it("compositionend 后超过窗口的 Enter → 放行（不吞真实提交）", () => {
    compositionEnd(60_000);
    expect(isImeComposing(keydown({ timeStamp: 60_500 }))).toBe(false);
  });

  it("timeStamp 缺省为 0 时不因负差值误判", () => {
    compositionEnd(70_000);
    expect(isImeComposing(keydown({ timeStamp: 0 }))).toBe(false);
  });

  it("React 合成事件形状（nativeEvent 携带判据）同样生效", () => {
    compositionEnd(80_000);
    expect(isImeComposing(asReactEvent(keydown({ isComposing: true, timeStamp: 80_100 })))).toBe(
      true,
    );
    expect(isImeComposing(asReactEvent(keydown({ timeStamp: 80_100 })))).toBe(false);
  });

  it("Escape 也走同一判据（组合态下是取消候选，不是关闭）", () => {
    compositionEnd(90_000);
    expect(isImeComposing(keydown({ key: "Escape", isComposing: true, timeStamp: 90_100 }))).toBe(
      true,
    );
  });
});
