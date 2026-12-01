"""Local GrokBot notification dedup, timeout, restart recovery, and error receipts."""

from contextlib import closing
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from secrets import token_urlsafe
from uuid import uuid4

import pytest

from core.evolution import Evolution
from core.evolution_model import ACTIONS, ERA_ASCEND
from core.evolution_push import EvolutionPush
from core.grokbot_mailbox import GrokBotMailbox, TASK_LIMIT
from core.notification_receipts import (
    NotificationLedger,
    notifications_ready,
    receipt_advances_approval,
)
from core.service import APIError, Platform
from core.v24_platform import PlatformV24
ROOT = Path(__file__).resolve().parents[1]
SHANGHAI = timezone(timedelta(hours=8))

def clock_2026(hour=13):
    return datetime(2026, 11, 30, hour, tzinfo=SHANGHAI).timestamp()


def _inbox(tmp_path, writable=True):
    root = tmp_path / "grokbot"
    (root / "tasks" / "to-grok").mkdir(parents=True)
    (root / "results").mkdir()
    (root / "protocol-v0.2.md").write_text("test protocol", encoding="utf-8")
    if not writable:
        (root / "tasks" / "to-grok").chmod(0o500)
        (root / "results").chmod(0o500)
    return root


def _receipt(root, task_id, *, status="completed", summary="已读", **extra):
    payload = {"protocol": "codex-grok-tasks/1", "task_id": task_id, "from": "grok-bot",
               "to": "codex", "status": status, "summary": summary}
    payload.update(extra)
    path = root / "results" / f"{task_id}.json"
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return path


def test_directory_writable_and_ready_are_recorded(tmp_path):
    root = _inbox(tmp_path)
    assert notifications_ready(root) is True
    ledger = NotificationLedger(root, clock=lambda: 1_000.0, timeout_seconds=30)
    record = ledger.notify("start_notice", "boot-1", "18767 启动通知", ["开始验收。"], ["写回配对回执。"])
    assert record["directory_writable"] is True
    assert record["request_delivered"] is True
    assert record["receiver_responded"] is False
    assert record["approval_completed"] is False
    assert record["status"] == "delivered"
    assert (root / "tasks" / "to-grok" / f"{record['task_id']}.json").is_file()


def test_dedup_replays_same_notice_and_conflicts_on_title_change(tmp_path):
    root = _inbox(tmp_path)
    ledger = NotificationLedger(root, clock=lambda: 1_000.0)
    first = ledger.notify("alert", "disk", "18767 告警", ["磁盘偏低。"], ["写回配对回执。"])
    again = ledger.notify("alert", "disk", "18767 告警", ["磁盘偏低。"], ["写回配对回执。"])
    assert first["task_id"] == again["task_id"]
    assert len(list((root / "tasks" / "to-grok").glob("*.json"))) == 1
    with pytest.raises(APIError, match="NOTIFICATION_DEDUP_CONFLICT"):
        ledger.notify("alert", "disk", "18767 另一告警", ["不同正文。"], ["写回配对回执。"])


def test_timeout_retry_and_restart_recovery_do_not_double_send(tmp_path):
    root = _inbox(tmp_path)
    now = [1_000.0]
    ledger = NotificationLedger(root, clock=lambda: now[0], timeout_seconds=10, retry_backoff=5, max_attempts=3)
    record = ledger.notify("takeover", "job-1", "18767 人工接管", ["请接管。"], ["写回配对回执。"])
    task_id = record["task_id"]
    now[0] = 1_020.0
    timed = ledger.collect_receipt("takeover", "job-1")
    assert timed["status"] == "timeout" and timed["retry_state"] == "scheduled"
    now[0] = 1_026.0
    retried = ledger.retry_due()
    assert retried and retried[0]["task_id"] == task_id
    assert retried[0]["status"] == "delivered" and retried[0]["last_error"] is None
    assert len(list((root / "tasks" / "to-grok").glob("*.json"))) == 1
    restarted = NotificationLedger(root, clock=lambda: now[0], timeout_seconds=10, retry_backoff=5, max_attempts=3)
    recovered = restarted.recover_on_restart()
    assert any(item["task_id"] == task_id for item in recovered)
    assert len(list((root / "tasks" / "to-grok").glob("*.json"))) == 1
    _receipt(root, task_id, summary="已接管")
    seen = restarted.collect_receipt("takeover", "job-1")
    assert seen["receiver_responded"] is True and seen["receipt_ok"] is True
    assert seen["approval_completed"] is False


class _DownMailbox(GrokBotMailbox):
    def __init__(self, root):
        super().__init__(root)
        self.fail = False

    def submit(self, title, instructions, acceptance, *, task_id=None):
        if self.fail:
            raise APIError(503, "GROKBOT_INBOX_UNAVAILABLE")
        return super().submit(title, instructions, acceptance, task_id=task_id)


