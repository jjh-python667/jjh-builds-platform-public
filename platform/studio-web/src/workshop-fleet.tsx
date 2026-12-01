
import { useEffect, useState, type FormEvent } from "react";
import { displayTime, useResource, type Api } from "./api";
import type { Fleet, FleetIncident, FleetItem, Identity } from "./types";
import { Button, Field, Modal, Pill } from "./ui";
import { WorkshopDetails, WorkshopDrawer, WorkshopHeading, WorkshopKpis, WorkshopSearch, WorkshopTable, useWorkshopAction } from "./workshop-ui";

const power: Record<string, string> = { running: "运行中", poweroff: "已关机", stopped: "已关机", saved: "已保存", paused: "已暂停", missing: "未注册" };
const lifecycle: Record<string, string> = { WARMING: "预热中", PRODUCTION: "就绪", STANDBY: "待命", OFFLINE: "离线", QUARANTINED: "已隔离", DRAINING: "收尾中" };
const statusOf = (node: FleetItem) => power[node.power_state] || "待确认";
const nodeName = (node: FleetItem) => node.config.node_label || node.config.vm_name || node.config.vm_id;

export function FleetWorkshop({ api, identity }: { api: Api; identity: Identity }) {
  const resource = useResource<Fleet>(api, identity.fleet_enabled ? "/api/fleet/status" : null);
  const [filter, setFilter] = useState("all");
  const [search, setSearch] = useState("");
  const [selected, setSelected] = useState("");
  const [incident, setIncident] = useState<FleetIncident>();
  const [failover, setFailover] = useState(false);
  const operation = useWorkshopAction();
  const rows = resource.data?.items ?? [];
  const readOnly = Boolean(identity.fleet_read_only);
  const selectedNode = rows.find(row => row.config.vm_id === selected);
  const owner = resource.data?.telemetry?.lease;
  const active = rows.find(row => row.config.vm_id === owner?.owner_vm_id);
  const ready = rows.filter(row => row.reported?.readiness_ok);
  const incidents = rows.filter(row => row.incident || row.reported?.lifecycle_stage === "QUARANTINED");
  const count = (value: number) => resource.data ? value : "—";
  return <>
    <WorkshopHeading title="Fleet 集群管理" description="查看节点、活动租约、恢复点和故障接力状态。"
      action="刷新集群" onAction={resource.reload}/>
    <WorkshopKpis current={filter} onSelect={setFilter} items={[
      { id: "all", label: "集群节点", value: count(rows.length) }, { id: "ready", label: "就绪节点", value: count(ready.length) },
      { id: "lease", label: "活动租约", value: owner?.live ? active ? nodeName(active) : "已分配" : resource.data ? "待分配" : "—" },
      { id: "incident", label: "异常与隔离", value: count(incidents.length) },
    ]}/>
    <WorkshopTable title="节点调度" columns={["节点", "电源", "就绪", "同步", "恢复点", "优先级"]}
      pending={resource.pending} status={resource.error || operation.status || (readOnly ? "Fleet 当前以只读模式连接，调度写入由部署保护。" : "")}
      tools={<><WorkshopSearch value={search} onChange={setSearch} label="搜索节点"/>
        <Button disabled={readOnly || !identity.fleet_enabled} onClick={() => setFailover(true)}>手动故障接力</Button></>}
      empty={identity.fleet_enabled ? undefined : "当前运行实例未配置 Fleet 管理器。"}
      rows={rows.filter(node => (filter === "all" || filter === "ready" && ready.includes(node) || filter === "lease" && owner?.live && node === active ||
        filter === "incident" && incidents.includes(node)) && (nodeName(node) + node.config.vm_name).toLowerCase().includes(search.trim().toLowerCase()))
        .map(node => ({ id: node.config.vm_id, open: () => setSelected(node.config.vm_id), cells: [
          nodeName(node), statusOf(node), node.reported?.readiness_ok ? "通过" : lifecycle[node.reported?.lifecycle_stage || ""] || "待检查",
          node.reported?.sync_state || "未上报", node.snapshot_pending ? "准备中" : node.snapshot || "未登记", node.config.priority ?? "—",
        ] }))}/>
    <section className="workshop-panel"><header><h2>宿主资源</h2></header>
      <div className="workshop-resource"><span>可用内存</span> <strong>{resource.data?.telemetry?.memory_available_gib ?? "—"} GiB</strong>
        <span>总内存</span> <strong>{resource.data?.telemetry?.memory_total_gib ?? "—"} GiB</strong>
        <span>租约时限</span> <strong>{owner?.ttl_seconds ?? "—"} s</strong>
        <span>内存模式</span> <strong>{resource.data?.telemetry?.memory_mode ?? "—"}</strong></div>
    </section>
    <WorkshopTable title="集群风险事件" columns={["事件", "节点", "级别", "时间"]}
      pending={resource.pending} rows={(resource.data?.incidents ?? []).map(item => ({ id: item.incident_id,
        open: () => setIncident(item), cells: [item.code, item.vm_id, item.severity, displayTime(item.timestamp)] }))}/>
    {incident && <FleetIncidentDrawer api={api} incident={incident} close={() => setIncident(undefined)}/>}
    {selectedNode && <FleetNode key={selectedNode.config.vm_id} node={selectedNode} api={api} readOnly={readOnly}
      reload={resource.reload} close={() => setSelected("")}/>}
    {failover && <Modal open title="确认故障接力" description="立即请求 Fleet 重新选择活动节点。"
      onOpenChange={open => { if (!open && !operation.pending) setFailover(false); }}>
      <div className="dialog-actions"><Button onClick={() => setFailover(false)}>取消</Button>
        <Button tone="primary" disabled={operation.pending} onClick={() => void operation.run(() => api("/api/fleet/failover", { method: "POST", body: {} }),
          () => { setFailover(false); resource.reload(); return "接力请求已完成"; })}>确认接力</Button></div>
      <output role="status">{operation.status}</output>
    </Modal>}
  </>;
}

