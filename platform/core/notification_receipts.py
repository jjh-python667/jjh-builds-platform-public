"""Local GrokBot notification delivery, receipts, timeout, retry, and restart recovery.

Delivery is file-mailbox only. ntfy and other external push transports stay retired.
Each notice records four stages separately: directory_writable, request_delivered,
receiver_responded, and approval_completed. A mailbox receipt never decides an
approval ticket; error or forged receipts cannot advance job status.
"""

from contextlib import suppress
from copy import deepcopy
from datetime import datetime, timezone, timedelta
import json
import os
from pathlib import Path
from threading import RLock
from time import time
from uuid import UUID, NAMESPACE_URL, uuid4, uuid5

from .grokbot_mailbox import GrokBotMailbox
from .service import APIError

KINDS = ("start_notice", "alert", "takeover", "approval", "acceptance_broadcast")
STAGES = ("directory_writable", "request_delivered", "receiver_responded", "approval_completed")
AWAITING_RECEIPT = {"delivered", "timeout", "retrying", "failed"}
SHANGHAI = timezone(timedelta(hours=8))
LEDGER_NAME = "notification-ledger.json"
PROBE_PREFIX = ".notice-probe-"


def grokbot_inbox_root():
    return Path(os.environ.get("JJH_GROKBOT_INBOX") or Path.home() / ".grokbot" / "codex-grok-bridge")


def mailbox_available(root=None):
    try:
        return GrokBotMailbox(root or grokbot_inbox_root()).available()
    except (APIError, OSError, ValueError, TypeError):
        return False


def directory_is_writable(root=None):
    base = Path(root or grokbot_inbox_root())
    try:
        inbox = base / "tasks" / "to-grok"
        results = base / "results"
        if not inbox.is_dir() or not results.is_dir():
            return False
        return os.access(inbox, os.W_OK) and os.access(results, os.W_OK)
    except OSError:
        return False


def notifications_ready(root=None):
    target = root or grokbot_inbox_root()
    return mailbox_available(target) and directory_is_writable(target)


def _iso(stamp):
    return datetime.fromtimestamp(stamp, SHANGHAI).isoformat()


def _atomic_json(target, document):
    target = Path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    temp = target.with_name(f".{target.name}.{uuid4().hex}.tmp")
    try:
        with temp.open("x", encoding="utf-8", newline="\n") as stream:
            json.dump(document, stream, ensure_ascii=False, indent=2, sort_keys=True)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, target)
    finally:
        temp.unlink(missing_ok=True)


