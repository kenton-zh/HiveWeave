import { useState } from "react";
import { render, screen, fireEvent } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { SegmentItem, SegmentTabList } from "./SegmentTabs";

function TabsHarness({ disableSecond = false }: { disableSecond?: boolean }) {
  const [active, setActive] = useState<"chat" | "detail" | "logs" | "goals">("chat");
  return (
    <div>
      <SegmentTabList ariaLabel="工作面板页签">
        <SegmentItem
          id="tab-chat"
          ariaControls="panel-main"
          active={active === "chat"}
          pillId="test-pill"
          onClick={() => setActive("chat")}
        >
          对话
        </SegmentItem>
        <SegmentItem
          id="tab-detail"
          ariaControls="panel-main"
          active={active === "detail"}
          disabled={disableSecond}
          pillId="test-pill"
          onClick={() => setActive("detail")}
        >
          详情
        </SegmentItem>
        <SegmentItem
          id="tab-logs"
          ariaControls="panel-main"
          active={active === "logs"}
          pillId="test-pill"
          onClick={() => setActive("logs")}
        >
          日志
        </SegmentItem>
        <SegmentItem
          id="tab-goals"
          ariaControls="panel-main"
          active={active === "goals"}
          pillId="test-pill"
          onClick={() => setActive("goals")}
        >
          目标
        </SegmentItem>
      </SegmentTabList>
      <div id="panel-main" role="tabpanel" aria-labelledby={`tab-${active}`}>
        当前视图：{active}
      </div>
    </div>
  );
}

describe("SegmentTabs（WAI-ARIA Tabs 语义与键盘导航）", () => {
  it("渲染 role=tablist / role=tab / aria-selected / roving tabIndex", () => {
    render(<TabsHarness />);
    const tablist = screen.getByRole("tablist", { name: "工作面板页签" });
    expect(tablist).toHaveAttribute("aria-orientation", "horizontal");

    const chat = screen.getByRole("tab", { name: "对话" });
    const detail = screen.getByRole("tab", { name: "详情" });
    const logs = screen.getByRole("tab", { name: "日志" });
    const goals = screen.getByRole("tab", { name: "目标" });

    expect(chat).toHaveAttribute("type", "button");
    expect(chat).toHaveAttribute("aria-selected", "true");
    expect(chat).toHaveAttribute("tabindex", "0");
    expect(chat).toHaveAttribute("aria-controls", "panel-main");

    expect(detail).toHaveAttribute("aria-selected", "false");
    expect(detail).toHaveAttribute("tabindex", "-1");
    expect(logs).toHaveAttribute("tabindex", "-1");
    expect(goals).toHaveAttribute("tabindex", "-1");
  });

  it("支持 ArrowRight / ArrowLeft 循环与 Home / End 跳转", () => {
    render(<TabsHarness />);
    const chat = screen.getByRole("tab", { name: "对话" });
    const detail = screen.getByRole("tab", { name: "详情" });
    const goals = screen.getByRole("tab", { name: "目标" });

    chat.focus();
    // ArrowRight → 详情
    fireEvent.keyDown(chat, { key: "ArrowRight" });
    expect(detail).toHaveFocus();
    expect(detail).toHaveAttribute("aria-selected", "true");
    expect(detail).toHaveAttribute("tabindex", "0");
    expect(chat).toHaveAttribute("tabindex", "-1");
    expect(screen.getByRole("tabpanel")).toHaveTextContent("当前视图：detail");

    // End → 目标
    fireEvent.keyDown(detail, { key: "End" });
    expect(goals).toHaveFocus();
    expect(goals).toHaveAttribute("aria-selected", "true");

    // ArrowRight 从末项循环回首项 对话
    fireEvent.keyDown(goals, { key: "ArrowRight" });
    expect(chat).toHaveFocus();
    expect(chat).toHaveAttribute("aria-selected", "true");

    // ArrowLeft 从首项循环回末项 目标
    fireEvent.keyDown(chat, { key: "ArrowLeft" });
    expect(goals).toHaveFocus();
    expect(goals).toHaveAttribute("aria-selected", "true");

    // Home → 对话
    fireEvent.keyDown(goals, { key: "Home" });
    expect(chat).toHaveFocus();
    expect(chat).toHaveAttribute("aria-selected", "true");
  });

  it("方向键自动跳过 disabled 页签", () => {
    render(<TabsHarness disableSecond />);
    const chat = screen.getByRole("tab", { name: "对话" });
    const logs = screen.getByRole("tab", { name: "日志" });

    chat.focus();
    fireEvent.keyDown(chat, { key: "ArrowRight" });
    expect(logs).toHaveFocus();
    expect(logs).toHaveAttribute("aria-selected", "true");
  });
});
