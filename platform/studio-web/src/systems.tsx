import { Archive, ArrowUpRight, DatabaseBackup, HardDrive, History, Plus, RefreshCw, RotateCcw, Server, ShieldCheck } from "lucide-react";
import { useState } from "react";
import type { FormEvent } from "react";
import { diskSize, displayTime, messageFor, useResource } from "./api";
import type { Api } from "./api";
import type { PageProps } from "./app";
import type { Disk, Fleet, FleetItem, Items, Machine, MachineSnapshots, ReleaseStatus, Snapshot } from "./types";
import { Button, ButtonLink, Empty, Field, Loading, Meter, Modal, Notice, PageHeader, Panel, Pill, SectionTitle } from "./ui";

const vmState: Record<string, string> = {
  running: "运行中", stopped: "已关机", poweroff: "已关机", saved: "已保存", paused: "已暂停",
  unknown: "未上报", aborted: "已中止", active_unknown: "状态待确认", missing: "未注册",
};
const lifecycle: Record<string, string> = {
  WARMING: "预热中", PRODUCTION: "就绪", STANDBY: "待命", OFFLINE: "离线",
  QUARANTINED: "已隔离", DRAINING: "收尾中", UNKNOWN: "未上报",
};

export function MachinesPage({ api, identity, refresh, workshop = false }: PageProps & { workshop?: boolean }) {
  const managed = identity.fleet_enabled;
  const fleet = useResource<Fleet>(api, managed ? "/api/fleet/status" : null, refresh);
  const local = useResource<Items<Machine>>(api, managed ? null : "/v2/admin/local-vms", refresh);
  const [machine, setMachine] = useState<Machine>();
  const [selectedNode, setSelectedNode] = useState<string>();
  const node = fleet.data?.items.find(item => item.config.vm_id === selectedNode);
  const [resample, setResample] = useState(false);
  const [error, setError] = useState("");
  async function refreshStatus() {
    if (managed) { fleet.reload(); return; }
    setResample(true); setError("");
    try {
      await api("/v2/admin/local-vms/refresh", { method: "POST", body: {} });
      local.reload();
    } catch (reason) { setError(messageFor(reason)); }
    finally { setResample(false); }
  }
  return <>
    <PageHeader title={workshop ? "Fleet 集群管理" : "虚拟机"} description="查看节点状态、就绪情况和可用恢复点。"
      actions={<>
        {!workshop && <ButtonLink href="/legacy?view=local-vms" tone="quiet">{managed ? "Fleet 调度与策略" : "桌面环境管理"}<ArrowUpRight size={15} /></ButtonLink>}
        <Button onClick={refreshStatus} disabled={resample}><RefreshCw size={16} />刷新节点</Button>
      </>} />
    {managed && <Notice kind="info"><strong>{identity.fleet_read_only ? "Fleet 只读连接" : "Fleet 托管节点"}</strong><div>此处读取 Fleet 的节点状态与快照信息。</div></Notice>}
    {(error || fleet.error || local.error) && <Notice>{error || fleet.error || local.error}</Notice>}
    {managed && fleet.data?.telemetry && <Panel className="fleet-summary">
      <div><span className="tile-icon tile-teal"><ShieldCheck size={20} /></span><div><strong>当前活动节点</strong><small>{fleet.data.telemetry.lease?.live
        ? fleet.data.items.find(row => row.config.vm_id === fleet.data?.telemetry.lease?.owner_vm_id)?.config.node_label || "已分配"
        : "待分配"}</small></div></div>
      <div><span className="tile-icon tile-indigo"><Server size={20} /></span><div><strong>宿主可用内存</strong>
        <small>{fleet.data.telemetry.memory_available_gib == null ? "未上报" : fleet.data.telemetry.memory_available_gib + " GiB"}</small></div></div>
    </Panel>}
    {(managed ? fleet.pending && !fleet.data : local.pending && !local.data) && <Panel><Loading label="正在读取节点状态" /></Panel>}
    <div className="machine-grid">
      {managed ? fleet.data?.items.map(row => <Panel key={row.config.vm_id} className="machine-card">
        <div className="machine-head"><span className="tile-icon tile-indigo"><Server size={21} /></span><Pill tone={row.active ? "good" : "muted"}>{vmState[row.power_state] || "状态待确认"}</Pill></div>
        <h2>{row.config.node_label || row.config.vm_name}</h2><small>{row.config.vm_name}</small>
        <dl className="detail-list">
          <div><dt>就绪</dt><dd>{row.reported?.readiness_ok ? "检查通过" : lifecycle[row.reported?.lifecycle_stage || ""] || "待检查"}</dd></div>
          <div><dt>恢复点</dt><dd>{row.snapshot_pending ? "准备中" : row.snapshot || "未登记"}</dd></div>
        </dl>
        <Button tone="quiet" onClick={() => setSelectedNode(row.config.vm_id)}>节点详情</Button>
      </Panel>) : local.data?.items.map(row => <Panel key={row.name} className="machine-card">
        <div className="machine-head"><span className="tile-icon tile-indigo"><Server size={21} /></span><Pill tone={row.status === "running" ? "good" : "muted"}>{vmState[row.status] || "未采样"}</Pill></div>
        <h2>{row.name}</h2><small>{row.purpose || "本机虚拟机"}</small>
        <dl className="detail-list"><div><dt>内存</dt><dd>{row.memory_mb ? row.memory_mb + " MiB" : "—"}</dd></div></dl>
        <Button onClick={() => setMachine(row)}><History size={16} />管理快照</Button>
      </Panel>)}
    </div>
    {(managed ? fleet.data?.items.length === 0 : local.data?.items.length === 0) &&
      <Panel><Empty title="暂无已登记的虚拟机" /></Panel>}
    {machine && !managed && <MachineDrawer key={machine.name} api={api} machine={machine} onClose={() => setMachine(undefined)} />}
    {node && <FleetDrawer node={node} onClose={() => setSelectedNode(undefined)} />}
  </>;
}

