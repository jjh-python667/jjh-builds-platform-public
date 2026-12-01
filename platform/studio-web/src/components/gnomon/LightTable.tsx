import { memo, useCallback, useEffect, useId, useLayoutEffect, useMemo, useRef, useState } from "react";
import type { CommitOutcome, ShadowBranchCandidate, ShadowBranchKind } from "../../contracts/gnomon";
import { GNOMON_HALLMARKS as H } from "../../contracts/gnomon";
import { useEngines, useSnapshot } from "./EngineContext";
import { lockedOffset, nextHunk } from "../../engines/caliper";

const ROW = 20;
const SPLIT_ROW = 34;
const TEETH = [80, 160, 240, 320] as const;
const clipSplit = (value: number) => Math.min(72, Math.max(28, value));

export interface DiffJump { branch: ShadowBranchKind; line: number }

function Seal({ outcome }: { outcome: Extract<CommitOutcome, { status: "COMMITTED" }> }) {
  const fiber = useId();
  return (
    <span className="seal" role="status">
      <svg width="0" height="0" aria-hidden="true">
        <filter id={fiber} x="-3%" y="-6%" width="106%" height="112%" colorInterpolationFilters="sRGB">
          <feTurbulence type="fractalNoise" baseFrequency=".68" numOctaves="2" seed="21" result="noise" />
          <feColorMatrix in="noise" type="matrix" values="0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 .34 .34 .34 0 .42" result="fibers" />
          <feComposite in="SourceGraphic" in2="fibers" operator="in" />
        </filter>
      </svg>
      <strong className="seal-title" style={{ filter: "url(#" + fiber + ")" }}>{outcome.stampText}</strong>
      <small>{outcome.sha256.slice(0, 12)} · <time dateTime={outcome.committedAtIso}>{outcome.committedAtIso}</time></small>
    </span>
  );
}

const Plate = memo(function Plate({
  branch,
  active,
  ordinal, split, onScroll,
}: {
  branch: ShadowBranchCandidate;
  active: boolean;
  ordinal: number;
  split: boolean;
  onScroll: (origin: HTMLDivElement) => void;
}) {
  const { virtualDiff, store } = useEngines(),
    [top, setTop] = useState(0),
    [height, setHeight] = useState(260);
  const viewport = useRef<HTMLDivElement>(null);
  useEffect(() => {
    const ob = new ResizeObserver(([entry]) =>
      setHeight(entry.contentRect.height),
    );
    ob.observe(viewport.current!);
    return () => ob.disconnect();
  }, []);
  const rowHeight = split ? SPLIT_ROW : ROW;
  const slice = virtualDiff.computeSlice(branch.diffLines, top, height, rowHeight);
  const file = branch.diffLines[Math.floor(top / rowHeight)]?.filePath;
  const overview = useMemo(() => slice.minimapMarks.map((mark) => {
    const y = (mark.yRatio * 100).toFixed(2);
    return "M0 " + y + "h3";
  }).join(" "), [slice.minimapMarks]);
  return (
    <article
      data-active={active}
      data-branch={branch.kind}
      data-row-height={rowHeight}
      className="plate"
      onPointerDown={() => {
        if (!active && !split) store.selectBranch(branch.kind);
      }}
    >
      <button
        onClick={() => store.selectBranch(branch.kind)}
        aria-pressed={active}
      >
        <small>PLATE / 0{ordinal}</small>
        <h3>{branch.title}</h3>
        {branch.summary}
      </button>
      <small className="file diff-file">
        <span title={file}>{file ?? "差异"}</span>
        <span>{branch.diffLines.length} 行</span>
      </small>
      <div
        className="diff"
        ref={viewport}
        tabIndex={0}
        onScroll={(e) => {
          setTop(e.currentTarget.scrollTop);
          if (split) onScroll(e.currentTarget);
        }}
      >
        <div className="diff-body" style={{ height: slice.totalHeightPx }}>
          {slice.visibleLines.map((line) => (
            <div
              className="diff-line"
              key={line.index}
              data-index={line.index}
              data-kind={line.kind}
              title={line.content}
              style={{ top: line.index * rowHeight }}
            >
              <i>{line.kind === "del" ? line.oldLine : line.newLine}</i>
              <span className="diff-code">{line.kind === "hunk" && branch.diffLines[line.index - 1]?.filePath !== line.filePath
                ? line.filePath + "  " : ""}
              {line.content}</span>
            </div>
          ))}
        </div>
      </div>
      <svg className="minimap" viewBox="0 0 3 100" preserveAspectRatio="none" aria-hidden="true">
        <path d={overview} />
      </svg>
      <small className="file" title={branch.sha256}>
        SHA-256 / {branch.sha256.slice(0, 16)}
      </small>
    </article>
  );
});

