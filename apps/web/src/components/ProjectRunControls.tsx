import { useState } from "react";
import { AlertCircle, Loader2 } from "lucide-react";
import { activateProject, deactivateProject, getProjects } from "../api";
import { useAppStore } from "../store";

/**
 * ProjectRunControls —— 项目「上班 / 下班」运行开关（UX-06 / 方案 §12.3）。
 *
 * 单一业务实现：顶栏与左栏挂载点共享同一份 store 数据源（projects[].isStarted）
 * 与同一组 API（activateProject / deactivateProject）。
 *
 * 文案以后台契约为准：
 * 下班 = is_started=0 先落库阻断新派发 + 协作式取消当前项目全部成员 + 停工作日时钟；
 * 失败时行内呈现 role="alert" 可重试提示，按钮保持可用，成功后自动清除。
 */
export default function ProjectRunControls({ className = "" }: { className?: string }) {
  const selectedProjectId = useAppStore((s) => s.selectedProjectId);
  const projects = useAppStore((s) => s.projects);
  const setProjects = useAppStore((s) => s.setProjects);
  const showToast = useAppStore((s) => s.showToast);
  const [pending, setPending] = useState(false);
  const [failed, setFailed] = useState(false);

  const currentProject = projects.find((p) => p.id === selectedProjectId);
  const isStarted = currentProject?.isStarted ?? false;

  // 无选中项目时本组件不渲染（顶栏与左栏挂载点都无需再判空）
  if (!selectedProjectId) return null;

  const handleToggle = async () => {
    if (pending) return; // 请求 pending 期间防重复提交
    setPending(true);
    try {
      if (isStarted) {
        await deactivateProject(selectedProjectId);
        showToast("已下班：项目全部成员已停止，暂停期间不再派发新任务", "info");
      } else {
        await activateProject(selectedProjectId);
        showToast("已上班：组织成员已启动，开始按计划推进工作", "info");
      }
      // 刷新项目列表以获取最新 isStarted 状态
      const list = await getProjects();
      setProjects(list);
      setFailed(false);
    } catch (err) {
      console.error("Toggle project start failed:", err);
      setFailed(true);
      showToast("上下班状态切换失败，请点击重试", "error");
    } finally {
      setPending(false);
    }
  };

  return (
    <div
      className={`flex items-center gap-2 min-w-0 ${className}`}
      data-testid="project-run-controls"
    >
      <button
        type="button"
        data-testid="project-run-toggle"
        onClick={handleToggle}
        disabled={pending}
        aria-pressed={isStarted}
        aria-busy={pending}
        aria-label={
          pending
            ? "正在切换项目运行状态"
            : isStarted
              ? "项目上班中，点击下班并停止成员"
              : "项目已下班，点击上班并启动成员"
        }
        className={`inline-flex items-center gap-2 h-8 text-xs font-medium px-3 rounded-full whitespace-nowrap shrink-0 transition-colors duration-gm-btn active:scale-[0.98] ${
          isStarted
            ? "bg-g-green-bg text-g-green border border-g-green/30 hover:border-g-green/50 shadow-gm-sm"
            : "bg-g-bg-soft text-g-fg-2 border border-g-border-strong hover:bg-g-bg-muted hover:text-g-fg"
        } disabled:opacity-60 disabled:cursor-not-allowed`}
        title={
          isStarted
            ? "点击下班：停止当前项目全部成员（进行中的工作将被取消），暂停期间不再派发新任务"
            : "点击上班：启动当前项目全部成员并恢复工作日时钟"
        }
      >
        {pending ? (
          <Loader2
            className="w-3.5 h-3.5 animate-spin shrink-0"
            aria-hidden="true"
          />
        ) : (
          <span className="relative flex w-2 h-2 shrink-0" aria-hidden="true">
            {isStarted && (
              <span className="absolute inline-flex h-full w-full rounded-full bg-g-green-vivid animate-ping-ring" />
            )}
            <span
              className={`relative inline-flex w-2 h-2 rounded-full ${
                isStarted ? "bg-g-green-vivid" : "bg-g-fg-4"
              }`}
            />
          </span>
        )}
        <span>{pending ? "处理中..." : isStarted ? "上班中" : "已下班"}</span>
      </button>
      {failed && !pending && (
        <span
          role="alert"
          data-testid="project-run-error"
          className="inline-flex items-center gap-1 text-[11px] font-medium text-g-red bg-g-red-bg border border-g-red/20 px-2 py-1 rounded-gmSm whitespace-nowrap shrink-0"
          title="上次上下班请求失败，项目状态未变更，可再次点击开关重试"
        >
          <AlertCircle className="w-3.5 h-3.5 shrink-0" aria-hidden="true" />
          上次操作失败，可重试
        </span>
      )}
    </div>
  );
}
