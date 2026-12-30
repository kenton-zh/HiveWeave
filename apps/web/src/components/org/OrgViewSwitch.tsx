import { LayoutGrid, Network } from "lucide-react";
import { useRef, type KeyboardEvent } from "react";
import type { OrgViewMode } from "./layout";

const VIEW_TABS: Array<{
  mode: OrgViewMode;
  label: string;
  title: string;
  icon: "network" | "grid";
}> = [
  {
    mode: "graph",
    label: "架构图",
    title: "紧凑组织架构图（中层下属纵向折叠，保留完整层级线条）",
    icon: "network",
  },
  {
    mode: "pods",
    label: "分组",
    title: "按部门小组卡片平铺查看",
    icon: "grid",
  },
];

export const ORG_VIEW_TAB_IDS: Record<OrgViewMode, string> = {
  graph: "org-view-tab-graph",
  pods: "org-view-tab-pods",
};

export const ORG_VIEW_PANEL_IDS: Record<OrgViewMode, string> = {
  graph: "org-view-panel-graph",
  pods: "org-view-panel-pods",
};

export function OrgViewSwitch({
  viewMode,
  onChange,
  className = "",
}: {
  viewMode: OrgViewMode;
  onChange: (mode: OrgViewMode) => void;
  className?: string;
}) {
  const tabRefs = useRef<Record<OrgViewMode, HTMLButtonElement | null>>({
    graph: null,
    pods: null,
  });

  const handleKeyDown = (e: KeyboardEvent<HTMLButtonElement>, currentIdx: number) => {
    let nextIdx: number | null = null;
    if (e.key === "ArrowRight") {
      nextIdx = (currentIdx + 1) % VIEW_TABS.length;
    } else if (e.key === "ArrowLeft") {
      nextIdx = (currentIdx - 1 + VIEW_TABS.length) % VIEW_TABS.length;
    } else if (e.key === "Home") {
      nextIdx = 0;
    } else if (e.key === "End") {
      nextIdx = VIEW_TABS.length - 1;
    }
    if (nextIdx === null) return;
    e.preventDefault();
    const nextMode = VIEW_TABS[nextIdx].mode;
    onChange(nextMode);
    // Focus immediately if still mounted, or after next view renders if switching view host
    requestAnimationFrame(() => {
      const target =
        tabRefs.current[nextMode] ??
        (document.getElementById(ORG_VIEW_TAB_IDS[nextMode]) as HTMLButtonElement | null);
      target?.focus();
    });
  };

  return (
    <div
      data-interactive="true"
      onPointerDown={(e) => e.stopPropagation()}
      role="tablist"
      aria-label="组织视图切换"
      className={`hw-segment shrink-0 ${className}`}
    >
      {VIEW_TABS.map((tab, idx) => {
        const selected = viewMode === tab.mode;
        return (
          <button
            key={tab.mode}
            ref={(el) => {
              tabRefs.current[tab.mode] = el;
            }}
            id={ORG_VIEW_TAB_IDS[tab.mode]}
            type="button"
            role="tab"
            aria-selected={selected}
            aria-controls={ORG_VIEW_PANEL_IDS[tab.mode]}
            tabIndex={selected ? 0 : -1}
            onClick={() => onChange(tab.mode)}
            onKeyDown={(e) => handleKeyDown(e, idx)}
            title={tab.title}
            className={`hw-segment-item !px-2.5 !py-1 flex items-center gap-1 text-[11px] whitespace-nowrap duration-gm-tab ${
              selected ? "hw-segment-item-active" : ""
            }`}
          >
            {tab.icon === "network" ? (
              <Network className="w-3.5 h-3.5 shrink-0" aria-hidden="true" />
            ) : (
              <LayoutGrid className="w-3.5 h-3.5 shrink-0" aria-hidden="true" />
            )}
            <span>{tab.label}</span>
          </button>
        );
      })}
    </div>
  );
}
