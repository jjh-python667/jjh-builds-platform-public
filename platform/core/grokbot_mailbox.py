"""File transport for text tasks and notifications on the existing local GrokBot protocol."""

from datetime import datetime
import json
import os
from pathlib import Path
from time import monotonic
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from .quota_router import checked_quota_path
from .service import APIError


TASK_LIMIT = 32000


class GrokBotMailbox:
    def __init__(self, root):
        self.root = Path(root)
        self.protocol = self.root / "protocol-v0.2.md"
        self.inbox = self.root / "tasks" / "to-grok"
        self.results = self.root / "results"

    def available(self):
        try:
            return (checked_quota_path(self.protocol).is_file() and checked_quota_path(self.inbox).is_dir()
                    and checked_quota_path(self.results).is_dir())
        except (APIError, OSError, ValueError):
            return False

    def _document(self, ident, title, instructions, acceptance):
        receipt = checked_quota_path(self.results / f"{ident}.json")
        return {
            "protocol": "codex-grok-tasks/1", "id": ident, "from": "codex", "to": "grok-bot",
            "parent_task_id": None, "handoffs_remaining": 0, "title": title,
            "instructions": instructions, "inputs": [str(self.protocol)],
            "acceptance": acceptance, "allowed_write_files": [str(receipt)],
            "allowed_write_directories": [],
        }

    def _read_task(self, ident, title, *, payload=None):
        try:
            task = checked_quota_path(self.inbox / f"{ident}.json")
            with task.open("rb") as stream:
                data = stream.read(TASK_LIMIT + 1)
            if len(data) > TASK_LIMIT:
                raise ValueError("Oversized local task")
            previous = json.loads(data.decode("utf-8-sig"))
            if not isinstance(previous, dict):
                raise ValueError("Invalid local task")
            instructions, acceptance = payload if payload is not None else (
                previous.get("instructions"), previous.get("acceptance"),
            )
            if payload is None and not all(isinstance(lines, list) and all(isinstance(line, str) for line in lines)
                                           for lines in (instructions, acceptance)):
                raise ValueError("Invalid local task payload")
            expected = self._document(ident, title, instructions, acceptance)
            if any(key not in previous or type(previous[key]) is not type(value) or previous[key] != value
                   for key, value in expected.items()):
                raise ValueError("Different local task")
            return instructions, acceptance
        except FileNotFoundError:
            raise APIError(404, "GROKBOT_TASK_NOT_FOUND") from None
        except (OSError, ValueError):
            raise APIError(409, "GROKBOT_MAILBOX_CONFLICT") from None

    def recover_payload(self, task_id, title):
        if not isinstance(task_id, UUID):
            raise ValueError("Invalid mailbox task ID")
        return self._read_task(str(task_id), title)

    def submit(self, title, instructions, acceptance, *, task_id=None):
        if task_id is not None and not isinstance(task_id, UUID):
            raise ValueError("Invalid mailbox task ID")
        if not self.available():
            raise APIError(503, "GROKBOT_INBOX_UNAVAILABLE")
        ident = str(task_id or uuid4())
        task = checked_quota_path(self.inbox / f"{ident}.json")
        temporary = checked_quota_path(self.inbox / f"{ident}.{uuid4().hex}.tmp")
        document = self._document(ident, title, instructions, acceptance)
        created_at = datetime.now(ZoneInfo("Asia/Shanghai")).isoformat()
        data = (json.dumps({**document, "created_at": created_at}, ensure_ascii=False, separators=(",", ":"))
                + "\n").encode("utf-8")
        if len(data) > TASK_LIMIT:
            raise APIError(413, "GROKBOT_TASK_TOO_LARGE")
        try:
            with temporary.open("xb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            os.link(temporary, task)
        except FileExistsError:
            if task_id is None:
                raise APIError(409, "GROKBOT_MAILBOX_CONFLICT") from None
            self._read_task(ident, title, payload=(instructions, acceptance))
        finally:
            temporary.unlink(missing_ok=True)
        return ident

    def response(self, ident, cancel, deadline):
        path = checked_quota_path(self.results / f"{ident}.json")
        while not cancel.is_set() and monotonic() < deadline:
            try:
                with checked_quota_path(path).open("rb") as source:
                    data = source.read(32001)
                    if len(data) > 32000:
                        raise ValueError("Oversized receipt")
                    doc = json.loads(data.decode("utf-8-sig"))
            except FileNotFoundError:
                cancel.wait(0.25)
                continue
            except (ValueError, OSError):
                raise APIError(502, "GROKBOT_RECEIPT_INVALID") from None
            if (not isinstance(doc, dict) or doc.get("task_id") != ident
                    or doc.get("protocol") != "codex-grok-tasks/1" or doc.get("from") != "grok-bot"
                    or doc.get("to") != "codex" or not isinstance(doc.get("summary"), str)
                    or not 1 <= len(doc["summary"]) <= 16000):
                raise APIError(502, "GROKBOT_RECEIPT_INVALID")
            if doc.get("status") != "completed":
                raise APIError(502, "GROKBOT_TASK_FAILED")
            return doc["summary"]
        if cancel.is_set():
            raise APIError(409, "DISPATCH_CANCELLED")
        raise APIError(504, "DISPATCH_TIMEOUT")