function FleetNode({ node, api, readOnly, reload, close }: { node: FleetItem; api: Api; readOnly: boolean; reload(): void; close(): void }) {
  const { config, reported, incident } = node;
  const [editing, setEditing] = useState(false);
  const [confirm, setConfirm] = useState("");
  const op = useWorkshopAction();
  const endpoint = "/api/fleet/" + encodeURIComponent(config.vm_id);
  const warm = config.warming_policy;
  const yesNo = (value?: boolean) => value === undefined ? "未上报" : value ? "是" : "否";
  function save(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const values = new FormData(event.currentTarget);
    const body: Record<string, unknown> = {
      vm_name: values.get("vm_name"), node_label: values.get("node_label"), timezone: values.get("timezone"),
      priority: Number(values.get("priority")), auto_failover_enabled: values.has("auto"),
      warming_policy: { enabled: values.has("warming"), allow_failover: values.has("warm_failover"),
        daily_limit: Number(values.get("limit")), start_hour: Number(values.get("start")), end_hour: Number(values.get("end")) },
    };
    if (values.get("proxy_uri")) body.proxy_uri = values.get("proxy_uri");
    void op.run(() => api(endpoint + "/config", { method: "PUT", body }), () => { setEditing(false); reload(); return "已提交节点配置"; });
  }
  return <WorkshopDrawer title={nodeName(node)} description="Fleet 节点检查器" close={close}>
    <WorkshopDetails rows={[
      ["虚拟机", config.vm_name], ["节点角色", config.role], ["电源", statusOf(node)], ["节点状态", lifecycle[reported?.lifecycle_stage || ""] || reported?.lifecycle_stage],
      ["同步 / 配置 / 已应用", [reported?.sync_state, config.config_version, reported?.applied_version].filter(Boolean).join(" / ") || "—"],
      ["已尝试的配置版本", reported?.attempted_version], ["优先级", config.priority], ["时区", config.timezone],
      ["验证通过", yesNo(reported?.verify_pass)], ["任务已排空", yesNo(reported?.drained)], ["上次心跳", displayTime(reported?.heartbeat_at)],
      ["上次会话保存", displayTime(reported?.auth_saved_at)], ["冷却结束", displayTime(reported?.cooldown_until)], ["恢复点", node.snapshot],
      ["代理", config.proxy_uri_masked], ["出口", reported?.exit_ip_masked], ["网络延迟", reported?.latency_ms == null ? undefined : reported.latency_ms + " ms"],
      ["本机探测端口", config.local_probe_port], ["预热策略", warm ? (warm.enabled ? "启用" : "停用") + " · " + warm.start_hour + "–" + warm.end_hour + " 时 · " + warm.daily_limit + " 次/日" : undefined],
      ["预热接力", yesNo(warm?.allow_failover)], ["自动接力", yesNo(config.auto_failover_enabled)], ["成熟度", reported?.maturity_score],
      ["已安装应用", reported?.installed_apps?.join("、")], ["最近错误", reported?.last_error],
      ["最近故障", incident ? <><Pill tone="warn">{incident.code}</Pill> {incident.message} · {displayTime(incident.timestamp)}</> : undefined],
    ]}/>
    <div className="dialog-actions"><Button disabled={readOnly} onClick={() => setEditing(!editing)}>{editing ? "收起配置" : "编辑配置"}</Button>
      <Button disabled={readOnly || op.pending} onClick={() => void op.run(() => api(endpoint + "/verify", { method: "POST", body: {} }), () => reload())}>检测节点</Button>
      <Button disabled={readOnly || op.pending || !node.snapshot} onClick={() => setConfirm("rollback-snapshot")}>恢复快照</Button>
      <Button disabled={readOnly || op.pending} onClick={() => setConfirm("unquarantine")}>解除隔离</Button></div>
    {confirm && <div className="dialog-actions"><span>{confirm === "rollback-snapshot" ? "确认恢复快照？" : "确认解除隔离？"}</span>
      <Button onClick={() => setConfirm("")}>取消</Button><Button tone="danger" disabled={op.pending} onClick={() => void op.run(
        () => api(endpoint + "/" + confirm, { method: "POST", body: {} }), () => { setConfirm(""); reload(); })}>确认执行</Button></div>}
    {editing && <form className="workshop-form" onSubmit={save}>
      <Field label="虚拟机名"><input name="vm_name" defaultValue={config.vm_name} required/></Field>
      <Field label="节点标签"><input name="node_label" defaultValue={config.node_label}/></Field>
      <Field label="优先级"><input type="number" name="priority" min="1" max="3" defaultValue={config.priority || 1} required/></Field>
      <Field label="时区"><input name="timezone" defaultValue={config.timezone} required/></Field>
      <Field label="写入新代理"><input type="password" name="proxy_uri" autoComplete="new-password" placeholder={config.proxy_uri_masked || "留空保留当前配置"}/></Field>
      <Field label="每日预热上限"><input type="number" name="limit" min="1" max="3" defaultValue={warm?.daily_limit ?? 2} required/></Field>
      <Field label="开始时辰"><input type="number" name="start" min="0" max="23" defaultValue={warm?.start_hour ?? 9} required/></Field>
      <Field label="结束时辰"><input type="number" name="end" min="1" max="24" defaultValue={warm?.end_hour ?? 21} required/></Field>
      <label><input type="checkbox" name="warming" defaultChecked={warm?.enabled}/>启用预热</label>
      <label><input type="checkbox" name="warm_failover" defaultChecked={warm?.allow_failover}/>允许预热接力</label>
      <label><input type="checkbox" name="auto" defaultChecked={config.auto_failover_enabled}/>自动故障接力</label>
      <Button type="submit" tone="primary" disabled={op.pending || readOnly}>保存并同步</Button>
    </form>}
    <output role="status">{op.status}</output>
  </WorkshopDrawer>;
}

function FleetIncidentDrawer({ api, incident, close }: { api: Api; incident: FleetIncident; close(): void }) {
  const [preview, setPreview] = useState("");
  const op = useWorkshopAction();
  useEffect(() => () => { if (preview) URL.revokeObjectURL(preview); }, [preview]);
  return <WorkshopDrawer title={incident.code} description="该节点已登记的故障证据。" close={close}>
    <WorkshopDetails rows={[["节点", incident.vm_id], ["级别", incident.severity], ["发生时间", displayTime(incident.timestamp)],
      ["类别", incident.category], ["详情", incident.message], ["自动处置", incident.auto_action_taken]]}/>
    {incident.screenshot_path && <div className="dialog-actions"><Button disabled={op.pending} onClick={() => void op.run(
      () => api.image("/api/fleet/screenshots/" + encodeURIComponent(incident.screenshot_path!)),
      image => { setPreview(URL.createObjectURL(image)); return "已读取故障截图"; })}>读取故障截图</Button></div>}
    {preview && <img className="workshop-incident-preview" src={preview} alt="Fleet 故障现场"/>}
    <output role="status">{op.status}</output>
  </WorkshopDrawer>;
}
