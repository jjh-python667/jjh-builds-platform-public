import {
  ArrowDownRight, ArrowLeftRight, ArrowRight, Bot, ChevronDown,
  Cpu, HardDrive, Layers3, LayoutGrid, LockKeyhole, LogIn, LogOut, Menu as MenuIcon,
  MessageSquare, PanelLeftClose, PanelLeftOpen, PanelRightOpen, Plus,
  RefreshCw, Search, Server, ShieldCheck, SquareTerminal,
} from "lucide-react";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import type { FormEvent } from "react";
import { apiWithToken, diskSize, displayTime, messageFor, useResource } from "./api";
import type { Api, CanvasOpenResult, Resource } from "./api";
import { AgentCenter } from "./agents";
import { ArtifactDock } from "./artifact";
import { providerName } from "./chat";
import { RelayPage } from "./relay";
import { MachinesPage, StoragePage } from "./systems";
import { Button, ButtonLink, Empty, Field, InlineLink, Loading, Menu, Meter, Modal, Notice, PageHeader, Panel, Pill, SectionTitle } from "./ui";
import type { AutonomySummary, Channel, Disk, Engine, Fleet, Identity, Items, Page, Quota, QuotaSlot, Workspace } from "./types";
import { CommandPalette, operations, OpsDrawer } from "./studio-tools";
import type { CommandItem } from "./studio-tools";
import { presets, StudioContext } from "./workbench";
import type { Artifact, Preset, ProvenanceMeta, RelaySeed, StudioControls } from "./workbench";

const navigation = [
  { id: "chat", label: "对话工作台", icon: MessageSquare },
  { id: "relay", label: "双脑接力", icon: ArrowLeftRight },
  { id: "overview", label: "工作台概览", icon: LayoutGrid },
  { id: "engines", label: "多引擎调度", icon: Cpu },
  { id: "agents", label: "Agent 中心", icon: Bot },
  { id: "machines", label: "虚拟机", icon: Server },
  { id: "storage", label: "存储与快照", icon: HardDrive },
] satisfies Array<{ id: Page; label: string; icon: typeof Cpu }>;

const currentPage = () => navigation.find(item => "#" + item.id === location.hash.split("/")[0])?.id ?? "overview";
const publicApi = apiWithToken();
export type PageProps = { api: Api; identity: Identity; workspace: Resource<Workspace>; refresh: number };

