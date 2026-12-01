
import { useState, type FormEvent, type ReactNode } from "react";
import { displayTime, useResource, type Api } from "./api";
import { AutonomyPanel } from "./autonomy";
import type { Quota, QuotaSlot } from "./types";
import { Button, Field, Pill } from "./ui";
import { ManagedProxyForm } from "./workshop-nodes";
import { downloadJson, WorkshopDetails, WorkshopDrawer, WorkshopHeading, WorkshopKpis, WorkshopSearch, WorkshopTable, useWorkshopAction } from "./workshop-ui";

const profilesPath = "/v2/admin/browser/profiles";
type Profile = {
  profile_id: string; name: string; purpose: string; project_id: string; group_name: string; homepage_url: string;
  browser_type: string; backend_mode: string; tags: string[]; archived: boolean; runtime_status: string;
};
type Template = { template_id: string; name: string; browser_type: string; backend_mode: string };

const views = [{ id: "accounts", label: "托管账号" }, { id: "profiles", label: "隔离环境" }, { id: "quota", label: "额度槽位" }];

export function AccountsWorkshop({ api, view, changeView }: { api: Api; view: string; changeView(id: string): void }) {
  const tabs = <div className="workshop-tabs" aria-label="账号操作视图">{views.map(item =>
    <button type="button" key={item.id} aria-pressed={view === item.id} onClick={() => changeView(item.id)}>{item.label}</button>)}</div>;
  if (view === "profiles") return <BrowserProfiles api={api} tabs={tabs}/>;
  if (view === "quota") return <QuotaSlots api={api} tabs={tabs}/>;
  return <AutonomyPanel api={api} workshop tabs={tabs}/>;
}

