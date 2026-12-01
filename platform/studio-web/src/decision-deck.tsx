import { useEffect, useState } from "react";
import type { FormEvent } from "react";
import { ApiError, messageFor } from "./api";
import type { Api } from "./api";
import { Button, Field, Notice } from "./ui";

const LABELS: Record<string, string> = {
  minimal_surgical: "最小修改",
  architectural_fix: "结构调整",
  safe_replan_or_reject: "重新规划",
};

type Option = {
  kind: string;
  selectable: boolean;
  patch?: string;
  sha256?: string;
  tests?: { passed: number; executed: number };
};

type Deck = {
  id: string;
  state: "preparing" | "ready" | "stale" | "selected";
  fence: { revision: number; state: string };
  options: Option[];
  receipt?: { state?: string; verifier_status?: string };
};

export function RelayDecisionDeck({ api, taskPath, revision, onChange }: {
  api: Api; taskPath: string; revision: number; onChange: () => void;
}) {
  const [deck, setDeck] = useState<Deck>();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const root = taskPath + "/decisions";
  const preparing = deck?.state === "preparing";

  useEffect(() => {
    if (!preparing || !deck?.id) return;
    const controller = new AbortController();
    const timer = setTimeout(() => {
      void api<Deck>(root + "/" + deck.id, { signal: controller.signal }).then(setDeck).catch(reason => {
        if (!controller.signal.aborted) {
          setDeck(undefined);
          setError(messageFor(reason));
        }
      });
    }, 500);
    return () => { clearTimeout(timer); controller.abort(); };
  }, [api, deck, preparing, root]);

  async function start(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const fields = new FormData(event.currentTarget);
    let cases: unknown;
    try { cases = JSON.parse(String(fields.get("cases"))); }
    catch { setError("测试样例需填写有效的 JSON 数组。"); return; }
    setBusy(true);
    setError("");
    try {
      setDeck(await api<Deck>(root, {
        method: "POST", body: { path: fields.get("path"), symbol: fields.get("symbol"), cases, revision },
      }));
    } catch (reason) { setError(messageFor(reason)); }
    finally { setBusy(false); }
  }

  async function select(option: Option) {
    if (!deck || !option.sha256 || busy) return;
    setBusy(true);
    setError("");
    try {
      setDeck(await api<Deck>(root + "/" + deck.id + "/select", {
        method: "POST", body: { kind: option.kind, sha256: option.sha256, fence: deck.fence },
      }));
      onChange();
    } catch (reason) {
      if (reason instanceof ApiError && reason.status === 409) {
        setDeck(undefined);
        setError("任务状态或执行围栏已变化，请刷新后重新生成方案。");
        onChange();
      } else setError(messageFor(reason));
    } finally { setBusy(false); }
  }

  return <details>
    <summary>本机备选方案</summary>
    <form className="dialog-form" onSubmit={start}>
      <Field label="项目内 Python 路径"><input name="path" placeholder="src/calc.py" required /></Field>
      <Field label="单参数函数名"><input name="symbol" required /></Field>
      <Field label="整数测试样例" hint="每项为 [输入, 预期结果]"><textarea name="cases" placeholder="[[0, 2], [3, 5]]" required /></Field>
      <Button type="submit" disabled={busy || preparing}>生成方案</Button>
    </form>
    {error && <Notice>{error}</Notice>}
    {preparing && <Notice kind="info">正在本机生成并验证方案。</Notice>}
    {deck?.state === "stale" && <Notice>任务状态已变化，请刷新后重新生成方案。</Notice>}
    {deck?.state === "selected" && <Notice kind="success">
      {deck.receipt?.verifier_status === "SUCCESS" ? "方案已交付，等待独立复核。" : "已选择重新规划。"}
    </Notice>}
    {deck?.state === "ready" && deck.options.map(option => {
      const replan = option.kind === "safe_replan_or_reject";
      const deliveryReady = ["queued", "rework", "running"].includes(deck.fence.state);
      return <details key={option.kind}>
        <summary>{LABELS[option.kind]}{option.tests && " · " + option.tests.passed + "/" + option.tests.executed}</summary>
        {option.patch && <pre>{option.patch}</pre>}
        {!option.selectable && <Notice>方案未通过验证。</Notice>}
        {option.selectable && !replan && !deliveryReady && <Notice>任务进入可交付状态后，请重新生成方案。</Notice>}
        <Button disabled={busy || !option.selectable || deck.fence.revision !== revision || (!replan && !deliveryReady)}
          onClick={() => void select(option)}>{replan ? "选择重新规划" : "确认并交付"}</Button>
      </details>;
    })}
  </details>;
}
