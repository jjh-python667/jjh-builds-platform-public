import {
  ArrowLeftRight, Check, Clipboard, Code2, Download, FileText, History, LoaderCircle,
  Minus, PanelRightClose, PanelRightOpen, RotateCcw, Sparkles, Wand2, X,
} from "lucide-react";
import hljs from "highlight.js/lib/core";
import javascript from "highlight.js/lib/languages/javascript";
import typescript from "highlight.js/lib/languages/typescript";
import python from "highlight.js/lib/languages/python";
import json from "highlight.js/lib/languages/json";
import bash from "highlight.js/lib/languages/bash";
import yaml from "highlight.js/lib/languages/yaml";
import powershell from "highlight.js/lib/languages/powershell";
import markdown from "highlight.js/lib/languages/markdown";
import { useEffect, useRef, useState } from "react";
import type { Api, CanvasPatchResult, CanvasUndoResult } from "./api";
import { messageFor } from "./api";
import type { Artifact, ProvenanceMeta, SourceRef } from "./workbench";
import { useStudio } from "./workbench";
import { Button } from "./ui";
import { VersionComparison } from "./engines/VersionComparison";

for (const [name, syntax] of Object.entries({ javascript, typescript, python, json, bash, yaml, powershell, markdown })) {
  hljs.registerLanguage(name, syntax);
}

type Block = {
  kind: "text" | "code";
  content: string;
  language?: string;
  contentStartUtf16: number;
  contentEndUtf16: number;
  contentStartCp: number;
  contentEndCp: number;
};
type CanvasSelection = { text: string; startCp: number; endCp: number; x: number; y: number };
const fence = /^(\x60{3,}|~{3,})([^\s]*)[^\n]*\n/gm;

function stableId(seed: string) {
  let h = 2166136261;
  for (let i = 0; i < seed.length; i++) {
    h ^= seed.charCodeAt(i);
    h = Math.imul(h, 16777619);
  }
  return "art_" + (h >>> 0).toString(16);
}

/** Convert JS UTF-16 code-unit index to Unicode code-point offset (matches Python str indexing). */
export function utf16ToCodePointOffset(text: string, utf16Index: number): number {
  let cp = 0;
  let i = 0;
  const limit = Math.min(Math.max(0, utf16Index), text.length);
  while (i < limit) {
    const code = text.codePointAt(i);
    i += code !== undefined && code > 0xffff ? 2 : 1;
    cp += 1;
  }
  return cp;
}

/** Convert Unicode code-point offset back to JS UTF-16 code-unit index for safe slicing. */
export function codePointToUtf16Offset(text: string, cpIndex: number): number {
  let cp = 0;
  let i = 0;
  const target = Math.max(0, cpIndex);
  while (i < text.length && cp < target) {
    const code = text.codePointAt(i);
    i += code !== undefined && code > 0xffff ? 2 : 1;
    cp += 1;
  }
  return i;
}

function blocks(text: string): Block[] {
  const items: Block[] = [];
  const opening = new RegExp(fence);
  let start = 0;
  for (let match = opening.exec(text); match; match = opening.exec(text)) {
    if (match.index > start) {
      const content = text.slice(start, match.index);
      items.push({
        kind: "text",
        content,
        contentStartUtf16: start,
        contentEndUtf16: match.index,
        contentStartCp: utf16ToCodePointOffset(text, start),
        contentEndCp: utf16ToCodePointOffset(text, match.index),
      });
    }
    const closing = new RegExp("^" + match[1][0] + "{" + match[1].length + ",}[ \\t]*(?:\\n|$)", "gm");
    closing.lastIndex = opening.lastIndex;
    const end = closing.exec(text);
    const codeStart = opening.lastIndex;
    const codeEnd = end ? end.index : text.length;
    items.push({
      kind: "code",
      content: text.slice(codeStart, codeEnd),
      language: match[2] || "",
      contentStartUtf16: codeStart,
      contentEndUtf16: codeEnd,
      contentStartCp: utf16ToCodePointOffset(text, codeStart),
      contentEndCp: utf16ToCodePointOffset(text, codeEnd),
    });
    start = opening.lastIndex = end ? closing.lastIndex : text.length;
  }
  if (start < text.length) {
    items.push({
      kind: "text",
      content: text.slice(start),
      contentStartUtf16: start,
      contentEndUtf16: text.length,
      contentStartCp: utf16ToCodePointOffset(text, start),
      contentEndCp: utf16ToCodePointOffset(text, text.length),
    });
  }
  return items;
}