function BrowserProfiles({ api, tabs }: { api: Api; tabs: ReactNode }) {
  const list = useResource<Profile[]>(api, profilesPath + "?include_archived=1");
  const templates = useResource<Template[]>(api, "/v2/admin/browser/templates");
  const [filter, setFilter] = useState("all");
  const [group, setGroup] = useState("");
  const [search, setSearch] = useState("");
  const [selected, setSelected] = useState("");
  const [managed, setManaged] = useState(false);
  const [verify, setVerify] = useState(false);
  const [verification, setVerification] = useState<unknown>();
  const [template, setTemplate] = useState<Template>();
  const [name, setName] = useState("");
  const [marked, setMarked] = useState<string[]>([]);
  const op = useWorkshopAction();
  const profiles = list.data ?? [];
  const count = (value: number) => list.data ? value : "—";
  const item = profiles.find(profile => profile.profile_id === selected);
  const visible = profiles.filter(profile => (filter === "all" || filter === "active" && !profile.archived ||
    filter === "running" && profile.runtime_status === "running" || filter === "archived" && profile.archived) &&
    (!group || profile.group_name === group) && [profile.name, profile.purpose, profile.group_name, ...profile.tags].join(" ").toLowerCase().includes(search.trim().toLowerCase()));
  const mark = (id: string, checked: boolean) => setMarked(previous => checked ? [...new Set([...previous, id])] : previous.filter(value => value !== id));
  return <>
    <WorkshopHeading title="养号与账号池" description="管理浏览器隔离环境、模板和本机进程。" action="新建隔离环境" onAction={() => setSelected("new")}/>
    <WorkshopKpis current={filter} onSelect={setFilter} items={[
      { id: "all", label: "隔离环境", value: count(profiles.length) }, { id: "active", label: "可用档案", value: count(profiles.filter(row => !row.archived).length) },
      { id: "running", label: "正在运行", value: count(profiles.filter(row => row.runtime_status === "running").length) },
      { id: "archived", label: "已归档", value: count(profiles.filter(row => row.archived).length) },
    ]}/>
    {tabs}
    <WorkshopTable title="浏览器隔离环境" columns={["环境", "选择", "分组", "浏览器", "执行后端", "状态"]}
      pending={list.pending} status={list.error || op.status}
      tools={<>
        <WorkshopSearch value={search} onChange={setSearch} label="名称、用途或标签"/>
        <select aria-label="筛选分组" value={group} onChange={event => setGroup(event.target.value)}><option value="">全部分组</option>
          {[...new Set(profiles.map(profile => profile.group_name))].map(value => <option key={value}>{value}</option>)}</select>
        <Button onClick={list.reload}>刷新环境</Button>
        <Button disabled={op.pending} onClick={() => void op.run(() => api("/v2/admin/browser/reconcile", { method: "POST", body: {} }),
          () => { list.reload(); return "运行状态已校对"; })}>校对运行状态</Button>
        <Button disabled={op.pending || !visible.some(row => marked.includes(row.profile_id) && row.runtime_status === "running")}
          onClick={() => void op.run(async () => {
            const results = await Promise.allSettled(visible.filter(row => marked.includes(row.profile_id) && row.runtime_status === "running")
              .map(row => api(profilesPath + "/" + row.profile_id + "/close", { method: "POST", body: {} })));
            return results.filter(result => result.status === "rejected").length;
          }, failures => { list.reload(); return failures ? "批量关闭完成，失败 " + failures + " 项" : "已关闭所选环境"; })}>关闭所选环境</Button>
        <Button onClick={() => setManaged(true)}>新建托管配置</Button><Button onClick={() => setVerify(true)}>验证环境隔离</Button>
        <Button disabled={op.pending} onClick={() => void op.run(() => api("/v2/admin/local-browser-console/open", { method: "POST", body: {} }),
          () => "已请求打开独立浏览器管理器")}>打开独立浏览器管理器</Button>
      </>}
      rows={visible.map(row => ({ id: row.profile_id, open: () => setSelected(row.profile_id), cells: [
        row.name, <input type="checkbox" aria-label={"选中 " + row.name} checked={marked.includes(row.profile_id)} onChange={event => mark(row.profile_id, event.target.checked)}/>,
        row.group_name, row.browser_type, row.backend_mode, <Pill>{row.archived ? "已归档" : row.runtime_status || "未启动"}</Pill>,
      ] }))}/>
    <WorkshopTable title="隔离环境模板" columns={["模板", "浏览器", "执行后端"]} pending={templates.pending} status={templates.error}
      rows={(templates.data ?? []).map(row => ({ id: row.template_id, cells: [row.name, row.browser_type, row.backend_mode],
        open: () => { setTemplate(row); setName(""); } }))}/>
    {(selected === "new" || item) && <ProfileDrawer key={selected} api={api} item={item} close={() => setSelected("")} reload={() => { list.reload(); templates.reload(); }}/>}
    {managed && <WorkshopDrawer title="新建托管配置" description="为独立浏览器管理器登记环境。" close={() => setManaged(false)}>
      <ManagedProxyForm api={api} close={() => setManaged(false)} reload={list.reload}/></WorkshopDrawer>}
    {template && <WorkshopDrawer title={template.name} description="从模板创建独立环境。" close={() => setTemplate(undefined)}>
      <form className="workshop-form" onSubmit={event => {
        event.preventDefault();
        void op.run(() => api("/v2/admin/browser/templates/" + template.template_id + "/instantiate", { method: "POST", body: { name: name.trim() } }),
          () => { setTemplate(undefined); list.reload(); return "已创建隔离环境"; });
      }}><Field label="环境名称"><input value={name} required maxLength={60} onChange={event => setName(event.target.value)}/></Field>
        <Button type="submit" tone="primary" disabled={op.pending}>创建环境</Button><output role="status">{op.status}</output></form>
    </WorkshopDrawer>}
    {verify && <WorkshopDrawer title="验证环境隔离" description="运行已有的本机隔离验证流程。" close={() => setVerify(false)}>
      <form className="workshop-form" onSubmit={event => {
        event.preventDefault();
        const form = new FormData(event.currentTarget);
        void op.run(() => api("/v2/admin/browser/verify-isolation", { method: "POST", body: { project_id: form.get("project"),
          browser_type: form.get("browser"), desktop_mode: form.has("desktop") } }), result => { setVerification(result); return "已收到隔离验证回执"; });
      }}><Field label="项目"><input name="project" defaultValue="demo" required/></Field>
        <Field label="浏览器"><select name="browser"><option value="edge">Edge</option><option value="chrome">Chrome</option></select></Field>
        <label><input type="checkbox" name="desktop"/>使用桌面模式</label>
        <Button type="submit" tone="primary" disabled={op.pending}>开始验证</Button>
        <output role="status">{op.status}</output>{verification !== undefined && <pre>{JSON.stringify(verification, null, 2)}</pre>}</form>
    </WorkshopDrawer>}
  </>;
}

