"""Serial local bridge calls and evidence-backed scheduling."""

from contextlib import contextmanager
from dataclasses import dataclass, field
import json
from math import exp, isfinite
from threading import Lock
from time import monotonic

from .service import APIError


NODES = ("codex_1", "codex_2", "grokbot", "cursor")
HEALTH_TTL = 8 * 60


@dataclass
class BridgeHealth:
    latency_ms: float | None = None
    success_rate: float | None = None
    observed_at: float | None = None
    trace_id: str | None = None
    last_ok: bool | None = None
    samples: int = 0
    slot: Lock = field(default_factory=Lock, repr=False)

    def observe(self, at, milliseconds, ok, trace_id):
        if not isfinite(milliseconds) or milliseconds < 0:
            raise ValueError("Invalid observation")
        if self.observed_at is None:
            alpha = 1
        else:
            alpha = 1 - 0.75 * exp(-max(0, at - self.observed_at) / 180)
        self.latency_ms = milliseconds if self.latency_ms is None else (1 - alpha) * self.latency_ms + alpha * milliseconds
        self.success_rate = float(ok) if self.success_rate is None else (1 - alpha) * self.success_rate + alpha * float(ok)
        self.observed_at, self.last_ok, self.trace_id = at, ok, trace_id
        self.samples += 1

    def score(self, at):
        if self.slot.locked():
            return -1
        if self.observed_at is None or at - self.observed_at > HEALTH_TTL:
            return 0.5
        freshness = exp(-max(0, at - self.observed_at) / HEALTH_TTL)
        score = 0.75 * self.success_rate + 0.25 / (1 + self.latency_ms / 1000)
        return freshness * score + (1 - freshness) * 0.5

    def view(self, now):
        age = None if self.observed_at is None else max(0, now - self.observed_at)
        fresh = age is not None and age <= HEALTH_TTL
        return {"state": "online" if fresh and self.last_ok else "degraded" if fresh else "unknown",
                "latency_ms": round(self.latency_ms, 3) if fresh else None,
                "success_rate": round(self.success_rate, 5) if fresh else None,
                "trace_id": self.trace_id, "age_s": age, "busy": self.slot.locked(), "samples": self.samples}


class LocalBridgeHub:
    def __init__(self, gateway):
        self.gateway = gateway
        self.lock = Lock()
        self.nodes = {node: BridgeHealth() for node in NODES}
        with gateway.transaction() as db:
            rows = db.execute("""SELECT trace_id, created_at, attempts FROM route_attempts
                WHERE surface='bridge' ORDER BY id DESC LIMIT 256""").fetchall()
        for row in reversed(rows):
            self._observe(row["created_at"], row["trace_id"], json.loads(row["attempts"]))

    def ranked(self, candidates):
        now = self.gateway.clock()
        with self.lock:
            return sorted(candidates, key=lambda name: self.nodes[name].score(now), reverse=True)

    @contextmanager
    def reserve(self, node, cancel, deadline):
        if cancel.is_set():
            raise APIError(409, "DISPATCH_CANCELLED")
        if monotonic() >= deadline:
            raise APIError(504, "DISPATCH_TIMEOUT")
        lease = self.nodes[node].slot
        if not lease.acquire(blocking=False):
            raise APIError(409, "BRIDGE_SLOT_BUSY")
        try:
            yield
        finally:
            lease.release()

    def invoke(self, node, operation, cancel, deadline):
        with self.reserve(node, cancel, deadline):
            return operation()

    def _observe(self, now, trace_id, attempts):
        with self.lock:
            for attempt in attempts:
                code = attempt.get("code")
                if (attempt["slot"] not in self.nodes or code in {"BRIDGE_SLOT_BUSY", "DISPATCH_CANCELLED"}
                        or type(attempt.get("ms")) not in {float, int}):
                    continue
                self.nodes[attempt["slot"]].observe(now, attempt["ms"], attempt["status"] == "succeeded", trace_id)

    def record(self, db, trace_id, slot, elapsed_ms, status, outcome, attempts, now):
        if not attempts:
            return
        db.execute("""INSERT INTO route_attempts
            (trace_id,created_at,elapsed_ms,status,outcome,cache,slot,attempts,surface)
            VALUES (?,?,?,?,?,'skip',?,?,'bridge')""",
            (trace_id, now, elapsed_ms, status, outcome, slot, json.dumps(attempts, ensure_ascii=False)))

    def committed(self, now, trace_id, attempts):
        self._observe(now, trace_id, attempts)

    def projection(self):
        now = self.gateway.clock()
        with self.lock:
            return {node: health.view(now) for node, health in self.nodes.items()}
