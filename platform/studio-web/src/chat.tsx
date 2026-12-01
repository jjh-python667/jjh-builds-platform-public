import {
  ArrowDown, ArrowLeftRight, AtSign, ChevronDown, FileText, Minus,
  Plus, Send, Slash, Sparkles, Square, Wand2,
} from "lucide-react";
import { useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";
import type { FormEvent, KeyboardEvent } from "react";
import { ArtifactCard, CopyButton, ReplyBody, replyArtifact } from "./artifact";
import { messageFor } from "./api";
import type { Api, ChatEvent, PrewarmReceipt } from "./api";
import { Button, Choice } from "./ui";
import type { Agent, Engine, Message, Provider } from "./types";
import { presets, useStudio } from "./workbench";
import type { Preset, ProvenanceMeta, SourceRef } from "./workbench";

export const providerName: Record<Provider, string> = { deepseek: "DeepSeek", openai: "OpenAI", ollama: "Ollama", codex: "Codex CLI" };

type Turn = {
  id: string;
  turnId?: string;
  privacy?: "standard" | "local_only";
  sourceRefs?: SourceRef[];
  agentId: string;
  prompt: string;
  answer: string;
  model: string;
  provider?: Provider;
  status: "active" | "done" | "stopped" | "failed";
  activities: string[];
  liveStage: string;
  note: string;
  switched?: boolean;
  elapsed: number;
};

type Run = { controller: AbortController; id: string; started: number };
type Mention =
  | { kind: "auto"; label: string }
  | { kind: "agent"; id: string; provider: Provider; label: string }
  | { kind: "engine"; engine: Engine; label: string };
type Shortcut = { id: string; label: string; description?: string; prewarmTarget?: string; run: () => void };
type Selection = { text: string; x: number; y: number; turn: string };

const describeTime = (elapsed: number) => (Math.max(0, elapsed) / 1000).toFixed(1) + " 秒";

export function Chat({ api, agent, agents, availability, compact, codexReady = false, onCreateAgent }: {
  api: Api; agent?: Agent; agents: Agent[]; availability?: string; compact?: boolean; codexReady?: boolean; onCreateAgent: () => void;
}) {
  const studio = useStudio();
  const [turns, setTurns] = useState<Turn[]>([]);
  const [input, setInput] = useState("");
  const [pending, setPending] = useState(false);
  const [selection, setSelection] = useState<Selection>();
  const [away, setAway] = useState(false);
  const [caret, setCaret] = useState(0);
  const [suggestion, setSuggestion] = useState(0);
  const [dismissed, setDismissed] = useState(false);
  const [mention, setMention] = useState<Mention>();
  const [hint, setHint] = useState("");
  const scroll = useRef<HTMLDivElement>(null);
  const textArea = useRef<HTMLTextAreaElement>(null);
  const request = useRef<Run | null>(null);
  const stick = useRef(true);
  const userDetached = useRef(false);
  const lastTop = useRef(0);
  const options = useRef<HTMLDivElement>(null);
  const prewarmStamp = useRef<Record<string, number>>({});
  const pendingTurn = turns.at(-1);
  const command = !dismissed && !pending ? /(?:^|\s)([\/@])([^\s/@]*)$/.exec(input.slice(0, caret)) : null;

  const isAutoMode = studio.agentId === "auto" || !agent;

  const firePrewarm = useCallback((target: string, model = "") => {
    const key = target + ":" + model;
    const now = performance.now();
    const prev = prewarmStamp.current[key];
    // Never suppress the initial prewarm during the first 15s after page load!
    if (prev !== undefined && now - prev < 15000) return;
    prewarmStamp.current[key] = now;
    void api<PrewarmReceipt>("/api/studio/prewarm", {
      method: "POST",
      body: model ? { target, model } : { target },
    }).catch(() => {});
  }, [api]);

  // Speculative pre-warming when user enters '/' or '@' command mode
  useEffect(() => {
    if (!command) return;
    if (command[1] === "/") {
      firePrewarm("auto");
    } else if (command[1] === "@") {
      const q = command[2].toLowerCase();
      if (q.startsWith("ol")) firePrewarm("ollama");
      else if (q.startsWith("de")) firePrewarm("deepseek");
      else if (q.startsWith("op")) firePrewarm("openai");
      else if (q.startsWith("co")) firePrewarm("codex");
      else if (q.startsWith("an")) firePrewarm("antigravity");
      else firePrewarm("auto");
    }
  }, [command?.[1], command?.[2], firePrewarm]);

  const { setBusy } = studio;
  const stop = useCallback((show = true) => {
    const running = request.current;
    if (!running) return;
    request.current = null;
    running.controller.abort();
    setBusy(false);
    void api("/api/studio/chat/cancel", { method: "POST", body: { run_id: running.id } }).catch(() => {});
    if (show) {
      setPending(false);
      setTurns(items => items.map(item => item.id === running.id
        ? { ...item, status: "stopped", elapsed: performance.now() - running.started, note: "已停止生成" } : item));
    }
  }, [api, setBusy]);

  const stopRef = useRef(stop);
  stopRef.current = stop;
  useEffect(() => () => stopRef.current(false), []);
  useEffect(() => {
    const escape = (event: globalThis.KeyboardEvent) => {
      if (event.key === "Escape" && request.current && !document.querySelector('[role="dialog"]')) {
        event.preventDefault();
        stop();
      }
    };
    document.addEventListener("keydown", escape);
    return () => document.removeEventListener("keydown", escape);
  }, [stop]);

  useLayoutEffect(() => {
    const area = scroll.current;
    if (!area || !stick.current || userDetached.current) return;
    area.scrollTop = area.scrollHeight;
    lastTop.current = area.scrollTop;
  }, [turns, pending]);

  function followBottom() {
    userDetached.current = false;
    stick.current = true;
    setAway(false);
    scroll.current?.scrollTo({
      top: scroll.current.scrollHeight,
      behavior: matchMedia("(prefers-reduced-motion: reduce)").matches ? "instant" : "smooth",
    });
  }

  function checkScroll() {
    const area = scroll.current;
    if (!area) return;
    const distance = area.scrollHeight - area.clientHeight - area.scrollTop;
    const scrolledUp = area.scrollTop < lastTop.current - 1;
    const scrolledDown = area.scrollTop > lastTop.current + 1;

    if (scrolledUp) {
      // Preserve even a short upward scroll lock intent — never yank back to bottom!
      userDetached.current = true;
      stick.current = false;
      setAway(true);
    } else if (userDetached.current) {
      // Only re-attach when the user intentionally scrolls downward all the way to the true bottom.
      if (scrolledDown && distance <= 4) {
        userDetached.current = false;
        stick.current = true;
        setAway(false);
      }
    } else if (distance <= 4) {
      stick.current = true;
      setAway(false);
    }
    lastTop.current = area.scrollTop;
    if (selection) captureSelection();
  }

  function handleWheel(deltaY: number) {
    if (deltaY < 0) {
      const area = scroll.current;
      if (area && area.scrollHeight > area.clientHeight + 2) {
        userDetached.current = true;
        stick.current = false;
        setAway(true);
      }
    }
  }

  function captureSelection() {
    const current = document.getSelection();
    if (!current || current.isCollapsed || !current.rangeCount) { setSelection(undefined); return; }
    const range = current.getRangeAt(0);
    const parent = range.commonAncestorContainer instanceof Element
      ? range.commonAncestorContainer : range.commonAncestorContainer.parentElement;
    const reply = parent?.closest<HTMLElement>("[data-reply]");
    const content = current.toString().trim();
    if (!reply || !scroll.current?.contains(reply) || !content) { setSelection(undefined); return; }
    const rect = range.getBoundingClientRect();
    const viewport = scroll.current.getBoundingClientRect();
    if (rect.bottom < viewport.top || rect.top > viewport.bottom) { setSelection(undefined); return; }
    const top = Math.max(rect.top, viewport.top);
    const y = top > 58 ? top - 44 : Math.min(rect.bottom, viewport.bottom) + 8;
    setSelection({
      text: content,
      x: Math.min(Math.max(12, rect.left), Math.max(12, innerWidth - 320)),
      y: Math.max(8, Math.min(y, innerHeight - 46)),
      turn: reply.dataset.reply || "",
    });
  }

  useEffect(() => {
    const dismiss = (event: PointerEvent) => {
      if (!(event.target instanceof Element) || !event.target.closest(".selection-actions, [data-reply]")) setSelection(undefined);
    };
    window.addEventListener("pointerdown", dismiss);
    return () => window.removeEventListener("pointerdown", dismiss);
  }, []);

  const execute: Mention[] = [
    { kind: "engine", engine: "codex", label: "Codex 接力" },
    { kind: "engine", engine: "antigravity", label: "反重力" },
  ];
  const modelMentions: Mention[] = (Object.entries(providerName) as [Provider, string][]).flatMap<Mention>(([provider, label]) => {
    if (provider === "codex") {
      return codexReady ? [{ kind: "agent", id: "codex", provider: "codex", label: "Codex CLI" }] : [];
    }
    const target = agents.find(row => row.provider === provider);
    return target ? [{ kind: "agent", id: target.id, provider, label }] : [];
  });

  const shortcuts: Shortcut[] = command?.[1] === "/"
    ? Object.entries(presets).map(([id, label]) => ({
        id,
        label,
        description: id === "developer" ? "代码与实施" : id === "planner" ? "拆解与架构" : id === "reviewer" ? "缺陷与风险" : "精简与润色",
        run: () => studio.selectPreset(id as Preset),
      }))
    : [
        { id: "auto", label: "智能调度", description: "后台自动择优匹配", prewarmTarget: "auto", run: () => setMention({ kind: "auto", label: "智能调度" }) },
        ...modelMentions.map(item => ({
          id: item.kind === "agent" ? item.provider + " " + item.id : item.label,
          label: item.label,
          description: "本次点名直连",
          prewarmTarget: item.kind === "agent" ? item.provider : "auto",
          run: () => {
            if (item.kind === "agent") firePrewarm(item.provider);
            setMention(item);
          },
        })),
        ...execute.map(item => ({
          id: item.kind === "engine" ? item.engine : item.label,
          label: item.label,
          description: "转为双脑接力执行",
          prewarmTarget: item.kind === "engine" ? item.engine : "codex",
          run: () => setMention(item),
        })),
      ];

  const query = command?.[2].toLowerCase() || "";
  const visible = command ? shortcuts.filter(item => (item.id + " " + item.label + " " + (item.description || "")).toLowerCase().includes(query)) : [];
  const highlighted = Math.min(suggestion, Math.max(0, visible.length - 1));
  useEffect(() => {
    options.current?.children[highlighted]?.scrollIntoView({ block: "nearest" });
  }, [highlighted, query]);

  function pick(item: Shortcut) {
    if (!command) return;
    const start = caret - command[2].length - 1;
    const after = input.slice(caret);
    setInput(input.slice(0, start) + after);
    setCaret(start);
    setDismissed(true);
    item.run();
    window.requestAnimationFrame(() => {
      textArea.current?.focus();
      textArea.current?.setSelectionRange(start, start);
    });
  }

  function typeShortcut(marker: string) {
    const text = input.trimEnd();
    const next = (text ? text + " " : "") + marker;
    setInput(next);
    setCaret(next.length);
    setDismissed(false);
    setSuggestion(0);
    requestAnimationFrame(() => {
      textArea.current?.focus();
      textArea.current?.setSelectionRange(next.length, next.length);
    });
  }

  async function send(raw = input, selected = mention, historyAllowed = true, provenance?: ProvenanceMeta) {
    if (request.current) return;
    let prompt = raw.trim();
    const prefix = /^@(auto|deepseek|ollama|openai|codex|antigravity)(?:\s+|$)/i.exec(prompt);
    if (prefix && !selected) {
      const engine = prefix[1].toLowerCase();
      if (engine === "antigravity") {
        studio.prepareRelay(engine, prompt.slice(prefix[0].length), provenance);
        return;
      }
      if (engine === "codex") {
        if (codexReady) {
          selected = { kind: "agent", id: "codex", provider: "codex", label: "Codex CLI" };
        } else {
          studio.prepareRelay("codex", prompt.slice(prefix[0].length), provenance);
          return;
        }
      } else if (engine === "auto") {
        selected = { kind: "auto", label: "智能调度" };
      } else {
        const candidate = agents.find(row => row.provider === engine);
        if (candidate) {
          selected = { kind: "agent", id: candidate.id, provider: candidate.provider, label: providerName[candidate.provider] };
        } else {
          setInput(raw);
          setMention(undefined);
          setHint("尚未在 Agent 中心保存 " + providerName[engine as Provider] + "，可直接不加 @ 由智能调度接管。");
          return;
        }
      }
      prompt = prompt.slice(prefix[0].length).trim();
    }
    if (selected?.kind === "engine") {
      studio.prepareRelay(selected.engine, prompt, provenance);
      return;
    }
    if (!prompt) return;

    const targetAgent = selected?.kind === "agent"
      ? (selected.id === "codex"
          ? { id: "codex", name: "Codex CLI", provider: "codex" as Provider, model: "codex-cli", instructions: "", updated_at: "" }
          : agents.find(row => row.id === selected.id))
      : selected?.kind === "auto"
        ? undefined
        : isAutoMode ? undefined : agent;

    const targetAgentId = targetAgent ? targetAgent.id : "auto";
    const requestAllowCloud = targetAgentId === "auto" ? true : studio.allowCloud;

    const priorTurns = historyAllowed && !selected
      ? turns
          .filter(row => (targetAgentId === "auto" || row.agentId === targetAgentId) && row.status === "done")
          .slice(-14)
      : [];
    const history: Message[] = priorTurns.flatMap(row => [
      { role: "user" as const, content: row.prompt, ...(row.turnId ? { turn_id: row.turnId } : {}) },
      { role: "assistant" as const, content: row.answer, ...(row.turnId ? { turn_id: row.turnId } : {}) },
    ]);
    history.push({ role: "user", content: prompt });
    while (history.length > 1 && history.reduce((sum, item) => sum + item.content.length, 0) > 34000) history.splice(0, 2);

    const inheritedRefs: SourceRef[] = [];
    const seenRefs = new Set<string>();
    const addRef = (ref: SourceRef) => {
      const k = `${ref.kind}:${ref.id}:${ref.revision ?? ""}`;
      if (!seenRefs.has(k)) {
        seenRefs.add(k);
        inheritedRefs.push(ref);
      }
    };
    for (const row of priorTurns) {
      if (row.turnId) addRef({ kind: "turn", id: row.turnId });
    }
    for (const ref of provenance?.sourceRefs || []) {
      addRef(ref);
    }
    const stickyPrivacy: "standard" | "local_only" =
      provenance?.privacy === "local_only" || priorTurns.some(row => row.privacy === "local_only")
        ? "local_only"
        : "standard";

    const running = { id: crypto.randomUUID().replaceAll("-", ""), controller: new AbortController(), started: performance.now() };
    request.current = running;
    userDetached.current = false;
    stick.current = true;
    setAway(false);
    setHint("");
    setPending(true);
    studio.setBusy(true);
    setSelection(undefined);
    setDismissed(true);
    setInput("");
    setMention(undefined);
    setTurns(rows => [...rows, {
      id: running.id,
      privacy: stickyPrivacy,
      sourceRefs: inheritedRefs,
      agentId: targetAgentId,
      prompt,
      answer: "",
      model: targetAgent?.model || "",
      provider: targetAgent?.provider,
      status: "active",
      activities: [targetAgentId === "auto" ? "正在理解意图并匹配合适模型" : "正在连接所选模型"],
      liveStage: targetAgentId === "auto" ? "正在匹配引擎" : "思考中",
      note: "",
      switched: false,
      elapsed: 0,
    }]);

    let hasAnswer = false;
    function apply(event: ChatEvent) {
      if (request.current !== running) return;
      if (event.type === "delta") hasAnswer = true;
      setTurns(rows => rows.map(row => {
        if (row.id !== running.id) return row;
        if (event.type === "activity") {
          const text = event.activity === "thinking" ? "深度思考中" : "已按纯文本模式整理回复";
          return { ...row, elapsed: event.elapsed_ms, liveStage: event.activity === "thinking" ? "深度思考中" : "整理回复中",
            activities: [...row.activities, text] };
        }
        if (event.type === "fallback") {
          // Do not display completion footer until terminal done event arrives!
          return { ...row, answer: "", provider: event.provider, elapsed: event.elapsed_ms,
            switched: true,
            liveStage: "正在切换至 " + providerName[event.provider],
            activities: [...row.activities, "主线路响应较慢，已无缝切换至 " + providerName[event.provider]] };
        }
        if (event.type === "continuity") {
          // Show active resuming stage; only mark "已无缝接续完成" once terminal done confirms success!
          return { ...row, provider: event.provider, model: event.model, elapsed: event.elapsed_ms,
            liveStage: "正在无缝续写",
            activities: [...row.activities, "传输短暂波动，正由 " + providerName[event.provider] + " 接续输出"] };
        }
        if (event.type === "done") {
          const finalNote = event.continued
            ? "已无缝接续完成"
            : row.switched
              ? "已切换备用线路"
              : row.note;
          return {
            ...row,
            status: "done",
            turnId: event.turn_id || row.turnId,
            privacy: event.privacy === "local_only" || row.privacy === "local_only" ? "local_only" : "standard",
            model: event.model,
            provider: event.provider,
            elapsed: event.elapsed_ms,
            note: finalNote,
          };
        }
        if (event.type === "delta") {
          return { ...row, answer: row.answer + event.text, liveStage: "生成回复中" };
        }
        return row;
      }));
      if (event.type === "fallback") hasAnswer = false;
    }

    try {
      await api.stream({
        agent_id: targetAgentId,
        messages: history,
        run_id: running.id,
        preset: studio.preset,
        allow_cloud: requestAllowCloud,
        workspace_id: "default",
        privacy: stickyPrivacy,
        source_refs: inheritedRefs,
      }, running.controller.signal, apply);
    } catch (reason) {
      if (request.current === running) {
        setTurns(rows => rows.map(row => row.id === running.id
          ? { ...row, status: "failed", elapsed: performance.now() - running.started, note: messageFor(reason) } : row));
        if (!hasAnswer) setInput(prompt);
      }
    } finally {
      if (request.current === running) {
        request.current = null;
        setPending(false);
        studio.setBusy(false);
      }
    }
  }

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    void send();
  }

  function shortcutKeys(event: KeyboardEvent<HTMLTextAreaElement>) {
    if (event.nativeEvent.isComposing) return;
    if (event.key === "Enter" && (event.ctrlKey || event.metaKey)) { event.preventDefault(); void send(); return; }
    if (!visible.length) return;
    if (event.key === "ArrowDown" || event.key === "ArrowUp") {
      event.preventDefault();
      setSuggestion((highlighted + (event.key === "ArrowDown" ? 1 : -1) + visible.length) % visible.length);
    } else if (event.key === "Enter" && !event.shiftKey) {
      event.preventDefault(); pick(visible[highlighted]);
    } else if (event.key === "Escape") {
      event.preventDefault(); setDismissed(true);
    }
  }

  function refine(kind: "explain" | "shorten" | "refactor" | "relay") {
    if (!selection) return;
    const picked = selection;
    setSelection(undefined);
    window.getSelection()?.removeAllRanges();
    const source = turns.find(turn => turn.id === picked.turn);
    const derivedProvenance: ProvenanceMeta = {
      privacy: source?.privacy,
      sourceRefs: source?.turnId ? [{ kind: "turn", id: source.turnId }] : source?.sourceRefs,
    };
    if (kind === "relay") { studio.prepareRelay("codex", picked.text, derivedProvenance); return; }
    const task = kind === "explain"
      ? "请简洁清晰地解释以下选中片段的核心意图与关键逻辑"
      : kind === "shorten"
        ? "请精简改写以下选中片段，保留所有关键事实与约束"
        : "请重构优化以下选中片段的结构与可读性，保持语义与接口兼容";
    const target = source && agents.find(item => item.id === source.agentId);
    void send(
      task + "：\n\n" + picked.text.slice(0, 3600),
      target ? { kind: "agent", id: target.id, provider: target.provider, label: target.name } : undefined,
      false,
      derivedProvenance,
    );
  }

  const modelChoices = [
    { value: "auto", label: "智能调度" },
    ...agents.map(row => ({ value: row.id, label: row.name })),
  ];

  return <div className="zen-chat-shell">
    <div className="chat-strip">
      <div className="chat-model-pill">
        <Choice
          label="切换对话模型"
          value={isAutoMode ? "auto" : agent!.id}
          options={modelChoices}
          disabled={pending}
          onChange={studio.selectAgent}
        />
        <span className="chat-model-sub">
          {isAutoMode ? "按任务自动匹配本机与云端" : `${providerName[agent!.provider]} · ${agent!.model}`}
        </span>
      </div>
      <div className="chat-strip-actions">
        {compact && <Button tone="quiet" onClick={onCreateAgent}><Plus size={14} />自定义 Agent</Button>}
        {turns.length > 0 && <Button tone="quiet" onClick={studio.newConversation}>新会话</Button>}
      </div>
    </div>

    <div className="conversation-content">
      <div
        className="chat-scroll"
        ref={scroll}
        onScroll={checkScroll}
        onWheel={event => handleWheel(event.deltaY)}
        onMouseUp={captureSelection}
        onKeyUp={captureSelection}
        aria-label="对话内容"
        tabIndex={0}
        role="region"
      >
        {!turns.length && <div className="chat-welcome">
          <div className="welcome-mark"><Sparkles size={22} strokeWidth={1.7} /></div>
          <h2>专注当下，复杂交由后台</h2>
          <p>直接提问自动匹配最优引擎；输入 <code>/</code> 切换角色，输入 <code>@</code> 指定引擎或双脑协作。</p>
          <div className="starter-actions">
            {Object.entries(presets).map(([key, label]) => (
              <button
                type="button"
                key={key}
                className={"starter-chip" + (studio.preset === key ? " active" : "")}
                onClick={() => {
                  studio.selectPreset(studio.preset === key ? "" : key as Preset);
                  firePrewarm("auto");
                  textArea.current?.focus();
                }}
              >
                {label}
              </button>
            ))}
          </div>
        </div>}

        {turns.map(row => {
          const turnProvenance: ProvenanceMeta = {
            privacy: row.privacy,
            sourceRefs: row.turnId ? [{ kind: "turn", id: row.turnId }] : row.sourceRefs,
          };
          const artifact = row.status !== "active" ? replyArtifact(row.answer, row.id, turnProvenance) : undefined;
          return <article className="chat-turn" key={row.id}>
            <div className="message message-user"><p>{row.prompt}</p></div>
            <div className="assistant-message">
              <details className={"activity-capsule" + (row.status === "active" ? " breathing" : "")}>
                <summary>
                  <span className={"capsule-dot " + row.status} />
                  <span>
                    {row.status === "active" ? row.liveStage
                      : row.status === "done" ? "已完成"
                      : row.status === "stopped" ? "已停止"
                      : "暂未完成"}
                  </span>
                  {row.elapsed > 0 && <span className="capsule-time">{describeTime(row.elapsed)}</span>}
                  <ChevronDown size={13} className="capsule-chevron" />
                </summary>
                <div className="capsule-details">
                  {row.activities.map((activity, index) => <p key={index}>{activity}</p>)}
                </div>
              </details>

              {row.answer ? (
                <div data-reply={row.id}><ReplyBody text={row.answer} provenance={turnProvenance} /></div>
              ) : row.status === "active" ? (
                <div className="stream-placeholder" aria-live="polite"><span /><span /><span /></div>
              ) : null}

              {artifact && <ArtifactCard artifact={artifact} />}

              <footer className="reply-foot" role="status">
                {!!row.answer && <CopyButton text={row.answer} label="复制整段回复" />}
                {row.status === "done" && row.provider && (
                  <span className="reply-meta">{providerName[row.provider]} · {row.model}</span>
                )}
                {row.note && <span className="reply-note">{row.note}</span>}
                {row.status === "failed" && (
                  <button type="button" className="reply-retry" onClick={() => { setInput(row.prompt); textArea.current?.focus(); }}>
                    重试
                  </button>
                )}
              </footer>
            </div>
          </article>;
        })}
      </div>

      {away && <button type="button" className="back-bottom" aria-label="回到底部" title="回到底部" onClick={followBottom}>
        <ArrowDown size={16} />
      </button>}
    </div>

    {selection && <div className="selection-actions" aria-label="划词操作"
      style={{ left: selection.x, top: selection.y }} onMouseDown={event => event.preventDefault()}>
      <Button tone="quiet" disabled={pending} onClick={() => refine("explain")}><FileText size={14} />解释</Button>
      <Button tone="quiet" disabled={pending} onClick={() => refine("shorten")}><Minus size={14} />精简</Button>
      <Button tone="quiet" disabled={pending} onClick={() => refine("refactor")}><Wand2 size={14} />重构</Button>
      <Button tone="quiet" disabled={pending} onClick={() => refine("relay")}><ArrowLeftRight size={14} />转交执行</Button>
    </div>}

    <form className="composer" onSubmit={submit}>
      {hint && <small className="composer-note" role="status">{hint}</small>}
      {availability && !isAutoMode && !pending && !pendingTurn?.note && (
        <small className="composer-note">{availability}</small>
      )}
      {visible.length > 0 && <div className="composer-options" ref={options} aria-label="输入快捷项">
        {visible.map((item, index) => <button type="button" key={item.id} onMouseDown={event => event.preventDefault()}
          className={highlighted === index ? "selected" : ""} onClick={() => pick(item)}>
          <strong>{item.label}</strong><small>{item.description}</small></button>)}
      </div>}
      <div className="composer-box">
        <textarea
          aria-label="消息"
          placeholder="输入你的想法，/ 切换角色，@ 点名引擎或双脑协作..."
          ref={textArea}
          rows={2}
          maxLength={4000}
          value={input}
          onKeyDown={shortcutKeys}
          onClick={event => setCaret(event.currentTarget.selectionStart)}
          onChange={event => {
            setInput(event.target.value);
            setCaret(event.target.selectionStart);
            setDismissed(false);
            setSuggestion(0);
            setHint("");
          }}
        />
        <div className="composer-bar">
          <Button tone="quiet" aria-label="选择角色预设" onClick={() => typeShortcut("/")}><Slash size={14} /></Button>
          <Button tone="quiet" aria-label="指定引擎" onClick={() => typeShortcut("@")}><AtSign size={14} /></Button>
          {studio.preset && <button type="button" className="composer-tag" aria-label="清除角色预设" onClick={() => studio.selectPreset("")}>
            {presets[studio.preset]} ×
          </button>}
          {mention && <button type="button" className="composer-tag" aria-label="清除临时引擎" onClick={() => setMention(undefined)}>
            @{mention.label} ×
          </button>}
          <span className="composer-spacer" />
          <span className="composer-kbd-hint">
            {mention?.kind === "engine" ? "将在接力台创建草稿" : "Ctrl+Enter 发送 · Esc 停止"}
          </span>
          {pending ? (
            <Button className="composer-stop" aria-label="中断生成" onClick={() => stop()}><Square size={13} />停止</Button>
          ) : (
            <Button type="submit" tone="primary" className="composer-send" aria-label="发送消息"
              disabled={!input.trim() && mention?.kind !== "engine"}>
              <Send size={15} />
            </Button>
          )}
        </div>
      </div>
    </form>
  </div>;
}