function ProfileDrawer({ api, item, close, reload }: { api: Api; item?: Profile; close(): void; reload(): void }) {
  const op = useWorkshopAction();
  const [editing, setEditing] = useState(!item);
  const endpoint = item ? profilesPath + "/" + encodeURIComponent(item.profile_id) : profilesPath;
  function save(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = new FormData(event.currentTarget);
    const body: Record<string, unknown> = Object.fromEntries(form);
    if (form.has("force_proxy_conflict")) body.force_proxy_conflict = true;
    if (typeof body.homepage_url === "string" && body.homepage_url.startsWith("/")) body.homepage_url = location.origin + body.homepage_url;
    if (item && !form.get("proxy_endpoint")) delete body.proxy_endpoint;
    void op.run(() => api(endpoint, { method: "POST", body }), () => {
      reload();
      if (!item) close();
      else setEditing(false);
      return "隔离环境已保存";
    });
  }
  return <WorkshopDrawer title={item?.name || "新建隔离环境"} description="浏览器档案、启动状态、代理登记及模板。" close={close}>
    {item && <>
      <WorkshopDetails rows={[["分组", item.group_name], ["项目", item.project_id], ["用途", item.purpose], ["标签", item.tags.join("、")],
        ["起始页", item.homepage_url], ["运行状态", item.runtime_status], ["归档状态", item.archived ? "已归档" : "使用中"]]}/>
      <div className="dialog-actions">
        <Button onClick={() => setEditing(!editing)}>{editing ? "收起配置" : "编辑环境"}</Button>
        {(["launch", "focus", "close"] as const).map((action, index) => <Button key={action} disabled={op.pending || (action === "launch" && item.archived)}
          onClick={() => void op.run(() => api(endpoint + "/" + action, { method: "POST",
            body: action === "launch" ? { allow_already_running_focus: true } : {} }), () => reload())}>{["启动", "聚焦窗口", "关闭环境"][index]}</Button>)}
        <Button disabled={op.pending} onClick={() => void op.run(() => api(endpoint, { method: "PATCH", body: { archived: !item.archived } }), () => reload())}>
          {item.archived ? "恢复归档" : "归档环境"}</Button>
        <Button disabled={op.pending} onClick={() => void op.run(() => api(endpoint + "/template"),
          data => { downloadJson(item.profile_id + "-template.json", data); return "已导出模板"; })}>导出模板</Button>
      </div>
    </>}
    {editing && <form className="workshop-form" onSubmit={save}>
      <Field label="环境名称"><input name="name" required maxLength={60} defaultValue={item?.name}/></Field>
      {!item && <><Field label="项目"><input name="project_id" defaultValue="demo" required/></Field>
        <Field label="浏览器"><select name="browser_type"><option value="edge">Edge</option><option value="chrome">Chrome</option><option value="camoufox">Camoufox</option></select></Field></>}
      <Field label="用途"><input name="purpose" maxLength={200} defaultValue={item?.purpose}/></Field>
      <Field label="分组"><input name="group_name" maxLength={40} defaultValue={item?.group_name || "default"}/></Field>
      <Field label="标签"><input name="tags" defaultValue={item?.tags.join(", ")}/></Field>
      <Field label="起始页"><input name="homepage_url" defaultValue={item?.homepage_url}/></Field>
      <Field label="执行后端"><select name="backend_mode" defaultValue={item?.backend_mode}><option value="local_chromium">本机 Chromium</option><option value="claude_cage">Claude Cage</option></select></Field>
      <Field label="代理端点"><input name="proxy_endpoint" placeholder="留空保留现有绑定"/></Field>
      <Field label="代理地区"><input name="proxy_region"/></Field>
      <Field label="代理到期日"><input type="date" name="proxy_expires_on"/></Field>
      <label><input type="checkbox" name="force_proxy_conflict"/>确认允许本次重复端点登记</label>
      <Button tone="primary" type="submit" disabled={op.pending}>保存环境</Button>
    </form>}
    <output role="status">{op.status}</output>
  </WorkshopDrawer>;
}

