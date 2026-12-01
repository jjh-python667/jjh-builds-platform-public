
import { useMemo } from "react";
import { apiWithToken, useResource } from "./api";
import { RelayPage } from "./relay";
import type { Identity, Workspace } from "./types";
import { AccountsWorkshop } from "./workshop-accounts";
import { DispatchWorkshop } from "./workshop-dispatch";
import { GatewayWorkshop } from "./workshop-gateway";
import { MachinesPage } from "./systems";
import { FleetWorkshop } from "./workshop-fleet";
import { NodesWorkshop } from "./workshop-nodes";
import { SettingsWorkshop } from "./workshop-settings";
import { WorkshopHeading, WorkshopKpis, WorkshopTable } from "./workshop-ui";
import "./layout/workshop.css";

export type WorkshopRoute = "workbench" | "accounts" | "nodes" | "fleet" | "flows" | "settings";
type Props = {
  section: WorkshopRoute; subview: string; taskId?: string; token: string; onLogin(): void;
  navigate(section: WorkshopRoute, subview?: string): void; model: string; onModel(value: string): void;
};

const directories = [
  { id: "accounts", name: "养号与账号池", description: "账号托管、浏览器隔离与额度" },
  { id: "nodes", name: "代理与节点", description: "代理台账、冲突检查与批量测活" },
  { id: "fleet", name: "Fleet 集群管理", description: "节点、租约与故障接力" },
  { id: "flows", name: "自动化任务流", description: "接力、审批与交付回执" },
  { id: "settings", name: "机芯与系统设置", description: "存储、显卡、模型与发布" },
] as const;

export function Workbench({ section, subview, taskId, token, onLogin, navigate, model, onModel }: Props) {
  const api = useMemo(() => apiWithToken(token), [token]);
  const identity = useResource<Identity>(api, token && section === "fleet" ? "/v2/me" : null);
  const workspace = useResource<Workspace>(api, token && (section === "flows" || section === "settings") ? "/api/studio/workspace" : null);
  const entry = directories.find(item => item.id === section);
  const header = (title: string) => <WorkshopHeading title={title} description={entry?.description ?? "从业务工坊进入本机运维模块。"}
    action="连接操作员" onAction={onLogin}/>;
  let content;
  if (section === "workbench") content = <>
    <WorkshopHeading title="Studio 工作台" description="从同一个 GNOMON 工坊管理本机业务和运行配置。"
      action={token ? "打开账号池" : "连接操作员"} onAction={token ? () => navigate("accounts") : onLogin}/>
    <WorkshopKpis onSelect={id => navigate(id as WorkshopRoute)} items={directories.slice(0, 4).map(item =>
      ({ id: item.id, label: item.description, value: item.name }))}/>
    <WorkshopTable title="工坊入口" columns={["模块", "操作范围"]} rows={directories.map(item =>
      ({ id: item.id, cells: [item.name, item.description], open: () => navigate(item.id) }))}/>
  </>;
  else if (!token) content = <>{header(entry!.name)}<p>连接现有本机操作员会话后即可查看数据和执行操作。</p></>;
  else if (section === "accounts") content = <AccountsWorkshop api={api} view={subview || "accounts"} changeView={next => navigate("accounts", next)}/>;
  else if (section === "nodes") content = <NodesWorkshop api={api} inspectAsset={id => id === "fleet" ? navigate("fleet") : navigate("accounts", "profiles")}/>;
  else if (section === "fleet") content = identity.data ? identity.data.fleet_enabled ? <FleetWorkshop api={api} identity={identity.data}/> :
    <MachinesPage api={api} identity={identity.data} workspace={workspace} refresh={0} workshop/> :
    <><WorkshopHeading title="Fleet 集群管理" description="查看节点、活动租约、恢复点和故障接力状态。" action="刷新集群" onAction={identity.reload}/>
      <WorkshopTable title="节点调度" columns={["节点", "电源", "就绪", "同步", "恢复点", "优先级"]} rows={[]} pending={identity.pending} status={identity.error}/></>;
  else if (section === "flows") content = <>
    <RelayPage api={api} workspace={workspace} refresh={0} taskId={taskId} workshop
      onNavigate={value => navigate("flows", value.startsWith("relay/task/") ? value.slice("relay/task/".length) : "")}/>
    <div className="workshop-tabs" aria-label="执行模块">
      <button type="button" aria-pressed={subview !== "dispatch"} onClick={() => navigate("flows")}>网关队列</button>
      <button type="button" aria-pressed={subview === "dispatch"} onClick={() => navigate("flows", "dispatch")}>快速派单</button>
    </div>
    {subview === "dispatch" ? <DispatchWorkshop api={api}/> :
      <GatewayWorkshop key={subview === "locks" || subview === "cage" ? subview : "queue"} api={api} initial={subview}/>}
  </>;
  else content = <SettingsWorkshop api={api} workspace={workspace} model={model} onModel={onModel} subview={subview}/>;
  return <main className="apex-workshop" data-workshop={section}>{content}</main>;
}
