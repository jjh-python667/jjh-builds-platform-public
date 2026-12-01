"""Explainable /v1 health routing, official-formula scoring, and read snapshots.

Score(channel) = sum(weight[k] * term[k]) for k in the public weight table:

    latency     0.25  Blend of a fresh P95 (0.6) and EWMA latency (0.4).
                      Each side is max(0, 1 - ms / cap); cap_p95=5000ms, cap_ewma=2000ms.
                      No samples → 0.70 (cold, slightly conservative).
    success     0.25  Recency-decayed success EWMA with alpha=0.30. No samples → 0.70.
    occupancy   0.20  1 - min(1, in_flight / max_inflight), max_inflight=4.
    cooldown    0.15  0 while a cooldown is active. After expiry, linear recovery
                      over 30s (short) or 300s (window_reset). manual_clear stays ineligible.
    queue       0.10  1 / (1 + queue_lag_ms / 1000). No lag observation → 1.0.
    credential  0.05  1 if a usable credential is present, else 0 and ineligible.

A channel is eligible only when it has credentials, is not in DISABLED
(openai_api / grok_api), and is not in an active cooldown (including manual_clear).

`auto` ranks eligible channels by (-score, COLD_ORDER). COLD_ORDER preserves the
previous fixed attempt order so a cold start stays deterministic. Explicit model
selection is not reordered and does not fail over to another vendor.

Timezone windows live in `route_ledger.reset_window` (Gemini Pacific midnight,
Anthropic spend cap at 08:00 Asia/Shanghai on the 1st). This module only consumes
`cooldown_kind` / `until_at`.
"""

from __future__ import annotations

from collections import deque
from contextlib import contextmanager
from dataclasses import dataclass, field
from math import ceil, isfinite
from pathlib import Path
import sqlite3
from threading import Lock
from time import time

COLD_ORDER = ("grokbot", "deepseek", "bailian", "gemini", "anthropic")
DISABLED = frozenset({"openai_api", "grok_api"})
WEIGHTS = {
    "latency": 0.25,
    "success": 0.25,
    "occupancy": 0.20,
    "cooldown": 0.15,
    "queue": 0.10,
    "credential": 0.05,
}
P95_CAP_MS = 5000.0
EWMA_CAP_MS = 2000.0
SUCCESS_ALPHA = 0.30
LATENCY_ALPHA = 0.30
MAX_INFLIGHT = 4
COLD = 0.70
SHORT_RECOVERY_S = 30.0
WINDOW_RECOVERY_S = 300.0
SAMPLE_WINDOW = 64
RECOVERY_HORIZON = {"short": SHORT_RECOVERY_S, "window_reset": WINDOW_RECOVERY_S}


def percentile(values, fraction):
    return sorted(values)[ceil(fraction * len(values)) - 1] if values else None


def available_from_rows(rows, now):
    available = set()
    for provider_id, enabled, kind, until in rows:
        if not enabled or provider_id in DISABLED:
            continue
        if kind is None or (until is not None and until <= now):
            available.add(provider_id)
    return available


def load_provider_rows(conn):
    return [tuple(row) for row in conn.execute(
        """SELECT p.provider_id, p.enabled, c.cooldown_kind, c.until_at
           FROM route_providers p
           LEFT JOIN route_cooldowns c ON c.provider_id = p.provider_id""")]


@contextmanager
def read_snapshot(db_path):
    """Open a WAL-friendly read snapshot that does not take a write lock."""
    uri = Path(db_path).resolve().as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=5)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("BEGIN")
        yield conn
        if conn.in_transaction:
            conn.execute("ROLLBACK")
    finally:
        conn.close()


def load_rows_from_path(db_path):
    with read_snapshot(db_path) as conn:
        return load_provider_rows(conn)


def cooldown_term(kind, until_at, now):
    if kind == "manual_clear" and until_at is None:
        return 0.0, False, "manual_clear"
    if until_at is not None and now < until_at:
        return 0.0, False, kind or "short"
    if kind in RECOVERY_HORIZON and until_at is not None:
        horizon = RECOVERY_HORIZON[kind]
        recovered = min(1.0, max(0.0, (now - until_at) / horizon))
        return recovered, True, "recovering" if recovered < 1 else "clear"
    return 1.0, True, "clear"


