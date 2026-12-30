import { useRef, useState } from "react";
import { render, screen, fireEvent } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import Modal from "./Modal";

describe("Modal 原语（无障碍 + 焦点管理 + 叠加语义）", () => {
  it("渲染 dialog 语义与 aria-describedby，Escape 关闭", () => {
    const onClose = vi.fn();
    render(
      <Modal labelledBy="m-title" describedBy="m-desc" onClose={onClose}>
        <h2 id="m-title">测试弹窗</h2>
        <p id="m-desc">弹窗说明正文</p>
        <button type="button">确定</button>
      </Modal>,
    );
    const dialog = screen.getByRole("dialog", { name: "测试弹窗" });
    expect(dialog).toHaveAttribute("aria-modal", "true");
    expect(dialog).toHaveAttribute("aria-describedby", "m-desc");
    fireEvent.keyDown(window, { key: "Escape" });
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it("多弹窗叠加时仅最上层响应 Escape", () => {
    const closeA = vi.fn();
    const closeB = vi.fn();
    render(
      <Modal ariaLabel="A" onClose={closeA}>
        <button type="button">a</button>
      </Modal>,
    );
    render(
      <Modal ariaLabel="B" onClose={closeB}>
        <button type="button">b</button>
      </Modal>,
    );
    fireEvent.keyDown(window, { key: "Escape" });
    expect(closeB).toHaveBeenCalledTimes(1);
    expect(closeA).not.toHaveBeenCalled();
  });

  it("点遮罩关闭，点面板或从面板拖到遮罩不关闭", () => {
    const onClose = vi.fn();
    render(
      <Modal ariaLabel="C" onClose={onClose}>
        <button type="button">c</button>
      </Modal>,
    );
    const panel = screen.getByRole("dialog", { name: "C" });
    const overlay = panel.parentElement as HTMLElement;

    // 点面板不关闭
    fireEvent.mouseDown(panel);
    fireEvent.click(panel);
    expect(onClose).not.toHaveBeenCalled();

    // 在面板内按下、拖到遮罩上松开也不误关
    fireEvent.mouseDown(panel);
    fireEvent.click(overlay);
    expect(onClose).not.toHaveBeenCalled();

    // 在遮罩按下并点击关闭
    fireEvent.mouseDown(overlay);
    fireEvent.click(overlay);
    expect(onClose).toHaveBeenCalledTimes(1);

    // 无前置 mouseDown 的直接合成点击遮罩同样关闭
    fireEvent.click(overlay);
    expect(onClose).toHaveBeenCalledTimes(2);
  });

  it("挂载后聚焦首个元素，Tab / Shift+Tab 在弹窗内循环", () => {
    render(
      <Modal ariaLabel="D">
        <button type="button">首要</button>
        <button type="button">次要</button>
      </Modal>,
    );
    const first = screen.getByRole("button", { name: "首要" });
    const last = screen.getByRole("button", { name: "次要" });
    expect(first).toHaveFocus();

    // Shift+Tab 从首项循环到末项
    fireEvent.keyDown(window, { key: "Tab", shiftKey: true });
    expect(last).toHaveFocus();

    // Tab 从末项循环回首项
    fireEvent.keyDown(window, { key: "Tab" });
    expect(first).toHaveFocus();
  });

  it("支持 initialFocusRef 与关闭时焦点还原（含 returnFocusRef 兜底）", () => {
    function Harness() {
      const [open, setOpen] = useState(false);
      const [menuOpen, setMenuOpen] = useState(false);
      const triggerRef = useRef<HTMLButtonElement>(null);
      const cancelRef = useRef<HTMLButtonElement>(null);
      return (
        <div>
          <button ref={triggerRef} type="button" onClick={() => setMenuOpen(true)}>
            打开菜单
          </button>
          {menuOpen && (
            <button
              type="button"
              onClick={() => {
                setMenuOpen(false);
                setOpen(true);
              }}
            >
              菜单项触发弹窗
            </button>
          )}
          {open && (
            <Modal
              ariaLabel="带焦点管理"
              initialFocusRef={cancelRef}
              returnFocusRef={triggerRef}
              onClose={() => setOpen(false)}
            >
              <button type="button">危险确认</button>
              <button ref={cancelRef} type="button" onClick={() => setOpen(false)}>
                取消
              </button>
            </Modal>
          )}
        </div>
      );
    }

    render(<Harness />);
    const trigger = screen.getByRole("button", { name: "打开菜单" });
    fireEvent.click(trigger);

    const menuItem = screen.getByRole("button", { name: "菜单项触发弹窗" });
    menuItem.focus();
    fireEvent.click(menuItem);

    // 初始焦点落在 initialFocusRef 指定的「取消」按钮上
    expect(screen.getByRole("button", { name: "取消" })).toHaveFocus();

    // 关闭后由于菜单项已卸载，焦点应回落到 returnFocusRef（原菜单触发按钮）
    fireEvent.keyDown(window, { key: "Escape" });
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(trigger).toHaveFocus();
  });
});