export function App({ embedded, token, onLogin }: { embedded?: boolean; token?: string; onLogin?: () => void } = {}) {
  const [page, setPage] = useState<Page>(() => embedded && !location.hash ? "chat" : currentPage());
  const [routeHash, setRouteHash] = useState(() => location.hash);
  const relayTaskId = /^#relay\/task\/(tsk_[0-9a-f]{16})$/.exec(routeHash)?.[1];
  const [session, setSession] = useState<{ token: string; identity: Identity }>();
  const activeToken = useRef("");
  const [login, setLogin] = useState(false);
  const [navOpen, setNavOpen] = useState(false);
  const [sidebarCollapsed, setSidebarCollapsed] = useState(false);
  const [commandsOpen, setCommandsOpen] = useState(false);
  const [opsOpen, setOpsOpen] = useState(false);
  const [canvasOpen, setCanvasOpen] = useState(false);
  const [artifact, setArtifact] = useState<Artifact>();
  const [agentId, setAgentId] = useState("auto");
  const [preset, setPreset] = useState<Preset>("");
  const [conversation, setConversation] = useState(0);
  const [allowCloud, setAllowCloud] = useState(false);
  const [busy, setBusy] = useState(false);
  const [relaySeed, setRelaySeed] = useState<RelaySeed>();
  const relaySequence = useRef(0);
  const [refresh, setRefresh] = useState(0);
  const [sessionExpired, setSessionExpired] = useState(false);
  const health = useResource<{ status: string }>(publicApi, "/healthz", refresh);
  const serviceUp = !health.error && health.data?.status === "ok";

  const clearSessionUI = useCallback(() => {
    setAgentId("auto");
    setPreset("");
    setAllowCloud(false);
    setBusy(false);
    setCanvasOpen(false);
    setArtifact(undefined);
    setRelaySeed(undefined);
  }, []);

  const logout = useCallback(() => {
    activeToken.current = "";
    setSession(undefined);
    setSessionExpired(false);
    clearSessionUI();
  }, [clearSessionUI]);

  const expire = useCallback((token: string) => {
    if (activeToken.current !== token) return;
    activeToken.current = "";
    setSession(undefined);
    setSessionExpired(true);
    clearSessionUI();
  }, [clearSessionUI]);

  const api = useMemo(() => apiWithToken(session?.token, session ? () => expire(session.token) : undefined), [session, expire]);
  const workspace = useResource<Workspace>(api, session ? "/api/studio/workspace" : null, refresh);
  const autonomy = useResource<AutonomySummary>(api, session ? "/api/studio/autonomy/summary" : null, refresh);
  const title = navigation.find(item => item.id === page)?.label || "对话工作台";

  useEffect(() => {
    if (!embedded || !token) return;
    const controller = new AbortController();
    void apiWithToken(token)<Identity>("/v2/me", { signal: controller.signal })
      .then(identity => { if (!controller.signal.aborted) { activeToken.current = token; setSession({ token, identity }); } })
      .catch(() => {});
    return () => controller.abort();
  }, [embedded, token]);

  useEffect(() => {
    const navigate = () => { setPage(currentPage()); setRouteHash(location.hash); setNavOpen(false); };
    window.addEventListener("hashchange", navigate);
    return () => window.removeEventListener("hashchange", navigate);
  }, []);

  useEffect(() => {
    if (embedded) return;
    const shortcut = (event: KeyboardEvent) => {
      if (event.key.toLowerCase() === "k" && (event.ctrlKey || event.metaKey) && !event.altKey) {
        event.preventDefault();
        setCommandsOpen(open => !open);
      }
    };
    window.addEventListener("keydown", shortcut);
    return () => window.removeEventListener("keydown", shortcut);
  }, [embedded]);

  const showLogin = () => onLogin ? onLogin() : setLogin(true);
  const go = (target: string) => {
    const clean = target.replace(/^#/, "");
    location.hash = clean;
    setRouteHash(location.hash);
    const matched = navigation.find(item => item.id === clean.split("/")[0]);
    if (matched) setPage(matched.id);
    setNavOpen(false);
  };
  const prepareRelay = (target: Engine, input = "", provenance?: ProvenanceMeta) => {
    setRelaySeed({
      key: ++relaySequence.current,
      target,
      requirement: input.trim().slice(0, 300),
      privacy: provenance?.privacy,
      sourceRefs: provenance?.sourceRefs,
    });
    go("relay");
  };

  const controls: StudioControls = {
    agentId,
    selectAgent: setAgentId,
    preset,
    selectPreset: setPreset,
    conversation,
    newConversation: () => setConversation(value => value + 1),
    allowCloud,
    setAllowCloud,
    busy,
    setBusy,
    openArtifact: item => {
      if (!session) { showLogin(); return; }
      if (item) {
        setArtifact(prev => prev && prev.id === item.id ? prev : {
          ...item,
          versions: item.versions || [{ version: 1, document: item.text, summary: "初始版本" }],
          activeVersion: item.activeVersion || 1,
        });
        // Register ownership & inherit sticky privacy on the server immediately on canvas open
        if (!item.docId && item.text) {
          void api<CanvasOpenResult>("/api/studio/canvas/open", {
            method: "POST",
            body: {
              document: item.text,
              language: item.language || item.format,
              title: item.title,
              privacy: item.privacy || "standard",
              ...(item.sourceRefs?.length ? { source_refs: item.sourceRefs } : {}),
            },
          }).then(opened => {
            setArtifact(prev => prev && prev.id === item.id ? {
              ...prev,
              docId: opened.doc_id,
              activeVersion: opened.version,
              privacy: opened.privacy,
            } : prev);
          }).catch(() => {});
        }
      }
      setCanvasOpen(true);
    },
    updateArtifact: setArtifact,
    openOps: () => setOpsOpen(true),
    relaySeed,
    prepareRelay,
    clearRelaySeed: () => setRelaySeed(undefined),
  };

  const commands: CommandItem[] = [
    { label: "新建会话", group: "对话", keywords: "chat new reset 对话", run: () => { controls.newConversation(); go("chat"); } },
    { label: "切换至智能自动调度", group: "切换模型", keywords: "auto 自动 择优", run: () => { setAgentId("auto"); go("chat"); } },
    { label: "打开交付物画布", group: "工作区", keywords: "artifact canvas 代码 回执 画布", run: () => controls.openArtifact() },
    { label: "打开养号与隔离管理面板", group: "专业设置", keywords: "养号 隔离 风控 Fleet settings 代理 指纹", run: () => setOpsOpen(true) },
    { label: "跳转旧版控制台", group: "工作区", keywords: "/legacy 旧版 兼容", run: () => location.assign("/legacy") },
    ...navigation.map(item => ({ label: item.label, group: "视图", run: () => go(item.id) })),
    ...Object.entries(presets).map(([key, label]) => ({
      label,
      group: "角色预设",
      keywords: key + (key === "planner" ? " 需求拆解 架构" : key === "reviewer" ? " 审稿" : key === "editor" ? " 文档润色" : " 代码"),
      run: () => { setPreset(key as Preset); go("chat"); },
    })),
    ...(workspace.data?.agents || []).map(agent => ({
      label: agent.name,
      group: "切换模型",
      keywords: providerName[agent.provider] + " @" + agent.provider + " " + agent.model,
      run: () => { setAgentId(agent.id); go("chat"); },
    })),
    { label: "指定 Codex 执行", group: "执行引擎", keywords: "@codex 派单", run: () => prepareRelay("codex") },
    { label: "指定反重力执行", group: "执行引擎", keywords: "@antigravity 审批 交付", run: () => prepareRelay("antigravity") },
    ...operations.map(item => ({
      label: item.title,
      group: "养号与隔离",
      keywords: item.keywords + " " + item.detail,
      run: () => item.href.startsWith("#") ? go(item.href) : location.assign(item.href),
    })),
  ];

  const pageProps: PageProps | undefined = session ? { api, identity: session.identity, workspace, refresh } : undefined;
  let content;
  if (page === "overview") content = <Overview health={health} data={pageProps} onLogin={showLogin} />;
  else if (!pageProps) content = <>
    <PageHeader title={title} description="输入本机操作员口令后继续。" />
    <div className="zen-lock-panel"><Empty title="工作台已锁定" detail="使用现有 18767 操作员口令解锁，所有能力完整就绪。"
      action={<Button tone="primary" onClick={showLogin}><LockKeyhole size={15} />解锁工作台</Button>} /></div>
  </>;
  else if (page === "engines") content = <Engines {...pageProps} />;
  else if (page === "relay") content = <RelayPage {...pageProps} taskId={relayTaskId} onNavigate={go} />;
  else if (page === "agents" || page === "chat") content = <AgentCenter {...pageProps} compact={page === "chat"} />;
  else if (page === "machines") content = <MachinesPage {...pageProps} />;
  else content = <StoragePage {...pageProps} />;

  const managedCapsule = session && serviceUp && !busy ? autonomy.data?.capsule_text || "" : "";
  const capsuleState = busy
    ? "busy"
    : managedCapsule && autonomy.data?.capsule_tone === "attention"
      ? "attention"
      : serviceUp
        ? "online"
        : health.pending
          ? "checking"
          : "offline";
  const capsuleText = busy
    ? "正在响应"
    : managedCapsule || (serviceUp ? "系统就绪" : health.pending ? "正在连接" : "离线待命");

  return <StudioContext.Provider value={controls}>
    <div className={"app-shell" + (sidebarCollapsed ? " sidebar-collapsed" : "")}>
      {!embedded && <><aside className={"sidebar" + (navOpen ? " sidebar-open" : "")} aria-label="主导航">
        <a className="brand" href={session ? "#chat" : "#overview"} onClick={() => setNavOpen(false)}>
          <span className="brand-mark"><Layers3 size={19} strokeWidth={2.1} /></span>
          <span className="brand-text"><strong>18767 Studio</strong><small>JJH Builds</small></span>
        </a>
        <div className="nav-section">
          <div className="nav-label">专注空间</div>
          <nav>{navigation.slice(0, 2).map(({ id, label, icon: Icon }) =>
            <a key={id} href={"#" + id} className="nav-link" aria-current={page === id ? "page" : undefined}
              aria-label={label} title={label} onClick={() => setNavOpen(false)}>
              <Icon size={17} /><span className="nav-text">{label}</span>
            </a>)}</nav>
        </div>
        <div className="nav-section">
          <div className="nav-label">资源与控制</div>
          <nav>{navigation.slice(2).map(({ id, label, icon: Icon }) =>
            <a key={id} href={"#" + id} className="nav-link" aria-current={page === id ? "page" : undefined}
              aria-label={label} title={label} onClick={() => setNavOpen(false)}>
              <Icon size={17} /><span className="nav-text">{label}</span>
            </a>)}</nav>
        </div>
        <div className="sidebar-foot">
          <button type="button" className="nav-link nav-action" title="养号、隔离与设置" aria-label="养号与隔离抽屉"
            onClick={() => { setNavOpen(false); setOpsOpen(true); }}>
            <ShieldCheck size={17} /><span className="nav-text">养号与隔离</span>
          </button>
          <a className="nav-link" href="/legacy" title="旧版控制台" aria-label="旧版控制台">
            <SquareTerminal size={17} /><span className="nav-text">旧版控制台</span><ArrowDownRight size={14} className="nav-tail" />
          </a>
        </div>
      </aside>
      {navOpen && <button className="mobile-scrim" type="button" aria-label="收起导航" onClick={() => setNavOpen(false)} />}</>}
      <div className="app-main">
        {!embedded && <header className="topbar">
          <div className="topbar-left">
            <button className="icon-button mobile-toggle" type="button" aria-label="打开导航" aria-expanded={navOpen}
              onClick={() => setNavOpen(!navOpen)}><MenuIcon size={20} /></button>
            <button className="icon-button desktop-toggle" type="button"
              aria-label={sidebarCollapsed ? "展开侧边栏" : "折叠侧边栏"}
              title={sidebarCollapsed ? "展开侧边栏" : "折叠侧边栏"}
              aria-expanded={!sidebarCollapsed}
              onClick={() => setSidebarCollapsed(value => !value)}>
              {sidebarCollapsed ? <PanelLeftOpen size={18} /> : <PanelLeftClose size={18} />}
            </button>
            <span className="topbar-title">{title}</span>
          </div>

          <button type="button" className={"status-capsule " + capsuleState} onClick={() => setOpsOpen(true)}
            aria-label={"全局状态：" + capsuleText} title="全局运行状态 · 点击打开养号与隔离面板">
            <span className="status-pulse" />
            <span>{capsuleText}</span>
          </button>

          <div className="topbar-actions">
            <Button tone="quiet" className="command-trigger" aria-label="打开命令面板" onClick={() => setCommandsOpen(true)}>
              <Search size={15} /><kbd>Ctrl K</kbd>
            </Button>
            <button className="icon-button" type="button" aria-label="养号、隔离与设置" title="养号、隔离与设置"
              onClick={() => setOpsOpen(true)}><ShieldCheck size={18} /></button>
            {session && <button className="icon-button" type="button" aria-label="交付物画布" title="交付物画布"
              aria-pressed={canvasOpen} onClick={() => setCanvasOpen(open => !open)}><PanelRightOpen size={17} /></button>}
            <button className="icon-button" type="button" aria-label="刷新当前页面数据" title="刷新数据"
              onClick={() => setRefresh(n => n + 1)}><RefreshCw size={16} className={health.pending ? "spin" : ""} /></button>
            {session ? <Menu label="操作员菜单" trigger={<><span className="avatar">操</span><ChevronDown size={13} /></>}
              items={[
                { label: "养号与隔离设置", icon: <ShieldCheck size={15} />, onSelect: () => setOpsOpen(true) },
                { label: "打开旧版控制台", icon: <SquareTerminal size={15} />, onSelect: () => { location.assign("/legacy"); } },
                { label: "锁定工作台", icon: <LogOut size={15} />, onSelect: logout },
              ]} /> : <Button tone="primary" onClick={showLogin}><LockKeyhole size={14} /><span>解锁</span></Button>}
          </div>
        </header>}

        <div className={"workspace-frame" + (session && canvasOpen ? " canvas-open" : "")}>
          <main className={"page-content" + (page === "chat" && session ? " page-conversation" : "")} id="main-content">
            {sessionExpired && !session && <Notice kind="info">操作员会话已失效，请重新解锁。</Notice>}
            {content}
          </main>
          {session && canvasOpen && <ArtifactDock api={api} artifact={artifact} onClose={() => setCanvasOpen(false)} />}
        </div>
      </div>
      {login && <Login onClose={() => setLogin(false)} onSuccess={(token, identity) => {
        activeToken.current = token;
        setSession({ token, identity });
        setSessionExpired(false);
        setLogin(false);
        if (!location.hash) go("chat");
      }} />}
      {commandsOpen && <CommandPalette items={commands} onClose={() => setCommandsOpen(false)} />}
      {opsOpen && <OpsDrawer api={api} authenticated={Boolean(session)} onClose={() => setOpsOpen(false)}
        onAutonomyChange={() => setRefresh(n => n + 1)} />}
    </div>
  </StudioContext.Provider>;
}

function Login({ onClose, onSuccess }: { onClose: () => void; onSuccess: (token: string, identity: Identity) => void }) {
  const [password, setPassword] = useState("");
  const [pending, setPending] = useState(false);
  const [error, setError] = useState("");
  const request = useRef<AbortController>(null);
  useEffect(() => () => request.current?.abort(), []);
  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const token = password.trim();
    if (!token || pending) return;
    const controller = new AbortController();
    request.current = controller;
    setPending(true);
    setError("");
    try {
      const identity = await apiWithToken(token)<Identity>("/v2/me", { signal: controller.signal });
      if (identity.subject_id !== "operator") {
        setError("请输入现有的操作员口令。");
      } else if (!controller.signal.aborted) {
        setPassword("");
        onSuccess(token, identity);
      }
    } catch (reason) {
      if (!controller.signal.aborted) setError(messageFor(reason));
    } finally {
      if (!controller.signal.aborted) setPending(false);
    }
  }
  return <Modal open onOpenChange={open => { if (!open) onClose(); }} title="解锁 Studio" description="使用 18767 现有的本机操作员口令。">
    <form className="dialog-form" onSubmit={submit}>
      <Field label="操作员口令"><input autoFocus type="password" autoComplete="off" required maxLength={128}
        placeholder="输入口令" value={password} onChange={event => setPassword(event.target.value)} /></Field>
      {error && <Notice>{error}</Notice>}
      <div className="dialog-actions"><Button onClick={onClose}>取消</Button><Button type="submit" tone="primary" disabled={pending || !password.trim()}>
        <LogIn size={15} />{pending ? "正在验证" : "解锁工作台"}</Button></div>
    </form>
  </Modal>;
}