def latency_term(p95_ms, ewma_ms):
    if p95_ms is None and ewma_ms is None:
        return COLD, {"p95_ms": None, "ewma_ms": None, "cold": True}
    p95_score = COLD if p95_ms is None else max(0.0, 1.0 - min(p95_ms, P95_CAP_MS) / P95_CAP_MS)
    ewma_score = COLD if ewma_ms is None else max(0.0, 1.0 - min(ewma_ms, EWMA_CAP_MS) / EWMA_CAP_MS)
    if p95_ms is None:
        value = ewma_score
    elif ewma_ms is None:
        value = p95_score
    else:
        value = 0.6 * p95_score + 0.4 * ewma_score
    return value, {"p95_ms": p95_ms, "ewma_ms": ewma_ms, "cold": False}


def score_channel(stats, *, credential, kind=None, until_at=None, now=None):
    now = time() if now is None else now
    p95 = percentile(stats.latencies, 0.95)
    lat, lat_detail = latency_term(p95, stats.ewma_ms)
    success = COLD if stats.success_ewma is None else max(0.0, min(1.0, stats.success_ewma))
    occupancy = 1.0 - min(1.0, max(0, stats.in_flight) / MAX_INFLIGHT)
    cool, cool_ok, cool_state = cooldown_term(kind, until_at, now)
    lag = 1.0 if stats.queue_lag_ewma_ms is None else 1.0 / (1.0 + max(0.0, stats.queue_lag_ewma_ms) / 1000.0)
    cred = 1.0 if credential else 0.0
    terms = {
        "latency": lat,
        "success": success,
        "occupancy": occupancy,
        "cooldown": cool,
        "queue": lag,
        "credential": cred,
    }
    contributions = {name: round(WEIGHTS[name] * terms[name], 6) for name in WEIGHTS}
    total = round(sum(contributions.values()), 6)
    reasons = []
    eligible = True
    if not credential:
        eligible, reasons = False, ["no_credential"]
    if kind == "manual_clear" and until_at is None:
        eligible, reasons = False, reasons + ["manual_clear"]
    elif until_at is not None and now < until_at:
        eligible, reasons = False, reasons + [kind or "cooldown"]
    breakdown = {
        "terms": {name: round(terms[name], 6) for name in WEIGHTS},
        "weights": dict(WEIGHTS),
        "contributions": contributions,
        "score": total,
        "p95_ms": lat_detail["p95_ms"],
        "ewma_ms": lat_detail["ewma_ms"],
        "failure_rate": None if stats.success_ewma is None else round(1.0 - success, 6),
        "in_flight": stats.in_flight,
        "queue_lag_ms": stats.queue_lag_ewma_ms,
        "samples": stats.samples,
        "cooldown_kind": kind,
        "cooldown_until": until_at,
        "cooldown_state": cool_state,
        "credential": bool(credential),
        "eligible": eligible,
        "reasons": reasons,
    }
    return total, eligible, breakdown


@dataclass
class ChannelStats:
    latencies: deque = field(default_factory=lambda: deque(maxlen=SAMPLE_WINDOW))
    ewma_ms: float | None = None
    success_ewma: float | None = None
    in_flight: int = 0
    queue_lag_ewma_ms: float | None = None
    samples: int = 0
    failures: int = 0

    def observe(self, milliseconds, failed):
        if milliseconds is None or not isfinite(milliseconds) or milliseconds < 0:
            return
        self.latencies.append(milliseconds)
        self.ewma_ms = milliseconds if self.ewma_ms is None else (
            LATENCY_ALPHA * milliseconds + (1.0 - LATENCY_ALPHA) * self.ewma_ms)
        success = 0.0 if failed else 1.0
        self.success_ewma = success if self.success_ewma is None else (
            SUCCESS_ALPHA * success + (1.0 - SUCCESS_ALPHA) * self.success_ewma)
        self.samples += 1
        self.failures += int(bool(failed))

    def note_lag(self, milliseconds):
        if milliseconds is None or not isfinite(milliseconds) or milliseconds < 0:
            return
        self.queue_lag_ewma_ms = milliseconds if self.queue_lag_ewma_ms is None else (
            LATENCY_ALPHA * milliseconds + (1.0 - LATENCY_ALPHA) * self.queue_lag_ewma_ms)


