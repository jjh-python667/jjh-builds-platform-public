"""Bounded background probes, routing policy and public snapshots."""
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import datetime, timezone
import json
import sqlite3
import logging
from math import ceil
from secrets import token_hex
from threading import Event, RLock, Thread
from time import monotonic, time

from .intelligence.contextual_router import Context, PrimalDualLinUCB
from .intelligence.hedged_cascade import ShadowCalibration, TailCalibration
from .intelligence.quota_pacing import QuotaPacing
from .providers import EXECUTORS, SLOTS
from .route_health import RouteHealth, available_from_rows, load_provider_rows, load_rows_from_path
from .route_ledger import initialize_route_ledger, record_cooldown

LOG = logging.getLogger(__name__)
STATUSES = ("active", "degraded", "cooldown", "standby", "offline")


@dataclass(frozen=True)
class Reading:
    status: str = "standby"
    config_ready: bool = False
    quota_remaining_pct: float | None = None
    observed_at: float | None = None
    reset_at: float | None = None
    error_hint: str | None = None
    quota_text: str | None = None
    latency_ms: float | None = None
    details: dict | None = None
    quota_window: str | None = None


def iso(value):
    return datetime.fromtimestamp(value, timezone.utc).isoformat() if value is not None else None


def percentile(values, fraction):
    return sorted(values)[ceil(fraction * len(values)) - 1] if values else None


CACHE_HIT_MARKERS = frozenset({"hit", "cache_hit"})
NON_BILLABLE_USAGE_SOURCES = frozenset({"estimated", "mock"})


def billable_official_usage(usage, cache="miss"):
    """Official live usage only. Cache hits and estimated/mock usage are not billable samples."""
    if cache in CACHE_HIT_MARKERS or not isinstance(usage, dict):
        return None
    sources = (usage.get("usage_source"), usage.get("source"))
    if any(isinstance(source, str) and source.strip().lower() in NON_BILLABLE_USAGE_SOURCES
           for source in sources):
        return None
    return usage


