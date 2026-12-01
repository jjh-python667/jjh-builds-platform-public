"""Streaming Studio transport. Only typed, whitelisted events and screened answer text leave the server."""

from contextlib import contextmanager
from hashlib import sha256
import json
from threading import Lock
from time import monotonic

from .service import APIError
from .studio_security import CancelToken


PRESETS = {
    "developer": "你是开发助手。给出可实施的变更、清晰代码与验证步骤。",
    "planner": "你负责架构拆解。明确目标、模块边界、依赖顺序与可验证的验收标准。",
    "reviewer": "你负责犀利审稿。按影响排序直指缺陷、隐含风险与可复验依据。",
    "editor": "你负责精简润色。保留事实、约束与术语，压缩冗余并提升可读性。",
}

ALLOWED_EVENT_FIELDS: dict[str, frozenset[str]] = {
    "started": frozenset({"type", "turn_id", "privacy"}),
    "activity": frozenset({"type", "activity", "elapsed_ms"}),
    "fallback": frozenset({"type", "provider", "elapsed_ms"}),
    "continuity": frozenset({"type", "status", "provider", "model", "elapsed_ms"}),
    "delta": frozenset({"type", "text"}),
    "done": frozenset({"type", "model", "provider", "elapsed_ms", "continued", "turn_id", "privacy", "tokens", "tokens_per_second"}),
    "error": frozenset({"type", "code"}),
}


def sanitize_stream_event(event: dict) -> dict:
    """Enforce strict typed event field whitelist before serializing to client."""
    ev_type = event.get("type")
    allowed = ALLOWED_EVENT_FIELDS.get(ev_type)
    if allowed is None:
        return {"type": "error", "code": "STUDIO_UNAVAILABLE"}
    return {k: v for k, v in event.items() if k in allowed}


class StudioReply:
    def __init__(self, events):
        self.events = events

    def write(self, handler):
        try:
            for event in self.events:
                clean = sanitize_stream_event(event) if isinstance(event, dict) else {"type": "error", "code": "STUDIO_UNAVAILABLE"}
                handler.wfile.write(json.dumps(clean, ensure_ascii=False, allow_nan=False).encode() + b"\n")
                handler.wfile.flush()
        except (ConnectionError, TimeoutError):
            pass
        finally:
            self.events.close()


class ChatRuns:
    def __init__(self):
        self._runs: dict[tuple[bytes, str], CancelToken] = {}
        self._lock = Lock()

    @staticmethod
    def _identity(token, run_id):
        return sha256(token.encode()).digest(), run_id

    @contextmanager
    def register(self, token, run_id):
        key = self._identity(token, run_id)
        with self._lock:
            if key in self._runs:
                raise APIError(409, "STUDIO_RUN_EXISTS")
            if len(self._runs) >= 8:
                raise APIError(429, "STUDIO_MODELS_BUSY")
            cancel_token = self._runs[key] = CancelToken()
        try:
            yield cancel_token
        finally:
            cancel_token.set()
            with self._lock:
                self._runs.pop(key, None)

    def cancel(self, token, run_id):
        with self._lock:
            cancel_token = self._runs.get(self._identity(token, run_id))
        if cancel_token is not None:
            cancel_token.set()


def elapsed_ms(start):
    return round((monotonic() - start) * 1000)
