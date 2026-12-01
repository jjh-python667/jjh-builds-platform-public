import { useLayoutEffect, useMemo, useRef, useState } from "react";
import type {
  GnomonPaletteSnapshot,
} from "../../contracts/gnomon";
import { GNOMON_HALLMARKS as H } from "../../contracts/gnomon";
import { useEngines, useSnapshot } from "./EngineContext";
import { recorderSubtitle, replayContext, walRecordKey } from "../../engines/caliper";

function Backplate({ close }: { close: () => void }) {
  const { movement, branches, selectedBranch, telemetry } = useSnapshot();
  const recorded = telemetry.vramTotalMb > 0 ? {
    source: "flight", total: telemetry.vramTotalMb * 1024 ** 2,
    free: (telemetry.vramTotalMb - telemetry.vramUsedMb) * 1024 ** 2,
    temperature: telemetry.vramTempC || null, pinned: [...telemetry.vramPinnedHotSet],
  } : null;
  const gpu = movement?.gpu?.total ? movement.gpu : recorded;
  const available = Boolean(gpu && gpu.total > 0);
  const used = gpu && available ? Math.max(0, gpu.total - gpu.free) : null;
  const blocks = used !== null && gpu ? Math.min(16, Math.round(used / gpu.total * 16)) : 0;
  const pinnedBytes = movement?.gpu?.pinned_bytes ?? null;
  const pinnedBlocks = gpu && pinnedBytes !== null ? Math.min(blocks, Math.round(pinnedBytes / gpu.total * 16)) : 0;
  const votes = (branches.find((item) => item.kind === selectedBranch) ??
    branches.find((item) => item.criticQuorum?.required))?.criticQuorum;
  const ood = movement?.ood;
  const temperature = gpu?.temperature ?? null;
  const pinned = movement?.gpu?.pinned ?? telemetry.vramPinnedHotSet;
  const megabytes = (bytes: number) => Math.round(bytes / 1024 ** 2).toLocaleString("en-US");
  const saga = movement?.saga ?? [];
  return (
    <section className="backplate" id="movement-backplate" aria-label="CAL.01 机芯铭牌">
      <div className="backplate-title">
        <div><small>ESCAPEMENT · READ ONLY</small><h2>CAL.01 机芯铭牌</h2></div>
        <button type="button" onClick={close} aria-label="收起机芯铭牌">收起 <kbd>M</kbd></button>
      </div>
      <div className="backplate-body">
        <section className="backplate-gpu">
          <h3>NVML 显存</h3>
          <p>{used !== null && gpu ? megabytes(used) + " / " + megabytes(gpu.total) + " MiB" : "暂无显存采样"}</p>
          <div className="vram-slots" aria-label={available ? "已用 " + blocks + " / 16 个显存区块" : "显存区块暂无采样"}>
            {Array.from({ length: 16 }, (_, i) => (
              <i key={i} data-slot={i < pinnedBlocks ? "pinned" : i < blocks ? "used" : "free"} />
            ))}
          </div>
          <div className="backplate-legend"><span>{pinnedBytes === null ? "已用 · 常驻未采样" : "■ 常驻 · 灰格已用"}</span><span>冷槽</span></div>
          <div className="temperature" aria-label="温控红线 85°C" data-hot={temperature !== null && temperature >= 85}>
            {temperature !== null && <i style={{ left: Math.max(0, Math.min(100, temperature)) + "%" }} />}
          </div>
          <div className="temperature-read"><span>{temperature === null ? "温度未记录" : temperature + "°C"}</span><span>85°C 红线</span></div>
          <h3>Pinned 常驻热集</h3>
          <p className="pinned-set">{pinned.length ? pinned.join(" · ") : "暂无常驻记录"}</p>
          {movement?.gpu?.resident != null && <><h3>Ollama 当前常驻</h3>
            <p className="pinned-set">{movement.gpu.resident.join(" · ") || "当前无常驻模型"}</p></>}
        </section>
        <dl className="backplate-ledger">
          <div><dt>前台抢占</dt><dd>{movement?.preemptions ?? "未记录"}</dd></div>
          <div><dt>Critic 法定人数</dt><dd>
            {votes?.families.length ? votes.families.map((family) => <span className="critic-vote" key={family}>{family}</span>) :
              votes?.required === false ? "本分支无需签章" : "暂无票据"}
          </dd></div>
          <div><dt>DPAPI OOD · Wald SPRT</dt><dd>
            {ood?.groups && ood.passed != null
              ? ood.passed + "/" + ood.groups + " · " + (ood.passed / ood.groups * 100).toFixed(0) + "% · " + (ood.sprt ?? ood.decision ?? "未记录")
              : ood?.decision ?? "暂无盲测回执"}
          </dd></div>
          <div><dt>最近 2PC Saga</dt><dd>{saga.length ? saga.map((receipt) =>
            <span key={receipt.seq} className="saga-receipt">#{receipt.seq} · {receipt.phase}</span>) : "暂无事务回执"}</dd></div>
        </dl>
      </div>
    </section>
  );
}

export function Movement({
  theme, expanded, toggle,
}: {
  expanded: boolean;
  toggle: () => void;
  theme: GnomonPaletteSnapshot["theme"];
}) {
  const { tourbillon } = useEngines(),
    canvas = useRef<HTMLCanvasElement>(null);
  const mounted = useRef(false);
  useLayoutEffect(() => {
    const css = getComputedStyle(canvas.current!),
      read = (s: string) => css.getPropertyValue("--" + s).trim();
    const palette = {
      theme,
      canvasBg: read("canvas"),
      obsidianWellBg: read("well"),
      inkPrimary: read("ink"),
      inkGraphite: read("graphite"),
      inkDeboss: read("deboss"),
      vermilion: read("red"),
      hairlineLight: read("light"),
      hairlineShadow: read("line"),
    };
    if (mounted.current) tourbillon.updatePalette(palette);
    else {
      tourbillon.mount(canvas.current!, palette);
      mounted.current = true;
    }
  }, [tourbillon, theme]);
  useLayoutEffect(
    () => () => {
      tourbillon.destroy();
      mounted.current = false;
    },
    [tourbillon],
  );
  return (
    <figure className="movement">
      <button type="button" className="movement-toggle" aria-label="CAL.01 机芯铭牌" aria-controls="movement-backplate" aria-expanded={expanded} title="CAL.01 机芯铭牌 M" onClick={toggle}>
        <canvas ref={canvas} aria-label="陀飞轮机芯视窗" />
      </button>
      <figcaption>
        ESCAPEMENT <b>机芯视窗</b>
      </figcaption>
      {expanded && <Backplate close={toggle} />}
    </figure>
  );
}

export function Formula() {
  return (
    <svg
      className="formula"
      viewBox="0 0 252 35"
      role="img"
      aria-label={H.formulaUnicode}
    >
      <g fill="currentColor" fontFamily="Georgia, serif" fontStyle="italic">
        <text x="1" y="24" fontSize="20">
          T′ = T · exp
        </text>
        <text x="100" y="25" fontSize="25">
          (
        </text>
        <text x="111" y="23">
          −
        </text>
        <text x="134" y="13">
          iℏ
        </text>
        <text x="130" y="32">
          Eτ
        </text>
        <text x="160" y="24">
          ·
        </text>
        <text x="177" y="13">
          ΔS
        </text>
        <text x="178" y="32">
          k
          <tspan dy="2" fontSize="10">
            B
          </tspan>
        </text>
        <text x="203" y="25" fontSize="25">
          )
        </text>
      </g>
      <path d="M128 17h24m21 0h25" stroke="currentColor" />
    </svg>
  );
}

export function FlightRecorder() {
  const s = useSnapshot(),
    { causalLayout } = useEngines(),
    [hover, setHover] = useState(""),
    [focused, setFocused] = useState("");
  const trace = s.replay ?? s;
  const historic = s.replay && replayContext(s.replay);
  const svg = useRef<SVGSVGElement>(null);
  useLayoutEffect(() => {
    if (!s.traceFocus || s.replay) return;
    const node = Array.from(svg.current?.querySelectorAll<SVGGElement>("g[data-node]") ?? [])
      .find((group) => group.dataset.node === s.traceFocus);
    if (!node) return;
    const frame = requestAnimationFrame(() => {
      node.focus({ preventScroll: true });
      node.scrollIntoView({ block: "nearest", inline: "nearest" });
    });
    return () => cancelAnimationFrame(frame);
  }, [s.traceFocus, s.replay, trace.causalNodes]);
  const graph = useMemo(() => {
    const lanes = new Map<string, number>();
    for (const node of trace.causalNodes) lanes.set(node.stage, (lanes.get(node.stage) ?? 0) + 1);
    const height = Math.max(205, Math.max(...lanes.values()) * 54 + 20);
    return { ...causalLayout.computeLayout(trace.causalNodes, trace.causalEdges, 940, height), height };
  }, [causalLayout, trace.causalNodes, trace.causalEdges]);
  const path = causalLayout.getUpstreamChain(
    hover || focused,
    trace.causalNodes,
    trace.causalEdges,
  );
  const activeNode = !s.replay
    ? trace.causalNodes.find((n) => n.id === (hover || focused || s.traceFocus)) ?? trace.causalNodes.at(-1)
    : undefined;
  const subtitle = recorderSubtitle(s.replay?.step, activeNode);
  return (
    <section className="recorder">
      <small>FLIGHT RECORDER / 透视剖面</small>
      <h2>因果背透</h2>
      {subtitle && <div className="chronos-context">
        <span>{subtitle}</span>
        {historic?.messages.at(-1) && <span>{historic.messages.at(-1)?.content}</span>}
      </div>}
      {!trace.causalNodes.length ? <p>暂无此步的因果记录。</p> :
      <div className="trace-panel"><svg ref={svg} viewBox={"0 0 940 " + graph.height} aria-label="因果电路">
        {graph.paths.map((p) => (
          <path
            key={p.fromId + p.toId}
            data-future={Boolean(historic && (!historic.reached.has(p.fromId) || !historic.reached.has(p.toId)))}
            className={
              path.nodeIds.has(p.fromId) && path.nodeIds.has(p.toId)
                ? "lit"
                : ""
            }
            d={p.d}
          />
        ))}
        {trace.causalNodes.map((n) => {
          const p = graph.positions[n.id];
          const future = Boolean(historic && !historic.reached.has(n.id));
          const [name] = n.title.split(" · ", 1);
          const innerWidth = Math.max(1, p.w - 14);
          const estWidth = name.length * 6;
          const compressed = estWidth > innerWidth;
          const label = compressed && name.length > 24 ? name.slice(0, 23) + "…" : name;
          return (
            <g
              key={n.id}
              data-node={n.id}
              data-future={future}
              tabIndex={future ? -1 : 0}
              aria-label={future ? n.title + " · 尚未发生" : n.title + " " + n.metric}
              onFocus={() => setFocused(n.id)}
              onBlur={() => setFocused("")}
              onMouseEnter={() => setHover(n.id)}
              onMouseLeave={() => setHover("")}
              transform={"translate(" + p.x + " " + p.y + ")"}
              className={path.nodeIds.has(n.id) ? "lit" : ""}
            >
              <title>{n.title} · {future ? "尚未发生" : n.metric}</title>
              <rect width={p.w} height={p.h} />
              <text x="7" y="17" textLength={compressed ? innerWidth : undefined} lengthAdjust="spacingAndGlyphs">
                {label}
              </text>
              <text x="7" y="32" className="trace-metric">{future ? "—" : n.metric}</text>
            </g>
          );
        })}
      </svg></div>}
    </section>
  );
}

export function Strings() {
  const s = useSnapshot(),
    { walFisheye, store } = useEngines(),
    [x, setX] = useState<number | null>(null);
  const track = useRef<HTMLDivElement>(null);
  const [width, setWidth] = useState(1);
  useLayoutEffect(() => {
    const element = track.current!;
    const measure = () => setWidth(element.clientWidth || 1);
    measure();
    const observer = new ResizeObserver(measure);
    observer.observe(element);
    return () => observer.disconnect();
  }, []);
  const { ticks, focusedStep } = walFisheye.computeTicks(s.walSteps, width, x);
  const selected = s.replay && walRecordKey(s.replay.step);
  const position = (target: Element, clientX: number) => clientX - target.getBoundingClientRect().left;
  return (
    <footer className="strings">
      <small>WAL / 回放</small>
      <div
        ref={track}
        className="string-track"
        tabIndex={s.walSteps.length ? 0 : undefined}
        aria-label="WAL 时序回溯"
        onPointerDown={(event) => {
          if (event.button !== 0 || !s.walSteps.length) return;
          event.currentTarget.setPointerCapture(event.pointerId);
          setX(position(event.currentTarget, event.clientX));
        }}
        onPointerUp={(event) => {
          if (!event.currentTarget.hasPointerCapture(event.pointerId)) return;
          const step = walFisheye.computeTicks(s.walSteps, width, position(event.currentTarget, event.clientX)).focusedStep;
          if (step) store.lockReplay(step);
        }}
        onPointerCancel={() => setX(null)}
        onKeyDown={(event) => {
          if (!s.walSteps.length || !["ArrowLeft", "ArrowRight", "Enter"].includes(event.key)) return;
          event.preventDefault();
          const index = s.walSteps.findIndex((step) => walRecordKey(step) === selected);
          const offset = index < 0 ? s.walSteps.length - 1 : index + (event.key === "ArrowLeft" ? -1 : event.key === "ArrowRight" ? 1 : 0);
          store.lockReplay(s.walSteps[Math.max(0, Math.min(s.walSteps.length - 1, offset))]);
        }}
        onPointerMove={(e) => {
          const r = e.currentTarget.getBoundingClientRect();
          setX(e.clientX - r.left);
        }}
        onPointerLeave={() => setX(null)}
      >
        <i
          key={s.walReplaySweepId}
          className={s.walReplaySweepId ? "sweep" : ""}
        />
        {ticks.map((t) => (
          <b
            key={walRecordKey(t.step)}
            data-locked={walRecordKey(t.step) === selected}
            data-focused={t.isFocused}
            className={t.step.egressFailover ? "switched" : ""}
            style={{ left: t.x + "px", height: t.heightPx }}
          />
        ))}
        {focusedStep && (
          <output style={{ left: Math.max(0, Math.min((x ?? 0) - 90, width - 250)) }}>
            {focusedStep.seq} / {focusedStep.label} · {focusedStep.durationMs}{" "}
            ms
          </output>
        )}
      </div>
      <span className="micro-formula">{H.formulaUnicode}</span>
    </footer>
  );
}

export function Proof() {
  const { formalBlock: r } = useSnapshot();
  if (!r) return null;
  return (
    <article className="proof">
      <small>FORMAL EXCEPTION / {r.id}</small>
      <h2>
        {r.engine.toUpperCase()} · {r.verdict}
      </h2>
      <p>{r.constraintSummary}</p>
      <dl>
        {Object.entries({
          ...r.counterexample,
          path: r.blockedPath,
          trace: r.traceId,
          duration: r.durationMs + " ms",
        }).map(([k, v]) => (
          <div key={k}>
            <dt>{k}</dt>
            <dd>{String(v)}</dd>
          </div>
        ))}
      </dl>
    </article>
  );
}
