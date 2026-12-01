import { Activity, ArrowUpRight, ChevronRight, Command, Search, ShieldCheck, Sliders, Zap } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import type { Api, DiagnosticsData } from "./api";
import { useResource } from "./api";
import { AutonomyPanel } from "./autonomy";
import type { AutonomyDiagnostics } from "./types";
import { Button, Loading, Modal, Pill } from "./ui";

export type CommandItem = { label: string; group: string; keywords?: string; shortcut?: string; run: () => void };

export const operations = [
  { title: "养号与额度策略", detail: "预热、额度路由和恢复配置", href: "/legacy?view=quota", keywords: "温养 风控 warming quota" },
  { title: "账号与浏览器 Profile 隔离", detail: "指纹、会话与独立配置", href: "/legacy?view=browser", keywords: "浏览器 指纹 cookie profile" },
  { title: "代理与网络隔离", detail: "IP 防撞、代理管理和测活", href: "/legacy?view=dual-track", keywords: "IP proxy 网络 VPN" },
  { title: "Fleet 详细监控与策略", detail: "节点、租约、预热策略和风险事件", href: "/legacy?view=local-vms", keywords: "Fleet VM 调度 养号 风控" },
  { title: "隔离任务队列", detail: "任务分派、执行与取消", href: "/legacy?view=tasks", keywords: "任务 queue session" },
  { title: "会话与工作区锁", detail: "工作区锁、持有者和租约", href: "/legacy?view=locks", keywords: "任务 locks session" },
  { title: "执行隔离与风控", detail: "工作区、ClaudeCage 和隔离诊断", href: "/legacy?view=cage", keywords: "风控 沙箱 sandbox Claude" },
  { title: "系统状态与诊断", detail: "服务健康和后端通道", href: "/legacy?view=health", keywords: "风控 健康 诊断" },
  { title: "模型、密钥与备用线路", detail: "Agent 配置与 DPAPI 密钥管理", href: "#agents/settings", keywords: "设置 key API 密钥" },
  { title: "存储与系统设置", detail: "E 盘、版本和工作台快照", href: "#storage", keywords: "E 盘 设置 回滚 snapshots" },
  { title: "旧版权限与配置", detail: "后端配置和权限范围", href: "/legacy?view=config", keywords: "角色 scopes" },
];

function fuzzyScore(haystack: string, query: string): number {
  const source = haystack.toLocaleLowerCase();
  const terms = query.toLocaleLowerCase().trim().split(/\s+/).filter(Boolean);
  if (!terms.length) return 1;
  let total = 0;
  for (const term of terms) {
    const exactIdx = source.indexOf(term);
    if (exactIdx !== -1) {
      total += exactIdx === 0 ? 4 : 2;
      continue;
    }
    // Subsequence fuzzy matching (Cursor / Raycast feel)
    let pos = 0;
    let matched = 0;
    for (let i = 0; i < source.length && pos < term.length; i++) {
      if (source[i] === term[pos]) {
        pos++;
        matched++;
      }
    }
    if (matched !== term.length) return 0;
    total += 1;
  }
  return total;
}

export function OpsDrawer({
  api,
  authenticated,
  onClose,
  onAutonomyChange,
}: {
  api?: Api;
  authenticated?: boolean;
  onClose: () => void;
  onAutonomyChange?: () => void;
}) {
  const [inspectOpen, setInspectOpen] = useState(false);

  return <>
    <Modal open drawer title="养号、隔离与设置" description="所有专业控制与隔离边界统一收纳于此，按需直达。"
      onOpenChange={open => { if (!open) onClose(); }}>
      {authenticated && api && <AutonomyPanel api={api} onChanged={onAutonomyChange} />}
      <div className="ops-links">
        {operations.map(item => <a key={item.href} href={item.href} onClick={onClose} className="ops-row">
          <ShieldCheck size={16} />
          <span><strong>{item.title}</strong><small>{item.detail}</small></span>
          {item.href.startsWith("#") ? <ChevronRight size={15} /> : <ArrowUpRight size={15} />}
        </a>)}
      </div>
      {authenticated && api && <div className="ops-tier3">
        <button type="button" className="ops-tier3-trigger" onClick={() => setInspectOpen(true)}>
          <Sliders size={15} />
          <span><strong>运行引擎三级透视</strong><small>查看后台调度算法、风控节流与账号记忆观测指标（纯只读）</small></span>
          <ChevronRight size={15} />
        </button>
      </div>}
    </Modal>
    {inspectOpen && api && <DiagnosticsModal api={api} onClose={() => setInspectOpen(false)} />}
  </>;
}

