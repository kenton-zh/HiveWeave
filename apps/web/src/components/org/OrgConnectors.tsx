import type { LayoutNode } from "./layout";

/**
 * Orthogonal rounded connectors for Hybrid Compact Org Graph.
 * - Supports alive per-branch highlighting (error / active / selected / spotlight dimmed).
 * - When `parent.stackedChildren` is true, draws a crisp left vertical trunk with
 *   smooth rounded L-branches into each leaf's left edge.
 * - Otherwise draws symmetric top-down trunk + horizontal branches.
 */
export function OrgConnectors({
  parent,
  children,
  nodeH,
  strokeWidth,
  getEdgeTone,
  dimmed,
}: {
  parent: LayoutNode;
  children: LayoutNode[];
  nodeH: number;
  strokeWidth: number;
  getEdgeTone?: (childId: string) => "error" | "selected" | "active" | "normal";
  dimmed?: boolean;
}) {
  if (!children.length) return null;

  const baseColor = "#cfd5e2";
  const toneColor = (tone: "error" | "selected" | "active" | "normal") => {
    if (tone === "error") return "#e5484d";
    if (tone === "selected") return "#6366f1";
    if (tone === "active") return "#22a06b";
    return baseColor;
  };
  const groupOpacity = dimmed ? 0.25 : 1;

  // Vertical-stack connector (manager -> stacked leaf column)
  if (parent.stackedChildren) {
    const trunkX = parent.x + 10;
    const startY = parent.y + nodeH;
    const lastChild = children[children.length - 1];
    const lastMidY = lastChild.y + nodeH / 2;
    const horizSpan = Math.max(2, lastChild.x - trunkX);
    const r = Math.min(7, horizSpan * 0.75, nodeH * 0.25);

    const mainPath =
      `M ${trunkX} ${startY} L ${trunkX} ${lastMidY - r}` +
      ` A ${r} ${r} 0 0 0 ${trunkX + r} ${lastMidY}` +
      ` L ${lastChild.x} ${lastMidY}`;

    const baseBranches = children.slice(0, -1).map((c) => {
      const cy = c.y + nodeH / 2;
      const span = Math.max(2, c.x - trunkX);
      const cr = Math.min(7, span * 0.75, nodeH * 0.25);
      const d =
        `M ${trunkX} ${cy - cr}` +
        ` A ${cr} ${cr} 0 0 0 ${trunkX + cr} ${cy}` +
        ` L ${c.x} ${cy}`;
      return (
        <path
          key={c.id}
          d={d}
          fill="none"
          stroke={baseColor}
          strokeWidth={strokeWidth}
          strokeLinecap="round"
          strokeLinejoin="round"
        />
      );
    });

    // Highlight overlays for active / selected / error children
    const highlights = getEdgeTone
      ? children.map((c) => {
          const tone = getEdgeTone(c.id);
          if (tone === "normal") return null;
          const cy = c.y + nodeH / 2;
          const span = Math.max(2, c.x - trunkX);
          const cr = Math.min(7, span * 0.75, nodeH * 0.25);
          const d =
            `M ${trunkX} ${startY} L ${trunkX} ${cy - cr}` +
            ` A ${cr} ${cr} 0 0 0 ${trunkX + cr} ${cy}` +
            ` L ${c.x} ${cy}`;
          return (
            <path
              key={`hi-${c.id}`}
              d={d}
              fill="none"
              stroke={toneColor(tone)}
              strokeOpacity={tone === "active" ? 0.55 : 0.8}
              strokeWidth={strokeWidth + 0.35}
              strokeLinecap="round"
              strokeLinejoin="round"
            />
          );
        })
      : null;

    return (
      <svg
        className="absolute inset-0 pointer-events-none transition-opacity duration-200"
        style={{ overflow: "visible", opacity: groupOpacity }}
      >
        <path
          d={mainPath}
          fill="none"
          stroke={baseColor}
          strokeWidth={strokeWidth}
          strokeLinecap="round"
          strokeLinejoin="round"
        />
        {baseBranches}
        {highlights}
      </svg>
    );
  }

  // Classic horizontal sibling connectors
  const px = parent.x + parent.w / 2;
  const py = parent.y + nodeH;
  const childY = children[0].y;
  const midY = py + (childY - py) * 0.5;
  const r = Math.min(9, (childY - py) * 0.28);

  if (children.length === 1) {
    const c = children[0];
    const cx = c.x + c.w / 2;
    const tone = getEdgeTone ? getEdgeTone(c.id) : "normal";
    const stroke = toneColor(tone);
    const strokeOpacity = tone === "active" ? 0.65 : tone === "normal" ? 1 : 0.85;

    if (Math.abs(cx - px) < 0.5) {
      return (
        <svg
          className="absolute inset-0 pointer-events-none transition-opacity duration-200"
          style={{ overflow: "visible", opacity: groupOpacity }}
        >
          <line
            x1={px}
            y1={py}
            x2={cx}
            y2={childY}
            stroke={stroke}
            strokeOpacity={strokeOpacity}
            strokeWidth={tone === "normal" ? strokeWidth : strokeWidth + 0.3}
            strokeLinecap="round"
          />
        </svg>
      );
    }
    const horiz = Math.abs(cx - px);
    const cr = Math.min(r, horiz / 2);
    const dir = cx > px ? 1 : -1;
    const sweep = cx > px ? 1 : 0;
    const d =
      `M ${px} ${py} L ${px} ${midY - cr}` +
      ` A ${cr} ${cr} 0 0 ${sweep} ${px + dir * cr} ${midY}` +
      ` L ${cx - dir * cr} ${midY}` +
      ` A ${cr} ${cr} 0 0 ${sweep} ${cx} ${midY + cr}` +
      ` L ${cx} ${childY}`;
    return (
      <svg
        className="absolute inset-0 pointer-events-none transition-opacity duration-200"
        style={{ overflow: "visible", opacity: groupOpacity }}
      >
        <path
          d={d}
          fill="none"
          stroke={stroke}
          strokeOpacity={strokeOpacity}
          strokeWidth={tone === "normal" ? strokeWidth : strokeWidth + 0.3}
          strokeLinejoin="round"
          strokeLinecap="round"
        />
      </svg>
    );
  }

  const xs = children.map((c) => c.x + c.w / 2);
  const x0 = xs[0];
  const xn = xs[xs.length - 1];
  const cr = Math.min(r, (xn - x0) / (children.length * 2));

  const trunk =
    `M ${px} ${py} L ${px} ${midY - cr}` +
    ` A ${cr} ${cr} 0 0 1 ${px + cr} ${midY}` +
    ` L ${x0 + cr} ${midY}` +
    ` A ${cr} ${cr} 0 0 0 ${x0} ${midY + cr}` +
    ` L ${x0} ${childY}`;

  let branch = `M ${x0 + cr} ${midY}`;
  if (children.length === 2) {
    branch += ` L ${xn - cr} ${midY}`;
  } else {
    for (let i = 1; i < children.length - 1; i++) {
      branch += ` L ${xs[i]} ${midY}`;
    }
    branch += ` L ${xn - cr} ${midY}`;
  }
  branch += ` A ${cr} ${cr} 0 0 1 ${xn} ${midY + cr} L ${xn} ${childY}`;

  const drops = children.slice(1, -1).map((c, i) => {
    const cx = xs[i + 1];
    return (
      <line
        key={c.id}
        x1={cx}
        y1={midY}
        x2={cx}
        y2={childY}
        stroke={baseColor}
        strokeWidth={strokeWidth}
      />
    );
  });

  // Per-branch drop highlights for selected/error leads
  const dropHighlights = getEdgeTone
    ? children.map((c, i) => {
        const tone = getEdgeTone(c.id);
        if (tone !== "selected" && tone !== "error") return null;
        const cx = xs[i];
        return (
          <line
            key={`hi-drop-${c.id}`}
            x1={cx}
            y1={midY}
            x2={cx}
            y2={childY}
            stroke={toneColor(tone)}
            strokeOpacity={0.75}
            strokeWidth={strokeWidth + 0.35}
            strokeLinecap="round"
          />
        );
      })
    : null;

  return (
    <svg
      className="absolute inset-0 pointer-events-none transition-opacity duration-200"
      style={{ overflow: "visible", opacity: groupOpacity }}
    >
      <path
        d={trunk}
        fill="none"
        stroke={baseColor}
        strokeWidth={strokeWidth}
        strokeLinecap="round"
        strokeLinejoin="round"
      />
      <path
        d={branch}
        fill="none"
        stroke={baseColor}
        strokeWidth={strokeWidth}
        strokeLinecap="round"
        strokeLinejoin="round"
      />
      {drops}
      {dropHighlights}
    </svg>
  );
}
