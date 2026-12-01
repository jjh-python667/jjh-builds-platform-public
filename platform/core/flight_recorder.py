"""Tenant-scoped W3C spans and an ordered, read-only Studio flight recorder."""

from contextlib import contextmanager
from contextvars import ContextVar, copy_context
from dataclasses import dataclass
import json
from math import isfinite
import re
from pathlib import Path
from traceback import walk_tb
from secrets import token_hex
from time import perf_counter, time_ns

from .studio_storage import canonical


_W3C = re.compile(r"00-([0-9a-f]{32})-([0-9a-f]{16})-([0-9a-f]{2})")
_TRACE = re.compile(r"[0-9a-f]{32}")
_EVENT = re.compile(r"[a-z][a-z0-9_.-]{0,63}")
_CURRENT = ContextVar("studio_span", default=None)
_NUMBER = frozenset({"change_probability", "aci_threshold", "aci_alpha", "vram_free_bytes",
                     "vram_total_bytes", "temperature_c", "z3_ms", "wal_seq", "lease_generation",
                     "duration_ms", "exit_code", "failover_ms", "wal_event_seq"})
_ENUMS = {"egress": {"healthy", "upstream_fault", "transport_fault", "unknown"},
          "route": {"primary", "backup", "ollama", "direct", "none"},
          "status": {"ok", "error", "interrupted", "replayed", "frozen"},
          "nvml": {"nvml", "unavailable", "stub"}}


@dataclass(frozen=True)
class DecisionSpan:
    trace_id: str
    span_id: str
    parent_span_id: str | None
    flags: str
    scope: str
    name: str
    timestamp_ns: int

    @property
    def traceparent(self):
        return f"00-{self.trace_id}-{self.span_id}-{self.flags}"


class FlightRecorder:
    def __init__(self, actor, observer=None):
        self.observer = observer
        self.actor = actor
        actor.write(lambda db: db.execute("""CREATE TABLE IF NOT EXISTS decision_spans(
            seq INTEGER PRIMARY KEY AUTOINCREMENT, scope TEXT NOT NULL, trace_id TEXT NOT NULL,
            span_id TEXT NOT NULL, parent_span_id TEXT, flags TEXT NOT NULL, name TEXT NOT NULL,
            timestamp_ns INTEGER NOT NULL, fields TEXT NOT NULL
        )""").rowcount)
        actor.write(lambda db: db.execute(
            "CREATE INDEX IF NOT EXISTS decision_trace ON decision_spans(scope,trace_id,seq)"
        ).rowcount)

    @contextmanager
    def span(self, name, *, scope=None, traceparent=None, **fields):
        if not _EVENT.fullmatch(name):
            raise ValueError("Invalid span name")
        active = _CURRENT.get()
        if active:
            _, outer = active
            trace, parent, flags = outer.trace_id, outer.span_id, outer.flags
            scope = outer.scope if scope is None else scope
        else:
            parsed = _W3C.fullmatch(traceparent or "")
            if parsed and int(parsed[1], 16) and int(parsed[2], 16):
                trace, parent, flags = parsed.groups()
            else:
                trace, parent, flags = token_hex(16), None, "01"
        span = DecisionSpan(trace, token_hex(8), parent, flags, scope or "local", name, time_ns())
        context_token = _CURRENT.set((self, span))
        started = perf_counter()
        try:
            yield span
        except BaseException as exc:
            fields["status"] = "error"
            fields["http_status"] = getattr(exc, "status", 500)
            fields["error_code"] = getattr(exc, "code", type(exc).__name__)
            fields["stack"] = [f"{Path(frame.f_code.co_filename).name}:{line}:{frame.f_code.co_name}"
                               for frame, line in walk_tb(exc.__traceback__)][-12:]
            raise
        finally:
            _CURRENT.reset(context_token)
            fields.setdefault("status", "ok")
            fields["duration_ms"] = (perf_counter() - started) * 1000
            self.actor.write(lambda db: self.insert(db, span, fields))
            if self.observer:
                self.observer(span, fields)

    @staticmethod
    def insert(db, span, fields):
        safe = {key: value for key, value in fields.items()
                if (key in _NUMBER and type(value) in (float, int) and isfinite(value))
                or (key in _ENUMS and isinstance(value, str) and value in _ENUMS[key])
                or (key in ("merkle_hash", "idempotency_key") and isinstance(value, str)
                    and re.fullmatch(r"[0-9a-f]{64}", value))
                or (key == "idempotency_key" and isinstance(value, str)
                    and re.fullmatch(r"[0-9a-f]{32}-[0-9]{1,12}", value))}
        return db.execute(
            "INSERT INTO decision_spans(scope,trace_id,span_id,parent_span_id,flags,name,timestamp_ns,fields)"
            " VALUES(?,?,?,?,?,?,?,?)",
            (span.scope, span.trace_id, span.span_id, span.parent_span_id, span.flags,
             span.name, span.timestamp_ns, canonical(safe).decode()),
        ).lastrowid

    def query(self, scope, *, trace_id=None, span_id=None, after=0, limit=100, wal=False):
        if (trace_id is not None and (not _TRACE.fullmatch(trace_id) or not int(trace_id, 16))
                or (span_id is not None and not re.fullmatch(r"[0-9a-f]{16}", span_id))
                or not 0 <= after < 2**63 or not 1 <= limit <= 500):
            raise ValueError("Invalid trace cursor")
        sql = "SELECT * FROM decision_spans WHERE scope=? AND seq>?"
        params = [scope, after]
        if trace_id is not None:
            sql += " AND trace_id=?"
            params.append(trace_id)
        if span_id is not None:
            sql += " AND trace_id=(SELECT trace_id FROM decision_spans WHERE scope=? AND span_id=? LIMIT 1)"
            params.extend((scope, span_id))
        if wal:
            sql += " AND json_type(fields,'$.wal_seq')='integer'"
        params.append(limit)
        rows = self.actor.read(lambda db: db.execute(sql + " ORDER BY seq LIMIT ?", params).fetchall())
        items = [{**{key: row[key] for key in row.keys() if key not in ("scope", "fields", "timestamp_ns")},
                  "timestamp_ns": str(row["timestamp_ns"]), **json.loads(row["fields"])} for row in rows]
        return {"items": items, "next": rows[-1]["seq"] if rows else after}


@contextmanager
def decision_span(name, **fields):
    current = _CURRENT.get()
    if current is None:
        yield None
    else:
        with current[0].span(name, **fields) as span:
            yield span


def record_in_transaction(db, name, **fields):
    active = _CURRENT.get()
    if active is not None:
        recorder, outer = active
        span = DecisionSpan(outer.trace_id, token_hex(8), outer.span_id, outer.flags,
                            outer.scope, name, time_ns())
        return recorder.insert(db, span, fields)
    return None


def traceparent():
    active = _CURRENT.get()
    return active[1].traceparent if active else None


def submit_traced(pool, fn, *args):
    return pool.submit(copy_context().run, fn, *args)
