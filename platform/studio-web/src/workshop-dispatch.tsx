
import { useEffect, useState, type FormEvent } from "react";
import { useResource, type Api } from "./api";
import { Button, Field, Pill } from "./ui";
import { WorkshopDetails, WorkshopDrawer, WorkshopKpis, WorkshopTable, useWorkshopAction } from "./workshop-ui";

const endpoint = "/v2/admin/dispatch/";
type Job = { id: string; project: string; mode: string; state: string; stage: string; code?: string; checks?: number; commit_id?: string };
type Dispatch = { projects: string[]; jobs: Job[]; spent_cny: number; budget_cny: number; bailian_configured: boolean; codex_cli_found: boolean; enabled_vm_count: number };
const status: Record<string, string> = { queued: "排队", running: "执行中", blocked: "待处理", failed: "失败",
  candidate_ready: "候选通过", interrupted: "中断", withdrawn: "已撤回" };
const stages: Record<string, string> = { preflight: "检查", planning: "拆单", coding: "开发", testing: "测试与返工", complete: "交付", stopped: "已停止" };

export function DispatchWorkshop({ api }: { api: Api }) {
  const resource = useResource<Dispatch>(api, endpoint + "status");
  const op = useWorkshopAction();
  const [project, setProject] = useState("");
  const [mode, setMode] = useState("host");
  const [draft, setDraft] = useState(false);
  const [selected, setSelected] = useState("");
  const [filter, setFilter] = useState("");
  const [name, setName] = useState("");
  const [testing, setTesting] = useState(false);
  const jobs = resource.data?.jobs ?? [];
  const job = jobs.find(item => item.id === selected);
  const running = jobs.some(item => item.state === "queued" || item.state === "running");
  useEffect(() => {
    if (!running) return;
    const timer = setInterval(resource.reload, 1500);
    return () => clearInterval(timer);
  }, [running, resource.reload]);
  const post = (action: string, body: Record<string, unknown>, message?: (result: Record<string, unknown>) => string | void) =>
    void op.run(() => api<Record<string, unknown>>(endpoint + action, { method: "POST", body }), result => {
      resource.reload();
      return message?.(result);
    });
  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const values = new FormData(event.currentTarget);
    post("start", { project, mode, requirement: values.get("requirement") }, () => { setDraft(false); return "已提交派单"; });
  }
  return <>
    <WorkshopKpis current={filter} onSelect={setFilter} items={[
      { id: "", label: "派单记录", value: resource.data ? jobs.length : "—" },
      { id: "running", label: "执行中", value: resource.data ? jobs.filter(item => item.state === "running").length : "—" },
      { id: "candidate_ready", label: "候选就绪", value: resource.data ? jobs.filter(item => item.state === "candidate_ready").length : "—" },
      { id: "blocked", label: "待处理", value: resource.data ? jobs.filter(item => item.state === "blocked").length : "—" },
    ]}/>
    <WorkshopTable title="快速派单" columns={["项目", "执行模式", "状态", "阶段", "测试回执"]}
      pending={resource.pending} status={resource.error || op.status}
      tools={<><Button disabled={!resource.data} onClick={() => setDraft(true)}>新建派单</Button><Button onClick={resource.reload}>刷新派单</Button></>}
      rows={jobs.filter(item => !filter || item.state === filter).map(item => ({
        id: item.id, open: () => setSelected(item.id), cells: [item.project || "合成项目", item.mode === "mock" ? "模拟验收" : "宿主机",
          <Pill>{status[item.state] || item.state}</Pill>, stages[item.stage] || item.stage, item.checks ?? "—"],
      }))}/>
    {draft && <WorkshopDrawer title="新建派单" description="选择隔离项目与执行模式，提交已有派单服务。" close={() => setDraft(false)}>
      <form className="workshop-form" onSubmit={submit}>
        <Field label="项目"><select value={project} onChange={event => setProject(event.target.value)} required={mode === "host"}>
          <option value="">选择项目</option>{(resource.data?.projects ?? []).map(item => <option key={item}>{item}</option>)}</select></Field>
        <Field label="执行模式"><select value={mode} onChange={event => setMode(event.target.value)}>
          <option value="host">宿主机</option><option value="mock">离线模拟验收</option><option value="vm" disabled>虚拟机待验收</option></select></Field>
        <Field label="需求"><textarea name="requirement" rows={4} required maxLength={700}/></Field>
        <Button type="submit" tone="primary" disabled={op.pending}>开始派单</Button>
      </form>
      <details><summary>项目与连接</summary>
        <WorkshopDetails rows={[["百炼费用估算", resource.data ? "¥" + resource.data.spent_cny.toFixed(4) + " / ¥" + resource.data.budget_cny : "—"],
          ["百炼连接", resource.data?.bailian_configured ? "已配置" : "待配置"], ["Codex CLI", resource.data?.codex_cli_found ? "已就绪" : "未发现"]]}/>
        <Field label="新项目名称"><input value={name} maxLength={40} onChange={event => setName(event.target.value)}/></Field>
        <div className="dialog-actions">
          <Button disabled={op.pending || !name.trim()} onClick={() => post("project/create", { project: name.trim() },
            result => { setProject(String(result.project)); setName(""); return "项目已创建"; })}>创建项目</Button>
          <Button disabled={op.pending || !project} onClick={() => post("project/status", { project },
            result => result.clean ? "工作区干净" : "工作区存在改动或状态不完整")}>检查 Git 状态</Button>
          <Button disabled={op.pending} onClick={() => setTesting(true)}>测试百炼</Button>
        </div>
        {testing && <div className="dialog-actions"><span>本次调用最多预留 ¥0.01。</span>
          <Button onClick={() => setTesting(false)}>取消</Button><Button onClick={() => {
            setTesting(false); post("bailian/test", {}, result => "百炼已连通 · " + result.model);
          }}>确认测试</Button></div>}
      </details>
      <output role="status">{op.status}</output>
    </WorkshopDrawer>}
    {job && <WorkshopDrawer title={job.project || "派单记录"} description="派单回执与候选状态" close={() => setSelected("")}>
      <WorkshopDetails rows={[["派单编号", job.id], ["状态", status[job.state] || job.state], ["阶段", stages[job.stage] || job.stage],
        ["回执", job.code], ["测试数", job.checks], ["候选提交", job.commit_id]]}/>
      <div className="dialog-actions">{job.state === "candidate_ready" && <Button tone="danger" disabled={op.pending}
        onClick={() => post("withdraw", { job_id: job.id }, () => "候选已撤回")}>撤回候选</Button>}</div>
      <output role="status">{op.status}</output>
    </WorkshopDrawer>}
  </>;
}
