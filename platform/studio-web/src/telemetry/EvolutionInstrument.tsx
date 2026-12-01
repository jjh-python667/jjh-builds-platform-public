import { useEffect, useId, useMemo, useRef, useState, type CSSProperties, type ReactNode } from "react";
import { Activity, ArrowLeft, ArrowRight, ArrowUpRight, ChevronDown, GitCommitHorizontal, Pause, Play, ShieldCheck } from "lucide-react";
import {
  LABEL_RADIUS, PLOT_RADIUS, RADAR_CENTER, RADAR_VIEWBOX, SWEEP_PATH, alignScores, axisCountLabel,
  formatScore, formatSigned, polygonPath, projectRadar, ringPaths, ringPoint, spoke, type RadarSnapshotInput,
} from "./radar-frame";
import "./evolution-instrument.css";

type Axis = { id: string; label: string };
type Attribution = { id: string; title: string; kind: string; effect: number; counterfactual: number; path: string[] };
type Stage = {
  id: string; title: string; version: string; phase: string; time: string; source: string; scores: number[]; era?: number;
  delta: number[]; coverage: Array<number | null>; changes: string[]; attribution: Record<string, Attribution[]>;
  radar?: RadarSnapshotInput;
};
type Proposal = { id: string; title: string; evidence: string; ehvi: number; probability: number; prediction: number[];
  gain: number[]; sigma: number[]; axis: number; effort_band: number };
type Interval = { level: number; low: number; high: number | null; forecast: number | null; samples: number;
  calibrated: boolean; last_breach: boolean | null; observed_coverage: number | null };
export type InstrumentData = {
  dimensions: Axis[]; versions: Stage[]; latest_snapshot: number | null; release: string | null;
  counts: { development_days: number; commits: number; releases: number; reports: number; nodes: number };
  service_days: number; uptime_s: number;
  forecast: { training_samples: number; profile: number[]; pareto: { id: string; coordinates: number[] }[];
    proposals: Proposal[]; archive: { id: string; axis: number; effort_band: number; ehvi: number }[] };
  risk: Record<string, { probability: number; observations: number }>;
  routing: { selected: string | null; deadline_ms: number; error_limit: number; features: string[];
    providers: { id: string; label: string; score: number; capability: string; status: string; reason: string | null;
      weights: number[]; latency_max_ms: number | null; error_rate: number | null; samples: number;
      lambda_latency: number; lambda_error: number }[] };
  plan: { complete: boolean; iterations: number; depth: number; reward: number;
    sequence: { id: string; title: string }[]; pruned: { id: string; title: string; reason: string; visits: number }[] };
  cbf: { h: number | null; gamma: number; margins: Record<string, number | null>;
    evidence_age_s: number | null; protected: string[]; chain: string[]; guarded_writes: string[] };
  conformal: { requests: number; failures: number; error_batch: number; latency_ms: Interval[]; error_rate: Interval[] };
  audit: null | { overall: number; scores: Record<string, number>; measured_at: number; href: string;
    screenshots: Record<string, string>; motion: { fps: number; transitions: number; p95_frame_ms: number } };
};

const fixed = (value: number | null, precision = 0) => value == null ? "—" : value.toFixed(precision);
const signed = (value: number, precision = 1) => (value > 0 ? "+" : value < 0 ? "−" : "") + Math.abs(value).toFixed(precision);
const localTime = new Intl.DateTimeFormat("sv-SE", { timeZone: "Asia/Shanghai", dateStyle: "short", timeStyle: "short" });

function stageSnapshot(dimensions: Axis[], stage: Stage): RadarSnapshotInput {
  if (stage.radar && (stage.radar.dimensions || stage.radar.axes)) return stage.radar;
  return {
    axes: dimensions.map((axis, index) => ({
      id: axis.id, label: axis.label, score: stage.scores[index] ?? null,
      delta: stage.delta[index] ?? null, coverage: stage.coverage[index] ?? null,
    })),
  };
}
const formatPercent = (value: number | null) => value == null ? "—" : fixed(value * 100, 1) + "%";
const displayStatus: Record<string, string> = {
  active: "在线", unavailable: "未就绪", protected_offline: "受保护离线", reserved: "预留",
  cold_start: "采集探测", latency_limit: "延迟超限", error_limit: "错误率超限", excluded: "已排除",
};
const auditLabels: Record<string, string> = {
  tokens: "设计令牌", typography: "数字与排版", contrast: "文本对比", layout: "布局稳定", motion: "播放帧率", density: "信息密度",
};

