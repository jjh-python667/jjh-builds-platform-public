import {
  Check, ChevronDown, ExternalLink, Lock, Pause, Plus, RefreshCw, Send, Sparkles,
} from "lucide-react";
import { useState } from "react";
import type { FormEvent } from "react";
import { displayTime, messageFor, useResource } from "./api";
import type { Api } from "./api";
import type { AutonomySummary, BusinessTask, Items, ManagedAccount } from "./types";
import { Button, Choice, Field, Notice, Pill } from "./ui";
import { WorkshopDetails, WorkshopDrawer, WorkshopHeading, WorkshopKpis, WorkshopSearch, WorkshopTable } from "./workshop-ui";

const poolTone: Record<ManagedAccount["pool"], "good" | "indigo" | "warn" | "bad" | "muted"> = {
  pro_business: "good",
  warming: "indigo",
  cooling: "warn",
  attention: "bad",
  paused: "muted",
};

const taskStateLabel: Record<BusinessTask["state"], string> = {
  queued: "排队中",
  running: "执行中",
  migrating: "自动换号中",
  succeeded: "已完成",
  blocked_no_account: "待可用账号",
  awaiting_reconciliation: "待对账确认",
  failed: "未完成",
};

const taskTone = (task: BusinessTask): "good" | "warn" | "muted" | "indigo" => {
  if (task.state === "succeeded") return "good";
  if (task.state === "blocked_no_account" || task.state === "awaiting_reconciliation") return "warn";
  if (task.state === "running" || task.state === "migrating") return "indigo";
  return "muted";
};