def test_scheduled_retry_after_a_delivered_notice_is_not_swallowed(tmp_path):
    root = _inbox(tmp_path)
    mailbox = _DownMailbox(root)
    now = [1_000.0]
    ledger = NotificationLedger(mailbox, clock=lambda: now[0], timeout_seconds=10, retry_backoff=5, max_attempts=3)
    assert ledger.notify("alert", "disk", "18767 告警", ["磁盘偏低。"], ["写回配对回执。"])["status"] == "delivered"
    now[0] = 1_020.0
    assert ledger.collect_receipt("alert", "disk")["status"] == "timeout"
    mailbox.fail = True
    now[0] = 1_026.0
    stalled = ledger.retry_due()
    assert stalled[0]["status"] == "retrying" and stalled[0]["attempts"] == 2
    assert stalled[0]["request_delivered"] is True
    mailbox.fail = False
    now[0] = stalled[0]["next_retry_at"] + 1
    resumed = ledger.retry_due()
    assert resumed[0]["attempts"] == 3
    assert resumed[0]["status"] == "delivered" and resumed[0]["last_error"] is None
    assert len(list((root / "tasks" / "to-grok").glob("*.json"))) == 1


@pytest.mark.parametrize("instructions,acceptance", [(["原始说明"], ["原始验收"]), ([], [])])
def test_retry_recreates_a_missing_task_with_the_exact_payload(tmp_path, instructions, acceptance):
    mailbox = GrokBotMailbox(_inbox(tmp_path))
    now = [1_000.0]
    ledger = NotificationLedger(mailbox, clock=lambda: now[0], timeout_seconds=10, retry_backoff=5)
    first = ledger.notify("alert", "disk", "告警", instructions, acceptance)
    task = mailbox.inbox / f"{first['task_id']}.json"
    original = json.loads(task.read_text(encoding="utf-8"))
    original.pop("created_at")
    task.unlink()
    now[0] = 1_010.0
    assert ledger.poll()[0]["status"] == "timeout"
    now[0] = 1_015.0
    retried, = ledger.poll()
    assert retried["status"] == "delivered" and retried["task_id"] == first["task_id"]
    rewritten = json.loads(task.read_text(encoding="utf-8"))
    rewritten.pop("created_at")
    assert rewritten == original


@pytest.mark.parametrize("problem", ["malformed", "recipient", "instructions", "over-limit", "missing-field"])
def test_retry_keeps_an_inbox_conflict_visible(tmp_path, problem):
    mailbox = GrokBotMailbox(_inbox(tmp_path))
    now = [1_000.0]
    ledger = NotificationLedger(mailbox, clock=lambda: now[0], timeout_seconds=10, retry_backoff=5)
    first = ledger.notify("alert", "disk", "告警", ["原始说明"], ["原始验收"])
    task = mailbox.inbox / f"{first['task_id']}.json"
    original = task.read_bytes()
    changed = json.loads(original)
    if problem == "recipient":
        changed["to"] = "other"
    elif problem == "instructions":
        changed["instructions"] = ["不同的任务"]
    elif problem == "missing-field":
        del changed["parent_task_id"]
    damaged = b"{" if problem == "malformed" else json.dumps(changed).encode("utf-8")
    if problem == "over-limit":
        damaged = original.ljust(TASK_LIMIT + 1) + b"invalid trailing content"
    task.write_bytes(damaged)
    now[0] = 1_010.0
    assert ledger.poll()[0]["status"] == "timeout"
    now[0] = 1_015.0
    retry, = ledger.poll()
    assert retry["status"] == "retrying" and retry["last_error"] == "GROKBOT_MAILBOX_CONFLICT"
    assert retry["next_retry_at"] == 1_020.0
    assert task.read_bytes() == damaged
    task.write_bytes(original)
    now[0] = 1_020.0
    resumed, = ledger.poll()
    assert resumed["status"] == "delivered" and resumed["attempts"] == 3
    assert resumed["last_error"] is None and task.read_bytes() == original


