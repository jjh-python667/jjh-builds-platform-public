
import { useEffect, useRef, useState, type ReactNode } from "react";
import { Pause, Play } from "lucide-react";
import {
  LABEL_RADIUS, PLOT_RADIUS, RADAR_CENTER, RADAR_VIEWBOX, SCORE_RADIUS, alignScores, axisCountLabel,
  formatScore, formatSigned, polygonPath, projectRadar, ringPaths, spoke, type RadarSnapshotInput,
} from "./radar-frame";
import "./chronicle.css";

type Day = [day: string, commits: number, active: number, traces: number, spans: number, components: number, gpu: number, wal: number];
type Evidence = { kind: string; id: string; label: string; sources: string[]; files?: number; added?: number; removed?: number; paths?: string[]; points?: Record<string, number> };
type Milestone = { id: string; iso: string; time: string; phase: number; phase_name: string; scores: number[];
  changes: { category: string; text: string }[]; evidence: Evidence[] };
export type History = {
  head?: string;
  nodes: Milestone[];
  days: Day[];
  axes: string[];
  phases: string[];
  method: string;
  sources: { source: string; count: number; available: boolean }[];
  release_count: number;
  report_count: number;
  wal_count: number;
  counters: Record<string, number>;
  service: { days: number; inferences: number; tokens: number; conflicts: number; healthy_seconds: number | null; dropped: number };
  incidents: { ts: number; component: string; message: string }[];
};

const number = (value: number) => value.toLocaleString("zh-CN");
const chinaTime = new Intl.DateTimeFormat("sv-SE", {
  timeZone: "Asia/Shanghai", year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit",
});

function mixScores(from: Array<number | null>, to: Array<number | null>, eased: number) {
  return to.map((score, index) => {
    const start = from[index];
    if (score == null || start == null) return score;
    return start + (score - start) * eased;
  });
}

