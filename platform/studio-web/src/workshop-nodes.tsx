
import { useEffect, useRef, useState, type FormEvent } from "react";
import { useResource, type Api } from "./api";
import { Button, Field, Pill } from "./ui";
import { downloadJson, WorkshopDetails, WorkshopDrawer, WorkshopHeading, WorkshopKpis, WorkshopSearch, WorkshopTable, useWorkshopAction } from "./workshop-ui";

const endpoint = "/v2/admin/dual-track";
type Asset = {
  id: string; name: string; track: "vm" | "fp"; source: string; purpose: string; region: string; endpoint: string;
  port?: number; proxy_address: string; proxy_expires_on: string; conflict: boolean; archived?: boolean;
  note?: string; has_proxy_auth?: boolean; profile_key?: string; power_state?: string;
};
type Preset = { name: string; address: string };
type Inventory = { items: Asset[]; proxy_presets: Preset[]; unavailable_sources?: string[] };
type Probe = { status?: string; state?: string; message?: string; detail?: string; latency_ms?: number | null };
const address = (item: Asset) => item.proxy_address || (item.endpoint && item.port ? item.endpoint + ":" + item.port : "");
const expiryDays = (item: Asset) => item.proxy_expires_on ? (Date.parse(item.proxy_expires_on) - Date.parse(new Date().toLocaleDateString("sv-SE", { timeZone: "Asia/Shanghai" }))) / 86400000 : Infinity;
const probeLabels: Record<string, string> = { ok: "可达", reachable: "可达", timeout: "超时", refused: "拒绝连接", invalid: "未登记", error: "不可达" };
const probeText = (probe?: Probe) => probe ? [probeLabels[probe.status || probe.state || ""] || probe.message || probe.detail || probe.status || probe.state,
  probe.latency_ms == null ? "" : probe.latency_ms + " ms"].filter(Boolean).join(" · ") : "未检测";