function Radar({ dimensions, stage, origin, forecast, selected, highlight, sweep }:
  { dimensions: Axis[]; stage: Stage; origin: Stage; forecast?: number[]; selected: number; highlight(index: number): void; sweep: boolean }) {
  const id = useId();
  const model = projectRadar(stageSnapshot(dimensions, stage));
  const count = Math.max(1, model.drawn.length);
  const selectedSafe = model.drawn.length ? Math.min(selected, model.drawn.length - 1) : 0;
  const genesisScores = alignScores(model.drawn, stageSnapshot(dimensions, origin));
  const forecastScores = forecast ? alignScores(model.drawn, {
    axes: dimensions.map((axis, index) => ({ id: axis.id, label: axis.label, score: forecast[index] ?? null })),
  }) : undefined;
  const scores = model.drawn.map(axis => axis.score);
  const signature = model.drawn.map((axis, index) => axis.id + "=" + (axis.score ?? "x") + "/" + (genesisScores[index] ?? "x")).join("|");
  const chart = useRef<SVGPathElement>(null);
  const gradient = useRef<SVGPathElement>(null);
  const trail = useRef<SVGPathElement>(null);
  const lastTarget = useRef<Array<number | null>>(scores.slice());
  const cursor = useRef<SVGGElement>(null);
  const points = useRef<Array<SVGCircleElement | null>>([]);
  const numerals = useRef<Array<SVGTextElement | null>>([]);
  const gains = useRef<Array<SVGTextElement | null>>([]);
  const current = useRef<Array<number | null>>(scores.slice());
  const velocity = useRef(scores.map(() => 0));
  const targetScores = useRef(scores);
  const targetGenesis = useRef(genesisScores);
  targetScores.current = scores;
  targetGenesis.current = genesisScores;
  useEffect(() => {
    const final = targetScores.current;
    const bases = targetGenesis.current;
    const place = (value: number | null, index: number) => value == null
      ? spoke(index, final.length, LABEL_RADIUS) : ringPoint(value, index, final.length);
    const render = () => {
      const outline = polygonPath(current.current, final.length);
      chart.current?.setAttribute("d", outline);
      gradient.current?.setAttribute("d", outline);
      const [crossX, crossY] = place(current.current[selectedSafe] ?? null, selectedSafe);
      cursor.current?.setAttribute("transform", "translate(" + crossX + " " + crossY + ")");
      current.current.forEach((value, index) => {
        const [x, y] = place(value, index);
        const point = points.current[index];
        point?.setAttribute("cx", String(x));
        point?.setAttribute("cy", String(y));
        point?.setAttribute("visibility", value == null ? "hidden" : "visible");
        const base = bases[index];
        if (numerals.current[index]) numerals.current[index]!.textContent = value == null ? "未采样" : value.toFixed(1);
        if (gains.current[index]) gains.current[index]!.textContent = value == null || base == null ? "未采样" : formatSigned(value - base);
      });
    };
    if (current.current.length !== final.length) {
      current.current = final.slice();
      velocity.current = final.map(() => 0);
      lastTarget.current = final.slice();
    }
    if (matchMedia("(prefers-reduced-motion: reduce)").matches) {
      current.current = final.slice();
      velocity.current.fill(0);
      render();
      return;
    }
    if (lastTarget.current.some((value, index) => value !== final[index])) {
      trail.current?.setAttribute("d", polygonPath(current.current, final.length));
      trail.current?.animate([{ opacity: .38 }, { opacity: 0 }], { duration: 490 });
      points.current.forEach((point, index) => {
        const next = final[index];
        const previous = lastTarget.current[index];
        if (next != null && previous != null && next > previous) point?.animate([{ r: "6px" }, { r: "4px" }], { duration: 380 });
      });
      lastTarget.current = final.slice();
    }
    let raf = 0;
    let previous = performance.now();
    const tick = (now: number) => {
      const dt = Math.max(0, Math.min(0.032, (now - previous) / 1000));
      previous = now;
      let moving = false;
      for (let index = 0; index < final.length; index++) {
        const goal = final[index];
        const present = current.current[index];
        if (goal == null || present == null) {
          current.current[index] = goal ?? null;
          velocity.current[index] = 0;
          continue;
        }
        const difference = goal - present;
        velocity.current[index] += (220 * difference - 25 * velocity.current[index]) * dt;
        current.current[index] = Math.min(100, Math.max(0, present + velocity.current[index] * dt));
        moving ||= Math.abs(difference) > 0.025 || Math.abs(velocity.current[index]) > 0.08;
      }
      if (!moving) {
        current.current = final.slice();
        velocity.current.fill(0);
      }
      render();
      if (moving) raf = requestAnimationFrame(tick);
    };
    if (current.current.some((value, index) => value !== final[index])) raf = requestAnimationFrame(tick);
    else render();
    return () => cancelAnimationFrame(raf);
  }, [signature, selectedSafe]);

  function key(event: React.KeyboardEvent<SVGElement>, index: number) {
    if (event.key === "Enter" || event.key === " ") { event.preventDefault(); highlight(index); }
  }
  const forecastPath = forecastScores ? polygonPath(forecastScores, model.drawn.length) : "";
  return <svg className="evo-radar" viewBox={RADAR_VIEWBOX} preserveAspectRatio="xMidYMid meet" aria-labelledby={id + "-title"}>
    <title id={id + "-title"}>{axisCountLabel(model.drawn.length)}进化雷达，可聚焦维度或顶点查看证据</title>
    <defs>
      <linearGradient id={id + "-fill"} x1="0" y1="0" x2="0" y2="1">
        <stop offset="0%" stopColor="var(--radar-fill-inner)"/>
        <stop offset="100%" stopColor="var(--radar-fill-outer)"/>
      </linearGradient>
    </defs>
    {ringPaths(model.drawn.length).map(ring => <path key={ring.score} className="evo-ring" d={ring.d}/>)}
    {model.drawn.map((axis, index) => {
      const [x, y] = spoke(index, model.drawn.length, PLOT_RADIUS);
      return <line key={axis.id} className="evo-ring" x1={RADAR_CENTER} y1={RADAR_CENTER} x2={x} y2={y}
        data-status={axis.status === "待复验" ? "待复验" : undefined}/>;
    })}
    {ringPaths(model.drawn.length).map(ring => {
      const [x, y] = spoke(0, count, (ring.score / 100) * PLOT_RADIUS);
      return <text key={ring.score} className="evo-grid-number" x={x + 4} y={y + 3} data-numeric="">{ring.score}</text>;
    })}
    <path className="evo-genesis" d={polygonPath(genesisScores, model.drawn.length)}/>
    {sweep && <g className="evo-sweep-rotor">
      <circle className="evo-sweep-disc" cx={RADAR_CENTER} cy={RADAR_CENTER} r={PLOT_RADIUS}/>
      <path className="evo-sweep" d={SWEEP_PATH}/>
    </g>}
    <path ref={trail} className="evo-ghost"/>
    <path ref={chart} className="evo-current" d={polygonPath(current.current, model.drawn.length)} data-radar=""/>
    <path ref={gradient} className="evo-gradient" d={polygonPath(current.current, model.drawn.length)} fill={"url(#" + id + "-fill)"}/>
    <g ref={cursor} className="evo-crosshair" transform={"translate(" + (scores[selectedSafe] == null
      ? spoke(selectedSafe, count, LABEL_RADIUS) : ringPoint(scores[selectedSafe] ?? 0, selectedSafe, count)).join(" ") + ")"}>
      <path d="M-10 0H-6 M6 0H10 M0 -10V-6 M0 6V10"/>
    </g>
    {forecastPath && <path className="evo-forecast" d={forecastPath} data-evo-forecast=""/>}
    {model.drawn.map((axis, index) => {
      const score = scores[index];
      const base = genesisScores[index];
      const [x, y] = score == null ? spoke(index, count, LABEL_RADIUS) : ringPoint(score, index, count);
      const [labelX, labelY] = spoke(index, count, LABEL_RADIUS);
      const cause = stage.attribution[axis.id]?.[0];
      const tooltip = axis.label + " " + (score == null ? "未采样" : formatScore(score))
        + (axis.status === "待复验" ? "，待复验" : "")
        + "，相对创世 " + (score == null || base == null ? "未采样" : formatSigned(score - base))
        + "，证据覆盖 " + (axis.coverage == null ? "能力量表" : axis.coverage + "%")
        + (cause ? "，SCM " + signed(cause.effect, 1) + " 分 · " + cause.title : "");
      return <g key={axis.id} data-current={index === selectedSafe} data-status={axis.status === "已激活" ? undefined : axis.status}>
        <circle className="evo-point" ref={node => { points.current[index] = node; }} cx={x} cy={y} r="4"
          visibility={score == null ? "hidden" : "visible"}
          onPointerEnter={() => highlight(index)} onClick={() => highlight(index)}><title>{tooltip}</title></circle>
        <g className="evo-axis" role="button" tabIndex={0} aria-pressed={index === selectedSafe} aria-label={tooltip}
          onPointerEnter={() => highlight(index)} onFocus={() => highlight(index)} onClick={() => highlight(index)} onKeyDown={event => key(event, index)}>
          <rect x={labelX - 34} y={labelY - 14} width="68" height="28" rx="2" className="evo-axis-target"/>
          <text x={labelX} y={labelY - 4} textAnchor="middle" className="evo-axis-title">{axis.label}</text>
          <text x={labelX} y={labelY + 10} textAnchor="middle" className="evo-axis-value" data-evo-score="" data-numeric=""
            ref={node => { numerals.current[index] = node; }}>{score == null ? "未采样" : score.toFixed(1)}</text>
          <text x={labelX} y={labelY + 20} textAnchor="middle" className="evo-axis-gain" data-numeric=""
            ref={node => { gains.current[index] = node; }}>{score == null || base == null ? "未采样" : formatSigned(score - base)}</text>
        </g>
      </g>;
    })}
  </svg>;
}

