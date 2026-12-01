import { useEffect, useRef, useState } from "react";
import type { FormEvent } from "react";
import { ApiError, messageFor, useResource } from "./api";
import type { Api } from "./api";
import { Button, Field, Notice } from "./ui";

type Kind = "code" | "index" | "search" | "extension";
type Receipt = {
  id: string;
  kind: Kind;
  state: "queued" | "running" | "completed" | "failed";
  error: string | null;
  result: null | {
    file?: string;
    chunks?: number;
    patch?: string;
    value?: number;
    hits?: { file: string; text: string }[];
  };
};
const kinds: Record<Kind, string> = { code: "生成代码修改", index: "加入文档", search: "查找文档", extension: "运行本地扩展" };
const status = { queued: "已排队", running: "处理中", completed: "已完成", failed: "未完成" };
const base = "/api/studio/background/jobs";

export function BackgroundPanel({ api }: { api: Api }) {
  const [open, setOpen] = useState(false);
  const [kind, setKind] = useState<Kind>("code");
  const [project, setProject] = useState("");
  const [historyProject, setHistoryProject] = useState("");
  const [selection, setSelection] = useState<{ project: string; id: string }>();
  const [pending, setPending] = useState(false);
  const [error, setError] = useState("");
  const attempt = useRef<{ fingerprint: string; id: string }>(undefined);
  const recent = useResource<{ items: Receipt[] }>(api, open && historyProject
    ? base + "?project=" + encodeURIComponent(historyProject) : null);
  const task = useResource<Receipt>(api, open && selection
    ? base + "/" + selection.id + "?project=" + encodeURIComponent(selection.project) : null);
  const receipt = task.data;
  const active = receipt && (receipt.state === "queued" || receipt.state === "running");
  useEffect(() => {
    if (open && active && !task.pending && !task.error) {
      const timer = window.setTimeout(task.reload, 850);
      return () => window.clearTimeout(timer);
    }
  }, [open, active, task.pending, task.error, task.reload]);

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (pending) return;
    const form = new FormData(event.currentTarget);
    const args = {
      kind, project: project.trim(),
      ...(kind === "index" || kind === "code" ? { path: String(form.get("path") ?? "").trim() } : {}),
      ...(kind === "search" || kind === "code" ? { prompt: String(form.get("prompt") ?? "").trim() } : {}),
      ...(kind === "extension" ? { module: String(form.get("module") ?? "").trim(), value: Number(form.get("value")) } : {}),
      ...(kind === "code" && form.get("skill") ? { skill: String(form.get("skill")).trim() } : {}),
      ...(kind === "code" && form.get("symbol") ? { symbol: String(form.get("symbol")).trim() } : {}),
    };
    const fingerprint = JSON.stringify(args);
    if (attempt.current?.fingerprint !== fingerprint) attempt.current = { fingerprint, id: crypto.randomUUID() };
    setPending(true);
    setError("");
    try {
      const result = await api<Receipt>(base, { method: "POST", body: { ...args, request_id: attempt.current.id } });
      setHistoryProject(args.project);
      setSelection({ project: args.project, id: result.id });
      recent.reload();
      attempt.current = undefined;
    } catch (reason) { setError(messageFor(reason)); }
    finally { setPending(false); }
  }

  return <details className="panel background-panel" onToggle={event => setOpen(event.currentTarget.open)}>
    <summary>后台任务</summary>
    {open && <form className="dialog-form" onSubmit={submit}>
      <Field label="项目"><input value={project} onChange={event => setProject(event.target.value)} required
        pattern="[A-Za-z][A-Za-z0-9_\-]{0,39}" maxLength={40} /></Field>
      <Field label="任务"><select aria-label="任务" value={kind} onChange={event => setKind(event.target.value as Kind)}>
        {Object.entries(kinds).map(([value, label]) => <option key={value} value={value}>{label}</option>)}
      </select></Field>
      {(kind === "index" || kind === "code") && <Field label="项目内文件路径"><input name="path" required maxLength={512} /></Field>}
      {(kind === "search" || kind === "code") && <Field label={kind === "code" ? "修改需求" : "搜索内容"}>
        <textarea name="prompt" required maxLength={1800} rows={2} /></Field>}
      {kind === "extension" && <>
        <Field label="已授权扩展"><input name="module" required maxLength={48} /></Field>
        <Field label="输入整数"><input name="value" type="number" min={-2147483648} max={2147483647} step={1} required /></Field>
      </>}
      {kind === "code" && <details><summary>项目技能</summary>
        <Field label="技能名称"><input name="skill" maxLength={48} /></Field>
        <Field label="相关符号"><input name="symbol" maxLength={64} /></Field>
      </details>}
      <div className="dialog-actions">
        <Button type="button" tone="quiet" disabled={!project.trim()} onClick={() => {
          setHistoryProject(project.trim()); setSelection(undefined); recent.reload();
        }}>查看回执</Button>
        <Button type="submit" disabled={pending} tone="primary">提交后台任务</Button>
      </div>
      {(error || recent.error || task.error) && <Notice>{error || recent.error || task.error}</Notice>}
      {!!recent.data?.items.length && <Field label="最近任务">
        <select aria-label="最近任务" value={selection?.project === historyProject ? selection.id : ""} onChange={event => {
          if (event.target.value) setSelection({ project: historyProject, id: event.target.value });
        }}>
          <option value="">选择回执</option>
          {recent.data.items.map(row => <option key={row.id} value={row.id}>
            {kinds[row.kind]} · {row.id.slice(0, 8)}
          </option>)}
        </select>
      </Field>}
      {receipt && <section aria-live="polite">
        <p>{kinds[receipt.kind]} · {status[receipt.state]}</p>
        {receipt.error && <Notice>{new ApiError(409, receipt.error).message}</Notice>}
        {receipt.result?.patch && <pre tabIndex={0} aria-label="可审核的代码改动">{receipt.result.patch}</pre>}
        {receipt.result?.file && <p>{receipt.result.file} · 已加入文档</p>}
        {receipt.result?.value !== undefined && <output>{receipt.result.value}</output>}
        {receipt.result?.hits?.length === 0 && <p>没有找到已加入的文档</p>}
        {receipt.result?.hits?.map((item, i) => <article key={item.file + i}>
          <strong>{item.file}</strong><p>{item.text}</p>
        </article>)}
      </section>}
    </form>}
  </details>;
}
