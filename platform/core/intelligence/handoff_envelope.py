"""Immutable routing context with an explicitly bounded disclosure surface."""
from dataclasses import dataclass
from hashlib import sha256
import json

from ..v40_conversation import sanitize_text


@dataclass(frozen=True)
class HandoffEnvelope:
    goal: str
    completed: tuple[str, ...]
    constraints: tuple[str, ...]
    reason: str
    context: str

    def for_executor(self):
        return {"goal": self.goal, "completed": list(self.completed), "constraints": list(self.constraints),
                "reason": self.reason, "context": self.context}

    def public_receipt(self, source, target):
        payload = json.dumps(self.for_executor(), ensure_ascii=False, sort_keys=True)
        reason, _ = sanitize_text(self.reason)
        return {"from": source, "to": target, "reason": reason[:80], "steps": len(self.completed),
                "context_sha256": sha256(payload.encode()).hexdigest()}
