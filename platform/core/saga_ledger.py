"""Durable prepare/execute/commit with separately registered compensations."""

from contextvars import copy_context
from dataclasses import asdict, dataclass
from hashlib import sha256
import json
import re
from time import perf_counter, time_ns

from .flight_recorder import decision_span, record_in_transaction
from .service import APIError
from .studio_storage import canonical


_NAME = re.compile(r"[a-z][a-z0-9_.-]{0,63}")


@dataclass(frozen=True)
class Effect:
    capability: str
    payload: dict


@dataclass(frozen=True)
class Capability:
    execute: object
    compensate: object
    authorize: object
    external: bool = True


class SagaLedger:
    def __init__(self, actor, capabilities):
        self.actor, self.capabilities = actor, dict(capabilities)
        self.actor.write(lambda db: db.execute("""CREATE TABLE IF NOT EXISTS saga_events(
            seq INTEGER PRIMARY KEY AUTOINCREMENT, scope TEXT NOT NULL, idempotency_key TEXT NOT NULL,
            step INTEGER NOT NULL, phase TEXT NOT NULL, payload BLOB, timestamp_ns INTEGER NOT NULL,
            UNIQUE(scope,idempotency_key,step,phase)
        )""").rowcount)

    def _log(self, scope, key, step, phase, value=None):
        raw = canonical(value)
        if len(raw) > 256 * 1024:
            raise APIError(409, "STUDIO_SAGA_RECEIPT_TOO_LARGE")
        context = copy_context()

        def write(db):
            row = db.execute("INSERT OR IGNORE INTO saga_events(scope,idempotency_key,step,phase,payload,timestamp_ns)"
                             " VALUES(?,?,?,?,?,?)", (scope, key, step, phase, raw, time_ns()))
            if row.rowcount:
                context.run(record_in_transaction, db, "saga." + phase, wal_seq=row.lastrowid,
                            idempotency_key=key)
                return True
            previous = db.execute("SELECT payload FROM saga_events WHERE scope=? AND idempotency_key=? AND step=? AND phase=?",
                                  (scope, key, step, phase)).fetchone()
            if previous[0] != raw:
                raise APIError(409, "STUDIO_SAGA_CONFLICT")
            return False

        return self.actor.write(write)

    def _events(self, scope, key):
        return self.actor.read(lambda db: {
            (row["step"], row["phase"]): json.loads(row["payload"])
            for row in db.execute("SELECT step,phase,payload FROM saga_events WHERE scope=? AND idempotency_key=? ORDER BY seq",
                                  (scope, key))
        })

    def _prove(self, scope, effects, private):
        import z3

        started = perf_counter()
        for effect in effects:
            cap = self.capabilities.get(effect.capability)
            if cap is None or not _NAME.fullmatch(effect.capability):
                raise APIError(403, "STUDIO_SAGA_CAPABILITY_DENIED")
            ctx = z3.Context()
            approved, reversible, outbound, sensitive = z3.Bools("approved reversible outbound sensitive", ctx=ctx)
            solver = z3.Solver(ctx=ctx)
            solver.set(timeout=30)
            solver.add(approved, reversible, z3.Implies(sensitive, z3.Not(outbound)))
            solver.add(approved == bool(cap.authorize(scope, effect.payload)),
                       reversible == callable(cap.compensate), outbound == cap.external, sensitive == private)
            if solver.check() != z3.sat:
                raise APIError(403, "STUDIO_SAGA_CAPABILITY_DENIED")
        with decision_span("saga.proof", z3_ms=(perf_counter() - started) * 1000):
            pass

    @staticmethod
    def _step_key(scope, key, index):
        return sha256(canonical([scope, key, index])).hexdigest()

    def _compensate(self, scope, key, effects, events):
        for index in reversed(range(len(effects))):
            if (index, "executing") not in events or (index, "compensated") in events:
                continue
            effect = effects[index]
            handler = self.capabilities[effect.capability]
            self._log(scope, key, index, "compensating")
            handler.compensate(self._step_key(scope, key, index), effect.payload, events.get((index, "executed")))
            self._log(scope, key, index, "compensated")
        self._log(scope, key, -1, "aborted")

    def recover(self, scope, key):
        """Invoke after verifying the previous executor stopped. Compensators are idempotent."""
        events = self._events(scope, key)
        prepared = events.get((-1, "prepared"))
        if prepared is None or (-1, "committed") in events or (-1, "aborted") in events:
            return
        effects = [Effect(**effect) for effect in prepared["effects"]]
        self._compensate(scope, key, effects, events)

    def run(self, scope, key, effects, *, private=False):
        effects = tuple(effects)
        if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{6,128}", key) or not 1 <= len(effects) <= 16:
            raise ValueError("Invalid saga plan")
        self._prove(scope, effects, private)
        prepared = {"effects": [asdict(effect) for effect in effects], "private": private}
        if not self._log(scope, key, -1, "prepared", prepared):
            events = self._events(scope, key)
            if (-1, "committed") in events:
                return events[-1, "committed"]
            raise APIError(409, "STUDIO_SAGA_PREVIOUS_ATTEMPT")
        receipts = []
        try:
            for index, effect in enumerate(effects):
                self._log(scope, key, index, "executing")
                cap = self.capabilities[effect.capability]
                result = cap.execute(self._step_key(scope, key, index), effect.payload)
                self._log(scope, key, index, "executed", result)
                receipts.append(result)
            self._log(scope, key, -1, "committed", receipts)
        except Exception:
            self.recover(scope, key)
            raise
        return receipts
