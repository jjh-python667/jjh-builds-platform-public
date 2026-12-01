import { useCallback, useEffect, useMemo, useState } from "react";
import { apiWithToken, messageFor } from "../api";
import { Radar } from "./ChronicleView";
import { axisCountLabel, projectRadar, type RadarSnapshotInput } from "./radar-frame";
import { Choice } from "../ui";

const path = "/v2/admin/evolution";
type Entry = { seq: number; phase: string; summary: string; decision: string; scope: string[]; occurred_at: string; evidence: { label: string; href: string }[] };
type Timeline = { items: Entry[]; next_before: number | null; projection_error: string | null };
type AxisEvidence = { id: string; label: string; weight: number; status: string; value: number | null; detail?: string;
  trace_id?: string; contribution?: number };
type SnapshotAxis = {
  id: string; label: string; score: number; delta: number | null; coverage: number; status?: string;
  evidence: AxisEvidence[];
};
type Snapshot = {
  snapshot_id: number; computed_at: string; previous_snapshot_id: number | null;
  scoring_version?: string; rubric_version?: number;
  dimensions?: RadarSnapshotInput["dimensions"];
  pending_dimensions?: RadarSnapshotInput["pending_dimensions"];
  axes: SnapshotAxis[];
  recommendations: { dimension: string; label: string; proposal: string; assigned_to: string }[];
};
type Job = { job_id: string; title: string; assigned_to: string; status: string; approval_id: string | null; push_status: string | null;
  result: { before_score?: number; after_score?: number; detail?: string; intent?: string;
    reason?: string; h_before?: number | null; h_after?: number | null; released?: boolean } | null };
type RadarState = { latest: Snapshot | null; history: Snapshot[]; next_before: number | null; jobs: Job[]; can_request: boolean; push: string; background_error: string | null };
const jobsStatus: Record<string,string> = { awaiting_approval: "待独立审批", queued: "待执行", running: "执行中", completed: "已复评", rejected: "已拒绝", failed: "执行失败" };

