import { ArrowLeftRight, ArrowRight, Check, ChevronDown, ClipboardList, GitBranch, PanelRightOpen, Plus, Send, Sparkles, Trash2 } from "lucide-react";
import { useContext, useEffect, useState } from "react";
import type { FormEvent } from "react";
import { displayTime, messageFor, useResource } from "./api";
import type { Api, Resource } from "./api";
import type { PageProps } from "./app";
import type { AgentNode, Engine, Receipt, Relay, RelayInput, TaskFence, Workspace } from "./types";
import { StudioContext } from "./workbench";
import { WorkshopHeading, WorkshopKpis, WorkshopSearch, WorkshopTable } from "./workshop-ui";
import type { RelaySeed } from "./workbench";
import { AntigravityTaskDrawer } from "./task-detail";
import { Button, Choice, Empty, Field, Loading, Menu, Modal, Notice, PageHeader, Panel, Pill, SectionTitle } from "./ui";

const targets: Record<Engine, string> = { codex: "Codex", antigravity: "反重力", simulation: "模拟演练" };
const states: Record<string, string> = {
  draft: "草稿", dispatching: "正在提交", retry: "待重试", submitted: "已提交",
  awaiting_approval: "待审批", queued: "待领取", running: "执行中", working: "执行中",
  awaiting_review: "待复核", waiting_review: "待复核", succeeded: "已完成", success: "已完成",
  candidate_ready: "候选已就绪", blocked: "已阻塞", failed: "失败", cancelled: "已取消",
  interrupted: "已中断", withdrawn: "已撤回", approved: "已审批", created: "已创建",
};
const stageName: Record<string, string> = {
  preflight: "运行检查", planning: "整理计划", coding: "执行任务", testing: "运行验收", complete: "完成", stopped: "已停止",
};
const base: RelayInput = { title: "", requirement: "", plan: "", target: "codex", project: "" };

function Status({ state }: { state: string }) {
  const value = state.toLowerCase();
  const tone = ["submitted", "candidate_ready", "succeeded", "success"].includes(value) ? "good"
    : ["retry", "blocked", "awaiting_approval", "awaiting_review"].includes(value) ? "warn"
    : value === "failed" ? "bad" : "muted";
  return <Pill tone={tone}>{states[value] || "待查看"}</Pill>;
}

