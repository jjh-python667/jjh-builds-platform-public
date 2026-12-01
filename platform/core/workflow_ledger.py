"""Transactional workflow transitions and durable checkpoints for 18767."""

from contextlib import nullcontext
import json
import re
from secrets import token_hex
from uuid import uuid4

from statemachine import State, StateMachine
from statemachine.exceptions import TransitionNotAllowed

from .approval_identity import canonical_identity, independently_reviewed
from .service import APIError


WORKFLOW_ID = re.compile(r"wf_[a-f0-9]{32}")
WORKFLOW_APPROVAL = re.compile(r"wfa_[a-f0-9]{32}")
IDEMPOTENCY_KEY = re.compile(r"[a-zA-Z0-9_.:-]{8,128}")
STATES = (
    "awaiting_approval", "preauthorized", "queued", "running", "risk_paused",
    "succeeded", "failed", "cancelled", "interrupted",
)
SCHEMA = (
    f"""CREATE TABLE IF NOT EXISTS workflow_jobs (
        job_id TEXT PRIMARY KEY, trace_id TEXT NOT NULL UNIQUE, kind TEXT NOT NULL,
        status TEXT NOT NULL CHECK (status IN {STATES}),
        window_policy TEXT NOT NULL CHECK (window_policy IN ('anytime','night_only')),
        version INTEGER NOT NULL CHECK (version >= 0),
        requested_by TEXT NOT NULL, reviewed_by TEXT, approval_id TEXT UNIQUE,
        created_at REAL NOT NULL, updated_at REAL NOT NULL,
        request TEXT NOT NULL CHECK (json_valid(request)),
        result TEXT CHECK (result IS NULL OR json_valid(result)),
        CHECK (reviewed_by IS NULL OR reviewed_by != requested_by)
    )""",
    """CREATE TABLE IF NOT EXISTS workflow_checkpoints (
        thread_id TEXT NOT NULL REFERENCES workflow_jobs(job_id), ns TEXT NOT NULL,
        checkpoint_id TEXT NOT NULL, parent_checkpoint_id TEXT,
        resume_payload TEXT NOT NULL CHECK (json_valid(resume_payload)),
        created_at REAL NOT NULL,
        PRIMARY KEY (thread_id, ns, checkpoint_id),
        FOREIGN KEY (thread_id, ns, parent_checkpoint_id)
          REFERENCES workflow_checkpoints(thread_id, ns, checkpoint_id)
    )""",
    """CREATE TABLE IF NOT EXISTS workflow_transitions (
        job_id TEXT NOT NULL REFERENCES workflow_jobs(job_id), idempotency_key TEXT NOT NULL,
        trace_id TEXT NOT NULL, from_status TEXT, to_status TEXT NOT NULL, version INTEGER NOT NULL,
        actor TEXT NOT NULL, event TEXT NOT NULL, checkpoint_id TEXT, created_at REAL NOT NULL,
        PRIMARY KEY (job_id, idempotency_key), UNIQUE (job_id, version)
    )""",
    "CREATE INDEX IF NOT EXISTS workflow_claim ON workflow_jobs(kind,status,created_at)",
)


class WorkflowMachine(StateMachine):
    atomic_configuration_update = True

    awaiting_approval = State(initial=True)
    preauthorized = State()
    queued = State()
    running = State()
    risk_paused = State()
    succeeded = State(final=True)
    failed = State(final=True)
    cancelled = State(final=True)
    interrupted = State(final=True)

    approve = awaiting_approval.to(queued)
    reject = awaiting_approval.to(cancelled)
    authorize_night = awaiting_approval.to(preauthorized)
    open_window = preauthorized.to(queued)
    start = queued.to(running)
    pause = running.to(risk_paused) | queued.to(risk_paused)
    resume = risk_paused.to(queued)
    succeed = running.to(succeeded)
    fail = running.to(failed) | preauthorized.to(failed) | queued.to(failed)
    cancel = (awaiting_approval.to(cancelled) | preauthorized.to(cancelled) | queued.to(cancelled)
              | running.to(cancelled) | risk_paused.to(cancelled))
    interrupt = running.to(interrupted)


def _json(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True, allow_nan=False)


