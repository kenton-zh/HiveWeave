import { describe, expect, it } from "vitest";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MarkdownText } from "./MarkdownText";

/**
 * P2 代码块（2026-09-08）+ 表格溢出包装：围栏语言标签 + 复制按钮 + 表格滚动外框。
 * 安全基线不变（无 innerHTML 通道）；复制在 jsdom 无 clipboard 时静默回落。
 */

describe("MarkdownText 代码块与表格", () => {
  it("围栏代码渲染语言标签与复制按钮", () => {
    render(<MarkdownText content={"```python\nprint('hi')\n```"} />);
    expect(screen.getByText("python")).toBeTruthy();
    expect(screen.getByRole("button", { name: "复制" })).toBeTruthy();
  });

  it("无语言围栏回落 text 标签", () => {
    render(<MarkdownText content={"```\nplain\n```"} />);
    expect(screen.getByText("text")).toBeTruthy();
  });

  it("点击复制不崩（jsdom 无 clipboard → 静默回落）", () => {
    Object.defineProperty(navigator, "clipboard", { configurable: true, value: undefined });
    render(<MarkdownText content={"```js\nconst a = 1;\n```"} />);
    fireEvent.click(screen.getByRole("button", { name: "复制" }));
    expect(screen.getByRole("button", { name: "复制" })).toBeTruthy();
  });

  it("复制成功后按钮切至已复制态并标 data-copied", async () => {
    let copiedText = "";
    Object.defineProperty(navigator, "clipboard", {
      configurable: true,
      value: {
        writeText: (text: string) => {
          copiedText = text;
          return Promise.resolve();
        },
      },
    });
    render(<MarkdownText content={"```ts\nconst x = 42;\n```"} />);
    fireEvent.click(screen.getByRole("button", { name: "复制" }));
    expect(copiedText).toContain("const x = 42;");
    await waitFor(() => {
      const btn = screen.getByRole("button", { name: "已复制" });
      expect(btn.getAttribute("data-copied")).toBe("true");
    });
  });

  it("GFM 表格包裹在 .hw-md-table-wrap 横向滚动容器中", () => {
    const { container } = render(
      <MarkdownText content={"| 模块 | 耗时 |\n| --- | --- |\n| Chat | 12ms |"} />,
    );
    const wrap = container.querySelector(".hw-md-table-wrap");
    expect(wrap).not.toBeNull();
    expect(wrap!.querySelector("table")).not.toBeNull();
    expect(screen.getByText("Chat")).toBeTruthy();
    expect(screen.getByText("12ms")).toBeTruthy();
  });

  it("普通文本不渲染代码壳", () => {
    render(<MarkdownText content="hello world" />);
    expect(screen.queryByRole("button", { name: "复制" })).toBeNull();
  });
});