class NotificationLedger:
    def __init__(self, mailbox=None, path=None, *, clock=time, timeout_seconds=120,
                 max_attempts=3, retry_backoff=15):
        if mailbox is not None and not isinstance(mailbox, GrokBotMailbox):
            mailbox = GrokBotMailbox(mailbox)
        self.mailbox = mailbox
        if path is not None:
            self.path = Path(path)
        elif mailbox is not None:
            self.path = mailbox.root / LEDGER_NAME
        else:
            self.path = None
        self.clock = clock
        self.timeout_seconds = timeout_seconds
        self.max_attempts = max_attempts
        self.retry_backoff = retry_backoff
        self._lock = RLock()
        self._items = {}
        self._load()

    @property
    def root(self):
        return None if self.mailbox is None else self.mailbox.root

    def _load(self):
        if self.path is None or not self.path.is_file():
            self._items = {}
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            self._items = {}
            return
        items = raw.get("items") if isinstance(raw, dict) else None
        self._items = dict(items) if isinstance(items, dict) else {}

    def records(self):
        with self._lock:
            return deepcopy(list(self._items.values()))

    def get(self, kind, dedup_key):
        with self._lock:
            item = self._items.get(f"{kind}:{dedup_key}")
            return deepcopy(item) if item else None

    def _probe_writable(self):
        if self.mailbox is None or not self.mailbox.available():
            return False
        probe = self.mailbox.inbox / f"{PROBE_PREFIX}{uuid4().hex}"
        try:
            with probe.open("x", encoding="utf-8", newline="\n") as stream:
                stream.write("ok\n")
                stream.flush()
                os.fsync(stream.fileno())
            return True
        except OSError:
            return False
        finally:
            with suppress(OSError):
                probe.unlink(missing_ok=True)

    def _blank(self, kind, dedup_key, **extra):
        now = float(self.clock())
        record = {
            "kind": kind,
            "dedup_key": dedup_key,
            "task_id": None,
            "directory_writable": False,
            "request_delivered": False,
            "receiver_responded": False,
            "approval_completed": False,
            "receipt_ok": False,
            "status": "disabled",
            "attempts": 0,
            "retry_state": "idle",
            "created_at": now,
            "updated_at": now,
            "created_at_iso": _iso(now),
            "updated_at_iso": _iso(now),
            "timeout_at": None,
            "next_retry_at": None,
            "last_error": None,
        }
        record.update(extra)
        return record

    def _store(self, record):
        now = float(self.clock())
        record["updated_at"] = now
        record["updated_at_iso"] = _iso(now)
        key = f"{record['kind']}:{record['dedup_key']}"
        if self.path is not None:
            _atomic_json(self.path, {"version": 1, "items": {**self._items, key: record}})
        self._items[key] = record
        return deepcopy(record)

    def notify(self, kind, dedup_key, title, instructions, acceptance, **extra):
        if kind not in KINDS:
            raise ValueError("Invalid notification kind")
        if not isinstance(dedup_key, str) or not dedup_key:
            raise ValueError("Invalid dedup key")
        with self._lock:
            existing = self.get(kind, dedup_key)
            if existing and existing.get("title") not in (None, title):
                raise APIError(409, "NOTIFICATION_DEDUP_CONFLICT")
            if existing and existing.get("request_delivered") and existing.get("status") not in {
                "timeout", "failed", "retrying",
            }:
                return existing
            record = existing or self._blank(kind, dedup_key, **extra)
            record["title"] = title
            record.update({key: value for key, value in extra.items() if key not in record or record[key] in (None, "")})
            if not existing or not (existing.get("task_id") or existing.get("attempts")):
                record.setdefault("instructions", list(instructions))
                record.setdefault("acceptance", list(acceptance))
                # Keep the original payload even if the process stops during submission.
                record = self._store(record)
            return self._deliver(record)

    def _delivery_failed(self, record, error):
        record["attempts"] = record.get("attempts", 0) + 1
        exhausted = record["attempts"] >= self.max_attempts
        record["status"] = "failed" if exhausted else "retrying"
        record["retry_state"] = "exhausted" if exhausted else "scheduled"
        record["last_error"] = error
        record["timeout_at"] = None
        record["next_retry_at"] = None if exhausted else float(self.clock()) + self.retry_backoff
        return self._store(record)

    def _deliver(self, record):
        record["directory_writable"] = self._probe_writable()
        if self.mailbox is None:
            record["status"] = "disabled"
            record["retry_state"] = "blocked"
            record["last_error"] = "GROKBOT_INBOX_UNAVAILABLE"
            record["next_retry_at"] = None
            return self._store(record)
        if not record["directory_writable"]:
            error = "DIRECTORY_NOT_WRITABLE" if self.mailbox.available() else "GROKBOT_INBOX_UNAVAILABLE"
            return self._delivery_failed(record, error)
        title = record["title"]
        try:
            ident = UUID(record["task_id"]) if record.get("task_id") else uuid5(
                NAMESPACE_URL, record.get("task_seed") or f"18767:{record['kind']}:{record['dedup_key']}",
            )
            if "instructions" not in record or "acceptance" not in record:
                instructions, acceptance = self.mailbox.recover_payload(ident, title)
                if (("instructions" in record and record["instructions"] != instructions)
                        or ("acceptance" in record and record["acceptance"] != acceptance)):
                    return self._delivery_failed(record, "GROKBOT_MAILBOX_CONFLICT")
                record.update(instructions=instructions, acceptance=acceptance)
                record = self._store(record)
            submitted = self.mailbox.submit(title, record["instructions"], record["acceptance"], task_id=ident)
        except APIError as exc:
            error = exc.code
            if error == "GROKBOT_TASK_NOT_FOUND" and ("instructions" not in record or "acceptance" not in record):
                error = "NOTIFICATION_PAYLOAD_UNAVAILABLE"
            return self._delivery_failed(record, error)
        except OSError:
            return self._delivery_failed(record, "GROKBOT_MAILBOX_IO_ERROR")
        now = float(self.clock())
        record["task_id"] = submitted
        record["request_delivered"] = True
        record["status"] = "delivered"
        record["retry_state"] = "idle"
        record["last_error"] = None
        record["attempts"] = record.get("attempts", 0) + 1
        record["timeout_at"] = now + self.timeout_seconds
        record["next_retry_at"] = None
        return self._store(record)

    def collect_receipt(self, kind, dedup_key):
        with self._lock:
            record = self.get(kind, dedup_key)
            return self._collect_receipt(record)

    def _collect_receipt(self, record):
        if record is None or not record.get("task_id"):
            return record
        path = self.mailbox.results / f"{record['task_id']}.json" if self.mailbox is not None else None
        if path is None or not path.is_file():
            if record["status"] == "delivered" and record.get("timeout_at") and float(self.clock()) >= record["timeout_at"]:
                record["status"] = "timeout"
                record["retry_state"] = "scheduled" if record["attempts"] < self.max_attempts else "exhausted"
                record["next_retry_at"] = (None if record["retry_state"] == "exhausted"
                                           else float(self.clock()) + self.retry_backoff)
                record["last_error"] = "NOTIFICATION_TIMEOUT"
                return self._store(record)
            return record
        try:
            doc = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            record["receiver_responded"] = True
            record["receipt_ok"] = False
            record["status"] = "receipt_error"
            record["last_error"] = "GROKBOT_RECEIPT_INVALID"
            return self._store(record)
        record["receiver_responded"] = True
        valid = (isinstance(doc, dict) and doc.get("task_id") == record["task_id"]
                 and doc.get("protocol") == "codex-grok-tasks/1" and doc.get("from") == "grok-bot"
                 and doc.get("to") == "codex" and doc.get("status") == "completed"
                 and isinstance(doc.get("summary"), str) and 1 <= len(doc["summary"]) <= 16000)
        record["receipt_ok"] = valid
        if not valid:
            record["status"] = "receipt_error"
            if isinstance(doc, dict) and doc.get("status") and doc.get("status") != "completed":
                record["last_error"] = "GROKBOT_TASK_FAILED"
            else:
                record["last_error"] = "GROKBOT_RECEIPT_INVALID"
            return self._store(record)
        record["status"] = "completed" if record["approval_completed"] else "received"
        record["last_error"] = None
        record["retry_state"] = "idle"
        record["next_retry_at"] = None
        return self._store(record)

    def mark_approval_completed(self, approval_id):
        updated = []
        with self._lock:
            for record in list(self._items.values()):
                if record.get("approval_id") == approval_id or (
                        record.get("kind") in {"approval", "acceptance_broadcast"}
                        and record.get("dedup_key") in {approval_id, f"accept:{approval_id}"}):
                    record = dict(record, approval_completed=True)
                    if record.get("receipt_ok"):
                        record["status"] = "completed"
                    updated.append(self._store(record))
        return updated

    def retry_due(self):
        with self._lock:
            return self._retry_due()

    def _retry_due(self):
        now = float(self.clock())
        refreshed = []
        for record in list(self._items.values()):
            if record.get("status") not in {"timeout", "retrying", "failed"}:
                continue
            if record.get("retry_state") != "scheduled":
                continue
            due = record.get("next_retry_at") or 0
            if due > now or record.get("attempts", 0) >= self.max_attempts:
                continue
            refreshed.append(self._deliver(dict(record)))
        return refreshed

    def recover_on_restart(self):
        with self._lock:
            self._load()
            for record in list(self._items.values()):
                if record.get("status") == "disabled" and record.get("title") and self.mailbox is not None:
                    self._deliver(dict(record))
            self.poll()
            return self.records()

    def poll(self):
        with self._lock:
            changed = {}
            for key, record in list(self._items.items()):
                if record.get("status") in AWAITING_RECEIPT:
                    refreshed = self._collect_receipt(dict(record))
                    if refreshed != record:
                        changed[key] = refreshed
            for record in self._retry_due():
                changed[f"{record['kind']}:{record['dedup_key']}"] = record
            return list(changed.values())


def receipt_advances_approval(record):
    """Mailbox receipts never close an approval ticket by themselves."""
    return False
