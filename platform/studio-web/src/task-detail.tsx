import { useMemo, useState } from "react";
import type { FormEvent } from "react";
import { ApiError, apiWithToken, messageFor, useResource, antigravityTaskPath } from "./api";
import type { AntigravityTaskDetail, TaskActor, TaskFence, TaskTestReceipt } from "./types";
import { Button, Field, Loading, Modal, Notice } from "./ui";
import { RelayDecisionDeck } from "./decision-deck";

function parseReceipt(raw: string): TaskTestReceipt {
  const value = JSON.parse(raw);
  if (!value || typeof value !== "object" || Array.isArray(value) ||
      typeof value.runner !== "string" || !value.runner.trim() ||
      typeof value.log_text !== "string" || !value.log_text.trim() ||
      !["exit_code", "executed", "passed", "failed", "skipped"].every(key =>
        Number.isSafeInteger(value[key]) && value[key] >= 0)) {
    throw new Error("Invalid test receipt");
  }
  const { runner, exit_code, executed, passed, failed, skipped, log_text } = value;
  return { runner, exit_code, executed, passed, failed, skipped, log_text };
}

export function AntigravityTaskDrawer({ taskId, project, claimReceipts, onClaim, onClose, onChange }: {
  taskId: string; project?: string; claimReceipts?: Record<string, TaskFence | undefined>;
  onClaim: (actor: string, fence?: TaskFence) => void; onClose: () => void; onChange: () => void;
}) {
  const [session, setSession] = useState<{ token: string; actor: TaskActor }>();
  const claim = session ? claimReceipts?.[session.actor.subject_id] : undefined;
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const api = useMemo(() => apiWithToken(session?.token, () => {
    setSession(undefined);
    setError("任务操作会话已失效，请重新连接。");
  }), [session]);
  const path = antigravityTaskPath(taskId);
  const detail = useResource<AntigravityTaskDetail>(api, session ? path + "/timeline" : null);
  const task = detail.data?.task;
  const permitted = session && task?.task_id === taskId &&
    (!project || project === task.project_id) && session.actor.project_grants.includes(task.project_id) &&
    detail.data?.current_subject?.subject_id === session.actor.subject_id;
  const permissions = permitted && !detail.pending && !detail.error ? detail.data?.task_permissions : undefined;
  const fence = detail.data?.delivery;
  const canDeliver = permissions?.can_deliver === true && claim && fence?.attempt_id === claim.attempt_id &&
    fence.generation === claim.generation;

  async function connect(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (busy) return;
    const form = event.currentTarget;
    const token = String(new FormData(form).get("token") || "").trim();
    form.reset();
    if (!token) return;
    setBusy(true);
    setError("");
    setNotice("");
    try {
      const actor = await apiWithToken(token)<TaskActor>("/v2/me");
      if (!actor.subject_id || !Array.isArray(actor.project_grants) ||
          !actor.project_grants.length || (project && !actor.project_grants.includes(project))) {
        setError("此凭据没有目标项目授权。");
        return;
      }
      setSession({ token, actor });
    } catch (reason) {
      setError(reason instanceof ApiError && reason.status === 401 ? "任务凭据无效或已失效，请重新连接。" : messageFor(reason));
    } finally { setBusy(false); }
  }

  async function submit(url: string, body: unknown, action: "approval" | "claim" | "deliver" | "review") {
    if (!session || !permissions || busy) return;
    setBusy(true);
    setError("");
    setNotice("");
    try {
      const result = await api<Partial<TaskFence> & { verifier_status?: string }>(url, { method: "POST", body });
      if (action === "claim") {
        const { attempt_id, generation } = result;
        if (typeof attempt_id === "string" && attempt_id && typeof generation === "number" &&
            Number.isSafeInteger(generation) && generation > 0) {
          onClaim(session.actor.subject_id, { attempt_id, generation });
          setNotice("已领取，请使用本次领取的围栏提交交付。");
        } else {
          onClaim(session.actor.subject_id);
          setError("领取回执缺少执行围栏，交付已停用。");
        }
      } else if (action === "deliver") {
        onClaim(session.actor.subject_id);
        if (result.verifier_status === "SUCCESS") setNotice("交付已提交，等待独立复核。");
        else setError("交付未通过验证，请查看最新任务状态。");
      } else {
        setNotice(action === "approval" ? "审批决定已保存。" : "独立复核决定已保存。");
      }
      detail.reload();
      onChange();
    } catch (reason) {
      if (reason instanceof ApiError && reason.status === 409) {
        setError("任务状态或执行围栏已变化。已刷新，请核对后重新确认。");
        detail.reload();
        onChange();
      } else {
        setError(reason instanceof ApiError && reason.status === 401 ? "任务操作会话已失效，请重新连接。" : messageFor(reason));
        if (reason instanceof ApiError && reason.status === 403) detail.reload();
      }
    } finally { setBusy(false); }
  }

  function deliver(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!canDeliver || !claim) return;
    const data = new FormData(event.currentTarget);
    let testReceipt: TaskTestReceipt;
    try { testReceipt = parseReceipt(String(data.get("test_receipt"))); }
    catch { setError("请填写完整的真实测试回执 JSON，包含执行结果和日志。"); return; }
    const lines = (field: string) => String(data.get(field) || "").split(/\r?\n/).map(line => line.trim()).filter(Boolean);
    if (!lines("artifact_paths").length || !String(data.get("summary") || "").trim()) {
      setError("请填写交付摘要和实际产物路径。");
      return;
    }
    void submit(path + "/deliver", {
      ...claim, summary: String(data.get("summary")).trim(), artifact_paths: lines("artifact_paths"),
      repro_commands: lines("repro_commands"), test_receipt: testReceipt,
    }, "deliver");
  }

  return <Modal open drawer title="反重力任务详情" description={taskId}
    onOpenChange={open => { if (!open && !busy) onClose(); }}>
    {error && <Notice>{error}</Notice>}
    {notice && <Notice kind="success">{notice}</Notice>}
    {!session ? <form className="dialog-form" onSubmit={connect}>
      <Field label="任务操作凭据"><input name="token" type="password" autoComplete="new-password" required /></Field>
      <Button type="submit" disabled={busy}>连接任务身份</Button>
    </form> : <>
      <div className="dialog-actions">
        <span>{session.actor.name || session.actor.subject_id}</span>
        <Button disabled={busy} onClick={() => { setSession(undefined); setNotice(""); setError(""); }}>断开任务身份</Button>
        <Button disabled={busy || detail.pending} onClick={detail.reload}>刷新任务</Button>
      </div>
      {detail.error && <Notice>{detail.error}</Notice>}
      {detail.pending && <Loading />}
      {task && !permitted && <Notice>任务或项目授权无法确认。</Notice>}
      {permitted && task && <>
        <h3>{task.title}</h3><p>{task.project_id} · {task.state}</p>
      </>}
      {!detail.pending && !detail.error && !permissions && <Notice kind="info">任务操作权限尚未确认。</Notice>}
      {permissions?.can_approve === true && task && Number.isSafeInteger(task.revision) && <div className="dialog-actions">
        <Button disabled={busy} onClick={() => void submit("/v2/tasks/" + taskId + "/approval", { approved: true, revision: task.revision }, "approval")}>批准任务</Button>
        <Button disabled={busy} onClick={() => void submit("/v2/tasks/" + taskId + "/approval", { approved: false, revision: task.revision }, "approval")}>拒绝任务</Button>
      </div>}
      {permissions && task && session.actor.subject_id === "operator" &&
        ["awaiting_approval", "queued", "rework", "running", "failed", "needs_reconciliation",
          "awaiting_reassignment", "awaiting_review"].includes(task.state) &&
        <RelayDecisionDeck api={api} taskPath={path} revision={task.revision}
          onChange={() => { detail.reload(); onChange(); }} />}
      {permissions?.can_claim === true && <Button disabled={busy} onClick={() => void submit(path + "/claim", {}, "claim")}>领取任务</Button>}
      {permissions?.can_deliver === true && !canDeliver && <Notice kind="info">交付需要与当前任务一致的本次领取回执。</Notice>}
      {claim && permitted && <form className="dialog-form" onSubmit={deliver}>
        <Field label="交付摘要"><input name="summary" required /></Field>
        <Field label="实际产物路径（每行一个）"><textarea name="artifact_paths" required /></Field>
        <Field label="复跑命令（每行一个）"><textarea name="repro_commands" /></Field>
        <Field label="真实测试回执 JSON" hint="填写 runner、exit_code、executed、passed、failed、skipped 和 log_text。"><textarea name="test_receipt" required /></Field>
        <Button type="submit" disabled={busy || !canDeliver}>提交交付</Button>
      </form>}
      {permissions?.can_review === true && <form className="dialog-form" onSubmit={event => {
        event.preventDefault();
        const data = new FormData(event.currentTarget);
        const summary = String(data.get("summary") || "").trim();
        if (!summary) return;
        void submit("/v2/admin/antigravity/review/" + taskId, { decision: data.get("decision"), summary }, "review");
      }}>
        <Field label="独立复核决定"><select name="decision" defaultValue="" required>
          <option value="" disabled>请选择</option><option value="approved">通过</option>
          <option value="rejected">拒绝</option><option value="blocked">阻塞</option>
        </select></Field>
        <Field label="复核说明"><textarea name="summary" required /></Field>
        <Button type="submit" disabled={busy}>提交独立复核</Button>
      </form>}
    </>}
  </Modal>;
}
