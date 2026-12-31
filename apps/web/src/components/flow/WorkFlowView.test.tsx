import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { getCommunications, getTeamActivity } from "../../api";
import { useAppStore } from "../../store";
import WorkFlowView from "./WorkFlowView";
import type { FlowActivity } from "./flowData";
import { arrange } from "./FlowStage";
import { buildFlow } from "./flowData";

vi.mock("../../api", () => ({getCommunications:vi.fn(),getTeamActivity:vi.fn()}));
const now = Date.now();
const page: FlowActivity = {
  agents:[{id:"owner",name:"统筹"},{id:"writer",name:"作者",parent_id:"owner"}],
  task_segments:[],active_assignments:[],
  task_events:[
    {id:"c",type:"task.claimed",ts:now-900,task_id:"chapter",agent_id:"owner",title:"第一章",
      detail:{assignee_id:"writer",creator_id:"owner"},workspace_mode:"shared"},
    {id:"s",type:"task.submitted",ts:now-400,task_id:"chapter",agent_id:"writer",title:"提交第一章",
      detail:{assignee_id:"writer",reviewer_id:"owner"},workspace_mode:"shared",acceptance_status:"PENDING_REVIEW"},
  ],
  max_event_ts:now,window:{since:now-1000,until:now},changed:true,truncated:false,has_more_earlier:false,
};
beforeEach(()=>{
  useAppStore.setState({selectedProjectId:"p",liveMap:{},processingAgents:[],selectedTaskId:null});
  vi.mocked(getCommunications).mockResolvedValue([]);
  vi.mocked(getTeamActivity).mockResolvedValue(page);
});
afterEach(()=>{cleanup();vi.clearAllMocks()});

it("首屏不重放历史，可以回看派单、暂停、跳到工单、从全屏回到实时", async()=>{
  const {container} = render(<WorkFlowView projectId="p"/>);
  await screen.findByText("待独立评审");
  expect(container.querySelectorAll(".hw-transfer")).toHaveLength(0);
  fireEvent.click(screen.getByTitle("从头回放"));
  expect(container.querySelectorAll(".hw-transfer")).toHaveLength(1);
  fireEvent.click(screen.getByTitle("暂停"));
  expect(screen.getByRole("slider")).toHaveValue("0");
  fireEvent.change(screen.getByRole("slider"),{target:{value:"1"}});
  fireEvent.click(screen.getByTitle("展开全屏"));
  expect(screen.getByRole("dialog")).toBeVisible();
  fireEvent.click(screen.getByText("看工单"));
  expect(useAppStore.getState().selectedTaskId).toBe("chapter");
  expect(useAppStore.getState().rightPanelTab).toBe("task");
  fireEvent.click(screen.getByText("回到实时"));
  expect(screen.getByText("实时")).toHaveAttribute("aria-pressed","true");
  fireEvent.click(screen.getByTitle("作者 · 空闲"));
  fireEvent.click(screen.getByText("看成员"));
  expect(useAppStore.getState().selectedAgentId).toBe("writer");
});

it("刷新时只为新增的真实事件生成动线",async()=>{
  vi.mocked(getTeamActivity).mockResolvedValueOnce({...page,task_events:page.task_events!.slice(0,1)});
  const {container} = render(<WorkFlowView projectId="p"/>);
  await screen.findByText("共享目录");
  fireEvent.click(screen.getByTitle("刷新流转"));
  await waitFor(()=>expect(container.querySelectorAll(".hw-transfer")).toHaveLength(1));
  fireEvent.click(screen.getByTitle("切换动效"));
  expect(container.querySelector("animateMotion")).toBeNull();
});

it("窄栏多人排布不叠在一起，组织关系有环时仍可读",()=>{
  const team=Object.values(buildFlow(page,[]).agents);
  const agents=Array.from({length:28},(_,i)=>({...team[0],id:String(i),parentId:String(i===0?1:0)}));
  const {points,h}=arrange(agents,285,400);
  expect(points.size).toBe(28);
  expect(h).toBeGreaterThan(400);
  expect(new Set([...points.values()].map(p=>[p.x,p.y].join(","))).size).toBe(28);
});