function Growth({ stages, index, choose }: { stages: Stage[]; index: number; choose(index: number): void }) {
  const width = 308, height = 59;
  const points = stages.map((stage, i) => [6 + i * (width - 12) / Math.max(1, stages.length - 1),
    height - 6 - (height - 12) * stage.scores.reduce((sum, value) => sum + value, 0) / 700]);
  return <svg className="evo-growth" viewBox={"0 0 " + width + " " + height} aria-label="量表均值轨迹，可选取版本" role="group">
    {[12, 29, 46].map(y => <line key={y} x1="0" x2={width} y1={y} y2={y} className="evo-ring"/>)}
    <polyline points={points.map(coords => coords.join(",")).join(" ")} className="evo-growth-line"/>
    <line x1={points[index][0]} x2={points[index][0]} y1={0} y2={height} className="evo-growth-cursor"/>
    <circle cx={points[index][0]} cy={points[index][1]} r="4" className="evo-growth-dot"/>
    {points.map(([x, y], i) => <circle key={stages[i].id} cx={x} cy={y} r="6" className="evo-growth-hit"
      onClick={() => choose(i)}><title>{stages[i].version + " · " + stages[i].title}</title></circle>)}
  </svg>;
}

function VersionPanel({ stage, dimensions, frame, axisIndex, highlight }:
  { stage: Stage; dimensions: Axis[]; frame: ReturnType<typeof projectRadar>; axisIndex: number; highlight(index: number): void }) {
  const axis = frame.drawn[axisIndex] ?? frame.drawn[0];
  const evidence = axis ? stage.attribution[axis.id] ?? [] : [];
  const latency = stage.attribution.latency_ms ?? [];
  return <div className="evo-version-sheet">
    <div className="evo-evidence-scroll" key={stage.id}>
    <h3 data-level="h3">新增能力与证据</h3>
    <ul className="evo-tags">{stage.changes.map(change => <li key={change}>{change}</li>)}</ul>
    <div className="evo-subhead"><h3>SCM 因果归因</h3><span>{axis?.label ?? "—"}</span></div>
    {evidence.length ? <ul className="evo-list">{evidence.map(item =>
      <li key={item.id}><div><span>{item.title}</span><strong data-numeric="">{signed(item.effect, 1)}</strong></div>
        <small>{item.kind} · 反事实 {fixed(item.counterfactual, 1)} 分</small>
        <small>{item.path.join(" → ")}</small></li>)}</ul> : <p className="evo-muted">该维度暂无可归因的前置证据。</p>}
    {latency.length > 0 && <p className="evo-muted">导航延迟贡献 {signed(latency[0].effect, 1)} ms · {latency[0].title}</p>}
    </div>
    <div className="evo-subhead"><h3>{axisCountLabel(frame.drawn.length)}读数</h3><span>本次变化 / 证据覆盖</span></div>
    <div className="evo-dimension-lines" aria-label="证据读数">
      {frame.drawn.map((item, index) => {
        const rubric = dimensions.findIndex(axis => axis.id === item.id);
        const delta = rubric >= 0 ? stage.delta[rubric] : item.delta;
        const coverage = rubric >= 0 ? stage.coverage[rubric] : item.coverage;
        return <button type="button" key={item.id} aria-pressed={axisIndex === index} onClick={() => highlight(index)}>
          <span>{item.label}{item.status === "待复验" ? " · 待复验" : item.status === "未采样" ? " · 未采样" : ""}</span>
          <span className="evo-meter" aria-hidden="true">
            <i style={{ transform: "scaleX(" + (item.score == null ? 0 : item.score / 100) + ")" }}/></span>
          <strong data-numeric="">{item.score == null ? "未采样" : item.score.toFixed(1)}</strong>
          <span data-numeric="">{item.score == null || delta == null ? "未采样" : signed(delta)}</span>
          <small data-numeric="">{coverage == null ? "—" : coverage + "%"}</small>
        </button>;
      })}
    </div>
  </div>;
}