export function RelayPage({ api, workspace, refresh, taskId, onNavigate, workshop = false }: Pick<PageProps, "api" | "workspace" | "refresh"> & {
  taskId?: string; onNavigate: (target: string) => void; workshop?: boolean;
}) {
  const studio = useContext(StudioContext);
  const [filter, setFilter] = useState("all");
  const [search, setSearch] = useState("");
  const [selected, setSelected] = useState<Relay | "new">();
  const [removing, setRemoving] = useState<Relay>();
  const [claimReceipts, setClaimReceipts] = useState<Record<string, Record<string, TaskFence | undefined>>>({});
  const node = useResource<AgentNode>(api, "/v2/admin/antigravity", refresh);
  const handoffs = workspace.data?.handoffs || [];
  const openTask = (id: string) => { setSelected(undefined); studio?.clearRelaySeed(); onNavigate("relay/task/" + id); };
  const active = handoffs.filter(row => row.state === "dispatching" || row.state === "submitted");
  const drafts = handoffs.filter(row => row.state === "draft" || row.state === "retry");
  const tasks = node.data?.v40_tasks ?? [];
  const match = (title: string) => title.toLowerCase().includes(search.trim().toLowerCase());
  return <>
    {workshop ? <>
      <WorkshopHeading title="自动化任务流" description="整理需求、提交接力、审批并查看交付回执。" action="新建接力" onAction={() => setSelected("new")}/>
      <WorkshopKpis current={filter} onSelect={setFilter} items={[
        { id: "all", label: "接力记录", value: workspace.data ? handoffs.length : "—" },
        { id: "draft", label: "草稿与待重试", value: workspace.data ? drafts.length : "—" },
        { id: "active", label: "已提交与派单中", value: workspace.data ? active.length : "—" },
        { id: "tasks", label: "反重力任务", value: node.data ? tasks.length : "—" },
      ]}/>
      {filter !== "tasks" && <WorkshopTable title="接力记录" columns={["任务", "执行通道", "项目", "更新时间", "状态", "操作"]}
        pending={workspace.pending} status={workspace.error}
        tools={<><WorkshopSearch value={search} onChange={setSearch} label="搜索接力任务"/><Button onClick={workspace.reload}>刷新记录</Button></>}
        rows={(filter === "draft" ? drafts : filter === "active" ? active : handoffs).filter(row => match(row.title)).map(row => ({
          id: row.id, open: () => setSelected(row), cells: [row.title, targets[row.target], row.target === "simulation" ? "合成项目" : row.project,
            displayTime(row.updated_at), <Status state={row.state}/>, <Button tone="quiet" onClick={() => setRemoving(row)}>移除记录</Button>],
        }))}/>}
      {(filter === "all" || filter === "tasks") && <WorkshopTable title="反重力任务" columns={["任务", "项目", "状态"]}
        pending={node.pending} status={node.error}
        tools={<><WorkshopSearch value={search} onChange={setSearch} label="搜索反重力任务"/><Button onClick={node.reload}>刷新任务</Button></>}
        rows={tasks.filter(row => match(row.title)).map(row => ({ id: row.task_id, open: () => openTask(row.task_id),
          cells: [row.title, row.project_id || row.project || row.task_id, <Status state={row.state || ""}/>] }))}/>}
    </> : <>
    <PageHeader title="双脑接力" description="先把需求整理成计划，确认后再交给执行引擎。"
      actions={<Button tone="primary" onClick={() => setSelected("new")}><Plus size={18} />新建接力</Button>} />
    <div className="relay-stages">
      <div><span className="tile-icon tile-violet"><Sparkles size={18} /></span><span><strong>整理计划</strong><small>使用 Agent 或手动填写</small></span></div>
      <ArrowRight size={18} className="stage-arrow" />
      <div><span className="tile-icon tile-indigo"><Send size={18} /></span><span><strong>确认派单</strong><small>选择 Codex 或反重力</small></span></div>
      <ArrowRight size={18} className="stage-arrow" />
      <div><span className="tile-icon tile-teal"><ClipboardList size={18} /></span><span><strong>查看回执</strong><small>跟踪进度和验收结果</small></span></div>
    </div>
    <Panel>
      <SectionTitle title="接力记录"><span className="count-label">{handoffs.length} 项</span></SectionTitle>
      {workspace.error && <Notice>{workspace.error}</Notice>}
      {workspace.pending && !workspace.data ? <Loading /> : !handoffs.length ? <Empty title="还没有接力记录"
        detail="填写需求即可保存草稿，也可以先用模拟演练走一遍流程。"
        action={<Button onClick={() => setSelected("new")}><Plus size={16} />新建接力</Button>} /> :
        <div className="record-list">
          {handoffs.map(row => <div className="record-row" key={row.id}>
            <button className="record-main" type="button" onClick={() => setSelected(row)}>
              <span className="tile-icon tile-teal"><ArrowLeftRight size={18} /></span>
              <span className="row-text"><strong>{row.title}</strong><small>{targets[row.target]} · {row.target === "simulation" ? "合成项目" : row.project}</small></span>
              <span className="record-time">{displayTime(row.updated_at)}</span><Status state={row.state} />
            </button>
            <Menu label={"管理 " + row.title} items={[{
              label: "移除工作台记录", icon: <Trash2 size={16} />, danger: true, onSelect: () => setRemoving(row),
            }]} />
          </div>)}
        </div>}
    </Panel>
    <Panel>
      <SectionTitle title="反重力任务" />
      {node.error ? <Notice>{node.error}</Notice> : node.pending && !node.data ? <Loading /> : !node.data?.v40_tasks?.length ?
        <Empty title="暂无反重力任务" /> : <div className="record-list">
          {node.data.v40_tasks.slice(0, 12).map(task => <div className="record-row task-row" key={task.task_id}>
            <span className="tile-icon tile-indigo"><GitBranch size={17} /></span>
            <div className="row-text"><strong>{task.title}</strong><small>{task.project_id || task.project || task.task_id}</small></div>
            <Status state={task.state || ""} />
            <Button tone="quiet" onClick={() => openTask(task.task_id)}>审批与交付<ArrowRight size={15} /></Button>
          </div>)}
        </div>}
    </Panel>
    </>}
    {taskId && <AntigravityTaskDrawer key={taskId} taskId={taskId}
      project={handoffs.find(row => row.reference === taskId)?.project ||
        node.data?.v40_tasks?.find(task => task.task_id === taskId)?.project_id}
      claimReceipts={claimReceipts[taskId]}
      onClaim={(actor, receipt) => setClaimReceipts(previous => ({
        ...previous, [taskId]: { ...previous[taskId], [actor]: receipt },
      }))}
      onClose={() => onNavigate("relay")} onChange={() => { node.reload(); workspace.reload(); }} />}
    {!taskId && (selected || studio?.relaySeed) && <RelayDrawer key={studio?.relaySeed?.key ?? (selected === "new" ? "new" : selected?.id)} api={api} workspace={workspace}
      item={studio?.relaySeed || selected === "new" ? undefined : selected} seed={studio?.relaySeed}
      onClose={() => { setSelected(undefined); studio?.clearRelaySeed(); }} onChange={() => { workspace.reload(); node.reload(); }} onOpenTask={openTask} />}
    {removing && <RelayRemove api={api} row={removing} onClose={() => setRemoving(undefined)}
      onRemove={() => { setRemoving(undefined); workspace.reload(); }} />}
  </>;
}

