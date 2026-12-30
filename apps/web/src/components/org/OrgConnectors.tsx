import type { LayoutNode } from "./layout";

export type ConnectorTone = "error" | "selected" | "active" | "normal";

const TONE_PRIORITY: Record<ConnectorTone, number> = {
  normal: 0,
  active: 1,
  selected: 2,
  error: 3,
};

const BASE_STROKE = "#bfc7d8";

function toneColor(tone: ConnectorTone): string {
  if (tone === "error") return "#c0272d"; // g-red
  if (tone === "selected") return "#4f46e5"; // g-blue
  if (tone === "active") return "#0f7a3d"; // g-green
  return BASE_STROKE;
}

/**
 * Build a smooth rounded orthogonal SVG path from parent bottom-center `(px, py)`
 * down to `midY`, horizontally to `cx`, and down into child top-center `(cx, childY)`.
 * Arc sweep flags are strictly computed from turn direction (SVG screen coords: +Y down).
 */
function buildOrthogonalPath(
  px: number,
  py: number,
  cx: number,
  childY: number,
  midY: number,
  r: number,
): string {
  const dx = cx - px;
  if (Math.abs(dx) < 0.5) {
    return `M ${px} ${py} L ${cx} ${childY}`;
  }
  const dir = dx > 0 ? 1 : -1;
  const cr = Math.max(
    0,
    Math.min(r, Math.abs(dx) / 2, (midY - py) / 2, (childY - midY) / 2),
  );
  // Down (0,+1) -> Right (+1,0): CCW (0); Down -> Left (-1,0): CW (1)
  const sweep1 = dir > 0 ? 0 : 1;
  // Right (+1,0) -> Down (0,+1): CW (1); Left (-1,0) -> Down: CCW (0)
  const sweep2 = dir > 0 ? 1 : 0;

  return (
    `M ${px} ${py} L ${px} ${midY - cr}` +
    ` A ${cr} ${cr} 0 0 ${sweep1} ${px + dir * cr} ${midY}` +
    ` L ${cx - dir * cr} ${midY}` +
    ` A ${cr} ${cr} 0 0 ${sweep2} ${cx} ${midY + cr}` +
    ` L ${cx} ${childY}`
  );
}

