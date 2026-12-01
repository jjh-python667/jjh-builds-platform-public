
import { useState } from "react";
import { diskSize, displayTime, useResource, type Api, type Resource } from "./api";
import { AgentForm, AgentRemove, KeyForm } from "./agents";
import { useEngines, useSnapshot } from "./components/gnomon/EngineContext";
import { StorageDialog, type StorageAction } from "./systems";
import type { Agent, Channel, Disk, Items, ReleaseStatus, Snapshot, Workspace } from "./types";
import { Button, Field, Meter, Pill } from "./ui";
import { WorkshopDetails, WorkshopDrawer, WorkshopHeading, WorkshopKpis, WorkshopTable, useWorkshopAction } from "./workshop-ui";

type Target = "disk" | "gpu" | "models" | "snapshots" | "health" | "config" | "agents";

export function SettingsWorkshop({ api, workspace, model, onModel, subview }: {
  api: Api; workspace: Resource<Workspace>; model: string; onModel(value: string): void; subview: string;
}) {
  const disk = useResource<Disk>(api, "/api/studio/storage");
  const versions = useResource<ReleaseStatus>(api, "/api/studio/releases");
  const snapshots = useResource<Items<Snapshot>>(api, "/api/studio/snapshots");
  const channels = useResource<Items<Channel>>(api, "/api/studio/providers");
  const local = useResource<Items<string>>(api, "/api/studio/ollama/models");
  const health = useResource<Record<string, unknown>>(api, subview === "health" ? "/v2/admin/health" : null);
  const config = useResource<Record<string, unknown>>(api, subview === "config" ? "/v2/admin/config" : null);
  const { store } = useEngines();
  const state = useSnapshot();
  const gpu = state.movement?.gpu;
  const [inspect, setInspect] = useState<Target | undefined>(["health", "config", "agents", "models"].includes(subview) ? subview as Target : subview === "engines" ? "models" : undefined);
  const [snapshot, setSnapshot] = useState<Snapshot>();
  const [release, setRelease] = useState<ReleaseStatus["items"][number]>();
  const [agent, setAgent] = useState<Agent | "new">();
  const [removeAgent, setRemoveAgent] = useState<Agent>();
  const [channel, setChannel] = useState<Channel>();
  const [action, setAction] = useState<StorageAction>();
  const [notice, setNotice] = useState("");
  const op = useWorkshopAction();
  const current = versions.data?.release ?? null;
  const refresh = () => { disk.reload(); versions.reload(); snapshots.reload(); channels.reload(); local.reload(); void store.inspectMovement(); };
  const titles = { disk: "本机存储", gpu: "NVML 机芯", models: "模型路由", snapshots: "工作台快照", health: "后端健康", config: "运行配置", agents: "Agent 配置" };
  const mainRows = [
    { id: "disk" as const, cells: [titles.disk, disk.data?.drive || "待采样", disk.data ? diskSize(disk.data.free_bytes) + " 可用" : "—"] },
    { id: "gpu" as const, cells: [titles.gpu, gpu?.name || "等待显卡采样", gpu?.temperature == null ? "—" : gpu.temperature + " °C"] },
    { id: "models" as const, cells: [titles.models, state.telemetry.sovereignty === "cloud" ? "云端许可" : "本机优先", local.data ? local.data.items.length + " 个本机模型" : "—"] },
    { id: "agents" as const, cells: [titles.agents, "Studio", workspace.data ? workspace.data.agents.length + " 个配置" : "—"] },
    { id: "snapshots" as const, cells: [titles.snapshots, "Studio", snapshots.data ? snapshots.data.items.length + " 个恢复点" : "—"] },
  ];
  return <>
    <WorkshopHeading title="机芯与系统设置" description="管理本机存储、发布、显卡采样与模型路由。" action="创建快照" onAction={() => setAction({ kind: "capture" })}/>
    <WorkshopKpis current={inspect} onSelect={id => setInspect(id as Target)} items={[
      { id: "disk", label: "存储可用", value: disk.data ? diskSize(disk.data.free_bytes) : "—" },
      { id: "gpu", label: "显卡温度", value: gpu?.temperature == null ? "—" : gpu.temperature + " °C" },
      { id: "models", label: "本机模型", value: local.data?.items.length ?? "—" },
      { id: "snapshots", label: "工作台快照", value: snapshots.data?.items.length ?? "—" },
    ]}/>
    <WorkshopTable title="系统机芯" columns={["项目", "来源", "状态"]} pending={disk.pending}
      status={notice || disk.error || op.status} tools={<Button onClick={refresh}>刷新采样</Button>}
      rows={mainRows.map(row => ({ ...row, open: () => setInspect(row.id) }))}/>
    <WorkshopTable title="工作台快照" columns={["恢复点", "创建时间", "Agent", "接力"]}
      pending={snapshots.pending} status={snapshots.error}
      rows={(snapshots.data?.items ?? []).map(item => ({ id: item.id, open: () => setSnapshot(item),
        cells: [item.label, displayTime(item.created_at), item.agents, item.handoffs] }))}/>
    <WorkshopTable title="前端发布" columns={["版本", "封存时间", "状态"]} pending={versions.pending} status={versions.error}
      rows={(versions.data?.items ?? []).map(item => ({ id: item.id, open: () => setRelease(item),
        cells: [<code>{item.id.slice(0, 12)}</code>, displayTime(item.created_at),
          <Pill tone={item.id === current ? "good" : "muted"}>{item.id === current ? "当前使用" : item.compatible ? "可切换" : "历史版本"}</Pill>] }))}/>
    {inspect && <WorkshopDrawer title={titles[inspect]} description="机芯与系统检查器" close={() => setInspect(undefined)}>
      {inspect === "disk" && disk.data && <>
        <WorkshopDetails rows={[["盘符", disk.data.drive], ["工作台位置", disk.data.root], ["总容量", diskSize(disk.data.total_bytes)],
          ["已用空间", diskSize(disk.data.used_bytes)], ["可用空间", diskSize(disk.data.free_bytes)]]}/>
        <Meter value={100 * disk.data.used_bytes / Math.max(1, disk.data.total_bytes)} label="磁盘已用比例"/>
      </>}
      {inspect === "gpu" && <WorkshopDetails rows={[
        ["显卡", gpu?.name], ["温度", gpu?.temperature == null ? "待采样" : gpu.temperature + " °C"],
        ["显存总量", gpu?.total ? diskSize(gpu.total) : "待采样"], ["显存余量", gpu?.free == null ? "待采样" : diskSize(gpu.free)],
        ["Ollama 常驻", gpu?.resident?.join("、") || "无常驻模型"], ["采样来源", gpu?.source],
        ["最近 2PC", state.movement?.saga.map(item => "#" + item.seq + " " + item.phase).join(" · ") || "暂无回执"],
      ]}/>}
      {inspect === "models" && <>
        <Field label="指挥模型"><select value={model} onChange={event => onModel(event.target.value)}>
          <option value="">自动选择模型</option>{(local.data?.items ?? []).map(item => <option key={item}>{item}</option>)}</select></Field>
        <label><input type="checkbox" checked={state.telemetry.sovereignty === "cloud"} disabled={op.pending || state.replay !== undefined}
          onChange={event => { const allowCloud = event.target.checked; void op.run(() => store.toggleLocalOnly(!allowCloud)); }}/>允许云端备用线路</label>
        <WorkshopDetails rows={(channels.data?.items ?? []).map(item => [item.label, <>
          {item.local ? (local.data?.items.length ?? 0) + " 个本机模型" : item.key_hint || (item.configured ? "已配置" : "待配置")}
          <div className="dialog-actions"><Button onClick={() => { if (item.local) local.reload(); else if (item.cli_managed) channels.reload(); else setChannel(item); }}>
            {item.local || item.cli_managed ? "重新探测" : "配置密钥"}</Button></div></>])}/>
        <output role="status">{channels.error || local.error || op.status}</output>
      </>}
      {inspect === "snapshots" && <WorkshopDetails rows={[["快照数量", snapshots.data?.items.length],
        ["最近快照", snapshots.data?.items[0]?.label], ["数据版本", workspace.data?.revision]]}/>}
      {inspect === "agents" && <WorkshopTable title="我的 Agent" columns={["名称", "模型", "管理"]}
        status={workspace.error} pending={workspace.pending} tools={<Button onClick={() => setAgent("new")}>新建 Agent</Button>}
        rows={(workspace.data?.agents ?? []).map(item => ({ id: item.id, open: () => setAgent(item),
          cells: [item.name, item.model, <Button tone="danger" onClick={() => setRemoveAgent(item)}>移除</Button>] }))}/>}
      {(inspect === "health" || inspect === "config") && <StructuredStatus data={inspect === "health" ? health.data : config.data}/>}
      {inspect === "snapshots" && <div className="dialog-actions"><Button onClick={() => { setInspect(undefined); setAction({ kind: "capture" }); }}>创建快照</Button></div>}
    </WorkshopDrawer>}
    {snapshot && <WorkshopDrawer title={snapshot.label} description="工作台恢复点" close={() => setSnapshot(undefined)}>
      <WorkshopDetails rows={[["创建时间", displayTime(snapshot.created_at)], ["原因", snapshot.reason], ["Agent", snapshot.agents], ["接力", snapshot.handoffs]]}/>
      <div className="dialog-actions"><Button tone="danger" disabled={!workspace.data || workspace.pending} onClick={() => {
        if (workspace.data) { setAction({ kind: "restore", item: snapshot, revision: workspace.data.revision }); setSnapshot(undefined); }
      }}>回滚工作台</Button></div>
    </WorkshopDrawer>}
    {release && <WorkshopDrawer title="前端发布详情" description={release.id} close={() => setRelease(undefined)}>
      <WorkshopDetails rows={[["封存时间", displayTime(release.created_at)], ["后端绑定", release.backend_commit], ["兼容性", release.compatible ? "兼容" : "需要对应后端"],
        ["使用状态", release.id === current ? "当前使用" : "可核查的历史发布"]]}/>
      <div className="dialog-actions"><Button disabled={!release.compatible || release.id === current} onClick={() => {
        setAction({ kind: "release", id: release.id, current }); setRelease(undefined);
      }}>切换到此版本</Button></div>
    </WorkshopDrawer>}
    {agent && <AgentForm api={api} item={agent === "new" ? undefined : agent} models={local.data?.items ?? []}
      onClose={() => setAgent(undefined)} onSave={() => { setAgent(undefined); workspace.reload(); }}/>}
    {removeAgent && <AgentRemove api={api} agent={removeAgent} onClose={() => setRemoveAgent(undefined)}
      onRemove={() => { setRemoveAgent(undefined); workspace.reload(); }}/>}
    {channel && <KeyForm api={api} channel={channel} onClose={() => setChannel(undefined)} onSave={() => { channels.reload(); setChannel(undefined); }}/>}
    {action && <StorageDialog api={api} action={action} onClose={() => setAction(undefined)} onDone={() => {
      setNotice(action.kind === "capture" ? "工作台快照已保存。" : action.kind === "restore" ? "工作台已恢复到选择的快照。" : "已选择前端发布，下次载入时生效。");
      setAction(undefined); snapshots.reload(); workspace.reload(); versions.reload();
    }}/>}
  </>;
}

function StructuredStatus({ data }: { data?: Record<string, unknown> }) {
  return <WorkshopDetails rows={Object.entries(data ?? {}).map(([label, value]) =>
    [label, typeof value === "object" ? <pre>{JSON.stringify(value, null, 2)}</pre> : String(value)])}/>;
}