class WorkflowLedger:
    def __init__(self, gateway):
        self.gateway = gateway
        with gateway.transaction() as db:
            for statement in SCHEMA:
                db.execute(statement)

    @staticmethod
    def _load(db, job_id):
        row = db.execute("SELECT * FROM workflow_jobs WHERE job_id=?", (job_id,)).fetchone()
        if row is None:
            raise APIError(404, "WORKFLOW_NOT_FOUND")
        return row

    @staticmethod
    def _view(row):
        return {**dict(row), "request": json.loads(row["request"]),
                "result": json.loads(row["result"]) if row["result"] is not None else None}

    def list(self, actor):
        with self.gateway.transaction() as db:
            rows = db.execute("SELECT * FROM workflow_jobs WHERE requested_by=? ORDER BY created_at DESC LIMIT 100",
                              (canonical_identity(actor),)).fetchall()
        return [self._view(row) for row in rows]

    def get(self, actor, job_id):
        with self.gateway.transaction() as db:
            row = self._load(db, job_id)
            if row["requested_by"] != canonical_identity(actor):
                raise APIError(404, "WORKFLOW_NOT_FOUND")
            events = db.execute("""SELECT from_status,to_status,version,trace_id,actor,event,created_at,checkpoint_id
                FROM workflow_transitions WHERE job_id=? ORDER BY version""", (job_id,)).fetchall()
        return {**self._view(row), "transitions": [dict(event) for event in events]}

    def create(self, actor, kind, request, key, *, window_policy="anytime", requires_approval=False):
        actor = canonical_identity(actor)
        if not actor or not IDEMPOTENCY_KEY.fullmatch(key):
            raise APIError(400, "INVALID_IDEMPOTENCY_KEY")
        if window_policy not in {"anytime", "night_only"} or (window_policy == "night_only" and not requires_approval):
            raise APIError(400, "INVALID_WORKFLOW_WINDOW")
        now = self.gateway.clock()
        serialized = _json(request)
        with self.gateway.transaction() as db:
            previous = db.execute("""SELECT j.* FROM workflow_jobs j JOIN workflow_transitions t USING(job_id)
                WHERE j.requested_by=? AND t.version=0 AND t.idempotency_key=?""", (actor, key)).fetchone()
            if previous:
                if (previous["request"] != serialized or previous["kind"] != kind or previous["window_policy"] != window_policy
                        or bool(previous["approval_id"]) != requires_approval):
                    raise APIError(409, "WORKFLOW_IDEMPOTENCY_CONFLICT")
                return self._view(previous)
            job_id, trace = "wf_" + uuid4().hex, token_hex(16)
            approval = "wfa_" + uuid4().hex if requires_approval else None
            status = "awaiting_approval" if requires_approval else "queued"
            db.execute("""INSERT INTO workflow_jobs
                (job_id,trace_id,kind,status,window_policy,version,requested_by,approval_id,created_at,updated_at,request)
                VALUES (?,?,?,?,?,0,?,?,?,?,?)""",
                (job_id, trace, kind, status, window_policy, actor, approval, now, now, serialized))
            db.execute("""INSERT INTO workflow_transitions
                (job_id,idempotency_key,trace_id,to_status,version,actor,event,created_at)
                VALUES (?,?,?,?,0,?,'create',?)""", (job_id, key, trace, status, actor, now))
            return self._view(self._load(db, job_id))

    def change(self, job_id, event, key, version, actor, *, result=None, resume_payload=None,
               owner_only=False, connection=None):
        actor = canonical_identity(actor)
        if type(version) is not int or version < 0 or not IDEMPOTENCY_KEY.fullmatch(key):
            raise APIError(400, "INVALID_WORKFLOW_TRANSITION")
        now = self.gateway.clock()
        with (self.gateway.transaction() if connection is None else nullcontext(connection)) as db:
            row = self._load(db, job_id)
            if owner_only and actor != row["requested_by"]:
                raise APIError(404, "WORKFLOW_NOT_FOUND")
            review_event = event in {"approve", "authorize_night", "reject"}
            if review_event and not independently_reviewed(row["requested_by"], actor):
                raise APIError(403, "EVOLUTION_SELF_APPROVAL")
            previous = db.execute("""SELECT event,version,actor FROM workflow_transitions
                WHERE job_id=? AND idempotency_key=?""", (job_id, key)).fetchone()
            if previous:
                if (previous["event"], previous["version"], previous["actor"]) != (event, version + 1, actor):
                    raise APIError(409, "WORKFLOW_IDEMPOTENCY_CONFLICT")
                return self._view(row)
            if row["version"] != version:
                raise APIError(409, "WORKFLOW_VERSION_CONFLICT")
            if review_event:
                expected = "authorize_night" if row["window_policy"] == "night_only" else "approve"
                if not row["approval_id"] or event not in {expected, "reject"}:
                    raise APIError(409, "WORKFLOW_APPROVAL_POLICY")
            machine = WorkflowMachine(start_value=row["status"])
            try:
                machine.send(event)
            except TransitionNotAllowed:
                raise APIError(409, "WORKFLOW_TRANSITION_REJECTED") from None

            status, next_version = machine.current_state_value, version + 1
            reviewed_by = actor if review_event else row["reviewed_by"]
            checkpoint = None
            if resume_payload is not None:
                checkpoint = uuid4().hex
                previous_checkpoint = db.execute("""SELECT checkpoint_id FROM workflow_transitions
                    WHERE job_id=? AND checkpoint_id IS NOT NULL ORDER BY version DESC LIMIT 1""", (job_id,)).fetchone()
                db.execute("""INSERT INTO workflow_checkpoints
                    (thread_id,ns,checkpoint_id,parent_checkpoint_id,resume_payload,created_at)
                    VALUES (?,'workflow',?,?,?,?)""",
                    (job_id, checkpoint, previous_checkpoint[0] if previous_checkpoint else None, _json(resume_payload), now))
            updated = db.execute("""UPDATE workflow_jobs SET status=?,version=?,reviewed_by=?,updated_at=?,
                     result=coalesce(?,result) WHERE job_id=? AND version=?""",
                     (status, next_version, reviewed_by, now, _json(result) if result is not None else None, job_id, version))
            if updated.rowcount != 1:
                raise APIError(409, "WORKFLOW_VERSION_CONFLICT")
            db.execute("""INSERT INTO workflow_transitions
                (job_id,idempotency_key,trace_id,from_status,to_status,version,actor,event,checkpoint_id,created_at)
                VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (job_id, key, row["trace_id"], row["status"], status, next_version, actor, event, checkpoint, now))
            return self._view(self._load(db, job_id))

    def oldest_queued(self, kind):
        with self.gateway.transaction() as db:
            row = db.execute("""SELECT * FROM workflow_jobs WHERE kind=? AND status='queued'
                ORDER BY created_at,job_id LIMIT 1""", (kind,)).fetchone()
        return self._view(row) if row else None

    def interrupted_on_restart(self, kind):
        with self.gateway.transaction() as db:
            rows = db.execute("SELECT job_id,version FROM workflow_jobs WHERE kind=? AND status='running'",
                              (kind,)).fetchall()
            for row in rows:
                self.change(row["job_id"], "interrupt", f"restart:{row['version']}", row["version"], "service",
                            result={"code": "INTERRUPTED_ON_RESTART"})
