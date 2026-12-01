"""Connect M7 memory to delivery, operator CLI and phone commands."""

import logging
import os
import re
from pathlib import Path

import httpx

from orchestrator.governance_db import GovernanceDatabase
from orchestrator.integrations.devpulse_client import atomic_write, tls_context
from .approval_queue import MemoryStore

logger = logging.getLogger(__name__)
CONTEXT_START = "<!-- 18767:memory:start -->"
CONTEXT_END = "<!-- 18767:memory:end -->"
MOBILE = re.compile(r"/mem-(ok|no)\s+([1-9][0-9]{0,17})")


class MemoryGateway:
    def __init__(self, root, pulse, *, offline=False, settings=None):
        self.root = Path(root)
        self.pulse = pulse
        self.offline = offline
        self.settings = settings

    def local(self):
        configured = os.getenv("JJH_MEMORY_DB")
        database_path = (self.settings.path("memory_db") if self.settings else
                         Path(configured) if configured else self.root / "state" / "memory.db")
        return MemoryStore(self.root, GovernanceDatabase(database_path))

    def call(self, operation, **data):
        target = data.get("identifier")
        routes = {
            "context": ("POST", "/context"), "propose": ("POST", "/proposals"),
            "proposals": ("GET", "/proposals"), "add": ("POST", "/entries"),
            "archive": ("POST", "/archive"), "decide": ("POST", f"/proposals/{target}/decide"),
        }
        method, path = routes[operation]
        if not self.offline and self.pulse.base_url:
            payload = dict(data)
            if operation == "decide":
                payload.pop("identifier")
            if operation == "archive":
                payload["id"] = payload.pop("identifier")
            try:
                timeout = self.pulse.http_timeout
                with httpx.Client(timeout=httpx.Timeout(timeout, connect=min(2, timeout)), trust_env=False,
                                  verify=tls_context(), headers=self.pulse.headers) as client:
                    response = client.request(
                        method, self.pulse.base_url + "/api/memory" + path,
                        **({"params": payload} if method == "GET" else {"json": payload}),
                    )
                if response.status_code in (502, 503, 504):
                    logger.warning("DevPulse memory unavailable (%s)", response.status_code)
                else:
                    response.raise_for_status()
                    return response.json()
            except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
                logger.warning("DevPulse memory unavailable (%s)", type(exc).__name__)
            except (httpx.HTTPError, httpx.InvalidURL, ValueError) as exc:
                # An ambiguous write may have committed, so never duplicate it locally.
                code = getattr(getattr(exc, "response", None), "status_code", None)
                raise ValueError(f"DevPulse memory request failed ({code or type(exc).__name__})") from None
        name = "task" if operation == "context" else None
        store = self.local()
        if name:
            return store.context(data[name])
        if operation == "add" or operation == "archive":
            data["name"] = data.pop("target_file")
        return getattr(store, operation)(**data)

    def before_task(self, task, handoff):
        sections = self.call("context", task=task)
        handoff = Path(handoff)
        if handoff.is_symlink():
            raise ValueError("HANDOFF.md cannot be a symbolic link")
        previous = handoff.read_text(encoding="utf-8") if handoff.exists() else ""
        previous, opened = re.subn(re.escape(CONTEXT_START) + r".*?" + re.escape(CONTEXT_END),
                                  "", previous, flags=re.S)
        if CONTEXT_START in previous or CONTEXT_END in previous:
            raise ValueError("Invalid generated memory section in HANDOFF.md")
        chunks = []
        for name, entries in sections.items():
            if entries:
                body = "\n".join("- " + entry.replace(CONTEXT_START, "").replace(CONTEXT_END, "")
                                 for entry in entries)
                chunks.append(f"## 治理记忆 · {name}\n\n{body}")
        if chunks:
            context = "\n\n".join(chunks)
            previous = previous.rstrip() + f"\n\n{CONTEXT_START}\n{context}\n{CONTEXT_END}\n"
        if opened or chunks:
            atomic_write(handoff, previous.encode("utf-8"))


    def on_fix_resolved(self, lesson):
        content = f"{lesson['task']}\n{lesson['problem']}\n{lesson['resolution']}"
        # Prefix embedded delimiter-like lines so a task string cannot create a block.
        content = "\n".join("> " + line if line.lstrip().startswith("§") else line
                            for line in content.splitlines())
        proposal = self.call(
            "propose", target_file="MEMORY.md", content=content, tags="repair",
            source_event_id=f"{lesson['task_id']}:{lesson['round']}",
            reason="FAIL → PASS",
        )
        webhook = (str(self.settings.memory_review_webhook or "") if self.settings else
                   os.getenv("JJH_MEMORY_REVIEW_WEBHOOK_URL", ""))
        if webhook:
            self.pulse._request("POST", webhook, webhook=True, json={
                "event": "memory_proposal_pending", "id": proposal["id"],
            })
        return proposal

    def mobile(self, command):
        match = MOBILE.fullmatch(command)
        if not match:
            raise ValueError("Expected /mem-ok <id> or /mem-no <id>")
        return self.call("decide", identifier=int(match[2]), action="approve" if match[1] == "ok" else "reject")


def execute(gateway, args):
    match args.memory_action:
        case "pending":
            return gateway.call("proposals", status=args.status)
        case "approve" | "reject":
            return gateway.call("decide", identifier=args.id, action=args.memory_action,
                                target_file=getattr(args, "file", None))
        case "add":
            return gateway.call("add", target_file=args.file, content=args.text,
                                tags=args.tags, local_only=args.local_only)
        case "archive":
            return gateway.call("archive", target_file=args.file, identifier=args.id)