export function EvolutionHistory({ token }: { token: string }) {
  const api = useMemo(() => apiWithToken(token), [token]);
  const [timeline, setTimeline] = useState<Timeline>();
  const [data, setData] = useState<RadarState>();
  const [status, setStatus] = useState("");
  const [busy, setBusy] = useState(false);
  const [comparison, setComparison] = useState<number>();
  const [evidence, setEvidence] = useState<Record<string,string>>({});
  const [approval, setApproval] = useState<string>();
  const [reviewToken, setReviewToken] = useState("");
  const update = useCallback(async (signal?: AbortSignal) => {
    try {
      const [events, radar] = await Promise.all([
        api<Timeline>(path + "/chronicle", { signal }),
        api<RadarState>(path + "/radar", { signal }),
      ]);
      if (!signal?.aborted) { setTimeline(events); setData(radar); }
    } catch (error) {
      if (!signal?.aborted) setStatus(messageFor(error));
    }
  }, [api]);
  useEffect(() => {
    const abort = new AbortController();
    setTimeline(undefined); setData(undefined); setEvidence({}); setReviewToken("");
    void update(abort.signal);
    const timer = window.setInterval(() => { if (!document.hidden) void update(abort.signal); }, 15000);
    return () => { abort.abort(); window.clearInterval(timer); };
  }, [update]);
  async function recompute() {
    setBusy(true); setStatus("");
    try {
      await api(path + "/recompute", { method: "POST" });
      setStatus("已保存新的评估。");
    } catch (err) { setStatus(messageFor(err)); }
    await update();
    setBusy(false);
  }
  async function decide(id: string, approved: boolean) {
    setBusy(true); setStatus("");
    try {
      await apiWithToken(reviewToken)(path + "/approvals/" + id, { method: "POST", body: { approved } });
      setApproval(undefined); setStatus(approved ? "独立批准已记录。" : "已拒绝。");
    } catch (err) { setStatus(messageFor(err)); }
    setReviewToken("");
    await update();
    setBusy(false);
  }
  const latest = data?.latest;
  const baseline = data?.history.find(item => item.snapshot_id === (comparison ?? latest?.previous_snapshot_id));
  const frame = latest ? projectRadar(latest) : null;
  const missing = frame?.progress.items.filter(item => item.missing_receipts.length > 0) ?? [];
  const title = frame ? axisCountLabel(frame.drawn.length) + "进化雷达" : "进化雷达";
  return <section className="chronicle-phase" aria-label={title}>
    <header className="chronicle-header"><h2>{title}</h2>
      {data?.can_request && <button disabled={busy} onClick={() => void recompute()}>重新计算</button>}</header>
    {(status || timeline?.projection_error || data?.background_error) &&
      <p role="status">{status || timeline?.projection_error || data?.background_error}</p>}
    {latest && <div className="chronicle-chart-side">
      <p>快照 #{latest.snapshot_id} · <time dateTime={latest.computed_at}>{new Date(latest.computed_at).toLocaleString()}</time></p>
    <Choice label="对照快照" value={baseline ? String(baseline.snapshot_id) : ""} placeholder="暂无对照"
      onChange={value => setComparison(Number(value))} disabled={data.history.length < 2}
      options={data.history.filter(snapshot => snapshot.snapshot_id !== latest.snapshot_id).map(snapshot =>
        ({ value: String(snapshot.snapshot_id), label: "#" + snapshot.snapshot_id + " · " + new Date(snapshot.computed_at).toLocaleString() }))}/>
      <Radar current={latest} baseline={baseline ?? latest} baselineLabel="对照快照轮廓"/>
      {missing.length > 0 && <details className="chronicle-disclosure" data-styled-control="">
        <summary>查看激活条件缺口</summary>
        <ul>{missing.map(item => <li key={item.id}>{item.label}
          <ul>{item.missing_receipts.map((receipt, index) => <li key={index}>{receipt}</li>)}</ul>
        </li>)}</ul>
      </details>}
      <ul>{frame?.drawn.map(axis => {
        const evidence = latest.axes.find(item => item.id === axis.id)?.evidence ?? [];
        return <li key={axis.id}><details className="chronicle-disclosure" data-styled-control="">
        <summary>{axis.label} · {axis.score == null ? "未采样" : axis.score + " 分"} · {axis.status === "待复验" ? "待复验 · " : axis.status === "未采样" ? "未采样 · " : ""}{axis.delta === null ? "首次" : axis.delta > 0 ? "+" + axis.delta : axis.delta} · 证据覆盖 {axis.coverage == null ? "—" : axis.coverage + "%"}</summary>
        <ul>{evidence.map(check => <li key={check.id}>
          {check.label} · 权重 {check.weight} · {check.status === "measured" ? check.value :
            check.status === "stale" ? "已过期" : check.status === "future" ? "时间待核验" : "缺少证据"}
          {check.contribution != null && " · 计入 " + check.contribution.toFixed(2) + " 分"}
          {check.trace_id && <> · <code title={check.trace_id}>{check.trace_id.slice(0, 10)}</code></>}
          {check.detail && " · " + check.detail}
        </li>)}</ul>
      </details></li>;
      })}</ul>
      {data.next_before && <button onClick={async () => {
        try {
          const older = await api<RadarState>(path + "/radar?before=" + data.next_before);
          setData(current => current && ({ ...current, history: [...current.history, ...older.history], next_before: older.next_before }));
        } catch (error) { setStatus(messageFor(error)); }
      }}>加载更早的评估</button>}
      <h3>改进建议</h3>
      <ul>{latest.recommendations.map(item => <li key={item.dimension}>{item.label} · {item.proposal} · {item.assigned_to}</li>)}</ul>
    </div>}
    {data && <><h3>子机器人任务</h3><p>手机推送 {data.push}</p>
      <ul>{data.jobs.map(job => <li key={job.job_id} id={job.approval_id ? "evolution-approval-" + job.approval_id : "evolution-job-" + job.job_id}>
        <p>{job.title} · {job.assigned_to} · {jobsStatus[job.status] ?? job.status}</p>
        {job.result && (job.result.intent ?
          <p>{job.result.intent} · h {job.result.h_before ?? "—"} → {job.result.h_after ?? "—"} · {job.result.released === false ? "复核已记录，保持拦截" : job.result.reason}</p> :
          <p>{job.result.before_score} → {job.result.after_score} · {job.result.detail}</p>)}
        {job.approval_id && job.status === "awaiting_approval" &&
          <button onClick={() => { setApproval(job.approval_id ?? undefined); setReviewToken(""); }}>独立复核</button>}
        {job.approval_id && approval === job.approval_id && <div>
          <label>独立复核凭据 <input type="password" value={reviewToken} onChange={e => setReviewToken(e.target.value)} /></label>
          <button disabled={!reviewToken || busy} onClick={() => { if (confirm(job.result?.intent ? "确认记录本次独立复核？" : "批准系统写任务？")) void decide(approval, true); }}>
            {job.result?.intent ? "确认拦截记录" : "批准"}</button>
          <button disabled={!reviewToken || busy} onClick={() => void decide(approval, false)}>拒绝</button>
        </div>}
      </li>)}</ul></>}
    <h3>里程碑与自动复评</h3>
    <ol>{timeline?.items.map(entry => <li key={entry.seq}>
      <details className="chronicle-disclosure" data-styled-control=""><summary>{new Date(entry.occurred_at).toLocaleString()} · {entry.phase} · {entry.summary}</summary>
        <p>{entry.decision}</p><p>{entry.scope.join("、")}</p>
        {entry.evidence.map(link => <div key={link.href}>
          {link.href.startsWith("/v2/") ? <><button onClick={async () => {
            try {
              const result = await api<{ text?: string }>(link.href);
              setEvidence(old => ({ ...old, [link.href]: result.text ?? JSON.stringify(result, null, 2) }));
            } catch (error) { setStatus(messageFor(error)); }
          }}>{link.label}</button>{evidence[link.href] && <pre>{evidence[link.href]}</pre>}</> :
          <a href={link.href.replace("/v24/#evolution-job-", "/?chronicle#evolution-job-")} rel="noreferrer">{link.label}</a>}
        </div>)}
      </details>
    </li>)}</ol>
    {timeline?.next_before && <button onClick={async () => {
      try {
        const older = await api<Timeline>(path + "/chronicle?before=" + timeline.next_before);
        setTimeline(current => current && ({ ...older, items: [...current.items, ...older.items] }));
      } catch (error) { setStatus(messageFor(error)); }
    }}>加载更多里程碑</button>}
  </section>;
}
