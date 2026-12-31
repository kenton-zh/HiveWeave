import { useEffect, useRef, useState, type CSSProperties } from "react";
import { createPortal } from "react-dom";
import { ArrowRight, ChevronRight, Maximize2, Minimize2, Pause, Play, Radio, RefreshCw, RotateCcw, X } from "lucide-react";
import { useAppStore } from "../../store";
import { useWorkFlow } from "./useWorkFlow";
import { FlowStage, active, accent, phases } from "./FlowStage";
import { modes, verdict } from "./labels";
import type { FlowEvent } from "./flowData";
import "./flow.css";

const time = (at:number) => new Date(at).toLocaleTimeString("zh-CN",{hour12:false});

export default function WorkFlowView({projectId}:{projectId:string|null}) {
  const {agents,events,loading,error,refresh} = useWorkFlow(projectId);
  const [expanded,setExpanded] = useState(false);
  const [focus,setFocus] = useState<string|null>(null);
  const [history,setHistory] = useState<FlowEvent[]|null>(null);
  const [index,setIndex] = useState(0);
  const [playing,setPlaying] = useState(false);
  const [speed,setSpeed] = useState(1);
  const [pulses,setPulses] = useState<FlowEvent[]>([]);
  const [motion,setMotion] = useState(()=> !window.matchMedia?.("(prefers-reduced-motion: reduce)").matches);
  const seen = useRef<Set<string>|null>(null);
  const lastTime = useRef(0);
  const live = !history;
  const list = history ?? events;
  const current = live ? list.at(-1) : list[index];
  const agent = focus ? agents[focus] : null;
  const members = Object.values(agents);
  const name = (id:string|null) => id ? agents[id]?.name ?? id.slice(0,8) : "";
  const mode = agent ? agent.workspaceMode : current?.workspaceMode;
  const result = agent ? agent.acceptanceStatus : current?.acceptanceStatus;
  const target = agent ? agent.taskId : current?.taskId;

  useEffect(()=>{
    if (loading || error) return;
    const prior = seen.current;
    const next = events.filter(e => prior && !prior.has(e.id) && e.at>=lastTime.current);
    seen.current = new Set(events.map(e=>e.id));
    lastTime.current = Math.max(lastTime.current,events.at(-1)?.at ?? 0);
    if (next.length && live) setPulses(next.slice(-5));
  },[events,loading,error,live]);
  useEffect(()=>{
    if (!pulses.length) return;
    const timeout = window.setTimeout(()=>setPulses([]),4200);
    return ()=>window.clearTimeout(timeout);
  },[pulses]);
  useEffect(()=>{
    if (!playing || !history) return;
    const timeout = window.setTimeout(()=>{
      if(index>=history.length-1) setPlaying(false);
      else setIndex(index+1);
    },2000/speed);
    return ()=>window.clearTimeout(timeout);
  },[playing,history,index,speed]);
  useEffect(()=>{
    if(!expanded) return;
    const onKey = (e:KeyboardEvent)=>{if(e.key==="Escape")setExpanded(false)};
    document.addEventListener("keydown",onKey);
    return ()=>document.removeEventListener("keydown",onKey);
  },[expanded]);

  function seek(i:number,run=false) {
    if (!list.length) return;
    setHistory(list);
    setPulses([]);
    setIndex(Math.max(0,Math.min(i,list.length-1)));
    setFocus(null);
    setPlaying(run);
  }
  function follow() {
    setPlaying(false);setHistory(null);setFocus(null);setPulses([]);
  }
  function openTask() {
    if(!target)return;
    setExpanded(false);
    const store = useAppStore.getState();
    store.setSelectedTask(target);
    store.setRightPanelTab("task");
  }
  const visible = live ? list.slice(-20) : list.slice(Math.max(0,index-15),index+1);
  const route = (e: FlowEvent) => [name(e.fromId),name(e.toId)].filter(Boolean).join(" → ");
  const body = <div className={`hw-flow${expanded?" expanded":""}${!motion?" no-motion":""}`}
    role={expanded?"dialog":"region"} aria-label="团队任务流转">
    <div className="hw-flow-top">
      <button className={live?"live":""} onClick={follow} title="回到实时" aria-pressed={live}>
        <Radio size={15}/>{live?"实时":"回到实时"}
      </button>
      <span>{live ? `${members.filter(active).length} 人工作中` : `回放 · ${index+1} / ${list.length}`}</span>
      <span className="hw-flow-spacer"/>
      <button onClick={()=>setMotion(!motion)} title="切换动效" aria-pressed={motion}>{motion?"动效开":"动效关"}</button>
      <button onClick={refresh} title="刷新流转"><RefreshCw size={14}/></button>
      <button onClick={()=>setExpanded(!expanded)} title={expanded?"缩小":"展开全屏"}>
        {expanded?<Minimize2 size={16}/>:<Maximize2 size={16}/>}
      </button>
    </div>
    <section className="hw-flow-body">
      <div className="hw-flow-world">
        {error && <button className="hw-flow-error" onClick={refresh}>{error} · 重试</button>}
        {members.length ? <FlowStage agents={agents} live={live} speed={live?1:speed} animate={motion}
          events={live?pulses:current?[current]:[]} focus={focus}
          onAgent={id=>setFocus(id===focus?null:id)} /> :
          <div className="hw-flow-empty">{!projectId?"请先选择项目":loading?"读取团队活动…":"暂无团队成员"}</div>}
        <div className="hw-flow-detail">
          {agent ? <>
            <div><strong>{agent.name}</strong> <span>{phases[agent.phase]} · 当前</span>
              <button title="关闭详情" onClick={()=>setFocus(null)}><X size={15}/></button></div>
            <p>{agent.detail || agent.taskTitle || agent.role}</p>
          </> : current ? <>
            <div><b style={{color:accent[current.type]}}>{current.label}</b>
              <strong>{route(current)}</strong><time>{time(current.at)}</time></div>
            <p title={current.detail}>{current.title}</p>
          </> : <p>等待第一条任务或通信记录</p>}
          <footer>
            {mode&&<span>{modes[mode] || mode}</span>}{result&&<span>{verdict[result] || result}</span>}
            {agent && <button onClick={()=>{
              const store=useAppStore.getState();
              store.setSelectedAgent(agent.id);store.setRightPanelTab("agent");setExpanded(false);
            }}>看成员<ChevronRight size={12}/></button>}
            {target&&<button onClick={openTask}>看工单<ArrowRight size={13}/></button>}
          </footer>
        </div>
      </div>
      <div className="hw-flow-history">
        <div className="hw-flow-transport">
          <button title={playing?"暂停":"播放记录"} disabled={!list.length}
            onClick={()=>playing?setPlaying(false):seek(!live&&index<list.length-1?index:0,true)}>
            {playing?<Pause size={14}/>:<Play size={14}/>}</button>
          <button title="从头回放" disabled={!list.length} onClick={()=>seek(0,true)}><RotateCcw size={14}/></button>
          <input type="range" aria-label="流转进度" min={0} max={Math.max(0,list.length-1)}
            disabled={list.length<2} value={live?Math.max(0,list.length-1):index} onChange={e=>seek(+e.target.value)}/>
          <button title="回放速度" onClick={()=>setSpeed(speed === 1 ? 2 : speed === 2 ? 0.5 : 1)}>{speed}×</button>
        </div>
        <div className="hw-flow-caption">近 24 小时 · 最近 {list.length} 条<span>{live?"最新在前":"历史事件"}</span></div>
        <div className="hw-flow-feed">
          {visible.slice().reverse().map((e,i)=>
            <button key={e.id} aria-current={e.id===current?.id} style={{"--tone":accent[e.type]} as CSSProperties}
              title={e.detail} onClick={()=>seek((live?list.length-1:index)-i)}>
              <time>{time(e.at)}</time><b>{e.label}</b><span>{route(e)}<small>{e.title}</small></span>
            </button>)}
          {!list.length && <div className="hw-flow-empty">暂无流转记录</div>}
        </div>
      </div>
    </section>
  </div>;
  return expanded ? createPortal(body,document.body) : body;
}
