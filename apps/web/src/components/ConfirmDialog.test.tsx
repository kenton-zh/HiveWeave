import { render, screen, fireEvent } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import ConfirmDialog from "./ConfirmDialog";

describe("ConfirmDialog（无障碍确认对话框）", () => {
  it("危险确认框声明 dialog/modal/describedby，默认聚焦「取消」防误触", () => {
    const onConfirm = vi.fn();
    const onCancel = vi.fn();
    render(
      <ConfirmDialog
        title="重启后端服务"
        message="进行中的请求会短暂中断，确定继续吗？"
        confirmLabel="确认重启"
        cancelLabel="取消"
        danger
        onConfirm={onConfirm}
        onCancel={onCancel}
      />,
    );

    const dialog = screen.getByRole("dialog", { name: "重启后端服务" });
    expect(dialog).toHaveAttribute("aria-modal", "true");
    const descId = dialog.getAttribute("aria-describedby");
    expect(descId).toBeTruthy();
    expect(document.getElementById(descId!)).toHaveTextContent("进行中的请求会短暂中断");

    // 危险确认默认聚焦取消按钮
    expect(screen.getByRole("button", { name: "取消" })).toHaveFocus();

    // Escape 触发取消
    fireEvent.keyDown(window, { key: "Escape" });
    expect(onCancel).toHaveBeenCalledTimes(1);
    expect(onConfirm).not.toHaveBeenCalled();
  });

  it("警告变体默认聚焦取消，点击确认触发 onConfirm", () => {
    const onConfirm = vi.fn();
    const onCancel = vi.fn();
    render(
      <ConfirmDialog
        title="切换项目"
        message="有成员正在运行中，确认切换吗？"
        confirmLabel="确认切换"
        cancelLabel="留在这里"
        variant="warning"
        onConfirm={onConfirm}
        onCancel={onCancel}
      />,
    );

    expect(screen.getByRole("button", { name: "留在这里" })).toHaveFocus();
    fireEvent.click(screen.getByRole("button", { name: "确认切换" }));
    expect(onConfirm).toHaveBeenCalledTimes(1);
  });

  it("常规 info 确认框默认聚焦确认按钮", () => {
    render(
      <ConfirmDialog
        title="提示"
        message="确认执行常规操作？"
        confirmLabel="继续"
        cancelLabel="取消"
        onConfirm={() => {}}
        onCancel={() => {}}
      />,
    );
    expect(screen.getByRole("button", { name: "继续" })).toHaveFocus();
  });
});