function DiagnosticsModal({
  api,
  onClose,
}: {
  api: Api;
  onClose: () => void;
}) {
  const diag = useResource<DiagnosticsData>(api, "/api/studio/diagnostics");
  const autoDiag = useResource<AutonomyDiagnostics>(api, "/api/studio/autonomy/diagnostics");

  const autonomy = autoDiag.data;
  const globalOps = diag.data?.global_ops;
  const arms = globalOps?.router.arms || [];
  const tenantMem = diag.data?.tenant.memory;
  const prewarm = globalOps?.prewarm;

  return <Modal open title="运行引擎透视" description="后台隐形调度器的纯只读观测视图（三级面板，不触发任何写操作）。" onOpenChange={open => { if (!open) onClose(); }}>
    {diag.pending && !diag.data ? <Loading label="正在读取运行数据" /> : diag.data && tenantMem ? <div className="diag-stack">
      <div className="diag-block">
        <div className="diag-head"><Activity size={15} /><strong>全局调度引擎状态</strong>
          <Button tone="quiet" onClick={() => { diag.reload(); autoDiag.reload(); }}>刷新</Button>
        </div>
        {globalOps ? (
          arms.length ? <div className="diag-list">
            {arms.map(arm => <div key={arm.provider + ":" + arm.model} className="diag-row">
              <div><strong>{arm.provider} · {arm.model}</strong>
                <small>调用 {arm.total_calls} 次 · 成功率 {arm.success_rate == null ? "—" : Math.round(arm.success_rate * 100) + "%"}
                  {arm.p50_upstream_ttft_ms != null ? ` · 上游首字 ${Math.round(arm.p50_upstream_ttft_ms)}ms` : arm.p50_ttft_ms != null ? ` · 首字 ${Math.round(arm.p50_ttft_ms)}ms` : ""}
                  {arm.p50_visible_ttft_ms != null ? ` · 可见首字 ${Math.round(arm.p50_visible_ttft_ms)}ms` : ""}
                  {arm.p50_completion_ms != null ? ` · 完整响应 ${Math.round(arm.p50_completion_ms)}ms` : ""}
                </small>
              </div>
              <Pill tone={arm.cooling_down ? "warn" : "good"}>{arm.cooling_down ? "冷却避让" : "健康"}</Pill>
            </div>)}
          </div> : <p className="diag-empty">尚未产生调度采样，发送消息后自动记录。</p>
        ) : (
          <p className="diag-empty">当前会话仅展示本租户授权空间观测数据（跨租户全局诊断需全局运维授权）。</p>
        )}
      </div>
      <div className="diag-block">
        <div className="diag-head"><strong>当前授权空间记忆{prewarm ? "与预热" : ""}</strong></div>
        <dl className="detail-list">
          <div><dt>当前空间记忆</dt><dd>{tenantMem.memory_entries} 条（含私密 {tenantMem.private_memory_entries} 条）</dd></div>
          <div><dt>有效缓存条目</dt><dd>{tenantMem.active_cache_entries} 条</dd></div>
          <div><dt>空间缓存命中 / 未命中</dt><dd>{tenantMem.cache_hits} / {tenantMem.cache_misses}</dd></div>
          {prewarm && <div><dt>全局预热就绪 / 建连 / 跳过</dt><dd>{prewarm.ready ?? 0} / {prewarm.connected ?? 0} / {prewarm.skipped ?? 0}</dd></div>}
        </dl>
      </div>
      {autonomy && <div className="diag-block">
        <div className="diag-head">
          <Zap size={15} /><strong>当前空间养号节律、PID 风控与分流观测</strong>
          <Pill tone={autonomy.executor_configured ? "good" : "muted"}>
            {autonomy.executor_status_label || (autonomy.executor_configured ? "真实执行器已就绪" : "待配置真实执行器")}
          </Pill>
        </div>
        {autonomy.accounts.length ? <div className="diag-list">
          {autonomy.accounts.map(item => <div key={item.account_id} className="diag-row">
            <div>
              <strong>{item.label} · {item.entitlement.tier.toUpperCase()} ({item.entitlement.pool})</strong>
              <small>
                HMM {item.warming.hmm_state} · Hawkes λ={item.warming.hawkes_intensity} · 今日 {item.warming.daily_count}/{item.warming.daily_limit}
              </small>
              <small>
                PID 权重 {item.risk.pid.snapshot.dispatch_weight} · 并发 {item.risk.pid.snapshot.concurrency_limit} · 熔断 {item.risk.account_breaker.state} · 代理 {item.proxy_check.code} · 记忆 {item.memory_counts.total} 条
              </small>
            </div>
            <Pill tone={item.risk.account_breaker.state === "OPEN" || !item.proxy_check.allowed ? "warn" : "good"}>
              {item.risk.account_breaker.state}
            </Pill>
          </div>)}
        </div> : <p className="diag-empty">当前授权空间尚未纳管自动养号账号。</p>}
        <dl className="detail-list">
          <div><dt>空间隔离记忆总数</dt><dd>{autonomy.memory.total_entries} 条（{autonomy.memory.isolated_accounts} 个隔离账号）</dd></div>
          {autonomy.memory.embedder && <div><dt>向量引擎状态</dt><dd>{autonomy.memory.embedder.model}（命中 {autonomy.memory.embedder.bge_hits}）</dd></div>}
          {autonomy.global_ops && <div><dt>全局巡检周期</dt><dd>第 {autonomy.global_ops.tick_count} 轮</dd></div>}
        </dl>
      </div>}
    </div> : <p className="diag-empty">当前无法读取透视信息。</p>}
  </Modal>;
}