export function Radar({ current, baseline, baselineLabel = "创世起点轮廓" }:
  { current: RadarSnapshotInput; baseline?: RadarSnapshotInput | null; baselineLabel?: string }) {
  const model = projectRadar(current);
  const compared = baseline ?? current;
  const baselineScores = alignScores(model.drawn, compared);
  const scores = model.drawn.map(axis => axis.score);
  const count = model.drawn.length;
  const signature = model.drawn.map(axis => axis.id + "=" + (axis.score ?? "x")).join("|");
  const plot = useRef<SVGPathElement>(null);
  const shown = useRef(scores);
  const target = useRef(scores);
  target.current = scores;
  useEffect(() => {
    const next = target.current;
    const path = plot.current;
    if (!path) return;
    const draw = (values: Array<number | null>) => path.setAttribute("d", polygonPath(values, next.length));
    if (matchMedia("(prefers-reduced-motion: reduce)").matches || shown.current.length !== next.length) {
      shown.current = next.slice();
      draw(next);
      return;
    }
    const from = shown.current.slice();
    if (from.every((value, index) => value === next[index])) {
      draw(next);
      return;
    }
    const start = performance.now();
    let frame = 0;
    function animate(now: number) {
      const progress = Math.min(1, (now - start) / 240);
      const eased = 1 - (1 - progress) ** 3;
      shown.current = mixScores(from, next, eased);
      draw(shown.current);
      if (progress < 1) frame = requestAnimationFrame(animate);
    }
    frame = requestAnimationFrame(animate);
    return () => cancelAnimationFrame(frame);
  }, [signature]);
  const spoken = model.drawn.map(axis => axis.label + (axis.score == null ? "未采样" : formatScore(axis.score) + "分")
    + (axis.status === "待复验" ? "待复验" : "")).join("，");
  return <figure className="chronicle-radar">
    <svg viewBox={RADAR_VIEWBOX} preserveAspectRatio="xMidYMid meet" role="img" aria-label={axisCountLabel(count) + "能力雷达，" + spoken}>
      {ringPaths(count).map(ring => <path key={ring.score} d={ring.d} className="chronicle-grid-line"/>)}
      {model.drawn.map((axis, index) => {
        const [x, y] = spoke(index, count, PLOT_RADIUS);
        return <line key={axis.id} x1={RADAR_CENTER} y1={RADAR_CENTER} x2={x} y2={y} className="chronicle-grid-line"
          data-status={axis.status === "待复验" ? "待复验" : undefined}/>;
      })}
      {ringPaths(count).map(ring => {
        const [x, y] = spoke(0, count, (ring.score / 100) * PLOT_RADIUS);
        return <text key={ring.score} x={x + 4} y={y + 3} className="chronicle-grid-label">{ring.score}</text>;
      })}
      <path ref={plot} d={polygonPath(shown.current, count)} data-radar="" className="chronicle-radar-current"/>
      <path d={polygonPath(baselineScores, count)} className="chronicle-radar-baseline"/>
      {model.drawn.map((axis, index) => {
        const [labelX, labelY] = spoke(index, count, LABEL_RADIUS);
        const [scoreX, scoreY] = spoke(index, count, SCORE_RADIUS);
        const base = baselineScores[index];
        const gap = axis.score == null || base == null;
        return <g key={axis.id} textAnchor="middle" data-axis={axis.label} data-axis-id={axis.id}
          data-status={axis.status === "已激活" ? undefined : axis.status}>
          <text x={labelX} y={labelY} className="chronicle-axis-label">{axis.label}</text>
          <text x={scoreX} y={scoreY} className="chronicle-axis-score">{axis.score == null ? "未采样" : <>
            {formatScore(axis.score)}
            {gap ? <tspan className="chronicle-axis-gap"> 未采样</tspan>
              : <tspan className="chronicle-axis-gain"> {formatSigned(axis.score - base)}</tspan>}
            {axis.status === "待复验" && <tspan className="chronicle-axis-stale"> 待复验</tspan>}
          </>}</text>
        </g>;
      })}
    </svg>
    <figcaption>
      <span className="chronicle-current-key">当前选中阶段轮廓</span>
      <span className="chronicle-baseline-key">{baselineLabel}</span>
      <span>分制 0–100</span>
      {model.progress.caption && <span title={model.progress.items.flatMap(item => item.missing_receipts).join("；") || undefined}>{model.progress.caption}</span>}
    </figcaption>
  </figure>;
}

function Changes({ milestone }: { milestone: Milestone }) {
  return <ul className="chronicle-changes">{milestone.changes.map(({ category, text }) =>
    <li key={text}><span>{category}</span><p>{text}</p></li>)}</ul>;
}

function MilestoneCard({ milestone, active, choose }: { milestone: Milestone; active: boolean; choose(): void }) {
  return <article className="chronicle-milestone" data-active={active}>
    <h4><button type="button" aria-pressed={active} onClick={choose}>
      <time dateTime={milestone.iso}>{milestone.time}</time><span>{milestone.phase_name}</span>
    </button></h4>
    <Changes milestone={milestone}/>
    <details className="chronicle-disclosure" data-styled-control=""><summary>展开原始提交与证据（{milestone.evidence.length} 条）</summary>
      {milestone.evidence.map(item => <div key={item.id} className="chronicle-evidence">
        <p>{item.kind} · {item.sources.join(" / ")}</p>
        <code>{item.id}</code>
        <p>{item.label}</p>
        {item.files !== undefined && <p>{item.files} 个文件{item.added !== undefined && <> · +{number(item.added)} / −{number(item.removed ?? 0)} 行</>}</p>}
        {Boolean(item.paths?.length) && <p><code>{item.paths?.join(" · ")}</code></p>}
        {item.points && Object.values(item.points).some(Boolean) && <p>能力分依据 · {Object.entries(item.points).filter(([, score]) => score).map(([axis, score]) => axis + " +" + score).join(" · ")}</p>}
      </div>)}
    </details>
  </article>;
}