export function replyArtifact(text: string, idSeed = "", provenance?: ProvenanceMeta): Artifact | undefined {
  const trimmed = text.trim();
  const id = stableId((idSeed || "reply") + ":" + trimmed.slice(0, 96));
  const prov = provenance ? { privacy: provenance.privacy, sourceRefs: provenance.sourceRefs } : {};
  if (trimmed.startsWith("{") || trimmed.startsWith("[")) {
    try {
      return { id, ...prov, title: "结构化配置", text: JSON.stringify(JSON.parse(trimmed), null, 2), format: "json", language: "json" };
    } catch { /* Incomplete JSON remains a text preview. */ }
  }
  if (/^---\s*\n/.test(trimmed) && (trimmed.match(/^[\w.-]+:\s/mg)?.length || 0) >= 2) {
    return { id, ...prov, title: "配置清单", text: trimmed, format: "code", language: "yaml" };
  }
  const parts = blocks(text);
  const code = parts.filter(part => part.kind === "code");
  if (code.length === 1 && code[0].content.length >= 60 && parts.every(part => part.kind === "code" || part.content.trim().length < 160)) {
    const lang = (code[0].language || "").toLowerCase();
    return {
      id,
      ...prov,
      title: lang === "json" ? "配置交付物" : lang ? `${lang.toUpperCase()} 代码交付物` : "代码交付物",
      text: code[0].content.trimEnd(),
      format: lang === "json" ? "json" : "code",
      language: code[0].language,
    };
  }
  if (text.length >= 460 || code.length > 1 || code.some(part => part.content.length >= 200)
    || (text.length >= 160 && /^#{1,3}\s/m.test(text))) {
    const heading = /^#{1,3}\s+(.+)/m.exec(text)?.[1]?.trim();
    return { id, ...prov, title: heading ? heading.slice(0, 36) : "方案交付物", text, format: "markdown" };
  }
  return undefined;
}

export function CopyButton({ text, label }: { text: string; label: string }) {
  const [status, setStatus] = useState<"ready" | "copied" | "failed">("ready");
  useEffect(() => {
    if (status === "ready") return;
    const timer = window.setTimeout(() => setStatus("ready"), 1600);
    return () => window.clearTimeout(timer);
  }, [status]);

  return <Button tone="quiet" className={status === "copied" ? "copy-confirmed" : ""} aria-label={label} title={label} onClick={async () => {
    try { await navigator.clipboard.writeText(text); setStatus("copied"); }
    catch { setStatus("failed"); }
  }}>{status === "copied" ? <Check size={14} /> : <Clipboard size={14} />}
    {status === "copied" ? "已复制" : status === "failed" ? "复制失败" : "复制"}
  </Button>;
}

function CodePreview({
  content,
  language = "",
  actions = true,
  sourceStartUtf16,
  sourceEndUtf16,
  sourceStartCp,
  provenance,
}: {
  content: string;
  language?: string;
  actions?: boolean;
  sourceStartUtf16?: number;
  sourceEndUtf16?: number;
  sourceStartCp?: number;
  provenance?: ProvenanceMeta;
}) {
  const syntax = hljs.getLanguage(language) ? language : undefined;
  const highlighted = syntax ? hljs.highlight(content, { language: syntax, ignoreIllegals: true }).value : undefined;
  const sourceAttrs = sourceStartUtf16 !== undefined ? {
    "data-source-start-utf16": sourceStartUtf16,
    "data-source-end-utf16": sourceEndUtf16 ?? (sourceStartUtf16 + content.length),
    "data-source-start-cp": sourceStartCp ?? 0,
  } : {};
  return <div className="code-preview">
    <div className="code-bar"><span>{language || "代码"}</span><div>
      {actions && <ArtifactButton artifact={{
        id: stableId("code:" + content.slice(0, 96)),
        privacy: provenance?.privacy,
        sourceRefs: provenance?.sourceRefs,
        title: language ? `${language.toUpperCase()} 代码片段` : "代码片段",
        text: content,
        format: language === "json" ? "json" : "code",
        language,
      }} short />}
      <CopyButton text={content} label="复制代码块" />
    </div></div>
    <pre><code className="hljs" {...sourceAttrs} {...(highlighted ? { dangerouslySetInnerHTML: { __html: highlighted } } : { children: content })} /></pre>
  </div>;
}

export function ReplyBody({ text, dock = false, provenance }: { text: string; dock?: boolean; provenance?: ProvenanceMeta }) {
  return <div className="reply-body">{blocks(text).map((part, i) =>
    part.kind === "code" ? <CodePreview
      key={i}
      content={part.content}
      language={part.language}
      actions={!dock}
      sourceStartUtf16={part.contentStartUtf16}
      sourceEndUtf16={part.contentEndUtf16}
      sourceStartCp={part.contentStartCp}
      provenance={provenance}
    /> : <div
      key={i}
      className="reply-paragraphs"
      data-source-start-utf16={part.contentStartUtf16}
      data-source-end-utf16={part.contentEndUtf16}
      data-source-start-cp={part.contentStartCp}
    >{part.content}</div>)}</div>;
}

export function ArtifactCard({ artifact }: { artifact: Artifact }) {
  const { openArtifact } = useStudio();
  const lines = artifact.text.split("\n").length;
  const tag = artifact.format === "json" ? "JSON" : artifact.format === "code" ? (artifact.language || "代码").toUpperCase() : "文档";
  return <button type="button" className="artifact-card" onClick={() => openArtifact(artifact)} aria-label="在右侧画布打开">
    <span className="artifact-card-icon">{artifact.format === "markdown" ? <FileText size={16} /> : <Code2 size={16} />}</span>
    <span className="artifact-card-body">
      <strong>{artifact.title}</strong>
      <small>{tag} · {lines} 行 · 点击在右侧画布查看与微调</small>
    </span>
    <span className="artifact-card-tail"><PanelRightOpen size={15} /><span>打开画布</span></span>
  </button>;
}

export function ArtifactButton({ artifact, short = false }: { artifact: Artifact; short?: boolean }) {
  const { openArtifact } = useStudio();
  return <Button tone="quiet" onClick={() => openArtifact(artifact)} aria-label="在右侧画布打开" title="在右侧画布打开">
    <PanelRightOpen size={15} />{short ? "画布" : "在右侧画布打开"}
  </Button>;
}

function findSourceAnchor(node: Node, boundary: HTMLElement | null): HTMLElement | null {
  let el: HTMLElement | null = node instanceof HTMLElement ? node : node.parentElement;
  while (el && (!boundary || boundary.contains(el))) {
    if (el.dataset.sourceStartUtf16 !== undefined) return el;
    if (el === boundary) break;
    el = el.parentElement;
  }
  return null;
}

function localOffsetInAnchor(anchor: HTMLElement, targetNode: Node, targetOffset: number): number | null {
  try {
    const probe = document.createRange();
    probe.setStart(anchor, 0);
    probe.setEnd(targetNode, targetOffset);
    return probe.toString().length;
  } catch {
    return null;
  }
}

export function locateSelection(
  documentText: string,
  selectedText: string,
  container: HTMLElement | null,
  range: Range,
): { startUtf16: number; endUtf16: number; startCp: number; endCp: number } | null {
  if (!selectedText) return null;
  let startUtf16 = -1;
  let endUtf16 = -1;
  let matchLen = selectedText.length;

  // Primary path: resolve exact source-anchored block coordinates (immune to Emoji, fenced markers, & UI chrome)
  const startAnchor = findSourceAnchor(range.startContainer, container);
  const endAnchor = findSourceAnchor(range.endContainer, container);
  if (startAnchor) {
    const blockStart = Number(startAnchor.dataset.sourceStartUtf16);
    const blockEnd = Number(startAnchor.dataset.sourceEndUtf16 ?? documentText.length);
    const localStart = localOffsetInAnchor(startAnchor, range.startContainer, range.startOffset);
    if (Number.isFinite(blockStart) && localStart !== null) {
      const candidateStart = blockStart + localStart;
      if (endAnchor === startAnchor) {
        const localEnd = localOffsetInAnchor(startAnchor, range.endContainer, range.endOffset);
        const candidateEnd = localEnd !== null ? blockStart + localEnd : candidateStart + selectedText.length;
        if (
          candidateStart >= blockStart
          && candidateEnd <= blockEnd
          && documentText.slice(candidateStart, candidateEnd) === selectedText
        ) {
          startUtf16 = candidateStart;
          endUtf16 = candidateEnd;
        } else {
          // Search strictly within this anchored block closest to candidateStart
          const needle = selectedText.trim() || selectedText;
          let best = -1;
          let bestDist = Infinity;
          let cursor = blockStart;
          while (cursor < blockEnd) {
            const idx = documentText.indexOf(needle, cursor);
            if (idx === -1 || idx + needle.length > blockEnd) break;
            const dist = Math.abs(idx - candidateStart);
            if (dist < bestDist) {
              best = idx;
              bestDist = dist;
            }
            cursor = idx + 1;
          }
          if (best !== -1) {
            startUtf16 = best;
            endUtf16 = best + needle.length;
          }
        }
      } else if (endAnchor) {
        const endBlockStart = Number(endAnchor.dataset.sourceStartUtf16);
        const localEnd = localOffsetInAnchor(endAnchor, range.endContainer, range.endOffset);
        if (Number.isFinite(endBlockStart) && localEnd !== null) {
          const candidateEnd = endBlockStart + localEnd;
          if (candidateStart >= 0 && candidateEnd > candidateStart && candidateEnd <= documentText.length) {
            startUtf16 = candidateStart;
            endUtf16 = candidateEnd;
          }
        }
      }
    }
  }

  // Fallback path for non-anchored surfaces (e.g. post-patch highlighted pre)
  if (startUtf16 === -1) {
    const firstIdx = documentText.indexOf(selectedText);
    if (firstIdx !== -1 && documentText.indexOf(selectedText, firstIdx + 1) === -1) {
      startUtf16 = firstIdx;
      endUtf16 = firstIdx + matchLen;
    } else if (container && firstIdx !== -1) {
      try {
        const probe = document.createRange();
        probe.setStart(container, 0);
        probe.setEnd(range.startContainer, range.startOffset);
        const approx = probe.toString().length;
        let best = firstIdx;
        let bestDist = Math.abs(firstIdx - approx);
        let cursor = firstIdx + 1;
        while (cursor < documentText.length) {
          const next = documentText.indexOf(selectedText, cursor);
          if (next === -1) break;
          const dist = Math.abs(next - approx);
          if (dist < bestDist) {
            best = next;
            bestDist = dist;
          }
          cursor = next + 1;
        }
        startUtf16 = best;
        endUtf16 = best + matchLen;
      } catch {
        startUtf16 = firstIdx;
        endUtf16 = firstIdx + matchLen;
      }
    } else {
      const trimmed = selectedText.trim();
      const trimIdx = trimmed ? documentText.indexOf(trimmed) : -1;
      if (trimIdx !== -1) {
        startUtf16 = trimIdx;
        matchLen = trimmed.length;
        endUtf16 = trimIdx + matchLen;
      }
    }
  }
  if (startUtf16 === -1 || endUtf16 <= startUtf16) return null;
  return {
    startUtf16,
    endUtf16,
    startCp: utf16ToCodePointOffset(documentText, startUtf16),
    endCp: utf16ToCodePointOffset(documentText, endUtf16),
  };
}

export function ArtifactDock({ api, artifact, onClose }: { api: Api; artifact?: Artifact; onClose: () => void }) {
  const studio = useStudio();
  const [selection, setSelection] = useState<CanvasSelection>();
  const [patching, setPatching] = useState<"" | "explain" | "shorten" | "refactor">("");
  const [explanation, setExplanation] = useState("");
  const [note, setNote] = useState("");
  const [showDiff, setShowDiff] = useState(false);
  const [viewMode, setViewMode] = useState<"preview" | "source">("preview");
  const [flashStamp, setFlashStamp] = useState(0);
  const bodyRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    setSelection(undefined);
    setExplanation("");
    setNote("");
    setShowDiff(false);
  }, [artifact?.id]);

  useEffect(() => {
    const dismiss = (event: PointerEvent) => {
      if (!(event.target instanceof Element) || !event.target.closest(".canvas-selection-bar, .artifact-scroll")) {
        setSelection(undefined);
      }
    };
    window.addEventListener("pointerdown", dismiss);
    return () => window.removeEventListener("pointerdown", dismiss);
  }, []);

  function captureCanvasSelection() {
    if (!artifact || patching) return;
    const current = document.getSelection();
    if (!current || current.isCollapsed || !current.rangeCount) { setSelection(undefined); return; }
    const range = current.getRangeAt(0);
    const parent = range.commonAncestorContainer instanceof Element
      ? range.commonAncestorContainer : range.commonAncestorContainer.parentElement;
    if (!parent || !bodyRef.current?.contains(parent)) { setSelection(undefined); return; }
    const text = current.toString();
    if (!text.trim()) { setSelection(undefined); return; }
    const span = locateSelection(artifact.text, text, bodyRef.current, range);
    if (!span) { setSelection(undefined); return; }
    const rect = range.getBoundingClientRect();
    const y = rect.top > 64 ? rect.top - 44 : rect.bottom + 8;
    setSelection({
      text: artifact.text.slice(span.startUtf16, span.endUtf16),
      startCp: span.startCp,
      endCp: span.endCp,
      x: Math.min(Math.max(12, rect.left), Math.max(12, innerWidth - 310)),
      y: Math.max(8, Math.min(y, innerHeight - 48)),
    });
  }

  async function applyAction(kind: "explain" | "shorten" | "refactor" | "relay") {
    if (!artifact || !selection) return;
    const currentSel = selection;
    setSelection(undefined);
    window.getSelection()?.removeAllRanges();
    if (kind === "relay") {
      const derivedRefs: SourceRef[] = [...(artifact.sourceRefs || [])];
      if (artifact.docId) {
        derivedRefs.push({ kind: "canvas", id: artifact.docId, revision: artifact.activeVersion || 1 });
      }
      studio.prepareRelay("codex", currentSel.text, {
        privacy: artifact.privacy,
        sourceRefs: derivedRefs.length ? derivedRefs : undefined,
      });
      return;
    }
    setPatching(kind);
    setNote("");
    setExplanation("");
    try {
      const targetAgent = studio.agentId || "auto";
      const payload: Record<string, unknown> = {
        document: artifact.text,
        selection_start: currentSel.startCp,
        selection_end: currentSel.endCp,
        expected_selection: currentSel.text,
        action: kind,
        agent_id: targetAgent,
        allow_cloud: targetAgent === "auto" ? true : studio.allowCloud,
        language: artifact.language || artifact.format,
      };
      if (artifact.docId) {
        payload.doc_id = artifact.docId;
        payload.expected_version = artifact.activeVersion || 1;
      }
      if (artifact.privacy) {
        payload.privacy = artifact.privacy;
      }
      if (artifact.sourceRefs?.length) {
        payload.source_refs = artifact.sourceRefs;
      }
      const res = await api<CanvasPatchResult>("/api/studio/canvas/patch", {
        method: "POST",
        body: payload,
      });
      if (res.mode === "explain") {
        studio.updateArtifact(prev => prev && prev.id === artifact.id
          ? { ...prev, docId: res.doc_id, activeVersion: res.version, privacy: res.privacy } : prev);
        setExplanation(res.explanation);
      } else {
        const stamp = Date.now();
        setFlashStamp(stamp);
        studio.updateArtifact(prev => {
          if (!prev || prev.id !== artifact.id) return prev;
          const prevVersions = prev.versions?.length
            ? prev.versions
            : [{ version: 1, document: prev.text, summary: "初始版本" }];
          const nextVersions = [
            ...prevVersions.filter(v => v.version < res.version),
            { version: res.version, document: res.document, summary: res.summary },
          ];
          return {
            ...prev,
            docId: res.doc_id,
            privacy: res.privacy,
            text: res.document,
            versions: nextVersions,
            activeVersion: res.version,
            lastDiff: {
              summary: res.summary,
              hunks: res.hunks,
              // Convert returned Unicode code-point offsets back to JS UTF-16 slice offsets!
              changedStart: codePointToUtf16Offset(res.document, res.selection_start),
              changedEnd: codePointToUtf16Offset(res.document, res.new_end),
              stamp,
            },
          };
        });
        setNote(res.summary || "已就地完成局部更新");
      }
    } catch (reason) {
      setNote(messageFor(reason));
    } finally {
      setPatching("");
    }
  }

  async function undoVersion(targetVersion?: number) {
    if (!artifact || !artifact.docId || patching) return;
    setNote("");
    try {
      const payload: Record<string, unknown> = {
        doc_id: artifact.docId,
        expected_version: artifact.activeVersion || 1,
      };
      if (targetVersion != null) payload.target_version = targetVersion;
      const res = await api<CanvasUndoResult>("/api/studio/canvas/undo", {
        method: "POST",
        body: payload,
      });
      studio.updateArtifact(prev => {
        if (!prev || prev.id !== artifact.id) return prev;
        const existing = prev.versions || [{ version: 1, document: prev.text, summary: "初始版本" }];
        const nextVersions = [
          ...existing.filter(v => v.version < res.version),
          { version: res.version, document: res.document, summary: res.summary },
        ];
        return {
          ...prev,
          docId: res.doc_id,
          privacy: res.privacy,
          text: res.document,
          activeVersion: res.version,
          versions: nextVersions,
          lastDiff: undefined,
        };
      });
      setShowDiff(false);
      setNote(`已生成回退版本 v${res.version}`);
    } catch (reason) {
      setNote(messageFor(reason));
    }
  }

  function download() {
    if (!artifact) return;
    const extensions: Record<string, string> = {
      javascript: "js", js: "js", ts: "ts", typescript: "ts", python: "py", py: "py", json: "json",
      bash: "sh", sh: "sh", powershell: "ps1", yaml: "yaml", yml: "yaml",
    };
    const extension = artifact.format === "markdown" ? "md" : artifact.format === "json" ? "json" : extensions[artifact.language || ""] || "txt";
    const url = URL.createObjectURL(new Blob([artifact.text], { type: "text/plain;charset=utf-8" }));
    const link = document.createElement("a");
    link.href = url;
    link.download = "studio-delivery." + extension;
    link.click();
    window.setTimeout(() => URL.revokeObjectURL(url), 2000);
  }

  const versions = artifact?.versions || [];
  const activeVersion = artifact?.activeVersion || (versions.length ? versions[versions.length - 1].version : 1);
  const canUndo = versions.length > 1 && Boolean(artifact?.docId);
  const activeDiff = artifact?.lastDiff;
  const priorVersion = versions.filter(version => version.version < activeVersion).at(-1);
  const [showVersions, setShowVersions] = useState(false);
  const showPatchedHighlight = Boolean(activeDiff && flashStamp === activeDiff.stamp && activeDiff.changedEnd > activeDiff.changedStart);

  return <aside className="artifact-dock" aria-label="交付物画布">
    <header className="artifact-top">
      <div className="artifact-title-wrap">
        <strong>{artifact ? artifact.title : "交付物画布"}</strong>
        {artifact && <small>
          {artifact.format === "markdown" ? "文档" : (artifact.language || artifact.format).toUpperCase()}
          {versions.length > 1 ? ` · v${activeVersion}` : ""}
          {artifact.privacy === "local_only" ? " · 仅本地" : ""}
          {" · 划词即可局部微调"}
        </small>}
      </div>
      <button type="button" className="icon-button" aria-label="收起交付物画布" onClick={onClose}><PanelRightClose size={18} /></button>
    </header>
    {artifact ? <>
      <div className="artifact-actions">
        {artifact.format === "markdown" && <div className="artifact-segment" role="group" aria-label="画布视图">
          <button type="button" className={viewMode === "preview" ? "active" : ""} onClick={() => setViewMode("preview")}>预览</button>
          <button type="button" className={viewMode === "source" ? "active" : ""} onClick={() => setViewMode("source")}>源码</button>
        </div>}
        <CopyButton text={artifact.text} label="复制交付物" />
        <Button tone="quiet" onClick={download}><Download size={14} />导出</Button>
        {priorVersion && <Button tone="quiet" aria-pressed={showVersions} onClick={() => setShowVersions(!showVersions)}>
          <ArrowLeftRight size={14}/> 对比上一版本
        </Button>}
        {canUndo && <Button tone="quiet" onClick={() => void undoVersion()} aria-label="撤销上次修改">
          <RotateCcw size={14} />回退
        </Button>}
      </div>
      {showVersions && priorVersion && <VersionComparison before={priorVersion.document} after={artifact.text}/>}

      {versions.length > 1 && <div className="artifact-versions" aria-label="版本记录">
        <History size={13} />
        {versions.map(v => <button type="button" key={v.version}
          className={"version-chip" + (v.version === activeVersion ? " active" : "")}
          title={v.summary}
          onClick={() => { if (v.version !== activeVersion) void undoVersion(v.version); }}>
          v{v.version}
        </button>)}
      </div>}

      {patching && <div className="canvas-banner" role="status">
        <LoaderCircle size={14} className="spin" />
        <span>{patching === "explain" ? "正在解读选中片段..." : "正在就地生成局部微调..."}</span>
      </div>}

      {!patching && note && <div className="canvas-banner" role="status">
        <Sparkles size={14} />
        <span>{note}</span>
        {activeDiff && activeDiff.hunks.length > 0 && <button type="button" className="canvas-inline-btn" onClick={() => setShowDiff(v => !v)}>
          {showDiff ? "收起差异" : "查看差异"}
        </button>}
        {canUndo && <button type="button" className="canvas-inline-btn" onClick={() => void undoVersion()}>撤销</button>}
      </div>}

      {showDiff && activeDiff && <div className="canvas-diff-view" aria-label="局部变更对比">
        {activeDiff.hunks.map((hunk, idx) => <div key={idx} className="diff-hunk">
          {hunk.removed.map((line, i) => <div key={"r" + i} className="diff-line diff-del">- {line}</div>)}
          {hunk.added.map((line, i) => <div key={"a" + i} className="diff-line diff-add">+ {line}</div>)}
        </div>)}
      </div>}

      {explanation && <div className="canvas-explain" role="status">
        <div className="canvas-explain-head"><strong>局部解释</strong>
          <button type="button" className="icon-button" aria-label="关闭解释" onClick={() => setExplanation("")}><X size={14} /></button>
        </div>
        <p>{explanation}</p>
      </div>}

      <div className="artifact-scroll" ref={bodyRef} onMouseUp={captureCanvasSelection} onKeyUp={captureCanvasSelection}>
        {showPatchedHighlight ? (
          <pre className="canvas-patched-surface">
            <code>
              {artifact.text.slice(0, activeDiff!.changedStart)}
              <mark className="canvas-diff-glow" key={flashStamp}>{artifact.text.slice(activeDiff!.changedStart, activeDiff!.changedEnd)}</mark>
              {artifact.text.slice(activeDiff!.changedEnd)}
            </code>
          </pre>
        ) : artifact.format === "markdown" && viewMode === "preview" ? (
          <ReplyBody text={artifact.text} dock />
        ) : (
          <CodePreview
            content={artifact.text}
            language={artifact.language || (artifact.format === "markdown" ? "markdown" : "")}
            actions={false}
            sourceStartUtf16={0}
            sourceEndUtf16={artifact.text.length}
            sourceStartCp={0}
          />
        )}
      </div>
    </> : <div className="artifact-empty-state">
      <PanelRightOpen size={22} />
      <strong>交付物画布</strong>
      <p>对话生成代码、长方案或派单回执时，可在此独立预览、划词局部微调并随时回退版本。</p>
    </div>}

    {selection && <div className="selection-actions canvas-selection-bar" aria-label="画布划词微调"
      style={{ left: selection.x, top: selection.y }} onMouseDown={event => event.preventDefault()}>
      <Button tone="quiet" disabled={Boolean(patching)} onClick={() => void applyAction("explain")}><FileText size={14} />解释</Button>
      <Button tone="quiet" disabled={Boolean(patching)} onClick={() => void applyAction("shorten")}><Minus size={14} />精简</Button>
      <Button tone="quiet" disabled={Boolean(patching)} onClick={() => void applyAction("refactor")}><Wand2 size={14} />重构</Button>
      <Button tone="quiet" disabled={Boolean(patching)} onClick={() => void applyAction("relay")}><ArrowLeftRight size={14} />转交执行</Button>
    </div>}
  </aside>;
}
