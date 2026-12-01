"""Deterministic step receipts and at-most-once dispatch across process restarts."""

from contextvars import copy_context
from dataclasses import dataclass
from hashlib import sha256
import json
from time import perf_counter, time_ns

from .flight_recorder import decision_span, record_in_transaction
from .service import APIError
from .studio_storage import canonical


@dataclass(frozen=True)
class Step:
    name: str
    inputs: object
    execute: object
    recover: object = None


class DurableExecutor:
    def __init__(self, actor):
        self.actor = actor
        actor.write(lambda db: db.execute("""CREATE TABLE IF NOT EXISTS durable_events (
            seq INTEGER PRIMARY KEY AUTOINCREMENT, scope TEXT NOT NULL, workflow TEXT NOT NULL,
            step TEXT NOT NULL, idempotency_key TEXT NOT NULL, kind TEXT NOT NULL,
            payload BLOB, timestamp_ns INTEGER NOT NULL, UNIQUE(idempotency_key,kind)
        )""").rowcount)
        actor.write(lambda db: db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS durable_position
            ON durable_events(scope,workflow,step) WHERE kind='started'""").rowcount)
        actor.write(lambda db: db.execute("""CREATE INDEX IF NOT EXISTS durable_replay
            ON durable_events(scope,workflow,step,seq DESC)""").rowcount)

    def _receipt(self, namespace, workflow, step):
        return self.actor.read(lambda db: db.execute(
            "SELECT idempotency_key,kind,payload,seq FROM durable_events"
            " WHERE scope=? AND workflow=? AND step=? ORDER BY seq DESC LIMIT 1",
            (namespace, workflow, step),
        ).fetchone())

    @staticmethod
    def _unpack(row, key):
        if row["idempotency_key"] != key:
            raise APIError(409, "STUDIO_DURABLE_INPUT_CHANGED")
        return (json.loads(row["payload"]), row["seq"]) if row["kind"] == "completed" else None

    def _append(self, scope, workflow, name, key, kind, payload=None):
        context = copy_context()

        def append(db):
            cursor = db.execute(
                "INSERT OR IGNORE INTO durable_events(scope,workflow,step,idempotency_key,kind,payload,timestamp_ns)"
                " VALUES(?,?,?,?,?,?,?)", (scope, workflow, name, key, kind, payload, time_ns()),
            )
            if cursor.rowcount:
                context.run(record_in_transaction, db, "wal." + kind, wal_seq=cursor.lastrowid,
                            idempotency_key=key)
                return cursor.lastrowid
            return None

        return self.actor.write(append)

    def step(self, scope, workflow, step, *, authorize=lambda: None, discard_on_interrupt=False):
        authorize()
        key = sha256(canonical([scope, workflow, step.name, step.inputs])).hexdigest()
        started = perf_counter()
        previous = self._receipt(scope, workflow, step.name)
        if previous is not None:
            if previous["kind"] == "discarded" and previous["idempotency_key"] == key:
                successor = Step(f"{step.name}:retry:{previous['seq']}", step.inputs, step.execute, step.recover)
                return self.step(scope, workflow, successor, authorize=authorize, discard_on_interrupt=discard_on_interrupt)
            completed = self._unpack(previous, key)
            if completed is not None:
                elapsed = (perf_counter() - started) * 1000
                with decision_span("durable.replay", status="replayed", wal_seq=completed[1], idempotency_key=key):
                    return completed[0], elapsed, True
        owns = previous is None and self._append(scope, workflow, step.name, key, "started")
        if not owns:
            current = self._receipt(scope, workflow, step.name)
            completed = self._unpack(current, key)
            if completed is not None:
                return completed[0], (perf_counter() - started) * 1000, True
            if step.recover is None:
                raise APIError(409, "STUDIO_DURABLE_RECEIPT_UNCERTAIN")
            value = step.recover(key)
        else:
            with decision_span("durable.execute", wal_seq=owns, idempotency_key=key):
                value = step.execute(key)
        if discard_on_interrupt:
            try:
                authorize()
            except APIError as exc:
                if exc.code == "STUDIO_BACKGROUND_INTERRUPTED":
                    self._append(scope, workflow, step.name, key, "discarded")
                raise
        raw = canonical(value)
        if len(raw) > 512 * 1024:
            raise APIError(409, "STUDIO_DURABLE_RECEIPT_TOO_LARGE")
        committed = self._append(scope, workflow, step.name, key, "completed", raw)
        if not committed:
            previous = self._receipt(scope, workflow, step.name)
            stored = self._unpack(previous, key)
            if stored is None or canonical(stored[0]) != raw:
                raise APIError(409, "STUDIO_DURABLE_RECEIPT_CONFLICT")
        return value, (perf_counter() - started) * 1000, False

    def run(self, scope, workflow, steps, *, authorize=lambda: None):
        steps = tuple(steps)
        if len({step.name for step in steps}) != len(steps):
            raise ValueError("Duplicate durable step")
        return {step.name: self.step(scope, workflow, step, authorize=authorize) for step in steps}