function ProposalPanel({ data }: { data: InstrumentData }) {
  return <>
    <div className="evo-subhead"><h3>EHVI · Top 3</h3><span data-numeric="">{data.forecast.training_samples} 训练样本</span></div>
    <ol className="evo-list">{data.forecast.proposals.map(item => <li key={item.id}>
      <div><span>{item.title}</span><strong data-numeric="">{fixed(item.ehvi, 3)}%</strong></div>
      <small>{item.evidence} · 超体积提升概率 {formatPercent(item.probability)}</small>
      <p data-numeric="">{data.dimensions[item.axis].label} {signed(item.gain[item.axis], 1)} ± {fixed(item.sigma[item.axis], 1)} 分</p>
    </li>)}</ol>
    <p className="evo-muted" data-numeric="">MAP-Elites {data.forecast.archive.length} 个策略格 · {data.forecast.pareto.length} 个预测前沿点</p>
  </>;
}

function RoutePanel({ routing }: { routing: InstrumentData["routing"] }) {
  return <>
    <div className="evo-subhead"><h3>Primal-Dual LinUCB</h3>
      <span data-numeric="">&lt; {routing.deadline_ms / 1000}s / ≤ {formatPercent(routing.error_limit)}</span></div>
    <ul className="evo-list">{routing.providers.map(provider => <li key={provider.id}>
      <div><span>{provider.label} <small>· {displayStatus[provider.reason ?? provider.status] ?? provider.status}</small></span>
        <strong data-numeric="">{provider.samples ? fixed(provider.score, 3) : "—"}</strong></div>
      <small data-numeric="">权重 {provider.samples ? provider.weights.map(value => fixed(value, 2)).join(" / ") : "待采集"}</small>
      {provider.samples > 0 && <small data-numeric="">峰值 {fixed(provider.latency_max_ms, 1)} ms · 错误 {formatPercent(provider.error_rate)}
        {" · λ "}{fixed(provider.lambda_latency, 2)} / {fixed(provider.lambda_error, 2)}</small>}
    </li>)}</ul>
  </>;
}