export function ChronicleView({ data, renderComparison }: { data: History; renderComparison?(current: Milestone): ReactNode }) {
  const { nodes, days, counters, service } = data;
  const [selected, setSelected] = useState<string>();
  const [running, setRunning] = useState(false);
  const [speed, setSpeed] = useState(1);
  const found = nodes.findIndex(node => node.id === selected);
  const index = found < 0 ? nodes.length - 1 : found;
  const current = nodes[index];
  const choose = (target: number) => {
    setRunning(false);
    setSelected(nodes[target]?.id);
  };
  useEffect(() => {
    if (!running) return;
    if (index >= nodes.length - 1) {
      setRunning(false);
      return;
    }
    const timer = window.setTimeout(() => setSelected(nodes[index + 1].id), 1350 / speed);
    return () => clearTimeout(timer);
  }, [running, speed, index, nodes]);
  if (!current) return <p>当前没有可读取的历史里程碑。</p>;

  const starts = data.phases.map((phase, phaseIndex) => ({ phase, index: nodes.findIndex(node => node.phase === phaseIndex) }))
    .filter(stage => stage.index >= 0);
  const day = current.time.slice(0, 10);
  let cumulative = 0;
  const points = days.map(([date, commits], i) => {
    cumulative += commits;
    return { date, cumulative, x: 10 + 300 * i / Math.max(1, days.length - 1), y: 94 - 80 * cumulative / Math.max(1, counters.commits) };
  });
  const active = points.find(item => item.date === day);
  const peak = Math.max(1, ...days.map(item => item[4]));
  const lastByDay = new Map(nodes.map((node, i) => [node.time.slice(0, 10), i]));
  const metrics = [
    ["Git 提交", counters.commits], ["开发日", counters.dev_days], ["服役天数", service.days],
    ["Trace", counters.traces], ["Span", counters.spans], ["观测组件", counters.components],
    ["GPU 准入", counters.gpu], ["WAL 关联 Span", counters.wal], ["持久 WAL 事件", counters.durable_events],
    ["本地推理", service.inferences], ["输出 Token", service.tokens], ["冲突拦截", service.conflicts],
    ["健康观测", service.healthy_seconds == null ? "待观测" : number(service.healthy_seconds) + " s"],
  ] as const;

  return <div className="chronicle-content">
    <section aria-label="服役碑">
      <h2>活体服役碑</h2>
      <dl className="chronicle-stats">{metrics.map(([label, value]) => <div key={label}><dt>{label}</dt><dd>{typeof value === "number" ? number(value) : value}</dd></div>)}</dl>
    </section>
    <section className="chronicle-scrubber" aria-label="历史播放控制">
      <div className="chronicle-controls">
        <h2>历史播放</h2>
        <button type="button" onClick={() => {
          if (running) { setRunning(false); return; }
          if (index === nodes.length - 1) setSelected(nodes[0].id);
          setRunning(true);
        }}>{running ? <Pause size={15}/> : <Play size={15}/>} {running ? "暂停" : "自动播放"}</button>
        <button type="button" aria-label="播放倍速" onClick={() => setSpeed(speed === 1 ? 2 : 1)}>{speed}x</button>
        <output className="chronicle-live-date"><time dateTime={current.iso}>{current.time}</time> · {current.phase_name}</output>
      </div>
      <input type="range" min={0} max={nodes.length - 1} value={index} step={1}
        aria-label="历史里程碑" aria-valuetext={current.time + " · " + current.phase_name}
        list="chronicle-stage-ticks" onChange={event => choose(Number(event.target.value))}/>
      <datalist id="chronicle-stage-ticks">{starts.map(stage => <option key={stage.phase} value={stage.index}/>)}</datalist>
      <div className="chronicle-ticks">
        {starts.map(({ phase, index: start }) => <button key={phase} type="button" aria-pressed={phase === current.phase_name}
          onClick={() => choose(start)}>{phase}</button>)}
      </div>
    </section>
    <div className="chronicle-charts">
      <section className="chronicle-hero">
        <h2>{axisCountLabel(data.axes.length)}能力进化雷达</h2>
        <Radar current={{ axes: data.axes.map((label, index) => ({ id: label, label, score: current.scores[index] ?? null })) }}
          baseline={{ axes: data.axes.map((label, index) => ({ id: label, label, score: nodes[0].scores[index] ?? null })) }}/>
        <details className="chronicle-method chronicle-disclosure" data-styled-control=""><summary>能力评分依据</summary><p>{data.method}</p></details>
      </section>
      <div className="chronicle-chart-side">
        <section className="chronicle-growth-card">
          <h2>版本增长</h2>
          <p><strong>{number(active?.cumulative ?? 0)}</strong> / {number(counters.commits)} 个累计 Git 提交</p>
          <svg className="chronicle-growth" viewBox="0 0 320 104" role="img" aria-label="本机 Git 累积提交曲线">
            <path d="M10 94H310 M10 54H310 M10 14H310" className="chronicle-grid-line"/>
            <polyline points={points.map(({ x, y }) => [x, y].join(",")).join(" ")}/>
            {active && <circle cx={active.x} cy={active.y} r="5"/>}
          </svg>
          <div className="chronicle-date-bounds"><span>{days[0]?.[0]}</span><span>{days.at(-1)?.[0]}</span></div>
        </section>
        <section className="chronicle-heat-card">
          <h2>每日热力</h2>
          <div className="chronicle-heat">{days.map(([date, commits, , , spans]) => <button type="button" key={date}
            title={date + " · " + commits + " 提交 · " + spans + " Span"} aria-pressed={day === date}
            aria-label={date + " · " + spans + " Span"} disabled={!lastByDay.has(date)}
            onClick={() => choose(lastByDay.get(date) ?? index)}>
            <i style={{ opacity: 0.12 + 0.88 * spans / peak }}/><span>{date.slice(5)}</span><span>{number(spans)}</span>
          </button>)}</div>
          <p>每天的 Span 数 · 北京时间</p>
        </section>
        <section className="chronicle-stage-summary" aria-label="本阶段新增能力">
          <h2>本阶段新增能力</h2>
          <Changes milestone={current}/>
        </section>
      </div>
    </div>
    <section className="chronicle-versions">
      <h2>中文功能时间轴</h2>
      <p className="chronicle-provenance">{counters.commits} 个去重提交 · {data.release_count} 份发布清单 · {data.report_count} 份验收报告 · {data.wal_count} 个生产观测节点 · 北京时间 UTC+08:00</p>
      <MilestoneCard key={current.id} milestone={current} active={true} choose={() => choose(index)}/>
      <div className="chronicle-phase-list">
        {data.phases.map((phase, phaseIndex) => {
          const entries = nodes.map((node, i) => ({ node, i })).filter(entry => entry.node.phase === phaseIndex);
          if (!entries.length) return null;
          return <details key={phase} className="chronicle-phase chronicle-disclosure" data-styled-control="">
            <summary>{phase}<span>{entries.length} 个节点</span></summary>
            <div className="chronicle-phase-items">{entries.map(({ node, i }) =>
              <MilestoneCard key={node.id} milestone={node} active={i === index} choose={() => choose(i)}/>)}</div>
          </details>;
        })}
      </div>
      {renderComparison?.(current)}
      <details className="chronicle-method chronicle-disclosure" data-styled-control=""><summary>历史来源</summary><ul>{data.sources.map(source =>
        <li key={source.source}>{source.source} · {source.available ? source.count + " 个可达提交" : "本机路径缺失"}</li>)}</ul></details>
    </section>
    <section className="chronicle-incidents">
      <h2>排雷复盘</h2>
      {data.incidents.length ? <ul>{data.incidents.map((item, i) => <li key={item.ts + "-" + i}>
        <time>{chinaTime.format(item.ts)}</time> · {item.component} · {item.message}
      </li>)}</ul> : <p>当前工作区没有错误记录。</p>}
    </section>
  </div>;
}