export function LightTable({ jump, onExport }: { jump?: DiffJump; onExport: () => void }) {
  const s = useSnapshot(),
    { store, audio } = useEngines(),
    [holding, setHolding] = useState(false),
    [error, setError] = useState(""),
    [planning, setPlanning] = useState(false),
    [requestOpen, setRequestOpen] = useState(false);
  const [split, setSplit] = useState(false);
  const [rival, setRival] = useState<ShadowBranchKind>();
  const [divider, setDivider] = useState(50);
  const plates = useRef<HTMLDivElement>(null);
  const expectedScroll = useRef(new WeakMap<HTMLDivElement, number>());
  const dividerGesture = useRef<number | null>(null);
  const branch = s.branches.find((item) => item.kind === s.selectedBranch);
  const comparison = s.branches.find((item) => item.kind !== branch?.kind && item.kind === rival) ??
    s.branches.find((item) => item.kind !== branch?.kind);
  const paired = split && Boolean(branch && comparison);
  const viewed = paired && branch && comparison ? [branch, comparison] : s.branches;
  const syncScroll = useCallback((origin: HTMLDivElement) => {
    const expected = expectedScroll.current.get(origin);
    expectedScroll.current.delete(origin);
    if (expected !== undefined && Math.abs(expected - origin.scrollTop) <= 1) return;
    const peer = Array.from(plates.current?.querySelectorAll<HTMLDivElement>(".diff") ?? [])
      .find((element) => element !== origin);
    if (!peer) return;
    const top = lockedOffset(origin.scrollTop, origin.scrollHeight - origin.clientHeight, peer.scrollHeight - peer.clientHeight);
    if (Math.abs(peer.scrollTop - top) <= 1) return;
    expectedScroll.current.set(peer, top);
    peer.scrollTop = top;
  }, []);
  useLayoutEffect(() => {
    if (!paired) return;
    const origin = plates.current?.querySelector<HTMLDivElement>(".diff");
    if (origin) {
      expectedScroll.current.delete(origin);
      syncScroll(origin);
    }
  }, [paired, branch, comparison, syncScroll]);
  useLayoutEffect(() => {
    if (!jump) return;
    const plate = Array.from(plates.current?.querySelectorAll<HTMLElement>(".plate") ?? [])
      .find((item) => item.dataset.branch === jump.branch);
    const diff = plate?.querySelector<HTMLDivElement>(".diff");
    if (diff) {
      diff.scrollTop = jump.line * (paired ? SPLIT_ROW : ROW);
      diff.focus({ preventScroll: true });
    }
  }, [jump, paired]);
  const timer = useRef<number | undefined>(undefined),
    ratchet = useRef<number[]>([]),
    busy = useRef(false),
    [impact, setImpact] = useState(0);
  const lever = useRef<HTMLButtonElement>(null);
  const returnMotion = useRef<Animation | null>(null);
  const stop = useCallback((released: boolean) => {
    const incomplete = timer.current !== undefined;
    clearTimeout(timer.current);
    timer.current = undefined;
    ratchet.current.forEach((id) => clearTimeout(id));
    ratchet.current = [];
    setHolding(false);
    if (released && incomplete) {
      audio.play("shutter_return");
      if (!matchMedia("(prefers-reduced-motion: reduce)").matches) {
        returnMotion.current = lever.current?.animate(
          [{ transform: "scale(.996)" }, { transform: "scale(1.002)", offset: .52 }, { transform: "scale(1)" }],
          { duration: 150, easing: "cubic-bezier(.2,.7,.25,1)" },
        ) ?? null;
      }
    }
  }, [audio]);
  const cancel = useCallback(() => stop(true), [stop]);
  const start = useCallback(() => {
    const kind = store.getState().selectedBranch;
    if (store.getState().replay || !kind || timer.current !== undefined || busy.current || store.getState().branches.find((item) => item.kind === kind)?.selectable === false) return;
    returnMotion.current?.cancel();
    audio.unlock();
    setHolding(true);
    setError("");
    ratchet.current = TEETH.map((delay, tooth) => window.setTimeout(() => audio.play("shutter_ratchet", tooth), delay));
    timer.current = window.setTimeout(async () => {
      stop(false);
      if (kind !== store.getState().selectedBranch) return;
      busy.current = true;
      try {
        const r = await store.commitSelectedBranch(kind);
        if (
          (r.status === "STALE_409" || r.status === "REJECTED_409") &&
          !matchMedia("(prefers-reduced-motion: reduce)").matches
        ) {
          // Free response of an underdamped spring after the detent releases.
          const frames = Array.from({ length: 31 }, (_, sample) => {
            const seconds = sample * 0.016;
            const offset =
              11 * Math.exp(-12 * seconds) * Math.sin(45 * seconds);
            return { transform: "translateX(" + offset + "px)" };
          });
          lever.current?.animate(frames, { duration: 480 });
        }
        setImpact((i) => i + 1);
      } catch {
        setError("未能落锁，请重新校验分支。");
      } finally {
        busy.current = false;
      }
    }, H.motion.shutterHoldMs);
  }, [store, audio, stop]);
  useEffect(() => {
    const down = (e: KeyboardEvent) => {
      if (
        (e.ctrlKey || e.metaKey) &&
        e.key === "Enter" &&
        !document.querySelector("dialog[open]")
      ) {
        e.preventDefault();
        if (!e.repeat) start();
        return;
      }
      if (e.defaultPrevented || e.ctrlKey || e.metaKey || e.altKey || e.isComposing ||
          document.querySelector("dialog[open]") ||
          (e.target instanceof Element && e.target.closest("input, textarea, select, [contenteditable], .shutter, .optical-divider"))) return;
      if (e.code === "Space" && branch && comparison) {
        e.preventDefault();
        if (!e.repeat) setSplit((value) => !value);
      } else if (paired && branch && /^[jk]$/i.test(e.key)) {
        e.preventDefault();
        const focused = e.target instanceof Element ? e.target.closest<HTMLDivElement>(".diff") : null;
        const active = focused ?? plates.current?.querySelector<HTMLDivElement>(".diff");
        const lane = focused?.closest<HTMLElement>(".plate")?.dataset.branch === comparison?.kind ? comparison : branch;
        if (!active || !lane) return;
        const rounded = Math.floor((active.scrollTop + 1) / SPLIT_ROW);
        const hunk = nextHunk(lane.diffLines, rounded, e.key.toLowerCase() === "j" ? 1 : -1);
        if (hunk !== null) {
          active.scrollTop = hunk * SPLIT_ROW;
          audio.play("detent");
        }
      }
    };
    const up = (e: KeyboardEvent) => {
      if (["Control", "Meta", "Enter", "Escape"].includes(e.key)) cancel();
    };
    window.addEventListener("keydown", down);
    window.addEventListener("keyup", up);
    window.addEventListener("blur", cancel);
    return () => {
      stop(false);
      window.removeEventListener("keydown", down);
      window.removeEventListener("keyup", up);
      window.removeEventListener("blur", cancel);
    };
  }, [start, cancel, stop, audio, branch, comparison, paired]);
  const out = s.lastCommitOutcome;
  return (
    <section className="lighttable">
      <small>COMPARATIVE PLATES / 影子工作树</small>
      <h2>三联画光桌</h2>
      {branch && comparison && <div className="optical-tools">
        {paired && <select aria-label="对比候选" value={comparison.kind}
          onChange={(event) => setRival(event.target.value as ShadowBranchKind)}>
          {s.branches.filter((item) => item.kind !== branch.kind).map((item) =>
            <option value={item.kind} key={item.kind}>{item.title.split(" · ")[0]}</option>)}
        </select>}
        <button type="button" className="optical-toggle" aria-pressed={paired}
          onClick={() => setSplit((value) => !value)}>{paired ? "单分支聚焦" : "双镜对比"} <kbd>Space</kbd></button>
      </div>}
      {(!s.branches.length || requestOpen) && (
        <form className="decision-request" onSubmit={async (event) => {
          event.preventDefault();
          const fields = new FormData(event.currentTarget);
          setPlanning(true);
          setError("");
          try {
            const request = JSON.parse(String(fields.get("request")));
            if (!request || Array.isArray(request) || typeof request !== "object") throw new Error("改测请求应为 JSON 对象。");
            await store.prepareDecisionDeck(String(fields.get("task")).trim(), request);
            setRequestOpen(false);
          } catch (reason) {
            setError(reason instanceof Error ? reason.message : "改测未完成。");
          } finally {
            setPlanning(false);
          }
        }}>
          <label>任务编号 <input name="task" placeholder="tsk_…" required /></label>
          <label>改测请求 <textarea name="request" rows={3} placeholder={'{"files":["calc.py"],"checks":[{"kind":"pytest","paths":["test_calc.py"]}]}'} required /></label>
          <button disabled={planning}>{planning ? "改测中…" : "生成三路候选"}</button>
        </form>
      )}
      {viewed.length > 0 && <div className="plates" ref={plates} data-split={paired}
        style={paired ? { gridTemplateColumns: "minmax(0," + divider + "fr) minmax(0," + (100 - divider) + "fr)" } : undefined}>
        {viewed.map((b) => (
          <Plate
            key={b.kind}
            branch={b}
            ordinal={s.branches.indexOf(b) + 1}
            split={paired}
            onScroll={syncScroll}
            active={s.selectedBranch === b.kind}
          />
        ))}
        {paired && <button
          type="button" className="optical-divider" role="separator" aria-label="光学分界丝"
          aria-orientation="vertical" aria-valuemin={28} aria-valuemax={72} aria-valuenow={Math.round(divider)}
          style={{ left: divider + "%" }}
          onPointerDown={(event) => {
            dividerGesture.current = event.pointerId;
            event.currentTarget.setPointerCapture(event.pointerId);
          }}
          onPointerMove={(event) => {
            if (dividerGesture.current !== event.pointerId || !plates.current) return;
            const rect = plates.current.getBoundingClientRect();
            setDivider(clipSplit((event.clientX - rect.left) / rect.width * 100));
          }}
          onLostPointerCapture={() => { dividerGesture.current = null; }}
          onKeyDown={(event) => {
            if (event.key !== "ArrowLeft" && event.key !== "ArrowRight") return;
            event.preventDefault();
            setDivider((value) => clipSplit(value + (event.key === "ArrowLeft" ? -2 : 2)));
          }}
        />}
      </div>}
      <div className="shutter-row">
        {s.branches.length > 0 && <button
          ref={lever}
          className="shutter"
          disabled={!branch || branch.selectable === false || planning}
          data-holding={holding}
          onPointerDown={(e) => {
            if (e.button === 0) {
              e.currentTarget.setPointerCapture(e.pointerId);
              start();
            }
          }}
          onPointerUp={cancel}
          onPointerCancel={cancel}
          onLostPointerCapture={cancel}
          onKeyDown={(e) => {
            if (e.key === " " && !e.repeat) {
              e.preventDefault();
              start();
            }
          }}
          onKeyUp={cancel}
        >
          {branch?.kind === "safe_replan_or_reject" && branch.selectable ? "按住重拟" : "按住落锁"} <small>350 ms</small>
        </button>}
        {s.branches.some((item) => item.selectable !== undefined) &&
          <button type="button" onClick={() => setRequestOpen(!requestOpen)}>重新改测</button>}
        {out?.status === "COMMITTED" && !error ? <Seal key={impact} outcome={out} /> : <span
          role="status"
          key={impact}
          className={out?.status === "STALE_409" || out?.status === "REJECTED_409" ? "reject" : "decision-status"}
        >
          {error || (out?.status === "STALE_409" ? (
            <>
              409 / {out.reason}{" "}
              <strong>{out.driftedFields.join(" · ")}</strong>
            </>
          ) : (
            out?.status === "REPLANNED" ? "已提交重新规划" :
              out?.status === "REJECTED_409" ? "409 / " + out.reason : null
          ))}
        </span>}
        {out?.status === "COMMITTED" && <button type="button" className="dossier-export" onClick={onExport}>EXPORT DOSSIER · 归档卷宗</button>}
      </div>
    </section>
  );
}
