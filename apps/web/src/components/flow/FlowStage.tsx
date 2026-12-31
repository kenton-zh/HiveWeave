import { useEffect, useId, useMemo, useRef, useState, type CSSProperties } from "react";
import { Bot, BrainCircuit, CodeXml, Crown, Hourglass, Network, Radio, Users } from "lucide-react";
import type { FlowAgent, FlowEvent } from "./flowData";

export const phases = { tool: "使用工具", llm: "思考中", subagent: "协作中", working: "工作中", waiting: "等待", idle: "空闲" };
const colors = {tool:"#41e2ca",llm:"#90aaff",working:"#4fdcf8",subagent:"#ca9cff",waiting:"#f4b76b",idle:"#8ba6c3"};
export const accent = {dispatch:"#64bcff",handoff:"#c1a0ff",message:"#b9a5ff",submit:"#4eefd0",approve:"#81e7aa",merge:"#54d6b4",rework:"#ff9576",review:"#f5ce84",block:"#ff9279",close:"#6adde3",start:"#70c1fc"};
export function active(a: FlowAgent) { return a.phase !== "idle" && a.phase !== "waiting"; }

interface Point { x: number; y: number }

export function arrange(agents: FlowAgent[], width: number, height: number) {
  const parents = new Map(agents.map(a => [a.id, a.parentId]));
  const tiers: FlowAgent[][] = [];
  for (const agent of agents) {
    const seen = new Set([agent.id]);
    let parent = agent.parentId;
    while (parent && parents.has(parent) && !seen.has(parent)) {
      seen.add(parent);
      parent = parents.get(parent) ?? null;
    }
    (tiers[seen.size - 1] ??= []).push(agent);
  }
  const columns = Math.max(2, Math.floor(width / 126));
  const rows: FlowAgent[][] = [];
  for (const tier of tiers) {
    if (!tier) continue;
    tier.sort((a,b) => (a.parentId || "").localeCompare(b.parentId || "") || a.id.localeCompare(b.id));
    for (let i=0;i<tier.length;i+=columns) rows.push(tier.slice(i,i+columns));
  }
  const h = Math.max(height, rows.length * 130 + 18);
  const pitch = Math.min(226, (h - 18) / Math.max(rows.length,1));
  const points = new Map<string, Point>();
  rows.forEach((row, i) => {
    const dx = Math.min(244, width / row.length);
    row.forEach((a, j) => points.set(a.id, {
      x: width/2 + dx * (j - (row.length-1)/2),
      y: h/2 + (i - (rows.length-1)/2)*pitch - 16,
    }));
  });
  return { points, h };
}

function bend(a: Point, b: Point, side: number) {
  const dx = b.x - a.x, dy = b.y - a.y, len = Math.hypot(dx,dy) || 1;
  const offset = Math.min(68, len*.28) * side;
  const x = (a.x + b.x)/2 - dy/len*offset, y = (a.y + b.y)/2 + dx/len*offset;
  return {d:`M${a.x} ${a.y} Q${x} ${y} ${b.x} ${b.y}`,x:(a.x+b.x+2*x)/4,y:(a.y+b.y+2*y)/4};
}

function Transfer({event, a, b, animate, speed}: {
  event: FlowEvent; a: Point; b: Point; animate: boolean; speed: number;
}) {
  const marker = useId().replace(/:/g, "");
  const path = bend(a,b, a.x === b.x ? -1 : 1);
  const c = accent[event.type];
  const duration = 1.25/speed;
  const labelW = event.label.length * 12 + 16;
  return <g className="hw-transfer" style={{ color:c }}>
    <defs><marker id={marker} markerWidth="6" markerHeight="6" refX="4" refY="3" orient="auto">
      <path d="M0,0 L5,3 0,6Z" fill={c}/>
    </marker></defs>
    <path d={path.d} stroke={c} fill="none" strokeWidth="9" opacity=".09"/>
    <path d={path.d} stroke={c} fill="none" strokeWidth="1.6" strokeDasharray="4 4" opacity=".95"/>
    <path d={path.d} stroke={c} fill="none" strokeWidth="1.8" markerEnd={`url(#${marker})`} opacity=".9"
      style={{ transform: "scale(.78)", transformOrigin: `${a.x}px ${a.y}px` }}/>
    {animate && [0,1,2,3,4].map(i => <circle key={i} r={i ? 4-i*.6 : 4.2} opacity="0" fill={i?c:"#f2ffff"}>
      <animateMotion path={path.d} dur={`${duration}s`} begin={`${i*.04/speed}s`} fill="freeze" />
      <animate attributeName="opacity" values="0;1;1;0" keyTimes="0;0.15;0.87;1"
        begin={`${i*.04/speed}s`} dur={`${duration}s`} />
    </circle>)}
    <g transform={`translate(${path.x + (a.x===b.x?28:0)} ${path.y - 11})`}>
      <rect x={-labelW/2} y={-10} width={labelW} height={20} rx={6} fill="#102439" stroke={c} strokeOpacity=".55"/>
      <text x={0} y={4} textAnchor="middle" fill={c} fontSize={11} fontWeight={600}>{event.label}</text>
    </g>
  </g>;
}