function QuotaSlots({ api, tabs }: { api: Api; tabs: ReactNode }) {
  const quota = useResource<Quota>(api, "/api/quota/status");
  const [filter, setFilter] = useState("all");
  const [slot, setSlot] = useState<QuotaSlot>();
  const op = useWorkshopAction();
  const items = quota.data?.items ?? [];
  const count = (test: (item: QuotaSlot) => boolean) => quota.data ? items.filter(test).length : "—";
  return <>
    <WorkshopHeading title="养号与账号池" description="查看额度路由槽位、恢复时间和建议通道。" action="刷新额度" onAction={quota.reload}/>
    <WorkshopKpis current={filter} onSelect={setFilter} items={[
      { id: "all", label: "额度槽位", value: quota.data ? items.length : "—" },
      { id: "available", label: "可用槽位", value: count(item => item.available) },
      { id: "codex", label: "Codex", value: count(item => item.slot_type === "codex") },
      { id: "antigravity", label: "反重力", value: count(item => item.slot_type === "antigravity") },
    ]}/>
    {tabs}
    <WorkshopTable title="路由额度" columns={["槽位", "通道", "剩余额度", "恢复时间", "状态"]} status={quota.error} pending={quota.pending}
      rows={items.filter(item => filter === "all" || filter === "available" && item.available || item.slot_type === filter).map(item => ({
        id: item.slot_id, open: () => setSlot(item), cells: [item.label, item.slot_type, item.remaining_pct == null ? "—" : item.remaining_pct + "%",
          displayTime(item.reset_at), <Pill tone={item.available ? "good" : "warn"}>{item.is_recommended ? "推荐" : item.stage}</Pill>],
      }))}/>
    {slot && <WorkshopDrawer title={slot.label} description="校正上报值和恢复状态。" close={() => setSlot(undefined)}>
      <WorkshopDetails rows={[["槽位", slot.slot_id], ["状态", slot.stage], ["恢复时间", displayTime(slot.reset_at)]]}/>
      <form className="workshop-form" onSubmit={event => {
        event.preventDefault();
        const form = new FormData(event.currentTarget);
        const remaining = form.get("remaining");
        const reset = form.get("reset");
        const body = { slot_id: slot.slot_id, manual: true, ...(remaining ? { remaining_pct: Number(remaining) } : {}),
          ...(reset ? { reset_at: new Date(String(reset)).toISOString() } : {}) };
        void op.run(() => api("/api/quota/report", { method: "POST", body }), () => { quota.reload(); return "已上报额度"; });
      }}><Field label="剩余百分比"><input type="number" name="remaining" min="0" max="100" defaultValue={slot.remaining_pct ?? ""}/></Field>
        <Field label="恢复时间"><input type="datetime-local" name="reset"/></Field><div className="dialog-actions">
          <Button type="submit" tone="primary" disabled={op.pending}>上报额度</Button>
          <Button disabled={op.pending} onClick={() => void op.run(() => api("/api/quota/report", { method: "POST",
            body: { manual: true, slot_id: slot.slot_id, recover_now: true } }), () => { quota.reload(); return "已清除冷却"; })}>立即恢复</Button></div>
        <output role="status">{op.status}</output></form>
    </WorkshopDrawer>}
  </>;
}