class RouteHealth:
    """In-process health state for /v1 channels, plus ranking."""

    def __init__(self, clock=time):
        self.clock = clock
        self.lock = Lock()
        self.stats = {name: ChannelStats() for name in COLD_ORDER}

    def _stat(self, name):
        return self.stats.setdefault(name, ChannelStats())

    def begin(self, name, waited_ms=None):
        with self.lock:
            row = self._stat(name)
            row.in_flight += 1
            if waited_ms is not None:
                row.note_lag(waited_ms)

    def end(self, name):
        with self.lock:
            row = self._stat(name)
            if row.in_flight:
                row.in_flight -= 1

    def observe(self, name, milliseconds, failed):
        with self.lock:
            self._stat(name).observe(milliseconds, failed)

    def snapshot(self, name, *, credential, kind=None, until_at=None, now=None):
        with self.lock:
            stats = self._stat(name)
            # Copy primitives so scoring does not race with begin/end.
            clone = ChannelStats()
            clone.latencies = deque(stats.latencies, maxlen=SAMPLE_WINDOW)
            clone.ewma_ms = stats.ewma_ms
            clone.success_ewma = stats.success_ewma
            clone.in_flight = stats.in_flight
            clone.queue_lag_ewma_ms = stats.queue_lag_ewma_ms
            clone.samples = stats.samples
            clone.failures = stats.failures
        return score_channel(clone, credential=credential, kind=kind, until_at=until_at,
                             now=self.clock() if now is None else now)

    def rank(self, candidates, *, credentials, cooldowns=None, now=None):
        """Rank candidate names. `candidates` is an iterable of channel ids.

        `credentials` maps name -> bool. `cooldowns` maps name -> (kind, until_at).
        """
        now = self.clock() if now is None else now
        cooldowns = cooldowns or {}
        ranked = []
        for name in candidates:
            kind, until_at = cooldowns.get(name, (None, None))
            score, eligible, breakdown = self.snapshot(
                name, credential=bool(credentials.get(name)), kind=kind, until_at=until_at, now=now)
            try:
                tie = COLD_ORDER.index(name)
            except ValueError:
                tie = len(COLD_ORDER)
            ranked.append({
                "id": name,
                "score": score,
                "eligible": eligible,
                "tie": tie,
                "breakdown": breakdown,
            })
        ranked.sort(key=lambda row: (not row["eligible"], -row["score"], row["tie"], row["id"]))
        return ranked

    def order_targets(self, targets, *, credentials, cooldowns=None, now=None):
        """Reorder (name, ...) tuples by health; keep unknown names after known ones."""
        names = [item[0] for item in targets]
        ranking = {row["id"]: index for index, row in enumerate(
            self.rank(names, credentials=credentials, cooldowns=cooldowns, now=now))}
        return sorted(targets, key=lambda item: ranking.get(item[0], len(ranking)))


def batch_metrics(samples):
    """Compute P50/P95/P99, success, fallback, and ledger completeness for a batch.

    Each sample is a dict with ms, ok, fallback (bool), ledger (bool).
    """
    latencies = [row["ms"] for row in samples if row.get("ms") is not None]
    total = len(samples) or 1
    return {
        "count": len(samples),
        "p50_ms": percentile(latencies, 0.50),
        "p95_ms": percentile(latencies, 0.95),
        "p99_ms": percentile(latencies, 0.99),
        "success_rate": sum(bool(row.get("ok")) for row in samples) / total,
        "fallback_rate": sum(bool(row.get("fallback")) for row in samples) / total,
        "ledger_completeness": sum(bool(row.get("ledger")) for row in samples) / total,
    }
