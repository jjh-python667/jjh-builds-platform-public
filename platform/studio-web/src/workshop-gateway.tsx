
import { useState } from "react";
import { displayTime, useResource, type Api } from "./api";
import { Button, Pill } from "./ui";
import { WorkshopDetails, WorkshopDrawer, WorkshopSearch, WorkshopTable, useWorkshopAction } from "./workshop-ui";

type GatewayTask = {
  task_id: string; title: string; project?: string; state: string; task_type?: string; source_subject?: string;
  updated_at?: string; description?: string;
};
type Cage = { workspaces: { cage_workspace_id: string; name: string; backend_mode: string; status: string; blocker_reason?: string }[];
  detection?: { real_execution?: string; installed_binary?: string; missing_requirements?: string[] } };
type GatewayLock = { lock_key: string; project: string; subject_id?: string; attempt_id?: string; state: string; expires_at?: string };
const terminal = new Set(["succeeded", "failed", "cancelled", "interrupted"]);
const states: Record<string, string> = {
  queued: "排队", running: "执行中", awaiting_approval: "待审批", awaiting_review: "待复核",
  succeeded: "已完成", failed: "失败", cancelled: "已取消", interrupted: "已中断",
};

export function GatewayWorkshop({ api, initial }: { api: Api; initial: string }) {
  const [view, setView] = useState(initial === "locks" || initial === "cage" ? initial : "queue");
  const [search, setSearch] = useState("");
  const [selected, setSelected] = useState("");
  const [lock, setLock] = useState<GatewayLock>();
  const [confirm, setConfirm] = useState(false);
  const list = useResource<GatewayTask[]>(api, view === "queue" ? "/v2/admin/tasks?limit=200" : null);
  const cage = useResource<Cage>(api, view === "cage" ? "/v2/admin/cage" : null);
  const locks = useResource<GatewayLock[]>(api, view === "locks" ? "/v2/admin/locks" : null);
  const detail = useResource<GatewayTask>(api, selected ? "/v2/tasks/" + encodeURIComponent(selected) : null);
  const result = useResource<unknown>(api, detail.data?.state === "succeeded" ? "/v2/tasks/" + encodeURIComponent(selected) + "/result" : null);
  const op = useWorkshopAction();
  const tasks = list.data ?? [];
  const item = detail.data || tasks.find(row => row.task_id === selected);
  return <>
    <div className="workshop-tabs" aria-label="网关操作视图">
      {[["queue", "隔离任务队列"], ["locks", "会话与工作区锁"], ["cage", "执行隔离"]].map(([id, label]) =>
        <button type="button" key={id} aria-pressed={view === id} onClick={() => setView(id)}>{label}</button>)}
    </div>
    {view === "cage" ? <WorkshopTable title="Claude Cage 隔离工作区" columns={["工作区", "执行后端", "状态", "阻塞原因"]}
      pending={cage.pending} status={cage.error || cage.data?.detection?.missing_requirements?.join(" · ") || cage.data?.detection?.real_execution}
      tools={<Button onClick={cage.reload}>刷新隔离状态</Button>}
      rows={(cage.data?.workspaces ?? []).map(row => ({ id: row.cage_workspace_id, cells: [row.name, row.backend_mode, row.status, row.blocker_reason || "—"] }))}/> :
      view === "locks" ? <WorkshopTable title="会话与工作区锁" columns={["工作区锁", "项目", "持有者", "状态", "到期"]}
      pending={locks.pending} status={locks.error} tools={<Button onClick={locks.reload}>刷新租约</Button>}
      rows={(locks.data ?? []).map(row => ({ id: row.lock_key, open: () => setLock(row),
        cells: [row.lock_key, row.project, row.subject_id || "—", row.state, displayTime(row.expires_at)] }))}/> :
      <WorkshopTable title="隔离任务队列" columns={["任务", "项目", "任务类型", "状态", "更新时间"]}
        pending={list.pending} status={list.error || op.status}
        tools={<><WorkshopSearch value={search} onChange={setSearch} label="搜索任务或项目"/><Button onClick={list.reload}>刷新队列</Button></>}
        rows={tasks.filter(row => [row.title, row.task_id, row.project].join(" ").toLowerCase().includes(search.trim().toLowerCase()))
          .map(row => ({ id: row.task_id, open: () => { setSelected(row.task_id); setConfirm(false); },
            cells: [row.title, row.project || "demo", row.task_type || "—", <Pill>{states[row.state] || row.state}</Pill>, displayTime(row.updated_at)] }))}/>}
    {lock && <WorkshopDrawer title={lock.lock_key} description="工作区锁及租约" close={() => setLock(undefined)}>
      <WorkshopDetails rows={[["项目", lock.project], ["持有者", lock.subject_id], ["执行编号", lock.attempt_id],
        ["状态", lock.state], ["到期时间", displayTime(lock.expires_at)]]}/>
    </WorkshopDrawer>}
    {item && <WorkshopDrawer title={item.title} description="网关任务状态与执行结果" close={() => setSelected("")}>
      <WorkshopDetails rows={[["编号", item.task_id], ["项目", item.project || "demo"], ["状态", states[item.state] || item.state],
        ["类型", item.task_type], ["来源", item.source_subject], ["更新时间", displayTime(item.updated_at)], ["需求", item.description]]}/>
      {result.data != null && <details><summary>展开执行结果</summary><pre>{JSON.stringify(result.data, null, 2)}</pre></details>}
      {!terminal.has(item.state) && <div className="dialog-actions">
        {confirm ? <><Button onClick={() => setConfirm(false)}>返回</Button><Button disabled={op.pending} tone="danger"
          onClick={() => void op.run(() => api("/v2/tasks/" + encodeURIComponent(selected) + "/cancel",
            { method: "POST", body: { reason: "CONSOLE_CANCEL" } }), () => { setConfirm(false); list.reload(); detail.reload(); return "已提交取消请求"; })}>确认取消</Button></> :
          <Button tone="danger" onClick={() => setConfirm(true)}>取消任务</Button>}
      </div>}
      <output role="status">{detail.error || result.error || op.status}</output>
    </WorkshopDrawer>}
  </>;
}