const flag = (value?: boolean) => value == null ? "—" : value ? "是" : "否";

function FleetDrawer({ node, onClose }: { node: FleetItem; onClose: () => void }) {
  const { config, reported, incident } = node;
  const warm = config.warming_policy;
  const statuses = [
    ["节点状态", lifecycle[reported?.lifecycle_stage || ""] || reported?.lifecycle_stage],
    ["同步状态", reported?.sync_state], ["优先级", config.priority], ["时区", config.timezone],
    ["配置版本", config.config_version], ["已应用版本", reported?.applied_version], ["尝试版本", reported?.attempted_version],
    ["验证通过", flag(reported?.verify_pass)], ["已排空任务", flag(reported?.drained)],
    ["上次心跳", displayTime(reported?.heartbeat_at)], ["上次会话保存", displayTime(reported?.auth_saved_at)],
    ["冷却结束", displayTime(reported?.cooldown_until)], ["最近错误", reported?.last_error],
    ["已安装应用", reported?.installed_apps?.join("、")],
  ];
  const policies = [
    ["预热已启用", flag(warm?.enabled)], ["允许预热接力", flag(warm?.allow_failover)],
    ["每日预热上限", warm?.daily_limit], ["允许时段", warm ? warm.start_hour + " – " + warm.end_hour + " 时" : "—"],
    ["成熟度", reported?.maturity_score], ["自动故障接力", flag(config.auto_failover_enabled)],
    ["本机探测端口", config.local_probe_port], ["代理", config.proxy_uri_masked],
    ["脱敏出口地址", reported?.exit_ip_masked], ["网络延迟", reported?.latency_ms == null ? "—" : reported.latency_ms + " ms"],
  ];
  return <Modal open drawer title={config.node_label || config.vm_name} description="节点状态、养号策略和脱敏后的网络监控。"
    onOpenChange={open => { if (!open) onClose(); }}>
    <details open className="fleet-detail-section"><summary>状态与同步</summary><dl className="detail-list">
      {statuses.map(([label, value]) => <div key={label}><dt>{label}</dt><dd>{value ?? "—"}</dd></div>)}
    </dl></details>
    <details className="fleet-detail-section"><summary>养号、风控与网络</summary><dl className="detail-list">
      {policies.map(([label, value]) => <div key={label}><dt>{label}</dt><dd>{value ?? "—"}</dd></div>)}
    </dl>
    {incident && <div className="callout"><div><strong>{incident.severity} · {incident.code}</strong><p>{incident.message}</p>
      <small>{displayTime(incident.timestamp)}</small></div></div>}
    </details>
    <div className="dialog-actions"><ButtonLink href="/legacy?view=local-vms">打开 Fleet 管理<ArrowUpRight size={15} /></ButtonLink></div>
  </Modal>;
}