export function NodesWorkshop({ api, inspectAsset }: { api: Api; inspectAsset(id: string): void }) {
  const resource = useResource<Inventory>(api, endpoint);
  const [filter, setFilter] = useState("all");
  const [track, setTrack] = useState("all");
  const [search, setSearch] = useState("");
  const [selected, setSelected] = useState<Asset>();
  const [checks, setChecks] = useState<Record<string, Probe>>({});
  const [checked, setChecked] = useState<string[]>([]);
  const [probing, setProbing] = useState(false);
  const [progress, setProgress] = useState("");
  const batch = useRef<AbortController | null>(null);
  const op = useWorkshopAction();
  useEffect(() => () => batch.current?.abort(), []);
  const assets = resource.data?.items ?? [];
  const visible = assets.filter(item => (track === "all" || track === item.track) &&
    (filter === "all" || filter === "bound" && Boolean(item.endpoint) || filter === "conflict" && item.conflict || filter === "expiry" && expiryDays(item) <= 3) &&
    [item.name, item.endpoint, item.purpose, item.region].join(" ").toLowerCase().includes(search.trim().toLowerCase()));
  const active = assets.find(item => item.id === selected?.id) || selected;
  const count = (value: number) => resource.data ? value : "—";
  const probe = async (items: Asset[]) => {
    if (batch.current) return;
    const addresses = [...new Set(items.map(address).filter(Boolean))];
    if (!addresses.length) return;
    const abort = new AbortController();
    batch.current = abort;
    setProbing(true);
    let done = 0;
    try {
      for (const value of addresses) {
        if (abort.signal.aborted) break;
        setProgress("正在检测 · " + done + " / " + addresses.length);
        let result: Probe;
        try {
          result = await api<Probe>(endpoint + "/proxy-ping", { method: "POST", body: { proxy_address: value }, signal: abort.signal });
        } catch {
          if (abort.signal.aborted) break;
          result = { status: "error" };
        }
        setChecks(previous => ({ ...previous, [value]: result }));
        done += 1;
      }
      if (!abort.signal.aborted) setProgress("已检测 " + done + " 个代理");
    } finally {
      batch.current = null;
      setProbing(false);
    }
  };
  const mark = (id: string, on: boolean) => setChecked(previous => on ? [...new Set([...previous, id])] : previous.filter(value => value !== id));
  return <>
    <WorkshopHeading title="代理与节点" description="管理双轨环境的代理台账，检测出口与冲突。" action="刷新台账" onAction={resource.reload}/>
    <WorkshopKpis current={filter} onSelect={setFilter} items={[
      { id: "all", label: "全部环境", value: count(assets.length) }, { id: "bound", label: "已登记代理", value: count(assets.filter(item => item.endpoint).length) },
      { id: "conflict", label: "出口冲突", value: count(assets.filter(item => item.conflict).length) },
      { id: "expiry", label: "临近到期", value: count(assets.filter(item => expiryDays(item) <= 3).length) },
    ]}/>
    <WorkshopTable title="代理台账" openColumn={1} columns={["选中", "环境", "轨道", "代理端点", "到期日", "检测状态", "操作"]}
      pending={resource.pending} status={resource.error || op.status || progress || (resource.data?.unavailable_sources?.length ? "部分环境来源暂不可用。" : "")}
      tools={<>
        <WorkshopSearch value={search} onChange={setSearch} label="搜索环境或端点"/>
        <select aria-label="筛选轨道" value={track} onChange={event => setTrack(event.target.value)}>
          <option value="all">全部环境</option><option value="vm">仅看桌面</option><option value="fp">仅看网页账号</option>
        </select>
        <Button disabled={probing || !visible.some(item => address(item))} onClick={() => void probe(
          checked.length ? visible.filter(item => checked.includes(item.id)) : visible)}>批量测活{checked.length ? "（" + checked.length + "）" : ""}</Button>
        {probing && <Button onClick={() => { batch.current?.abort(); setProgress("检测已取消"); }}>取消检测</Button>}
        <Button disabled={op.pending || !resource.data} onClick={() => void op.run(() => api(endpoint + "/backup"),
          data => { downloadJson("jjh-proxy-backup-" + new Date().toISOString().slice(0, 10) + ".json", data); return "已导出台账备份"; })}>导出台账</Button>
      </>}
      rows={visible.map(item => ({ id: item.id, open: () => setSelected(item), cells: [
        <input type="checkbox" checked={checked.includes(item.id)} aria-label={"选中 " + item.name} onChange={event => mark(item.id, event.target.checked)}/>,
        <><strong>{item.name}</strong>{item.conflict && <> <Pill tone="bad">出口冲突</Pill></>}</>,
        item.track === "vm" ? "桌面" : item.archived ? "网页 · 已归档" : "网页", <code>{address(item) || "待登记"}</code>,
        item.proxy_expires_on || "—", probeText(checks[address(item)]),
        <Button tone="quiet" disabled={probing || !address(item)} onClick={() => void probe([item])}>测活</Button>,
      ] }))}/>
    {active && <AssetDrawer key={active.id} item={active} presets={resource.data?.proxy_presets ?? []} api={api}
      result={checks[address(active)]} reload={resource.reload} close={() => setSelected(undefined)}
      inspect={() => inspectAsset(active.track === "vm" ? "fleet" : "profiles")}/>}
  </>;
}

export function ManagedProxyForm({ api, item, close, reload }: { api: Api; item?: Asset; close(): void; reload(): void }) {
  const op = useWorkshopAction();
  function save(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const fields = new FormData(event.currentTarget);
    const body = { ...Object.fromEntries(fields), proxy_port: Number(fields.get("proxy_port") || item?.port || 1080),
      proxy_endpoint: fields.get("proxy_endpoint") || item?.endpoint || "", profile_key: item?.profile_key || "" };
    void op.run(() => api(endpoint + "/managed-profile", { method: "POST", body }), () => { reload(); close(); });
  }
  return <form className="workshop-form" onSubmit={save}>
    <Field label="名称"><input name="name" required maxLength={60} defaultValue={item?.name}/></Field>
    <Field label="用途"><input name="purpose" maxLength={160} defaultValue={item?.purpose}/></Field>
    <Field label="代理 IP 或域名"><input name="proxy_endpoint" defaultValue={item?.endpoint} readOnly={item?.has_proxy_auth}/></Field>
    <Field label="代理端口"><input name="proxy_port" type="number" min="1" max="65535" required defaultValue={item?.port ?? 1080} readOnly={item?.has_proxy_auth}/></Field>
    <Field label="代理到期日"><input name="proxy_expires_on" type="date" defaultValue={item?.proxy_expires_on}/></Field>
    <Button type="submit" tone="primary" disabled={op.pending}>保存托管配置</Button><output role="status">{op.status}</output>
  </form>;
}