function Overview({ health, data, onLogin }: { health: Resource<{ status: string }>; data?: PageProps; onLogin: () => void }) {
  const api = data?.api || publicApi;
  const refresh = data?.refresh || 0;
  const quota = useResource<Quota>(api, data ? "/api/quota/status" : null, refresh);
  const fleet = useResource<Fleet>(api, data?.identity.fleet_enabled ? "/api/fleet/status" : null, refresh);
  const disk = useResource<Disk>(api, data ? "/api/studio/storage" : null, refresh);
  const tasks = data?.workspace.data?.handoffs;
  const serviceUp = !health.error && health.data?.status === "ok";

  return <div className="zen-overview">
    <h1 className="sr-only">工作台概览</h1>
    <section className="zen-hero" aria-labelledby="studio-hero">
      <p className="zen-eyebrow">
        <span className={"service-dot " + (serviceUp ? "online" : "")} />
        {serviceUp ? "18767 本机工作台在线" : health.pending ? "正在检查本机连接" : "等待本机服务连接"}
      </p>
      <h2 id="studio-hero">把复杂留给后台，<br />把专注还给创作与交付</h2>
      <p className="zen-lead">本机与云端引擎自动协同、无缝接力。按 <kbd>Ctrl K</kbd> 随时直达任意引擎、角色、画布或隔离控制。</p>
      <div className="zen-hero-actions">
        {data ? (
          <>
            <ButtonLink href="#chat" tone="primary"><MessageSquare size={16} />进入对话工作台</ButtonLink>
            <ButtonLink href="#relay" tone="secondary"><ArrowLeftRight size={16} />发起双脑接力</ButtonLink>
          </>
        ) : (
          <>
            <Button tone="primary" onClick={onLogin}><LockKeyhole size={16} />解锁工作台</Button>
            <ButtonLink href="/legacy" tone="quiet">旧版控制台</ButtonLink>
          </>
        )}
      </div>
    </section>

    {data && <section className="zen-strip" aria-label="工作区状态摘要">
      <a href="#engines" className="zen-strip-item">
        <span className="zen-strip-label">可用引擎槽位</span>
        <strong>{quota.data ? `${quota.data.pools.overall.available_count} / ${quota.data.pools.overall.total_slots}` : "—"}</strong>
      </a>
      <a href="#relay" className="zen-strip-item">
        <span className="zen-strip-label">双脑接力</span>
        <strong>{tasks ? `${tasks.length} 项` : "—"}</strong>
      </a>
      <a href="#machines" className="zen-strip-item">
        <span className="zen-strip-label">运行节点</span>
        <strong>{fleet.data ? `${fleet.data.items.filter(item => item.power_state === "running").length} 台在线` : data.identity.fleet_enabled ? "Fleet 托管" : "本机节点"}</strong>
      </a>
      <a href="#storage" className="zen-strip-item">
        <span className="zen-strip-label">{disk.data?.drive ? disk.data.drive.replace(":", "") + " 盘剩余" : "工作台存储"}</span>
        <strong>{disk.data ? diskSize(disk.data.free_bytes) : "—"}</strong>
      </a>
    </section>}

    {data && tasks && tasks.length > 0 && <section className="zen-recent">
      <div className="zen-recent-head">
        <span>最近接力</span>
        <InlineLink href="#relay">全部记录</InlineLink>
      </div>
      <div className="zen-recent-list">
        {tasks.slice(0, 4).map(task => <a className="zen-recent-row" key={task.id} href="#relay">
          <strong>{task.title}</strong>
          <small>{displayTime(task.updated_at)}</small>
          <Pill tone={task.reference ? "good" : "muted"}>{task.reference ? "已提交" : "草稿"}</Pill>
        </a>)}
      </div>
    </section>}
  </div>;
}