function MachineDrawer({ api, machine, onClose }: { api: Api; machine: Machine; onClose: () => void }) {
  const state = useResource<MachineSnapshots>(api, "/v2/admin/local-vms/snapshots?name=" + encodeURIComponent(machine.name));
  const [snapshot, setSnapshot] = useState<{ id: string; name: string }>();
  const [label, setLabel] = useState("");
  const [check, setCheck] = useState("");
  const [pending, setPending] = useState(false);
  const [note, setNote] = useState("");
  const [error, setError] = useState("");
  async function execute(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!state.data?.powered_off || pending) return;
    const payload = snapshot ? { name: machine.name, snapshot_id: snapshot.id, confirm_vm: check, confirmed: true }
      : { name: machine.name, snapshot_name: label.trim() };
    setPending(true); setError(""); setNote("");
    try {
      await api("/v2/admin/local-vms/snapshots/" + (snapshot ? "restore" : "take"), { method: "POST", body: payload });
      setNote(snapshot ? "虚拟机已恢复到所选快照。" : "虚拟机快照已保存。");
      setSnapshot(undefined); setCheck(""); setLabel(""); state.reload();
    } catch (reason) { setError(messageFor(reason)); }
    finally { setPending(false); }
  }
  const allowed = state.data?.powered_off === true;
  return <Modal open drawer title={machine.name + " 的快照"} description="虚拟机关机后可以创建恢复点或回滚。"
    onOpenChange={open => { if (!open && !pending) onClose(); }}>
    {state.error && <Notice>{state.error}</Notice>}
    {state.pending && !state.data && <Loading />}
    {state.data && !allowed && <Notice kind="info">虚拟机当前未完全关机。</Notice>}
    {state.data?.snapshots.length ? <div className="record-list">{state.data.snapshots.map(row =>
      <div className="snapshot-row" key={row.id}><span className="tile-icon tile-indigo"><Archive size={17} /></span>
        <span className="row-text"><strong>{row.name}</strong></span>
        <Button tone="quiet" disabled={!allowed || pending} onClick={() => { setSnapshot(row); setCheck(""); }}>恢复</Button>
      </div>)}</div> : state.data && <Empty title="暂无虚拟机快照" />}
    <form className="dialog-form mt-5" onSubmit={execute}>
      {snapshot ? <Field label={"输入虚拟机名称以恢复「" + snapshot.name + "」"}>
        <input value={check} maxLength={80} required placeholder={machine.name} onChange={event => setCheck(event.target.value)} /></Field>
        : <Field label="新快照名称"><input value={label} required maxLength={64} placeholder="例如 Clean-Ready" onChange={event => setLabel(event.target.value)} /></Field>}
      {error && <Notice>{error}</Notice>}{note && <Notice kind="success">{note}</Notice>}
      <div className="dialog-actions">
        {snapshot && <Button onClick={() => { setSnapshot(undefined); setCheck(""); }} disabled={pending}>取消恢复</Button>}
        <Button type="submit" tone={snapshot ? "danger" : "primary"} disabled={!allowed || pending || (snapshot ? check !== machine.name : !label.trim())}>
          {pending ? "正在处理" : snapshot ? "确认恢复" : "创建快照"}</Button>
      </div>
    </form>
  </Modal>;
}

export type StorageAction = { kind: "capture" } | { kind: "restore"; item: Snapshot; revision: number }
  | { kind: "release"; id: string; current: string | null };