function AssetDrawer({ item, presets, result, api, reload, close, inspect }: {
  item: Asset; presets: Preset[]; result?: Probe; api: Api; reload(): void; close(): void; inspect(): void;
}) {
  const [field, setField] = useState<"note" | "proxy_expires_on" | "proxy_address" | "managed">();
  const [proxy, setProxy] = useState(address(item));
  const [preset, setPreset] = useState("");
  const [presetName, setPresetName] = useState("");
  const op = useWorkshopAction();
  function save(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!field || field === "managed") return;
    const data = new FormData(event.currentTarget);
    const body = { asset_id: item.id, [field]: data.get(field),
      ...(field === "proxy_address" && data.has("force_proxy_conflict") ? { force_proxy_conflict: true } : {}) };
    void op.run(() => api(endpoint + "/asset-settings", { method: "POST", body }), () => { reload(); setField(undefined); return "已保存环境资料"; });
  }
  return <WorkshopDrawer title={item.name} description="代理、环境和登记信息" close={close}>
    <WorkshopDetails rows={[["用途", item.purpose], ["地区", item.region], ["代理端点", address(item) || "待登记"],
      ["到期日", item.proxy_expires_on], ["备注", item.note], ["检测状态", probeText(result)],
      ["代理状态", item.conflict ? "出口冲突" : item.endpoint ? "已登记" : "待登记"]]}/>
    <div className="dialog-actions">
      {item.source !== "fp-local" && !item.has_proxy_auth && <Button onClick={() => setField("proxy_address")}>编辑代理</Button>}
      <Button onClick={() => setField("note")}>编辑备注</Button><Button onClick={() => setField("proxy_expires_on")}>编辑到期日</Button>
      {item.source === "fp-managed" && <Button onClick={() => setField("managed")}>编辑托管资料</Button>}
      {address(item) && <Button onClick={() => void op.run(() => navigator.clipboard.writeText(address(item)), () => "已复制代理地址")}>复制代理</Button>}
      <Button onClick={inspect}>查看环境档案</Button>
    </div>
    {field === "managed" ? <ManagedProxyForm api={api} item={item} reload={reload} close={() => setField(undefined)}/> :
      field && <form className="workshop-form" onSubmit={save}>
        {field === "note" && <Field label="备注"><textarea name={field} maxLength={240} defaultValue={item.note}/></Field>}
        {field === "proxy_expires_on" && <Field label="到期日"><input name={field} type="date" defaultValue={item.proxy_expires_on}/></Field>}
        {field === "proxy_address" && <>
          <Field label="常用代理"><select value={preset} onChange={event => { setPreset(event.target.value); if (event.target.value) setProxy(event.target.value); }}>
            <option value="">手动填写</option>{presets.map(row => <option key={row.name} value={row.address}>{row.name}</option>)}
          </select></Field>
          <Field label="代理地址"><input name={field} value={proxy} onChange={event => setProxy(event.target.value)} required/></Field>
          <label><input type="checkbox" name="force_proxy_conflict"/>确认允许本次重复端点登记</label>
          <Field label="常用代理名称"><input value={presetName}
            maxLength={48} onChange={event => setPresetName(event.target.value)}/></Field>
          <Button disabled={!proxy || !presetName.trim() || op.pending}
            onClick={() => void op.run(() => api(endpoint + "/proxy-presets", { method: "POST", body: { name: presetName.trim(), address: proxy } }),
              () => { reload(); return "已存为常用代理"; })}>存为常用</Button>
        </>}
        <Button type="submit" tone="primary" disabled={op.pending}>保存修改</Button>
      </form>}
    <output role="status">{op.status}</output>
  </WorkshopDrawer>;
}
