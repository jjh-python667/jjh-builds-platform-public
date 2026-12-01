import { useCallback, useEffect, useRef, useState } from "react";
import { flushSync } from "react-dom";
import {
  Aperture,
  BookOpen,
  ChevronRight,
  Command,
  Layers2,
  LockKeyhole,
  PanelLeftClose,
  ScanLine,
  SendHorizontal,
  Volume2,
  VolumeX,
} from "lucide-react";
import { GNOMON_HALLMARKS as H } from "../contracts/gnomon";
import { useEngines, useSnapshot } from "../components/gnomon/EngineContext";
import {
  FlightRecorder,
  Formula,
  Movement,
  Proof,
  Strings,
} from "../components/gnomon/Instruments";
import { ApiError, apiWithToken } from "../api";
import { LightTable } from "../components/gnomon/LightTable";
import type { DiffJump } from "../components/gnomon/LightTable";
import { findDiffFile, parseCaliperCommand, replayContext } from "../engines/caliper";
import { downloadDossier } from "../engines/dossier";

export function Atelier({ embedded = false, model }: { embedded?: boolean; model?: string }) {
  const engines = useEngines(),
    { store, audio } = engines,
    s = useSnapshot(),
    t = s.telemetry;
  const [table, showTable] = useState(false),
    [palette, showPalette] = useState(false),
    [memory, showMemory] = useState(false);
  const [backplate, showBackplate] = useState(false);
  const [jump, setJump] = useState<DiffJump>();
  const [caliper, setCaliper] = useState("");
  const [caliperError, setCaliperError] = useState("");
  const [loginError, setLoginError] = useState("");
  const [sending, setSending] = useState(false);
  const [receipt, setReceipt] = useState<{ ttft?: number; rate?: number; traceId: string }>();
  const login = useRef<HTMLDialogElement>(null);
  const [draft, setDraft] = useState(""),
    [failure, setFailure] = useState(""),
    [pulse, setPulse] = useState("");
  const root = useRef<HTMLDivElement>(null),
    crown = useRef<HTMLButtonElement>(null),
    field = useRef<HTMLInputElement>(null);
  const dialog = useRef<HTMLDialogElement>(null),
    focusBefore = useRef<HTMLElement | null>(null);
  const folio = s.layoutMode === "command_folio",
    light = table || s.selectedBranch !== null;
  const replay = s.replay;
  const historicalRoot = replay && replayContext(replay).merkleRoot;
  const canExport = s.xrayOpen || (light && s.lastCommitOutcome?.status === "COMMITTED");
  const exportDossier = () => downloadDossier(store.getState());
  const toggleBackplate = () => {
    if (store.getState().replay) return;
    showBackplate(!backplate);
  };
  useEffect(() => {
    if (!backplate || replay) return;
    let stopped = false;
    let timer: number | undefined;
    const refresh = async () => {
      await store.inspectMovement();
      if (!stopped && s.connectionStatus === "live") {
        timer = window.setTimeout(() => void refresh(), 5_000);
      }
    };
    void refresh();
    return () => {
      stopped = true;
      window.clearTimeout(timer);
    };
  }, [backplate, replay, s.connectionStatus, store]);
  useEffect(() => {
    if (s.selectedBranch && !folio) store.setLayoutMode("command_folio");
  }, [s.selectedBranch, folio, store]);
  useEffect(() => {
    if (palette) {
      focusBefore.current = document.activeElement as HTMLElement;
      dialog.current?.showModal();
      dialog.current?.querySelector<HTMLInputElement>("input")?.focus();
    } else if (dialog.current?.open) {
      dialog.current.close();
      focusBefore.current?.focus();
    }
  }, [palette]);
  useEffect(() => {
    const ms = t.egress.lastFailoverMs;
    if (!t.egress.lastFailoverAtIso || ms === null || ms >= 300) return;
    setPulse("EGRESS FAILOVER · " + ms + "ms");
    const id = setTimeout(() => setPulse(""), 1500);
    return () => clearTimeout(id);
  }, [t.egress.lastFailoverAtIso, t.egress.lastFailoverMs]);
  useEffect(() => {
    let frame = 0,
      x = -500,
      y = -500;
    const move = (e: PointerEvent) => {
      x = e.clientX;
      y = e.clientY;
      if (!frame)
        frame = requestAnimationFrame(() => {
          root.current?.style.setProperty("--gnomon-mx", x + "px");
          root.current?.style.setProperty("--gnomon-my", y + "px");
          engines.tourbillon.notifyInteraction();
          frame = 0;
        });
    };
    const unlock = () => audio.unlock();
    const sharpen = () => root.current?.style.setProperty("--device-pixel", 1 / devicePixelRatio + "px");
    sharpen();
    window.addEventListener("resize", sharpen);
    window.addEventListener("pointermove", move);
    window.addEventListener("pointerdown", unlock);
    window.addEventListener("keydown", unlock);
    return () => {
      cancelAnimationFrame(frame);
      window.removeEventListener("resize", sharpen);
      window.removeEventListener("pointermove", move);
      window.removeEventListener("pointerdown", unlock);
      window.removeEventListener("keydown", unlock);
    };
  }, [engines, audio]);
  const iris = useCallback(
    (mode: "theme" | "xray") => {
      if (mode === "xray" && store.getState().replay) return;
      const apply = () => {
        const a = store.getState();
        if (mode === "theme")
          store.setTheme(a.theme === "alabaster" ? "obsidian" : "alabaster");
        else store.setXrayOpen(!a.xrayOpen);
      };
      audio.play("iris_shift");
      if (
        !document.startViewTransition ||
        matchMedia("(prefers-reduced-motion: reduce)").matches
      ) {
        apply();
        return;
      }
      const box = crown.current!.getBoundingClientRect(),
        origin =
          box.x + box.width / 2 + "px " + (box.y + box.height / 2) + "px";
      const transition = document.startViewTransition(() => flushSync(apply));
      void transition.ready
        .then(() =>
          document.documentElement.animate(
            {
              clipPath: [
                "circle(0 at " + origin + ")",
                "circle(" +
                  Math.ceil(Math.hypot(innerWidth, innerHeight)) +
                  "px at " +
                  origin +
                  ")",
              ],
            },
            {
              duration: H.motion.irisTransitionMs,
              easing: "ease-out",
              pseudoElement: "::view-transition-new(root)",
            },
          ),
        )
        .catch(() => {});
    },
    [store, audio],
  );
  const toggleRail = () => {
    audio.play("detent");
    store.setLayoutMode(folio ? "foundry_split" : "command_folio");
  };
  const read = () => {
    if (store.getState().replay) return;
    store.setXrayOpen(false);
    store.selectBranch(null);
    showTable(false);
  };
  const openTable = () => {
    if (store.getState().replay) return;
    store.setXrayOpen(false);
    showTable(true);
    store.setLayoutMode("command_folio");
    if (!s.selectedBranch && s.branches[0])
      store.selectBranch(s.branches[0].kind);
  };
  const closeCaliper = () => {
    dialog.current?.close();
    showPalette(false);
    setCaliper("");
    setCaliperError("");
  };
  const runCaliper = async () => {
    setCaliperError("");
    const command = parseCaliperCommand(caliper);
    if (!command) {
      setCaliperError("使用 #序号、@文件、!Span，或键入 local / cloud。");
      return;
    }
    const current = store.getState();
    if (command.kind === "replay") {
      const step = [...current.walSteps].reverse().find((item) => item.seq === command.seq);
      if (!step) {
        setCaliperError("当前时间轴没有该序号。");
        return;
      }
      store.lockReplay(step);
    } else if (command.kind === "trace") {
      if (!(await store.focusTrace(command.query))) {
        setCaliperError("当前项目没有匹配的 Span。");
        return;
      }
    } else if (current.replay) {
      setCaliperError("请先归位，再切换指挥操作。");
      return;
    } else if (command.kind === "file") {
      const ranked = [...current.branches].sort((a, b) => Number(b.kind === current.selectedBranch) - Number(a.kind === current.selectedBranch));
      for (const branch of ranked) {
        const line = findDiffFile(branch.diffLines, command.query);
        if (line < 0) continue;
        openTable();
        store.selectBranch(branch.kind);
        setJump({ branch: branch.kind, line });
        closeCaliper();
        return;
      }
      setCaliperError("当前光桌没有这个文件。");
      return;
    } else if (command.kind === "sovereignty") {
      await store.toggleLocalOnly(command.local);
    }
    closeCaliper();
  };
  const keys = (e: KeyboardEvent) => {
    if (e.defaultPrevented || e.isComposing || e.repeat) return;
    const k = e.key.toLowerCase();
    if ((e.metaKey || e.ctrlKey) && e.shiftKey && k === "e" && canExport) {
      e.preventDefault();
      exportDossier();
      return;
    }
    if ((e.metaKey || e.ctrlKey) && k === "k" && (!embedded || e.shiftKey)) {
      e.preventDefault();
      if (palette) closeCaliper();
      else showPalette(true);
      return;
    }
    if (k === "escape") {
      if (sending) { store.cancelCommand(); e.preventDefault(); }
      else if (palette) closeCaliper();
      else if (replay) store.returnToPresent();
      else if (backplate) showBackplate(false);
      else if (memory) showMemory(false);
      else if (s.xrayOpen) iris("xray");
      else read();
      return;
    }
    if (
      palette || login.current?.open ||
      e.ctrlKey ||
      e.metaKey ||
      (e.target instanceof HTMLElement &&
        e.target.closest("input,textarea,[contenteditable=true]"))
    )
      return;
    if (k === "m") toggleBackplate();
    else if (k === "[") toggleRail();
    else if (k === "t") iris("theme");
    else if (k === "x") iris("xray");
    else if (light && /^[123]$/.test(k)) {
      const b = s.branches[Number(k) - 1];
      if (b) store.selectBranch(b.kind);
    }
  };
  useEffect(() => {
    window.addEventListener("keydown", keys);
    return () => window.removeEventListener("keydown", keys);
  });
  const memoryItems = [...s.memories].sort((a, b) =>
    b.validFrom.localeCompare(a.validFrom),
  );
  const edge = (
    <>
      <span>{H.edgeInscription}</span>
      <span>RELEASE / {t.releaseId}</span>
      <span>
        LEASE_GENERATION / {t.leaseGeneration}　 RTT / {t.egress.rttMs} ms
      </span>
    </>
  );
  const send = async (raw: string, local?: boolean) => {
    const prompt = raw.trim();
    if (!prompt || sending) return;
    if (prompt === "/clear") { setDraft(""); setFailure(""); setReceipt(undefined); store.clearCommandHistory(); return; }
    if (prompt === "/local" || prompt === "/route") {
      try {
        await store.toggleLocalOnly(prompt === "/local" || t.sovereignty === "cloud");
        setDraft("");
        setFailure("");
      } catch { setFailure("路由切换失败"); }
      return;
    }
    setSending(true);
    setFailure("");
    setReceipt(undefined);
    setDraft("");
    try {
      await store.submitCommand(prompt, { model, local, onReceipt: setReceipt });
    } catch (error) {
      setDraft(current => current || prompt);
      if (error instanceof ApiError && error.status === 401 && !login.current?.open) login.current?.showModal();
      setFailure(error instanceof DOMException && error.name === "AbortError" ? "指令已中断" :
        error instanceof ApiError ? error.message : "指令未送达，请检查连接后重试。");
    } finally {
      setSending(false);
    }
  };
  return (
    <div ref={root} data-theme={s.theme} className={"atelier" + (embedded ? " apex-atelier" : "")}>
      {!embedded && <><svg className="paper-grain" aria-hidden="true" focusable="false">
        <defs>
          <filter id="grain" x="0" y="0" width="100%" height="100%">
            <feTurbulence
              type="fractalNoise"
              baseFrequency=".85"
              numOctaves="3"
              stitchTiles="stitch"
            />
          </filter>
          <pattern
            id="grain-tile"
            width="128"
            height="128"
            patternUnits="userSpaceOnUse"
          >
            <rect width="128" height="128" filter="url(#grain)" />
          </pattern>
        </defs>
        <rect width="100%" height="100%" fill="url(#grain-tile)" />
      </svg>
      <div className="edges">
        <div>{edge}</div>
        <div className="loupe" aria-hidden>
          {edge}
        </div>
      </div>
      <div className="ruler" /></>}
      <main className={"frame " + (folio ? "folio" : "")}>
        {!embedded && <aside className="rail">
          <div className="rail-inner">
            <div className="identity">
              <svg viewBox="0 0 44 44" width="46" height="46" aria-hidden>
                <path
                  d="M3 36 24 4v32H3Zm10-5 7-11v11Zm14 5h14L27 15Z"
                  fill="currentColor"
                />
              </svg>
              <div>
                <strong>GNOMON</strong>
                <small>APEX / CAL.01</small>
              </div>
            </div>
            <small className="index-title">工作索引　/　INDEX</small>
            <nav>
              {[
                [BookOpen, "指挥纸", "I", read, !s.xrayOpen && !light],
                [Layers2, "三联光桌", "II", openTable, !s.xrayOpen && light],
                [ScanLine, "因果背透", "III", () => iris("xray"), s.xrayOpen],
              ].map(([Icon, label, n, act, active]) => {
                const Glyph = Icon as typeof BookOpen;
                return (
                  <button
                    key={String(n)}
                    aria-current={active ? "page" : undefined}
                    onClick={act as () => void}
                  >
                    <Glyph />
                    {String(label)}
                    <em>{String(n)}</em>
                  </button>
                );
              })}
            </nav>
            <div className="rail-bottom">
              <small>
                ATELIER /{" "}
                {
                  {
                    live: "已连接",
                    auth_required: "待连接操作员",
                    reconnecting: "重连中",
                    offline_local: "离线",
                  }[s.connectionStatus]
                }
              </small>
              <button
                className="bookmark"
                onFocus={() => showMemory(true)}
                onMouseEnter={() => showMemory(true)}
                onClick={() => showMemory(true)}
              >
                MEMORY.md <ChevronRight />
                <span>{memoryItems[0]?.summary}</span>
              </button>
            </div>
          </div>
          <button
            className="pin"
            aria-label="折叠或展开索引"
            onClick={toggleRail}
          >
            <PanelLeftClose />
          </button>
        </aside>}
        {memory && (
          <section
            className="memory-sheet"
            onMouseLeave={() => showMemory(false)}
          >
            <button onClick={() => showMemory(false)}>收起 ×</button>
            <h3>MEMORY.md</h3>
            {!memoryItems.length && <p>当前项目暂无记忆。</p>}
            {memoryItems.map((m) => (
              <article key={m.id}>
                <small>
                  生效 {m.validFrom} — {m.validTo ?? "至今"} /{" "}
                  {m.supersededBy ? "superseded → " + m.supersededBy : "有效"}
                </small>
                {m.transactionFrom && <small className="transaction-time">
                  入库 {m.transactionFrom} — {m.transactionTo ?? "至今"}
                </small>}
                <p>{m.summary}</p>
              </article>
            ))}
          </section>
        )}
        <section className="workspace">
          {embedded && !replay ? <header className="apex-instrument-tools">
            <button type="button" onClick={read} aria-pressed={!light && !s.xrayOpen}>指挥纸</button>
            <button type="button" onClick={openTable} aria-pressed={light}>三联光桌</button>
            <button type="button" onClick={() => iris("xray")} aria-pressed={s.xrayOpen}>因果背透</button>
            <button type="button" onClick={() => showMemory(!memory)} aria-expanded={memory}>MEMORY.md</button>
          </header> : <header>
            <button
              ref={crown}
              className="crown"
              title="切换材质 T"
              onClick={() => iris("theme")}
            >
              <Aperture /> 圭表
            </button>
            <button
              className="route"
              disabled={Boolean(replay)}
              onClick={() =>
                void store
                  .toggleLocalOnly(t.sovereignty === "cloud")
                  .catch(() => setFailure("路由切换失败"))
              }
            >
              {t.sovereignty === "cloud" ? "云端" : "local_only"} ⇄
            </button>
            <small className="endpoint">
              {t.egress.transportFaultFrozen
                ? "FROZEN"
                : t.egress.activeEndpoint}{" "}
              / {t.egress.rttMs} ms
            </small>
            {replay && <div className="chronos-cursor" role="status">
              <strong>WAL #{replay.step.seq}</strong>
              <span title={replay.step.idempotencyKey ?? undefined}>KEY / {replay.step.idempotencyKey ?? "未记录"}</span>
              <span title={historicalRoot}>MERKLE / {historicalRoot?.slice(0, 12) ?? "未记录"}</span>
              <button type="button" className="chronos-return" onClick={store.returnToPresent}>RETURN TO PRESENT · 归位</button>
            </div>}
            <div className="tools">
              <button title="连接操作员" onClick={() => login.current?.showModal()}>
                <LockKeyhole />
              </button>
              <button title="因果背透 X" onClick={() => iris("xray")}>
                <ScanLine />
              </button>
              <button title="切换静音" onClick={() => store.setMuted(!s.muted)}>
                {s.muted ? <VolumeX /> : <Volume2 />}
              </button>
              <button title="命令面板 Ctrl K" onClick={() => showPalette(true)}>
                <Command />
              </button>
            </div>
          </header>}
          <div className="paper">
            <div className="mast">
              <div>
                <small>GNOMON ATELIER　/　CAL.01</small>
                <h1>
                  {s.xrayOpen ? "透视剖面" : light ? "分支校勘" : "指挥纸"}
                  <i> / </i>
                  <em>
                    {s.xrayOpen ? "Section" : light ? "Épreuves" : "Folio"}
                  </em>
                </h1>
                <small className="subtitle">
                  工作室手稿　·　{folio ? "COMMAND FOLIO" : "FOUNDRY SPLIT"}
                </small>
              </div>
              <Movement theme={s.theme} expanded={backplate && !replay} toggle={toggleBackplate} />
            </div>
            <div className="task-bar" data-active={t.isTaskActive}>
              {t.isTaskActive && (
                <small>
                  WAL / {String(t.walSeq).padStart(8, "0")}　 Z3 /{" "}
                  {t.z3LastStatus}
                </small>
              )}
            </div>
            {pulse && <output className="pulse">{pulse}</output>}
            {s.xrayOpen && (replay || !s.formalBlock) ? (
              <div className="xray-content">
                <button type="button" className="dossier-export" onClick={exportDossier}>EXPORT DOSSIER · 归档卷宗</button>
                <FlightRecorder />
              </div>
            ) : s.formalBlock ? (
              <Proof />
            ) : light ? (
              <LightTable jump={jump} onExport={exportDossier} />
            ) : (
              <div className="reading">
                {s.activeSessionMessages.length
                  ? s.activeSessionMessages.map((m) => (
                      <article key={m.id}>
                        <small>{m.role}</small>
                        <p>{m.content}</p>
                      </article>
                    ))
                  : !draft && (
                      <div className="meditation">
                        <div className="engrave" aria-hidden="true">
                          圭表
                        </div>
                        <blockquote>{H.motto}</blockquote>
                        {!embedded && <Formula />}
                      </div>
                    )}
              </div>
            )}
            {!light && !s.xrayOpen && !s.formalBlock && (
              <form className="command-input" onSubmit={e => { e.preventDefault(); void send(draft); }}>
                <label htmlFor="prompt">
                  指令 <small>/ INPUT</small>
                </label>
                <input
                  id="prompt"
                  ref={field}
                  value={draft}
                  onChange={(e) => setDraft(e.target.value)}
                  placeholder="在此写下指令…"
                />
                <button aria-label="提交指令" disabled={sending}>
                  <SendHorizontal />
                </button>
              </form>
            )}
            <div className={embedded ? "apex-command-footer" : undefined}>
            {embedded && draft.startsWith("/") && !draft.includes(" ") && <div className="apex-slash">
              {["/local", "/route", "/clear"].filter(command => command.startsWith(draft)).map(command =>
                <button type="button" key={command} onClick={() => void send(command)}>{command}</button>)}
            </div>}
            {sending && <button type="button" onClick={store.cancelCommand}>中断 <kbd>Esc</kbd></button>}
            {failure && <div className="apex-command-status"><output role="status">{failure}</output>
              <button type="button" onClick={() => void send(draft)} disabled={!draft.trim() || sending}>重试</button>
              <button type="button" onClick={() => void send(draft, true)} disabled={!draft.trim() || sending}>本机重试</button>
            </div>}
            {receipt && <output className="apex-stream-receipt" aria-label="流式回执">
              <span>{receipt.ttft == null ? "等待首字" : `TTFT ${Math.round(receipt.ttft)} ms`}</span>
              <span>{receipt.rate != null && `${receipt.rate.toFixed(1)} tok/s`}</span>
              <code>{receipt.traceId}</code>
            </output>}
            </div>
          </div>
          <Strings />
        </section>
      </main>
      <dialog ref={login} aria-label="连接操作员">
        <form onSubmit={async (event) => {
          event.preventDefault();
          const form = event.currentTarget;
          const token = String(new FormData(form).get("token")).trim();
          setLoginError("");
          try {
            const identity = await apiWithToken(token)<{ subject_id: string }>("/v2/me");
            if (identity.subject_id !== "operator") throw new Error();
            sessionStorage.setItem("studio_token", token);
            form.reset();
            login.current?.close();
            setFailure("");
            store.connect();
          } catch {
            setLoginError("无法验证操作员凭据。");
          }
        }}>
          <h2>连接操作员</h2>
          <label>操作员凭据 <input name="token" type="password" autoComplete="current-password" required /></label>
          <button>连接</button>
          <button type="button" onClick={() => login.current?.close()}>取消</button>
          {loginError && <output role="status">{loginError}</output>}
        </form>
      </dialog>
      <dialog
        ref={dialog}
        role="dialog"
        aria-label="全局命令"
        className="caliper-palette"
        onCancel={(event) => { event.preventDefault(); closeCaliper(); }}
      >
        <small>CALIPER / 游标指挥盘</small>
        <h2>游标指挥盘</h2>
        <form className="caliper-form" onSubmit={(event) => { event.preventDefault(); void runCaliper(); }}>
          <label htmlFor="caliper-input">前缀或主权</label>
          <input id="caliper-input" value={caliper} autoComplete="off" spellCheck={false}
            onChange={(event) => { setCaliper(event.target.value); setCaliperError(""); }}
            placeholder="#seq　 @file　 !trace　 local / cloud" />
          <small className="caliper-hint"># 序号 · @ 文件 · ! Span</small>
          <button type="submit" disabled={!caliper.trim()}>执行 <kbd>Enter</kbd></button>
          {caliperError && <output role="status">{caliperError}</output>}
        </form>
        {[
          [read, "指挥纸", "Esc"],
          [openTable, "三联光桌", "1–3"],
          [toggleRail, "切换索引", "["],
          [() => iris("xray"), "因果背透", "X"],
          [() => iris("theme"), "切换材质", "T"],
        ].map(([fn, label, key]) => (
          <button
            key={String(key)}
            onClick={() => {
              closeCaliper();
              (fn as () => void)();
            }}
          >
            {String(label)}
            <kbd>{String(key)}</kbd>
          </button>
        ))}
        <a href="?diagnostics">诊断与服役记录</a>
        <a href="/?studio=workbench">Studio 工作台</a>
        <button onClick={closeCaliper}>关闭</button>
      </dialog>
    </div>
  );
}