function PlanPanel({ data }: { data: InstrumentData }) {
  const { plan, risk } = data;
  const reasons: Record<string, string> = { CBF_INVARIANT_VIOLATION: "CBF 越界", CBF_EVIDENCE_PENDING: "底座待核验",
    SCM_HIGH_RISK: "SCM 风险先验", RESOURCE_CONFLICT: "资源冲突" };
  return <>
    <div className="evo-subhead"><h3>UCT · 沙盒候选</h3><span data-numeric="">{plan.iterations} 次展开</span></div>
    <ol className="evo-plan">
      {plan.sequence.map((step, i) => <li key={step.id}><span data-numeric="">{String(i + 1).padStart(2, "0")}</span>{step.title}</li>)}
    </ol>
    <div className="evo-subhead"><h3>剪枝记录</h3><span>{plan.complete ? "路径可达" : "执行保持"}</span></div>
    <ul className="evo-list evo-prunes">{plan.pruned.map(item => <li key={item.id + item.reason}>
      <div><span>{item.title}</span><strong>{reasons[item.reason] ?? item.reason}</strong></div>
      <small data-numeric="">{item.visits} 次拦截</small>
    </li>)}</ul>
    <p className="evo-muted" data-numeric="">交付运维风险先验 {formatPercent(risk.delivery?.probability ?? null)}</p>
  </>;
}

