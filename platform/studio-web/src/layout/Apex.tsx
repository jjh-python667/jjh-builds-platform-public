import { lazy, Suspense, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import {
  Activity, Aperture, BookOpen, Clock3, Cpu, GitBranch, LockKeyhole, Network, Server,
  PanelLeftClose, PanelLeftOpen, PanelRightOpen, Search, Users, Workflow, X,
} from "lucide-react";
import { apiWithToken, useResource } from "../api";
import { useEngines, useSnapshot } from "../components/gnomon/EngineContext";
import { rankNavigation, recordNavigation } from "../engines/navigationSearch";
import { operatorToken } from "../telemetry/breadcrumbs";
import { Atelier } from "./Atelier";
import { Workbench, type WorkshopRoute } from "../workbench-view";
import "./apex.css";

const Diagnostics = lazy(() => import("../telemetry/Diagnostics").then(module => ({ default: module.Diagnostics })));
const Chronicle = lazy(() => import("../telemetry/Chronicle").then(module => ({ default: module.Chronicle })));

const navigation = [
  { id: "command", label: "指挥纸", group: "核心中枢", terms: "zhihuizhi zhz command chat", icon: BookOpen, href: "/" },
  { id: "workbench", label: "Studio 工作台", group: "业务工坊", terms: "gongzuotai gzt studio workbench gongfang", icon: GitBranch, href: "/?studio=workbench" },
  { id: "accounts", label: "养号与账号池", group: "业务工坊", terms: "yanghaoyuzhanghaochi yhyzhc account quota", icon: Users, href: "/?studio=accounts" },
  { id: "nodes", label: "代理与节点", group: "业务工坊", terms: "dailiyujiedian dlyjd proxy fleet network", icon: Network, href: "/?studio=nodes" },
  { id: "fleet", label: "Fleet 集群管理", group: "业务工坊", terms: "fleet VM jiqunguanli jqgl failover", icon: Server, href: "/?studio=fleet" },
  { id: "flows", label: "自动化任务流", group: "业务工坊", terms: "zidonghuarenwuliu zdhrwl tasks workflow relay", icon: Workflow, href: "/?studio=flows" },
  { id: "logs", label: "黑匣子日志", group: "观测与档案", terms: "heixiazirizhi hxzrz blackbox logs diagnostics fts", icon: Activity, href: "/?diagnostics" },
  { id: "history", label: "编年史·来时路", group: "观测与档案", terms: "biannianshilailu bnsl sl bnslsl chronicle history", icon: Clock3, href: "/?chronicle" },
  { id: "settings", label: "机芯与系统设置", group: "观测与档案", terms: "jixinyuxitongshezhi jxyxtsz gpu settings storage", icon: Cpu, href: "/?studio=settings" },
] as const;
type Entry = typeof navigation[number];
const groups = [...new Set(navigation.map(item => item.group))];
const models = ["qwen2.5-coder:7b", "deepseek-r1:8b", "qwen2.5vl:7b"];

const aliases: Record<string, Entry["id"]> = {
  overview: "workbench", workbench: "workbench", chat: "command", command: "command",
  accounts: "accounts", account: "accounts", browser: "accounts", profiles: "accounts", quota: "accounts",
  nodes: "nodes", proxies: "nodes", proxy: "nodes", "dual-track": "nodes",
  fleet: "fleet", machines: "fleet", "local-vms": "fleet", relay: "flows", flows: "flows", tasks: "flows",
  dispatch: "flows", automation: "flows", storage: "settings", settings: "settings", nvml: "settings", models: "settings",
  agents: "settings", engines: "settings", health: "settings", config: "settings", "ai-eco": "settings", locks: "flows", cage: "flows",
  logs: "logs", diagnostics: "logs", history: "history", chronicle: "history",
};

function locationEntry(): { entry: Entry; subview: string } {
  const query = new URLSearchParams(location.search);
  const [hash, area, task] = location.hash.slice(1).split("/");
  const view = query.get("studio") || query.get("view") || "";
  const routeKey = hash && Object.hasOwn(aliases, hash) ? hash : view;
  const id = query.has("chronicle") ? "history" : query.has("diagnostics") ? "logs" :
    routeKey && Object.hasOwn(aliases, routeKey) ? aliases[routeKey] :
      query.has("workbench") || query.has("studio") || hash ? "workbench" : "command";
  const subview = query.get("panel") || (id === "accounts" && ["browser", "profiles", "quota"].includes(routeKey) ?
    routeKey === "browser" ? "profiles" : routeKey : id === "flows" && hash === "relay" && area === "task" ? task || "" :
    ["health", "config", "models", "agents", "engines", "tasks", "dispatch", "locks", "cage", "machines", "local-vms"].includes(routeKey) ? routeKey : "");
  return { entry: navigation.find(item => item.id === id)!, subview };
}

function Inspector({ open, close, status }: { open: boolean; close: () => void; status: string }) {
  const { movement, telemetry } = useSnapshot();
  const panel = useRef<HTMLElement>(null);
  const gpu = movement?.gpu;
  const mib = (x: number) => Math.round(x / 1048576).toLocaleString("zh-CN");
  useEffect(() => {
    const element = panel.current;
    if (!element || !open) return;
    if (matchMedia("(prefers-reduced-motion: reduce)").matches) return;
    // Critical damping: x(t) = (1 + ωt)e^(-ωt) with zero initial velocity.
    const frames = Array.from({ length: 25 }, (_, i) => {
      const t = i / 24 * 8;
      return { transform: `translateX(${i === 24 ? 0 : Math.round(360 * (1 + t) * Math.exp(-t))}px)`, easing: "steps(1, end)" };
    });
    const animation = element.animate(frames, { duration: 320, easing: "linear" });
    return () => animation.cancel();
  }, [open]);
  return <aside ref={panel} className="apex-inspector" aria-label="检查器" hidden={!open}>
    <header><h2>机芯检查器</h2><button type="button" aria-label="关闭检查器" onClick={close}><X size={16}/></button></header>
    <dl>
      <div><dt>连接</dt><dd>{status}</dd></div>
      <div><dt>现役发布</dt><dd><code>{telemetry.releaseId}</code></dd></div>
      <div><dt>显卡</dt><dd>{gpu?.name ?? (gpu?.source === "nvml" ? "NVML 已接通" : "等待 NVML 采样")}</dd></div>
      <div><dt>显存</dt><dd>{gpu?.total ? `${mib(gpu.total - gpu.free)} / ${mib(gpu.total)} MiB` : "待采样"}</dd></div>
      <div><dt>温度</dt><dd>{gpu?.temperature == null ? "待采样" : `${gpu.temperature} °C`}</dd></div>
      <div><dt>Ollama 常驻</dt><dd>{gpu?.resident == null ? "待采样" : gpu.resident.join(" · ") || "当前无常驻模型"}</dd></div>
      <div><dt>最近 2PC</dt><dd>{movement?.saga.map(receipt => `#${receipt.seq} ${receipt.phase}`).join(" · ") || "暂无回执"}</dd></div>
    </dl>
  </aside>;
}

export function Apex() {
  const [{ entry: route, subview }, setRoute] = useState(locationEntry);
  const view = useRef<HTMLDivElement>(null);
  const [token, setToken] = useState(operatorToken);
  const [rail, setRail] = useState(() => localStorage.getItem("apex-rail") === "collapsed" || innerWidth < 820);
  const [inspector, setInspector] = useState(false);
  const [model, setModel] = useState("");
  const [query, setQuery] = useState("");
  const [selected, setSelected] = useState(0);
  const [loginError, setLoginError] = useState("");
  const [routeError, setRouteError] = useState("");
  const palette = useRef<HTMLDialogElement>(null);
  const login = useRef<HTMLDialogElement>(null);
  const { store } = useEngines();
  const snapshot = useSnapshot();
  const api = useMemo(() => apiWithToken(token), [token]);
  const installed = useResource<{ items: string[] }>(api, token ? "/api/studio/ollama/models" : null);
  const gpu = snapshot.movement?.gpu;
  const matches = rankNavigation(navigation, query);
  const status = { live: "已连接", auth_required: "待连接", reconnecting: "重连中", offline_local: "离线" }[snapshot.connectionStatus];

  const go = (item: Entry, panel = "") => {
    const path = item.href + (panel ? "&panel=" + encodeURIComponent(panel) : "");
    if (path !== location.pathname + location.search + location.hash) history.pushState(null, "", path);
    recordNavigation(item.id);
    setRoute({ entry: item, subview: panel });
    setInspector(false);
    setToken(operatorToken());
    palette.current?.close();
  };
  useLayoutEffect(() => { if (view.current) view.current.scrollTop = 0; }, [route.id, subview]);
  useEffect(() => {
    const sync = () => { setRoute(locationEntry()); setToken(operatorToken()); };
    window.addEventListener("popstate", sync);
    window.addEventListener("hashchange", sync);
    return () => { window.removeEventListener("popstate", sync); window.removeEventListener("hashchange", sync); };
  }, []);
  useEffect(() => {
    const measure = () => document.documentElement.style.setProperty("--apex-hairline", `${1 / devicePixelRatio}px`);
    measure();
    window.addEventListener("resize", measure);
    const key = (event: KeyboardEvent) => {
      if (event.key.toLowerCase() === "k" && (event.ctrlKey || event.metaKey) && !event.shiftKey) {
        event.preventDefault();
        if (palette.current?.open) palette.current.close();
        else {
          setQuery(""); setSelected(0);
          palette.current?.showModal();
          palette.current?.querySelector("input")?.focus();
        }
      }
      if (event.key === "Escape" && !event.defaultPrevented && !palette.current?.open && !login.current?.open) setInspector(false);
    };
    window.addEventListener("keydown", key);
    return () => { window.removeEventListener("keydown", key); window.removeEventListener("resize", measure); };
  }, []);
  useEffect(() => { void store.toggleLocalOnly(true); }, [store]);
  useEffect(() => {
    if (snapshot.connectionStatus !== "live") return;
    setToken(operatorToken());
    void store.inspectMovement();
    const timer = window.setInterval(() => { void store.inspectMovement(); }, 4000);
    return () => window.clearInterval(timer);
  }, [snapshot.connectionStatus, store]);

  return <div className="apex" data-theme={snapshot.theme} data-collapsed={rail}>
    <aside className="apex-sidebar" aria-label="左侧导航">
      <div className="apex-identity"><Aperture size={22}/><div><strong>GNOMON</strong><small>APEX · CAL.01</small></div></div>
      {groups.map(group => <nav key={group} aria-label={group}>
        <h2>{group}</h2>
        {navigation.filter(item => item.group === group).map(item => <a key={item.id} href={item.href}
          aria-label={item.label} aria-current={route.id === item.id ? "page" : undefined} title={item.label}
          onClick={event => { if (event.button === 0 && !event.ctrlKey && !event.metaKey && !event.shiftKey && !event.altKey) { event.preventDefault(); go(item); } }}>
          <item.icon size={17}/><span>{item.label}</span>
        </a>)}
      </nav>)}
      <button className="apex-collapse" type="button" aria-label={rail ? "展开导航" : "折叠导航"} aria-expanded={!rail}
        onClick={() => { localStorage.setItem("apex-rail", rail ? "expanded" : "collapsed"); setRail(!rail); }}>
        {rail ? <PanelLeftOpen size={18}/> : <PanelLeftClose size={18}/>}<span>折叠导航</span>
      </button>
    </aside>
    <header className="apex-top">
      <div className="apex-crumb"><span>{route.group}</span><strong>{route.label}</strong></div>
      <button className="apex-search" type="button" onClick={() => { setQuery(""); setSelected(0); palette.current?.showModal(); }}>
        <Search size={16}/><span>搜索页面</span><kbd>Ctrl+K</kbd>
      </button>
      <div className="apex-actions">
        <button type="button" className="apex-route" disabled={!token || snapshot.replay !== undefined}
          title={routeError || "切换指挥路由"}
          onClick={() => { setRouteError(""); void store.toggleLocalOnly(snapshot.telemetry.sovereignty === "cloud")
            .then(() => setModel("")).catch(() => setRouteError("路由切换失败")); }}>
          {snapshot.telemetry.sovereignty === "cloud" ? "云端许可" : "本机优先"}
        </button>
        <select className="apex-model" aria-label="切换模型" value={model} onChange={event => setModel(event.target.value)}>
          <option value="">自动选择模型</option>
          {(installed.data?.items ?? []).filter(item => models.includes(item) || item === model).map(item => <option key={item}>{item}</option>)}
        </select>
        <button className="apex-gpu" type="button" onClick={() => setInspector(!inspector)} aria-label="RTX 2070 活体机芯">
          <Cpu size={16}/><span key={gpu?.name ?? "nvml"}>{gpu?.name?.replace(/^NVIDIA GeForce /, "") ?? "NVML"}</span><strong key={gpu?.temperature ?? "pending"}>{gpu?.temperature == null ? "—" : `${gpu.temperature}°`}</strong>
        </button>
        <button type="button" className="apex-theme" onClick={() => store.setTheme(snapshot.theme === "obsidian" ? "alabaster" : "obsidian")} title="切换高对比材质">
          {snapshot.theme === "obsidian" ? "黑曜石 HC" : "雪花石膏 HC"}
        </button>
        <button type="button" aria-label="连接操作员" title="连接操作员" onClick={() => login.current?.showModal()}><LockKeyhole size={16}/></button>
        <button type="button" aria-label="打开检查器" aria-expanded={inspector} onClick={() => setInspector(!inspector)}><PanelRightOpen size={17}/></button>
      </div>
    </header>
    <div className="apex-view" id="apex-view" ref={view}>
      <Suspense fallback={<div className="apex-loading" role="status">正在载入</div>}>
        {route.id === "command" ? <Atelier embedded model={model}/> : route.id === "logs" ? <Diagnostics embedded token={token}/> :
          route.id === "history" ? <Chronicle token={token} onLogin={() => login.current?.showModal()}/> :
          <Workbench key={route.id === "flows" ? route.id : route.id + subview} section={route.id}
            subview={subview} taskId={route.id === "flows" && /^[a-z0-9_-]{8,80}$/i.test(subview) && subview !== "dispatch" ? subview : undefined}
            token={token} onLogin={() => login.current?.showModal()} model={model} onModel={setModel}
            navigate={(section: WorkshopRoute, panel) => go(navigation.find(item => item.id === section)!, panel)}/>}
      </Suspense>
    </div>
    <Inspector open={inspector} close={() => setInspector(false)} status={status}/>
    <dialog className="apex-dialog" ref={palette} aria-label="全局搜索">
      <input aria-label="搜索页面" autoFocus value={query} placeholder="名称、拼音首字母或关键词" onChange={event => { setQuery(event.target.value); setSelected(0); }}
        onKeyDown={event => {
          if (event.key === "Enter" && matches[selected]) { event.preventDefault(); go(matches[selected]); }
          if ((event.key === "ArrowDown" || event.key === "ArrowUp") && matches.length) {
            event.preventDefault();
            setSelected((selected + (event.key === "ArrowDown" ? 1 : matches.length - 1)) % matches.length);
          }
        }}/>
      {matches.length ? matches.map((item, index) => <button key={item.id} data-selected={index === selected} onClick={() => go(item)}>
        <item.icon size={16}/>{item.label}<small>{item.group}</small>
      </button>) : <p role="status">没有匹配页面</p>}
    </dialog>
    <dialog className="apex-dialog apex-login" ref={login} aria-label="操作员会话">
      <form onSubmit={async event => {
        event.preventDefault();
        const form = event.currentTarget;
        const value = String(new FormData(form).get("token")).trim();
        setLoginError("");
        try {
          const identity = await apiWithToken(value)<{ subject_id: string }>("/v2/me");
          if (identity.subject_id !== "operator") throw new Error();
          sessionStorage.setItem("studio_token", value);
          setToken(value);
          form.reset(); login.current?.close();
          store.connect();
        } catch { setLoginError("无法验证操作员凭据"); }
      }}>
        <h2>连接本机操作员</h2>
        <label>操作员凭据 <input type="password" name="token" autoComplete="current-password" required/></label>
        <button type="submit">连接</button>
        <button type="button" onClick={() => login.current?.close()}>取消</button>
        {loginError && <output role="status">{loginError}</output>}
      </form>
    </dialog>
  </div>;
}