interface Props {
  agents: Record<string, FlowAgent>; events: FlowEvent[]; live: boolean;
  speed: number; animate: boolean; focus: string | null; onAgent: (id:string) => void;
}

export function FlowStage({ agents, events, live, speed, animate, focus, onAgent }: Props) {
  const container = useRef<HTMLDivElement>(null);
  const [size, setSize] = useState({ w: 360, h: 420 });
  useEffect(() => {
    const el = container.current;
    if (!el || !window.ResizeObserver) return;
    const observer = new ResizeObserver(([entry]) => setSize({
      w: Math.max(252, Math.floor(entry.contentRect.width)), h: Math.floor(entry.contentRect.height),
    }));
    observer.observe(el);
    return () => observer.disconnect();
  }, []);
  const members = Object.values(agents);
  const {points,h} = useMemo(() => arrange(Object.values(agents),size.w,size.h), [agents,size]);
  const connections = events.filter(e=> e.fromId && e.toId && e.fromId!==e.toId
    && points.has(e.fromId) && points.has(e.toId));
  const latest = events.at(-1);
  return <div ref={container} className="hw-flow-stage">
    <div style={{position:"relative",width:size.w,height:h}}>
      <svg key={events.map(e=>e.id).join("|")} aria-hidden="true" width={size.w} height={h} className="hw-routes">
        {members.map(agent => {
          const start = agent.parentId && points.get(agent.parentId);
          const end = points.get(agent.id);
          if (!start || !end) return null;
          const mid = (start.y+end.y)/2;
          return <path key={agent.id} d={`M${start.x} ${start.y} C${start.x} ${mid},${end.x} ${mid},${end.x} ${end.y}`}
            stroke="#506b86" strokeOpacity=".55" fill="none" strokeWidth="1.3" strokeDasharray="2 5" />;
        })}
        {connections.map(e=><Transfer key={e.id} event={e} a={points.get(e.fromId!)!} b={points.get(e.toId!)!}
          speed={speed} animate={animate}/>)}
      </svg>
      {members.map(a => {
        const point = points.get(a.id)!;
        const hit = [...events].reverse().find(e=>e.toId===a.id || e.fromId===a.id);
        const color = hit ? accent[hit.type] : live ? colors[a.phase] : colors.idle;
        const working = live && active(a);
        const Icon = a.role==="ceo"?Crown:a.role==="hr"?Users:a.phase==="tool"?CodeXml:a.phase==="llm"?BrainCircuit:
          a.phase==="waiting"?Hourglass:a.phase==="working"?Radio:a.phase==="subagent"?Network:Bot;
        const action = live ? (a.detail || phases[a.phase]) : hit?.label || "—";
        return <button key={a.id} type="button" title={`${a.name} · ${action}`} aria-pressed={focus === a.id}
          className={`hw-flow-agent${working?" is-busy":""}${hit?" is-hit":""}${!live && latest && !hit?" quiet":""}`}
          onClick={()=>onAgent(a.id)}
          style={{left:point.x,top:point.y,"--tone":color} as CSSProperties}>
          <span className="hw-flow-badge"><Icon size={22} strokeWidth={1.7}/>
            {hit && animate && <i className="hw-flow-arrival" key={hit.id} style={{animationDelay:hit.toId===a.id?`${1/speed}s`:"0s"}}/>}
            {working && <i className="hw-flow-orbit"/>}
          </span>
          <strong>{a.name}</strong><small>{action}</small>
        </button>;
      })}
    </div>
  </div>;
}