function SafetyPanel({ data }: { data: InstrumentData }) {
  return <>
    <div className="evo-subhead"><h3>CBF · 安全不变集</h3><span data-numeric="">h = {fixed(data.cbf.h)} · γ {data.cbf.gamma}</span></div>
    <p className="evo-muted">{data.cbf.chain.join(" → ")}</p>
    <div className="evo-subhead"><h3>共形观测带</h3><span data-numeric="">{data.conformal.requests} 请求</span></div>
    <ul className="evo-list">{data.conformal.latency_ms.map((interval, index) => {
      const rate = data.conformal.error_rate[index];
      return <li key={interval.level}><div><span data-numeric="">{interval.level}% 置信带</span>
        <strong data-numeric="">{interval.calibrated ? fixed(interval.low, 1) + " – " + fixed(interval.high, 1) + " ms" : "校准中"}</strong></div>
        <small data-numeric="">延迟残差 {interval.samples} · 错误率 {rate.calibrated
          ? formatPercent(rate.low) + " – " + formatPercent(rate.high) : "校准中 (" + rate.samples + ")"}</small></li>;
    })}</ul>
    {data.audit && <>
      <div className="evo-subhead"><h3>六项视觉审计</h3><span data-numeric="">{data.audit.overall} 分 / {fixed(data.audit.motion.fps, 1)} fps</span></div>
      <dl className="evo-audit-grid">{Object.entries(data.audit.scores).map(([name, score]) =>
        <div key={name}><dt>{auditLabels[name]}</dt><dd data-numeric="">{score}</dd></div>)}</dl>
      <div className="evo-links"><a href={data.audit.href} target="_blank" rel="noreferrer">DOM 报告 <ArrowUpRight size={13}/></a>
        <a href={data.audit.screenshots["desktop.png"]} target="_blank" rel="noreferrer">实测截图 <ArrowUpRight size={13}/></a></div>
    </>}
  </>;
}

const tabs = ["版本证据", "进化提案", "引擎路由", "任务规划", "安全监测"] as const;

