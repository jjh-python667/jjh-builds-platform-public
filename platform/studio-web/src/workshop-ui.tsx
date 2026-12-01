
import { useState, type ReactNode } from "react";
import { ChevronRight, Search } from "lucide-react";
import { messageFor } from "./api";
import { Button, Modal } from "./ui";

export function WorkshopHeading({ title, description, action, onAction }: {
  title: string; description: string; action: string; onAction(): void;
}) {
  return <header className="workshop-heading"><div><h1>{title}</h1><p>{description}</p></div>
    <Button tone="primary" onClick={onAction}>{action}</Button></header>;
}

export function WorkshopKpis({ items, current, onSelect }: {
  items: { id: string; label: string; value: ReactNode }[]; current?: string; onSelect(id: string): void;
}) {
  return <div className="workshop-kpis" aria-label="状态筛选">{items.map(({ id, label, value }) =>
    <button key={id} type="button" aria-pressed={current === id} onClick={() => onSelect(id)}>
      <span>{label}</span><strong>{value}</strong>
    </button>)}</div>;
}

export function WorkshopTable({ title, columns, rows, tools, status, pending, openColumn = 0, empty = "没有符合条件的记录。" }: {
  title: string; columns: string[]; rows: { id: string; cells: ReactNode[]; open?: () => void; label?: string }[];
  openColumn?: number; tools?: ReactNode; status?: string; pending?: boolean; empty?: string;
}) {
  return <section className="workshop-panel">
    <header><h2>{title}</h2>{tools && <div className="workshop-tools">{tools}</div>}</header>
    <div className="workshop-feedback" role="status">{status || (pending ? "正在读取本机数据" : "")}</div>
    <div className="workshop-table-wrap" tabIndex={0} aria-label={title + "表格"}><table className="workshop-table">
      <thead><tr>{columns.map(column => <th key={column} scope="col">{column}</th>)}</tr></thead>
      <tbody>{rows.length ? rows.map(({ id, cells, open, label }) => <tr key={id}
        onClick={open ? event => { if (!(event.target as Element).closest("button,a,input,select,label")) open(); } : undefined}>
        {cells.map((cell, index) => <td key={index}>{index === openColumn && open ? <button type="button" className="workshop-row-link"
          aria-label={label} onClick={open}>{cell}<ChevronRight size={14}/></button> : cell}</td>)}
      </tr>) : <tr><td className="workshop-empty" colSpan={columns.length}>{pending ? "正在采集状态…" : empty}</td></tr>}</tbody>
    </table></div>
  </section>;
}

export function WorkshopSearch({ value, onChange, label = "搜索记录" }: { value: string; onChange(value: string): void; label?: string }) {
  return <label className="workshop-search"><Search size={15}/><input type="search" aria-label={label}
    placeholder={label} value={value} onChange={event => onChange(event.target.value)}/></label>;
}

export function WorkshopDetails({ rows }: { rows: [string, ReactNode][] }) {
  return <dl className="workshop-details">{rows.map(([label, value]) => <div key={label}><dt>{label}</dt><dd>{value ?? "未上报"}</dd></div>)}</dl>;
}

export function WorkshopDrawer({ title, description, close, children }: {
  title: string; description: string; close(): void; children: ReactNode;
}) {
  return <Modal open drawer title={title} description={description} onOpenChange={open => { if (!open) close(); }}>{children}</Modal>;
}

export function useWorkshopAction() {
  const [pending, setPending] = useState(false);
  const [status, setStatus] = useState("");
  async function run<T>(action: () => Promise<T>, success?: (value: T) => string | void) {
    if (pending) return;
    setPending(true);
    setStatus("");
    try {
      const value = await action();
      setStatus(success?.(value) || "操作已完成");
    } catch (error) {
      setStatus(messageFor(error));
    } finally {
      setPending(false);
    }
  }
  return { pending, status, run };
}

export function downloadJson(name: string, payload: unknown) {
  const url = URL.createObjectURL(new Blob([JSON.stringify(payload, null, 2) + "\n"], { type: "application/json" }));
  const link = document.createElement("a");
  link.download = name;
  link.href = url;
  link.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}
