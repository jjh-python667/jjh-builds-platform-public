import { Bot, ChevronRight, Cloud, KeyRound, Plus, SlidersHorizontal, Sparkles, Trash2 } from "lucide-react";
import { useEffect, useState } from "react";
import type { FormEvent } from "react";
import { messageFor, useResource } from "./api";
import type { Api } from "./api";
import type { PageProps } from "./app";
import type { Agent, AgentInput, Channel, Items, Provider } from "./types";
import { Button, Choice, Empty, Field, Loading, Menu, Modal, Notice, PageHeader, Panel, Pill, SectionTitle } from "./ui";
import { Chat, providerName } from "./chat";
import { BackgroundPanel } from "./background";
import { useStudio } from "./workbench";

const providerOptions = Object.entries(providerName).map(([value, label]) => ({ value, label }));
const newAgent: AgentInput = { name: "", provider: "deepseek", model: "deepseek-chat", instructions: "" };

export function AgentCenter({ api, workspace, refresh, compact = false }: PageProps & { compact?: boolean }) {
  const studio = useStudio();
  const channels = useResource<Items<Channel>>(api, "/api/studio/providers", refresh);
  const local = useResource<Items<string>>(api, "/api/studio/ollama/models", refresh);
  const [edit, setEdit] = useState<Agent | "new">();
  const [keyChannel, setKeyChannel] = useState<Channel>();
  const [remove, setRemove] = useState<Agent>();
  const [settings, setSettings] = useState(() => location.hash === "#agents/settings");
  const closeSettings = () => {
    setSettings(false);
    if (location.hash === "#agents/settings") history.replaceState(null, "", "#agents");
  };
  useEffect(() => {
    const onHash = () => { if (location.hash === "#agents/settings") setSettings(true); };
    window.addEventListener("hashchange", onHash);
    return () => window.removeEventListener("hashchange", onHash);
  }, []);
  const agents = workspace.data?.agents || [];
  const active = studio.agentId === "auto"
    ? undefined
    : agents.find(agent => agent.id === studio.agentId);
  const channel = channels.data?.items.find(row => row.id === active?.provider);
  const codexReady = Boolean(channels.data?.items.find(row => row.id === "codex")?.configured);

  return <>
    {compact ? (
      <h1 className="sr-only">对话工作台</h1>
    ) : (
      <PageHeader title="Agent 中心"
        description="管理自定义模型助手、DPAPI 加密密钥与常用工作指令。"
        actions={<>
          <Button tone="quiet" onClick={() => setSettings(true)}><SlidersHorizontal size={16} />模型与密钥</Button>
          <Button tone="primary" onClick={() => setEdit("new")}><Plus size={17} />新建 Agent</Button>
        </>} />
    )}
    {workspace.error && <Notice>{workspace.error}</Notice>}
    <div className={compact ? "conversation-workbench" : "agent-grid"}>
      {!compact && <Panel className="agent-list">
        <SectionTitle title="我的 Agent"><Button tone="quiet" aria-label="添加 Agent" onClick={() => setEdit("new")}><Plus size={16} /></Button></SectionTitle>
        <div className={"agent-list-row" + (!active ? " active" : "")}>
          <button type="button" onClick={() => studio.selectAgent("auto")} aria-pressed={!active}>
            <span className="tile-icon tile-teal"><Sparkles size={16} /></span>
            <span className="row-text"><strong>智能调度</strong><small>后台自动匹配本机与云端</small></span>
          </button>
        </div>
        {workspace.pending && !agents.length ? <Loading /> : !agents.length ? <Empty title="暂无自定义 Agent" detail="可直接用智能调度对话，或保存专属模型预设。" /> :
          agents.map(agent => <div className={"agent-list-row" + (active?.id === agent.id ? " active" : "")} key={agent.id}>
            <button type="button" onClick={() => studio.selectAgent(agent.id)} aria-pressed={active?.id === agent.id}>
              <span className="tile-icon tile-violet"><Bot size={16} /></span>
              <span className="row-text"><strong>{agent.name}</strong><small>{agent.model}</small></span>
            </button>
            <Menu label={"管理 " + agent.name} items={[
              { label: "编辑配置", icon: <ChevronRight size={15} />, onSelect: () => setEdit(agent) },
              { label: "移除 Agent", icon: <Trash2 size={15} />, onSelect: () => setRemove(agent), danger: true },
            ]} />
          </div>)}
      </Panel>}
      <section className={compact ? "chat-panel zen-chat-panel" : "panel chat-panel"}>
        <Chat key={studio.conversation} api={api} agent={active} agents={agents} compact={compact}
          codexReady={codexReady}
          onCreateAgent={() => setEdit("new")}
          availability={active?.provider === "ollama"
            ? local.data && !local.data.items.includes(active.model) ? "请在 Ollama 启动所选本地模型。" : local.error
            : active?.provider === "codex"
              ? !codexReady ? "本机 Codex CLI 暂未就绪，请先运行 codex login。" : undefined
              : active && channel && !channel.configured ? "尚未配置 " + providerName[active.provider] + " 密钥，可切换智能调度或在设置中补充。" : undefined} />
      </section>
    </div>
    {!compact && <BackgroundPanel api={api} />}
    {settings && <Modal open drawer title="模型与密钥" description="管理本机模型、本机 Codex CLI、Windows DPAPI 加密密钥与备用线路策略。"
      onOpenChange={open => { if (!open) closeSettings(); }}>
      {channels.error && <Notice>{channels.error}</Notice>}
      {channels.pending && !channels.data && <Loading label="正在读取模型连接" />}
      <div className="provider-list">{channels.data?.items.map(item => <div key={item.id} className="provider-row">
        <div className="channel-heading"><span className={"tile-icon tile-" + (item.local ? "teal" : "indigo")}>
          {item.local ? <Bot size={18} /> : <Cloud size={18} />}</span>
          <div><h2>{item.label}</h2><small>{item.local ? "本机模型" : item.cli_managed ? "本机 CLI 通道" : "云端模型"}</small></div></div>
        <div className="channel-footer">
          {item.local ? <Pill tone={local.data ? "good" : local.error ? "warn" : "muted"}>
            {local.data ? local.data.items.length + " 个模型" : local.error ? "本机未连接" : "正在检查"}
          </Pill> : item.cli_managed ? <Pill tone={item.configured ? "good" : "muted"}>
            {item.configured ? "CLI 已登录" : (item.key_hint || "未就绪")}
          </Pill> : <Pill tone={item.configured ? "good" : "muted"}>{item.configured ? item.key_hint : "待配置"}</Pill>}
          {item.local ? <Button tone="quiet" onClick={local.reload}>重试连接</Button> :
            item.cli_managed ? <Button tone="quiet" onClick={channels.reload}>重新探测</Button> :
              <Button tone="quiet" onClick={() => setKeyChannel(item)}><KeyRound size={15} />配置</Button>}
        </div>
      </div>)}</div>
      <div className="routing-setting"><strong>备用线路</strong><p>主线路限流或超时时自动无缝衔接备用模型，优先复用本机引擎降低延迟。</p>
        <label className="check-field"><input type="checkbox" checked={studio.allowCloud} onChange={event => studio.setAllowCloud(event.target.checked)} />
          允许在显式指定本机模型时转接至其他云端服务</label>
      </div>
    </Modal>}
    {edit && <AgentForm api={api} item={edit === "new" ? undefined : edit} models={local.data?.items || []}
      onClose={() => setEdit(undefined)} onSave={agent => { studio.selectAgent(agent.id); setEdit(undefined); workspace.reload(); }} />}
    {keyChannel && <KeyForm api={api} channel={keyChannel} onClose={() => setKeyChannel(undefined)}
      onSave={() => { channels.reload(); setKeyChannel(undefined); }} />}
    {remove && <AgentRemove api={api} agent={remove} onClose={() => setRemove(undefined)} onRemove={() => {
      if (studio.agentId === remove.id) studio.selectAgent("auto");
      setRemove(undefined);
      workspace.reload();
    }} />}
  </>;
}