/**
 * Orthogonal rounded connectors for Hybrid Compact Org Graph.
 * - Supports alive per-branch highlighting (error / selected reporting chain / active / dimmed).
 * - When `parent.stackedChildren` is true, draws a crisp left vertical trunk with
 *   smooth rounded L-branches into each leaf's left edge.
 * - Otherwise draws a symmetric top-down trunk + horizontal bus + continuous highlighted paths.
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
  getEdgeTone?: (childId: string) => ConnectorTone;
  dimmed?: boolean;
}) {
  if (!children.length) return null;

  const groupOpacity = dimmed ? 0.22 : 1;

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
          stroke={BASE_STROKE}
          strokeWidth={strokeWidth}
          strokeLinecap="round"
          strokeLinejoin="round"
        />
      );
    });

    const rankedHighlights = getEdgeTone
      ? children
          .map((c) => ({ child: c, tone: getEdgeTone(c.id) }))
          .filter((item) => item.tone !== "normal")
          .sort((a, b) => TONE_PRIORITY[a.tone] - TONE_PRIORITY[b.tone])
      : [];

    return (
      <svg
        aria-hidden="true"
        className="absolute inset-0 pointer-events-none transition-opacity duration-gm-panel"
        style={{ overflow: "visible", opacity: groupOpacity }}
      >
        <path
          d={mainPath}
          fill="none"
          stroke={BASE_STROKE}
          strokeWidth={strokeWidth}
          strokeLinecap="round"
          strokeLinejoin="round"
        />
        {baseBranches}
        {rankedHighlights.map(({ child: c, tone }) => {
          const cy = c.y + nodeH / 2;
          const span = Math.max(2, c.x - trunkX);
          const cr = Math.min(7, span * 0.75, nodeH * 0.25);
          const d =
            `M ${trunkX} ${startY} L ${trunkX} ${cy - cr}` +
            ` A ${cr} ${cr} 0 0 0 ${trunkX + cr} ${cy}` +
            ` L ${c.x} ${cy}`;
          const color = toneColor(tone);
          const isEmphasis = tone === "selected" || tone === "error";
          return (
            <g key={`hi-${c.id}`}>
              <path
                d={d}
                fill="none"
                stroke={color}
                strokeOpacity={tone === "active" ? 0.65 : 0.92}
                strokeWidth={isEmphasis ? strokeWidth + 0.65 : strokeWidth + 0.35}
                strokeLinecap="round"
                strokeLinejoin="round"
              />
              {isEmphasis && (
                <circle
                  cx={c.x}
                  cy={cy}
                  r={2.5}
                  fill={color}
                />
              )}
            </g>
          );
        })}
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
    const color = toneColor(tone);
    const isEmphasis = tone === "selected" || tone === "error";
    const strokeOpacity = tone === "active" ? 0.7 : tone === "normal" ? 1 : 0.92;
    const d = buildOrthogonalPath(px, py, cx, childY, midY, r);

    return (
      <svg
        aria-hidden="true"
        className="absolute inset-0 pointer-events-none transition-opacity duration-gm-panel"
        style={{ overflow: "visible", opacity: groupOpacity }}
      >
        <path
          d={d}
          fill="none"
          stroke={color}
          strokeOpacity={strokeOpacity}
          strokeWidth={isEmphasis ? strokeWidth + 0.65 : tone === "active" ? strokeWidth + 0.35 : strokeWidth}
          strokeLinejoin="round"
          strokeLinecap="round"
        />
        {isEmphasis && <circle cx={cx} cy={childY} r={2.5} fill={color} />}
      </svg>
    );
  }

  const xs = children.map((c) => c.x + c.w / 2);
  const x0 = xs[0];
  const xn = xs[xs.length - 1];
  const cr = Math.max(
    0,
    Math.min(r, (xn - x0) / (children.length * 2), (childY - midY) / 2),
  );

  // Outer bus from leftmost drop up to horizontal rail and down to rightmost drop
  const busPath =
    `M ${x0} ${childY} L ${x0} ${midY + cr}` +
    ` A ${cr} ${cr} 0 0 1 ${x0 + cr} ${midY}` +
    ` L ${xn - cr} ${midY}` +
    ` A ${cr} ${cr} 0 0 1 ${xn} ${midY + cr}` +
    ` L ${xn} ${childY}`;

  const drops = children.slice(1, -1).map((c, i) => {
    const cx = xs[i + 1];
    return (
      <line
        key={c.id}
        x1={cx}
        y1={midY}
        x2={cx}
        y2={childY}
        stroke={BASE_STROKE}
        strokeWidth={strokeWidth}
        strokeLinecap="round"
      />
    );
  });

  // Full parent-to-child highlighted paths (sorted so error > selected > active)
  const rankedHighlights = getEdgeTone
    ? children
        .map((c, idx) => ({ child: c, cx: xs[idx], tone: getEdgeTone(c.id) }))
        .filter((item) => item.tone !== "normal")
        .sort((a, b) => TONE_PRIORITY[a.tone] - TONE_PRIORITY[b.tone])
    : [];

  return (
    <svg
      aria-hidden="true"
      className="absolute inset-0 pointer-events-none transition-opacity duration-gm-panel"
      style={{ overflow: "visible", opacity: groupOpacity }}
    >
      {/* Vertical trunk from parent bottom center to horizontal bus */}
      <line
        x1={px}
        y1={py}
        x2={px}
        y2={midY}
        stroke={BASE_STROKE}
        strokeWidth={strokeWidth}
        strokeLinecap="round"
      />
      <path
        d={busPath}
        fill="none"
        stroke={BASE_STROKE}
        strokeWidth={strokeWidth}
        strokeLinecap="round"
        strokeLinejoin="round"
      />
      {drops}
      {rankedHighlights.map(({ child: c, cx, tone }) => {
        const color = toneColor(tone);
        const isEmphasis = tone === "selected" || tone === "error";
        const d = buildOrthogonalPath(px, py, cx, childY, midY, cr || r);
        return (
          <g key={`hi-${c.id}`}>
            <path
              d={d}
              fill="none"
              stroke={color}
              strokeOpacity={tone === "active" ? 0.65 : 0.92}
              strokeWidth={isEmphasis ? strokeWidth + 0.65 : strokeWidth + 0.35}
              strokeLinecap="round"
              strokeLinejoin="round"
            />
            {isEmphasis && <circle cx={cx} cy={childY} r={2.5} fill={color} />}
          </g>
        );
      })}
    </svg>
  );
}
