import { createRef } from "react";
import { describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "@testing-library/react";
import { ChatComposer } from "./ChatComposer";

function renderComposer(over: Partial<React.ComponentProps<typeof ChatComposer>> = {}) {
  const props: React.ComponentProps<typeof ChatComposer> = {
    projectId: "p1",
    agentId: "agent-1",
    agentName: "架构师",
    input: "",
    onInputChange: vi.fn(),
    images: [],
    onRemoveImage: vi.fn(),
    onFileInput: vi.fn(),
    onPaste: vi.fn(),
    onKeyDown: vi.fn(),
    onCompositionStart: vi.fn(),
    onCompositionEnd: vi.fn(),
    fileInputRef: createRef<HTMLInputElement>(),
    textareaRef: createRef<HTMLTextAreaElement>(),
    isStreaming: false,
    isAgentProcessing: false,
    stopPhase: "none",
    onSend: vi.fn(),
    onInsert: vi.fn(),
    onStop: vi.fn(),
    onRetryQueued: vi.fn(),
    onCancelQueued: vi.fn(),
    reloadLostNotice: false,
    ...over,
  };
  return { ...render(<ChatComposer {...props} />), props };
}

describe("ChatComposer 可访问性与发送态交互", () => {
  it("输入框带关联 label、图片按钮带 aria-label、键盘提示可见", () => {
    renderComposer();
    expect(screen.getByLabelText("向 架构师 发送消息")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "添加图片" })).toBeInTheDocument();
    expect(screen.getByText("Enter")).toBeInTheDocument();
    expect(screen.getByText("Shift+Enter")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "发送" })).toBeDisabled();
  });

  it("图片预览条展示数量与可访问移除按钮", () => {
    const onRemoveImage = vi.fn();
    renderComposer({
      images: ["data:image/png;base64,AAA", "data:image/png;base64,BBB"],
      onRemoveImage,
    });
    expect(screen.getByText("2/5 张图片")).toBeInTheDocument();
    const removeBtn = screen.getByRole("button", { name: "移除图片 1" });
    fireEvent.click(removeBtn);
    expect(onRemoveImage).toHaveBeenCalledWith(0);
    // 有图片即允许发送
    expect(screen.getByRole("button", { name: "发送" })).not.toBeDisabled();
  });

  it("忙线态显示插话 + 加入队列 + 可点击停止本轮", () => {
    const onInsert = vi.fn();
    const onSend = vi.fn();
    const onStop = vi.fn();
    renderComposer({
      input: "补充一点需求",
      isStreaming: true,
      onInsert,
      onSend,
      onStop,
    });
    fireEvent.click(screen.getByRole("button", { name: "插话" }));
    expect(onInsert).toHaveBeenCalledTimes(1);
    fireEvent.click(screen.getByRole("button", { name: "加入队列" }));
    expect(onSend).toHaveBeenCalledTimes(1);
    const stopBtn = screen.getByTestId("stop-button");
    expect(stopBtn).not.toBeDisabled();
    fireEvent.click(stopBtn);
    expect(onStop).toHaveBeenCalledTimes(1);
  });
});