export function AutonomyPanel({
  api,
  refresh = 0,
  onChanged,
  workshop = false,
  tabs,
}: {
  api: Api;
  refresh?: number;
  onChanged?: () => void;
  workshop?: boolean;
  tabs?: React.ReactNode;
}) {
  const [tick, setTick] = useState(0);
  const effectiveTick = tick + refresh;
  const summary = useResource<AutonomySummary>(api, "/api/studio/autonomy/summary", effectiveTick);
  const accounts = useResource<Items<ManagedAccount>>(api, "/api/studio/autonomy/accounts", effectiveTick);
  const tasks = useResource<Items<BusinessTask>>(api, "/api/studio/autonomy/tasks", effectiveTick);

  const [filter, setFilter] = useState("all");
  const [search, setSearch] = useState("");
  const [selected, setSelected] = useState("");
  const [taskId, setTaskId] = useState("");
  const [checked, setChecked] = useState<string[]>([]);
  const [adding, setAdding] = useState(false);
  const [label, setLabel] = useState("");
  const [profileId, setProfileId] = useState("");
  const [proxyEndpoint, setProxyEndpoint] = useState("");
  const [tier, setTier] = useState("pro");

  const [taskOpen, setTaskOpen] = useState(false);
  const [taskTitle, setTaskTitle] = useState("");
  const [taskInput, setTaskInput] = useState("");

  const [busyId, setBusyId] = useState("");
  const [feedback, setFeedback] = useState<{ kind: "info" | "success" | "error"; text: string }>();

  const reloadAll = () => {
    setTick(n => n + 1);
    onChanged?.();
  };

  async function enrollAccount(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!label.trim() || !profileId.trim() || !proxyEndpoint.trim() || busyId) return;
    setBusyId("enroll");
    setFeedback(undefined);
    try {
      await api("/api/studio/autonomy/accounts", {
        method: "POST",
        body: {
          label: label.trim(),
          profile_id: profileId.trim(),
          proxy_endpoint: proxyEndpoint.trim(),
          entitlement_tier: tier,
          managed_locked: true,
          login_verified: true,
        },
      });
      setLabel("");
      setProfileId("");
      setProxyEndpoint("");
      setAdding(false);
      setFeedback({ kind: "success", text: "账号已锁定纳管，后台已开始自动运转。" });
      reloadAll();
    } catch (reason) {
      setFeedback({ kind: "error", text: messageFor(reason) });
    } finally {
      setBusyId("");
    }
  }

  async function toggleManaged(account: ManagedAccount) {
    if (busyId) return;
    setBusyId("toggle:" + account.account_id);
    setFeedback(undefined);
    try {
      const nextLocked = !account.managed_locked;
      await api("/api/studio/autonomy/accounts/" + account.account_id + "/toggle", {
        method: "POST",
        body: { locked: nextLocked },
      });
      setFeedback({
        kind: "info",
        text: nextLocked
          ? `「${account.label}」已锁定托管，自动维持养号与业务分流。`
          : `「${account.label}」已暂停托管。`,
      });
      reloadAll();
    } catch (reason) {
      setFeedback({ kind: "error", text: messageFor(reason) });
    } finally {
      setBusyId("");
    }
  }

  async function openIsolatedEnv(account: ManagedAccount) {
    if (busyId) return;
    setBusyId("launch:" + account.account_id);
    setFeedback(undefined);
    try {
      const result = await api<{ launched: boolean; entry_url: string; detail: string }>(
        "/api/studio/autonomy/accounts/" + account.account_id + "/launch",
        { method: "POST", body: {} },
      );
      setFeedback({ kind: "info", text: result.detail });
      if (!result.launched && result.entry_url) {
        window.open(result.entry_url, "_blank", "noopener,noreferrer");
      }
    } catch (reason) {
      setFeedback({ kind: "error", text: messageFor(reason) });
    } finally {
      setBusyId("");
    }
  }

  async function resolveHuman(account: ManagedAccount) {
    if (busyId) return;
    setBusyId("resolve:" + account.account_id);
    setFeedback(undefined);
    try {
      await api("/api/studio/autonomy/accounts/" + account.account_id + "/resolve", {
        method: "POST",
        body: { restore_proxy: true },
      });
      setFeedback({ kind: "success", text: `「${account.label}」确认完成，已恢复自动托管。` });
      reloadAll();
    } catch (reason) {
      setFeedback({ kind: "error", text: messageFor(reason) });
    } finally {
      setBusyId("");
    }
  }

  async function submitBusinessTask(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!taskTitle.trim() || !taskInput.trim() || busyId) return;
    setBusyId("task");
    setFeedback(undefined);
    try {
      const receipt = await api<BusinessTask>("/api/studio/autonomy/tasks", {
        method: "POST",
        body: {
          title: taskTitle.trim(),
          input_context: taskInput.trim(),
          task_type: "pro_coding",
          pro_required: true,
        },
      });
      setTaskTitle("");
      setTaskInput("");
      setTaskOpen(false);
      setFeedback({
        kind: receipt.state === "succeeded" ? "success" : "info",
        text: receipt.state === "succeeded"
          ? (receipt.quiet_footnote || `「${receipt.title}」已由高权益账号顺利交付。`)
          : receipt.last_note || "业务单已暂存进度，待可用账号恢复后继续。",
      });
      reloadAll();
    } catch (reason) {
      setFeedback({ kind: "error", text: messageFor(reason) });
    } finally {
      setBusyId("");
    }
  }

  const accountItems = accounts.data?.items || [];
  const taskItems = tasks.data?.items || [];
  const executorConfigured = summary.data?.executor_configured === true;
  const executorLabel = summary.data?.executor_status_label || (executorConfigured ? "真实执行器已就绪" : "待配置真实执行器");
  const headline = summary.data?.capsule_text || "尚未纳管账号 · 完成后自动养号并自动分流高权益业务";

  const accountForm = <form className="autonomy-inline-form" onSubmit={enrollAccount}>
      <Field label="账号名称">
        <input required maxLength={48} value={label} placeholder="例如 Pro 主力号-1"
          onChange={event => setLabel(event.target.value)} />
      </Field>
      <div className="autonomy-form-grid">
        <Field label="独立隔离环境标识">
          <input required maxLength={64} value={profileId} placeholder="例如 profile_pro_01"
            onChange={event => setProfileId(event.target.value)} />
        </Field>
        <Field label="绑定独立代理（禁止裸连）">
          <input required maxLength={120} value={proxyEndpoint} placeholder="例如 socks5://198.51.100.11:1080"
            onChange={event => setProxyEndpoint(event.target.value)} />
        </Field>
      </div>
      <Field label="初始权益等级">
        <Choice label="初始权益等级" value={tier} onChange={setTier} options={[
          { value: "pro_max", label: "Pro Max（优先承接）" },
          { value: "pro", label: "Pro（承接业务）" },
          { value: "plus", label: "Plus（高阶承接）" },
          { value: "standard", label: "标准（自动养号）" },
        ]} />
      </Field>
      <div className="dialog-actions">
        <Button tone="quiet" onClick={() => setAdding(false)}>取消</Button>
        <Button type="submit" tone="primary" disabled={busyId === "enroll"}>
          <Lock size={14} />{busyId === "enroll" ? "正在锁定" : "锁定托管"}
        </Button>
      </div>
    </form>;

  const taskForm = <form className="autonomy-inline-form" onSubmit={submitBusinessTask}>
        <Field label="业务名称">
          <input required maxLength={80} value={taskTitle} placeholder="例如 生成季度架构审查交付包"
            onChange={event => setTaskTitle(event.target.value)} />
        </Field>
        <Field label="任务说明" hint="后台自动挑选最合适的高权益健康账号承接，中途波动自动无损续跑。">
          <textarea required rows={3} maxLength={2400} value={taskInput} placeholder="描述要完成的真实业务目标与验收要点"
            onChange={event => setTaskInput(event.target.value)} />
        </Field>
        <div className="dialog-actions">
          <Button tone="quiet" onClick={() => setTaskOpen(false)}>取消</Button>
          <Button type="submit" tone="primary" disabled={busyId === "task"}>
            <Send size={14} />{busyId === "task" ? "正在承接" : "自动派单执行"}
          </Button>
        </div>
      </form>;

  if (workshop) {
    const counts = summary.data;
    const account = accountItems.find(item => item.account_id === selected);
    const task = taskItems.find(item => item.task_id === taskId);
    const visible = accountItems.filter(item => (filter === "all" || filter === "managed" && item.managed_locked ||
      filter === "warming" && item.pool === "warming" || filter === "attention" && item.needs_human)
      && (item.label + " " + item.profile_id).toLowerCase().includes(search.trim().toLowerCase()));
    const selectedItems = visible.filter(item => checked.includes(item.account_id));
    const mark = (id: string, on: boolean) => setChecked(previous => on ? [...new Set([...previous, id])] : previous.filter(value => value !== id));
    const batch = async (locked: boolean) => {
      if (busyId || !selectedItems.length) return;
      setBusyId("batch");
      let changed = 0;
      let failed = 0;
      try {
        for (const item of selectedItems.filter(item => item.managed_locked !== locked)) {
          try {
            await api("/api/studio/autonomy/accounts/" + item.account_id + "/toggle", { method: "POST", body: { locked } });
            changed++;
          } catch { failed++; }
        }
        setFeedback({ kind: failed ? "error" : "success", text: "已更新 " + changed + " 个账号" + (failed ? "，失败 " + failed + " 个。" : "。") });
        reloadAll();
      } finally { setBusyId(""); }
    };
    return <>
      <WorkshopHeading title="养号与账号池" description="查看托管账号、额度与独立出口，处理需要人工确认的状态。"
        action="纳管账号" onAction={() => { setFeedback(undefined); setAdding(true); }}/>
      <WorkshopKpis current={filter} onSelect={setFilter} items={[
        { id: "all", label: "账号总数", value: counts?.total_accounts ?? "—" }, { id: "managed", label: "正在托管", value: counts?.managed_count ?? "—" },
        { id: "warming", label: "预热中", value: counts?.warming_count ?? "—" }, { id: "attention", label: "待人工确认", value: counts?.attention_count ?? "—" },
      ]}/>
      {tabs}
      <WorkshopTable title="托管账号" columns={["账号", "选择", "权益", "托管状态", "剩余额度", "独立出口"]}
        pending={accounts.pending} status={accounts.error || feedback?.text} tools={<>
          <WorkshopSearch value={search} onChange={setSearch} label="搜索账号或环境"/>
          <Button onClick={reloadAll}>刷新状态</Button>
          <Button disabled={Boolean(busyId) || !selectedItems.some(item => item.managed_locked)} onClick={() => void batch(false)}>批量暂停</Button>
          <Button disabled={Boolean(busyId) || !selectedItems.some(item => !item.managed_locked)} onClick={() => void batch(true)}>批量托管</Button>
        </>}
        empty="当前工作区尚无符合条件的托管账号。"
        rows={visible.map(item => ({ id: item.account_id, open: () => setSelected(item.account_id), cells: [item.label,
          <input type="checkbox" aria-label={"选中 " + item.label} checked={checked.includes(item.account_id)} onChange={event => mark(item.account_id, event.target.checked)}/>,
          item.tier_label, <Pill tone={poolTone[item.pool]}>{item.status_label}</Pill>, item.remaining_quota_pct + "%", item.proxy_masked] }))}/>
      <WorkshopTable title="业务承接" columns={["业务单", "状态", "执行进度", "当前账号"]}
        status={tasks.error || executorLabel} pending={tasks.pending}
        tools={executorConfigured ? <Button onClick={() => { setFeedback(undefined); setTaskOpen(true); }}>发起业务单</Button> : undefined}
        rows={taskItems.map(item => ({ id: item.task_id, open: () => setTaskId(item.task_id), cells: [item.title,
          <Pill tone={taskTone(item)}>{taskStateLabel[item.state]}</Pill>, item.completed_count + " / " + item.total_steps, item.current_account_label || "待分配"] }))}/>
      {adding && <WorkshopDrawer title="纳管账号" description="绑定已有隔离环境与独立代理。" close={() => setAdding(false)}>
        {accountForm}{feedback && <Notice kind={feedback.kind}>{feedback.text}</Notice>}</WorkshopDrawer>}
      {account && <WorkshopDrawer title={account.label} description="账号托管与隔离环境" close={() => { setSelected(""); setFeedback(undefined); }}>
        <WorkshopDetails rows={[["环境标识", account.profile_id], ["权益", account.tier_label], ["池状态", account.status_label], ["剩余额度", account.remaining_quota_pct + "%"],
          ["健康度", account.health_pct + "%"], ["独立出口", account.proxy_masked], ["代理状态", account.proxy_ready ? "已就绪" : "待检查"],
          ["人工确认原因", account.human_reason || "—"], ["更新时间", displayTime(account.updated_at)]]}/>
        <div className="dialog-actions"><Button disabled={Boolean(busyId)} onClick={() => void toggleManaged(account)}>{account.managed_locked ? "暂停托管" : "锁定托管"}</Button>
          <Button disabled={Boolean(busyId)} onClick={() => void openIsolatedEnv(account)}>打开隔离环境</Button>
          {account.needs_human && <Button disabled={Boolean(busyId)} onClick={() => void resolveHuman(account)}>已完成确认</Button>}</div>
        {feedback && <Notice kind={feedback.kind}>{feedback.text}</Notice>}
      </WorkshopDrawer>}
      {executorConfigured && taskOpen && <WorkshopDrawer title="发起业务单" description="填写业务目标与验收标准。" close={() => setTaskOpen(false)}>
        {taskForm}{feedback && <Notice kind={feedback.kind}>{feedback.text}</Notice>}</WorkshopDrawer>}
      {task && <WorkshopDrawer title={task.title} description="业务执行与交付回执" close={() => setTaskId("")}>
        <WorkshopDetails rows={[["状态", taskStateLabel[task.state]], ["执行进度", task.completed_count + " / " + task.total_steps],
          ["当前承接", task.current_account_label], ["最近更新", displayTime(task.updated_at)], ["备注", task.quiet_footnote]]}/>
        {task.deliverable && <details><summary>查看交付结果</summary><pre>{task.deliverable}</pre></details>}
      </WorkshopDrawer>}
    </>;
  }

  return <div className="autonomy-section" aria-label="全自动托管与业务承接">
    <div className="autonomy-banner">
      <div className="autonomy-banner-text">
        <strong>全自动托管</strong>
        <p>{headline}</p>
      </div>
      <div className="autonomy-banner-actions">
        <button type="button" className="icon-button" aria-label="刷新托管状态" title="刷新状态"
          onClick={reloadAll}><RefreshCw size={15} /></button>
        <Button tone="quiet" onClick={() => setAdding(open => !open)}>
          <Plus size={14} />{adding ? "收起" : "纳管账号"}
        </Button>
      </div>
    </div>

    {feedback && <Notice kind={feedback.kind}>{feedback.text}</Notice>}

    {adding && accountForm}

    {accountItems.length > 0 && <div className="autonomy-list">
      {accountItems.map(account => <div key={account.account_id} className="autonomy-card">
        <div className="autonomy-card-main">
          <div className="autonomy-card-head">
            <strong>{account.label}</strong>
            <span className="autonomy-tier-tag">{account.tier_label}</span>
            <Pill tone={poolTone[account.pool]}>{account.status_label}</Pill>
          </div>
          <small className="autonomy-meta">
            剩余额度 {account.remaining_quota_pct}% · 独立出口 {account.proxy_masked}
          </small>
          {account.needs_human && <div className="autonomy-attention">
            <span>{account.human_reason}</span>
            <div className="autonomy-attention-actions">
              <Button tone="quiet" disabled={Boolean(busyId)} onClick={() => openIsolatedEnv(account)}>
                <ExternalLink size={13} />打开隔离环境
              </Button>
              <Button tone="primary" disabled={Boolean(busyId)} onClick={() => resolveHuman(account)}>
                <Check size={13} />已完成确认
              </Button>
            </div>
          </div>}
        </div>
        <Button
          tone={account.managed_locked ? "quiet" : "secondary"}
          disabled={busyId === "toggle:" + account.account_id}
          onClick={() => toggleManaged(account)}
        >
          {account.managed_locked ? <><Pause size={13} />暂停托管</> : <><Lock size={13} />锁定托管</>}
        </Button>
      </div>)}
    </div>}

    <div className="autonomy-business-box">
      <div className="autonomy-subhead">
        <span><Sparkles size={14} />Pro 真实业务自动承接</span>
        {executorConfigured ? (
          <Button tone="quiet" onClick={() => setTaskOpen(open => !open)}>
            <Send size={13} />{taskOpen ? "收起" : "发起业务单"}
          </Button>
        ) : (
          <Pill tone="muted">{executorLabel}</Pill>
        )}
      </div>

      {!executorConfigured && (
        <small className="autonomy-meta">当前未接入真实生产执行器，已自动关闭真实业务承接（仅保留账号隔离与状态观测）。</small>
      )}

      {executorConfigured && taskOpen && taskForm}

      {taskItems.length > 0 && <div className="autonomy-task-list">
        {taskItems.slice(0, 5).map(task => <div key={task.task_id} className="autonomy-task-card">
          <div className="autonomy-card-head">
            <strong>{task.title}</strong>
            <Pill tone={taskTone(task)}>{taskStateLabel[task.state]}</Pill>
          </div>
          <small className="autonomy-meta">
            进度 {task.completed_count}/{task.total_steps} · 当前承接：{task.current_account_label || "待分配"} · {displayTime(task.updated_at)}
          </small>
          {task.deliverable && <details className="autonomy-deliverable">
            <summary><ChevronDown size={13} />查看交付结果</summary>
            <pre>{task.deliverable}</pre>
          </details>}
          {task.quiet_footnote && <p className="autonomy-footnote">{task.quiet_footnote}</p>}
        </div>)}
      </div>}
    </div>
  </div>;
}
