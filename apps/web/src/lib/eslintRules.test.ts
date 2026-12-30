// Positive & negative control tests for custom HiveWeave ESLint AST rules.
// Proves every rule actually catches the historical regression it guards against
// and does not false-positive on valid code.

import { describe, expect, it } from "vitest";
import { Linter } from "eslint";
import tseslint from "typescript-eslint";
// @ts-expect-error -- plain ESM rule module outside TS rootDir
import { hiveweavePlugin } from "../../eslint-rules/hiveweave.js";

function lintCode(code: string, ruleName: string) {
  const linter = new Linter({ configType: "flat" });
  return linter.verify(
    code,
    [
      {
        files: ["**/*.tsx", "**/*.ts"],
        languageOptions: {
          parser: tseslint.parser,
          parserOptions: { ecmaFeatures: { jsx: true } },
        },
        plugins: { hiveweave: hiveweavePlugin },
        rules: { [`hiveweave/${ruleName}`]: "error" },
      },
    ],
    "test.tsx",
  );
}

describe("custom HiveWeave ESLint rules", () => {
  it("ime-enter-guard catches unguarded Enter on <input> / <textarea> (a82b811)", () => {
    const badInput = `
      const C = () => (
        <input onKeyDown={(e) => { if (e.key === "Enter") submit(); }} />
      );
    `;
    const badTextarea = `
      const C = () => (
        <textarea onKeyDown={(e) => { if (e.key === "Enter") send(); }} />
      );
    `;
    expect(lintCode(badInput, "ime-enter-guard")).toHaveLength(1);
    expect(lintCode(badTextarea, "ime-enter-guard")).toHaveLength(1);

    const goodIme = `
      const C = () => (
        <input onKeyDown={(e) => { if (isImeComposing(e)) return; if (e.key === "Enter") submit(); }} />
      );
    `;
    const goodNative = `
      const C = () => (
        <input onKeyDown={(e) => { if (e.nativeEvent.isComposing) return; if (e.key === "Enter") submit(); }} />
      );
    `;
    const goodButton = `
      const C = () => (
        <button onKeyDown={(e) => { if (e.key === "Enter") click(); }} />
      );
    `;
    expect(lintCode(goodIme, "ime-enter-guard")).toHaveLength(0);
    expect(lintCode(goodNative, "ime-enter-guard")).toHaveLength(0);
    expect(lintCode(goodButton, "ime-enter-guard")).toHaveLength(0);
  });

  it("no-invalid-tailwind-spacing catches w-4.5 / h-4.5 (6b5e8b5) and allows valid scale", () => {
    const bad = `const C = () => <svg className="w-4.5 h-4.5 text-g-blue" />;`;
    const badTpl = "const C = () => <div className={`p-5.5 ${x}`} />;";
    expect(lintCode(bad, "no-invalid-tailwind-spacing")).toHaveLength(2);
    expect(lintCode(badTpl, "no-invalid-tailwind-spacing")).toHaveLength(1);

    const good = `const C = () => <svg className="w-3.5 h-2.5 p-0.5 gap-1.5 w-[18px] opacity-4.5" />;`;
    expect(lintCode(good, "no-invalid-tailwind-spacing")).toHaveLength(0);
  });

  it("no-unbound-phoenix-method catches detached channel.off / destructuring (12e68e6)", () => {
    const badDestructure = `const { off } = channel;`;
    const badAssign = `const off = agentChannel.off;`;
    expect(lintCode(badDestructure, "no-unbound-phoenix-method")).toHaveLength(1);
    expect(lintCode(badAssign, "no-unbound-phoenix-method")).toHaveLength(1);

    const goodCall = `channel.off("event", ref);`;
    const goodBind = `const off = channel.off.bind(channel);`;
    expect(lintCode(goodCall, "no-unbound-phoenix-method")).toHaveLength(0);
    expect(lintCode(goodBind, "no-unbound-phoenix-method")).toHaveLength(0);
  });

  it("no-low-contrast-text catches text-g-fg-*/NN and text-g-*-vivid (47e11ba) and allows solid tokens", () => {
    const bad = `const C = () => <span className="text-g-fg-3/70 text-g-red-vivid" />;`;
    expect(lintCode(bad, "no-low-contrast-text")).toHaveLength(2);

    const good = `const C = () => <span className="text-g-fg-3 text-g-red text-g-win-header-fg/70" />;`;
    expect(lintCode(good, "no-low-contrast-text")).toHaveLength(0);
  });
});
