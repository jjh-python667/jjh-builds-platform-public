import { useEffect, useState } from "react";
import { frameBudget } from "./frameBudget";
import type { DiffRow } from "./patienceDiff";

export function VersionComparison({ before, after }: { before: string; after: string }) {
  const [rows, setRows] = useState<DiffRow[]>([]);
  const [status, setStatus] = useState("正在对比");
  useEffect(() => {
    const scheduler = frameBudget();
    let pending: DiffRow[] = [];
    setRows([]);
    setStatus("正在对比");
    const worker = new Worker(new URL("./patienceDiff.worker.ts", import.meta.url), { type: "module" });
    worker.onmessage = (event: MessageEvent<{ rows: DiffRow[]; done: boolean }>) => {
      pending.push(...event.data.rows.filter(row => row.kind !== "context"));
      scheduler.schedule("diff", () => {
        const next = pending;
        pending = [];
        setRows(previous => [...previous, ...next]);
        if (event.data.done) setStatus("对比完成");
      });
    };
    worker.onerror = () => setStatus("对比未完成");
    worker.postMessage([before, after]);
    return () => { worker.terminate(); scheduler.cancel("diff"); };
  }, [before, after]);
  return <div className="canvas-diff-view" aria-label="版本对比">
    <output>{status}</output>
    {rows.slice(0, 500).map((row, index) => <div className={"diff-line " + (row.kind === "removed" ? "diff-del" : "diff-add")} key={index}>
      {row.kind === "removed" ? "− " : "+ "}{row.text}
    </div>)}
    {rows.length > 500 && <p>显示 500 / {rows.length} 行变更</p>}
  </div>;
}