export function AgentForm({ api, item, models, onClose, onSave }: {
  api: Api; item?: Agent; models: string[]; onClose: () => void; onSave: (agent: Agent) => void;
}) {
  const [draft, setDraft] = useState<AgentInput>(() => item
    ? { name: item.name, provider: item.provider, model: item.model, instructions: item.instructions } : newAgent);
  const [pending, setPending] = useState(false);
  const [error, setError] = useState("");
  const set = (update: Partial<AgentInput>) => setDraft(value => ({ ...value, ...update }));
  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (pending || !draft.model.trim()) return;
    setPending(true);
    setError("");
    try {
      onSave(await api<Agent>("/api/studio/agents" + (item ? "/" + item.id : ""),
        { method: item ? "PATCH" : "POST", body: draft }));
    } catch (reason) { setError(messageFor(reason)); }
    finally { setPending(false); }
  }
  return <Modal open drawer onOpenChange={open => { if (!open && !pending) onClose(); }}
    title={item ? "编辑 Agent" : "新建 Agent"} description="为常用模型保存名称与专属工作指令。">
    <form className="dialog-form" onSubmit={submit}>
      <Field label="名称"><input autoFocus required maxLength={60} placeholder="例如 项目规划助手" value={draft.name} onChange={event => set({ name: event.target.value })} /></Field>
      <Field label="服务"><Choice label="模型服务" value={draft.provider} options={providerOptions} onChange={value =>
        set({ provider: value as Provider, model: value === "deepseek" ? "deepseek-chat" : value === "codex" ? "codex-cli" : "" })} /></Field>
      {draft.provider === "ollama" && models.length > 0 ?
        <Field label="模型"><Choice label="本机模型" value={draft.model} options={models.map(model => ({ value: model, label: model }))}
          onChange={value => set({ model: value })} /></Field> :
        <Field label="模型标识" hint={draft.provider === "ollama" ? "连接 Ollama 后可选取本机模型。" : undefined}>
          <input required maxLength={128} placeholder="输入服务支持的模型标识" value={draft.model} onChange={event => set({ model: event.target.value })} />
        </Field>}
      <Field label="工作指令" hint="可选。说明助手应如何组织回答。"><textarea rows={5} maxLength={1600} placeholder="例如 将需求整理成目标、执行步骤和验收条件。"
        value={draft.instructions} onChange={event => set({ instructions: event.target.value })} /></Field>
      {error && <Notice>{error}</Notice>}
      <div className="dialog-actions"><Button onClick={onClose} disabled={pending}>取消</Button>
        <Button type="submit" tone="primary" disabled={pending || !draft.name.trim() || !draft.model.trim()}>{pending ? "正在保存" : "保存 Agent"}</Button></div>
    </form>
  </Modal>;
}

