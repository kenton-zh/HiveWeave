import js from "@eslint/js";
import globals from "globals";
import reactHooks from "eslint-plugin-react-hooks";
import reactRefresh from "eslint-plugin-react-refresh";
import tseslint from "typescript-eslint";
import { hiveweavePlugin } from "./eslint-rules/hiveweave.js";

export default tseslint.config(
  {
    ignores: [
      "dist/**",
      "node_modules/**",
      "electron/**",
      "scripts/**",
      "public/**",
      "test-screenshots/**",
    ],
  },
  js.configs.recommended,
  ...tseslint.configs.recommended,
  {
    files: ["src/**/*.{ts,tsx}"],
    languageOptions: {
      ecmaVersion: 2022,
      globals: globals.browser,
      parserOptions: {
        projectService: true,
        tsconfigRootDir: import.meta.dirname,
      },
    },
    plugins: {
      "react-hooks": reactHooks,
      "react-refresh": reactRefresh,
      hiveweave: hiveweavePlugin,
    },
    rules: {
      // ── React Hooks（防 083e81b / f54169a 死循环与闭包陈旧）─────────
      "react-hooks/rules-of-hooks": "error",
      "react-hooks/exhaustive-deps": "warn",

      // ── Type-aware bug rules（防 12e68e6 / 悬空 Promise）───────────
      "@typescript-eslint/unbound-method": ["error", { ignoreStatic: true }],
      "@typescript-eslint/no-floating-promises": "error",
      "@typescript-eslint/no-misused-promises": [
        "error",
        { checksVoidReturn: { attributes: false } },
      ],
      "@typescript-eslint/no-unused-vars": [
        "error",
        {
          argsIgnorePattern: "^_",
          varsIgnorePattern: "^_",
          caughtErrorsIgnorePattern: "^_",
        },
      ],
      // 存量代码里渐进消除 any，不让风格告警淹没真 bug
      "@typescript-eslint/no-explicit-any": "off",

      // ── 通用 bug 规则 ─────────────────────────────────────────────
      "no-alert": "error", // 502aeb2: 禁 window.confirm/alert/prompt，改用 ConfirmDialog
      eqeqeq: ["error", "smart"],
      "no-constant-binary-expression": "error",
      "no-self-compare": "error",
      "no-unreachable-loop": "error",
      "no-empty": ["error", { allowEmptyCatch: false }],

      // ── HiveWeave 历史回归定制 AST 规则 ────────────────────────────
      "hiveweave/ime-enter-guard": "error",
      "hiveweave/no-invalid-tailwind-spacing": "error",
      "hiveweave/no-unbound-phoenix-method": "error",
      "hiveweave/no-low-contrast-text": "error",
    },
  },
  {
    // 测试文件豁免部分规则（mock 回调与测试脚手架）
    files: ["src/**/*.test.{ts,tsx}", "src/test-setup.ts"],
    rules: {
      "@typescript-eslint/unbound-method": "off",
      "@typescript-eslint/no-floating-promises": "off",
      "no-empty": "off",
      "hiveweave/ime-enter-guard": "off",
    },
  },
);
