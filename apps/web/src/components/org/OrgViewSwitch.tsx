import { LayoutGrid, Network } from "lucide-react";
import type { OrgViewMode } from "./layout";

export function OrgViewSwitch({
  viewMode,
  onChange,
  className = "",
}: {
  viewMode: OrgViewMode;
  onChange: (mode: OrgViewMode) => void;
  className?: string;
}) {
  return (
    <div
      data-interactive="true"
      onPointerDown={(e) => e.stopPropagation()}
      role="tablist"
      aria-label="组织视图切换"
      className={`hw-segment shrink-0 ${className}`}
    >
      <button
        type="button"
        role="tab"
        aria-selected={viewMode === "graph"}
        onClick={() => onChange("graph")}
        title="紧凑组织架构图（中层下属纵向折叠，保留完整层级线条）"
        className={`hw-segment-item !px-2.5 !py-1 flex items-center gap-1 text-[11px] ${
          viewMode === "graph" ? "hw-segment-item-active" : ""
        }`}
      >
        <Network className="w-3.5 h-3.5" />
        <span>架构图</span>
      </button>
      <button
        type="button"
        role="tab"
        aria-selected={viewMode === "pods"}
        onClick={() => onChange("pods")}
        title="按部门小组卡片平铺查看"
        className={`hw-segment-item !px-2.5 !py-1 flex items-center gap-1 text-[11px] ${
          viewMode === "pods" ? "hw-segment-item-active" : ""
        }`}
      >
        <LayoutGrid className="w-3.5 h-3.5" />
        <span>分组</span>
      </button>
    </div>
  );
}