export function CommandPalette({ items, onClose }: { items: CommandItem[]; onClose: () => void }) {
  const [query, setQuery] = useState("");
  const [cursor, setCursor] = useState(0);
  const result = useRef<HTMLDivElement>(null);

  const matching = items
    .map(item => ({ item, score: fuzzyScore(item.label + " " + item.group + " " + (item.keywords || ""), query) }))
    .filter(entry => entry.score > 0)
    .sort((a, b) => b.score - a.score)
    .map(entry => entry.item);

  const index = Math.min(cursor, Math.max(0, matching.length - 1));
  useEffect(() => {
    result.current?.children[index]?.scrollIntoView({ block: "nearest" });
  }, [query, index]);

  function choose(item?: CommandItem) {
    if (!item) return;
    onClose();
    item.run();
  }

  return <Modal open className="palette-modal" title="命令面板" description="快速切换引擎、角色、画布与隔离管理。"
    onOpenChange={open => { if (!open) onClose(); }}>
    <div className="command-input"><Search size={17} />
      <input autoFocus aria-label="搜索命令" aria-controls="command-results" value={query}
        onChange={event => { setQuery(event.target.value); setCursor(0); }}
        placeholder="输入命令、引擎、角色或养号隔离入口..." onKeyDown={event => {
          if (event.key === "ArrowDown" || event.key === "ArrowUp") {
            event.preventDefault();
            if (matching.length) setCursor((index + (event.key === "ArrowDown" ? 1 : -1) + matching.length) % matching.length);
          } else if (event.key === "Enter") {
            event.preventDefault();
            choose(matching[index]);
          }
        }} />
      <kbd>Esc</kbd>
    </div>
    <div className="command-results" id="command-results" ref={result}>
      {matching.map((item, i) => <button type="button" key={item.group + ":" + item.label}
        className={"command-row" + (index === i ? " selected" : "")}
        onMouseMove={() => setCursor(i)} onClick={() => choose(item)}>
        <Command size={14} /><span>{item.label}</span>
        {item.shortcut && <kbd>{item.shortcut}</kbd>}
        <small>{item.group}</small>
      </button>)}
      {!matching.length && <p className="command-empty">没有找到匹配的入口。</p>}
    </div>
    <div className="command-hint"><span><kbd>↑</kbd> <kbd>↓</kbd> 选择</span><span><kbd>Enter</kbd> 直达</span><span><kbd>Esc</kbd> 关闭</span></div>
  </Modal>;
}