function Connection({ icon: Icon, color, name, detail, status, active }: {
  icon: typeof Cpu; color: string; name: string; detail: string; status: string; active: boolean;
}) {
  return <div className="connection-row">
    <span className={"tile-icon tile-" + color}><Icon size={17} /></span>
    <div className="row-text"><strong>{name}</strong><small>{detail}</small></div>
    <Pill tone={active ? "good" : "muted"}>{status}</Pill>
  </div>;
}

const quotaStages: Record<string, string> = {
  READY: "就绪", WARMING: "预热", COOLDOWN: "冷却中", OFFLINE: "离线", ERROR: "异常",
  UNKNOWN: "待上报", RATE_LIMITED: "额度受限", EXHAUSTED: "额度耗尽", STANDBY: "待命",
};

function Engines({ api, identity, refresh }: PageProps) {
  const quota = useResource<Quota>(api, "/api/quota/status", refresh);
  const providers = useResource<Items<Channel>>(api, "/api/studio/providers", refresh);
  const [selected, setSelected] = useState<string>();
  const slot = quota.data?.items.find(item => item.slot_id === selected);

  return <>
    <PageHeader title="多引擎调度" description="查看 Codex 与反重力可用槽位、模型通道与节点状态。"
      actions={<ButtonLink tone="primary" href="#relay"><Plus size={16} />发起接力</ButtonLink>} />
    {quota.error && <Notice>{quota.error}</Notice>}
    {quota.pending && !quota.data && <Panel><Loading label="正在读取引擎额度" /></Panel>}
    {quota.data && <div className="engine-pools">
      {(["codex", "antigravity"] as const).map((key, i) => <Panel key={key}>
        <SectionTitle title={i ? "反重力" : "Codex"}>
          <Pill tone={quota.data!.pools[key].available_count ? "good" : "muted"}>
            {quota.data!.pools[key].available_count + " / " + quota.data!.pools[key].total_slots + " 可用"}
          </Pill>
        </SectionTitle>
        <div className="slot-list">
          {quota.data!.items.filter(item => item.slot_type === key).map(item => <button className="slot-row" type="button" key={item.slot_id} onClick={() => setSelected(item.slot_id)}>
            <div className="slot-head"><strong>{item.label}</strong><Pill tone={item.available ? "good" : item.stage === "COOLDOWN" ? "warn" : "muted"}>{quotaStages[item.stage] || "待查看"}</Pill></div>
            {item.remaining_pct === null ? <small>额度待上报</small> :
              <div className="slot-meter"><Meter value={item.remaining_pct} label={item.label + "剩余额度"} /><small>{item.remaining_pct}%</small></div>}
            {item.is_recommended && <span className="recommendation">推荐槽位</span>}
          </button>)}
        </div>
      </Panel>)}
    </div>}
    <div className="overview-grid">
      <Panel><SectionTitle title="模型连接"><InlineLink href="#agents">管理 Agent</InlineLink></SectionTitle>
        {providers.error ? <Notice>{providers.error}</Notice> : !providers.data ? <Loading /> : <div className="overview-connect">
          {providers.data.items.map(row => <Connection key={row.id} icon={Bot} color="violet" name={row.label}
            detail={row.local ? "本机推理" : "云端推理"} status={row.local ? "本地服务" : row.configured ? "密钥已配置" : "待配置"} active={row.configured} />)}
        </div>}
      </Panel>
      <Panel><SectionTitle title="虚拟机引擎"><InlineLink href="#machines">查看节点</InlineLink></SectionTitle>
        <div className="callout"><span className="tile-icon tile-teal"><ShieldCheck size={19} /></span><div>
          <strong>{identity.fleet_enabled ? "Fleet 统一管理" : "本机 VirtualBox"}</strong>
          <p>{identity.fleet_enabled ? "节点额度与在线状态来自 Fleet。" : "查看本机虚拟机及可用的恢复点。"}</p>
        </div></div>
      </Panel>
    </div>
    {slot && <QuotaDrawer slot={slot} onClose={() => setSelected(undefined)} />}
  </>;
}

function QuotaDrawer({ slot, onClose }: { slot: QuotaSlot; onClose: () => void }) {
  return <Modal open drawer onOpenChange={open => { if (!open) onClose(); }} title={slot.label} description="引擎槽位状态与额度明细">
    <dl className="detail-list">
      <div><dt>状态</dt><dd><Pill tone={slot.available ? "good" : "muted"}>{quotaStages[slot.stage] || "待查看"}</Pill></dd></div>
      <div><dt>剩余额度</dt><dd>{slot.remaining_pct === null ? "待上报" : slot.remaining_pct + "%"}</dd></div>
      <div><dt>预计重置</dt><dd>{displayTime(slot.reset_at)}</dd></div>
      <div><dt>调度</dt><dd>{slot.active ? "当前槽位" : slot.is_recommended ? "推荐槽位" : "等待调度"}</dd></div>
    </dl>
    <div className="dialog-actions"><ButtonLink href="#relay" tone="primary">打开接力台<ArrowRight size={15} /></ButtonLink></div>
  </Modal>;
}
