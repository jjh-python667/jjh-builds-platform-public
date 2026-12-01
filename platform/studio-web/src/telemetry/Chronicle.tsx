import { lazy, Suspense, useCallback, useEffect, useState } from "react";
import { EvolutionInstrument, type InstrumentData } from "./EvolutionInstrument";

const Archive = lazy(() => import("./ChronicleArchive"));

export function Chronicle({ token, onLogin }: { token: string; onLogin(): void }) {
  const [data, setData] = useState<InstrumentData>();
  const [trace, setTrace] = useState("");
  const [unavailable, setUnavailable] = useState(false);
  const [generation, refresh] = useState(0);
  const sync = useCallback(async (signal: AbortSignal) => {
    try {
      const response = await fetch("/api/telemetry/evolution", { signal, cache: "no-store" });
      if (!response.ok) throw new Error("Evolution telemetry unavailable");
      const result: InstrumentData = await response.json();
      if (signal.aborted) return;
      setData(result);
      setTrace(response.headers.get("traceparent") ?? "");
      setUnavailable(false);
    } catch {
      if (!signal.aborted) setUnavailable(true);
    }
  }, []);
  useEffect(() => {
    const abort = new AbortController();
    let timer = 0;
    async function poll() {
      await sync(abort.signal);
      if (!abort.signal.aborted) timer = window.setTimeout(poll, 8000);
    }
    void poll();
    return () => { abort.abort(); clearTimeout(timer); };
  }, [sync, generation]);
  if (!data) return <section className="evo-loading" role="status">
    {unavailable ? <>暂时无法读取演进遥测。 <button type="button" onClick={() => refresh(value => value + 1)}>重新连接</button></>
      : "正在读取编年史与进化雷达"}
  </section>;
  return <EvolutionInstrument data={data} trace={trace} connected={Boolean(token)} onLogin={onLogin}
    archive={<Suspense fallback={<p role="status">正在读取原始档案</p>}><Archive token={token}/></Suspense>}/>;
}