function RelayDrawer({ api, workspace, item, seed, onClose, onChange, onOpenTask }: {
  api: Api; workspace: Resource<Workspace>; item?: Relay; seed?: RelaySeed; onClose: () => void; onChange: () => void; onOpenTask: (id: string) => void;
}) {
  const studio = useContext(StudioContext);
  const [record, setRecord] = useState(item);
  const [showReceipt, setShowReceipt] = useState(false);
  const [draft, setDraft] = useState<RelayInput>(() => item
    ? {
        title: item.title,
        requirement: item.requirement,
        plan: item.plan,
        target: item.target,
        project: item.project,
        privacy: item.privacy,
        source_refs: item.source_refs,
      }
    : seed
      ? {
          ...base,
          target: seed.target,
          requirement: seed.requirement,
          privacy: seed.privacy,
          source_refs: seed.sourceRefs,
        }
      : base);
  const [agent, setAgent] = useState("");
  const [busy, setBusy] = useState<"plan" | "save" | "dispatch">();
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [confirm, setConfirm] = useState(false);
  const [authorized, setAuthorized] = useState(false);
  const projects = useResource<Record<"codex" | "antigravity", string[]>>(api, "/api/studio/projects");
  const receipt = useResource<Receipt>(api, record?.reference ? "/api/studio/handoffs/" + record.id + "/receipt" : null);
  const editable = !record || record.state === "draft";
  const activeJob = ["queued", "running", "created"].includes(receipt.data?.state.toLowerCase() || "");
  useEffect(() => {
    if (!activeJob) return;
    const timer = window.setInterval(receipt.reload, 3500);
    return () => window.clearInterval(timer);
  }, [activeJob, receipt.reload]);
  const set = (update: Partial<RelayInput>) => {
    setDraft(value => ({ ...value, ...update }));
    setNotice("");
    setConfirm(false);
    setAuthorized(false);
  };
  const changed = !record || draft.title !== record.title || draft.requirement !== record.requirement
    || draft.plan !== record.plan || draft.target !== record.target
    || (draft.target !== "simulation" && draft.project !== record.project);
  const activeProjects = draft.target === "simulation" ? [] : projects.data?.[draft.target] || [];

  async function createPlan() {
    if (!agent || !draft.requirement.trim() || busy) return;
    setBusy("plan");
    setError("");
    try {
      const result = await api<{ content: string; privacy?: "standard" | "local_only" }>("/api/studio/plan", {
        method: "POST",
        body: {
          agent_id: agent,
          requirement: draft.requirement,
          target: draft.target,
          ...(draft.privacy ? { privacy: draft.privacy } : {}),
          ...(draft.source_refs?.length ? { source_refs: draft.source_refs } : {}),
        },
      });
      set({
        plan: result.content,
        privacy: result.privacy === "local_only" || draft.privacy === "local_only" ? "local_only" : draft.privacy,
      });
      setNotice("计划已生成，可以检查和编辑后保存。");
    } catch (reason) { setError(messageFor(reason)); }
    finally { setBusy(undefined); }
  }

  async function save(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!editable || busy) return;
    setBusy("save");
    setError("");
    try {
      const payload: Record<string, unknown> = {
        title: draft.title,
        requirement: draft.requirement,
        plan: draft.plan,
        target: draft.target,
        project: draft.project,
      };
      if (draft.privacy) payload.privacy = draft.privacy;
      if (draft.source_refs?.length) payload.source_refs = draft.source_refs;
      const row = await api<Relay>("/api/studio/handoffs" + (record ? "/" + record.id : ""),
        { method: record ? "PATCH" : "POST", body: payload });
      setRecord(row);
      setDraft({
        title: row.title,
        requirement: row.requirement,
        plan: row.plan,
        target: row.target,
        project: row.project,
        privacy: row.privacy,
        source_refs: row.source_refs,
      });
      setNotice("草稿已保存。");
      onChange();
    } catch (reason) { setError(messageFor(reason)); }
    finally { setBusy(undefined); }
  }

  async function dispatch() {
    if (!record || !authorized || busy) return;
    setBusy("dispatch");
    setError("");
    setNotice("");
    try {
      const body: Record<string, unknown> = { confirmed: true };
      if (record.revision != null) body.expected_revision = record.revision;
      const row = await api<Relay>("/api/studio/handoffs/" + record.id + "/dispatch", { method: "POST", body });
      setRecord(row);
      setConfirm(false);
      onChange();
    } catch (reason) {
      setError(messageFor(reason));
      onChange();
    } finally { setBusy(undefined); }
  }

  return <Modal open drawer title={record ? "接力详情" : "新建接力"} description="准备任务说明和执行计划，在提交前核对目标引擎。"
    onOpenChange={open => { if (!open && !busy) onClose(); }}>
    <form className="dialog-form" onSubmit={save}>
      <Field label="任务名称"><input autoFocus value={draft.title} maxLength={80} required disabled={!editable || Boolean(busy)}
        placeholder="输入能识别这项工作的名称" onChange={event => set({ title: event.target.value })} /></Field>
      <Field label="执行引擎"><Choice label="执行引擎" value={draft.target}
        options={Object.entries(targets).map(([value, label]) => ({ value, label }))}
        disabled={!editable || Boolean(busy)} onChange={target => set({ target: target as Engine, project: "" })} /></Field>
      {draft.target !== "simulation" && <Field label="项目" hint={projects.error || (activeProjects.length ? undefined : "此引擎暂无可选项目。")}>
        <Choice label="项目" value={draft.project} options={activeProjects.map(value => ({ value, label: value }))}
          disabled={!editable || Boolean(busy) || !activeProjects.length} onChange={project => set({ project })} />
      </Field>}
      <Field label="需求说明"><textarea value={draft.requirement} required rows={4} maxLength={300}
        disabled={!editable || Boolean(busy)} placeholder="说明要完成的内容和验收方式" onChange={event => set({ requirement: event.target.value })} /></Field>
      {editable && !!workspace.data?.agents.length && <div className="plan-controls">
        <Choice label="计划 Agent" value={agent} placeholder="选择计划 Agent"
          options={workspace.data.agents.map(row => ({ value: row.id, label: row.name }))}
          disabled={Boolean(busy)} onChange={setAgent} />
        <Button onClick={createPlan} disabled={!agent || !draft.requirement.trim() || Boolean(busy)}><Sparkles size={16} />
          {busy === "plan" ? "生成中" : "生成计划"}</Button>
      </div>}
      <Field label="执行计划" hint="可选，最多 350 字。">
        <textarea value={draft.plan} rows={5} maxLength={350} disabled={!editable || Boolean(busy)}
          placeholder="填写执行步骤或接收模型生成的计划" onChange={event => set({ plan: event.target.value })} />
      </Field>
      {error && <Notice>{error}</Notice>}
      {notice && <Notice kind="success">{notice}</Notice>}
      {record?.reference && <div className="receipt">
        <details className="activity-capsule">
          <summary><ChevronDown size={14} />执行回执 <Status state={receipt.data?.state || "submitted"} />
            {receipt.data?.elapsed != null && <span>{receipt.data.elapsed} 秒</span>}</summary>
          <div className="receipt-data">
            <code>{record.reference}</code>
            {receipt.error && <Notice>{receipt.error}</Notice>}
            {receipt.data ? <>
              {stageName[receipt.data.stage] && <span>{stageName[receipt.data.stage]}</span>}
              {receipt.data.checks !== null && <span>验收 {receipt.data.checks} 项</span>}
              {receipt.data.commit_id && <code>{receipt.data.commit_id.slice(0, 12)}</code>}
              {receipt.data.code && <small>{receipt.data.code}</small>}
            </> : receipt.pending && <Loading />}
            <Button tone="quiet" onClick={receipt.reload}>刷新状态</Button>
          </div>
        </details>
        {receipt.data && <Button tone="quiet" onClick={() => {
          if (!studio) { setShowReceipt(!showReceipt); return; }
          studio.openArtifact({
            id: "receipt_" + record.id,
            privacy: record.privacy,
            sourceRefs: [{ kind: "handoff", id: record.id, revision: record.revision }],
            title: record.title + " · 派单回执",
            text: JSON.stringify(receipt.data, null, 2),
            format: "json",
            language: "json",
          });
          onClose();
        }}><PanelRightOpen size={16} />{studio ? "在右侧画布打开" : "展开完整回执"}</Button>}
        {showReceipt && receipt.data && <pre>{JSON.stringify(receipt.data, null, 2)}</pre>}
        {record.target === "antigravity" && <Button tone="quiet" onClick={() => onOpenTask(record.reference)}>打开审批与交付<ArrowRight size={15} /></Button>}
      </div>}
      {confirm && <div className="confirm-box">
        <strong>{draft.target === "simulation" ? "提交模拟演练" : "确认提交给 " + targets[draft.target]}</strong>
        <p>{draft.target === "codex" ? "将通过现有额度规则选择账户，在隔离候选目录执行。"
          : draft.target === "antigravity" ? "任务将进入该项目的反重力人工审批流程。" : "将在合成项目中运行模拟任务。"}</p>
        <label className="check-field"><input type="checkbox" checked={authorized} onChange={event => setAuthorized(event.target.checked)} />
          我已检查需求、计划和目标项目</label>
      </div>}
      <div className="dialog-actions">
        <Button onClick={onClose} disabled={Boolean(busy)}>关闭</Button>
        {editable && <Button type="submit" disabled={Boolean(busy) || !changed || !draft.title.trim() || !draft.requirement.trim()
          || (draft.target !== "simulation" && !draft.project)}>{busy === "save" ? "正在保存" : "保存草稿"}</Button>}
        {record && !record.reference && !changed && (confirm ?
          <Button tone="primary" onClick={dispatch} disabled={!authorized || Boolean(busy)}><Check size={16} />{busy === "dispatch" ? "正在提交" : "确认提交"}</Button> :
          <Button tone="primary" onClick={() => setConfirm(true)} disabled={Boolean(busy)}><Send size={16} />{record.state === "draft" ? "准备派单" : "重试提交"}</Button>)}
      </div>
    </form>
  </Modal>;
}

function RelayRemove({ api, row, onClose, onRemove }: { api: Api; row: Relay; onClose: () => void; onRemove: () => void }) {
  const [pending, setPending] = useState(false);
  const [error, setError] = useState("");
  async function remove() {
    setPending(true);
    try {
      await api("/api/studio/handoffs/" + row.id, { method: "DELETE" });
      onRemove();
    } catch (reason) { setError(messageFor(reason)); }
    finally { setPending(false); }
  }
  return <Modal open title="移除工作台记录" description={"将从 Studio 移除「" + row.title + "」的接力记录。"}
    onOpenChange={open => { if (!open && !pending) onClose(); }}>
    {row.reference && <Notice kind="info">已提交的任务仍可在对应引擎查看。</Notice>}
    {error && <Notice>{error}</Notice>}
    <div className="dialog-actions"><Button onClick={onClose} disabled={pending}>取消</Button>
      <Button tone="danger" onClick={remove} disabled={pending}>确认移除</Button></div>
  </Modal>;
}
