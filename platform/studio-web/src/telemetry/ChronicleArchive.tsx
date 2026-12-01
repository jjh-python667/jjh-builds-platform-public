import { useEffect, useState } from "react";
import { apiWithToken, messageFor } from "../api";
import { VersionComparison } from "../engines/VersionComparison";
import { ChronicleView, type History } from "./ChronicleView";
import { EvolutionHistory } from "./EvolutionHistory";

export default function ChronicleArchive({ token }: { token: string }) {
  const [data, setData] = useState<History>();
  const [compare, setCompare] = useState(false);
  const [status, setStatus] = useState("");
  const [markdown, setMarkdown] = useState("");
  useEffect(() => {
    const abort = new AbortController();
    void apiWithToken(token)<History>("/api/studio/logs/workspace/history", { signal: abort.signal })
      .then(setData).catch(error => { if (!abort.signal.aborted) setStatus(messageFor(error)); });
    return () => abort.abort();
  }, [token]);
  return <section className="evo-archive">
    <button type="button" aria-expanded={Boolean(markdown)} onClick={() => {
      if (markdown) { setMarkdown(""); return; }
      void apiWithToken(token)<{ content: string }>("/v2/admin/evolution/evidence/chronicle")
        .then(document => setMarkdown(document.content)).catch(error => setStatus(messageFor(error)));
    }}>查看 CHRONICLE.md</button>
    {markdown && <pre className="evo-markdown">{markdown}</pre>}
    <output role="status">{status}</output>
    <EvolutionHistory token={token}/>
    {data && <ChronicleView data={data} renderComparison={current => {
      if (current.id === data.nodes.at(-1)?.id) return null;
      const commits = data.nodes.filter(node => node.evidence[0].kind === "Git");
      const summary = (rows: typeof commits) => rows.map(node => node.time + " " + node.id.slice(0, 7) + " "
        + node.changes.map(change => change.text).join(" ")).join("\n");
      return <div className="chronicle-compare">
        <button type="button" aria-expanded={compare} onClick={() => setCompare(!compare)}>对比所选里程碑与最新版本</button>
        {compare && <VersionComparison before={summary(commits.filter(node => node.iso <= current.iso))} after={summary(commits)}/>}
      </div>;
    }}/>}
  </section>;
}