class Aggregation:
    def __init__(self, probe, *, clock=time, monotonic_clock=monotonic, disabled=(), connectivity=None):
        self.probe = probe
        self.clock = clock
        self.monotonic = monotonic_clock
        self.lock = RLock()
        self.stop = Event()
        self.pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix="aggregation-probe")
        self.inflight = set()
        self.next_at = {}
        self.probed = {}
        self.readings = {}
        self.pacing = {}
        self.latencies = {key: deque(maxlen=64) for key in SLOTS}
        self.live_calls = deque(maxlen=256)
        self.v1_calls = deque(maxlen=256)
        self.dispatch_calls = deque(maxlen=256)
        self.dispatch_samples = 0
        self.dispatch_observed_at = None
        self.v1_counts = dict.fromkeys(("hit", "miss", "skip", "offline_rejected", "live_samples", "usage_samples", "total_tokens"), 0)
        self.v1_handoff = None
        self.v1_gateway = None
        self.v1_observed_at = None
        self.probe_trace = deque(maxlen=160)
        self.hard_disabled = frozenset(disabled)
        self.disabled = set(disabled)
        self.connectivity = connectivity
        self.last_handoff = None
        self.policy = PrimalDualLinUCB(EXECUTORS)
        self.route_health = RouteHealth(clock=clock)
        self._route_rows = None
        self._route_cooldowns = {}
        self.tail = TailCalibration()
        self.shadow = ShadowCalibration()
        self.reserve = 12.0
        self.ttl_scale = 1.0
        self.backoff = 1.0
        self.monitor = None
        self.shadow_due = 0
        self.shadow_pending = False

    def start(self):
        def loop():
            previous = None
            while not self.stop.is_set():
                online = self.connectivity.connected() if self.connectivity else None
                if online != previous:
                    with self.lock:
                        for key in ("deepseek", "bailian"):
                            self.next_at.pop(key, None)
                    previous = online
                self.refresh()
                self.stop.wait(2)
        self.thread = Thread(target=loop, name="aggregation-ttl", daemon=True)
        self.thread.start()
        return self

    def close(self):
        self.stop.set()
        if hasattr(self, "thread"):
            self.thread.join()
        self.pool.shutdown(wait=True, cancel_futures=True)

    def refresh(self, ids=None, *, force=False):
        with self.lock:
            jobs = []
            if self.stop.is_set():
                return jobs
            now = self.monotonic()
            for key in ids if ids is not None else SLOTS:
                if key in self.disabled or key in self.inflight:
                    continue
                due = self.next_at.get(key, 0)
                # Manual refresh also has a floor to coalesce rapid clicks.
                if now < due and (not force or now - self.probed.get(key, -30) < 3):
                    continue
                self.inflight.add(key)
                self.pool.submit(self._run, key)
                jobs.append(key)
            return jobs

    def _run(self, key):
        reading = Reading("degraded", error_hint="探针暂不可用")
        start = self.monotonic()
        try:
            reading = self.probe(key)
        except (OSError, ValueError, RuntimeError, TimeoutError):
            pass
        finally:
            with self.lock:
                prior = self.readings.get(key)
                self.readings[key] = reading
                now = self.monotonic()
                changed = prior is not None and (prior.status, prior.quota_remaining_pct, prior.config_ready) != (
                    reading.status, reading.quota_remaining_pct, reading.config_ready)
                sample = {"slot": key, "ms": round((now - start) * 1000, 3),
                          "failed": reading.status == "degraded", "changed": changed, "prior": prior is not None}
                if reading.status != "offline":
                    self.probe_trace.append(sample)
                self.probed[key] = now
                ttl = SLOTS[key].ttl * (1 if key == "deepseek" else self.ttl_scale)
                if reading.status == "offline":
                    ttl = 15
                self.next_at[key] = now + ttl * (self.backoff if reading.status == "degraded" and key != "deepseek" else 1)
                if reading.latency_ms is not None:
                    self.latencies[key].append(reading.latency_ms)
                pct, stamp = reading.quota_remaining_pct, reading.observed_at
                if (reading.quota_window and type(pct) in (int, float) and 0 <= pct <= 100 and stamp is not None
                        and (reading.reset_at is None or reading.reset_at > stamp)):
                    current = self.pacing.get(key) if prior and prior.quota_window == reading.quota_window else None
                    self.pacing[key] = (current.update(pct, stamp, reading.reset_at)
                                        if current else QuotaPacing(pct, stamp, reading.reset_at))
                else:
                    self.pacing.pop(key, None)
                self.inflight.discard(key)
                monitor = self.monitor
            if monitor is not None and reading.status != "offline":
                monitor(sample["ms"], sample["failed"], source="probe")

    def toggle(self, key, enabled):
        with self.lock:
            if enabled:
                self.disabled.discard(key)
                self.next_at.pop(key, None)
            else:
                self.disabled.add(key)
        if enabled:
            self.refresh((key,))
        return self.overview()

    def _status(self, key, reading, now):
        if key in self.disabled or (self.connectivity and key in {"deepseek", "bailian"}
                                    and not self.connectivity.allows(key)):
            return "offline"
        if reading.status == "cooldown" and reading.reset_at and reading.reset_at <= now:
            return "degraded"
        return reading.status

    def rank(self, context=Context(), *, exclude=(), compatible=None):
        with self.lock:
            now = self.clock()
            states, risks = {}, {}
            for key in EXECUTORS:
                row = self.readings.get(key, Reading())
                state = self._status(key, row, now)
                states[key] = "unavailable" if compatible is not None and key not in compatible else state
                pacing = self.pacing.get(key)
                risks[key] = pacing.risk(now, self.reserve) if pacing and (not pacing.reset_at or now < pacing.reset_at) else 0
            return self.policy.rank(context, states, allow_probe=True, exclude=exclude, quota_risk=risks)

    def record_call(self, key, context, *, elapsed, failed, quality=1.0, status=None, sandbox=False, sample=True):
        with self.lock:
            if key in EXECUTORS:
                self.policy.observe(key, context, latency=elapsed, failed=failed, reward=quality if not failed else 0)
            self.route_health.observe(key, elapsed * 1000, failed)
            if not failed:
                self.tail.observe(key, elapsed)
            if sample:
                pct = self.readings.get(key, Reading()).quota_remaining_pct
                self.live_calls.append({"slot": key, "ms": round(1000 * elapsed, 3),
                                        "failed": failed, "quota": pct, "sandbox": sandbox,
                                        "status": status})
            if status == 429 and not sandbox:
                row = self.readings.get(key, Reading())
                reset = row.reset_at if row.reset_at and row.reset_at > self.clock() else self.clock() + 60
                self.readings[key] = replace(row, status="cooldown", reset_at=reset, quota_remaining_pct=0)
                self.pacing.pop(key, None)
            monitor = self.monitor
        if monitor is not None and not sandbox and sample:
            monitor(elapsed * 1000, failed, source="live")

    def bind_v1_receipts(self, gateway):
        with gateway.transaction() as db:
            initialize_route_ledger(db)
            counts = db.execute("""SELECT cache, count(*) AS requests, count(slot) AS live,
                sum(status=503 AND outcome='offline_mode') AS offline,
                count(CASE WHEN cache NOT IN ('hit','cache_hit') AND usage IS NOT NULL
                    AND lower(coalesce(json_extract(usage,'$.usage_source'), json_extract(usage,'$.source'), ''))
                        NOT IN ('estimated','mock') THEN 1 END) AS usage_samples,
                coalesce(sum(CASE WHEN cache NOT IN ('hit','cache_hit')
                    AND lower(coalesce(json_extract(usage,'$.usage_source'), json_extract(usage,'$.source'), ''))
                        NOT IN ('estimated','mock')
                    THEN json_extract(usage,'$.total_tokens') END),0) AS total_tokens
                FROM route_attempts WHERE surface='v1' GROUP BY cache""").fetchall()
            recent = db.execute("""SELECT id, created_at, slot, elapsed_ms, status, outcome, quota, attempts FROM route_attempts
                WHERE surface='v1' AND slot IS NOT NULL ORDER BY id DESC LIMIT 256""").fetchall()
        self.v1_gateway = gateway
        for row in counts:
            self.v1_counts[row["cache"]] = row["requests"]
            self.v1_counts["live_samples"] += row["live"]
            self.v1_counts["offline_rejected"] += row["offline"]
            self.v1_counts["usage_samples"] += row["usage_samples"]
            self.v1_counts["total_tokens"] += row["total_tokens"]
        for row in reversed(recent):
            self._add_v1_sample(row, json.loads(row["attempts"]))
            if row["slot"] and row["status"] != 499 and row["outcome"] != "client_disconnected":
                self.route_health.observe(row["slot"], row["elapsed_ms"], row["status"] != 200)
        self._refresh_route_rows()

    def attach_dispatch(self, gateway):
        with gateway.transaction() as db:
            count, observed = db.execute("SELECT count(*),max(finished_at) FROM v2_dispatch_tasks WHERE live=1").fetchone()
            recent = db.execute("""SELECT engine,slot,elapsed_ms,status,finished_at FROM v2_dispatch_tasks
                WHERE live=1 ORDER BY finished_at DESC LIMIT 256""").fetchall()
        with self.lock:
            for row in reversed(recent):
                self.record_dispatch(row["slot"] if row["engine"]=="codex" else row["engine"],
                                     row["elapsed_ms"],row["status"]=="succeeded",row["finished_at"])
            self.dispatch_samples = count
            self.dispatch_observed_at = observed

    def record_dispatch(self, slot, milliseconds, ok, at):
        with self.lock:
            self.dispatch_calls.append({"slot":slot,"ms":milliseconds,"failed":not ok,"quota":None,
                                        "sandbox":False,"status":200 if ok else 502})
            self.dispatch_samples += 1
            self.dispatch_observed_at = max(self.dispatch_observed_at or at, at)

    def _add_v1_sample(self, row, attempts):
        self.v1_observed_at = max(self.v1_observed_at or row["created_at"], row["created_at"])
        self.v1_calls.append({"id": row["id"], "slot": row["slot"], "ms": row["elapsed_ms"],
                              "status": row["status"], "failed": row["status"] != 200,
                              "quota": row["quota"], "sandbox": False})
        for source, target in reversed(list(zip(attempts, attempts[1:]))):
            status = source["status"]
            if status == 429 or (status is not None and status >= 500):
                if self.v1_handoff is None or row["id"] > self.v1_handoff["id"]:
                    self.v1_handoff = {"id": row["id"], "from": source["slot"], "to": target["slot"],
                                       "reason": status, "succeeded": target["ok"]}
                break

    def route_availability(self):
        now = self.clock()
        with self.lock:
            rows = self._route_rows
        if rows is None:
            rows = self._refresh_route_rows()
        return available_from_rows(rows, now)

    def route_cooldowns(self):
        with self.lock:
            return dict(self._route_cooldowns)

    def _refresh_route_rows(self, db=None):
        rows = None
        if db is not None:
            rows = load_provider_rows(db)
        else:
            path = getattr(getattr(self.v1_gateway, "store", None), "db_path", None)
            if path is not None:
                try:
                    rows = load_rows_from_path(path)
                except (OSError, sqlite3.Error):
                    rows = None
            if rows is None and self.v1_gateway is not None:
                with self.v1_gateway.transaction() as conn:
                    rows = load_provider_rows(conn)
        rows = list(rows or ())
        with self.lock:
            self._route_rows = rows
            self._route_cooldowns = {row[0]: (row[2], row[3]) for row in rows}
        return rows

    def begin_v1(self, name, waited_ms=None):
        self.route_health.begin(name, waited_ms)

    def end_v1(self, name):
        self.route_health.end(name)

    def order_v1_targets(self, targets):
        credentials = {item[0]: True for item in targets}
        return self.route_health.order_targets(
            targets, credentials=credentials, cooldowns=self.route_cooldowns(), now=self.clock())

    def record_v1(self, *, elapsed, status, outcome, cache, usage, attempts, trace_id=None,
                  finish_reason=None, sse_complete=None, interrupt_class=None,
                  labeled_class=None, usage_source=None):
        trace_id = trace_id or token_hex(16)
        if sse_complete is None and finish_reason:
            sse_complete = True
        if usage_source is None and isinstance(usage, dict):
            source = str(usage.get("source") or usage.get("usage_source") or "").strip().lower()
            usage_source = "estimated" if source in {"estimated", "mock"} else (
                "official" if any(all(type(usage.get(key)) is int and usage[key] >= 0 for key in pair)
                                  for pair in (("prompt_tokens", "completion_tokens"),
                                               ("input_tokens", "output_tokens"))) else None)
        if interrupt_class is None:
            blob = f"{status} {outcome}".lower()
            if "429" in blob or "rate_limit" in blob:
                interrupt_class = "rate_limit"
            elif "cancel" in blob or "client_disconnected" in blob:
                interrupt_class = "client_cancel"
            elif "timeout" in blob or "timed_out" in blob:
                interrupt_class = "timeout"
            elif "upstream_cutoff" in blob or "cutoff" in blob:
                interrupt_class = "upstream_cutoff"
            elif "stream_error" in blob or "stream_interrupted" in blob or "interrupted" in blob:
                interrupt_class = "stream_error"
        labeled = labeled_class or interrupt_class
        enriched = []
        for item in attempts or []:
            row = dict(item)
            row.setdefault("trace_id", trace_id)
            if finish_reason and not row.get("finish_reason"):
                row["finish_reason"] = finish_reason
            if (sse_complete or finish_reason) and not row.get("event"):
                row["event"] = "done"
            if interrupt_class:
                row.setdefault("interrupt_class", interrupt_class)
            enriched.append(row)
        attempts = enriched
        slot = attempts[-1]["slot"] if attempts else None
        with self.lock:
            quota = self.readings.get(slot, Reading()).quota_remaining_pct
        elapsed_ms = round(elapsed * 1000, 3)
        created_at = self.clock()
        try:
            with self.v1_gateway.transaction() as db:
                existing = {column[1] for column in db.execute("PRAGMA table_info(route_attempts)")}
                for name, typ in (
                    ("sse_complete", "INTEGER"), ("finish_reason", "TEXT"),
                    ("interrupt_class", "TEXT"), ("labeled_class", "TEXT"),
                    ("usage_source", "TEXT"),
                ):
                    if name not in existing:
                        db.execute(f"ALTER TABLE route_attempts ADD COLUMN {name} {typ}")
                ident = db.execute("""INSERT INTO route_attempts
                    (trace_id,created_at,elapsed_ms,status,outcome,cache,slot,quota,usage,attempts,surface,
                     sse_complete,finish_reason,interrupt_class,labeled_class,usage_source)
                    VALUES (?,?,?,?,?,?,?,?,?,?,'v1',?,?,?,?,?)""",
                    (trace_id, created_at, elapsed_ms, status, outcome, cache, slot, quota,
                     json.dumps(usage) if usage is not None else None, json.dumps(attempts),
                     None if sse_complete is None else int(bool(sse_complete)),
                     finish_reason, interrupt_class, labeled, usage_source)).lastrowid
                for attempt in attempts:
                    record_cooldown(db, trace_id, attempt, created_at)
                self._refresh_route_rows(db)
        except Exception:
            LOG.exception("Failed to persist /v1 receipt")
            return
        with self.lock:
            self.v1_counts[cache] += 1
            self.v1_counts["offline_rejected"] += int(status == 503 and outcome == "offline_mode")
            if billable_official_usage(usage, cache) is not None:
                self.v1_counts["usage_samples"] += 1
                self.v1_counts["total_tokens"] += usage.get("total_tokens", 0)
            if slot is not None:
                self.v1_counts["live_samples"] += 1
                self._add_v1_sample({"id": ident, "created_at": created_at, "slot": slot, "elapsed_ms": elapsed_ms,
                                     "status": status, "quota": quota}, attempts)
            monitor = self.monitor
        if slot is not None and monitor is not None:
            monitor(elapsed_ms, status != 200, source="live")

    def record_handoff(self, envelope, source, target):
        receipt = envelope.public_receipt(source, target)
        with self.lock:
            self.last_handoff = {**receipt, "at": iso(self.clock())}
            return self.last_handoff

    def overview(self):
        with self.lock:
            now, tick = self.clock(), self.monotonic()
            ranks = {row["id"]: row for row in self.rank()}
            slots = []
            live_ms = {key: [] for key in SLOTS}
            for sample in self.v1_calls:
                live_ms[sample["slot"]].append(sample["ms"])
            for key, spec in SLOTS.items():
                row = self.readings.get(key, Reading())
                rank = ranks.get(key)
                pacing = self.pacing.get(key)
                window_expired = row.reset_at is not None and row.reset_at <= now
                if window_expired:
                    pacing = None
                slots.append({
                    "slot_id": key, "group": spec.group, "display_name": spec.display_name,
                    "status": self._status(key, row, now),
                    "quota_remaining_pct": None if window_expired else row.quota_remaining_pct,
                    "burn_rate_per_hr": round(pacing.burn, 2) if pacing and pacing.burn is not None else None,
                    "burn_series": [round(value, 2) for value in pacing.series] if pacing else [],
                    "eta_to_exhaustion_min": pacing.eta(now) if pacing else None,
                    "quota_text": (row.quota_text if not window_expired else None) or "待观测",
                    "reset_at": iso(row.reset_at), "latency_p95_ms": percentile(self.latencies[key], 0.95),
                    "live_latency_p95_ms": percentile(live_ms[key], 0.95),
                    "linucb_weight": rank["score"] if rank and rank["eligible"] else 0,
                    "config_ready": row.config_ready, "configuration": spec.configuration,
                    "last_probe_at": iso(now - (tick - self.probed[key])) if key in self.probed else None,
                    "error_hint": row.error_hint, "enabled": key not in self.disabled,
                    "refreshing": key in self.inflight, "details": row.details or {},
                    "excluded": key in self.hard_disabled or (key in {"deepseek", "bailian"} and self.connectivity is not None
                                                            and self._status(key, row, now) == "offline"),
                    "quota_risk": rank["quota_risk"] if rank else 0,
                })
            eligible = [row["id"] for row in ranks.values() if row["eligible"]]
            return {"slots": slots, "online": sum(row["status"] == "active" for row in slots),
                    "eligible_slots": len(SLOTS) - len(self.hard_disabled),
                    "primary": next(iter(eligible), None), "backup": next(iter(eligible[1:]), None),
                    "handoff": self.last_handoff,
                    "live_samples": self.v1_counts["live_samples"] + self.dispatch_samples +
                        sum(not row["sandbox"] for row in self.live_calls),
                    "dispatch_live_samples": self.dispatch_samples,
                    "live_observed_at": iso(max(self.v1_observed_at or 0, self.dispatch_observed_at or 0) or None),
                    "v1": {**self.v1_counts, "requests": sum(self.v1_counts[key] for key in ("hit", "miss", "skip")),
                           "last_handoff": self.v1_handoff, "observed_at": iso(self.v1_observed_at)}}

    def accepts(self, key):
        return not any(row["id"] == key and row["reason"] in {"offline", "cooldown", "quota_projection"}
                       for row in self.rank())

    def schedule_shadow(self, run):
        def work():
            try:
                run()
            finally:
                with self.lock:
                    self.shadow_pending = False
        with self.lock:
            if self.stop.is_set() or self.shadow_pending or self.monotonic() < self.shadow_due:
                return False
            self.shadow_pending = True
            self.shadow_due = self.monotonic() + 600
            self.pool.submit(work)
            return True

    def cloud_candidates(self):
        with self.lock:
            candidates = []
            for row in self.rank():
                key = row["id"]
                if key not in {"grok_api", "bailian"} or not row["eligible"]:
                    continue
                details = self.readings[key].details or {}
                models = details.get("models", [])
                default = details.get("default_model") or next((item for item in models if
                    item.startswith("grok-") and not any(part in item for part in ("image", "video", "voice"))
                    or item.startswith(("qwen-plus", "qwen-max", "qwen-turbo"))), None)
                if default:
                    candidates.append({"id": "aggregation-" + key, "provider": key, "model": default,
                                       "name": SLOTS[key].display_name, "instructions": ""})
            return candidates

    def models(self):
        overview = self.overview()
        return {"object": "list", "data": [{"id": model, "object": "model", "owned_by": row["slot_id"]}
                for row in overview["slots"] if row["status"] == "active"
                for model in row["details"].get("models", [])]}

    def probe_history(self):
        with self.lock:
            return list(self.probe_trace)

    def trace(self):
        with self.lock:
            return [*self.live_calls, *self.v1_calls, *self.dispatch_calls]

    def apply(self, parameters):
        with self.lock, self.policy.lock:
            self.policy.exploration = parameters["exploration"]
            self.policy.step = parameters["step"]
            self.reserve = parameters["reserve"]
            self.ttl_scale = parameters["ttl_scale"]
            self.backoff = parameters["backoff"]