@pytest.mark.parametrize("problem", [None, "missing", "malformed", "recipient", "over-limit", "missing-field"])
def test_restart_recovers_legacy_payload_only_from_the_matching_task(tmp_path, problem):
    mailbox = GrokBotMailbox(_inbox(tmp_path))
    now = [1_000.0]
    options = dict(clock=lambda: now[0], timeout_seconds=10, retry_backoff=5)
    ledger = NotificationLedger(mailbox, **options)
    first = ledger.notify("alert", "disk", "告警", ["原始说明"], ["原始验收"])
    task = mailbox.inbox / f"{first['task_id']}.json"
    now[0] = 1_010.0
    assert ledger.poll()[0]["status"] == "timeout"
    index = json.loads(ledger.path.read_text(encoding="utf-8"))
    del index["items"]["alert:disk"]["instructions"]
    del index["items"]["alert:disk"]["acceptance"]
    ledger.path.write_text(json.dumps(index), encoding="utf-8")
    original = task.read_bytes()
    if problem == "missing":
        task.unlink()
    elif problem == "malformed":
        task.write_bytes(b"{")
    elif problem == "recipient":
        task.write_text(json.dumps(dict(json.loads(original), to="other")), encoding="utf-8")
    elif problem == "over-limit":
        task.write_bytes(original.ljust(TASK_LIMIT + 1) + b"invalid trailing content")
    elif problem == "missing-field":
        changed = json.loads(original)
        del changed["parent_task_id"]
        task.write_text(json.dumps(changed), encoding="utf-8")
    now[0] = 1_015.0
    restarted = NotificationLedger(mailbox, **options)
    recovered, = restarted.recover_on_restart()
    if problem is None:
        assert recovered["status"] == "delivered" and task.read_bytes() == original
        assert recovered["instructions"] == ["原始说明"] and recovered["acceptance"] == ["原始验收"]
        task.unlink()
        now[0] = 1_025.0
        assert restarted.poll()[0]["status"] == "timeout"
        now[0] = 1_030.0
        assert restarted.poll()[0]["status"] == "delivered"
        assert json.loads(task.read_bytes())["instructions"] == ["原始说明"]
    else:
        expected = "NOTIFICATION_PAYLOAD_UNAVAILABLE" if problem == "missing" else "GROKBOT_MAILBOX_CONFLICT"
        assert recovered["status"] == "retrying" and recovered["last_error"] == expected
        assert "instructions" not in recovered and "acceptance" not in recovered
        if problem == "missing":
            now[0] = 1_020.0
            exhausted, = restarted.poll()
            assert exhausted["status"] == "failed" and exhausted["retry_state"] == "exhausted"
            assert exhausted["last_error"] == expected and not task.exists()


def test_scheduled_retry_survives_an_unavailable_inbox(tmp_path):
    mailbox = GrokBotMailbox(_inbox(tmp_path))
    now = [1_000.0]
    ledger = NotificationLedger(mailbox, clock=lambda: now[0], timeout_seconds=10, retry_backoff=5)
    ledger.notify("alert", "disk", "告警", ["原始说明"], [])
    now[0] = 1_010.0
    assert ledger.poll()[0]["status"] == "timeout"
    mailbox.protocol.unlink()
    now[0] = 1_015.0
    retry, = ledger.poll()
    assert retry["status"] == "retrying" and retry["last_error"] == "GROKBOT_INBOX_UNAVAILABLE"
    mailbox.protocol.write_text("test protocol", encoding="utf-8")
    now[0] = 1_020.0
    resumed, = ledger.poll()
    assert resumed["status"] == "delivered" and resumed["attempts"] == 3


def test_oversized_submission_does_not_leave_an_inbox_file(tmp_path):
    mailbox = GrokBotMailbox(_inbox(tmp_path))
    with pytest.raises(APIError, match="GROKBOT_TASK_TOO_LARGE"):
        mailbox.submit("fixture", ["多" * TASK_LIMIT], [])
    assert tuple(mailbox.inbox.iterdir()) == ()


def test_push_state_requires_writable_directories(tmp_path, monkeypatch):
    push = EvolutionPush(_inbox(tmp_path))
    assert push.state == "local_file"
    monkeypatch.setattr("core.notification_receipts.directory_is_writable", lambda _: False)
    assert push.state == "disabled" and not push.ready()


def test_evolution_tick_retries_and_projects_receipts_without_deciding(tmp_path, monkeypatch):
    inbox = _inbox(tmp_path)
    now = [clock_2026(15)]
    push = EvolutionPush(inbox)
    push.ledger.clock = lambda: now[0]
    push.ledger.timeout_seconds = 10
    push.ledger.retry_backoff = 5
    with closing(Platform(tmp_path / "platform")) as platform:
        gateway = PlatformV24(platform, clock=lambda: now[0], tokens={"operator": token_urlsafe(32)})
        engine = Evolution(gateway, ROOT, type("Host", (), {"root": tmp_path})(), push=push)
        for name in ("poll_audit", "_refresh", "run_one", "publish"):
            monkeypatch.setattr(engine, name, lambda *args: None)
        with gateway.transaction() as db:
            job = engine._queue(db, ERA_ASCEND, "delivery", "notification-tick", "operator")
        approval = push.ledger.get("approval", job["approval_id"])
        assert approval["status"] == "delivered"
        now[0] += 10
        engine.tick()
        with gateway.transaction() as db:
            assert engine._job(db, job["job_id"])["push_status"] == "timeout"
        now[0] += 5
        engine.tick()
        with gateway.transaction() as db:
            row = engine._job(db, job["job_id"])
            assert row["push_status"] == "delivered" and row["push_attempts"] == 2
        _receipt(inbox, approval["task_id"])
        engine.tick()
        with gateway.transaction() as db:
            row = engine._job(db, job["job_id"])
            assert row["push_status"] == "received"
            assert row["status"] == "awaiting_approval" and row["reviewed_by"] is None