export function KeyForm({ api, channel, onClose, onSave }: { api: Api; channel: Channel; onClose: () => void; onSave: () => void }) {
  const [key, setKey] = useState("");
  const [remove, setRemove] = useState(false);
  const [pending, setPending] = useState(false);
  const [error, setError] = useState("");
  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (pending) return;
    setPending(true);
    setError("");
    try {
      await api("/api/studio/keys/" + channel.id, { method: "POST", body: { key: remove ? "" : key.trim() } });
      setKey("");
      onSave();
    } catch (reason) { setError(messageFor(reason)); }
    finally { setPending(false); }
  }
  return <Modal open onOpenChange={open => { if (!open && !pending) onClose(); }} title={channel.label + " 密钥"}
    description="密钥使用当前 Windows 用户 DPAPI 加密，保存后只显示掩码。">
    <form className="dialog-form" onSubmit={submit}>
      {channel.configured && <Pill tone="good">{channel.key_hint}</Pill>}
      {remove ? <Notice kind="info">移除此密钥后，使用 {channel.label} 的 Agent 需要重新配置才能请求模型。</Notice> :
        <Field label="API 密钥"><input autoFocus type="password" autoComplete="off" required maxLength={515} placeholder="sk-"
          value={key} onChange={event => setKey(event.target.value)} /></Field>}
      {error && <Notice>{error}</Notice>}
      <div className="dialog-actions">
        {channel.configured && !remove && <Button tone="quiet" className="mr-auto" disabled={pending} onClick={() => { setKey(""); setRemove(true); }}>
          <Trash2 size={15} />移除密钥</Button>}
        <Button onClick={remove ? () => setRemove(false) : onClose} disabled={pending}>取消</Button>
        <Button type="submit" tone={remove ? "danger" : "primary"} disabled={pending || (!remove && !key.trim())}>
          {pending ? "正在处理" : remove ? "确认移除" : "保存密钥"}</Button>
      </div>
    </form>
  </Modal>;
}

export function AgentRemove({ api, agent, onClose, onRemove }: { api: Api; agent: Agent; onClose: () => void; onRemove: () => void }) {
  const [pending, setPending] = useState(false);
  const [error, setError] = useState("");
  async function confirm() {
    setPending(true);
    try {
      await api("/api/studio/agents/" + agent.id, { method: "DELETE" });
      onRemove();
    } catch (reason) { setError(messageFor(reason)); }
    finally { setPending(false); }
  }
  return <Modal open onOpenChange={open => { if (!open && !pending) onClose(); }} title="移除 Agent" description={"将移除「" + agent.name + "」的工作配置。"}>
    {error && <Notice>{error}</Notice>}
    <div className="dialog-actions"><Button onClick={onClose} disabled={pending}>取消</Button>
      <Button tone="danger" onClick={confirm} disabled={pending}>确认移除</Button></div>
  </Modal>;
}