export function StoragePage({ api, workspace, refresh }: PageProps) {
  const disk = useResource<Disk>(api, "/api/studio/storage", refresh);
  const snapshots = useResource<Items<Snapshot>>(api, "/api/studio/snapshots", refresh);
  const releases = useResource<ReleaseStatus>(api, "/api/studio/releases", refresh);
  const [action, setAction] = useState<StorageAction>();
  const [notice, setNotice] = useState("");
  const [switched, setSwitched] = useState(false);
  const current = releases.data?.release ?? null;
  return <>
    <PageHeader title="存储与快照" description="管理 E 盘工作台数据、快照和前端发布版本。" />
    {notice && <Notice kind="success">{notice}{switched && <Button tone="quiet" onClick={() => location.reload()}>载入当前版本</Button>}</Notice>}
    <Panel className="disk-panel">
      <SectionTitle title={disk.data?.drive ? disk.data.drive.replace(":", "") + " 盘工作台存储" : "工作台存储"}>
        <span className="tile-icon tile-indigo"><HardDrive size={19} /></span>
      </SectionTitle>
      {disk.error ? <Notice>{disk.error}</Notice> : !disk.data ? <Loading /> : <>
        <div className="disk-numbers"><div><strong>{diskSize(disk.data.free_bytes)}</strong><small>可用空间</small></div>
          <div><strong>{diskSize(disk.data.total_bytes)}</strong><small>磁盘总容量</small></div></div>
        <Meter value={disk.data.used_bytes / Math.max(1, disk.data.total_bytes) * 100} label="磁盘已用比例" />
        <div className="disk-path"><code>{disk.data.root}</code><span>已用 {diskSize(disk.data.used_bytes)}</span></div>
      </>}
    </Panel>
    <Panel>
      <SectionTitle title="工作台快照"><Button onClick={() => setAction({ kind: "capture" })}><Plus size={16} />创建快照</Button></SectionTitle>
      <p className="panel-description">包含 Agent 配置和接力记录。执行回滚前会自动保存当前工作台。</p>
      {snapshots.error ? <Notice>{snapshots.error}</Notice> : snapshots.pending && !snapshots.data ? <Loading /> :
        !snapshots.data?.items.length ? <Empty title="暂无工作台快照" /> : <div className="record-list">
          {snapshots.data.items.map(item => <div className="snapshot-row" key={item.id}>
            <span className="tile-icon tile-teal"><DatabaseBackup size={18} /></span>
            <span className="row-text"><strong>{item.label}</strong><small>{displayTime(item.created_at)} · {item.agents} 个 Agent · {item.handoffs} 项接力</small></span>
            <Button onClick={() => {
              if (workspace.data) setAction({ kind: "restore", item, revision: workspace.data.revision });
            }} disabled={!workspace.data || workspace.pending}><RotateCcw size={15} />回滚</Button>
          </div>)}
        </div>}
    </Panel>
    <Panel>
      <SectionTitle title="前端发布快照">{current && <Pill tone="good">当前版本 {current.slice(0, 8)}</Pill>}</SectionTitle>
      <p className="panel-description">选择通过校验的构建切换前端。页面刷新后会载入选中的版本。</p>
      {releases.error ? <Notice>{releases.error}</Notice> : releases.pending && !releases.data ? <Loading /> :
        !releases.data?.items.length ? <Empty title="暂无发布快照" /> : <div className="record-list">
          {releases.data.items.map(item => <div className="snapshot-row" key={item.id}>
            <span className="tile-icon tile-violet"><Archive size={18} /></span>
            <span className="row-text"><strong>{item.id.slice(0, 12)}</strong><small>{displayTime(item.created_at)}</small></span>
            {current === item.id ? <Pill tone="good">当前使用</Pill> :
              <Button disabled={releases.pending} onClick={() => setAction({ kind: "release", id: item.id, current })}><RotateCcw size={15} />切换到此版本</Button>}
          </div>)}
        </div>}
    </Panel>
    {action && <StorageDialog api={api} action={action} onClose={() => setAction(undefined)} onDone={() => {
      setNotice(action.kind === "capture" ? "工作台快照已保存。" : action.kind === "restore" ? "工作台已回滚，恢复前的状态也已保存。" : "前端版本已切换。");
      setSwitched(action.kind === "release");
      setAction(undefined);
      workspace.reload(); snapshots.reload(); releases.reload();
    }} />}
  </>;
}

export function StorageDialog({ api, action, onClose, onDone }: { api: Api; action: StorageAction; onClose: () => void; onDone: () => void }) {
  const [entry, setEntry] = useState("");
  const [pending, setPending] = useState(false);
  const [error, setError] = useState("");
  const capture = action.kind === "capture";
  const phrase = action.kind === "restore" ? "回滚工作台" : "切换前端版本";
  const canSubmit = capture ? Boolean(entry.trim()) : entry === phrase;
  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!canSubmit || pending) return;
    setPending(true); setError("");
    try {
      if (action.kind === "capture") await api("/api/studio/snapshots", { method: "POST", body: { label: entry.trim() } });
      else if (action.kind === "restore") await api("/api/studio/snapshots/restore", {
        method: "POST", body: { id: action.item.id, revision: action.revision, confirmation: entry },
      });
      else await api("/api/studio/releases/activate", { method: "POST", body: { id: action.id, current: action.current, confirmation: entry } });
      onDone();
    } catch (reason) { setError(messageFor(reason)); }
    finally { setPending(false); }
  }
  const description = action.kind === "capture" ? "保存当前 Agent 配置和接力记录。"
    : action.kind === "restore" ? "将工作台恢复到「" + action.item.label + "」。当前状态会先保存为独立快照。"
    : "使用构建 " + action.id.slice(0, 12) + " 响应后续页面请求。";
  return <Modal open title={capture ? "创建工作台快照" : phrase} description={description}
    onOpenChange={open => { if (!open && !pending) onClose(); }}>
    <form className="dialog-form" onSubmit={submit}>
      <Field label={capture ? "快照名称" : "输入「" + phrase + "」以确认"}><input autoFocus required value={entry} maxLength={80}
        placeholder={capture ? "例如 周五交付前" : phrase} onChange={event => setEntry(event.target.value)} /></Field>
      {error && <Notice>{error}</Notice>}
      <div className="dialog-actions"><Button onClick={onClose} disabled={pending}>取消</Button>
        <Button type="submit" tone={capture ? "primary" : "danger"} disabled={!canSubmit || pending}>
          {pending ? "正在处理" : capture ? "保存快照" : action.kind === "restore" ? "确认回滚" : "确认切换"}</Button></div>
    </form>
  </Modal>;
}