def test_error_receipt_cannot_advance_an_approval_ticket(tmp_path):
    root = _inbox(tmp_path)
    tokens = {role: token_urlsafe(32) for role in ("operator", "chatgpt-review")}
    platform = Platform(tmp_path / "platform")
    gateway = PlatformV24(platform, tokens=tokens, clock=lambda: clock_2026(15), enable_v40=True)
    push = EvolutionPush(root)
    engine = Evolution(gateway, ROOT, type("Host", (), {"clones": None, "root": tmp_path, "path_guard": lambda self, path: path})(), push=push)
    with gateway.transaction() as db:
        job = engine._queue(db, ACTIONS["archive_runtime"], "delivery", "notice-approval-1", "operator")
    approval_id = job["approval_id"]
    record = push.ledger.get("approval", approval_id)
    assert record and record["request_delivered"] is True
    assert job["status"] == "awaiting_approval" and job["reviewed_by"] is None
    _receipt(root, record["task_id"], status="failed", summary="投递失败")
    collected = push.collect_receipt("approval", approval_id)
    assert collected["receiver_responded"] is True
    assert collected["receipt_ok"] is False
    assert collected["approval_completed"] is False
    assert collected["status"] == "receipt_error"
    assert receipt_advances_approval(collected) is False
    with gateway.transaction() as db:
        row = engine._job(db, job["job_id"])
    assert row["status"] == "awaiting_approval" and row["reviewed_by"] is None
    # Forged completed receipt still cannot flip the ticket; only the official decide contract can.
    _receipt(root, record["task_id"], status="completed", summary="伪造完成")
    collected = push.collect_receipt("approval", approval_id)
    assert collected["receipt_ok"] is True
    assert receipt_advances_approval(collected) is False
    with gateway.transaction() as db:
        row = engine._job(db, job["job_id"])
    assert row["status"] == "awaiting_approval" and row["reviewed_by"] is None
    decided = engine.decide(tokens["chatgpt-review"], approval_id, {"approved": True})
    assert decided["requested_by"] == "operator" and decided["reviewed_by"] == "chatgpt-review"
    assert decided["status"] == "queued"
    marked = push.mark_approval_completed(approval_id)
    assert any(item["approval_completed"] is True for item in marked)


def test_self_review_and_invalid_callback_leave_ticket_pending(tmp_path):
    tokens = {role: token_urlsafe(32) for role in ("operator", "chatgpt-review")}
    platform = Platform(tmp_path / "platform")
    gateway = PlatformV24(platform, tokens=tokens, clock=lambda: clock_2026(16), enable_v40=True)
    engine = Evolution(gateway, ROOT, type("Host", (), {"clones": None, "root": tmp_path})(), push=EvolutionPush())
    with gateway.transaction() as db:
        job = engine._queue(db, ACTIONS["archive_runtime"], "delivery", "self-review-1", "operator")
    approval_id = job["approval_id"]
    with pytest.raises(APIError, match="FORBIDDEN"):
        engine.decide(tokens["operator"], approval_id, {"approved": True})
    with gateway.transaction() as db:
        own = engine._queue(db, ACTIONS["archive_runtime"], "safety", "self-review-2", "chatgpt-review")
    with pytest.raises(APIError, match="EVOLUTION_SELF_APPROVAL"):
        engine.decide(tokens["chatgpt-review"], own["approval_id"], {"approved": True})
    with pytest.raises(APIError, match="INVALID_APPROVAL"):
        engine.decide(tokens["chatgpt-review"], approval_id, {"approved": "yes"})
    first = engine.decide(tokens["chatgpt-review"], approval_id, {"approved": True})
    again = engine.decide(tokens["chatgpt-review"], approval_id, {"approved": True})
    assert first["reviewed_by"] == again["reviewed_by"] == "chatgpt-review"
    with pytest.raises(APIError, match="EVOLUTION_APPROVAL_DECIDED"):
        engine.decide(tokens["chatgpt-review"], approval_id, {"approved": False})
    with gateway.transaction() as db:
        row = engine._job(db, job["job_id"])
    assert row["status"] == "queued" and row["reviewed_by"] == "chatgpt-review"


def test_push_without_inbox_stays_disabled_and_records_stages():
    push = EvolutionPush()
    assert push.state == "disabled"
    record = push.approval("evj_x", "eva_x", "operator")
    assert record["directory_writable"] is False
    assert record["request_delivered"] is False
    assert record["receiver_responded"] is False
    assert record["approval_completed"] is False
    assert record["status"] == "disabled"
