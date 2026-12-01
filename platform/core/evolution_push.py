"""Local approval links and GrokBot operational handoff notices."""

from .notification_receipts import NotificationLedger, notifications_ready


class EvolutionPush:
    def __init__(self, inbox=None):
        self.ledger = NotificationLedger(inbox) if inbox is not None else NotificationLedger()
        self.mailbox = self.ledger.mailbox if inbox is not None else None

    @property
    def state(self):
        return "local_file" if self.ready() else "disabled"

    @staticmethod
    def link(approval_id):
        return "/?chronicle#evolution-approval-" + approval_id

    def ready(self):
        return notifications_ready(self.ledger.root) if self.ledger.root is not None else False

    def recover_on_restart(self):
        return self.ledger.recover_on_restart()

    def poll(self):
        return self.ledger.poll()

    def start_notice(self, job_id, detail):
        return self.ledger.notify("start_notice", job_id, "18767 启动通知", [
            f"作业 {job_id} 已进入可执行状态。",
            detail,
        ], ["写回配对的已读回执。"], job_id=job_id)

    def alert(self, key, title, lines):
        return self.ledger.notify("alert", key, title, list(lines), ["写回配对的已读回执。"])

    def risk_handoff(self, vm_id, job_id):
        record = self.ledger.notify("takeover", job_id, "18767 人工接管", [
            f"单机 {vm_id} 的作业 {job_id} 已进入 RISK_PAUSED。",
            "告知操作员。后续机器保持暂停，由人工检查并登记接管。",
        ], ["写回配对的已读回执。"], job_id=job_id, vm_id=vm_id, task_seed="18767:risk:" + job_id)
        return record.get("task_id") if record and record.get("request_delivered") else None

    def goal_review(self, vm_id, approval_id):
        record = self.approval(None, approval_id, None, vm_id=vm_id, title="18767 单机目标复核", lines=[
            f"复核 {vm_id} 的只读客体巡检请求 {approval_id}。",
            f"使用独立复核身份调用本机 /v2/admin/evolution/approvals/{approval_id}，按实况批准或拒绝。",
        ])
        return record.get("task_id") if record and record.get("request_delivered") else None

    def approval(self, job_id, approval_id, requested_by, **extra):
        title = extra.pop("title", "18767 独立审批")
        lines = extra.pop("lines", [
            f"作业 {job_id or '-'} 请求独立复核，审批单 {approval_id}。",
            f"请求方为 {requested_by or '未知'}。使用独立复核身份调用本机 /v2/admin/evolution/approvals/{approval_id}，正文精确为 {{\"approved\": true}}。",
        ])
        return self.ledger.notify("approval", approval_id, title, lines, ["写回配对回执。"],
                                  job_id=job_id, approval_id=approval_id, requested_by=requested_by,
                                  task_seed=extra.pop("task_seed", "18767:goal:" + approval_id), **extra)

    def acceptance(self, job_id, approval_id, reviewed_by):
        return self.ledger.notify("acceptance_broadcast", f"accept:{approval_id}", "18767 验收播报", [
            f"审批单 {approval_id} 已由 {reviewed_by} 独立复核。",
            f"作业 {job_id or '-'} 不得由同主体自审推进。",
        ], ["写回配对的已读回执。"], job_id=job_id, approval_id=approval_id, reviewed_by=reviewed_by)

    def collect_receipt(self, kind, dedup_key):
        return self.ledger.collect_receipt(kind, dedup_key)

    def mark_approval_completed(self, approval_id):
        return self.ledger.mark_approval_completed(approval_id)