export function EvolutionInstrument({ data, trace, connected, onLogin, archive }:
  { data: InstrumentData; trace: string; connected: boolean; onLogin(): void; archive?: ReactNode }) {
  const { dimensions, counts } = data;
  const [frozenVersions, setFrozenVersions] = useState<Stage[]>();
  const versions = frozenVersions ?? data.versions;
  const [running, setRunning] = useState(false);
  const [speed, setSpeed] = useState(1);
  const [selection, setSelection] = useState<string>();
  const [prediction, setPrediction] = useState(true);
  const [sweep, setSweep] = useState(false);
  const surface = useRef<HTMLElement>(null);
  const [axisIndex, setAxisIndex] = useState(5);
  const [tab, setTab] = useState<typeof tabs[number]>("版本证据");
  const [showArchive, setArchive] = useState(/^#evolution-(job|approval)-/.test(location.hash));
  const active = versions.findIndex(stage => stage.id === (selection ?? "snapshot:" + data.latest_snapshot));
  const index = active >= 0 ? active : versions.length - 1;
  const stage = versions[index];
  const origin = versions[0];
  const maturity = stage ? stage.scores.reduce((sum, value) => sum + value, 0) / 700 : 0;
  const hue = (stage?.era ?? 1) > 1 ? 48 + maturity * 15 : maturity < .32 ? 65 + 155 * maturity / .32 :
    maturity < .62 ? 220 + 35 * (maturity - .32) / .30 : 255 + 134 * (maturity - .62) / .38;
  useEffect(() => {
    const apex = surface.current?.closest<HTMLElement>(".apex");
    apex?.style.setProperty("--stage-hue", String(hue));
  }, [hue]);
  useEffect(() => {
    const apex = surface.current?.closest<HTMLElement>(".apex");
    return () => { apex?.style.removeProperty("--stage-hue"); };
  }, []);
  const phaseStarts = useMemo(() => {
    const phases = new Set<string>();
    return versions.flatMap((item, i) => {
      if (phases.has(item.phase)) return [];
      phases.add(item.phase);
      return [{ name: item.phase, index: i }];
    });
  }, [versions]);
  useEffect(() => {
    if (!running) return;
    if (index >= versions.length - 1) { setRunning(false); return; }
    const timer = window.setTimeout(() => setSelection(versions[index + 1].id), 1120 / speed);
    return () => clearTimeout(timer);
  }, [running, speed, index, versions]);
  if (!stage || !origin) return <p role="status">等待第一份编年史证据。</p>;
  const frame = projectRadar(stageSnapshot(dimensions, stage));
  const axisIndexSafe = frame.drawn.length ? Math.min(axisIndex, frame.drawn.length - 1) : 0;
  const currentDrawn = frame.drawn[axisIndexSafe];
  const genesisScore = alignScores(frame.drawn, stageSnapshot(dimensions, origin))[axisIndexSafe];
  const choose = (target: number) => { setRunning(false); setSelection(versions[target].id); };
  const progress = { "--evo-progress": 100 * index / Math.max(1, versions.length - 1) + "%" } as CSSProperties;
  const selectedProvider = data.routing.providers.find(provider => provider.id === data.routing.selected);
  const interval = data.conformal.latency_ms[0];
  const traceParts = trace.split("-");
  const traceSummary = traceParts.length === 4 ? traceParts[1].slice(0, 6) + "/" + traceParts[2].slice(0, 5) : "—";
  return <main className="evo-workbench" ref={surface} data-evolution-workbench="">
    <dl className="evo-hud" aria-label="实时遥测">
      <div><dt>开发日</dt><dd data-numeric="">{counts.development_days}</dd></div>
      <div><dt>服役天数</dt><dd data-numeric="" title={"当前进程已运行 " + data.uptime_s + " 秒"}>{data.service_days}</dd></div>
      <div><dt>TRACE / SPAN</dt><dd data-numeric="" title={trace}>{traceSummary}</dd></div>
      <div><dt>观测节点</dt><dd data-numeric="">{counts.nodes}</dd></div>
      <div><dt>共形置信带</dt><dd data-numeric="">{interval.calibrated ? (interval.last_breach ? "95% 越带" : "95% 就绪") : "校准中"}</dd></div>
      <div><dt>CBF 水位</dt><dd data-numeric=""><ShieldCheck size={14}/>{data.cbf.h == null ? "核验中" : "h " + signed(data.cbf.h)}</dd></div>
      <div><dt>当前最优路由</dt><dd>{selectedProvider ? selectedProvider.label + (selectedProvider.capability === "gateway" ? " · 网关" : "") : "待测"}</dd></div>
    </dl>
    <header className="evo-titlebar">
      <div><p className="evo-kicker"><Activity size={15}/> 18767 / EVOLUTION TELEMETRY</p><h1 data-level="h1">编年史<span>·</span>来时路</h1></div>
      <dl className="evo-release"><div><dt>当前雷达</dt><dd data-numeric="">R{String(data.latest_snapshot ?? 0).padStart(3, "0")}</dd></div>
        <div><dt>发布指纹</dt><dd data-numeric="">{data.release?.slice(0, 12) ?? "—"}</dd></div></dl>
    </header>
    <section className="evo-card evo-player" data-audit-card="player" aria-label="历史时间轴播放器">
      <div className="evo-player-head">
        <div className="evo-controls">
          <button className="evo-play" type="button" onClick={() => {
            if (!running) {
              setFrozenVersions(data.versions);
              setSelection(index === versions.length - 1 ? data.versions[0].id : stage.id);
            }
            setRunning(!running);
          }}>{running ? <><Pause size={15}/> 暂停</> : <><Play size={15}/> 自动播放</>}</button>
          <div className="evo-segment" role="group" aria-label="播放倍速">
            {[0.5, 1, 2].map(value => <button type="button" key={value} aria-pressed={speed === value}
              onClick={() => setSpeed(value)} data-numeric="">{value}x</button>)}
          </div>
          <button className="evo-icon" type="button" aria-label="上一版本" disabled={index === 0} onClick={() => choose(index - 1)}><ArrowLeft size={15}/></button>
          <button className="evo-icon" type="button" aria-label="下一版本" disabled={index === versions.length - 1} onClick={() => choose(index + 1)}><ArrowRight size={15}/></button>
        </div>
        <p className="evo-counts" data-numeric=""><GitCommitHorizontal size={15}/>{counts.commits} 提交 <span>{counts.releases} 发布</span><span>{counts.reports} 验收</span></p>
      </div>
      <div className="evo-range-wrap">
        <input className="evo-scrubber" type="range" min={0} max={Math.max(0, versions.length - 1)} value={index} style={progress}
          aria-label="历史版本进度" aria-valuetext={stage.version + " " + stage.title} onChange={event => choose(Number(event.target.value))}/>
        <div className="evo-range-marks" aria-hidden="true">{phaseStarts.map(item =>
          <i key={item.name} style={{ transform: "translateX(" + 100 * item.index / Math.max(1, versions.length - 1) + "%)" }}/>)}</div>
      </div>
      <div className="evo-phase-ticks" role="group" aria-label="里程碑阶段">
        {phaseStarts.map(({ name, index: i }) => <button type="button" key={name} data-active={stage.phase === name} onClick={() => choose(i)}>
          {name}<small data-numeric="">{versions[i].version.length > 12 ? versions[i].version.slice(0, 12) : versions[i].version}</small></button>)}
      </div>
    </section>
    <div className="evo-layout">
      <section className="evo-card evo-radar-card" data-audit-card="radar" aria-labelledby="evo-radar-title">
        <header className="evo-card-head"><div><p className="evo-kicker">{frame.scoring_version ?? "RUBRIC 2"} · {frame.drawn.length} AXES / 0–100</p><h2 id="evo-radar-title" data-level="h2">{axisCountLabel(frame.drawn.length)}进化雷达</h2></div>
          <div className="evo-radar-tools"><button type="button" className="evo-toggle" aria-pressed={sweep} onClick={() => setSweep(!sweep)}>径向扫描</button>
          <button type="button" className="evo-toggle" aria-pressed={prediction} onClick={() => setPrediction(!prediction)}>EHVI 预测轮廓</button></div></header>
        <Radar dimensions={dimensions} stage={stage} origin={origin} forecast={prediction ? data.forecast.profile : undefined}
          selected={axisIndexSafe} highlight={setAxisIndex} sweep={sweep}/>
        <p className="evo-radar-pending" aria-hidden={!frame.progress.caption} title={frame.progress.items.flatMap(item => item.missing_receipts).join("；") || undefined}>{frame.progress.caption}</p>
        <div className="evo-legend" aria-label="雷达图例">
          <span className="evo-legend-genesis">创世起点</span><span className="evo-legend-current">选中版本</span>
          {prediction && <span className="evo-legend-forecast">下一代帕累托前沿</span>}
          <span className="evo-legend-stale">待复验</span>
        </div>
        <div className="evo-axis-readout" data-audit-text="">
          <span>{currentDrawn?.label ?? "—"}{currentDrawn?.status === "待复验" ? " · 待复验" : ""}</span>
          <strong data-numeric="">{currentDrawn?.score == null ? "未采样" : currentDrawn.score.toFixed(1)}</strong>
          <strong className="evo-accent" data-numeric="">{currentDrawn?.score == null || genesisScore == null ? "未采样" : signed(currentDrawn.score - genesisScore)}</strong>
          <span className="evo-coverage" data-numeric="">证据覆盖 {currentDrawn?.coverage == null ? "—" : currentDrawn.coverage + "%"}</span>
          <span>对照创世起点</span>
        </div>
      </section>
      <aside className="evo-card evo-console" data-audit-card="console" aria-label="版本与算法驾驶舱">
        <header className="evo-card-head" data-evo-stage={stage.id}>
          <div key={stage.id}><p className="evo-kicker" data-numeric="">{stage.source} / {stage.version}</p><h2 data-level="h2" data-audit-text="">{stage.title}</h2></div>
          <time key={stage.time} dateTime={stage.time} data-numeric="">{localTime.format(new Date(stage.time))}</time>
        </header>
        <Growth stages={versions} index={index} choose={choose}/>
        <div className="evo-panel-tabs evo-segment" role="group" aria-label="驾驶舱面板">
          {tabs.map(name => <button key={name} type="button" aria-pressed={tab === name} onClick={() => setTab(name)}>{name}</button>)}
        </div>
        <div className="evo-panel" aria-label={tab}>
          {tab === "版本证据" && <VersionPanel stage={stage} dimensions={dimensions} frame={frame} axisIndex={axisIndexSafe} highlight={setAxisIndex}/>}
          {tab === "进化提案" && <ProposalPanel data={data}/>}
          {tab === "引擎路由" && <RoutePanel routing={data.routing}/>}
          {tab === "任务规划" && <PlanPanel data={data}/>}
          {tab === "安全监测" && <SafetyPanel data={data}/>}
        </div>
      </aside>
    </div>
    <div className="evo-archive-rail">
      <span data-numeric="">创世 {localTime.format(new Date(origin.time))} · {versions.length} 个回放节点</span>
      <button type="button" aria-expanded={showArchive && connected} onClick={() => connected ? setArchive(!showArchive) : onLogin()}>
        {connected ? "原始档案与独立审批" : "连接操作员"} <ChevronDown size={14}/></button>
    </div>
    {showArchive && connected && archive}
  </main>;
}
